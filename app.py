import csv
import hmac
import io
import json
import math
import os
import random
import sqlite3
import string
import urllib.request
from datetime import datetime
from urllib.parse import quote

import qrcode
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from PIL import Image
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from chat import chat_bp, init_chat, notify_tag_realtime
from oms import generate_order_no, init_oms, oms_bp, record_new_order_oms
from rbac import init_rbac, login_limiter, rbac_bp, require_permission
from realtime import broker

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.secret_key = os.environ.get("SECRET_KEY", "back2me-super-secret-key-2026")
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
ADMIN_PASSCODE = os.environ.get("ADMIN_PASSCODE", "admin123")

DATA_DIR = os.environ.get("DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or "."
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "back2me.db")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
BRAND_DIR = os.path.join(DATA_DIR, "brand_assets")
os.makedirs(BRAND_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}

PRODUCT_CATALOG = {
    "stickers": {
        "name": "10 Waterproof QR Stickers (4x4 cm)",
        "unit_price": 600,
        "badge": "Best Seller",
        "desc": "10 glossy waterproof vinyl stickers for water bottles, lunch boxes & stationery.",
    },
    "keychain_combo": {
        "name": "2 Bag Keychains + 5 QR Stickers",
        "unit_price": 850,
        "badge": "New Arrival",
        "desc": "2 durable acrylic backpack/zipper QR keychains + 5 waterproof bottle stickers.",
    },
    "iron_on": {
        "name": "10 Iron-On Uniform & Fabric Labels",
        "unit_price": 650,
        "badge": "Washable",
        "desc": "Heat-seal washable QR labels for school sweaters, blazers, caps & sports kits.",
    },
    "starter_kit": {
        "name": "Complete School Starter Kit",
        "unit_price": 1200,
        "badge": "Value Pack",
        "desc": "10 Vinyl Stickers + 2 Acrylic Bag Keychains + 5 Iron-On Uniform Labels.",
    },
}


# ==========================================
# 1. DATABASE SETUP & AUTO-MIGRATION (SQLite)
# ==========================================
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag_code TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL DEFAULT 'unclaimed',
            product_type TEXT DEFAULT '10 Waterproof QR Stickers (4x4 cm)',
            parent_name TEXT,
            phone TEXT,
            whatsapp TEXT,
            school_name TEXT,
            school_office TEXT,
            child_nickname TEXT,
            custom_message TEXT,
            pin_hash TEXT,
            created_at TEXT NOT NULL,
            activated_at TEXT,
            buyer_name TEXT,
            buyer_phone TEXT,
            payment_method TEXT DEFAULT 'COD',
            payment_status TEXT DEFAULT 'Unpaid',
            price_pkr INTEGER DEFAULT 600,
            courier_tracking TEXT,
            hide_phone INTEGER DEFAULT 0,
            referral_code TEXT,
            referral_credits INTEGER DEFAULT 0
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag_code TEXT NOT NULL,
            scanned_at TEXT NOT NULL,
            user_agent TEXT,
            ip_address TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS finder_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag_code TEXT NOT NULL,
            finder_name TEXT,
            spot_label TEXT,
            message_text TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS website_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_no TEXT UNIQUE NOT NULL,
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL,
            city TEXT DEFAULT 'Lahore',
            delivery_address TEXT,
            product_type TEXT DEFAULT '10 Waterproof QR Stickers (4x4 cm)',
            quantity INTEGER NOT NULL DEFAULT 1,
            promo_code TEXT DEFAULT '',
            discount_pkr INTEGER DEFAULT 0,
            total_pkr INTEGER NOT NULL DEFAULT 600,
            payment_method TEXT NOT NULL DEFAULT 'COD',
            screenshot_file TEXT,
            order_status TEXT NOT NULL DEFAULT 'Pending',
            assigned_tag_code TEXT,
            courier_tracking TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS promo_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            discount_pkr INTEGER NOT NULL DEFAULT 50,
            referrer_tag_code TEXT,
            max_uses INTEGER NOT NULL DEFAULT 100,
            times_used INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS schools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_code TEXT UNIQUE NOT NULL,
            school_name TEXT UNIQUE NOT NULL,
            office_phone TEXT DEFAULT '',
            passcode TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS store_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            easypaisa_title TEXT DEFAULT '',
            easypaisa_number TEXT DEFAULT '',
            jazzcash_title TEXT DEFAULT '',
            jazzcash_number TEXT DEFAULT '',
            bank_name TEXT DEFAULT '',
            bank_title TEXT DEFAULT '',
            bank_account TEXT DEFAULT '',
            bank_iban TEXT DEFAULT '',
            telegram_bot_token TEXT DEFAULT '',
            telegram_chat_id TEXT DEFAULT '',
            support_whatsapp TEXT DEFAULT '',
            logo_file TEXT DEFAULT '',
            hero_product_file TEXT DEFAULT '',
            angle1_file TEXT DEFAULT '',
            angle2_file TEXT DEFAULT '',
            angle3_file TEXT DEFAULT '',
            promo_poster_file TEXT DEFAULT ''
        )
        """
    )
    cur.execute("INSERT OR IGNORE INTO store_settings (id) VALUES (1)")

    tag_migrations = [
        ("product_type", "TEXT DEFAULT '10 Waterproof QR Stickers (4x4 cm)'"),
        ("school_name", "TEXT"),
        ("buyer_name", "TEXT"),
        ("buyer_phone", "TEXT"),
        ("payment_method", "TEXT DEFAULT 'COD'"),
        ("payment_status", "TEXT DEFAULT 'Unpaid'"),
        ("price_pkr", "INTEGER DEFAULT 600"),
        ("courier_tracking", "TEXT"),
        ("hide_phone", "INTEGER DEFAULT 0"),
        ("referral_code", "TEXT"),
        ("referral_credits", "INTEGER DEFAULT 0"),
    ]
    for col_name, col_def in tag_migrations:
        try:
            cur.execute(f"ALTER TABLE tags ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError:
            pass

    order_migrations = [
        ("product_type", "TEXT DEFAULT '10 Waterproof QR Stickers (4x4 cm)'"),
        ("promo_code", "TEXT DEFAULT ''"),
        ("discount_pkr", "INTEGER DEFAULT 0"),
        ("courier_tracking", "TEXT"),
    ]
    for col_name, col_def in order_migrations:
        try:
            cur.execute(f"ALTER TABLE website_orders ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError:
            pass

    settings_migrations = [
        ("telegram_bot_token", "TEXT DEFAULT ''"),
        ("telegram_chat_id", "TEXT DEFAULT ''"),
        ("support_whatsapp", "TEXT DEFAULT ''"),
        ("logo_file", "TEXT DEFAULT ''"),
        ("hero_product_file", "TEXT DEFAULT ''"),
        ("angle1_file", "TEXT DEFAULT ''"),
        ("angle2_file", "TEXT DEFAULT ''"),
        ("angle3_file", "TEXT DEFAULT ''"),
        ("promo_poster_file", "TEXT DEFAULT ''"),
    ]
    for col_name, col_def in settings_migrations:
        try:
            cur.execute(f"ALTER TABLE store_settings ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError:
            pass

    conn.commit()
    conn.close()


def get_store_settings(conn):
    row = conn.execute("SELECT * FROM store_settings WHERE id = 1").fetchone()
    return dict(row) if row else {}


def ensure_parent_referral_code(conn, tag_code: str, name_hint: str = "") -> str:
    row = conn.execute("SELECT referral_code FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
    if row and row["referral_code"]:
        return row["referral_code"]

    letters = "".join(ch for ch in (name_hint or "B2M").upper() if ch.isalpha())[:3].ljust(3, "X")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    while True:
        ref_code = f"{letters}{random.randint(100, 999)}"
        try:
            conn.execute(
                """
                INSERT INTO promo_codes (code, discount_pkr, referrer_tag_code, max_uses, times_used, active, created_at)
                VALUES (?, 50, ?, 100, 0, 1, ?)
                """,
                (ref_code, tag_code, now),
            )
            conn.execute("UPDATE tags SET referral_code = ? WHERE tag_code = ?", (ref_code, tag_code))
            conn.commit()
            return ref_code
        except sqlite3.IntegrityError:
            continue


def calculate_order_total(product_key: str, qty: int) -> int:
    item = PRODUCT_CATALOG.get(product_key, PRODUCT_CATALOG["stickers"])
    unit = item["unit_price"]
    if product_key == "stickers":
        if qty == 2:
            return 1100
        if qty == 3:
            return 1500
        if qty >= 4:
            return qty * 500
    else:
        if qty >= 2:
            return (unit * qty) - (100 * (qty - 1))
    return unit * qty


def send_telegram_alert(conn, text: str):
    try:
        settings = get_store_settings(conn)
        token = (settings.get("telegram_bot_token") or "").strip()
        chat_id = (settings.get("telegram_chat_id") or "").strip()
        if not token or not chat_id:
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3)
    except Exception:
        pass


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def format_wa_number(raw_number: str) -> str:
    digits = "".join(ch for ch in (raw_number or "") if ch.isdigit())
    if digits.startswith("0") and len(digits) == 11:
        return "92" + digits[1:]
    return digits


def generate_unique_code(prefix="B2M"):
    chars = string.ascii_uppercase + string.digits
    return f"{prefix}-" + "".join(random.choices(chars, k=5))


def get_base_url():
    env_url = os.environ.get("BASE_URL")
    if env_url:
        return env_url.rstrip("/")
    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN")
    if railway_domain:
        return f"https://{railway_domain.strip().rstrip('/')}"
    return request.host_url.rstrip("/")


def make_high_res_qr_pil(tag_code: str) -> Image.Image:
    scan_url = f"{get_base_url()}/t/{tag_code}"
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=12,
        border=2,
    )
    qr.add_data(scan_url)
    qr.make(fit=True)
    return qr.make_image(fill_color="black", back_color="white").convert("RGB")


# ==========================================
# 2. EXACT BACK2ME BRAND MASCOT & VECTOR ICONS
# ==========================================
# Full Lockup Logo matching user's PDF (Thumbs-up Backpack Mascot + Yellow QR Tag + Back2Me + Curved Yellow Ribbon + Pink Heart)
FULL_BRAND_LOGO_SVG = """
<svg viewBox="0 0 420 185" xmlns="http://www.w3.org/2000/svg" style="width:100%;max-width:340px;height:auto;display:block;margin:0 auto;">
  <!-- Top Handle -->
  <path d="M56 34 C56 16 94 16 94 34" fill="none" stroke="#0d2b6b" stroke-width="7" stroke-linecap="round"/>
  <!-- Side Pocket -->
  <rect x="102" y="64" width="16" height="44" rx="7" fill="#0288d1" stroke="#0d2b6b" stroke-width="4"/>
  <!-- Backpack Body -->
  <rect x="34" y="30" width="82" height="98" rx="26" fill="#29b6f6" stroke="#0d2b6b" stroke-width="5"/>
  <!-- Backpack Highlight -->
  <path d="M46 46 Q46 38 56 38 L88 38" fill="none" stroke="#81d4fa" stroke-width="4" stroke-linecap="round"/>
  <!-- Eyes -->
  <ellipse cx="62" cy="60" rx="7.5" ry="9" fill="#fff" stroke="#0d2b6b" stroke-width="2.5"/>
  <ellipse cx="88" cy="60" rx="7.5" ry="9" fill="#fff" stroke="#0d2b6b" stroke-width="2.5"/>
  <circle cx="64" cy="60" r="4" fill="#0d2b6b"/>
  <circle cx="90" cy="60" r="4" fill="#0d2b6b"/>
  <circle cx="65.5" cy="58" r="1.5" fill="#fff"/>
  <circle cx="91.5" cy="58" r="1.5" fill="#fff"/>
  <!-- Happy Smile -->
  <path d="M64 75 Q75 88 86 75 Z" fill="#ff5252" stroke="#0d2b6b" stroke-width="2.5" stroke-linejoin="round"/>
  <!-- Front Pocket -->
  <rect x="46" y="88" width="58" height="30" rx="11" fill="#0288d1" stroke="#0d2b6b" stroke-width="4"/>
  <!-- Left Thumbs-Up Hand -->
  <path d="M22 68 C16 68 15 56 22 56 C25 56 26 62 26 62 L35 62 C39 62 39 84 33 84 L21 84 C16 84 16 68 22 68 Z" fill="#fff" stroke="#0d2b6b" stroke-width="3.5" stroke-linejoin="round"/>
  <!-- Yellow Hanging QR Tag -->
  <line x1="96" y1="88" x2="104" y2="96" stroke="#0d2b6b" stroke-width="3"/>
  <rect x="92" y="94" width="28" height="34" rx="5" fill="#ffeb3b" stroke="#0d2b6b" stroke-width="3.5"/>
  <rect x="97" y="100" width="18" height="18" fill="#fff" stroke="#0d2b6b" stroke-width="1.5"/>
  <rect x="99" y="102" width="5" height="5" fill="#0d2b6b"/>
  <rect x="108" y="102" width="5" height="5" fill="#0d2b6b"/>
  <rect x="99" y="111" width="5" height="5" fill="#0d2b6b"/>
  <rect x="106" y="109" width="6" height="6" fill="#0d2b6b"/>

  <!-- Wordmark Back2Me -->
  <text x="128" y="98" font-family="'Segoe UI', Arial, sans-serif" font-weight="900" font-size="56" stroke="#0d2b6b" stroke-width="10" paint-order="stroke" stroke-linejoin="round" fill="#ffffff">Back</text>
  <text x="264" y="101" font-family="'Segoe UI', Arial, sans-serif" font-weight="900" font-size="62" stroke="#0d2b6b" stroke-width="10" paint-order="stroke" stroke-linejoin="round" fill="#ffca28">2</text>
  <text x="303" y="98" font-family="'Segoe UI', Arial, sans-serif" font-weight="900" font-size="56" stroke="#0d2b6b" stroke-width="10" paint-order="stroke" stroke-linejoin="round" fill="#ffffff">Me</text>

  <!-- Curved Yellow Slogan Ribbon -->
  <path d="M114 134 Q248 114 378 134 L373 158 Q248 138 119 158 Z" fill="#ffca28" stroke="#f57f17" stroke-width="2"/>
  <text x="246" y="147" text-anchor="middle" font-family="'Segoe UI', Arial, sans-serif" font-weight="800" font-size="16.5" fill="#111111">Everything Finds Its Way Home!</text>

  <!-- Pink Outline Heart on Right -->
  <path d="M396 142 C396 142 381 131 381 120 C381 114 386 110 391 110 C394 110 395 112 396 115 C397 112 398 110 401 110 C406 110 411 114 411 120 C411 131 396 142 396 142 Z" fill="none" stroke="#ec407a" stroke-width="3.5" stroke-linejoin="round"/>
