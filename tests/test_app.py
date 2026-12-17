"""Автотесты GameStore. Запуск: python -m pytest -v  (из папки проекта)."""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import create_app, luhn_ok  # noqa: E402

GOOD_CARD = "4242 4242 4242 4242"
DECLINED_CARD = "4000 0000 0000 0002"


@pytest.fixture
def app(tmp_path):
    return create_app(str(tmp_path / "test.db"))


@pytest.fixture
def client(app):
    return app.test_client()


def login(client, email="user@gamestore.kz", password="user123"):
    return client.post("/api/login", json={"email": email, "password": password})


@pytest.fixture
def user(client):
    assert login(client).status_code == 200
    return client


@pytest.fixture
def admin(app):
    c = app.test_client()
    assert login(c, "admin@gamestore.kz", "admin123").status_code == 200
    return c


def pay(client, card=GOOD_CARD, **over):
    data = {"full_name": "Иван Иванов", "phone": "+7 701 123 45 67", "address": "Уральск, ул. Абая, 1",
            "card_number": card, "card_exp": "12/29", "card_cvv": "123"}
    data.update(over)
    return client.post("/api/orders", json=data)


def stock(client, pid):
    return client.get(f"/api/products/{pid}").json["stock"]


# ---------------- аккаунты ----------------
def test_register_login_logout(client):
    r = client.post("/api/register", json={"name": "Аян", "email": "Ayan@Mail.kz", "password": "secret1"})
    assert r.status_code == 201 and r.json["user"]["email"] == "ayan@mail.kz"
    assert client.get("/api/me").json["user"]["name"] == "Аян"
    client.post("/api/logout")
    assert client.get("/api/me").json["user"] is None
    assert login(client, "ayan@mail.kz", "secret1").status_code == 200


@pytest.mark.parametrize("payload,code", [
    ({"name": "А", "email": "не-почта", "password": "secret1"}, 400),
    ({"name": "А", "email": "a@b.kz", "password": "123"}, 400),
    ({"name": "", "email": "a@b.kz", "password": "secret1"}, 400),
    ({"name": "А", "email": "user@gamestore.kz", "password": "secret1"}, 409),
])
def test_register_validation(client, payload, code):
    r = client.post("/api/register", json=payload)
    assert r.status_code == code and "error" in r.json


def test_login_wrong_password(client):
    r = login(client, password="wrong")
    assert r.status_code == 401 and r.json["code"] == "bad_credentials"


def test_password_is_hashed(app):
    row = sqlite3.connect(app.config["DB_PATH"]).execute(
        "SELECT password_hash FROM users WHERE email='user@gamestore.kz'").fetchone()
    assert "user123" not in row[0] and row[0].startswith(("scrypt:", "pbkdf2:"))


# ---------------- каталог ----------------
def test_catalog_lists_products(client):
    data = client.get("/api/products").json
    assert len(data) >= 20 and {"name", "price", "specs", "category_slug"} <= data[0].keys()


def test_filter_by_category_and_search(client):
    gpus = client.get("/api/products?category=gpu").json
    assert gpus and all(p["category_slug"] == "gpu" for p in gpus)
    found = client.get("/api/products?q=playstation").json
    assert found and all(p["brand"] == "Sony" and "PlayStation" in (p["name"] + p["description"]) for p in found)
    assert client.get("/api/products?q=несуществующий").json == []


def test_price_filter_sort_stock(client):
    cheap = client.get("/api/products?max_price=70000&sort=price_desc").json
    prices = [p["price"] for p in cheap]
    assert prices and max(prices) <= 70000 and prices == sorted(prices, reverse=True)
    assert all(p["stock"] > 0 for p in client.get("/api/products?in_stock=1").json)
    assert client.get("/api/products?min_price=abc").status_code == 400


def test_product_not_found(client):
    r = client.get("/api/products/99999")
    assert r.status_code == 404 and r.json["code"] == "not_found"


def test_unknown_api_route_returns_json_error(client):
    r = client.get("/api/нет-такого")
    assert r.status_code == 404 and r.is_json


# ---------------- корзина ----------------
def test_cart_requires_login(client):
    assert client.get("/api/cart").status_code == 401
    assert client.post("/api/cart", json={"product_id": 1}).status_code == 401


def test_cart_add_update_remove(user):
    r = user.post("/api/cart", json={"product_id": 1, "qty": 2})
    assert r.status_code == 201 and r.json["count"] == 2
    price = user.get("/api/products/1").json["price"]
    assert r.json["total"] == 2 * price
    assert user.post("/api/cart", json={"product_id": 1}).json["count"] == 3   # суммируется
    assert user.patch("/api/cart/1", json={"qty": 1}).json["count"] == 1
    assert user.delete("/api/cart/1").json["items"] == []


def test_cart_respects_stock(user):
    pid = 3  # Radeon RX 9070 XT, на складе 5
    assert user.post("/api/cart", json={"product_id": pid, "qty": 6}).status_code == 409
    assert user.post("/api/cart", json={"product_id": 25}).status_code == 409   # нет в наличии (Arctis Nova)
    assert user.post("/api/cart", json={"product_id": 999}).status_code == 404
    assert user.post("/api/cart", json={"product_id": 1, "qty": 0}).status_code == 400
    assert user.post("/api/cart", json={"product_id": "abc"}).status_code == 400


def test_carts_are_separate_per_user(app, user):
    user.post("/api/cart", json={"product_id": 1})
    other = app.test_client()
    other.post("/api/register", json={"name": "Другой", "email": "o@o.kz", "password": "secret1"})
    assert other.get("/api/cart").json["items"] == []


# ---------------- заказ и оплата ----------------
def test_checkout_success(user, app):
    user.post("/api/cart", json={"product_id": 1, "qty": 2})
    before = stock(user, 1)
    r = pay(user)
    assert r.status_code == 201
    order = r.json
    assert order["status"] == "paid" and order["payment_last4"] == "4242"
    assert order["total"] == 2 * user.get("/api/products/1").json["price"]
    assert stock(user, 1) == before - 2                      # склад уменьшился
    assert user.get("/api/cart").json["items"] == []         # корзина очистилась
    assert user.get("/api/orders").json[0]["id"] == order["id"]
    # полный номер карты и CVV не сохраняются
    dump = "".join(sqlite3.connect(app.config["DB_PATH"]).iterdump())
    assert "4242424242424242" not in dump and "4242 4242 4242 4242" not in dump


def test_checkout_declined_card_changes_nothing(user):
    user.post("/api/cart", json={"product_id": 1})
    before = stock(user, 1)
    r = pay(user, DECLINED_CARD)
    assert r.status_code == 402 and r.json["code"] == "payment_declined"
    assert stock(user, 1) == before
    assert user.get("/api/cart").json["count"] == 1
    assert user.get("/api/orders").json == []


@pytest.mark.parametrize("over", [
    {"card_number": "1234 5678 9012 3456"},   # не проходит алгоритм Луна
    {"card_exp": "13/29"},
    {"card_cvv": "12"},
    {"phone": "abc"},
    {"address": "  "},
])
def test_checkout_validation(user, over):
    user.post("/api/cart", json={"product_id": 1})
    r = pay(user, **over)
    assert r.status_code == 400 and r.json["code"] == "validation"
    assert user.get("/api/orders").json == []


def test_checkout_empty_cart(user):
    r = pay(user)
    assert r.status_code == 400 and r.json["code"] == "empty_cart"


