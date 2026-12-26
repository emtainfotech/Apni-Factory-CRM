import json
import re
from django.db import connections
from django.utils import timezone

from authentication.models import Notification, User
from core.models import CompanyAssignment, Customer, VerifiedGST
from core.services.hostinger_utils import SchemaSafeRow
from core.services.order_detail_service import format_ist_str
from core.services.product_detail_service import (
    _to_float,
    _to_int,
    normalize_brand_tm_status,
)

PORTAL_STORAGE_PREFIX = "https://portal.apnifactory.co.in/storage/"
GST_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$")


def is_company_active(status_val):
    """Normalize MySQL companies.status which may be 'Active'/'Deactive', '1'/'0', or 1/0."""
    return str(status_val if status_val is not None else "").strip().lower() in ("1", "active", "true")


def is_purchase_allowed(val):
    """Normalize allow_purchase (defaults True when column absent or NULL)."""
    if val is None or val == "":
        return True
    return str(val).strip().lower() in ("1", "true", "yes", "active")


def resolve_company_media_url(raw_path):
    """Resolve Company logo/banner path into a public URL matching Backend Helper::imageUrl."""
    if not raw_path:
        return ""
    trimmed = str(raw_path).strip()
    if not trimmed or trimmed.lower() in ("default.png", "null", "none"):
        return ""
    if trimmed.startswith(("http://", "https://")):
        return trimmed.replace(" ", "%20")
    clean = trimmed.lstrip("/")
    for prefix in ("storage/app/public/", "app/public/", "storage/"):
        if clean.startswith(prefix):
            clean = clean[len(prefix):]
    return (PORTAL_STORAGE_PREFIX + clean).replace(" ", "%20")


def _get_table_columns(conn, table_name):
    """Return set of column names for a table on either MySQL or SQLite."""
    try:
        with conn.cursor() as cur:
            vendor = getattr(conn, "vendor", "")
            if vendor == "sqlite":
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


def _fetch_one_safe(conn, sql, params=None):
    rows = _fetch_all_safe(conn, sql, params)
    return rows[0] if rows else None


def fetch_staff_only_user_ids():
    """
    Return user_ids belonging to seller_staff who do NOT own a company in companies.
    Used to exclude seller staff accounts from the CRM Sellers directory while keeping
    all staff members visible inside their parent Company Profile.
    """
    conn = connections["hostinger_db"]
    sql = """
        SELECT DISTINCT ss.user_id
        FROM seller_staff ss
        LEFT JOIN companies c ON c.user_id = ss.user_id
        WHERE c.id IS NULL AND ss.user_id IS NOT NULL
    """
    rows = _fetch_all_safe(conn, sql)
    out = set()
    for r in rows:
        uid = r.get("user_id")
        if uid is not None:
            try:
                out.add(int(uid))
            except (TypeError, ValueError):
                pass
    return out


def fetch_parent_companies_for_staff_user(user_id):
    """If a user is a seller staff member, return parent company summaries."""
    conn = connections["hostinger_db"]
    sql = """
        SELECT ss.id AS staff_id, ss.company_id, ss.is_active,
               c.name AS company_name, c.user_id AS owner_user_id,
               sr.name AS role_name, sr.label AS role_label
        FROM seller_staff ss
        LEFT JOIN companies c ON c.id = ss.company_id
        LEFT JOIN seller_roles sr ON sr.id = ss.seller_role_id
        WHERE ss.user_id = %s
        ORDER BY ss.id DESC
    """
    return _fetch_all_safe(conn, sql, [int(user_id)])


