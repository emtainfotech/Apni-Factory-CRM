import os
import uuid
from datetime import date as dt_date, datetime
from django.conf import settings
from django.db import connections
from django.utils import timezone

from core.services.company_service import (
    _fetch_all_safe,
    _get_table_columns,
    is_company_active,
    resolve_company_media_url,
)
from core.services.order_detail_service import format_ist_str, to_ist_datetime
from core.services.product_detail_service import _to_int

PLACEMENT_TOP_HERO = "top_hero"
PLACEMENT_BELOW_TOP_PRODUCTS = "below_top_products"

SIZE_TOP_HERO = "1200 × 500 px"
SIZE_BELOW_TOP_PRODUCTS = "1200 × 360 px"

PLACEMENT_OPTIONS = [
    (PLACEMENT_TOP_HERO, f"Slot 1: Starting Hero Slider (Home Top — {SIZE_TOP_HERO})"),
    (PLACEMENT_BELOW_TOP_PRODUCTS, f"Slot 2: Advertisement Banner (Below Top Products — {SIZE_BELOW_TOP_PRODUCTS})"),
]

TARGET_TYPE_OPTIONS = [
    ("none", "No Click Redirect (Display Only)"),
    ("company", "Factory / Seller Storefront (Company)"),
    ("main_category", "Main Category Page"),
    ("category", "Product Category Catalogue"),
    ("brand", "Brand Storefront Page"),
    ("product", "Specific Product Detail Page"),
    ("custom_url", "Custom Web / Deep Link URL"),
]

AD_SCREEN_OPTIONS = [
    ("HomeScreen", "HomeScreen"),
    ("CategoryScreen", "CategoryScreen"),
    ("CompanyScreen", "CompanyScreen"),
]


def recommended_size_for_placement(placement):
    if str(placement or "").strip() == PLACEMENT_BELOW_TOP_PRODUCTS:
        return SIZE_BELOW_TOP_PRODUCTS
    return SIZE_TOP_HERO


def generate_cta_link(target_type, target_id=None, custom_url=None):
    t = str(target_type or "").strip()
    if not t or t == "none":
        return ""
    if t == "custom_url":
        return str(custom_url or "").strip()
    tid = _to_int(target_id, 0)
    if tid <= 0:
        return ""
    mapping = {
        "company": f"apnifactory://company/{tid}",
        "main_category": f"apnifactory://main-category/{tid}",
        "category": f"apnifactory://category/{tid}",
        "brand": f"apnifactory://brand/{tid}",
        "product": f"apnifactory://product/{tid}",
    }
    return mapping.get(t, "")


def resolve_target_label(conn, target_type, target_id):
    tid = _to_int(target_id, 0)
    if tid <= 0:
        return ""
    table_map = {
        "company": "companies",
        "main_category": "main_categories",
        "category": "categories",
        "brand": "brands",
        "product": "products",
    }
    tbl = table_map.get(str(target_type or "").strip())
    if not tbl:
        return ""
    rows = _fetch_all_safe(conn, f"SELECT name FROM {tbl} WHERE id = %s LIMIT 1", [tid])
    return (rows[0].get("name") or "") if rows else ""


def fetch_target_entities_catalog():
    """Return selectable entities keyed by target_type for cascading CTA Link Generator."""
    conn = connections["hostinger_db"]
    return {
        "company": [{"id": _to_int(r.get("id")), "name": r.get("name")} for r in _fetch_all_safe(conn, "SELECT id, name FROM companies ORDER BY name ASC") if r.get("id")],
        "main_category": [{"id": _to_int(r.get("id")), "name": r.get("name")} for r in _fetch_all_safe(conn, "SELECT id, name FROM main_categories ORDER BY name ASC") if r.get("id")],
        "category": [{"id": _to_int(r.get("id")), "name": r.get("name")} for r in _fetch_all_safe(conn, "SELECT id, name FROM categories ORDER BY name ASC") if r.get("id")],
        "brand": [{"id": _to_int(r.get("id")), "name": r.get("name")} for r in _fetch_all_safe(conn, "SELECT id, name FROM brands ORDER BY name ASC") if r.get("id")],
        "product": [{"id": _to_int(r.get("id")), "name": r.get("name")} for r in _fetch_all_safe(conn, "SELECT id, name FROM products ORDER BY name ASC LIMIT 500") if r.get("id")],
    }


def _parse_dt_or_date(val):
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, dt_date):
        return val
    raw = str(val).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    return None