def test_checkout_requires_login(client):
    assert pay(client).status_code == 401


def test_cannot_buy_more_than_stock_after_change(user, admin):
    """Остаток изменился после добавления в корзину — оформить заказ нельзя."""
    user.post("/api/cart", json={"product_id": 3, "qty": 5})
    p = admin.get("/api/admin/products").json
    item = next(x for x in p if x["id"] == 3)
    admin.put("/api/admin/products/3", json={**item, "stock": 2})
    r = pay(user)
    assert r.status_code == 409 and r.json["code"] == "out_of_stock"
    assert user.get("/api/orders").json == []


def test_luhn():
    assert luhn_ok("4242424242424242") and luhn_ok("4000000000000002")
    assert not luhn_ok("4242424242424241") and not luhn_ok("123")


# ---------------- отмена и статусы заказа ----------------
def make_order(client, pid=1, qty=1):
    client.post("/api/cart", json={"product_id": pid, "qty": qty})
    return pay(client).json


def test_user_cancel_returns_stock(user):
    before = stock(user, 1)
    order = make_order(user, 1, 2)
    r = user.post(f"/api/orders/{order['id']}/cancel")
    assert r.status_code == 200 and r.json["status"] == "cancelled"
    assert stock(user, 1) == before


def test_cannot_cancel_after_processing(user, admin):
    order = make_order(user)
    admin.patch(f"/api/admin/orders/{order['id']}", json={"status": "processing"})
    assert user.post(f"/api/orders/{order['id']}/cancel").status_code == 409


def test_cannot_cancel_foreign_order(app, user):
    order = make_order(user)
    other = app.test_client()
    other.post("/api/register", json={"name": "Другой", "email": "o@o.kz", "password": "secret1"})
    assert other.post(f"/api/orders/{order['id']}/cancel").status_code == 404
    assert other.get("/api/orders").json == []


def test_status_flow(user, admin):
    oid = make_order(user)["id"]
    for status in ("processing", "shipped", "delivered"):
        r = admin.patch(f"/api/admin/orders/{oid}", json={"status": status})
        assert r.status_code == 200 and r.json["status"] == status
    # из «доставлен» дальше двигаться нельзя
    assert admin.patch(f"/api/admin/orders/{oid}", json={"status": "cancelled"}).status_code == 409


def test_status_cannot_skip_steps(user, admin):
    oid = make_order(user)["id"]
    assert admin.patch(f"/api/admin/orders/{oid}", json={"status": "delivered"}).status_code == 409
    assert admin.patch(f"/api/admin/orders/{oid}", json={"status": "бред"}).status_code in (400, 409)
    assert admin.patch("/api/admin/orders/9999", json={"status": "processing"}).status_code == 404


# ---------------- права доступа ----------------
@pytest.mark.parametrize("method,url", [
    ("get", "/api/admin/stats"), ("get", "/api/admin/orders"), ("get", "/api/admin/products"),
    ("post", "/api/admin/products"), ("delete", "/api/admin/products/1"),
])
def test_admin_endpoints_forbidden_for_user_and_anonymous(app, user, method, url):
    anon = app.test_client()
    assert getattr(anon, method)(url, json={}).status_code == 401
    assert getattr(user, method)(url, json={}).status_code == 403


# ---------------- админка: товары и статистика ----------------
NEW_PRODUCT = {"name": "Тестовая мышь", "brand": "Test", "category_id": 7, "price": 9990, "stock": 3,
               "description": "Описание", "specs": {"DPI": "16000"}}


def test_admin_product_crud_and_archive(admin, client):
    r = admin.post("/api/admin/products", json=NEW_PRODUCT)
    assert r.status_code == 201
    pid = r.json["id"]
    assert client.get(f"/api/products/{pid}").json["specs"] == {"DPI": "16000"}
    r = admin.put(f"/api/admin/products/{pid}", json={**NEW_PRODUCT, "price": 12000})
    assert r.json["price"] == 12000
    assert admin.delete(f"/api/admin/products/{pid}").status_code == 200
    assert client.get(f"/api/products/{pid}").status_code == 404        # скрыт из каталога
    assert any(p["id"] == pid for p in admin.get("/api/admin/products").json)  # но есть в админке
    assert admin.post(f"/api/admin/products/{pid}/restore").status_code == 200
    assert client.get(f"/api/products/{pid}").status_code == 200


@pytest.mark.parametrize("over", [{"name": ""}, {"price": 0}, {"price": "дорого"}, {"stock": -1},
                                  {"category_id": 999}, {"specs": "не объект"}])
def test_admin_product_validation(admin, over):
    r = admin.post("/api/admin/products", json={**NEW_PRODUCT, **over})
    assert r.status_code == 400 and "error" in r.json


def test_archived_product_keeps_order_history(user, admin):
    order = make_order(user, 1)
    admin.delete("/api/admin/products/1")
    history = user.get("/api/orders").json[0]
    assert history["id"] == order["id"] and history["items"][0]["name"].startswith("GeForce RTX 5070")


def test_archiving_removes_from_carts(user, admin):
    user.post("/api/cart", json={"product_id": 2})
    admin.delete("/api/admin/products/2")
    assert user.get("/api/cart").json["items"] == []


def test_price_snapshot_in_order(user, admin):
    order = make_order(user, 1)
    item = next(x for x in admin.get("/api/admin/products").json if x["id"] == 1)
    admin.put("/api/admin/products/1", json={**item, "price": 1})
    assert user.get("/api/orders").json[0]["total"] == order["total"]   # старая цена сохранилась


def test_admin_stats(user, admin):
    make_order(user, 1, 2)
    s = admin.get("/api/admin/stats").json
    assert s["orders_total"] == 1 and s["by_status"] == {"paid": 1}
    assert s["revenue"] == 2 * admin.get("/api/products/1").json["price"]
    assert s["top_products"][0]["sold"] == 2
    assert any(x["stock"] == 0 for x in s["low_stock"])


def test_json_body_required(user):
    r = user.post("/api/cart", data="не json", content_type="text/plain")
    assert r.status_code == 400 and r.json["code"] == "bad_request"


# =====================================================================
#                      «Весёлые» функции (версия 2)
# =====================================================================
import app as app_module  # noqa: E402


def force_wheel(monkeypatch, percent):
    """Подменяет генератор случайных чисел, чтобы колесо выдало нужный результат."""
    monkeypatch.setattr(app_module.random, "choices", lambda *a, **k: [percent])


# ---------------- избранное ----------------
def test_favorites_require_login(client):
    assert client.get("/api/favorites").status_code == 401
    assert client.post("/api/favorites", json={"product_id": 1}).status_code == 401


def test_favorites_add_remove(user):
    assert user.post("/api/favorites", json={"product_id": 1}).json["ids"] == [1]
    assert user.post("/api/favorites", json={"product_id": 1}).json["ids"] == [1]   # повтор не дублирует
    user.post("/api/favorites", json={"product_id": 3})
    data = user.get("/api/favorites").json
    assert data["ids"] == [1, 3] and [p["id"] for p in data["products"]] == [1, 3]
    assert user.delete("/api/favorites/1").json["ids"] == [3]
    assert user.post("/api/favorites", json={"product_id": 9999}).status_code == 404


def test_archived_product_hidden_from_favorites(user, admin):
    user.post("/api/favorites", json={"product_id": 2})
    admin.delete("/api/admin/products/2")
    assert user.get("/api/favorites").json["products"] == []


