from datetime import timedelta, timezone as dt_timezone
import json
from django.db import connections
from django.utils import timezone

from core.models import OrderActivityLog
from core.services.hostinger_utils import SchemaSafeRow
from core.services.order_detail_service import IST_TZ, format_ist_str, to_ist_datetime
from core.services.product_detail_service import _to_float, _to_int

PAYOUT_WINDOW_DAYS = 21


def _get_table_columns(conn, table_name):
    try:
        with conn.cursor() as cur:
            if getattr(conn, "vendor", "") == "sqlite":
                cur.execute(f"PRAGMA table_info({table_name})")
                return {str(r[1]) for r in cur.fetchall() if len(r) > 1 and r[1]}
            cur.execute(f"SHOW COLUMNS FROM {table_name}")
            return {str(r[0]) for r in cur.fetchall() if r and r[0]}
    except Exception:
        return set()


def _fetch_all_safe(conn, sql, params=None):
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or [])
            cols = [c[0] for c in (cur.description or [])]
            return [SchemaSafeRow(dict(zip(cols, row))) for row in cur.fetchall()]
    except Exception:
        return []


def compute_payout_window_metrics(row, now_dt=None):
    """
    Compute live 21-day seller payout window metrics matching ApniFactoryBackend SellerSettlement:
      - Timer starts at dispatched_at (or fulfilment/tracking dispatch timestamp)
      - Payout matures at dispatched_at + 21 days
      - Active return holds pause release and show remaining/hold day progress
    """
    st_status = str(row.get("settlement_status") or "pending").strip().lower()
    net_payable = _to_float(row.get("net_seller_payable"), 0.0)
    par = row.get("payable_after_returns")
    approved_ded = _to_float(row.get("approved_return_deduction"), 0.0)
    disputed_hold = _to_float(row.get("disputed_hold_amount"), 0.0)
    effective_payable = (
        max(0.0, round(_to_float(par, 0.0), 2))
        if par is not None and par != ""
        else max(0.0, round(net_payable - approved_ded - disputed_hold, 2))
    )

    has_active_return = str(row.get("has_active_return") or "0").strip().lower() in ("1", "true", "yes")
    raw_dispatched = row.get("dispatched_at") or row.get("fulfilment_dispatched_at") or row.get("track_dispatched_at")
    dispatch_dt = to_ist_datetime(raw_dispatched)
    raw_due = row.get("payout_due_at") or row.get("hold_until")
    due_dt = to_ist_datetime(raw_due)
    if dispatch_dt and not due_dt:
        due_dt = dispatch_dt + timedelta(days=PAYOUT_WINDOW_DAYS)

    now_ist = to_ist_datetime(now_dt) if now_dt else timezone.now().astimezone(IST_TZ)

    if st_status == "completed":
        return {
            "window_days": PAYOUT_WINDOW_DAYS,
            "is_dispatched": bool(dispatch_dt),
            "dispatched_at_dt": dispatch_dt,
            "payout_due_at_dt": due_dt,
            "dispatched_at_ist": format_ist_str(dispatch_dt) if dispatch_dt else "-",
            "payout_due_at_ist": format_ist_str(due_dt, "%d %b %Y") if due_dt else "-",
            "days_elapsed": PAYOUT_WINDOW_DAYS,
            "days_remaining": 0,
            "progress_percent": 100,
            "is_matured": True,
            "window_stage": "paid_out",
            "badge": "success",
            "status_label": "Paid Out",
            "effective_payable": effective_payable,
            "has_active_return": has_active_return,
        }

    if st_status == "cancelled":
        return {
            "window_days": PAYOUT_WINDOW_DAYS,
            "is_dispatched": bool(dispatch_dt),
            "dispatched_at_dt": dispatch_dt,
            "payout_due_at_dt": due_dt,
            "dispatched_at_ist": format_ist_str(dispatch_dt) if dispatch_dt else "-",
            "payout_due_at_ist": format_ist_str(due_dt, "%d %b %Y") if due_dt else "-",
            "days_elapsed": 0,
            "days_remaining": 0,
            "progress_percent": 0,
            "is_matured": False,
            "window_stage": "cancelled",
            "badge": "secondary",
            "status_label": "Cancelled",
            "effective_payable": 0.0,
            "has_active_return": has_active_return,
        }

    if not dispatch_dt:
        return {
            "window_days": PAYOUT_WINDOW_DAYS,
            "is_dispatched": False,
            "dispatched_at_dt": None,
            "payout_due_at_dt": due_dt,
            "dispatched_at_ist": "Awaiting Dispatch",
            "payout_due_at_ist": "Starts on Dispatch",
            "days_elapsed": 0,
            "days_remaining": PAYOUT_WINDOW_DAYS,
            "progress_percent": 0,
            "is_matured": False,
            "window_stage": "awaiting_dispatch",
            "badge": "secondary",
            "status_label": "Awaiting Dispatch",
            "effective_payable": effective_payable,
            "has_active_return": has_active_return,
        }

    delta_days = max(0, (now_ist - dispatch_dt).days)
    days_elapsed = min(PAYOUT_WINDOW_DAYS, delta_days)
    days_remaining = max(0, PAYOUT_WINDOW_DAYS - days_elapsed)
    is_matured = (now_ist >= due_dt if due_dt else days_elapsed >= PAYOUT_WINDOW_DAYS) or st_status in ("eligible", "processing")
    progress_percent = int(min(100, max(0, round((days_elapsed / float(PAYOUT_WINDOW_DAYS)) * 100))))

    if has_active_return or disputed_hold > 0:
        stage = "return_hold"
        badge = "danger"
        label = f"Return Hold (Day {days_elapsed}/{PAYOUT_WINDOW_DAYS})"
    elif is_matured:
        stage = "ready_21"
        badge = "success"
        label = "Matured — Ready for Payout" if st_status != "processing" else "Processing Payout"
    else:
        stage = "in_window"
        badge = "warning"
        label = f"Day {days_elapsed} of {PAYOUT_WINDOW_DAYS} ({days_remaining}d left)"

    return {
        "window_days": PAYOUT_WINDOW_DAYS,
        "is_dispatched": True,
        "dispatched_at_dt": dispatch_dt,
        "payout_due_at_dt": due_dt,
        "dispatched_at_ist": format_ist_str(dispatch_dt),
        "payout_due_at_ist": format_ist_str(due_dt, "%d %b %Y") if due_dt else "-",
        "days_elapsed": days_elapsed,
        "days_remaining": days_remaining,
        "progress_percent": progress_percent,
        "is_matured": is_matured,
        "window_stage": stage,
        "badge": badge,
        "status_label": label,
        "effective_payable": effective_payable,
        "has_active_return": has_active_return,
    }


