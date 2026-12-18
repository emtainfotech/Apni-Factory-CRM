from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from django.core.cache import cache
from django.db import connections, OperationalError, InterfaceError
from django.db.models import Q
from django.utils.text import slugify
import hashlib
import logging
import math
import re

from hostinger_data.models import (
    Products, Categories, SubCategories, Brands, Companies,
    Sliders, ProductAttributes, ShadeCards
)
from core.models import Customer, CustomerActivityLog
from .serializers import (
    CategorySerializer, BrandSerializer, CompanySerializer,
    SliderSerializer, ProductListSerializer, ProductDetailSerializer,
    format_image_url, parse_multiple_images, _to_int, _to_float, _to_status_int,
)

logger = logging.getLogger(__name__)

_DB_COOLDOWN_KEY = 'crm_api_hostinger_db_cooldown_v1'
_DB_COOLDOWN_SECONDS = 60
_STALE_TTL_SECONDS = 86400  # 24 hours stale-while-outage fallback


def _is_db_in_cooldown():
    return bool(cache.get(_DB_COOLDOWN_KEY))


def _trigger_db_cooldown(exc):
    msg = str(exc).lower()
    if (
        isinstance(exc, (OperationalError, InterfaceError))
        or '1226' in msg
        or 'max_connections_per_hour' in msg
        or "can't connect" in msg
    ):
        cache.set(_DB_COOLDOWN_KEY, True, _DB_COOLDOWN_SECONDS)


def _send_rate_limited_db_alert(request, exc):
    try:
        alert_key = f"crm_api_db_alert_cooldown:{request.path}"
        if cache.get(alert_key):
            return
        cache.set(alert_key, True, 300)
        from core.services import telegram_service
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        ip_addr = x_forwarded_for.split(',')[0].strip() if x_forwarded_for else request.META.get('REMOTE_ADDR', 'Unknown')
        telegram_service.send_system_error_alert(
            service_name="ApniFactory CRM",
            error_type=type(exc).__name__,
            error_msg=str(exc),
            path=request.get_full_path(),
            method=request.method,
            user_info="Anonymous (API)",
            ip_address=ip_addr,
        )
    except Exception:
        pass


