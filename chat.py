"""
Realtime Anonymous Finder <-> Parent Chat, Live Parent & School SSE Feeds
for Back2Me Portal.

Solves Privacy Mode (hide_phone=1):
- Finders can message parents and share live GPS pins without ever seeing the
  parent's phone or WhatsApp number.
- Events fan out across Gunicorn workers via Redis Pub/Sub (realtime.broker).
"""

import secrets
import sqlite3
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from flask import (
    Blueprint,
    Response,
    abort,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    stream_with_context,
    url_for,
)

from realtime import broker

_get_db_fn: Optional[Callable[[], sqlite3.Connection]] = None
_base_css: str = ""
_format_wa_fn: Optional[Callable[[str], str]] = None
_send_telegram_fn: Optional[Callable[[sqlite3.Connection, str], None]] = None


def _db() -> sqlite3.Connection:
    assert _get_db_fn is not None, "chat.init_chat() must be called before use"
    return _get_db_fn()


def init_chat(
    get_db_fn: Callable[[], sqlite3.Connection],
    base_css: str,
    format_wa_fn: Callable[[str], str],
    send_telegram_fn: Callable[[sqlite3.Connection, str], None],
) -> None:
    global _get_db_fn, _base_css, _format_wa_fn, _send_telegram_fn
    _get_db_fn = get_db_fn
    _base_css = base_css
    _format_wa_fn = format_wa_fn
    _send_telegram_fn = send_telegram_fn

    conn = _db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS finder_chat_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_token TEXT UNIQUE NOT NULL,
            tag_code TEXT NOT NULL,
            finder_name TEXT DEFAULT 'Anonymous Finder',
            status TEXT NOT NULL DEFAULT 'open',
            last_lat REAL,
            last_lng REAL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS finder_chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            sender_role TEXT NOT NULL,
            sender_name TEXT DEFAULT '',
            body TEXT NOT NULL,
            lat REAL,
            lng REAL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (session_id) REFERENCES finder_chat_sessions(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chat_sess_tag ON finder_chat_sessions(tag_code, id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chat_msg_sess ON finder_chat_messages(session_id, id ASC)")
    conn.commit()
    conn.close()


def notify_tag_realtime(
    tag_row: sqlite3.Row,
    event_type: str,
    payload: Dict[str, Any],
) -> None:
    """Publish a realtime event to the tag's parent channel and (if partnered) school channel."""
    if tag_row["phone"] and _format_wa_fn:
        norm_wa = _format_wa_fn(tag_row["phone"])
        if norm_wa:
            broker.publish(f"parent:{norm_wa}", event_type, payload)
    if tag_row["school_name"]:
        school_key = tag_row["school_name"].strip().lower()
        if school_key:
            broker.publish(f"school:{school_key}", event_type, payload)


def _is_parent_for_tag(tag_row: sqlite3.Row) -> bool:
    if session.get(f"pin_ok_{tag_row['tag_code']}"):
        return True
    logged_wa = session.get("parent_phone_wa")
    if logged_wa and tag_row["phone"] and _format_wa_fn:
        return _format_wa_fn(tag_row["phone"]) == logged_wa
    return False


chat_bp = Blueprint("chat", __name__)


@chat_bp.route("/t/<tag_code>/start-chat", methods=["POST"])
def start_finder_chat(tag_code: str):
    conn = _db()
    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (tag_code,)).fetchone()
    if not tag or tag["status"] != "active":
        conn.close()
        abort(404, description="Active Back2Me tag not found.")

    finder_name = (request.form.get("finder_name") or "").strip() or "Anonymous Finder"
    initial_msg = (request.form.get("message") or "").strip()
    lat_raw = (request.form.get("lat") or "").strip()
    lng_raw = (request.form.get("lng") or "").strip()
    lat = float(lat_raw) if lat_raw else None
    lng = float(lng_raw) if lng_raw else None

    token = secrets.token_urlsafe(16)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        """
        INSERT INTO finder_chat_sessions
        (session_token, tag_code, finder_name, status, last_lat, last_lng, created_at, updated_at)
        VALUES (?, ?, ?, 'open', ?, ?, ?, ?)
        """,
        (token, tag_code, finder_name, lat, lng, now, now),
    )
    sess_id = cur.lastrowid

    if not initial_msg:
        if lat is not None and lng is not None:
            initial_msg = "Shared my live GPS location where I found your item."
        else:
            initial_msg = f"Assalam-o-Alaikum! I found your Back2Me item ({tag_code})."

    conn.execute(
        """
        INSERT INTO finder_chat_messages (session_id, sender_role, sender_name, body, lat, lng, created_at)
        VALUES (?, 'finder', ?, ?, ?, ?, ?)
        """,
        (sess_id, finder_name, initial_msg, lat, lng, now),
    )
    conn.commit()

    payload = {
        "session_token": token,
        "tag_code": tag_code,
        "child_nickname": tag["child_nickname"] or "",
        "finder_name": finder_name,
        "preview": initial_msg[:120],
        "lat": lat,
        "lng": lng,
        "created_at": now,
    }
    notify_tag_realtime(tag, "chat.started", payload)
    if _send_telegram_fn:
        _send_telegram_fn(conn, f"Live Finder Chat started for {tag_code} by {finder_name}: {initial_msg[:120]}")
    conn.close()

    if request.is_json or request.headers.get("Accept") == "application/json":
        return jsonify({"session_token": token, "chat_url": f"/chat/{token}"}), 201
    return redirect(url_for("chat.chat_room", session_token=token))


