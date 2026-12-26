import re
from django.db import connections
from django.utils import timezone

from core.models import Customer, VerifiedGST
from core.services.hostinger_utils import SchemaSafeRow

GST_REGEX = re.compile(r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$')


def is_valid_gstin(gst_str):
    return bool(GST_REGEX.match(str(gst_str or '').strip().upper()))


def fetch_hostinger_buyer_gst_row(customer_id):
    """Schema-safe fetch of customers.* GST fields from hostinger_db."""
    try:
        conn = connections['hostinger_db']
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM customers WHERE id = %s LIMIT 1", [customer_id])
            cols = [c[0] for c in (cur.description or [])]
            row = cur.fetchone()
        if row:
            return SchemaSafeRow(dict(zip(cols, row)))
    except Exception:
        pass
    return None


def fetch_hostinger_buyer_gst_map(customer_ids):
    """Batch fetch gst_verified & gst_legal_name for buyer list without failing on older schemas."""
    if not customer_ids:
        return {}
    ids = [int(cid) for cid in customer_ids if cid]
    if not ids:
        return {}
    try:
        conn = connections['hostinger_db']
        ph = ', '.join(['%s'] * len(ids))
        with conn.cursor() as cur:
            cur.execute(f"SELECT * FROM customers WHERE id IN ({ph})", ids)
            cols = [c[0] for c in (cur.description or [])]
            rows = cur.fetchall()
        out = {}
        for row in rows:
            d = dict(zip(cols, row))
            raw_v = d.get('gst_verified')
            verified = str(raw_v or '').strip().lower() in ('1', 'true', 'yes') or bool(d.get('gst_verified_at'))
            out[int(d['id'])] = {
                'gst_verified': verified,
                'gst_legal_name': d.get('gst_legal_name') or '',
                'gst_status': d.get('gst_status') or '',
            }
        return out
    except Exception:
        return {}


def verify_and_sync_buyer_gst(customer_id, raw_gst, verifier_fn=None):
    """
    Verify a 15-digit GSTIN and persist verified GST details across:
      1. Hostinger MySQL `customers` (shared with App & Laravel Admin)
      2. CRM `VerifiedGST` & local `Customer` (if linked)
    Returns (ok: bool, message: str, gst_data: dict).
    """
    gst = str(raw_gst or '').strip().upper()
    if not is_valid_gstin(gst):
        return (False, "Please enter a valid 15-digit GSTIN (e.g. 08AAACA3622K1ZV).", {})

    if verifier_fn is None:
        from core.mobile_api_utils import verify_gst_for_mobile
        verifier_fn = verify_gst_for_mobile

    ok, gst_data, err = verifier_fn(gst)
    if not ok:
        return (False, err or "GST verification failed. Please double-check the GSTIN.", {})

    gst_data = gst_data or {}
    addr = gst_data.get('address') if isinstance(gst_data.get('address'), dict) else {}
    full_addr = (addr.get('full') or '').strip()
    legal_name = (gst_data.get('legal_name') or '').strip()
    trade_name = (gst_data.get('business_name') or gst_data.get('trade_name') or legal_name).strip()
    gst_status = (gst_data.get('status') or 'Active').strip()
    taxpayer_type = (gst_data.get('taxpayer_type') or 'Regular').strip()
    reg_date = (gst_data.get('registration_date') or '').strip()

    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. Record in CRM VerifiedGST registry
    VerifiedGST.objects.get_or_create(gst_number=gst)

    # 2. Update Hostinger customers table schema-safely
    cust_row = None
    try:
        conn = connections['hostinger_db']
        with conn.cursor() as cur:
            cur.execute("SHOW COLUMNS FROM customers")
            existing_cols = {str(r[0]) for r in cur.fetchall() if r and r[0]}
            cur.execute("SELECT mobile, whatsappno FROM customers WHERE id = %s LIMIT 1", [customer_id])
            cust_row = cur.fetchone()

            candidate_updates = {
                'gstorpan': gst,
                'gst_verified': 1,
                'gst_legal_name': legal_name or None,
                'gst_trade_name': trade_name or None,
                'gst_status': gst_status,
                'gst_taxpayer_type': taxpayer_type,
                'gst_registration_date': reg_date,
                'gst_constitution': (gst_data.get('constitution_of_business') or gst_data.get('constitution') or '').strip() or None,
                'gst_nature_of_business': (gst_data.get('nature_of_business') or '').strip() or None,
                'gst_state_jurisdiction': (gst_data.get('state_jurisdiction') or '').strip() or None,
                'gst_central_jurisdiction': (gst_data.get('central_jurisdiction') or '').strip() or None,
                'gst_einvoice_status': (gst_data.get('einvoice_status') or '').strip() or None,
                'gst_address': full_addr or None,
                'gst_verified_at': now_str,
                'gst_provider': (gst_data.get('provider') or 'crm_manual_verify').strip(),
                'updated_at': now_str,
            }
            filtered = {k: v for k, v in candidate_updates.items() if k in existing_cols}
            if filtered:
                set_sql = ', '.join(f"{col} = %s" for col in filtered.keys())
                params = list(filtered.values()) + [customer_id]
                cur.execute(f"UPDATE customers SET {set_sql} WHERE id = %s", params)
    except Exception as exc:
        return (False, f"GST verified but failed to sync shared database: {exc}", gst_data)

    # 3. Also sync linked CRM local Customer record if found by mobile/whatsapp
    if cust_row:
        phones = [str(p).strip() for p in cust_row if p]
        variants = set(phones)
        for p in list(phones):
            digits = ''.join(ch for ch in p if ch.isdigit())
            if len(digits) >= 10:
                tail = digits[-10:]
                variants.update({tail, f"91{tail}", f"+91{tail}"})
        for crm_c in Customer.objects.filter(phone__in=variants):
            crm_c.gst_number = gst
            crm_c.is_gst_verified = True
            if trade_name or legal_name:
                crm_c.company_name = trade_name or legal_name
            if full_addr and not crm_c.address:
                crm_c.address = full_addr
            crm_c.save()

    return (True, f"Buyer GSTIN {gst} verified and synced across CRM, Backend & App.", gst_data)