def _compute_schedule_state(is_active, start_val, end_val, today_ist=None):
    if today_ist is None:
        today_ist = timezone.localdate()
    start_dt = _parse_dt_or_date(start_val)
    end_dt = _parse_dt_or_date(end_val)
    start_date = start_dt.date() if isinstance(start_dt, datetime) else start_dt
    end_date = end_dt.date() if isinstance(end_dt, datetime) else end_dt
    if end_date and end_date < today_ist:
        return ("Expired", "danger")
    if start_date and start_date > today_ist:
        return ("Upcoming", "info")
    if is_active:
        return ("Live", "success")
    return ("Paused", "secondary")


def _format_dt_input(val):
    dt = _parse_dt_or_date(val)
    if not dt:
        return ""
    if isinstance(dt, datetime):
        return dt.strftime("%Y-%m-%dT%H:%M")
    return dt.strftime("%Y-%m-%dT00:00")


def _format_date_input(val):
    dt = _parse_dt_or_date(val)
    if not dt:
        return ""
    return dt.strftime("%Y-%m-%d")


def _status_db_value(conn, table_name, make_active):
    """Return 'Active'/'Deactive' for string status columns or 1/0 for numeric columns."""
    try:
        with conn.cursor() as cur:
            if getattr(conn, "vendor", "") == "sqlite":
                cur.execute(f"PRAGMA table_info({table_name})")
                for r in cur.fetchall():
                    if len(r) > 2 and r[1] == "status" and "int" in str(r[2]).lower():
                        return 1 if make_active else 0
                return "Active" if make_active else "Deactive"
            cur.execute(f"SHOW COLUMNS FROM {table_name} LIKE 'status'")
            row = cur.fetchone()
            if row and "int" in str(row[1]).lower():
                return 1 if make_active else 0
    except Exception:
        pass
    return "Active" if make_active else "Deactive"


def save_uploaded_banner_image(uploaded_file, subdir="silder", request=None):
    if not uploaded_file:
        return ""
    ext = os.path.splitext(uploaded_file.name)[1].lower() or ".png"
    filename = f"{subdir}_{uuid.uuid4().hex[:12]}{ext}"
    rel_path = f"{subdir}/{filename}"
    abs_path = os.path.join(settings.MEDIA_ROOT, subdir, filename)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb+") as dst:
        for chunk in uploaded_file.chunks():
            dst.write(chunk)
    media_url = f"{settings.MEDIA_URL.rstrip('/')}/{rel_path}"
    if request is not None:
        try:
            return request.build_absolute_uri(media_url)
        except Exception:
            pass
    return media_url


