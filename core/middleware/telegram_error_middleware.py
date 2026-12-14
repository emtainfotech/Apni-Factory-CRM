import hashlib
import logging
import traceback
from django.conf import settings
from django.core.cache import cache
from django.utils.deprecation import MiddlewareMixin
from core.services import telegram_service

logger = logging.getLogger(__name__)

_IGNORE_404_PREFIXES = ('/static/', '/media/', '/favicon.ico', '/apple-touch-icon', '/.well-known/')
_IGNORE_404_SCANNER_SUBSTRINGS = (
    '.php', '.env', '.git', 'wp-login', 'wp-admin', 'wp-content',
    'wp-includes', 'xmlrpc', 'phpmyadmin', 'cgi-bin', 'boaform',
)
_IGNORE_404_BOT_AGENTS = (
    'meta-externalagent', 'facebookexternalhit', 'googlebot', 'bingbot',
    'applebot', 'yandex', 'baiduspider', 'bytespider', 'semrushbot',
    'ahrefsbot', 'mj12bot', 'dotbot', 'petalbot', 'gptbot', 'claudebot',
    'slurp', 'duckduckbot', 'crawler', 'spider',
)


def _is_noisy_404(path, user_agent):
    lower_path = (path or '').lower()
    if lower_path.startswith(_IGNORE_404_PREFIXES):
        return True
    if any(tok in lower_path for tok in _IGNORE_404_SCANNER_SUBSTRINGS):
        return True
    lower_ua = (user_agent or '').lower()
    if any(bot in lower_ua for bot in _IGNORE_404_BOT_AGENTS):
        return True
    return False


class TelegramErrorMiddleware(MiddlewareMixin):
    """
    Middleware that captures unhandled exceptions (500s) and 404 responses,
    dispatching rate-limited alerts to the configured Telegram chat/channel.
    """

    def get_client_ip(self, request):
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            return x_forwarded_for.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR', 'Unknown')

    def _get_user_str(self, request):
        if hasattr(request, 'user') and request.user.is_authenticated:
            return f"{request.user.username} (ID: {request.user.id}, Role: {getattr(request.user, 'role', 'user')})"
        return "Anonymous"

    def process_exception(self, request, exception):
        try:
            # 404s are captured cleanly in process_response so unmatched URLs and Http404 are handled once
            from django.http import Http404
            if isinstance(exception, Http404):
                return None

            dedup_raw = f"{type(exception).__name__}:{request.path}"
            dedup_key = f"crm_tg_500_cd:{hashlib.md5(dedup_raw.encode('utf-8')).hexdigest()}"
            if cache.get(dedup_key):
                return None
            cache.set(dedup_key, True, 300)

            telegram_service.send_system_error_alert(
                service_name="ApniFactory CRM",
                error_type=type(exception).__name__,
                error_msg=str(exception),
                path=request.get_full_path(),
                method=request.method,
                traceback_text=traceback.format_exc(),
                user_info=self._get_user_str(request),
                ip_address=self.get_client_ip(request),
            )
        except Exception as e:
            logger.exception(f"TelegramErrorMiddleware failed to dispatch 500 alert: {e}")

        return None

    def _maybe_send_404_alert(self, request):
        path = getattr(request, 'path', '') or ''
        user_agent = request.META.get('HTTP_USER_AGENT', '')
        if _is_noisy_404(path, user_agent):
            return

        ip_addr = self.get_client_ip(request)
        full_path = request.get_full_path()
        dedup_raw = f"404:{request.method}:{path}:{ip_addr}"
        dedup_key = f"crm_tg_404_cd:{hashlib.md5(dedup_raw.encode('utf-8')).hexdigest()}"
        if cache.get(dedup_key):
            return

        burst_key = "crm_tg_404_burst_v1"
        burst_count = cache.get(burst_key, 0)
        if burst_count >= 10:
            return

        cache.set(dedup_key, True, 600)
        cache.set(burst_key, burst_count + 1, 300)

        telegram_service.send_404_error_alert(
            service_name="ApniFactory CRM",
            path=full_path,
            method=request.method,
            user_info=self._get_user_str(request),
            ip_address=ip_addr,
            user_agent=user_agent,
            referer=request.META.get('HTTP_REFERER', ''),
        )

    def process_response(self, request, response):
        if getattr(response, 'status_code', None) == 404:
            try:
                self._maybe_send_404_alert(request)
            except Exception as e:
                logger.warning(f"TelegramErrorMiddleware failed to dispatch 404 alert: {e}")

            if (
                settings.DEBUG
                and not getattr(response, '_is_custom_404', False)
                and not (getattr(request, 'path', '') or '').startswith(('/static/', '/media/'))
            ):
                try:
                    from core.error_views import custom_404
                    return custom_404(request)
                except Exception:
                    pass

        return response
