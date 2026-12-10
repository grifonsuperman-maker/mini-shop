from io import BytesIO
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from shop import create_app


def html(response):
    return response.get_data(as_text=True)


def form_fields(response):
    return dict(re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', html(response)))


def csrf(response):
    return {"csrf": form_fields(response)["csrf"]}


class CartCheckoutTest(unittest.TestCase):
    delivery_phone = "+380000000000"

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data_path = Path(folder.name)
        self.app = create_app({
            "TESTING": True, "DATABASE_URL": "", "DATA_PATH": self.data_path,
            "ADMIN_PASSWORD": "only-for-local-tests", "DEMO": False,
        })
        self.admin = self.app.test_client()
        self.guest = self.app.test_client()
        self.other = self.app.test_client()
        login = csrf(self.admin.get("/admin/login"))
        self.assertEqual(self.admin.post(
            "/admin/login", data={**login, "password": "only-for-local-tests"},
        ).status_code, 303)
        for section, price in [("current", "123"), ("new", "456")]:
            url = f"/admin/products/new?section={section}"
            photo = BytesIO()
            Image.new("RGB", (32, 24), "blue").save(photo, "PNG")
            photo.seek(0)
            fields = {
                **csrf(self.admin.get(url)), "photo": (photo, "dummy.png"), "price": price,
            }
            self.assertIn(self.admin.post(url, data=fields).status_code, (302, 303))

    def sql(self, statement):
        with sqlite3.connect(self.data_path / "shop.sqlite3") as connection:
            return connection.execute(statement).fetchall()

    def add(self, client, *products):
        for product in products:
            fields = csrf(client.get(f"/product/{product}"))
            self.assertEqual(client.post(f"/cart/items/{product}", data={**fields, "action": "add"}).status_code, 303)

    def payload(self, client):
        return {
            **form_fields(client.get("/cart/checkout")), "customer": "Тестовий покупець",
            "contact": self.delivery_phone, "note": "Тестовий коментар",
            "delivery_city": "Дніпро", "delivery_branch": "Відділення № 12", "payment_method": "full",
        }

    def single(self, client, product):
        url = f"/order/{product}"
        fields = {**form_fields(client.get(url)), "customer": "Single test", "contact": "@single_test"}
        self.assertEqual(client.post(url, data=fields).status_code, 303)

    def admin_status(self, target, order_id):
        fields = {**csrf(self.admin.get("/admin/orders")), "status": target}
        self.assertEqual(self.admin.post(f"/admin/orders/{order_id}/status", data=fields).status_code, 303)

    def test_ukrainian_storefront_and_admin(self):
        self.add(self.guest, 1)
        for client, path, copy in [
            (self.guest, "/", "New"),
            (self.guest, "/catalog?view=new", "Додати до кошика"),
            (self.guest, "/product/2", "Закрити фото"),
            (self.guest, "/cart", "Оформити замовлення"),
            (self.guest, "/cart/checkout", "Доставка Новою поштою"),
            (self.guest, "/order/2", "Як із вами зв’язатися?"),
            (self.guest, "/admin/login", "Вхід до адмінпанелі"),
            (self.admin, "/admin", "Додати в «New»"),
            (self.admin, "/admin/orders", "Заявок ще немає"),
            (self.admin, "/admin/products/new?section=new", "Опублікувати"),
            (self.admin, "/admin/appearance", "Зберегти оформлення"),
        ]:
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Content-Language"], "uk")
                self.assertIn('<html lang="uk">', html(response))
                self.assertIn(copy, html(response))
        missing = self.guest.get("/no-such-page")
        self.assertEqual(missing.status_code, 404)
        self.assertIn("Сторінку не знайдено", html(missing))
        unsupported = self.guest.get("/cart/items/1")
        self.assertEqual(unsupported.status_code, 405)
        self.assertIn("POST", unsupported.headers["Allow"])
        self.assertIn("Дія недоступна", html(unsupported))

    def test_localizes_legacy_defaults_without_changing_custom_copy(self):
        with sqlite3.connect(self.data_path / "shop.sqlite3") as connection:
            connection.execute(
                """UPDATE settings SET title = ?, headline = ?, intro = ? WHERE id = 1""",
                ("Крамничка", "Найдите своё.", "Авторський опис магазину"),
            )
        page = html(self.admin.get("/admin/appearance"))
        self.assertIn("Крамничка", page)
        self.assertIn("Знайдіть своє.", page)
        self.assertIn("Авторський опис магазину", page)
        self.assertEqual(self.sql("SELECT headline FROM settings"), [("Найдите своё.",)])

    def test_admin_changes_advance_and_checkout_reconfirms(self):
        self.add(self.guest, 1, 2)
        self.assertIn("Передоплата: 200 ₴", html(self.guest.get("/cart/checkout")))
        stale = {**self.payload(self.guest), "payment_method": "cod"}
        settings = "/admin/payment"
        opened = self.admin.get(settings)
        self.assertIn('value="200,00"', html(opened))
        fields = csrf(opened)
        self.assertEqual(self.admin.post(settings, data={**fields, "cod_advance": "0"}).status_code, 400)
        self.assertEqual(self.other.get(settings).status_code, 303)
        foreign = csrf(self.other.get("/admin/login"))
        self.assertEqual(self.other.post(settings, data={**foreign, "cod_advance": "300"}).status_code, 303)
        self.assertEqual(self.sql("SELECT cod_advance FROM payment_settings"), [(20000,)])
        self.assertEqual(self.admin.post(settings, data={**fields, "cod_advance": "250,50"}).status_code, 303)
        self.assertIn('value="250,50"', html(self.admin.get(settings)))
        rejected = self.guest.post("/cart/checkout", data=stale)
        self.assertEqual(rejected.status_code, 409)
        self.assertIn("Передоплата: 250,50 ₴", html(rejected))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(0,)])
        accepted = self.guest.post("/cart/checkout", data={**stale, **form_fields(rejected)})
        self.assertEqual(accepted.status_code, 303)
        self.assertEqual(self.sql("SELECT upfront_amount FROM cart_order_details"), [(25050,)])
        self.assertEqual(self.admin.post(settings, data={**fields, "cod_advance": "300"}).status_code, 303)
        self.assertIn("Передоплата: 250,50 ₴", html(self.guest.get("/cart/received")))
        create_app(dict(self.app.config))
        self.assertEqual(self.sql("SELECT cod_advance FROM payment_settings"), [(30000,)])

    def test_reserved_catalog_card_has_photo_without_purchase_controls(self):
        self.add(self.guest, 1)
        self.assertEqual(self.guest.post("/cart/checkout", data=self.payload(self.guest)).status_code, 303)
        page = html(self.other.get("/catalog"))
        self.assertIn('id="product-1"', page)
        self.assertIn("Заброньовано", page)
        self.assertNotIn('href="/product/1"', page)
        self.assertNotIn('action="/cart/items/1', page)
        image_url = re.search(r'src="(/media/[^"]+)"', page)[1]
        self.assertEqual(self.other.get(image_url).status_code, 200)
        self.assertEqual(self.other.get("/product/1").status_code, 409)
        self.assertEqual(self.other.post("/cart/items/1", data={
            **csrf(self.other.get("/admin/login")), "action": "add",
        }).status_code, 409)
        [(order_id,)] = self.sql("SELECT id FROM orders")
        self.admin_status("cancelled", order_id)
        self.assertIn('/product/1', html(self.other.get("/catalog")))

    def test_admin_replaces_photo_and_the_catalog_serves_the_new_image(self):
        url = "/admin/products/1"
        old = self.sql("SELECT photo_id FROM products WHERE id=1")[0][0]
        form = self.admin.get(url)
        self.assertIn("Замінити фото", html(form))
        photo = BytesIO()
        Image.new("RGB", (39, 31), "green").save(photo, "PNG")
        photo.seek(0)
        self.assertEqual(self.admin.post(url, data={
            **csrf(form), "photo": (photo, "replacement.png"), "price": "123",
        }).status_code, 303)
        new = self.sql("SELECT photo_id FROM products WHERE id=1")[0][0]
        self.assertNotEqual(old, new)
        page = html(self.guest.get("/catalog"))
        self.assertIn(f'/media/{new}', page)
        self.assertNotIn(f'/media/{old}', page)
        response = self.guest.get(f'/media/{new}')
        self.assertEqual(response.status_code, 200)
        with Image.open(BytesIO(response.data)) as replacement:
            self.assertEqual(replacement.size, (39, 31))

    def test_cart_order_retries_as_one_and_cancel_restores_both(self):
        self.add(self.guest, 1, 2)
        self.assertIn("кількість товарів: 2", html(self.guest.get("/catalog")))
        self.assertIn("Оформити замовлення", html(self.guest.get("/cart")))
        self.assertIn("Разом: 579", html(self.guest.get("/cart/checkout")))
        self.assertEqual(html(self.guest.get("/cart/checkout")).count('name="customer"'), 1)
        fields = self.payload(self.guest)
        for _ in range(2):
            result = self.guest.post("/cart/checkout", data=fields)
            self.assertEqual(result.status_code, 303)
            self.assertEqual(result.location, "/cart/received")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM cart_order_groups"), [(1,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(2,)])
        self.assertIn("Позицій: 2", html(self.guest.get("/cart/received")))
        self.assertIn("Разом: 579", html(self.guest.get("/cart/received")))
        self.assertNotIn(self.delivery_phone, html(self.guest.get("/cart/received")))
        self.assertNotIn("/product/1", html(self.other.get("/catalog")))
        self.assertNotIn("/product/2", html(self.other.get("/catalog?view=new")))
        self.assertIn("Кошик поки порожній", html(self.guest.get("/cart")))
        page = html(self.admin.get("/admin/orders"))
        self.assertEqual(page.count("Замовлення з кошика"), 1)
        self.assertEqual(page.count(self.delivery_phone), 1)
        self.assertIn("579", page)
        self.admin_status("cancelled", 2)
        self.assertIn("/product/1", html(self.other.get("/catalog")))
        self.assertIn("/product/2", html(self.other.get("/catalog?view=new")))
        self.assertEqual(self.sql("SELECT DISTINCT status FROM orders"), [("cancelled",)])

    def test_submit_neither_item_if_other_buyer_reserved_one(self):
        self.add(self.guest, 1, 2)
        fields = self.payload(self.guest)
        self.single(self.other, 2)
        r = self.guest.post("/cart/checkout", data=fields)
        self.assertEqual(r.status_code, 409)
        self.assertNotIn('name="customer"', html(r))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM cart_order_groups"), [(0,)])
        self.assertEqual(self.sql("SELECT status FROM products WHERE id=1"), [("available",)])
        self.assertIn("@single_test", html(self.admin.get("/admin/orders")))
        self.admin_status("cancelled", 1)
        self.assertEqual(self.sql("SELECT status FROM products WHERE id=2"), [("available",)])

    def test_reconfirm_when_price_changed(self):
        self.add(self.guest, 1, 2)
        fields = self.payload(self.guest)
        self.sql("UPDATE products SET price=22000 WHERE id=1")
        r = self.guest.post("/cart/checkout", data=fields)
        self.assertEqual(r.status_code, 409)
        self.assertIn("Разом: 676", html(r))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(0,)])
        refreshed = form_fields(r)
        self.assertEqual(self.guest.post("/cart/checkout", data={**fields, **refreshed}).status_code, 303)

    def test_reconfirm_when_cart_content_changed(self):
        self.add(self.guest, 1)
        fields = self.payload(self.guest)
        self.add(self.guest, 2)
        self.assertEqual(self.guest.post("/cart/checkout", data=fields).status_code, 409)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(0,)])

    def test_admin_completes_together(self):
        self.add(self.guest, 1, 2)
        self.assertEqual(self.guest.post("/cart/checkout", data=self.payload(self.guest)).status_code, 303)
        self.admin_status("confirmed", 1)
        self.admin_status("complete", 2)
        self.assertEqual(self.sql("SELECT DISTINCT status FROM products"), [("sold",)])
        self.assertEqual(self.sql("SELECT DISTINCT status FROM orders"), [("complete",)])

    def test_group_receipt_and_duplicate_submission_stay_with_buyer(self):
        self.add(self.guest, 1)
        data = self.payload(self.guest)
        self.assertEqual(self.guest.post("/cart/checkout", data=data).status_code, 303)
        self.assertEqual(self.other.get("/cart/received").status_code, 302)
        self.add(self.other, 2)
        other_data = self.payload(self.other)
        self.assertEqual(self.other.post(
            "/cart/checkout", data={**other_data, "order_token": data["order_token"]},
        ).status_code, 409)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(1,)])

    def test_nova_poshta_details_and_cash_on_delivery_split(self):
        self.add(self.guest, 1, 2)
        page = html(self.guest.get("/cart/checkout"))
        self.assertIn("Оплатити повністю · 579 ₴", page)
        self.assertIn("Передоплата: 200 ₴. До сплати за товари при отриманні: 379 ₴.", page)
        fields = {**self.payload(self.guest), "payment_method": "cod"}
        self.assertEqual(self.guest.post("/cart/checkout", data=fields).status_code, 303)
        self.assertEqual(self.guest.post("/cart/checkout", data={**fields, "payment_method": "full"}).status_code, 303)
        self.assertEqual(self.sql(
            "SELECT delivery_city, delivery_branch, payment_method, upfront_amount FROM cart_order_details",
        ), [("Дніпро", "Відділення № 12", "cod", 20000)])
        self.assertIn("До сплати за товари при отриманні: 379 ₴", html(self.guest.get("/cart/received")))
        admin = html(self.admin.get("/admin/orders"))
        self.assertIn("Дніпро · Відділення № 12", admin)
        self.assertIn("Післяплата", admin)
        self.assertIn("Залишок до сплати при отриманні", admin)

    def test_small_order_requires_full_payment_and_valid_shipping_fields(self):
        self.add(self.guest, 1)
        page = html(self.guest.get("/cart/checkout"))
        self.assertNotIn('value="cod"', page)
        self.assertIn("Оплатити повністю · 123 ₴", page)
        fields = self.payload(self.guest)
        for invalid in ({"payment_method": "cod"}, {"delivery_branch": ""}, {"contact": "@bad"}):
            self.assertEqual(self.guest.post("/cart/checkout", data={**fields, **invalid}).status_code, 400)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(0,)])
        self.assertEqual(self.guest.post("/cart/checkout", data=fields).status_code, 303)
        self.assertEqual(self.sql("SELECT payment_method, upfront_amount FROM cart_order_details"), [("full", 12300)])
        self.assertIn("До повної сплати: 123 ₴", html(self.guest.get("/cart/received")))

    def test_failure_on_second_item_rolls_back_entire_transaction(self):
        self.add(self.guest, 1, 2)
        fields = self.payload(self.guest)
        self.sql("""CREATE TRIGGER fail_test_line BEFORE INSERT ON orders
                    WHEN NEW.product_id = 1 BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.guest.post("/cart/checkout", data=fields)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM orders"), [(0,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM cart_order_groups"), [(0,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM cart_order_details"), [(0,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM cart_items"), [(2,)])
        self.assertEqual(self.sql("SELECT DISTINCT status FROM products"), [("available",)])

    def test_startup_keeps_existing_single_item_order(self):
        self.single(self.guest, 1)
        self.sql("DROP TABLE cart_order_details")
        self.sql("DROP TABLE cart_order_lines")
        self.sql("DROP TABLE cart_order_groups")
        create_app({
            "TESTING": True, "DATABASE_URL": "", "DATA_PATH": self.data_path,
            "ADMIN_PASSWORD": "only-for-local-tests", "DEMO": False,
        })
        self.assertEqual(self.sql("SELECT customer, status FROM orders"), [("Single test", "new")])
        self.assertIn("@single_test", html(self.admin.get("/admin/orders")))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM cart_order_groups"), [(0,)])


if __name__ == "__main__":
    unittest.main()
