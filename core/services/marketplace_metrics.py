from decimal import Decimal
import json
from datetime import datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo
from django.db import connections
from django.utils import timezone


IST_TZ = ZoneInfo('Asia/Kolkata')


def _to_ist_dt(val):
    if val is None or val == '':
        return None
    if isinstance(val, str):
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S.%f'):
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


RMA_CLOSED_STATUSES = {'REJECTED', 'REFUND_PROCESSED', 'REPLACED', 'CLOSED'}


def _to_float(val, default=0.0):
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_decimal(val):
    if val is None:
        return Decimal('0.00')
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal('0.00')


def classify_pipeline_bucket(status_str):
    """Map raw order_status text to canonical Spec 3.2 pipeline buckets."""
    st = (status_str or '').strip().lower()
    if not st:
        return 'received'
    if 'cancel' in st or 'reject' in st:
        return 'cancelled'
    if 'return' in st:
        return 'returned'
    if 'successfully delivered' in st or st in ('delivered', 'completed'):
        return 'delivered'
    if 'out for delivery' in st or 'in transit' in st or st in ('dispatched', 'shipped'):
        return 'dispatched'
    if 'order processing' in st or 'order processed' in st or st in ('processing', 'packed'):
        return 'processing'
    if 'order received' in st or 'pending' in st or 'wait for confirmation' in st or st in ('confirmed', 'placed'):
        return 'received'
    return 'received'


def format_pipeline_label(bucket, raw_status=''):
    labels = {
        'received': 'Order Received',
        'processing': 'Order Processing',
        'dispatched': 'Out For Delivery',
        'delivered': 'Successfully Delivered',
        'cancelled': 'Cancelled / Rejected',
        'returned': 'Returned',
    }
    if raw_status:
        st = raw_status.strip()
        if st.lower() in ('pending', 'wait for confirmation', 'order received'):
            return 'Order Received (Pending)'
        if st.lower() in ('delivered', 'successfully delivered', 'completed'):
            return 'Delivered'
        if st.lower() in ('order processed', 'order processing'):
            return 'Order Processing'
        return st
    return labels.get(bucket, 'Order Received')


def format_order_address(raw_addr):
    if not raw_addr:
        return ''
    try:
        data = json.loads(raw_addr)
        if isinstance(data, dict):
            parts = []
            street = ', '.join(
                filter(None, [(data.get('landmark1') or '').strip(), (data.get('landmark2') or '').strip()])
            )
            if street:
                parts.append(street)
            city = (data.get('city') or '').strip()
            state = (data.get('state') or '').strip()
            pincode = str(data.get('pincode') or '').strip()
            city_state = ', '.join(filter(None, [city, state]))
            if city_state:
                parts.append(f"{city_state} - {pincode}" if pincode else city_state)
            elif pincode:
                parts.append(pincode)
            joined = ', '.join(parts).strip()
            if joined:
                return joined
    except Exception:
        pass
    return str(raw_addr)