def fetch_company_staff_list(company_id):
    """Fetch all seller staff members belonging to a company, with role and IST timestamps."""
    conn = connections["hostinger_db"]
    sql = """
        SELECT ss.id, ss.company_id, ss.user_id, ss.seller_role_id, ss.invited_by,
               ss.is_active, ss.activated_at, ss.deactivated_at, ss.created_at,
               u.name AS user_name, u.email AS user_email,
               sr.name AS role_name, sr.label AS role_label,
               inv.name AS invited_by_name
        FROM seller_staff ss
        LEFT JOIN users u ON u.id = ss.user_id
        LEFT JOIN seller_roles sr ON sr.id = ss.seller_role_id
        LEFT JOIN users inv ON inv.id = ss.invited_by
        WHERE ss.company_id = %s
        ORDER BY ss.is_active DESC, ss.id DESC
    """
    rows = _fetch_all_safe(conn, sql, [int(company_id)])
    staff = []
    for r in rows:
        active = str(r.get("is_active") if r.get("is_active") is not None else "1").strip().lower() in ("1", "true", "yes")
        staff.append({
            "id": r.get("id"),
            "company_id": r.get("company_id"),
            "user_id": r.get("user_id"),
            "name": r.get("user_name") or f"User #{r.get('user_id')}",
            "email": r.get("user_email") or "-",
            "role_name": r.get("role_name") or "staff",
            "role_label": r.get("role_label") or (r.get("role_name") or "Staff").replace("_", " ").title(),
            "invited_by_name": r.get("invited_by_name") or "Company Owner",
            "is_active": active,
            "activated_at_ist": format_ist_str(r.get("activated_at")) if r.get("activated_at") else "-",
            "deactivated_at_ist": format_ist_str(r.get("deactivated_at")) if r.get("deactivated_at") else "-",
            "created_at_ist": format_ist_str(r.get("created_at")) if r.get("created_at") else "-",
        })
    return staff


def fetch_company_staff_counts(company_ids):
    """Batch fetch total staff counts keyed by company_id."""
    ids = [int(cid) for cid in (company_ids or []) if cid]
    if not ids:
        return {}
    conn = connections["hostinger_db"]
    ph = ", ".join(["%s"] * len(ids))
    rows = _fetch_all_safe(
        conn,
        f"SELECT company_id, COUNT(*) AS cnt FROM seller_staff WHERE company_id IN ({ph}) GROUP BY company_id",
        ids,
    )
    out = {}
    for r in rows:
        try:
            out[int(r.get("company_id"))] = int(r.get("cnt") or 0)
        except (KeyError, TypeError, ValueError):
            pass
    return out


def fetch_main_categories_list():
    conn = connections["hostinger_db"]
    rows = _fetch_all_safe(conn, "SELECT id, name, status FROM main_categories ORDER BY sequence ASC, name ASC")
    if not rows:
        rows = _fetch_all_safe(conn, "SELECT id, name, status FROM main_categories ORDER BY name ASC")
    return rows


def fetch_main_categories_map():
    return {int(r.get("id")): (r.get("name") or f"Category #{r.get('id')}") for r in fetch_main_categories_list() if r.get("id")}


def fetch_companies_raw(search="", status="", purchase_mode="", maincategory_id="", company_ids=None):
    """Schema-safe fetch of companies from hostinger_db with optional SQL filters."""
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "companies")
    if not cols:
        return []

    where_clauses = []
    params = []

    if company_ids is not None:
        ids = [int(i) for i in company_ids if i]
        if not ids:
            return []
        ph = ", ".join(["%s"] * len(ids))
        where_clauses.append(f"c.id IN ({ph})")
        params.extend(ids)

    q = str(search or "").strip()
    if q:
        search_fields = ["c.name", "c.email", "c.mobile", "c.gst", "c.city", "c.state", "u.name"]
        if "gst_legal_name" in cols:
            search_fields.append("c.gst_legal_name")
        if "gst_trade_name" in cols:
            search_fields.append("c.gst_trade_name")
        like = f"%{q}%"
        or_parts = [f"COALESCE({f}, '') LIKE %s" for f in search_fields]
        if q.isdigit():
            or_parts.append("c.id = %s")
            params.extend([like] * len(search_fields) + [int(q)])
        else:
            params.extend([like] * len(search_fields))
        where_clauses.append("(" + " OR ".join(or_parts) + ")")

    st = str(status or "").strip().lower()
    if st in ("1", "active"):
        where_clauses.append("LOWER(CAST(c.status AS CHAR)) IN ('1', 'active', 'true')")
    elif st in ("0", "inactive", "deactive"):
        where_clauses.append("LOWER(CAST(c.status AS CHAR)) NOT IN ('1', 'active', 'true')")

    pm = str(purchase_mode or "").strip().lower()
    if pm and "allow_purchase" in cols:
        if pm in ("1", "live", "purchasable"):
            where_clauses.append("(c.allow_purchase IS NULL OR c.allow_purchase = 1)")
        elif pm in ("0", "demo", "paused"):
            where_clauses.append("c.allow_purchase = 0")

    if maincategory_id and str(maincategory_id).isdigit():
        where_clauses.append("c.maincategory_id = %s")
        params.append(int(maincategory_id))

    where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    sql = f"""
        SELECT c.*, u.name AS owner_name, u.email AS owner_email
        FROM companies c
        LEFT JOIN users u ON u.id = c.user_id
        {where_sql}
        ORDER BY c.id DESC
    """
    return _fetch_all_safe(conn, sql, params)


