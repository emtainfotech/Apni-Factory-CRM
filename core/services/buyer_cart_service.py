from django.db import connections

from core.services.company_service import _fetch_all_safe, resolve_company_media_url
from core.services.order_detail_service import format_ist_str
from core.services.product_detail_service import _to_float, _to_int


def _normalize_hex(raw_hex):
    h = str(raw_hex or "").strip()
    if not h:
        return ""
    if not h.startswith("#"):
        h = "#" + h
    return h if len(h) in (4, 7, 9) else ""


def fetch_buyer_cart_summary_map():
    """Batch fetch cart product/variant counts and cart totals keyed by customer_id."""
    conn = connections["hostinger_db"]
    out = {}
    for r in _fetch_all_safe(
        conn,
        """
        SELECT c.customer_id,
               COUNT(DISTINCT c.id) AS cart_products_count,
               COUNT(ca.id) AS variant_count,
               COALESCE(SUM(ca.qty), 0) AS total_qty,
               COALESCE(SUM(ca.totalprice), 0) AS cart_total,
               MAX(COALESCE(c.updateat, c.createat)) AS last_updated_at
        FROM cart c
        LEFT JOIN cartattribute ca ON ca.cart_id = c.id AND ca.customer_id = c.customer_id
        WHERE c.customer_id IS NOT NULL
        GROUP BY c.customer_id
        """,
    ):
        cid = _to_int(r.get("customer_id"), 0)
        if cid:
            out[cid] = {
                "cart_products_count": _to_int(r.get("cart_products_count"), 0),
                "variant_count": _to_int(r.get("variant_count"), 0),
                "total_qty": _to_int(r.get("total_qty"), 0),
                "cart_total": _to_float(r.get("cart_total"), 0.0),
                "last_updated_ist": format_ist_str(r.get("last_updated_at")) if r.get("last_updated_at") else "",
            }
    return out


