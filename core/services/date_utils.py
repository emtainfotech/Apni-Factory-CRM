from datetime import datetime, timedelta
from django.utils import timezone


def resolve_dashboard_period_range(
    period='today',
    start_date_str='',
    end_date_str='',
    specific_date_str='',
    today=None,
):
    """
    Resolves dashboard period presets ('today', 'yesterday', '7days', 'week',
    'month', 'year', 'date', 'custom', 'all') into:
    (normalized_period, start_date, end_date, label, orm_date_filter_dict).
    """
    if today is None:
        today = timezone.localdate()

    p = (period or 'today').strip().lower()
    s_str = (start_date_str or '').strip()
    e_str = (end_date_str or '').strip()
    d_str = (specific_date_str or '').strip()

    def _parse(val):
        if not val:
            return None
        try:
            return datetime.strptime(val, '%Y-%m-%d').date()
        except ValueError:
            return None

    parsed_single = _parse(d_str)
    if parsed_single and p in ('date', 'today', ''):
        p = 'date'

    start_date = None
    end_date = None
    label = "Today"

    if p == 'yesterday':
        yest = today - timedelta(days=1)
        start_date = yest
        end_date = yest
        label = "Yesterday"
    elif p == '7days':
        start_date = today - timedelta(days=6)
        end_date = today
        label = "Last 7 Days"
    elif p == 'week':
        start_date = today - timedelta(days=today.weekday())
        end_date = today
        label = "This Week"
    elif p == 'month':
        start_date = today.replace(day=1)
        end_date = today
        label = "This Month"
    elif p == 'year':
        start_date = today.replace(month=1, day=1)
        end_date = today
        label = "This Year"
    elif p == 'all':
        start_date = None
        end_date = None
        label = "All Time"
    elif p == 'date':
        target_d = parsed_single or _parse(s_str)
        if target_d:
            start_date = target_d
            end_date = target_d
            label = target_d.strftime('%d %b %Y')
        else:
            p = 'today'
            start_date = today
            end_date = today
            label = "Today"
    elif p == 'custom' or s_str or e_str:
        p = 'custom'
        start_date = _parse(s_str)
        end_date = _parse(e_str)
        if start_date and not end_date and not e_str:
            end_date = start_date
        if start_date and end_date:
            if start_date == end_date:
                label = start_date.strftime('%d %b %Y')
            else:
                label = f"{start_date.strftime('%d %b')} - {end_date.strftime('%d %b %Y')}"
        elif start_date:
            label = f"From {start_date.strftime('%d %b %Y')}"
        elif end_date:
            label = f"Until {end_date.strftime('%d %b %Y')}"
        else:
            label = "Custom Range"
    else:
        p = 'today'
        start_date = today
        end_date = today
        label = "Today"

    date_filter = {}
    if start_date and end_date:
        date_filter = {'created_at__date__gte': start_date, 'created_at__date__lte': end_date}
    elif start_date:
        date_filter = {'created_at__date__gte': start_date}
    elif end_date:
        date_filter = {'created_at__date__lte': end_date}

    return p, start_date, end_date, label, date_filter
