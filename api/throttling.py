from rest_framework.throttling import SimpleRateThrottle

# Internal VPS / loopback IPs used for server-to-server fallback
INTERNAL_EXEMPT_IPS = {'127.0.0.1', '::1', '194.238.18.50'}


class CatalogAnonRateThrottle(SimpleRateThrottle):
    """
    Rate-limits anonymous external callers on public catalog API endpoints
    while allowing internal server-to-server requests without throttling.
    """
    scope = 'catalog_anon'

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            return None

        remote_addr = request.META.get('REMOTE_ADDR', '')
        ident = self.get_ident(request)
        if remote_addr in INTERNAL_EXEMPT_IPS and ident in INTERNAL_EXEMPT_IPS:
            return None

        return self.cache_format % {
            'scope': self.scope,
            'ident': ident,
        }