# ---------------- промокоды ----------------
def test_promo_check_calculates_discount(user):
    cart = user.post("/api/cart", json={"product_id": 1, "qty": 2}).json
    r = user.post("/api/promo/check", json={"code": " welcome10 "})     # регистр и пробелы не важны
    assert r.status_code == 200
    assert r.json["percent"] == 10 and r.json["discount"] == cart["total"] * 10 // 100
    assert r.json["total"] == cart["total"] - r.json["discount"]


@pytest.mark.parametrize("code", ["", "НЕТТАКОГО", "WIN10-AAAAAA"])
def test_promo_check_rejects_bad_codes(user, code):
    r = user.post("/api/promo/check", json={"code": code})
    assert r.status_code == 400 and r.json["code"] == "promo_invalid"


def test_checkout_with_promo_saves_discount(user):
    user.post("/api/cart", json={"product_id": 1, "qty": 2})
    price = user.get("/api/products/1").json["price"]
    order = pay(user, promo_code="WELCOME10").json
    assert order["subtotal"] == 2 * price and order["discount"] == 2 * price // 10
    assert order["total"] == order["subtotal"] - order["discount"] and order["promo_code"] == "WELCOME10"


def test_checkout_without_promo_has_no_discount(user):
    order = make_order(user)
    assert order["discount"] == 0 and order["promo_code"] is None and order["total"] == order["subtotal"]


def test_checkout_rejects_unknown_promo_and_changes_nothing(user):
    user.post("/api/cart", json={"product_id": 1})
    before = stock(user, 1)
    r = pay(user, promo_code="FAKE99")
    assert r.status_code == 400 and r.json["code"] == "promo_invalid"
    assert stock(user, 1) == before and user.get("/api/cart").json["count"] == 1


def test_single_use_code_survives_declined_payment_then_burns(user, monkeypatch):
    force_wheel(monkeypatch, 10)
    code = user.post("/api/wheel/spin").json["code"]
    user.post("/api/cart", json={"product_id": 1})
    assert pay(user, DECLINED_CARD, promo_code=code).status_code == 402
    assert [p["code"] for p in user.get("/api/profile").json["promos"]] == [code]   # код не сгорел
    assert pay(user, promo_code=code).status_code == 201
    user.post("/api/cart", json={"product_id": 1})
    r = pay(user, promo_code=code)                                                  # второй раз нельзя
    assert r.status_code == 400 and "использован" in r.json["error"]


def test_personal_code_cannot_be_used_by_another_user(app, user, monkeypatch):
    force_wheel(monkeypatch, 15)
    code = user.post("/api/wheel/spin").json["code"]
    other = app.test_client()
    other.post("/api/register", json={"name": "Другой", "email": "o@o.kz", "password": "secret1"})
    other.post("/api/cart", json={"product_id": 1})
    assert other.post("/api/promo/check", json={"code": code}).status_code == 400


def test_expired_promo_rejected(app, user):
    conn = sqlite3.connect(app.config["DB_PATH"])
    conn.execute("INSERT INTO promo_codes (code, percent, expires_at) VALUES ('OLD20', 20, datetime('now', '-1 day'))")
    conn.commit()
    r = user.post("/api/promo/check", json={"code": "OLD20"})
    assert r.status_code == 400 and "истёк" in r.json["error"]


# ---------------- колесо удачи ----------------
def test_wheel_once_per_day(user, monkeypatch):
    force_wheel(monkeypatch, 5)
    first = user.post("/api/wheel/spin")
    assert first.status_code == 200 and first.json["percent"] == 5 and first.json["code"].startswith("WIN5-")
    second = user.post("/api/wheel/spin")
    assert second.status_code == 409 and second.json["code"] == "already_spun"
    profile = user.get("/api/profile").json
    assert profile["can_spin"] is False and profile["last_spin"]["code"] == first.json["code"]


def test_wheel_zero_gives_no_code(user, monkeypatch):
    force_wheel(monkeypatch, 0)
    r = user.post("/api/wheel/spin").json
    assert r["percent"] == 0 and r["code"] is None
    assert user.get("/api/profile").json["promos"] == []


def test_wheel_requires_login(client):
    assert client.post("/api/wheel/spin").status_code == 401


def test_wheel_config_is_sane():
    assert all(0 <= percent <= 90 and weight > 0 for percent, weight in app_module.WHEEL)
    assert any(percent == 0 for percent, _ in app_module.WHEEL)      # «не повезло» возможно


# ---------------- ранги ----------------
@pytest.mark.parametrize("spent,name", [(0, "Новичок"), (99_999, "Новичок"), (100_000, "Геймер"), (499_999, "Геймер"),
                                        (500_000, "Про"), (1_500_000, "Легенда"), (10 ** 8, "Легенда")])
def test_rank_thresholds(spent, name):
    assert app_module.rank_info(spent)["name"] == name


def test_rank_progress():
    assert app_module.rank_info(50_000)["progress"] == 50
    top = app_module.rank_info(2_000_000)
    assert top["progress"] == 100 and top["next_name"] is None


def test_profile_rank_follows_orders_and_ignores_cancelled(user):
    assert user.get("/api/profile").json["rank"]["name"] == "Новичок"
    order = make_order(user, 1)                                   # 329 000 ₸
    p = user.get("/api/profile").json
    assert p["spent"] == order["total"] and p["orders"] == 1 and p["rank"]["name"] == "Геймер"
    user.post(f"/api/orders/{order['id']}/cancel")
    assert user.get("/api/profile").json["rank"]["name"] == "Новичок"


def test_profile_requires_login(client):
    assert client.get("/api/profile").status_code == 401


# ---------------- конструктор сборки ПК ----------------
GOOD_BUILD = {"cpu": 5, "motherboard": 9, "ram": 11, "gpu": 1, "storage": 13, "psu": 27}


def test_builder_compatible_build(client):
    r = client.post("/api/builder/check", json=GOOD_BUILD).json          # доступно и гостю
    assert r["ok"] is True and r["issues"] == [] and r["missing"] == [] and len(r["parts"]) == 6
    assert r["total"] == sum(client.get(f"/api/products/{i}").json["price"] for i in GOOD_BUILD.values())


def test_builder_socket_mismatch(client):
    r = client.post("/api/builder/check", json={**GOOD_BUILD, "cpu": 7}).json    # Intel LGA1700 + плата AM5
    assert r["ok"] is False and "не подходит к плате" in r["issues"][0]
    r = client.post("/api/builder/check", json={**GOOD_BUILD, "cpu": 7, "motherboard": 10}).json   # Intel + Intel
    assert r["ok"] is True


def test_builder_missing_parts(client):
    r = client.post("/api/builder/check", json={"cpu": 5}).json
    assert r["ok"] is False and set(r["missing"]) == {"Материнская плата", "Оперативная память", "Видеокарта", "Блок питания"}


def test_builder_ssd_is_optional_but_warns(client):
    build = {k: v for k, v in GOOD_BUILD.items() if k != "storage"}
    r = client.post("/api/builder/check", json=build).json
    assert r["ok"] is True and r["warnings"] and "SSD" in r["warnings"][0]


def test_builder_wrong_slot_and_unknown_product(client):
    assert client.post("/api/builder/check", json={**GOOD_BUILD, "cpu": 1}).status_code == 400   # видеокарта в слоте CPU
    assert client.post("/api/builder/check", json={**GOOD_BUILD, "cpu": 9999}).status_code == 404
    assert client.post("/api/builder/check", json={**GOOD_BUILD, "gpu": "abc"}).status_code == 400