@chat_bp.route("/chat/<session_token>")
def chat_room(session_token: str):
    conn = _db()
    sess = conn.execute(
        "SELECT * FROM finder_chat_sessions WHERE session_token = ?", (session_token,)
    ).fetchone()
    if not sess:
        conn.close()
        abort(404, description="Chat session not found.")

    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (sess["tag_code"],)).fetchone()
    if not tag:
        conn.close()
        abort(404, description="Tag not found.")

    is_parent = _is_parent_for_tag(tag)
    messages = conn.execute(
        "SELECT * FROM finder_chat_messages WHERE session_id = ? ORDER BY id ASC", (sess["id"],)
    ).fetchall()
    conn.close()

    return render_template_string(
        """
        <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Private Live Chat ({{ sess['tag_code'] }}) - Back2Me</title>{{ base_css|safe }}
        <style>
          .chat-box { max-height: 420px; overflow-y: auto; background: #f4f7fb; border: 1.5px solid #dce6f5;
                      border-radius: 14px; padding: 12px; margin: 12px 0; display: flex; flex-direction: column; gap: 10px; }
          .bubble { max-width: 82%; padding: 10px 13px; border-radius: 14px; font-size: 13.5px; line-height: 1.45; }
          .b-finder { align-self: flex-start; background: #fff; border: 1px solid #d5dce6; color: #222; }
          .b-parent { align-self: flex-end; background: #1565c0; color: #fff; }
          .b-meta { font-size: 11px; opacity: 0.78; margin-bottom: 3px; }
          .live-pill { display:inline-flex; align-items:center; gap:6px; background:#e8f5e9; color:#2e7d32;
                       padding:3px 10px; border-radius:999px; font-size:11.5px; font-weight:700; }
        </style>
        </head><body>
        <div class="wrap"><div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
            <div>
              <h2 style="margin:0;color:#1565c0;">Private Live Chat &bull; {{ sess['tag_code'] }}</h2>
              <span style="font-size:12px;color:#556;">
                {% if is_parent %}Signed in as <b>Parent</b>{% else %}Anonymous <b>Finder</b> (Phone numbers stay private){% endif %}
              </span>
            </div>
            <span class="live-pill">&#9679; Live ({{ broker_backend }})</span>
          </div>

          {% if sess['status'] == 'resolved' %}
            <div class="ok" style="margin-top:10px;">This lost item conversation has been marked as <b>Recovered / Resolved</b>.</div>
          {% endif %}

          <div class="chat-box" id="chatBox">
            {% for m in messages %}
              <div class="bubble {% if m['sender_role']=='parent' %}b-parent{% else %}b-finder{% endif %}">
                <div class="b-meta"><b>{{ m['sender_name'] or m['sender_role']|title }}</b> &bull; {{ m['created_at'] }}</div>
                <div>{{ m['body'] }}</div>
                {% if m['lat'] is not none and m['lng'] is not none %}
                  <div style="margin-top:6px;">
                    <a href="https://maps.google.com/?q={{ m['lat'] }},{{ m['lng'] }}" target="_blank"
                       style="font-weight:700;color:{% if m['sender_role']=='parent' %}#ffeb3b{% else %}#1565c0{% endif %};">
                      Open Shared GPS Pin &rarr;
                    </a>
                  </div>
                {% endif %}
              </div>
            {% endfor %}
          </div>

          {% if sess['status'] == 'open' %}
          {% if not is_parent %}
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px;">
            <button type="button" class="spot-btn" style="width:auto;padding:5px 10px;" onclick="sendPayload({body:'I left the item at School Reception.'})">Left at Reception</button>
            <button type="button" class="spot-btn" style="width:auto;padding:5px 10px;" onclick="sendPayload({body:'I am waiting near the Main Gate.'})">At Main Gate</button>
            <button type="button" class="spot-btn" style="width:auto;padding:5px 10px;" onclick="sendPayload({body:'Item is safe with me. When can you pick it up?'})">Safe With Me</button>
          </div>
          {% endif %}
          <form id="chatForm" style="display:flex;flex-direction:column;gap:8px;">
            <textarea id="msgBody" rows="2" required placeholder="Type a live message..."></textarea>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button class="btn btn-call btn-sm" type="submit" style="flex:1;">Send Message</button>
              <button class="btn btn-loc btn-sm" type="button" onclick="shareGps()">Share GPS Pin</button>
              {% if is_parent %}
                <button class="btn btn-green btn-sm" type="button" onclick="resolveChat()">Mark Recovered</button>
              {% endif %}
            </div>
          </form>
          {% endif %}

          <p class="muted">
            {% if is_parent %}
              <a href="/manage/{{ sess['tag_code'] }}">&larr; Back to Tag Settings</a> &bull;
              <a href="/parent">All My Packs</a>
            {% else %}
              <a href="/t/{{ sess['tag_code'] }}">&larr; Back to Tag Page</a>
            {% endif %}
          </p>
        </div></div>

        <script>
          const token = {{ session_token|tojson }};
          const chatBox = document.getElementById("chatBox");
          chatBox.scrollTop = chatBox.scrollHeight;

          function appendBubble(m) {
            const div = document.createElement("div");
            div.className = "bubble " + (m.sender_role === "parent" ? "b-parent" : "b-finder");
            let html = '<div class="b-meta"><b>' + (m.sender_name || m.sender_role) + '</b> &bull; ' + m.created_at + '</div>';
            const bodyEl = document.createElement("div");
            bodyEl.textContent = m.body;
            div.innerHTML = html;
            div.appendChild(bodyEl);
            if (m.lat !== null && m.lat !== undefined && m.lng !== null && m.lng !== undefined) {
              const loc = document.createElement("div");
              loc.style.marginTop = "6px";
              const a = document.createElement("a");
              a.href = "https://maps.google.com/?q=" + m.lat + "," + m.lng;
              a.target = "_blank";
              a.style.fontWeight = "700";
              a.style.color = m.sender_role === "parent" ? "#ffeb3b" : "#1565c0";
              a.textContent = "Open Shared GPS Pin ->";
              loc.appendChild(a);
              div.appendChild(loc);
            }
            chatBox.appendChild(div);
            chatBox.scrollTop = chatBox.scrollHeight;
          }

          const es = new EventSource("/sse/chat/" + encodeURIComponent(token));
          es.addEventListener("chat.message", (e) => {
            const payload = JSON.parse(e.data).payload;
            appendBubble(payload);
          });
          es.addEventListener("chat.resolved", () => { location.reload(); });

          async function sendPayload(payload) {
            const res = await fetch("/api/v1/chat/" + encodeURIComponent(token) + "/messages", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload)
            });
            if (!res.ok) {
              alert("Could not send message.");
            }
          }

          const form = document.getElementById("chatForm");
          if (form) {
            form.addEventListener("submit", async (e) => {
              e.preventDefault();
              const input = document.getElementById("msgBody");
              const text = input.value.trim();
              if (!text) return;
              input.value = "";
              await sendPayload({ body: text });
            });
          }

          function shareGps() {
            if (!navigator.geolocation) { alert("Geolocation not supported."); return; }
            navigator.geolocation.getCurrentPosition(async (pos) => {
              await sendPayload({
                body: "Shared my live GPS location.",
                lat: Number(pos.coords.latitude.toFixed(6)),
                lng: Number(pos.coords.longitude.toFixed(6))
              });
            }, () => alert("Could not get GPS location."));
          }

          async function resolveChat() {
            const res = await fetch("/api/v1/chat/" + encodeURIComponent(token) + "/resolve", { method: "POST" });
            if (res.ok) location.reload();
          }
        </script>
        </body></html>
        """,
        base_css=_base_css,
        sess=sess,
        session_token=session_token,
        is_parent=is_parent,
        messages=messages,
        broker_backend=broker.backend_name,
    )


