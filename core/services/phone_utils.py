import re
from zoneinfo import ZoneInfo
from django.db.models import Q
from django.urls import reverse

IST_TZ = ZoneInfo("Asia/Kolkata")


def normalize_indian_phone_10(raw_phone):
    """
    Normalizes any phone string to a clean 10-digit Indian mobile number by stripping
    non-digits and leading '0' / '91' / '+91' country/trunk prefixes when length > 10.
    Preserves synthetic placeholders like 'TEMP_...' or 'web_...'.
    """
    if raw_phone is None:
        return ""
    s = str(raw_phone).strip()
    if not s:
        return ""
    if s.startswith(('TEMP_', 'web_')):
        return s

    if s.endswith('.0') and s[:-2].replace('+', '').replace(' ', '').replace('-', '').isdigit():
        s = s[:-2]

    digits = re.sub(r'\D', '', s)
    if not digits:
        return ""

    while len(digits) > 10 and digits.startswith('0'):
        digits = digits[1:]
    while len(digits) > 10 and digits.startswith('91'):
        digits = digits[2:]
        while len(digits) > 10 and digits.startswith('0'):
            digits = digits[1:]

    if len(digits) > 10:
        digits = digits[-10:]
    return digits


def is_valid_10_digit_phone(phone):
    return bool(phone and phone.isdigit() and len(phone) == 10)


def find_customer_by_phone(raw_phone, exclude_pk=None):
    """
    Finds an existing Customer matching the normalized 10-digit mobile number across
    exact, '0'-prefixed, '91'-prefixed, '+91'-prefixed, or whatsapp_number variants.
    """
    from core.models import Customer

    p10 = normalize_indian_phone_10(raw_phone)
    if not p10:
        return None

    base_qs = Customer.objects.select_related('assigned_to', 'created_by')
    if exclude_pk:
        base_qs = base_qs.exclude(pk=exclude_pk)

    # Fast exact match first (uses unique index on Customer.phone)
    exact = base_qs.filter(phone=p10).first()
    if exact:
        return exact

    if not is_valid_10_digit_phone(p10):
        return None

    candidates = base_qs.filter(
        Q(phone=p10)
        | Q(phone=f"0{p10}")
        | Q(phone=f"91{p10}")
        | Q(phone=f"+91{p10}")
        | Q(whatsapp_number=p10)
        | Q(whatsapp_number=f"0{p10}")
        | Q(whatsapp_number=f"91{p10}")
        | Q(phone__endswith=p10)
        | Q(whatsapp_number__endswith=p10)
    ).order_by('id')

    for cust in candidates:
        if normalize_indian_phone_10(cust.phone) == p10 or normalize_indian_phone_10(cust.whatsapp_number) == p10:
            return cust
    return None


def get_customer_remarks_payload(customer, limit=15):
    """
    Returns ordered CallLog remarks (with employee attribution & timestamps) for a customer.
    """
    remarks = []
    logs_qs = customer.call_logs.select_related('employee').order_by('-created_at')
    total_count = logs_qs.count()

    for log in logs_qs[:limit]:
        emp_name = 'System'
        emp_username = ''
        if log.employee:
            emp_name = log.employee.get_full_name() or log.employee.username
            emp_username = log.employee.username

        created_str = ''
        if log.created_at:
            created_str = log.created_at.astimezone(IST_TZ).strftime('%d %b %Y, %I:%M %p')

        follow_up_str = ''
        if log.follow_up_date:
            follow_up_str = log.follow_up_date.astimezone(IST_TZ).strftime('%d %b %Y, %I:%M %p')

        remarks.append({
            'id': log.id,
            'employee_name': emp_name,
            'employee_username': emp_username,
            'call_status': log.call_status,
            'call_status_display': log.get_call_status_display(),
            'remark': log.remark or '',
            'follow_up_date': follow_up_str,
            'created_at': created_str,
        })

    return remarks, total_count


def build_duplicate_customer_payload(existing, portal='employee'):
    """
    Builds JSON-serializable metadata + cross-employee remarks for duplicate detection UI.
    """
    assigned_name = 'Unassigned'
    if existing.assigned_to:
        assigned_name = existing.assigned_to.get_full_name() or existing.assigned_to.username

    created_by_name = 'N/A'
    if existing.created_by:
        created_by_name = existing.created_by.get_full_name() or existing.created_by.username

    created_at_str = ''
    if existing.created_at:
        created_at_str = existing.created_at.astimezone(IST_TZ).strftime('%d %b %Y, %I:%M %p')

    full_name = f"{existing.first_name or ''} {existing.last_name or ''}".strip()
    display_name = full_name or existing.company_name or existing.phone

    if portal == 'admin':
        profile_url = reverse('customer_detail', kwargs={'customer_id': existing.id})
    else:
        profile_url = reverse('employee_portal:customer_detail', kwargs={'customer_id': existing.id})

    remarks, remarks_count = get_customer_remarks_payload(existing, limit=15)

    return {
        'id': existing.id,
        'name': display_name,
        'first_name': existing.first_name or '',
        'last_name': existing.last_name or '',
        'company_name': existing.company_name or '',
        'customer_type': existing.customer_type,
        'customer_type_display': existing.get_customer_type_display(),
        'phone': normalize_indian_phone_10(existing.phone) or existing.phone,
        'whatsapp_number': normalize_indian_phone_10(existing.whatsapp_number) or '',
        'email': existing.email or '',
        'city': existing.city or '',
        'state': existing.state or '',
        'status': existing.get_status_display() if hasattr(existing, 'get_status_display') else existing.status,
        'lead_source': existing.get_lead_source_display() if hasattr(existing, 'get_lead_source_display') else existing.lead_source,
        'assigned_to': assigned_name,
        'created_by': created_by_name,
        'created_at': created_at_str,
        'profile_url': profile_url,
        'notes': existing.notes or '',
        'remarks_count': remarks_count,
        'remarks': remarks,
    }