def _fetch_orders_snapshot(start_date=None, end_date=None):
    """
    Fetch orders joined with Paid Filter (Spec 3.1), latest transections, latest order_status (MAX(id)),
    buyer (customers), and seller company metadata from hostinger_db.
    """
    conn = connections['hostinger_db']
    where_clauses = []
    params = []
    if start_date:
        where_clauses.append("DATE(o.created_at) >= %s")
        params.append(start_date.strftime('%Y-%m-%d'))
    if end_date:
        where_clauses.append("DATE(o.created_at) <= %s")
        params.append(end_date.strftime('%Y-%m-%d'))

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    sql = f"""
        SELECT
            o.id,
            o.parent_order_id,
            o.orderno,
            o.customer_id,
            o.user_id,
            o.address,
            o.netamount,
            o.taxamount,
            o.grandtotal,
            o.sellercouponamount,
            o.admincouponamount,
            o.payment_status,
            o.paid_at,
            o.created_at,
            o.updated_at,
            CASE WHEN (
                LOWER(COALESCE(o.payment_status, '')) IN ('paid', 'success', 'completed')
                OR EXISTS (
                    SELECT 1 FROM transections ts
                    WHERE ts.order_no = o.orderno
                      AND LOWER(COALESCE(ts.status, '')) = 'success'
                )
            ) THEN 1 ELSE 0 END AS is_paid_spec,
            lt.status AS txn_status,
            lt.verification_status AS txn_verification_status,
            lt.txnmethod AS txn_method,
            lt.txnid AS txn_id,
            lt.failure_reason AS txn_failure_reason,
            los.status AS latest_order_status,
            los.msg AS latest_status_msg,
            c.name AS buyer_name,
            c.mobile AS buyer_mobile,
            comp.name AS seller_company_name,
            u.name AS seller_user_name
        FROM orders o
        LEFT JOIN (
            SELECT t1.*
            FROM transections t1
            INNER JOIN (
                SELECT order_no, MAX(id) AS max_id
                FROM transections
                GROUP BY order_no
            ) t2 ON t1.id = t2.max_id
        ) lt ON lt.order_no = o.orderno
        LEFT JOIN (
            SELECT os1.*
            FROM order_status os1
            INNER JOIN (
                SELECT order_no, MAX(id) AS max_id
                FROM order_status
                GROUP BY order_no
            ) os2 ON os1.id = os2.max_id
        ) los ON los.order_no = o.orderno
        LEFT JOIN customers c ON c.id = o.customer_id
        LEFT JOIN companies comp ON comp.user_id = o.user_id
        LEFT JOIN users u ON u.id = o.user_id
        {where_sql}
        ORDER BY o.id DESC
    """

    with conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [col[0] for col in (cur.description or [])]
        raw_rows = cur.fetchall()

        # Schema-safe supplemental metadata: order items count/qty, tracking LR/invoice, settlements
        item_counts_map = {}
        try:
            cur.execute("SELECT order_id, COUNT(*), attribute FROM orderdetail GROUP BY order_id, id")
            for r_oid, _cnt, r_attr in cur.fetchall():
                bucket = item_counts_map.setdefault(r_oid, {'products_count': 0, 'total_qty': 0})
                bucket['products_count'] += 1
                if r_attr:
                    try:
                        parsed = json.loads(r_attr)
                        if isinstance(parsed, list):
                            for a in parsed:
                                bucket['total_qty'] += int(float(a.get('qty') or 0))
                    except Exception:
                        pass
        except Exception:
            pass

        tracks_map = {}
        try:
            cur.execute("SELECT * FROM order_tracks ORDER BY id DESC")
            t_cols = [c[0] for c in (cur.description or [])]
            for row in cur.fetchall():
                tr = dict(zip(t_cols, row))
                tr_oid = tr.get('order_id')
                if tr_oid and tr_oid not in tracks_map:
                    tracks_map[tr_oid] = tr
        except Exception:
            pass

        settlements_map = {}
        try:
            cur.execute(
                "SELECT order_id, settlement_ref, settlement_status, net_seller_payable, "
                "dispatched_at, payout_due_at, payout_reference, has_active_return "
                "FROM seller_settlements ORDER BY id DESC"
            )
            for row in cur.fetchall():
                s_oid, s_ref, s_st, s_net, s_disp, s_due, s_utr, s_ret = row
                if s_oid and s_oid not in settlements_map:
                    from core.services.settlement_window_service import compute_payout_window_metrics
                    w_m = compute_payout_window_metrics({
                        'settlement_status': s_st,
                        'net_seller_payable': s_net,
                        'dispatched_at': s_disp,
                        'payout_due_at': s_due,
                        'has_active_return': s_ret,
                    })
                    settlements_map[s_oid] = {
                        'settlement_ref': s_ref,
                        'settlement_status': s_st,
                        'net_seller_payable': _to_float(s_net, 0.0),
                        'payout_due_at': _to_ist_dt(s_due),
                        'payout_reference': s_utr,
                        'payout_window_label': w_m['status_label'],
                        'payout_window_badge': w_m['badge'],
                        'payout_days_elapsed': w_m['days_elapsed'],
                    }
        except Exception:
            pass

    items = []
    seen_order_ids = set()
    for row in raw_rows:
        rec = dict(zip(cols, row))
        oid = rec.get('id')
        if oid in seen_order_ids:
            continue
        seen_order_ids.add(oid)

        rec['created_at_raw'] = rec.get('created_at')
        rec['created_at'] = _to_ist_dt(rec.get('created_at'))
        rec['paid_at'] = _to_ist_dt(rec.get('paid_at'))
        rec['updated_at'] = _to_ist_dt(rec.get('updated_at'))

        is_paid = bool(rec.get('is_paid_spec'))
        pay_raw = (rec.get('payment_status') or '').strip()
        pay_l = pay_raw.lower()
        txn_raw = (rec.get('txn_status') or '').strip()
        txn_l = txn_raw.lower()
        os_raw = (rec.get('latest_order_status') or '').strip()
        os_l = os_raw.lower()

        pipeline_bucket = classify_pipeline_bucket(os_raw) if is_paid else (
            'cancelled' if ('cancel' in pay_l or 'reject' in pay_l or 'cancel' in os_l or 'reject' in os_l or 'cancel' in txn_l)
            else 'unpaid'
        )

        if is_paid:
            if pipeline_bucket == 'cancelled':
                payment_bucket = 'cancelled'
                payment_label = 'Cancelled (Paid)'
            else:
                payment_bucket = 'paid'
                payment_label = 'Paid / Success'
        elif 'cancel' in pay_l or 'reject' in pay_l or 'cancel' in os_l or 'reject' in os_l or 'cancel' in txn_l:
            payment_bucket = 'cancelled'
            payment_label = 'Cancelled'
        elif 'fail' in pay_l or 'fail' in txn_l:
            payment_bucket = 'failed'
            payment_label = 'Failed Payment'
        else:
            payment_bucket = 'pending'
            payment_label = 'Pending / Initiated'

        if is_paid:
            current_status = format_pipeline_label(pipeline_bucket, os_raw)
        elif payment_bucket == 'failed':
            current_status = 'Payment Failed'
        elif payment_bucket == 'cancelled':
            current_status = 'Cancelled'
        else:
            current_status = 'Checkout Pending'

        item_meta = item_counts_map.get(oid) or {'products_count': 0, 'total_qty': 0}
        trk_meta = tracks_map.get(oid) or {}
        settle_meta = settlements_map.get(oid) or {}

        rec['is_paid'] = is_paid
        rec['payment_bucket'] = payment_bucket
        rec['payment_label'] = payment_label
        rec['pipeline_bucket'] = pipeline_bucket
        rec['current_status'] = current_status
        rec['formatted_address'] = format_order_address(rec.get('address'))
        rec['grandtotal_float'] = _to_float(rec.get('grandtotal'), 0.0)
        rec['netamount_float'] = _to_float(rec.get('netamount'), 0.0)
        rec['taxamount_float'] = _to_float(rec.get('taxamount'), 0.0)
        rec['products_count'] = item_meta['products_count']
        rec['total_qty'] = item_meta['total_qty']
        rec['lr_no'] = trk_meta.get('lrno') or ''
        rec['seller_invoice_no'] = trk_meta.get('invoiceno') or ''
        rec['transporter_name'] = trk_meta.get('transname') or ''
        rec['settlement_status'] = settle_meta.get('settlement_status') or ''
        rec['settlement_ref'] = settle_meta.get('settlement_ref') or ''
        rec['net_seller_payable'] = settle_meta.get('net_seller_payable', 0.0)
        rec['payout_window_label'] = settle_meta.get('payout_window_label') or ''
        rec['payout_window_badge'] = settle_meta.get('payout_window_badge') or 'secondary'
        rec['payout_days_elapsed'] = settle_meta.get('payout_days_elapsed', 0)
        items.append(rec)

    return items


