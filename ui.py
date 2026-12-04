"""
Unified Modern UI Design System & Ops Shell for Back2Me Portal.
"""

from typing import Any, Dict, Optional

OPS_CSS = """
<style>
  :root {
    --b2m-blue: #1565c0;
    --b2m-navy: #0a2540;
    --b2m-navy-2: #103254;
    --b2m-sky: #e3f2fd;
    --b2m-yellow: #ffca28;
    --b2m-pink: #ec407a;
    --b2m-green: #16a34a;
    --b2m-red: #dc2626;
    --b2m-amber: #d97706;
    --b2m-bg: #f1f5f9;
    --b2m-card: #ffffff;
    --b2m-border: #e2e8f0;
    --b2m-text: #0f172a;
    --b2m-muted: #64748b;
  }
  * { box-sizing: border-box; font-family: 'Segoe UI', system-ui, -apple-system, sans-serif; }
  body { margin: 0; background: var(--b2m-bg); color: var(--b2m-text); -webkit-font-smoothing: antialiased; }
  a { color: var(--b2m-blue); }

  /* Ops App Shell */
  .ops-shell { display: flex; min-height: 100vh; }
  .ops-sidebar {
    width: 248px; background: var(--b2m-navy); color: #e2e8f0; display: flex; flex-direction: column;
    padding: 20px 14px; position: sticky; top: 0; height: 100vh; flex-shrink: 0;
  }
  .ops-brand {
    display: flex; align-items: center; gap: 10px; padding: 4px 10px 18px;
    border-bottom: 1px solid rgba(255,255,255,0.1); text-decoration: none; color: #fff;
  }
  .ops-brand-mark {
    width: 34px; height: 34px; border-radius: 10px; background: linear-gradient(135deg, #29b6f6, #1565c0);
    display: flex; align-items: center; justify-content: center; font-weight: 900; font-size: 16px; color: #fff;
    box-shadow: 0 4px 12px rgba(21,101,192,0.4);
  }
  .ops-brand-text { font-size: 19px; font-weight: 900; letter-spacing: 0.3px; }
  .ops-brand-text span { color: var(--b2m-yellow); }
  .ops-nav { display: flex; flex-direction: column; gap: 4px; margin-top: 16px; flex: 1; }
  .ops-nav-label {
    font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.8px;
    color: #94a3b8; padding: 10px 12px 4px;
  }
  .ops-nav a {
    display: flex; align-items: center; gap: 10px; padding: 10px 12px; border-radius: 10px;
    color: #cbd5e1; text-decoration: none; font-size: 13.5px; font-weight: 600; transition: 0.15s;
  }
  .ops-nav a:hover { background: rgba(255,255,255,0.08); color: #fff; }
  .ops-nav a.active { background: var(--b2m-blue); color: #fff; box-shadow: 0 4px 12px rgba(21,101,192,0.35); }
  .ops-user-card {
    margin-top: auto; background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.1);
    border-radius: 12px; padding: 12px; font-size: 12px;
  }
  .ops-user-name { font-weight: 700; color: #fff; font-size: 13px; }
  .ops-user-role {
    display: inline-block; margin-top: 4px; background: rgba(255,202,40,0.2); color: var(--b2m-yellow);
    padding: 2px 8px; border-radius: 999px; font-size: 10.5px; font-weight: 700; text-transform: uppercase;
  }
  .ops-main { flex: 1; min-width: 0; padding: 24px 28px 48px; }

  @media (max-width: 900px) {
    .ops-shell { flex-direction: column; }
    .ops-sidebar { width: 100%; height: auto; position: static; padding: 14px; }
    .ops-nav { flex-direction: row; flex-wrap: wrap; margin-top: 10px; }
    .ops-nav-label { display: none; }
    .ops-user-card { display: none; }
    .ops-main { padding: 16px; }
  }

  /* Header & Live Pill */
  .ops-header {
    display: flex; justify-content: space-between; align-items: flex-start;
    flex-wrap: wrap; gap: 12px; margin-bottom: 20px;
  }
  .ops-title { margin: 0; font-size: 24px; font-weight: 800; color: var(--b2m-navy); }
  .ops-sub { margin: 4px 0 0; font-size: 13px; color: var(--b2m-muted); }
  .live-pill {
    display: inline-flex; align-items: center; gap: 7px; background: #dcfce7; color: #166534;
    padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 700; border: 1px solid #bbf7d0;
  }
  .live-dot {
    width: 8px; height: 8px; border-radius: 50%; background: #16a34a;
    box-shadow: 0 0 0 0 rgba(22,163,74,0.7); animation: b2m-pulse 2s infinite;
  }
  @keyframes b2m-pulse {
    0% { box-shadow: 0 0 0 0 rgba(22,163,74,0.65); }
    70% { box-shadow: 0 0 0 8px rgba(22,163,74,0); }
    100% { box-shadow: 0 0 0 0 rgba(22,163,74,0); }
  }

  /* KPI Grid & Cards */
  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); gap: 14px; margin-bottom: 20px; }
  .kpi-card {
    background: var(--b2m-card); border: 1px solid var(--b2m-border); border-radius: 14px;
    padding: 16px; box-shadow: 0 1px 3px rgba(15,23,42,0.04);
  }
  .kpi-num { font-size: 26px; font-weight: 800; color: var(--b2m-navy); line-height: 1.1; }
  .kpi-lbl { font-size: 12px; font-weight: 600; color: var(--b2m-muted); margin-top: 5px; }
  .kpi-accent-blue { border-top: 3px solid var(--b2m-blue); }
  .kpi-accent-amber { border-top: 3px solid var(--b2m-amber); }
  .kpi-accent-green { border-top: 3px solid var(--b2m-green); }
  .kpi-accent-pink { border-top: 3px solid var(--b2m-pink); }
  .kpi-accent-red { border-top: 3px solid var(--b2m-red); }

  .panel {
    background: var(--b2m-card); border: 1px solid var(--b2m-border); border-radius: 16px;
    padding: 20px; box-shadow: 0 2px 8px rgba(15,23,42,0.04); margin-bottom: 18px;
  }
  .panel-title { margin: 0 0 12px; font-size: 15.5px; font-weight: 800; color: var(--b2m-navy); }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
  @media (max-width: 820px) { .grid-2 { grid-template-columns: 1fr; } }

  /* Tabs, Inputs & Buttons */
  .ops-tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }
  .ops-tab {
    text-decoration: none; padding: 7px 13px; border-radius: 999px; font-size: 12.5px; font-weight: 700;
    background: #fff; color: #334155; border: 1px solid var(--b2m-border); transition: 0.15s;
  }
  .ops-tab:hover { border-color: var(--b2m-blue); color: var(--b2m-blue); }
  .ops-tab.active { background: var(--b2m-blue); color: #fff; border-color: var(--b2m-blue); }

  label { display: block; font-weight: 600; font-size: 12.5px; margin: 10px 0 4px; color: #334155; }
  input, select, textarea {
    width: 100%; padding: 9px 12px; border: 1.5px solid #cbd5e1; border-radius: 10px;
    font-size: 13.5px; outline: none; background: #fff; color: var(--b2m-text);
  }
  input:focus, select:focus, textarea:focus { border-color: var(--b2m-blue); box-shadow: 0 0 0 3px rgba(21,101,192,0.12); }

  .btn {
    display: inline-flex; align-items: center; justify-content: center; gap: 6px;
    text-decoration: none; padding: 10px 15px; border-radius: 10px; font-weight: 700;
    font-size: 13.5px; border: none; cursor: pointer; transition: 0.15s;
  }
  .btn:hover { filter: brightness(0.96); transform: translateY(-1px); }
  .btn-block { width: 100%; }
  .btn-sm { padding: 7px 12px; font-size: 12.5px; }
  .btn-primary { background: var(--b2m-blue); color: #fff; }
  .btn-green { background: var(--b2m-green); color: #fff; }
  .btn-wa { background: #25D366; color: #fff; }
  .btn-amber { background: var(--b2m-yellow); color: #111; }
  .btn-danger { background: var(--b2m-red); color: #fff; }
  .btn-dark { background: var(--b2m-navy); color: #fff; }
  .btn-outline { background: #fff; color: var(--b2m-navy); border: 1.5px solid #cbd5e1; }

  /* Tables & Badges */
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 11px 10px; border-bottom: 1px solid var(--b2m-border); text-align: left; vertical-align: middle; }
  th { background: #f8fafc; color: #475569; font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.5px; white-space: nowrap; }
  tr:hover td { background: #f8fafc; }

  .badge {
    display: inline-block; padding: 3px 9px; border-radius: 999px;
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.3px;
  }
  .b-blue { background: #dbeafe; color: #1d4ed8; }
  .b-green { background: #dcfce7; color: #15803d; }
  .b-amber { background: #fef3c7; color: #b45309; }
  .b-red { background: #fee2e2; color: #b91c1c; }
  .b-purple { background: #f3e8ff; color: #7e22ce; }
  .b-slate { background: #e2e8f0; color: #334155; }

  .alert-ok { background: #dcfce7; color: #166534; border: 1px solid #bbf7d0; padding: 11px 14px; border-radius: 12px; margin-bottom: 14px; font-size: 13.5px; font-weight: 600; }
  .alert-err { background: #fee2e2; color: #991b1b; border: 1px solid #fecaca; padding: 11px 14px; border-radius: 12px; margin-bottom: 14px; font-size: 13.5px; font-weight: 600; }

  /* Stepper & Timeline */
  .stepper { display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; margin: 14px 0; }
  .step-node {
    text-align: center; padding: 9px 6px; border-radius: 10px; font-size: 12px; font-weight: 700;
    background: #f1f5f9; color: #64748b; border: 1px solid var(--b2m-border);
  }
  .step-node.done { background: #dcfce7; color: #166534; border-color: #86efac; }
  .step-node.current { background: #dbeafe; color: #1d4ed8; border-color: #93c5fd; }

  .v-timeline { position: relative; padding-left: 20px; }
  .v-timeline::before {
    content: ''; position: absolute; left: 6px; top: 6px; bottom: 6px; width: 2px; background: #cbd5e1;
  }
  .v-item { position: relative; padding: 0 0 14px 12px; font-size: 13px; }
  .v-item::before {
    content: ''; position: absolute; left: -18px; top: 4px; width: 10px; height: 10px;
    border-radius: 50%; background: var(--b2m-blue); border: 2px solid #fff; box-shadow: 0 0 0 2px #bfdbfe;
  }

  /* Toast */
  #liveToast {
    display: none; position: fixed; bottom: 20px; right: 20px; background: var(--b2m-navy); color: #fff;
    padding: 13px 18px; border-radius: 14px; box-shadow: 0 12px 30px rgba(15,23,42,0.3);
    z-index: 9999; font-size: 13px; border-left: 4px solid var(--b2m-yellow);
  }
</style>
"""


