import os
import io
import re
import asyncio
import logging
import json
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timedelta
from html import escape as html_escape
from gspread.cell import Cell
from typing import Any, Dict, Optional, List, Tuple
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, HTTPException, BackgroundTasks

import gspread
from gspread.exceptions import APIError
from google.oauth2.service_account import Credentials

from telegram import Bot, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode
from order_locks import order_lock, skip_busy_order
from dotenv import load_dotenv
load_dotenv()
# =========================
# LOGGING
# =========================
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("sepay_webhook")
logging.getLogger("httpx").setLevel(logging.WARNING)

# =========================
# ENV
# =========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SEPAY_API_KEY = os.getenv("SEPAY_API_KEY", "").strip()

GSHEET_ID = os.getenv("GSHEET_ID", "").strip()
GSVC_JSON = os.getenv("GSVC_JSON", "").strip()

ORDERS_TAB = os.getenv("ORDERS_TAB", "ORDERS").strip()
POOL_TAB = os.getenv("POOL_TAB", "POOL").strip()
RES_TAB = os.getenv("RESERVATIONS_TAB", "RESERVATIONS").strip()
FUL_TAB = os.getenv("FULFILLMENTS_TAB", "FULFILLMENTS").strip()
SLOT_PARTICIPANTS_TAB = os.getenv("SLOT_PARTICIPANTS_TAB", "SLOT_PARTICIPANTS").strip()
SUPPORT_TELE_LINK = os.getenv("SUPPORT_TELE_LINK", "https://t.me/khoivancw").strip()
SHEETS_LOCK = threading.Lock()

def parse_admin_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in re.split(r"[,\s]+", raw or ""):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


ADMIN_IDS = parse_admin_ids(os.getenv("ADMIN_IDS", "6261937216"))


def money_vnd(value: Any) -> str:
    return f"{safe_int(value, 0):,}".replace(",", ".") + "đ"


async def notify_admins(text: str) -> None:
    if not _telegram_bot() or not ADMIN_IDS:
        return
    for admin_id in ADMIN_IDS:
        try:
            await _telegram_bot().send_message(chat_id=admin_id, text=text, disable_web_page_preview=True)
        except Exception as e:
            logger.warning("notify admin failed admin_id=%s: %s", admin_id, e)


async def notify_delivery_failure(text: str, enabled: bool) -> None:
    if enabled:
        await notify_admins(text)


def kb_after_delivery() -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🔐 Lấy mã 2FA", callback_data="2fa_help"),
            InlineKeyboardButton("📬 Đọc mail", callback_data="mail_help"),
        ]
    ]
    sub: List[InlineKeyboardButton] = []
    if SUPPORT_TELE_LINK:
        sub.append(InlineKeyboardButton("💬 Hỗ trợ", url=SUPPORT_TELE_LINK))
    sub.append(InlineKeyboardButton("⬅️ Menu chính", callback_data="back_main"))
    rows.append(sub)
    return InlineKeyboardMarkup(rows)

ORDER_TTL_SECONDS = min(int(os.getenv("ORDER_TTL_SECONDS", "300")), 300)  # tối đa 5 phút
APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Asia/Ho_Chi_Minh").strip() or "Asia/Ho_Chi_Minh"
LOCAL_TZ = ZoneInfo(APP_TIMEZONE)

