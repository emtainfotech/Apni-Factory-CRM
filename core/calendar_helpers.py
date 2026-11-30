import urllib.parse
import datetime
from django.utils import timezone

def get_google_calendar_url(title, start_dt, end_dt=None, details='', location=''):
    """
    Generates a direct Google Calendar event creation URL.
    Format: https://calendar.google.com/calendar/render?action=TEMPLATE&text=...&dates=...&details=...&location=...
    """
    if not start_dt:
        return ''
    
    # Ensure UTC timezone formatting for Google Calendar
    if timezone.is_aware(start_dt):
        utc_start = start_dt.astimezone(datetime.timezone.utc)
    else:
        utc_start = start_dt
        
    if not end_dt:
        utc_end = utc_start + datetime.timedelta(minutes=30)
    else:
        utc_end = end_dt.astimezone(datetime.timezone.utc) if timezone.is_aware(end_dt) else end_dt

    start_str = utc_start.strftime('%Y%m%dT%H%M%SZ')
    end_str = utc_end.strftime('%Y%m%dT%H%M%SZ')

    params = {
        'action': 'TEMPLATE',
        'text': title,
        'dates': f"{start_str}/{end_str}",
        'details': details,
        'location': location
    }
    return f"https://calendar.google.com/calendar/render?{urllib.parse.urlencode(params)}"


def get_followup_google_calendar_url(call_log):
    """Generates Google Calendar URL from a CallLog object."""
    if not call_log or not call_log.follow_up_date:
        return ''
    
    customer = call_log.customer
    customer_title = getattr(customer, 'display_title', '') or getattr(customer, 'name', '') or getattr(customer, 'phone', 'Client')
    title = f"Apni Factory Follow-up: {customer_title}"
    
    rep_name = ""
    if call_log.employee:
        rep_name = call_log.employee.get_full_name() or call_log.employee.username
        
    details = (
        f"Scheduled Follow-up Callback\n"
        f"Party: {customer_title}\n"
        f"Phone: {customer.phone}\n"
        f"Type: {'Seller / Manufacturer' if getattr(customer, 'customer_type', '') == 'seller' else 'Buyer / Merchant'}\n"
        f"Callback Reason / Remark: {call_log.remark or 'Scheduled Client Follow-up'}\n"
        f"Representative: {rep_name or 'Assigned Employee'}\n"
        f"CRM Profile: https://crm.apnifactory.co.in/core/customers/{customer.id}/"
    )
    location = getattr(customer, 'city', '') or "Phone Call"
    return get_google_calendar_url(title, call_log.follow_up_date, details=details, location=location)


def generate_ics_calendar(call_log):
    """Generates iCalendar (.ics) format file content for standard calendar import."""
    if not call_log or not call_log.follow_up_date:
        return ""
    
    start_dt = call_log.follow_up_date
    if timezone.is_aware(start_dt):
        utc_start = start_dt.astimezone(datetime.timezone.utc)
    else:
        utc_start = start_dt
    utc_end = utc_start + datetime.timedelta(minutes=30)
    
    start_str = utc_start.strftime('%Y%m%dT%H%M%SZ')
    end_str = utc_end.strftime('%Y%m%dT%H%M%SZ')
    stamp_str = timezone.now().astimezone(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    
    customer = call_log.customer
    customer_title = getattr(customer, 'display_title', '') or getattr(customer, 'name', '') or getattr(customer, 'phone', 'Client')
    
    return f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Apni Factory//CRM Follow-up Calendar//EN
CALSCALE:GREGORIAN
METHOD:PUBLISH
BEGIN:VEVENT
UID:apnifactory-followup-{call_log.id}@apnifactory.co.in
DTSTAMP:{stamp_str}
DTSTART:{start_str}
DTEND:{end_str}
SUMMARY:Apni Factory Follow-up: {customer_title}
DESCRIPTION:Client: {customer_title}\\nPhone: {customer.phone}\\nRemark: {call_log.remark or 'Follow-up'}
LOCATION:{getattr(customer, 'city', 'Phone Call')}
STATUS:CONFIRMED
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:Reminder: Follow-up with {customer_title} in 30 minutes
TRIGGER:-PT30M
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:Reminder: Follow-up with {customer_title} now!
TRIGGER:PT0M
END:VALARM
END:VEVENT
END:VCALENDAR"""