def fetch_unified_banners_and_sliders(query="", status_filter="", placement_filter="", screen_filter=""):
    """
    Fetch both Admin-Panel `sliders` (Starting Hero 1200x500 & Below Top Products 1200x360)
    and legacy `advertisements` for the unified CRM Banners & Sliders page.
    """
    conn = connections["hostinger_db"]
    today_ist = timezone.localdate()

    cat_map = {_to_int(r.get("id")): (r.get("name") or "") for r in _fetch_all_safe(conn, "SELECT id, name FROM categories")}
    main_cat_map = {_to_int(r.get("id")): (r.get("name") or "") for r in _fetch_all_safe(conn, "SELECT id, name FROM main_categories")}
    comp_map = {_to_int(r.get("id")): (r.get("name") or "") for r in _fetch_all_safe(conn, "SELECT id, name FROM companies")}
    user_map = {_to_int(r.get("id")): (r.get("name") or "") for r in _fetch_all_safe(conn, "SELECT id, name FROM users")}

    # 1. Sliders (Unified Admin Panel Home Banners & Sliders)
    slider_cols = _get_table_columns(conn, "sliders")
    order_col = "sequence ASC, id DESC" if "sequence" in slider_cols else "id DESC"
    raw_sliders = _fetch_all_safe(conn, f"SELECT * FROM sliders ORDER BY {order_col}")

    sliders = []
    hero_count = 0
    below_count = 0
    active_sliders_count = 0
    q_l = str(query or "").strip().lower()

    for r in raw_sliders:
        sid = _to_int(r.get("id"), 0)
        placement = str(r.get("placement") or PLACEMENT_TOP_HERO).strip()
        if placement not in (PLACEMENT_TOP_HERO, PLACEMENT_BELOW_TOP_PRODUCTS):
            placement = PLACEMENT_TOP_HERO
        rec_size = r.get("recommended_size") or recommended_size_for_placement(placement)
        is_active = is_company_active(r.get("status"))
        if is_active:
            active_sliders_count += 1
        if placement == PLACEMENT_BELOW_TOP_PRODUCTS:
            below_count += 1
        else:
            hero_count += 1

        cid = _to_int(r.get("company_id"), 0)
        target_type = str(r.get("target_type") or "none").strip()
        target_id = _to_int(r.get("target_id"), 0)
        target_label = r.get("target_label") or comp_map.get(cid) or cat_map.get(cid) or ""
        cta_link = r.get("cta_link") or ""
        cta_text = r.get("cta_text") or ""

        s_start = r.get("starts_at") or r.get("startdate")
        s_end = r.get("ends_at") or r.get("enddate")
        sched_label, sched_badge = _compute_schedule_state(is_active, s_start, s_end, today_ist=today_ist)

        item = {
            "id": sid,
            "title": r.get("title") or f"Slider #{sid}",
            "image": r.get("image") or "",
            "image_url": resolve_company_media_url(r.get("image")),
            "placement": placement,
            "placement_label": "Below Top Products (1200×360)" if placement == PLACEMENT_BELOW_TOP_PRODUCTS else "Starting Hero (1200×500)",
            "recommended_size": rec_size,
            "sequence": _to_int(r.get("sequence"), 1),
            "screen": r.get("screen") or "HomeScreen",
            "company_id": cid,
            "target_type": target_type,
            "target_id": target_id or "",
            "target_label": target_label,
            "cta_link": cta_link,
            "cta_text": cta_text,
            "is_active": is_active,
            "schedule_state": sched_label,
            "schedule_badge": sched_badge,
            "starts_display": format_ist_str(s_start, "%d %b %y %H:%M") if r.get("starts_at") else (str(r.get("startdate") or "Now")),
            "ends_display": format_ist_str(s_end, "%d %b %y %H:%M") if r.get("ends_at") else (str(r.get("enddate") or "No Expiry")),
            "starts_at_input": _format_dt_input(s_start),
            "ends_at_input": _format_dt_input(s_end),
            "created_at_ist": format_ist_str(r.get("created_at")) if r.get("created_at") else "-",
        }

        if q_l and q_l not in f"{item['title']} {item['target_label']} {item['cta_link']} {item['screen']}".lower():
            continue
        if status_filter == "1" and not is_active:
            continue
        if status_filter == "0" and is_active:
            continue
        if placement_filter and placement != placement_filter:
            continue
        sliders.append(item)

    # 2. Legacy Advertisements (`advertisements` table)
    raw_ads = _fetch_all_safe(conn, "SELECT * FROM advertisements ORDER BY sequence ASC, id DESC")
    ads = []
    active_ads_count = 0
    all_screens = set()

    for r in raw_ads:
        aid = _to_int(r.get("id"), 0)
        is_active = is_company_active(r.get("status"))
        if is_active:
            active_ads_count += 1
        screen = str(r.get("screen") or "HomeScreen").strip()
        if screen:
            all_screens.add(screen)
        content_raw = str(r.get("content") or "").strip()
        linked_name = ""
        if content_raw.isdigit():
            val_id = int(content_raw)
            linked_name = cat_map.get(val_id) or main_cat_map.get(val_id) or comp_map.get(val_id) or ""
        elif content_raw:
            linked_name = content_raw

        uid = _to_int(r.get("user_id"), 0)
        owner_name = user_map.get(uid) or ("Admin" if uid == 1 else f"User #{uid}")
        sched_label, sched_badge = _compute_schedule_state(is_active, r.get("startdate"), r.get("enddate"), today_ist=today_ist)

        ad_item = {
            "id": aid,
            "name": r.get("name") or f"Ad #{aid}",
            "file": r.get("file") or "",
            "image_url": resolve_company_media_url(r.get("file")),
            "screen": screen,
            "content": content_raw,
            "category_name": linked_name,
            "sequence": _to_int(r.get("sequence"), 0),
            "startdate_input": _format_date_input(r.get("startdate")),
            "enddate_input": _format_date_input(r.get("enddate")),
            "startdate_display": str(r.get("startdate") or "N/A")[:10],
            "enddate_display": str(r.get("enddate") or "N/A")[:10],
            "is_active": is_active,
            "schedule_state": sched_label,
            "schedule_badge": sched_badge,
            "adminmsg": r.get("adminmsg") or "",
            "user_id": uid,
            "owner_name": owner_name,
        }

        if q_l and q_l not in f"{ad_item['name']} {ad_item['screen']} {ad_item['category_name']} {ad_item['owner_name']} {ad_item['adminmsg']}".lower():
            continue
        if status_filter == "1" and not is_active:
            continue
        if status_filter == "0" and is_active:
            continue
        if screen_filter and screen.lower() != screen_filter.lower():
            continue
        ads.append(ad_item)

    summary = {
        "total_sliders": len(raw_sliders),
        "active_sliders": active_sliders_count,
        "hero_sliders": hero_count,
        "below_top_banners": below_count,
        "total_ads": len(raw_ads),
        "active_ads": active_ads_count,
        "screens": sorted(all_screens | {"HomeScreen", "CategoryScreen", "CompanyScreen"}),
    }
    return (sliders, ads, summary)


