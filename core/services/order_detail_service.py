from datetime import datetime, timedelta, timezone as dt_timezone
import json
from zoneinfo import ZoneInfo
from django.db import connections
from django.http import Http404
from django.utils import timezone

from core.models import OrderActivityLog
from core.services.hostinger_utils import SchemaSafeRow, fetch_order_tracks_safe
from core.services.product_detail_service import IMAGE_PREFIX, resolve_storage_url
from core.services.product_image_processor import get_clean_png_name

import os
from django.conf import settings


IST_TZ = ZoneInfo("Asia/Kolkata")


def to_ist_datetime(val):
    """
    Normalize a raw MySQL UTC datetime or Django aware datetime to Asia/Kolkata (IST).
    Raw MySQL cursor timestamps written by Laravel (config timezone=UTC) arrive naive
    in UTC; aware datetimes are converted cleanly without double-shifting.
    """
    if val is None or val == "":
        return None
    if isinstance(val, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                val = datetime.strptime(val.strip()[:26], fmt)
                break
            except ValueError:
                continue
        if isinstance(val, str):
            return None
    if not isinstance(val, datetime):
        return val
    if timezone.is_aware(val):
        return val.astimezone(IST_TZ)
    return val.replace(tzinfo=dt_timezone.utc).astimezone(IST_TZ)


def format_ist_str(val, fmt="%d %b %Y, %I:%M %p IST"):
    dt = to_ist_datetime(val)
    if not isinstance(dt, datetime):
        return "-"
    return dt.strftime(fmt)


def _to_float(val, default=0.0):
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_int(val, default=0):
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _fetch_all_safe(conn, sql, params=None):
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or [])
            cols = [c[0] for c in (cur.description or [])]
            rows = cur.fetchall()
        return [SchemaSafeRow(dict(zip(cols, row))) for row in rows]
    except Exception:
        return []


def _fetch_one_safe(conn, sql, params=None):
    rows = _fetch_all_safe(conn, sql, params)
    return rows[0] if rows else None


def _parse_json_safe(raw):
    if not raw:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return None
    return None


def get_client_ip(request):
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def record_order_activity_log(
    order_id,
    orderno,
    event_type,
    title,
    details="",
    user=None,
    metadata=None,
    ip_address=None,
    throttle_view_minutes=15,
):
    """
    Record an operational/audit log entry for an order in CRM's OrderActivityLog table.
    Throttles automatic 'viewed' logs per actor/order so page refreshes stay noise-free.
    """
    actor = user if (user and getattr(user, "is_authenticated", False)) else None
    actor_name = (
        (actor.get_full_name() or actor.username or actor.email)
        if actor
        else "System"
    )
    actor_role = getattr(actor, "role", "admin" if (actor and getattr(actor, "is_superuser", False)) else "system") if actor else "system"

    if event_type == "viewed" and throttle_view_minutes and actor:
        cutoff = timezone.now() - timedelta(minutes=throttle_view_minutes)
        recent = OrderActivityLog.objects.filter(
            hostinger_order_id=order_id,
            actor=actor,
            event_type="viewed",
            created_at__gte=cutoff,
        ).exists()
        if recent:
            return None

    return OrderActivityLog.objects.create(
        hostinger_order_id=order_id,
        orderno=str(orderno or f"ORD-{order_id}"),
        actor=actor,
        actor_name=actor_name[:150],
        actor_role=str(actor_role)[:50],
        event_type=event_type,
        title=title[:200],
        details=details or "",
        metadata=metadata or {},
        ip_address=ip_address,
    )


