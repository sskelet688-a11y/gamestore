"""GameStore — интернет-магазин игровых комплектующих и приставок.

Бэкенд на Flask + SQLite. Всё общение с фронтендом идёт через JSON REST API (/api/...).
"""
import json
import math
import os
import random
import re
import secrets
import sqlite3
import zipfile
from datetime import date, timedelta
from functools import wraps
from io import BytesIO
from xml.sax.saxutils import escape as xml_escape

from flask import Flask, Response, g, jsonify, request, send_from_directory, session
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

import db as database

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9\s\-()]{10,18}$")

# Допустимые переходы статусов заказа (конечный автомат)
STATUS_FLOW = {
    "paid": {"processing", "cancelled"},
    "processing": {"shipped", "cancelled"},
    "shipped": {"delivered"},
    "delivered": set(),
    "cancelled": set(),
}
# Тестовая карта, которую «банк» всегда отклоняет (для демонстрации ошибки оплаты)
DECLINED_TEST_CARD = "4000000000000002"

# Ранги покупателя по сумме выкупленных заказов: (порог в ₸, название, значок)
RANKS = [(0, "Новичок", "🐣"), (100_000, "Геймер", "🎮"), (500_000, "Про", "🔥"), (1_500_000, "Легенда", "👑")]
# Колесо удачи: (скидка %, вес). 0 = «не повезло». Вероятности = вес / сумма весов.
WHEEL = [(0, 30), (5, 30), (10, 25), (15, 10), (20, 5)]
WHEEL_CODE_DAYS = 7          # срок жизни выигранного промокода
KZ_TODAY = "date('now', '+5 hours')"   # «сегодня» по Казахстану (UTC+5)


def rank_info(spent: int) -> dict:
    """Ранг по сумме покупок + прогресс до следующего ранга."""
    idx = max(i for i, (threshold, _, _) in enumerate(RANKS) if spent >= threshold)
    cur = RANKS[idx]
    nxt = RANKS[idx + 1] if idx + 1 < len(RANKS) else None
    progress = 100 if not nxt else int((spent - cur[0]) * 100 / (nxt[0] - cur[0]))
    return {"level": idx + 1, "name": cur[1], "icon": cur[2], "progress": progress,
            "next_name": nxt[1] if nxt else None, "next_at": nxt[0] if nxt else None}


# Слоты конструктора ПК: (ключ, название, значок). SSD необязателен, остальные слоты обязательны.
BUILD_SLOTS = [("cpu", "Процессор", "🧠"), ("motherboard", "Материнская плата", "🔌"), ("ram", "Оперативная память", "💾"),
               ("gpu", "Видеокарта", "🎛️"), ("storage", "SSD-накопитель", "💽"), ("psu", "Блок питания", "🔋")]
BUILD_PRESETS = [
    {"key": "budget", "name": "Бюджетная", "icon": "💸", "budget": 400_000, "description": "Для Full HD и киберспортивных игр"},
    {"key": "gaming", "name": "Игровая", "icon": "🎮", "budget": 800_000, "description": "Баланс цены и мощности для 1440p"},
    {"key": "dream", "name": "Мечта", "icon": "🚀", "budget": 2_000_000, "description": "Максимум производительности в 4K"},
]
POWER_BASE_W = 100        # Вт на всё остальное: плата, память, SSD, вентиляторы
PSU_HEADROOM_PCT = 130    # блок питания берём с запасом 30%
# какие слоты «виноваты», если найдена проблема данного вида (нужно для затемнения несовместимых деталей)
ISSUE_SLOTS = {"socket": ("cpu", "motherboard"), "memory": ("ram", "motherboard"), "power": ("cpu", "gpu", "psu")}


def part_kind(product) -> str:
    """Слот конструктора ПК, в который подходит товар: cpu, motherboard, ram, gpu, storage, psu или ''."""
    slug = product["category_slug"]
    if slug in ("cpu", "motherboard", "gpu", "psu"):
        return slug
    if slug == "memory":
        return "ram" if "DDR" in product["name"].upper() else "storage"
    return ""


def watts(value) -> int:
    """Вытаскивает число ватт из строки вроде «250 Вт»; 0, если числа нет."""
    m = re.search(r"\d+", str(value or ""))
    return int(m.group()) if m else 0