@chat_bp.route("/api/v1/chat/<session_token>/messages", methods=["GET", "POST"])
def api_chat_messages(session_token: str):
    conn = _db()
    sess = conn.execute(
        "SELECT * FROM finder_chat_sessions WHERE session_token = ?", (session_token,)
    ).fetchone()
    if not sess:
        conn.close()
        return jsonify({"error": "Chat session not found"}), 404

    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (sess["tag_code"],)).fetchone()
    if not tag:
        conn.close()
        return jsonify({"error": "Tag not found"}), 404

    if request.method == "GET":
        msgs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM finder_chat_messages WHERE session_id = ? ORDER BY id ASC", (sess["id"],)
            ).fetchall()
        ]
        conn.close()
        return jsonify({"session": dict(sess), "messages": msgs})

    if sess["status"] != "open":
        conn.close()
        return jsonify({"error": "Chat session is already resolved"}), 400

    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    lat = data.get("lat")
    lng = data.get("lng")
    if not body and (lat is None or lng is None):
        conn.close()
        return jsonify({"error": "Message body or GPS coordinates required"}), 400
    if not body:
        body = "Shared live GPS location."

    is_parent = _is_parent_for_tag(tag)
    sender_role = "parent" if is_parent else "finder"
    sender_name = (tag["parent_name"] or "Parent") if is_parent else (sess["finder_name"] or "Anonymous Finder")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cur = conn.execute(
        """
        INSERT INTO finder_chat_messages (session_id, sender_role, sender_name, body, lat, lng, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (sess["id"], sender_role, sender_name, body, lat, lng, now),
    )
    msg_id = cur.lastrowid
    if lat is not None and lng is not None:
        conn.execute(
            "UPDATE finder_chat_sessions SET last_lat = ?, last_lng = ?, updated_at = ? WHERE id = ?",
            (lat, lng, now, sess["id"]),
        )
    else:
        conn.execute("UPDATE finder_chat_sessions SET updated_at = ? WHERE id = ?", (now, sess["id"]))
    conn.commit()
    conn.close()

    payload = {
        "id": msg_id,
        "session_token": session_token,
        "tag_code": sess["tag_code"],
        "sender_role": sender_role,
        "sender_name": sender_name,
        "body": body,
        "lat": lat,
        "lng": lng,
        "created_at": now,
    }
    broker.publish(f"chat:{session_token}", "chat.message", payload)
    if sender_role == "finder":
        notify_tag_realtime(tag, "chat.message", payload)
    return jsonify({"message": payload}), 201


@chat_bp.route("/api/v1/chat/<session_token>/resolve", methods=["POST"])
def api_resolve_chat(session_token: str):
    conn = _db()
    sess = conn.execute(
        "SELECT * FROM finder_chat_sessions WHERE session_token = ?", (session_token,)
    ).fetchone()
    if not sess:
        conn.close()
        return jsonify({"error": "Chat session not found"}), 404

    tag = conn.execute("SELECT * FROM tags WHERE tag_code = ?", (sess["tag_code"],)).fetchone()
    if not tag or not _is_parent_for_tag(tag):
        conn.close()
        return jsonify({"error": "Only the tag owner can resolve this chat"}), 403

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE finder_chat_sessions SET status = 'resolved', updated_at = ? WHERE id = ?", (now, sess["id"]))
    conn.commit()
    conn.close()

    broker.publish(f"chat:{session_token}", "chat.resolved", {"session_token": session_token, "tag_code": sess["tag_code"]})
    return jsonify({"ok": True, "status": "resolved"})


# ---------------------------------------------------------------------------
# SSE Streams: Anonymous Chat, Parent Live Feed, School Live Feed
# ---------------------------------------------------------------------------
@chat_bp.route("/sse/chat/<session_token>")
def sse_chat(session_token: str):
    return Response(
        stream_with_context(broker.subscribe(f"chat:{session_token}")),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@chat_bp.route("/sse/parent")
def sse_parent():
    logged_wa = session.get("parent_phone_wa")
    if not logged_wa:
        return jsonify({"error": "Parent authentication required"}), 401
    return Response(
        stream_with_context(broker.subscribe(f"parent:{logged_wa}")),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@chat_bp.route("/sse/school")
def sse_school():
    school_id = session.get("school_id")
    if not school_id:
        return jsonify({"error": "School authentication required"}), 401
    conn = _db()
    school = conn.execute("SELECT school_name FROM schools WHERE id = ?", (school_id,)).fetchone()
    conn.close()
    if not school:
        return jsonify({"error": "School not found"}), 404
    school_key = school["school_name"].strip().lower()
    return Response(
        stream_with_context(broker.subscribe(f"school:{school_key}")),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
