import functools
import hashlib
import hmac
import io
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import (
    Flask, abort, flash, g, redirect, render_template, request, session, url_for,
)
from database import Database
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.middleware.proxy_fix import ProxyFix

import telegram_alerts
from werkzeug.security import check_password_hash, generate_password_hash

ROOT = Path(__file__).resolve().parent
PRODUCT_STATES = {
    "available": "На вітрині", "hidden": "Приховано", "reserved": "Заброньовано", "sold": "Продано",
}
ORDER_STATES = {
    "new": "Нове", "confirmed": "Підтверджено", "complete": "Виконано", "cancelled": "Скасовано",
}
ORDER_TRANSITIONS = {
    "new": {"confirmed", "cancelled"},
    "confirmed": {"complete", "cancelled"},
}
LEGACY_NEW_PRODUCT_LIMIT = 8
PRODUCT_SECTIONS = {"current": "Актуально", "new": "New"}
# Translate only the old built-in defaults, never shop-owner copy.
LEGACY_SETTINGS_COPY = {
    "title": ("Мини-магазин", "miniseshka"),
    "headline": ("Найдите своё.", "Знайдіть своє."),
    "intro": (
        "Выберите товар и оставьте заявку. Мы свяжемся с вами, чтобы уточнить оплату и доставку.",
        "Виберіть товар і залиште заявку. Ми зв’яжемося з вами, щоб уточнити оплату й доставку.",
    ),
}
DEMO_PRODUCTS = [
    ("Керамічна чашка", "Посуд", "Керамічна чашка для ранкової кави й чаю.", 480, "mug"),
    ("Ароматична свічка", "Декор", "Свічка в лаконічній скляній банці.", 590, "candle"),
    ("Підлоговий світильник", "Освітлення", "Світильник зі спрямованим світлом для читання.", 1490, "lamp"),
    ("Крісло для відпочинку", "Меблі", "Легке крісло з дерев’яними підлокітниками.", 2890, "chair"),
]


