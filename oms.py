"""
Complete Order Management System (OMS) & Realtime Order Tracking for Back2Me Portal.

Features:
- Strict order lifecycle state machine with transition validation & history timeline
- Dedicated Order Manager Console (/ops/orders, /ops/orders/<id>) with live SSE updates
- Payment screenshot verification workflow (Approve -> confirmed, Reject -> on_hold)
- Atomic QR pack inventory reservation & cancellation release
- Pakistani courier tracking templates (TCS, Leopards, PostEx, Trax, M&P, Rider/Self)
- Referral credit ledger (pending -> settled on delivery -> reversed on cancel/return)
- Live Customer Order Tracker (/track + /sse/track/<order_no> + receipt re-upload)
- Full REST API v1 (/api/v1/oms/*, /api/v1/track, /api/v1/webhooks/courier/<provider>)
"""

import csv
import io
import os
import random
import sqlite3
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from flask import (
    Blueprint,
    Response,
    abort,
    jsonify,
    redirect,
    render_template_string,
    request,
    stream_with_context,
    url_for,
)
from werkzeug.utils import secure_filename

from rbac import get_current_staff, log_audit, require_permission, staff_has_permissions
from realtime import broker
from ui import OPS_CSS, render_ops_sidebar, status_badge_class

# ---------------------------------------------------------------------------
# Order Lifecycle State Machine
# ---------------------------------------------------------------------------
LEGACY_STATUS_MAP = {
    "Pending": "pending",
    "Packed": "ready_to_ship",
    "Dispatched": "dispatched",
    "Delivered": "delivered",
    "Cancelled": "cancelled",
}

STATUS_LABELS: Dict[str, str] = {
    "pending": "Pending",
    "payment_review": "Payment Review",
    "on_hold": "On Hold",
    "confirmed": "Confirmed",
    "packing": "Packing",
    "ready_to_ship": "Ready to Ship",
    "dispatched": "Dispatched",
    "out_for_delivery": "Out for Delivery",
    "delivered": "Delivered",
    "returned": "Returned",
    "cancelled": "Cancelled",
    "refunded": "Refunded",
}

STATUS_DEFAULT_PUBLIC_MSG: Dict[str, str] = {
    "pending": "Order received and queued for confirmation.",
    "payment_review": "Payment receipt received and queued for verification.",
    "on_hold": "Order placed on hold. Action required from customer.",
    "confirmed": "Order confirmed and sent to print & packing queue.",
    "packing": "Your custom QR packs are being printed and packed.",
    "ready_to_ship": "QR packs assigned and parcel is ready for courier pickup.",
    "dispatched": "Parcel handed over to courier.",
    "out_for_delivery": "Parcel is out for delivery with the courier rider.",
    "delivered": "Order delivered! Scan any sticker to activate your pack.",
    "returned": "Parcel could not be delivered and is returning to sender.",
    "cancelled": "Order has been cancelled.",
    "refunded": "Refund has been processed.",
}

ALLOWED_TRANSITIONS: Dict[str, List[str]] = {
    "pending": ["payment_review", "confirmed", "on_hold", "cancelled"],
    "payment_review": ["confirmed", "on_hold", "cancelled"],
    "on_hold": ["payment_review", "confirmed", "cancelled"],
    "confirmed": ["packing", "ready_to_ship", "on_hold", "cancelled"],
    "packing": ["ready_to_ship", "on_hold", "cancelled"],
    "ready_to_ship": ["dispatched", "on_hold", "cancelled"],
    "dispatched": ["out_for_delivery", "delivered", "returned"],
    "out_for_delivery": ["delivered", "returned"],
    "returned": ["refunded", "dispatched"],
    "delivered": [],
    "cancelled": [],
    "refunded": [],
}

CUSTOMER_PROGRESS_STEPS = [
    ("pending", "Placed"),
    ("confirmed", "Confirmed"),
    ("ready_to_ship", "Packed"),
    ("dispatched", "Dispatched"),
    ("delivered", "Delivered"),
]

COURIER_PROVIDERS: Dict[str, Dict[str, str]] = {
    "TCS": {"label": "TCS Express", "url": "https://www.tcsexpress.com/track/{tracking}"},
    "Leopards": {"label": "Leopards Courier", "url": "https://www.leopardscourier.com/leopards-tracking?track={tracking}"},
    "PostEx": {"label": "PostEx", "url": "https://postex.pk/tracking?cn={tracking}"},
    "Trax": {"label": "Trax Logistics", "url": "https://sonic.pk/tracking?tracking_number={tracking}"},
    "M&P": {"label": "Muller & Phipps (M&P)", "url": "https://www.mulphilog.com/track-shipment?cn={tracking}"},
    "Rider": {"label": "Local Rider / Self Delivery", "url": ""},
}


def normalize_status(raw: Optional[str]) -> str:
    if not raw:
        return "pending"
    if raw in STATUS_LABELS:
        return raw
    return LEGACY_STATUS_MAP.get(raw, raw.lower().replace(" ", "_"))


def build_courier_url(provider: str, tracking_no: str) -> str:
    if not provider or not tracking_no:
        return ""
    info = COURIER_PROVIDERS.get(provider)
    if not info or not info["url"]:
        return ""
    return info["url"].format(tracking=quote(tracking_no.strip()))


def generate_order_no(conn: sqlite3.Connection) -> str:
    """Collision-free sequential order number: B2M-YYYY-000001."""
    year = datetime.now().year
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM website_orders").fetchone()
    next_seq = (row["max_id"] if row else 0) + 1
    for offset in range(50):
        candidate = f"B2M-{year}-{next_seq + offset:06d}"
        exists = conn.execute("SELECT 1 FROM website_orders WHERE order_no = ?", (candidate,)).fetchone()
        if not exists:
            return candidate
    return f"B2M-{year}-{random.randint(100000, 999999)}"


# ---------------------------------------------------------------------------
# Runtime Hooks (bound by app.py)
# ---------------------------------------------------------------------------
_get_db_fn: Optional[Callable[[], sqlite3.Connection]] = None
_base_css: str = ""
_upload_dir: str = "./uploads"
_allowed_file_fn: Optional[Callable[[str], bool]] = None
_format_wa_fn: Optional[Callable[[str], str]] = None
_get_base_url_fn: Optional[Callable[[], str]] = None
_send_telegram_fn: Optional[Callable[[sqlite3.Connection, str], None]] = None


def _db() -> sqlite3.Connection:
    assert _get_db_fn is not None, "oms.init_oms() must be called before use"
    return _get_db_fn()