def status_badge_class(status: str) -> str:
    s = (status or "").lower()
    if s in ("delivered", "approved", "active", "settled"):
        return "b-green"
    if s in ("confirmed", "packing", "ready_to_ship", "dispatched", "out_for_delivery", "paid"):
        return "b-blue"
    if s in ("pending", "payment_review"):
        return "b-amber"
    if s in ("on_hold", "cancelled", "returned", "refunded", "rejected", "disabled"):
        return "b-red"
    return "b-slate"


def render_ops_sidebar(staff: Dict[str, Any], active_nav: str) -> str:
    perms = staff.get("permissions", set())
    roles = staff.get("roles", [])
    role_label = ", ".join(r.replace("_", " ") for r in roles)
    links = []
    links.append(f'<div class="ops-nav-label">Operations</div>')
    if "orders:read" in perms:
        cls = "active" if active_nav == "orders" else ""
        links.append(f'<a class="{cls}" href="/ops/orders">&#128230; Order Queue</a>')
    if "audit:read" in perms:
        cls = "active" if active_nav == "audit" else ""
        links.append(f'<a class="{cls}" href="/ops/audit">&#128220; Audit Trail</a>')
    if "rbac:manage_staff" in perms or "super_admin" in roles:
        links.append(f'<div class="ops-nav-label">Administration</div>')
    if "rbac:manage_staff" in perms:
        cls = "active" if active_nav == "staff" else ""
        links.append(f'<a class="{cls}" href="/ops/staff">&#128101; Staff &amp; RBAC</a>')
    if "super_admin" in roles:
        links.append(f'<a href="/admin">&#127912; Admin &amp; PDF Studio</a>')
    links.append(f'<div class="ops-nav-label">Portals</div>')
    links.append(f'<a href="/track" target="_blank">&#128666; Live Tracker</a>')
    links.append(f'<a href="/school" target="_blank">&#127979; School Desk</a>')
    links.append(f'<a href="/" target="_blank">&#127978; Storefront</a>')
    links.append(f'<a href="/ops/logout" style="color:#fca5a5;">&#128682; Sign Out</a>')

    return f"""
    <aside class="ops-sidebar">
      <a class="ops-brand" href="/ops/orders">
        <div class="ops-brand-mark">B2</div>
        <div class="ops-brand-text">Back<span>2</span>Me <span style="font-size:11px;font-weight:700;color:#94a3b8;">OPS</span></div>
      </a>
      <nav class="ops-nav">
        {''.join(links)}
      </nav>
      <div class="ops-user-card">
        <div class="ops-user-name">{staff.get('full_name', 'Staff')}</div>
        <div style="color:#94a3b8;font-size:11px;word-break:break-all;">{staff.get('email', '')}</div>
        <span class="ops-user-role">{role_label}</span>
      </div>
    </aside>
    """
