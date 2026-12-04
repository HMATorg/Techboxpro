"""
Complete Role-Based Access Control (RBAC), Staff Identity, Rate Limiting & Audit Logging
for Back2Me Portal.
"""

import hmac
import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from functools import wraps
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from flask import (
    Blueprint,
    abort,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------------
# Granular Permission & Role Definitions
# ---------------------------------------------------------------------------
PERMISSIONS_CATALOG: List[Tuple[str, str]] = [
    ("orders:read", "View orders, queues, and order timelines"),
    ("orders:update_status", "Transition order status and update courier tracking"),
    ("orders:assign_packs", "Reserve and assign QR pack codes to orders"),
    ("orders:cancel", "Cancel orders and release reserved QR packs"),
    ("orders:notes", "Add internal and customer-visible notes on orders"),
    ("orders:export", "Export orders and packs to CSV"),
    ("payments:verify", "Approve or reject customer payment screenshots"),
    ("payments:refund", "Mark returned/prepaid orders as refunded"),
    ("packs:generate", "Generate new batches of QR packs"),
    ("studio:download_pdf", "Download print-ready Sticker/Keychain/Economy PDFs"),
    ("promos:manage", "Create and manage promo codes"),
    ("schools:manage", "Create and manage B2B partner schools"),
    ("settings:manage", "Modify payment accounts, branding, and notifications"),
    ("rbac:manage_staff", "Create/edit staff accounts and assign RBAC roles"),
    ("audit:read", "Inspect immutable staff and order audit logs"),
]

ROLE_DEFINITIONS: Dict[str, Dict[str, Any]] = {
    "super_admin": {
        "display_name": "Super Admin",
        "description": "Full unrestricted access to all portals, settings, staff RBAC, and OMS.",
        "permissions": [p[0] for p in PERMISSIONS_CATALOG],
    },
    "order_manager": {
        "display_name": "Order Manager",
        "description": "Dedicated role for managing orders: verify payments, assign QR packs, dispatch couriers, update tracking, and manage customer communications.",
        "permissions": [
            "orders:read",
            "orders:update_status",
            "orders:assign_packs",
            "orders:cancel",
            "orders:notes",
            "orders:export",
            "payments:verify",
            "studio:download_pdf",
            "audit:read",
        ],
    },
    "production_operator": {
        "display_name": "Production / Packing Operator",
        "description": "Print 4x4cm QR PDFs, assign packs, and move confirmed orders through Packing to Ready to Ship.",
        "permissions": [
            "orders:read",
            "orders:update_status",
            "orders:assign_packs",
            "orders:notes",
            "packs:generate",
            "studio:download_pdf",
        ],
    },
    "finance_auditor": {
        "display_name": "Finance & Payment Auditor",
        "description": "Verify EasyPaisa/JazzCash/Bank receipts, process refunds, and audit revenue.",
        "permissions": [
            "orders:read",
            "orders:notes",
            "orders:export",
            "payments:verify",
            "payments:refund",
            "audit:read",
        ],
    },
}

# ---------------------------------------------------------------------------
# Sliding-Window Rate Limiter (Protects Staff/Admin/Parent Logins)
# ---------------------------------------------------------------------------
class LoginRateLimiter:
    def __init__(self, max_attempts: int = 8, window_seconds: int = 900) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: Dict[str, List[float]] = {}

    def is_limited(self, key: str) -> Tuple[bool, int]:
        now = time.time()
        cutoff = now - self.window_seconds
        with self._lock:
            entries = [t for t in self._hits.get(key, []) if t > cutoff]
            self._hits[key] = entries
            if len(entries) >= self.max_attempts:
                retry_after = int(entries[0] + self.window_seconds - now) + 1
                return True, max(1, retry_after)
            return False, 0

    def record_failure(self, key: str) -> None:
        now = time.time()
        with self._lock:
            self._hits.setdefault(key, []).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


login_limiter = LoginRateLimiter()

# ---------------------------------------------------------------------------
# DB Helper Hook (bound by app.py at startup)
# ---------------------------------------------------------------------------
_get_db_fn: Optional[Callable[[], sqlite3.Connection]] = None
_base_css: str = ""


def _db() -> sqlite3.Connection:
    assert _get_db_fn is not None, "rbac.init_rbac() must be called before use"
    return _get_db_fn()


def init_rbac(get_db_fn: Callable[[], sqlite3.Connection], base_css: str = "") -> None:
    """Create RBAC + Audit tables and seed default roles, permissions, and staff accounts."""
    global _get_db_fn, _base_css
    _get_db_fn = get_db_fn
    _base_css = base_css

    conn = _db()
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL,
            description TEXT DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS permissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE NOT NULL,
            description TEXT DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS role_permissions (
            role_id INTEGER NOT NULL,
            permission_id INTEGER NOT NULL,
            PRIMARY KEY (role_id, permission_id),
            FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE,
            FOREIGN KEY (permission_id) REFERENCES permissions(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            full_name TEXT NOT NULL,
            phone TEXT DEFAULT '',
            password_hash TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            last_login_at TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_user_roles (
            staff_user_id INTEGER NOT NULL,
            role_id INTEGER NOT NULL,
            PRIMARY KEY (staff_user_id, role_id),
            FOREIGN KEY (staff_user_id) REFERENCES staff_users(id) ON DELETE CASCADE,
            FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id INTEGER,
            actor_email TEXT DEFAULT '',
            actor_roles TEXT DEFAULT '',
            action TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id TEXT DEFAULT '',
            before_json TEXT DEFAULT '',
            after_json TEXT DEFAULT '',
            ip_address TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_resource ON audit_logs(resource_type, resource_id)")

    # Seed permissions
    for pkey, pdesc in PERMISSIONS_CATALOG:
        cur.execute(
            "INSERT OR IGNORE INTO permissions (key, description) VALUES (?, ?)",
            (pkey, pdesc),
        )

    # Seed roles & role_permissions
    for rkey, rdef in ROLE_DEFINITIONS.items():
        cur.execute(
            "INSERT OR IGNORE INTO roles (key, display_name, description) VALUES (?, ?, ?)",
            (rkey, rdef["display_name"], rdef["description"]),
        )
        role_row = cur.execute("SELECT id FROM roles WHERE key = ?", (rkey,)).fetchone()
        for pkey in rdef["permissions"]:
            perm_row = cur.execute("SELECT id FROM permissions WHERE key = ?", (pkey,)).fetchone()
            if role_row and perm_row:
                cur.execute(
                    "INSERT OR IGNORE INTO role_permissions (role_id, permission_id) VALUES (?, ?)",
                    (role_row["id"], perm_row["id"]),
                )

    # Seed default super_admin if none exists
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    admin_email = (os.environ.get("ADMIN_EMAIL") or "admin@back2me.pk").strip().lower()
    admin_pass = os.environ.get("ADMIN_PASSCODE", "admin123")
    existing_admin = cur.execute("SELECT id FROM staff_users WHERE email = ?", (admin_email,)).fetchone()
    if not existing_admin:
        cur.execute(
            """
            INSERT INTO staff_users (email, full_name, phone, password_hash, is_active, created_at)
            VALUES (?, ?, '', ?, 1, ?)
            """,
            (admin_email, "Super Admin", generate_password_hash(admin_pass), now),
        )
        admin_id = cur.lastrowid
        sa_role = cur.execute("SELECT id FROM roles WHERE key = 'super_admin'").fetchone()
        if sa_role:
            cur.execute(
                "INSERT OR IGNORE INTO staff_user_roles (staff_user_id, role_id) VALUES (?, ?)",
                (admin_id, sa_role["id"]),
            )

    # Seed default order_manager if ORDER_MANAGER_EMAIL is set or on fresh DB
    om_email = (os.environ.get("ORDER_MANAGER_EMAIL") or "orders@back2me.pk").strip().lower()
    om_pass = os.environ.get("ORDER_MANAGER_PASSWORD", "orders123")
    existing_om = cur.execute("SELECT id FROM staff_users WHERE email = ?", (om_email,)).fetchone()
    if not existing_om:
        cur.execute(
            """
            INSERT INTO staff_users (email, full_name, phone, password_hash, is_active, created_at)
            VALUES (?, ?, '', ?, 1, ?)
            """,
            (om_email, "Order Manager", generate_password_hash(om_pass), now),
        )
        om_id = cur.lastrowid
        om_role = cur.execute("SELECT id FROM roles WHERE key = 'order_manager'").fetchone()
        if om_role:
            cur.execute(
                "INSERT OR IGNORE INTO staff_user_roles (staff_user_id, role_id) VALUES (?, ?)",
                (om_id, om_role["id"]),
            )

    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Staff Context & Permission Resolution
# ---------------------------------------------------------------------------
def get_staff_by_id(conn: sqlite3.Connection, staff_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT id, email, full_name, phone, is_active, last_login_at, created_at FROM staff_users WHERE id = ?",
        (staff_id,),
    ).fetchone()
    if not row or not row["is_active"]:
        return None

    roles = [
        r["key"]
        for r in conn.execute(
            """
            SELECT r.key FROM roles r
            JOIN staff_user_roles sur ON sur.role_id = r.id
            WHERE sur.staff_user_id = ?
            """,
            (staff_id,),
        ).fetchall()
    ]
    perms = {
        p["key"]
        for p in conn.execute(
            """
            SELECT DISTINCT p.key FROM permissions p
            JOIN role_permissions rp ON rp.permission_id = p.id
            JOIN staff_user_roles sur ON sur.role_id = rp.role_id
            WHERE sur.staff_user_id = ?
            """,
            (staff_id,),
        ).fetchall()
    }
    staff = dict(row)
    staff["roles"] = roles
    staff["permissions"] = perms
    return staff


def get_current_staff() -> Optional[Dict[str, Any]]:
    staff_id = session.get("staff_user_id")
    if staff_id:
        conn = _db()
        try:
            return get_staff_by_id(conn, int(staff_id))
        finally:
            conn.close()

    # Backward compatibility: legacy /admin session acts as super_admin
    if session.get("is_admin"):
        return {
            "id": 0,
            "email": os.environ.get("ADMIN_EMAIL", "admin@back2me.pk"),
            "full_name": "Super Admin",
            "phone": "",
            "is_active": 1,
            "roles": ["super_admin"],
            "permissions": {p[0] for p in PERMISSIONS_CATALOG},
        }
    return None


def staff_has_permissions(staff: Optional[Dict[str, Any]], required: Iterable[str]) -> bool:
    if not staff:
        return False
    if "super_admin" in staff.get("roles", []):
        return True
    held: Set[str] = staff.get("permissions", set())
    return all(p in held for p in required)


def require_permission(*required_perms: str, json_response: bool = False):
    """Decorator enforcing RBAC permissions on web or API routes."""
    def decorator(fn: Callable):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            staff = get_current_staff()
            if not staff:
                if json_response or request.path.startswith("/api/") or request.path.startswith("/sse/"):
                    return jsonify({"error": "Authentication required", "code": "UNAUTHENTICATED"}), 401
                return redirect(url_for("rbac.ops_login", next=request.full_path))

            if not staff_has_permissions(staff, required_perms):
                if json_response or request.path.startswith("/api/") or request.path.startswith("/sse/"):
                    return (
                        jsonify(
                            {
                                "error": "Insufficient permissions",
                                "code": "FORBIDDEN",
                                "required": list(required_perms),
                                "roles": staff.get("roles", []),
                            }
                        ),
                        403,
                    )
                abort(403, description=f"Access denied. Missing permission(s): {', '.join(required_perms)}")
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def log_audit(
    conn: sqlite3.Connection,
    action: str,
    resource_type: str,
    resource_id: str = "",
    before: Any = None,
    after: Any = None,
    staff: Optional[Dict[str, Any]] = None,
) -> None:
    actor = staff or get_current_staff()
    actor_id = actor["id"] if actor else None
    actor_email = actor["email"] if actor else "system"
    actor_roles = ",".join(actor.get("roles", [])) if actor else "system"
    ip_addr = request.remote_addr if request else ""
    conn.execute(
        """
        INSERT INTO audit_logs
        (actor_id, actor_email, actor_roles, action, resource_type, resource_id, before_json, after_json, ip_address, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            actor_id,
            actor_email,
            actor_roles,
            action,
            resource_type,
            str(resource_id),
            json.dumps(before, default=str) if before is not None else "",
            json.dumps(after, default=str) if after is not None else "",
            ip_addr or "",
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )


# ---------------------------------------------------------------------------
# RBAC Blueprint (Ops Login, Staff Management UI, Audit Log UI, RBAC REST API)
# ---------------------------------------------------------------------------
rbac_bp = Blueprint("rbac", __name__)


@rbac_bp.route("/ops/login", methods=["GET", "POST"])
def ops_login():
    if get_current_staff():
        return redirect(url_for("oms.ops_orders"))

    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        rate_key = f"ops_login:{request.remote_addr}:{email}"

        limited, retry_after = login_limiter.is_limited(rate_key)
        if limited:
            error = f"Too many login attempts. Please wait {retry_after} seconds."
        else:
            conn = _db()
            user = conn.execute(
                "SELECT * FROM staff_users WHERE LOWER(email) = ?", (email,)
            ).fetchone()
            if user and user["is_active"] and check_password_hash(user["password_hash"], password):
                login_limiter.reset(rate_key)
                conn.execute(
                    "UPDATE staff_users SET last_login_at = ? WHERE id = ?",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), user["id"]),
                )
                staff = get_staff_by_id(conn, user["id"])
                session["staff_user_id"] = user["id"]
                if staff and "super_admin" in staff["roles"]:
                    session["is_admin"] = True
                else:
                    session.pop("is_admin", None)
                log_audit(conn, "staff.login", "staff_user", str(user["id"]), after={"email": email}, staff=staff)
                conn.commit()
                conn.close()
                next_url = request.args.get("next", "")
                if next_url.startswith("/") and not next_url.startswith("//"):
                    return redirect(next_url)
                return redirect(url_for("oms.ops_orders"))
            else:
                conn.close()
                login_limiter.record_failure(rate_key)
                error = "Invalid email or password (or account disabled)."

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Back2Me Staff &amp; Order Ops Login</title>{{ base_css|safe }}</head><body>
        <div class="wrap"><div class="card">
          <div class="brand">
            <h1>Back<span>2</span>Me</h1>
            <div class="tagline">Staff &amp; Order Management Login</div>
          </div>
          {% if error %}<div class="alert">{{ error }}</div>{% endif %}
          <form method="POST">
            <label>Staff Email *</label>
            <input name="email" type="email" required placeholder="e.g. orders@back2me.pk" autofocus>
            <label>Password *</label>
            <input name="password" type="password" required placeholder="Enter your password">
            <button class="btn btn-call" type="submit">Sign In to Ops Console</button>
          </form>
          <p class="muted">
            <a href="/">&larr; Storefront</a> &bull;
            <a href="/track">Track Order</a> &bull;
            <a href="/admin">Legacy Admin</a>
          </p>
        </div></div></body></html>
        """,
        base_css=_base_css,
        error=error,
    )


@rbac_bp.route("/ops/logout")
def ops_logout():
    staff = get_current_staff()
    if staff and staff.get("id"):
        conn = _db()
        log_audit(conn, "staff.logout", "staff_user", str(staff["id"]), staff=staff)
        conn.commit()
        conn.close()
    session.pop("staff_user_id", None)
    session.pop("is_admin", None)
    return redirect(url_for("rbac.ops_login"))


@rbac_bp.route("/ops/staff", methods=["GET", "POST"])
@require_permission("rbac:manage_staff")
def ops_staff():
    conn = _db()
    message = None
    error = None

    if request.method == "POST":
        action = request.form.get("action", "create")
        if action == "create":
            email = request.form.get("email", "").strip().lower()
            full_name = request.form.get("full_name", "").strip()
            phone = request.form.get("phone", "").strip()
            password = request.form.get("password", "").strip()
            role_keys = request.form.getlist("roles")
            if not email or not full_name or len(password) < 6 or not role_keys:
                error = "Email, Full Name, Password (min 6 chars), and at least one Role are required."
            else:
                try:
                    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cur = conn.execute(
                        """
                        INSERT INTO staff_users (email, full_name, phone, password_hash, is_active, created_at)
                        VALUES (?, ?, ?, ?, 1, ?)
                        """,
                        (email, full_name, phone, generate_password_hash(password), now),
                    )
                    uid = cur.lastrowid
                    for rk in role_keys:
                        rrow = conn.execute("SELECT id FROM roles WHERE key = ?", (rk,)).fetchone()
                        if rrow:
                            conn.execute(
                                "INSERT OR IGNORE INTO staff_user_roles (staff_user_id, role_id) VALUES (?, ?)",
                                (uid, rrow["id"]),
                            )
                    log_audit(
                        conn,
                        "rbac.staff_created",
                        "staff_user",
                        str(uid),
                        after={"email": email, "full_name": full_name, "roles": role_keys},
                    )
                    conn.commit()
                    message = f"Created staff account {email} with role(s): {', '.join(role_keys)}"
                except sqlite3.IntegrityError:
                    error = f"A staff account with email {email} already exists."

        elif action == "update_roles":
            uid = int(request.form.get("staff_id", 0))
            role_keys = request.form.getlist("roles")
            is_active = 1 if request.form.get("is_active") == "1" else 0
            new_pw = request.form.get("new_password", "").strip()
            before = get_staff_by_id(conn, uid)
            if uid and role_keys:
                conn.execute("UPDATE staff_users SET is_active = ? WHERE id = ?", (is_active, uid))
                if len(new_pw) >= 6:
                    conn.execute(
                        "UPDATE staff_users SET password_hash = ? WHERE id = ?",
                        (generate_password_hash(new_pw), uid),
                    )
                conn.execute("DELETE FROM staff_user_roles WHERE staff_user_id = ?", (uid,))
                for rk in role_keys:
                    rrow = conn.execute("SELECT id FROM roles WHERE key = ?", (rk,)).fetchone()
                    if rrow:
                        conn.execute(
                            "INSERT OR IGNORE INTO staff_user_roles (staff_user_id, role_id) VALUES (?, ?)",
                            (uid, rrow["id"]),
                        )
                log_audit(
                    conn,
                    "rbac.staff_updated",
                    "staff_user",
                    str(uid),
                    before={"roles": before["roles"] if before else [], "is_active": before["is_active"] if before else None},
                    after={"roles": role_keys, "is_active": is_active, "password_reset": len(new_pw) >= 6},
                )
                conn.commit()
                message = "Staff roles & status updated."

    roles = conn.execute("SELECT * FROM roles ORDER BY id ASC").fetchall()
    raw_users = conn.execute("SELECT * FROM staff_users ORDER BY id ASC").fetchall()
    staff_list = []
    for u in raw_users:
        ud = dict(u)
        ud["role_keys"] = [
            r["key"]
            for r in conn.execute(
                "SELECT r.key FROM roles r JOIN staff_user_roles sur ON sur.role_id = r.id WHERE sur.staff_user_id = ?",
                (u["id"],),
            ).fetchall()
        ]
        staff_list.append(ud)
    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Staff &amp; RBAC Management - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wide-wrap"><div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
            <div>
              <h1 style="margin:0;color:#1565c0;">Staff &amp; RBAC Management</h1>
              <span style="font-size:13px;color:#666;">Manage Order Managers, Production Operators, Finance Auditors &amp; Admins</span>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <a class="btn btn-call btn-sm" href="/ops/orders">Order Management</a>
              <a class="btn btn-loc btn-sm" href="/ops/audit">Audit Logs</a>
              <a class="btn btn-green btn-sm" href="/admin">Admin Studio</a>
              <a class="btn btn-dark btn-sm" href="/ops/logout">Logout</a>
            </div>
          </div>

          {% if message %}<div class="ok" style="margin-top:14px;">{{ message }}</div>{% endif %}
          {% if error %}<div class="alert" style="margin-top:14px;">{{ error }}</div>{% endif %}

          <div style="margin-top:18px;background:#f8fbff;border:1.5px solid #dce6f5;border-radius:14px;padding:16px;">
            <h3 style="margin:0 0 10px;color:#0d47a1;">Add New Staff Member</h3>
            <form method="POST">
              <input type="hidden" name="action" value="create">
              <div class="grid-2">
                <div><label>Full Name *</label><input name="full_name" required placeholder="e.g. Ali Raza"></div>
                <div><label>Email *</label><input name="email" type="email" required placeholder="e.g. ali@back2me.pk"></div>
                <div><label>Phone</label><input name="phone" placeholder="e.g. 03001234567"></div>
                <div><label>Password (min 6 chars) *</label><input name="password" type="password" minlength="6" required></div>
              </div>
              <label>Assign Role(s) *</label>
              <div style="display:flex;gap:12px;flex-wrap:wrap;margin:6px 0 12px;">
                {% for r in roles %}
                  <label style="display:flex;align-items:center;gap:6px;margin:0;background:#fff;padding:7px 12px;border:1px solid #d5dce6;border-radius:8px;cursor:pointer;">
                    <input type="checkbox" name="roles" value="{{ r['key'] }}" style="width:16px;height:16px;margin:0;" {% if r['key']=='order_manager' %}checked{% endif %}>
                    <span><b>{{ r['display_name'] }}</b></span>
                  </label>
                {% endfor %}
              </div>
              <button class="btn btn-call btn-sm" type="submit">Create Staff Account</button>
            </form>
          </div>

          <h3 style="margin:22px 0 8px;color:#1565c0;">Existing Staff &amp; Role Assignments</h3>
          <div class="table-wrap">
            <table>
              <tr><th>ID</th><th>Staff</th><th>Roles</th><th>Status</th><th>Last Login</th><th>Update</th></tr>
              {% for s in staff_list %}
              <tr>
                <td>#{{ s['id'] }}</td>
                <td><b>{{ s['full_name'] }}</b><br><span style="font-size:12px;color:#556;">{{ s['email'] }}</span></td>
                <td>
                  {% for rk in s['role_keys'] %}
                    <span class="badge b-Paid">{{ rk }}</span>
                  {% endfor %}
                </td>
                <td>
                  {% if s['is_active'] %}<span class="badge b-active">Active</span>{% else %}<span class="badge b-disabled">Disabled</span>{% endif %}
                </td>
                <td style="font-size:12px;color:#556;">{{ s['last_login_at'] or 'Never' }}</td>
                <td>
                  <form method="POST" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
                    <input type="hidden" name="action" value="update_roles">
                    <input type="hidden" name="staff_id" value="{{ s['id'] }}">
                    {% for r in roles %}
                      <label style="display:inline-flex;align-items:center;gap:4px;margin:0;font-size:11.5px;">
                        <input type="checkbox" name="roles" value="{{ r['key'] }}" style="width:14px;height:14px;margin:0;" {% if r['key'] in s['role_keys'] %}checked{% endif %}>
                        {{ r['key'] }}
                      </label>
                    {% endfor %}
                    <select name="is_active" style="width:auto;padding:4px 6px;font-size:12px;">
                      <option value="1" {% if s['is_active'] %}selected{% endif %}>Active</option>
                      <option value="0" {% if not s['is_active'] %}selected{% endif %}>Disabled</option>
                    </select>
                    <input name="new_password" type="password" placeholder="Reset pw" style="width:95px;padding:4px 6px;font-size:12px;">
                    <button class="btn btn-dark btn-sm" type="submit">Save</button>
                  </form>
                </td>
              </tr>
              {% endfor %}
            </table>
          </div>
        </div></div></body></html>
        """,
        base_css=_base_css,
        roles=roles,
        staff_list=staff_list,
        message=message,
        error=error,
    )


@rbac_bp.route("/ops/audit")
@require_permission("audit:read")
def ops_audit():
    staff = get_current_staff()
    conn = _db()
    if "super_admin" in staff.get("roles", []):
        logs = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 100").fetchall()
    else:
        logs = conn.execute(
            "SELECT * FROM audit_logs WHERE resource_type IN ('order', 'payment', 'pack_assignment') ORDER BY id DESC LIMIT 100"
        ).fetchall()
    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Audit Logs - Back2Me</title>{{ base_css|safe }}</head><body>
        <div class="wide-wrap"><div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
            <div>
              <h1 style="margin:0;color:#1565c0;">Immutable Audit Trail</h1>
              <span style="font-size:13px;color:#666;">Every staff login, payment verification, pack assignment &amp; status transition</span>
            </div>
            <div style="display:flex;gap:8px;">
              <a class="btn btn-call btn-sm" href="/ops/orders">Order Management</a>
              {% if 'rbac:manage_staff' in staff['permissions'] %}
                <a class="btn btn-green btn-sm" href="/ops/staff">Staff RBAC</a>
              {% endif %}
              <a class="btn btn-dark btn-sm" href="/ops/logout">Logout</a>
            </div>
          </div>
          <div class="table-wrap">
            <table>
              <tr><th>Time</th><th>Actor</th><th>Action</th><th>Resource</th><th>Details</th><th>IP</th></tr>
              {% for l in logs %}
              <tr>
                <td style="white-space:nowrap;font-size:12px;">{{ l['created_at'] }}</td>
                <td style="font-size:12px;"><b>{{ l['actor_email'] }}</b><br><span class="badge b-Paid">{{ l['actor_roles'] }}</span></td>
                <td><code style="font-size:12px;">{{ l['action'] }}</code></td>
                <td style="font-size:12px;">{{ l['resource_type'] }} #{{ l['resource_id'] }}</td>
                <td style="font-size:11.5px;max-width:360px;word-break:break-word;">
                  {% if l['after_json'] %}{{ l['after_json'] }}{% endif %}
                </td>
                <td style="font-size:12px;">{{ l['ip_address'] }}</td>
              </tr>
              {% else %}
              <tr><td colspan="6" style="text-align:center;color:#666;">No audit entries yet.</td></tr>
              {% endfor %}
            </table>
          </div>
        </div></div></body></html>
        """,
        base_css=_base_css,
        logs=logs,
        staff=staff,
    )


# ---------------------------------------------------------------------------
# JSON API v1 for RBAC (/api/v1/auth/me, /api/v1/rbac/staff, /api/v1/rbac/roles)
# ---------------------------------------------------------------------------
@rbac_bp.route("/api/v1/auth/me")
def api_auth_me():
    staff = get_current_staff()
    if not staff:
        return jsonify({"authenticated": False}), 401
    return jsonify(
        {
            "authenticated": True,
            "id": staff["id"],
            "email": staff["email"],
            "full_name": staff["full_name"],
            "roles": staff["roles"],
            "permissions": sorted(staff["permissions"]),
        }
    )


@rbac_bp.route("/api/v1/rbac/roles")
@require_permission("rbac:manage_staff", json_response=True)
def api_list_roles():
    conn = _db()
    rows = conn.execute("SELECT * FROM roles ORDER BY id ASC").fetchall()
    result = []
    for r in rows:
        perms = [
            p["key"]
            for p in conn.execute(
                "SELECT p.key FROM permissions p JOIN role_permissions rp ON rp.permission_id = p.id WHERE rp.role_id = ?",
                (r["id"],),
            ).fetchall()
        ]
        result.append(
            {
                "id": r["id"],
                "key": r["key"],
                "display_name": r["display_name"],
                "description": r["description"],
                "permissions": sorted(perms),
            }
        )
    conn.close()
    return jsonify({"roles": result})


@rbac_bp.route("/api/v1/rbac/staff", methods=["GET", "POST"])
@require_permission("rbac:manage_staff", json_response=True)
def api_rbac_staff():
    conn = _db()
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        full_name = (data.get("full_name") or "").strip()
        phone = (data.get("phone") or "").strip()
        password = (data.get("password") or "").strip()
        role_keys = data.get("roles") or ["order_manager"]
        if not email or not full_name or len(password) < 6:
            conn.close()
            return jsonify({"error": "email, full_name, and password (>=6 chars) required"}), 400
        try:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cur = conn.execute(
                "INSERT INTO staff_users (email, full_name, phone, password_hash, is_active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                (email, full_name, phone, generate_password_hash(password), now),
            )
            uid = cur.lastrowid
            for rk in role_keys:
                rrow = conn.execute("SELECT id FROM roles WHERE key = ?", (rk,)).fetchone()
                if rrow:
                    conn.execute(
                        "INSERT OR IGNORE INTO staff_user_roles (staff_user_id, role_id) VALUES (?, ?)",
                        (uid, rrow["id"]),
                    )
            log_audit(conn, "rbac.staff_created", "staff_user", str(uid), after={"email": email, "roles": role_keys})
            conn.commit()
            created = get_staff_by_id(conn, uid)
            conn.close()
            created["permissions"] = sorted(created["permissions"])
            return jsonify({"staff": created}), 201
        except sqlite3.IntegrityError:
            conn.close()
            return jsonify({"error": "Email already exists"}), 409

    rows = conn.execute("SELECT id FROM staff_users ORDER BY id ASC").fetchall()
    staff_list = []
    for r in rows:
        s = get_staff_by_id(conn, r["id"])
        if s:
            s["permissions"] = sorted(s["permissions"])
            staff_list.append(s)
    conn.close()
    return jsonify({"staff": staff_list})
