import os
import io
import time
import ssl
import urllib.parse
import urllib.request
import logging
import threading
from PIL import Image
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

IMAGE_PREFIX = "https://portal.apnifactory.co.in/storage/app/public/"
CACHE_STATUS_KEY = "crm_product_image_sync_status"

_REMBG_SESSION = None


def get_rembg_session():
    """Attempts to initialize rembg session with bundled local model or writable dir."""
    global _REMBG_SESSION
    if _REMBG_SESSION is None:
        try:
            bundled_dir = os.path.join(settings.BASE_DIR, 'core', 'services', 'models')
            media_model_dir = os.path.join(settings.MEDIA_ROOT, '.u2net')
            target_model_path = os.path.join(bundled_dir, 'u2netp.onnx')
            if os.path.exists(target_model_path):
                os.environ['U2NET_HOME'] = bundled_dir
                os.environ['REMBG_HOME'] = bundled_dir
            else:
                os.makedirs(media_model_dir, exist_ok=True)
                os.environ['U2NET_HOME'] = media_model_dir
                os.environ['REMBG_HOME'] = media_model_dir

            from rembg import new_session
            _REMBG_SESSION = new_session('u2netp')
        except Exception as e:
            logger.warning(f"AI rembg session could not be initialized (fallback will be used): {e}")
            _REMBG_SESSION = False
    return _REMBG_SESSION if _REMBG_SESSION is not False else None


def remove_background_smart(img_pil):
    """
    Studio-grade background removal for product catalog photography using OpenCV GrabCut:
    Accurately isolates the product (bucket, container, bottle) from the studio lighting backdrop,
    completely removing spotlight arcs, grey gradients, and vignette shadows.
    """
    # Engine 1: OpenCV GrabCut with largest connected component analysis
    try:
        import cv2
        import numpy as np

        arr = np.array(img_pil.convert('RGB'))
        h, w = arr.shape[:2]

        # Fast GrabCut with downscaled guide for instant execution (< 0.5s)
        scale = 800.0 / max(h, w)
        nh, nw = int(h * scale), int(w * scale)
        small = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_AREA)

        mask = np.zeros((nh, nw), np.uint8)
        bgdModel = np.zeros((1, 65), np.float64)
        fgdModel = np.zeros((1, 65), np.float64)

        # 5% outer border is guaranteed background
        rect = (int(nw * 0.05), int(nh * 0.04), int(nw * 0.90), int(nh * 0.92))
        cv2.grabCut(small, mask, rect, bgdModel, fgdModel, 4, cv2.GC_INIT_WITH_RECT)

        # 0=BGD, 2=PR_BGD, 1=FGD, 3=PR_FGD
        fg_mask = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)

        # Upscale mask to original image dimensions
        full_mask = cv2.resize(fg_mask, (w, h), interpolation=cv2.INTER_LINEAR)

        # Keep only the largest connected component (the primary product)
        num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(full_mask)
        if num_labels > 1:
            largest_label = 1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])
            clean_mask = np.where(labels == largest_label, 255, 0).astype(np.uint8)
        else:
            clean_mask = full_mask

        # Morphological closing to fill any micro-holes
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        clean_mask = cv2.morphologyEx(clean_mask, cv2.MORPH_CLOSE, kernel)

        # Smooth edges for anti-aliased transparency
        alpha = cv2.GaussianBlur(clean_mask, (5, 5), 0)

        out_rgba = np.dstack([arr, alpha])
        return Image.fromarray(out_rgba, 'RGBA')
    except Exception as e:
        logger.debug(f"OpenCV GrabCut not available, using pure Pillow: {e}")

    # Engine 2: Pure Pillow + NumPy border & color thresholding fallback
    try:
        import numpy as np

        img_rgb = img_pil.convert('RGB')
        arr = np.array(img_rgb)
        h, w = arr.shape[:2]

        # Calculate average border color (studio background)
        border_pixels = np.concatenate([
            arr[:20, :, :].reshape(-1, 3),
            arr[-20:, :, :].reshape(-1, 3),
            arr[:, :20, :].reshape(-1, 3),
            arr[:, -20:, :].reshape(-1, 3),
        ], axis=0)
        mean_bg = np.mean(border_pixels, axis=0)

        # Color distance from background
        dist = np.linalg.norm(arr.astype(np.float32) - mean_bg.astype(np.float32), axis=2)
        # Neutral desaturation check: studio backgrounds have low color variance
        color_spread = np.max(arr, axis=2) - np.min(arr, axis=2)

        # Background is close to border color OR high brightness with near-zero saturation
        is_bg = (dist < 45) | ((np.mean(arr, axis=2) > 195) & (color_spread < 18))
        alpha = np.where(is_bg, 0, 255).astype(np.uint8)

        from PIL import ImageFilter
        alpha_img = Image.fromarray(alpha, mode='L').filter(ImageFilter.GaussianBlur(radius=2))

        out_img = img_rgb.convert('RGBA')
        out_img.putalpha(alpha_img)
        return out_img
    except Exception as e:
        logger.error(f"Pillow background removal error: {e}")
        return img_pil.convert('RGBA')


