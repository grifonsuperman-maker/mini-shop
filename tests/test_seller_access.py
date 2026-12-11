from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from shop import create_app, digest
from test_cart_checkout import csrf, html


OWNER = "owner-only-test-password"
SELLER = "seller-only-test-password"
CHANGED = "new-password-for-seller"


class SellerAccessTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.app = create_app({
            "TESTING": True, "DATABASE_URL": "", "DATA_PATH": self.path,
            "ADMIN_PASSWORD": OWNER, "DEMO": False,
        })
        self.owner = self.app.test_client()
        self.seller = self.app.test_client()
        self.guest = self.app.test_client()
        self.assertEqual(self.login(self.owner, OWNER).status_code, 303)

    @staticmethod
    def login(client, password):
        return client.post("/admin/login", data={
            **csrf(client.get("/admin/login")), "password": password,
        })

    def invite(self):
        response = self.owner.post("/admin/access", data=csrf(self.owner.get("/admin/access")))
        setup = html(response)
        return re.search(r'/admin/setup#([a-zA-Z0-9_-]{43})', setup)[1]

    @staticmethod
    def setup(client, token, password=SELLER, confirmation=None):
        return client.post("/admin/setup", data={
            **csrf(client.get("/admin/setup")), "invite": token,
            "password": password, "password_confirm": password if confirmation is None else confirmation,
        })

    def test_private_invitation_is_required(self):
        self.assertEqual(self.login(self.guest, "1111").status_code, 401)
        self.assertEqual(self.setup(self.guest, "A" * 43).status_code, 400)
        self.assertEqual(self.setup(self.guest, "").status_code, 400)
        self.assertEqual(self.guest.get("/admin/access").status_code, 303)
        self.assertEqual(self.guest.get("/admin").status_code, 303)

    def test_one_use_invite_role_and_independent_owner_login(self):
        token = self.invite()
        self.assertNotIn('name="pin"', html(self.seller.get("/admin/setup")))
        self.assertEqual(self.setup(self.seller, token, password="1111").status_code, 400)
        self.assertEqual(self.setup(self.seller, token, password=OWNER).status_code, 400)
        self.assertEqual(self.setup(self.seller, token, confirmation="other").status_code, 400)
        self.assertEqual(self.setup(self.seller, token).status_code, 303)
        self.assertEqual(self.seller.get("/admin").status_code, 200)
        self.assertEqual(self.seller.get("/admin/payment").status_code, 200)
        self.assertEqual(self.seller.get("/admin/access").status_code, 403)
        own_fields = csrf(self.seller.get("/admin/password"))
        self.assertEqual(self.seller.post("/admin/access", data=own_fields).status_code, 403)
        self.assertEqual(self.setup(self.guest, token).status_code, 400)
        self.assertEqual(self.login(self.guest, SELLER).status_code, 303)
        self.assertEqual(self.owner.get("/admin/access").status_code, 200)
        with sqlite3.connect(self.path / "shop.sqlite3") as connection:
            password_hash, invite_hash, until = connection.execute(
                "SELECT password_hash, invite_hash, invite_until FROM seller_access"
            ).fetchone()
        self.assertTrue(password_hash.startswith("scrypt:"))
        self.assertNotIn(SELLER, password_hash)
        self.assertEqual((invite_hash, until), ("", 0))

    def test_old_pin_link_cannot_set_password(self):
        token = self.invite()
        with sqlite3.connect(self.path / "shop.sqlite3") as connection:
            connection.execute("UPDATE seller_access SET invite_hash = ?", (digest(token),))
        self.assertEqual(self.setup(self.seller, token).status_code, 400)
        self.assertEqual(self.setup(self.seller, self.invite()).status_code, 303)

    def test_expiration_and_replacement(self):
        first = self.invite()
        second = self.invite()
        self.assertEqual(self.setup(self.seller, first).status_code, 400)
        with sqlite3.connect(self.path / "shop.sqlite3") as connection:
            connection.execute("UPDATE seller_access SET invite_until = 1")
        self.assertEqual(self.setup(self.seller, second).status_code, 400)
        self.assertEqual(self.setup(self.seller, self.invite()).status_code, 303)

    def test_seller_changes_password_and_previous_sessions_are_revoked(self):
        self.assertEqual(self.setup(self.seller, self.invite()).status_code, 303)
        self.assertEqual(self.login(self.guest, SELLER).status_code, 303)
        form = self.seller.get("/admin/password")
        fields = {**csrf(form), "password": CHANGED, "password_confirm": CHANGED}
        self.assertEqual(self.seller.post("/admin/password", data={
            **fields, "current_password": "wrong",
        }).status_code, 400)
        self.assertEqual(self.seller.post("/admin/password", data={
            **fields, "current_password": SELLER,
        }).status_code, 303)
        self.assertEqual(self.seller.get("/admin").status_code, 200)
        self.assertEqual(self.guest.get("/admin").status_code, 303)
        self.assertEqual(self.login(self.guest, SELLER).status_code, 401)
        self.assertEqual(self.login(self.guest, CHANGED).status_code, 303)
        self.assertEqual(self.owner.get("/admin").status_code, 200)
