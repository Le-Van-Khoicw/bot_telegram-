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
        self.headers = DEFAULT_HEADERS[title]
        self.rows = [[str(record.get(key, "")) for key in self.headers] for record in records]
        self.fail_append = False

    def get_all_values(self):
        return [self.headers[:]] + [row[:] for row in self.rows]

    def get_all_records(self):
        return [dict(zip(self.headers, row)) for row in self.rows]

    def row_values(self, row):
        return self.get_all_values()[row - 1]

    def update_cells(self, cells, **kwargs):
        for cell in cells:
            self.rows[cell.row - 2][cell.col - 1] = str(cell.value)

    def update_cell(self, row, col, value):
        self.rows[row - 2][col - 1] = str(value)

    def append_rows(self, rows, **kwargs):
        if self.fail_append:
            raise OSError("simulated fulfillment write failure")
        self.rows.extend([list(row) for row in rows])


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


if __name__ == "__main__":
    unittest.main()