def fetch_single_company_raw(company_id):
    conn = connections["hostinger_db"]
    sql = """
        SELECT c.*, u.name AS owner_name, u.email AS owner_email, u.created_at AS owner_created_at
        FROM companies c
        LEFT JOIN users u ON u.id = c.user_id
        WHERE c.id = %s
        LIMIT 1
    """
    return _fetch_one_safe(conn, sql, [int(company_id)])


def fetch_companies_by_user(user_id):
    """Schema-safe fetch of all companies owned by a specific seller user_id."""
    conn = connections["hostinger_db"]
    sql = """
        SELECT c.*, u.name AS owner_name, u.email AS owner_email, u.created_at AS owner_created_at
        FROM companies c
        LEFT JOIN users u ON u.id = c.user_id
        WHERE c.user_id = %s
        ORDER BY c.id DESC
    """
    return _fetch_all_safe(conn, sql, [int(user_id)])


def parse_gst_address_items(raw_details):
    """Parse gst_address_details JSON/dict into readable [(Label, Value), ...] pairs."""
    if not raw_details:
        return []
    data = raw_details
    if isinstance(raw_details, str):
        try:
            data = json.loads(raw_details)
        except Exception:
            return []
    if not isinstance(data, dict):
        return []
    items = []
    for k, v in data.items():
        val = str(v or "").strip()
        if val:
            label = str(k).replace("_", " ").strip().title()
            items.append((label, val))
    return items