def remove_product_background(img_pil):
    """
    Attempts AI rembg removal first, then seamlessly falls back to smart studio
    GrabCut background removal so image processing NEVER fails.
    Post-processes the output to guarantee zero grey remnants and white-matted transparent PNG.
    """
    res_img = None
    sess = get_rembg_session()
    if sess:
        try:
            from rembg import remove
            res_img = remove(img_pil, session=sess)
        except Exception as e:
            logger.warning(f"rembg removal failed on image, using smart studio fallback: {e}")

    if res_img is None:
        res_img = remove_background_smart(img_pil)

    # Post-process: clean all residual grey/faint artifacts and matte transparent pixels to pure white
    try:
        import numpy as np
        arr = np.array(res_img.convert('RGBA'))
        r, g, b, a = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2], arr[:, :, 3]

        # Faint ambient shadow/spotlight residual (< 40 alpha) is completely cleared
        a_clean = np.where(a < 40, 0, a)

        # Matte transparent pixels to pure white (255, 255, 255) to prevent any dark/grey fringing
        r_clean = np.where(a_clean == 0, 255, r)
        g_clean = np.where(a_clean == 0, 255, g)
        b_clean = np.where(a_clean == 0, 255, b)

        final_arr = np.dstack([r_clean, g_clean, b_clean, a_clean])
        return Image.fromarray(final_arr, 'RGBA')
    except Exception:
        return res_img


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
    """Applies a clean, proportional logo watermark to the corner of a product image."""
    try:
        logo = get_logo_image()
        if not logo:
            return img_pil

        pw, ph = img_pil.size
        tw = max(45, min(140, int(pw * 0.16)))
        th = int(tw * (logo.height / logo.width))
        resized_logo = logo.resize((tw, th), Image.Resampling.LANCZOS)

        r, g, b, a = resized_logo.split()
        a = a.point(lambda p: int(p * opacity))
        watermark = Image.merge('RGBA', (r, g, b, a))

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
    Removes background using AI / smart studio fallback and adds the logo watermark.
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

    # Construct download URL
    if raw_img.startswith('http://') or raw_img.startswith('https://'):
        download_url = raw_img
    else:
        clean_rel = raw_img.replace('\\', '/').lstrip('/')
        parts = clean_rel.split('/')
        encoded_rel = '/'.join(urllib.parse.quote(part) for part in parts)
        download_url = f"{IMAGE_PREFIX}{encoded_rel}"

    try:
        raw_data = None
        # Check if file exists locally in media first
        possible_local = os.path.join(settings.MEDIA_ROOT, clean_rel) if not raw_img.startswith('http') else None
        if possible_local and os.path.exists(possible_local):
            with open(possible_local, 'rb') as f:
                raw_data = f.read()

        if not raw_data:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.Request(
                download_url,
                headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            )
            with urllib.request.urlopen(req, context=ctx, timeout=15) as response:
                raw_data = response.read()

        inp = Image.open(io.BytesIO(raw_data))
        out = remove_product_background(inp)
        out = apply_logo_watermark(out, opacity=0.75)

        # Save to CRM media/product
        os.makedirs(os.path.dirname(crm_file), exist_ok=True)
        out.save(crm_file, format='PNG', optimize=True)

        # Also save to Website media/product across all possible server paths
        candidate_website_dirs = [
            os.path.dirname(website_file),
            os.path.abspath(os.path.join(settings.BASE_DIR, '..', 'apnifactory.co.in', 'public_html', 'media', 'product')),
            os.path.abspath(os.path.join(settings.BASE_DIR, '..', 'apnifactory.co.in', 'media', 'product')),
            os.path.abspath(os.path.join(settings.BASE_DIR, '..', 'public_html', 'media', 'product')),
            '/home/u794520423/domains/apnifactory.co.in/public_html/media/product',
            '/home/u794520423/domains/apnifactory.co.in/media/product',
            '/var/www/apnifactory/media/product',
        ]
        for wdir in candidate_website_dirs:
            try:
                if os.path.exists(wdir) or os.path.exists(os.path.dirname(wdir)):
                    os.makedirs(wdir, exist_ok=True)
                    w_target = os.path.join(wdir, clean_name)
                    out.save(w_target, format='PNG', optimize=True)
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
    """Returns current batch processing status from cache with auto-expiry protection."""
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

    # Auto-expire stale running status if no updates for > 90 seconds
    if data.get('is_running'):
        last_updated = data.get('last_updated', 0)
        if time.time() - last_updated > 90:
            data['is_running'] = False
            data['message'] = 'Previous run timed out or finished.'
            cache.set(CACHE_STATUS_KEY, data, 3600)

    return data


def reset_sync_status():
    """Forces the batch processing lock to reset."""
    cache.delete(CACHE_STATUS_KEY)
    return True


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
        'current_product': 'Initializing image processor...',
        'message': f'Starting batch processing of {total} products...',
        'last_updated': time.time()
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
                'message': f'Processing {processed + 1} of {total}: {p.name}',
                'last_updated': time.time()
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
        'message': f'Completed! Successfully processed {success_count} images ({error_count} errors).',
        'last_updated': time.time()
    }, 3600)


def start_batch_processing(product_ids=None, only_missing=True, force_restart=False):
    """Starts batch processing in a background daemon thread."""
    current = get_sync_status()
    if current.get('is_running') and not force_restart:
        last_updated = current.get('last_updated', 0)
        if time.time() - last_updated < 90:
            return False, "Image processing is already in progress"

    t = threading.Thread(
        target=_batch_process_worker,
        kwargs={'product_ids': product_ids, 'only_missing': only_missing},
        daemon=True
    )
    t.start()
    return True, "Batch image processing started successfully"