def power_need(cpu, gpu):
    """(расчётное потребление, рекомендуемая мощность блока питания) в Вт; None, если у деталей нет TDP.
    Все округления целочисленные, чтобы не было ошибок float."""
    if not cpu or not gpu:
        return None
    cpu_w, gpu_w = watts(cpu["specs"].get("TDP")), watts(gpu["specs"].get("TDP"))
    if not cpu_w or not gpu_w:
        return None
    estimate = cpu_w + gpu_w + POWER_BASE_W
    with_headroom = -(-estimate * PSU_HEADROOM_PCT // 100)         # округление вверх
    return estimate, -(-with_headroom // 50) * 50                  # и до ближайших 50 Вт


def socket_ok(cpu, mb) -> bool:
    return cpu["specs"].get("Сокет") == mb["specs"].get("Сокет")


def board_memory(mb) -> str:
    return mb["specs"].get("Память", "").split(",")[0].strip().upper()       # например, «DDR5»


def ram_generation(ram) -> str:
    return next((t for t in ("DDR5", "DDR4") if t in ram["name"].upper()), "")


def memory_ok(ram, mb) -> bool:
    gen, board = ram_generation(ram), board_memory(mb)
    return not (gen and board.startswith("DDR") and gen != board)


def build_report(chosen: dict) -> dict:
    """Проверка сборки. chosen: {слот: товар-словарь}. Возвращает проблемы (вид, текст), предупреждения и мощность."""
    cpu, mb, ram, gpu, psu = (chosen.get(k) for k in ("cpu", "motherboard", "ram", "gpu", "psu"))
    issues, warnings = [], []
    if cpu and mb and not socket_ok(cpu, mb):
        issues.append(("socket", f"Процессор {cpu['name']} (сокет {cpu['specs'].get('Сокет')}) не подходит к плате "
                                 f"{mb['name']} (сокет {mb['specs'].get('Сокет')})"))
    if ram and mb and not memory_ok(ram, mb):
        issues.append(("memory", f"Память {ram_generation(ram)} не подходит к плате {mb['name']} (нужна {board_memory(mb)})"))
    power, need = None, power_need(cpu, gpu)
    if need:
        power = {"estimate": need[0], "recommended": need[1], "psu": watts(psu["specs"].get("Мощность")) if psu else 0}
        if psu and power["psu"] < need[1]:
            issues.append(("power", f"Блок питания {psu['name']} слабоват: для этой сборки нужно от {need[1]} Вт "
                                    f"(расчётное потребление {need[0]} Вт плюс запас 30%)"))
    for part in chosen.values():
        if part["stock"] == 0:
            issues.append(("stock", f"Нет в наличии: {part['name']}"))
    if "storage" not in chosen:
        warnings.append("SSD не выбран: без накопителя систему будет некуда установить")
    return {"issues": issues, "warnings": warnings, "power": power}


class ApiError(Exception):
    def __init__(self, status, message, code="error"):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


STATUS_LABELS = {"paid": "оплачен", "processing": "в сборке", "shipped": "отправлен",
                 "delivered": "доставлен", "cancelled": "отменён"}

ASSEMBLY_MARKUP_PCT = 15          # условная наценка магазина готовых ПК за сборку (допущение для расчёта экономии)
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
UPLOAD_NAME_RE = re.compile(r"^[0-9a-f]{16}\.(png|jpg|webp)$")
KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # без похожих символов (0/O, 1/I)
SOFTWARE_SLUG = "software"


def make_license_key() -> str:
    """Демонстрационный цифровой ключ вида XXXXX-XXXXX-XXXXX-XXXXX (случайный, настоящей лицензией не является)."""
    return "-".join("".join(secrets.choice(KEY_ALPHABET) for _ in range(5)) for _ in range(4))


def sniff_image(data: bytes):
    """Определяет тип картинки по первым байтам (а не по имени файла, которое можно подделать)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def excel_text(value) -> str:
    """Текст для ячейки Excel. Значения, начинающиеся с = + - @, получают апостроф: иначе Excel выполнит их
    как формулу (так называемая «CSV/формульная инъекция» через ФИО или адрес покупателя)."""
    text = _XML_BAD.sub("", str(value if value is not None else ""))
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def xlsx_bytes(sheet_name, header, rows, widths):
    """Минимальный .xlsx без внешних библиотек (xlsx — это zip из нескольких XML-файлов)."""
    def col(n):
        name = ""
        while True:
            n, r = divmod(n, 26)
            name = chr(65 + r) + name
            if n == 0:
                return name
            n -= 1

    def cell(c, r, value, style):
        ref = f"{col(c)}{r}"
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f'<c r="{ref}" s="{style}"><v>{value}</v></c>'
        return (f'<c r="{ref}" t="inlineStr" s="{1 if style == 1 else 0}"><is>'
                f'<t xml:space="preserve">{xml_escape(excel_text(value))}</t></is></c>')

    lines = ["".join(cell(i, 1, h, 1) for i, h in enumerate(header))]
    for r, row in enumerate(rows, start=2):
        lines.append("".join(cell(i, r, v, 2) for i, v in enumerate(row)))
    sheet_rows = "".join(f'<row r="{i}">{x}</row>' for i, x in enumerate(lines, start=1))
    cols = "".join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths, start=1))
    last = f"{col(len(header) - 1)}{len(rows) + 1}"
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<?xml version="1.0" encoding="UTF-8"?><workbook {ns} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{xml_escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": f'<?xml version="1.0" encoding="UTF-8"?><styleSheet {ns}>'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            '<xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>',
        "xl/worksheets/sheet1.xml": f'<?xml version="1.0" encoding="UTF-8"?><worksheet {ns}>'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
            f'<cols>{cols}</cols><sheetData>{sheet_rows}</sheetData><autoFilter ref="A1:{last}"/></worksheet>',
    }
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


def luhn_ok(number: str) -> bool:
    """Проверка номера карты по алгоритму Луна."""
    digits = [int(c) for c in number][::-1]
    total = sum(d if i % 2 == 0 else (d * 2 - 9 if d * 2 > 9 else d * 2) for i, d in enumerate(digits))
    return len(digits) >= 13 and total % 10 == 0


def create_app(db_path=None, upload_dir=None):
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    app = Flask(__name__, static_folder=static_dir, static_url_path="/static")
    app.json.sort_keys = False   # характеристики товара показываются в том порядке, в котором заданы
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-change-me-in-production"),
        DB_PATH=db_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "gamestore.db"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        JSON_AS_ASCII=False,
        MAX_CONTENT_LENGTH=3 * 1024 * 1024,      # запросы больше 3 МБ отклоняются (загрузка фото — до 2 МБ)
    )
    # загруженные фото лежат рядом с базой данных, в папке uploads
    app.config["UPLOAD_DIR"] = upload_dir or os.path.join(os.path.dirname(app.config["DB_PATH"]), "uploads")
    database.init_db(app.config["DB_PATH"])

    # ---------- работа с БД и пользователем ----------
    def get_db():
        if "db" not in g:
            g.db = database.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    def current_user():
        uid = session.get("uid")
        if not uid:
            return None
        return get_db().execute("SELECT id, email, name, role FROM users WHERE id = ?", (uid,)).fetchone()

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            user = current_user()
            if not user:
                raise ApiError(401, "Войдите в аккаунт, чтобы продолжить", "unauthorized")
            g.user = user
            return fn(*a, **kw)
        return wrapper

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if g.user["role"] != "admin":
                raise ApiError(403, "Недостаточно прав", "forbidden")
            return fn(*a, **kw)
        return wrapper

    def body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError(400, "Ожидается JSON-объект в теле запроса", "bad_request")
        return data

    def need_int(data, key, label, minimum=None):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value)
            else:
                raise ApiError(400, f"Поле «{label}» должно быть целым числом", "validation")
        if minimum is not None and value < minimum:
            raise ApiError(400, f"Поле «{label}» должно быть не меньше {minimum}", "validation")
        return value

    def need_str(data, key, label, max_len=200):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ApiError(400, f"Заполните поле «{label}»", "validation")
        value = value.strip()
        if len(value) > max_len:
            raise ApiError(400, f"Поле «{label}» слишком длинное (максимум {max_len})", "validation")
        return value

    def product_dict(row):
        d = dict(row)
        d["specs"] = json.loads(d["specs"] or "{}")
        d["in_stock"] = d["stock"] > 0
        d["is_active"] = bool(d["is_active"])
        d["is_digital"] = d.get("category_slug") == SOFTWARE_SLUG
        image = d.get("image")
        d["image"] = (image if image and image.startswith("/static/")
                      else f"/uploads/{image}" if image else None)
        old_price = d.get("old_price")
        d["old_price"] = old_price
        d["discount_percent"] = (round((old_price - d["price"]) / old_price * 100)
                                 if old_price is not None and old_price > d["price"] else 0)
        return d

    def attach_tags(conn, items):
        """Добавляет каждому товару-словарю список его тегов (одним запросом на пачку)."""
        for i in range(0, len(items), 500):
            chunk = items[i:i + 500]
            marks = ",".join("?" * len(chunk))
            by_product = {}
            for r in conn.execute(
                    "SELECT pt.product_id, t.slug, t.name, t.icon FROM product_tags pt JOIN tags t ON t.id = pt.tag_id "
                    f"WHERE pt.product_id IN ({marks}) ORDER BY t.id", [it["id"] for it in chunk]):
                by_product.setdefault(r["product_id"], []).append({"slug": r["slug"], "name": r["name"], "icon": r["icon"]})
            for it in chunk:
                it["tags"] = by_product.get(it["id"], [])
        return items

    PRODUCT_SELECT = (
        "SELECT p.*, c.slug AS category_slug, c.name AS category_name, c.icon AS category_icon, "
        "(SELECT ROUND(AVG(r.rating), 1) FROM reviews r WHERE r.product_id = p.id) AS rating, "
        "(SELECT COUNT(*) FROM reviews r WHERE r.product_id = p.id) AS reviews_count "
        "FROM products p JOIN categories c ON c.id = p.category_id "
    )

    def notify(conn, user_id, text, link="#/orders"):
        conn.execute("INSERT INTO notifications (user_id, text, link) VALUES (?, ?, ?)", (user_id, text, link))

    # ---------- обработка ошибок (единая JSON-схема) ----------
    @app.errorhandler(ApiError)
    def on_api_error(e):
        return jsonify({"error": e.message, "code": e.code}), e.status

    @app.errorhandler(HTTPException)
    def on_http_error(e):
        if request.path.startswith("/api/"):
            messages = {400: "Некорректный запрос", 404: "Ресурс не найден",
                        405: "Метод не поддерживается для этого адреса",
                        413: "Слишком большой запрос", 415: "Неподдерживаемый тип данных"}
            return jsonify({"error": messages.get(e.code, e.name), "code": e.name.lower().replace(" ", "_")}), e.code
        return e

    @app.errorhandler(Exception)
    def on_unexpected(e):
        app.logger.exception("Необработанная ошибка")
        return jsonify({"error": "Внутренняя ошибка сервера", "code": "internal"}), 500

    # ---------- страница ----------
    @app.route("/", methods=["GET"])
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/art/<path:filename>")
    @app.get("/style.css")
    @app.get("/app.js")
    @app.get("/banner.jpg")
    def legacy_static(filename=None):
        """Совместимые адреса статики для старых ссылок и клиентов."""
        requested = f"art/{filename}" if request.path.startswith("/art/") else (filename or request.path.lstrip("/"))
        return send_from_directory(app.static_folder, requested)

    @app.get("/bg.jpg")
    def background_photo():
        """Фоновое фото сайта. Если файла static/bg.jpg нет — отвечаем пустым 204 (без ошибки в консоли)."""
        if os.path.exists(os.path.join(app.static_folder, "bg.jpg")):
            return send_from_directory(app.static_folder, "bg.jpg")
        return "", 204

    @app.get("/uploads/<path:name>")
    def uploaded_photo(name):
        """Фото товаров, загруженные администратором. Отдаём только файлы со «случайным» именем из нашей папки."""
        if not UPLOAD_NAME_RE.match(name):
            raise ApiError(404, "Файл не найден", "not_found")
        resp = send_from_directory(app.config["UPLOAD_DIR"], name, max_age=3600)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    # ---------- аккаунты ----------
    @app.post("/api/register")
    def register():
        data = body()
        email = need_str(data, "email", "Email").lower()
        name = need_str(data, "name", "Имя", 60)
        password = data.get("password")
        if not EMAIL_RE.match(email):
            raise ApiError(400, "Введите корректный email", "validation")
        if not isinstance(password, str) or len(password) < 6:
            raise ApiError(400, "Пароль должен содержать не менее 6 символов", "validation")
        conn = get_db()
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise ApiError(409, "Пользователь с таким email уже существует", "conflict")
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, name) VALUES (?, ?, ?)",
            (email, generate_password_hash(password), name),
        )
        session.clear()
        session["uid"] = cur.lastrowid
        return jsonify({"user": {"id": cur.lastrowid, "email": email, "name": name, "role": "user"}}), 201

    @app.post("/api/login")
    def login():
        data = body()
        email = str(data.get("email", "")).strip().lower()
        row = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not row or not check_password_hash(row["password_hash"], str(data.get("password", ""))):
            raise ApiError(401, "Неверный email или пароль", "bad_credentials")
        session.clear()
        session["uid"] = row["id"]
        return jsonify({"user": {"id": row["id"], "email": row["email"], "name": row["name"], "role": row["role"]}})

    @app.post("/api/logout")
    def logout():
        session.clear()
        return jsonify({"ok": True})

    @app.get("/api/me")
    def me():
        user = current_user()
        return jsonify({"user": dict(user) if user else None})

    # ---------- каталог ----------
    @app.get("/api/categories")
    def categories():
        rows = get_db().execute(
            "SELECT c.id, c.slug, c.name, c.icon, "
            "(SELECT COUNT(*) FROM products p WHERE p.category_id = c.id AND p.is_active = 1) AS count "
            "FROM categories c ORDER BY c.id"
        ).fetchall()
        return jsonify([dict(r) for r in rows])

    @app.get("/api/products")
    def products():
        where, args = ["p.is_active = 1"], []
        cat = request.args.get("category")
        if cat:
            where.append("c.slug = ?")
            args.append(cat)
        q = (request.args.get("q") or "").strip().lower()
        if q:
            where.append("(LOWER(p.name) LIKE ? OR LOWER(p.brand) LIKE ? OR LOWER(p.description) LIKE ?)")
            args += [f"%{q}%"] * 3
        for key, op in (("min_price", ">="), ("max_price", "<=")):
            raw = request.args.get(key)
            if raw not in (None, ""):
                if not raw.isdigit():
                    raise ApiError(400, "Цена в фильтре должна быть числом", "validation")
                where.append(f"p.price {op} ?")
                args.append(int(raw))
        tag = request.args.get("tag")
        if tag:
            where.append("EXISTS (SELECT 1 FROM product_tags pt JOIN tags t ON t.id = pt.tag_id "
                         "WHERE pt.product_id = p.id AND t.slug = ?)")
            args.append(tag)
        if request.args.get("in_stock") == "1":
            where.append("p.stock > 0")
        order = {
            "price_asc": "p.price ASC", "price_desc": "p.price DESC",
            "name": "p.name COLLATE NOCASE ASC", "new": "p.id DESC",
            "rating": "rating IS NULL, rating DESC, reviews_count DESC, p.id ASC",
        }.get(request.args.get("sort"), "p.id ASC")
        rows = get_db().execute(
            PRODUCT_SELECT + "WHERE " + " AND ".join(where) + f" ORDER BY {order}", args
        ).fetchall()
        return jsonify(attach_tags(get_db(), [product_dict(r) for r in rows]))

    @app.get("/api/tags")
    def tags_list():
        rows = get_db().execute(
            "SELECT t.slug, t.name, t.icon, (SELECT COUNT(*) FROM product_tags pt JOIN products p ON p.id = pt.product_id "
            "WHERE pt.tag_id = t.id AND p.is_active = 1) AS count FROM tags t ORDER BY t.id").fetchall()
        return jsonify([dict(r) for r in rows])

    @app.get("/api/products/<int:pid>")
    def product(pid):
        row = get_db().execute(PRODUCT_SELECT + "WHERE p.id = ? AND p.is_active = 1", (pid,)).fetchone()
        if not row:
            raise ApiError(404, "Товар не найден", "not_found")
        return jsonify(attach_tags(get_db(), [product_dict(row)])[0])

    # ---------- корзина ----------
    def cart_payload(user_id):
        rows = get_db().execute(
            "SELECT ci.product_id, ci.qty, p.name, p.brand, p.price, p.stock, p.is_active, "
            "c.icon AS category_icon FROM cart_items ci "
            "JOIN products p ON p.id = ci.product_id JOIN categories c ON c.id = p.category_id "
            "WHERE ci.user_id = ? ORDER BY ci.rowid", (user_id,)
        ).fetchall()
        items = [dict(r) for r in rows]
        for it in items:
            it["subtotal"] = it["price"] * it["qty"]
        return {"items": items, "total": sum(i["subtotal"] for i in items),
                "count": sum(i["qty"] for i in items)}

    def active_product(pid):
        row = get_db().execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (pid,)).fetchone()
        if not row:
            raise ApiError(404, "Товар не найден", "not_found")
        return row

    @app.get("/api/cart")
    @login_required
    def cart_get():
        return jsonify(cart_payload(g.user["id"]))

    @app.post("/api/cart")
    @login_required
    def cart_add():
        data = body()
        pid = need_int(data, "product_id", "Товар", 1)
        qty = need_int(data, "qty", "Количество", 1) if "qty" in data else 1
        product_row = active_product(pid)
        conn = get_db()
        existing = conn.execute("SELECT qty FROM cart_items WHERE user_id = ? AND product_id = ?",
                                (g.user["id"], pid)).fetchone()
        new_qty = qty + (existing["qty"] if existing else 0)
        if product_row["stock"] < 1:
            raise ApiError(409, "Товара нет в наличии", "out_of_stock")
        if new_qty > product_row["stock"]:
            raise ApiError(409, f"В наличии только {product_row['stock']} шт.", "out_of_stock")
        conn.execute(
            "INSERT INTO cart_items (user_id, product_id, qty) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, product_id) DO UPDATE SET qty = excluded.qty",
            (g.user["id"], pid, new_qty),
        )
        return jsonify(cart_payload(g.user["id"])), 201

    @app.patch("/api/cart/<int:pid>")
    @login_required
    def cart_set(pid):
        qty = need_int(body(), "qty", "Количество", 1)
        product_row = active_product(pid)
        if qty > product_row["stock"]:
            raise ApiError(409, f"В наличии только {product_row['stock']} шт.", "out_of_stock")
        cur = get_db().execute("UPDATE cart_items SET qty = ? WHERE user_id = ? AND product_id = ?",
                               (qty, g.user["id"], pid))
        if cur.rowcount == 0:
            raise ApiError(404, "Товара нет в корзине", "not_found")
        return jsonify(cart_payload(g.user["id"]))

    @app.delete("/api/cart/<int:pid>")
    @login_required
    def cart_remove(pid):
        get_db().execute("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (g.user["id"], pid))
        return jsonify(cart_payload(g.user["id"]))

    # ---------- заказы и имитация оплаты ----------
    def order_dict(conn, row, with_keys=True):
        """Заказ со списком позиций. Цифровые ключи видит только владелец (with_keys) и только пока заказ не отменён."""
        d = dict(row)
        d["status_label"] = STATUS_LABELS.get(d["status"], d["status"])
        items = []
        for i in conn.execute("SELECT product_id, name, price, qty, license_key FROM order_items "
                              "WHERE order_id = ? ORDER BY id", (row["id"],)):
            item = dict(i)
            raw = item.pop("license_key")
            item["is_digital"] = bool(raw)
            item["keys"] = raw.split("\n") if raw and with_keys and d["status"] != "cancelled" else []
            items.append(item)
        d["items"] = items
        return d

    @app.post("/api/orders")
    @login_required
    def checkout():
        data = body()
        full_name = need_str(data, "full_name", "ФИО", 100)
        phone = need_str(data, "phone", "Телефон", 20)
        address = need_str(data, "address", "Адрес доставки", 250)
        if not PHONE_RE.match(phone):
            raise ApiError(400, "Введите корректный номер телефона", "validation")
        card = re.sub(r"\D", "", str(data.get("card_number", "")))
        if not luhn_ok(card):
            raise ApiError(400, "Некорректный номер карты", "validation")
        exp = str(data.get("card_exp", "")).strip()
        m = re.match(r"^(0[1-9]|1[0-2])/(\d{2})$", exp)
        if not m:
            raise ApiError(400, "Срок действия карты укажите в формате ММ/ГГ", "validation")
        cvv = str(data.get("card_cvv", "")).strip()
        if not re.match(r"^\d{3}$", cvv):
            raise ApiError(400, "CVV должен состоять из 3 цифр", "validation")

        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")  # блокируем запись: защита от продажи одного товара дважды
        try:
            items = conn.execute(
                "SELECT ci.product_id, ci.qty, p.name, p.price, p.stock, p.is_active, c.slug AS category_slug "
                "FROM cart_items ci JOIN products p ON p.id = ci.product_id "
                "JOIN categories c ON c.id = p.category_id WHERE ci.user_id = ?",
                (g.user["id"],)).fetchall()
            if not items:
                raise ApiError(400, "Корзина пуста", "empty_cart")
            for it in items:
                if not it["is_active"] or it["stock"] < it["qty"]:
                    raise ApiError(409, f"Товара «{it['name']}» недостаточно на складе "
                                        f"(доступно: {it['stock'] if it['is_active'] else 0})", "out_of_stock")
            subtotal = sum(it["price"] * it["qty"] for it in items)
            promo = find_promo(conn, data.get("promo_code"), g.user["id"])
            discount = subtotal * promo["percent"] // 100 if promo else 0
            total = subtotal - discount
            if card == DECLINED_TEST_CARD:  # имитация отказа банка
                raise ApiError(402, "Платёж отклонён банком. Попробуйте другую карту", "payment_declined")
            cur = conn.execute(
                "INSERT INTO orders (user_id, status, total, subtotal, discount, promo_code, full_name, phone, "
                "address, payment_last4) VALUES (?, 'paid', ?, ?, ?, ?, ?, ?, ?, ?)",
                (g.user["id"], total, subtotal, discount, promo["code"] if promo else None,
                 full_name, phone, address, card[-4:]))
            if promo and promo["single_use"]:   # одноразовый код сгорает только при успешной оплате
                conn.execute("UPDATE promo_codes SET used_at = datetime('now') WHERE code = ?", (promo["code"],))
            oid = cur.lastrowid
            has_keys = False
            for it in items:
                keys = None
                if it["category_slug"] == SOFTWARE_SLUG:        # цифровой товар: по одному ключу на каждую штуку
                    keys = "\n".join(make_license_key() for _ in range(it["qty"]))
                    has_keys = True
                conn.execute("INSERT INTO order_items (order_id, product_id, name, price, qty, license_key) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             (oid, it["product_id"], it["name"], it["price"], it["qty"], keys))
                conn.execute("UPDATE products SET stock = stock - ? WHERE id = ?", (it["qty"], it["product_id"]))
            conn.execute("DELETE FROM cart_items WHERE user_id = ?", (g.user["id"],))
            notify(conn, g.user["id"], f"Заказ №{oid} оплачен на сумму {total:,} ₸".replace(",", " ")
                   + (". Цифровые ключи — в разделе «Мои заказы»" if has_keys else ""))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        order = order_dict(conn, conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone())
        return jsonify(order), 201

    @app.get("/api/orders")
    @login_required
    def my_orders():
        conn = get_db()
        rows = conn.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (g.user["id"],)).fetchall()
        return jsonify([order_dict(conn, r) for r in rows])

    def change_status(conn, order_id, new_status, owner_id=None):
        """Меняет статус заказа по правилам STATUS_FLOW; при отмене возвращает товар на склад."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not order or (owner_id is not None and order["user_id"] != owner_id):
                raise ApiError(404, "Заказ не найден", "not_found")
            if new_status not in STATUS_FLOW:
                raise ApiError(400, "Неизвестный статус заказа", "validation")
            if new_status not in STATUS_FLOW[order["status"]]:
                raise ApiError(409, f"Нельзя перевести заказ из статуса «{order['status']}» в «{new_status}»",
                               "bad_transition")
            if new_status == "cancelled":
                for it in conn.execute("SELECT product_id, qty FROM order_items WHERE order_id = ?", (order_id,)):
                    conn.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (it["qty"], it["product_id"]))
            conn.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
            notify(conn, order["user_id"], f"Заказ №{order_id}: статус изменён на «{STATUS_LABELS[new_status]}»")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        # ключи в ответе только владельцу заказа (администратор их не видит)
        return order_dict(conn, conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone(),
                          with_keys=owner_id is not None)

    @app.post("/api/orders/<int:oid>/cancel")
    @login_required
    def cancel_my_order(oid):
        conn = get_db()
        order = conn.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?", (oid, g.user["id"])).fetchone()
        if not order:
            raise ApiError(404, "Заказ не найден", "not_found")
        if order["status"] != "paid":
            raise ApiError(409, "Отменить можно только заказ, который ещё не передан в сборку", "bad_transition")
        return jsonify(change_status(conn, oid, "cancelled", g.user["id"]))

    # ---------- отзывы и рейтинг ----------
    def reviews_payload(conn, pid):
        uid = session.get("uid")
        rows = conn.execute(
            "SELECT r.id, r.rating, r.text, r.created_at, r.user_id, u.name AS user_name, "
            "EXISTS (SELECT 1 FROM order_items oi JOIN orders o ON o.id = oi.order_id WHERE o.user_id = r.user_id "
            "AND oi.product_id = r.product_id AND o.status != 'cancelled') AS verified "
            "FROM reviews r JOIN users u ON u.id = r.user_id WHERE r.product_id = ? ORDER BY r.id DESC", (pid,)).fetchall()
        items = [{"id": r["id"], "rating": r["rating"], "text": r["text"], "created_at": r["created_at"],
                  "user_name": r["user_name"], "verified": bool(r["verified"]), "mine": r["user_id"] == uid}
                 for r in rows]
        count = len(items)
        return {"count": count, "average": round(sum(i["rating"] for i in items) / count, 1) if count else None,
                "distribution": {str(n): sum(1 for i in items if i["rating"] == n) for n in range(5, 0, -1)},
                "items": items, "logged_in": uid is not None, "reviewed": any(i["mine"] for i in items)}

    @app.get("/api/products/<int:pid>/reviews")
    def reviews_get(pid):
        active_product(pid)
        return jsonify(reviews_payload(get_db(), pid))

    @app.post("/api/products/<int:pid>/reviews")
    @login_required
    def reviews_post(pid):
        """Оставить отзыв. Один отзыв на товар от пользователя: повторная отправка обновляет прежний."""
        data = body()
        active_product(pid)
        rating = need_int(data, "rating", "Оценка", 1)
        if rating > 5:
            raise ApiError(400, "Оценка — от 1 до 5", "validation")
        text = str(data.get("text") or "").strip()
        if len(text) > 1000:
            raise ApiError(400, "Отзыв слишком длинный (максимум 1000 символов)", "validation")
        conn = get_db()
        conn.execute(
            "INSERT INTO reviews (product_id, user_id, rating, text) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(product_id, user_id) DO UPDATE SET rating = excluded.rating, text = excluded.text, "
            "created_at = datetime('now')", (pid, g.user["id"], rating, text))
        return jsonify(reviews_payload(conn, pid)), 201

    @app.delete("/api/reviews/<int:rid>")
    @login_required
    def reviews_delete(rid):
        conn = get_db()
        row = conn.execute("SELECT user_id, product_id FROM reviews WHERE id = ?", (rid,)).fetchone()
        if not row:
            raise ApiError(404, "Отзыв не найден", "not_found")
        if row["user_id"] != g.user["id"] and g.user["role"] != "admin":
            raise ApiError(403, "Можно удалить только свой отзыв", "forbidden")
        conn.execute("DELETE FROM reviews WHERE id = ?", (rid,))
        return jsonify(reviews_payload(conn, row["product_id"]))

    # ---------- сравнение товаров ----------
    @app.get("/api/compare")
    def compare():
        """Сравнение 2–4 товаров: сервер сводит характеристики в таблицу и отмечает строки, где значения совпадают."""
        raw = [x for x in (request.args.get("ids") or "").split(",") if x.strip()]
        if not all(x.strip().isdigit() for x in raw):
            raise ApiError(400, "Список товаров должен состоять из чисел", "validation")
        ids = list(dict.fromkeys(int(x) for x in raw))
        if not 2 <= len(ids) <= 4:
            raise ApiError(400, "Выберите для сравнения от 2 до 4 товаров", "validation")
        conn = get_db()
        found = {r["id"]: product_dict(r) for r in conn.execute(
            PRODUCT_SELECT + f"WHERE p.is_active = 1 AND p.id IN ({','.join('?' * len(ids))})", ids)}
        if len(found) != len(ids):
            raise ApiError(404, "Один из товаров не найден", "not_found")
        products = attach_tags(conn, [found[i] for i in ids])
        keys = []
        for p in products:
            keys += [k for k in p["specs"] if k not in keys]
        rows = []
        for k in keys:
            values = [p["specs"].get(k, "—") for p in products]
            rows.append({"key": k, "values": values, "same": len(set(values)) == 1})
        return jsonify({"products": products, "rows": rows,
                        "same_category": len({p["category_slug"] for p in products}) == 1})

    # ---------- уведомления ----------
    @app.get("/api/notifications")
    @login_required
    def notifications_get():
        conn = get_db()
        rows = conn.execute("SELECT id, text, link, is_read, created_at FROM notifications WHERE user_id = ? "
                            "ORDER BY id DESC LIMIT 30", (g.user["id"],)).fetchall()
        unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
                              (g.user["id"],)).fetchone()[0]
        return jsonify({"unread": unread, "items": [{**dict(r), "is_read": bool(r["is_read"])} for r in rows]})

    @app.post("/api/notifications/read")
    @login_required
    def notifications_read():
        get_db().execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (g.user["id"],))
        return jsonify({"unread": 0})

    # ---------- избранное ----------
    def fav_ids(conn, uid):
        return [r[0] for r in conn.execute(
            "SELECT product_id FROM favorites WHERE user_id = ? ORDER BY product_id", (uid,))]

    @app.get("/api/favorites")
    @login_required
    def favorites_get():
        conn = get_db()
        rows = conn.execute(
            PRODUCT_SELECT + "JOIN favorites f ON f.product_id = p.id "
            "WHERE f.user_id = ? AND p.is_active = 1 ORDER BY p.id", (g.user["id"],)).fetchall()
        return jsonify({"ids": fav_ids(conn, g.user["id"]), "products": attach_tags(conn, [product_dict(r) for r in rows])})

    @app.post("/api/favorites")
    @login_required
    def favorites_add():
        pid = need_int(body(), "product_id", "Товар", 1)
        active_product(pid)
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO favorites (user_id, product_id) VALUES (?, ?)", (g.user["id"], pid))
        return jsonify({"ids": fav_ids(conn, g.user["id"])}), 201

    @app.delete("/api/favorites/<int:pid>")
    @login_required
    def favorites_remove(pid):
        conn = get_db()
        conn.execute("DELETE FROM favorites WHERE user_id = ? AND product_id = ?", (g.user["id"], pid))
        return jsonify({"ids": fav_ids(conn, g.user["id"])})

    # ---------- промокоды, колесо удачи, профиль ----------
    def find_promo(conn, raw, user_id):
        """Возвращает строку промокода, None (если поле пустое) или бросает понятную ошибку."""
        code = str(raw or "").strip().upper()
        if not code:
            return None
        row = conn.execute(
            "SELECT *, (expires_at IS NOT NULL AND expires_at < datetime('now')) AS expired "
            "FROM promo_codes WHERE code = ?", (code,)).fetchone()
        if not row or row["user_id"] not in (None, user_id):   # чужие персональные коды «не существуют»
            raise ApiError(400, "Такого промокода нет", "promo_invalid")
        if row["single_use"] and row["used_at"]:
            raise ApiError(400, "Этот промокод уже использован", "promo_invalid")
        if row["expired"]:
            raise ApiError(400, "Срок действия промокода истёк", "promo_invalid")
        return row

    @app.post("/api/promo/check")
    @login_required
    def promo_check():
        promo = find_promo(get_db(), body().get("code"), g.user["id"])
        if not promo:
            raise ApiError(400, "Введите промокод", "promo_invalid")
        subtotal = cart_payload(g.user["id"])["total"]
        discount = subtotal * promo["percent"] // 100
        return jsonify({"code": promo["code"], "percent": promo["percent"], "subtotal": subtotal,
                        "discount": discount, "total": subtotal - discount})

    @app.post("/api/wheel/spin")
    @login_required
    def wheel_spin():
        """Колесо удачи: одно вращение в сутки. Результат определяет СЕРВЕР, а не браузер."""
        conn = get_db()
        percent = random.choices([p for p, _ in WHEEL], weights=[w for _, w in WHEEL])[0]
        try:   # PRIMARY KEY (user_id, spun_on) не даёт крутить дважды, даже при гонке запросов
            conn.execute(f"INSERT INTO wheel_spins (user_id, spun_on, percent) VALUES (?, {KZ_TODAY}, ?)",
                         (g.user["id"], percent))
        except sqlite3.IntegrityError:
            raise ApiError(409, "Сегодня вы уже крутили колесо. Приходите завтра!", "already_spun")
        code = None
        if percent:
            code = f"WIN{percent}-{secrets.token_hex(3).upper()}"
            conn.execute(
                "INSERT INTO promo_codes (code, percent, user_id, single_use, expires_at, source) "
                f"VALUES (?, ?, ?, 1, datetime('now', '+{WHEEL_CODE_DAYS} days'), 'wheel')",
                (code, percent, g.user["id"]))
            conn.execute(f"UPDATE wheel_spins SET code = ? WHERE user_id = ? AND spun_on = {KZ_TODAY}",
                         (code, g.user["id"]))
            notify(conn, g.user["id"], f"Вы выиграли скидку {percent}%! Промокод {code} действует {WHEEL_CODE_DAYS} дней",
                   "#/profile")
        return jsonify({"percent": percent, "code": code, "valid_days": WHEEL_CODE_DAYS})

    @app.get("/api/profile")
    @login_required
    def profile():
        conn, uid = get_db(), g.user["id"]
        stat = conn.execute("SELECT COALESCE(SUM(total), 0) AS spent, COUNT(*) AS n FROM orders "
                            "WHERE user_id = ? AND status != 'cancelled'", (uid,)).fetchone()
        spin = conn.execute(f"SELECT percent, code FROM wheel_spins WHERE user_id = ? AND spun_on = {KZ_TODAY}",
                            (uid,)).fetchone()
        promos = conn.execute(
            "SELECT code, percent, expires_at FROM promo_codes WHERE user_id = ? AND used_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > datetime('now')) ORDER BY expires_at", (uid,)).fetchall()
        return jsonify({
            "user": dict(g.user), "spent": stat["spent"], "orders": stat["n"], "rank": rank_info(stat["spent"]),
            "can_spin": spin is None, "last_spin": dict(spin) if spin else None,
            "promos": [dict(p) for p in promos], "favorites": len(fav_ids(conn, uid)),
        })

    # ---------- конструктор сборки ПК ----------
    def load_parts(conn):
        """Все активные комплектующие, разложенные по слотам конструктора (дешёвые сверху)."""
        parts = {slot: [] for slot, _, _ in BUILD_SLOTS}
        for r in conn.execute(PRODUCT_SELECT + "WHERE p.is_active = 1 ORDER BY p.price").fetchall():
            kind = part_kind(r)
            if kind:
                parts[kind].append(product_dict(r))
        return parts

    def build_response(conn, chosen, parts=None):
        """Полный ответ конструктора: итог, проблемы, мощность и карта несовместимых деталей для каждого слота."""
        rep = build_report(chosen)
        parts = parts or load_parts(conn)
        incompatible = {}
        for slot in ("cpu", "motherboard", "ram", "gpu", "psu"):
            bad = {}
            for cand in parts[slot]:
                if chosen.get(slot, {}).get("id") == cand["id"]:
                    continue
                trial = build_report({**chosen, slot: cand})     # «а что, если взять именно эту деталь?»
                reasons = [text for kind, text in trial["issues"] if slot in ISSUE_SLOTS.get(kind, ())]
                if reasons:
                    bad[str(cand["id"])] = reasons[0]
            incompatible[slot] = bad
        issues = [text for _, text in rep["issues"]]
        missing = [label for slot, label, _ in BUILD_SLOTS if slot != "storage" and slot not in chosen]
        return {
            "parts": [{"slot": s_, "label": l, "icon": i, "id": chosen[s_]["id"], "name": chosen[s_]["name"],
                       "price": chosen[s_]["price"]} for s_, l, i in BUILD_SLOTS if s_ in chosen],
            "total": sum(p["price"] for p in chosen.values()), "missing": missing, "issues": issues,
            "warnings": rep["warnings"], "power": rep["power"], "incompatible": incompatible,
            "ok": not missing and not issues,
            # условная экономия: сколько «стоила бы» такая же сборка в магазине готовых ПК (допущение: наценка за сборку)
            "markup_pct": ASSEMBLY_MARKUP_PCT,
            "savings": sum(p["price"] for p in chosen.values()) * ASSEMBLY_MARKUP_PCT // 100,
        }

    @app.get("/api/builder/parts")
    def builder_parts():
        """Каталог комплектующих для мастера: слоты и детали с тегами."""
        conn = get_db()
        parts = load_parts(conn)
        for items in parts.values():
            attach_tags(conn, items)
        return jsonify({"slots": [{"slot": s_, "label": l, "icon": i, "required": s_ != "storage"}
                                  for s_, l, i in BUILD_SLOTS], "parts": parts})

    @app.get("/api/builder/presets")
    def builder_presets():
        return jsonify(BUILD_PRESETS)

    @app.post("/api/builder/check")
    def builder_check():
        """Проверяет совместимость выбранных комплектующих. Доступно и гостям."""
        data = body()
        conn = get_db()
        chosen = {}
        for slot, label, _ in BUILD_SLOTS:
            if data.get(slot) in (None, "", 0):
                continue
            pid = need_int(data, slot, label, 1)
            row = conn.execute(PRODUCT_SELECT + "WHERE p.id = ? AND p.is_active = 1", (pid,)).fetchone()
            if not row:
                raise ApiError(404, f"Товар для слота «{label}» не найден", "not_found")
            if part_kind(row) != slot:
                raise ApiError(400, f"«{row['name']}» нельзя поставить в слот «{label}»", "validation")
            chosen[slot] = product_dict(row)
        return jsonify(build_response(conn, chosen))

    @app.post("/api/builder/auto")
    def builder_auto():
        """Автоподбор: лучшая совместимая сборка в рамках бюджета.
        Перебираем все комбинации в наличии (их немного), отбрасываем несовместимые и выбираем максимум «оценки»:
        цена видеокарты и процессора — главный вклад (цена служит приближением производительности)."""
        budget = need_int(body(), "budget", "Бюджет", 1)
        conn = get_db()
        parts = load_parts(conn)
        pool = {slot: [p for p in items if p["stock"] > 0] for slot, items in parts.items()}
        best, best_key, cheapest = None, None, None
        for cpu in pool["cpu"]:
            for mb in pool["motherboard"]:
                if not socket_ok(cpu, mb):
                    continue
                for ram in pool["ram"]:
                    if not memory_ok(ram, mb):
                        continue
                    for gpu in pool["gpu"]:
                        need = power_need(cpu, gpu)
                        for psu in pool["psu"]:
                            if need and watts(psu["specs"].get("Мощность")) < need[1]:
                                continue
                            for ssd in pool["storage"]:
                                total = cpu["price"] + mb["price"] + ram["price"] + gpu["price"] + psu["price"] + ssd["price"]
                                if cheapest is None or total < cheapest:
                                    cheapest = total
                                if total > budget:
                                    continue
                                score = (gpu["price"] + 0.6 * cpu["price"] + 0.15 * (ram["price"] + ssd["price"])
                                         + 0.1 * (mb["price"] + psu["price"]))
                                key = (score, -total)               # при равной оценке берём дешевле
                                if best_key is None or key > best_key:
                                    best_key = key
                                    best = {"cpu": cpu, "motherboard": mb, "ram": ram, "gpu": gpu, "psu": psu, "storage": ssd}
        if best is None:
            if cheapest is None:
                raise ApiError(409, "Не удалось подобрать сборку: нужных деталей нет в наличии", "no_parts")
            raise ApiError(409, f"Бюджет слишком мал: самая дешёвая рабочая сборка стоит от "
                                f"{cheapest:,} ₸".replace(",", " "), "budget_too_low")
        result = build_response(conn, best, parts)
        result.update({"budget": budget, "left": budget - result["total"],
                       "ids": {slot: part["id"] for slot, part in best.items()}})
        return jsonify(result)

    # ---------- администрирование ----------
    def remove_photo(name):
        if name and UPLOAD_NAME_RE.match(name):
            try:
                os.remove(os.path.join(app.config["UPLOAD_DIR"], name))
            except OSError:
                pass

    @app.get("/api/admin/stats")
    @admin_required
    def admin_stats():
        conn = get_db()
        by_status = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM orders GROUP BY status")}
        revenue = conn.execute("SELECT COALESCE(SUM(total), 0) FROM orders WHERE status != 'cancelled'").fetchone()[0]
        top = conn.execute(
            "SELECT oi.name, SUM(oi.qty) AS sold, SUM(oi.qty * oi.price) AS revenue FROM order_items oi "
            "JOIN orders o ON o.id = oi.order_id WHERE o.status != 'cancelled' "
            "GROUP BY oi.product_id ORDER BY sold DESC, revenue DESC LIMIT 5").fetchall()
        low = conn.execute("SELECT id, name, stock FROM products WHERE is_active = 1 AND stock <= 5 "
                           "ORDER BY stock, name").fetchall()
        return jsonify({
            "revenue": revenue, "orders_total": sum(by_status.values()), "by_status": by_status,
            "users": conn.execute("SELECT COUNT(*) FROM users WHERE role = 'user'").fetchone()[0],
            "products": conn.execute("SELECT COUNT(*) FROM products WHERE is_active = 1").fetchone()[0],
            "top_products": [dict(r) for r in top], "low_stock": [dict(r) for r in low],
        })

    @app.get("/api/admin/sales")
    @admin_required
    def admin_sales():
        """Выручка по дням за последние N дней (по времени Казахстана) и по категориям. Отменённые заказы не считаются."""
        raw = request.args.get("days", "30")
        if not raw.isdigit() or not 7 <= int(raw) <= 90:
            raise ApiError(400, "Период — от 7 до 90 дней", "validation")
        days = int(raw)
        conn = get_db()
        today = date.fromisoformat(conn.execute(f"SELECT {KZ_TODAY}").fetchone()[0])
        start = today - timedelta(days=days - 1)
        local_day = "date(o.created_at, '+5 hours')"
        by_day = {r["d"]: r for r in conn.execute(
            f"SELECT {local_day} AS d, COUNT(*) AS n, COALESCE(SUM(o.total), 0) AS revenue FROM orders o "
            f"WHERE o.status != 'cancelled' AND {local_day} >= ? GROUP BY d", (start.isoformat(),))}
        series = []
        for i in range(days):          # дни без заказов тоже попадают в график (с нулём)
            d = (start + timedelta(days=i)).isoformat()
            r = by_day.get(d)
            series.append({"date": d, "orders": r["n"] if r else 0, "revenue": r["revenue"] if r else 0})
        cats = conn.execute(
            "SELECT c.name, c.icon, SUM(oi.price * oi.qty) AS revenue, SUM(oi.qty) AS sold FROM order_items oi "
            "JOIN orders o ON o.id = oi.order_id JOIN products p ON p.id = oi.product_id "
            f"JOIN categories c ON c.id = p.category_id WHERE o.status != 'cancelled' AND {local_day} >= ? "
            "GROUP BY c.id ORDER BY revenue DESC", (start.isoformat(),)).fetchall()
        return jsonify({"days": days, "series": series,
                        "total_revenue": sum(x["revenue"] for x in series), "total_orders": sum(x["orders"] for x in series),
                        "by_category": [dict(r) for r in cats]})

    @app.get("/api/admin/orders/export.xlsx")
    @admin_required
    def admin_orders_export():
        """Выгрузка всех заказов в Excel (.xlsx). Ключи цифровых товаров в выгрузку не попадают."""
        conn = get_db()
        rows = conn.execute("SELECT o.*, u.email AS user_email FROM orders o JOIN users u ON u.id = o.user_id "
                            "ORDER BY o.id").fetchall()
        out = []
        for r in rows:
            o = order_dict(conn, r, with_keys=False)
            goods = "; ".join(f"{i['name']} × {i['qty']}" for i in o["items"])
            out.append([o["id"], o["created_at"], o["full_name"], o["user_email"], o["phone"], o["address"],
                        o["status_label"], goods, o["subtotal"], o["discount"], o["total"], o["promo_code"] or ""])
        header = ["№ заказа", "Дата (UTC)", "Покупатель", "Email", "Телефон", "Адрес", "Статус", "Товары",
                  "Сумма до скидки, ₸", "Скидка, ₸", "Итого, ₸", "Промокод"]
        data = xlsx_bytes("Заказы", header, out, [10, 20, 26, 28, 18, 40, 14, 60, 18, 12, 14, 16])
        return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="gamestore_orders.xlsx"'})

    @app.get("/api/admin/orders")
    @admin_required
    def admin_orders():
        conn = get_db()
        rows = conn.execute("SELECT o.*, u.email AS user_email FROM orders o JOIN users u ON u.id = o.user_id "
                            "ORDER BY o.id DESC").fetchall()
        return jsonify([order_dict(conn, r, with_keys=False) for r in rows])

    @app.patch("/api/admin/orders/<int:oid>")
    @admin_required
    def admin_order_status(oid):
        status = need_str(body(), "status", "Статус", 20)
        return jsonify(change_status(get_db(), oid, status))

    @app.get("/api/admin/products")
    @admin_required
    def admin_products():
        rows = get_db().execute(PRODUCT_SELECT + "ORDER BY p.is_active DESC, p.id").fetchall()
        return jsonify(attach_tags(get_db(), [product_dict(r) for r in rows]))

    def parse_tags(data):
        """Список id тегов из поля tags (слаги или объекты со слагом). None — поле не передано, теги не трогаем."""
        if "tags" not in data:
            return None
        raw = data["tags"]
        if not isinstance(raw, list):
            raise ApiError(400, "Теги должны быть списком", "validation")
        ids = []
        for item in raw:
            slug = item.get("slug") if isinstance(item, dict) else item
            row = get_db().execute("SELECT id FROM tags WHERE slug = ?", (str(slug),)).fetchone()
            if not row:
                raise ApiError(400, f"Неизвестный тег: {slug}", "validation")
            ids.append(row["id"])
        return ids

    def set_tags(conn, pid, tag_ids):
        if tag_ids is None:
            return
        conn.execute("DELETE FROM product_tags WHERE product_id = ?", (pid,))
        conn.executemany("INSERT OR IGNORE INTO product_tags (product_id, tag_id) VALUES (?, ?)",
                         [(pid, t) for t in tag_ids])

    def parse_product_payload(data):
        name = need_str(data, "name", "Название", 150)
        category_id = need_int(data, "category_id", "Категория", 1)
        if not get_db().execute("SELECT 1 FROM categories WHERE id = ?", (category_id,)).fetchone():
            raise ApiError(400, "Такой категории не существует", "validation")
        specs = data.get("specs", {})
        if not isinstance(specs, dict):
            raise ApiError(400, "Характеристики должны быть объектом", "validation")
        raw_old = data.get("old_price")
        old_price = (None if raw_old is None or (isinstance(raw_old, str) and not raw_old.strip())
                     else need_int(data, "old_price", "Старая цена", 1))
        return (category_id, name, str(data.get("brand", "")).strip()[:60],
                str(data.get("description", "")).strip()[:2000],
                json.dumps({str(k): str(v) for k, v in specs.items()}, ensure_ascii=False),
                need_int(data, "price", "Цена", 1), old_price, need_int(data, "stock", "Остаток", 0))

    @app.post("/api/admin/products")
    @admin_required
    def admin_product_create():
        data = body()
        vals, tag_ids = parse_product_payload(data), parse_tags(data)
        cur = get_db().execute(
            "INSERT INTO products (category_id, name, brand, description, specs, price, old_price, stock) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", vals)
        set_tags(get_db(), cur.lastrowid, tag_ids)
        row = get_db().execute(PRODUCT_SELECT + "WHERE p.id = ?", (cur.lastrowid,)).fetchone()
        return jsonify(attach_tags(get_db(), [product_dict(row)])[0]), 201

    @app.put("/api/admin/products/<int:pid>")
    @admin_required
    def admin_product_update(pid):
        conn = get_db()
        if not conn.execute("SELECT 1 FROM products WHERE id = ?", (pid,)).fetchone():
            raise ApiError(404, "Товар не найден", "not_found")
        data = body()
        vals, tag_ids = parse_product_payload(data), parse_tags(data)
        conn.execute("UPDATE products SET category_id=?, name=?, brand=?, description=?, specs=?, price=?, old_price=?, stock=? "
                     "WHERE id = ?", vals + (pid,))
        set_tags(conn, pid, tag_ids)
        return jsonify(attach_tags(conn, [product_dict(conn.execute(PRODUCT_SELECT + "WHERE p.id = ?", (pid,)).fetchone())])[0])

    @app.delete("/api/admin/products/<int:pid>")
    @admin_required
    def admin_product_archive(pid):
        """«Мягкое» удаление: товар скрывается из каталога, но история заказов сохраняется."""
        conn = get_db()
        cur = conn.execute("UPDATE products SET is_active = 0 WHERE id = ?", (pid,))
        if cur.rowcount == 0:
            raise ApiError(404, "Товар не найден", "not_found")
        conn.execute("DELETE FROM cart_items WHERE product_id = ?", (pid,))
        return jsonify({"ok": True})

    @app.post("/api/admin/products/<int:pid>/image")
    @admin_required
    def admin_product_image(pid):
        """Загрузка фото товара. Тип проверяется по содержимому файла, имя файла придумывает сервер."""
        conn = get_db()
        row = conn.execute("SELECT image FROM products WHERE id = ?", (pid,)).fetchone()
        if not row:
            raise ApiError(404, "Товар не найден", "not_found")
        upload = request.files.get("image")
        if upload is None or not upload.filename:
            raise ApiError(400, "Выберите файл с изображением", "validation")
        data = upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ApiError(413, "Файл больше 2 МБ", "file_too_large")
        ext = sniff_image(data)
        if not ext:
            raise ApiError(400, "Подходят только изображения PNG, JPG и WEBP", "validation")
        os.makedirs(app.config["UPLOAD_DIR"], exist_ok=True)
        name = secrets.token_hex(8) + ext
        with open(os.path.join(app.config["UPLOAD_DIR"], name), "wb") as fh:
            fh.write(data)
        conn.execute("UPDATE products SET image = ? WHERE id = ?", (name, pid))
        remove_photo(row["image"])
        return jsonify({"image": f"/uploads/{name}"}), 201

    @app.delete("/api/admin/products/<int:pid>/image")
    @admin_required
    def admin_product_image_delete(pid):
        conn = get_db()
        row = conn.execute("SELECT image FROM products WHERE id = ?", (pid,)).fetchone()
        if not row:
            raise ApiError(404, "Товар не найден", "not_found")
        conn.execute("UPDATE products SET image = NULL WHERE id = ?", (pid,))
        remove_photo(row["image"])
        return jsonify({"ok": True})

    @app.post("/api/admin/products/<int:pid>/restore")
    @admin_required
    def admin_product_restore(pid):
        cur = get_db().execute("UPDATE products SET is_active = 1 WHERE id = ?", (pid,))
        if cur.rowcount == 0:
            raise ApiError(404, "Товар не найден", "not_found")
        return jsonify({"ok": True})

    return app


if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "1").lower() not in ("0", "false", "no")
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=debug)
