import json
from datetime import datetime
from decimal import Decimal
from django.db import connections
from django.http import Http404
from django.utils import timezone

from core.services.hostinger_utils import SchemaSafeRow
from core.services.product_image_processor import get_clean_png_name

import os
from django.conf import settings


IMAGE_PREFIX = "https://portal.apnifactory.co.in/storage/app/public/"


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


def is_product_active(status_val):
    """Normalize MySQL products.status which may be 'Active'/'Deactive' ENUM or 1/0."""
    return str(status_val if status_val is not None else "").strip().lower() in ("1", "active", "true")


def format_approval_badge(approval_status):
    st = str(approval_status or "").strip().lower()
    mapping = {
        "approved": ("Approved", "success"),
        "pending_review": ("Pending Review", "warning"),
        "needs_correction": ("Needs Correction", "info"),
        "rejected": ("Rejected", "danger"),
        "draft": ("Draft", "secondary"),
    }
    if not st:
        return ("Legacy / Approved", "secondary")
    return mapping.get(st, (st.replace("_", " ").title(), "secondary"))


def normalize_brand_tm_status(brand_type, trademark_no):
    tm = str(trademark_no or "").strip()
    if tm == "" or tm.lower() in ("na", "n/a", "null", "none", "-", "nil"):
        return ("Unregistered", "secondary")
    bt = str(brand_type or "").strip().lower()
    if bt == "registered":
        return ("Registered", "success")
    if bt == "processing":
        return ("Processing", "warning")
    if bt in ("unregistred", "unregistered", ""):
        return ("Unregistered", "secondary")
    return (brand_type, "info")


def compute_ex_gst_base(entered_factory_price, is_gst_included=False, gst_rate=0.0):
    """Exact PaintPricingService::extractBaseFactoryPrice back-calculation."""
    entered = _to_float(entered_factory_price, 0.0)
    rate = _to_float(gst_rate, 0.0)
    if entered <= 0:
        return 0.0
    if is_gst_included and rate > 0:
        return round(entered / (1.0 + (rate / 100.0)), 2)
    return round(entered, 2)


def compute_display_price(entered_factory_price, commission_rate, is_gst_included=False, gst_rate=0.0):
    """Exact PaintPricingService::calculateCustomerDisplayPrice formula."""
    entered = _to_float(entered_factory_price, 0.0)
    comm = _to_float(commission_rate, 33.33)
    rate = _to_float(gst_rate, 0.0)
    if entered <= 0:
        return 0.0
    base_price = (entered / (1.0 + (rate / 100.0))) if (is_gst_included and rate > 0) else entered
    return round(base_price * (1.0 + (comm / 100.0)), 2)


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


def resolve_storage_url(raw_path, image_prefix=IMAGE_PREFIX):
    if not raw_path:
        return None
    s = str(raw_path).strip()
    if not s:
        return None
    if s.startswith("http://") or s.startswith("https://"):
        return s
    return f"{image_prefix}{s.lstrip('/')}"


def parse_product_images(product, extra_image_rows=None, image_prefix=IMAGE_PREFIX):
    """Resolve Primary, AI-processed PNG, Home Image, and Gallery images."""
    primary_url = resolve_storage_url(product.image, image_prefix)
    home_url = resolve_storage_url(product.home_image, image_prefix)

    clean_name = get_clean_png_name(product.image) if product.image else None
    crm_file = os.path.join(settings.MEDIA_ROOT, "product", clean_name) if clean_name else None
    has_processed = bool(crm_file and os.path.exists(crm_file) and os.path.getsize(crm_file) > 2000)
    processed_url = f"/media/product/{clean_name}" if has_processed else None

    gallery_urls = []
    seen = set()

    def _add_gallery(raw_val):
        u = resolve_storage_url(raw_val, image_prefix)
        if u and u not in seen:
            seen.add(u)
            gallery_urls.append(u)

    raw_multi = product.multipleimages
    if raw_multi:
        parsed = None
        if isinstance(raw_multi, list):
            parsed = raw_multi
        elif isinstance(raw_multi, str):
            stripped = raw_multi.strip()
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except Exception:
                    parsed = None
            if parsed is None:
                parsed = [x.strip() for x in stripped.split(",") if x.strip()]
        if isinstance(parsed, list):
            for item in parsed:
                _add_gallery(item)

    for row in (extra_image_rows or []):
        _add_gallery(getattr(row, "image", None))

    return {
        "primary_url": primary_url,
        "home_url": home_url,
        "has_processed_image": has_processed,
        "processed_image_url": processed_url,
        "gallery_urls": gallery_urls,
    }