def _execute_cached_endpoint(request, cache_key, ttl_seconds, builder_fn):
    """
    Serves fresh cached payload when available, falls back to stale cache if
    hostinger_db is in cooldown or raises an OperationalError, and prevents
    connection-storm cascades against Hostinger MySQL.
    """
    cached_payload = cache.get(cache_key)
    if cached_payload is not None:
        return Response(cached_payload)

    stale_key = f"{cache_key}:stale"

    if _is_db_in_cooldown():
        stale_payload = cache.get(stale_key)
        if stale_payload is not None:
            return Response(stale_payload)
        return Response(
            {'status': 'error', 'message': 'Catalog database temporarily busy. Please retry shortly.'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    try:
        payload, http_status = builder_fn()
        if http_status == status.HTTP_200_OK:
            cache.set(cache_key, payload, ttl_seconds)
            cache.set(stale_key, payload, _STALE_TTL_SECONDS)
        return Response(payload, status=http_status)
    except (OperationalError, InterfaceError) as exc:
        _trigger_db_cooldown(exc)
        logger.warning(f"Hostinger DB connection error on {request.path}: {exc}")
        stale_payload = cache.get(stale_key)
        if stale_payload is not None:
            return Response(stale_payload)
        _send_rate_limited_db_alert(request, exc)
        return Response(
            {'status': 'error', 'message': 'Catalog database temporarily busy. Please retry shortly.'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )


def _get_box_packings_map():
    try:
        with connections['hostinger_db'].cursor() as cursor:
            cursor.execute("SELECT id, name FROM box_packings;")
            return {row[0]: (row[1] or '').strip() for row in cursor.fetchall()}
    except Exception:
        return {}


def _is_active_company_visibility_enabled():
    return True


def _get_active_company_visibility():
    """
    Computes active/inactive company, owner user, and brand sets so any company
    deactivated from the admin panel automatically hides its brands and products.
    """
    cache_key = 'crm_api_company_visibility_v1'
    stale_key = f'{cache_key}:stale'
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        all_companies = list(Companies.objects.all())
        active_company_ids = set()
        inactive_company_ids = set()
        active_user_ids = set()
        inactive_user_ids = set()

        for comp in all_companies:
            is_active = (_to_status_int(getattr(comp, 'status', 0), 0) == 1)
            uid = _to_int(getattr(comp, 'user_id', None), 0)
            if is_active:
                active_company_ids.add(comp.id)
                if uid > 0:
                    active_user_ids.add(uid)
            else:
                inactive_company_ids.add(comp.id)
                if uid > 0:
                    inactive_user_ids.add(uid)

        inactive_only_user_ids = inactive_user_ids - active_user_ids

        all_brands = list(Brands.objects.all())
        active_brand_ids = set()
        inactive_brand_ids = set()
        for b in all_brands:
            b_active = (_to_status_int(getattr(b, 'status', 0), 0) == 1)
            cid = _to_int(getattr(b, 'company_id', None), 0)
            uid = _to_int(getattr(b, 'user_id', None), 0)
            comp_inactive = (
                (cid in inactive_company_ids)
                or (cid > 0 and active_company_ids and cid not in active_company_ids)
                or (uid > 0 and uid in inactive_only_user_ids)
            )
            if b_active and not comp_inactive:
                active_brand_ids.add(b.id)
            else:
                inactive_brand_ids.add(b.id)

        vis = (
            active_company_ids,
            inactive_company_ids,
            inactive_only_user_ids,
            inactive_brand_ids,
            active_brand_ids,
        )
        cache.set(cache_key, vis, 60)
        cache.set(stale_key, vis, _STALE_TTL_SECONDS)
        return vis
    except (OperationalError, InterfaceError) as exc:
        _trigger_db_cooldown(exc)
        stale = cache.get(stale_key)
        if stale is not None:
            return stale
        raise
    except Exception:
        stale = cache.get(stale_key)
        if stale is not None:
            return stale
        return (set(), set(), set(), set(), set())


def _filter_active_products_queryset(queryset, inactive_brand_ids, inactive_only_user_ids):
    if inactive_brand_ids:
        queryset = queryset.exclude(brand_id__in=list(inactive_brand_ids))
    if inactive_only_user_ids:
        queryset = queryset.exclude(user_id__in=list(inactive_only_user_ids))
    return queryset


def _is_product_company_active(product, inactive_brand_ids, inactive_only_user_ids):
    if _to_int(getattr(product, 'brand_id', None), 0) in inactive_brand_ids:
        return False
    if _to_int(getattr(product, 'user_id', None), 0) in inactive_only_user_ids:
        return False
    return True


def _build_product_lookup_maps():
    cache_key = 'crm_api_lookup_maps_v3'
    stale_key = f'{cache_key}:stale'
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        _, _, _, inactive_brand_ids, _ = _get_active_company_visibility()
        cats = {c.id: c.name for c in Categories.objects.all()}
        subcats = {s.id: s.name for s in SubCategories.objects.all()}
        brands = {
            b.id: b.name for b in Brands.objects.all()
            if b.id not in inactive_brand_ids and _to_status_int(getattr(b, 'status', 1), 1) == 1
        }
        shades = {
            s.id: {'name': s.name, 'hex': s.hexcode or '#ffffff', 'image': format_image_url(s.image)}
            for s in ShadeCards.objects.all()
        }
        pack_map = _get_box_packings_map()
        res = (cats, subcats, brands, shades, pack_map)
        cache.set(cache_key, res, 600)
        cache.set(stale_key, res, _STALE_TTL_SECONDS)
        return res
    except (OperationalError, InterfaceError) as exc:
        _trigger_db_cooldown(exc)
        stale = cache.get(stale_key)
        if stale is not None:
            return stale
        raise


def _resolve_size_name(raw_qty, pack_map):
    if not raw_qty:
        return 'Standard'
    s_str = str(raw_qty).strip()
    if s_str.isdigit() and int(s_str) in pack_map:
        return pack_map[int(s_str)]
    return s_str


def _clean_html_description(raw_desc):
    if not raw_desc:
        return ''
    cleaned = re.sub(r'data-[a-zA-Z0-9_\-]+="[^"]*"', '', str(raw_desc))
    cleaned = re.sub(r'class="pDq2pG_selectionAnchorContainer"', '', cleaned, flags=re.I)
    cleaned = re.sub(r'<span aria-hidden="true" class="[^"]*"></span>', '', cleaned, flags=re.I)
    return cleaned.strip()


def _enrich_product_object(p, cats, subcats, brands, attrs_by_prod, shades, pack_map=None, fetch_missing_attrs=False):
    cat_id = _to_int(p.category_id, 0)
    sub_id = _to_int(p.subcategory_id, 0)
    brand_id = _to_int(p.brand_id, 0)
    p.category_name = cats.get(cat_id, '')
    p.subcategory_name = subcats.get(sub_id, '')
    p.brand_name = brands.get(brand_id, '')

    prod_attrs = attrs_by_prod.get(str(p.product_id), []) or attrs_by_prod.get(str(p.id), [])
    if not prod_attrs and fetch_missing_attrs:
        prod_attrs = list(ProductAttributes.objects.filter(Q(product_id=str(p.product_id)) | Q(product_id=str(p.id))))

    if prod_attrs:
        prices = [v for v in (_to_float(a.price, 0.0) for a in prod_attrs) if v > 0]
        oldprices = [v for v in (_to_float(a.oldprice, 0.0) for a in prod_attrs) if v > 0]

        p.price = min(prices) if prices else 0.0

        if oldprices and min(oldprices) > p.price:
            p.oldprice = min(oldprices)
        else:
            p.oldprice = round(p.price * 1.25, 2)
    else:
        p.price = 0.0
        p.oldprice = 0.0

    if not getattr(p, 'product_id', None):
        p.product_id = p.id

    p.is_top_deal = (p.id % 3 == 0)
    p.is_best_offer = (p.id % 4 == 0)
    p.is_new_arrival = True
    p.reviews_count = (p.id * 7) % 45 + 5
    p.rating = 4.0 + ((p.id % 10) / 10.0)
    return p


@api_view(['GET'])
@permission_classes([AllowAny])
def category_list_view(request):
    only_with_products = request.GET.get('only_with_products', 'true').lower() in ['true', '1', 'yes']
    cache_key = f"crm_api_categories_v5_{only_with_products}"

    def _build():
        from hostinger_data.models import MainCategories
        _, _, inactive_only_user_ids, inactive_brand_ids, _ = _get_active_company_visibility()
        active_main_ids = set(MainCategories.objects.filter(status=1).values_list('id', flat=True))
        categories = list(Categories.objects.filter(status=1).order_by('sequence', 'id'))
        subcategories = list(SubCategories.objects.filter(status=1).order_by('id'))

        subcats_by_cat = {}
        for sub in subcategories:
            subcats_by_cat.setdefault(_to_int(sub.category_id, 0), []).append(sub)

        prod_counts = {}
        prod_imgs_by_cat = {}
        prod_qs = _filter_active_products_queryset(
            Products.objects.filter(status=1),
            inactive_brand_ids,
            inactive_only_user_ids,
        )
        for p in prod_qs:
            if not _is_product_company_active(p, inactive_brand_ids, inactive_only_user_ids):
                continue
            cid_int = _to_int(getattr(p, 'category_id', None), 0)
            prod_counts[cid_int] = prod_counts.get(cid_int, 0) + 1
            raw_img = getattr(p, 'image', None)
            if raw_img:
                img_url = format_image_url(raw_img)
                if img_url:
                    imgs_list = prod_imgs_by_cat.setdefault(cid_int, [])
                    if img_url not in imgs_list and len(imgs_list) < 10:
                        imgs_list.append(img_url)

        filtered_categories = []
        for cat in categories:
            mid = _to_int(getattr(cat, 'maincategory_id', None), 0)
            if active_main_ids and mid not in active_main_ids:
                continue
            p_count = prod_counts.get(cat.id, 0)
            cat.product_count = p_count
            cat.sample_images = prod_imgs_by_cat.get(cat.id, []) if p_count > 0 else []
            cat._prefetched_subcategories = subcats_by_cat.get(cat.id, [])
            if only_with_products and p_count == 0:
                continue
            filtered_categories.append(cat)

        filtered_categories.sort(key=lambda c: (_to_int(getattr(c, 'sequence', None), 999) or 999, -_to_int(c.product_count, 0)))
        serializer = CategorySerializer(filtered_categories, many=True)
        return {'status': 'success', 'data': serializer.data}, status.HTTP_200_OK

    return _execute_cached_endpoint(request, cache_key, 120, _build)


@api_view(['GET'])
@permission_classes([AllowAny])
def brand_list_view(request):
    cache_key = "crm_api_brands_v3"

    def _build():
        _, inactive_company_ids, inactive_only_user_ids, inactive_brand_ids, _ = _get_active_company_visibility()
        brands_qs = Brands.objects.filter(status=1).order_by('name')
        if inactive_brand_ids:
            brands_qs = brands_qs.exclude(id__in=list(inactive_brand_ids))
        brands = [
            b for b in brands_qs
            if _to_int(getattr(b, 'company_id', None), 0) not in inactive_company_ids
            and _to_int(getattr(b, 'user_id', None), 0) not in inactive_only_user_ids
            and b.id not in inactive_brand_ids
        ]
        serializer = BrandSerializer(brands, many=True)
        return {'status': 'success', 'data': serializer.data}, status.HTTP_200_OK

    return _execute_cached_endpoint(request, cache_key, 120, _build)


@api_view(['GET'])
@permission_classes([AllowAny])
def company_list_view(request):
    cache_key = "crm_api_companies_v2"

    def _build():
        qs = [c for c in Companies.objects.filter(status=1).order_by('-id') if _to_status_int(getattr(c, 'status', 0), 0) == 1]
        with_logo = []
        without_logo = []
        seen_names = set()
        for comp in qs:
            clean_name = (comp.name or '').strip()
            norm = clean_name.lower()
            if not norm or norm in seen_names:
                continue
            seen_names.add(norm)
            if comp.photo and str(comp.photo).strip():
                with_logo.append(comp)
            else:
                without_logo.append(comp)
        companies = with_logo + without_logo
        serializer = CompanySerializer(companies, many=True)
        return {'status': 'success', 'data': serializer.data}, status.HTTP_200_OK

    return _execute_cached_endpoint(request, cache_key, 120, _build)


@api_view(['GET'])
@permission_classes([AllowAny])
def slider_list_view(request):
    screen = request.GET.get('screen', 'home').strip()
    cache_key = f"crm_api_sliders_v3_{hashlib.md5(screen.encode('utf-8')).hexdigest()}"

    def _build():
        _, inactive_company_ids, _, _, _ = _get_active_company_visibility()
        sliders = Sliders.objects.filter(status=1).order_by('-id')
        if screen:
            sliders = sliders.filter(Q(screen__icontains=screen) | Q(screen=''))
        if inactive_company_ids:
            sliders = sliders.exclude(company_id__in=list(inactive_company_ids))
        serializer = SliderSerializer(sliders, many=True)
        return {'status': 'success', 'data': serializer.data}, status.HTTP_200_OK

    return _execute_cached_endpoint(request, cache_key, 120, _build)


@api_view(['GET'])
@permission_classes([AllowAny])
def product_list_view(request):
    category_param = request.GET.get('category', '').strip()
    subcategory_param = request.GET.get('subcategory', '').strip()
    brand_params = request.GET.getlist('brand') or request.GET.getlist('brands')
    q_param = request.GET.get('q', '').strip()
    min_price = request.GET.get('min_price')
    max_price = request.GET.get('max_price')
    is_top_deal = request.GET.get('is_top_deal')
    is_best_offer = request.GET.get('is_best_offer')
    sort_by = request.GET.get('sort', '-id')
    all_param = request.GET.get('all', '')

    try:
        page = max(1, int(request.GET.get('page', 1)))
    except (ValueError, TypeError):
        page = 1
    # Allow page_size up to 5000 for sitemaps, search engines, and full-catalog sync
    try:
        raw_page_size = int(request.GET.get('page_size', 12))
    except (ValueError, TypeError):
        raw_page_size = 12
    max_limit = 5000 if (all_param == 'true' or raw_page_size > 50) else 50
    page_size = min(max_limit, max(1, raw_page_size))

    key_raw = (
        f"cat={category_param}|sub={subcategory_param}|brands={','.join(sorted(brand_params))}|"
        f"q={q_param}|minp={min_price}|maxp={max_price}|deal={is_top_deal}|offer={is_best_offer}|"
        f"sort={sort_by}|page={page}|ps={page_size}|all={all_param}"
    )
    cache_key = f"crm_api_products_v4_{hashlib.md5(key_raw.encode('utf-8')).hexdigest()}"

    def _build():
        _, _, inactive_only_user_ids, inactive_brand_ids, _ = _get_active_company_visibility()
        cats, subcats, brands_map, shades, pack_map = _build_product_lookup_maps()
        cat_slug_to_id = {slugify(name): cid for cid, name in cats.items()}
        subcat_slug_to_id = {slugify(name): sid for sid, name in subcats.items()}

        queryset = _filter_active_products_queryset(
            Products.objects.filter(status=1),
            inactive_brand_ids,
            inactive_only_user_ids,
        )

        if category_param:
            cat_slug_norm = slugify(category_param)
            if category_param.isdigit():
                queryset = queryset.filter(category_id=int(category_param))
            elif category_param in cat_slug_to_id:
                queryset = queryset.filter(category_id=cat_slug_to_id[category_param])
            elif cat_slug_norm in cat_slug_to_id:
                queryset = queryset.filter(category_id=cat_slug_to_id[cat_slug_norm])
            else:
                from hostinger_data.models import MainCategories
                main_slug_to_id = {
                    slugify(getattr(m, 'name', '') or ''): m.id
                    for m in MainCategories.objects.filter(status=1)
                }
                if cat_slug_norm in main_slug_to_id:
                    queryset = queryset.filter(maincategory_id=main_slug_to_id[cat_slug_norm])
                else:
                    queryset = queryset.none()

        if subcategory_param and subcategory_param != 'general':
            sub_slug_norm = slugify(subcategory_param)
            if subcategory_param.isdigit():
                queryset = queryset.filter(subcategory_id=int(subcategory_param))
            elif subcategory_param in subcat_slug_to_id:
                queryset = queryset.filter(subcategory_id=subcat_slug_to_id[subcategory_param])
            elif sub_slug_norm in subcat_slug_to_id:
                queryset = queryset.filter(subcategory_id=subcat_slug_to_id[sub_slug_norm])
            else:
                queryset = queryset.none()

        if brand_params:
            brand_ids = []
            for b in brand_params:
                if b.isdigit():
                    brand_ids.append(int(b))
                else:
                    brand_ids.extend([bid for bid, name in brands_map.items() if name.lower() == b.lower()])
            if brand_ids:
                queryset = queryset.filter(brand_id__in=brand_ids)

        if q_param:
            matching_cat_ids = [cid for cid, name in cats.items() if q_param.lower() in name.lower()]
            matching_brand_ids = [bid for bid, name in brands_map.items() if q_param.lower() in name.lower()]
            queryset = queryset.filter(
                Q(name__icontains=q_param) |
                Q(title__icontains=q_param) |
                Q(slug__icontains=q_param) |
                Q(description__icontains=q_param) |
                Q(category_id__in=matching_cat_ids) |
                Q(brand_id__in=matching_brand_ids)
            )

        all_products = [
            p for p in queryset
            if _is_product_company_active(p, inactive_brand_ids, inactive_only_user_ids)
        ]

        prod_ids_str = [str(p.product_id) for p in all_products] + [str(p.id) for p in all_products]
        all_attrs = list(ProductAttributes.objects.filter(product_id__in=prod_ids_str))
        attrs_by_prod = {}
        for a in all_attrs:
            attrs_by_prod.setdefault(str(a.product_id), []).append(a)

        enriched_products = []
        for p in all_products:
            _enrich_product_object(p, cats, subcats, brands_map, attrs_by_prod, shades, pack_map)

            if min_price and _to_float(min_price, None) is not None and p.price < _to_float(min_price, 0.0):
                continue
            if max_price and _to_float(max_price, None) is not None and p.price > _to_float(max_price, 0.0):
                continue

            if is_top_deal in ['true', '1', True] and not p.is_top_deal:
                continue
            if is_best_offer in ['true', '1', True] and not p.is_best_offer:
                continue

            enriched_products.append(p)

        available_brand_names = sorted(list(set(p.brand_name for p in enriched_products if p.brand_name)))

        available_sizes = set()
        available_colors = set()
        for p in enriched_products:
            prod_attrs = attrs_by_prod.get(str(p.product_id), []) or attrs_by_prod.get(str(p.id), [])
            for a in prod_attrs:
                s_name = _resolve_size_name(a.quantity, pack_map)
                if s_name:
                    available_sizes.add(s_name)
                if a.color and str(a.color).isdigit():
                    shade_info = shades.get(int(a.color))
                    if shade_info and shade_info.get('name'):
                        available_colors.add(str(shade_info['name']))

        if sort_by in ('price_low_high', 'price_asc'):
            enriched_products.sort(key=lambda x: x.price)
        elif sort_by in ('price_high_low', 'price_desc'):
            enriched_products.sort(key=lambda x: x.price, reverse=True)
        elif sort_by == 'discount':
            enriched_products.sort(
                key=lambda x: int(((x.oldprice - x.price) / x.oldprice) * 100) if x.oldprice > x.price else 0,
                reverse=True,
            )
        else:
            enriched_products.sort(key=lambda x: x.id, reverse=True)

        total_count = len(enriched_products)
        total_pages = max(1, math.ceil(total_count / page_size))
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        page_items = enriched_products[start_idx:end_idx]

        serializer = ProductListSerializer(page_items, many=True)

        payload = {
            'status': 'success',
            'pagination': {
                'total_count': total_count,
                'total_pages': total_pages,
                'current_page': page,
                'page_size': page_size,
                'has_next': page < total_pages,
                'has_previous': page > 1,
            },
            'filters': {
                'available_brands': available_brand_names,
                'available_sizes': sorted(list(available_sizes)),
                'available_colors': sorted(list(available_colors)),
            },
            'data': serializer.data
        }
        return payload, status.HTTP_200_OK

    return _execute_cached_endpoint(request, cache_key, 120, _build)


@api_view(['GET'])
@permission_classes([AllowAny])
def product_detail_view(request, slug):
    cache_key = f"crm_api_product_detail_v3_{hashlib.md5(slug.encode('utf-8')).hexdigest()}"

    def _build():
        _, _, inactive_only_user_ids, inactive_brand_ids, _ = _get_active_company_visibility()
        cats, subcats, brands_map, shades, pack_map = _build_product_lookup_maps()

        product = None
        if slug.isdigit():
            product = Products.objects.filter(Q(product_id=int(slug)) | Q(id=int(slug)), status=1).first()
        if not product:
            product = Products.objects.filter(slug=slug, status=1).first()
        if not product:
            product = Products.objects.filter(name__iexact=slug.replace('-', ' '), status=1).first()

        if not product or not _is_product_company_active(product, inactive_brand_ids, inactive_only_user_ids):
            return {'status': 'error', 'message': f'Product not found for slug: {slug}'}, status.HTTP_404_NOT_FOUND

        prod_attrs = list(ProductAttributes.objects.filter(Q(product_id=str(product.product_id)) | Q(product_id=str(product.id))))
        attrs_by_prod = {str(product.product_id): prod_attrs, str(product.id): prod_attrs}
        _enrich_product_object(product, cats, subcats, brands_map, attrs_by_prod, shades, pack_map)

        product.description = _clean_html_description(product.description)

        formatted_attrs = []
        color_map = {}
        sizes_map = {}

        parsed_main_images = parse_multiple_images(product.multipleimages)
        if not parsed_main_images and product.image:
            parsed_main_images = [format_image_url(product.image)]

        for a in prod_attrs:
            shade_info = shades.get(int(a.color)) if str(a.color).isdigit() else None
            c_name = shade_info['name'] if shade_info else 'Standard'
            c_hex = shade_info['hex'] if shade_info else '#ffffff'
            c_thumb = shade_info['image'] if (shade_info and shade_info['image']) else format_image_url(product.image)

            a.color_name = c_name
            a.color_hex = c_hex
            formatted_attrs.append(a)

            if c_name not in color_map:
                color_map[c_name] = {
                    'color': c_name,
                    'hex': c_hex,
                    'thumbnail': c_thumb,
                    'images': parsed_main_images
                }

            s_name = _resolve_size_name(a.quantity, pack_map)
            price_val = _to_float(a.price, 0.0)
            oldprice_val = _to_float(a.oldprice, 0.0)

            if oldprice_val <= price_val:
                oldprice_val = round(price_val * 1.25, 2)

            discount_pct = int(((oldprice_val - price_val) / oldprice_val) * 100) if oldprice_val > price_val else 0

            if s_name not in sizes_map or price_val < sizes_map[s_name]['price']:
                sizes_map[s_name] = {
                    'name': s_name,
                    'price': price_val,
                    'mrp': oldprice_val,
                    'discount_percent': discount_pct,
                    'in_stock': True
                }

        product.attributes = formatted_attrs
        product.color_variants = list(color_map.values())
        product.sizes = list(sizes_map.values())

        sim_qs = _filter_active_products_queryset(
            Products.objects.filter(category_id=product.category_id, status=1).exclude(id=product.id),
            inactive_brand_ids,
            inactive_only_user_ids,
        )
        sim_prods = [
            sp for sp in sim_qs[:12]
            if _is_product_company_active(sp, inactive_brand_ids, inactive_only_user_ids)
        ][:6]
        if sim_prods:
            sim_ids_str = [str(sp.product_id) for sp in sim_prods] + [str(sp.id) for sp in sim_prods]
            sim_attrs = list(ProductAttributes.objects.filter(product_id__in=sim_ids_str))
            for a in sim_attrs:
                attrs_by_prod.setdefault(str(a.product_id), []).append(a)

        for sp in sim_prods:
            _enrich_product_object(sp, cats, subcats, brands_map, attrs_by_prod, shades, pack_map)
        product.similar_products = sim_prods

        serializer = ProductDetailSerializer(product)
        return {'status': 'success', 'data': serializer.data}, status.HTTP_200_OK

    return _execute_cached_endpoint(request, cache_key, 120, _build)


@api_view(['GET'])
@permission_classes([AllowAny])
def search_suggest_view(request):
    q = request.GET.get('q', '').strip().lower()
    if not q or len(q) < 2:
        return Response({'status': 'success', 'categories': [], 'products': []})

    cache_key = f"crm_api_search_suggest_v3_{hashlib.md5(q.encode('utf-8')).hexdigest()}"

    def _build():
        _, _, inactive_only_user_ids, inactive_brand_ids, _ = _get_active_company_visibility()
        cats, subcats, brands_map, shades, pack_map = _build_product_lookup_maps()

        matched_cats = []
        for cid, name in cats.items():
            if q in name.lower():
                matched_cats.append({
                    'id': cid,
                    'name': name,
                    'slug': slugify(name),
                    'url': f"/{slugify(name)}/"
                })
                if len(matched_cats) >= 5:
                    break

        matched_qs = _filter_active_products_queryset(
            Products.objects.filter(status=1).filter(
                Q(name__icontains=q) | Q(title__icontains=q) | Q(slug__icontains=q)
            ),
            inactive_brand_ids,
            inactive_only_user_ids,
        )
        matched_prods = [
            p for p in matched_qs[:12]
            if _is_product_company_active(p, inactive_brand_ids, inactive_only_user_ids)
        ][:6]

        prod_results = []
        for p in matched_prods:
            cat_name = cats.get(p.category_id, 'products')
            prod_results.append({
                'id': p.product_id,
                'name': p.name,
                'slug': p.slug,
                'image': format_image_url(p.image),
                'category_slug': slugify(cat_name),
                'url': f"/{slugify(cat_name)}/general/{p.slug}/"
            })

        return {
            'status': 'success',
            'categories': matched_cats,
            'products': prod_results
        }, status.HTTP_200_OK

    return _execute_cached_endpoint(request, cache_key, 120, _build)


@api_view(['POST'])
@permission_classes([AllowAny])
def quote_create_view(request):
    data = request.data
    name = data.get('name', '').strip()
    email = data.get('email', '').strip()
    phone = data.get('phone', '').strip()
    product_name = data.get('product_name', '').strip()
    quantity = data.get('quantity', 1)
    message = data.get('message', '').strip()
    is_bundle = data.get('is_bundle_request', False)
    bundle_items = data.get('bundle_items', '')

    if not name:
        return Response({'status': 'error', 'message': 'Name is required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        from core.services.phone_utils import normalize_indian_phone_10, find_customer_by_phone, is_valid_10_digit_phone
        clean_phone = normalize_indian_phone_10(phone) if phone else ""
        if not clean_phone:
            clean_phone = f"web_{name.replace(' ', '_').lower()[:15]}"
        customer = find_customer_by_phone(clean_phone) if is_valid_10_digit_phone(clean_phone) else None
        if not customer:
            customer, _ = Customer.objects.get_or_create(
                phone=clean_phone,
                defaults={
                    'first_name': name,
                    'email': email,
                    'whatsapp_number': clean_phone if is_valid_10_digit_phone(clean_phone) else '',
                    'lead_source': 'website',
                    'status': 'lead',
                    'notes': f"Product: {product_name}, Qty: {quantity}, Msg: {message}"
                }
            )

        CustomerActivityLog.objects.create(
            customer=customer,
            action='Website Quote Request',
            description=f"New Website Quote: {product_name} (Qty: {quantity}) - Msg: {message} {'(Bundle: ' + str(bundle_items) + ')' if is_bundle else ''}"
        )

        return Response({'status': 'success', 'message': 'Quote request received successfully. Our team will contact you shortly.'})
    except Exception as e:
        return Response({'status': 'error', 'message': f'Failed to process quote: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