def init_oms(
    get_db_fn: Callable[[], sqlite3.Connection],
    base_css: str,
    upload_dir: str,
    allowed_file_fn: Callable[[str], bool],
    format_wa_fn: Callable[[str], str],
    get_base_url_fn: Callable[[], str],
    send_telegram_fn: Callable[[sqlite3.Connection, str], None],
) -> None:
    """Create OMS & Tracking tables, migrate website_orders columns, and add indexes."""
    global _get_db_fn, _base_css, _upload_dir, _allowed_file_fn, _format_wa_fn, _get_base_url_fn, _send_telegram_fn
    _get_db_fn = get_db_fn
    _base_css = base_css
    _upload_dir = upload_dir
    _allowed_file_fn = allowed_file_fn
    _format_wa_fn = format_wa_fn
    _get_base_url_fn = get_base_url_fn
    _send_telegram_fn = send_telegram_fn

    conn = _db()
    cur = conn.cursor()

    # Extend website_orders with OMS & tracking columns
    oms_order_migrations = [
        ("payment_status", "TEXT DEFAULT 'unpaid'"),
        ("courier_provider", "TEXT DEFAULT ''"),
        ("courier_tracking_url", "TEXT DEFAULT ''"),
        ("estimated_delivery", "TEXT DEFAULT ''"),
        ("hold_reason", "TEXT DEFAULT ''"),
        ("updated_at", "TEXT DEFAULT ''"),
        ("dispatched_at", "TEXT DEFAULT ''"),
        ("delivered_at", "TEXT DEFAULT ''"),
        ("referrer_tag_code", "TEXT DEFAULT ''"),
    ]
    for col_name, col_def in oms_order_migrations:
        try:
            cur.execute(f"ALTER TABLE website_orders ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError:
            pass

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS order_status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            from_status TEXT DEFAULT '',
            to_status TEXT NOT NULL,
            public_message TEXT DEFAULT '',
            actor_staff_id INTEGER,
            actor_email TEXT DEFAULT '',
            source TEXT DEFAULT 'staff',
            created_at TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES website_orders(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS order_tag_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            tag_code TEXT NOT NULL,
            assigned_by_email TEXT DEFAULT '',
            assigned_at TEXT NOT NULL,
            released_at TEXT DEFAULT '',
            FOREIGN KEY (order_id) REFERENCES website_orders(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS payment_verifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            method TEXT NOT NULL,
            amount_pkr INTEGER NOT NULL,
            receipt_file TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            reason TEXT DEFAULT '',
            reviewed_by_email TEXT DEFAULT '',
            reviewed_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES website_orders(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS order_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            author_email TEXT NOT NULL,
            visibility TEXT NOT NULL DEFAULT 'internal',
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES website_orders(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS referral_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_tag_code TEXT NOT NULL,
            order_id INTEGER NOT NULL,
            amount_pkr INTEGER NOT NULL DEFAULT 50,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            settled_at TEXT DEFAULT '',
            FOREIGN KEY (order_id) REFERENCES website_orders(id) ON DELETE CASCADE
        )
        """
    )

    # Indexes for fast OMS queues, tracking, and scan lookups
    cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON website_orders(order_status, id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_phone ON website_orders(customer_phone)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_tracking ON website_orders(courier_tracking)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_order_hist_order ON order_status_history(order_id, id ASC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_order_tags_order ON order_tag_assignments(order_id, released_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_order_notes_order ON order_notes(order_id, id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_scan_logs_tag ON scan_logs(tag_code, id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_finder_msg_tag ON finder_messages(tag_code, id DESC)")

    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Core Domain Services (Called by Storefront, OMS UI, REST API & Webhooks)
# ---------------------------------------------------------------------------
def record_new_order_oms(
    conn: sqlite3.Connection,
    order_id: int,
    order_no: str,
    payment_method: str,
    total_pkr: int,
    screenshot_file: Optional[str],
    referrer_tag_code: Optional[str],
) -> str:
    """Initialize OMS history, payment verification row, referral ledger, and publish realtime event."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    initial_status = "payment_review" if (screenshot_file or payment_method != "COD") else "pending"
    conn.execute(
        """
        UPDATE website_orders
        SET order_status = ?, payment_status = 'unpaid', updated_at = ?, referrer_tag_code = ?
        WHERE id = ?
        """,
        (initial_status, now, referrer_tag_code or "", order_id),
    )
    conn.execute(
        """
        INSERT INTO order_status_history
        (order_id, from_status, to_status, public_message, actor_staff_id, actor_email, source, created_at)
        VALUES (?, '', ?, ?, NULL, 'customer', 'customer', ?)
        """,
        (order_id, initial_status, STATUS_DEFAULT_PUBLIC_MSG[initial_status], now),
    )
    if screenshot_file or payment_method != "COD":
        conn.execute(
            """
            INSERT INTO payment_verifications
            (order_id, method, amount_pkr, receipt_file, status, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (order_id, payment_method, total_pkr, screenshot_file or "", now),
        )
    if referrer_tag_code:
        conn.execute(
            """
            INSERT INTO referral_ledger (referrer_tag_code, order_id, amount_pkr, status, created_at)
            VALUES (?, ?, 50, 'pending', ?)
            """,
            (referrer_tag_code, order_id, now),
        )
    conn.commit()

    payload = {
        "order_id": order_id,
        "order_no": order_no,
        "status": initial_status,
        "total_pkr": total_pkr,
        "payment_method": payment_method,
    }
    broker.publish("oms:orders", "order.created", payload)
    broker.publish(f"track:{order_no}", "order.status_changed", payload)
    return initial_status


def _settle_or_reverse_referral(conn: sqlite3.Connection, order_id: int, target_status: str) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        "SELECT * FROM referral_ledger WHERE order_id = ? AND status = 'pending'", (order_id,)
    ).fetchall()
    for row in rows:
        if target_status == "delivered":
            conn.execute(
                "UPDATE referral_ledger SET status = 'settled', settled_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            conn.execute(
                "UPDATE tags SET referral_credits = COALESCE(referral_credits, 0) + ? WHERE tag_code = ?",
                (row["amount_pkr"], row["referrer_tag_code"]),
            )
        elif target_status in ("cancelled", "returned", "refunded"):
            conn.execute(
                "UPDATE referral_ledger SET status = 'reversed', settled_at = ? WHERE id = ?",
                (now, row["id"]),
            )


def _release_assigned_packs(conn: sqlite3.Connection, order_id: int) -> List[str]:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    active = conn.execute(
        "SELECT id, tag_code FROM order_tag_assignments WHERE order_id = ? AND COALESCE(released_at, '') = ''",
        (order_id,),
    ).fetchall()
    released = []
    for a in active:
        conn.execute("UPDATE order_tag_assignments SET released_at = ? WHERE id = ?", (now, a["id"]))
        conn.execute(
            """
            UPDATE tags
            SET buyer_name = '', buyer_phone = '', courier_tracking = '', payment_status = 'Unpaid'
            WHERE tag_code = ? AND status = 'unclaimed'
            """,
            (a["tag_code"],),
        )
        released.append(a["tag_code"])
    if released:
        conn.execute("UPDATE website_orders SET assigned_tag_code = '' WHERE id = ?", (order_id,))
    return released


def transition_order(
    conn: sqlite3.Connection,
    order_id: int,
    to_status: str,
    public_message: str = "",
    courier_provider: str = "",
    courier_tracking: str = "",
    estimated_delivery: str = "",
    hold_reason: str = "",
    payment_status: str = "",
    source: str = "staff",
    staff: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    order = conn.execute("SELECT * FROM website_orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        return False, "Order not found.", None

    current_status = normalize_status(order["order_status"])
    target = normalize_status(to_status)

    if target not in STATUS_LABELS:
        return False, f"Unknown order status: {to_status}", None

    if target != current_status and target not in ALLOWED_TRANSITIONS.get(current_status, []):
        allowed = ", ".join(ALLOWED_TRANSITIONS.get(current_status, [])) or "none (terminal state)"
        return False, f"Invalid transition {current_status} -> {target}. Allowed: {allowed}", None

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new_provider = courier_provider.strip() if courier_provider else (order["courier_provider"] or "")
    new_tracking = courier_tracking.strip() if courier_tracking else (order["courier_tracking"] or "")
    new_tracking_url = build_courier_url(new_provider, new_tracking) if new_tracking else (order["courier_tracking_url"] or "")
    new_eta = estimated_delivery.strip() if estimated_delivery else (order["estimated_delivery"] or "")
    new_hold = hold_reason.strip() if target == "on_hold" else ""
    new_pay_status = payment_status.strip().lower() if payment_status else (order["payment_status"] or "unpaid")
    if target == "delivered" and order["payment_method"] == "COD":
        new_pay_status = "paid"
    if target == "refunded":
        new_pay_status = "refunded"

    dispatched_at = order["dispatched_at"] or (now if target == "dispatched" else "")
    delivered_at = order["delivered_at"] or (now if target == "delivered" else "")

    conn.execute(
        """
        UPDATE website_orders
        SET order_status = ?,
            payment_status = ?,
            courier_provider = ?,
            courier_tracking = ?,
            courier_tracking_url = ?,
            estimated_delivery = ?,
            hold_reason = ?,
            dispatched_at = ?,
            delivered_at = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            target,
            new_pay_status,
            new_provider,
            new_tracking,
            new_tracking_url,
            new_eta,
            new_hold,
            dispatched_at,
            delivered_at,
            now,
            order_id,
        ),
    )

    # Sync assigned tags with tracking & payment status
    assigned_rows = conn.execute(
        "SELECT tag_code FROM order_tag_assignments WHERE order_id = ? AND COALESCE(released_at, '') = ''",
        (order_id,),
    ).fetchall()
    tag_pay_label = "Paid" if new_pay_status == "paid" else "Unpaid"
    for ar in assigned_rows:
        conn.execute(
            "UPDATE tags SET courier_tracking = ?, payment_status = ? WHERE tag_code = ?",
            (new_tracking, tag_pay_label, ar["tag_code"]),
        )

    released_packs: List[str] = []
    if target == "cancelled":
        released_packs = _release_assigned_packs(conn, order_id)

    _settle_or_reverse_referral(conn, order_id, target)

    msg = public_message.strip() or (
        f"On Hold: {new_hold}" if target == "on_hold" and new_hold else STATUS_DEFAULT_PUBLIC_MSG[target]
    )
    if target == "dispatched" and new_tracking and not public_message.strip():
        prov = f" via {new_provider}" if new_provider else ""
        msg = f"Parcel dispatched{prov}. Tracking ID: {new_tracking}"

    actor = staff or get_current_staff()
    actor_id = actor["id"] if actor else None
    actor_email = actor["email"] if actor else source

    conn.execute(
        """
        INSERT INTO order_status_history
        (order_id, from_status, to_status, public_message, actor_staff_id, actor_email, source, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (order_id, current_status, target, msg, actor_id, actor_email, source, now),
    )

    log_audit(
        conn,
        "order.status_transition",
        "order",
        str(order_id),
        before={"status": current_status, "payment_status": order["payment_status"]},
        after={
            "order_no": order["order_no"],
            "status": target,
            "payment_status": new_pay_status,
            "courier_provider": new_provider,
            "courier_tracking": new_tracking,
            "released_packs": released_packs,
        },
        staff=actor,
    )
    conn.commit()

    event_payload = {
        "order_id": order_id,
        "order_no": order["order_no"],
        "from_status": current_status,
        "status": target,
        "status_label": STATUS_LABELS[target],
        "payment_status": new_pay_status,
        "courier_provider": new_provider,
        "courier_tracking": new_tracking,
        "courier_tracking_url": new_tracking_url,
        "public_message": msg,
        "hold_reason": new_hold,
        "updated_at": now,
    }
    broker.publish("oms:orders", "order.updated", event_payload)
    broker.publish(f"track:{order['order_no']}", "order.status_changed", event_payload)
    return True, f"Order {order['order_no']} moved to {STATUS_LABELS[target]}.", event_payload


def assign_packs_to_order(
    conn: sqlite3.Connection,
    order_id: int,
    tag_codes: List[str],
    staff: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, List[str]]:
    order = conn.execute("SELECT * FROM website_orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        return False, "Order not found.", []

    clean_codes = [c.strip().upper() for c in tag_codes if c.strip()]
    if not clean_codes:
        return False, "Select at least one QR pack code.", []

    actor = staff or get_current_staff()
    actor_email = actor["email"] if actor else "system"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Verify all requested codes are unclaimed & unassigned to another active order
    for code in clean_codes:
        t = conn.execute("SELECT * FROM tags WHERE UPPER(tag_code) = ?", (code,)).fetchone()
        if not t:
            return False, f"Pack {code} does not exist.", []
        conflict = conn.execute(
            """
            SELECT order_id FROM order_tag_assignments
            WHERE UPPER(tag_code) = ? AND COALESCE(released_at, '') = '' AND order_id != ?
            """,
            (code, order_id),
        ).fetchone()
        if conflict:
            return False, f"Pack {code} is already reserved by order #{conflict['order_id']}.", []

    per_pack_price = round(order["total_pkr"] / len(clean_codes))
    pay_label = "Paid" if (order["payment_status"] or "").lower() == "paid" else "Unpaid"

    assigned_final = []
    for code in clean_codes:
        existing = conn.execute(
            "SELECT id FROM order_tag_assignments WHERE order_id = ? AND UPPER(tag_code) = ? AND COALESCE(released_at, '') = ''",
            (order_id, code),
        ).fetchone()
        if not existing:
            conn.execute(
                """
                INSERT INTO order_tag_assignments (order_id, tag_code, assigned_by_email, assigned_at)
                VALUES (?, ?, ?, ?)
                """,
                (order_id, code, actor_email, now),
            )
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
            WHERE UPPER(tag_code) = ?
            """,
            (
                order["customer_name"],
                order["customer_phone"],
                order["product_type"],
                order["payment_method"],
                pay_label,
                per_pack_price,
                order["courier_tracking"] or "",
                code,
            ),
        )
        assigned_final.append(code)

    all_assigned = [
        r["tag_code"]
        for r in conn.execute(
            "SELECT tag_code FROM order_tag_assignments WHERE order_id = ? AND COALESCE(released_at, '') = '' ORDER BY id ASC",
            (order_id,),
        ).fetchall()
    ]
    conn.execute(
        "UPDATE website_orders SET assigned_tag_code = ?, updated_at = ? WHERE id = ?",
        (", ".join(all_assigned), now, order_id),
    )
    log_audit(
        conn,
        "order.packs_assigned",
        "pack_assignment",
        str(order_id),
        after={"order_no": order["order_no"], "assigned_packs": all_assigned},
        staff=actor,
    )
    conn.commit()

    payload = {
        "order_id": order_id,
        "order_no": order["order_no"],
        "assigned_packs": all_assigned,
    }
    broker.publish("oms:orders", "order.packs_assigned", payload)
    broker.publish(f"track:{order['order_no']}", "order.packs_assigned", payload)
    return True, f"Assigned {len(assigned_final)} pack(s) to {order['order_no']}.", all_assigned


def verify_order_payment(
    conn: sqlite3.Connection,
    order_id: int,
    decision: str,
    reason: str = "",
    staff: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    order = conn.execute("SELECT * FROM website_orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        return False, "Order not found."

    actor = staff or get_current_staff()
    actor_email = actor["email"] if actor else "system"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    dec = decision.strip().lower()

    if dec not in ("approve", "reject"):
        return False, "Decision must be 'approve' or 'reject'."

    pv_status = "approved" if dec == "approve" else "rejected"
    latest_pv = conn.execute(
        "SELECT id FROM payment_verifications WHERE order_id = ? ORDER BY id DESC LIMIT 1", (order_id,)
    ).fetchone()
    if latest_pv:
        conn.execute(
            """
            UPDATE payment_verifications
            SET status = ?, reason = ?, reviewed_by_email = ?, reviewed_at = ?
            WHERE id = ?
            """,
            (pv_status, reason.strip(), actor_email, now, latest_pv["id"]),
        )
    else:
        conn.execute(
            """
            INSERT INTO payment_verifications
            (order_id, method, amount_pkr, receipt_file, status, reason, reviewed_by_email, reviewed_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                order["payment_method"],
                order["total_pkr"],
                order["screenshot_file"] or "",
                pv_status,
                reason.strip(),
                actor_email,
                now,
                now,
            ),
        )

    log_audit(
        conn,
        f"payment.{pv_status}",
        "payment",
        str(order_id),
        after={"order_no": order["order_no"], "decision": pv_status, "reason": reason.strip()},
        staff=actor,
    )
    conn.commit()

    if dec == "approve":
        current = normalize_status(order["order_status"])
        target = "confirmed" if current in ("pending", "payment_review", "on_hold") else current
        ok, msg, _ = transition_order(
            conn,
            order_id,
            target,
            public_message=f"{order['payment_method']} payment verified. Order confirmed!",
            payment_status="paid",
            staff=actor,
        )
        return ok, msg
    else:
        hold_msg = reason.strip() or "Payment screenshot unclear or amount mismatch. Please re-upload receipt."
        ok, msg, _ = transition_order(
            conn,
            order_id,
            "on_hold",
            public_message=f"Payment verification failed: {hold_msg}",
            hold_reason=hold_msg,
            payment_status="unpaid",
            staff=actor,
        )
        return ok, msg


def get_order_sla_badge(order: Dict[str, Any]) -> Optional[str]:
    status = normalize_status(order.get("order_status"))
    if status in ("delivered", "cancelled", "refunded"):
        return None
    try:
        created = datetime.strptime(order["created_at"][:19], "%Y-%m-%d %H:%M:%S")
        age_hours = (datetime.now() - created).total_seconds() / 3600.0
    except Exception:
        return None
    if status in ("pending", "payment_review") and age_hours >= 4:
        return f"SLA: {int(age_hours)}h unverified"
    if status in ("confirmed", "packing", "ready_to_ship") and age_hours >= 24:
        return f"SLA: {int(age_hours)}h unshipped"
    return None


def serialize_order_for_tracking(conn: sqlite3.Connection, order: sqlite3.Row) -> Dict[str, Any]:
    od = dict(order)
    norm_status = normalize_status(od.get("order_status"))
    history = [
        dict(h)
        for h in conn.execute(
            """
            SELECT from_status, to_status, public_message, source, created_at
            FROM order_status_history
            WHERE order_id = ?
            ORDER BY id ASC
            """,
            (od["id"],),
        ).fetchall()
    ]
    if not history:
        history = [
            {
                "from_status": "",
                "to_status": norm_status,
                "public_message": STATUS_DEFAULT_PUBLIC_MSG.get(norm_status, "Order received."),
                "source": "system",
                "created_at": od["created_at"],
            }
        ]
    customer_notes = [
        dict(n)
        for n in conn.execute(
            "SELECT body, created_at FROM order_notes WHERE order_id = ? AND visibility = 'customer' ORDER BY id DESC",
            (od["id"],),
        ).fetchall()
    ]
    assigned_packs = [
        r["tag_code"]
        for r in conn.execute(
            "SELECT tag_code FROM order_tag_assignments WHERE order_id = ? AND COALESCE(released_at, '') = '' ORDER BY id ASC",
            (od["id"],),
        ).fetchall()
    ]
    if not assigned_packs and od.get("assigned_tag_code"):
        assigned_packs = [c.strip() for c in od["assigned_tag_code"].split(",") if c.strip()]

    # Mask phone for public privacy (show first 4 + last 3 digits)
    raw_phone = od.get("customer_phone") or ""
    masked_phone = f"{raw_phone[:4]}****{raw_phone[-3:]}" if len(raw_phone) >= 8 else raw_phone

    return {
        "order_no": od["order_no"],
        "customer_name": od["customer_name"],
        "customer_phone_masked": masked_phone,
        "city": od["city"],
        "product_type": od["product_type"],
        "quantity": od["quantity"],
        "total_pkr": od["total_pkr"],
        "payment_method": od["payment_method"],
        "payment_status": od.get("payment_status") or "unpaid",
        "status": norm_status,
        "status_label": STATUS_LABELS.get(norm_status, norm_status),
        "hold_reason": od.get("hold_reason") or "",
        "courier_provider": od.get("courier_provider") or "",
        "courier_tracking": od.get("courier_tracking") or "",
        "courier_tracking_url": od.get("courier_tracking_url")
        or build_courier_url(od.get("courier_provider") or "", od.get("courier_tracking") or ""),
        "estimated_delivery": od.get("estimated_delivery") or "",
        "assigned_packs": assigned_packs,
        "created_at": od["created_at"],
        "updated_at": od.get("updated_at") or od["created_at"],
        "history": history,
        "customer_notes": customer_notes,
    }


# ---------------------------------------------------------------------------
# OMS Blueprint (Ops Console UI, Realtime SSE, Customer Tracker, REST API v1)
# ---------------------------------------------------------------------------
oms_bp = Blueprint("oms", __name__)


@oms_bp.route("/ops/orders")
@require_permission("orders:read")
def ops_orders():
    staff = get_current_staff()
    conn = _db()

    queue_tab = request.args.get("tab", "all").strip()
    q = request.args.get("q", "").strip()
    flash_msg = request.args.get("msg", "").strip()
    flash_err = request.args.get("err", "").strip()

    all_rows = conn.execute("SELECT * FROM website_orders ORDER BY id DESC").fetchall()

    counts = {
        "all": len(all_rows),
        "needs_action": 0,
        "packing": 0,
        "ready_to_ship": 0,
        "in_transit": 0,
        "delivered": 0,
        "issues": 0,
        "sla_breaches": 0,
        "paid_revenue": 0,
    }
    filtered = []
    for r in all_rows:
        od = dict(r)
        st = normalize_status(od["order_status"])
        od["norm_status"] = st
        od["status_label"] = STATUS_LABELS.get(st, st)
        od["badge_cls"] = status_badge_class(st)
        od["sla_badge"] = get_order_sla_badge(od)
        if od["sla_badge"]:
            counts["sla_breaches"] += 1
        if (od.get("payment_status") or "").lower() == "paid":
            counts["paid_revenue"] += od.get("total_pkr") or 0

        if st in ("pending", "payment_review"):
            counts["needs_action"] += 1
        elif st in ("confirmed", "packing"):
            counts["packing"] += 1
        elif st == "ready_to_ship":
            counts["ready_to_ship"] += 1
        elif st in ("dispatched", "out_for_delivery"):
            counts["in_transit"] += 1
        elif st == "delivered":
            counts["delivered"] += 1
        elif st in ("on_hold", "returned", "cancelled", "refunded"):
            counts["issues"] += 1

        # Tab filtering
        if queue_tab == "needs_action" and st not in ("pending", "payment_review"):
            continue
        if queue_tab == "packing" and st not in ("confirmed", "packing"):
            continue
        if queue_tab == "ready_to_ship" and st != "ready_to_ship":
            continue
        if queue_tab == "in_transit" and st not in ("dispatched", "out_for_delivery"):
            continue
        if queue_tab == "delivered" and st != "delivered":
            continue
        if queue_tab == "issues" and st not in ("on_hold", "returned", "cancelled", "refunded"):
            continue

        if q:
            haystack = " ".join(
                str(od.get(k) or "")
                for k in ("order_no", "customer_name", "customer_phone", "city", "courier_tracking", "assigned_tag_code")
            ).lower()
            if q.lower() not in haystack:
                continue

        filtered.append(od)

    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Order Management Console - Back2Me</title>{{ ops_css|safe }}</head><body>
        <div class="ops-shell">
          {{ sidebar_html|safe }}
          <main class="ops-main">
            <div class="ops-header">
              <div>
                <h1 class="ops-title">Order Management Console</h1>
                <p class="ops-sub">Verify receipts, reserve QR packs, dispatch couriers &amp; monitor SLAs in real time</p>
              </div>
              <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                <span class="live-pill" id="liveBadge"><span class="live-dot"></span> Realtime Live ({{ broker_backend }})</span>
                {% if 'orders:export' in staff['permissions'] %}
                  <a class="btn btn-outline btn-sm" href="/ops/orders/export.csv">&#128229; Export CSV</a>
                {% endif %}
              </div>
            </div>

            {% if flash_msg %}<div class="alert-ok">{{ flash_msg }}</div>{% endif %}
            {% if flash_err %}<div class="alert-err">{{ flash_err }}</div>{% endif %}

            <div class="kpi-grid">
              <div class="kpi-card kpi-accent-blue">
                <div class="kpi-num">{{ counts['all'] }}</div>
                <div class="kpi-lbl">Total Orders</div>
              </div>
              <div class="kpi-card kpi-accent-amber">
                <div class="kpi-num">{{ counts['needs_action'] }}</div>
                <div class="kpi-lbl">Needs Verification</div>
              </div>
              <div class="kpi-card kpi-accent-pink">
                <div class="kpi-num">{{ counts['packing'] + counts['ready_to_ship'] }}</div>
                <div class="kpi-lbl">Packing / Ready</div>
              </div>
              <div class="kpi-card kpi-accent-green">
                <div class="kpi-num">{{ counts['delivered'] }}</div>
                <div class="kpi-lbl">Delivered</div>
              </div>
              <div class="kpi-card kpi-accent-blue">
                <div class="kpi-num">Rs. {{ "{:,}".format(counts['paid_revenue']) }}</div>
                <div class="kpi-lbl">Verified Revenue</div>
              </div>
              {% if counts['sla_breaches'] %}
              <div class="kpi-card kpi-accent-red">
                <div class="kpi-num" style="color:#dc2626;">{{ counts['sla_breaches'] }}</div>
                <div class="kpi-lbl">SLA Alerts</div>
              </div>
              {% endif %}
            </div>

            <div class="panel">
              <div class="ops-tabs">
                <a class="ops-tab {% if queue_tab=='all' %}active{% endif %}" href="/ops/orders?tab=all">All ({{ counts['all'] }})</a>
                <a class="ops-tab {% if queue_tab=='needs_action' %}active{% endif %}" href="/ops/orders?tab=needs_action">Needs Verification ({{ counts['needs_action'] }})</a>
                <a class="ops-tab {% if queue_tab=='packing' %}active{% endif %}" href="/ops/orders?tab=packing">Confirmed / Packing ({{ counts['packing'] }})</a>
                <a class="ops-tab {% if queue_tab=='ready_to_ship' %}active{% endif %}" href="/ops/orders?tab=ready_to_ship">Ready to Ship ({{ counts['ready_to_ship'] }})</a>
                <a class="ops-tab {% if queue_tab=='in_transit' %}active{% endif %}" href="/ops/orders?tab=in_transit">In Transit ({{ counts['in_transit'] }})</a>
                <a class="ops-tab {% if queue_tab=='delivered' %}active{% endif %}" href="/ops/orders?tab=delivered">Delivered ({{ counts['delivered'] }})</a>
                <a class="ops-tab {% if queue_tab=='issues' %}active{% endif %}" href="/ops/orders?tab=issues">On Hold / Issues ({{ counts['issues'] }})</a>
              </div>

              <form method="GET" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px;">
                <input type="hidden" name="tab" value="{{ queue_tab }}">
                <input name="q" value="{{ q }}" placeholder="Search order #, phone, customer, city, tracking, or pack code..." style="flex:1;min-width:240px;">
                <button class="btn btn-primary btn-sm" type="submit">Search</button>
                {% if q %}<a class="btn btn-outline btn-sm" href="/ops/orders?tab={{ queue_tab }}">Clear</a>{% endif %}
              </form>

              <form method="POST" action="/ops/orders/bulk-transition">
                {% if 'orders:update_status' in staff['permissions'] %}
                <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;background:#f8fafc;padding:10px 14px;border-radius:12px;border:1px solid #e2e8f0;margin-bottom:14px;">
                  <span style="font-size:12.5px;font-weight:700;color:#0a2540;">Bulk Status Action:</span>
                  <select name="target_status" style="width:auto;padding:6px 12px;font-size:12.5px;">
                    <option value="confirmed">Confirm Orders</option>
                    <option value="packing">Move to Packing</option>
                    <option value="ready_to_ship">Mark Ready to Ship</option>
                    <option value="dispatched">Mark Dispatched</option>
                    <option value="delivered">Mark Delivered</option>
                  </select>
                  <button class="btn btn-dark btn-sm" type="submit">Apply to Selected</button>
                </div>
                {% endif %}

                <div class="table-wrap">
                  <table>
                    <tr>
                      <th style="width:28px;"><input type="checkbox" onclick="document.querySelectorAll('.ord-chk').forEach(c=>c.checked=this.checked)" style="width:16px;height:16px;"></th>
                      <th>Order #</th>
                      <th>Customer &amp; City</th>
                      <th>Product &amp; Total</th>
                      <th>Payment</th>
                      <th>Packs &amp; Courier</th>
                      <th>Status &amp; SLA</th>
                      <th>Action</th>
                    </tr>
                    {% for o in orders %}
                    <tr>
                      <td><input class="ord-chk" type="checkbox" name="order_ids" value="{{ o['id'] }}" style="width:16px;height:16px;"></td>
                      <td>
                        <b style="color:#0a2540;">{{ o['order_no'] }}</b><br>
                        <span style="font-size:11px;color:#64748b;">{{ o['created_at'] }}</span>
                      </td>
                      <td>
                        <b>{{ o['customer_name'] }}</b><br>
                        <span style="font-size:12px;color:#64748b;">{{ o['customer_phone'] }} &bull; {{ o['city'] }}</span>
                      </td>
                      <td>
                        <span style="font-size:12.5px;">{{ o['product_type'] }} &times; <b>{{ o['quantity'] }}</b></span><br>
                        <b>Rs. {{ "{:,}".format(o['total_pkr']) }}</b>
                        {% if o['promo_code'] %}<span class="badge b-amber">{{ o['promo_code'] }}</span>{% endif %}
                      </td>
                      <td>
                        <span style="font-size:12px;font-weight:600;">{{ o['payment_method'] }}</span><br>
                        <span class="badge {% if (o['payment_status'] or 'unpaid')=='paid' %}b-green{% else %}b-purple{% endif %}">{{ o['payment_status'] or 'unpaid' }}</span>
                        {% if o['screenshot_file'] %}<br><a style="font-size:11.5px;font-weight:600;" href="/ops/receipt/{{ o['screenshot_file'] }}" target="_blank">View Receipt &nearr;</a>{% endif %}
                      </td>
                      <td style="font-size:12px;">
                        {% if o['assigned_tag_code'] %}<b>{{ o['assigned_tag_code'] }}</b>{% else %}<span style="color:#94a3b8;">Unassigned</span>{% endif %}
                        {% if o['courier_tracking'] %}<br><span style="color:#1565c0;font-weight:600;">{{ o['courier_provider'] }} {{ o['courier_tracking'] }}</span>{% endif %}
                      </td>
                      <td>
                        <span class="badge {{ o['badge_cls'] }}">{{ o['status_label'] }}</span>
                        {% if o['sla_badge'] %}<br><span class="badge b-red" style="margin-top:4px;">{{ o['sla_badge'] }}</span>{% endif %}
                      </td>
                      <td>
                        <a class="btn btn-primary btn-sm" href="/ops/orders/{{ o['id'] }}">Manage &rarr;</a>
                      </td>
                    </tr>
                    {% else %}
                    <tr><td colspan="8" style="text-align:center;color:#64748b;padding:30px;">No orders in this queue.</td></tr>
                    {% endfor %}
                  </table>
                </div>
              </form>
            </div>
          </main>
        </div>

        <div id="liveToast"></div>
        <script>
          (function connectOMS() {
            const es = new EventSource("/sse/oms/orders");
            const toast = document.getElementById("liveToast");
            function notify(text) {
              toast.innerHTML = text + ' <button onclick="location.reload()" style="margin-left:10px;background:#ffca28;color:#111;border:none;padding:5px 10px;border-radius:8px;font-weight:700;cursor:pointer;">Refresh Queue</button>';
              toast.style.display = "block";
            }
            es.addEventListener("order.created", (e) => {
              const d = JSON.parse(e.data).payload;
              notify("&#128276; New Order: <b>" + d.order_no + "</b> (Rs. " + d.total_pkr + ")");
            });
            es.addEventListener("order.receipt_reuploaded", (e) => {
              const d = JSON.parse(e.data).payload;
              notify("&#128247; Receipt Re-uploaded for <b>" + d.order_no + "</b>");
            });
            es.addEventListener("order.updated", (e) => {
              const d = JSON.parse(e.data).payload;
              notify("Order <b>" + d.order_no + "</b> &rarr; " + d.status_label);
            });
            es.onerror = () => {
              const b = document.getElementById("liveBadge");
              if (b) { b.style.background = "#fef3c7"; b.style.color = "#b45309"; }
            };
          })();
        </script>
        </body></html>
        """,
        ops_css=OPS_CSS,
        sidebar_html=render_ops_sidebar(staff, "orders"),
        staff=staff,
        orders=filtered,
        counts=counts,
        queue_tab=queue_tab,
        q=q,
        flash_msg=flash_msg,
        flash_err=flash_err,
        broker_backend=broker.backend_name,
    )


@oms_bp.route("/ops/orders/<int:order_id>", methods=["GET", "POST"])
@require_permission("orders:read")
def ops_order_detail(order_id: int):
    staff = get_current_staff()
    conn = _db()
    order = conn.execute("SELECT * FROM website_orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        abort(404, description="Order not found.")

    msg = None
    err = None

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "verify_payment":
            if not staff_has_permissions(staff, ["payments:verify"]):
                err = "You do not have permission to verify payments."
            else:
                decision = request.form.get("decision", "approve")
                reason = request.form.get("reason", "")
                ok, res_msg = verify_order_payment(conn, order_id, decision, reason, staff=staff)
                if ok:
                    msg = res_msg
                else:
                    err = res_msg

        elif action == "assign_packs":
            if not staff_has_permissions(staff, ["orders:assign_packs"]):
                err = "You do not have permission to assign QR packs."
            else:
                codes = request.form.getlist("tag_codes")
                ok, res_msg, _ = assign_packs_to_order(conn, order_id, codes, staff=staff)
                if ok:
                    msg = res_msg
                else:
                    err = res_msg

        elif action == "transition":
            target = request.form.get("to_status", "")
            needed = ["orders:cancel"] if normalize_status(target) == "cancelled" else (
                ["payments:refund"] if normalize_status(target) == "refunded" else ["orders:update_status"]
            )
            if not staff_has_permissions(staff, needed):
                err = f"Missing permission: {', '.join(needed)}"
            else:
                ok, res_msg, _ = transition_order(
                    conn,
                    order_id,
                    to_status=target,
                    public_message=request.form.get("public_message", ""),
                    courier_provider=request.form.get("courier_provider", ""),
                    courier_tracking=request.form.get("courier_tracking", ""),
                    estimated_delivery=request.form.get("estimated_delivery", ""),
                    hold_reason=request.form.get("hold_reason", ""),
                    payment_status=request.form.get("payment_status", ""),
                    staff=staff,
                )
                if ok:
                    msg = res_msg
                else:
                    err = res_msg

        elif action == "add_note":
            if not staff_has_permissions(staff, ["orders:notes"]):
                err = "Missing permission: orders:notes"
            else:
                body = request.form.get("body", "").strip()
                visibility = request.form.get("visibility", "internal")
                if visibility not in ("internal", "customer"):
                    visibility = "internal"
                if body:
                    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    conn.execute(
                        "INSERT INTO order_notes (order_id, author_email, visibility, body, created_at) VALUES (?, ?, ?, ?, ?)",
                        (order_id, staff["email"], visibility, body, now),
                    )
                    log_audit(conn, "order.note_added", "order", str(order_id), after={"visibility": visibility, "body": body}, staff=staff)
                    conn.commit()
                    broker.publish("oms:orders", "order.note_added", {"order_id": order_id, "order_no": order["order_no"], "visibility": visibility})
                    if visibility == "customer":
                        broker.publish(f"track:{order['order_no']}", "order.note_added", {"order_no": order["order_no"], "body": body, "created_at": now})
                    msg = "Note added."

        order = conn.execute("SELECT * FROM website_orders WHERE id = ?", (order_id,)).fetchone()

    norm_status = normalize_status(order["order_status"])
    allowed_next = ALLOWED_TRANSITIONS.get(norm_status, [])
    history = conn.execute(
        "SELECT * FROM order_status_history WHERE order_id = ? ORDER BY id DESC", (order_id,)
    ).fetchall()
    notes = conn.execute(
        "SELECT * FROM order_notes WHERE order_id = ? ORDER BY id DESC", (order_id,)
    ).fetchall()
    assigned_packs = [
        r["tag_code"]
        for r in conn.execute(
            "SELECT tag_code FROM order_tag_assignments WHERE order_id = ? AND COALESCE(released_at, '') = '' ORDER BY id ASC",
            (order_id,),
        ).fetchall()
    ]
    available_codes = conn.execute(
        """
        SELECT t.tag_code, t.product_type, t.school_name
        FROM tags t
        WHERE t.status = 'unclaimed'
          AND COALESCE(t.buyer_name, '') = ''
          AND NOT EXISTS (
            SELECT 1 FROM order_tag_assignments ota
            WHERE UPPER(ota.tag_code) = UPPER(t.tag_code) AND COALESCE(ota.released_at, '') = ''
          )
        ORDER BY t.id ASC LIMIT 100
        """
    ).fetchall()

    wa_cust = _format_wa_fn(order["customer_phone"]) if _format_wa_fn else order["customer_phone"]
    base_url = _get_base_url_fn() if _get_base_url_fn else ""
    track_url = f"{base_url}/track?q={order['order_no']}"
    wa_lines = [
        f"Assalam-o-Alaikum {order['customer_name']}!",
        f"Update on your Back2Me Order *{order['order_no']}*:",
        f"Status: *{STATUS_LABELS.get(norm_status, norm_status)}*",
    ]
    if assigned_packs:
        wa_lines.append(f"Pack Code(s): *{', '.join(assigned_packs)}*")
    if order["courier_tracking"]:
        wa_lines.append(f"Courier: *{order['courier_provider']} {order['courier_tracking']}*")
    wa_lines.append(f"Live Track: {track_url}")
    wa_update_url = f"https://wa.me/{wa_cust}?text=" + quote("\n".join(wa_lines))

    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Order {{ order['order_no'] }} - Back2Me OMS</title>{{ ops_css|safe }}</head><body>
        <div class="ops-shell">
          {{ sidebar_html|safe }}
          <main class="ops-main">
            <div class="ops-header">
              <div>
                <h1 class="ops-title">Order {{ order['order_no'] }}</h1>
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:6px;">
                  <span class="badge {{ status_badge }}">{{ status_label }}</span>
                  <span class="badge {% if (order['payment_status'] or 'unpaid')=='paid' %}b-green{% else %}b-purple{% endif %}">Payment: {{ order['payment_status'] or 'unpaid' }}</span>
                  <span style="font-size:12px;color:#64748b;">Placed {{ order['created_at'] }}</span>
                </div>
              </div>
              <div style="display:flex;gap:8px;flex-wrap:wrap;">
                <a class="btn btn-wa btn-sm" href="{{ wa_update_url }}" target="_blank">&#128172; WhatsApp Update</a>
                <a class="btn btn-amber btn-sm" href="/track?q={{ order['order_no'] }}" target="_blank">&#128666; Customer View</a>
                <a class="btn btn-outline btn-sm" href="/ops/orders">&larr; Back to Queue</a>
              </div>
            </div>

            {% if msg %}<div class="alert-ok">{{ msg }}</div>{% endif %}
            {% if err %}<div class="alert-err">{{ err }}</div>{% endif %}

            {% set rank_map = {'pending': 0, 'payment_review': 0, 'on_hold': 0, 'confirmed': 1, 'packing': 1, 'ready_to_ship': 2, 'dispatched': 3, 'out_for_delivery': 3, 'delivered': 4} %}
            {% set cur_rank = rank_map.get(norm_status, 0) %}
            <div class="panel" style="padding:14px 18px;">
              <div class="stepper" style="margin:0;">
                {% for idx, lbl in [(0,'1. Placed'), (1,'2. Confirmed'), (2,'3. Packed'), (3,'4. Dispatched'), (4,'5. Delivered')] %}
                  <div class="step-node {% if norm_status not in ('cancelled','returned','refunded') and cur_rank > idx %}done{% elif norm_status not in ('cancelled','returned','refunded') and cur_rank == idx %}current{% endif %}">{{ lbl }}</div>
                {% endfor %}
              </div>
            </div>

            <div class="grid-2">
              <div class="panel">
                <h3 class="panel-title">Customer &amp; Shipping Details</h3>
                <p style="font-size:13.5px;line-height:1.75;margin:0;color:#334155;">
                  <b>Customer:</b> {{ order['customer_name'] }} ({{ order['customer_phone'] }})<br>
                  <b>City / Address:</b> {{ order['city'] }} &mdash; {{ order['delivery_address'] or 'Pickup' }}<br>
                  <b>Product:</b> {{ order['product_type'] }} &times; <b>{{ order['quantity'] }}</b><br>
                  <b>Total:</b> <b style="color:#0a2540;">Rs. {{ "{:,}".format(order['total_pkr']) }}</b> ({{ order['payment_method'] }})
                  {% if order['promo_code'] %}<br><b>Promo:</b> <span class="badge b-amber">{{ order['promo_code'] }}</span> (-Rs. {{ order['discount_pkr'] }}){% endif %}<br>
                  <b>Assigned Packs:</b> {{ assigned_packs|join(', ') if assigned_packs else 'None yet' }}<br>
                  {% if order['courier_tracking'] %}
                    <b>Courier:</b> {{ order['courier_provider'] }} &mdash; <b>{{ order['courier_tracking'] }}</b>
                    {% if order['courier_tracking_url'] %} (<a href="{{ order['courier_tracking_url'] }}" target="_blank" style="font-weight:700;">Live Carrier Track &nearr;</a>){% endif %}
                  {% endif %}
                </p>
                {% if assigned_packs and 'studio:download_pdf' in staff['permissions'] %}
                  <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap;">
                    {% for pc in assigned_packs %}
                      <a class="btn btn-green btn-sm" href="/admin/pack-pdf/{{ pc }}">&#128424; Print PDF ({{ pc }})</a>
                    {% endfor %}
                  </div>
                {% endif %}
              </div>

              <div class="panel">
                <h3 class="panel-title">Payment Receipt Verification</h3>
                {% if order['screenshot_file'] %}
                  <div style="margin-bottom:10px;display:flex;align-items:center;gap:12px;">
                    <a href="/ops/receipt/{{ order['screenshot_file'] }}" target="_blank">
                      <img src="/ops/receipt/{{ order['screenshot_file'] }}" alt="Receipt" style="width:72px;height:72px;object-fit:cover;border-radius:10px;border:1.5px solid #cbd5e1;">
                    </a>
                    <div>
                      <a href="/ops/receipt/{{ order['screenshot_file'] }}" target="_blank" class="btn btn-outline btn-sm">Open Full Screenshot &nearr;</a>
                      <div style="font-size:11.5px;color:#64748b;margin-top:4px;">Verify amount Rs. {{ "{:,}".format(order['total_pkr']) }} before confirming.</div>
                    </div>
                  </div>
                {% else %}
                  <p style="font-size:13px;color:#64748b;margin:0 0 10px;">No receipt screenshot uploaded ({{ order['payment_method'] }}).</p>
                {% endif %}
                {% if 'payments:verify' in staff['permissions'] %}
                <form method="POST">
                  <input type="hidden" name="action" value="verify_payment">
                  <input name="reason" placeholder="Optional rejection/hold reason (shown to customer on /track)">
                  <div style="display:flex;gap:8px;margin-top:10px;">
                    <button class="btn btn-green btn-sm" type="submit" name="decision" value="approve" style="flex:1;">&#10004; Approve &amp; Confirm</button>
                    <button class="btn btn-danger btn-sm" type="submit" name="decision" value="reject" style="flex:1;">&#9888; Reject &amp; Hold</button>
                  </div>
                </form>
                {% endif %}
              </div>
            </div>

            <div class="grid-2">
              {% if 'orders:update_status' in staff['permissions'] %}
              <div class="panel">
                <h3 class="panel-title">Transition Status &amp; Courier Dispatch</h3>
                {% if allowed_next %}
                <form method="POST">
                  <input type="hidden" name="action" value="transition">
                  <label>Next Valid State</label>
                  <select name="to_status">
                    {% for st in allowed_next %}
                      <option value="{{ st }}">{{ status_labels[st] }}</option>
                    {% endfor %}
                  </select>
                  <div class="grid-2">
                    <div>
                      <label>Courier Provider</label>
                      <select name="courier_provider">
                        <option value="">-- Select Courier --</option>
                        {% for k, v in couriers.items() %}
                          <option value="{{ k }}" {% if order['courier_provider']==k %}selected{% endif %}>{{ v['label'] }}</option>
                        {% endfor %}
                      </select>
                    </div>
                    <div>
                      <label>Courier Tracking ID</label>
                      <input name="courier_tracking" value="{{ order['courier_tracking'] or '' }}" placeholder="e.g. TCS-78945612">
                    </div>
                  </div>
                  <div class="grid-2">
                    <div>
                      <label>Estimated Delivery</label>
                      <input name="estimated_delivery" value="{{ order['estimated_delivery'] or '' }}" placeholder="e.g. 2-3 working days">
                    </div>
                    <div>
                      <label>Payment Status</label>
                      <select name="payment_status">
                        <option value="unpaid" {% if (order['payment_status'] or 'unpaid')=='unpaid' %}selected{% endif %}>Unpaid</option>
                        <option value="paid" {% if order['payment_status']=='paid' %}selected{% endif %}>Paid</option>
                      </select>
                    </div>
                  </div>
                  <label>Public Timeline Message (optional)</label>
                  <input name="public_message" placeholder="Shown live on customer /track page">
                  <label>Hold Reason (only if moving to On Hold)</label>
                  <input name="hold_reason" value="{{ order['hold_reason'] or '' }}" placeholder="e.g. Please re-upload clearer receipt">
                  <button class="btn btn-primary btn-block" type="submit" style="margin-top:14px;">Update Order Status</button>
                </form>
                {% else %}
                  <p style="font-size:13px;color:#64748b;">This order is in terminal state <b>{{ status_label }}</b>.</p>
                {% endif %}
              </div>
              {% endif %}

              {% if 'orders:assign_packs' in staff['permissions'] %}
              <div class="panel">
                <h3 class="panel-title">Assign QR Pack Codes ({{ order['quantity'] }} needed)</h3>
                <form method="POST">
                  <input type="hidden" name="action" value="assign_packs">
                  <div style="max-height:240px;overflow-y:auto;border:1.5px solid #e2e8f0;border-radius:12px;padding:10px;background:#f8fafc;">
                    {% for ac in available_codes %}
                      <label style="display:flex;align-items:center;gap:8px;margin:5px 0;font-weight:500;cursor:pointer;">
                        <input type="checkbox" name="tag_codes" value="{{ ac['tag_code'] }}" style="width:16px;height:16px;margin:0;"
                          {% if not assigned_packs and loop.index <= order['quantity'] %}checked{% endif %}>
                        <b>{{ ac['tag_code'] }}</b> <span style="font-size:12px;color:#64748b;">{{ ac['product_type'] }}</span>
                      </label>
                    {% else %}
                      <p style="font-size:12.5px;color:#dc2626;margin:4px 0;">No unclaimed packs available. Generate more in Admin Studio.</p>
                    {% endfor %}
                  </div>
                  <button class="btn btn-dark btn-block" type="submit" style="margin-top:12px;">Reserve &amp; Assign Selected Packs</button>
                </form>
              </div>
              {% endif %}
            </div>

            <div class="grid-2">
              <div class="panel">
                <h3 class="panel-title">Status History Timeline</h3>
                <div class="v-timeline">
                  {% for h in history %}
                    <div class="v-item">
                      <b>{{ status_labels.get(h['to_status'], h['to_status']) }}</b>
                      <span style="font-size:11.5px;color:#64748b;">&bull; {{ h['created_at'] }} ({{ h['actor_email'] }})</span><br>
                      <span style="color:#334155;">{{ h['public_message'] }}</span>
                    </div>
                  {% endfor %}
                </div>
              </div>

              <div class="panel">
                <h3 class="panel-title">Order Notes</h3>
                {% if 'orders:notes' in staff['permissions'] %}
                <form method="POST" style="margin-bottom:12px;">
                  <input type="hidden" name="action" value="add_note">
                  <select name="visibility" style="margin-bottom:8px;">
                    <option value="internal">Internal Staff Note (Hidden from customer)</option>
                    <option value="customer">Customer Update (Visible live on /track)</option>
                  </select>
                  <textarea name="body" rows="2" required placeholder="Write note..."></textarea>
                  <button class="btn btn-primary btn-sm" type="submit" style="margin-top:8px;">Add Note</button>
                </form>
                {% endif %}
                {% for n in notes %}
                  <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px;margin:8px 0;font-size:12.5px;">
                    <span class="badge {% if n['visibility']=='customer' %}b-green{% else %}b-amber{% endif %}">{{ n['visibility'] }}</span>
                    <b>{{ n['author_email'] }}</b> <span style="color:#64748b;">{{ n['created_at'] }}</span><br>
                    <div style="margin-top:4px;color:#334155;">{{ n['body'] }}</div>
                  </div>
                {% else %}
                  <p style="font-size:12.5px;color:#64748b;">No notes yet.</p>
                {% endfor %}
              </div>
            </div>
          </main>
        </div>
        </body></html>
        """,
        ops_css=OPS_CSS,
        sidebar_html=render_ops_sidebar(staff, "orders"),
        staff=staff,
        order=order,
        norm_status=norm_status,
        status_badge=status_badge_class(norm_status),
        status_label=STATUS_LABELS.get(norm_status, norm_status),
        status_labels=STATUS_LABELS,
        allowed_next=allowed_next,
        couriers=COURIER_PROVIDERS,
        history=history,
        notes=notes,
        assigned_packs=assigned_packs,
        available_codes=available_codes,
        wa_update_url=wa_update_url,
        msg=msg,
        err=err,
    )


@oms_bp.route("/ops/orders/bulk-transition", methods=["POST"])
@require_permission("orders:update_status")
def ops_bulk_transition():
    staff = get_current_staff()
    order_ids = request.form.getlist("order_ids")
    target = request.form.get("target_status", "")
    if not order_ids or not target:
        return redirect(url_for("oms.ops_orders", err="Select orders and a target status."))

    conn = _db()
    updated = 0
    skipped = 0
    for oid_str in order_ids:
        if oid_str.isdigit():
            ok, _, _ = transition_order(conn, int(oid_str), target, staff=staff)
            if ok:
                updated += 1
            else:
                skipped += 1
    conn.close()
    return redirect(url_for("oms.ops_orders", msg=f"Bulk updated {updated} order(s) to {target} ({skipped} skipped)."))


@oms_bp.route("/ops/orders/export.csv")
@require_permission("orders:export")
def ops_export_orders_csv():
    conn = _db()
    rows = conn.execute("SELECT * FROM website_orders ORDER BY id DESC").fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Order No", "Status", "Payment Status", "Payment Method", "Customer Name",
            "Phone", "City", "Address", "Product", "Qty", "Promo", "Discount PKR",
            "Total PKR", "Assigned Packs", "Courier", "Tracking ID", "Created At",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r["order_no"], normalize_status(r["order_status"]), r["payment_status"] or "unpaid",
                r["payment_method"], r["customer_name"], r["customer_phone"], r["city"],
                r["delivery_address"] or "", r["product_type"], r["quantity"], r["promo_code"] or "",
                r["discount_pkr"] or 0, r["total_pkr"], r["assigned_tag_code"] or "",
                r["courier_provider"] or "", r["courier_tracking"] or "", r["created_at"],
            ]
        )
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=back2me_orders.csv"},
    )


@oms_bp.route("/ops/receipt/<filename>")
@require_permission("orders:read")
def ops_view_receipt(filename: str):
    from flask import send_from_directory

    safe_name = secure_filename(filename)
    return send_from_directory(_upload_dir, safe_name)


# ---------------------------------------------------------------------------
# Realtime SSE Streams (/sse/oms/orders & /sse/track/<order_no>)
# ---------------------------------------------------------------------------
@oms_bp.route("/sse/oms/orders")
@require_permission("orders:read", json_response=True)
def sse_oms_orders():
    return Response(
        stream_with_context(broker.subscribe("oms:orders")),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@oms_bp.route("/sse/track/<order_no>")
def sse_track_order(order_no: str):
    clean_no = order_no.strip().upper()
    return Response(
        stream_with_context(broker.subscribe(f"track:{clean_no}")),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Live Customer Order Tracking UI (/track + receipt re-upload)
# ---------------------------------------------------------------------------
@oms_bp.route("/track")
def live_track_order():
    q = request.args.get("q", "").strip()
    reupload_ok = request.args.get("reuploaded") == "1"
    orders_data: List[Dict[str, Any]] = []

    if q:
        conn = _db()
        rows = conn.execute(
            """
            SELECT * FROM website_orders
            WHERE UPPER(order_no) = UPPER(?)
               OR customer_phone LIKE ?
               OR UPPER(COALESCE(courier_tracking, '')) = UPPER(?)
            ORDER BY id DESC LIMIT 10
            """,
            (q, f"%{q}%", q),
        ).fetchall()
        for r in rows:
            orders_data.append(serialize_order_for_tracking(conn, r))
        conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Live Order Tracking - Back2Me</title>{{ ops_css|safe }}
        <style>
          .pub-nav { background:#fff; border-bottom:1px solid #e2e8f0; padding:12px 20px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; }
          .pub-logo { text-decoration:none; font-size:21px; font-weight:900; color:#1565c0; }
          .pub-logo span { color:#f9a825; }
          .track-hero { background:linear-gradient(135deg,#0a2540 0%,#1565c0 100%); color:#fff; padding:32px 18px 42px; text-align:center; }
          .track-wrap { max-width:680px; margin:-24px auto 40px; padding:0 16px; }
        </style>
        </head><body>
        <div class="pub-nav">
          <a class="pub-logo" href="/">Back<span>2</span>Me</a>
          <div style="display:flex;gap:14px;font-size:13px;font-weight:700;align-items:center;">
            <a href="/" style="text-decoration:none;color:#334155;">Storefront</a>
            <a href="/parent" style="text-decoration:none;color:#334155;">Parent Login</a>
            <a href="/school" style="text-decoration:none;color:#334155;">School B2B</a>
            <a href="/ops/login" class="btn btn-dark btn-sm">Ops Login</a>
          </div>
        </div>

        <div class="track-hero">
          <span class="live-pill" style="background:rgba(220,252,231,0.16);color:#86efac;border-color:rgba(134,239,172,0.3);margin-bottom:10px;">
            <span class="live-dot"></span> Realtime Order Tracker
          </span>
          <h1 style="margin:6px 0;font-size:28px;font-weight:900;">Track Your Back2Me Pack Live</h1>
          <p style="margin:0;color:#cbd5e1;font-size:14px;">Instant updates on payment verification, QR printing, courier dispatch &amp; delivery</p>
        </div>

        <div class="track-wrap">
          <div class="panel">
            {% if reupload_ok %}
              <div class="alert-ok">New payment screenshot uploaded! Our Order Team has been notified in real time.</div>
            {% endif %}

            <form method="GET" style="display:flex;gap:8px;flex-wrap:wrap;">
              <input name="q" value="{{ q }}" required placeholder="Enter Order # (B2M-2026-000001), Mobile #, or Tracking ID" style="flex:1;min-width:220px;">
              <button class="btn btn-primary" type="submit">Track Live</button>
            </form>

            {% if q and not orders %}
              <div class="alert-err" style="margin-top:14px;margin-bottom:0;">No order found matching <b>{{ q }}</b>.</div>
            {% endif %}
          </div>

          {% for o in orders %}
          <div class="panel" data-order-no="{{ o['order_no'] }}">
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px;">
              <div>
                <div style="font-size:20px;font-weight:900;color:#0a2540;">{{ o['order_no'] }}</div>
                <div style="font-size:12.5px;color:#64748b;">{{ o['customer_name'] }} &bull; {{ o['city'] }} &bull; {{ o['customer_phone_masked'] }}</div>
              </div>
              <span class="live-pill"><span class="live-dot"></span> Live Updates On</span>
            </div>

            <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:12px 14px;font-size:13.5px;margin-bottom:12px;">
              <b>{{ o['product_type'] }}</b> &times; {{ o['quantity'] }} &bull; <b>Rs. {{ "{:,}".format(o['total_pkr']) }}</b> ({{ o['payment_method'] }})<br>
              Current Status: <span class="badge b-blue">{{ o['status_label'] }}</span>
              {% if o['estimated_delivery'] %} &bull; ETA: <b>{{ o['estimated_delivery'] }}</b>{% endif %}
            </div>

            {% set rank_map = {'pending': 0, 'payment_review': 0, 'on_hold': 0, 'confirmed': 1, 'packing': 1, 'ready_to_ship': 2, 'dispatched': 3, 'out_for_delivery': 3, 'delivered': 4} %}
            {% set cur_rank = rank_map.get(o['status'], 0) %}
            <div class="stepper">
              {% for idx, lbl in [(0,'Placed'), (1,'Confirmed'), (2,'Packed'), (3,'Dispatched'), (4,'Delivered')] %}
                <div class="step-node {% if o['status'] not in ('cancelled','returned','refunded') and cur_rank > idx %}done{% elif o['status'] not in ('cancelled','returned','refunded') and cur_rank == idx %}current{% endif %}">{{ lbl }}</div>
              {% endfor %}
            </div>

            {% if o['status'] == 'on_hold' %}
              <div class="alert-err" style="margin-top:12px;">
                <b>Action Required (Order On Hold):</b> {{ o['hold_reason'] or 'Please upload a clear payment screenshot.' }}
                <form method="POST" action="/track/{{ o['order_no'] }}/reupload-receipt" enctype="multipart/form-data" style="margin-top:10px;">
                  <input type="file" name="payment_screenshot" accept="image/*" required style="background:#fff;">
                  <button class="btn btn-primary btn-sm" type="submit" style="margin-top:8px;">Re-upload Payment Screenshot</button>
                </form>
              </div>
            {% endif %}

            {% if o['courier_tracking'] %}
              <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:12px;padding:12px 14px;font-size:13.5px;margin-top:12px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
                <div>
                  <div style="font-size:11.5px;font-weight:700;color:#1d4ed8;text-transform:uppercase;">Courier Dispatch</div>
                  <b>{{ o['courier_provider'] }}</b> &mdash; {{ o['courier_tracking'] }}
                </div>
                {% if o['courier_tracking_url'] %}
                  <a class="btn btn-primary btn-sm" href="{{ o['courier_tracking_url'] }}" target="_blank">Track on {{ o['courier_provider'] }} &nearr;</a>
                {% endif %}
              </div>
            {% endif %}

            {% if o['assigned_packs'] %}
              <div style="margin-top:12px;background:#f0fdf4;border:1px solid #bbf7d0;padding:12px 14px;border-radius:12px;font-size:13.5px;">
                <b>Assigned QR Pack(s):</b> {{ o['assigned_packs']|join(', ') }}
                {% if o['status'] == 'delivered' %}
                  <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap;">
                    {% for pc in o['assigned_packs'] %}
                      <a class="btn btn-green btn-sm" href="/t/{{ pc }}">Activate {{ pc }} Now &rarr;</a>
                    {% endfor %}
                  </div>
                {% endif %}
              </div>
            {% endif %}

            <h4 class="panel-title" style="margin-top:18px;">Order Milestone Timeline</h4>
            <div class="v-timeline">
              {% for h in o['history']|reverse %}
                <div class="v-item">
                  <b>{{ status_labels.get(h['to_status'], h['to_status']) }}</b>
                  <span style="font-size:11.5px;color:#64748b;">&bull; {{ h['created_at'] }}</span><br>
                  <span style="color:#334155;">{{ h['public_message'] }}</span>
                </div>
              {% endfor %}
            </div>
          </div>
          {% endfor %}
        </div>

        <script>
          document.querySelectorAll("[data-order-no]").forEach((card) => {
            const orderNo = card.getAttribute("data-order-no");
            const es = new EventSource("/sse/track/" + encodeURIComponent(orderNo));
            es.addEventListener("order.status_changed", () => { location.reload(); });
            es.addEventListener("order.packs_assigned", () => { location.reload(); });
            es.addEventListener("order.note_added", () => { location.reload(); });
          });
        </script>
        </body></html>
        """,
        ops_css=OPS_CSS,
        q=q,
        orders=orders_data,
        status_labels=STATUS_LABELS,
        reupload_ok=reupload_ok,
    )


@oms_bp.route("/track/<order_no>/reupload-receipt", methods=["POST"])
def reupload_receipt(order_no: str):
    conn = _db()
    order = conn.execute("SELECT * FROM website_orders WHERE UPPER(order_no) = UPPER(?)", (order_no,)).fetchone()
    if not order:
        conn.close()
        abort(404, description="Order not found.")

    file = request.files.get("payment_screenshot")
    if not file or not file.filename or not (_allowed_file_fn and _allowed_file_fn(file.filename)):
        conn.close()
        abort(400, description="Please upload a valid PNG, JPG, or WEBP screenshot.")

    ext = file.filename.rsplit(".", 1)[1].lower()
    safe_name = secure_filename(f"repay_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{random.randint(100,999)}.{ext}")
    file.save(os.path.join(_upload_dir, safe_name))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn.execute("UPDATE website_orders SET screenshot_file = ?, updated_at = ? WHERE id = ?", (safe_name, now, order["id"]))
    conn.execute(
        """
        INSERT INTO payment_verifications (order_id, method, amount_pkr, receipt_file, status, created_at)
        VALUES (?, ?, ?, ?, 'pending', ?)
        """,
        (order["id"], order["payment_method"], order["total_pkr"], safe_name, now),
    )
    conn.commit()

    transition_order(
        conn,
        order["id"],
        "payment_review",
        public_message="Customer uploaded a new payment receipt. Queued for verification.",
        source="customer",
    )
    broker.publish("oms:orders", "order.receipt_reuploaded", {"order_id": order["id"], "order_no": order["order_no"]})
    if _send_telegram_fn:
        _send_telegram_fn(conn, f"Receipt re-uploaded for Order {order['order_no']} ({order['customer_name']}).")
    conn.close()
    return redirect(url_for("oms.live_track_order", q=order["order_no"], reuploaded="1"))


# ---------------------------------------------------------------------------
# JSON REST API v1 (/api/v1/oms/*, /api/v1/track, /api/v1/webhooks/courier)
# ---------------------------------------------------------------------------
@oms_bp.route("/api/v1/track")
def api_track():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "Query parameter 'q' is required"}), 400
    conn = _db()
    rows = conn.execute(
        """
        SELECT * FROM website_orders
        WHERE UPPER(order_no) = UPPER(?)
           OR customer_phone LIKE ?
           OR UPPER(COALESCE(courier_tracking, '')) = UPPER(?)
        ORDER BY id DESC LIMIT 10
        """,
        (q, f"%{q}%", q),
    ).fetchall()
    results = [serialize_order_for_tracking(conn, r) for r in rows]
    conn.close()
    return jsonify({"orders": results})


@oms_bp.route("/api/v1/oms/orders")
@require_permission("orders:read", json_response=True)
def api_oms_orders():
    status_filter = request.args.get("status", "").strip()
    conn = _db()
    rows = conn.execute("SELECT * FROM website_orders ORDER BY id DESC LIMIT 100").fetchall()
    orders = []
    for r in rows:
        od = dict(r)
        od["status"] = normalize_status(od["order_status"])
        if status_filter and od["status"] != status_filter:
            continue
        od["sla_badge"] = get_order_sla_badge(od)
        orders.append(od)
    conn.close()
    return jsonify({"orders": orders, "realtime_backend": broker.backend_name})


@oms_bp.route("/api/v1/oms/orders/<int:order_id>/transition", methods=["POST"])
@require_permission("orders:update_status", json_response=True)
def api_oms_transition(order_id: int):
    data = request.get_json(silent=True) or {}
    target = data.get("to_status", "")
    staff = get_current_staff()
    if normalize_status(target) == "cancelled" and not staff_has_permissions(staff, ["orders:cancel"]):
        return jsonify({"error": "Missing permission: orders:cancel"}), 403
    if normalize_status(target) == "refunded" and not staff_has_permissions(staff, ["payments:refund"]):
        return jsonify({"error": "Missing permission: payments:refund"}), 403

    conn = _db()
    ok, msg, payload = transition_order(
        conn,
        order_id,
        to_status=target,
        public_message=data.get("public_message", ""),
        courier_provider=data.get("courier_provider", ""),
        courier_tracking=data.get("courier_tracking", ""),
        estimated_delivery=data.get("estimated_delivery", ""),
        hold_reason=data.get("hold_reason", ""),
        payment_status=data.get("payment_status", ""),
        staff=staff,
    )
    conn.close()
    return jsonify({"ok": ok, "message": msg, "order": payload}), (200 if ok else 400)


@oms_bp.route("/api/v1/oms/orders/<int:order_id>/verify-payment", methods=["POST"])
@require_permission("payments:verify", json_response=True)
def api_oms_verify_payment(order_id: int):
    data = request.get_json(silent=True) or {}
    conn = _db()
    ok, msg = verify_order_payment(
        conn, order_id, data.get("decision", "approve"), data.get("reason", ""), staff=get_current_staff()
    )
    conn.close()
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@oms_bp.route("/api/v1/oms/orders/<int:order_id>/assign-packs", methods=["POST"])
@require_permission("orders:assign_packs", json_response=True)
def api_oms_assign_packs(order_id: int):
    data = request.get_json(silent=True) or {}
    codes = data.get("tag_codes") or []
    conn = _db()
    ok, msg, assigned = assign_packs_to_order(conn, order_id, codes, staff=get_current_staff())
    conn.close()
    return jsonify({"ok": ok, "message": msg, "assigned_packs": assigned}), (200 if ok else 400)


@oms_bp.route("/api/v1/oms/metrics")
@require_permission("orders:read", json_response=True)
def api_oms_metrics():
    conn = _db()
    rows = conn.execute("SELECT order_status, payment_status, total_pkr, created_at FROM website_orders").fetchall()
    conn.close()
    by_status: Dict[str, int] = {}
    sla_breaches = 0
    paid_revenue = 0
    for r in rows:
        st = normalize_status(r["order_status"])
        by_status[st] = by_status.get(st, 0) + 1
        if get_order_sla_badge(dict(r)):
            sla_breaches += 1
        if (r["payment_status"] or "").lower() == "paid":
            paid_revenue += r["total_pkr"] or 0
    return jsonify(
        {
            "total_orders": len(rows),
            "by_status": by_status,
            "sla_breaches": sla_breaches,
            "paid_revenue_pkr": paid_revenue,
            "realtime_backend": broker.backend_name,
        }
    )


@oms_bp.route("/api/v1/webhooks/courier/<provider>", methods=["POST"])
def api_courier_webhook(provider: str):
    """Courier webhook endpoint (secured with COURIER_WEBHOOK_SECRET header)."""
    expected_secret = (os.environ.get("COURIER_WEBHOOK_SECRET") or "").strip()
    provided_secret = (request.headers.get("X-Webhook-Secret") or "").strip()
    if not expected_secret or provided_secret != expected_secret:
        return jsonify({"error": "Invalid webhook secret"}), 401

    data = request.get_json(silent=True) or {}
    tracking_no = (data.get("tracking_number") or "").strip()
    event_status = normalize_status(data.get("status", ""))
    public_msg = (data.get("message") or "").strip()

    if not tracking_no or event_status not in ("out_for_delivery", "delivered", "returned"):
        return jsonify({"error": "Valid tracking_number and status (out_for_delivery|delivered|returned) required"}), 400

    conn = _db()
    order = conn.execute(
        "SELECT id, order_no FROM website_orders WHERE UPPER(courier_tracking) = UPPER(?)", (tracking_no,)
    ).fetchone()
    if not order:
        conn.close()
        return jsonify({"error": "Order not found for tracking number"}), 404

    ok, msg, payload = transition_order(
        conn,
        order["id"],
        to_status=event_status,
        public_message=public_msg or f"Courier ({provider}) update: {STATUS_LABELS[event_status]}",
        source=f"webhook:{provider}",
    )
    conn.close()
    return jsonify({"ok": ok, "message": msg, "order": payload}), (200 if ok else 400)
