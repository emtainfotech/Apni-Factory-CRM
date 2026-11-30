import os
import io
import urllib.parse
import urllib.request
import logging
import threading
import time
from PIL import Image
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

IMAGE_PREFIX = "https://panel.apnifactory.co.in/storage/app/public/"
CACHE_STATUS_KEY = "crm_product_image_sync_status"

_REMBG_SESSION = None

def get_rembg_session():
    global _REMBG_SESSION
    if _REMBG_SESSION is None:
        try:
            from rembg import new_session
            _REMBG_SESSION = new_session('u2netp')
        except Exception as e:
            logger.error(f"Error initializing rembg session: {e}")
            _REMBG_SESSION = False
    return _REMBG_SESSION if _REMBG_SESSION is not False else None


def get_logo_image():
    """Finds and loads the Apni Factory logo for watermarking."""
    candidate_paths = [
        os.path.join(settings.BASE_DIR, 'static', 'assets', 'img', 'icons', 'logo.png'),
        os.path.join(settings.BASE_DIR, 'static', 'assets', 'img', 'favicons', 'favicon-96x96.png'),
        os.path.join(settings.BASE_DIR, '..', 'Website', 'ApniFactory', 'static', 'assets', 'img', 'favicons', 'android-chrome-512x512.png'),
        os.path.join(settings.BASE_DIR, '..', 'Website', 'ApniFactory', 'static', 'assets', 'img', 'favicons', 'apple-touch-icon.png'),
    ]
    for p in candidate_paths:
        if os.path.exists(p):
            try:
                return Image.open(p).convert('RGBA')
            except Exception:
                pass
    return None


def apply_logo_watermark(img_pil, opacity=0.75):
    """
    Applies a clean, proportional logo watermark to the corner of a product image.
    """
    try:
        logo = get_logo_image()
        if not logo:
            return img_pil

        pw, ph = img_pil.size
        # Sized proportionally: ~16% of width (min 45px, max 140px)
        tw = max(45, min(140, int(pw * 0.16)))
        th = int(tw * (logo.height / logo.width))
        resized_logo = logo.resize((tw, th), Image.Resampling.LANCZOS)

        # Set alpha opacity
        r, g, b, a = resized_logo.split()
        a = a.point(lambda p: int(p * opacity))
        watermark = Image.merge('RGBA', (r, g, b, a))

        # Position in bottom-right corner with 4% padding
        px = pw - tw - max(10, int(pw * 0.04))
        py = ph - th - max(10, int(ph * 0.04))

        if img_pil.mode != 'RGBA':
            img_pil = img_pil.convert('RGBA')

        img_pil.paste(watermark, (px, py), watermark)
    except Exception as e:
        logger.warning(f"Could not apply watermark: {e}")
    return img_pil


def get_clean_png_name(raw_image_str):
    """Converts a raw storage image path/filename into a standard clean PNG filename."""
    if not raw_image_str:
        return 'product.png'
    decoded = urllib.parse.unquote(str(raw_image_str))
    base = os.path.splitext(os.path.basename(decoded))[0]
    return base.replace(' ', '_') + '.png'


def get_product_storage_paths(clean_name):
    """Returns local paths in CRM media/product and Website media/product."""
    crm_path = os.path.join(settings.MEDIA_ROOT, 'product', clean_name)
    website_path = os.path.abspath(
        os.path.join(settings.BASE_DIR, '..', 'Website', 'ApniFactory', 'media', 'product', clean_name)
    )
    return crm_path, website_path