def test_builder_out_of_stock_part(client, admin):
    item = next(x for x in admin.get("/api/admin/products").json if x["id"] == 1)
    admin.put("/api/admin/products/1", json={**item, "stock": 0})
    r = client.post("/api/builder/check", json=GOOD_BUILD).json
    assert r["ok"] is False and any("Нет в наличии" in i for i in r["issues"])


def test_builder_memory_generation_mismatch(client, admin):
    ddr4 = admin.post("/api/admin/products", json={"name": "Test RAM DDR4-3200", "category_id": 4, "price": 20000,
                                                     "stock": 5, "specs": {}}).json["id"]
    r = client.post("/api/builder/check", json={**GOOD_BUILD, "ram": ddr4}).json      # плата AM5 требует DDR5
    assert r["ok"] is False and any("DDR4" in i for i in r["issues"])


# ---------------- миграция старой базы и фон ----------------
def test_old_database_is_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)       # таблица заказов в формате первой версии проекта
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
                 "status TEXT NOT NULL DEFAULT 'paid', total INTEGER NOT NULL, full_name TEXT NOT NULL, "
                 "phone TEXT NOT NULL, address TEXT NOT NULL, payment_last4 TEXT NOT NULL, "
                 "created_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.commit(); conn.close()
    c = create_app(path).test_client()
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(orders)")}
    assert {"subtotal", "discount", "promo_code"} <= cols
    login(c)
    c.post("/api/cart", json={"product_id": 1})
    assert pay(c, promo_code="WELCOME10").status_code == 201


def test_background_photo_route(client):
    has_photo = os.path.exists(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                            "static", "bg.jpg"))
    assert client.get("/bg.jpg").status_code == (200 if has_photo else 204)


# =====================================================================
#                 Версия 3: теги, блоки питания, автоподбор
# =====================================================================
def find_id(client, text):
    """id товара по части названия (чтобы тесты не зависели от порядка в базе)."""
    found = [p for p in client.get("/api/products").json if text.lower() in p["name"].lower()]
    assert found, text
    return found[0]["id"]


# ---------------- теги ----------------
def test_tags_list_with_counts(client):
    tags = {t["slug"]: t for t in client.get("/api/tags").json}
    assert {"hit", "new", "deal", "4k", "esports", "streaming"} <= tags.keys()
    assert all(t["count"] >= 5 for t in tags.values())          # товаров достаточно для фильтров
    assert tags["hit"]["name"] == "Хит" and tags["hit"]["icon"]


def test_catalog_is_large_enough(client):
    assert len(client.get("/api/products").json) >= 150


def test_every_product_has_a_tag_and_every_tag_is_useful(client):
    products = client.get("/api/products").json
    assert all(p["tags"] for p in products)                                  # нет товаров без тегов
    for tag in client.get("/api/tags").json:
        assert tag["count"] >= 15, tag                                       # по каждому тегу есть что выбирать


def test_products_carry_their_tags(client):
    products = client.get("/api/products").json
    assert all(isinstance(p["tags"], list) for p in products)
    p = client.get(f"/api/products/{find_id(client, 'RTX 5070')}").json
    assert {"slug": "new", "name": "Новинка", "icon": "🆕"} in p["tags"]


def test_filter_by_tag(client):
    hits = client.get("/api/products?tag=hit").json
    assert hits and all(any(t["slug"] == "hit" for t in p["tags"]) for p in hits)
    combo = client.get("/api/products?tag=esports&category=gear").json
    assert combo and all(p["category_slug"] == "gear" for p in combo)
    assert client.get("/api/products?tag=нет-такого").json == []


def test_admin_assigns_and_replaces_tags(admin, client):
    base = {**NEW_PRODUCT, "tags": ["new", "deal"]}
    created = admin.post("/api/admin/products", json=base).json
    assert {t["slug"] for t in created["tags"]} == {"new", "deal"}
    updated = admin.put(f"/api/admin/products/{created['id']}", json={**base, "tags": ["hit"]}).json
    assert [t["slug"] for t in updated["tags"]] == ["hit"]
    # если поле tags не передано, теги не трогаем
    plain = {k: v for k, v in base.items() if k != "tags"}
    kept = admin.put(f"/api/admin/products/{created['id']}", json={**plain, "price": 777}).json
    assert [t["slug"] for t in kept["tags"]] == ["hit"] and kept["price"] == 777
    assert [t["slug"] for t in client.get(f"/api/products/{created['id']}").json["tags"]] == ["hit"]


def test_admin_accepts_tag_objects_from_get(admin):
    item = admin.get("/api/admin/products").json[0]            # теги приходят объектами {slug, name, icon}
    r = admin.put(f"/api/admin/products/{item['id']}", json=item)
    assert r.status_code == 200 and [t["slug"] for t in r.json["tags"]] == [t["slug"] for t in item["tags"]]


@pytest.mark.parametrize("bad", ["hit", ["несуществующий"], [123]])
def test_admin_rejects_bad_tags(admin, bad):
    assert admin.post("/api/admin/products", json={**NEW_PRODUCT, "tags": bad}).status_code == 400


def test_tags_in_favorites(user):
    pid = find_id(user, "RTX 5070")
    user.post("/api/favorites", json={"product_id": pid})
    assert user.get("/api/favorites").json["products"][0]["tags"]


# ---------------- блоки питания и мощность ----------------
def test_power_helpers():
    cpu, gpu = {"specs": {"TDP": "120 Вт"}}, {"specs": {"TDP": "250 Вт"}}
    assert app_module.watts("250 Вт") == 250 and app_module.watts("нет") == 0 and app_module.watts(None) == 0
    assert app_module.power_need(cpu, gpu) == (470, 650)               # 470 * 1.3 = 611 -> 650
    assert app_module.power_need(cpu, {"specs": {}}) is None             # нет TDP — не проверяем
    assert app_module.power_need({"specs": {"TDP": "65 Вт"}}, {"specs": {"TDP": "115 Вт"}}) == (280, 400)


def test_builder_reports_power(client):
    r = client.post("/api/builder/check", json=GOOD_BUILD).json
    assert r["power"] == {"estimate": 470, "recommended": 650, "psu": 750}


def test_builder_weak_psu_is_an_issue(client):
    weak = find_id(client, "CX550")                                       # 550 Вт < 650 Вт
    r = client.post("/api/builder/check", json={**GOOD_BUILD, "psu": weak}).json
    assert r["ok"] is False and any("слабоват" in i for i in r["issues"])
    strong = client.post("/api/builder/check", json={**GOOD_BUILD, "psu": find_id(client, "Thor 1200")}).json
    assert strong["ok"] is True


def test_builder_psu_is_required(client):
    build = {k: v for k, v in GOOD_BUILD.items() if k != "psu"}
    r = client.post("/api/builder/check", json=build).json
    assert r["ok"] is False and r["missing"] == ["Блок питания"]


def test_builder_ddr4_board_with_ddr4_ram_is_fine(client):
    ddr4_board, ddr4_ram = find_id(client, "B760M DS3H"), find_id(client, "DDR4-3200")
    ok = client.post("/api/builder/check", json={**GOOD_BUILD, "cpu": find_id(client, "i5-13400F"),
                                                  "motherboard": ddr4_board, "ram": ddr4_ram}).json
    assert ok["ok"] is True
    bad = client.post("/api/builder/check", json={**GOOD_BUILD, "cpu": find_id(client, "i5-13400F"),
                                                   "motherboard": ddr4_board}).json       # DDR4-плата + DDR5-память
    assert bad["ok"] is False and any("DDR5" in i for i in bad["issues"])


