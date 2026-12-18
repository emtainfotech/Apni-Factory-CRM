from rest_framework import serializers
from django.utils.text import slugify
import json

IMAGE_PREFIX = "https://portal.apnifactory.co.in/storage/app/public/"


def _to_int(val, default=0):
    if val is None or val == '':
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default


def _to_float(val, default=0.0):
    if val is None or val == '':
        return default
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(str(val).strip())
    except (ValueError, TypeError):
        return default


def _to_status_int(val, default=1):
    if val is None or val == '':
        return default
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int):
        return val
    s = str(val).strip().lower()
    if s in ('1', 'active', 'true', 'yes', 'enabled'):
        return 1
    if s in ('0', 'inactive', 'false', 'no', 'disabled'):
        return 0
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return default


class LenientIntegerField(serializers.Field):
    """Integer serializer field that safely coerces strings/enums instead of crashing."""

    def __init__(self, default=0, **kwargs):
        kwargs.setdefault('required', False)
        self._default_val = default
        super().__init__(**kwargs)

    def to_representation(self, value):
        return _to_int(value, self._default_val)


class LenientFloatField(serializers.Field):
    """Float serializer field that safely coerces numeric strings/blanks."""

    def __init__(self, default=0.0, **kwargs):
        kwargs.setdefault('required', False)
        self._default_val = default
        super().__init__(**kwargs)

    def to_representation(self, value):
        return _to_float(value, self._default_val)


class LenientStatusField(serializers.Field):
    """Status serializer field converting ENUM strings like 'Active'/'Inactive' to 1/0."""

    def __init__(self, default=1, **kwargs):
        kwargs.setdefault('required', False)
        self._default_val = default
        super().__init__(**kwargs)

    def to_representation(self, value):
        return _to_status_int(value, self._default_val)


class LenientDateField(serializers.Field):
    """Date serializer field that tolerates date, datetime, string, or blank values."""

    def __init__(self, **kwargs):
        kwargs.setdefault('required', False)
        kwargs.setdefault('allow_null', True)
        super().__init__(**kwargs)

    def to_representation(self, value):
        if value is None or value == '':
            return None
        if hasattr(value, 'isoformat'):
            return value.isoformat()[:10]
        return str(value)

def format_image_url(path):
    if not path:
        return None
    path_str = str(path).strip()
    if path_str.startswith("http://") or path_str.startswith("https://"):
        return path_str
    # Remove leading slash or backslash
    path_str = path_str.lstrip("/\\")
    return f"{IMAGE_PREFIX}{path_str}"

def parse_multiple_images(val):
    if not val:
        return []
    if isinstance(val, list):
        return [format_image_url(img) for img in val if img]
    try:
        parsed = json.loads(val)
        if isinstance(parsed, list):
            return [format_image_url(img) for img in parsed if img]
    except Exception:
        pass
    if isinstance(val, str) and val.strip():
        return [format_image_url(val.strip())]
    return []

class SubCategorySerializer(serializers.Serializer):
    id = LenientIntegerField()
    maincategory_id = LenientIntegerField(default=0)
    category_id = LenientIntegerField()
    name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    title = serializers.CharField(allow_null=True, allow_blank=True, default='')
    slug = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    status = LenientStatusField(default=1)

    def get_slug(self, obj):
        return slugify(obj.name or '')

    def get_image(self, obj):
        return format_image_url(getattr(obj, 'image', None))

class CategorySerializer(serializers.Serializer):
    id = LenientIntegerField()
    maincategory_id = LenientIntegerField(default=0)
    name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    title = serializers.CharField(allow_null=True, allow_blank=True, default='')
    slug = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    status = LenientStatusField(default=1)
    sequence = LenientIntegerField(default=0)
    subcategories = serializers.SerializerMethodField()
    product_count = LenientIntegerField(default=0)
    sample_images = serializers.ListField(child=serializers.CharField(), required=False, default=list)

    def get_slug(self, obj):
        return slugify(obj.name or '')

    def get_image(self, obj):
        return format_image_url(getattr(obj, 'image', None))

    def get_subcategories(self, obj):
        subcats = getattr(obj, '_prefetched_subcategories', [])
        return SubCategorySerializer(subcats, many=True).data

class BrandSerializer(serializers.Serializer):
    id = LenientIntegerField()
    company_id = LenientIntegerField(default=0)
    name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    image = serializers.SerializerMethodField()
    status = LenientStatusField(default=1)

    def get_image(self, obj):
        return format_image_url(getattr(obj, 'image', None))