def compute_order_breakdown(orders_list):
    """Aggregate exact Paid / Failed / Pending / Cancelled / Raw + Pipeline figures."""
    paid_orders = [o for o in orders_list if o['is_paid']]
    paid_active = [o for o in paid_orders if o['pipeline_bucket'] != 'cancelled']
    paid_cancelled = [o for o in paid_orders if o['pipeline_bucket'] == 'cancelled']
    failed_orders = [o for o in orders_list if o['payment_bucket'] == 'failed']
    pending_checkout = [o for o in orders_list if o['payment_bucket'] == 'pending']
    unpaid_cancelled = [o for o in orders_list if (not o['is_paid']) and o['payment_bucket'] == 'cancelled']
    cancelled_orders = paid_cancelled + unpaid_cancelled
    unpaid_orders = [o for o in orders_list if not o['is_paid']]

    received = [o for o in paid_orders if o['pipeline_bucket'] == 'received']
    processing = [o for o in paid_orders if o['pipeline_bucket'] == 'processing']
    dispatched = [o for o in paid_orders if o['pipeline_bucket'] == 'dispatched']
    delivered = [o for o in paid_orders if o['pipeline_bucket'] == 'delivered']
    returned = [o for o in orders_list if o['pipeline_bucket'] == 'returned']

    def _sum_gt(rows):
        return float(sum((_to_decimal(r.get('grandtotal')) for r in rows), Decimal('0.00')))

    def _sum_net(rows):
        return float(sum((_to_decimal(r.get('netamount')) for r in rows), Decimal('0.00')))

    def _sum_tax(rows):
        return float(sum((_to_decimal(r.get('taxamount')) for r in rows), Decimal('0.00')))

    paid_active_rev = _sum_gt(paid_active)
    paid_active_cnt = len(paid_active)

    return {
        # Verified Paid Figures (Authoritative Revenue / Order Counts per Spec 3.1)
        'paid_orders_count': len(paid_orders),
        'paid_revenue': _sum_gt(paid_orders),
        'paid_net_amount': _sum_net(paid_orders),
        'paid_tax_amount': _sum_tax(paid_orders),
        'paid_active_count': paid_active_cnt,
        'paid_active_revenue': paid_active_rev,
        'aov': round(paid_active_rev / paid_active_cnt, 2) if paid_active_cnt > 0 else 0.0,

        # Separate Non-Paid / Failure / Cancellation Figures
        'failed_orders_count': len(failed_orders),
        'failed_orders_amount': _sum_gt(failed_orders),
        'pending_checkout_count': len(pending_checkout),
        'pending_checkout_amount': _sum_gt(pending_checkout),
        'cancelled_orders_count': len(cancelled_orders),
        'cancelled_orders_amount': _sum_gt(cancelled_orders),
        'cancelled_paid_count': len(paid_cancelled),
        'cancelled_paid_amount': _sum_gt(paid_cancelled),
        'unpaid_orders_count': len(unpaid_orders),
        'unpaid_orders_amount': _sum_gt(unpaid_orders),

        # All Raw Checkout Attempts (Unfiltered)
        'raw_orders_count': len(orders_list),
        'raw_orders_amount': _sum_gt(orders_list),

        # Paid Pipeline Breakdown (Spec 3.2)
        'received_count': len(received),
        'received_amount': _sum_gt(received),
        'processing_count': len(processing),
        'processing_amount': _sum_gt(processing),
        'dispatched_count': len(dispatched),
        'dispatched_amount': _sum_gt(dispatched),
        'delivered_count': len(delivered),
        'delivered_amount': _sum_gt(delivered),
        'active_paid_pipeline_count': len(received) + len(processing) + len(dispatched),
        'active_paid_pipeline_amount': _sum_gt(received) + _sum_gt(processing) + _sum_gt(dispatched),
        'returned_orders_count': len(returned),
        'returned_orders_amount': _sum_gt(returned),
    }