def build_enriched_company_detail(company_row, main_cat_map=None, assignment_map=None, verified_gst_set=None):
    """Build a complete presentation dict for a Company (used on Company Profile & Seller Profile)."""
    conn = connections["hostinger_db"]
    cid = int(company_row.get("id"))
    uid = _to_int(company_row.get("user_id"), 0)

    if main_cat_map is None:
        main_cat_map = fetch_main_categories_map()

    if assignment_map is None:
        assignment = CompanyAssignment.objects.select_related("assigned_to").filter(company_id=cid).first()
    else:
        assignment = assignment_map.get(cid)

    gst_val = str(company_row.get("gst") or "").strip().upper()
    if verified_gst_set is None:
        is_verified_in_crm = bool(gst_val and VerifiedGST.objects.filter(gst_number=gst_val).exists())
    else:
        is_verified_in_crm = bool(gst_val and gst_val in verified_gst_set)
    gst_verified = bool(company_row.get("gst_verified_at")) or is_verified_in_crm

    staff_members = fetch_company_staff_list(cid)

    brands_raw = _fetch_all_safe(conn, "SELECT * FROM brands WHERE company_id = %s ORDER BY id DESC", [cid])
    brands = []
    for b in brands_raw:
        tm_label, tm_badge = normalize_brand_tm_status(b.get("type"), b.get("trademarkno"))
        b_active = is_company_active(b.get("status"))
        brands.append({
            "id": b.get("id"),
            "name": b.get("name") or f"Brand #{b.get('id')}",
            "type": b.get("type") or "",
            "trademarkno": b.get("trademarkno") or "-",
            "tm_label": tm_label,
            "tm_badge": tm_badge,
            "is_active": b_active,
            "adminresponse": b.get("adminresponse") or "",
            "created_at_ist": format_ist_str(b.get("created_at")) if b.get("created_at") else "-",
        })

    bank_rows = _fetch_all_safe(
        conn,
        "SELECT * FROM bank_details WHERE company_id = %s OR (user_id = %s AND user_id > 0) ORDER BY isprimary DESC, id DESC",
        [cid, uid],
    )

    prod_row = _fetch_one_safe(
        conn,
        """
        SELECT COUNT(*) AS total_products,
               SUM(CASE WHEN LOWER(CAST(status AS CHAR)) IN ('1', 'active', 'true') THEN 1 ELSE 0 END) AS active_products
        FROM products
        WHERE company_id = %s OR (user_id = %s AND user_id > 0)
        """,
        [cid, uid],
    )
    order_row = _fetch_one_safe(
        conn,
        """
        SELECT COUNT(DISTINCT order_id) AS total_orders
        FROM orderdetail
        WHERE company_id = %s
        """,
        [cid],
    )
    if not order_row or _to_int(order_row.get("total_orders"), 0) == 0:
        if uid > 0:
            order_row = _fetch_one_safe(
                conn,
                "SELECT COUNT(*) AS total_orders FROM orders WHERE seller_id = %s OR user_id = %s",
                [uid, uid],
            )

    audit_logs_raw = _fetch_all_safe(
        conn,
        "SELECT * FROM company_audit_logs WHERE company_id = %s ORDER BY id DESC LIMIT 15",
        [cid],
    )
    audit_logs = []
    for log in audit_logs_raw:
        audit_logs.append({
            "title": log.get("title") or log.get("action_type") or "Update",
            "description": log.get("description") or "",
            "actor_name": log.get("actor_name") or "System",
            "actor_role": str(log.get("actor_role") or "").upper(),
            "created_at_ist": format_ist_str(log.get("created_at")) if log.get("created_at") else "-",
        })

    mid = _to_int(company_row.get("maincategory_id"), 0)
    main_cat_name = main_cat_map.get(mid, f"Category #{mid}" if mid else "Not Set")

    gst_addr_items = parse_gst_address_items(company_row.get("gst_address_details"))
    if company_row.get("gst_address_details") and isinstance(company_row.get("gst_address_details"), dict):
        full_gst_address = company_row.get("gst_address_details").get("full") or ""
    else:
        try:
            parsed = json.loads(company_row.get("gst_address_details") or "{}")
            full_gst_address = parsed.get("full", "") if isinstance(parsed, dict) else ""
        except Exception:
            full_gst_address = ""

    return {
        "company": company_row,
        "id": cid,
        "name": company_row.get("name") or f"Company #{cid}",
        "user_id": uid,
        "owner_name": company_row.get("owner_name") or f"Seller #{uid}",
        "owner_email": company_row.get("owner_email") or company_row.get("email") or "-",
        "is_active": is_company_active(company_row.get("status")),
        "is_purchasable": is_purchase_allowed(company_row.get("allow_purchase")),
        "logo_url": resolve_company_media_url(company_row.get("logo")),
        "banner_url": resolve_company_media_url(company_row.get("photo")),
        "maincategory_id": mid,
        "main_category_name": main_cat_name,
        "email": company_row.get("email") or "-",
        "mobile": company_row.get("mobile") or "-",
        "crn": company_row.get("crn") or "-",
        "minordervalue": _to_float(company_row.get("minordervalue"), 0.0),
        "comission": _to_float(company_row.get("comission"), 0.0),
        "address": company_row.get("address") or full_gst_address or "-",
        "city": company_row.get("city") or "-",
        "state": company_row.get("state") or "-",
        "pincode": company_row.get("pincode") or "-",
        "restricted_city": company_row.get("restricted_city") or "None",
        "gst": gst_val or "-",
        "gst_verified": gst_verified,
        "gst_legal_name": company_row.get("gst_legal_name") or "-",
        "gst_trade_name": company_row.get("gst_trade_name") or "-",
        "gst_status": company_row.get("gst_status") or ("Verified" if gst_verified else "Not Synced"),
        "gst_taxpayer_type": company_row.get("gst_taxpayer_type") or "-",
        "gst_registration_date": company_row.get("gst_registration_date") or "-",
        "gst_constitution": company_row.get("gst_constitution") or "-",
        "gst_nature_of_business": company_row.get("gst_nature_of_business") or "-",
        "gst_state_jurisdiction": company_row.get("gst_state_jurisdiction") or "-",
        "gst_central_jurisdiction": company_row.get("gst_central_jurisdiction") or "-",
        "gst_einvoice_status": company_row.get("gst_einvoice_status") or "-",
        "gst_cancellation_date": company_row.get("gst_cancellation_date") or "-",
        "gst_last_updated_date": company_row.get("gst_last_updated_date") or "-",
        "gst_provider": (company_row.get("gst_provider") or "").upper() or "-",
        "gst_verified_at_ist": format_ist_str(company_row.get("gst_verified_at")) if company_row.get("gst_verified_at") else "-",
        "gst_address_items": gst_addr_items,
        "created_at_ist": format_ist_str(company_row.get("created_at")) if company_row.get("created_at") else "-",
        "updated_at_ist": format_ist_str(company_row.get("updated_at")) if company_row.get("updated_at") else "-",
        "staff_members": staff_members,
        "staff_count": len(staff_members),
        "brands": brands,
        "brands_count": len(brands),
        "bank_details": bank_rows,
        "products_count": _to_int(prod_row.get("total_products") if prod_row else 0, 0),
        "active_products_count": _to_int(prod_row.get("active_products") if prod_row else 0, 0),
        "orders_count": _to_int(order_row.get("total_orders") if order_row else 0, 0),
        "audit_logs": audit_logs,
        "assignment": assignment,
        "assigned_to": assignment.assigned_to if assignment else None,
        "assigned_to_id": assignment.assigned_to_id if assignment else None,
        "crm_notes": assignment.crm_notes if assignment else "",
    }


