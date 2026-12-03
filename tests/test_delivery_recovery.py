"""Offline regression tests: no Telegram, Sheets, or database calls."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ["BOT_TOKEN"] = "123456:offline-test-token"

import bot_shop as shop
import main
import sepay_webhook as payments
from db_storage import DEFAULT_HEADERS
from order_locks import order_lock

OID = "ORD20261202120000ABCD"


class Worksheet:
    def __init__(self, title, records=()):
        self.headers = list(DEFAULT_HEADERS[title])
        self.rows = [[str(record.get(key, "")) for key in self.headers] for record in records]
        self.fail_append = False
        self.last_append_mode = None
        self.last_table_range = None

    @property
    def col_count(self):
        return len(self.headers)

    def add_cols(self, count):
        self.headers.extend([""] * count)
        for row in self.rows:
            row.extend([""] * count)

    def get_all_values(self):
        return [self.headers[:]] + [row[:] for row in self.rows]

    def get_all_records(self):
        return [dict(zip(self.headers, row)) for row in self.rows]

    def row_values(self, row):
        return self.get_all_values()[row - 1]

    def update_cells(self, cells, **kwargs):
        for cell in cells:
            if cell.row == 1:
                self.headers[cell.col - 1] = str(cell.value)
            else:
                self.rows[cell.row - 2][cell.col - 1] = str(cell.value)

    def update_cell(self, row, col, value):
        self.rows[row - 2][col - 1] = str(value)

    def append_rows(self, rows, **kwargs):
        if self.fail_append:
            raise OSError("simulated fulfillment write failure")
        self.rows.extend([list(row) for row in rows])

    def append_row(self, row, **kwargs):
        self.last_append_mode = kwargs.get("value_input_option")
        self.last_table_range = kwargs.get("table_range")
        self.append_rows([row], **kwargs)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.orders = Worksheet("ORDERS", [{
            "order_id": OID, "user_id": "123", "stock_code": "TEST", "qty": 1,
            "total": 10000, "status": "PENDING", "created_at": payments.now_str(),
        }])
        self.pool = Worksheet("POOL", [{
            "item_id": "item-1", "stock_code": "TEST", "secret": "account|password",
            "status": "HELD", "hold_order_id": OID,
            "hold_expires_at": "2020-01-01 00:00:00",
        }])
        self.reservations = Worksheet("RESERVATIONS")
        self.fulfillments = Worksheet("FULFILLMENTS")
        self.original_sender = payments.send_delivery_message
        self.sender = AsyncMock(return_value=True)
        patches = [
            patch.multiple(payments, init_gsheet=lambda: None,
                           ws_orders=self.orders, ws_pool=self.pool,
                           ws_res=self.reservations, ws_ful=self.fulfillments,
                           _HEADERS_CACHE={}, send_delivery_message=self.sender,
                           notify_admins=AsyncMock(), CHECK_AMOUNT=True,
                           UPDATE_RESERVATIONS_ON_DELIVERY=False),
            patch.multiple(shop, init_sheets=lambda: None,
                           _ws_orders=self.orders, _ws_pool=self.pool,
                           _ws_res=self.reservations, _ws_ful=self.fulfillments,
                           award_promotions_for_user=lambda user_id: []),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.payload = {"content": OID, "transferAmount": 10000,
                        "referenceCode": "TX-1", "transferType": "in"}

    def order(self):
        return self.orders.get_all_records()[0]

    def set_order(self, **values):
        for key, value in values.items():
            self.orders.update_cell(2, self.orders.headers.index(key) + 1, value)

    async def test_send_failure_stays_paid_then_recovers_same_stock(self):
        self.sender.return_value = False
        await payments.process_payment(self.payload)
        self.assertEqual(self.order()["status"], "PAID")
        self.assertIn("account|password", self.order()["deliver_text"])
        self.assertEqual(self.pool.get_all_records()[0]["status"], "SOLD")
        self.sender.return_value = True
        self.assertTrue(await payments.retry_paid_delivery(OID))
        self.assertEqual(self.order()["status"], "DELIVERED")
        self.assertEqual(len(self.fulfillments.rows), 1)
        self.assertEqual(self.sender.await_args.args[-1], ["account|password"])

    async def test_restart_after_sold_without_fulfillment_recovers(self):
        self.set_order(status="PAID", tx_id="TX-1")
        payments.pool_take_held_and_mark_sold(OID)
        self.assertEqual(self.fulfillments.rows, [])
        self.assertTrue(await payments.retry_paid_delivery(OID))
        self.assertEqual(self.sender.await_count, 1)

    async def test_missing_fulfillment_table_does_not_lose_delivery(self):
        self.sender.return_value = False
        with patch.object(payments, "ws_ful", None):
            await payments.process_payment(self.payload)
            self.sender.return_value = True
            self.assertTrue(await payments.retry_paid_delivery(OID))

    async def test_failed_fulfillment_write_is_recoverable(self):
        self.fulfillments.fail_append = True
        self.sender.return_value = False
        await payments.process_payment(self.payload)
        self.sender.return_value = True
        self.assertTrue(await payments.retry_paid_delivery(OID))

    async def test_concurrent_webhooks_send_once(self):
        await asyncio.gather(*(payments.process_payment(self.payload) for _ in range(3)))
        self.assertEqual(self.sender.await_count, 1)
        self.assertEqual(len(self.fulfillments.rows), 1)

    async def test_customer_retry_and_webhook_send_once(self):
        self.set_order(status="PAID", tx_id="TX-1")
        await asyncio.gather(payments.process_payment(self.payload), payments.retry_paid_delivery(OID))
        self.assertEqual(self.sender.await_count, 1)

    async def test_expired_hold_for_paid_order_is_not_released(self):
        self.set_order(status="PAID", tx_id="TX-1")
        self.assertEqual(await asyncio.to_thread(shop.release_expired_held_items_from_pool), 0)
        self.assertEqual(self.pool.get_all_records()[0]["status"], "HELD")
        self.assertEqual(self.order()["status"], "PAID")

    async def test_paid_order_cannot_be_cancelled(self):
        self.set_order(status="PAID")
        self.assertEqual(await asyncio.to_thread(shop.release_hold_by_order, OID, "CANCELLED"), 0)
        self.assertEqual(self.order()["status"], "PAID")
        self.assertEqual(self.pool.get_all_records()[0]["status"], "HELD")

    async def test_expiry_skips_order_while_payment_lock_is_held(self):
        async with order_lock(OID):
            self.assertEqual(await asyncio.to_thread(shop.release_hold_by_order, OID, "EXPIRED"), 0)
        self.assertEqual(self.order()["status"], "PENDING")

    async def test_pending_expired_hold_releases_normally(self):
        self.assertEqual(await asyncio.to_thread(shop.release_expired_held_items_from_pool), 1)
        self.assertEqual(self.order()["status"], "EXPIRED")
        self.assertEqual(self.pool.get_all_records()[0]["status"], "READY")

    async def test_late_payment_recorded_without_taking_someone_elses_stock(self):
        shop.release_hold_by_order(OID, "EXPIRED")
        await payments.process_payment(self.payload)
        self.assertEqual(self.order()["status"], "PAID")
        self.assertEqual(self.pool.get_all_records()[0]["status"], "READY")
        self.sender.assert_not_awaited()

    async def test_incomplete_stock_not_marked_delivered(self):
        self.set_order(qty=2)
        await payments.process_payment(self.payload)
        self.assertEqual(self.order()["status"], "PAID")
        self.sender.assert_not_awaited()

    async def test_saved_delivery_recovers_without_pool_or_fulfillments(self):
        self.set_order(status="PAID", deliver_text="1) saved|secret")
        self.pool.rows.clear()
        self.assertTrue(await payments.retry_paid_delivery(OID))
        self.assertEqual(self.sender.await_args.args[-1], ["saved|secret"])

    async def test_storage_failure_propagates_for_webhook_retry(self):
        with patch.object(payments, "get_order_by_id", side_effect=OSError("storage unavailable")):
            with self.assertRaises(OSError):
                await payments.process_payment(self.payload)

    async def test_http_error_is_retryable_not_success(self):
        request = SimpleNamespace(json=AsyncMock(return_value=self.payload))
        with patch.object(main, "verify_sepay_auth", return_value=True), \
             patch.object(main, "process_payment", AsyncMock(side_effect=OSError("storage unavailable"))):
            with self.assertRaises(main.HTTPException) as raised:
                await main.handle_sepay_webhook(request)
            self.assertEqual(raised.exception.status_code, 503)

    async def test_missing_sepay_key_rejected(self):
        with patch.object(payments, "SEPAY_API_KEY", ""):
            self.assertFalse(payments.verify_sepay_auth(SimpleNamespace(headers={})))

    async def test_scanner_finds_persisted_paid_orders(self):
        self.set_order(status="PAID")
        self.assertEqual(payments.paid_order_ids(), [OID])
        await payments.retry_paid_delivery(OID)
        self.assertEqual(payments.paid_order_ids(), [])

    async def test_crash_between_sold_and_delivery_save_recovers(self):
        original_update = payments.update_order_cells

        def fail_delivery_save(rownum, updates):
            if "deliver_text" in updates:
                raise OSError("simulated restart before saving delivery")
            original_update(rownum, updates)

        with patch.object(payments, "update_order_cells", side_effect=fail_delivery_save):
            with self.assertRaises(OSError):
                await payments.process_payment(self.payload)
        self.assertEqual(self.order()["status"], "PAID")
        self.assertEqual(self.pool.get_all_records()[0]["status"], "SOLD")
        self.sender.assert_not_awaited()
        self.assertTrue(await payments.retry_paid_delivery(OID))

    async def test_worker_recovers_paid_order_after_start(self):
        self.set_order(status="PAID")
        calls = []

        async def fake_sleep(seconds):
            calls.append(seconds)
            if len(calls) > 1:
                raise asyncio.CancelledError()

        with patch.object(payments.asyncio, "sleep", side_effect=fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await payments.delivery_retry_worker()
        self.assertEqual(self.order()["status"], "DELIVERED")

    async def test_customer_paid_button_does_not_mark_failed_delivery_as_delivered(self):
        self.set_order(status="PAID")
        query = SimpleNamespace(answer=AsyncMock(), from_user=SimpleNamespace(id=123))
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(payments, "retry_paid_delivery", AsyncMock(return_value=False)):
            await shop.confirm_paid(SimpleNamespace(callback_query=query), context, OID)
        self.assertEqual(self.order()["status"], "PAID")

    async def test_expire_endpoint_does_not_overwrite_paid_order(self):
        self.set_order(status="PAID")
        stale = {**self.order(), "status": "PENDING", "created_at": "2020-01-01 00:00:00"}
        with patch.object(payments, "get_all_pending_orders", return_value=[(2, stale)]):
            await payments.expire_scan_once()
        self.assertEqual(self.order()["status"], "PAID")
        self.assertEqual(self.pool.get_all_records()[0]["status"], "HELD")

    async def test_pending_expire_endpoint_commits_expired(self):
        self.set_order(created_at="2020-01-01 00:00:00")
        result = await payments.expire_scan_once()
        self.assertEqual(result["expired"], 1)
        self.assertEqual(self.order()["status"], "EXPIRED")

    async def test_text_failure_uses_document_fallback(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=OSError("text failed")),
                              send_document=AsyncMock())
        with patch.object(payments, "tg_bot", bot):
            result = await self.original_sender(123, OID, "TEST", 1, ["login|password"])
        self.assertTrue(result)
        self.assertEqual(bot.send_document.await_count, 1)

    async def test_document_failure_still_accepts_complete_text(self):
        bot = SimpleNamespace(send_message=AsyncMock(),
                              send_document=AsyncMock(side_effect=OSError("file failed")))
        with patch.object(payments, "tg_bot", bot):
            result = await self.original_sender(123, OID, "TEST", 1, ["login|password"])
        self.assertTrue(result)

    async def test_both_delivery_methods_failed_returns_false(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=OSError("text failed")),
                              send_document=AsyncMock(side_effect=OSError("file failed")))
        with patch.object(payments, "tg_bot", bot):
            result = await self.original_sender(123, OID, "TEST", 1, ["login|password"])
        self.assertFalse(result)

    async def test_delivery_preserves_password_backticks(self):
        bot = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
        with patch.object(payments, "tg_bot", bot):
            await self.original_sender(123, OID, "TEST", 1, ["login|pass`word"])
        content = bot.send_document.await_args.kwargs["document"].getvalue().decode("utf-8")
        self.assertIn("login|pass`word", content)

    async def test_polling_retry_uses_callback_bot_and_restores_context(self):
        self.set_order(status="PAID")
        bot = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
        default_bot = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
        with patch.object(payments, "tg_bot", default_bot), \
             patch.object(payments, "send_delivery_message", self.original_sender):
            self.assertTrue(await payments.retry_paid_delivery(OID, bot=bot))
            self.assertIs(payments._telegram_bot(), default_bot)
        self.assertEqual(bot.send_document.await_count, 1)
        default_bot.send_document.assert_not_awaited()

    async def test_recovery_preserves_numeric_secret_leading_zeros(self):
        self.set_order(status="PAID")
        self.pool.update_cell(2, self.pool.headers.index("secret") + 1, "000123")
        payments.pool_take_held_and_mark_sold(OID)
        self.assertTrue(await payments.retry_paid_delivery(OID))
        self.assertEqual(self.sender.await_args.args[-1], ["000123"])

    async def test_worker_continues_after_one_order_errors(self):
        calls = []

        async def fake_sleep(seconds):
            calls.append(seconds)
            if len(calls) > 1:
                raise asyncio.CancelledError()

        retry = AsyncMock(side_effect=[OSError("one broken order"), True])
        with patch.object(payments.asyncio, "sleep", side_effect=fake_sleep), \
             patch.object(payments, "paid_order_ids", return_value=[OID, "another-order"]), \
             patch.object(payments, "retry_paid_delivery", retry):
            with self.assertRaises(asyncio.CancelledError):
                await payments.delivery_retry_worker()
        self.assertEqual(retry.await_count, 2)

    async def test_http_waits_for_payment_processing_before_success(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def processing(payload):
            entered.set()
            await release.wait()

        request = SimpleNamespace(json=AsyncMock(return_value=self.payload))
        with patch.object(main, "verify_sepay_auth", return_value=True), \
             patch.object(main, "process_payment", side_effect=processing):
            task = asyncio.create_task(main.handle_sepay_webhook(request))
            try:
                await entered.wait()
                self.assertFalse(task.done())
            finally:
                release.set()
                result = await task
        self.assertEqual(result, {"ok": True})

    async def test_append_verifies_order_and_preserves_timestamp_as_raw(self):
        self.orders.rows.clear()
        row = {"order_id": OID, "user_id": 123, "stock_code": "TEST", "qty": 1,
               "total": 0, "status": "PENDING", "created_at": "2026-12-02 14:45:32"}
        shop.append_order(row)
        shop.append_order(row)
        self.assertEqual(len(self.orders.rows), 1)
        self.assertEqual(self.orders.last_append_mode, "RAW")
        self.assertEqual(self.orders.last_table_range, "A1")
        self.assertEqual(shop.get_order(OID)["created_at"], "2026-12-02 14:45:32")

    async def test_missing_order_id_header_is_rejected_before_append(self):
        self.orders.headers[0] = "wrong_column"
        with self.assertRaisesRegex(RuntimeError, "order_id"):
            shop.append_order({"order_id": OID})
        self.assertEqual(len(self.orders.rows), 1)

    async def test_append_with_blank_header_gap_keeps_column_alignment(self):
        self.orders.headers.insert(2, "")
        self.orders.rows.clear()
        row = {"order_id": OID, "user_id": 123, "stock_code": "TEST", "qty": 1,
               "total": 4000, "created_at": "2026-12-02 14:45:32"}
        shop.append_order(row)
        self.assertEqual(shop.get_order(OID)["stock_code"], "TEST")
        self.assertEqual(shop.get_order(OID)["total"], "4000")

    async def test_unreadable_saved_order_is_not_reported_successful(self):
        self.orders.rows.clear()
        row = {"order_id": OID, "user_id": 123, "stock_code": "TEST", "qty": 1, "total": 4000}
        with patch.object(shop, "get_order", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "could not be verified"):
                shop.append_order(row)

    async def test_invalid_order_schema_does_not_reserve_stock_or_show_qr(self):
        self.orders.headers[0] = "wrong_column"
        bot = SimpleNamespace(send_message=AsyncMock())
        product = {"product_id": "test", "name": "Test", "stock_code": "TEST", "price": 4000}
        with patch.object(shop, "reserve_items_from_pool") as reserve, \
             patch.object(shop, "send_checkout_qr", AsyncMock()) as send:
            result = await shop.checkout_flow(123, product, 1, SimpleNamespace(bot=bot))
        self.assertFalse(result)
        reserve.assert_not_called()
        send.assert_not_awaited()

    async def test_failed_order_save_does_not_show_payment_qr(self):
        bot = SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock())
        product = {"product_id": "test", "name": "Test", "stock_code": "TEST", "price": 4000}
        with patch.object(shop, "stock_count_ready_by_code_cached", return_value={"TEST": 1}), \
             patch.object(shop, "reserve_items_from_pool", return_value=[{"price": 4000}]), \
             patch.object(shop, "append_order", side_effect=OSError("write failed")), \
             patch.object(shop, "release_hold_by_order", return_value=1) as release, \
             patch.object(shop, "fetch_qr_bytes", AsyncMock(return_value=b"png")), \
             patch.object(shop, "send_checkout_qr", AsyncMock()) as send:
            result = await shop.checkout_flow(123, product, 1, SimpleNamespace(bot=bot))
        self.assertFalse(result)
        send.assert_not_awaited()
        release.assert_called_once()

    async def test_bank_payload_with_short_code_still_extracts_full_order(self):
        payload = {"code": "ORD2026120212", "description": f"BankAPINotify ref-{OID}-CHUYEN TIEN",
                   "transferType": "in", "transferAmount": 10000, "id": 321}
        await payments.process_payment(payload)
        self.assertEqual(self.order()["status"], "DELIVERED")

    async def test_successful_checkout_saves_order_before_sending_photo(self):
        self.orders.rows.clear()
        bot = SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock())
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(job_queue=None))
        product = {"product_id": "test", "name": "Test", "stock_code": "TEST", "price": 4000}

        async def send_qr(*args, **kwargs):
            self.assertIsNotNone(shop.get_order(OID))
            self.assertEqual(shop.get_order(OID)["total"], "4000")
            return SimpleNamespace(message_id=42)

        with patch.object(shop, "stock_count_ready_by_code_cached", return_value={"TEST": 1}), \
             patch.object(shop, "reserve_items_from_pool", return_value=[{"price": 4000}]), \
             patch.object(shop, "generate_order_id", return_value=OID), \
             patch.object(shop, "fetch_qr_bytes", AsyncMock(return_value=b"png")), \
             patch.object(shop, "send_checkout_qr", side_effect=send_qr), \
             patch.object(shop, "admin_customer_text", AsyncMock(return_value="customer")), \
             patch.object(shop, "notify_admins", AsyncMock()):
            self.assertTrue(await shop.checkout_flow(123, product, 1, context))
        self.assertEqual(shop.get_order(OID)["qr_msg_id"], "42")

    async def test_automatic_delivery_failures_do_not_repeat_admin_alerts(self):
        self.set_order(status="PAID", tx_id="TX-1")
        self.sender.return_value = False
        for _ in range(3):
            await payments.retry_paid_delivery(OID)
        await asyncio.sleep(0)
        payments.notify_admins.assert_not_awaited()
        self.assertEqual(self.order()["status"], "PAID")

    async def test_pool_empty_retries_do_not_repeat_admin_alerts(self):
        self.set_order(status="PAID", tx_id="TX-1")
        self.pool.rows.clear()
        for _ in range(3):
            await payments.retry_paid_delivery(OID)
        await asyncio.sleep(0)
        payments.notify_admins.assert_not_awaited()

    async def test_duplicate_delivered_webhook_does_not_ring(self):
        self.set_order(status="DELIVERED", tx_id="TX-1")
        for _ in range(3):
            await payments.process_payment(self.payload)
        await asyncio.sleep(0)
        payments.notify_admins.assert_not_awaited()
        self.sender.assert_not_awaited()

    async def test_initial_failure_alerts_once_but_webhook_retries_are_quiet(self):
        self.sender.return_value = False
        await payments.process_payment(self.payload)
        await asyncio.sleep(0)
        initial_alerts = payments.notify_admins.await_count
        self.assertEqual(initial_alerts, 2)  # payment received + delivery failure
        for _ in range(3):
            await payments.process_payment(self.payload)
        await asyncio.sleep(0)
        self.assertEqual(payments.notify_admins.await_count, initial_alerts)

    async def test_order_append_anchors_before_stray_table_on_right(self):
        self.orders.rows.clear()
        self.orders.headers.extend([""] * 490)
        original_append = self.orders.append_row

        def append_like_sheets(row, **kwargs):
            if kwargs.get("table_range") != "A1":
                # Reproduce Sheets selecting a different table far to the right.
                original_append([""] * 490 + row, **kwargs)
            else:
                original_append(row, **kwargs)

        with patch.object(self.orders, "append_row", side_effect=append_like_sheets):
            shop.append_order({"order_id": OID, "user_id": 123, "stock_code": "TEST",
                               "qty": 1, "total": 4000})
        self.assertEqual(self.orders.rows[0][0], OID)
        self.assertEqual(shop.get_order(OID)["total"], "4000")

    async def test_paid_scanner_ignores_many_unnamed_columns(self):
        self.set_order(status="PAID")
        self.orders.headers.extend([""] * 490)
        with patch.object(self.orders, "get_all_records", side_effect=AssertionError("unsafe reader")):
            self.assertEqual(payments.paid_order_ids(), [OID])

    async def test_paid_scanner_does_not_treat_misplaced_order_as_paid(self):
        self.orders.rows.clear()
        self.orders.headers.extend([""] * 490)
        row = [""] * 505
        row[490:496] = [OID, "123", "TEST", "1", "4000", "PAID"]
        self.orders.rows.append(row)
        self.assertEqual(payments.paid_order_ids(), [])

    async def test_postgres_append_accepts_sheet_anchor(self):
        from db_storage import PostgresWorksheet
        worksheet = object.__new__(PostgresWorksheet)
        with patch.object(worksheet, "append_rows") as append:
            worksheet.append_row([OID], value_input_option="RAW", table_range="A1")
        append.assert_called_once_with([[OID]], value_input_option="RAW")


class QrTests(unittest.IsolatedAsyncioTestCase):
    async def test_qr_url_and_displayed_note_use_same_template(self):
        from urllib.parse import parse_qs, urlparse
        with patch.dict(shop.PAYMENT_INFO, {"bank_number": "000123", "bank_code": "MB",
                                           "note_template": "VM-{order_id}"}):
            url = urlparse(shop.build_vietqr_image_url(OID, 4000))
            params = parse_qs(url.query)
            self.assertEqual(url.netloc, "vietqr.app")
            self.assertEqual(params["acc"], ["000123"])
            self.assertEqual(params["amount"], ["4000"])
            self.assertEqual(params["des"], [shop.payment_note(OID)])

    async def test_svg_returned_as_png_is_rejected(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"<svg>" + b"x" * 200
        with patch.object(shop.urllib.request, "urlopen", return_value=response), \
             patch.object(shop.asyncio, "sleep", AsyncMock()):
            self.assertIsNone(await shop.fetch_qr_bytes("https://example.com/qr.png"))

    async def test_real_png_is_accepted(self):
        data = b"\x89PNG\r\n\x1a\n" + b"x" * 200
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = data
        with patch.object(shop.urllib.request, "urlopen", return_value=response):
            self.assertEqual(await shop.fetch_qr_bytes("https://example.com/qr.png"), data)

    async def test_qr_is_uploaded_as_bytes_instead_of_external_url(self):
        bot = SimpleNamespace(send_photo=AsyncMock(return_value=SimpleNamespace(message_id=1)),
                              send_message=AsyncMock())
        await shop.send_checkout_qr(bot, 123, OID, 4000, "Payment", qr_bytes=b"image")
        self.assertEqual(bot.send_photo.await_args.kwargs["photo"].getvalue(), b"image")
        bot.send_message.assert_not_awaited()

    async def test_long_caption_keeps_qr_as_photo(self):
        bot = SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock())
        await shop.send_checkout_qr(bot, 123, OID, 4000, "x" * 2000, qr_bytes=b"image")
        self.assertLess(len(bot.send_photo.await_args.kwargs["caption"]), 1024)
        bot.send_message.assert_not_awaited()

    async def test_markdown_error_retries_photo_with_plain_caption(self):
        from telegram.error import BadRequest
        bot = SimpleNamespace(send_photo=AsyncMock(side_effect=[BadRequest("Can't parse entities"),
                                                               SimpleNamespace(message_id=1)]),
                              send_message=AsyncMock())
        await shop.send_checkout_qr(bot, 123, OID, 4000, "bad *markup", qr_bytes=b"image")
        self.assertEqual(bot.send_photo.await_count, 2)
        self.assertIsNone(bot.send_photo.await_args.kwargs["parse_mode"])
        bot.send_message.assert_not_awaited()

    async def test_provider_failure_keeps_manual_link_as_last_resort(self):
        bot = SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock())
        with patch.object(shop, "fetch_qr_bytes", AsyncMock(return_value=None)):
            await shop.send_checkout_qr(bot, 123, OID, 4000, "Payment")
        bot.send_photo.assert_not_awaited()
        self.assertEqual(bot.send_message.await_count, 1)


if __name__ == "__main__":
    unittest.main()
