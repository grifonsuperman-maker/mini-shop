CREATE TABLE IF NOT EXISTS media (
    id TEXT PRIMARY KEY,
    data BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    title TEXT NOT NULL DEFAULT 'miniseshka',
    headline TEXT NOT NULL DEFAULT 'Знайдіть своє.',
    intro TEXT NOT NULL DEFAULT 'Виберіть товар і залиште заявку. Ми зв’яжемося з вами, щоб уточнити оплату й доставку.',
    contact_label TEXT NOT NULL DEFAULT '',
    contact_url TEXT NOT NULL DEFAULT '',
    logo_id TEXT REFERENCES media(id),
    background_id TEXT REFERENCES media(id)
);
INSERT INTO settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- A separate singleton keeps existing shop settings and orders intact.
CREATE TABLE IF NOT EXISTS payment_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cod_advance INTEGER NOT NULL CHECK (cod_advance > 0)
);
INSERT INTO payment_settings (id, cod_advance) VALUES (1, 20000) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS products (
    id INTEGER /* identity */ PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    description TEXT NOT NULL,
    price INTEGER NOT NULL CHECK (price > 0),
    link TEXT NOT NULL DEFAULT '',
    photo_id TEXT REFERENCES media(id),
    photo_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'available'
        CHECK (status IN ('available', 'hidden', 'reserved', 'sold')),
    demo INTEGER NOT NULL DEFAULT 0 CHECK (demo IN (0, 1))
);

CREATE TABLE IF NOT EXISTS product_sections (
    product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
    section TEXT NOT NULL CHECK (section IN ('current', 'new'))
);

CREATE TABLE IF NOT EXISTS cart_items (
    cart_key TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    PRIMARY KEY (cart_key, product_id)
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER /* identity */ PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    product_name TEXT NOT NULL,
    price INTEGER NOT NULL,
    customer TEXT NOT NULL,
    contact TEXT NOT NULL,
    note TEXT NOT NULL,
    code TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new', 'confirmed', 'complete', 'cancelled')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS orders_open_product
    ON orders(product_id) WHERE status IN ('new', 'confirmed');

CREATE TABLE IF NOT EXISTS login_limits (
    address TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL,
    until BIGINT NOT NULL
);

-- Group new cart submissions without rewriting historical single-item orders.
CREATE TABLE IF NOT EXISTS cart_order_groups (
    code TEXT PRIMARY KEY,
    cart_key TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cart_order_lines (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
    group_code TEXT NOT NULL REFERENCES cart_order_groups(code)
);

CREATE INDEX IF NOT EXISTS cart_order_lines_group ON cart_order_lines(group_code);

CREATE TABLE IF NOT EXISTS cart_order_details (
    group_code TEXT PRIMARY KEY REFERENCES cart_order_groups(code) ON DELETE CASCADE,
    delivery_city TEXT NOT NULL,
    delivery_branch TEXT NOT NULL,
    payment_method TEXT NOT NULL CHECK (payment_method IN ('cod', 'full')),
    upfront_amount INTEGER NOT NULL CHECK (upfront_amount > 0)
);

-- Once the owner changes the password, this hash supersedes the bootstrap password.
CREATE TABLE IF NOT EXISTS owner_credentials (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    password_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_destination (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    bot_id TEXT NOT NULL,
    chat_id BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_order_status (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
    result TEXT NOT NULL CHECK (result IN ('sent', 'unknown'))
);