def get_marketplace_order_metrics(start_date=None, end_date=None):
    """
    Return comprehensive, spec-aligned real figures from hostinger_db covering:
    - Order & payment breakdown (Paid, Failed, Pending/Initiated, Cancelled, Raw Total)
    - Order pipeline counts & amounts (Order Received, Processing, Out For Delivery, Delivered)
    - Seller settlements (21-day payout queue, Commission, Commission GST, TCS, Net Payable)
    - Return requests (Open RMA)
    - Catalogue QA (Pending GST Review Bucket, Brands TM status, Companies Active/Demo)
    """
    orders_list = _fetch_orders_snapshot(start_date=start_date, end_date=end_date)
    metrics = compute_order_breakdown(orders_list)
    metrics['recent_orders'] = orders_list[:10]

    conn = connections['hostinger_db']
    now = timezone.now()

    def _safe_query(fn, default):
        try:
            return fn()
        except Exception:
            return default

    # Transactions breakdown
    def _txn_stats():
        with conn.cursor() as cur:
            cur.execute("""
                SELECT LOWER(COALESCE(status, 'unknown')) AS st, COUNT(*), COALESCE(SUM(amount), 0)
                FROM transections
                GROUP BY st
            """)
            by_st = {r[0]: (int(r[1]), float(r[2] or 0)) for r in cur.fetchall()}
        return {
            'payu_txns_count': sum(v[0] for v in by_st.values()),
            'successful_txns_count': by_st.get('success', (0, 0.0))[0],
            'successful_txns_amount': by_st.get('success', (0, 0.0))[1],
            'failed_txns_count': by_st.get('failed', (0, 0.0))[0],
            'failed_txns_amount': by_st.get('failed', (0, 0.0))[1],
            'cancelled_txns_count': by_st.get('cancelled', (0, 0.0))[0],
            'cancelled_txns_amount': by_st.get('cancelled', (0, 0.0))[1],
            'initiated_txns_count': by_st.get('initiated', (0, 0.0))[0],
            'initiated_txns_amount': by_st.get('initiated', (0, 0.0))[1],
        }

    metrics.update(_safe_query(_txn_stats, {
        'payu_txns_count': 0,
        'successful_txns_count': 0, 'successful_txns_amount': 0.0,
        'failed_txns_count': 0, 'failed_txns_amount': 0.0,
        'cancelled_txns_count': 0, 'cancelled_txns_amount': 0.0,
        'initiated_txns_count': 0, 'initiated_txns_amount': 0.0,
    }))

    # Settlements & Commission (Spec 3.3 & 3.5)
    def _settlement_stats():
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    gross_order_amount,
                    commission_amount,
                    commission_gst_amount,
                    tcs_amount,
                    net_seller_payable,
                    payable_after_returns,
                    disputed_hold_amount,
                    has_active_return,
                    settlement_status,
                    payout_due_at
                FROM seller_settlements
            """)
            rows = cur.fetchall()

        total_gross = Decimal('0.00')
        total_comm = Decimal('0.00')
        total_gst = Decimal('0.00')
        total_tcs = Decimal('0.00')
        total_net = Decimal('0.00')
        pending_count = 0
        pending_payable = Decimal('0.00')
        eligible_count = 0
        eligible_payable = Decimal('0.00')
        completed_count = 0
        completed_payable = Decimal('0.00')

        for r in rows:
            gross, comm, gst, tcs, net_p, after_ret, hold_amt, has_ret, st, due_at = r
            st_l = (st or '').strip().lower()
            eff = _to_decimal(after_ret) if _to_decimal(after_ret) > 0 else _to_decimal(net_p)
            total_gross += _to_decimal(gross)
            total_comm += _to_decimal(comm)
            total_gst += _to_decimal(gst)
            total_tcs += _to_decimal(tcs)
            total_net += eff

            if st_l == 'completed':
                completed_count += 1
                completed_payable += eff
            elif st_l != 'cancelled':
                pending_count += 1
                pending_payable += eff
                matured = (
                    due_at is not None
                    and getattr(due_at, 'timestamp', lambda: 0)() <= now.timestamp()
                    and not bool(has_ret)
                    and _to_decimal(hold_amt) <= 0
                )
                if st_l == 'eligible' or matured:
                    eligible_count += 1
                    eligible_payable += eff

        return {
            'settlements_count': len(rows),
            'settlements_gross_amount': float(total_gross),
            'settlements_commission_amount': float(total_comm),
            'settlements_commission_gst': float(total_gst),
            'settlements_tcs_amount': float(total_tcs),
            'settlements_net_payable': float(total_net),
            'settlements_pending_count': pending_count,
            'settlements_pending_payable': float(pending_payable),
            'settlements_eligible_count': eligible_count,
            'settlements_eligible_payable': float(eligible_payable),
            'settlements_completed_count': completed_count,
            'settlements_completed_payable': float(completed_payable),
        }

    metrics.update(_safe_query(_settlement_stats, {
        'settlements_count': 0,
        'settlements_gross_amount': 0.0, 'settlements_commission_amount': 0.0,
        'settlements_commission_gst': 0.0, 'settlements_tcs_amount': 0.0,
        'settlements_net_payable': 0.0, 'settlements_pending_count': 0,
        'settlements_pending_payable': 0.0, 'settlements_eligible_count': 0,
        'settlements_eligible_payable': 0.0, 'settlements_completed_count': 0,
        'settlements_completed_payable': 0.0,
    }))

    # Open RMA Returns
    def _rma_stats():
        with conn.cursor() as cur:
            cur.execute("SELECT status, COALESCE(total_return_amount, 0) FROM return_requests")
            rows = cur.fetchall()
        open_rows = [r for r in rows if (r[0] or '').strip().upper() not in RMA_CLOSED_STATUSES]
        return {
            'total_rma_count': len(rows),
            'open_rma_count': len(open_rows),
            'open_rma_amount': float(sum((_to_decimal(r[1]) for r in open_rows), Decimal('0.00'))),
        }

    metrics.update(_safe_query(_rma_stats, {
        'total_rma_count': 0, 'open_rma_count': 0, 'open_rma_amount': 0.0,
    }))

    # Companies, Brands, Products, Fulfilments, Invoices, Wallet counts
    def _catalog_ops_stats():
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    SUM(CASE WHEN LOWER(COALESCE(status, '')) IN ('active', '1') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN LOWER(COALESCE(status, '')) IN ('active', '1') AND COALESCE(allow_purchase, 1) = 0 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN LOWER(COALESCE(status, '')) NOT IN ('active', '1') THEN 1 ELSE 0 END)
                FROM companies
            """)
            comp_row = cur.fetchone() or (0, 0, 0)

            cur.execute("""
                SELECT
                    SUM(CASE WHEN LOWER(COALESCE(type, '')) = 'registered' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN LOWER(COALESCE(type, '')) = 'processing' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN LOWER(COALESCE(type, '')) IN ('unregistred', 'unregistered', '') THEN 1 ELSE 0 END)
                FROM brands
            """)
            brand_row = cur.fetchone() or (0, 0, 0)

            cur.execute("""
                SELECT
                    SUM(CASE WHEN LOWER(COALESCE(status, '')) IN ('active', '1') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN LOWER(COALESCE(approval_status, '')) = 'pending_review' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN LOWER(COALESCE(approval_status, '')) = 'approved' THEN 1 ELSE 0 END)
                FROM products
            """)
            prod_row = cur.fetchone() or (0, 0, 0)

            cur.execute("SELECT COUNT(*) FROM invoices")
            inv_cnt = int((cur.fetchone() or (0,))[0])

            cur.execute("SELECT COUNT(*) FROM wallet")
            wal_cnt = int((cur.fetchone() or (0,))[0])

            cur.execute("SELECT COUNT(*) FROM seller_fulfilments")
            ful_cnt = int((cur.fetchone() or (0,))[0])

        return {
            'active_companies_count': int(comp_row[0] or 0),
            'demo_companies_count': int(comp_row[1] or 0),
            'inactive_companies_count': int(comp_row[2] or 0),
            'brands_registered_count': int(brand_row[0] or 0),
            'brands_processing_count': int(brand_row[1] or 0),
            'brands_unregistered_count': int(brand_row[2] or 0),
            'active_products_count': int(prod_row[0] or 0),
            'pending_review_products_count': int(prod_row[1] or 0),
            'approved_products_count': int(prod_row[2] or 0),
            'app_invoices_count': inv_cnt,
            'wallet_count': wal_cnt,
            'seller_fulfilments_count': ful_cnt,
        }

    metrics.update(_safe_query(_catalog_ops_stats, {
        'active_companies_count': 0, 'demo_companies_count': 0, 'inactive_companies_count': 0,
        'brands_registered_count': 0, 'brands_processing_count': 0, 'brands_unregistered_count': 0,
        'active_products_count': 0, 'pending_review_products_count': 0, 'approved_products_count': 0,
        'app_invoices_count': 0, 'wallet_count': 0, 'seller_fulfilments_count': 0,
    }))

    return metrics