def resolve_effective_commission_rate(
    subcategory_row=None,
    category_row=None,
    main_category_row=None,
    company_row=None,
):
    """
    Replicates PaintPricingService::getEffectiveCommissionRate precedence:
      1. sub_categories.commission_rate
      2. categories.commission_rate
      3. main_categories.commission_rate
      4. companies.comission (> 0)
      5. 33.33 Default
    Returns (rate_float, source_label).
    """
    if subcategory_row is not None and getattr(subcategory_row, "commission_rate", None) is not None:
        val = _to_float(subcategory_row.commission_rate, -1.0)
        if val >= 0:
            return (round(val, 2), f"Sub-Category ({getattr(subcategory_row, 'name', '')})")

    if category_row is not None and getattr(category_row, "commission_rate", None) is not None:
        val = _to_float(category_row.commission_rate, -1.0)
        if val >= 0:
            return (round(val, 2), f"Category ({getattr(category_row, 'name', '')})")

    if main_category_row is not None and getattr(main_category_row, "commission_rate", None) is not None:
        val = _to_float(main_category_row.commission_rate, -1.0)
        if val >= 0:
            return (round(val, 2), f"Main Category ({getattr(main_category_row, 'name', '')})")

    if company_row is not None and getattr(company_row, "comission", None) is not None:
        val = _to_float(company_row.comission, 0.0)
        if val > 0:
            return (round(val, 2), f"Company Agreement ({getattr(company_row, 'name', '')})")

    return (33.33, "Platform Default (33.33%)")


def _build_pack_cell(attr_row, box_packings_map, commission_rate, default_tax, force_gst_included=None, force_gst_rate=None):
    pid = _to_int(getattr(attr_row, "quantity", 0), 0)
    bp = box_packings_map.get(pid)
    pack_name = getattr(bp, "name", None) or f"Pack #{pid}"
    pack_pcs = _to_int(getattr(bp, "pcs", 0), 0)

    raw_seller = getattr(attr_row, "seller_price", None)
    disp_price = _to_float(getattr(attr_row, "price", 0), 0.0)
    seller_price = _to_float(raw_seller, 0.0) if (raw_seller is not None and _to_float(raw_seller, 0.0) > 0) else disp_price

    raw_is_gst = getattr(attr_row, "is_gst_included", None)
    if force_gst_included is not None:
        is_gst = bool(force_gst_included)
    else:
        is_gst = str(raw_is_gst or "").strip().lower() in ("1", "true", "yes")

    raw_gst_rate = getattr(attr_row, "gst_rate", None)
    gst_rate = _to_float(force_gst_rate, 0.0) if force_gst_rate else _to_float(raw_gst_rate, default_tax)
    if gst_rate <= 0:
        gst_rate = default_tax

    ex_gst_base = compute_ex_gst_base(seller_price, is_gst, gst_rate)
    calc_disp = compute_display_price(seller_price, commission_rate, is_gst, gst_rate)
    mrp_val = _to_float(getattr(attr_row, "mrp", None), 0.0)
    if mrp_val <= 0:
        mrp_val = _to_float(getattr(attr_row, "oldprice", None), 0.0)
    pack_litres = _to_float(getattr(attr_row, "pack_litres", None), 0.0)

    return {
        "pack_id": pid,
        "pack_name": pack_name,
        "pack_pcs": pack_pcs,
        "seller_price": round(seller_price, 2),
        "ex_gst_base": ex_gst_base,
        "price": round(disp_price, 2),
        "calc_display_price": calc_disp,
        "mrp": round(mrp_val, 2) if mrp_val > 0 else None,
        "pack_litres": round(pack_litres, 3) if pack_litres > 0 else None,
        "is_gst_included": is_gst,
        "gst_rate": round(gst_rate, 2),
    }