def build_enriched_order_items(
    order_details_rows,
    products_map,
    brands_map,
    cats_map,
    users_map,
    companies_map,
    shades_by_name=None,
    image_prefix=IMAGE_PREFIX,
):
    """
    Enrich each orderdetail row cleanly:
    - Sums variant totals (`item_total_amount`, `item_total_qty`, `item_tax_total`) across ALL entries
      in `attribute` JSON rather than taking only the first variant.
    - Resolves shade swatch colors, box piece counts, unit rates, discounts & links to product_detail.
    """
    shades_by_name = shades_by_name or {}
    items = []
    grand_item_qty = 0
    grand_items_subtotal = 0.0
    grand_items_tax = 0.0
    grand_items_discount = 0.0

    for item in order_details_rows:
        raw_attrs = _parse_json_safe(getattr(item, "attribute", None))
        variants = []
        item_total_qty = 0
        item_total_amount = 0.0
        item_tax_total = 0.0
        item_discount_total = 0.0

        if isinstance(raw_attrs, list):
            for attr in raw_attrs:
                if not isinstance(attr, dict):
                    continue
                qty = _to_int(attr.get("qty"), 0)
                box_pcs = _to_int(attr.get("boxpcs"), 0)
                unit_price = _to_float(attr.get("unitprice"), _to_float(attr.get("prprice"), 0.0))
                pr_price = _to_float(attr.get("prprice"), unit_price)
                coupon_amt = _to_float(attr.get("coupon"), 0.0)
                after_coupon = _to_float(attr.get("amntaftrcoupn"), unit_price * qty)
                tax_pct = _to_float(attr.get("tax"), 0.0)
                tax_amt = _to_float(attr.get("taxamount"), 0.0)
                line_total = _to_float(attr.get("totalprice"), round(unit_price * qty, 2))

                color_label = str(attr.get("color") or "Default").strip()
                shade_hex = shades_by_name.get(color_label.lower())

                item_total_qty += qty
                item_total_amount += line_total
                item_tax_total += tax_amt
                item_discount_total += coupon_amt

                variants.append({
                    "color": color_label,
                    "shade_hex": shade_hex,
                    "boxpacking": str(attr.get("boxpacking") or "Standard").strip(),
                    "box_pcs": box_pcs,
                    "qty": qty,
                    "pr_price": round(pr_price, 2),
                    "unit_price": round(unit_price, 2),
                    "coupon": round(coupon_amt, 2),
                    "after_coupon": round(after_coupon, 2),
                    "tax_pct": round(tax_pct, 2),
                    "tax_amount": round(tax_amt, 2),
                    "total_price": round(line_total, 2),
                })

        pid = _to_int(getattr(item, "product_id", 0), 0)
        product_obj = products_map.get(pid)
        img_path = getattr(product_obj, "image", None) or getattr(item, "productimage", None)
        primary_img = resolve_storage_url(img_path, image_prefix)

        clean_name = get_clean_png_name(img_path) if img_path else None
        crm_file = os.path.join(settings.MEDIA_ROOT, "product", clean_name) if clean_name else None
        has_processed = bool(crm_file and os.path.exists(crm_file) and os.path.getsize(crm_file) > 2000)
        display_img = f"/media/product/{clean_name}" if has_processed else primary_img

        brand_obj = brands_map.get(_to_int(getattr(product_obj, "brand_id", 0), 0)) if product_obj else None
        cat_obj = cats_map.get(_to_int(getattr(product_obj, "category_id", 0), 0)) if product_obj else None
        seller_uid = _to_int(getattr(product_obj, "user_id", 0), 0) if product_obj else 0
        vendor_user = users_map.get(seller_uid)
        vendor_comp = companies_map.get(seller_uid)

        grand_item_qty += item_total_qty
        grand_items_subtotal += item_total_amount
        grand_items_tax += item_tax_total
        grand_items_discount += item_discount_total

        items.append({
            "id": getattr(item, "id", None),
            "product_id": pid,
            "product_exists": product_obj is not None,
            "productname": getattr(item, "productname", None) or (getattr(product_obj, "name", None) or f"Product #{pid}"),
            "product_image": display_img,
            "original_image": primary_img,
            "hsn": getattr(item, "hsn", None) or (getattr(product_obj, "hsncode", None) or "N/A"),
            "brand_name": getattr(brand_obj, "name", None) if brand_obj else None,
            "category_name": getattr(cat_obj, "name", None) if cat_obj else None,
            "vendor_info": {
                "user_id": seller_uid,
                "name": getattr(vendor_user, "name", None) or "Unknown Vendor",
                "company": getattr(vendor_comp, "name", None) if vendor_comp else None,
                "mobile": getattr(vendor_comp, "mobile", None) if vendor_comp else None,
                "city": getattr(vendor_comp, "city", None) if vendor_comp else None,
            },
            "variants": variants,
            "item_total_qty": item_total_qty,
            "item_total_amount": round(item_total_amount, 2),
            "item_tax_total": round(item_tax_total, 2),
            "item_discount_total": round(item_discount_total, 2),
        })

    return items, {
        "items_count": len(items),
        "total_qty": grand_item_qty,
        "items_subtotal": round(grand_items_subtotal, 2),
        "items_tax_total": round(grand_items_tax, 2),
        "items_discount_total": round(grand_items_discount, 2),
    }