def save_slider_record(post_data, files_data=None, request=None, slider_id=None):
    """Create or update a Home Banner / Slider with full Admin Panel fields & schema safety."""
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "sliders")
    if not cols:
        return (False, "Sliders table unavailable.")

    title = str(post_data.get("title") or "").strip()
    if not title:
        return (False, "Banner title is required.")

    placement = str(post_data.get("placement") or PLACEMENT_TOP_HERO).strip()
    if placement not in (PLACEMENT_TOP_HERO, PLACEMENT_BELOW_TOP_PRODUCTS):
        placement = PLACEMENT_TOP_HERO

    image_val = str(post_data.get("image") or "").strip()
    if files_data and files_data.get("image_file"):
        image_val = save_uploaded_banner_image(files_data["image_file"], subdir="silder", request=request)
    if not image_val:
        return (False, "Please upload a banner image or provide an image path.")

    target_type = str(post_data.get("target_type") or "none").strip()
    target_id = _to_int(post_data.get("target_id"), 0)
    custom_cta = str(post_data.get("cta_link") or "").strip()
    cta_link = custom_cta or generate_cta_link(target_type, target_id, custom_cta)
    target_label = resolve_target_label(conn, target_type, target_id) if target_id > 0 else ""

    company_id = _to_int(post_data.get("company_id"), 0)
    if target_type == "company" and target_id > 0 and company_id <= 0:
        company_id = target_id

    starts_raw = str(post_data.get("starts_at") or "").strip()
    ends_raw = str(post_data.get("ends_at") or "").strip()
    startdate_val = starts_raw[:10] if starts_raw else str(post_data.get("startdate") or timezone.localdate().isoformat())
    enddate_val = ends_raw[:10] if ends_raw else str(post_data.get("enddate") or timezone.localdate().isoformat())

    is_active = str(post_data.get("status") or "").strip().lower() in ("1", "true", "on", "active", "yes")
    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")

    candidates = {
        "title": title[:100],
        "image": image_val,
        "status": _status_db_value(conn, "sliders", is_active),
        "screen": "HomeScreen",
        "placement": placement,
        "recommended_size": recommended_size_for_placement(placement),
        "sequence": max(0, _to_int(post_data.get("sequence"), 1)),
        "target_type": target_type,
        "target_id": target_id if (target_id > 0 and target_type not in ("none", "custom_url")) else None,
        "target_label": target_label or None,
        "cta_link": cta_link or None,
        "cta_text": str(post_data.get("cta_text") or "").strip()[:80] or None,
        "company_id": company_id,
        "startdate": startdate_val,
        "enddate": enddate_val,
        "starts_at": starts_raw.replace("T", " ") + (":00" if len(starts_raw) == 16 else "") if starts_raw else None,
        "ends_at": ends_raw.replace("T", " ") + (":00" if len(ends_raw) == 16 else "") if ends_raw else None,
        "updated_at": now_str,
    }
    filtered = {k: v for k, v in candidates.items() if k in cols}

    with conn.cursor() as cur:
        if slider_id:
            set_sql = ", ".join(f"{k} = %s" for k in filtered.keys())
            cur.execute(f"UPDATE sliders SET {set_sql} WHERE id = %s", list(filtered.values()) + [int(slider_id)])
            return (True, f"Banner / Slider #{slider_id} updated successfully.")
        else:
            if "created_at" in cols:
                filtered["created_at"] = now_str
            col_sql = ", ".join(filtered.keys())
            ph_sql = ", ".join(["%s"] * len(filtered))
            cur.execute(f"INSERT INTO sliders ({col_sql}) VALUES ({ph_sql})", list(filtered.values()))
            return (True, f"Banner / Slider '{title}' created successfully.")


