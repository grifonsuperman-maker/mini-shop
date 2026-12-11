import os
import re
import unittest
from unittest.mock import patch

import test_cart_checkout as cart
import telegram_alerts

TOKEN = "123456789:" + "a" * 35
PATH = "/admin/telegram"
CHAT_ID = 9876543210


class TelegramAlertTest(unittest.TestCase):
    add = cart.CartCheckoutTest.add
    payload = cart.CartCheckoutTest.payload
    sql = cart.CartCheckoutTest.sql
    single = cart.CartCheckoutTest.single
    delivery_phone = cart.CartCheckoutTest.delivery_phone

    def setUp(self):
        with patch.dict(os.environ, TELEGRAM_BOT_TOKEN=TOKEN):
            cart.CartCheckoutTest.setUp(self)
        patcher = patch("telegram_alerts.request_bot")
        self.api = patcher.start()
        self.addCleanup(patcher.stop)

    def action(self, action, client=None):
        client = client or self.admin
        url = PATH if client is self.admin else "/admin/login"
        return client.post(PATH, data={**cart.csrf(client.get(url)), "action": action})

    def pair(self):
        self.api.return_value = {"id": 123456789, "username": "test_shop_bot"}
        self.assertEqual(self.action("start").status_code, 303)
        page = cart.html(self.admin.get(PATH))
        code = re.search(r'https://t.me/test_shop_bot\?start=([A-Za-z0-9_-]{32})', page)[1]
        self.assertNotIn(TOKEN, page)
        self.api.return_value = [self.update(code, CHAT_ID, "private")]
        self.assertEqual(self.action("connect").status_code, 303)
        self.assertEqual(self.sql("SELECT chat_id FROM telegram_destination"), [(CHAT_ID,)])
        self.api.reset_mock()

    def update(self, code, chat_id, kind):
        return {"message": {"chat": {"id": chat_id, "type": kind},
                            "from": {"id": chat_id, "is_bot": False},
                            "text": f"/start {code}", "date": 2_000_000_000}}

    def test_admin_only_and_pairing_rejects_non_private_wrong_and_old_messages(self):
        self.assertEqual(self.action("start", self.guest).status_code, 303)
        self.api.assert_not_called()
        self.api.return_value = {"id": 123456789, "username": "test_shop_bot"}
        self.action("start")
        code = re.search(r'\?start=([A-Za-z0-9_-]{32})', cart.html(self.admin.get(PATH)))[1]
        old = self.update(code, CHAT_ID, "private")
        old["message"]["date"] = 1
        self.api.return_value = [old, self.update(code, CHAT_ID, "group"), self.update("wrong", CHAT_ID, "private")]
        self.action("connect")
        self.assertEqual(self.sql("SELECT chat_id FROM telegram_destination"), [])
        self.pair()

    def test_cart_commits_before_one_notification_and_does_not_send_private_fields(self):
        self.pair()
        self.add(self.guest, 1, 2)

        def send(token, method, data):
            self.assertEqual((token, method, data["chat_id"]), (TOKEN, "sendMessage", CHAT_ID))
            self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(2,)])
            self.assertEqual(self.sql("SELECT DISTINCT status FROM products"), [("reserved",)])
            self.assertIn("№2 · 579 ₴", data["text"])
            for private in ("Тестовий покупець", self.delivery_phone, "Дніпро", "Відділення", "коментар"):
                self.assertNotIn(private, data["text"])

        self.api.side_effect = send
        payload = self.payload(self.guest)
        self.assertEqual(self.guest.post("/cart/checkout", data=payload).status_code, 303)
        self.assertEqual(self.guest.post("/cart/checkout", data=payload).status_code, 303)
        self.api.assert_called_once()
        self.assertEqual(self.sql("SELECT result FROM telegram_order_status"), [("sent",)])

    def test_single_order_telegram_failure_does_not_block_checkout(self):
        self.pair()
        self.api.side_effect = telegram_alerts.TelegramUnavailable
        self.single(self.guest, 1)
        self.assertEqual(self.sql("SELECT status FROM products WHERE id = 1"), [("reserved",)])
        self.assertEqual(self.sql("SELECT result FROM telegram_order_status"), [("unknown",)])
        self.assertIn("доставку не підтверджено", cart.html(self.admin.get("/admin/orders")))

    def test_disconnected_checkout_does_not_contact_telegram(self):
        self.pair()
        self.action("disconnect")
        self.single(self.guest, 1)
        self.api.assert_not_called()

    def test_test_message_never_creates_order(self):
        self.pair()
        self.assertEqual(self.action("test").status_code, 303)
        self.api.assert_called_once()
        self.assertIn("Нової заявки немає", self.api.call_args.args[2]["text"])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(0,)])