def build_pipeline_steps(pipeline_bucket, is_paid, payment_bucket):
    """Build Seller/Buyer-aligned 4-stage stepper & accurate fallback summary message."""
    stages = [
        ("received", "Order Received"),
        ("processing", "Order Processing"),
        ("dispatched", "Out For Delivery"),
        ("delivered", "Successfully Delivered"),
    ]
    order_idx = {"received": 0, "processing": 1, "dispatched": 2, "delivered": 3}.get(pipeline_bucket, -1)

    steps = []
    for idx, (key, label) in enumerate(stages):
        steps.append({
            "key": key,
            "label": label,
            "done": is_paid and order_idx >= idx and pipeline_bucket not in ("cancelled", "returned"),
            "current": is_paid and order_idx == idx,
        })

    default_msgs = {
        "delivered": "Order delivered successfully.",
        "dispatched": "Order dispatched and out for delivery.",
        "processing": "Order accepted and currently processing.",
        "received": "Order received and awaiting seller confirmation.",
        "cancelled": "Order was cancelled or rejected.",
        "returned": "Return / RMA initiated for this order.",
    }
    if not is_paid:
        if payment_bucket == "failed":
            summary = "Payment attempt failed at checkout."
        elif payment_bucket == "cancelled":
            summary = "Checkout was cancelled before payment completion."
        else:
            summary = "Checkout initiated; awaiting payment confirmation."
    else:
        summary = default_msgs.get(pipeline_bucket, "Order is being processed.")

    return steps, summary