# ---------------- карта несовместимых деталей ----------------
def test_incompatible_map_after_choosing_cpu(client):
    r = client.post("/api/builder/check", json={"cpu": 5}).json           # Ryzen на AM5
    bad = r["incompatible"]["motherboard"]
    intel_boards = {find_id(client, "Z790 Pro RS"), find_id(client, "B760 Gaming X"), find_id(client, "B760M DS3H")}
    assert intel_boards <= {int(k) for k in bad}                          # все платы LGA1700 затемнены
    assert 9 not in {int(k) for k in bad}                                 # AM5-плата доступна
    assert all("сокет" in reason for reason in bad.values())


def test_incompatible_map_for_psu_and_memory(client):
    r = client.post("/api/builder/check", json={"cpu": 5, "gpu": 1}).json
    assert str(find_id(client, "CX550")) in r["incompatible"]["psu"]
    assert str(find_id(client, "RM750e")) not in r["incompatible"]["psu"]
    r = client.post("/api/builder/check", json={"motherboard": find_id(client, "B760M DS3H")}).json
    assert str(11) in r["incompatible"]["ram"] and "DDR" in r["incompatible"]["ram"]["11"]


def test_incompatible_map_ignores_unrelated_issues(client):
    r = client.post("/api/builder/check", json={"cpu": 7, "motherboard": 9}).json      # уже есть конфликт сокета
    assert r["ok"] is False
    bad_ram = r["incompatible"]["ram"]
    assert "11" not in bad_ram                                                         # DDR5-память подходит к плате
    assert bad_ram and all("DDR4" in reason for reason in bad_ram.values())            # затемнена только DDR4
    assert all("сокет" not in reason for reason in bad_ram.values())                   # чужой конфликт сокета не «приписан» памяти


# ---------------- /api/builder/parts и /api/builder/presets ----------------
def test_builder_parts_catalog(client):
    data = client.get("/api/builder/parts").json
    assert [s["slot"] for s in data["slots"]] == ["cpu", "motherboard", "ram", "gpu", "storage", "psu"]
    assert all(len(items) >= 3 for items in data["parts"].values())
    assert all("DDR" in p["name"] for p in data["parts"]["ram"])
    assert not any("DDR" in p["name"] for p in data["parts"]["storage"])
    assert all("tags" in p for p in data["parts"]["cpu"])
    assert [s["required"] for s in data["slots"]] == [True, True, True, True, False, True]


def test_builder_presets(client):
    presets = client.get("/api/builder/presets").json
    assert [p["key"] for p in presets] == ["budget", "gaming", "dream"]
    assert presets[0]["budget"] < presets[1]["budget"] < presets[2]["budget"]


# ---------------- автоподбор под бюджет ----------------
@pytest.mark.parametrize("budget", [400_000, 800_000, 2_000_000])
def test_auto_build_is_compatible_and_within_budget(client, budget):
    r = client.post("/api/builder/auto", json={"budget": budget})
    assert r.status_code == 200
    build = r.json
    assert build["ok"] is True and build["issues"] == [] and build["missing"] == []
    assert build["total"] <= budget and build["left"] == budget - build["total"]
    assert set(build["ids"]) == {"cpu", "motherboard", "ram", "gpu", "storage", "psu"}
    # результат автоподбора независимо подтверждается обычной проверкой
    check = client.post("/api/builder/check", json=build["ids"]).json
    assert check["ok"] is True and check["total"] == build["total"]


def test_auto_build_bigger_budget_gives_better_gpu(client):
    def gpu_price(budget):
        ids = client.post("/api/builder/auto", json={"budget": budget}).json["ids"]
        return client.get(f"/api/products/{ids['gpu']}").json["price"]
    assert gpu_price(400_000) < gpu_price(800_000) < gpu_price(2_000_000)


def test_auto_build_too_small_budget_says_minimum(client):
    r = client.post("/api/builder/auto", json={"budget": 100_000})
    assert r.status_code == 409 and r.json["code"] == "budget_too_low"
    # минимум не зашит в тест (каталог меняется): достаём сумму из сообщения и проверяем границу
    minimum = int("".join(ch for ch in r.json["error"].split("от")[1] if ch.isdigit()))
    assert minimum > 100_000
    assert client.post("/api/builder/auto", json={"budget": minimum}).status_code == 200
    assert client.post("/api/builder/auto", json={"budget": minimum - 1}).status_code == 409


@pytest.mark.parametrize("bad", [0, -5, "много", None])
def test_auto_build_validates_budget(client, bad):
    assert client.post("/api/builder/auto", json={"budget": bad}).status_code == 400


def test_auto_build_skips_out_of_stock(client, admin):
    best = client.post("/api/builder/auto", json={"budget": 2_000_000}).json["ids"]["gpu"]
    item = next(x for x in admin.get("/api/admin/products").json if x["id"] == best)
    admin.put(f"/api/admin/products/{best}", json={**item, "stock": 0})
    assert client.post("/api/builder/auto", json={"budget": 2_000_000}).json["ids"]["gpu"] != best


def test_auto_build_uses_ddr4_board_on_tiny_budget(client):
    ids = client.post("/api/builder/auto", json={"budget": 330_000}).json["ids"]       # дешевле всего — DDR4
    assert "DDR4" in client.get(f"/api/products/{ids['ram']}").json["name"]


# ---------------- версия данных и миграция ----------------
def test_seed_sync_is_idempotent(tmp_path):
    path = str(tmp_path / "s.db")
    create_app(path); create_app(path); create_app(path)             # несколько запусков подряд
    conn = sqlite3.connect(path)
    names = [r[0] for r in conn.execute("SELECT name || brand FROM products")]
    assert len(names) == len(set(names))                             # без дублей
    assert conn.execute("SELECT value FROM meta WHERE key = 'seed_version'").fetchone()[0] == str(app_module.database.SEED_VERSION)
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2


