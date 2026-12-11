from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from werkzeug.security import check_password_hash, generate_password_hash
from shop import create_app
from test_cart_checkout import csrf, html


INITIAL = "initial-owner-test-password"
PERSONAL = "новий пароль власника 123"
NEXT = "another-owner-test-password"


class AdminPasswordTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.app = self.make_app()
        self.owner = self.app.test_client()
        self.guest = self.app.test_client()
        self.assertEqual(self.login(self.owner, INITIAL).status_code, 303)

    def make_app(self, bootstrap=INITIAL):
        return create_app({
            "TESTING": True, "DATABASE_URL": "", "DATA_PATH": self.path,
            "ADMIN_PASSWORD": bootstrap, "DEMO": False,
        })

    @staticmethod
    def login(client, password):
        return client.post("/admin/login", data={
            **csrf(client.get("/admin/login")), "password": password,
        })

    @staticmethod
    def change(client, current=INITIAL, password=PERSONAL, confirmation=None):
        return client.post("/admin/password", data={
            **csrf(client.get("/admin/password")), "current_password": current,
            "password": password, "password_confirm": password if confirmation is None else confirmation,
        })

    def test_only_password_change_is_present_in_admin(self):
        self.assertEqual(self.guest.get("/admin/password").status_code, 303)
        r = self.guest.post("/admin/password", data=csrf(self.guest.get("/admin/login")))
        self.assertEqual(r.status_code, 303)
        admin = html(self.owner.get("/admin"))
        self.assertIn("Змінити пароль", admin)
        self.assertNotIn('href="/admin/access"', admin)
        self.assertEqual(self.owner.get("/admin/access").headers["Location"], "/admin/password")
        self.assertEqual(self.guest.get("/admin/setup").status_code, 404)
        self.assertEqual(self.owner.post("/admin/access", data=csrf(self.owner.get("/admin"))).status_code, 405)
        self.assertEqual(self.guest.get("/").status_code, 200)

    def test_rejects_wrong_current_short_same_and_mismatched_passwords(self):
        self.assertEqual(self.change(self.owner, current="not-correct").status_code, 400)
        self.assertEqual(self.change(self.owner, password="1111").status_code, 400)
        self.assertEqual(self.change(self.owner, password=INITIAL).status_code, 400)
        self.assertEqual(self.change(self.owner, confirmation="mismatch").status_code, 400)
        self.assertEqual(self.login(self.guest, INITIAL).status_code, 303)

    def test_change_supersedes_bootstrap_and_revokes_other_sessions(self):
        self.assertEqual(self.login(self.guest, INITIAL).status_code, 303)
        self.assertEqual(self.change(self.owner).status_code, 303)
        self.assertEqual(self.owner.get("/admin").status_code, 200)
        self.assertEqual(self.guest.get("/admin").status_code, 303)
        self.assertEqual(self.login(self.guest, INITIAL).status_code, 401)
        self.assertEqual(self.login(self.guest, PERSONAL).status_code, 303)
        self.assertEqual(self.change(self.owner, current=PERSONAL, password=NEXT).status_code, 303)
        self.assertEqual(self.guest.get("/admin").status_code, 303)
        with sqlite3.connect(self.path / "shop.sqlite3") as connection:
            stored, = connection.execute("SELECT password_hash FROM owner_credentials").fetchone()
        self.assertTrue(stored.startswith("scrypt:"))
        self.assertTrue(check_password_hash(stored, NEXT))

    def test_personal_password_survives_reload_and_env_change(self):
        self.assertEqual(self.change(self.owner).status_code, 303)
        restarted = self.make_app(bootstrap="different-render-password").test_client()
        self.assertEqual(self.login(restarted, "different-render-password").status_code, 401)
        self.assertEqual(self.login(restarted, INITIAL).status_code, 401)
        self.assertEqual(self.login(restarted, PERSONAL).status_code, 303)

    def test_preexisting_seller_credentials_and_sessions_do_not_allow_login(self):
        old_password = "legacy-seller-test-password"
        with sqlite3.connect(self.path / "shop.sqlite3") as connection:
            connection.execute("CREATE TABLE seller_access (id INTEGER PRIMARY KEY, password_hash TEXT)")
            connection.execute("INSERT INTO seller_access VALUES (1, ?)", (generate_password_hash(old_password),))
        self.assertEqual(self.login(self.guest, old_password).status_code, 401)
        with self.guest.session_transaction() as session:
            session["seller"] = "old-seller-session"
            session["admin_until"] = 4_000_000_000
        self.assertEqual(self.guest.get("/admin").status_code, 303)
        self.assertEqual(self.owner.get("/admin").status_code, 200)