def get_paid_orders_customer_revenue(customer_ids):
    """Exact Verified Paid revenue for a set of hostinger customer_ids (excludes Failed/Pending checkouts)."""
    if not customer_ids:
        return 0.0
    ids_list = [int(cid) for cid in customer_ids if cid]
    if not ids_list:
        return 0.0
    placeholders = ', '.join(['%s'] * len(ids_list))
    sql = f"""
        SELECT COALESCE(SUM(o.grandtotal), 0)
        FROM orders o
        LEFT JOIN (
            SELECT os1.order_no, os1.status
            FROM order_status os1
            INNER JOIN (
                SELECT order_no, MAX(id) AS max_id FROM order_status GROUP BY order_no
            ) os2 ON os1.id = os2.max_id
        ) los ON los.order_no = o.orderno
        WHERE o.customer_id IN ({placeholders})
          AND (
              LOWER(COALESCE(o.payment_status, '')) IN ('paid', 'success', 'completed')
              OR EXISTS (
                  SELECT 1 FROM transections ts
                  WHERE ts.order_no = o.orderno AND LOWER(COALESCE(ts.status, '')) = 'success'
              )
          )
          AND LOWER(COALESCE(los.status, '')) NOT LIKE '%%cancel%%'
          AND LOWER(COALESCE(los.status, '')) NOT LIKE '%%reject%%'
    """
    try:
        conn = connections['hostinger_db']
        with conn.cursor() as cur:
            cur.execute(sql, ids_list)
            row = cur.fetchone()
            return float(row[0] or 0.0) if row else 0.0
    except Exception:
        return 0.0