</svg>
"""

SVG_ICONS = {
    "heart": """<svg viewBox="0 0 64 64"><path d="M32 56C32 56 8 40 8 22C8 14 14 8 21 8C26 8 30 11 32 15C34 11 38 8 43 8C50 8 56 14 56 22C56 40 32 56 32 56Z" fill="#ff1744" stroke="#fff" stroke-width="4"/><circle cx="20" cy="19" r="3" fill="#ff8a80"/></svg>""",
    "star": """<svg viewBox="0 0 64 64"><polygon points="32,6 39,23 58,24 43,36 48,55 32,45 16,55 21,36 6,24 25,23" fill="#ffeb3b" stroke="#0d2b6b" stroke-width="3.5" stroke-linejoin="round"/><circle cx="27" cy="30" r="2.2" fill="#0d2b6b"/><circle cx="37" cy="30" r="2.2" fill="#0d2b6b"/><path d="M28 36 Q32 40 36 36" stroke="#0d2b6b" stroke-width="2.5" fill="none" stroke-linecap="round"/></svg>""",
    "unicorn": """<svg viewBox="0 0 64 64"><polygon points="34,4 28,20 40,20" fill="#ffd54f" stroke="#5d4037" stroke-width="2.5"/><path d="M22 22 C16 26 14 38 18 48 L44 48 C48 38 46 24 36 20 Z" fill="#fff" stroke="#4a148c" stroke-width="3"/><path d="M18 24 C10 28 10 38 15 44 C15 36 18 32 22 30 Z" fill="#ff4081"/><circle cx="35" cy="31" r="2.5" fill="#222"/><circle cx="42" cy="38" r="2" fill="#f48fb1"/></svg>""",
    "rocket": """<svg viewBox="0 0 64 64"><path d="M26 48 L22 58 L32 53 L42 58 L38 48 Z" fill="#ff6d00"/><path d="M32 6 C22 18 20 34 22 46 L42 46 C44 34 42 18 32 6 Z" fill="#fff" stroke="#0d2b6b" stroke-width="3"/><path d="M32 6 C27 12 25 16 24 20 L40 20 C39 16 37 12 32 6 Z" fill="#ff1744"/><polygon points="22,36 12,46 22,46" fill="#1565c0" stroke="#0d2b6b" stroke-width="2.5"/><polygon points="42,36 52,46 42,46" fill="#1565c0" stroke="#0d2b6b" stroke-width="2.5"/><circle cx="32" cy="30" r="6" fill="#4fc3f7" stroke="#0d2b6b" stroke-width="2.5"/></svg>""",
    "panda": """<svg viewBox="0 0 64 64"><circle cx="16" cy="18" r="8" fill="#222"/><circle cx="48" cy="18" r="8" fill="#222"/><circle cx="32" cy="34" r="22" fill="#fff" stroke="#222" stroke-width="3"/><ellipse cx="24" cy="32" rx="5" ry="6" fill="#222"/><ellipse cx="40" cy="32" rx="5" ry="6" fill="#222"/><circle cx="24" cy="31" r="2" fill="#fff"/><circle cx="40" cy="31" r="2" fill="#fff"/><ellipse cx="32" cy="40" rx="4" ry="2.5" fill="#222"/><path d="M27 45 Q32 49 37 45" stroke="#222" stroke-width="2.5" fill="none" stroke-linecap="round"/></svg>""",
    "dino": """<svg viewBox="0 0 64 64"><polygon points="20,16 14,22 20,26" fill="#ffca28"/><polygon points="18,28 11,34 18,38" fill="#ffca28"/><path d="M22 54 L22 24 C22 14 30 10 40 12 C48 14 50 22 44 26 L36 28 L36 38 L46 44 L44 54 Z" fill="#43a047" stroke="#1b5e20" stroke-width="3" stroke-linejoin="round"/><circle cx="39" cy="18" r="2.5" fill="#fff"/><circle cx="40" cy="18" r="1.2" fill="#111"/></svg>""",
    "rainbow": """<svg viewBox="0 0 64 64"><path d="M10 44 A22 22 0 0 1 54 44" fill="none" stroke="#ff1744" stroke-width="5"/><path d="M15 44 A17 17 0 0 1 49 44" fill="none" stroke="#ffeb3b" stroke-width="5"/><path d="M20 44 A12 12 0 0 1 44 44" fill="none" stroke="#00e676" stroke-width="5"/><circle cx="14" cy="46" r="7" fill="#fff"/><circle cx="22" cy="47" r="6" fill="#fff"/><circle cx="42" cy="47" r="6" fill="#fff"/><circle cx="50" cy="46" r="7" fill="#fff"/></svg>""",
    "car": """<svg viewBox="0 0 64 64"><path d="M18 32 L24 20 L42 20 L48 32 L54 34 L54 44 L10 44 L10 34 Z" fill="#ff1744" stroke="#222" stroke-width="3" stroke-linejoin="round"/><polygon points="25,23 40,23 44,32 21,32" fill="#b3e5fc"/><circle cx="20" cy="45" r="6" fill="#263238" stroke="#fff" stroke-width="2"/><circle cx="44" cy="45" r="6" fill="#263238" stroke="#fff" stroke-width="2"/></svg>""",
    "soccer": """<svg viewBox="0 0 64 64"><circle cx="32" cy="32" r="24" fill="#fff" stroke="#222" stroke-width="3.5"/><polygon points="32,22 41,29 38,39 26,39 23,29" fill="#222"/><line x1="32" y1="22" x2="32" y2="8" stroke="#222" stroke-width="3"/><line x1="41" y1="29" x2="54" y2="24" stroke="#222" stroke-width="3"/><line x1="38" y1="39" x2="46" y2="51" stroke="#222" stroke-width="3"/><line x1="26" y1="39" x2="18" y2="51" stroke="#222" stroke-width="3"/><line x1="23" y1="29" x2="10" y2="24" stroke="#222" stroke-width="3"/></svg>""",
    "backpack": """<svg viewBox="0 0 64 64"><path d="M24 14 C24 8 40 8 40 14" fill="none" stroke="#0d2b6b" stroke-width="4"/><rect x="14" y="14" width="36" height="42" rx="12" fill="#29b6f6" stroke="#0d2b6b" stroke-width="3.5"/><rect x="19" y="36" width="26" height="15" rx="6" fill="#0288d1" stroke="#0d2b6b" stroke-width="2.5"/><circle cx="25" cy="25" r="3.5" fill="#fff"/><circle cx="39" cy="25" r="3.5" fill="#fff"/><circle cx="25.5" cy="25" r="1.8" fill="#0d2b6b"/><circle cx="39.5" cy="25" r="1.8" fill="#0d2b6b"/><path d="M27 30 Q32 34 37 30" stroke="#0d2b6b" stroke-width="2.5" fill="none" stroke-linecap="round"/><rect x="38" y="38" width="12" height="14" rx="2" fill="#ffeb3b" stroke="#0d2b6b" stroke-width="2"/></svg>""",
}

STICKER_THEMES = [
    {"key": "heart", "name": "Pink Hearts", "bg": "#ff6fa5", "border": "#d81b60"},
    {"key": "star", "name": "Royal Stars", "bg": "#1565c0", "border": "#0d47a1"},
    {"key": "unicorn", "name": "Magic Unicorn", "bg": "#ab47bc", "border": "#6a1b9a"},
    {"key": "rocket", "name": "Space Rocket", "bg": "#ffca28", "border": "#f57f17"},
    {"key": "panda", "name": "Cute Panda", "bg": "#4fc3f7", "border": "#0288d1"},
    {"key": "dino", "name": "Happy Dino", "bg": "#66bb6a", "border": "#2e7d32"},
    {"key": "rainbow", "name": "Sunny Rainbow", "bg": "#29b6f6", "border": "#0277bd"},
    {"key": "car", "name": "Speedy Car", "bg": "#9575cd", "border": "#512da8"},
    {"key": "soccer", "name": "Soccer Star", "bg": "#0277bd", "border": "#01579b"},
    {"key": "backpack", "name": "Back2Me Mascot", "bg": "#1976d2", "border": "#0d47a1"},
]


def draw_pdf_vector_icon(c: canvas.Canvas, icon_key: str, cx: float, cy: float, size: float):
    c.saveState()
    c.translate(cx, cy)
    s = size / 2.0
    c.setLineWidth(0.9)

    if icon_key == "heart":
        c.setFillColor(colors.HexColor("#ff1744"))
        c.setStrokeColor(colors.white)
        p = c.beginPath()
        p.moveTo(0, -s * 0.85)
        p.curveTo(-s * 1.1, -s * 0.1, -s * 1.0, s * 0.85, 0, s * 0.3)
        p.curveTo(s * 1.0, s * 0.85, s * 1.1, -s * 0.1, 0, -s * 0.85)
        p.close()
        c.drawPath(p, fill=1, stroke=1)
    elif icon_key == "star":
        c.setFillColor(colors.HexColor("#ffeb3b"))
        c.setStrokeColor(colors.HexColor("#0d2b6b"))
        p = c.beginPath()
        for i in range(10):
            angle = math.radians(90 + i * 36)
            r = s * 0.95 if i % 2 == 0 else s * 0.42
            px, py = r * math.cos(angle), r * math.sin(angle)
            p.moveTo(px, py) if i == 0 else p.lineTo(px, py)
        p.close()
        c.drawPath(p, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#0d2b6b"))
        c.circle(-s * 0.18, s * 0.08, s * 0.08, fill=1, stroke=0)
        c.circle(s * 0.18, s * 0.08, s * 0.08, fill=1, stroke=0)
    elif icon_key == "unicorn":
        c.setFillColor(colors.HexColor("#ffd54f"))
        c.setStrokeColor(colors.HexColor("#5d4037"))
        p = c.beginPath()
        p.moveTo(0, s * 0.98)
        p.lineTo(-s * 0.2, s * 0.4)
        p.lineTo(s * 0.2, s * 0.4)
        p.close()
        c.drawPath(p, fill=1, stroke=1)
        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#4a148c"))
        c.roundRect(-s * 0.55, -s * 0.65, s * 1.1, s * 1.1, s * 0.4, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#ff4081"))
        c.circle(-s * 0.45, s * 0.1, s * 0.25, fill=1, stroke=0)
        c.setFillColor(colors.black)
        c.circle(s * 0.18, s * 0.02, s * 0.09, fill=1, stroke=0)
    elif icon_key == "rocket":
        c.setFillColor(colors.HexColor("#ff6d00"))
        c.circle(0, -s * 0.72, s * 0.24, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#1565c0"))
        c.setStrokeColor(colors.HexColor("#0d2b6b"))
        c.rect(-s * 0.65, -s * 0.55, s * 1.3, s * 0.35, fill=1, stroke=1)
        c.setFillColor(colors.white)
        c.roundRect(-s * 0.38, -s * 0.55, s * 0.76, s * 1.35, s * 0.35, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#4fc3f7"))
        c.circle(0, s * 0.15, s * 0.2, fill=1, stroke=1)
    elif icon_key == "panda":
        c.setFillColor(colors.HexColor("#222222"))
        c.circle(-s * 0.58, s * 0.58, s * 0.28, fill=1, stroke=0)
        c.circle(s * 0.58, s * 0.58, s * 0.28, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#222222"))
        c.circle(0, -s * 0.05, s * 0.78, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#222222"))
        c.circle(-s * 0.28, s * 0.05, s * 0.18, fill=1, stroke=0)
        c.circle(s * 0.28, s * 0.05, s * 0.18, fill=1, stroke=0)
        c.circle(0, -s * 0.22, s * 0.11, fill=1, stroke=0)
    elif icon_key == "dino":
        c.setFillColor(colors.HexColor("#ffca28"))
        c.circle(-s * 0.5, s * 0.2, s * 0.22, fill=1, stroke=0)
        c.circle(-s * 0.55, -s * 0.2, s * 0.22, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#43a047"))
        c.setStrokeColor(colors.HexColor("#1b5e20"))
        c.roundRect(-s * 0.45, -s * 0.75, s * 0.75, s * 1.45, s * 0.35, fill=1, stroke=1)
        c.roundRect(-s * 0.2, s * 0.15, s * 0.85, s * 0.55, s * 0.25, fill=1, stroke=1)
        c.setFillColor(colors.white)
        c.circle(s * 0.28, s * 0.45, s * 0.11, fill=1, stroke=0)
        c.setFillColor(colors.black)
        c.circle(s * 0.30, s * 0.45, s * 0.05, fill=1, stroke=0)
    elif icon_key == "rainbow":
        for rad, col in [(0.85, "#ff1744"), (0.65, "#ffeb3b"), (0.45, "#00e676")]:
            c.setStrokeColor(colors.HexColor(col))
            c.setLineWidth(2.2)
            c.arc(-s * rad, -s * rad - s * 0.2, s * rad, s * rad - s * 0.2, 0, 180)
        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#90caf9"))
        c.setLineWidth(0.7)
        c.circle(-s * 0.65, -s * 0.25, s * 0.25, fill=1, stroke=1)
        c.circle(s * 0.65, -s * 0.25, s * 0.25, fill=1, stroke=1)
    elif icon_key == "car":
        c.setFillColor(colors.HexColor("#ff1744"))
        c.setStrokeColor(colors.HexColor("#222222"))
        c.roundRect(-s * 0.55, -s * 0.05, s * 1.1, s * 0.6, s * 0.2, fill=1, stroke=1)
        c.roundRect(-s * 0.85, -s * 0.45, s * 1.7, s * 0.52, s * 0.18, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#b3e5fc"))
        c.rect(-s * 0.4, s * 0.05, s * 0.8, s * 0.35, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#263238"))
        c.setStrokeColor(colors.white)
        c.circle(-s * 0.48, -s * 0.5, s * 0.24, fill=1, stroke=1)
        c.circle(s * 0.48, -s * 0.5, s * 0.24, fill=1, stroke=1)
    elif icon_key == "soccer":
        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#222222"))
        c.circle(0, 0, s * 0.82, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#222222"))
        c.circle(0, 0, s * 0.28, fill=1, stroke=0)
        for deg in [90, 162, 234, 306, 18]:
            rad = math.radians(deg)
            c.circle(s * 0.68 * math.cos(rad), s * 0.68 * math.sin(rad), s * 0.16, fill=1, stroke=0)
    elif icon_key == "backpack":
        # Exact Smiling Blue Backpack Mascot with Thumbs-Up & Yellow QR Tag
        c.setStrokeColor(colors.HexColor("#0d2b6b"))
        c.setLineWidth(1.4)
        c.arc(-s * 0.3, s * 0.45, s * 0.3, s * 0.92, 0, 180)
        c.setFillColor(colors.HexColor("#29b6f6"))
        c.setLineWidth(1.0)
        c.roundRect(-s * 0.65, -s * 0.78, s * 1.3, s * 1.45, s * 0.38, fill=1, stroke=1)
        c.setFillColor(colors.HexColor("#0288d1"))
        c.roundRect(-s * 0.45, -s * 0.62, s * 0.9, s * 0.52, s * 0.18, fill=1, stroke=1)
        # Eyes
        c.setFillColor(colors.white)
        c.circle(-s * 0.24, s * 0.25, s * 0.14, fill=1, stroke=0)
        c.circle(s * 0.24, s * 0.25, s * 0.14, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#0d2b6b"))
        c.circle(-s * 0.22, s * 0.25, s * 0.07, fill=1, stroke=0)
        c.circle(s * 0.26, s * 0.25, s * 0.07, fill=1, stroke=0)
        # Thumbs-up white glove on left
        c.setFillColor(colors.white)
        c.circle(-s * 0.78, s * 0.05, s * 0.18, fill=1, stroke=1)
        # Yellow QR Tag on right
        c.setFillColor(colors.HexColor("#ffeb3b"))
        c.roundRect(s * 0.48, -s * 0.55, s * 0.38, s * 0.48, s * 0.08, fill=1, stroke=1)

    c.restoreState()


def draw_single_sticker_on_canvas(c: canvas.Canvas, x: float, y: float, sticker_size: float, theme: dict, qr_reader: ImageReader):
    c.saveState()
    c.setDash(2, 2)
    c.setStrokeColor(colors.HexColor("#9e9e9e"))
    c.setLineWidth(0.6)
    c.roundRect(x - 1.2 * mm, y - 1.2 * mm, sticker_size + 2.4 * mm, sticker_size + 2.4 * mm, 5.5 * mm, fill=0, stroke=1)
    c.restoreState()

    c.setFillColor(colors.HexColor(theme["bg"]))
    c.setStrokeColor(colors.HexColor(theme["border"]))
    c.setLineWidth(1.4)
    c.roundRect(x, y, sticker_size, sticker_size, 5 * mm, fill=1, stroke=1)

    if theme["key"] == "soccer":
        c.saveState()
        c.setFillColor(colors.HexColor("#ffca28"))
        p = c.beginPath()
        p.moveTo(x + 3 * mm, y + sticker_size - 0.5 * mm)
        p.lineTo(x + sticker_size - 3 * mm, y + sticker_size - 0.5 * mm)
        p.lineTo(x + 0.5 * mm, y + 14 * mm)
        p.lineTo(x + 0.5 * mm, y + sticker_size - 3 * mm)
        p.close()
        c.drawPath(p, fill=1, stroke=0)
        c.restoreState()

    c.setFont("Helvetica-Bold", 11)
    c.setFillColor(colors.HexColor("#0d2b6b"))
    c.drawCentredString(x + sticker_size / 2 + 0.3 * mm, y + sticker_size - 6.7 * mm, "Back2Me")
    c.setFillColor(colors.white)
    c.drawString(x + 10.5 * mm, y + sticker_size - 6.4 * mm, "Back")
    c.setFillColor(colors.HexColor("#ffeb3b"))
    c.drawString(x + 20.1 * mm, y + sticker_size - 6.4 * mm, "2")
    c.setFillColor(colors.white)
    c.drawString(x + 22.8 * mm, y + sticker_size - 6.4 * mm, "Me")

    qr_box_size = 26.5 * mm
    qr_box_x = x + (sticker_size - qr_box_size) / 2
    qr_box_y = y + 4.5 * mm
    c.setFillColor(colors.white)
    c.setStrokeColor(colors.HexColor("#e0e0e0"))
    c.setLineWidth(0.6)
    c.roundRect(qr_box_x, qr_box_y, qr_box_size, qr_box_size, 2.5 * mm, fill=1, stroke=1)

    qr_img_size = 24 * mm
    c.drawImage(
        qr_reader,
        qr_box_x + (qr_box_size - qr_img_size) / 2,
        qr_box_y + (qr_box_size - qr_img_size) / 2,
        width=qr_img_size,
        height=qr_img_size,
    )

    draw_pdf_vector_icon(c, theme["key"], x + sticker_size - 6.2 * mm, y + 6.2 * mm, 9.5 * mm)


# ==========================================
# 3. SHARED HTML BASE STYLE
# ==========================================
BASE_CSS = """
<style>
  :root {
    --blue: #1565c0;
    --blue-dark: #0d47a1;
    --yellow: #ffca28;
    --pink: #ec407a;
    --bg: #f4f7fb;
  }
  * { box-sizing: border-box; font-family: 'Segoe UI', Arial, sans-serif; }
  html { scroll-behavior: smooth; }
  body { margin: 0; background: var(--bg); color: #222; }
  .wrap { max-width: 560px; margin: 24px auto; padding: 0 16px; }
  .wide-wrap { max-width: 1240px; margin: 24px auto; padding: 0 16px; }
  .card {
    background: #fff; border-radius: 18px; padding: 24px;
    box-shadow: 0 8px 24px rgba(21,101,192,0.09); border-top: 6px solid var(--blue);
  }
  .brand { text-align: center; margin-bottom: 16px; }
  .brand h1 { margin: 0; font-size: 32px; color: var(--blue); letter-spacing: 0.5px; }
  .brand h1 span { color: #f9a825; }
  .tagline {
    display: inline-block; background: var(--yellow); color: #111;
    font-weight: 700; font-size: 13px; padding: 4px 14px; border-radius: 999px; margin-top: 6px;
  }
  .school-banner {
    background: #e8eaf6; border: 1.5px solid #9fa8da; color: #1a237e;
    border-radius: 12px; padding: 9px 12px; text-align: center; font-size: 13px;
    font-weight: 700; margin-bottom: 12px;
  }
  label { display: block; font-weight: 600; font-size: 13px; margin: 11px 0 4px; color: #333; }
  input, textarea, select {
    width: 100%; padding: 10px 12px; border: 1.5px solid #d5dce6;
    border-radius: 10px; font-size: 14px; outline: none; background: #fff;
  }
  input:focus, textarea:focus, select:focus { border-color: var(--blue); }
  .check-row {
    display: flex; align-items: center; gap: 10px; background: #f4f8ff;
    padding: 10px 12px; border-radius: 10px; margin-top: 12px; border: 1px solid #d6e4ff;
  }
  .check-row input[type=checkbox] { width: 18px; height: 18px; margin: 0; }
  .check-row label { margin: 0; font-size: 13px; cursor: pointer; }
  .btn {
    display: block; width: 100%; text-align: center; text-decoration: none;
    padding: 13px 16px; border-radius: 12px; font-weight: 700; font-size: 15px;
    border: none; cursor: pointer; margin-top: 12px; transition: 0.15s;
  }
  .btn-wa { background: #25D366; color: #fff; }
  .btn-call { background: var(--blue); color: #fff; }
  .btn-school { background: var(--pink); color: #fff; }
  .btn-loc { background: var(--yellow); color: #111; }
  .btn-dark { background: #263238; color: #fff; }
  .btn-green { background: #2e7d32; color: #fff; }
  .btn-sm { display: inline-block; width: auto; padding: 7px 12px; font-size: 13px; margin-top: 0; }
  .copy-btn {
    background: #1565c0; color: #fff; border: none; border-radius: 6px;
    padding: 4px 10px; font-size: 11.5px; font-weight: 700; cursor: pointer; margin-left: 6px;
  }
  .pay-detail-card {
    background: #fff; border: 1.5px solid #ffd54f; border-radius: 10px;
    padding: 10px 12px; margin-top: 8px; font-size: 13px; line-height: 1.6;
  }
  .spot-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 12px; }
  .spot-btn {
    background: #f0f6ff; border: 1.5px solid #bbdefb; color: #0d47a1;
    border-radius: 10px; padding: 9px 6px; font-size: 12px; font-weight: 700;
    cursor: pointer; text-align: center; width: 100%;
  }
  .spot-btn:hover { background: #e3f2fd; }
  .badge {
    display: inline-block; padding: 3px 10px; border-radius: 999px;
    font-size: 11px; font-weight: 700; text-transform: uppercase;
  }
  .b-active, .b-Assigned, .b-Delivered, .b-Dispatched { background: #e8f5e9; color: #2e7d32; }
  .b-unclaimed, .b-Pending, .b-Packed { background: #fff8e1; color: #f57f17; }
  .b-disabled, .b-Cancelled { background: #ffebee; color: #c62828; }
  .b-Paid { background: #e3f2fd; color: #1565c0; }
  .b-Unpaid { background: #f3e5f5; color: #7b1fa2; }
  .pack-item {
    border: 1.5px solid #dce6f5; border-radius: 14px; padding: 14px;
    margin-bottom: 12px; background: #fafcff;
  }
  .stats-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
    gap: 12px; margin: 18px 0;
  }
  .stat-card {
    background: #f8fbff; border: 1.5px solid #e1ebf7; border-radius: 14px;
    padding: 14px 16px;
  }
  .stat-card .num { font-size: 24px; font-weight: 800; color: #1565c0; }
  .stat-card .lbl { font-size: 12px; font-weight: 600; color: #556; margin-top: 2px; }
  .msg-box {
    background: #eef5ff; border-left: 4px solid var(--blue);
    padding: 12px 14px; border-radius: 10px; margin: 14px 0; font-size: 15px;
  }
  .alert { background: #ffebee; color: #b71c1c; padding: 10px 12px; border-radius: 10px; margin-bottom: 12px; font-size: 14px; }
  .ok { background: #e8f5e9; color: #1b5e20; padding: 10px 12px; border-radius: 10px; margin-bottom: 12px; font-size: 14px; }
  .muted { color: #667; font-size: 13px; text-align: center; margin-top: 16px; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 13.5px; }
  th, td { padding: 10px 8px; border-bottom: 1px solid #e5eaf0; text-align: left; vertical-align: middle; }
  th { background: #f0f4fa; color: #1565c0; white-space: nowrap; }
  .act-links a { text-decoration: none; font-weight: 600; color: #1565c0; }
  .act-links a:hover { text-decoration: underline; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  @media (max-width: 640px) { .grid-2 { grid-template-columns: 1fr; } }
  .step-bar { display: flex; justify-content: space-between; margin: 14px 0; gap: 6px; }
  .step-item {
    flex: 1; text-align: center; padding: 8px 4px; border-radius: 8px;
    font-size: 12px; font-weight: 700; background: #eef2f7; color: #778;
  }
  .step-item.done { background: #e8f5e9; color: #2e7d32; border: 1px solid #a5d6a7; }

  /* MODERN STOREFRONT STYLES */
  .navbar {
    position: sticky; top: 0; z-index: 50; background: rgba(255,255,255,0.96);
    backdrop-filter: blur(8px); border-bottom: 1px solid #e3eaf4;
  }
  .nav-inner {
    max-width: 1120px; margin: 0 auto; padding: 10px 18px;
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;
  }
  .nav-logo { display: flex; align-items: center; gap: 8px; text-decoration: none; font-size: 23px; font-weight: 900; color: #1565c0; }
  .nav-logo span { color: #f9a825; }
  .nav-links { display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
  .nav-links a { text-decoration: none; font-size: 13.5px; font-weight: 700; color: #334; }
  .nav-links a:hover { color: #1565c0; }
  .nav-cta { background: #1565c0; color: #fff !important; padding: 8px 14px; border-radius: 10px; }

  .hero-banner {
    background: linear-gradient(135deg, #0d47a1 0%, #1976d2 62%, #29b6f6 100%);
    color: #fff; padding: 40px 18px 48px;
  }
  .hero-grid {
    max-width: 1120px; margin: 0 auto; display: grid; grid-template-columns: 1.12fr 0.88fr;
    gap: 28px; align-items: center;
  }
  @media (max-width: 820px) { .hero-grid { grid-template-columns: 1fr; } }
  .hero-pill {
    display: inline-block; background: #ffca28; color: #111; font-weight: 800;
    font-size: 12.5px; padding: 5px 14px; border-radius: 999px; margin-bottom: 12px;
  }
  .hero-title { font-size: 38px; font-weight: 900; line-height: 1.15; margin: 0 0 12px; }
  @media (max-width: 540px) { .hero-title { font-size: 29px; } }
  .hero-sub { font-size: 16px; line-height: 1.55; color: #e3f2fd; margin: 0 0 20px; }
  .hero-btns { display: flex; gap: 12px; flex-wrap: wrap; }
  .hero-btn-primary {
    background: #ffca28; color: #111; text-decoration: none; font-weight: 800;
    padding: 13px 22px; border-radius: 12px; font-size: 15px; display: inline-block;
  }
  .hero-btn-sec {
    background: rgba(255,255,255,0.16); color: #fff; border: 1.5px solid rgba(255,255,255,0.45);
    text-decoration: none; font-weight: 700; padding: 12px 18px; border-radius: 12px; font-size: 14px;
  }
  .hero-mockup {
    background: #fff; color: #222; border-radius: 22px; padding: 20px;
    box-shadow: 0 18px 40px rgba(0,0,0,0.22); text-align: center;
  }
  .section { max-width: 1120px; margin: 36px auto; padding: 0 18px; }
  .sec-title { text-align: center; font-size: 26px; font-weight: 900; color: #0d47a1; margin: 0 0 6px; }
  .sec-sub { text-align: center; font-size: 14px; color: #556; margin: 0 0 22px; }

  .steps-3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; }
  @media (max-width: 760px) { .steps-3 { grid-template-columns: 1fr; } }
  .step-card {
    background: #fff; border-radius: 16px; padding: 18px; text-align: center;
    box-shadow: 0 6px 18px rgba(21,101,192,0.07); border-bottom: 4px solid #ffca28;
  }
  .step-num {
    width: 36px; height: 36px; border-radius: 50%; background: #1565c0; color: #fff;
    font-weight: 800; display: inline-flex; align-items: center; justify-content: center; margin-bottom: 10px;
  }

  .prod-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; }
  .prod-card {
    background: #fff; border-radius: 16px; padding: 18px; border: 2px solid #e1ebf7;
    box-shadow: 0 6px 18px rgba(21,101,192,0.06); display: flex; flex-direction: column; justify-content: space-between;
    transition: 0.15s; cursor: pointer;
  }
  .prod-card:hover { border-color: #1565c0; transform: translateY(-2px); }
  .prod-card.selected { border-color: #1565c0; background: #f5f9ff; }
  .prod-tag {
    display: inline-block; background: #fce4ec; color: #c2185b; font-size: 11px;
    font-weight: 800; padding: 3px 9px; border-radius: 999px; margin-bottom: 8px;
  }
  .faq-item {
    background: #fff; border-radius: 12px; padding: 14px 16px; margin-bottom: 10px;
    border: 1px solid #e1ebf7;
  }
  .faq-item summary { font-weight: 700; color: #1565c0; cursor: pointer; font-size: 14.5px; }
  .faq-item p { margin: 8px 0 0; font-size: 13.5px; color: #445; line-height: 1.5; }
  .footer {
    background: #0d2b6b; color: #cfd8dc; padding: 28px 18px; margin-top: 44px; font-size: 13px;
  }
  .footer-inner {
    max-width: 1120px; margin: 0 auto; display: flex; justify-content: space-between;
    flex-wrap: wrap; gap: 16px; align-items: center;
  }
  .footer a { color: #ffca28; text-decoration: none; margin-right: 14px; font-weight: 600; }
</style>
"""


# ==========================================
# 4. BRAND ASSETS SERVING & LIVE PROMO CHECK
# ==========================================
@app.route("/health")
def health_check():
    try:
        conn = get_db()
        conn.execute("SELECT 1").fetchone()
        conn.close()
        return jsonify({"status": "ok", "realtime_backend": broker.backend_name}), 200
    except Exception as exc:
        return jsonify({"status": "error", "detail": str(exc)}), 500


@app.route("/brand-asset/<filename>")
def serve_brand_asset(filename):
    safe_name = secure_filename(filename)
    return send_from_directory(BRAND_DIR, safe_name)


@app.route("/api/check-promo")
def api_check_promo():
    code = request.args.get("code", "").strip().upper()
    if not code:
        return jsonify({"valid": False, "discount": 0, "message": ""})

    conn = get_db()
    promo = conn.execute(
        "SELECT * FROM promo_codes WHERE code = ? AND active = 1 AND times_used < max_uses", (code,)
    ).fetchone()
    conn.close()

    if not promo:
        return jsonify({"valid": False, "discount": 0, "message": "Invalid or expired promo/referral code."})

    label = "Parent Referral Discount" if promo["referrer_tag_code"] else "Promo Code Applied"
    return jsonify(
        {
            "valid": True,
            "discount": promo["discount_pkr"],
            "message": f"{label}: Rs. {promo['discount_pkr']} OFF applied!",
        }
    )


# ==========================================
# 5. UPGRADED MODERN STOREFRONT & ORDER FORM (/)
# ==========================================
@app.route("/", methods=["GET", "POST"])
def home():
    order_receipt = None
    error = None

    conn = get_db()
    settings = get_store_settings(conn)

    if request.method == "POST":
        customer_name = request.form.get("customer_name", "").strip()
        customer_phone = request.form.get("customer_phone", "").strip()
        city = request.form.get("city", "Lahore").strip() or "Lahore"
        delivery_address = request.form.get("delivery_address", "").strip()
        product_key = request.form.get("product_key", "stickers").strip()
        if product_key not in PRODUCT_CATALOG:
            product_key = "stickers"
        product_name = PRODUCT_CATALOG[product_key]["name"]
        payment_method = request.form.get("payment_method", "COD").strip()
        promo_input = request.form.get("promo_code", "").strip().upper()

        try:
            quantity = max(1, min(30, int(request.form.get("quantity", 1))))
        except ValueError:
            quantity = 1

        if not customer_name or not customer_phone:
            error = "Please enter your Name and Mobile / WhatsApp number."
        else:
            saved_filename = None
            file = request.files.get("payment_screenshot")
            if file and file.filename:
                if allowed_file(file.filename):
                    ext = file.filename.rsplit(".", 1)[1].lower()
                    safe_name = secure_filename(
                        f"pay_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{random.randint(100,999)}.{ext}"
                    )
                    file.save(os.path.join(UPLOAD_DIR, safe_name))
                    saved_filename = safe_name
                else:
                    error = "Please upload a valid image screenshot (PNG, JPG, or WEBP)."

            if not error:
                subtotal = calculate_order_total(product_key, quantity)
                discount_pkr = 0
                applied_code = ""
                referrer_tag = None

                if promo_input:
                    promo = conn.execute(
                        "SELECT * FROM promo_codes WHERE code = ? AND active = 1 AND times_used < max_uses",
                        (promo_input,),
                    ).fetchone()
                    if promo:
                        cur_p = conn.execute(
                            "UPDATE promo_codes SET times_used = times_used + 1 WHERE id = ? AND times_used < max_uses",
                            (promo["id"],),
                        )
                        if cur_p.rowcount == 1:
                            discount_pkr = min(subtotal - 100, promo["discount_pkr"])
                            applied_code = promo["code"]
                            referrer_tag = promo["referrer_tag_code"]

                total_pkr = max(100, subtotal - discount_pkr)
                order_no = generate_order_no(conn)
                cur_ord = conn.execute(
                    """
                    INSERT INTO website_orders
                    (order_no, customer_name, customer_phone, city, delivery_address, product_type, quantity, promo_code, discount_pkr, total_pkr, payment_method, screenshot_file, order_status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        order_no,
                        customer_name,
                        customer_phone,
                        city,
                        delivery_address,
                        product_name,
                        quantity,
                        applied_code,
                        discount_pkr,
                        total_pkr,
                        payment_method,
                        saved_filename,
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )
                order_id = cur_ord.lastrowid
                conn.commit()
                record_new_order_oms(
                    conn,
                    order_id=order_id,
                    order_no=order_no,
                    payment_method=payment_method,
                    total_pkr=total_pkr,
                    screenshot_file=saved_filename,
                    referrer_tag_code=referrer_tag,
                )

                ref_note = f"\nReferral Used: {applied_code} (+Rs. 50 credit to {referrer_tag})" if referrer_tag else ""
                send_telegram_alert(
                    conn,
                    f"New Back2Me Order!\n"
                    f"Order: {order_no}\n"
                    f"Item: {product_name} x{quantity}\n"
                    f"Customer: {customer_name} ({customer_phone}) - {city}\n"
                    f"Total: Rs. {total_pkr:,} ({payment_method}){ref_note}",
                )

                order_receipt = {
                    "order_no": order_no,
                    "customer_name": customer_name,
                    "product_name": product_name,
                    "quantity": quantity,
                    "discount_pkr": discount_pkr,
                    "total_pkr": total_pkr,
                    "payment_method": payment_method,
                }

    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Back2Me - Everything Finds Its Way Home!</title>{{ base_css|safe }}</head><body>

        <!-- STICKY NAVBAR -->
        <nav class="navbar">
          <div class="nav-inner">
            <a class="nav-logo" href="/">
              {% if settings['logo_file'] %}
                <img src="/brand-asset/{{ settings['logo_file'] }}" alt="Back2Me Logo" style="height:38px;width:auto;">
              {% else %}
                <span style="width:32px;height:32px;display:inline-block;">{{ backpack_svg|safe }}</span>
                Back<span>2</span>Me
              {% endif %}
            </a>
            <div class="nav-links">
              <a href="#how-it-works">How It Works</a>
              <a href="#products">Products</a>
              <a href="/track">Track Order</a>
              <a href="/parent">Parent Login</a>
              <a href="/school">School B2B</a>
              <a href="/ops/login" style="border:1.5px solid #cbd5e1;padding:6px 11px;border-radius:9px;color:#0a2540;">Ops Portal</a>
              <a class="nav-cta" href="#order-now">Order Now</a>
            </div>
          </div>
        </nav>

        <!-- HERO BANNER -->
        <section class="hero-banner">
          <div class="hero-grid">
            <div>
              <div class="hero-pill">Lost Your Bottle Again? Tag it &bull; Scan it &bull; Get it Back!</div>
              <h1 class="hero-title">Everything Finds Its Way Home!</h1>
              <p class="hero-sub">
                Never lose a school water bottle, lunch box, backpack, or uniform again. Stick or clip a waterproof <b>Back2Me Smart QR Tag</b>—anyone who finds it scans with their phone camera and alerts you on WhatsApp with GPS location in seconds!
              </p>
              <div class="hero-btns">
                <a class="hero-btn-primary" href="#order-now">Order Now &mdash; From Rs. 600</a>
                <a class="hero-btn-sec" href="#products">Explore Keychains &amp; Labels</a>
              </div>
              <div style="margin-top:18px;font-size:12.5px;color:#bbdefb;font-weight:600;">
                &#10003; Waterproof Glossy Vinyl &nbsp;&bull;&nbsp; &#10003; No Home Address Exposed &nbsp;&bull;&nbsp; &#10003; COD, EasyPaisa &amp; JazzCash
              </div>
            </div>

            <!-- BRAND LOGO & PRODUCT SHOWCASE CARD -->
            <div class="hero-mockup">
              {% if settings['logo_file'] %}
                <img src="/brand-asset/{{ settings['logo_file'] }}" alt="Back2Me Brand Logo" style="max-width:260px;width:100%;height:auto;margin:0 auto 8px;display:block;">
              {% else %}
                {{ full_logo_svg|safe }}
              {% endif %}

              {% if settings['hero_product_file'] %}
                <img src="/brand-asset/{{ settings['hero_product_file'] }}" alt="Back2Me Product Pack" style="width:100%;max-height:190px;object-fit:contain;border-radius:12px;margin-top:8px;">
              {% else %}
                <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px;">
                  <div style="background:#ff6fa5;color:#fff;border-radius:12px;padding:10px 6px;font-size:11px;font-weight:800;">
                    <div style="width:28px;height:28px;margin:0 auto 4px;">{{ heart_svg|safe }}</div>
                    4&times;4 cm Stickers
                  </div>
                  <div style="background:#1565c0;color:#fff;border-radius:12px;padding:10px 6px;font-size:11px;font-weight:800;">
                    <div style="width:28px;height:28px;margin:0 auto 4px;">{{ rocket_svg|safe }}</div>
                    Bag Keychains
                  </div>
                  <div style="background:#66bb6a;color:#fff;border-radius:12px;padding:10px 6px;font-size:11px;font-weight:800;">
                    <div style="width:28px;height:28px;margin:0 auto 4px;">{{ dino_svg|safe }}</div>
                    Uniform Labels
                  </div>
                </div>
              {% endif %}

              <div style="margin-top:12px;font-size:12.5px;font-weight:700;color:#0d47a1;">
                10 Kid-Friendly Designs &bull; Level-H Scratch-Resistant QR Code
              </div>
            </div>
          </div>
        </section>

        <!-- PRODUCT IN ACTION (3 ANGLES FROM YOUR JOURNAL) -->
        <section class="section" id="how-it-works">
          <h2 class="sec-title">See Back2Me in Action</h2>
          <p class="sec-sub">Works on water bottles, lunch boxes, backpacks, and school uniforms—no app needed.</p>
          <div class="steps-3">
            <div class="step-card">
              {% if settings['angle1_file'] %}
                <img src="/brand-asset/{{ settings['angle1_file'] }}" alt="Back2Me Retail Box & Sticker Sheet" style="width:100%;height:145px;object-fit:contain;border-radius:10px;margin-bottom:10px;">
              {% else %}
                <div class="step-num">1</div>
              {% endif %}
              <h3 style="margin:0 0 6px;color:#1565c0;font-size:17px;">1. Retail Pack &amp; 10 Stickers</h3>
              <p style="margin:0;font-size:13.5px;color:#445;">Scan your pack once, enter your mobile/WhatsApp &amp; 4-digit PIN to activate all 10 tags instantly.</p>
            </div>

            <div class="step-card">
              {% if settings['angle2_file'] %}
                <img src="/brand-asset/{{ settings['angle2_file'] }}" alt="Waterproof Bottle & Lunch Box Stickers" style="width:100%;height:145px;object-fit:contain;border-radius:10px;margin-bottom:10px;">
              {% else %}
                <div class="step-num">2</div>
              {% endif %}
              <h3 style="margin:0 0 6px;color:#1565c0;font-size:17px;">2. Stick on Bottles &amp; Lunch Boxes</h3>
              <p style="margin:0;font-size:13.5px;color:#445;">Waterproof glossy vinyl sticks firmly to plastic &amp; steel bottles, tiffin boxes, and geometry cases.</p>
            </div>

            <div class="step-card">
              {% if settings['angle3_file'] %}
                <img src="/brand-asset/{{ settings['angle3_file'] }}" alt="Scan Backpack QR with Phone" style="width:100%;height:145px;object-fit:contain;border-radius:10px;margin-bottom:10px;">
              {% else %}
                <div class="step-num">3</div>
              {% endif %}
              <h3 style="margin:0 0 6px;color:#1565c0;font-size:17px;">3. Scan &amp; Get It Back!</h3>
              <p style="margin:0;font-size:13.5px;color:#445;">Anyone with a phone camera scans the backpack or bottle tag to send WhatsApp, GPS pin, or Reception alert.</p>
            </div>
          </div>
        </section>

        <!-- PRODUCT LINE EXPANSION SHOWCASE -->
        <section class="section" id="products">
          <h2 class="sec-title">Choose Your Back2Me Pack</h2>
          <p class="sec-sub">Click any product below to select it in the order form.</p>
          <div class="prod-grid">
            {% for key, item in catalog.items() %}
            <div class="prod-card" id="pcard-{{ key }}" onclick="selectProduct('{{ key }}')">
              <div>
                <span class="prod-tag">{{ item['badge'] }}</span>
                <h3 style="margin:0 0 6px;font-size:17px;color:#111;">{{ item['name'] }}</h3>
                <p style="margin:0 0 12px;font-size:13px;color:#556;line-height:1.45;">{{ item['desc'] }}</p>
              </div>
              <div style="display:flex;justify-content:space-between;align-items:center;border-top:1px solid #eef2f7;padding-top:10px;">
                <b style="font-size:20px;color:#1565c0;">Rs. {{ "{:,}".format(item['unit_price']) }}</b>
                <span style="font-size:12px;font-weight:700;color:#2e7d32;">Select &rarr;</span>
              </div>
            </div>
            {% endfor %}
          </div>
        </section>

        <!-- ORDER CHECKOUT SECTION -->
        <section class="section" id="order-now" style="max-width:720px;">
          <div class="card">
            <div class="brand">
              <h1>Order Back<span>2</span>Me</h1>
              <div class="tagline">Fast Delivery Across Pakistan (2–3 Days)</div>
            </div>

            {% if settings['promo_poster_file'] %}
              <div style="text-align:center;margin-bottom:14px;">
                <img src="/brand-asset/{{ settings['promo_poster_file'] }}" alt="Back2Me Offer" style="max-width:320px;width:100%;border-radius:14px;box-shadow:0 4px 14px rgba(0,0,0,0.12);">
              </div>
            {% endif %}

            {% if error %}<div class="alert">{{ error }}</div>{% endif %}

            {% if order_receipt %}
              <div class="ok">
                <b>Order Confirmed! Order ID: {{ order_receipt['order_no'] }}</b><br>
                Thank you, {{ order_receipt['customer_name'] }}! Ordered: <b>{{ order_receipt['product_name'] }} &times; {{ order_receipt['quantity'] }}</b><br>
                {% if order_receipt['discount_pkr'] > 0 %}
                  Promo/Referral Discount: <b>-Rs. {{ order_receipt['discount_pkr'] }}</b><br>
                {% endif %}
                Total Payable: <b>Rs. {{ "{:,}".format(order_receipt['total_pkr']) }}</b> ({{ order_receipt['payment_method'] }})<br>
                <a href="/track?q={{ order_receipt['order_no'] }}" style="font-weight:800;color:#1565c0;display:inline-block;margin-top:6px;">Track Live Order Status &rarr;</a>
              </div>
            {% endif %}

            <form method="POST" enctype="multipart/form-data">
              <label>Select Product *</label>
              <select name="product_key" id="productSelect" onchange="updatePayUI()">
                {% for key, item in catalog.items() %}
                  <option value="{{ key }}" data-price="{{ item['unit_price'] }}">
                    {{ item['name'] }} — Rs. {{ "{:,}".format(item['unit_price']) }}
                  </option>
                {% endfor %}
              </select>

              <div class="grid-2">
                <div>
                  <label>Your Name *</label>
                  <input name="customer_name" required placeholder="e.g. Ammara Saqib">
                </div>
                <div>
                  <label>Mobile / WhatsApp *</label>
                  <input name="customer_phone" required placeholder="e.g. 03001234567">
                </div>
              </div>

              <div class="grid-2">
                <div>
                  <label>Quantity (Bundle Discounts Apply!)</label>
                  <input type="number" id="qtyInput" name="quantity" value="1" min="1" max="30" oninput="updatePayUI()">
                </div>
                <div>
                  <label>City</label>
                  <input name="city" value="Lahore" placeholder="e.g. Lahore">
                </div>
              </div>

              <label>Delivery Address (Optional for School Pickup)</label>
              <textarea name="delivery_address" rows="2" placeholder="House #, Street, Area..."></textarea>

              <!-- PROMO / PARENT REFERRAL CODE -->
              <label>Parent Referral or Promo Code (Optional — Get Rs. 50+ Off)</label>
              <div style="display:flex;gap:8px;">
                <input name="promo_code" id="promoInput" placeholder="e.g. HAF482" style="text-transform:uppercase;">
                <button type="button" class="btn btn-loc btn-sm" style="padding:10px 16px;" onclick="verifyPromo()">Apply</button>
              </div>
              <div id="promoMsg" style="font-size:12.5px;font-weight:700;margin-top:5px;"></div>

              <div id="bundleSummary" style="background:#e8f5e9;color:#1b5e20;padding:10px 12px;border-radius:10px;margin-top:12px;font-size:14px;font-weight:800;">
                Total Payable: Rs. 600
              </div>

              <label>Payment Method</label>
              <select name="payment_method" id="paySelect" onchange="updatePayUI()">
                <option value="COD">Cash on Delivery (COD)</option>
                <option value="EasyPaisa">EasyPaisa</option>
                <option value="JazzCash">JazzCash</option>
                <option value="Bank Transfer">Bank Transfer</option>
              </select>

              <!-- DYNAMIC PAYMENT DETAILS BOX -->
              <div id="digitalPayBox" style="display:none;background:#fff8e1;border:1.5px solid #ffe082;border-radius:12px;padding:12px;margin-top:10px;">
                <div style="font-size:13px;font-weight:700;color:#e65100;">
                  Amount to Send: <span id="totalPayText">Rs. 600</span>
                </div>

                <div id="box-EasyPaisa" class="pay-detail-card" style="display:none;">
                  <div style="font-weight:800;color:#2e7d32;">EasyPaisa Account Details</div>
                  <div><b>Account Title:</b> {{ settings['easypaisa_title'] or 'Configured in Admin Panel' }}</div>
                  <div>
                    <b>EasyPaisa Number:</b>
                    <span id="epNum">{{ settings['easypaisa_number'] or 'Not set yet' }}</span>
                    {% if settings['easypaisa_number'] %}
                      <button type="button" class="copy-btn" onclick="copyText('epNum', this)">Copy</button>
                    {% endif %}
                  </div>
                </div>

                <div id="box-JazzCash" class="pay-detail-card" style="display:none;">
                  <div style="font-weight:800;color:#c62828;">JazzCash Account Details</div>
                  <div><b>Account Title:</b> {{ settings['jazzcash_title'] or 'Configured in Admin Panel' }}</div>
                  <div>
                    <b>JazzCash Number:</b>
                    <span id="jcNum">{{ settings['jazzcash_number'] or 'Not set yet' }}</span>
                    {% if settings['jazzcash_number'] %}
                      <button type="button" class="copy-btn" onclick="copyText('jcNum', this)">Copy</button>
                    {% endif %}
                  </div>
                </div>

                <div id="box-Bank" class="pay-detail-card" style="display:none;">
                  <div style="font-weight:800;color:#1565c0;">Bank Transfer Details</div>
                  <div><b>Bank Name:</b> {{ settings['bank_name'] or 'Configured in Admin Panel' }}</div>
                  <div><b>Account Title:</b> {{ settings['bank_title'] or '-' }}</div>
                  <div>
                    <b>Account No:</b>
                    <span id="bankAcc">{{ settings['bank_account'] or '-' }}</span>
                    {% if settings['bank_account'] %}
                      <button type="button" class="copy-btn" onclick="copyText('bankAcc', this)">Copy</button>
                    {% endif %}
                  </div>
                  {% if settings['bank_iban'] %}
                  <div>
                    <b>IBAN:</b>
                    <span id="bankIban">{{ settings['bank_iban'] }}</span>
                    <button type="button" class="copy-btn" onclick="copyText('bankIban', this)">Copy</button>
                  </div>
                  {% endif %}
                </div>

                <label style="margin-top:10px;">Upload Payment Screenshot (Optional)</label>
                <input type="file" name="payment_screenshot" accept="image/*">
              </div>

              <button class="btn btn-call" type="submit">Place Order Now</button>
            </form>
          </div>
        </section>

        <!-- FAQ SECTION -->
        <section class="section" style="max-width:780px;">
          <h2 class="sec-title">Frequently Asked Questions</h2>
          <details class="faq-item" open>
            <summary>Is my child's home address or personal info visible when scanned?</summary>
            <p>Never. Back2Me does not ask for your home address during activation. You can also enable <b>Privacy Mode</b> to hide your phone number so finders can only reach you via WhatsApp or In-App Note.</p>
          </details>
          <details class="faq-item">
            <summary>Are the stickers and labels waterproof for daily washing?</summary>
            <p>Yes! Stickers are printed on waterproof glossy vinyl with Level-H (30% scratch tolerance) QR codes, and Iron-On Uniform Labels are machine-washable.</p>
          </details>
          <details class="faq-item">
            <summary>How do Parent Referral Rewards work?</summary>
            <p>Once you activate your pack, you get your own referral code inside the <a href="/parent">Parent Portal</a>. Share it with other parents—they get Rs. 50 off their order, and you earn Rs. 50 reward credit per referral!</p>
          </details>
        </section>

        <!-- FOOTER -->
        <footer class="footer">
          <div class="footer-inner">
            <div>
              <b style="color:#fff;font-size:16px;">Back2Me</b> &mdash; Everything Finds Its Way Home!
            </div>
            <div>
              <a href="/track">Track Order</a>
              <a href="/parent">Parent Portal</a>
              <a href="/school">School B2B Portal</a>
              <a href="/admin">Admin</a>
            </div>
          </div>
        </footer>

        <script>
          let activeDiscount = 0;

          function selectProduct(key) {
            document.getElementById("productSelect").value = key;
            document.querySelectorAll(".prod-card").forEach(el => el.classList.remove("selected"));
            const card = document.getElementById("pcard-" + key);
            if (card) card.classList.add("selected");
            updatePayUI();
            document.getElementById("order-now").scrollIntoView({ behavior: "smooth" });
          }

          function calcSubtotal(key, qty) {
            const sel = document.getElementById("productSelect");
            const opt = sel.options[sel.selectedIndex];
            const unit = parseInt(opt.getAttribute("data-price") || "600", 10);
            if (key === "stickers") {
              if (qty === 2) return 1100;
              if (qty === 3) return 1500;
              if (qty >= 4) return qty * 500;
            } else if (qty >= 2) {
              return (unit * qty) - (100 * (qty - 1));
            }
            return unit * qty;
          }

          function verifyPromo() {
            const code = document.getElementById("promoInput").value.trim();
            const msgEl = document.getElementById("promoMsg");
            if (!code) {
              activeDiscount = 0;
              msgEl.innerText = "";
              updatePayUI();
              return;
            }
            fetch("/api/check-promo?code=" + encodeURIComponent(code))
              .then(r => r.json())
              .then(data => {
                if (data.valid) {
                  activeDiscount = data.discount;
                  msgEl.style.color = "#2e7d32";
                  msgEl.innerText = data.message;
                } else {
                  activeDiscount = 0;
                  msgEl.style.color = "#c62828";
                  msgEl.innerText = data.message;
                }
                updatePayUI();
              });
          }

          function updatePayUI() {
            const key = document.getElementById("productSelect").value;
            const qty = Math.max(1, parseInt(document.getElementById("qtyInput").value || "1", 10));
            const subtotal = calcSubtotal(key, qty);
            const disc = Math.min(subtotal - 100, activeDiscount);
            const finalTotal = Math.max(100, subtotal - disc);

            let summary = "Total Payable: Rs. " + finalTotal.toLocaleString();
            if (disc > 0) {
              summary += " (Includes Rs. " + disc + " Promo/Referral Discount!)";
            }
            document.getElementById("bundleSummary").innerText = summary;
            document.getElementById("totalPayText").innerText = "Rs. " + finalTotal.toLocaleString();

            const payVal = document.getElementById("paySelect").value;
            document.getElementById("digitalPayBox").style.display = (payVal === "COD") ? "none" : "block";
            document.getElementById("box-EasyPaisa").style.display = (payVal === "EasyPaisa") ? "block" : "none";
            document.getElementById("box-JazzCash").style.display = (payVal === "JazzCash") ? "block" : "none";
            document.getElementById("box-Bank").style.display = (payVal === "Bank Transfer") ? "block" : "none";
          }

          function copyText(spanId, btn) {
            const txt = document.getElementById(spanId).innerText.trim();
            navigator.clipboard.writeText(txt).then(function() {
              const old = btn.innerText;
              btn.innerText = "Copied!";
              setTimeout(function() { btn.innerText = old; }, 1500);
            });
          }
        </script>
        </body></html>
        """,
        base_css=BASE_CSS,
        order_receipt=order_receipt,
        error=error,
        settings=settings,
        catalog=PRODUCT_CATALOG,
        full_logo_svg=FULL_BRAND_LOGO_SVG,
        backpack_svg=SVG_ICONS["backpack"],
        heart_svg=SVG_ICONS["heart"],
        rocket_svg=SVG_ICONS["rocket"],
        dino_svg=SVG_ICONS["dino"],
    )


# ==========================================
# 6. CUSTOMER LIVE ORDER TRACKING PAGE (/track -> registered via oms_bp)
# ==========================================


# ==========================================
# 7. SCHOOL LOST & FOUND B2B PORTAL (/school)
# ==========================================
@app.route("/school", methods=["GET", "POST"])
def school_portal():
    error = None
    success = None
    conn = get_db()

    if request.method == "POST" and request.form.get("action") == "login":
        scode = request.form.get("school_code", "").strip().upper()
        passcode = request.form.get("passcode", "").strip()
        rate_key = f"school_login:{request.remote_addr}:{scode}"
        limited, retry_after = login_limiter.is_limited(rate_key)
        if limited:
            error = f"Too many login attempts. Wait {retry_after}s."
        else:
            school = conn.execute("SELECT * FROM schools WHERE UPPER(school_code) = ?", (scode,)).fetchone()
            valid = False
            if school:
                stored = school["passcode"] or ""
                if stored.startswith(("scrypt:", "pbkdf2:")):
                    valid = check_password_hash(stored, passcode)
                elif hmac.compare_digest(stored, passcode):
                    valid = True
                    # Transparently upgrade legacy plaintext school passcode to hash
                    conn.execute(
                        "UPDATE schools SET passcode = ? WHERE id = ?",
                        (generate_password_hash(passcode), school["id"]),
                    )
                    conn.commit()
            if school and valid:
                login_limiter.reset(rate_key)
                session["school_id"] = school["id"]
                conn.close()
                return redirect(url_for("school_portal"))
            else:
                login_limiter.record_failure(rate_key)
                error = "Invalid School Code or Passcode."

    school_id = session.get("school_id")
    if school_id:
        school = conn.execute("SELECT * FROM schools WHERE id = ?", (school_id,)).fetchone()
        if not school:
            session.pop("school_id", None)
            conn.close()
            return redirect(url_for("school_portal"))

        sname = school["school_name"]

        if request.method == "POST" and request.form.get("action") == "log_found":
            fcode = request.form.get("tag_code", "").strip().upper()
            fspot = request.form.get("spot_label", "Kept at School Main Reception").strip()
            tag_row = conn.execute(
                "SELECT * FROM tags WHERE UPPER(tag_code) = ? AND school_name = ?", (fcode, sname)
            ).fetchone()
            if not tag_row:
                error = f"Tag {fcode} does not belong to {sname}."
            else:
                conn.execute(
                    """
                    INSERT INTO finder_messages (tag_code, finder_name, spot_label, message_text, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        tag_row["tag_code"],
                        f"{sname} Reception",
                        fspot,
                        f"Item logged at {sname} Lost & Found Desk ({fspot}).",
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )
                conn.commit()
                notify_tag_realtime(
                    tag_row,
                    "finder.spot_alert",
                    {
                        "tag_code": tag_row["tag_code"],
                        "finder_name": f"{sname} Reception",
                        "spot_label": fspot,
                        "message": f"Item logged at {sname} Lost & Found Desk ({fspot}).",
                    },
                )
                success = f"Logged {tag_row['tag_code']} as found ({fspot})!"

        school_tags = conn.execute(
            """
            SELECT t.*, (SELECT COUNT(*) FROM scan_logs s WHERE s.tag_code = t.tag_code) AS scans
            FROM tags t WHERE t.school_name = ? ORDER BY t.id DESC
            """,
            (sname,),
        ).fetchall()

        total_school_packs = len(school_tags)
        active_school_packs = sum(1 for t in school_tags if t["status"] == "active")
        total_school_scans = sum(t["scans"] for t in school_tags)

        alerts = conn.execute(
            """
            SELECT m.*, t.child_nickname, t.parent_name, t.phone, t.hide_phone
            FROM finder_messages m
            JOIN tags t ON t.tag_code = m.tag_code
            WHERE t.school_name = ?
            ORDER BY m.id DESC LIMIT 25
            """,
            (sname,),
        ).fetchall()
        conn.close()

        return render_template_string(
            """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
            <title>{{ school['school_name'] }} - Lost &amp; Found Portal</title>{{ base_css|safe }}</head><body>
            <div class="wide-wrap"><div class="card">
              <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
                <div>
                  <h1 style="margin:0;color:#1565c0;">{{ school['school_name'] }}</h1>
                  <span style="font-size:13px;color:#666;">Back2Me School Lost &amp; Found Reception Portal (Code: <b>{{ school['school_code'] }}</b>)</span>
                  <span style="display:inline-flex;align-items:center;gap:6px;background:#dcfce7;color:#166534;padding:3px 10px;border-radius:999px;font-size:11.5px;font-weight:700;margin-left:8px;">&#9679; Live Desk Active</span>
                </div>
                <a class="btn btn-dark btn-sm" href="/school/logout">Logout</a>
              </div>

              <div class="stats-grid">
                <div class="stat-card">
                  <div class="num">{{ total_school_packs }}</div>
                  <div class="lbl">Total School Packs</div>
                </div>
                <div class="stat-card">
                  <div class="num">{{ active_school_packs }}</div>
                  <div class="lbl">Activated by Parents</div>
                </div>
                <div class="stat-card">
                  <div class="num">{{ total_school_scans }}</div>
                  <div class="lbl">Total QR Scans</div>
                </div>
                <div class="stat-card">
                  <div class="num">{{ alerts|length }}</div>
                  <div class="lbl">Lost &amp; Found Alerts</div>
                </div>
              </div>

              {% if error %}<div class="alert">{{ error }}</div>{% endif %}
              {% if success %}<div class="ok">{{ success }}</div>{% endif %}

              <form method="POST" style="background:#f4f8ff;padding:14px;border-radius:12px;border:1px solid #cfe0fc;display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap;">
                <input type="hidden" name="action" value="log_found">
                <div style="flex:1;min-width:160px;">
                  <label style="margin-top:0;">Found Item Tag Code *</label>
                  <input name="tag_code" required placeholder="e.g. B2M-XXXXX" style="text-transform:uppercase;">
                </div>
                <div style="flex:2;min-width:200px;">
                  <label style="margin-top:0;">Where is the item kept?</label>
                  <input name="spot_label" value="Kept at School Main Reception" required>
                </div>
                <button class="btn btn-call btn-sm" type="submit" style="padding:11px 18px;">+ Log Found Item</button>
              </form>

              <h3 style="margin:20px 0 6px;color:#ec407a;">Recent Lost &amp; Found Alerts</h3>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Time</th>
                      <th>Tag Code</th>
                      <th>Student</th>
                      <th>Location / Alert</th>
                      <th>Reported By</th>
                      <th>Parent Contact</th>
                    </tr>
                  </thead>
                  <tbody>
                    {% for a in alerts %}
                    <tr>
                      <td>{{ a['created_at'] }}</td>
                      <td><b>{{ a['tag_code'] }}</b></td>
                      <td>{{ a['child_nickname'] or '-' }}</td>
                      <td><b>{{ a['spot_label'] }}</b>: {{ a['message_text'] }}</td>
                      <td>{{ a['finder_name'] }}</td>
                      <td>
                        {% if a['hide_phone'] %}
                          <a href="/t/{{ a['tag_code'] }}" target="_blank">WhatsApp via Scan Page</a>
                        {% else %}
                          {{ a['parent_name'] }} ({{ a['phone'] }})
                        {% endif %}
                      </td>
                    </tr>
                    {% else %}
                    <tr><td colspan="6" style="text-align:center;color:#777;padding:16px;">No lost &amp; found alerts logged yet.</td></tr>
                    {% endfor %}
                  </tbody>
                </table>
              </div>

              <h3 style="margin:22px 0 6px;color:#1565c0;">School Student Tags</h3>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Tag Code</th>
                      <th>Product</th>
                      <th>Status</th>
                      <th>Student Name / Class</th>
                      <th>Parent</th>
                      <th>Scans</th>
                      <th>Scan Link</th>
                    </tr>
                  </thead>
                  <tbody>
                    {% for t in school_tags %}
                    <tr>
                      <td><b>{{ t['tag_code'] }}</b></td>
                      <td>{{ t['product_type'] }}</td>
                      <td><span class="badge b-{{ t['status'] }}">{{ t['status'] }}</span></td>
                      <td>{{ t['child_nickname'] or '-' }}</td>
                      <td>{{ t['parent_name'] or 'Not activated' }}</td>
                      <td>{{ t['scans'] }}</td>
                      <td><a href="/t/{{ t['tag_code'] }}" target="_blank">Open Page</a></td>
                    </tr>
                    {% endfor %}
                  </tbody>
                </table>
              </div>
            </div></div>
            <script>
              (function connectSchoolSSE() {
                const es = new EventSource("/sse/school");
                function pop(msg) {
                  const box = document.createElement("div");
                  box.style.cssText = "position:fixed;bottom:16px;right:16px;background:#0a2540;color:#fff;padding:12px 16px;border-radius:12px;box-shadow:0 8px 24px rgba(0,0,0,0.25);z-index:999;font-size:13px;border-left:4px solid #ffca28;";
                  box.innerHTML = msg + ' <button onclick="location.reload()" style="margin-left:8px;background:#ffca28;color:#111;border:none;padding:4px 8px;border-radius:6px;font-weight:700;cursor:pointer;">Refresh</button>';
                  document.body.appendChild(box);
                }
                es.addEventListener("tag.scanned", (e) => {
                  const d = JSON.parse(e.data).payload;
                  pop("Student Tag Scanned: <b>" + d.tag_code + "</b>");
                });
                es.addEventListener("finder.spot_alert", (e) => {
                  const d = JSON.parse(e.data).payload;
                  pop("Lost &amp; Found Alert (" + d.tag_code + "): " + d.spot_label);
                });
                es.addEventListener("chat.started", (e) => {
                  const d = JSON.parse(e.data).payload;
                  pop("Live Finder Chat started on <b>" + d.tag_code + "</b>");
                });
              })();
            </script>
            </body></html>
            """,
            base_css=BASE_CSS,
            school=school,
            school_tags=school_tags,
            total_school_packs=total_school_packs,
            active_school_packs=active_school_packs,
            total_school_scans=total_school_scans,
            alerts=alerts,
            error=error,
            success=success,
        )

    conn.close()
    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>School B2B Portal Login - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wrap"><div class="card">
          <div class="brand">
            <h1>Back<span>2</span>Me</h1>
            <div class="tagline">School Lost &amp; Found B2B Portal</div>
          </div>
          <p style="font-size:13.5px;color:#555;text-align:center;">
            Partner schools can log in to view student lost-item scans and log found items at reception.
          </p>
          {% if error %}<div class="alert">{{ error }}</div>{% endif %}
          <form method="POST">
            <input type="hidden" name="action" value="login">
            <label>School Code *</label>
            <input name="school_code" required placeholder="e.g. SKANS-LHR" style="text-transform:uppercase;" autofocus>
            <label>School Passcode *</label>
            <input type="password" name="passcode" required placeholder="Enter school passcode">
            <button class="btn btn-call" type="submit">Login to School Dashboard</button>
          </form>
          <p class="muted"><a href="/">&larr; Back to Storefront</a></p>
        </div></div></body></html>
        """,
        base_css=BASE_CSS,
        error=error,
    )


@app.route("/school/logout")
def school_logout():
    session.pop("school_id", None)
    return redirect(url_for("school_portal"))


# ==========================================
# 8. PUBLIC SCAN PAGE (/t/<tag_code>)
# ==========================================
@app.route("/t/<tag_code>", methods=["GET", "POST"])
def scan_tag(tag_code):
    conn = get_db()
    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
    if not tag:
        conn.close()
        abort(404, description="Invalid Back2Me Tag Code.")

    if request.method == "GET":
        now_scan = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO scan_logs (tag_code, scanned_at, user_agent, ip_address) VALUES (?, ?, ?, ?)",
            (
                tag_code,
                now_scan,
                request.headers.get("User-Agent", "")[:180],
                request.remote_addr,
            ),
        )
        conn.commit()
        if tag["status"] == "active":
            notify_tag_realtime(
                tag,
                "tag.scanned",
                {
                    "tag_code": tag_code,
                    "child_nickname": tag["child_nickname"] or "",
                    "scanned_at": now_scan,
                },
            )

    if tag["status"] == "unclaimed":
        error = None
        if request.method == "POST":
            parent_name = request.form.get("parent_name", "").strip()
            phone = request.form.get("phone", "").strip()
            whatsapp = request.form.get("whatsapp", "").strip() or phone
            school_office = request.form.get("school_office", "").strip() or (tag["school_office"] or "")
            child_nickname = request.form.get("child_nickname", "").strip()
            custom_message = request.form.get("custom_message", "").strip() or (
                "Assalam-o-Alaikum! You found my child's lost school item. Please contact us so we can get it back!"
            )
            hide_phone = 1 if request.form.get("hide_phone") == "1" else 0
            pin = request.form.get("pin", "").strip()

            if not parent_name or not phone or len(pin) < 4:
                error = "Please enter Parent Name, Phone Number, and at least a 4-digit PIN."
            else:
                conn.execute(
                    """
                    UPDATE tags
                    SET status = 'active',
                        parent_name = ?,
                        phone = ?,
                        whatsapp = ?,
                        school_office = ?,
                        child_nickname = ?,
                        custom_message = ?,
                        hide_phone = ?,
                        pin_hash = ?,
                        activated_at = ?
                    WHERE tag_code = ?
                    """,
                    (
                        parent_name,
                        phone,
                        whatsapp,
                        school_office,
                        child_nickname,
                        custom_message,
                        hide_phone,
                        generate_password_hash(pin),
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        tag_code,
                    ),
                )
                conn.commit()
                ensure_parent_referral_code(conn, tag_code, child_nickname or parent_name)
                conn.close()
                return redirect(url_for("scan_tag", tag_code=tag_code))

        conn.close()
        return render_template_string(
            """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
            <title>Activate Pack {{ tag_code }} - Back2Me</title>{{ base_css|safe }}</head><body>
            <div class="wrap"><div class="card">
              <div class="brand">
                <h1>Back<span>2</span>Me</h1>
                <div class="tagline">Activate Your Pack ({{ tag_code }})</div>
              </div>
              {% if tag['school_name'] %}
                <div class="school-banner">Official Partner Pack: {{ tag['school_name'] }}</div>
              {% endif %}
              {% if error %}<div class="alert">{{ error }}</div>{% endif %}
              <p style="font-size:14px;color:#444;">Fill in your contact details once. For safety, <b>do not enter your home address</b>.</p>
              <form method="POST">
                <label>Parent / Guardian Name *</label>
                <input name="parent_name" required placeholder="e.g. Mrs. Saqib">
                <label>Mobile / Call Number *</label>
                <input name="phone" required placeholder="e.g. 03001234567">
                <label>WhatsApp Number (leave blank if same as above)</label>
                <input name="whatsapp" placeholder="e.g. 03001234567">
                <label>School Office Number (Optional)</label>
                <input name="school_office" value="{{ tag['school_office'] or '' }}" placeholder="e.g. 04235712345">
                <label>Child's First Name / Class (Optional)</label>
                <input name="child_nickname" placeholder="e.g. Hafsa - Grade 6">
                <label>Message Shown to Finder</label>
                <textarea name="custom_message" rows="2" placeholder="I'm lost! Please contact my parent or school office."></textarea>

                <div class="check-row">
                  <input type="checkbox" id="hidePhone" name="hide_phone" value="1">
                  <label for="hidePhone"><b>Privacy Mode:</b> Hide my phone number on scan page (Allow WhatsApp &amp; In-App Note only)</label>
                </div>

                <label>Set a 4-Digit PIN (to edit/pause this tag later) *</label>
                <input name="pin" type="password" minlength="4" maxlength="10" required placeholder="e.g. 1234">
                <button class="btn btn-call" type="submit">Activate My Back2Me Pack</button>
              </form>
            </div></div></body></html>
            """,
            base_css=BASE_CSS,
            tag=tag,
            tag_code=tag_code,
            error=error,
        )

    if tag["status"] == "disabled":
        conn.close()
        return render_template_string(
            """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
            <title>Back2Me Tag Paused</title>{{ base_css|safe }}</head><body>
            <div class="wrap"><div class="card">
              <div class="brand"><h1>Back<span>2</span>Me</h1></div>
              <p style="text-align:center;">This tag (<b>{{ tag_code }}</b>) is currently paused by its owner.</p>
              <p class="muted"><a href="/manage/{{ tag_code }}">Parent? Manage or Unpause this tag</a></p>
            </div></div></body></html>
            """,
            base_css=BASE_CSS,
            tag_code=tag_code,
        )

    spot_success = None
    spot_wa_url = None
    hide_phone = bool(tag["hide_phone"])
    wa_num = "" if hide_phone else format_wa_number(tag["whatsapp"] or tag["phone"])

    if request.method == "POST":
        spot_label = request.form.get("spot_label", "").strip()
        finder_name = request.form.get("finder_name", "").strip()
        message_text = request.form.get("message_text", "").strip()

        if spot_label or message_text:
            conn.execute(
                """
                INSERT INTO finder_messages (tag_code, finder_name, spot_label, message_text, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    tag_code,
                    finder_name or "Anonymous Finder",
                    spot_label or "Custom Note",
                    message_text or spot_label,
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()
            summary = spot_label if not message_text else f"{spot_label} - {message_text}" if spot_label else message_text
            spot_success = f"Alert saved for parent: \"{summary}\""
            notify_tag_realtime(
                tag,
                "finder.spot_alert",
                {
                    "tag_code": tag_code,
                    "finder_name": finder_name or "Anonymous Finder",
                    "spot_label": spot_label or "Custom Note",
                    "message": summary,
                },
            )
            if not hide_phone and wa_num:
                spot_wa_url = f"https://wa.me/{wa_num}?text=" + quote(
                    f"Assalam-o-Alaikum! I found your Back2Me item ({tag_code}). Update: {summary}"
                )

    wa_text = quote(
        f"Assalam-o-Alaikum! I found a Back2Me tagged item (Code: {tag_code}). Please let me know how to return it."
    )
    wa_link = f"https://wa.me/{wa_num}?text={wa_text}" if (not hide_phone and wa_num) else ""
    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Found Item - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wrap"><div class="card">
          <div class="brand">
            <h1>Back<span>2</span>Me</h1>
            <div class="tagline">Everything Finds Its Way Home!</div>
          </div>

          {% if tag['school_name'] %}
            <div class="school-banner">School Partner: {{ tag['school_name'] }}</div>
          {% endif %}

          <h2 style="text-align:center;margin:8px 0 4px;color:#ec407a;">You Found a Lost Item!</h2>
          {% if tag['child_nickname'] %}
            <p style="text-align:center;margin:0;font-weight:600;color:#444;">Belongs to: {{ tag['child_nickname'] }}</p>
          {% endif %}
          <div class="msg-box">{{ tag['custom_message'] }}</div>

          {% if spot_success %}
            <div class="ok">
              {{ spot_success }}
              {% if spot_wa_url %}
                <a class="btn btn-wa btn-sm" style="display:block;margin-top:8px;" href="{{ spot_wa_url }}" target="_blank">Also Send This on WhatsApp &rarr;</a>
              {% endif %}
            </div>
          {% endif %}

          {% if not hide_phone and wa_link %}
            <a class="btn btn-wa" href="{{ wa_link }}" target="_blank">WhatsApp Parent</a>
            <a class="btn btn-call" href="tel:{{ tag['phone'] }}">Call Parent ({{ tag['parent_name'] }})</a>
          {% else %}
            <p style="text-align:center;font-size:12.5px;color:#1565c0;background:#eef5ff;padding:8px 10px;border-radius:10px;margin:8px 0;">
              <b>Privacy Mode Active:</b> Parent phone number is hidden. Use Private Live Chat or Quick Spot Alerts below.
            </p>
          {% endif %}

          <form method="POST" action="/t/{{ tag['tag_code'] }}/start-chat">
            <button class="btn btn-green" type="submit">Message Parent Privately (Live Chat)</button>
          </form>

          {% if tag['school_office'] %}
            <a class="btn btn-school" href="tel:{{ tag['school_office'] }}">
              Call {{ tag['school_name'] or 'School' }} Office
            </a>
          {% endif %}

          <button class="btn btn-loc" type="button" onclick="sendLocation()">
            {% if hide_phone %}Share My GPS Pin Privately (Live Chat){% else %}Send My GPS Location via WhatsApp{% endif %}
          </button>

          <div style="margin-top:18px;padding-top:14px;border-top:1px solid #e6ecf5;">
            <div style="font-size:13px;font-weight:700;color:#1565c0;text-align:center;">
              1-Tap Quick Spot Alert (Notify Parent Instantly)
            </div>
            <div class="spot-grid">
              <form method="POST">
                <input type="hidden" name="spot_label" value="Left at School Reception">
                <button class="spot-btn" type="submit">Left at School Reception</button>
              </form>
              <form method="POST">
                <input type="hidden" name="spot_label" value="Found in School Canteen">
                <button class="spot-btn" type="submit">Found in Canteen</button>
              </form>
              <form method="POST">
                <input type="hidden" name="spot_label" value="Found in School Van / Bus">
                <button class="spot-btn" type="submit">Found in School Van</button>
              </form>
            </div>
          </div>

          <form method="POST" style="margin-top:14px;background:#f8fbff;padding:12px;border-radius:12px;border:1px solid #e1ebf7;">
            <div style="font-size:13px;font-weight:700;color:#333;">Leave an In-App Note for Parent (No WhatsApp Needed)</div>
            <input name="finder_name" placeholder="Your Name / Role (e.g. Gate Guard, Teacher)" style="margin-top:8px;">
            <textarea name="message_text" rows="2" required placeholder="Write where you kept the item..." style="margin-top:8px;"></textarea>
            <button class="btn btn-dark btn-sm" type="submit" style="width:100%;margin-top:8px;padding:10px;">Send Note to Parent</button>
          </form>

          <p class="muted">
            Tag ID: <b>{{ tag['tag_code'] }}</b> &bull;
            <a href="/manage/{{ tag['tag_code'] }}">Parent? Edit / Pause Tag</a>
          </p>
        </div></div>
        <script>
          function sendLocation() {
            if (!navigator.geolocation) {
              alert("Location is not supported on this browser.");
              return;
            }
            navigator.geolocation.getCurrentPosition(function(pos) {
              const lat = pos.coords.latitude.toFixed(6);
              const lng = pos.coords.longitude.toFixed(6);
              {% if hide_phone %}
                const f = document.createElement("form");
                f.method = "POST";
                f.action = "/t/{{ tag['tag_code'] }}/start-chat";
                [["lat", lat], ["lng", lng]].forEach(([k, v]) => {
                  const inp = document.createElement("input");
                  inp.type = "hidden"; inp.name = k; inp.value = v;
                  f.appendChild(inp);
                });
                document.body.appendChild(f);
                f.submit();
              {% else %}
                const mapsUrl = "https://maps.google.com/?q=" + lat + "," + lng;
                const text = encodeURIComponent("Assalam-o-Alaikum! I found your Back2Me item ({{ tag['tag_code'] }}). My location: " + mapsUrl);
                window.open("https://wa.me/{{ wa_num }}?text=" + text, "_blank");
              {% endif %}
            }, function() {
              alert("Could not get location. Please use Live Chat or Quick Spot buttons above.");
            });
          }
        </script>
        </body></html>
        """,
        base_css=BASE_CSS,
        tag=tag,
        wa_link=wa_link,
        wa_num=wa_num,
        hide_phone=hide_phone,
        spot_success=spot_success,
        spot_wa_url=spot_wa_url,
    )


# ==========================================
# 9. PARENT PORTAL & REFERRAL REWARDS (/parent)
# ==========================================
@app.route("/parent", methods=["GET", "POST"])
def parent_portal():
    error = None
    if request.method == "POST":
        raw_phone = request.form.get("phone", "").strip()
        pin = request.form.get("pin", "").strip()
        norm_phone = format_wa_number(raw_phone)
        rate_key = f"parent_login:{request.remote_addr}:{norm_phone}"
        limited, retry_after = login_limiter.is_limited(rate_key)
        if limited:
            error = f"Too many PIN attempts. Please wait {retry_after} seconds."
        else:
            conn = get_db()
            all_active = conn.execute("SELECT * FROM tags WHERE status != 'unclaimed'").fetchall()
            conn.close()

            matched_tags = []
            valid_pin = False
            for t in all_active:
                if format_wa_number(t["phone"]) == norm_phone and norm_phone:
                    matched_tags.append(t)
                    if t["pin_hash"] and check_password_hash(t["pin_hash"], pin):
                        valid_pin = True

            if matched_tags and valid_pin:
                login_limiter.reset(rate_key)
                session["parent_phone_wa"] = norm_phone
                for t in matched_tags:
                    session[f"pin_ok_{t['tag_code']}"] = True
                return redirect(url_for("parent_portal"))
            else:
                login_limiter.record_failure(rate_key)
                error = "No activated pack found for this Mobile Number & PIN."

    logged_wa = session.get("parent_phone_wa")
    if logged_wa:
        conn = get_db()
        all_active = conn.execute(
            """
            SELECT t.*,
              (SELECT COUNT(*) FROM scan_logs s WHERE s.tag_code = t.tag_code) AS scans,
              (SELECT COUNT(*) FROM finder_messages m WHERE m.tag_code = t.tag_code) AS notes
            FROM tags t WHERE t.status != 'unclaimed' ORDER BY t.id DESC
            """
        ).fetchall()

        my_packs = []
        total_credits = 0
        primary_ref_code = ""
        for t in all_active:
            if format_wa_number(t["phone"]) == logged_wa:
                td = dict(t)
                ref = ensure_parent_referral_code(conn, td["tag_code"], td["child_nickname"] or td["parent_name"])
                td["referral_code"] = ref
                if not primary_ref_code:
                    primary_ref_code = ref
                total_credits += td.get("referral_credits") or 0
                session[f"pin_ok_{td['tag_code']}"] = True
                my_packs.append(td)

        my_codes = [p["tag_code"] for p in my_packs]
        active_chats = []
        if my_codes:
            placeholders = ",".join("?" for _ in my_codes)
            active_chats = conn.execute(
                f"SELECT * FROM finder_chat_sessions WHERE tag_code IN ({placeholders}) ORDER BY id DESC LIMIT 10",
                my_codes,
            ).fetchall()
        conn.close()

        share_text = quote(
            f"Assalam-o-Alaikum! I use Back2Me Smart QR Stickers & Bag Keychains for my kids' school items. Use my referral code {primary_ref_code} to get Rs. 50 OFF your order at {get_base_url()}"
        )

        return render_template_string(
            """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
            <title>My Back2Me Packs</title>{{ base_css|safe }}</head><body>
            <div class="wrap"><div class="card">
              <div style="display:flex;justify-content:space-between;align-items:center;">
                <div>
                  <h2 style="margin:0;color:#1565c0;">My Back<span style="color:#f9a825;">2</span>Me Packs</h2>
                  <span style="font-size:12px;color:#666;">Manage tags &amp; referral rewards</span>
                  <span style="display:inline-flex;align-items:center;gap:5px;background:#dcfce7;color:#166534;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;margin-left:6px;">&#9679; Live Alerts On</span>
                </div>
                <a class="btn btn-dark btn-sm" href="/parent/logout">Logout</a>
              </div>

              {% if primary_ref_code %}
              <div style="margin-top:14px;background:linear-gradient(135deg,#fff8e1,#fff3cd);border:1.5px solid #ffd54f;border-radius:14px;padding:14px;">
                <div style="display:flex;justify-content:space-between;align-items:center;">
                  <div style="font-weight:800;color:#e65100;font-size:14px;">Refer &amp; Earn Rs. 50</div>
                  <div style="background:#2e7d32;color:#fff;font-size:12px;font-weight:800;padding:3px 10px;border-radius:999px;">
                    Wallet: Rs. {{ total_credits }}
                  </div>
                </div>
                <p style="font-size:12.5px;color:#444;margin:6px 0 8px;">
                  Share your code with other parents! They get <b>Rs. 50 OFF</b> and you earn <b>Rs. 50 credit</b> per order:
                </p>
                <div style="display:flex;align-items:center;gap:8px;background:#fff;padding:8px 10px;border-radius:10px;border:1px dashed #f57f17;">
                  <b id="myRefCode" style="font-size:16px;color:#1565c0;letter-spacing:1px;">{{ primary_ref_code }}</b>
                  <button type="button" class="copy-btn" onclick="copyRef(this)">Copy Code</button>
                  <a href="https://wa.me/?text={{ share_text }}" target="_blank"
                     style="margin-left:auto;background:#25D366;color:#fff;text-decoration:none;padding:5px 10px;border-radius:6px;font-size:12px;font-weight:700;">
                    Share on WhatsApp
                  </a>
                </div>
              </div>
              {% endif %}

              {% if active_chats %}
              <div style="margin-top:14px;background:#eef5ff;border:1.5px solid #90caf9;border-radius:14px;padding:12px;">
                <div style="font-weight:800;color:#0d47a1;font-size:14px;margin-bottom:6px;">Live Finder Chats</div>
                {% for ch in active_chats %}
                  <div style="display:flex;justify-content:space-between;align-items:center;background:#fff;padding:8px 10px;border-radius:10px;margin-top:6px;font-size:12.5px;">
                    <div>
                      <b>{{ ch['tag_code'] }}</b> &mdash; {{ ch['finder_name'] }}
                      <span class="badge {% if ch['status']=='open' %}b-active{% else %}b-Paid{% endif %}">{{ ch['status'] }}</span>
                    </div>
                    <a class="btn btn-green btn-sm" href="/chat/{{ ch['session_token'] }}">Open Chat</a>
                  </div>
                {% endfor %}
              </div>
              {% endif %}

              <div style="margin-top:16px;">
                {% for p in my_packs %}
                <div class="pack-item">
                  <div style="display:flex;justify-content:space-between;align-items:center;">
                    <div>
                      <b style="font-size:16px;color:#1565c0;">{{ p['tag_code'] }}</b>
                      {% if p['child_nickname'] %} &mdash; <b>{{ p['child_nickname'] }}</b>{% endif %}
                    </div>
                    <span class="badge b-{{ p['status'] }}">{{ p['status'] }}</span>
                  </div>
                  <div style="font-size:12px;color:#555;margin-top:3px;">Product: <b>{{ p['product_type'] }}</b></div>
                  {% if p['school_name'] %}
                    <div style="font-size:12px;color:#1a237e;font-weight:700;margin-top:2px;">School: {{ p['school_name'] }}</div>
                  {% endif %}
                  <p style="font-size:13px;color:#444;margin:6px 0;">
                    Phone: <b>{{ p['phone'] }}</b> {% if p['hide_phone'] %}<span class="badge b-Paid">Number Hidden</span>{% endif %}<br>
                    Scans: <b>{{ p['scans'] }}</b> &bull; Finder Notes: <b>{{ p['notes'] }}</b>
                  </p>
                  <div style="display:flex;gap:8px;margin-top:10px;">
                    <a class="btn btn-call btn-sm" style="flex:1;" href="/manage/{{ p['tag_code'] }}">Edit / View Finder Notes</a>
                    <a class="btn btn-loc btn-sm" href="/t/{{ p['tag_code'] }}" target="_blank">Preview</a>
                  </div>
                </div>
                {% else %}
                <p style="text-align:center;color:#666;">No packs linked to this phone number.</p>
                {% endfor %}
              </div>
              <p class="muted"><a href="/">&larr; Back to Storefront</a></p>
            </div></div>
            <script>
              function copyRef(btn) {
                const code = document.getElementById("myRefCode").innerText.trim();
                navigator.clipboard.writeText(code).then(() => {
                  btn.innerText = "Copied!";
                  setTimeout(() => btn.innerText = "Copy Code", 1500);
                });
              }
              (function connectParentSSE() {
                const es = new EventSource("/sse/parent");
                function pop(msg) {
                  const box = document.createElement("div");
                  box.style.cssText = "position:fixed;bottom:16px;right:16px;background:#0d47a1;color:#fff;padding:12px 16px;border-radius:12px;box-shadow:0 8px 24px rgba(0,0,0,0.25);z-index:999;font-size:13px;";
                  box.innerHTML = msg + ' <button onclick="location.reload()" style="margin-left:8px;background:#ffca28;color:#111;border:none;padding:4px 8px;border-radius:6px;font-weight:700;cursor:pointer;">View</button>';
                  document.body.appendChild(box);
                }
                es.addEventListener("tag.scanned", (e) => {
                  const d = JSON.parse(e.data).payload;
                  pop("QR Scanned: <b>" + d.tag_code + "</b>");
                });
                es.addEventListener("finder.spot_alert", (e) => {
                  const d = JSON.parse(e.data).payload;
                  pop("Spot Alert (" + d.tag_code + "): " + d.spot_label);
                });
                es.addEventListener("chat.started", (e) => {
                  const d = JSON.parse(e.data).payload;
                  pop("New Live Finder Chat on <b>" + d.tag_code + "</b>!");
                });
                es.addEventListener("chat.message", (e) => {
                  const d = JSON.parse(e.data).payload;
                  pop("New Finder Message on <b>" + d.tag_code + "</b>");
                });
              })();
            </script>
            </body></html>
            """,
            base_css=BASE_CSS,
            my_packs=my_packs,
            active_chats=active_chats,
            primary_ref_code=primary_ref_code,
            total_credits=total_credits,
            share_text=share_text,
        )

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Parent Login - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wrap"><div class="card">
          <div class="brand">
            <h1>Back<span>2</span>Me</h1>
            <div class="tagline">Parent Portal Login</div>
          </div>
          <p style="font-size:13.5px;color:#555;text-align:center;">
            Update your phone number, toggle privacy mode, pause a tag, or share your referral code.
          </p>
          {% if error %}<div class="alert">{{ error }}</div>{% endif %}
          <form method="POST">
            <label>Registered Mobile Number *</label>
            <input name="phone" required placeholder="e.g. 03001234567" autofocus>
            <label>Your 4-Digit PIN *</label>
            <input type="password" name="pin" required placeholder="e.g. 1234">
            <button class="btn btn-call" type="submit">View &amp; Edit My Packs</button>
          </form>
          <p class="muted"><a href="/">&larr; Back to Storefront</a></p>
        </div></div></body></html>
        """,
        base_css=BASE_CSS,
        error=error,
    )


@app.route("/parent/logout")
def parent_logout():
    session.pop("parent_phone_wa", None)
    for k in [key for key in list(session.keys()) if key.startswith("pin_ok_")]:
        session.pop(k, None)
    return redirect(url_for("parent_portal"))


# ==========================================
# 10. SINGLE TAG EDIT / PRIVACY / FINDER NOTES
# ==========================================
@app.route("/manage/<tag_code>", methods=["GET", "POST"])
def manage_tag(tag_code):
    conn = get_db()
    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
    if not tag or tag["status"] == "unclaimed":
        conn.close()
        return redirect(url_for("scan_tag", tag_code=tag_code))

    unlocked = session.get(f"pin_ok_{tag_code}", False)
    error = None
    success = None

    if request.method == "POST":
        action = request.form.get("action")
        if action == "unlock":
            pin = request.form.get("pin", "")
            if check_password_hash(tag["pin_hash"], pin):
                session[f"pin_ok_{tag_code}"] = True
                unlocked = True
            else:
                error = "Incorrect PIN. Please try again."
        elif action == "update" and unlocked:
            new_pin = request.form.get("new_pin", "").strip()
            if new_pin and len(new_pin) < 4:
                error = "New PIN must be at least 4 digits."
            else:
                pin_hash = generate_password_hash(new_pin) if new_pin else tag["pin_hash"]
                hide_phone = 1 if request.form.get("hide_phone") == "1" else 0
                conn.execute(
                    """
                    UPDATE tags
                    SET parent_name=?, phone=?, whatsapp=?, school_office=?,
                        child_nickname=?, custom_message=?, status=?, hide_phone=?, pin_hash=?
                    WHERE tag_code=?
                    """,
                    (
                        request.form.get("parent_name", "").strip(),
                        request.form.get("phone", "").strip(),
                        request.form.get("whatsapp", "").strip(),
                        request.form.get("school_office", "").strip(),
                        request.form.get("child_nickname", "").strip(),
                        request.form.get("custom_message", "").strip(),
                        request.form.get("status", "active"),
                        hide_phone,
                        pin_hash,
                        tag_code,
                    ),
                )
                conn.commit()
                tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
                success = "Tag details updated successfully!" + (" PIN changed!" if new_pin else "")

    logs = []
    finder_notes = []
    ref_code = ""
    if unlocked:
        ref_code = ensure_parent_referral_code(conn, tag_code, tag["child_nickname"] or tag["parent_name"])
        finder_notes = conn.execute(
            "SELECT * FROM finder_messages WHERE tag_code = ? ORDER BY id DESC LIMIT 15", (tag_code,)
        ).fetchall()
        logs = conn.execute(
            "SELECT * FROM scan_logs WHERE tag_code = ? ORDER BY id DESC LIMIT 10", (tag_code,)
        ).fetchall()
    conn.close()

    if not unlocked:
        return render_template_string(
            """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
            <title>Parent Login - Back2Me</title>{{ base_css|safe }}</head><body>
            <div class="wrap"><div class="card">
              <div class="brand"><h1>Back<span>2</span>Me</h1><div class="tagline">Manage Pack {{ tag_code }}</div></div>
              {% if error %}<div class="alert">{{ error }}</div>{% endif %}
              <form method="POST">
                <input type="hidden" name="action" value="unlock">
                <label>Enter Your 4-Digit PIN</label>
                <input type="password" name="pin" required autofocus>
                <button class="btn btn-call" type="submit">Unlock Tag Settings</button>
              </form>
              <p class="muted"><a href="/t/{{ tag_code }}">&larr; Back to Public Scan Page</a></p>
            </div></div></body></html>
            """,
            base_css=BASE_CSS,
            tag_code=tag_code,
            error=error,
        )

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Edit Pack {{ tag_code }} - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wrap"><div class="card">
          <div class="brand"><h1>Back<span>2</span>Me</h1><div class="tagline">Edit Pack ({{ tag_code }})</div></div>
          {% if error %}<div class="alert">{{ error }}</div>{% endif %}
          {% if success %}<div class="ok">{{ success }}</div>{% endif %}

          <div style="background:#fff8e1;border:1px solid #ffd54f;border-radius:10px;padding:10px 12px;margin-bottom:12px;font-size:13px;">
            Your Referral Code: <b style="color:#1565c0;">{{ ref_code }}</b> (Share for Rs. 50 OFF &amp; Rs. 50 Reward Credit!)
          </div>

          {% if finder_notes %}
            <h3 style="margin:6px 0 8px;color:#ec407a;">Finder Spot Alerts &amp; Notes</h3>
            {% for m in finder_notes %}
              <div class="msg-box" style="margin:8px 0;border-left-color:#ec407a;background:#fff5f8;">
                <b>{{ m['spot_label'] }}</b> <span style="font-size:12px;color:#666;">({{ m['created_at'] }})</span><br>
                <span style="font-size:13.5px;">From <b>{{ m['finder_name'] }}</b>: {{ m['message_text'] }}</span>
              </div>
            {% endfor %}
          {% endif %}

          <form method="POST">
            <input type="hidden" name="action" value="update">
            <label>Tag Visibility Status</label>
            <select name="status">
              <option value="active" {% if tag['status']=='active' %}selected{% endif %}>Active (Show Contact Info on Scan)</option>
              <option value="disabled" {% if tag['status']=='disabled' %}selected{% endif %}>Paused (Hide Contact Info Temporarily)</option>
            </select>

            <div class="check-row">
              <input type="checkbox" id="hidePhoneEdit" name="hide_phone" value="1" {% if tag['hide_phone'] %}checked{% endif %}>
              <label for="hidePhoneEdit"><b>Privacy Mode:</b> Hide my phone number on public scan page</label>
            </div>

            <label>Parent Name</label>
            <input name="parent_name" value="{{ tag['parent_name'] or '' }}" required>
            <label>Call Number</label>
            <input name="phone" value="{{ tag['phone'] or '' }}" required>
            <label>WhatsApp Number</label>
            <input name="whatsapp" value="{{ tag['whatsapp'] or '' }}">
            <label>School Office Number</label>
            <input name="school_office" value="{{ tag['school_office'] or '' }}">
            <label>Child's First Name / Class</label>
            <input name="child_nickname" value="{{ tag['child_nickname'] or '' }}">
            <label>Message Shown to Finder</label>
            <textarea name="custom_message" rows="2">{{ tag['custom_message'] or '' }}</textarea>
            <label>Change 4-Digit PIN (Optional — leave blank to keep current PIN)</label>
            <input type="password" name="new_pin" minlength="4" maxlength="10" placeholder="Enter new PIN only if changing">
            <button class="btn btn-call" type="submit">Save Changes</button>
          </form>

          <h3 style="margin-top:22px;color:#1565c0;">Recent Scan History</h3>
          {% if logs %}
            <table><tr><th>Date &amp; Time</th><th>IP</th></tr>
            {% for l in logs %}<tr><td>{{ l['scanned_at'] }}</td><td>{{ l['ip_address'] }}</td></tr>{% endfor %}
            </table>
          {% else %}<p style="font-size:13px;color:#666;">No scans recorded yet.</p>{% endif %}
          <p class="muted">
            <a href="/t/{{ tag_code }}">View Public Scan Page</a> &bull;
            <a href="/parent">All My Packs</a>
          </p>
        </div></div></body></html>
        """,
        base_css=BASE_CSS,
        tag=tag,
        tag_code=tag_code,
        ref_code=ref_code,
        error=error,
        success=success,
        logs=logs,
        finder_notes=finder_notes,
    )


# ==========================================
# 11. HIGH-TOLERANCE QR PNG ENDPOINT
# ==========================================
@app.route("/qr/<tag_code>.png")
def qr_image(tag_code):
    img = make_high_res_qr_pil(tag_code)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")


# ==========================================
# 12. ADMIN DASHBOARD (ALL FEATURES + BRAND MEDIA)
# ==========================================
@app.route("/admin", methods=["GET", "POST"])
def admin_panel():
    if not session.get("is_admin"):
        error = None
        if request.method == "POST":
            rate_key = f"admin_login:{request.remote_addr}"
            limited, retry_after = login_limiter.is_limited(rate_key)
            if limited:
                error = f"Too many login attempts. Wait {retry_after}s."
            elif hmac.compare_digest(request.form.get("passcode", ""), ADMIN_PASSCODE):
                login_limiter.reset(rate_key)
                session["is_admin"] = True
                return redirect(url_for("admin_panel"))
            else:
                login_limiter.record_failure(rate_key)
                error = "Invalid Admin Passcode."
        return render_template_string(
            """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
            <title>Admin Login - Back2Me</title>{{ base_css|safe }}</head><body>
            <div class="wrap"><div class="card">
              <div class="brand"><h1>Back<span>2</span>Me</h1><div class="tagline">Admin Panel</div></div>
              {% if error %}<div class="alert">{{ error }}</div>{% endif %}
              <form method="POST">
                <label>Admin Passcode</label>
                <input type="password" name="passcode" required autofocus placeholder="Default: admin123">
                <button class="btn btn-dark" type="submit">Login</button>
              </form>
            </div></div></body></html>
            """,
            base_css=BASE_CSS,
            error=error,
        )

    conn = get_db()
    message = None
    if request.args.get("saved") == "1":
        message = "Payment & Notification Settings updated!"
    elif request.args.get("media_saved") == "1":
        message = "Brand Logo & Product Photos updated on Storefront!"
    elif request.args.get("fulfilled") == "1":
        message = "Website order updated & packs assigned!"
    elif request.args.get("promo_added") == "1":
        message = "New Promo Code created!"
    elif request.args.get("school_added") == "1":
        message = "Partner School B2B account saved!"

    if request.method == "POST":
        count = max(1, min(200, int(request.form.get("count", 10))))
        prefix = (request.form.get("prefix", "B2M").strip().upper() or "B2M")[:6]
        product_key = request.form.get("product_key", "stickers").strip()
        product_obj = PRODUCT_CATALOG.get(product_key, PRODUCT_CATALOG["stickers"])
        school_name = request.form.get("school_name", "").strip()
        school_office = request.form.get("school_office", "").strip()

        if school_name and not school_office:
            sc_row = conn.execute("SELECT office_phone FROM schools WHERE school_name = ?", (school_name,)).fetchone()
            if sc_row:
                school_office = sc_row["office_phone"]

        created = 0
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        while created < count:
            code = generate_unique_code(prefix)
            try:
                conn.execute(
                    """
                    INSERT INTO tags
                    (tag_code, status, product_type, school_name, school_office, payment_method, payment_status, price_pkr, created_at)
                    VALUES (?, 'unclaimed', ?, ?, ?, 'COD', 'Unpaid', ?, ?)
                    """,
                    (code, product_obj["name"], school_name, school_office, product_obj["unit_price"], now),
                )
                created += 1
            except sqlite3.IntegrityError:
                continue
        conn.commit()
        batch_note = f" for {school_name}" if school_name else ""
        message = f"Generated {created} new packs ({product_obj['name']}){batch_note}!"

    settings = get_store_settings(conn)
    schools = conn.execute("SELECT * FROM schools ORDER BY id DESC").fetchall()
    promos = conn.execute("SELECT * FROM promo_codes ORDER BY id DESC LIMIT 20").fetchall()

    total_packs = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
    paid_packs = conn.execute("SELECT COUNT(*) FROM tags WHERE payment_status = 'Paid'").fetchone()[0]
    activated_packs = conn.execute("SELECT COUNT(*) FROM tags WHERE status = 'active'").fetchone()[0]
    total_scans = conn.execute("SELECT COUNT(*) FROM scan_logs").fetchone()[0]
    total_revenue = conn.execute(
        "SELECT COALESCE(SUM(price_pkr), 0) FROM tags WHERE payment_status = 'Paid'"
    ).fetchone()[0]

    raw_orders = conn.execute("SELECT * FROM website_orders ORDER BY id DESC LIMIT 30").fetchall()
    website_orders = []
    for o in raw_orders:
        od = dict(o)
        wa_cust = format_wa_number(od["customer_phone"])
        track_url = f"{get_base_url()}/track?q={od['order_no']}"
        msg_lines = [
            f"Assalam-o-Alaikum {od['customer_name']}!",
            f"Your Back2Me Order *{od['order_no']}* ({od['product_type']} x{od['quantity']}) status is: *{od['order_status']}*.",
        ]
        if od["assigned_tag_code"]:
            msg_lines.append(f"Pack Code(s): *{od['assigned_tag_code']}*")
        if od["courier_tracking"]:
            msg_lines.append(f"Courier Tracking: *{od['courier_tracking']}*")
        msg_lines.append(f"Track live: {track_url}")
        od["wa_update_url"] = f"https://wa.me/{wa_cust}?text=" + quote("\n".join(msg_lines))
        website_orders.append(od)

    pending_orders_count = conn.execute(
        "SELECT COUNT(*) FROM website_orders WHERE order_status IN ('Pending', 'Packed')"
    ).fetchone()[0]

    all_pack_codes = conn.execute("SELECT tag_code, school_name FROM tags ORDER BY id DESC LIMIT 100").fetchall()

    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "all").strip()
    pay_filter = request.args.get("pay", "all").strip()

    sql = """
        SELECT t.*, (SELECT COUNT(*) FROM scan_logs s WHERE s.tag_code = t.tag_code) AS scans
        FROM tags t WHERE 1=1
    """
    params = []
    if q:
        like_q = f"%{q}%"
        sql += """ AND (
            t.tag_code LIKE ? OR
            COALESCE(t.school_name,'') LIKE ? OR
            COALESCE(t.buyer_name,'') LIKE ? OR
            COALESCE(t.buyer_phone,'') LIKE ? OR
            COALESCE(t.parent_name,'') LIKE ? OR
            COALESCE(t.phone,'') LIKE ? OR
            COALESCE(t.courier_tracking,'') LIKE ?
        )"""
        params.extend([like_q] * 7)
    if status_filter in ("unclaimed", "active", "disabled"):
        sql += " AND t.status = ?"
        params.append(status_filter)
    if pay_filter in ("Paid", "Unpaid"):
        sql += " AND COALESCE(t.payment_status, 'Unpaid') = ?"
        params.append(pay_filter)

    sql += " ORDER BY t.id DESC"
    tags = conn.execute(sql, params).fetchall()
    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Back2Me Admin Dashboard</title>{{ base_css|safe }}</head><body>
        <div class="wide-wrap"><div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
            <div>
              <h1 style="margin:0;color:#1565c0;">Back<span style="color:#f9a825;">2</span>Me Admin</h1>
              <span style="font-size:13px;color:#666;">Storefront Orders, School B2B, Brand Media &amp; 4&times;4 cm PDF Studio</span>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <a class="btn btn-call btn-sm" href="/ops/orders">Order Manager (OMS)</a>
              <a class="btn btn-green btn-sm" href="/ops/staff">Staff RBAC</a>
              <a class="btn btn-call btn-sm" href="/admin/backup-db">Backup DB</a>
              <a class="btn btn-green btn-sm" href="/admin/export-csv">Export CSV</a>
              <a class="btn btn-school btn-sm" href="/school" target="_blank">School Portal</a>
              <a class="btn btn-loc btn-sm" href="/" target="_blank">Storefront</a>
              <a class="btn btn-dark btn-sm" href="/admin/logout">Logout</a>
            </div>
          </div>

          <div class="stats-grid">
            <div class="stat-card">
              <div class="num">{{ total_packs }}</div>
              <div class="lbl">Total Packs Printed</div>
            </div>
            <div class="stat-card">
              <div class="num">{{ paid_packs }}</div>
              <div class="lbl">Sold / Paid Packs</div>
            </div>
            <div class="stat-card">
              <div class="num">{{ activated_packs }}</div>
              <div class="lbl">Activated by Parents</div>
            </div>
            <div class="stat-card">
              <div class="num">{{ total_scans }}</div>
              <div class="lbl">Total QR Scans</div>
            </div>
            <div class="stat-card" style="border-color:#c8e6c9;background:#f2fbf4;">
              <div class="num" style="color:#2e7d32;">Rs. {{ "{:,}".format(total_revenue) }}</div>
              <div class="lbl">Total Revenue (PKR)</div>
            </div>
          </div>

          {% if message %}<div class="ok">{{ message }}</div>{% endif %}

          <!-- 0. BRAND LOGO & PRODUCT PHOTOS UPLOADER -->
          <details style="margin:12px 0;background:#e3f2fd;border:1.5px solid #90caf9;border-radius:14px;padding:12px 16px;">
            <summary style="font-weight:800;color:#0d47a1;cursor:pointer;font-size:14.5px;">
              Brand Logo &amp; Storefront Product Photos Uploader &mdash; Click to Upload Images
            </summary>
            <p style="font-size:12.5px;color:#334;margin:8px 0 10px;">
              Upload cropped images from your Back2Me Journal PDF (PNG/JPG/WEBP) to display them live on the Storefront:
            </p>
            <form method="POST" action="/admin/brand-media" enctype="multipart/form-data">
              <div class="grid-2">
                <div style="background:#fff;padding:10px 12px;border-radius:10px;">
                  <label style="margin-top:0;">1. Business Logo (Backpack Mascot + Back2Me)</label>
                  <input type="file" name="logo_file" accept="image/*">
                  {% if settings['logo_file'] %}<span style="font-size:11px;color:#2e7d32;">Uploaded: {{ settings['logo_file'] }}</span>{% endif %}
                </div>
                <div style="background:#fff;padding:10px 12px;border-radius:10px;">
                  <label style="margin-top:0;">2. Hero Product Pack Photo (Box + Bottle + Lunchbox)</label>
                  <input type="file" name="hero_product_file" accept="image/*">
                  {% if settings['hero_product_file'] %}<span style="font-size:11px;color:#2e7d32;">Uploaded: {{ settings['hero_product_file'] }}</span>{% endif %}
                </div>
                <div style="background:#fff;padding:10px 12px;border-radius:10px;">
                  <label style="margin-top:0;">3. Listing Angle 1 (Retail Box + 10-Sticker Sheet)</label>
                  <input type="file" name="angle1_file" accept="image/*">
                  {% if settings['angle1_file'] %}<span style="font-size:11px;color:#2e7d32;">Uploaded: {{ settings['angle1_file'] }}</span>{% endif %}
                </div>
                <div style="background:#fff;padding:10px 12px;border-radius:10px;">
                  <label style="margin-top:0;">4. Listing Angle 2 (Pink Bottle &amp; Purple Lunchbox)</label>
                  <input type="file" name="angle2_file" accept="image/*">
                  {% if settings['angle2_file'] %}<span style="font-size:11px;color:#2e7d32;">Uploaded: {{ settings['angle2_file'] }}</span>{% endif %}
                </div>
                <div style="background:#fff;padding:10px 12px;border-radius:10px;">
                  <label style="margin-top:0;">5. Listing Angle 3 (Scanning Blue Backpack QR)</label>
                  <input type="file" name="angle3_file" accept="image/*">
                  {% if settings['angle3_file'] %}<span style="font-size:11px;color:#2e7d32;">Uploaded: {{ settings['angle3_file'] }}</span>{% endif %}
                </div>
                <div style="background:#fff;padding:10px 12px;border-radius:10px;">
                  <label style="margin-top:0;">6. Promo Poster ("Lost Your Bottle Again? Rs. 600")</label>
                  <input type="file" name="promo_poster_file" accept="image/*">
                  {% if settings['promo_poster_file'] %}<span style="font-size:11px;color:#2e7d32;">Uploaded: {{ settings['promo_poster_file'] }}</span>{% endif %}
                </div>
              </div>
              <button class="btn btn-call btn-sm" type="submit" style="margin-top:10px;padding:10px 18px;">Save Storefront Images</button>
            </form>
          </details>

          <!-- 1. SCHOOL B2B PARTNER ACCOUNTS -->
          <details style="margin:12px 0;background:#f3e5f5;border:1.5px solid #ce93d8;border-radius:14px;padding:12px 16px;">
            <summary style="font-weight:800;color:#6a1b9a;cursor:pointer;font-size:14.5px;">
              School Lost &amp; Found B2B Partners ({{ schools|length }} Schools) &mdash; Click to Manage
            </summary>
            <form method="POST" action="/admin/add-school" style="margin-top:10px;display:flex;gap:8px;align-items:flex-end;flex-wrap:wrap;">
              <div style="flex:1.5;min-width:160px;">
                <label style="margin-top:0;">School Name *</label>
                <input name="school_name" required placeholder="e.g. SKANS School System">
              </div>
              <div style="flex:1;min-width:120px;">
                <label style="margin-top:0;">School Login Code *</label>
                <input name="school_code" required placeholder="e.g. SKANS-LHR" style="text-transform:uppercase;">
              </div>
              <div style="flex:1;min-width:130px;">
                <label style="margin-top:0;">Office Phone</label>
                <input name="office_phone" placeholder="e.g. 04235712345">
              </div>
              <div style="flex:1;min-width:120px;">
                <label style="margin-top:0;">School Passcode *</label>
                <input name="passcode" required placeholder="e.g. skans123">
              </div>
              <button class="btn btn-school btn-sm" type="submit" style="padding:10px 16px;">+ Add School</button>
            </form>
            {% if schools %}
              <table style="background:#fff;border-radius:10px;">
                <tr><th>School Code</th><th>School Name</th><th>Office Phone</th><th>Passcode</th><th>Portal</th></tr>
                {% for s in schools %}
                  <tr>
                    <td><b>{{ s['school_code'] }}</b></td>
                    <td>{{ s['school_name'] }}</td>
                    <td>{{ s['office_phone'] or '-' }}</td>
                    <td><code>{{ s['passcode'] }}</code></td>
                    <td><a href="/school" target="_blank">Open /school</a></td>
                  </tr>
                {% endfor %}
              </table>
            {% endif %}
          </details>

          <!-- 2. PROMO & REFERRAL CODES MANAGER -->
          <details style="margin:12px 0;background:#fff8e1;border:1.5px solid #ffe082;border-radius:14px;padding:12px 16px;">
            <summary style="font-weight:800;color:#e65100;cursor:pointer;font-size:14.5px;">
              Promo Codes &amp; Parent Referrals ({{ promos|length }} Active) &mdash; Click to Create
            </summary>
            <form method="POST" action="/admin/add-promo" style="margin-top:10px;display:flex;gap:8px;align-items:flex-end;flex-wrap:wrap;">
              <div style="flex:1.2;min-width:140px;">
                <label style="margin-top:0;">Promo Code *</label>
                <input name="code" required placeholder="e.g. WELCOME100" style="text-transform:uppercase;">
              </div>
              <div style="flex:1;min-width:120px;">
                <label style="margin-top:0;">Discount (PKR) *</label>
                <input type="number" name="discount_pkr" value="100" min="10" max="1000" required>
              </div>
              <div style="flex:1;min-width:120px;">
                <label style="margin-top:0;">Max Uses</label>
                <input type="number" name="max_uses" value="50" min="1" max="5000">
              </div>
              <button class="btn btn-loc btn-sm" type="submit" style="padding:10px 16px;">+ Create Promo</button>
            </form>
            {% if promos %}
              <table style="background:#fff;border-radius:10px;">
                <tr><th>Code</th><th>Discount</th><th>Type / Referrer Pack</th><th>Used</th></tr>
                {% for pr in promos %}
                  <tr>
                    <td><b>{{ pr['code'] }}</b></td>
                    <td>Rs. {{ pr['discount_pkr'] }}</td>
                    <td>{{ 'Parent Referral (' + pr['referrer_tag_code'] + ')' if pr['referrer_tag_code'] else 'Store Promo' }}</td>
                    <td>{{ pr['times_used'] }} / {{ pr['max_uses'] }}</td>
                  </tr>
                {% endfor %}
              </table>
            {% endif %}
          </details>

          <!-- 3. PAYMENT ACCOUNTS & TELEGRAM PHONE ALERTS SETUP -->
          <details style="margin:12px 0;background:#f4f8ff;border:1.5px solid #cfe0fc;border-radius:14px;padding:12px 16px;" {% if not settings['easypaisa_number'] and not settings['jazzcash_number'] and not settings['bank_account'] %}open{% endif %}>
            <summary style="font-weight:800;color:#1565c0;cursor:pointer;font-size:14.5px;">
              Payment Accounts &amp; Phone Order Alerts Setup &mdash; Click to Edit
            </summary>
            <form method="POST" action="/admin/payment-settings" style="margin-top:12px;">
              <div class="grid-2">
                <div style="background:#fff;padding:12px;border-radius:10px;border:1px solid #dce6f5;">
                  <div style="font-weight:700;color:#2e7d32;margin-bottom:4px;">EasyPaisa Account</div>
                  <label style="margin-top:4px;">Account Title</label>
                  <input name="easypaisa_title" value="{{ settings['easypaisa_title'] or '' }}" placeholder="e.g. Ammara Saqib">
                  <label>EasyPaisa Number</label>
                  <input name="easypaisa_number" value="{{ settings['easypaisa_number'] or '' }}" placeholder="e.g. 03001234567">
                </div>

                <div style="background:#fff;padding:12px;border-radius:10px;border:1px solid #dce6f5;">
                  <div style="font-weight:700;color:#c62828;margin-bottom:4px;">JazzCash Account</div>
                  <label style="margin-top:4px;">Account Title</label>
                  <input name="jazzcash_title" value="{{ settings['jazzcash_title'] or '' }}" placeholder="e.g. Ammara Saqib">
                  <label>JazzCash Number</label>
                  <input name="jazzcash_number" value="{{ settings['jazzcash_number'] or '' }}" placeholder="e.g. 03001234567">
                </div>
              </div>

              <div style="background:#fff;padding:12px;border-radius:10px;border:1px solid #dce6f5;margin-top:10px;">
                <div style="font-weight:700;color:#1565c0;margin-bottom:4px;">Bank Account Details</div>
                <div class="grid-2">
                  <div>
                    <label style="margin-top:4px;">Bank Name</label>
                    <input name="bank_name" value="{{ settings['bank_name'] or '' }}" placeholder="e.g. Meezan Bank / HBL">
                  </div>
                  <div>
                    <label style="margin-top:4px;">Account Title</label>
                    <input name="bank_title" value="{{ settings['bank_title'] or '' }}" placeholder="e.g. Ammara Saqib">
                  </div>
                  <div>
                    <label style="margin-top:4px;">Account Number</label>
                    <input name="bank_account" value="{{ settings['bank_account'] or '' }}" placeholder="e.g. 01234567890123">
                  </div>
                  <div>
                    <label style="margin-top:4px;">IBAN (Optional)</label>
                    <input name="bank_iban" value="{{ settings['bank_iban'] or '' }}" placeholder="e.g. PK36MEZN0001234567890123">
                  </div>
                </div>
              </div>

              <div style="background:#fff;padding:12px;border-radius:10px;border:1px solid #dce6f5;margin-top:10px;">
                <div style="font-weight:700;color:#e65100;margin-bottom:4px;">Support WhatsApp &amp; Instant Telegram Phone Alerts</div>
                <div class="grid-2">
                  <div>
                    <label style="margin-top:4px;">Support WhatsApp Number</label>
                    <input name="support_whatsapp" value="{{ settings['support_whatsapp'] or '' }}" placeholder="e.g. 03001234567">
                  </div>
                  <div>
                    <label style="margin-top:4px;">Telegram Chat ID</label>
                    <input name="telegram_chat_id" value="{{ settings['telegram_chat_id'] or '' }}" placeholder="e.g. 123456789">
                  </div>
                </div>
                <label>Telegram Bot Token</label>
                <input name="telegram_bot_token" value="{{ settings['telegram_bot_token'] or '' }}" placeholder="e.g. 7123456789:AAH...">
              </div>

              <button class="btn btn-call btn-sm" type="submit" style="margin-top:10px;padding:10px 18px;">Save All Settings</button>
            </form>
          </details>

          <!-- WEBSITE CUSTOMER ORDERS SECTION -->
          {% if website_orders %}
          <div style="margin:18px 0;padding:16px;background:#fffdf7;border:1.5px solid #ffe082;border-radius:14px;">
            <h3 style="margin:0;color:#e65100;">Website Customer Orders ({{ pending_orders_count }} Pending / Packed)</h3>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Order #</th>
                    <th>Customer &amp; Address</th>
                    <th>Product &amp; Total</th>
                    <th>Payment &amp; Receipt</th>
                    <th>Status &amp; Tracking</th>
                    <th>Assigned Packs</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {% for o in website_orders %}
                  <tr>
                    <td><b>{{ o['order_no'] }}</b><br><span style="font-size:11px;color:#666;">{{ o['created_at'] }}</span></td>
                    <td>
                      <b>{{ o['customer_name'] }}</b> ({{ o['customer_phone'] }})<br>
                      <span style="font-size:12px;color:#555;">{{ o['city'] }}: {{ o['delivery_address'] or 'Pickup' }}</span>
                    </td>
                    <td>
                      <b>{{ o['product_type'] }} &times; {{ o['quantity'] }}</b><br>
                      Rs. {{ "{:,}".format(o['total_pkr']) }}
                      {% if o['promo_code'] %}<span style="font-size:11px;color:#2e7d32;">(Code: {{ o['promo_code'] }})</span>{% endif %}
                    </td>
                    <td>
                      {{ o['payment_method'] }}
                      {% if o['screenshot_file'] %}
                        <br><a href="/admin/receipt/{{ o['screenshot_file'] }}" target="_blank" style="color:#1565c0;font-weight:700;font-size:12px;">View Receipt</a>
                      {% endif %}
                    </td>
                    <td>
                      <span class="badge b-{{ o['order_status'] }}">{{ o['order_status'] }}</span>
                      {% if o['courier_tracking'] %}<div style="font-size:11.5px;margin-top:3px;">Track: <b>{{ o['courier_tracking'] }}</b></div>{% endif %}
                    </td>
                    <td><b>{{ o['assigned_tag_code'] or '-' }}</b></td>
                    <td class="act-links" style="white-space:nowrap;">
                      <a href="/admin/fulfill-order/{{ o['id'] }}"><b>Assign Packs &amp; Dispatch</b></a><br>
                      <a href="{{ o['wa_update_url'] }}" target="_blank" style="color:#2e7d32;">WhatsApp Customer</a>
                    </td>
                  </tr>
                  {% endfor %}
                </tbody>
              </table>
            </div>
          </div>
          {% endif %}

          <!-- BULK QR GENERATOR -->
          <form method="POST" style="background:#f7faff;padding:14px;border-radius:12px;border:1px solid #dce6f5;">
            <div style="font-weight:700;color:#1565c0;font-size:14px;margin-bottom:8px;">+ Generate Bulk QR Packs (Stickers, Keychains, Uniform Labels or School Batch)</div>
            <div style="display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap;">
              <div style="flex:1.6;min-width:190px;">
                <label style="margin-top:0;">Product Line</label>
                <select name="product_key">
                  {% for key, item in catalog.items() %}
                    <option value="{{ key }}">{{ item['name'] }}</option>
                  {% endfor %}
                </select>
              </div>
              <div style="flex:0.8;min-width:95px;">
                <label style="margin-top:0;">Quantity</label>
                <input type="number" name="count" value="10" min="1" max="200">
              </div>
              <div style="flex:0.8;min-width:95px;">
                <label style="margin-top:0;">Prefix</label>
                <input type="text" name="prefix" value="B2M" maxlength="6">
              </div>
              <div style="flex:1.4;min-width:160px;">
                <label style="margin-top:0;">School Partner (Optional)</label>
                <input type="text" name="school_name" list="schoolList" placeholder="e.g. SKANS School System">
                <datalist id="schoolList">
                  {% for s in schools %}<option value="{{ s['school_name'] }}">{% endfor %}
                </datalist>
              </div>
              <button class="btn btn-call btn-sm" type="submit" style="padding:11px 18px;">Generate Packs</button>
            </div>
          </form>

          <!-- 20-STICKER ECONOMY A4 PDF GENERATOR -->
          <form method="GET" action="/admin/economy-pdf" style="margin-top:12px;background:#f2fbf4;padding:12px 14px;border-radius:12px;border:1px solid #c8e6c9;display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap;">
            <div style="flex:1.5;min-width:190px;">
              <div style="font-weight:700;color:#2e7d32;font-size:13.5px;">20-Sticker Economy A4 PDF (Save 50% Vinyl)</div>
              <div style="font-size:12px;color:#555;">Print 2 packs (20 &times; 4&times;4 cm stickers) on a single A4 sheet:</div>
            </div>
            <div style="flex:1;min-width:140px;">
              <label style="margin-top:0;">Left 10 Stickers (Pack 1)</label>
              <select name="p1" required>
                {% for pc in all_pack_codes %}
                  <option value="{{ pc['tag_code'] }}">{{ pc['tag_code'] }} {% if pc['school_name'] %}({{ pc['school_name'] }}){% endif %}</option>
                {% endfor %}
              </select>
            </div>
            <div style="flex:1;min-width:140px;">
              <label style="margin-top:0;">Right 10 Stickers (Pack 2)</label>
              <select name="p2" required>
                {% for pc in all_pack_codes %}
                  <option value="{{ pc['tag_code'] }}" {% if loop.index == 2 %}selected{% endif %}>{{ pc['tag_code'] }} {% if pc['school_name'] %}({{ pc['school_name'] }}){% endif %}</option>
                {% endfor %}
              </select>
            </div>
            <button class="btn btn-green btn-sm" type="submit" style="padding:11px 16px;">Download 20-Sticker PDF</button>
          </form>

          <!-- SEARCH & FILTER BAR -->
          <form method="GET" style="display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap;margin-top:14px;background:#f8f9fb;padding:12px;border-radius:12px;border:1px solid #e0e6ed;">
            <div style="flex:2;min-width:200px;">
              <label style="margin-top:0;">Search Code, School, Buyer, Parent, Phone, Tracking</label>
              <input type="text" name="q" value="{{ q }}" placeholder="e.g. B2M-, SKANS, or 0300...">
            </div>
            <div style="flex:1;min-width:130px;">
              <label style="margin-top:0;">Tag Status</label>
              <select name="status">
                <option value="all" {% if status_filter=='all' %}selected{% endif %}>All Statuses</option>
                <option value="unclaimed" {% if status_filter=='unclaimed' %}selected{% endif %}>Unclaimed</option>
                <option value="active" {% if status_filter=='active' %}selected{% endif %}>Active</option>
                <option value="disabled" {% if status_filter=='disabled' %}selected{% endif %}>Paused</option>
              </select>
            </div>
            <div style="flex:1;min-width:130px;">
              <label style="margin-top:0;">Payment</label>
              <select name="pay">
                <option value="all" {% if pay_filter=='all' %}selected{% endif %}>All Payments</option>
                <option value="Paid" {% if pay_filter=='Paid' %}selected{% endif %}>Paid</option>
                <option value="Unpaid" {% if pay_filter=='Unpaid' %}selected{% endif %}>Unpaid</option>
              </select>
            </div>
            <button class="btn btn-loc btn-sm" type="submit" style="padding:11px 16px;">Filter</button>
            {% if q or status_filter!='all' or pay_filter!='all' %}
              <a class="btn btn-dark btn-sm" href="/admin" style="padding:11px 14px;">Reset</a>
            {% endif %}
          </form>

          <!-- PACKS TABLE -->
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>QR</th>
                  <th>Pack Code &amp; Product</th>
                  <th>Tag Status</th>
                  <th>Buyer &amp; Order</th>
                  <th>Payment</th>
                  <th>Activated Parent</th>
                  <th>Scans</th>
                  <th>Print &amp; Manage</th>
                </tr>
              </thead>
              <tbody>
                {% for t in tags %}
                <tr>
                  <td><img src="/qr/{{ t['tag_code'] }}.png" width="44" height="44" style="border:1px solid #ddd;border-radius:6px;"></td>
                  <td>
                    <b>{{ t['tag_code'] }}</b>
                    <div style="font-size:11.5px;color:#444;">{{ t['product_type'] }}</div>
                    {% if t['school_name'] %}<span style="font-size:11px;color:#6a1b9a;font-weight:700;">{{ t['school_name'] }}</span>{% endif %}
                  </td>
                  <td><span class="badge b-{{ t['status'] }}">{{ t['status'] }}</span></td>
                  <td>
                    {% if t['buyer_name'] %}
                      <b>{{ t['buyer_name'] }}</b><br><span style="font-size:12px;color:#555;">{{ t['buyer_phone'] or '' }}</span>
                    {% else %}
                      <span style="color:#999;">Not sold yet</span>
                    {% endif %}
                  </td>
                  <td>
                    <span class="badge b-{{ t['payment_status'] or 'Unpaid' }}">{{ t['payment_status'] or 'Unpaid' }}</span>
                    <div style="font-size:12px;color:#444;margin-top:2px;">
                      {{ t['payment_method'] or 'COD' }} &bull; Rs. {{ t['price_pkr'] or 600 }}
                    </div>
                  </td>
                  <td>
                    {{ t['parent_name'] or '-' }}
                    {% if t['child_nickname'] %}<br><span style="font-size:12px;color:#555;">({{ t['child_nickname'] }})</span>{% endif %}
                  </td>
                  <td>{{ t['scans'] }}</td>
                  <td class="act-links" style="white-space:nowrap;">
                    <a href="/admin/pack-pdf/{{ t['tag_code'] }}"><b>Stickers PDF</b></a> |
                    <a href="/admin/keychain-pdf/{{ t['tag_code'] }}" style="color:#6a1b9a;"><b>Keychain/Tag PDF</b></a><br>
                    <a href="/admin/order/{{ t['tag_code'] }}">Edit / PIN</a> |
                    <a href="/t/{{ t['tag_code'] }}" target="_blank">Scan</a>
                  </td>
                </tr>
                {% else %}
                <tr><td colspan="8" style="text-align:center;color:#777;padding:20px;">No packs match your filter.</td></tr>
                {% endfor %}
              </tbody>
            </table>
          </div>
        </div></div></body></html>
        """,
        base_css=BASE_CSS,
        settings=settings,
        schools=schools,
        promos=promos,
        catalog=PRODUCT_CATALOG,
        tags=tags,
        message=message,
        total_packs=total_packs,
        paid_packs=paid_packs,
        activated_packs=activated_packs,
        total_scans=total_scans,
        total_revenue=total_revenue,
        website_orders=website_orders,
        pending_orders_count=pending_orders_count,
        all_pack_codes=all_pack_codes,
        q=q,
        status_filter=status_filter,
        pay_filter=pay_filter,
    )


# ==========================================
# 13. ADMIN ACTIONS (BRAND MEDIA, SCHOOLS, PROMOS, SETTINGS, FULFILLMENT)
# ==========================================
@app.route("/admin/brand-media", methods=["POST"])
def upload_brand_media():
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    fields = ["logo_file", "hero_product_file", "angle1_file", "angle2_file", "angle3_file", "promo_poster_file"]
    conn = get_db()
    for field in fields:
        f = request.files.get(field)
        if f and f.filename and allowed_file(f.filename):
            ext = f.filename.rsplit(".", 1)[1].lower()
            fname = secure_filename(f"{field}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{ext}")
            f.save(os.path.join(BRAND_DIR, fname))
            conn.execute(f"UPDATE store_settings SET {field} = ? WHERE id = 1", (fname,))
    conn.commit()
    conn.close()
    return redirect(url_for("admin_panel", media_saved="1"))


@app.route("/admin/add-school", methods=["POST"])
def add_school():
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    sname = request.form.get("school_name", "").strip()
    scode = request.form.get("school_code", "").strip().upper()
    ophone = request.form.get("office_phone", "").strip()
    passcode = request.form.get("passcode", "").strip()
    if sname and scode and passcode:
        conn = get_db()
        hashed_pw = generate_password_hash(passcode)
        conn.execute(
            """
            INSERT INTO schools (school_code, school_name, office_phone, passcode, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(school_code) DO UPDATE SET
              school_name=excluded.school_name,
              office_phone=excluded.office_phone,
              passcode=excluded.passcode
            """,
            (scode, sname, ophone, hashed_pw, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()
    return redirect(url_for("admin_panel", school_added="1"))


@app.route("/admin/add-promo", methods=["POST"])
def add_promo():
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    code = request.form.get("code", "").strip().upper()
    disc = int(request.form.get("discount_pkr", 100) or 100)
    max_uses = int(request.form.get("max_uses", 50) or 50)
    if code:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO promo_codes (code, discount_pkr, referrer_tag_code, max_uses, times_used, active, created_at)
            VALUES (?, ?, NULL, ?, 0, 1, ?)
            ON CONFLICT(code) DO UPDATE SET
              discount_pkr=excluded.discount_pkr,
              max_uses=excluded.max_uses,
              active=1
            """,
            (code, disc, max_uses, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()
    return redirect(url_for("admin_panel", promo_added="1"))


@app.route("/admin/payment-settings", methods=["POST"])
def save_payment_settings():
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    conn = get_db()
    conn.execute(
        """
        UPDATE store_settings
        SET easypaisa_title = ?,
            easypaisa_number = ?,
            jazzcash_title = ?,
            jazzcash_number = ?,
            bank_name = ?,
            bank_title = ?,
            bank_account = ?,
            bank_iban = ?,
            support_whatsapp = ?,
            telegram_chat_id = ?,
            telegram_bot_token = ?
        WHERE id = 1
        """,
        (
            request.form.get("easypaisa_title", "").strip(),
            request.form.get("easypaisa_number", "").strip(),
            request.form.get("jazzcash_title", "").strip(),
            request.form.get("jazzcash_number", "").strip(),
            request.form.get("bank_name", "").strip(),
            request.form.get("bank_title", "").strip(),
            request.form.get("bank_account", "").strip(),
            request.form.get("bank_iban", "").strip(),
            request.form.get("support_whatsapp", "").strip(),
            request.form.get("telegram_chat_id", "").strip(),
            request.form.get("telegram_bot_token", "").strip(),
        ),
    )
    conn.commit()
    conn.close()
    return redirect(url_for("admin_panel", saved="1"))


@app.route("/admin/fulfill-order/<int:order_id>", methods=["GET", "POST"])
def fulfill_website_order(order_id):
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    conn = get_db()
    order = conn.execute("SELECT * FROM website_orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        abort(404, description="Order not found.")

    if request.method == "POST":
        selected_codes = [c.strip() for c in request.form.getlist("tag_codes") if c.strip()]
        order_status = request.form.get("order_status", "Packed").strip()
        courier_tracking = request.form.get("courier_tracking", "").strip()
        payment_status = request.form.get("payment_status", "Unpaid").strip()

        assigned_str = ", ".join(selected_codes) if selected_codes else (order["assigned_tag_code"] or "")
        conn.execute(
            """
            UPDATE website_orders
            SET order_status = ?,
                assigned_tag_code = ?,
                courier_tracking = ?
            WHERE id = ?
            """,
            (order_status, assigned_str, courier_tracking, order_id),
        )

        if selected_codes:
            per_pack_price = round(order["total_pkr"] / len(selected_codes))
            for code in selected_codes:
                conn.execute(
                    """
                    UPDATE tags
                    SET buyer_name = ?,
                        buyer_phone = ?,
                        product_type = ?,
                        payment_method = ?,
                        payment_status = ?,
                        price_pkr = ?,
                        courier_tracking = ?
                    WHERE tag_code = ?
                    """,
                    (
                        order["customer_name"],
                        order["customer_phone"],
                        order["product_type"],
                        order["payment_method"],
                        payment_status,
                        per_pack_price,
                        courier_tracking,
                        code,
                    ),
                )

        conn.commit()
        conn.close()
        return redirect(url_for("admin_panel", fulfilled="1"))

    available_codes = conn.execute(
        "SELECT tag_code, product_type, school_name FROM tags WHERE status = 'unclaimed' AND COALESCE(buyer_name, '') = '' ORDER BY id ASC"
    ).fetchall()
    conn.close()

    default_pay_status = "Paid" if (order["screenshot_file"] or order["payment_method"] != "COD") else "Unpaid"

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Fulfill Order {{ order['order_no'] }} - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wrap"><div class="card">
          <div class="brand">
            <h1>Back<span>2</span>Me</h1>
            <div class="tagline">Fulfill Order {{ order['order_no'] }} ({{ order['quantity'] }} Pack Needed)</div>
          </div>

          <div class="msg-box" style="font-size:13.5px;">
            <b>Customer:</b> {{ order['customer_name'] }} ({{ order['customer_phone'] }})<br>
            <b>Address:</b> {{ order['city'] }} &mdash; {{ order['delivery_address'] or 'Pickup' }}<br>
            <b>Product:</b> {{ order['product_type'] }} &times; {{ order['quantity'] }}<br>
            <b>Total:</b> Rs. {{ "{:,}".format(order['total_pkr']) }} ({{ order['payment_method'] }})
          </div>

          <form method="POST">
            <label>Select {{ order['quantity'] }} Pack Code(s) to Assign:</label>
            <div style="max-height:190px;overflow-y:auto;border:1.5px solid #d5dce6;border-radius:10px;padding:8px 12px;background:#fafcff;">
              {% for ac in available_codes %}
                <div style="display:flex;align-items:center;gap:8px;padding:4px 0;border-bottom:1px solid #eef2f7;">
                  <input type="checkbox" id="c_{{ ac['tag_code'] }}" name="tag_codes" value="{{ ac['tag_code'] }}"
                         style="width:17px;height:17px;margin:0;"
                         {% if not order['assigned_tag_code'] and loop.index <= order['quantity'] %}checked{% endif %}>
                  <label for="c_{{ ac['tag_code'] }}" style="margin:0;cursor:pointer;">
                    <b>{{ ac['tag_code'] }}</b> &mdash; <span style="font-size:12px;color:#555;">{{ ac['product_type'] }}</span>
                  </label>
                </div>
              {% else %}
                <p style="font-size:13px;color:#b71c1c;margin:4px 0;">No unclaimed packs available. Generate new packs on Admin Dashboard first.</p>
              {% endfor %}
            </div>

            <div class="grid-2">
              <div>
                <label>Order Status</label>
                <select name="order_status">
                  {% for st in ['Pending', 'Packed', 'Dispatched', 'Delivered'] %}
                    <option value="{{ st }}" {% if order['order_status']==st %}selected{% endif %}>{{ st }}</option>
                  {% endfor %}
                </select>
              </div>
              <div>
                <label>Payment Status</label>
                <select name="payment_status">
                  <option value="Unpaid" {% if default_pay_status=='Unpaid' %}selected{% endif %}>Unpaid</option>
                  <option value="Paid" {% if default_pay_status=='Paid' %}selected{% endif %}>Paid</option>
                </select>
              </div>
            </div>

            <label>Courier &amp; Tracking ID</label>
            <input name="courier_tracking" value="{{ order['courier_tracking'] or '' }}" placeholder="e.g. TCS-78945612">

            <button class="btn btn-call" type="submit">Save &amp; Assign Packs</button>
          </form>
          <p class="muted"><a href="/admin">&larr; Back to Admin Dashboard</a></p>
        </div></div></body></html>
        """,
        base_css=BASE_CSS,
        order=order,
        available_codes=available_codes,
        default_pay_status=default_pay_status,
    )


@app.route("/admin/receipt/<filename>")
def view_receipt(filename):
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))
    safe_name = secure_filename(filename)
    return send_from_directory(UPLOAD_DIR, safe_name)


@app.route("/admin/backup-db")
def backup_db():
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    backup_name = f"back2me_backup_{datetime.now().strftime('%Y-%m-%d_%H%M')}.db"
    temp_path = os.path.join(DATA_DIR, f"_tmp_{backup_name}")

    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(temp_path)
    src.backup(dst)
    dst.close()
    src.close()

    with open(temp_path, "rb") as f:
        data = f.read()
    os.remove(temp_path)

    return Response(
        data,
        mimetype="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename={backup_name}"},
    )


@app.route("/admin/order/<tag_code>", methods=["GET", "POST"])
def admin_order_edit(tag_code):
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    conn = get_db()
    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
    if not tag:
        conn.close()
        abort(404, description="Tag code not found.")

    if request.method == "POST":
        price_val = request.form.get("price_pkr", "600").strip()
        price_int = int(price_val) if price_val.isdigit() else 600
        reset_pin = request.form.get("reset_pin", "").strip()
        pin_hash = generate_password_hash(reset_pin) if len(reset_pin) >= 4 else tag["pin_hash"]

        conn.execute(
            """
            UPDATE tags
            SET buyer_name = ?,
                buyer_phone = ?,
                product_type = ?,
                school_name = ?,
                school_office = ?,
                payment_method = ?,
                payment_status = ?,
                price_pkr = ?,
                courier_tracking = ?,
                pin_hash = ?
            WHERE tag_code = ?
            """,
            (
                request.form.get("buyer_name", "").strip(),
                request.form.get("buyer_phone", "").strip(),
                request.form.get("product_type", tag["product_type"]),
                request.form.get("school_name", "").strip(),
                request.form.get("school_office", "").strip(),
                request.form.get("payment_method", "COD"),
                request.form.get("payment_status", "Unpaid"),
                price_int,
                request.form.get("courier_tracking", "").strip(),
                pin_hash,
                tag_code,
            ),
        )
        conn.commit()
        conn.close()
        return redirect(url_for("admin_panel"))

    conn.close()
    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Edit Pack {{ tag_code }} - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wrap"><div class="card">
          <div class="brand">
            <h1>Back<span>2</span>Me</h1>
            <div class="tagline">Order, School &amp; PIN Settings ({{ tag_code }})</div>
          </div>
          <form method="POST">
            <label>Product Type</label>
            <select name="product_type">
              {% for k, item in catalog.items() %}
                <option value="{{ item['name'] }}" {% if tag['product_type']==item['name'] %}selected{% endif %}>{{ item['name'] }}</option>
              {% endfor %}
            </select>
            <label>Buyer Name</label>
            <input name="buyer_name" value="{{ tag['buyer_name'] or '' }}" placeholder="e.g. Ayesha Khan">
            <label>Buyer Phone / WhatsApp</label>
            <input name="buyer_phone" value="{{ tag['buyer_phone'] or '' }}" placeholder="e.g. 03001234567">
            <div class="grid-2">
              <div>
                <label>School Partner Name</label>
                <input name="school_name" value="{{ tag['school_name'] or '' }}" placeholder="e.g. SKANS School">
              </div>
              <div>
                <label>School Office Phone</label>
                <input name="school_office" value="{{ tag['school_office'] or '' }}" placeholder="e.g. 04235712345">
              </div>
            </div>
            <label>Payment Method</label>
            <select name="payment_method">
              {% for m in ['COD', 'EasyPaisa', 'JazzCash', 'Bank Transfer'] %}
                <option value="{{ m }}" {% if (tag['payment_method'] or 'COD')==m %}selected{% endif %}>{{ m }}</option>
              {% endfor %}
            </select>
            <label>Payment Status</label>
            <select name="payment_status">
              <option value="Unpaid" {% if (tag['payment_status'] or 'Unpaid')=='Unpaid' %}selected{% endif %}>Unpaid</option>
              <option value="Paid" {% if tag['payment_status']=='Paid' %}selected{% endif %}>Paid</option>
            </select>
            <label>Pack Price (PKR)</label>
            <input type="number" name="price_pkr" value="{{ tag['price_pkr'] or 600 }}" min="0">
            <label>Courier &amp; Tracking ID</label>
            <input name="courier_tracking" value="{{ tag['courier_tracking'] or '' }}" placeholder="e.g. TCS-78945612">
            <label style="color:#d81b60;">Reset Parent PIN (Optional — if parent forgot PIN)</label>
            <input name="reset_pin" minlength="4" maxlength="10" placeholder="Enter 4-digit PIN e.g. 1234 (leave blank to keep)">
            <button class="btn btn-call" type="submit">Save Settings</button>
          </form>
          <p class="muted"><a href="/admin">&larr; Back to Admin Dashboard</a></p>
        </div></div></body></html>
        """,
        base_css=BASE_CSS,
        tag=tag,
        tag_code=tag_code,
        catalog=PRODUCT_CATALOG,
    )


@app.route("/admin/export-csv")
def export_csv():
    if not session.get("is_admin"):
        return redirect(url_for("admin_panel"))

    conn = get_db()
    rows = conn.execute(
        """
        SELECT t.*, (SELECT COUNT(*) FROM scan_logs s WHERE s.tag_code = t.tag_code) AS scans
        FROM tags t ORDER BY t.id DESC
        """
    ).fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Pack Code",
            "Product Type",
            "School Partner",
            "Tag Status",
            "Buyer Name",
            "Buyer Phone",
            "Payment Method",
            "Payment Status",
            "Price (PKR)",
            "Courier Tracking",
            "Activated Parent",
            "Parent Phone",
            "Child Name",
            "Referral Code",
            "Referral Credits (PKR)",
            "Total Scans",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r["tag_code"],
                r["product_type"] or "",
                r["school_name"] or "",
                r["status"],
                r["buyer_name"] or "",
                r["buyer_phone"] or "",
                r["payment_method"] or "COD",
                r["payment_status"] or "Unpaid",
                r["price_pkr"] or 600,
                r["courier_tracking"] or "",
                r["parent_name"] or "",
                r["phone"] or "",
                r["child_nickname"] or "",
                r["referral_code"] or "",
                r["referral_credits"] or 0,
                r["scans"],
            ]
        )

    filename = f"back2me_orders_{datetime.now().strftime('%Y-%m-%d')}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ==========================================
# 14. PRINTABLE QR KEYCHAINS & BAG TAGS PDF
# ==========================================
@app.route("/admin/keychain-pdf/<tag_code>")
@require_permission("studio:download_pdf")
def download_keychain_pdf(tag_code):

    conn = get_db()
    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
    conn.close()
    if not tag:
        abort(404, description="Tag code not found.")

    qr_pil = make_high_res_qr_pil(tag_code)
    qr_buf = io.BytesIO()
    qr_pil.save(qr_buf, format="PNG")
    qr_buf.seek(0)
    qr_reader = ImageReader(qr_buf)

    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=A4)
    page_w, page_h = A4

    c.setFillColor(colors.HexColor("#1565c0"))
    c.setFont("Helvetica-Bold", 15)
    c.drawString(16 * mm, page_h - 15 * mm, f"Back2Me Keychains & Bag Tags Print Sheet  |  Code: {tag_code}")
    c.setFillColor(colors.HexColor("#555555"))
    c.setFont("Helvetica", 9)
    c.drawString(
        16 * mm,
        page_h - 20 * mm,
        "2 Backpack/Luggage Bag Tags (5.5 x 8.8 cm) + 4 Acrylic Keychain Inserts (4.2 x 4.2 cm) • Print at 100% Scale",
    )

    bag_w = 55 * mm
    bag_h = 88 * mm
    bag_y = page_h - 28 * mm - bag_h
    bag_configs = [
        {"x": 28 * mm, "bg": "#1565c0", "border": "#0d47a1", "icon": "backpack", "label": "BACKPACK TAG"},
        {"x": 115 * mm, "bg": "#ec407a", "border": "#ad1457", "icon": "unicorn", "label": "LUGGAGE / KIT TAG"},
    ]

    for cfg in bag_configs:
        bx = cfg["x"]
        c.saveState()
        c.setDash(3, 2)
        c.setStrokeColor(colors.HexColor("#888888"))
        c.setLineWidth(0.7)
        c.roundRect(bx - 1.5 * mm, bag_y - 1.5 * mm, bag_w + 3 * mm, bag_h + 3 * mm, 7 * mm, fill=0, stroke=1)
        c.restoreState()

        c.setFillColor(colors.HexColor(cfg["bg"]))
        c.setStrokeColor(colors.HexColor(cfg["border"]))
        c.setLineWidth(1.6)
        c.roundRect(bx, bag_y, bag_w, bag_h, 6 * mm, fill=1, stroke=1)

        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#222222"))
        c.setLineWidth(1.2)
        c.circle(bx + bag_w / 2, bag_y + bag_h - 7 * mm, 3.2 * mm, fill=1, stroke=1)

        c.setFont("Helvetica-Bold", 15)
        c.setFillColor(colors.white)
        c.drawString(bx + 12 * mm, bag_y + bag_h - 18 * mm, "Back")
        c.setFillColor(colors.HexColor("#ffeb3b"))
        c.drawString(bx + 25.5 * mm, bag_y + bag_h - 18 * mm, "2")
        c.setFillColor(colors.white)
        c.drawString(bx + 29 * mm, bag_y + bag_h - 18 * mm, "Me")

        c.setFillColor(colors.HexColor("#ffca28"))
        c.roundRect(bx + 5 * mm, bag_y + bag_h - 26 * mm, bag_w - 10 * mm, 5.5 * mm, 2 * mm, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#111111"))
        c.setFont("Helvetica-Bold", 7.2)
        c.drawCentredString(bx + bag_w / 2, bag_y + bag_h - 24.3 * mm, "Everything Finds Its Way Home!")

        qbox = 38 * mm
        qx = bx + (bag_w - qbox) / 2
        qy = bag_y + 21 * mm
        c.setFillColor(colors.white)
        c.roundRect(qx, qy, qbox, qbox, 3.5 * mm, fill=1, stroke=0)
        c.drawImage(qr_reader, qx + 2 * mm, qy + 2 * mm, width=34 * mm, height=34 * mm)

        draw_pdf_vector_icon(c, cfg["icon"], bx + 11 * mm, bag_y + 11 * mm, 12 * mm)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 9.5)
        c.drawString(bx + 19 * mm, bag_y + 12 * mm, tag_code)
        c.setFont("Helvetica", 7)
        c.drawString(bx + 19 * mm, bag_y + 7.5 * mm, cfg["label"])

    c.setFillColor(colors.HexColor("#0d47a1"))
    c.setFont("Helvetica-Bold", 11)
    c.drawString(16 * mm, bag_y - 12 * mm, "Acrylic Keychain Blank Inserts (4.2 cm x 4.2 cm — Front & Back)")

    kc_size = 42 * mm
    kc_y1 = bag_y - 18 * mm - kc_size
    kc_y2 = kc_y1 - 10 * mm - kc_size
    kc_items = [
        {"x": 28 * mm, "y": kc_y1, "bg": "#ffca28", "border": "#f57f17", "icon": "rocket", "mode": "qr"},
        {"x": 115 * mm, "y": kc_y1, "bg": "#1565c0", "border": "#0d47a1", "icon": "backpack", "mode": "front"},
        {"x": 28 * mm, "y": kc_y2, "bg": "#4fc3f7", "border": "#0288d1", "icon": "panda", "mode": "qr"},
        {"x": 115 * mm, "y": kc_y2, "bg": "#ab47bc", "border": "#6a1b9a", "icon": "unicorn", "mode": "front"},
    ]

    for kc in kc_items:
        kx, ky = kc["x"], kc["y"]
        c.saveState()
        c.setDash(2, 2)
        c.setStrokeColor(colors.HexColor("#888888"))
        c.roundRect(kx - 1.2 * mm, ky - 1.2 * mm, kc_size + 2.4 * mm, kc_size + 2.4 * mm, 5 * mm, fill=0, stroke=1)
        c.restoreState()

        c.setFillColor(colors.HexColor(kc["bg"]))
        c.setStrokeColor(colors.HexColor(kc["border"]))
        c.setLineWidth(1.5)
        c.roundRect(kx, ky, kc_size, kc_size, 4.5 * mm, fill=1, stroke=1)

        if kc["mode"] == "qr":
            c.setFillColor(colors.white)
            c.roundRect(kx + 4 * mm, ky + 7 * mm, 34 * mm, 31 * mm, 3 * mm, fill=1, stroke=0)
            c.drawImage(qr_reader, kx + 7 * mm, ky + 8.5 * mm, width=28 * mm, height=28 * mm)
            c.setFillColor(colors.HexColor("#111111"))
            c.setFont("Helvetica-Bold", 7.5)
            c.drawCentredString(kx + kc_size / 2, ky + 2.5 * mm, f"Back2Me • {tag_code}")
        else:
            draw_pdf_vector_icon(c, kc["icon"], kx + kc_size / 2, ky + 25 * mm, 21 * mm)
            c.setFillColor(colors.white)
            c.setFont("Helvetica-Bold", 12)
            c.drawCentredString(kx + kc_size / 2, ky + 9 * mm, "Back2Me")
            c.setFillColor(colors.HexColor("#ffeb3b"))
            c.setFont("Helvetica-Bold", 7.5)
            c.drawCentredString(kx + kc_size / 2, ky + 4 * mm, "Scan QR to Return!")

    c.showPage()
    c.save()
    pdf_buf.seek(0)

    return send_file(
        pdf_buf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"Back2Me_Keychains_BagTags_{tag_code}.pdf",
    )


# ==========================================
# 15. 20-STICKER ECONOMY A4 PDF (2 PACKS ON 1 SHEET)
# ==========================================
@app.route("/admin/economy-pdf")
@require_permission("studio:download_pdf")
def download_economy_pdf():

    p1 = request.args.get("p1", "").strip()
    p2 = request.args.get("p2", "").strip()
    if not p1 or not p2:
        abort(400, description="Please select two pack codes.")

    conn = get_db()
    t1 = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (p1,)).fetchone()
    t2 = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (p2,)).fetchone()
    conn.close()
    if not t1 or not t2:
        abort(404, description="One or both pack codes were not found.")

    def build_reader(code):
        pil_img = make_high_res_qr_pil(code)
        b = io.BytesIO()
        pil_img.save(b, format="PNG")
        b.seek(0)
        return ImageReader(b)

    qr1 = build_reader(p1)
    qr2 = build_reader(p2)

    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=A4)
    page_w, page_h = A4

    c.setFillColor(colors.HexColor("#1565c0"))
    c.setFont("Helvetica-Bold", 14)
    c.drawString(14 * mm, page_h - 13 * mm, f"Back2Me 20-Sticker Economy Vinyl Sheet  |  Left: {p1}   Right: {p2}")
    c.setFillColor(colors.HexColor("#555555"))
    c.setFont("Helvetica", 8.5)
    c.drawString(
        14 * mm,
        page_h - 18 * mm,
        "20 Waterproof Vinyl Stickers (Exact 4.0 cm x 4.0 cm each) • Print at 100% Scale • Cut down center line to separate packs",
    )

    c.setFillColor(colors.HexColor("#0d47a1"))
    c.setFont("Helvetica-Bold", 9)
    c.drawCentredString(56 * mm, page_h - 23.5 * mm, f"PACK 1: {p1} (10 Stickers)")
    c.drawCentredString(154 * mm, page_h - 23.5 * mm, f"PACK 2: {p2} (10 Stickers)")

    c.saveState()
    c.setDash(4, 3)
    c.setStrokeColor(colors.HexColor("#1565c0"))
    c.setLineWidth(0.8)
    c.line(105 * mm, page_h - 25 * mm, 105 * mm, 38 * mm)
    c.restoreState()

    sticker_size = 40 * mm
    left_cols = [14 * mm, 58 * mm]
    right_cols = [112 * mm, 156 * mm]
    start_y_top = page_h - 27 * mm
    row_gap = 6.5 * mm

    for idx, theme in enumerate(STICKER_THEMES):
        col = idx % 2
        row = idx // 2
        y = start_y_top - (row + 1) * sticker_size - row * row_gap
        draw_single_sticker_on_canvas(c, left_cols[col], y, sticker_size, theme, qr1)
        draw_single_sticker_on_canvas(c, right_cols[col], y, sticker_size, theme, qr2)

    c.showPage()
    c.save()
    pdf_buf.seek(0)

    return send_file(
        pdf_buf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"Back2Me_Economy20_{p1}_{p2}_4x4cm.pdf",
    )


# ==========================================
# 16. SINGLE-PACK STICKERS A4 PDF (MATCHING YOUR RETAIL BOX DESIGN)
# ==========================================
@app.route("/admin/pack-pdf/<tag_code>")
@require_permission("studio:download_pdf")
def download_pack_pdf(tag_code):

    conn = get_db()
    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
    conn.close()
    if not tag:
        abort(404, description="Tag code not found.")

    qr_pil = make_high_res_qr_pil(tag_code)
    qr_buf = io.BytesIO()
    qr_pil.save(qr_buf, format="PNG")
    qr_buf.seek(0)
    qr_reader = ImageReader(qr_buf)

    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=A4)
    page_w, page_h = A4

    c.setFillColor(colors.HexColor("#1565c0"))
    c.setFont("Helvetica-Bold", 15)
    c.drawString(18 * mm, page_h - 15 * mm, f"Back2Me Print Sheet  |  Pack Code: {tag_code}")
    c.setFillColor(colors.HexColor("#555555"))
    c.setFont("Helvetica", 9)
    c.drawString(
        18 * mm,
        page_h - 20 * mm,
        "10 Waterproof Vinyl Stickers (Exact 4.0 cm x 4.0 cm) + Retail Box Front Label & Activation Card (Print at 100% Scale)",
    )

    sticker_size = 40 * mm
    col_x = [18 * mm, 66 * mm]
    start_y_top = page_h - 28 * mm
    row_gap = 6.5 * mm

    for idx, theme in enumerate(STICKER_THEMES):
        col = idx % 2
        row = idx // 2
        x = col_x[col]
        y = start_y_top - (row + 1) * sticker_size - row * row_gap
        draw_single_sticker_on_canvas(c, x, y, sticker_size, theme, qr_reader)

    rx = 118 * mm
    rw = 74 * mm

    # RETAIL BOX FRONT LABEL (Matching your uploaded PDF Box Design!)
    box1_h = 66 * mm
    box1_y = start_y_top - box1_h
    c.saveState()
    c.setDash(3, 2)
    c.setStrokeColor(colors.HexColor("#888888"))
    c.rect(rx - 1.5 * mm, box1_y - 1.5 * mm, rw + 3 * mm, box1_h + 3 * mm, fill=0, stroke=1)
    c.restoreState()

    c.setFillColor(colors.HexColor("#1565c0"))
    c.setStrokeColor(colors.HexColor("#0d47a1"))
    c.setLineWidth(1.5)
    c.roundRect(rx, box1_y, rw, box1_h, 4 * mm, fill=1, stroke=1)

    # White middle wave & Yellow bottom strip (from your product box mockup)
    c.setFillColor(colors.white)
    c.rect(rx + 0.8 * mm, box1_y + 10 * mm, rw - 1.6 * mm, 24 * mm, fill=1, stroke=0)
    c.setFillColor(colors.HexColor("#ffca28"))
    c.roundRect(rx + 0.8 * mm, box1_y + 0.8 * mm, rw - 1.6 * mm, 10 * mm, 2 * mm, fill=1, stroke=0)

    # Pink "10 Stickers" Circle Badge (top-right)
    c.setFillColor(colors.HexColor("#ec407a"))
    c.circle(rx + rw - 8 * mm, box1_y + box1_h - 8 * mm, 5.5 * mm, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 7.5)
    c.drawCentredString(rx + rw - 8 * mm, box1_y + box1_h - 7.5 * mm, "10")
    c.setFont("Helvetica", 5.5)
    c.drawCentredString(rx + rw - 8 * mm, box1_y + box1_h - 10.5 * mm, "Stickers")

    # Backpack Mascot + Back2Me Logo
    draw_pdf_vector_icon(c, "backpack", rx + 12 * mm, box1_y + box1_h - 13 * mm, 16 * mm)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(rx + 22 * mm, box1_y + box1_h - 13 * mm, "Back")
    c.setFillColor(colors.HexColor("#ffeb3b"))
    c.drawString(rx + 35.5 * mm, box1_y + box1_h - 13 * mm, "2")
    c.setFillColor(colors.white)
    c.drawString(rx + 39.5 * mm, box1_y + box1_h - 13 * mm, "Me")

    # Yellow curved ribbon "Everything Finds Its Way Home!"
    c.setFillColor(colors.HexColor("#ffca28"))
    c.roundRect(rx + 18 * mm, box1_y + box1_h - 21 * mm, 46 * mm, 5 * mm, 2 * mm, fill=1, stroke=0)
    c.setFillColor(colors.HexColor("#111111"))
    c.setFont("Helvetica-Bold", 6.5)
    c.drawCentredString(rx + 41 * mm, box1_y + box1_h - 19.5 * mm, "Everything Finds Its Way Home!")

    # 4 Circle Character Badges (Star, Rocket, Unicorn, Soccer) + Pack Code QR
    circle_icons = ["star", "rocket", "unicorn", "soccer"]
    for idx_c, ic_key in enumerate(circle_icons):
        cx_badge = rx + 9.5 * mm + idx_c * 13 * mm
        cy_badge = box1_y + 24 * mm
        c.setFillColor(colors.HexColor("#f4f8ff"))
        c.setStrokeColor(colors.HexColor("#1565c0"))
        c.setLineWidth(0.9)
        c.circle(cx_badge, cy_badge, 5.2 * mm, fill=1, stroke=1)
        draw_pdf_vector_icon(c, ic_key, cx_badge, cy_badge, 7.5 * mm)

    # Mini QR on right of white band
    c.drawImage(qr_reader, rx + rw - 14.5 * mm, box1_y + 17 * mm, width=12 * mm, height=12 * mm)
    c.setFillColor(colors.HexColor("#0d47a1"))
    c.setFont("Helvetica-Bold", 7.5)
    c.drawString(rx + 5 * mm, box1_y + 12.5 * mm, f"PACK CODE: {tag_code}")

    # Bottom yellow strip slogan
    c.setFillColor(colors.HexColor("#111111"))
    c.setFont("Helvetica-Bold", 8.5)
    c.drawCentredString(rx + rw / 2, box1_y + 4 * mm, "Tag it  •  Scan it  •  Get it Back!")

    # ACTIVATION & REFERRAL CARD
    box2_h = 68 * mm
    box2_y = box1_y - 9 * mm - box2_h
    c.saveState()
    c.setDash(3, 2)
    c.setStrokeColor(colors.HexColor("#888888"))
    c.rect(rx - 1.5 * mm, box2_y - 1.5 * mm, rw + 3 * mm, box2_h + 3 * mm, fill=0, stroke=1)
    c.restoreState()

    c.setFillColor(colors.HexColor("#fffdf5"))
    c.setStrokeColor(colors.HexColor("#ffca28"))
    c.setLineWidth(1.5)
    c.roundRect(rx, box2_y, rw, box2_h, 4 * mm, fill=1, stroke=1)

    c.setFillColor(colors.HexColor("#1565c0"))
    c.setFont("Helvetica-Bold", 11)
    c.drawCentredString(rx + rw / 2, box2_y + box2_h - 8.5 * mm, "How to Activate & Earn")

    steps = [
        ("1. Scan Any Sticker QR", "Scan with phone camera to activate once."),
        ("2. Set Contact & 4-Digit PIN", "Enter parent mobile/WhatsApp & choose a PIN."),
        ("3. Edit or Pause Anytime", "Login at /parent with mobile number & PIN."),
        ("Refer & Earn Rs. 50", "Get your referral code in Parent Portal!"),
    ]
    sy = box2_y + box2_h - 18 * mm
    for title, desc in steps:
        c.setFillColor(colors.HexColor("#ec407a"))
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(rx + 5 * mm, sy, title)
        c.setFillColor(colors.HexColor("#333333"))
        c.setFont("Helvetica", 7.5)
        c.drawString(rx + 5 * mm, sy - 4 * mm, desc)
        sy -= 12 * mm

    # PRODUCTION SPECS CARD
    box3_h = 34 * mm
    box3_y = box2_y - 9 * mm - box3_h
    c.setFillColor(colors.HexColor("#f4f7fb"))
    c.setStrokeColor(colors.HexColor("#cfd8dc"))
    c.setLineWidth(1)
    c.roundRect(rx, box3_y, rw, box3_h, 3 * mm, fill=1, stroke=1)
    c.setFillColor(colors.HexColor("#263238"))
    c.setFont("Helvetica-Bold", 8.5)
    c.drawString(rx + 4 * mm, box3_y + box3_h - 7.5 * mm, "Production Specs:")
    c.setFont("Helvetica", 7.5)
    c.drawString(rx + 4 * mm, box3_y + box3_h - 13 * mm, f"• Pack ID: {tag_code}")
    c.drawString(rx + 4 * mm, box3_y + box3_h - 18 * mm, "• Sticker Size: 4.0 cm x 4.0 cm (10 pcs)")
    c.drawString(rx + 4 * mm, box3_y + box3_h - 23 * mm, "• QR Error Correction: Level H (30%)")
    c.drawString(rx + 4 * mm, box3_y + box3_h - 28 * mm, "• Recommended: Glossy Waterproof Vinyl")

    c.showPage()
    c.save()
    pdf_buf.seek(0)

    return send_file(
        pdf_buf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"Back2Me_Pack_{tag_code}_4x4cm.pdf",
    )


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("admin_panel"))


init_db()
init_rbac(get_db, BASE_CSS)
init_oms(
    get_db_fn=get_db,
    base_css=BASE_CSS,
    upload_dir=UPLOAD_DIR,
    allowed_file_fn=allowed_file,
    format_wa_fn=format_wa_number,
    get_base_url_fn=get_base_url,
    send_telegram_fn=send_telegram_alert,
)
init_chat(
    get_db_fn=get_db,
    base_css=BASE_CSS,
    format_wa_fn=format_wa_number,
    send_telegram_fn=send_telegram_alert,
)
app.register_blueprint(rbac_bp)
app.register_blueprint(oms_bp)
app.register_blueprint(chat_bp)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    print(f"Back2Me Storefront:    http://127.0.0.1:{port}/")
    print(f"Live Order Tracking:   http://127.0.0.1:{port}/track")
    print(f"Order Ops / RBAC:      http://127.0.0.1:{port}/ops/login")
    print(f"Parent Portal:         http://127.0.0.1:{port}/parent")
    print(f"School B2B Portal:     http://127.0.0.1:{port}/school")
    print(f"Admin Dashboard:       http://127.0.0.1:{port}/admin")
    app.run(host="0.0.0.0", port=port, debug=debug)