def _load_bank_summary(bank_json, bank_row):
    if bank_json:
        try:
            data = json.loads(bank_json) if isinstance(bank_json, str) else bank_json
            if isinstance(data, dict) and (data.get("accountno") or data.get("bankname")):
                return data
        except Exception:
            pass
    if bank_row:
        return {
            "bankname": bank_row.get("bankname") or "",
            "accountholder": bank_row.get("accountholder") or "",
            "accountno": bank_row.get("accountno") or "",
            "ifsc": bank_row.get("ifsc") or "",
        }
    return {}


def fetch_settlements_with_21d_window(search="", window_stage="", settlement_status="", seller_user_id=None, company_id=None, now_dt=None):
    """Fetch seller settlements with live 21-day countdown metrics & summary KPIs."""
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "seller_settlements")
    summary = {
        "total_count": 0,
        "awaiting_dispatch_count": 0,
        "awaiting_dispatch_amount": 0.0,
        "in_window_count": 0,
        "in_window_amount": 0.0,
        "ready_21_count": 0,
        "ready_21_amount": 0.0,
        "return_hold_count": 0,
        "return_hold_amount": 0.0,
        "paid_out_count": 0,
        "paid_out_amount": 0.0,
        "total_gross": 0.0,
        "total_commission": 0.0,
        "total_net_payable": 0.0,
        "next_payout_date_ist": "Dispatch to Start",
    }
    if not cols:
        return ([], summary)

    where = []
    params = []
    if seller_user_id:
        where.append("s.seller_user_id = %s")
        params.append(int(seller_user_id))
    if company_id:
        where.append("s.company_id = %s")
        params.append(int(company_id))

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    sql = f"""
        SELECT s.*,
               o.orderno AS order_no,
               o.grandtotal AS order_grandtotal,
               o.created_at AS order_created_at,
               c.name AS company_name,
               u.name AS seller_name,
               u.email AS seller_email
        FROM seller_settlements s
        LEFT JOIN orders o ON o.id = s.order_id
        LEFT JOIN companies c ON c.id = s.company_id
        LEFT JOIN users u ON u.id = s.seller_user_id
        {where_sql}
        ORDER BY s.id DESC
    """
    raw_rows = _fetch_all_safe(conn, sql, params)

    order_ids = [_to_int(r.get("order_id"), 0) for r in raw_rows if _to_int(r.get("order_id"), 0) > 0]
    seller_ids = list({_to_int(r.get("seller_user_id"), 0) for r in raw_rows if _to_int(r.get("seller_user_id"), 0) > 0})

    fulfilment_dispatch_map = {}
    track_dispatch_map = {}
    bank_map = {}

    if order_ids:
        ph = ", ".join(["%s"] * len(order_ids))
        for r in _fetch_all_safe(conn, f"SELECT order_id, dispatched_at, seller_invoice_no, lr_number FROM seller_fulfilments WHERE order_id IN ({ph}) ORDER BY id DESC", order_ids):
            oid = _to_int(r.get("order_id"), 0)
            if oid and oid not in fulfilment_dispatch_map:
                fulfilment_dispatch_map[oid] = r
        for r in _fetch_all_safe(conn, f"SELECT order_id, created_at, invoiceno, lrno FROM order_tracks WHERE order_id IN ({ph}) ORDER BY id ASC", order_ids):
            oid = _to_int(r.get("order_id"), 0)
            if oid and oid not in track_dispatch_map:
                track_dispatch_map[oid] = r

    if seller_ids:
        ph = ", ".join(["%s"] * len(seller_ids))
        for r in _fetch_all_safe(conn, f"SELECT * FROM bank_details WHERE user_id IN ({ph}) ORDER BY isprimary DESC, id DESC", seller_ids):
            uid = _to_int(r.get("user_id"), 0)
            if uid and uid not in bank_map:
                bank_map[uid] = r

    enriched = []
    earliest_due_dt = None

    for r in raw_rows:
        oid = _to_int(r.get("order_id"), 0)
        uid = _to_int(r.get("seller_user_id"), 0)
        fulf = fulfilment_dispatch_map.get(oid)
        trk = track_dispatch_map.get(oid)
        combined = dict(r._data)
        combined["fulfilment_dispatched_at"] = fulf.get("dispatched_at") if fulf else None
        combined["track_dispatched_at"] = trk.get("created_at") if trk else None
        metrics = compute_payout_window_metrics(combined, now_dt=now_dt)

        gross = _to_float(r.get("gross_order_amount"), 0.0)
        comm = _to_float(r.get("commission_amount"), 0.0)
        comm_gst = _to_float(r.get("commission_gst_amount"), 0.0)
        tcs = _to_float(r.get("tcs_amount"), 0.0)
        payable = metrics["effective_payable"]

        summary["total_count"] += 1
        if metrics["window_stage"] != "cancelled":
            summary["total_gross"] += gross
            summary["total_commission"] += comm
            summary["total_net_payable"] += payable

        stage = metrics["window_stage"]
        if stage == "awaiting_dispatch":
            summary["awaiting_dispatch_count"] += 1
            summary["awaiting_dispatch_amount"] += payable
        elif stage == "in_window":
            summary["in_window_count"] += 1
            summary["in_window_amount"] += payable
            if metrics["payout_due_at_dt"] and (earliest_due_dt is None or metrics["payout_due_at_dt"] < earliest_due_dt):
                earliest_due_dt = metrics["payout_due_at_dt"]
        elif stage == "ready_21":
            summary["ready_21_count"] += 1
            summary["ready_21_amount"] += payable
            if metrics["payout_due_at_dt"] and (earliest_due_dt is None or metrics["payout_due_at_dt"] < earliest_due_dt):
                earliest_due_dt = metrics["payout_due_at_dt"]
        elif stage == "return_hold":
            summary["return_hold_count"] += 1
            summary["return_hold_amount"] += payable
        elif stage == "paid_out":
            summary["paid_out_count"] += 1
            summary["paid_out_amount"] += payable

        bank_info = _load_bank_summary(r.get("bank_snapshot_json"), bank_map.get(uid))
        enriched.append({
            "id": _to_int(r.get("id"), 0),
            "settlement_ref": r.get("settlement_ref") or f"SETTLE-{r.get('id')}",
            "order_id": oid,
            "order_no": r.get("order_no") or f"#{oid}",
            "company_id": _to_int(r.get("company_id"), 0),
            "company_name": r.get("company_name") or r.get("seller_name") or f"Seller #{uid}",
            "seller_user_id": uid,
            "seller_invoice_no": r.get("seller_invoice_no") or (fulf.get("seller_invoice_no") if fulf else None) or (trk.get("invoiceno") if trk else None) or "-",
            "commission_invoice_no": r.get("commission_invoice_no") or "-",
            "lr_number": (fulf.get("lr_number") if fulf else None) or (trk.get("lrno") if trk else None) or "-",
            "gross_order_amount": gross,
            "commission_amount": comm,
            "commission_gst_amount": comm_gst,
            "tcs_amount": tcs,
            "approved_return_deduction": _to_float(r.get("approved_return_deduction"), 0.0),
            "disputed_hold_amount": _to_float(r.get("disputed_hold_amount"), 0.0),
            "net_seller_payable": _to_float(r.get("net_seller_payable"), 0.0),
            "effective_payable": payable,
            "settlement_status": str(r.get("settlement_status") or "pending").strip().lower(),
            "payout_reference": r.get("payout_reference") or "",
            "payout_mode": r.get("payout_mode") or "",
            "notes": r.get("notes") or "",
            "bank_info": bank_info,
            "processed_at_ist": format_ist_str(r.get("processed_at")) if r.get("processed_at") else "-",
            **metrics,
        })

    if earliest_due_dt:
        summary["next_payout_date_ist"] = format_ist_str(earliest_due_dt, "%d %b %Y")
    elif summary["ready_21_count"] > 0:
        summary["next_payout_date_ist"] = "Ready Now"

    q = str(search or "").strip().lower()
    st_filter = str(settlement_status or "").strip().lower()
    stage_filter = str(window_stage or "").strip().lower()

    filtered = []
    for item in enriched:
        if q:
            haystack = " ".join([
                str(item["settlement_ref"]),
                str(item["order_no"]),
                str(item["company_name"]),
                str(item["seller_invoice_no"]),
                str(item["commission_invoice_no"]),
                str(item["payout_reference"]),
            ]).lower()
            if q not in haystack:
                continue
        if st_filter and item["settlement_status"] != st_filter:
            continue
        if stage_filter and item["window_stage"] != stage_filter:
            continue
        filtered.append(item)

    return (filtered, summary)