def get_filtered_enriched_orders(payment_filter='', status_filter='', query='', address_query=''):
    """
    Return enriched order dicts + live summary metrics for CRM Order Management (`/core/orders/`).
    """
    all_orders = _fetch_orders_snapshot()
    summary = compute_order_breakdown(all_orders)

    filtered = all_orders

    pf = (payment_filter or '').strip().lower()
    if pf in ('paid', 'success'):
        filtered = [o for o in filtered if o['is_paid']]
    elif pf == 'failed':
        filtered = [o for o in filtered if o['payment_bucket'] == 'failed']
    elif pf in ('pending', 'pending_checkout', 'initiated'):
        filtered = [o for o in filtered if o['payment_bucket'] == 'pending']
    elif pf in ('cancelled', 'cancel'):
        filtered = [o for o in filtered if o['payment_bucket'] == 'cancelled']
    elif pf == 'unpaid':
        filtered = [o for o in filtered if not o['is_paid']]

    sf = (status_filter or '').strip().lower()
    if sf:
        if sf in ('received', 'pending'):
            filtered = [o for o in filtered if o['pipeline_bucket'] == 'received' or (sf == 'pending' and o['payment_bucket'] == 'pending')]
        elif sf in ('processing', 'processed'):
            filtered = [o for o in filtered if o['pipeline_bucket'] == 'processing']
        elif sf in ('dispatched', 'shipped', 'in_transit', 'out_for_delivery'):
            filtered = [o for o in filtered if o['pipeline_bucket'] == 'dispatched']
        elif sf in ('delivered', 'completed'):
            filtered = [o for o in filtered if o['pipeline_bucket'] == 'delivered']
        elif sf in ('cancelled', 'rejected'):
            filtered = [o for o in filtered if o['pipeline_bucket'] == 'cancelled' or o['payment_bucket'] == 'cancelled']
        elif sf in ('returned', 'return'):
            filtered = [o for o in filtered if o['pipeline_bucket'] == 'returned']
        elif sf == 'failed':
            filtered = [o for o in filtered if o['payment_bucket'] == 'failed']
        else:
            filtered = [
                o for o in filtered
                if sf in (o.get('current_status') or '').lower() or sf in (o.get('latest_order_status') or '').lower()
            ]

    q = (query or '').strip().lower()
    if q:
        filtered = [
            o for o in filtered
            if q in str(o.get('orderno') or '').lower()
            or q in str(o.get('id') or '')
            or q in str(o.get('user_id') or '')
            or q in str(o.get('customer_id') or '')
            or q in (o.get('buyer_name') or '').lower()
            or q in (o.get('buyer_mobile') or '').lower()
            or q in (o.get('seller_company_name') or '').lower()
            or q in (o.get('seller_user_name') or '').lower()
            or q in (o.get('formatted_address') or '').lower()
        ]

    aq = (address_query or '').strip().lower()
    if aq:
        filtered = [
            o for o in filtered
            if aq in (o.get('formatted_address') or '').lower() or aq in str(o.get('address') or '').lower()
        ]

    return filtered, summary