def build_shade_groups_matrix(product, raw_attrs, shade_cards_map, box_packings_map, commission_rate=33.33):
    """
    Build seller/admin-style Shade Groups & Pricing Matrix plus flattened SKU rows.
    Faithfully mirrors PaintPricingService::formatShadeGroupsForProduct.
    """
    default_tax = _to_float(getattr(product, "tax", None), 18.0) or 18.0

    stored_groups = None
    raw_sg = getattr(product, "shade_groups", None)
    if isinstance(raw_sg, list):
        stored_groups = raw_sg
    elif isinstance(raw_sg, str) and raw_sg.strip():
        try:
            parsed = json.loads(raw_sg)
            if isinstance(parsed, list):
                stored_groups = parsed
        except Exception:
            stored_groups = None

    groups_output = []
    used_group_ids = set()
    covered_group_names = set()
    covered_shade_ids = set()

    def _resolve_shades_info(shade_ids):
        info = []
        for sid in shade_ids:
            sc = shade_cards_map.get(sid)
            info.append({
                "id": sid,
                "name": getattr(sc, "name", None) or f"Shade #{sid}",
                "hexcode": getattr(sc, "hexcode", None) or "#CBD5E1",
            })
        return info

    if stored_groups:
        for idx, grp in enumerate(stored_groups, start=1):
            if not isinstance(grp, dict):
                continue
            group_name = str(grp.get("name") or f"Group {idx}").strip() or f"Group {idx}"
            group_name_key = group_name.lower()
            shade_ids = []
            for sid in (grp.get("shades") or []):
                si = _to_int(sid, 0)
                if si > 0 and si not in shade_ids:
                    shade_ids.append(si)

            is_gst = str(grp.get("is_gst_included") or "").strip().lower() in ("1", "true", "yes")
            gst_rate = _to_float(grp.get("gst_rate"), default_tax) or default_tax

            group_attrs = []
            for attr in raw_attrs:
                attr_gname = str(getattr(attr, "group_name", None) or "").strip().lower()
                attr_sid = _to_int(getattr(attr, "color", 0), 0)
                if attr_gname:
                    if attr_gname == group_name_key:
                        group_attrs.append(attr)
                elif attr_sid in shade_ids:
                    group_attrs.append(attr)

            if group_attrs:
                for attr in group_attrs:
                    sid = _to_int(getattr(attr, "color", 0), 0)
                    if sid > 0 and sid not in shade_ids:
                        shade_ids.append(sid)

            packs_dict = {}
            for attr in group_attrs:
                pid = _to_int(getattr(attr, "quantity", 0), 0)
                if pid > 0 and pid not in packs_dict:
                    packs_dict[pid] = _build_pack_cell(
                        attr, box_packings_map, commission_rate, default_tax,
                        force_gst_included=is_gst, force_gst_rate=gst_rate,
                    )

            # Fallback to stored JSON packs when attribute rows haven't been expanded yet
            if not packs_dict and isinstance(grp.get("packs"), dict):
                for pid_raw, p_data in grp["packs"].items():
                    if not isinstance(p_data, dict):
                        continue
                    pid = _to_int(pid_raw, 0)
                    if pid <= 0:
                        continue
                    bp = box_packings_map.get(pid)
                    sp = _to_float(p_data.get("seller_price"), _to_float(p_data.get("price"), 0.0))
                    dp = _to_float(p_data.get("price"), 0.0)
                    mrp_v = _to_float(p_data.get("mrp"), 0.0)
                    packs_dict[pid] = {
                        "pack_id": pid,
                        "pack_name": getattr(bp, "name", None) or p_data.get("pack_name") or f"Pack #{pid}",
                        "pack_pcs": _to_int(getattr(bp, "pcs", None), _to_int(p_data.get("pack_pcs"), 0)),
                        "seller_price": round(sp, 2),
                        "ex_gst_base": compute_ex_gst_base(sp, is_gst, gst_rate),
                        "price": round(dp, 2),
                        "calc_display_price": compute_display_price(sp, commission_rate, is_gst, gst_rate),
                        "mrp": round(mrp_v, 2) if mrp_v > 0 else None,
                        "pack_litres": None,
                        "is_gst_included": is_gst,
                        "gst_rate": round(gst_rate, 2),
                    }

            gid = str(grp.get("group_id") or f"group_{idx}")
            while gid in used_group_ids:
                gid = f"{gid}_{idx}"
            used_group_ids.add(gid)
            covered_group_names.add(group_name_key)
            for sid in shade_ids:
                covered_shade_ids.add(sid)

            ordered_packs = sorted(packs_dict.values(), key=lambda x: (x["pack_litres"] or 0.0, x["pack_name"]))
            groups_output.append({
                "group_id": gid,
                "number": len(groups_output) + 1,
                "name": group_name,
                "shades": shade_ids,
                "shades_info": _resolve_shades_info(shade_ids),
                "is_gst_included": is_gst,
                "gst_rate": round(gst_rate, 2),
                "packs": ordered_packs,
            })

        # Reconcile any extra attributes not covered by JSON
        uncovered = []
        for attr in raw_attrs:
            attr_gname = str(getattr(attr, "group_name", None) or "").strip().lower()
            attr_sid = _to_int(getattr(attr, "color", 0), 0)
            if attr_gname and attr_gname in covered_group_names:
                continue
            if attr_sid in covered_shade_ids:
                continue
            uncovered.append(attr)

        if uncovered:
            extra_buckets = {}
            for attr in uncovered:
                gname = str(getattr(attr, "group_name", None) or "").strip() or "Unassigned Group"
                extra_buckets.setdefault(gname, []).append(attr)

            for extra_name, attrs in extra_buckets.items():
                extra_shades = []
                for a in attrs:
                    sid = _to_int(getattr(a, "color", 0), 0)
                    if sid > 0 and sid not in extra_shades:
                        extra_shades.append(sid)
                is_gst = any(str(getattr(a, "is_gst_included", "") or "").strip().lower() in ("1", "true") for a in attrs)
                gst_rate = default_tax
                for a in attrs:
                    gr = _to_float(getattr(a, "gst_rate", None), 0.0)
                    if gr > 0:
                        gst_rate = gr
                        break

                packs_dict = {}
                for attr in attrs:
                    pid = _to_int(getattr(attr, "quantity", 0), 0)
                    if pid > 0 and pid not in packs_dict:
                        packs_dict[pid] = _build_pack_cell(
                            attr, box_packings_map, commission_rate, default_tax,
                            force_gst_included=is_gst, force_gst_rate=gst_rate,
                        )
                ordered_packs = sorted(packs_dict.values(), key=lambda x: (x["pack_litres"] or 0.0, x["pack_name"]))
                gid = f"group_{len(groups_output) + 1}"
                while gid in used_group_ids:
                    gid += "_x"
                used_group_ids.add(gid)
                groups_output.append({
                    "group_id": gid,
                    "number": len(groups_output) + 1,
                    "name": extra_name,
                    "shades": extra_shades,
                    "shades_info": _resolve_shades_info(extra_shades),
                    "is_gst_included": is_gst,
                    "gst_rate": round(gst_rate, 2),
                    "packs": ordered_packs,
                })

    if not groups_output and raw_attrs:
        buckets = {}
        for attr in raw_attrs:
            gname = str(getattr(attr, "group_name", None) or "").strip() or "Group 1"
            buckets.setdefault(gname, []).append(attr)

        for gname, attrs in buckets.items():
            shade_ids = []
            for a in attrs:
                sid = _to_int(getattr(a, "color", 0), 0)
                if sid > 0 and sid not in shade_ids:
                    shade_ids.append(sid)
            is_gst = any(str(getattr(a, "is_gst_included", "") or "").strip().lower() in ("1", "true") for a in attrs)
            gst_rate = default_tax
            for a in attrs:
                gr = _to_float(getattr(a, "gst_rate", None), 0.0)
                if gr > 0:
                    gst_rate = gr
                    break
            packs_dict = {}
            for attr in attrs:
                pid = _to_int(getattr(attr, "quantity", 0), 0)
                if pid > 0 and pid not in packs_dict:
                    packs_dict[pid] = _build_pack_cell(
                        attr, box_packings_map, commission_rate, default_tax,
                        force_gst_included=is_gst, force_gst_rate=gst_rate,
                    )
            ordered_packs = sorted(packs_dict.values(), key=lambda x: (x["pack_litres"] or 0.0, x["pack_name"]))
            groups_output.append({
                "group_id": f"group_{len(groups_output) + 1}",
                "number": len(groups_output) + 1,
                "name": gname,
                "shades": shade_ids,
                "shades_info": _resolve_shades_info(shade_ids),
                "is_gst_included": is_gst,
                "gst_rate": round(gst_rate, 2),
                "packs": ordered_packs,
            })

    # Flat SKU rows for complete raw SKU inspection
    sku_rows = []
    for attr in raw_attrs:
        sid = _to_int(getattr(attr, "color", 0), 0)
        pid = _to_int(getattr(attr, "quantity", 0), 0)
        sc = shade_cards_map.get(sid)
        bp = box_packings_map.get(pid)
        cell = _build_pack_cell(attr, box_packings_map, commission_rate, default_tax)
        sku_rows.append({
            "sku_id": getattr(attr, "id", None),
            "group_name": getattr(attr, "group_name", None) or "—",
            "shade_id": sid,
            "shade_name": getattr(sc, "name", None) or (f"Shade #{sid}" if sid else "Default"),
            "shade_hex": getattr(sc, "hexcode", None) or "#CBD5E1",
            "pack_id": pid,
            "pack_name": cell["pack_name"],
            "pack_pcs": cell["pack_pcs"],
            "pack_litres": cell["pack_litres"],
            "seller_price": cell["seller_price"],
            "ex_gst_base": cell["ex_gst_base"],
            "price": cell["price"],
            "mrp": cell["mrp"],
            "is_gst_included": cell["is_gst_included"],
            "gst_rate": cell["gst_rate"],
            "commission_rate": getattr(attr, "commission_rate", None),
            "updated_at": getattr(attr, "updated_at", None),
        })

    return groups_output, sku_rows


