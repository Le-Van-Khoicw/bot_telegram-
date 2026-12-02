import asyncio
from collections import OrderedDict
import logging
import os
import threading
import time

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from telegram import Update

from admin_dashboard import register_admin_routes
from bot_shop import build_application, main as start_bot_logic, setup_bot_commands
from sepay_webhook import delivery_retry_worker, process_payment, set_telegram_bot, verify_sepay_auth

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("MAIN_ORCHESTRATOR")

app = FastAPI()
app.add_middleware(GZipMiddleware, minimum_size=1000)
telegram_app = None
telegram_webhook_task = None
delivery_retry_task = None
PROCESSED_UPDATE_IDS = OrderedDict()
register_admin_routes(app)


def public_base_url() -> str:
    raw = (
        os.environ.get("TELEGRAM_WEBHOOK_URL")
        or os.environ.get("WEBHOOK_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or os.environ.get("PUBLIC_URL")
        or ""
    ).strip()
    return raw.rstrip("/")


def telegram_webhook_path() -> str:
    return "/webhook/telegram"


def request_base_url(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if not host:
        return ""
    return f"{proto}://{host}".rstrip("/")


async def handle_sepay_webhook(request: Request):
    if not verify_sepay_auth(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    try:
        # Acknowledge only after payment has been persisted/processed.
        await process_payment(payload)
    except Exception as exc:
        logger.exception("Payment webhook failed; request can be retried")
        raise HTTPException(status_code=503, detail="Payment processing temporarily unavailable") from exc
    return {"ok": True}



@app.post("/webhook/sepay")
async def sepay_webhook(request: Request):
    return await handle_sepay_webhook(request)


@app.post("/")
async def sepay_root_fallback(request: Request):
    return await handle_sepay_webhook(request)


@app.post(telegram_webhook_path())
async def telegram_webhook(request: Request):
    if telegram_app is None:
        raise HTTPException(status_code=503, detail="Telegram app is not ready")
    payload = await request.json()
    update_id = payload.get("update_id")
    now = time.time()
    for old_id, seen_at in list(PROCESSED_UPDATE_IDS.items()):
        if now - seen_at > 600 or len(PROCESSED_UPDATE_IDS) > 1000:
            PROCESSED_UPDATE_IDS.pop(old_id, None)
        else:
            break
    if update_id is not None:
        if update_id in PROCESSED_UPDATE_IDS:
            logger.info("Skip duplicate Telegram update_id=%s", update_id)
            return {"ok": True, "duplicate": True}
        PROCESSED_UPDATE_IDS[update_id] = now
    update = Update.de_json(payload, telegram_app.bot)
    await telegram_app.process_update(update)
    return {"ok": True}


@app.get("/")
async def health_check():
    return {"status": "Bot & Webhook are alive!", "telegram_mode": "webhook" if telegram_app else "polling"}


@app.get("/ping")
async def ping():
    return "ok"


@app.head("/")
async def health_check_head():
    return None


def run_bot():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        logger.info("Starting Telegram bot polling in background thread...")
        start_bot_logic()
    except Exception:
        logger.exception("Telegram bot crashed")
    finally:
        loop.close()


async def set_webhook_with_retry(webhook_url: str, attempts: int = 12) -> None:
    if telegram_app is None:
        return
    for attempt in range(1, attempts + 1):
        try:
            await telegram_app.bot.set_webhook(webhook_url, drop_pending_updates=False)
            logger.info("Telegram webhook is active: %s", webhook_url)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            wait_seconds = min(60, 5 * attempt)
            logger.warning(
                "Telegram set_webhook failed attempt %s/%s: %s. Retrying in %ss",
                attempt,
                attempts,
                exc,
                wait_seconds,
            )
            await asyncio.sleep(wait_seconds)
    logger.error("Telegram set_webhook failed after %s attempts; app stays online for Render health checks.", attempts)


@app.get("/admin/api/telegram-webhook")
async def admin_telegram_webhook_info(request: Request):
    from admin_dashboard import require_admin

    require_admin(request)
    if telegram_app is None:
        raise HTTPException(status_code=503, detail="Telegram app is not ready")
    info = await telegram_app.bot.get_webhook_info()
    configured_url = f"{public_base_url()}{telegram_webhook_path()}" if public_base_url() else ""
    request_url = f"{request_base_url(request)}{telegram_webhook_path()}" if request_base_url(request) else ""
    return {
        "ok": True,
        "configured_url": configured_url,
        "request_url": request_url,
        "telegram_url": info.url,
        "pending_update_count": info.pending_update_count,
        "last_error_date": info.last_error_date,
        "last_error_message": info.last_error_message,
        "max_connections": info.max_connections,
        "allowed_updates": info.allowed_updates,
    }


@app.post("/admin/api/telegram-webhook/reset")
async def admin_reset_telegram_webhook(request: Request):
    from admin_dashboard import require_admin

    require_admin(request)
    if telegram_app is None:
        raise HTTPException(status_code=503, detail="Telegram app is not ready")
    base_url = request_base_url(request) or public_base_url()
    if not base_url:
        raise HTTPException(status_code=500, detail="Missing public webhook URL")
    webhook_url = f"{base_url}{telegram_webhook_path()}"
    await telegram_app.bot.set_webhook(webhook_url, drop_pending_updates=False)
    info = await telegram_app.bot.get_webhook_info()
    logger.info("Telegram webhook reset by admin: %s", webhook_url)
    return {
        "ok": True,
        "configured_url": webhook_url,
        "telegram_url": info.url,
        "pending_update_count": info.pending_update_count,
        "last_error_date": info.last_error_date,
        "last_error_message": info.last_error_message,
    }


@app.on_event("startup")
async def startup_telegram_webhook():
    global telegram_app, telegram_webhook_task, delivery_retry_task
    delivery_retry_task = asyncio.create_task(delivery_retry_worker())
    base_url = public_base_url()
    if not base_url:
        logger.info("No public URL configured; Telegram bot will use polling fallback.")
        return

    webhook_url = f"{base_url}{telegram_webhook_path()}"
    telegram_app = build_application()
    await telegram_app.initialize()
    await setup_bot_commands(telegram_app)
    set_telegram_bot(telegram_app.bot)
    await telegram_app.start()
    telegram_webhook_task = asyncio.create_task(set_webhook_with_retry(webhook_url))
    logger.info("Telegram app started; webhook registration is running in background: %s", webhook_url)


@app.on_event("shutdown")
async def shutdown_telegram_webhook():
    global telegram_app, telegram_webhook_task, delivery_retry_task
    if delivery_retry_task is not None:
        delivery_retry_task.cancel()
        try:
            await delivery_retry_task
        except asyncio.CancelledError:
            pass
        delivery_retry_task = None
    if telegram_webhook_task is not None:
        telegram_webhook_task.cancel()
        try:
            await telegram_webhook_task
        except asyncio.CancelledError:
            pass
        telegram_webhook_task = None
    if telegram_app is None:
        return
    await telegram_app.stop()
    await telegram_app.shutdown()
    telegram_app = None


if __name__ == "__main__":
    if not public_base_url():
        bot_thread = threading.Thread(target=run_bot, daemon=True)
        bot_thread.start()

    port = int(os.environ.get("PORT", 10000))
    logger.info("Starting FastAPI webhook server on port %s...", port)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