def sync_21day_eligibility_crm(now_dt=None):
    """
    Backfill missing dispatch anchors from fulfilment/tracking records and promote matured
    (>= 21 days & undisputed) pending/on_hold settlements to 'eligible'.
    """
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "seller_settlements")
    if not cols:
        return 0

    rows, _ = fetch_settlements_with_21d_window(now_dt=now_dt)
    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")
    promoted = 0

    with conn.cursor() as cur:
        for item in rows:
            sid = item["id"]
            if item["settlement_status"] in ("pending", "on_hold") and item["is_dispatched"]:
                updates = {}
                if "dispatched_at" in cols and item["dispatched_at_dt"]:
                    d_utc = item["dispatched_at_dt"].astimezone(dt_timezone.utc) if timezone.is_aware(item["dispatched_at_dt"]) else item["dispatched_at_dt"]
                    updates["dispatched_at"] = d_utc.strftime("%Y-%m-%d %H:%M:%S")
                if "payout_due_at" in cols and item["payout_due_at_dt"]:
                    due_utc = item["payout_due_at_dt"].astimezone(dt_timezone.utc) if timezone.is_aware(item["payout_due_at_dt"]) else item["payout_due_at_dt"]
                    updates["payout_due_at"] = due_utc.strftime("%Y-%m-%d %H:%M:%S")
                if item["is_matured"] and not item["has_active_return"] and item["disputed_hold_amount"] <= 0:
                    updates["settlement_status"] = "eligible"
                    promoted += 1
                if "updated_at" in cols:
                    updates["updated_at"] = now_str
                if updates:
                    set_sql = ", ".join(f"{k} = %s" for k in updates.keys())
                    cur.execute(f"UPDATE seller_settlements SET {set_sql} WHERE id = %s", list(updates.values()) + [sid])

    return promoted