def get_assignable_crm_employees():
    """Return active CRM users (employees, managers, admins) eligible to manage companies."""
    return list(
        User.objects.filter(is_active=True, is_employee_active=True)
        .order_by("role", "first_name", "username")
    )


def assign_company_to_employee(company_id, employee_id, company_name=None, crm_notes=None, actor=None):
    """
    Assign (or unassign if employee_id is empty) an Application Company to a CRM Employee
    via CompanyAssignment, and notify the newly assigned employee.
    """
    cid = int(company_id)
    raw_name = (company_name or "").strip()
    if not raw_name:
        row = fetch_single_company_raw(cid)
        raw_name = (row.get("name") if row else None) or f"Company #{cid}"

    emp = None
    if employee_id not in (None, "", "0", 0):
        emp = User.objects.filter(pk=int(employee_id), is_active=True).first()
        if not emp:
            return (False, "Selected CRM employee was not found or is inactive.", None)

    assignment, _ = CompanyAssignment.objects.get_or_create(
        company_id=cid,
        defaults={"company_name": raw_name},
    )
    previous_assignee_id = assignment.assigned_to_id
    assignment.company_name = raw_name
    assignment.assigned_to = emp
    if crm_notes is not None:
        assignment.crm_notes = crm_notes.strip()
    assignment.save()

    if emp and emp.id != previous_assignee_id:
        actor_name = actor.get_display_name() if actor else "Admin"
        Notification.objects.create(
            recipient=emp,
            message=f"Company Assigned by {actor_name}: {raw_name}",
            url=f"/employee/companies/{cid}/",
        )

    if emp:
        return (True, f"{raw_name} assigned to {emp.get_display_name()}.", assignment)
    return (True, f"Assignment cleared for {raw_name}.", assignment)


def update_company_fields_safe(company_id, post_data):
    """Schema-safe update for Hostinger companies record from CRM modals."""
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "companies")
    if not cols:
        return False

    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")
    min_order_val = _to_float(post_data.get("minordervalue"), 0.0)
    commission_val = _to_float(post_data.get("comission"), 0.0)
    allow_purchase_raw = post_data.get("allow_purchase")
    allow_purchase_val = 1 if str(allow_purchase_raw or "1").strip().lower() in ("1", "true", "on", "yes") else 0
    status_val = 1 if str(post_data.get("status") or "0").strip().lower() in ("1", "active", "true") else 0

    candidates = {
        "name": (post_data.get("name") or "").strip(),
        "status": status_val,
        "email": (post_data.get("email") or "").strip(),
        "mobile": (post_data.get("mobile") or "").strip(),
        "maincategory_id": _to_int(post_data.get("maincategory_id"), 0),
        "gst": (post_data.get("gst") or "").strip().upper(),
        "crn": (post_data.get("crn") or "").strip(),
        "minordervalue": min_order_val,
        "comission": commission_val,
        "allow_purchase": allow_purchase_val,
        "address": (post_data.get("address") or "").strip(),
        "city": (post_data.get("city") or "").strip(),
        "state": (post_data.get("state") or "").strip(),
        "pincode": (post_data.get("pincode") or "").strip(),
        "restricted_city": (post_data.get("restricted_city") or "").strip(),
        "updated_at": now_str,
    }
    updates = {k: v for k, v in candidates.items() if k in cols}
    if not updates:
        return False

    set_sql = ", ".join(f"{k} = %s" for k in updates.keys())
    params = list(updates.values()) + [int(company_id)]
    with conn.cursor() as cur:
        cur.execute(f"UPDATE companies SET {set_sql} WHERE id = %s", params)

    CompanyAssignment.objects.filter(company_id=int(company_id)).update(
        company_name=candidates["name"] or f"Company #{company_id}"
    )
    return True