def fetch_buyer_cart_items(customer_id):
    """
    Fetch enriched live cart items (`cart` + `cartattribute` + `product_attributes` +
    `products` + `companies` + `brands` + `shade_cards` + `box_packings`) for a buyer.
    Returns (cart_items_list, summary_dict).
    """
    cid = _to_int(customer_id, 0)
    summary = {
        "products_count": 0,
        "variants_count": 0,
        "total_qty": 0,
        "total_pcs": 0,
        "subtotal_before_tax": 0.0,
        "tax_total": 0.0,
        "cart_total": 0.0,
        "company_name": "",
        "company_id": 0,
        "last_updated_ist": "-",
    }
    if cid <= 0:
        return ([], summary)

    conn = connections["hostinger_db"]
    cart_rows = _fetch_all_safe(
        conn,
        "SELECT * FROM cart WHERE customer_id = %s ORDER BY COALESCE(updateat, createat) DESC, id DESC",
        [cid],
    )
    if not cart_rows:
        return ([], summary)

    cart_ids = [_to_int(r.get("id"), 0) for r in cart_rows if _to_int(r.get("id"), 0) > 0]
    product_ids = list({_to_int(r.get("product_id"), 0) for r in cart_rows if _to_int(r.get("product_id"), 0) > 0})
    company_ids = list({_to_int(r.get("company_id"), 0) for r in cart_rows if _to_int(r.get("company_id"), 0) > 0})
    brand_ids = list({_to_int(r.get("brand_id"), 0) for r in cart_rows if _to_int(r.get("brand_id"), 0) > 0})

    attrs_by_cart = {}
    attr_ids = set()
    if cart_ids:
        ph = ", ".join(["%s"] * len(cart_ids))
        for ca in _fetch_all_safe(
            conn,
            f"SELECT * FROM cartattribute WHERE customer_id = %s AND cart_id IN ({ph}) ORDER BY id ASC",
            [cid] + cart_ids,
        ):
            ca_cart_id = _to_int(ca.get("cart_id"), 0)
            attrs_by_cart.setdefault(ca_cart_id, []).append(ca)
            paid = _to_int(ca.get("product_attributes_id"), 0)
            if paid > 0:
                attr_ids.add(paid)

    pa_map = {}
    if attr_ids:
        ph = ", ".join(["%s"] * len(attr_ids))
        for pa in _fetch_all_safe(conn, f"SELECT * FROM product_attributes WHERE id IN ({ph})", list(attr_ids)):
            pa_map[_to_int(pa.get("id"), 0)] = pa

    prod_map = {}
    if product_ids:
        ph = ", ".join(["%s"] * len(product_ids))
        for p in _fetch_all_safe(conn, f"SELECT id, name, image, hsn_code, company_id, brand_id FROM products WHERE id IN ({ph})", product_ids):
            prod_map[_to_int(p.get("id"), 0)] = p

    comp_map = {}
    if company_ids:
        ph = ", ".join(["%s"] * len(company_ids))
        for c in _fetch_all_safe(conn, f"SELECT id, name FROM companies WHERE id IN ({ph})", company_ids):
            comp_map[_to_int(c.get("id"), 0)] = c.get("name") or f"Company #{c.get('id')}"

    brand_map = {}
    if brand_ids:
        ph = ", ".join(["%s"] * len(brand_ids))
        for b in _fetch_all_safe(conn, f"SELECT id, name FROM brands WHERE id IN ({ph})", brand_ids):
            brand_map[_to_int(b.get("id"), 0)] = b.get("name") or f"Brand #{b.get('id')}"

    shade_by_id = {}
    shade_by_name = {}
    for s in _fetch_all_safe(conn, "SELECT id, name, hexcode FROM shade_cards"):
        sid = _to_int(s.get("id"), 0)
        if sid:
            shade_by_id[sid] = s
        if s.get("name"):
            shade_by_name[str(s.get("name")).strip().lower()] = s

    pack_by_id = {}
    for bp in _fetch_all_safe(conn, "SELECT id, name, pcs FROM box_packings"):
        bpid = _to_int(bp.get("id"), 0)
        if bpid:
            pack_by_id[bpid] = bp

    items = []
    for c_row in cart_rows:
        cart_id = _to_int(c_row.get("id"), 0)
        pid = _to_int(c_row.get("product_id"), 0)
        comp_id = _to_int(c_row.get("company_id"), 0) or _to_int((prod_map.get(pid) or {}).get("company_id"), 0)
        bid = _to_int(c_row.get("brand_id"), 0) or _to_int((prod_map.get(pid) or {}).get("brand_id"), 0)
        prod = prod_map.get(pid)

        comp_name = comp_map.get(comp_id, f"Company #{comp_id}" if comp_id else "-")
        brand_name = brand_map.get(bid, f"Brand #{bid}" if bid else "-")
        if comp_id and not summary["company_id"]:
            summary["company_id"] = comp_id
            summary["company_name"] = comp_name

        variants = []
        prod_qty = 0
        prod_pcs = 0
        prod_total = 0.0
        for ca in attrs_by_cart.get(cart_id, []):
            paid = _to_int(ca.get("product_attributes_id"), 0)
            pa = pa_map.get(paid)

            raw_color = str((pa.get("color") if pa else "") or "").strip()
            shade_row = None
            if raw_color.isdigit():
                shade_row = shade_by_id.get(int(raw_color))
            elif raw_color:
                shade_row = shade_by_name.get(raw_color.lower())
            shade_name = (shade_row.get("name") if shade_row else None) or raw_color or "-"
            shade_hex = _normalize_hex(shade_row.get("hexcode") if shade_row else "")

            raw_pack = str((pa.get("quantity") if pa else "") or "").strip()
            pack_row = pack_by_id.get(int(raw_pack)) if raw_pack.isdigit() else None
            pack_name = (pack_row.get("name") if pack_row else None) or raw_pack or "-"

            qty = _to_int(ca.get("qty"), 0)
            boxpcs = _to_int(ca.get("boxpcs"), 0) or (_to_int(pack_row.get("pcs"), 0) if pack_row else 1) or 1
            pcs_total = qty * boxpcs
            unitprice = _to_float(ca.get("unitprice") or ca.get("amntaftrcoupn") or ca.get("prprice"), 0.0)
            tax_pct = _to_float(ca.get("tax"), 0.0)
            tax_amt = _to_float(ca.get("taxamount"), 0.0)
            total_amt = _to_float(ca.get("totalprice"), 0.0)
            if total_amt <= 0 and unitprice > 0 and qty > 0:
                total_amt = round(unitprice * qty + tax_amt, 2)

            variants.append({
                "id": _to_int(ca.get("id"), 0),
                "shade_name": shade_name,
                "shade_hex": shade_hex,
                "pack_name": pack_name,
                "qty": qty,
                "boxpcs": boxpcs,
                "total_pcs": pcs_total,
                "unitprice": unitprice,
                "tax_pct": tax_pct,
                "taxamount": tax_amt,
                "totalprice": total_amt,
                "couponname": ca.get("couponname") or "",
                "coupon_discount": _to_float(ca.get("coupon"), 0.0),
            })

            summary["variants_count"] += 1
            summary["total_qty"] += qty
            summary["total_pcs"] += pcs_total
            summary["tax_total"] += tax_amt
            summary["cart_total"] += total_amt
            summary["subtotal_before_tax"] += max(0.0, total_amt - tax_amt)
            prod_qty += qty
            prod_pcs += pcs_total
            prod_total += total_amt

        updated_raw = c_row.get("updateat") or c_row.get("createat")
        updated_ist = format_ist_str(updated_raw) if updated_raw else "-"
        if summary["last_updated_ist"] == "-" and updated_ist != "-":
            summary["last_updated_ist"] = updated_ist

        items.append({
            "cart_id": cart_id,
            "product_id": pid,
            "product_name": (prod.get("name") if prod else None) or c_row.get("productname") or f"Product #{pid}",
            "hsn_code": (prod.get("hsn_code") if prod else None) or "-",
            "image_url": resolve_company_media_url(prod.get("image") if prod else ""),
            "company_id": comp_id,
            "company_name": comp_name,
            "brand_name": brand_name,
            "variants": variants,
            "total_qty": prod_qty,
            "total_pcs": prod_pcs,
            "total_amount": prod_total,
            "updated_at_ist": updated_ist,
        })

    summary["products_count"] = len(items)
    return (items, summary)