def build_unified_order_logs(
    order,
    order_statuses,
    order_tracks,
    order_txns,
    order_fulfilment,
    order_settlement,
    wallet_rows,
    invoice_rows,
    return_requests,
    crm_logs,
):
    """
    Merge all lifecycle events across Hostinger tables + CRM OrderActivityLog into one
    chronological timeline (newest first), every timestamp formatted cleanly in IST.
    """
    events = []

    def _add(ts, category, badge_color, icon, title, message="", actor="System", ref="", raw_meta=None):
        dt = to_ist_datetime(ts)
        events.append({
            "timestamp": dt,
            "timestamp_str": dt.strftime("%d %b %Y, %I:%M %p IST") if isinstance(dt, datetime) else "-",
            "sort_key": dt.timestamp() if isinstance(dt, datetime) else 0.0,
            "category": category,
            "badge_color": badge_color,
            "icon": icon,
            "title": title,
            "message": message,
            "actor": actor or "System",
            "ref": ref,
            "raw_meta": raw_meta,
        })

    # 1. Order Created
    _add(
        getattr(order, "created_at", None),
        "ORDER",
        "primary",
        "fa-shopping-bag",
        f"Order #{order.orderno} Created",
        f"Grand Total: ₹{_to_float(order.grandtotal):.2f} (Net ₹{_to_float(order.netamount):.2f} + Tax ₹{_to_float(order.taxamount):.2f})",
        actor=f"Buyer #{getattr(order, 'customer_id', '-')}",
        ref=f"DB ID #{order.id}",
    )

    if getattr(order, "paid_at", None):
        _add(
            order.paid_at,
            "PAYMENT",
            "success",
            "fa-check-circle",
            "Order Payment Confirmed",
            f"Payment status marked '{getattr(order, 'payment_status', 'paid')}'",
            actor="Payment Gateway",
        )

    # 2. Gateway Transactions (PayU)
    for txn in (order_txns or []):
        st = str(getattr(txn, "status", "") or "").lower()
        bcol = "success" if st == "success" else ("danger" if st == "failed" else "warning")
        msg_parts = [
            f"Method: {getattr(txn, 'txnmethod', None) or 'N/A'}",
            f"Amount: ₹{_to_float(getattr(txn, 'amount', None) or getattr(order, 'grandtotal', 0)):.2f}",
        ]
        if getattr(txn, "verification_status", None):
            msg_parts.append(f"Verified: {txn.verification_status}")
        if getattr(txn, "failure_reason", None):
            msg_parts.append(f"Reason: {txn.failure_reason}")
        _add(
            getattr(txn, "verified_at", None) or getattr(txn, "created_at", None),
            "GATEWAY",
            bcol,
            "fa-credit-card",
            f"Payment Transaction: {str(getattr(txn, 'status', 'Unknown')).upper()}",
            " | ".join(msg_parts),
            actor=str(getattr(txn, "txnmethod", None) or "PayU").upper(),
            ref=getattr(txn, "txnid", None) or "",
        )

    # 3. Order Status Transitions
    for st in (order_statuses or []):
        s_txt = str(getattr(st, "status", "") or "").strip()
        s_low = s_txt.lower()
        bcol = "success" if "deliver" in s_low or "complet" in s_low else ("danger" if "cancel" in s_low or "reject" in s_low else "info")
        _add(
            getattr(st, "created_at", None),
            "STATUS",
            bcol,
            "fa-flag",
            f"Status: {s_txt or 'Updated'}",
            getattr(st, "msg", None) or "Status updated",
            actor=f"User #{getattr(st, 'user_id', '-')}" if getattr(st, "user_id", None) else "System",
            ref=f"Status #{getattr(st, 'id', '')}",
        )

    # 4. Logistics & Tracking (order_tracks)
    for trk in (order_tracks or []):
        parts = []
        if getattr(trk, "transname", None):
            parts.append(f"Transporter: {trk.transname}")
        if getattr(trk, "lrno", None):
            parts.append(f"LR No: {trk.lrno}")
        if getattr(trk, "invoiceno", None):
            parts.append(f"Seller Inv: {trk.invoiceno}")
        if getattr(trk, "ewaybillno", None):
            parts.append(f"E-Way Bill: {trk.ewaybillno}")
        if getattr(trk, "text", None):
            parts.append(f"Note: {trk.text}")
        _add(
            getattr(trk, "created_at", None),
            "LOGISTICS",
            "info",
            "fa-truck",
            "Tracking / Dispatch Updated",
            " | ".join(parts) if parts else "Tracking record updated",
            actor="Seller",
            ref=getattr(trk, "lrno", None) or getattr(trk, "invoiceno", None) or "",
        )

    if order_fulfilment and getattr(order_fulfilment, "dispatched_at", None):
        _add(
            order_fulfilment.dispatched_at,
            "DISPATCH",
            "primary",
            "fa-shipping-fast",
            "Seller Fulfilment Dispatched (21-Day Clock Started)",
            f"Seller Inv: {getattr(order_fulfilment, 'seller_invoice_no', None) or '-'} | LR: {getattr(order_fulfilment, 'lr_number', None) or '-'}",
            actor=f"Seller #{getattr(order_fulfilment, 'seller_user_id', '-')}",
        )

    # 5. Settlements, Invoices & Wallet Credit Notes
    if order_settlement:
        _add(
            getattr(order_settlement, "processed_at", None) or getattr(order_settlement, "updated_at", None) or getattr(order_settlement, "created_at", None),
            "SETTLEMENT",
            "success" if getattr(order_settlement, "settlement_status", "") in ("completed", "eligible") else "warning",
            "fa-university",
            f"Settlement {getattr(order_settlement, 'settlement_ref', '')} ({str(getattr(order_settlement, 'settlement_status', '')).upper()})",
            f"Gross ₹{_to_float(order_settlement.gross_order_amount):.2f} | Net Seller Payable ₹{_to_float(order_settlement.net_seller_payable):.2f}"
            + (f" | UTR: {order_settlement.payout_reference}" if getattr(order_settlement, "payout_reference", None) else ""),
            actor="Finance / Payout Engine",
            ref=getattr(order_settlement, "commission_invoice_no", None) or "",
        )

    for inv in (invoice_rows or []):
        _add(
            getattr(inv, "issued_at", None) or getattr(inv, "created_at", None),
            "INVOICE",
            "secondary",
            "fa-file-invoice-dollar",
            f"Invoice Issued: {getattr(inv, 'invoice_no', '')}",
            f"Type: {getattr(inv, 'invoice_type', '')} | Total: ₹{_to_float(getattr(inv, 'total_amount', 0)):.2f}",
            actor=str(getattr(inv, "issuer_type", "platform")).title(),
            ref=getattr(inv, "invoice_no", ""),
        )

    for wal in (wallet_rows or []):
        _add(
            getattr(wal, "created_at", None),
            "CREDIT NOTE",
            "info",
            "fa-wallet",
            "Wallet / Credit Note Entry",
            getattr(wal, "msg", None) or f"Value ₹{_to_float(getattr(wal, 'value', 0)):.2f} | Credit Created: {getattr(wal, 'creditcreated', '-')}",
            actor="Admin / Ledger",
        )

    # 6. RMA / Returns
    for rma in (return_requests or []):
        _add(
            getattr(rma, "created_at", None),
            "RMA RETURN",
            "danger",
            "fa-undo-alt",
            f"Return Request {getattr(rma, 'rma_number', '')} ({getattr(rma, 'status', '')})",
            f"Type: {getattr(rma, 'return_type', '')} | Reason: {getattr(rma, 'reason_code', '')} | Amount: ₹{_to_float(getattr(rma, 'total_return_amount', 0)):.2f}",
            actor=f"Customer #{getattr(rma, 'customer_id', '-')}",
            ref=getattr(rma, "rma_number", ""),
        )

    # 7. CRM Internal Audit Logs (OrderActivityLog)
    for clog in (crm_logs or []):
        _add(
            getattr(clog, "created_at", None),
            "CRM AUDIT",
            "dark",
            "fa-clipboard-check",
            clog.title,
            clog.details,
            actor=f"{clog.actor_name} ({clog.actor_role})",
            ref=clog.get_event_type_display() if hasattr(clog, "get_event_type_display") else clog.event_type,
            raw_meta=clog.metadata,
        )

    events.sort(key=lambda e: e["sort_key"], reverse=True)
    return events