def verify_and_sync_company_gst(company_id, raw_gst=None, verifier_fn=None):
    """
    Verify a company's GSTIN live and persist extended GST & principal address fields
    back into hostinger_db.companies + CRM VerifiedGST.
    """
    company = fetch_single_company_raw(company_id)
    if not company:
        return (False, "Company not found.", {})

    gst = str(raw_gst or company.get("gst") or "").strip().upper()
    if not GST_REGEX.match(gst):
        return (False, "Please enter a valid 15-digit GSTIN before verifying.", {})

    if verifier_fn is None:
        from core.mobile_api_utils import verify_gst_for_mobile
        verifier_fn = verify_gst_for_mobile

    ok, gst_data, err = verifier_fn(gst)
    if not ok:
        return (False, err or "GST verification failed.", {})

    gst_data = gst_data or {}
    VerifiedGST.objects.get_or_create(gst_number=gst)

    addr = gst_data.get("address") if isinstance(gst_data.get("address"), dict) else {}
    full_addr = (addr.get("full") or "").strip()
    city = (addr.get("city") or "").strip()
    state = (addr.get("state") or "").strip()
    pincode = (addr.get("pincode") or "").strip()

    legal_name = (gst_data.get("legal_name") or "").strip()
    trade_name = (gst_data.get("business_name") or gst_data.get("trade_name") or legal_name).strip()
    nature = gst_data.get("nature_of_business")
    if isinstance(nature, (list, tuple)):
        nature = ", ".join(str(x) for x in nature if x)

    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "companies")

    candidates = {
        "gst": gst,
        "name": trade_name or legal_name or company.get("name"),
        "gst_legal_name": legal_name or None,
        "gst_trade_name": trade_name or None,
        "gst_status": (gst_data.get("status") or "Active").strip(),
        "gst_taxpayer_type": (gst_data.get("taxpayer_type") or "Regular").strip(),
        "gst_registration_date": (gst_data.get("registration_date") or "").strip() or None,
        "gst_constitution": (gst_data.get("constitution_of_business") or gst_data.get("constitution") or "").strip() or None,
        "gst_nature_of_business": (str(nature or "").strip()) or None,
        "gst_state_jurisdiction": (gst_data.get("state_jurisdiction") or "").strip() or None,
        "gst_central_jurisdiction": (gst_data.get("central_jurisdiction") or "").strip() or None,
        "gst_einvoice_status": (gst_data.get("einvoice_status") or "").strip() or None,
        "gst_cancellation_date": (gst_data.get("cancellation_date") or "").strip() or None,
        "gst_last_updated_date": (gst_data.get("last_updated_date") or "").strip() or None,
        "gst_address_details": json.dumps(addr, ensure_ascii=False) if addr else None,
        "gst_verified_at": now_str,
        "gst_provider": (gst_data.get("provider") or "crm_sprintverify").strip(),
        "address": full_addr or company.get("address"),
        "city": city or company.get("city"),
        "state": state or company.get("state"),
        "pincode": pincode or company.get("pincode"),
        "updated_at": now_str,
    }
    updates = {k: v for k, v in candidates.items() if k in cols}
    if updates:
        set_sql = ", ".join(f"{k} = %s" for k in updates.keys())
        params = list(updates.values()) + [int(company_id)]
        with conn.cursor() as cur:
            cur.execute(f"UPDATE companies SET {set_sql} WHERE id = %s", params)

    return (True, f"GST {gst} verified and company profile updated.", gst_data)
