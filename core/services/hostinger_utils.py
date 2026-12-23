from django.db import connections


class SchemaSafeRow:
    """Attribute-safe dict wrapper for Hostinger DB rows across schema revisions."""

    def __init__(self, data):
        self._data = data

    def __getattr__(self, name):
        return self._data.get(name)

    def __getitem__(self, name):
        return self._data.get(name)

    def __contains__(self, name):
        return name in self._data

    def get(self, name, default=None):
        return self._data.get(name, default)


def fetch_order_tracks_safe(order_id):
    """Fetch order_tracks rows via SELECT * so removed/renamed columns never raise 1054."""
    try:
        conn = connections['hostinger_db']
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM order_tracks WHERE order_id = %s", [order_id])
            cols = [col[0] for col in (cursor.description or [])]
            rows = cursor.fetchall()
    except Exception:
        return []

    items = [SchemaSafeRow(dict(zip(cols, row))) for row in rows]
    items.sort(
        key=lambda x: (
            x.created_at.timestamp() if hasattr(x.created_at, 'timestamp') else 0,
            x.id or 0,
        ),
        reverse=True,
    )
    return items