def update_settlement_payout_crm(settlement_id, new_status, payout_reference="", payout_mode="", notes="", actor=None):
    """Update a settlement's payout status/UTR from CRM Admin and write an OrderActivityLog."""
    valid_statuses = ("pending", "on_hold", "eligible", "processing", "completed", "cancelled")
    st = str(new_status or "").strip().lower()
    if st not in valid_statuses:
        return (False, "Invalid settlement status.")

    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "seller_settlements")
    if not cols:
        return (False, "Settlements table is unavailable.")

    rows = _fetch_all_safe(conn, "SELECT * FROM seller_settlements WHERE id = %s LIMIT 1", [int(settlement_id)])
    if not rows:
        return (False, "Settlement record not found.")
    row = rows[0]

    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")
    updates = {"settlement_status": st}
    if "payout_reference" in cols and payout_reference is not None:
        ref_clean = str(payout_reference).strip()
        if ref_clean:
            updates["payout_reference"] = ref_clean
    if "payout_mode" in cols and payout_mode is not None:
        mode_clean = str(payout_mode).strip()
        if mode_clean:
            updates["payout_mode"] = mode_clean
    if "notes" in cols and notes:
        existing_notes = str(row.get("notes") or "").strip()
        updates["notes"] = (existing_notes + "\n" + str(notes).strip()).strip()
    if st == "completed" and "processed_at" in cols:
        updates["processed_at"] = now_str
    if "updated_at" in cols:
        updates["updated_at"] = now_str

    set_sql = ", ".join(f"{k} = %s" for k in updates.keys())
    with conn.cursor() as cur:
        cur.execute(f"UPDATE seller_settlements SET {set_sql} WHERE id = %s", list(updates.values()) + [int(settlement_id)])

    oid = _to_int(row.get("order_id"), 0)
    if oid > 0:
        OrderActivityLog.objects.create(
            hostinger_order_id=oid,
            orderno=str(row.get("settlement_ref") or oid),
            actor=actor,
            actor_name=actor.get_display_name() if actor else "CRM Admin",
            actor_role=str(getattr(actor, "role", "admin")).upper(),
            event_type="status_updated",
            title=f"21-Day Settlement Updated: {st.replace('_', ' ').title()}",
            details=f"Ref: {row.get('settlement_ref')} | UTR: {payout_reference or '-'} | Mode: {payout_mode or '-'}",
        )

    return (True, f"Settlement #{row.get('settlement_ref')} updated to {st.replace('_', ' ').title()}.")
