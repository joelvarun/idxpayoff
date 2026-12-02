-- Demo schema: a small order management backend.
-- Only primary keys are declared, so the advisor starts from an untuned database.

CREATE TABLE regions (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE categories (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE brands (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE customers (
    id        INTEGER PRIMARY KEY,
    region_id INTEGER NOT NULL,
    tier      INTEGER NOT NULL,
    signup_ts INTEGER NOT NULL,
    email     TEXT NOT NULL
);

CREATE TABLE products (
    id          INTEGER PRIMARY KEY,
    category_id INTEGER NOT NULL,
    brand_id    INTEGER NOT NULL,
    price_cents INTEGER NOT NULL,
    name        TEXT NOT NULL
);

CREATE TABLE orders (
    id          INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    placed_ts   INTEGER NOT NULL,
    status      INTEGER NOT NULL,
    total_cents INTEGER NOT NULL
);

CREATE TABLE order_items (
    id         INTEGER PRIMARY KEY,
    order_id   INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    qty        INTEGER NOT NULL,
    unit_cents INTEGER NOT NULL
);

CREATE TABLE events (
    id          INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    kind        INTEGER NOT NULL,
    ts          INTEGER NOT NULL
);