def test_old_catalog_gets_new_products_tags_and_specs(tmp_path):
    """База прошлой версии (без тегов, блоков питания и TDP) дополняется, цены и остатки не меняются."""
    path = str(tmp_path / "old.db")
    create_app(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE products SET specs = '{\"Сокет\": \"AM5\"}' WHERE name = 'Ryzen 5 7600'")   # старые характеристики
    conn.execute("UPDATE products SET price = 99999 WHERE name = 'Ryzen 5 7600'")                      # цена, изменённая админом
    conn.execute("DELETE FROM product_tags"); conn.execute("DELETE FROM tags"); conn.execute("DELETE FROM meta")
    conn.execute("DELETE FROM products WHERE name LIKE 'MAG A650BN%'")
    conn.commit(); conn.close()
    c = create_app(path).test_client()
    assert len(c.get("/api/tags").json) == 6
    assert c.get("/api/products?q=MAG A650BN").json                    # блок питания вернулся
    ryzen = c.get(f"/api/products/{find_id(c, 'Ryzen 5 7600')}").json
    assert ryzen["specs"]["TDP"] == "65 Вт" and ryzen["price"] == 99999   # TDP дописан, цена осталась


ART_KEYS = ["gpu", "cpu", "motherboard", "ram", "ssd", "psu", "case", "monitor", "gear", "console"]


@pytest.mark.parametrize("key", ART_KEYS)
def test_category_art_is_served_and_safe(client, key):
    r = client.get(f"/art/{key}.svg")
    assert r.status_code == 200 and r.mimetype == "image/svg+xml"
    body = r.get_data(as_text=True).lower()
    assert "<svg" in body and "<script" not in body and "onload" not in body and "href=" not in body


def test_banner_image_is_served(client):
    r = client.get("/banner.jpg")
    assert r.status_code == 200 and r.mimetype == "image/jpeg" and len(r.data) > 10_000


def test_background_image_is_served_when_present(client):
    r = client.get("/bg.jpg")
    assert r.status_code == 200 and r.mimetype == "image/jpeg" and len(r.data) > 10_000


def test_components_have_detailed_specs(client):
    """Комплектующие описаны подробно: не меньше 6 характеристик (периферия в это правило не входит)."""
    detailed = ("gpu", "cpu", "motherboard", "psu", "console")
    products = client.get("/api/products").json
    short = [p["name"] for p in products if p["category_slug"] in detailed and len(p["specs"]) < 6]
    assert short == []
    rtx = client.get(f"/api/products/{find_id(client, 'RTX 5070 Prime')}").json["specs"]
    assert rtx["Графический чип"] == "GB205" and rtx["Рекомендуемый БП"] == "650 Вт" and rtx["TDP"] == "250 Вт"


def test_old_database_gets_detailed_specs_without_losing_edits(tmp_path):
    """База прошлой версии получает новые характеристики; правка администратора (значение ключа) не затирается."""
    import json
    import db
    path = str(tmp_path / "old.db")
    db.init_db(path)
    conn = sqlite3.connect(path)
    row = conn.execute("SELECT id, specs FROM products WHERE name = 'Ryzen 5 7600'").fetchone()
    old = {k: v for k, v in json.loads(row[1]).items() if k not in db.SPEC_EXTRA["Ryzen 5 7600"]}
    old["Архитектура"] = "Zen 4 (правка админа)"
    conn.execute("UPDATE products SET specs = ? WHERE id = ?", (json.dumps(old, ensure_ascii=False), row[0]))
    conn.execute("UPDATE meta SET value = '4' WHERE key = 'seed_version'")
    conn.commit(); conn.close()
    db.init_db(path)
    conn = sqlite3.connect(path)
    specs = json.loads(conn.execute("SELECT specs FROM products WHERE id = ?", (row[0],)).fetchone()[0])
    assert specs["Архитектура"] == "Zen 4 (правка админа)"           # правка осталась
    assert specs["Макс. частота"] == "5.1 ГГц" and "Кулер в комплекте" in specs    # недостающее дописано


# =====================================================================
#     Версия 7: отзывы, сравнение, цифровые товары, уведомления,
#     график продаж, экспорт в Excel, загрузка фото
# =====================================================================
import io  # noqa: E402
import re as _re  # noqa: E402
import zipfile  # noqa: E402
from xml.etree import ElementTree as ET  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200


def register(app, name="Новый", email="new@new.kz"):
    c = app.test_client()
    assert c.post("/api/register", json={"name": name, "email": email, "password": "secret1"}).status_code == 201
    return c


# ---------------- отзывы и рейтинг ----------------
def test_reviews_public_read_but_login_to_write(client):
    r = client.get("/api/products/1/reviews")
    assert r.status_code == 200 and r.json["count"] == 0 and r.json["average"] is None and r.json["logged_in"] is False
    assert client.post("/api/products/1/reviews", json={"rating": 5}).status_code == 401


def test_review_updates_rating_everywhere(user, app):
    user.post("/api/products/1/reviews", json={"rating": 5, "text": "Отличная карта"})
    other = register(app)
    r = other.post("/api/products/1/reviews", json={"rating": 2, "text": "Грелась"})
    assert r.status_code == 201 and r.json["count"] == 2 and r.json["average"] == 3.5
    assert r.json["distribution"] == {"5": 1, "4": 0, "3": 0, "2": 1, "1": 0}
    p = user.get("/api/products/1").json
    assert p["rating"] == 3.5 and p["reviews_count"] == 2
    listed = {x["id"]: x for x in user.get("/api/products").json}
    assert listed[1]["rating"] == 3.5 and listed[2]["rating"] is None and listed[2]["reviews_count"] == 0


def test_one_review_per_user_second_post_updates(user):
    user.post("/api/products/1/reviews", json={"rating": 1, "text": "плохо"})
    r = user.post("/api/products/1/reviews", json={"rating": 4, "text": "после обновления драйверов лучше"})
    assert r.json["count"] == 1 and r.json["average"] == 4.0 and r.json["items"][0]["text"].startswith("после")
    assert r.json["reviewed"] is True and r.json["items"][0]["mine"] is True


@pytest.mark.parametrize("payload", [{"rating": 0}, {"rating": 6}, {"rating": "пять"}, {}, {"rating": 5, "text": "я" * 1001}])
def test_review_validation(user, payload):
    r = user.post("/api/products/1/reviews", json=payload)
    assert r.status_code == 400 and r.json["code"] == "validation"


def test_review_unknown_product(user):
    assert user.post("/api/products/99999/reviews", json={"rating": 5}).status_code == 404
    assert user.get("/api/products/99999/reviews").status_code == 404


def test_review_verified_purchase_flag(user, app):
    user.post("/api/products/1/reviews", json={"rating": 5})
    stranger = register(app)
    stranger.post("/api/products/1/reviews", json={"rating": 3})
    assert {i["user_name"]: i["verified"] for i in stranger.get("/api/products/1/reviews").json["items"]} == \
        {"Тестовый покупатель": False, "Новый": False}
    make_order(user, 1)
    flags = {i["user_name"]: i["verified"] for i in user.get("/api/products/1/reviews").json["items"]}
    assert flags == {"Тестовый покупатель": True, "Новый": False}


def test_review_delete_rules(user, admin, app):
    rid = user.post("/api/products/1/reviews", json={"rating": 5}).json["items"][0]["id"]
    stranger = register(app)
    assert stranger.delete(f"/api/reviews/{rid}").status_code == 403           # чужой отзыв удалить нельзя
    assert app.test_client().delete(f"/api/reviews/{rid}").status_code == 401
    assert admin.delete(f"/api/reviews/{rid}").json["count"] == 0              # администратор может
    assert user.delete(f"/api/reviews/{rid}").status_code == 404
    rid2 = user.post("/api/products/1/reviews", json={"rating": 4}).json["items"][0]["id"]
    assert user.delete(f"/api/reviews/{rid2}").json["count"] == 0              # свой — можно


def test_review_text_is_stored_as_plain_text(user):
    user.post("/api/products/1/reviews", json={"rating": 5, "text": "<script>alert(1)</script>"})
    assert user.get("/api/products/1/reviews").json["items"][0]["text"] == "<script>alert(1)</script>"  # экранирует интерфейс


def test_sort_by_rating_puts_rated_first(user):
    user.post("/api/products/3/reviews", json={"rating": 5})
    ids = [p["id"] for p in user.get("/api/products?sort=rating").json]
    assert ids[0] == 3


# ---------------- сравнение товаров ----------------
def test_compare_builds_rows_and_marks_equal(client):
    a, b = find_id(client, "RTX 5070 Prime"), find_id(client, "RTX 5080")
    r = client.get(f"/api/compare?ids={a},{b}")
    assert r.status_code == 200 and [p["id"] for p in r.json["products"]] == [a, b] and r.json["same_category"] is True
    rows = {x["key"]: x for x in r.json["rows"]}
    assert rows["Архитектура"]["same"] is True and rows["Архитектура"]["values"] == ["NVIDIA Blackwell"] * 2
    assert rows["Память"]["same"] is False and rows["Память"]["values"][0].startswith("12")


def test_compare_different_categories_marks_missing_values(client):
    gpu, ram = find_id(client, "RTX 5070 Prime"), find_id(client, "Fury Beast 32GB")
    r = client.get(f"/api/compare?ids={gpu},{ram}").json
    assert r["same_category"] is False
    row = next(x for x in r["rows"] if x["key"] == "Графический чип")
    assert row["values"][1] == "—"


@pytest.mark.parametrize("ids,code", [("1", 400), ("", 400), ("1,2,3,4,5", 400), ("1,abc", 400), ("1,1", 400), ("1,99999", 404)])
def test_compare_validation(client, ids, code):
    assert client.get(f"/api/compare?ids={ids}").status_code == code


# ---------------- цифровые товары ----------------
def software(client):
    return [p for p in client.get("/api/products?category=software").json]


def test_software_category_exists_and_is_digital(client):
    items = software(client)
    assert len(items) >= 10 and all(p["is_digital"] for p in items)
    assert any(c["slug"] == "software" for c in client.get("/api/categories").json)
    assert client.get("/api/products/1").json["is_digital"] is False


def test_checkout_gives_one_key_per_unit(user):
    pid = find_id(user, "Windows 11 Pro")
    order = make_order(user, pid, 2)
    item = order["items"][0]
    assert item["is_digital"] and len(item["keys"]) == 2 and len(set(item["keys"])) == 2
    assert all(_re.fullmatch(r"([A-Z2-9]{5}-){3}[A-Z2-9]{5}", k) for k in item["keys"])
    assert user.get("/api/orders").json[0]["items"][0]["keys"] == item["keys"]


def test_physical_goods_have_no_keys(user):
    order = make_order(user, 1)
    assert order["items"][0]["is_digital"] is False and order["items"][0]["keys"] == []


def test_keys_hidden_from_admin_and_after_cancel(user, admin):
    order = make_order(user, find_id(user, "Windows 11 Home"))
    seen = [o for o in admin.get("/api/admin/orders").json if o["id"] == order["id"]][0]
    assert seen["items"][0]["keys"] == [] and seen["items"][0]["is_digital"] is True
    cancelled = user.post(f"/api/orders/{order['id']}/cancel").json
    assert cancelled["items"][0]["keys"] == []                                  # отменённый заказ ключей не показывает
    assert user.get("/api/orders").json[0]["items"][0]["keys"] == []


def test_software_is_not_offered_to_pc_builder(client):
    parts = client.get("/api/builder/parts").json["parts"]
    names = " ".join(p["name"] for items in parts.values() for p in items)
    assert "Windows" not in names and "Game Pass" not in names


def test_software_stock_decreases(user):
    pid = find_id(user, "Discord Nitro")
    before = stock(user, pid)
    make_order(user, pid, 3)
    assert stock(user, pid) == before - 3


# ---------------- уведомления ----------------
def test_notifications_require_login(client):
    assert client.get("/api/notifications").status_code == 401
    assert client.post("/api/notifications/read").status_code == 401


def test_notification_on_payment_and_status_change(user, admin, app):
    order = make_order(user, 1)
    n = user.get("/api/notifications").json
    assert n["unread"] == 1 and f"№{order['id']}" in n["items"][0]["text"] and "оплачен" in n["items"][0]["text"]
    admin.patch(f"/api/admin/orders/{order['id']}", json={"status": "processing"})
    admin.patch(f"/api/admin/orders/{order['id']}", json={"status": "shipped"})
    n = user.get("/api/notifications").json
    assert n["unread"] == 3 and "«отправлен»" in n["items"][0]["text"]
    assert admin.get("/api/notifications").json["unread"] == 0                  # администратор чужих уведомлений не получает
    assert user.post("/api/notifications/read").json["unread"] == 0
    assert all(i["is_read"] for i in user.get("/api/notifications").json["items"])


def test_notifications_are_private(user, app):
    make_order(user, 1)
    other = register(app)
    assert other.get("/api/notifications").json == {"unread": 0, "items": []}


def test_user_cancel_creates_notification_and_wheel_win_too(user, monkeypatch):
    order = make_order(user, 1)
    user.post(f"/api/orders/{order['id']}/cancel")
    assert "«отменён»" in user.get("/api/notifications").json["items"][0]["text"]
    force_wheel(monkeypatch, 15)
    code = user.post("/api/wheel/spin").json["code"]
    assert code in user.get("/api/notifications").json["items"][0]["text"]


# ---------------- график продаж ----------------
def test_sales_requires_admin_and_valid_period(user, admin, app):
    assert app.test_client().get("/api/admin/sales").status_code == 401     # гость (fixture user — это тот же client)
    assert user.get("/api/admin/sales").status_code == 403
    for bad in ("3", "500", "abc", "0"):
        assert admin.get(f"/api/admin/sales?days={bad}").status_code == 400


def test_sales_series_and_totals(user, admin):
    empty = admin.get("/api/admin/sales?days=14").json
    assert len(empty["series"]) == 14 and empty["total_revenue"] == 0 and empty["by_category"] == []
    order = make_order(user, 1)
    other = make_order(user, find_id(user, "Windows 11 Home"))
    data = admin.get("/api/admin/sales?days=14").json
    assert data["series"][-1]["orders"] == 2 and data["series"][-1]["revenue"] == order["total"] + other["total"]
    assert data["total_orders"] == 2 and {c["name"] for c in data["by_category"]} == {"Видеокарты", "Программы и подписки"}
    dates = [d["date"] for d in data["series"]]
    assert dates == sorted(dates) and len(set(dates)) == 14


def test_sales_ignores_cancelled_orders(user, admin):
    order = make_order(user, 1)
    user.post(f"/api/orders/{order['id']}/cancel")
    assert admin.get("/api/admin/sales").json["total_revenue"] == 0


# ---------------- экспорт в Excel ----------------
def read_xlsx(raw):
    """Читает .xlsx стандартной библиотекой: возвращает строки как списки текстов/чисел."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        assert z.testzip() is None
        root = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
    rows = []
    for row in root.iterfind(".//m:row", ns):
        vals = []
        for c in row.iterfind("m:c", ns):
            t = c.find("m:is/m:t", ns)
            vals.append(t.text if t is not None else c.find("m:v", ns).text)
        rows.append(vals)
    return rows


def test_export_requires_admin(user, app):
    assert app.test_client().get("/api/admin/orders/export.xlsx").status_code == 401
    assert user.get("/api/admin/orders/export.xlsx").status_code == 403


def test_export_contains_orders(user, admin):
    order = make_order(user, 1, 2)
    r = admin.get("/api/admin/orders/export.xlsx")
    assert r.status_code == 200 and "spreadsheetml.sheet" in r.mimetype and "attachment" in r.headers["Content-Disposition"]
    rows = read_xlsx(r.data)
    assert rows[0][0] == "№ заказа" and len(rows) == 2
    line = rows[1]
    assert line[0] == str(order["id"]) and line[2] == "Иван Иванов" and line[3] == "user@gamestore.kz"
    assert line[6] == "оплачен" and "× 2" in line[7] and line[10] == str(order["total"])


def test_export_is_a_valid_workbook_for_openpyxl_if_installed(user, admin):
    openpyxl = pytest.importorskip("openpyxl")
    make_order(user, 1)
    wb = openpyxl.load_workbook(io.BytesIO(admin.get("/api/admin/orders/export.xlsx").data))
    ws = wb["Заказы"]
    assert ws.max_row == 2 and ws["A1"].value == "№ заказа" and ws["G2"].value == "оплачен"


def test_export_blocks_formula_injection_and_hides_keys(user, admin):
    user.post("/api/cart", json={"product_id": find_id(user, "Windows 11 Home")})
    r = pay(user, full_name='=HYPERLINK("http://evil","клик")', address="@SUM(1+1)")
    assert r.status_code == 201
    key = r.json["items"][0]["keys"][0]
    raw = admin.get("/api/admin/orders/export.xlsx").data
    line = read_xlsx(raw)[1]
    assert line[2].startswith("'=") and line[5].startswith("'@")                # опасные значения стали обычным текстом
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        assert all(key.encode() not in z.read(n) for n in z.namelist())         # ключей в выгрузке нет


# ---------------- загрузка фото ----------------
def upload(c, pid, content, name="photo.png"):
    return c.post(f"/api/admin/products/{pid}/image", data={"image": (io.BytesIO(content), name)},
                  content_type="multipart/form-data")


def test_photo_upload_and_serve(admin, client):
    r = upload(admin, 1, PNG)
    assert r.status_code == 201 and _re.fullmatch(r"/uploads/[0-9a-f]{16}\.png", r.json["image"])
    assert client.get("/api/products/1").json["image"] == r.json["image"]
    served = client.get(r.json["image"])
    assert served.status_code == 200 and served.data == PNG and served.headers["X-Content-Type-Options"] == "nosniff"


def test_photo_upload_requires_admin(user, app):
    assert upload(app.test_client(), 1, PNG).status_code == 401
    assert upload(user, 1, PNG).status_code == 403


@pytest.mark.parametrize("content,name", [
    (b"just text pretending to be an image", "fake.png"),
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "evil.svg"),
    (b"GIF89a" + b"\x00" * 50, "a.gif"),
    (b"", "empty.png"),
])
def test_photo_upload_rejects_non_images(admin, content, name):
    r = upload(admin, 1, content, name)
    assert r.status_code == 400 and r.json["code"] == "validation"
    # Ошибочная загрузка не стирает назначенное сидом фото категории.
    assert admin.get("/api/products/1").json["image"] == "/static/img/categories/gpu.jpg"


def test_photo_type_is_detected_by_content_not_by_name(admin):
    r = upload(admin, 1, b"\xff\xd8\xff\xe0" + b"\x00" * 100, "whatever.txt")      # JPEG под чужим именем
    assert r.status_code == 201 and r.json["image"].endswith(".jpg")
    r = upload(admin, 2, b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 50, "x.jpg")
    assert r.status_code == 201 and r.json["image"].endswith(".webp")


def test_photo_too_large_rejected(admin):
    r = upload(admin, 1, PNG + b"\x00" * (2 * 1024 * 1024))
    assert r.status_code == 413
    assert admin.post("/api/admin/products/1/image", data={}, content_type="multipart/form-data").status_code == 400
    assert upload(admin, 99999, PNG).status_code == 404


def test_photo_replace_and_delete_remove_old_files(admin, app):
    first = upload(admin, 1, PNG).json["image"]
    second = upload(admin, 1, PNG + b"1").json["image"]
    folder = app.config["UPLOAD_DIR"]
    assert first != second and os.listdir(folder) == [os.path.basename(second)]    # старый файл удалён
    assert admin.delete("/api/admin/products/1/image").json == {"ok": True}
    assert os.listdir(folder) == [] and admin.get("/api/products/1").json["image"] is None


def test_uploads_route_does_not_serve_arbitrary_files(client, app):
    for bad in ("../test.db", "..%2Ftest.db", "app.py", "0123456789abcdef.exe", "x.png"):
        assert client.get(f"/uploads/{bad}").status_code == 404


def test_product_update_keeps_photo(admin):
    url = upload(admin, 1, PNG).json["image"]
    p = admin.get("/api/admin/products").json[0]
    admin.put("/api/admin/products/1", json={"name": p["name"], "category_id": p["category_id"], "price": p["price"], "stock": p["stock"]})
    assert admin.get("/api/products/1").json["image"] == url


# ---------------- экономия сборки и миграция ----------------
def test_builder_reports_assembly_savings(client):
    r = client.post("/api/builder/auto", json={"budget": 800_000}).json
    assert r["markup_pct"] == 15 and r["savings"] == r["total"] * 15 // 100 and r["savings"] > 0
    assert client.post("/api/builder/check", json={}).json["savings"] == 0


def test_old_database_gets_new_columns_and_software(tmp_path):
    import db
    path = str(tmp_path / "old.db")
    db.init_db(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("ALTER TABLE products DROP COLUMN image")
        conn.execute("ALTER TABLE order_items DROP COLUMN license_key")
    except sqlite3.OperationalError:
        pytest.skip("в этой версии SQLite нет DROP COLUMN")
    conn.execute("DELETE FROM products WHERE category_id = (SELECT id FROM categories WHERE slug = 'software')")
    conn.execute("UPDATE meta SET value = '6' WHERE key = 'seed_version'")
    conn.commit(); conn.close()
    db.init_db(path)
    conn = sqlite3.connect(path)
    assert "image" in [r[1] for r in conn.execute("PRAGMA table_info(products)")]
    assert "license_key" in [r[1] for r in conn.execute("PRAGMA table_info(order_items)")]
    assert conn.execute("SELECT COUNT(*) FROM products p JOIN categories c ON c.id = p.category_id "
                        "WHERE c.slug = 'software'").fetchone()[0] >= 10


# ---------------- старая цена и скидка ----------------
def test_product_discount_calculation(admin, client):
    created = admin.post("/api/admin/products", json={**NEW_PRODUCT, "price": 85000, "old_price": 100000}).json
    assert created["old_price"] == 100000 and created["discount_percent"] == 15
    fetched = client.get(f"/api/products/{created['id']}").json
    assert fetched["old_price"] == 100000 and fetched["discount_percent"] == 15

    not_cheaper = admin.put(f"/api/admin/products/{created['id']}", json={**NEW_PRODUCT, "price": 85000, "old_price": 80000}).json
    assert not_cheaper["old_price"] == 80000 and not_cheaper["discount_percent"] == 0

    cleared = admin.put(f"/api/admin/products/{created['id']}", json={**NEW_PRODUCT, "price": 85000, "old_price": None}).json
    assert cleared["old_price"] is None and cleared["discount_percent"] == 0

    for bad in (0, -100, "дорого"):
        assert admin.post("/api/admin/products", json={**NEW_PRODUCT, "old_price": bad}).status_code == 400


def test_seeded_deal_products_have_discount(client):
    rtx4060 = client.get(f"/api/products/{find_id(client, 'RTX 4060')}").json
    assert rtx4060["old_price"] > rtx4060["price"]
    assert rtx4060["discount_percent"] == round((rtx4060["old_price"] - rtx4060["price"]) / rtx4060["old_price"] * 100)
    assert rtx4060["discount_percent"] > 0

    rtx5070 = client.get(f"/api/products/{find_id(client, 'RTX 5070 Prime')}").json
    assert rtx5070["old_price"] is None and rtx5070["discount_percent"] == 0