def get_order_detail_payload(order_id):
    """Fetch complete Order, Variants, Financials, Logistics, Settlement, RMA, and Unified Logs."""
    conn = connections["hostinger_db"]
    order = _fetch_one_safe(conn, "SELECT * FROM orders WHERE id = %s LIMIT 1", [order_id])
    if not order:
        raise Http404("Order not found")

    order_details_rows = _fetch_all_safe(
        conn, "SELECT * FROM orderdetail WHERE order_id = %s ORDER BY id ASC", [order_id]
    )

    product_ids = list({_to_int(getattr(d, "product_id", 0), 0) for d in order_details_rows if _to_int(getattr(d, "product_id", 0), 0) > 0})
    products_map = {}
    if product_ids:
        ph = ", ".join(["%s"] * len(product_ids))
        for p in _fetch_all_safe(conn, f"SELECT * FROM products WHERE id IN ({ph})", product_ids):
            products_map[int(p.id)] = p

    brand_ids = list({_to_int(getattr(p, "brand_id", 0), 0) for p in products_map.values() if _to_int(getattr(p, "brand_id", 0), 0) > 0})
    cat_ids = list({_to_int(getattr(p, "category_id", 0), 0) for p in products_map.values() if _to_int(getattr(p, "category_id", 0), 0) > 0})
    user_ids = {_to_int(getattr(order, "user_id", 0), 0)}
    for p in products_map.values():
        if _to_int(getattr(p, "user_id", 0), 0) > 0:
            user_ids.add(_to_int(p.user_id, 0))
    user_ids = [u for u in user_ids if u > 0]

    brands_map = {}
    if brand_ids:
        ph = ", ".join(["%s"] * len(brand_ids))
        for b in _fetch_all_safe(conn, f"SELECT * FROM brands WHERE id IN ({ph})", brand_ids):
            brands_map[int(b.id)] = b

    cats_map = {}
    if cat_ids:
        ph = ", ".join(["%s"] * len(cat_ids))
        for c in _fetch_all_safe(conn, f"SELECT * FROM categories WHERE id IN ({ph})", cat_ids):
            cats_map[int(c.id)] = c

    users_map = {}
    companies_map = {}
    if user_ids:
        ph = ", ".join(["%s"] * len(user_ids))
        for u in _fetch_all_safe(conn, f"SELECT * FROM users WHERE id IN ({ph})", user_ids):
            users_map[int(u.id)] = u
        for comp in _fetch_all_safe(conn, f"SELECT * FROM companies WHERE user_id IN ({ph})", user_ids):
            companies_map[int(comp.user_id)] = comp

    # Resolve shade card hexes matching variant color names
    shades_by_name = {}
    for sc in _fetch_all_safe(conn, "SELECT name, hexcode FROM shade_cards WHERE hexcode IS NOT NULL AND hexcode != ''"):
        nm = str(getattr(sc, "name", "") or "").strip().lower()
        if nm and nm not in shades_by_name:
            shades_by_name[nm] = sc.hexcode

    enriched_items, items_totals = build_enriched_order_items(
        order_details_rows,
        products_map,
        brands_map,
        cats_map,
        users_map,
        companies_map,
        shades_by_name=shades_by_name,
    )

    order_tracks = fetch_order_tracks_safe(order_id)
    for trk in order_tracks:
        trk._data["created_at_ist"] = to_ist_datetime(getattr(trk, "created_at", None))
        trk._data["billty_url"] = resolve_storage_url(getattr(trk, "billty", None), IMAGE_PREFIX)
        trk._data["invoice_url"] = resolve_storage_url(getattr(trk, "invoice", None), IMAGE_PREFIX)
        trk._data["ewaybill_url"] = resolve_storage_url(getattr(trk, "ewaybill_file", None), IMAGE_PREFIX)

    order_statuses = _fetch_all_safe(
        conn,
        "SELECT * FROM order_status WHERE order_id = %s OR order_no = %s ORDER BY id DESC",
        [order_id, order.orderno],
    )
    for st in order_statuses:
        st._data["created_at_ist"] = to_ist_datetime(getattr(st, "created_at", None))

    order_txns = _fetch_all_safe(
        conn,
        "SELECT * FROM transections WHERE order_id = %s OR order_no = %s ORDER BY id DESC",
        [order_id, order.orderno],
    )
    for tx in order_txns:
        tx._data["created_at_ist"] = to_ist_datetime(getattr(tx, "created_at", None))
        tx._data["verified_at_ist"] = to_ist_datetime(getattr(tx, "verified_at", None))

    order_settlement = _fetch_one_safe(conn, "SELECT * FROM seller_settlements WHERE order_id = %s LIMIT 1", [order_id])
    payout_countdown = None
    if order_settlement:
        disp_dt = to_ist_datetime(getattr(order_settlement, "dispatched_at", None))
        due_dt = to_ist_datetime(getattr(order_settlement, "payout_due_at", None))
        if disp_dt:
            now_ist = timezone.now().astimezone(IST_TZ) if timezone.is_aware(timezone.now()) else timezone.now().replace(tzinfo=IST_TZ)
            elapsed = max(0, min(21, (now_ist.date() - disp_dt.date()).days))
            payout_countdown = {
                "dispatched_at_ist": disp_dt,
                "payout_due_at_ist": due_dt,
                "days_elapsed": elapsed,
                "days_remaining": max(0, 21 - elapsed),
                "progress_percent": round((elapsed / 21.0) * 100),
                "bank_snapshot": _parse_json_safe(getattr(order_settlement, "bank_snapshot_json", None)),
            }

    order_fulfilment = _fetch_one_safe(conn, "SELECT * FROM seller_fulfilments WHERE order_id = %s LIMIT 1", [order_id])
    if order_fulfilment:
        order_fulfilment._data["dispatched_at_ist"] = to_ist_datetime(getattr(order_fulfilment, "dispatched_at", None))
        order_fulfilment._data["seller_invoice_url"] = resolve_storage_url(getattr(order_fulfilment, "seller_invoice_path", None), IMAGE_PREFIX)
        order_fulfilment._data["ewaybill_url"] = resolve_storage_url(getattr(order_fulfilment, "ewaybill_path", None), IMAGE_PREFIX)

    wallet_rows = _fetch_all_safe(
        conn, "SELECT * FROM wallet WHERE order_id = %s OR orderno = %s ORDER BY id DESC", [order_id, order.orderno]
    )
    invoice_rows = _fetch_all_safe(
        conn,
        "SELECT * FROM invoices WHERE order_id = %s" + (" OR settlement_id = %s" if order_settlement else "") + " ORDER BY id DESC",
        [order_id, order_settlement.id] if order_settlement else [order_id],
    )
    return_requests = _fetch_all_safe(
        conn, "SELECT * FROM return_requests WHERE order_id = %s ORDER BY id DESC", [order_id]
    )

    buyer_customer = _fetch_one_safe(conn, "SELECT * FROM customers WHERE id = %s LIMIT 1", [order.customer_id]) if order.customer_id else None
    h_user = users_map.get(_to_int(getattr(order, "user_id", 0), 0))
    h_company = companies_map.get(_to_int(getattr(order, "user_id", 0), 0))
    seller_bank = _fetch_one_safe(
        conn, "SELECT * FROM bank_details WHERE user_id = %s ORDER BY CASE WHEN isprimary = 'Y' THEN 0 ELSE 1 END, id DESC LIMIT 1", [order.user_id]
    ) if order.user_id else None

    latest_status = order_statuses[0] if order_statuses else None
    latest_track = order_tracks[0] if order_tracks else None
    latest_txn = order_txns[0] if order_txns else None

    dispatch_summary = {
        "transporter": (getattr(latest_track, "transname", None) if latest_track else None) or (getattr(order_fulfilment, "transporter_name", None) if order_fulfilment else None) or "",
        "transporter_contact": (getattr(latest_track, "transcontact", None) if latest_track else None) or (getattr(order_fulfilment, "transporter_contact", None) if order_fulfilment else None) or "",
        "lr_no": (getattr(latest_track, "lrno", None) if latest_track else None) or (getattr(order_fulfilment, "lr_number", None) if order_fulfilment else None) or "",
        "billty_url": (getattr(latest_track, "billty_url", None) if latest_track else None) or "",
        "seller_invoice_no": (getattr(latest_track, "invoiceno", None) if latest_track else None) or (getattr(order_fulfilment, "seller_invoice_no", None) if order_fulfilment else None) or "",
        "seller_invoice_url": (getattr(latest_track, "invoice_url", None) if latest_track else None) or (getattr(order_fulfilment, "seller_invoice_url", None) if order_fulfilment else None) or "",
        "ewaybill_no": (getattr(latest_track, "ewaybillno", None) if latest_track else None) or (getattr(order_fulfilment, "ewaybill_no", None) if order_fulfilment else None) or "",
        "ewaybill_url": (getattr(latest_track, "ewaybill_url", None) if latest_track else None) or (getattr(order_fulfilment, "ewaybill_url", None) if order_fulfilment else None) or "",
    }
    buyer_fallback_name = getattr(buyer_customer, "name", None) if buyer_customer else "Buyer"

    # Paid verification & canonical pipeline bucket (Spec 3.1 & 3.2)
    pay_raw = str(getattr(order, "payment_status", "") or "").strip().lower()
    has_success_txn = any(str(getattr(t, "status", "") or "").strip().lower() == "success" for t in order_txns)
    is_paid = (pay_raw in ("paid", "success", "completed")) or has_success_txn

    latest_st_text = str(getattr(latest_status, "status", "") or "").strip() if latest_status else ""
    from core.services.marketplace_metrics import classify_pipeline_bucket, format_pipeline_label

    if is_paid:
        pipeline_bucket = classify_pipeline_bucket(latest_st_text)
        payment_bucket = "cancelled" if pipeline_bucket == "cancelled" else "paid"
        display_status = format_pipeline_label(pipeline_bucket, latest_st_text)
    elif "fail" in pay_raw or any("fail" in str(getattr(t, "status", "") or "").lower() for t in order_txns):
        pipeline_bucket = "unpaid"
        payment_bucket = "failed"
        display_status = "Payment Failed"
    elif "cancel" in pay_raw or "cancel" in latest_st_text.lower():
        pipeline_bucket = "cancelled"
        payment_bucket = "cancelled"
        display_status = "Cancelled"
    else:
        pipeline_bucket = "unpaid"
        payment_bucket = "pending"
        display_status = "Checkout Pending"

    pipeline_steps, fallback_status_msg = build_pipeline_steps(pipeline_bucket, is_paid, payment_bucket)
    latest_update_msg = (
        str(getattr(latest_status, "msg", "") or "").strip()
        if (latest_status and getattr(latest_status, "msg", None))
        else fallback_status_msg
    )

    address_data = _parse_json_safe(getattr(order, "address", None))
    tax_details = _parse_json_safe(getattr(order, "taxdetail", None))
    admin_coupon_detail = _parse_json_safe(getattr(order, "admincoupondetail", None))

    crm_logs = list(OrderActivityLog.objects.filter(hostinger_order_id=order_id).order_by("-created_at", "-id")[:100])

    unified_logs = build_unified_order_logs(
        order=order,
        order_statuses=order_statuses,
        order_tracks=order_tracks,
        order_txns=order_txns,
        order_fulfilment=order_fulfilment,
        order_settlement=order_settlement,
        wallet_rows=wallet_rows,
        invoice_rows=invoice_rows,
        return_requests=return_requests,
        crm_logs=crm_logs,
    )

    return {
        "order": order,
        "order_created_ist": to_ist_datetime(getattr(order, "created_at", None)),
        "order_paid_ist": to_ist_datetime(getattr(order, "paid_at", None)),
        "order_items": enriched_items,
        "items_totals": items_totals,
        "items_count": items_totals["items_count"],
        "total_qty": items_totals["total_qty"],
        "order_tracks": order_tracks,
        "order_statuses": order_statuses,
        "latest_status": latest_status,
        "latest_track": latest_track,
        "latest_txn": latest_txn,
        "order_txns": order_txns,
        "order_fulfilment": order_fulfilment,
        "order_settlement": order_settlement,
        "payout_countdown": payout_countdown,
        "wallet_rows": wallet_rows,
        "invoice_rows": invoice_rows,
        "return_requests": return_requests,
        "buyer_customer": buyer_customer,
        "buyer_fallback_name": buyer_fallback_name,
        "dispatch_summary": dispatch_summary,
        "h_user": h_user,
        "h_company": h_company,
        "seller_bank": seller_bank,
        "address_data": address_data,
        "tax_details": tax_details if isinstance(tax_details, list) else [],
        "admin_coupon_detail": admin_coupon_detail,
        "is_paid": is_paid,
        "payment_bucket": payment_bucket,
        "pipeline_bucket": pipeline_bucket,
        "display_status": display_status,
        "pipeline_steps": pipeline_steps,
        "latest_update_msg": latest_update_msg,
        "crm_logs": crm_logs,
        "unified_logs": unified_logs,
    }