def get_product_detail_payload(product_id, image_prefix=IMAGE_PREFIX):
    conn = connections["hostinger_db"]
    product = _fetch_one_safe(conn, "SELECT * FROM products WHERE id = %s LIMIT 1", [product_id])
    if not product:
        raise Http404("Product not found")

    main_cat = _fetch_one_safe(conn, "SELECT * FROM main_categories WHERE id = %s LIMIT 1", [product.maincategory_id]) if product.maincategory_id else None
    category = _fetch_one_safe(conn, "SELECT * FROM categories WHERE id = %s LIMIT 1", [product.category_id]) if product.category_id else None
    sub_cat = _fetch_one_safe(conn, "SELECT * FROM sub_categories WHERE id = %s LIMIT 1", [product.subcategory_id]) if product.subcategory_id else None
    brand = _fetch_one_safe(conn, "SELECT * FROM brands WHERE id = %s LIMIT 1", [product.brand_id]) if product.brand_id else None
    seller_user = _fetch_one_safe(conn, "SELECT * FROM users WHERE id = %s LIMIT 1", [product.user_id]) if product.user_id else None
    company = _fetch_one_safe(conn, "SELECT * FROM companies WHERE user_id = %s LIMIT 1", [product.user_id]) if product.user_id else None

    extra_image_rows = _fetch_all_safe(
        conn, "SELECT * FROM product_images WHERE product_id = %s ORDER BY id ASC", [str(product.id)]
    )
    media = parse_product_images(product, extra_image_rows=extra_image_rows, image_prefix=image_prefix)

    # Fetch attributes matching either product.id or legacy product.product_id
    raw_attrs = _fetch_all_safe(
        conn,
        "SELECT * FROM product_attributes WHERE product_id = %s ORDER BY id ASC",
        [str(product.id)],
    )
    if not raw_attrs and getattr(product, "product_id", None):
        raw_attrs = _fetch_all_safe(
            conn,
            "SELECT * FROM product_attributes WHERE product_id = %s ORDER BY id ASC",
            [str(product.product_id)],
        )

    shade_ids = list({ _to_int(getattr(a, "color", 0), 0) for a in raw_attrs if _to_int(getattr(a, "color", 0), 0) > 0 })
    # Also include shade IDs declared in product.shade_groups JSON
    raw_sg = getattr(product, "shade_groups", None)
    if isinstance(raw_sg, str) and raw_sg.strip():
        try:
            for g in (json.loads(raw_sg) or []):
                if isinstance(g, dict):
                    for sid in (g.get("shades") or []):
                        si = _to_int(sid, 0)
                        if si > 0 and si not in shade_ids:
                            shade_ids.append(si)
        except Exception:
            pass

    shade_cards_map = {}
    if shade_ids:
        ph = ", ".join(["%s"] * len(shade_ids))
        for sc in _fetch_all_safe(conn, f"SELECT * FROM shade_cards WHERE id IN ({ph})", shade_ids):
            shade_cards_map[int(sc.id)] = sc

    box_packings_map = {}
    for bp in _fetch_all_safe(conn, "SELECT * FROM box_packings ORDER BY id ASC"):
        box_packings_map[int(bp.id)] = bp

    commission_rate, commission_source = resolve_effective_commission_rate(
        subcategory_row=sub_cat,
        category_row=category,
        main_category_row=main_cat,
        company_row=company,
    )

    shade_groups, sku_rows = build_shade_groups_matrix(
        product, raw_attrs, shade_cards_map, box_packings_map, commission_rate=commission_rate
    )

    # Price summary stats
    display_prices = [r["price"] for r in sku_rows if r["price"] > 0]
    factory_prices = [r["seller_price"] for r in sku_rows if r["seller_price"] > 0]
    price_summary = {
        "sku_count": len(sku_rows),
        "group_count": len(shade_groups),
        "shade_count": len({r["shade_id"] for r in sku_rows if r["shade_id"] > 0}),
        "pack_count": len({r["pack_id"] for r in sku_rows if r["pack_id"] > 0}),
        "min_display_price": min(display_prices) if display_prices else 0.0,
        "max_display_price": max(display_prices) if display_prices else 0.0,
        "min_factory_price": min(factory_prices) if factory_prices else 0.0,
        "max_factory_price": max(factory_prices) if factory_prices else 0.0,
    }

    # Review histories (if table exists)
    review_histories = _fetch_all_safe(
        conn,
        """
        SELECT prh.*, r.name AS reviewer_name, s.name AS seller_name
        FROM product_review_histories prh
        LEFT JOIN users r ON r.id = prh.reviewer_id
        LEFT JOIN users s ON s.id = prh.seller_user_id
        WHERE prh.product_id = %s
        ORDER BY prh.id DESC
        LIMIT 25
        """,
        [product.id],
    )

    # Customer reviews
    customer_reviews = _fetch_all_safe(
        conn,
        """
        SELECT pr.*, c.name AS customer_name, c.mobile AS customer_mobile
        FROM product_reviews pr
        LEFT JOIN customers c ON c.id = pr.customer_id
        WHERE pr.product_id = %s
        ORDER BY pr.id DESC
        LIMIT 25
        """,
        [product.id],
    )

    # Paid Order stats for this product (aggregate all paid orders, keep latest 15 for table)
    all_paid_orders = _fetch_all_safe(
        conn,
        """
        SELECT o.id, o.orderno, o.grandtotal, o.payment_status, o.created_at,
               c.name AS buyer_name,
               od.attribute AS order_attr_json
        FROM orderdetail od
        INNER JOIN orders o ON o.id = od.order_id
        LEFT JOIN customers c ON c.id = o.customer_id
        WHERE od.product_id = %s
          AND (
              LOWER(COALESCE(o.payment_status, '')) IN ('paid', 'success', 'completed')
              OR EXISTS (
                  SELECT 1 FROM transections t
                  WHERE t.order_no = o.orderno AND LOWER(t.status) = 'success'
              )
          )
        ORDER BY o.id DESC
        """,
        [product.id],
    )
    total_units_sold = 0
    total_paid_revenue = 0.0
    distinct_order_ids = set()
    recent_paid_orders = []
    for ro in all_paid_orders:
        qty_sum = 0
        amt_sum = 0.0
        try:
            attrs = json.loads(ro.order_attr_json) if ro.order_attr_json else []
            if isinstance(attrs, list):
                for a in attrs:
                    qty_sum += _to_int(a.get("qty"), 0)
                    amt_sum += _to_float(a.get("totalprice"), 0.0)
        except Exception:
            pass
        ro._data["item_qty"] = qty_sum
        ro._data["item_amount"] = round(amt_sum, 2)
        total_units_sold += qty_sum
        total_paid_revenue += amt_sum
        if ro.id not in distinct_order_ids:
            distinct_order_ids.add(ro.id)
            if len(recent_paid_orders) < 15:
                recent_paid_orders.append(ro)
    paid_order_count = len(distinct_order_ids)

    brand_tm_label, brand_tm_color = normalize_brand_tm_status(
        getattr(brand, "type", None) if brand else None,
        getattr(brand, "trademarkno", None) if brand else None,
    )
    approval_label, approval_color = format_approval_badge(getattr(product, "approval_status", None))

    return {
        "product": product,
        "is_active": is_product_active(getattr(product, "status", None)),
        "approval_label": approval_label,
        "approval_color": approval_color,
        "has_gst_included": str(getattr(product, "has_gst_included", "") or "").strip().lower() in ("1", "true"),
        "show_on_home": str(getattr(product, "show_on_home", "") or "").strip().lower() in ("1", "true"),
        "main_category": main_cat,
        "category": category,
        "sub_category": sub_cat,
        "brand": brand,
        "brand_tm_label": brand_tm_label,
        "brand_tm_color": brand_tm_color,
        "seller_user": seller_user,
        "company": company,
        "media": media,
        "commission_rate": commission_rate,
        "commission_source": commission_source,
        "shade_groups": shade_groups,
        "sku_rows": sku_rows,
        "price_summary": price_summary,
        "review_histories": review_histories,
        "customer_reviews": customer_reviews,
        "recent_paid_orders": recent_paid_orders,
        "paid_order_count": paid_order_count,
        "total_units_sold": total_units_sold,
        "total_paid_revenue": round(total_paid_revenue, 2),
    }


