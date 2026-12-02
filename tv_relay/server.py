"""FastAPI application — the webhook relay server."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from .backends import BackendError, alert_to_order, get_backend
from .config import Config
from .dedupe import Deduper
from .filters import run_filters
from .models import TVAlert

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize state on startup; clean up on shutdown."""
    _init_state(app)
    config = app.state.config
    logger.info(
        "TV relay starting: exchange=%s, max_size=$%s, daily_loss_cap=$%s",
        config.exchange,
        config.max_position_size_usd,
        config.max_daily_loss_usd,
    )
    yield
    logger.info("TV relay shutting down")


def _init_state(app: FastAPI) -> None:
    """Build config, backend and per-process state. Idempotent."""
    if hasattr(app.state, "config"):
        return
    config = Config()
    app.state.config = config
    app.state.backend = get_backend(config.exchange, config)
    app.state.deduper = Deduper(config.dedupe_window_seconds)
    # One alert at a time: the duplicate check and the open-positions check
    # both read state that the order they guard is about to change.
    app.state.lock = asyncio.Lock()


def create_app() -> FastAPI:
    """Construct the FastAPI app. Used by tests and the CLI."""
    app = FastAPI(
        title="TradingView Webhook Relay",
        version="1.0.0",
        description="Relay from TV alerts to crypto exchanges — dry-run and Bybit backends",
        lifespan=lifespan,
    )

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/webhook")
    async def webhook(request: Request) -> JSONResponse:
        """Receive a TradingView alert and route it through risk filters.

        Authentication: alerts must include a `secret` field matching the
        TV_WEBHOOK_SECRET env var. Compared with hmac.compare_digest to
        prevent timing attacks.
        """
        # Lazy state init in case lifespan didn't run (e.g., direct ASGI
        # invocation without context manager). Idempotent.
        _init_state(request.app)

        config: Config = request.app.state.config
        backend = request.app.state.backend
        deduper: Deduper = request.app.state.deduper

        try:
            payload = await request.json()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid JSON body",
            )

        # Validate the alert shape
        try:
            alert = TVAlert.model_validate(payload)
        except Exception as e:
            logger.warning("Alert validation failed: %s", e)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Alert validation failed: {e}",
            )

        # Authentication
        if not hmac.compare_digest(alert.secret, config.webhook_secret):
            logger.warning(
                "Webhook auth failed: strategy=%s symbol=%s",
                alert.strategy, alert.symbol,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid secret",
            )

        # Risk filters
        result = run_filters(alert, config)
        if not result.accepted:
            logger.info(
                "Alert rejected by %s: %s | strategy=%s symbol=%s",
                result.rejected_by, result.reason, alert.strategy, alert.symbol,
            )
            return JSONResponse(
                status_code=status.HTTP_200_OK,  # 200 so TV doesn't retry
                content={
                    "status": "rejected",
                    "rejected_by": result.rejected_by,
                    "reason": result.reason,
                },
            )

        # Convert to order and submit
        order = alert_to_order(alert)

        async with request.app.state.lock:
            if deduper.seen_recently(order.client_order_id):
                logger.info(
                    "Duplicate alert ignored: strategy=%s symbol=%s cid=%s",
                    order.strategy, order.symbol, order.client_order_id,
                )
                return JSONResponse(content={
                    "status": "duplicate_ignored",
                    "client_order_id": order.client_order_id,
                })

            try:
                if config.max_open_positions > 0 and hasattr(backend, "open_symbols"):
                    open_symbols = await backend.open_symbols()
                    if (
                        order.symbol not in open_symbols
                        and len(open_symbols) >= config.max_open_positions
                    ):
                        reason = (
                            f"{len(open_symbols)} symbols already open; "
                            f"max is {config.max_open_positions}"
                        )
                        logger.info(
                            "Alert rejected by max_open_positions: %s | strategy=%s symbol=%s",
                            reason, order.strategy, order.symbol,
                        )
                        return JSONResponse(content={
                            "status": "rejected",
                            "rejected_by": "max_open_positions",
                            "reason": reason,
                        })

                # Remember the alert before sending. If the exchange times out
                # we cannot know whether the order went through, and a retry
                # inside the window must not place it a second time.
                deduper.record(order.client_order_id)
                response = await backend.submit(order)
            except NotImplementedError as e:
                raise HTTPException(
                    status_code=status.HTTP_501_NOT_IMPLEMENTED,
                    detail=str(e),
                )
            except BackendError as e:
                logger.error("Backend error for cid=%s: %s", order.client_order_id, e)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Exchange backend error: {e}",
                ) from e
            except Exception:
                logger.exception("Backend submit failed for cid=%s", order.client_order_id)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Exchange backend error",
                )

        logger.info(
            "Alert accepted: %s %s $%s strategy=%s cid=%s",
            order.side.value, order.symbol, order.size_usd,
            order.strategy, order.client_order_id,
        )
        return JSONResponse(content={
            "status": "accepted",
            "client_order_id": order.client_order_id,
            "backend_response": response,
        })

    return app


app = create_app()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the `tv-relay` console script."""
    parser = argparse.ArgumentParser(
        prog="tv-relay",
        description="Run the TradingView webhook relay with uvicorn.",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Interface to bind to (default: 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port to listen on (default: 8080).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Entry point for the `tv-relay` console script.

    Parses --host/--port, configures logging, and runs the ASGI app with
    uvicorn. This is what `[project.scripts] tv-relay` points at; the
    previous version pointed directly at the `app` ASGI object, which
    uvicorn's console-script machinery cannot call as a CLI.

    Logging is configured here (INFO level, simple format) rather than at
    import time, so that importing `tv_relay` doesn't clobber a caller's
    own logging setup. Without this, uvicorn's own dictConfig-based logging
    never touches the root logger, so the `tv_relay.*` INFO records this
    module and `backends.py` log (e.g. "DRYRUN order: ...",
    "Alert accepted: ...") would otherwise be silently dropped.
    """
    import uvicorn

    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