def env_bool(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


# If true: only mark PAID/DELIVERED when transferAmount == order.total
CHECK_AMOUNT = os.getenv("CHECK_AMOUNT", "1").strip() not in ("0", "false", "False")
UPDATE_RESERVATIONS_ON_DELIVERY = env_bool("UPDATE_RESERVATIONS_ON_DELIVERY", "0")

# Extract order id from description/content
ORDER_ID_REGEX = os.getenv(
    "ORDER_ID_REGEX",
    r"\bORD\d{14}[A-Z0-9]{4}\b"
).strip()

app = FastAPI(title="SePay Webhook AutoDeliver")
_delivery_worker = None


@app.on_event("startup")
async def start_delivery_worker():
    global _delivery_worker
    _delivery_worker = asyncio.create_task(delivery_retry_worker())


@app.on_event("shutdown")
async def stop_delivery_worker():
    global _delivery_worker
    if _delivery_worker is not None:
        _delivery_worker.cancel()
        try:
            await _delivery_worker
        except asyncio.CancelledError:
            pass
        _delivery_worker = None

tg_bot: Optional[Bot] = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
_delivery_bot: ContextVar[Optional[Bot]] = ContextVar("delivery_bot", default=None)


def _telegram_bot() -> Optional[Bot]:
    # A polling callback must use its own loop's client, not the webhook client.
    return _delivery_bot.get() or tg_bot


def set_telegram_bot(bot: Bot) -> None:
    global tg_bot
    tg_bot = bot

# =========================
# GSheet globals
# =========================
gs_client = None
gs_sheet = None
ws_orders = None
ws_pool = None
ws_res = None
ws_ful = None
_HEADERS_CACHE: Dict[str, Dict[str, int]] = {}

@skip_busy_order
def release_hold_by_order(order_id: str, mark_status: str = "EXPIRED") -> int:
    """
    POOL: HELD + hold_order_id=order_id -> READY (xóa hold fields)
    RESERVATIONS: released_at = now
    ORDERS: status = mark_status
    """
    init_gsheet()
    order, _, _ = get_order_by_id(order_id)
    if order and str(order.get("status") or "").upper() != "PENDING":
        return 0

    # ----- POOL -----
    pool_vals = ws_pool.get_all_values()
    if len(pool_vals) < 2:
        return 0
    ph = normalize_headers(pool_vals[0])

    c_status = ph.get("status")
    c_hold_oid = ph.get("hold_order_id")
    c_hold_at = ph.get("hold_at")
    c_hold_exp = ph.get("hold_expires_at")

    if c_status is None or c_hold_oid is None:
        return 0

    released = 0
    cells: List[Cell] = []
    for i in range(1, len(pool_vals)):
        rownum = i + 1
        row = pool_vals[i]

        hold_oid = (row[c_hold_oid] or "").strip() if c_hold_oid < len(row) else ""
        st = (row[c_status] or "").strip().upper() if c_status < len(row) else ""

        if norm_oid(hold_oid) == norm_oid(order_id) and st == "HELD":
            cells.append(Cell(rownum, c_status + 1, "READY"))
            cells.append(Cell(rownum, c_hold_oid + 1, ""))

            if c_hold_at is not None:
                cells.append(Cell(rownum, c_hold_at + 1, ""))
            if c_hold_exp is not None:
                cells.append(Cell(rownum, c_hold_exp + 1, ""))

            released += 1

    if cells:
        ws_pool.update_cells(cells, value_input_option="USER_ENTERED")

    # ----- RESERVATIONS.released_at -----
    try:
        res_vals = ws_res.get_all_values()
        if len(res_vals) >= 2:
            rh = normalize_headers(res_vals[0])
            c_oid = rh.get("order_id")
            c_rel = rh.get("released_at")
            if c_oid is not None and c_rel is not None:
                res_cells: List[Cell] = []
                nowv = now_str()
                for i in range(1, len(res_vals)):
                    rownum = i + 1
                    row = res_vals[i]
                    oid = (row[c_oid] or "").strip() if c_oid < len(row) else ""
                    if norm_oid(oid) == norm_oid(order_id):
                        res_cells.append(Cell(rownum, c_rel + 1, nowv))
                if res_cells:
                    ws_res.update_cells(res_cells, value_input_option="USER_ENTERED")
    except Exception:
        pass

    order, rownum, _ = get_order_by_id(order_id)
    if order and rownum:
        update_order_cells(rownum, {"status": mark_status})
    return released

def parse_dt(s: str) -> Optional[datetime]:
    try:
        return datetime.strptime((s or "").strip(), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None

def is_expired(created_at: str) -> bool:
    dt = parse_dt(created_at)
    if not dt:
        return False
    return (now_dt() - dt).total_seconds() > ORDER_TTL_SECONDS

def now_dt() -> datetime:
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)

def now_str() -> str:
    return now_dt().strftime("%Y-%m-%d %H:%M:%S")


def verify_sepay_auth(request: Request) -> bool:
    if not SEPAY_API_KEY:
        logger.error("SEPAY_API_KEY not set; rejecting payment webhook")
        return False

    # SePay có thể gửi nhiều dạng header
    auth = (
        request.headers.get("Authorization")
        or request.headers.get("authorization")
        or request.headers.get("x-api-key")
        or ""
    ).strip()

    # Log auth header (masked for security)
    if auth:
        masked = auth[:10] + "***" if len(auth) > 10 else "***"
        logger.info(f"🔐 Auth header received: {masked}")
    else:
        logger.warning("⚠️ No auth header found")
        return False

    # Format: Apikey <KEY>
    if auth.lower().startswith("apikey "):
        key = auth.split(" ", 1)[1].strip()
        is_valid = key == SEPAY_API_KEY
        logger.info(f"🔑 API Key format: Valid={is_valid}")
        return is_valid

    # Trường hợp gửi raw key
    is_valid = auth == SEPAY_API_KEY
    logger.info(f"🔑 Raw key format: Valid={is_valid}")
    return is_valid

# def init_gsheet() -> None:
#     global gs_client, gs_sheet, ws_orders, ws_pool, ws_res, ws_ful

#     if ws_orders and ws_pool and ws_res:
#         return

#     if not GSHEET_ID:
#         raise RuntimeError("Missing GSHEET_ID")
#     if not GSVC_JSON:
#         raise RuntimeError("Missing GSVC_JSON")
#     if not os.path.exists(GSVC_JSON):
#         raise RuntimeError(f"GSVC_JSON not found: {GSVC_JSON}")

#     scopes = [
#         "https://www.googleapis.com/auth/spreadsheets",
#         "https://www.googleapis.com/auth/drive",
#     ]
#     creds = Credentials.from_service_account_file(GSVC_JSON, scopes=scopes)
#     gs_client = gspread.authorize(creds)
#     gs_sheet = gs_client.open_by_key(GSHEET_ID)

#     ws_orders = gs_sheet.worksheet(ORDERS_TAB)
#     ws_pool = gs_sheet.worksheet(POOL_TAB)
#     ws_res = gs_sheet.worksheet(RES_TAB)
#     try:
#         ws_ful = gs_sheet.worksheet(FUL_TAB)
#     except Exception:
#         ws_ful = None

def init_gsheet() -> None:
    global gs_client, gs_sheet, ws_orders, ws_pool, ws_res, ws_ful

    if ws_orders and ws_pool and ws_res:
        return

    from db_storage import get_postgres_spreadsheet, postgres_enabled

    if postgres_enabled():
        gs_client = None
        gs_sheet = get_postgres_spreadsheet()
        ws_orders = gs_sheet.worksheet(ORDERS_TAB)
        ws_pool = gs_sheet.worksheet(POOL_TAB)
        ws_res = gs_sheet.worksheet(RES_TAB)
        ws_ful = gs_sheet.worksheet(FUL_TAB)
        logger.info("PostgreSQL storage initialized for SePay webhook")
        return

    if not GSHEET_ID:
        raise RuntimeError("Missing GSHEET_ID")

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    # --- ĐOẠN CHỐT HẠ ĐỂ CHẠY TRÊN RENDER ĐÂY NÈ NÍ ---
    json_content = os.getenv("GOOGLE_JSON_CONTENT")

    if json_content:
        # Nếu chạy trên Render (Ưu tiên nạp từ biến môi trường)
        try:
            info = json.loads(json_content)
            creds = Credentials.from_service_account_info(info, scopes=scopes)
            # logger.info("✅ Webhook nạp GSheet Creds từ Env Variable") # Nếu có logger thì dùng
        except Exception as e:
            raise RuntimeError(f"Lỗi phân giải GOOGLE_JSON_CONTENT: {e}")
    else:
        # Nếu chạy ở máy nhà (Nạp từ file vật lý)
        if not GSVC_JSON or not os.path.exists(GSVC_JSON):
            raise RuntimeError(f"Không tìm thấy file JSON Google Sheets tại: {GSVC_JSON}")
        creds = Credentials.from_service_account_file(GSVC_JSON, scopes=scopes)
        # logger.info("🏠 Webhook nạp GSheet Creds từ file JSON cục bộ")
    # -----------------------------------------------

    gs_client = gspread.authorize(creds)
    gs_sheet = gs_client.open_by_key(GSHEET_ID)

    ws_orders = gs_sheet.worksheet(ORDERS_TAB)
    ws_pool = gs_sheet.worksheet(POOL_TAB)
    ws_res = gs_sheet.worksheet(RES_TAB)

    try:
        ws_ful = gs_sheet.worksheet(FUL_TAB)
    except Exception:
        ws_ful = None


def normalize_headers(headers: List[str]) -> Dict[str, int]:
    return {str(h).strip().lower(): i for i, h in enumerate(headers)}


def headers_for(ws, cache_key: str) -> Dict[str, int]:
    cached = _HEADERS_CACHE.get(cache_key)
    if cached:
        return cached
    headers = normalize_headers(ws.row_values(1))
    _HEADERS_CACHE[cache_key] = headers
    return headers


def safe_int(v: Any, default: int = 0) -> int:
    try:
        s = str(v).strip().replace(".", "").replace(",", "")
        return int(float(s))
    except Exception:
        return default

def norm_oid(s: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", (s or "").upper())


def extract_order_id(text: str) -> Optional[str]:
    if not text:
        return None
    text_u = (text or "").upper()

    # First try the configured regex on the raw bank content.
    m = re.search(ORDER_ID_REGEX, text_u)
    if m:
        return norm_oid(m.group(0))

    # Some banks split transfer notes, e.g. "ORD20260602 164713MYD2".
    # Normalize all non-alphanumerics away, then look for the canonical id.
    compact = norm_oid(text_u)
    fallback = re.search(r"ORD\d{14}[A-Z0-9]{4}", compact)
    if fallback:
        return fallback.group(0)
    return None


def get_order_by_id(order_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[int], str]:
    init_gsheet()
    values = ws_orders.get_all_values()
    if len(values) < 2:
        return None, None, "ORDERS empty"

    headers = normalize_headers(values[0])
    c_oid = headers.get("order_id")
    if c_oid is None:
        return None, None, "Missing column order_id"

    def get_cell(row: List[str], key: str) -> str:
        c = headers.get(key.lower())
        if c is None or c >= len(row):
            return ""
        return (row[c] or "").strip()

    for i in range(1, len(values)):
        row = values[i]
        oid = (row[c_oid] or "").strip()
        if norm_oid(oid) == norm_oid(order_id):
            data = {
                "order_id": oid,
                "user_id": get_cell(row, "user_id"),
                "stock_code": get_cell(row, "stock_code"),
                "qty": safe_int(get_cell(row, "qty")) or 1,
                "total": safe_int(get_cell(row, "total")),
                "subtotal": safe_int(get_cell(row, "subtotal")),
                "promo_code": get_cell(row, "promo_code"),
                "promo_discount": safe_int(get_cell(row, "promo_discount")),
                "status": get_cell(row, "status"),
                "created_at": get_cell(row, "created_at"),
                "qr_msg_id": get_cell(row, "qr_msg_id"),
                "paid_at": get_cell(row, "paid_at"),
                "tx_id": get_cell(row, "tx_id"),
                "delivered_at": get_cell(row, "delivered_at"),
                "deliver_text": get_cell(row, "deliver_text"),
            }
            return data, (i + 1), ""
    return None, None, "Order not found"

def update_order_cells(rownum: int, updates: Dict[str, Any]) -> None:
    init_gsheet()
    headers = headers_for(ws_orders, "orders")

    cells: List[Cell] = []
    for k, v in updates.items():
        col = headers.get(k.lower())
        if col is None:
            continue
        cells.append(Cell(rownum, col + 1, "" if v is None else str(v)))

    if cells:
        ws_orders.update_cells(cells, value_input_option="USER_ENTERED")


def mark_slot_participant_paid(order_id: str, paid_at: str) -> Optional[Dict[str, str]]:
    init_gsheet()
    try:
        ws = gs_sheet.worksheet(SLOT_PARTICIPANTS_TAB)
    except Exception:
        return None
    values = ws.get_all_values()
    if len(values) < 2:
        return None
    headers = normalize_headers(values[0])
    c_order = headers.get("order_id")
    c_status = headers.get("status")
    c_paid = headers.get("paid_at")
    if c_order is None:
        return None
    cells: List[Cell] = []
    found: Optional[Dict[str, str]] = None
    for i in range(1, len(values)):
        rownum = i + 1
        row = values[i]
        oid = (row[c_order] or "").strip() if c_order < len(row) else ""
        if norm_oid(oid) != norm_oid(order_id):
            continue
        found = {}
        for key, col in headers.items():
            found[key] = row[col].strip() if col < len(row) else ""
        if c_status is not None:
            cells.append(Cell(rownum, c_status + 1, "PAID"))
            found["status"] = "PAID"
        if c_paid is not None:
            cells.append(Cell(rownum, c_paid + 1, paid_at))
            found["paid_at"] = paid_at
        break
    if cells:
        ws.update_cells(cells, value_input_option="USER_ENTERED")
    return found



def pool_take_held_and_mark_sold(order_id: str) -> List[Dict[str, str]]:
    """
    Tìm các item HELD trong POOL có hold_order_id=order_id -> mark SOLD,
    trả về list secrets.
    """
    init_gsheet()
    values = ws_pool.get_all_values()
    if len(values) < 2:
        return []

    h = normalize_headers(values[0])
    c_item = h.get("item_id")
    c_stock = h.get("stock_code")
    c_secret = h.get("secret")
    c_status = h.get("status")
    c_hold_oid = h.get("hold_order_id")
    c_sold_oid = h.get("sold_order_id")
    c_sold_at = h.get("sold_at")

    if c_status is None or c_hold_oid is None or c_secret is None:
        logger.warning("POOL missing required columns")
        return []

    items: List[Dict[str, str]] = []
    cells: List[Cell] = []          # ✅ gom Cell để batch update
    sold_time = now_str()           # ✅ dùng 1 timestamp cho đồng bộ

    for i in range(1, len(values)):
        rownum = i + 1
        row = values[i]

        hold_oid = (row[c_hold_oid] or "").strip() if c_hold_oid < len(row) else ""
        st = (row[c_status] or "").strip().upper() if c_status < len(row) else ""

        if norm_oid(hold_oid) == norm_oid(order_id) and st == "HELD":
            item_id = (row[c_item] or "").strip() if c_item is not None and c_item < len(row) else ""
            stock_code = (row[c_stock] or "").strip() if c_stock is not None and c_stock < len(row) else ""
            if not item_id:
                import bot_shop as shop
                item_id = shop.generated_item_id(stock_code, rownum)
            secret = (row[c_secret] or "").strip() if c_secret < len(row) else ""

            # ✅ THAY vì update_cell nhiều lần -> gom Cell
            cells.append(Cell(rownum, c_status + 1, "SOLD"))
            if c_sold_oid is not None:
                cells.append(Cell(rownum, c_sold_oid + 1, order_id))
            if c_sold_at is not None:
                cells.append(Cell(rownum, c_sold_at + 1, sold_time))

            items.append({"item_id": item_id, "stock_code": stock_code, "secret": secret})

    # ✅ update POOL 1 lần
    if cells:
        ws_pool.update_cells(cells, value_input_option="USER_ENTERED")

    if UPDATE_RESERVATIONS_ON_DELIVERY:
        try:
            res_vals = ws_res.get_all_values()
            if len(res_vals) >= 2:
                rh = normalize_headers(res_vals[0])
                c_oid = rh.get("order_id")
                c_sold = rh.get("sold_at")

                if c_oid is not None and c_sold is not None:
                    res_cells: List[Cell] = []

                    for i in range(1, len(res_vals)):
                        rownum = i + 1
                        row = res_vals[i]
                        oid = (row[c_oid] or "").strip() if c_oid < len(row) else ""
                        if norm_oid(oid) == norm_oid(order_id):
                            res_cells.append(Cell(rownum, c_sold + 1, sold_time))

                    if res_cells:
                        ws_res.update_cells(res_cells, value_input_option="USER_ENTERED")
        except Exception:
            pass

    return items


def append_fulfillment_rows(order_id: str, items: List[Dict[str, str]], delivered_at: str) -> None:
    if not ws_ful:
        return
    h = headers_for(ws_ful, "fulfillments")
    if not h:
        return

    def make_row():
        return [""] * len(h)

    def put(row: List[str], key: str, val: Any):
        c = h.get(key.lower())
        if c is not None:
            row[c] = "" if val is None else str(val)

    existing = {str(item.get("item_id") or item.get("secret") or "")
                for item in get_fulfillment_items(order_id)}
    rows: List[List[str]] = []
    for it in items:
        key = str(it.get("item_id") or it.get("secret") or "")
        if key in existing:
            continue
        existing.add(key)
        row = make_row()
        put(row, "order_id", order_id)
        put(row, "item_id", it.get("item_id", ""))
        put(row, "stock_code", it.get("stock_code", ""))
        put(row, "secret", it.get("secret", ""))
        put(row, "delivered_at", delivered_at)
        rows.append(row)
    if rows:
        ws_ful.append_rows(rows, value_input_option="USER_ENTERED")


def get_fulfillment_items(order_id: str) -> List[Dict[str, str]]:
    if not ws_ful:
        return []
    vals = ws_ful.get_all_values()
    if len(vals) < 2:
        return []
    h = normalize_headers(vals[0])
    c_oid = h.get("order_id")
    if c_oid is None:
        return []

    def get(row: List[str], key: str) -> str:
        c = h.get(key.lower())
        return row[c].strip() if c is not None and c < len(row) else ""

    items: List[Dict[str, str]] = []
    for row in vals[1:]:
        if norm_oid(get(row, "order_id")) != norm_oid(order_id):
            continue
        items.append({
            "item_id": get(row, "item_id"),
            "stock_code": get(row, "stock_code"),
            "secret": get(row, "secret"),
        })
    return items

# Link hỗ trợ (nên lấy từ ENV cho tiện)
SUPPORT_TELE_LINK = os.getenv("SUPPORT_TELE_LINK", "https://t.me/khoivancw").strip()

def kb_support_only() -> InlineKeyboardMarkup:
    row: List[InlineKeyboardButton] = []
    if SUPPORT_TELE_LINK:
        row.append(InlineKeyboardButton("💬 Hỗ trợ", url=SUPPORT_TELE_LINK))
    if not row:
        row.append(InlineKeyboardButton("⬅️ Menu", callback_data="back_main"))
    return InlineKeyboardMarkup([row])

def kb_delivered() -> InlineKeyboardMarkup:
    return kb_after_delivery()


def caption_delivered(order_id: str, stock_code: str, qty: int) -> str:
    return (
        "✅ *THANH TOÁN THÀNH CÔNG*\n\n"
        f"🧾 Mã đơn: `{order_id}`\n"
        f"📦 SP: `{stock_code}`\n"
        f"🔢 SL: *{qty}*\n"
        "🎁 Đã giao hàng tự động.\n\n"
        "📋 Thông tin nhận được đã gửi ở tin nhắn bên dưới để bạn copy.\n"
        "💡 Bấm các nút bên dưới nếu bạn cần lấy mã 2FA hoặc đọc hòm thư lấy OTP."
    )


def delivery_copy_message(order_id: str, stock_code: str, qty: int, delivered_at: str, lines_plain: List[str]) -> str:
    copy_block = "\n".join(lines_plain).strip() or "(trống)"
    return (
        "✅ MUA HÀNG THÀNH CÔNG\n\n"
        f"🧾 Mã đơn: {html_escape(order_id)}\n"
        f"📦 SP: {html_escape(stock_code)}\n"
        f"🔢 SL: {qty}\n"
        f"⏱ Thời gian: {html_escape(delivered_at)}\n\n"
        "📋 COPY ĐƠN VỪA MUA:\n"
        f"<pre>{html_escape(copy_block)}</pre>\n"
        "🔐 Lấy OTP ngay tại bot:\n"
        "1. Chạm giữ khối đơn ở trên rồi Sao chép.\n"
        "2. Dán thẳng vào bot này.\n"
        "3. Bot sẽ tự đọc mail hoặc lấy mã 2FA nếu đơn có dữ liệu phù hợp.\n\n"
        "🔐 Nếu là tài khoản, vui lòng đổi mật khẩu ngay sau khi đăng nhập."
    )


async def gs_call(fn, *args, **kwargs):
    delays = [1, 2, 4, 8, 16, 32, 60]
    last_exc = None
    for attempt, delay in enumerate([0] + delays, start=1):
        if delay:
            await asyncio.sleep(delay)
        try:
            def call_locked():
                with SHEETS_LOCK:
                    return fn(*args, **kwargs)
            return await asyncio.to_thread(call_locked)
        except APIError as exc:
            last_exc = exc
            msg = str(exc)
            if "429" not in msg and "quota exceeded" not in msg.lower():
                raise
            logger.warning(
                "Google Sheets quota hit in %s attempt=%s/%s, retry in %ss: %s",
                getattr(fn, "__name__", "gs_call"),
                attempt,
                len(delays) + 1,
                delay if delay else delays[0],
                msg,
            )
            continue
    raise last_exc


async def edit_text_safe(user_id: int, msg_id: int, text: str, kb: InlineKeyboardMarkup):
    if not _telegram_bot():
        return
    try:
        await _telegram_bot().edit_message_text(
            chat_id=user_id,
            message_id=msg_id,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except Exception:
        pass


async def edit_caption_safe(user_id: int, msg_id: int, caption: str, kb: InlineKeyboardMarkup):
    if not _telegram_bot():
        return
    try:
        await _telegram_bot().edit_message_caption(
            chat_id=user_id,
            message_id=msg_id,
            caption=caption,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=kb,
        )
    except Exception:
        pass


async def edit_checkout_safe(user_id: int, msg_id: int, text: str, kb: InlineKeyboardMarkup):
    # ưu tiên caption, fail thì edit text
    await edit_caption_safe(user_id, msg_id, text, kb)
    await edit_text_safe(user_id, msg_id, text, kb)


async def send_delivery_message(user_id: int, order_id: str, stock_code: str, qty: int, secrets: List[str]) -> bool:
    if not _telegram_bot():
        return False

    # Preserve credentials exactly; the message formatter escapes HTML.
    cleaned = [(s or "").strip() for s in secrets if (s or "").strip()]

    # File txt: mỗi account cách nhau 2 dòng + separator
    lines_plain: List[str] = []
    for i, s in enumerate(cleaned, start=1):
        if i > 1:
            lines_plain.append("")
            lines_plain.append("====================")
            lines_plain.append("")
            lines_plain.append("")   # thêm 1 dòng trống nữa cho thoáng (đủ 2 dòng trống)
        lines_plain.append(f"{i}) {s}")

    delivered_at = now_str()

    content = (
        f"ORDER: {order_id}\n"
        f"PRODUCT: {stock_code}\n"
        f"QTY: {qty}\n"
        f"DELIVERED_AT: {delivered_at}\n"
        "====================\n"
        + "\n".join(lines_plain)
        + "\n"
    )

    direct_text = delivery_copy_message(order_id, stock_code, qty, delivered_at, lines_plain)

    sent_any = False
    try:
        for start in range(0, len(direct_text), 3800):
            chunk = direct_text[start:start + 3800]
            await _telegram_bot().send_message(
                chat_id=user_id,
                text=chunk,
                parse_mode=ParseMode.HTML if len(direct_text) <= 3800 else None,
                reply_markup=kb_after_delivery() if start + 3800 >= len(direct_text) else None,
                disable_web_page_preview=True,
            )
        sent_any = True
    except Exception as e:
        logger.exception("send direct delivery text FAILED (order=%s): %s", order_id, e)

    bio = io.BytesIO(content.encode("utf-8"))
    bio.name = f"{order_id}.txt"
    bio.seek(0)

    # Gửi thêm file .txt làm bản dự phòng, không phụ thuộc vào file để coi là giao thành công.
    try:
        caption_doc = (
            "✅ MUA HÀNG THÀNH CÔNG\n\n"
            f"🧾 Mã đơn: {order_id}\n\n"
            f"📦 SP: {stock_code}\n\n"
            f"🔢 SL: {qty}\n\n\n"
            "📄 File .txt dự phòng, nếu muốn tải/copy toàn bộ.\n\n"
            "🔐 Lấy OTP: copy đơn vừa mua ở tin nhắn trên rồi dán thẳng vào bot.\n\n"
            "🔐 Nếu là tài khoản, vui lòng đổi mật khẩu ngay sau khi đăng nhập.\n\n"
            "❗ Nếu tài khoản lỗi/không đăng nhập được hoặc có vấn đề, hãy bấm Hỗ trợ bên dưới."
)
        await _telegram_bot().send_document(
            chat_id=user_id,
            document=bio,
            caption=caption_doc,
            reply_markup=kb_support_only(),   # <-- thêm nút Hỗ trợ ngay ở tin nhắn file
)
        sent_any = True
    except Exception as e:
        logger.exception("send_document FAILED (order=%s): %s", order_id, e)
    return sent_any

def parse_sepay_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    desc = (payload.get("description") or payload.get("content") or "").strip()
    amount = safe_int(payload.get("transferAmount"), 0)
    # ✅ FIX #1: Cleaner txn_id parsing
    ref = payload.get("referenceCode") or payload.get("id") or ""
    txn_id = str(ref).strip()
    transfer_type = (payload.get("transferType") or "").strip().lower()
    return {"description": desc, "amount": amount, "txn_id": txn_id, "transfer_type": transfer_type}


async def process_payment(payload: Dict[str, Any]) -> None:
    info = parse_sepay_payload(payload)
    order_id = extract_order_id(info["description"])
    if not order_id:
        return
    async with order_lock(order_id):
        # Propagate storage failures so the HTTP endpoint returns a retryable error.
        await _process_payment(payload)


async def _process_payment(payload: Dict[str, Any]) -> None:
    info = parse_sepay_payload(payload)
    amount = info["amount"]
    desc = info["description"]
    txn_id = info["txn_id"]
    transfer_type = info["transfer_type"]

    # chỉ nhận tiền vào
    if transfer_type and transfer_type != "in":
        logger.info("skip transfer_type=%s", transfer_type)
        return

    extracted = extract_order_id(desc)
    if not extracted:
        logger.warning("NO_ORDER_ID | desc=%s | regex=%s", desc[:100], ORDER_ID_REGEX)
        return
    logger.info("ORDER_EXTRACTED | %s", extracted)

    # 1) tim order trong ORDERS truc tiep bang extracted
    order, rownum, err = await gs_call(get_order_by_id, extracted)
    if not order or not rownum:
        raise RuntimeError(f"Payment order not found: {extracted} ({err})")
    logger.info("ORDER_FOUND | rownum=%s | status=%s | total=%s", rownum, order.get("status"), order.get("total"))

    # ✅ canonical_oid: lấy đúng order_id như trong sheet (có thể có '-')
    canonical_oid = (order.get("order_id") or extracted).strip()

    status = (order.get("status") or "PENDING").upper()
    if status == "DELIVERED":
        existing_tx = str(order.get("tx_id") or "").strip()
        if existing_tx == txn_id:
            logger.info("Skip duplicate payment for delivered order=%s", canonical_oid)
        else:
            # Keep duplicate/extra transfer diagnostics without ringing on webhook retries.
            logger.warning("Payment for delivered order=%s tx_id=%s", canonical_oid, txn_id)
        return

    created_at = (order.get("created_at") or "").strip()

    # Nếu webhook ngân hàng tới trễ hơn TTL, vẫn tiếp tục xử lý thanh toán.
    # Nếu item còn HELD thì giao; nếu đã bị trả kho, nhánh POOL_EMPTY bên dưới sẽ báo admin xử lý.
    if status == "PENDING" and created_at and is_expired(created_at):
        logger.warning("PAYMENT_AFTER_TTL | order=%s created_at=%s ttl=%ss", canonical_oid, created_at, ORDER_TTL_SECONDS)

    # ✅ FIX: chặn webhook retry / duplicate, nhưng cho phép retry giao hàng nếu đơn vẫn PAID.
    existing_tx = (order.get("tx_id") or "").strip()
    skip_mark_paid = False
    if existing_tx:
        if norm_oid(existing_tx) == norm_oid(txn_id):
            if status == "PAID":
                logger.info("Retry delivery for PAID order with same tx_id=%s | order=%s", existing_tx, canonical_oid)
                skip_mark_paid = True
            else:
                logger.info("Skip retry: same tx_id=%s | order=%s", existing_tx, canonical_oid)
                return
        else:
            logger.warning(
                "Order already has tx_id=%s but got new txn_id=%s | order=%s",
                existing_tx, txn_id, canonical_oid
            )
            return


    user_id_s = (order.get("user_id") or "").strip()
    qr_msg_id_s = (order.get("qr_msg_id") or "").strip()
    stock_code = (order.get("stock_code") or "").strip()
    qty = int(order.get("qty") or 1)
    total_need = int(order.get("total") or 0)

    if not user_id_s.isdigit():
        logger.warning("Bad user_id in order %s: %s", canonical_oid, user_id_s)
        return
    user_id = int(user_id_s)

    # ✅ Allow overpayment. Only block underpayment below tolerance.
    AMOUNT_TOLERANCE = 500
    if CHECK_AMOUNT and total_need:
        underpaid = total_need - amount
        overpaid = amount - total_need
        if underpaid > AMOUNT_TOLERANCE:
            logger.warning("Amount underpaid for %s: got=%s need=%s diff=%s", canonical_oid, amount, total_need, underpaid)
            # ✅ Background notification - không đợi
            asyncio.create_task(notify_admins(
                "⚠️ Có giao dịch thiếu số tiền\n"
                f"Order: {canonical_oid}\n"
                f"Khách: {user_id}\n"
                f"Stock: {stock_code}\n"
                f"Cần: {money_vnd(total_need)}\n"
                f"Nhận: {money_vnd(amount)}\n"
                f"Thiếu: {money_vnd(underpaid)} (Tolerance: {money_vnd(AMOUNT_TOLERANCE)})\n"
                f"TX: {txn_id}"
            ))
            return
        if overpaid > AMOUNT_TOLERANCE and not skip_mark_paid:
            logger.warning("Amount overpaid for %s: got=%s need=%s diff=%s", canonical_oid, amount, total_need, overpaid)
            asyncio.create_task(notify_admins(
                "ℹ️ Khách chuyển dư, hệ thống vẫn giao hàng\n"
                f"Order: {canonical_oid}\n"
                f"Khách: {user_id}\n"
                f"Stock: {stock_code}\n"
                f"Cần: {money_vnd(total_need)}\n"
                f"Nhận: {money_vnd(amount)}\n"
                f"Dư: {money_vnd(overpaid)}\n"
                f"TX: {txn_id}"
            ))

    # 2) mark PAID (chỉ update rownum)
    paid_at = now_str()
    if not skip_mark_paid:
        logger.info("MARKING_PAID | order=%s | amount=%s | rownum=%s", canonical_oid, amount, rownum)
        await gs_call(update_order_cells, rownum, {"status": "PAID", "paid_at": paid_at, "tx_id": txn_id})
        # ✅ Background notification - không đợi
        asyncio.create_task(notify_admins(
            "💰 Đã nhận thanh toán\n"
            f"Order: {canonical_oid}\n"
            f"Khách: {user_id}\n"
            f"Stock: {stock_code}\n"
            f"SL: {qty}\n"
            f"Số tiền: {money_vnd(amount)}\n"
            f"TX: {txn_id}\n"
            "Đang giao hàng tự động..."
        ))

    await _deliver_paid_order(order, rownum, amount, txn_id, notify_failures=not skip_mark_paid)


async def _deliver_paid_order(order: Dict[str, Any], rownum: int, amount: int, txn_id: str,
                              notify_failures: bool = False) -> None:
    canonical_oid = str(order["order_id"]).strip()
    user_id = int(order["user_id"])
    qr_msg_id_s = str(order.get("qr_msg_id") or "").strip()
    stock_code = str(order.get("stock_code") or "").strip()
    qty = int(order.get("qty") or 1)

    if stock_code.upper().startswith("SLOT"):
        delivered_at = now_str()
        try:
            participant = await gs_call(mark_slot_participant_paid, canonical_oid, delivered_at)
        except Exception as exc:
            logger.warning("mark slot participant skipped order=%s: %s", canonical_oid, exc)
            participant = None
        slot_id = stock_code.split(":", 1)[1] if ":" in stock_code else stock_code
        email = (participant or {}).get("email") or (order.get("deliver_text") or "").replace("slot_email=", "")
        slot_sent_ok = False
        if _telegram_bot():
            try:
                await _telegram_bot().send_message(
                    chat_id=user_id,
                    text=(
                        "✅ Đã ghi nhận thanh toán slot.\n\n"
                        f"Order: {canonical_oid}\n"
                        f"Slot: {slot_id}\n"
                        f"Email: {email}\n\n"
                        "Admin sẽ thêm email của bạn vào slot và liên hệ khi xong."
                    ),
                    reply_markup=kb_after_delivery(),
                    disable_web_page_preview=True,
                )
                slot_sent_ok = True
            except Exception as exc:
                logger.warning("send slot paid message failed order=%s: %s", canonical_oid, exc)
        if not slot_sent_ok:
            await gs_call(update_order_cells, rownum, {
                "status": "PAID",
                "delivered_at": "",
                "deliver_text": order.get("deliver_text") or f"slot_email={email}",
            })
            asyncio.create_task(notify_delivery_failure(
                "⚠️ Slot đã thanh toán nhưng gửi tin cho khách thất bại\n"
                f"Order: {canonical_oid}\n"
                f"Khách: {user_id}\n"
                f"Slot: {slot_id}\n"
                f"Email: {email}\n"
                f"Số tiền: {money_vnd(amount)}\n"
                "Trạng thái giữ PAID để admin kiểm tra."
                , enabled=notify_failures
            ))
            return
        await gs_call(update_order_cells, rownum, {
            "status": "DELIVERED",
            "delivered_at": delivered_at,
            "deliver_text": order.get("deliver_text") or f"slot_email={email}",
        })
        asyncio.create_task(notify_admins(
            "🎟 Slot đã thanh toán\n"
            f"Order: {canonical_oid}\n"
            f"Khách: {user_id}\n"
            f"Slot: {slot_id}\n"
            f"Email: {email}\n"
            f"Số tiền: {money_vnd(amount)}\n"
            f"TX: {txn_id}"
        ))
        return

    # 3) take HELD -> SOLD and get secrets.
    #    If this is a webhook retry after a previous send failure, reuse fulfillment rows.
    items = await gs_call(recover_delivery_items, order)

    secrets = [
        (it.get("secret") or "").strip()
        for it in items
        if (it.get("secret") or "").strip()
    ]

    # ✅ Fix3: không lấy được HELD/secret => KHÔNG DELIVERED
    if len(items) != qty or len(secrets) != qty:
        logger.warning(
            "FIX3: No items/secrets from POOL for order=%s | items=%s | secrets=%s. Keep status=PAID",
            canonical_oid, len(items), len(secrets)
        )
        await gs_call(
            update_order_cells,
            rownum,
            {"status": "PAID", "deliver_text": "(POOL_EMPTY)", "delivered_at": ""},
        )
        # ✅ Background notification - không đợi
        asyncio.create_task(notify_delivery_failure(
            "⚠️ Đơn đã thanh toán nhưng chưa giao được\n"
            f"Order: {canonical_oid}\n"
            f"Khách: {user_id}\n"
            f"Stock: {stock_code}\n"
            f"SL: {qty}\n"
            f"Số tiền: {money_vnd(amount)}\n"
            "Lý do: Không lấy được item HELD/secret từ POOL."
            , enabled=notify_failures
        ))
        return

    delivered_at = now_str()
    deliver_text_plain = "\n".join([f"{i}) {s}" for i, s in enumerate(secrets, start=1)])

    # 4) write fulfillments (optional) - dùng canonical_oid
    try:
        await gs_call(append_fulfillment_rows, canonical_oid, items, delivered_at)
    except Exception:
        logger.exception("Fulfillment backup failed order=%s; POOL remains recoverable", canonical_oid)

    # Persist the complete delivery before contacting Telegram.
    await gs_call(update_order_cells, rownum, {
        "status": "PAID", "deliver_text": deliver_text_plain, "delivered_at": "",
    })

    # 5) send delivery message (gửi file)
    sent_ok = False
    try:
        sent_ok = await send_delivery_message(user_id, canonical_oid, stock_code, qty, secrets)
    except Exception as e:
        logger.exception("send_delivery_message crashed: %s", e)
        sent_ok = False

    if not sent_ok:
        logger.warning("DELIVERY_SEND_FAILED | order=%s user=%s qty=%s", canonical_oid, user_id, qty)
        await gs_call(
            update_order_cells,
            rownum,
            {"status": "PAID", "deliver_text": deliver_text_plain, "delivered_at": ""},
        )
        asyncio.create_task(notify_delivery_failure(
            "⚠️ Đơn đã thanh toán nhưng gửi hàng cho khách thất bại\n"
            f"Order: {canonical_oid}\n"
            f"Khách: {user_id}\n"
            f"Stock: {stock_code}\n"
            f"SL: {qty}\n"
            f"Số tiền: {money_vnd(amount)}\n"
            "Trạng thái giữ PAID để admin kiểm tra/gửi lại."
            , enabled=notify_failures
        ))
        return

    await gs_call(update_order_cells, rownum, {"status": "DELIVERED", "delivered_at": delivered_at, "deliver_text": deliver_text_plain})

    async def promo_after_delivery() -> None:
        try:
            import bot_shop as shop
            promo_code = str(order.get("promo_code") or "").strip()
            if promo_code:
                await shop.gs_call(shop.mark_promo_award_used, user_id, promo_code, canonical_oid)
            awarded_promos = await shop.gs_call(shop.award_promotions_for_user, user_id)
            if _telegram_bot():
                for award in awarded_promos:
                    await _telegram_bot().send_message(
                        chat_id=user_id,
                        text=(
                            "🎁 *Bạn vừa nhận mã khuyến mãi!*\n\n"
                            f"Mã: `{award.get('code')}`\n"
                            f"Giảm: *{shop.fmt_price(shop.normalize_int(award.get('discount_amount') or award.get('discount_percent'), 0))}* cho đơn tiếp theo\n"
                            f"Hạn dùng: `{award.get('expires_at')}`\n\n"
                            "Đơn sau bot sẽ tự áp mã còn hiệu lực cho bạn."
                        ),
                        parse_mode=ParseMode.MARKDOWN,
                    )
        except Exception as exc:
            logger.warning("promo award handling failed order=%s: %s", canonical_oid, exc)

    asyncio.create_task(promo_after_delivery())

    # 7) nếu gửi OK thì xoá QR; nếu không thì chỉ edit lại caption
    if qr_msg_id_s.isdigit() and _telegram_bot():
        if sent_ok:
            try:
                await _telegram_bot().delete_message(chat_id=user_id, message_id=int(qr_msg_id_s))
            except Exception as e:
                logger.warning("delete qr message failed (order=%s, msg_id=%s): %s", canonical_oid, qr_msg_id_s, e)
                try:
                    await edit_checkout_safe(
                        user_id,
                        int(qr_msg_id_s),
                        caption_delivered(canonical_oid, stock_code, qty),
                        kb_delivered(),
                    )
                except Exception:
                    pass
        else:
            try:
                await edit_checkout_safe(
                    user_id,
                    int(qr_msg_id_s),
                    caption_delivered(canonical_oid, stock_code, qty),
                    kb_delivered(),
                )
            except Exception:
                pass

    # ✅ Background notification - không đợi
    asyncio.create_task(notify_admins(
        "✅ Có đơn đã thanh toán và giao tự động\n"
        f"Order: {canonical_oid}\n"
        f"Khách: {user_id}\n"
        f"Stock: {stock_code}\n"
        f"SL: {qty}\n"
        f"Số tiền: {money_vnd(amount)}\n"
        f"TX: {txn_id}\n"
        f"Giao lúc: {delivered_at}"
    ))

    logger.info("DELIVERED ok: %s user=%s qty=%s secrets=%s", canonical_oid, user_id, qty, len(secrets))


def get_sold_items(order_id: str) -> List[Dict[str, str]]:
    init_gsheet()
    values = ws_pool.get_all_values()
    if not values:
        return []
    headers = [str(key).strip().lower() for key in values[0]]
    # gspread.get_all_records() may convert numeric passwords and lose leading zeros.
    rows = [dict(zip(headers, row)) for row in values[1:]]
    return [
        {key: str(row.get(key) or "").strip() for key in ("item_id", "stock_code", "secret")}
        for row in rows
        if str(row.get("status") or "").upper() == "SOLD"
        and norm_oid(str(row.get("sold_order_id") or "")) == norm_oid(order_id)
    ]


def recover_delivery_items(order: Dict[str, Any]) -> List[Dict[str, str]]:
    """Recover only stock already assigned to this order; never take new READY stock."""
    order_id = str(order["order_id"])
    qty = int(order.get("qty") or 1)
    items = get_sold_items(order_id)
    if not items:
        items = get_fulfillment_items(order_id)
    if not items:
        # Older versions could save ORDERS.deliver_text without a fulfillment row.
        lines = str(order.get("deliver_text") or "").strip().splitlines()
        matches = [re.fullmatch(r"\d+\) (.+)", line) for line in lines]
        if len(matches) == qty and all(matches):
            items = [{"item_id": "", "stock_code": str(order.get("stock_code") or ""),
                      "secret": match.group(1)} for match in matches]
    if len(items) < qty:
        items += pool_take_held_and_mark_sold(order_id)
    unique = {}
    for item in items:
        key = item.get("item_id") or item.get("secret")
        unique.setdefault(key, item)
    return list(unique.values())


async def retry_paid_delivery(order_id: str, bot: Optional[Bot] = None) -> bool:
    token = _delivery_bot.set(bot)
    try:
        async with order_lock(order_id):
            order, rownum, _ = await gs_call(get_order_by_id, order_id)
            if not order or not rownum:
                return False
            if str(order.get("status") or "").upper() == "DELIVERED":
                return True
            if str(order.get("status") or "").upper() != "PAID":
                return False
            await _deliver_paid_order(order, rownum, int(order.get("total") or 0), str(order.get("tx_id") or ""))
            updated, _, _ = await gs_call(get_order_by_id, order_id)
            return bool(updated and str(updated.get("status") or "").upper() == "DELIVERED")
    finally:
        _delivery_bot.reset(token)


def paid_order_ids() -> List[str]:
    init_gsheet()
    values = ws_orders.get_all_values()
    if not values:
        return []
    # get_all_records rejects repeated blank headers when stray data expands
    # the used range. Empty columns are not business fields.
    headers = {str(name).strip().lower(): index for index, name in enumerate(values[0])
               if str(name).strip()}
    if "order_id" not in headers or "status" not in headers:
        raise RuntimeError("ORDERS missing order_id/status columns")
    oid_col, status_col = headers["order_id"], headers["status"]
    return [str(row[oid_col]).strip() for row in values[1:]
            if len(row) > max(oid_col, status_col)
            and str(row[status_col]).strip().upper() == "PAID"
            and str(row[oid_col]).strip()]


async def delivery_retry_worker() -> None:
    # PAID orders are the durable queue, restored automatically after restarts.
    interval = max(10, int(os.getenv("DELIVERY_RETRY_SECONDS", "60")))
    retries = {}
    await asyncio.sleep(15)
    while True:
        try:
            order_ids = await gs_call(paid_order_ids)
            retries = {oid: value for oid, value in retries.items() if oid in order_ids}
            for order_id in order_ids:
                failures, next_at = retries.get(order_id, (0, 0))
                if time.monotonic() < next_at:
                    continue
                delivered = False
                try:
                    delivered = await retry_paid_delivery(order_id)
                except Exception:
                    logger.exception("Delivery recovery failed order=%s", order_id)
                if delivered:
                    retries.pop(order_id, None)
                else:
                    delay = min(900, interval * (2 ** min(failures, 5)))
                    retries[order_id] = (failures + 1, time.monotonic() + delay)
        except Exception:
            logger.exception("Unable to scan PAID orders")
        await asyncio.sleep(interval)


def get_all_pending_orders() -> List[Tuple[int, Dict[str, Any]]]:
    """
    Return list of (rownum, order_dict) for PENDING orders.
    rownum is 1-based row number in sheet.
    """
    init_gsheet()
    values = ws_orders.get_all_values()
    if len(values) < 2:
        return []

    headers = normalize_headers(values[0])

    def get_cell(row: List[str], key: str) -> str:
        c = headers.get(key.lower())
        if c is None or c >= len(row):
            return ""
        return (row[c] or "").strip()

    res: List[Tuple[int, Dict[str, Any]]] = []
    for i in range(1, len(values)):
        rownum = i + 1
        row = values[i]
        status = get_cell(row, "status").upper()
        if status != "PENDING":
            continue

        oid = get_cell(row, "order_id")
        if not oid:
            continue

        res.append((rownum, {
            "order_id": oid,
            "status": status,
            "created_at": get_cell(row, "created_at"),
            "user_id": get_cell(row, "user_id"),
            "qr_msg_id": get_cell(row, "qr_msg_id"),
        }))
    return res


async def expire_scan_once() -> Dict[str, Any]:
    expired = 0
    released_total = 0

    pendings = await gs_call(get_all_pending_orders)
    for rownum, order in pendings:
        oid = (order.get("order_id") or "").strip()
        created_at = (order.get("created_at") or "").strip()
        if not oid or not created_at:
            continue

        if not is_expired(created_at):
            continue

        # 1) trả kho (POOL HELD -> READY)
        rel = await gs_call(release_hold_by_order, oid, "EXPIRED")
        released_total += int(rel or 0)

        current, _, _ = await gs_call(get_order_by_id, oid)
        if not current or str(current.get("status") or "").upper() != "EXPIRED":
            continue

        # 3) best-effort xoá QR
        user_id_s = (order.get("user_id") or "").strip()
        qr_msg_id_s = (order.get("qr_msg_id") or "").strip()
        if _telegram_bot() and user_id_s.isdigit() and qr_msg_id_s.isdigit():
            try:
                await _telegram_bot().delete_message(chat_id=int(user_id_s), message_id=int(qr_msg_id_s))
            except Exception:
                pass

        expired += 1

    return {"ok": True, "expired": expired, "released_items": released_total, "ttl_seconds": ORDER_TTL_SECONDS}


@app.post("/jobs/expire")
async def jobs_expire(request: Request):
    # (tuỳ chọn) bảo vệ endpoint bằng API key dùng chung SEPAY_API_KEY
    # nếu bạn muốn tắt bảo vệ thì comment 5 dòng dưới
    if SEPAY_API_KEY:
        key = (request.headers.get("x-api-key") or "").strip()
        if key != SEPAY_API_KEY:
            raise HTTPException(status_code=401, detail="Unauthorized")

    return await expire_scan_once()



@app.post("/webhook/sepay")
async def sepay_webhook(request: Request):
    if not verify_sepay_auth(request):
        raise HTTPException(status_code=401, detail="Unauthorized (bad API key)")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    try:
        await process_payment(payload)
    except Exception as exc:
        logger.exception("Payment webhook failed; request can be retried")
        raise HTTPException(status_code=503, detail="Payment processing temporarily unavailable") from exc
    return {"ok": True}



@app.get("/")
async def root():
    return {
        "ok": True,
        "service": "SePay Webhook AutoDeliver",
        "has_bot_token": bool(BOT_TOKEN),
        "has_gsheet": bool(GSHEET_ID),
        "check_amount": CHECK_AMOUNT,
        "orders_tab": ORDERS_TAB,
        "pool_tab": POOL_TAB,
        "res_tab": RES_TAB,
        "ful_tab": FUL_TAB,
    }