class CompanySerializer(serializers.Serializer):
    id = LenientIntegerField()
    name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    image = serializers.SerializerMethodField()
    city = serializers.CharField(allow_blank=True, allow_null=True, default='')
    state = serializers.CharField(allow_blank=True, allow_null=True, default='')
    minordervalue = LenientIntegerField(default=0)
    status = LenientStatusField(default=1)

    def get_image(self, obj):
        return format_image_url(getattr(obj, 'photo', None))

class SliderSerializer(serializers.Serializer):
    id = LenientIntegerField()
    title = serializers.CharField(allow_null=True, allow_blank=True, default='')
    image = serializers.SerializerMethodField()
    screen = serializers.CharField(allow_null=True, allow_blank=True, default='home')
    startdate = LenientDateField(allow_null=True)
    enddate = LenientDateField(allow_null=True)
    status = LenientStatusField(default=1)
    link = serializers.CharField(allow_null=True, allow_blank=True, default='/products/')

    def get_image(self, obj):
        return format_image_url(getattr(obj, 'image', None))

class ShadeCardSerializer(serializers.Serializer):
    id = LenientIntegerField()
    name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    category_id = LenientIntegerField(default=0)
    hexcode = serializers.CharField(allow_null=True, allow_blank=True, default='#ffffff')
    image = serializers.SerializerMethodField()

    def get_image(self, obj):
        return format_image_url(getattr(obj, 'image', None))

class ProductAttributeSerializer(serializers.Serializer):
    id = LenientIntegerField()
    product_id = serializers.CharField(allow_null=True, allow_blank=True, default='')
    color_id = serializers.CharField(source='color', allow_null=True, allow_blank=True, default='')
    color_name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    color_hex = serializers.CharField(allow_null=True, allow_blank=True, default='')
    quantity = serializers.CharField(allow_null=True, allow_blank=True, default='')
    price = LenientFloatField(default=0.0)
    oldprice = LenientFloatField(default=0.0)
    discount_percent = serializers.SerializerMethodField()

    def get_discount_percent(self, obj):
        old = _to_float(getattr(obj, 'oldprice', 0.0), 0.0)
        cur = _to_float(getattr(obj, 'price', 0.0), 0.0)
        if old and old > cur and cur > 0:
            return int(((old - cur) / old) * 100)
        return 0

class ProductListSerializer(serializers.Serializer):
    id = LenientIntegerField(source='product_id')
    product_id = LenientIntegerField()
    name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    slug = serializers.CharField(allow_null=True, allow_blank=True, default='')
    title = serializers.CharField(allow_null=True, allow_blank=True, default='')
    category_id = LenientIntegerField(default=0)
    category_name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    category_slug = serializers.SerializerMethodField()
    subcategory_id = LenientIntegerField(default=0)
    subcategory_name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    subcategory_slug = serializers.SerializerMethodField()
    brand_id = LenientIntegerField(default=0)
    brand_name = serializers.CharField(allow_null=True, allow_blank=True, default='')
    image = serializers.SerializerMethodField()
    multiple_images = serializers.SerializerMethodField()
    price = LenientFloatField(default=0.0)
    oldprice = LenientFloatField(default=0.0)
    discount_percent = serializers.SerializerMethodField()
    in_stock = serializers.BooleanField(default=True)
    status = LenientStatusField(default=1)
    tax = LenientFloatField(default=18.0)
    hsncode = serializers.CharField(allow_null=True, allow_blank=True, default='')
    is_top_deal = serializers.BooleanField(default=False)
    is_best_offer = serializers.BooleanField(default=False)
    is_new_arrival = serializers.BooleanField(default=True)
    reviews_count = LenientIntegerField(default=0)
    rating = LenientFloatField(default=4.5)

    def get_category_slug(self, obj):
        return slugify(getattr(obj, 'category_name', '') or '')

    def get_subcategory_slug(self, obj):
        sub_name = getattr(obj, 'subcategory_name', '') or ''
        return slugify(sub_name) if sub_name else 'general'

    def get_image(self, obj):
        return format_image_url(getattr(obj, 'image', None))

    def get_multiple_images(self, obj):
        return parse_multiple_images(getattr(obj, 'multipleimages', None))

    def get_discount_percent(self, obj):
        old = _to_float(getattr(obj, 'oldprice', 0.0), 0.0)
        cur = _to_float(getattr(obj, 'price', 0.0), 0.0)
        if old and old > cur and cur > 0:
            return int(((old - cur) / old) * 100)
        return 0

class ProductDetailSerializer(ProductListSerializer):
    description = serializers.CharField(default='')
    attributes = ProductAttributeSerializer(many=True, default=[])
    color_variants = serializers.ListField(default=[])
    sizes = serializers.ListField(default=[])
    similar_products = ProductListSerializer(many=True, default=[])