def save_advertisement_record(post_data, files_data=None, request=None, banner_id=None):
    """Create or update a promotional advertisement (`advertisements` table)."""
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, "advertisements")
    if not cols:
        return (False, "Advertisements table unavailable.")

    name = str(post_data.get("name") or "").strip()
    if not name:
        return (False, "Advertisement name is required.")

    file_val = str(post_data.get("file") or "").strip()
    if files_data and files_data.get("ad_image_file"):
        file_val = save_uploaded_banner_image(files_data["ad_image_file"], subdir="slider", request=request)
    if not file_val:
        return (False, "Please upload an image or provide an image path.")

    cat_id = str(post_data.get("category_id") or "").strip()
    content_val = cat_id if cat_id.isdigit() else str(post_data.get("content") or "").strip()
    is_active = str(post_data.get("status") or "").strip().lower() in ("1", "true", "on", "active", "yes")
    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")

    candidates = {
        "name": name,
        "content": content_val,
        "file": file_val,
        "screen": str(post_data.get("screen") or "HomeScreen").strip(),
        "sequence": max(0, _to_int(post_data.get("sequence"), 0)),
        "startdate": str(post_data.get("startdate") or "").strip() or None,
        "enddate": str(post_data.get("enddate") or "").strip() or None,
        "adminmsg": str(post_data.get("adminmsg") or "").strip(),
        "status": 1 if is_active else 0,
        "user_id": max(1, _to_int(post_data.get("user_id"), 1)),
        "updated_at": now_str,
    }
    filtered = {k: v for k, v in candidates.items() if k in cols}

    with conn.cursor() as cur:
        if banner_id:
            set_sql = ", ".join(f"{k} = %s" for k in filtered.keys())
            cur.execute(f"UPDATE advertisements SET {set_sql} WHERE id = %s", list(filtered.values()) + [int(banner_id)])
            return (True, f"Advertisement #{banner_id} updated.")
        else:
            if "created_at" in cols:
                filtered["created_at"] = now_str
            col_sql = ", ".join(filtered.keys())
            ph_sql = ", ".join(["%s"] * len(filtered))
            cur.execute(f"INSERT INTO advertisements ({col_sql}) VALUES ({ph_sql})", list(filtered.values()))
            return (True, f"Advertisement '{name}' created.")


def toggle_record_status(table_name, record_id):
    conn = connections["hostinger_db"]
    rows = _fetch_all_safe(conn, f"SELECT id, status FROM {table_name} WHERE id = %s LIMIT 1", [int(record_id)])
    if not rows:
        return (False, "Record not found.")
    cur_active = is_company_active(rows[0].get("status"))
    new_val = _status_db_value(conn, table_name, not cur_active)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {table_name} SET status = %s WHERE id = %s", [new_val, int(record_id)])
    return (True, not cur_active)


def update_record_sequence(table_name, record_id, seq):
    conn = connections["hostinger_db"]
    cols = _get_table_columns(conn, table_name)
    if "sequence" not in cols:
        return False
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {table_name} SET sequence = %s WHERE id = %s", [max(0, _to_int(seq, 0)), int(record_id)])
    return True


def bulk_update_records(table_name, ids, bulk_op):
    clean_ids = [int(i) for i in (ids or []) if str(i).isdigit()]
    if not clean_ids:
        return (False, "Select at least one item.")
    conn = connections["hostinger_db"]
    ph = ", ".join(["%s"] * len(clean_ids))
    with conn.cursor() as cur:
        if bulk_op == "delete":
            cur.execute(f"DELETE FROM {table_name} WHERE id IN ({ph})", clean_ids)
            return (True, f"Deleted {len(clean_ids)} item(s).")
        elif bulk_op == "activate":
            val = _status_db_value(conn, table_name, True)
            cur.execute(f"UPDATE {table_name} SET status = %s WHERE id IN ({ph})", [val] + clean_ids)
            return (True, f"Activated {len(clean_ids)} item(s).")
        elif bulk_op == "deactivate":
            val = _status_db_value(conn, table_name, False)
            cur.execute(f"UPDATE {table_name} SET status = %s WHERE id IN ({ph})", [val] + clean_ids)
            return (True, f"Deactivated {len(clean_ids)} item(s).")
    return (False, "Unknown bulk action.")
