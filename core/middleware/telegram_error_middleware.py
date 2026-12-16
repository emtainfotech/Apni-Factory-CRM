import hashlib
import logging
import traceback
from django.conf import settings
from django.core.cache import cache
from django.utils.deprecation import MiddlewareMixin
from core.services import telegram_service

logger = logging.getLogger(__name__)


class TelegramErrorMiddleware(MiddlewareMixin):
    """
    Middleware that captures unhandled exceptions (500s) and renders custom 404 pages
    in debug mode, dispatching rate-limited 500 alerts to the configured Telegram chat/channel.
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

    def process_response(self, request, response):
        if getattr(response, 'status_code', None) == 404:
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