def create_app(config=None):
    app = Flask(__name__)
    production = os.getenv("SHOP_ENV") == "production"
    app.config.update(
        DATA_PATH=Path(os.getenv("SHOP_DATA", ROOT / "instance")),
        DATABASE_URL=os.getenv("DATABASE_URL", ""),
        SECRET_KEY=os.getenv("SESSION_SECRET") or (None if production else secrets.token_hex(32)),
        ADMIN_PASSWORD=os.getenv("ADMIN_PASSWORD", ""),
        TELEGRAM_BOT_TOKEN=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        SESSION_COOKIE_SECURE=production,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_NAME="shop_session",
        MAX_CONTENT_LENGTH=17 * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=128 * 1024,
        MAX_FORM_PARTS=20,
        DEMO=os.getenv("SHOP_DEMO") == "1",
    )
    if config:
        app.config.update(config)
    password = app.config["ADMIN_PASSWORD"]
    if not app.config["SECRET_KEY"] or (production and len(password) < 12):
        raise RuntimeError("Set SESSION_SECRET and an ADMIN_PASSWORD of at least 12 characters.")
    if production:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    database_url = app.config["DATABASE_URL"]
    data_path = Path(app.config["DATA_PATH"])
    if not database_url:
        if production and not (os.getenv("SHOP_DATA") or (config and "DATA_PATH" in config)):
            raise RuntimeError("Set DATABASE_URL or configure SHOP_DATA on a persistent disk.")
        data_path.mkdir(parents=True, exist_ok=True)
    admin_digest = digest(password) if password else ""
    initial_admin_marker = hmac.new(
        app.config["SECRET_KEY"].encode("utf-8"), admin_digest.encode("ascii"), hashlib.sha256,
    ).hexdigest()

    def db():
        if "database" not in g:
            g.database = Database(data_path / "shop.sqlite3", database_url)
        return g.database

    telegram_token = app.config["TELEGRAM_BOT_TOKEN"]
    telegram_bot_id = telegram_alerts.bot_id(telegram_token)

    def telegram_destination(connection):
        if not telegram_bot_id:
            return None
        row = connection.execute(
            "SELECT chat_id FROM telegram_destination WHERE id = 1 AND bot_id = ?",
            (telegram_bot_id,),
        ).fetchone()
        return row["chat_id"] if row else None

    def notify_telegram_order(connection, order_id, total):
        if not telegram_bot_id:
            return
        try:
            chat_id = telegram_destination(connection)
            if not chat_id:
                return
            try:
                telegram_alerts.request_bot(telegram_token, "sendMessage", {
                    "chat_id": chat_id,
                    "text": f"Нова заявка №{order_id} · {money(total)}\nДеталі: «Замовлення» в адмінпанелі.",
                })
                status = "sent"
            except telegram_alerts.TelegramUnavailable:
                status = "unknown"
            with connection.write():
                connection.execute(
                    "INSERT INTO telegram_order_status (order_id, result) VALUES (?, ?)",
                    (order_id, status),
                )
        except Exception:
            # An alarm must never change the result of an already committed checkout.
            app.logger.warning("Could not record Telegram alert outcome")

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop("database", None)
        if connection is not None:
            connection.close()

    with app.app_context():
        connection = db()
        connection.initialize()
        if app.config["DEMO"]:
            with connection.write():
                if not connection.execute("SELECT 1 FROM products LIMIT 1").fetchone():
                    connection.execute(
                        "UPDATE settings SET title = ?, headline = ?, intro = ? WHERE id = 1",
                        ("Лавка", "Речі для затишної оселі",
                         "Посуд, меблі й деталі, якими хочеться себе оточити."),
                    )
                    for name, category, description, price, image in DEMO_PRODUCTS:
                        connection.execute(
                            """INSERT INTO products (name, category, description, price, photo_url, demo)
                               VALUES (?, ?, ?, ?, ?, 1)""",
                            (name, category, description, price * 100, f"/static/demo/{image}.webp"),
                        )

    def settings():
        if "settings" not in g:
            g.settings = dict(db().execute("SELECT * FROM settings WHERE id = 1").fetchone())
            for field_name, (previous, localized) in LEGACY_SETTINGS_COPY.items():
                if g.settings[field_name] == previous:
                    g.settings[field_name] = localized
        return g.settings

    def owner_password_hash(connection):
        row = connection.execute("SELECT password_hash FROM owner_credentials WHERE id = 1").fetchone()
        return row["password_hash"] if row else ""

    def owner_session_marker(stored):
        if not stored:
            return initial_admin_marker
        return hmac.new(
            app.secret_key.encode("utf-8"), f"owner:{stored}".encode("utf-8"), hashlib.sha256,
        ).hexdigest()

    def owner_password_matches(stored, candidate):
        if len(candidate) > 256:
            return False
        if stored:
            return check_password_hash(stored, candidate)
        return bool(admin_digest and secrets.compare_digest(admin_digest, digest(candidate)))

    def admin_active(connection=None):
        marker = session.get("admin")
        if not marker or session.get("admin_until", 0) <= time.time():
            return False
        stored = owner_password_hash(connection if connection is not None else db())
        return bool((stored or admin_digest) and secrets.compare_digest(marker, owner_session_marker(stored)))

    def start_admin_session(stored):
        session.clear()
        session["admin"] = owner_session_marker(stored)
        session["admin_until"] = int(time.time()) + 8 * 60 * 60

    def new_owner_password(current):
        value = request.form.get("password", "")
        if not 12 <= len(value) <= 128 or value.strip() != value:
            raise InputError("Пароль має містити від 12 до 128 символів, без пробілів на початку чи в кінці.")
        if value != request.form.get("password_confirm", ""):
            raise InputError("Паролі не збігаються.")
        if value == current:
            raise InputError("Виберіть інший пароль.")
        return value

    def admin_only(view):
        @functools.wraps(view)
        def guarded(*args, **kwargs):
            if not admin_active():
                return redirect(url_for("login"), code=303)
            return view(*args, **kwargs)
        return guarded

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    @app.before_request
    def check_csrf():
        if request.method == "POST":
            expected = session.get("csrf")
            if not expected or not secrets.compare_digest(
                digest(expected), digest(request.form.get("csrf", ""))
            ):
                abort(400)

    @app.after_request
    def headers(response):
        if response.mimetype == "text/html":
            response.headers["Content-Language"] = "uk"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' https:; style-src 'self'; "
            "script-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.endpoint == "media" and response.status_code in (200, 304):
            response.headers["Cache-Control"] = "private, no-cache"
        elif request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    def photo_for(product):
        if product["photo_id"]:
            return url_for("media", media_id=product["photo_id"])
        return product["photo_url"]

    @app.context_processor
    def context():
        return {
            "shop": settings(), "csrf_token": csrf_token, "photo_for": photo_for,
            "is_admin": admin_active(), "product_states": PRODUCT_STATES,
            "order_states": ORDER_STATES, "demo": app.config["DEMO"],
        }

    @app.template_filter("money")
    def money(value):
        hryvnias, cents = divmod(value, 100)
        amount = f"{hryvnias:,}".replace(",", "\u202f")
        return f"{amount},{cents:02d} ₴" if cents else f"{amount} ₴"

    @app.template_filter("kyiv_time")
    def kyiv_time(value):
        instant = datetime.fromisoformat(value) if isinstance(value, str) else value
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return instant.astimezone(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y, %H:%M")

    @app.get("/healthz")
    def health():
        # Render's periodic check should not keep the database awake.
        return {"status": "ok"}

    @app.get("/")
    def home():
        category = request.args.get("category")
        if category:
            return redirect(url_for("catalog", category=category))
        return render_template("home.html")

    @app.get("/catalog")
    def catalog():
        view = "new" if request.args.get("view") == "new" else None
        category = request.args.get("category", "")
        listed = """SELECT products.*, product_sections.section FROM products
                    LEFT JOIN product_sections ON product_sections.product_id = products.id
                    WHERE products.status IN ('available', 'reserved')"""
        if view == "new":
            scope = f"""WITH listed AS ({listed}),
                       recent_legacy AS (SELECT * FROM listed WHERE section IS NULL
                                        ORDER BY id DESC LIMIT {LEGACY_NEW_PRODUCT_LIMIT}),
                       visible AS (SELECT * FROM listed WHERE section = 'new'
                                   UNION ALL SELECT * FROM recent_legacy)"""
        else:
            scope = f"""WITH visible AS ({listed}
                                        AND (product_sections.section = 'current' OR product_sections.section IS NULL))"""
        query = scope + " SELECT * FROM visible"
        if category:
            products = db().execute(query + " WHERE category = ? ORDER BY id DESC", (category,)).fetchall()
            if not products:
                return redirect(url_for("catalog", view=view))
        else:
            products = db().execute(query + " ORDER BY id DESC").fetchall()
        if app.config["DEMO"] and view is None:
            products.sort(key=lambda item: (item["demo"], item["id"] if item["demo"] else -item["id"]))
        return render_template("catalog.html", products=products, view=view, category=category, saved=cart_product_ids())

    @app.get("/media/<media_id>")
    def media(media_id):
        cached = request.if_none_match.contains_weak(media_id)
        column = "1" if cached else "data"
        image = db().execute(
            f"""SELECT {column} FROM media WHERE id = ? AND (
                   ? OR EXISTS (SELECT 1 FROM settings WHERE logo_id = ? OR background_id = ?)
                   OR EXISTS (SELECT 1 FROM products WHERE photo_id = ? AND status IN ('available', 'reserved'))
               )""",
            (media_id, admin_active(), media_id, media_id, media_id),
        ).fetchone()
        if image is None:
            abort(404)
        response = app.response_class(status=304) if cached else app.response_class(
            image["data"], mimetype="image/webp",
        )
        response.set_etag(media_id)
        return response

    def product_by_id(product_id):
        product = db().execute(
            """SELECT products.*, product_sections.section FROM products
               LEFT JOIN product_sections ON product_sections.product_id = products.id WHERE products.id = ?""",
            (product_id,),
        ).fetchone()
        if product is None:
            abort(404)
        return product

    def order_by_code(code):
        return db().execute("SELECT * FROM orders WHERE code = ?", (code,)).fetchone()

    def cart_key():
        return digest(csrf_token())

    def cart_product_ids():
        if "csrf" not in session:
            return set()
        rows = db().execute("SELECT product_id FROM cart_items WHERE cart_key = ?", (cart_key(),)).fetchall()
        return {row["product_id"] for row in rows}

    @app.get("/product/<int:product_id>")
    def product_photo(product_id):
        product = product_by_id(product_id)
        if product["status"] != "available":
            return render_template("unavailable.html"), 409
        view = "new" if request.args.get("view", product["section"]) == "new" else None
        category = request.args.get("category")
        return render_template(
            "product_photo.html", product=product, in_cart=product_id in cart_product_ids(), view=view, category=category,
        )

    def remove_cart_item(connection, product_id):
        connection.execute(
            "DELETE FROM cart_items WHERE cart_key = ? AND product_id = ?", (cart_key(), product_id),
        )

    def cart_products(connection, key):
        return connection.execute(
            """SELECT products.* FROM cart_items JOIN products ON products.id = cart_items.product_id
               WHERE cart_items.cart_key = ? ORDER BY products.id DESC""",
            (key,),
        ).fetchall()

    @app.get("/cart")
    def cart():
        products = cart_products(db(), cart_key())
        return render_template("cart.html", products=products, total=sum(p["price"] for p in products))

    def current_cod_advance(connection):
        return connection.execute("SELECT cod_advance FROM payment_settings WHERE id = 1").fetchone()["cod_advance"]

    def checkout_snapshot(products, key, cod_advance):
        items = ",".join(f"{product['id']}:{product['price']}" for product in products)
        message = f"cart-checkout:{key}:{cod_advance}:{items}".encode("utf-8")
        return hmac.new(app.secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def render_cart_checkout(products, key, token, cod_advance, status=200):
        return render_template(
            "cart_checkout.html", products=products, order_token=token,
            snapshot=checkout_snapshot(products, key, cod_advance), total=sum(p["price"] for p in products),
            ready=bool(products) and all(p["status"] == "available" for p in products),
            cod_advance=cod_advance,
        ), status

    @app.route("/cart/checkout", methods=["GET", "POST"])
    def cart_checkout():
        connection = db()
        key = cart_key()
        if request.method == "GET":
            products = cart_products(connection, key)
            if not products:
                return redirect(url_for("cart"))
            return render_cart_checkout(products, key, secrets.token_urlsafe(18), current_cod_advance(connection))

        token = request.form.get("order_token", "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{24}", token):
            abort(400)
        alert = None
        with connection.write():
            previous = connection.execute(
                "SELECT cart_key FROM cart_order_groups WHERE code = ?", (token,),
            ).fetchone()
            if previous is not None:
                if not secrets.compare_digest(previous["cart_key"], key):
                    abort(409)
            else:
                products = cart_products(connection, key)
                cod_advance = current_cod_advance(connection)
                if not products or any(p["status"] != "available" for p in products):
                    flash("Кошик змінився. Перевірте наявність товарів перед надсиланням заявки.", "error")
                    return render_cart_checkout(products, key, token, cod_advance, 409)
                submitted = request.form.get("snapshot", "")
                if not re.fullmatch(r"[0-9a-f]{64}", submitted) or not secrets.compare_digest(
                    checkout_snapshot(products, key, cod_advance), submitted,
                ):
                    flash("Кошик, ціна або умови оплати змінилися. Перевірте замовлення й надішліть його ще раз.", "error")
                    return render_cart_checkout(products, key, token, cod_advance, 409)
                try:
                    customer = field("customer", 80, required=True)
                    contact = field("contact", 40, required=True)
                    delivery_city = field("delivery_city", 120, required=True)
                    delivery_branch = field("delivery_branch", 120, required=True)
                    note = field("note", 500)
                    if not re.fullmatch(r"\+?[0-9 ()-]+", contact) or not 7 <= sum(c.isdigit() for c in contact) <= 15:
                        raise InputError("Вкажіть телефон отримувача.")
                    payment_method = request.form.get("payment_method")
                    if payment_method not in {"cod", "full"}:
                        raise InputError("Виберіть спосіб оплати.")
                    total = sum(product["price"] for product in products)
                    if payment_method == "cod" and total <= cod_advance:
                        raise InputError("Для цієї суми виберіть повну оплату.")
                except InputError as error:
                    flash(str(error), "error")
                    return render_cart_checkout(products, key, token, cod_advance, 400)

                connection.execute("INSERT INTO cart_order_groups (code, cart_key) VALUES (?, ?)", (token, key))
                upfront_amount = cod_advance if payment_method == "cod" else total
                connection.execute(
                    """INSERT INTO cart_order_details
                       (group_code, delivery_city, delivery_branch, payment_method, upfront_amount)
                       VALUES (?, ?, ?, ?, ?)""",
                    (token, delivery_city, delivery_branch, payment_method, upfront_amount),
                )
                last_order_id = 0
                for product in products:
                    connection.execute("UPDATE products SET status = 'reserved' WHERE id = ?", (product["id"],))
                    order = connection.execute(
                        """INSERT INTO orders (product_id, product_name, price, customer, contact, note, code)
                           VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                        (product["id"], product["name"], product["price"], customer, contact, note,
                         secrets.token_urlsafe(18)),
                    ).fetchone()
                    last_order_id = max(last_order_id, order["id"])
                    connection.execute(
                        "INSERT INTO cart_order_lines (order_id, group_code) VALUES (?, ?)", (order["id"], token),
                    )
                connection.execute("DELETE FROM cart_items WHERE cart_key = ?", (key,))
                alert = (last_order_id, total)
        if alert:
            notify_telegram_order(connection, *alert)
        session["cart_receipt"] = token
        return redirect(url_for("cart_receipt"), code=303)

    @app.get("/cart/received")
    def cart_receipt():
        orders = db().execute(
            """SELECT orders.id, orders.product_id, orders.product_name, orders.price,
                      cart_order_details.delivery_city, cart_order_details.delivery_branch,
                      cart_order_details.payment_method, cart_order_details.upfront_amount
               FROM orders
               JOIN cart_order_lines ON cart_order_lines.order_id = orders.id
               JOIN cart_order_groups ON cart_order_groups.code = cart_order_lines.group_code
               LEFT JOIN cart_order_details ON cart_order_details.group_code = cart_order_groups.code
               WHERE cart_order_groups.code = ? AND cart_order_groups.cart_key = ?
               ORDER BY orders.id DESC""",
            (session.get("cart_receipt", ""), cart_key()),
        ).fetchall()
        if not orders:
            return redirect(url_for("catalog"))
        return render_template("cart_receipt.html", orders=orders, total=sum(row["price"] for row in orders))

    @app.post("/cart/items/<int:product_id>")
    def change_cart(product_id):
        action = request.form.get("action")
        if action not in {"add", "remove"}:
            abort(400)
        connection = db()
        with connection.write():
            if action == "remove":
                remove_cart_item(connection, product_id)
            else:
                product = product_by_id(product_id)
                if product["status"] != "available":
                    return render_template("unavailable.html"), 409
                connection.execute(
                    "INSERT INTO cart_items (cart_key, product_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                    (cart_key(), product_id),
                )
        if action == "add":
            return_to = request.args.get("return_to")
            view = "new" if request.args.get("view") == "new" else None
            category = request.args.get("category") or None
            if return_to == "catalog":
                target = url_for("catalog", view=view, category=category, _anchor=f"product-{product_id}")
                return redirect(target, code=303)
            if return_to == "photo":
                return redirect(url_for("product_photo", product_id=product_id, view=view, category=category), code=303)
        return redirect(url_for("cart"), code=303)

    def render_checkout(product, order_token, status=200):
        in_cart = db().execute(
            "SELECT 1 FROM cart_items WHERE cart_key = ? AND product_id = ?", (cart_key(), product["id"]),
        ).fetchone() is not None
        return render_template("checkout.html", product=product, order_token=order_token, in_cart=in_cart), status

    @app.route("/order/<int:product_id>", methods=["GET", "POST"])
    def order(product_id):
        token = request.form.get("order_token", "") if request.method == "POST" else secrets.token_urlsafe(18)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{24}", token):
            abort(400)
        previous = order_by_code(token) if request.method == "POST" else None
        if previous and previous["product_id"] == product_id:
            session["receipt"] = token
            return redirect(url_for("receipt"), code=303)
        product = product_by_id(product_id)
        if product["status"] != "available":
            return render_template("unavailable.html"), 409
        if request.method == "POST":
            try:
                customer = field("customer", 80, required=True)
                contact = field("contact", 100, required=True)
                note = field("note", 500)
                if len(contact) < 4:
                    raise InputError("Вкажіть телефон або ім’я користувача в Telegram для зв’язку.")
                connection = db()
                alert = None
                with connection.write():
                    previous = order_by_code(token)
                    if previous is None:
                        current = product_by_id(product_id)
                        if current["status"] != "available":
                            return render_template("unavailable.html"), 409
                        if current["price"] != product["price"] or str(current["price"]) != request.form.get("displayed_price"):
                            flash("Ціна змінилася. Перевірте суму перед надсиланням заявки.", "error")
                            return render_checkout(current, token, 409)
                        connection.execute("UPDATE products SET status = 'reserved' WHERE id = ?", (product_id,))
                        created = connection.execute(
                            """INSERT INTO orders (product_id, product_name, price, customer, contact, note, code)
                               VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                            (product_id, current["name"], current["price"], customer, contact, note, token),
                        ).fetchone()
                        alert = (created["id"], current["price"])
                        remove_cart_item(connection, product_id)
                    elif previous["product_id"] != product_id:
                        abort(409)
                if alert:
                    notify_telegram_order(connection, *alert)
                session["receipt"] = token
                return redirect(url_for("receipt"), code=303)
            except InputError as error:
                flash(str(error), "error")
                return render_checkout(product, token, 400)
        return render_checkout(product, token)

    @app.get("/order/received")
    def receipt():
        order = order_by_code(session.get("receipt", ""))
        if order is None:
            return redirect(url_for("catalog"))
        return render_template("receipt.html", order=order)

    @app.route("/admin/login", methods=["GET", "POST"])
    def login():
        if admin_active():
            return redirect(url_for("admin"))
        if request.method == "POST":
            address = request.remote_addr or "unknown"
            now = int(time.time())
            connection = db()
            with connection.write():
                stored = owner_password_hash(connection)
                connection.execute("DELETE FROM login_limits WHERE until <= ?", (now,))
                limit = connection.execute("SELECT * FROM login_limits WHERE address = ?", (address,)).fetchone()
                if limit and limit["attempts"] >= 8:
                    flash("Забагато спроб. Спробуйте через 15 хвилин.", "error")
                    return render_template("login.html", login_enabled=bool(stored or admin_digest)), 429
                candidate = request.form.get("password", "")
                if owner_password_matches(stored, candidate):
                    connection.execute("DELETE FROM login_limits WHERE address = ?", (address,))
                    start_admin_session(stored)
                    return redirect(url_for("admin"), code=303)
                connection.execute(
                    """INSERT INTO login_limits (address, attempts, until) VALUES (?, 1, ?)
                       ON CONFLICT(address) DO UPDATE SET attempts = attempts + 1""",
                    (address, now + 900),
                )
            flash("Не вдалося увійти. Перевірте пароль.", "error")
            return render_template("login.html", login_enabled=bool(stored or admin_digest)), 401
        return render_template("login.html", login_enabled=bool(admin_digest or owner_password_hash(db())))

    @app.get("/admin/access")
    @admin_only
    def legacy_admin_access():
        return redirect(url_for("change_admin_password"), code=303)

    @app.route("/admin/password", methods=["GET", "POST"])
    @admin_only
    def change_admin_password():
        if request.method == "POST":
            connection = db()
            try:
                with connection.write():
                    if not admin_active(connection):
                        return redirect(url_for("login"), code=303)
                    stored = owner_password_hash(connection)
                    current = request.form.get("current_password", "")
                    if not owner_password_matches(stored, current):
                        raise InputError("Поточний пароль неправильний.")
                    new_hash = generate_password_hash(new_owner_password(current))
                    connection.execute(
                        """INSERT INTO owner_credentials (id, password_hash) VALUES (1, ?)
                           ON CONFLICT (id) DO UPDATE SET password_hash = excluded.password_hash""",
                        (new_hash,),
                    )
            except InputError as error:
                flash(str(error), "error")
                return render_template("admin_password.html"), 400
            start_admin_session(new_hash)
            flash("Пароль змінено.", "success")
            return redirect(url_for("admin"), code=303)
        return render_template("admin_password.html")

    @app.post("/admin/logout")
    @admin_only
    def logout():
        session.clear()
        return redirect(url_for("login"), code=303)

    @app.get("/admin")
    @admin_only
    def admin():
        products = db().execute(
            """SELECT products.*, product_sections.section FROM products
               LEFT JOIN product_sections ON product_sections.product_id = products.id ORDER BY products.id DESC""",
        ).fetchall()
        return render_template("admin_products.html", products=products, sections=PRODUCT_SECTIONS)

    @app.route("/admin/products/<int:product_id>", methods=["GET", "POST"])
    @app.route("/admin/products/new", methods=["GET", "POST"])
    @admin_only
    def edit_product(product_id=None):
        product = product_by_id(product_id) if product_id is not None else None
        section = request.args.get("section", "current")
        if product is None and section not in PRODUCT_SECTIONS:
            abort(404)
        section_label = PRODUCT_SECTIONS.get(section)
        if request.method == "POST":
            try:
                description = field("description", 800)
                price = parse_price(request.form.get("price", ""))
                photo = read_image("photo")
                if product is None and photo is None:
                    raise InputError("Виберіть фото товару.")
                connection = db()
                with connection.write():
                    photo_id = save_image(connection, photo) if photo else None
                    if product is not None:
                        existing = product_by_id(product_id)
                        connection.execute(
                            "UPDATE products SET description = ?, price = ?, photo_id = ?, photo_url = ? WHERE id = ?",
                            (description, price, photo_id or existing["photo_id"],
                             "" if photo_id else existing["photo_url"], product_id),
                        )
                        if photo_id:
                            remove_unused_media(connection, existing["photo_id"])
                    else:
                        added = connection.execute(
                            """INSERT INTO products (name, category, description, price, photo_id)
                               VALUES ('Товар', ?, ?, ?, ?) RETURNING id""",
                            (section_label, description, price, photo_id),
                        ).fetchone()
                        added_id = added["id"]
                        connection.execute("UPDATE products SET name = ? WHERE id = ?", (f"Товар №{added_id}", added_id))
                        connection.execute(
                            "INSERT INTO product_sections (product_id, section) VALUES (?, ?)", (added_id, section),
                        )
                flash(f"Товар додано до розділу «{section_label}»." if product is None else "Товар збережено.", "success")
                return redirect(url_for("admin"), code=303)
            except InputError as error:
                flash(str(error), "error")
                return render_template("product_form.html", product=product, section_label=section_label), 400
        return render_template("product_form.html", product=product, section_label=section_label)

    @app.post("/admin/products/<int:product_id>/visibility")
    @admin_only
    def visibility(product_id):
        target = request.form.get("status")
        if target not in {"available", "hidden"}:
            abort(400)
        connection = db()
        with connection.write():
            current = product_by_id(product_id)
            if current["status"] in {"available", "hidden"}:
                connection.execute("UPDATE products SET status = ? WHERE id = ?", (target, product_id))
                flash("Вітрину оновлено.", "success")
            else:
                flash("Товар уже є в замовленні. Його статус можна змінити в розділі «Замовлення».", "error")
        return redirect(url_for("admin"), code=303)

    @app.route("/admin/telegram", methods=["GET", "POST"])
    @admin_only
    def admin_telegram():
        connection = db()
        pairing = session.get("telegram_pair")
        now = int(time.time())
        if pairing and (pairing["until"] <= now or pairing["bot_id"] != telegram_bot_id):
            session.pop("telegram_pair")
            pairing = None
        if request.method == "POST":
            action = request.form.get("action")
            if not telegram_bot_id or action not in {"start", "connect", "test", "disconnect"}:
                abort(400)
            try:
                if action == "start":
                    bot = telegram_alerts.request_bot(telegram_token, "getMe")
                    if not isinstance(bot, dict) or str(bot.get("id")) != telegram_bot_id:
                        raise telegram_alerts.TelegramUnavailable
                    username = bot.get("username") or ""
                    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                        raise telegram_alerts.TelegramUnavailable
                    session["telegram_pair"] = {
                        "code": secrets.token_urlsafe(24), "username": username,
                        "bot_id": telegram_bot_id, "since": now, "until": now + 600,
                    }
                elif action == "connect":
                    if not pairing:
                        raise InputError("Створіть нове посилання для підключення.")
                    updates = telegram_alerts.request_bot(telegram_token, "getUpdates", {
                        "offset": -100, "limit": 100, "timeout": 0, "allowed_updates": ["message"],
                    })
                    chat_id = telegram_alerts.matching_chat(
                        updates, f'/start {pairing["code"]}', pairing["since"] - 5,
                    )
                    if not chat_id:
                        raise InputError("У Telegram натисніть Start за посиланням, а потім повторіть підтвердження.")
                    with connection.write():
                        if not admin_active(connection):
                            return redirect(url_for("login"), code=303)
                        connection.execute(
                            """INSERT INTO telegram_destination (id, bot_id, chat_id) VALUES (1, ?, ?)
                               ON CONFLICT (id) DO UPDATE SET bot_id = excluded.bot_id, chat_id = excluded.chat_id""",
                            (telegram_bot_id, chat_id),
                        )
                    session.pop("telegram_pair", None)
                    flash("Telegram підключено.", "success")
                elif action == "test":
                    chat_id = telegram_destination(connection)
                    if not chat_id:
                        raise InputError("Спочатку підключіть Telegram.")
                    telegram_alerts.request_bot(telegram_token, "sendMessage", {
                        "chat_id": chat_id, "text": "Тестове сповіщення магазину. Нової заявки немає.",
                    })
                    flash("Тестове повідомлення надіслано.", "success")
                else:
                    with connection.write():
                        connection.execute("DELETE FROM telegram_destination WHERE id = 1")
                    session.pop("telegram_pair", None)
                    flash("Telegram відключено.", "success")
            except telegram_alerts.TelegramUnavailable:
                flash("Не вдалося зв’язатися з Telegram. Перевірте токен та використовуйте окремого бота без вебхука.", "error")
            except InputError as error:
                flash(str(error), "error")
            return redirect(url_for("admin_telegram"), code=303)
        return render_template(
            "admin_telegram.html", bot_configured=bool(telegram_bot_id), pairing=pairing,
            telegram_connected=bool(telegram_destination(connection)),
        )

    @app.get("/admin/orders")
    @admin_only
    def admin_orders():
        rows = db().execute(
            """SELECT orders.*, cart_order_lines.group_code, cart_order_details.delivery_city,
                      cart_order_details.delivery_branch, cart_order_details.payment_method,
                      cart_order_details.upfront_amount, telegram_order_status.result AS telegram_result
               FROM orders
               LEFT JOIN telegram_order_status ON telegram_order_status.order_id = orders.id
               LEFT JOIN cart_order_lines ON cart_order_lines.order_id = orders.id
               LEFT JOIN cart_order_details ON cart_order_details.group_code = cart_order_lines.group_code
               ORDER BY orders.id DESC"""
        ).fetchall()
        orders = []
        groups = {}
        for row in rows:
            code = row["group_code"]
            if code is None:
                orders.append({**dict(row), "items": []})
                continue
            if code not in groups:
                groups[code] = {**dict(row), "items": [], "price": 0}
                orders.append(groups[code])
            groups[code]["items"].append(row)
            groups[code]["price"] += row["price"]
        return render_template("admin_orders.html", orders=orders)

    @app.post("/admin/orders/<int:order_id>/status")
    @admin_only
    def change_order(order_id):
        target = request.form.get("status")
        connection = db()
        with connection.write():
            current = connection.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if current is None:
                abort(404)
            group = connection.execute(
                "SELECT group_code FROM cart_order_lines WHERE order_id = ?", (order_id,),
            ).fetchone()
            rows = [current] if group is None else connection.execute(
                """SELECT orders.* FROM orders JOIN cart_order_lines ON cart_order_lines.order_id = orders.id
                   WHERE cart_order_lines.group_code = ?""", (group["group_code"],),
            ).fetchall()
            if all(target in ORDER_TRANSITIONS.get(row["status"], set()) for row in rows):
                product_status = {"cancelled": "available", "complete": "sold"}.get(target)
                for row in rows:
                    connection.execute("UPDATE orders SET status = ? WHERE id = ?", (target, row["id"]))
                    if product_status:
                        connection.execute(
                            "UPDATE products SET status = ? WHERE id = ? AND status = 'reserved'",
                            (product_status, row["product_id"]),
                        )
                flash("Статус замовлення оновлено.", "success")
            else:
                flash("Це замовлення вже оброблено. Перевірте поточний статус.", "error")
        return redirect(url_for("admin_orders"), code=303)

    @app.route("/admin/payment", methods=["GET", "POST"])
    @admin_only
    def payment_settings():
        connection = db()
        advance = current_cod_advance(connection)
        if request.method == "POST":
            try:
                new_advance = parse_price(request.form.get("cod_advance", ""))
            except InputError:
                flash("Введіть передоплату в гривнях, більшу за нуль, наприклад 200 або 200,50.", "error")
                return render_template("admin_payment.html", advance=advance), 400
            with connection.write():
                connection.execute("UPDATE payment_settings SET cod_advance = ? WHERE id = 1", (new_advance,))
            flash("Передоплату збережено.", "success")
            return redirect(url_for("payment_settings"), code=303)
        return render_template("admin_payment.html", advance=advance)

    @app.route("/admin/appearance", methods=["GET", "POST"])
    @admin_only
    def appearance():
        if request.method == "POST":
            try:
                title = field("title", 40, required=True)
                headline = field("headline", 90, required=True)
                intro = field("intro", 240)
                contact_label = field("contact_label", 28)
                contact_url = https_url("contact_url")
                if bool(contact_label) != bool(contact_url):
                    raise InputError("Вкажіть назву й адресу контактного посилання.")
                logo = read_image("logo", max_side=720)
                background = read_image("background", max_side=2000)
                connection = db()
                with connection.write():
                    old = settings()
                    images = []
                    for name, image in (("logo", logo), ("background", background)):
                        remove = request.form.get(f"remove_{name}") == "1"
                        if image and remove:
                            raise InputError("Для кожного зображення виберіть лише одну дію: завантажити або видалити.")
                        previous = old[f"{name}_id"]
                        images.append(save_image(connection, image) if image else None if remove else previous)
                    connection.execute(
                        """UPDATE settings SET title = ?, headline = ?, intro = ?, contact_label = ?,
                           contact_url = ?, logo_id = ?, background_id = ? WHERE id = 1""",
                        (title, headline, intro, contact_label, contact_url, *images),
                    )
                    for name, current in zip(("logo", "background"), images):
                        previous = old[f"{name}_id"]
                        if previous != current:
                            remove_unused_media(connection, previous)
                flash("Оформлення збережено.", "success")
                return redirect(url_for("appearance"), code=303)
            except InputError as error:
                flash(str(error), "error")
                return render_template("appearance.html"), 400
        return render_template("appearance.html")

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(405)
    @app.errorhandler(409)
    @app.errorhandler(413)
    def error_page(error):
        messages = {
            400: "Оновіть сторінку й спробуйте ще раз.",
            403: "У вас немає доступу до цієї сторінки.",
            404: "Сторінку не знайдено.",
            405: "Дія недоступна на цій сторінці.",
            409: "Не вдалося оновити дані. Відкрийте сторінку ще раз.",
            413: "Файл завеликий. Завантажте зображення розміром до 8 МБ.",
        }
        response = error.get_response()
        response.set_data(render_template("error.html", message=messages[error.code]))
        return response

    @app.errorhandler(500)
    def internal_error(_error):
        # Render without the global context processor: the database might be down.
        return app.jinja_env.get_template("server_error.html").render(), 500

    return app


class InputError(ValueError):
    pass


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def field(name, max_length, required=False):
    value = request.form.get(name, "").strip()
    if len(value) > max_length or (required and not value):
        raise InputError("Перевірте, чи заповнені обов’язкові поля і чи текст не задовгий.")
    return value


def https_url(name):
    value = field(name, 2048)
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme == "https" and parsed.netloc and parsed.hostname
            and parsed.username is None and parsed.password is None
            and not re.search(r"[\s\\\x00-\x1f\x7f]", value)
        ):
            return value
    except ValueError:
        pass
    raise InputError("Посилання має починатися з https:// і містити адресу сайту.")


def parse_price(value):
    normalized = value.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,7}(\.[0-9]{1,2})?", normalized):
        raise InputError("Введіть ціну в гривнях, наприклад 480 або 480,50.")
    whole, _, fraction = normalized.partition(".")
    cents = int(whole) * 100 + int(fraction.ljust(2, "0"))
    if cents <= 0:
        raise InputError("Ціна має бути більшою за нуль.")
    return cents


def read_image(name, max_side=1440):
    upload = request.files.get(name)
    if not upload or not upload.filename:
        return None
    data = upload.stream.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise InputError("Розмір зображення має бути не більшим за 8 МБ.")
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as original:
            if original.width * original.height > 24_000_000:
                raise InputError("Зменште роздільну здатність зображення до 24 мегапікселів.")
            image = ImageOps.exif_transpose(original)
            image.thumbnail((max_side, max_side))
            output = io.BytesIO()
            image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB").save(
                output, "WEBP", quality=84, method=4,
            )
            return output.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise InputError("Завантажте справний файл JPG, PNG або WebP.") from error


def save_image(connection, image):
    media_id = secrets.token_hex(16)
    connection.execute("INSERT INTO media (id, data) VALUES (?, ?)", (media_id, image))
    return media_id


def remove_unused_media(connection, media_id):
    if media_id:
        connection.execute(
            """DELETE FROM media WHERE id = ?
               AND NOT EXISTS (SELECT 1 FROM products WHERE photo_id = ?)
               AND NOT EXISTS (SELECT 1 FROM settings WHERE logo_id = ? OR background_id = ?)""",
            (media_id, media_id, media_id, media_id),
        )