def process_product_image(product_id, force=False):
    """
    Removes background using rembg and adds the logo watermark to a single product's image.
    Saves transparent PNG to both CRM and Website media directories.
    """
    from hostinger_data.models import Products
    from django.db.models import Q

    p = Products.objects.filter(Q(id=product_id) | Q(product_id=product_id)).first()
    if not p:
        return {'status': 'error', 'message': f'Product {product_id} not found'}

    raw_img = str(p.image or '').strip()
    if not raw_img:
        return {'status': 'error', 'message': f"Product '{p.name}' has no image set"}

    clean_name = get_clean_png_name(raw_img)
    crm_file, website_file = get_product_storage_paths(clean_name)

    # If file exists and not force, return existing
    if not force and os.path.exists(crm_file) and os.path.getsize(crm_file) > 2000:
        return {
            'status': 'success',
            'product_id': p.id,
            'product_name': p.name,
            'clean_name': clean_name,
            'url': f'/media/product/{clean_name}',
            'cached': True
        }

    sess = get_rembg_session()
    if not sess:
        return {'status': 'error', 'message': 'AI background removal service could not be initialized'}

    # Construct download URL
    if raw_img.startswith('http://') or raw_img.startswith('https://'):
        download_url = raw_img
    else:
        clean_rel = raw_img.replace('\\', '/').lstrip('/')
        parts = clean_rel.split('/')
        encoded_rel = '/'.join(urllib.parse.quote(part) for part in parts)
        download_url = f"{IMAGE_PREFIX}{encoded_rel}"

    try:
        req = urllib.request.Request(
            download_url,
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
        )
        with urllib.request.urlopen(req, timeout=12) as response:
            raw_data = response.read()

        from rembg import remove
        inp = Image.open(io.BytesIO(raw_data))
        out = remove(inp, session=sess)
        out = apply_logo_watermark(out, opacity=0.75)

        # Save to CRM media/product
        os.makedirs(os.path.dirname(crm_file), exist_ok=True)
        out.save(crm_file, format='PNG', optimize=True)

        # Also save to Website media/product if folder exists
        try:
            if os.path.exists(os.path.dirname(os.path.dirname(website_file))):
                os.makedirs(os.path.dirname(website_file), exist_ok=True)
                out.save(website_file, format='PNG', optimize=True)
        except Exception:
            pass

        return {
            'status': 'success',
            'product_id': p.id,
            'product_name': p.name,
            'clean_name': clean_name,
            'url': f'/media/product/{clean_name}',
            'cached': False
        }
    except Exception as e:
        logger.error(f"Error processing image for product {p.id} ({p.name}): {e}")
        return {'status': 'error', 'message': str(e)}


def get_sync_status():
    """Returns current batch processing status from cache."""
    data = cache.get(CACHE_STATUS_KEY)
    if not data:
        return {
            'is_running': False,
            'total': 0,
            'processed': 0,
            'success_count': 0,
            'error_count': 0,
            'current_product': '',
            'message': 'Idle'
        }
    return data


def _batch_process_worker(product_ids=None, only_missing=True):
    """Background worker for batch catalog image processing."""
    from hostinger_data.models import Products
    
    if product_ids:
        queryset = list(Products.objects.filter(id__in=product_ids, status=1))
    else:
        queryset = list(Products.objects.filter(status=1).order_by('-id'))

    total = len(queryset)
    processed = 0
    success_count = 0
    error_count = 0

    cache.set(CACHE_STATUS_KEY, {
        'is_running': True,
        'total': total,
        'processed': 0,
        'success_count': 0,
        'error_count': 0,
        'current_product': 'Initializing AI model...',
        'message': f'Starting batch processing of {total} products...'
    }, 3600)

    for p in queryset:
        try:
            cache.set(CACHE_STATUS_KEY, {
                'is_running': True,
                'total': total,
                'processed': processed,
                'success_count': success_count,
                'error_count': error_count,
                'current_product': f'{p.name} (ID: {p.id})',
                'message': f'Processing {processed + 1} of {total}: {p.name}'
            }, 3600)

            res = process_product_image(p.id, force=(not only_missing))
            if res.get('status') == 'success':
                success_count += 1
            else:
                error_count += 1
        except Exception as e:
            error_count += 1
            logger.error(f"Batch processing error on product {p.id}: {e}")

        processed += 1

    cache.set(CACHE_STATUS_KEY, {
        'is_running': False,
        'total': total,
        'processed': processed,
        'success_count': success_count,
        'error_count': error_count,
        'current_product': 'Finished',
        'message': f'Completed! Successfully processed {success_count} images ({error_count} errors).'
    }, 3600)


def start_batch_processing(product_ids=None, only_missing=True):
    """Starts batch processing in a background daemon thread."""
    current = get_sync_status()
    if current.get('is_running'):
        return False, "Image processing is already in progress"

    t = threading.Thread(
        target=_batch_process_worker,
        kwargs={'product_ids': product_ids, 'only_missing': only_missing},
        daemon=True
    )
    t.start()
    return True, "Batch image processing started successfully"