def apply_product_admin_action(product_id, action, payload, actor_name="CRM Admin"):
    """
    Schema-safe Admin actions on Hostinger products table (`status` toggle or catalogue review decision).
    Returns (ok: bool, message: str).
    """
    conn = connections["hostinger_db"]
    product = _fetch_one_safe(conn, "SELECT * FROM products WHERE id = %s LIMIT 1", [product_id])
    if not product:
        return (False, "Product not found.")

    cols_info = _fetch_all_safe(conn, "SHOW COLUMNS FROM products")
    col_types = {str(r.Field): str(getattr(r, "Type", "")).lower() for r in cols_info if getattr(r, "Field", None)}
    now_str = timezone.now().strftime("%Y-%m-%d %H:%M:%S")

    if action == "toggle_status":
        currently_active = is_product_active(getattr(product, "status", None))
        status_type = col_types.get("status", "")
        if "enum" in status_type and "Active" in status_type:
            new_val = "Deactive" if currently_active else "Active"
        elif "int" in status_type:
            new_val = 0 if currently_active else 1
        else:
            new_val = "Deactive" if currently_active else "Active"

        with conn.cursor() as cur:
            cur.execute("UPDATE products SET status = %s, updated_at = %s WHERE id = %s", [new_val, now_str, product_id])
        return (True, f"Product status updated to {'Inactive' if currently_active else 'Active'}.")

    if action == "review_decision":
        decision = str(payload.get("approval_status") or "").strip().lower()
        note = str(payload.get("note") or "").strip()
        allowed = {"approved", "needs_correction", "rejected", "pending_review"}
        if decision not in allowed:
            return (False, "Invalid review status selected.")
        if decision in ("needs_correction", "rejected") and not note:
            return (False, "Please provide review notes / reason when requesting correction or rejecting.")

        prev_status = str(getattr(product, "approval_status", None) or "draft")
        set_parts = ["updated_at = %s"]
        params = [now_str]
        if "approval_status" in col_types:
            set_parts.append("approval_status = %s")
            params.append(decision)
        if "reviewed_at" in col_types:
            set_parts.append("reviewed_at = %s")
            params.append(now_str)
        if decision == "rejected" and "rejection_reason" in col_types:
            set_parts.append("rejection_reason = %s")
            params.append(note)
        if decision == "needs_correction" and "correction_notes" in col_types:
            set_parts.append("correction_notes = %s")
            params.append(note)
        params.append(product_id)

        with conn.cursor() as cur:
            cur.execute(f"UPDATE products SET {', '.join(set_parts)} WHERE id = %s", params)

            # Log to product_review_histories if table exists
            has_hist = _fetch_one_safe(conn, "SHOW TABLES LIKE 'product_review_histories'")
            if has_hist:
                hist_cols = {str(r.Field) for r in _fetch_all_safe(conn, "SHOW COLUMNS FROM product_review_histories") if getattr(r, "Field", None)}
                if {"product_id", "action", "previous_status", "new_status"}.issubset(hist_cols):
                    insert_cols = ["product_id", "seller_user_id", "action", "previous_status", "new_status", "notes"]
                    insert_vals = [
                        product_id,
                        _to_int(getattr(product, "user_id", 0), 0),
                        f"crm_{decision}",
                        prev_status,
                        decision,
                        f"[{actor_name}] {note}" if note else f"[{actor_name}] Updated via CRM",
                    ]
                    if "created_at" in hist_cols:
                        insert_cols.append("created_at")
                        insert_vals.append(now_str)
                    if "updated_at" in hist_cols:
                        insert_cols.append("updated_at")
                        insert_vals.append(now_str)
                    cur.execute(
                        f"INSERT INTO product_review_histories ({', '.join(insert_cols)}) VALUES ({', '.join(['%s'] * len(insert_cols))})",
                        insert_vals,
                    )

        label, _ = format_approval_badge(decision)
        return (True, f"Product review status updated to {label}.")

    return (False, "Unknown action requested.")
