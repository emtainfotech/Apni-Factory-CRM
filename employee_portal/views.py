import json
from functools import wraps
from datetime import datetime, timedelta
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Q, Sum, Max, Count, Avg, Min
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.urls import reverse
import os
# Core and Auth Models
from authentication.models import User, Notification
from core.models import (
    Customer, Attendance, Break, CallLog, CustomerActivityLog,
    Invoice, InvoiceItem, Transaction, LeaveRequest, MissedPunchOutRecord
)
from core.forms import CustomerModalForm, EmployeeCustomerCreateForm

# Hostinger Data Models
from hostinger_data.models import (
    Customers as HostingerCustomer, Orders as HostingerOrders,
    Orderdetail as HostingerOrderDetail, OrderTracks as HostingerOrderTrack,
    OrderStatus as HostingerOrderStatus, Categories as HostingerCategory,
    Brands as HostingerBrand, Products as HostingerProduct
)

# Core Views/Utils for Invoice Actions
from core.views import (
    finalize_invoice as core_finalize_invoice,
    download_invoice_pdf as core_download_invoice_pdf,
    send_invoice_email as core_send_invoice_email,
    send_invoice_whatsapp as core_send_invoice_whatsapp
)
from core.invoice_utils import calculate_gst_values, get_next_invoice_number

# ==========================================
#              DECORATORS
# ==========================================

def employee_required(view_func):
    """Restricts access to employees, managers, and superusers/admins only.
    Also blocks employees whose is_employee_active flag has been disabled by admin.
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        # Admins / superusers are always allowed
        if request.user.is_superuser or request.user.role == 'admin':
            return view_func(request, *args, **kwargs)
        # Check valid role
        if request.user.role not in ['employee', 'manager']:
            messages.error(request, "Access restricted to Employee Portal.")
            return redirect('login')
        # Check admin-controlled active status
        if not getattr(request.user, 'is_employee_active', True):
            messages.error(
                request,
                "Your account has been deactivated. Please contact your administrator."
            )
            from django.contrib.auth import logout
            logout(request)
            return redirect('login')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def attendance_required(view_func):
    """
    Checks if employee has punched in for today before allowing dashboard actions.
    Admins/Superusers are exempted.
    """
    def _wrapped_view(request, *args, **kwargs):
        if request.user.is_superuser or request.user.role == 'admin':
            return view_func(request, *args, **kwargs)
        
        today = timezone.now().date()
        attendance = Attendance.objects.filter(user=request.user, date=today, is_punched_in=True).first()
        
        if not attendance:
            messages.warning(request, "Please Punch-In to access this feature.")
            return redirect('employee_portal:dashboard')
            
        return view_func(request, *args, **kwargs)
    return _wrapped_view

# ==========================================
#              UTILITY LOGIC
# ==========================================

def get_employee_remote_orders(employee):
    """
    Retrieves remote Hostinger Orders placed by customers assigned to the logged-in employee.
    Matches using customer mobile numbers, whatsapp numbers, or GSTINs.
    """
    assigned_customers = Customer.objects.filter(assigned_to=employee)
    phones = [c.phone for c in assigned_customers if c.phone]
    whatsapp_numbers = [c.whatsapp_number for c in assigned_customers if c.whatsapp_number]
    gst_numbers = [c.gst_number for c in assigned_customers if c.gst_number]
    
    remote_cust_ids = []
    if phones or whatsapp_numbers or gst_numbers:
        q_filter = Q()
        if phones:
            q_filter |= Q(mobile__in=phones)
        if whatsapp_numbers:
            q_filter |= Q(whatsappno__in=whatsapp_numbers)
        if gst_numbers:
            q_filter |= Q(gstorpan__in=gst_numbers)
            
        remote_cust_ids = list(
            HostingerCustomer.objects.using('hostinger_db')
            .filter(q_filter)
            .values_list('id', flat=True)
        )
        
    if remote_cust_ids:
        return HostingerOrders.objects.using('hostinger_db').filter(customer_id__in=remote_cust_ids).order_by('-created_at')
    
    return HostingerOrders.objects.none()


def get_single_customer_remote_orders(customer):
    """Fetches remote Hostinger orders for a single customer by matching identifiers."""
    phones = [customer.phone] if customer.phone else []
    if customer.whatsapp_number:
        phones.append(customer.whatsapp_number)
    
    gst_numbers = [customer.gst_number] if customer.gst_number else []
    
    remote_cust_ids = []
    if phones or gst_numbers:
        q_filter = Q()
        if phones:
            q_filter |= Q(mobile__in=phones) | Q(whatsappno__in=phones)
        if gst_numbers:
            q_filter |= Q(gstorpan__in=gst_numbers)
            
        remote_cust_ids = list(
            HostingerCustomer.objects.using('hostinger_db')
            .filter(q_filter)
            .values_list('id', flat=True)
        )
        
    if remote_cust_ids:
        return HostingerOrders.objects.using('hostinger_db').filter(customer_id__in=remote_cust_ids).order_by('-created_at')
    
    return HostingerOrders.objects.none()

# ==========================================
#              CORE VIEWS
# ==========================================

@login_required
@employee_required
def dashboard(request):
    """Streamlined employee dashboard with attendance timeline and live e-commerce metrics."""
    today = timezone.localdate()
    attendance = Attendance.objects.filter(user=request.user, date=today).first()
    
    work_seconds = 0
    break_seconds = 0
    current_break_start = None
    
    if attendance and attendance.is_punched_in:
        now = timezone.now()
        total_duration = (now - attendance.punch_in).total_seconds()
        
        for b in attendance.breaks.all():
            if b.duration:
                break_seconds += b.duration.total_seconds()
            elif b.break_end is None:
                # Active break
                current_break_start = b.break_start.isoformat()
                break_seconds += (now - b.break_start).total_seconds()
                
        work_seconds = total_duration - break_seconds
    
    # Calculate stats for the employee
    assigned_leads = Customer.objects.filter(assigned_to=request.user, status='lead').count()
    active_customers = Customer.objects.filter(assigned_to=request.user, status='customer').count()
    unassigned_leads_count = Customer.objects.filter(assigned_to__isnull=True).count()

    # 1. Calls Analysis for Employee (with Previous Days / Date Filter)
    from core.services.date_utils import resolve_dashboard_period_range
    raw_call_period = request.GET.get('call_period', 'today').strip().lower()
    call_date_str = request.GET.get('call_date', '').strip()
    call_start_str = request.GET.get('start_date', '').strip()
    call_end_str = request.GET.get('end_date', '').strip()
    call_status_filter = request.GET.get('call_status', '').strip()

    call_period, call_start, call_end, call_period_label, call_date_filter = resolve_dashboard_period_range(
        period=raw_call_period,
        start_date_str=call_start_str,
        end_date_str=call_end_str,
        specific_date_str=call_date_str,
        today=today,
    )

    calls_period_all_qs = CallLog.objects.filter(employee=request.user, **call_date_filter)
    period_calls_total = calls_period_all_qs.count()
    period_connected_calls = calls_period_all_qs.filter(call_status='connected').count()
    period_followup_calls = calls_period_all_qs.filter(call_status='follow_up').count()
    period_not_connected_calls = calls_period_all_qs.filter(call_status__in=['not_connected', 'busy', 'no_answer']).count()
    period_connection_rate = round((period_connected_calls / period_calls_total * 100), 1) if period_calls_total > 0 else 0

    total_call_seconds = calls_period_all_qs.aggregate(s=Sum('call_duration'))['s'] or 0
    call_talk_minutes = round(total_call_seconds / 60, 1) if total_call_seconds else 0

    calls_period_filtered_qs = calls_period_all_qs
    if call_status_filter in ('connected', 'not_connected', 'busy', 'no_answer', 'follow_up'):
        calls_period_filtered_qs = calls_period_filtered_qs.filter(call_status=call_status_filter)

    period_call_logs = calls_period_filtered_qs.select_related('customer').order_by('-created_at')[:100]

    # Today baseline metrics
    calls_today_qs = CallLog.objects.filter(employee=request.user, created_at__date=today)
    today_calls = calls_today_qs.count()
    today_connected_calls = calls_today_qs.filter(call_status='connected').count()
    today_followup_calls = calls_today_qs.filter(call_status='follow_up').count()
    today_not_connected_calls = calls_today_qs.filter(call_status__in=['not_connected', 'busy', 'no_answer']).count()
    connection_rate = period_connection_rate
    today_call_logs = period_call_logs

    week_start = today - timedelta(days=today.weekday())
    week_calls = CallLog.objects.filter(employee=request.user, created_at__date__gte=week_start).count()
    month_calls = CallLog.objects.filter(employee=request.user, created_at__year=today.year, created_at__month=today.month).count()

    # Leads assigned to this employee waiting for their first call
    waiting_first_call_qs = Customer.objects.filter(assigned_to=request.user).annotate(c_count=Count('call_logs')).filter(c_count=0)
    waiting_first_call_count = waiting_first_call_qs.count()
    waiting_first_call_leads = waiting_first_call_qs.order_by('-created_at')[:10]

    # 2. Today's Scheduled Follow-ups
    todays_followups = list(CallLog.objects.filter(
        Q(employee=request.user) | Q(customer__assigned_to=request.user),
        follow_up_date__date=today
    ).select_related('customer').order_by('follow_up_date'))
    todays_followups_count = len(todays_followups)

    from core.calendar_helpers import get_followup_google_calendar_url
    for f in todays_followups:
        f.google_calendar_url = get_followup_google_calendar_url(f)

    overdue_followups_count = CallLog.objects.filter(
        Q(employee=request.user) | Q(customer__assigned_to=request.user),
        follow_up_date__date__lt=today,
        follow_up_date__isnull=False
    ).count()

    # 3. Customers Connected by Employee in Selected Call Period
    created_cust_ids_period = set(Customer.objects.filter(
        created_by=request.user,
        **call_date_filter
    ).values_list('id', flat=True))

    updated_cust_ids_period = set(CustomerActivityLog.objects.filter(
        employee=request.user,
        **call_date_filter
    ).values_list('customer_id', flat=True))

    call_ids_period = set(calls_period_all_qs.values_list('customer_id', flat=True))

    connected_period_cust_ids = created_cust_ids_period.union(updated_cust_ids_period).union(call_ids_period)
    connected_today_count = len(connected_period_cust_ids)
    connected_today_created = len(created_cust_ids_period)
    connected_today_updated = len(updated_cust_ids_period)
    connected_today_buyers = Customer.objects.filter(id__in=connected_period_cust_ids, customer_type='buyer').count()
    connected_today_sellers = Customer.objects.filter(id__in=connected_period_cust_ids, customer_type='seller').count()

    # Month figures
    created_cust_ids_month = set(Customer.objects.filter(
        created_by=request.user,
        created_at__year=today.year,
        created_at__month=today.month
    ).values_list('id', flat=True))

    updated_cust_ids_month = set(CustomerActivityLog.objects.filter(
        employee=request.user,
        created_at__year=today.year,
        created_at__month=today.month
    ).values_list('customer_id', flat=True))

    call_ids_month = set(CallLog.objects.filter(
        employee=request.user,
        created_at__year=today.year,
        created_at__month=today.month
    ).values_list('customer_id', flat=True))

    connected_month_cust_ids = created_cust_ids_month.union(updated_cust_ids_month).union(call_ids_month)
    connected_month_count = len(connected_month_cust_ids)
    connected_month_created = len(created_cust_ids_month)
    connected_month_updated = len(updated_cust_ids_month)
    connected_month_buyers = Customer.objects.filter(id__in=connected_month_cust_ids, customer_type='buyer').count()
    connected_month_sellers = Customer.objects.filter(id__in=connected_month_cust_ids, customer_type='seller').count()

    created_cust_ids_all = set(Customer.objects.filter(created_by=request.user).values_list('id', flat=True))
    updated_cust_ids_all = set(CustomerActivityLog.objects.filter(employee=request.user).values_list('customer_id', flat=True))
    call_ids_all = set(CallLog.objects.filter(employee=request.user).values_list('customer_id', flat=True))
    connected_all_count = len(created_cust_ids_all.union(updated_cust_ids_all).union(call_ids_all))

    # Recent customer connections / activity stream for this employee (last 6 items)
    recent_connection_logs = CustomerActivityLog.objects.filter(
        employee=request.user
    ).select_related('customer').order_by('-created_at')[:6]
    
    # Live E-commerce mapping statistics
    remote_orders = get_employee_remote_orders(request.user)
    
    # Sum total order business
    total_business = 0
    if remote_orders.exists():
        total_business = remote_orders.aggregate(total=Sum('grandtotal'))['total'] or 0
    
    existing_states = list(Customer.objects.exclude(state__isnull=True).exclude(state='').values_list('state', flat=True).distinct().order_by('state'))
    state_choices = [s for s in existing_states if s and s.strip()]
    create_customer_form = EmployeeCustomerCreateForm(initial={'country': 'India', 'lead_source': 'manual', 'status': 'lead', 'customer_type': 'buyer'})

    context = {
        'attendance': attendance,
        'work_seconds': int(work_seconds),
        'break_seconds': int(break_seconds),
        'current_break_start': current_break_start,
        'assigned_leads': assigned_leads,
        'active_customers': active_customers,
        'today_calls': today_calls,
        'today_connected_calls': today_connected_calls,
        'today_followup_calls': today_followup_calls,
        'today_not_connected_calls': today_not_connected_calls,
        'period_calls_total': period_calls_total,
        'period_connected_calls': period_connected_calls,
        'period_followup_calls': period_followup_calls,
        'period_not_connected_calls': period_not_connected_calls,
        'call_period': call_period,
        'call_period_label': call_period_label,
        'selected_call_date': call_start.strftime('%Y-%m-%d') if (call_period == 'date' and call_start) else call_date_str,
        'selected_start_date': call_start.strftime('%Y-%m-%d') if call_start else '',
        'selected_end_date': call_end.strftime('%Y-%m-%d') if call_end else '',
        'selected_call_status': call_status_filter,
        'today_iso': today.strftime('%Y-%m-%d'),
        'call_status_choices': CallLog.CALL_STATUS_CHOICES,
        'connection_rate': connection_rate,
        'call_talk_minutes': call_talk_minutes,
        'week_calls': week_calls,
        'month_calls': month_calls,
        'today_call_logs': today_call_logs,
        'waiting_first_call_count': waiting_first_call_count,
        'waiting_first_call_leads': waiting_first_call_leads,
        'unassigned_leads_count': unassigned_leads_count,
        'todays_followups': todays_followups,
        'todays_followups_count': todays_followups_count,
        'overdue_followups_count': overdue_followups_count,
        'connected_today_count': connected_today_count,
        'connected_today_created': connected_today_created,
        'connected_today_updated': connected_today_updated,
        'connected_today_buyers': connected_today_buyers,
        'connected_today_sellers': connected_today_sellers,
        'connected_month_count': connected_month_count,
        'connected_month_created': connected_month_created,
        'connected_month_updated': connected_month_updated,
        'connected_month_buyers': connected_month_buyers,
        'connected_month_sellers': connected_month_sellers,
        'connected_all_count': connected_all_count,
        'recent_connection_logs': recent_connection_logs,
        'total_business': total_business,
        'recent_calls': CallLog.objects.filter(employee=request.user).order_by('-created_at')[:10],
        'recent_orders': remote_orders[:5] if remote_orders.exists() else [],
        'create_customer_form': create_customer_form,
        'state_choices': state_choices,
    }
    return render(request, 'employee_portal/dashboard.html', context)


@login_required
@employee_required
def attendance_history(request):
    """View historical attendance records for the logged-in employee."""
    attendance_qs = Attendance.objects.filter(user=request.user).order_by('-date', '-punch_in')
    paginator = Paginator(attendance_qs, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'employee_portal/attendance_history.html', {'page_obj': page_obj})


@login_required
@employee_required
def punch_in(request):
    """Handles Punch In.
    Rules:
    - Blocked on Sundays (weekday() == 6)
    - If previous working day had no punch-out, redirect to missed-punchout form first
    - Records IP, user agent, and late status (threshold: 09:30 IST)
    """
    from zoneinfo import ZoneInfo
    kolkata_tz = ZoneInfo('Asia/Kolkata')
    now_local = timezone.now().astimezone(kolkata_tz)
    today = now_local.date()

    # --- Sunday Block ---
    if today.weekday() == 6:  # Sunday
        messages.error(request, "ðŸš« Today is Sunday â€” a weekly off. Punch-in is not allowed.")
        return redirect('employee_portal:dashboard')

    # --- Missed Punch-Out Check ---
    # Look for yesterday's (or most recent working day's) attendance with no punch-out
    yesterday = today - timedelta(days=1)
    # Skip Sunday when calculating previous working day
    if yesterday.weekday() == 6:
        yesterday = today - timedelta(days=2)

    missed_attendance = Attendance.objects.filter(
        user=request.user,
        date=yesterday,
        punch_in__isnull=False,
        punch_out__isnull=True,
    ).first()

    # Only block if we haven't already collected a missed-punchout record for that day
    already_reported = MissedPunchOutRecord.objects.filter(
        user=request.user, missed_date=yesterday
    ).exists()

    if missed_attendance and not already_reported:
        # Store context in session so the form knows which day to fix
        request.session['missed_punchout_date'] = str(yesterday)
        messages.warning(
            request,
            f"âš ï¸ You forgot to punch out on {yesterday.strftime('%d %b %Y')}. "
            "Please provide your exit time and reason before punching in today."
        )
        return redirect('employee_portal:missed_punchout_form')

    # --- Normal Punch In ---
    attendance, created = Attendance.objects.get_or_create(user=request.user, date=today)

    if not attendance.is_punched_in:
        now_utc = timezone.now()
        attendance.punch_in = now_utc
        attendance.is_punched_in = True
        attendance.status = 'present'

        # Extract IP Address
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        ip = x_forwarded_for.split(',')[0].strip() if x_forwarded_for else request.META.get('REMOTE_ADDR')
        attendance.ip_address = ip
        attendance.user_agent = request.META.get('HTTP_USER_AGENT', '')

        # Determine Late Status (threshold: 09:30 IST)
        late_threshold = now_local.replace(hour=9, minute=30, second=0, microsecond=0)
        is_late = now_local > late_threshold
        attendance.is_late = is_late
        attendance.save()

        if is_late:
            Notification.objects.create(
                recipient=request.user,
                message=f"â° Late punch-in recorded today at {now_local.strftime('%H:%M')} IST.",
            )
            admins = User.objects.filter(Q(role='admin') | Q(is_superuser=True))
            for admin in admins:
                Notification.objects.create(
                    recipient=admin,
                    message=(
                        f"ðŸ”´ Late Punch Alert: {request.user.get_display_name()} punched in "
                        f"at {now_local.strftime('%H:%M')} IST from IP {ip}."
                    ),
                )

        messages.success(request, f"âœ… Punched-in successfully at {now_local.strftime('%H:%M')} IST.")
    else:
        messages.info(request, "You are already punched-in.")

    return redirect(request.META.get('HTTP_REFERER', reverse('employee_portal:dashboard')))


@login_required
@employee_required
def missed_punchout_form(request):
    """Interstitial form: employee submits yesterday's exit time & reason before today's punch-in."""
    missed_date_str = request.session.get('missed_punchout_date')
    if not missed_date_str:
        return redirect('employee_portal:punch_in')

    from datetime import date as date_cls
    missed_date = date_cls.fromisoformat(missed_date_str)

    if request.method == 'POST':
        exit_time_str = request.POST.get('exit_time', '').strip()
        reason = request.POST.get('reason', '').strip()

        if not exit_time_str or not reason:
            messages.error(request, "Both exit time and reason are required.")
            return render(request, 'employee_portal/missed_punchout_form.html', {'missed_date': missed_date})

        try:
            from datetime import time as time_cls
            exit_time = time_cls.fromisoformat(exit_time_str)  # HH:MM
        except ValueError:
            messages.error(request, "Invalid time format. Use HH:MM.")
            return render(request, 'employee_portal/missed_punchout_form.html', {'missed_date': missed_date})

        # Save the missed punch-out record
        MissedPunchOutRecord.objects.create(
            user=request.user,
            missed_date=missed_date,
            reported_exit_time=exit_time,
            reason=reason,
        )

        # Retroactively update yesterday's Attendance record
        from zoneinfo import ZoneInfo
        kolkata_tz = ZoneInfo('Asia/Kolkata')
        missed_attendance = Attendance.objects.filter(
            user=request.user, date=missed_date, punch_out__isnull=True
        ).first()
        if missed_attendance and missed_attendance.punch_in:
            from datetime import datetime as dt_cls
            exit_dt_naive = dt_cls.combine(missed_date, exit_time)
            exit_dt = exit_dt_naive.replace(tzinfo=kolkata_tz)
            missed_attendance.punch_out = exit_dt
            missed_attendance.is_punched_in = False
            work_duration = exit_dt - missed_attendance.punch_in
            total_break = timedelta()
            for b in missed_attendance.breaks.all():
                if b.duration:
                    total_break += b.duration
            missed_attendance.total_working_hours = work_duration - total_break
            missed_attendance.total_break_duration = total_break
            missed_attendance.save()

        # Notify admins
        admins = User.objects.filter(Q(role='admin') | Q(is_superuser=True))
        for admin in admins:
            Notification.objects.create(
                recipient=admin,
                message=(
                    f"ðŸ“‹ {request.user.get_display_name()} submitted a missed punch-out record for "
                    f"{missed_date.strftime('%d %b %Y')} â€” exit at {exit_time_str}."
                ),
            )

        # Clear session
        request.session.pop('missed_punchout_date', None)
        messages.success(
            request,
            f"âœ… Missed punch-out for {missed_date.strftime('%d %b %Y')} recorded. You can now punch in."
        )
        return redirect('employee_portal:punch_in')

    return render(request, 'employee_portal/missed_punchout_form.html', {'missed_date': missed_date})


@login_required
@employee_required
def punch_out(request):
    """Handles Punch Out.
    Rules:
    - If hours worked < 8 AND no approved leave/half-day â†’ require early punch-out approval from admin
    - If early_out_approval_status == 'pending' â†’ block, show awaiting message
    - If early_out_approval_status == 'approved' OR hours >= 8 OR approved leave â†’ allow punch-out
    """
    from zoneinfo import ZoneInfo
    kolkata_tz = ZoneInfo('Asia/Kolkata')
    today = timezone.now().astimezone(kolkata_tz).date()
    REQUIRED_HOURS = 8 * 3600  # 8 hours in seconds

    attendance = Attendance.objects.filter(user=request.user, date=today, is_punched_in=True).first()

    if not attendance:
        messages.error(request, "No active punch-in found for today.")
        return redirect(request.META.get('HTTP_REFERER', reverse('employee_portal:dashboard')))

    # Check for an approved leave/half-day for today
    approved_leave = LeaveRequest.objects.filter(
        employee=request.user,
        start_date__lte=today,
        end_date__gte=today,
        status='approved'
    ).first()
    required_seconds = REQUIRED_HOURS
    if approved_leave and approved_leave.is_half_day:
        required_seconds = 4 * 3600  # Half-day = 4h
    elif approved_leave:
        required_seconds = 0  # Full-day leave â€” no hour requirement

    worked_seconds = attendance.get_worked_seconds()
    hours_short = worked_seconds < required_seconds

    # Check early-out approval state
    if hours_short and required_seconds > 0:
        if attendance.early_out_approval_status == 'approved':
            # Admin has approved â€” allow punch-out
            pass
        elif attendance.early_out_approval_status == 'pending':
            messages.warning(
                request,
                "â³ Your early punch-out request is awaiting admin approval. Please wait."
            )
            return redirect(request.META.get('HTTP_REFERER', reverse('employee_portal:dashboard')))
        else:
            # No request yet â€” redirect employee to submit one
            messages.warning(
                request,
                "âš ï¸ You have worked less than 8 hours. Please submit an early punch-out request for admin approval."
            )
            return redirect(request.META.get('HTTP_REFERER', reverse('employee_portal:dashboard')))

    # --- Finalise Punch Out ---
    now_utc = timezone.now()
    attendance.punch_out = now_utc
    attendance.is_punched_in = False

    if attendance.punch_in:
        work_duration = now_utc - attendance.punch_in
        total_break = timedelta()
        for b in attendance.breaks.all():
            if b.duration:
                total_break += b.duration
        attendance.total_working_hours = work_duration - total_break
        attendance.total_break_duration = total_break

    # Determine final status
    if approved_leave and approved_leave.is_half_day:
        attendance.status = 'half_day'
    else:
        attendance.status = 'present'

    attendance.save()
    messages.success(request, "âœ… Punched-out successfully. Have a great evening!")
    return redirect(request.META.get('HTTP_REFERER', reverse('employee_portal:dashboard')))


@login_required
@employee_required
def request_early_punchout(request):
    """AJAX endpoint: employee submits reason for early punch-out.
    Admin is notified; punch-out is blocked until approval.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Method not allowed'}, status=405)

    from zoneinfo import ZoneInfo
    kolkata_tz = ZoneInfo('Asia/Kolkata')
    today = timezone.now().astimezone(kolkata_tz).date()

    attendance = Attendance.objects.filter(
        user=request.user, date=today, is_punched_in=True
    ).first()

    if not attendance:
        return JsonResponse({'status': 'error', 'message': 'No active punch-in found.'}, status=400)

    if attendance.early_out_approval_status in ('pending', 'approved'):
        return JsonResponse({
            'status': 'info',
            'message': f'Request already {attendance.early_out_approval_status}.'
        })

    reason = request.POST.get('reason', '').strip()
    if not reason:
        return JsonResponse({'status': 'error', 'message': 'Reason is required.'}, status=400)

    worked_hours = attendance.get_worked_seconds() / 3600
    attendance.early_out_reason = reason
    attendance.early_out_requested_at = timezone.now()
    attendance.early_out_approval_status = 'pending'
    attendance.save()

    # Notify all admins
    admins = User.objects.filter(Q(role='admin') | Q(is_superuser=True))
    for admin in admins:
        Notification.objects.create(
            recipient=admin,
            message=(
                f"ðŸšª Early Punch-Out Request: {request.user.get_display_name()} wants to leave after "
                f"{worked_hours:.1f}h. Reason: {reason[:80]}{'â€¦' if len(reason) > 80 else ''}"
            ),
            url=f'/admin-attendance/',
        )

    return JsonResponse({
        'status': 'success',
        'message': 'âœ… Early punch-out request submitted. Awaiting admin approval.'
    })


@login_required
@employee_required
def toggle_break(request):
    """Starts or ends an attendance break."""
    today = timezone.now().date()
    attendance = Attendance.objects.filter(user=request.user, date=today, is_punched_in=True).first()
    
    if not attendance:
        messages.error(request, "Must be punched-in to take a break.")
        return redirect('employee_portal:dashboard')
        
    if not attendance.on_break:
        b_type = request.POST.get('break_type', 'short_break')
        Break.objects.create(attendance=attendance, break_type=b_type)
        attendance.on_break = True
        attendance.save()
        messages.info(request, f"Break ({b_type}) started.")
    else:
        latest_break = attendance.breaks.filter(break_end__isnull=True).last()
        if latest_break:
            now = timezone.now()
            latest_break.break_end = now
            latest_break.duration = now - latest_break.break_start
            latest_break.save()
            
        attendance.on_break = False
        attendance.save()
        messages.success(request, "Break ended. Back to work.")
        
    return redirect(request.META.get('HTTP_REFERER', 'employee_portal:dashboard'))


@login_required
@employee_required
def update_location(request):
    """AJAX endpoint for Live Tracker to ping current location."""
    if request.method == 'POST':
        lat = request.POST.get('latitude')
        lng = request.POST.get('longitude')
        if lat and lng:
            today = timezone.now().date()
            attendance = Attendance.objects.filter(user=request.user, date=today, is_punched_in=True).first()
            if attendance:
                attendance.current_latitude = lat
                attendance.current_longitude = lng
                attendance.last_location_update = timezone.now()
                attendance.save()
                return JsonResponse({'status': 'success'})
        return JsonResponse({'status': 'error', 'message': 'Invalid data or not punched in'}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid method'}, status=405)


# ==========================================
#           CUSTOMER MANAGEMENT
# ==========================================

@login_required
@employee_required
@attendance_required
def add_customer(request):
    """
    Allows logged-in employees to create new Buyer or Seller leads directly.
    The lead is automatically attributed and assigned to the employee who added it
    with their login (created_by=request.user, assigned_to=request.user).
    """
    redirect_url = request.POST.get('next') or request.GET.get('next') or reverse('employee_portal:customer_list')

    if request.method == 'POST':
        form = EmployeeCustomerCreateForm(request.POST)
        if form.is_valid():
            customer = form.save(commit=False)
            customer.created_by = request.user
            customer.assigned_to = request.user
            customer.save()

            # Audit activity
            CustomerActivityLog.objects.create(
                customer=customer,
                employee=request.user,
                action='Lead Created',
                description=f"Created as {customer.get_customer_type_display()} by {request.user.username} via Employee Portal and assigned to their personal pipeline."
            )

            party_label = "Buyer / Contractor" if customer.customer_type == 'buyer' else "Customer / Seller / Vendor"
            display_name = customer.first_name or customer.company_name or customer.phone
            messages.success(
                request,
                f"ðŸŽ‰ Successfully added new {party_label} '{display_name}' ({customer.phone})! The lead has been automatically assigned to your pipeline."
            )
            return redirect(redirect_url)
        else:
            error_msgs = []
            for field, errors in form.errors.items():
                for err in errors:
                    error_msgs.append(f"{field.replace('_', ' ').title()}: {err}")

            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'status': 'error', 'errors': form.errors, 'message': "; ".join(error_msgs)}, status=400)

            for msg in error_msgs:
                messages.error(request, msg)

            if request.POST.get('from_modal') == '1':
                return redirect(redirect_url)

            existing_states = list(Customer.objects.exclude(state__isnull=True).exclude(state='').values_list('state', flat=True).distinct().order_by('state'))
            state_choices = [s for s in existing_states if s and s.strip()]
            return render(request, 'employee_portal/add_customer.html', {
                'form': form,
                'state_choices': state_choices,
                'next': redirect_url
            })

    # GET request - Full page add customer form
    initial_type = request.GET.get('type', 'seller')
    form = EmployeeCustomerCreateForm(initial={
        'customer_type': initial_type,
        'country': 'India',
        'status': 'lead',
        'lead_source': 'manual',
    })
    existing_states = list(Customer.objects.exclude(state__isnull=True).exclude(state='').values_list('state', flat=True).distinct().order_by('state'))
    state_choices = [s for s in existing_states if s and s.strip()]
    return render(request, 'employee_portal/add_customer.html', {
        'form': form,
        'state_choices': state_choices,
        'next': redirect_url,
        'initial_type': initial_type
    })


@login_required
@employee_required
def check_customer_duplicate(request):
    """
    Checks if a customer/lead with the given mobile number already exists in the CRM.
    Returns existing details + all employees' remarks for popup with direct profile redirect.
    """
    from core.services.phone_utils import (
        normalize_indian_phone_10,
        is_valid_10_digit_phone,
        find_customer_by_phone,
        build_duplicate_customer_payload,
    )
    phone_query = request.GET.get('phone', '').strip()
    phone10 = normalize_indian_phone_10(phone_query)
    if not is_valid_10_digit_phone(phone10):
        return JsonResponse({'exists': False})

    existing = find_customer_by_phone(phone10)
    if not existing:
        return JsonResponse({'exists': False})

    return JsonResponse({
        'exists': True,
        'customer': build_duplicate_customer_payload(existing, portal='employee'),
    })


@login_required
@employee_required
@attendance_required
def customer_list(request):
    """
    Lists customers for employee with full location filtering (state, city, pincode),
    dynamic page sizing, and easy assignment/claiming of unassigned leads.
    """
    # 1. Handle Claiming / Assignment actions
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'claim_single':
            customer_id = request.POST.get('customer_id')
            customer = Customer.objects.filter(id=customer_id, assigned_to__isnull=True).first()
            if customer:
                customer.assigned_to = request.user
                customer.save()
                messages.success(request, f"Lead #{customer.id} ({customer.first_name or customer.phone}) successfully claimed and assigned to you!")
            else:
                messages.error(request, "This lead is already assigned or could not be found.")
            referer = request.META.get('HTTP_REFERER')
            return redirect(referer or 'employee_portal:customer_list')

        elif action in ('bulk_claim', 'bulk_assign'):
            customer_ids = request.POST.getlist('selected_customers')
            if customer_ids:
                target_user = request.user
                assign_to_id = request.POST.get('assign_to_user')
                if assign_to_id and (request.user.role in ['manager', 'admin'] or request.user.is_superuser):
                    try:
                        target_user = User.objects.get(id=assign_to_id)
                    except User.DoesNotExist:
                        target_user = request.user

                updated_count = Customer.objects.filter(id__in=customer_ids).update(assigned_to=target_user)
                messages.success(request, f"Successfully assigned {updated_count} contact(s) to {target_user.username}!")
            else:
                messages.warning(request, "No contacts selected.")
            referer = request.META.get('HTTP_REFERER')
            return redirect(referer or 'employee_portal:customer_list')

    # 2. Assignment Scope Filter
    from django.db.models import OuterRef, Subquery, Count
    from django.db.models.functions import Coalesce, Greatest
    from datetime import datetime, timedelta
    last_call_sub = CallLog.objects.filter(customer=OuterRef('pk')).order_by('-created_at')

    assigned_filter = request.GET.get('assigned_to', 'my').strip()
    if assigned_filter == 'unassigned':
        qs = Customer.objects.filter(assigned_to__isnull=True)
    elif assigned_filter == 'all' and (request.user.role in ['manager', 'admin'] or request.user.is_superuser):
        qs = Customer.objects.all()
    else:
        assigned_filter = 'my'
        qs = Customer.objects.filter(Q(assigned_to=request.user) | Q(created_by=request.user))

    # Order recently updated, created, or contacted on top
    qs = qs.select_related('assigned_to', 'created_by').annotate(
        last_call_status=Subquery(last_call_sub.values('call_status')[:1]),
        last_call_remark=Subquery(last_call_sub.values('remark')[:1]),
        last_call_time=Subquery(last_call_sub.values('created_at')[:1]),
        last_call_emp_first_name=Subquery(last_call_sub.values('employee__first_name')[:1]),
        last_call_emp_last_name=Subquery(last_call_sub.values('employee__last_name')[:1]),
        last_call_emp_username=Subquery(last_call_sub.values('employee__username')[:1]),
        latest_activity=Greatest(Coalesce('last_call_time', 'updated_at'), 'updated_at', 'created_at')
    ).order_by('-latest_activity', '-updated_at', '-created_at')

    # 3. Filters
    customer_type_filter = request.GET.get('customer_type', '').strip()
    creator_filter = request.GET.get('created_by', '').strip()
    connection_status_filter = request.GET.get('connection_status', '').strip()
    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    source_filter = request.GET.get('lead_source', '').strip()
    state_filter = request.GET.get('state', '').strip()
    city_filter = request.GET.get('city', '').strip()
    pincode_filter = request.GET.get('pincode', '').strip()

    # Date Range Filter (Today, This Week, Month, Year, Custom)
    date_preset = request.GET.get('date_preset', '').strip().lower()
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    today_date = timezone.localdate()
    filter_start = None
    filter_end = None

    if date_preset == 'today':
        filter_start = today_date
        filter_end = today_date
    elif date_preset == 'yesterday':
        yesterday_date = today_date - timedelta(days=1)
        filter_start = yesterday_date
        filter_end = yesterday_date
    elif date_preset == 'week':
        filter_start = today_date - timedelta(days=today_date.weekday())
        filter_end = today_date
    elif date_preset == 'month':
        filter_start = today_date.replace(day=1)
        filter_end = today_date
    elif date_preset == 'year':
        filter_start = today_date.replace(month=1, day=1)
        filter_end = today_date
    elif date_preset == 'custom' or (start_date_str or end_date_str):
        date_preset = 'custom'
        if start_date_str:
            try:
                filter_start = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            except ValueError:
                pass
        if end_date_str:
            try:
                filter_end = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            except ValueError:
                pass

    if filter_start and filter_end:
        qs = qs.filter(latest_activity__date__gte=filter_start, latest_activity__date__lte=filter_end)
    elif filter_start:
        qs = qs.filter(latest_activity__date__gte=filter_start)
    elif filter_end:
        qs = qs.filter(latest_activity__date__lte=filter_end)

    # Multi-Remark Filter (Using Checkmarks)
    selected_remarks = [r.strip() for r in request.GET.getlist('remarks') if r.strip()]
    if not selected_remarks and request.GET.get('remark'):
        selected_remarks = [r.strip() for r in request.GET.get('remark').split(',') if r.strip()]

    if selected_remarks:
        rem_q = Q()
        for rem in selected_remarks:
            if rem == '__none__' or rem.lower() == 'no remarks logged':
                rem_q |= (
                    (Q(last_call_remark__isnull=True) | Q(last_call_remark='')) &
                    (Q(notes__isnull=True) | Q(notes=''))
                )
            elif rem:
                rem_q |= Q(last_call_remark__icontains=rem) | Q(notes__icontains=rem)
        qs = qs.filter(rem_q)

    if customer_type_filter in ('buyer', 'seller'):
        qs = qs.filter(customer_type=customer_type_filter)

    if connection_status_filter == 'never_called':
        qs = qs.filter(last_call_status__isnull=True)
    elif connection_status_filter in ('connected', 'not_connected', 'busy', 'no_answer', 'follow_up'):
        qs = qs.filter(last_call_status=connection_status_filter)

    if query:
        from core.services.phone_utils import normalize_indian_phone_10
        norm_q = normalize_indian_phone_10(query)
        q_filter = (
            Q(first_name__icontains=query) |
            Q(last_name__icontains=query) |
            Q(email__icontains=query) |
            Q(phone__icontains=query) |
            Q(whatsapp_number__icontains=query) |
            Q(company_name__icontains=query)
        )
        if norm_q and norm_q != query and len(norm_q) >= 7:
            q_filter |= Q(phone__icontains=norm_q) | Q(whatsapp_number__icontains=norm_q)
        qs = qs.filter(q_filter)

    if status_filter:
        qs = qs.filter(status=status_filter)
    if source_filter:
        qs = qs.filter(lead_source=source_filter)
    if state_filter:
        qs = qs.filter(state__icontains=state_filter)
    if city_filter:
        qs = qs.filter(city__icontains=city_filter)
    if pincode_filter:
        qs = qs.filter(pincode__icontains=pincode_filter)

    # 4. Filtered Count
    total_filtered_count = qs.count()

    # Cross-employee duplicate / remark visibility when searching a 10-digit phone number
    cross_employee_match = None
    if query and total_filtered_count == 0 and assigned_filter != 'all':
        from core.services.phone_utils import (
            normalize_indian_phone_10,
            is_valid_10_digit_phone,
            find_customer_by_phone,
            build_duplicate_customer_payload,
        )
        q10 = normalize_indian_phone_10(query)
        if is_valid_10_digit_phone(q10):
            matched_cust = find_customer_by_phone(q10)
            if matched_cust:
                cross_employee_match = build_duplicate_customer_payload(matched_cust, portal='employee')

    # Quick Summary Counts
    my_total_count = Customer.objects.filter(Q(assigned_to=request.user) | Q(created_by=request.user)).count()
    unassigned_total_count = Customer.objects.filter(assigned_to__isnull=True).count()
    my_buyers_count = Customer.objects.filter(Q(assigned_to=request.user) | Q(created_by=request.user), customer_type='buyer').count()
    my_sellers_count = Customer.objects.filter(Q(assigned_to=request.user) | Q(created_by=request.user), customer_type='seller').count()
    unassigned_buyers_count = Customer.objects.filter(assigned_to__isnull=True, customer_type='buyer').count()
    unassigned_sellers_count = Customer.objects.filter(assigned_to__isnull=True, customer_type='seller').count()

    # 5. Dynamic Page Size
    per_page_str = request.GET.get('per_page', '25')
    try:
        per_page = int(per_page_str)
        if per_page not in [10, 15, 25, 50, 100, 250]:
            per_page = 25
    except (ValueError, TypeError):
        per_page = 25

    paginator = Paginator(qs, per_page)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    existing_sources = list(Customer.objects.exclude(lead_source__isnull=True).exclude(lead_source='').values_list('lead_source', flat=True).distinct().order_by('lead_source'))
    source_choices = [(src, src.replace('_', ' ').title()) for src in existing_sources if src]

    existing_states = list(Customer.objects.exclude(state__isnull=True).exclude(state='').values_list('state', flat=True).distinct().order_by('state'))
    state_choices = [s for s in existing_states if s and s.strip()]

    # Collect available remarks for checkbox multi-select dropdown
    raw_remarks = list(
        CallLog.objects.exclude(remark__isnull=True).exclude(remark='')
        .values_list('remark', flat=True).distinct()[:80]
    )
    available_remarks = []
    seen_remarks = set()
    for r in raw_remarks:
        r_clean = r.strip()
        if r_clean and r_clean.lower() not in seen_remarks:
            seen_remarks.add(r_clean.lower())
            available_remarks.append(r_clean)
    available_remarks.sort()

    employees = None
    if request.user.role in ['manager', 'admin'] or request.user.is_superuser:
        employees = User.objects.filter(is_active=True).exclude(is_superuser=True)

    context = {
        'page_obj': page_obj,
        'query': query,
        'status_filter': status_filter,
        'source_filter': source_filter,
        'state_filter': state_filter,
        'city_filter': city_filter,
        'pincode_filter': pincode_filter,
        'current_customer_type': customer_type_filter,
        'selected_creator': creator_filter,
        'connection_status_filter': connection_status_filter,
        'call_status_choices': CallLog.CALL_STATUS_CHOICES,
        'assigned_filter': assigned_filter,
        'per_page': per_page,
        'total_filtered_count': total_filtered_count,
        'my_total_count': my_total_count,
        'unassigned_total_count': unassigned_total_count,
        'my_buyers_count': my_buyers_count,
        'my_sellers_count': my_sellers_count,
        'unassigned_buyers_count': unassigned_buyers_count,
        'unassigned_sellers_count': unassigned_sellers_count,
        'status_choices': Customer.STATUS_CHOICES,
        'source_choices': source_choices,
        'state_choices': state_choices,
        'employees': employees,
        'available_remarks': available_remarks,
        'selected_remarks': selected_remarks,
        'selected_date_preset': date_preset,
        'selected_start_date': start_date_str,
        'selected_end_date': end_date_str,
        'cross_employee_match': cross_employee_match,
        'create_customer_form': EmployeeCustomerCreateForm(initial={'country': 'India', 'lead_source': 'manual', 'status': 'lead', 'customer_type': 'seller'}),
    }
    return render(request, 'employee_portal/customer_list.html', context)


@login_required
@employee_required
@attendance_required
def territory_directory(request):
    """
    Regional Market Directory for Employees:
    Displays combined Buyer and Seller figures by State, City, and Pin Code across the market.
    Enables employees to check market figures for any territory they are contacting,
    view registered contacts, and claim unassigned buyer/seller leads to their pipeline.
    """
    # 1. Handle Claiming / Assignment actions
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'claim_single':
            customer_id = request.POST.get('customer_id')
            customer = Customer.objects.filter(id=customer_id, assigned_to__isnull=True).first()
            if customer:
                customer.assigned_to = request.user
                customer.save()
                messages.success(request, f"Lead #{customer.id} ({customer.first_name or customer.phone}) successfully claimed and assigned to your pipeline!")
            else:
                messages.error(request, "This lead is already assigned or not found.")
            return redirect(request.META.get('HTTP_REFERER') or 'employee_portal:territory_directory')

        elif action in ('bulk_claim', 'bulk_assign'):
            customer_ids = request.POST.getlist('selected_customers')
            if customer_ids:
                target_user = request.user
                assign_to_id = request.POST.get('assign_to_user')
                if assign_to_id and (request.user.role in ['manager', 'admin'] or request.user.is_superuser):
                    try:
                        target_user = User.objects.get(id=assign_to_id)
                    except User.DoesNotExist:
                        target_user = request.user

                updated_count = Customer.objects.filter(id__in=customer_ids).update(assigned_to=target_user)
                messages.success(request, f"Successfully assigned {updated_count} contact(s) to {target_user.username}!")
            else:
                messages.warning(request, "No contacts selected.")
            return redirect(request.META.get('HTTP_REFERER') or 'employee_portal:territory_directory')

    # Query Params
    search_query = request.GET.get('q', '').strip()
    selected_state = request.GET.get('state', '').strip()
    selected_city = request.GET.get('city', '').strip()
    selected_pincode = request.GET.get('pincode', '').strip()
    active_tab = request.GET.get('tab', 'states').strip()
    selected_type = request.GET.get('customer_type', '').strip()

    # Base contacts queryset
    contacts_qs = Customer.objects.select_related('assigned_to').all().order_by('-created_at')

    if search_query:
        contacts_qs = contacts_qs.filter(
            Q(state__icontains=search_query) |
            Q(city__icontains=search_query) |
            Q(pincode__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(company_name__icontains=search_query) |
            Q(phone__icontains=search_query)
        )
    if selected_state:
        contacts_qs = contacts_qs.filter(state__icontains=selected_state)
    if selected_city:
        contacts_qs = contacts_qs.filter(city__icontains=selected_city)
    if selected_pincode:
        contacts_qs = contacts_qs.filter(pincode__icontains=selected_pincode)
    if selected_type in ('buyer', 'seller'):
        contacts_qs = contacts_qs.filter(customer_type=selected_type)

    # 1. State-level Figures
    state_qs = Customer.objects.exclude(state__isnull=True).exclude(state='')
    if search_query:
        state_qs = state_qs.filter(Q(state__icontains=search_query) | Q(city__icontains=search_query) | Q(pincode__icontains=search_query))

    state_figures = list(state_qs.values('state').annotate(
        total=Count('id'),
        buyers=Count('id', filter=Q(customer_type='buyer')),
        sellers=Count('id', filter=Q(customer_type='seller')),
        my_assigned=Count('id', filter=Q(assigned_to=request.user)),
        unassigned=Count('id', filter=Q(assigned_to__isnull=True))
    ).order_by('-total')[:100])

    for item in state_figures:
        tot = item['total'] or 1
        item['buyer_pct'] = round((item['buyers'] / tot) * 100, 1)
        item['seller_pct'] = round((item['sellers'] / tot) * 100, 1)

    # 2. City-level Figures
    city_qs = Customer.objects.exclude(city__isnull=True).exclude(city='')
    if search_query:
        city_qs = city_qs.filter(Q(city__icontains=search_query) | Q(state__icontains=search_query) | Q(pincode__icontains=search_query))
    if selected_state:
        city_qs = city_qs.filter(state__icontains=selected_state)

    city_figures = list(city_qs.values('city', 'state').annotate(
        total=Count('id'),
        buyers=Count('id', filter=Q(customer_type='buyer')),
        sellers=Count('id', filter=Q(customer_type='seller')),
        my_assigned=Count('id', filter=Q(assigned_to=request.user)),
        unassigned=Count('id', filter=Q(assigned_to__isnull=True))
    ).order_by('-total')[:150])

    for item in city_figures:
        tot = item['total'] or 1
        item['buyer_pct'] = round((item['buyers'] / tot) * 100, 1)
        item['seller_pct'] = round((item['sellers'] / tot) * 100, 1)

    # 3. Pincode-level Figures
    pin_qs = Customer.objects.exclude(pincode__isnull=True).exclude(pincode='')
    if search_query:
        pin_qs = pin_qs.filter(Q(pincode__icontains=search_query) | Q(city__icontains=search_query) | Q(state__icontains=search_query))
    if selected_state:
        pin_qs = pin_qs.filter(state__icontains=selected_state)
    if selected_city:
        pin_qs = pin_qs.filter(city__icontains=selected_city)

    pincode_figures = list(pin_qs.values('pincode', 'city', 'state').annotate(
        total=Count('id'),
        buyers=Count('id', filter=Q(customer_type='buyer')),
        sellers=Count('id', filter=Q(customer_type='seller')),
        my_assigned=Count('id', filter=Q(assigned_to=request.user)),
        unassigned=Count('id', filter=Q(assigned_to__isnull=True))
    ).order_by('-total')[:150])

    for item in pincode_figures:
        tot = item['total'] or 1
        item['buyer_pct'] = round((item['buyers'] / tot) * 100, 1)
        item['seller_pct'] = round((item['sellers'] / tot) * 100, 1)

    # 4. Overall KPIs
    total_states_count = Customer.objects.exclude(state__isnull=True).exclude(state='').values('state').distinct().count()
    total_cities_count = Customer.objects.exclude(city__isnull=True).exclude(city='').values('city').distinct().count()
    total_pincodes_count = Customer.objects.exclude(pincode__isnull=True).exclude(pincode='').values('pincode').distinct().count()
    total_buyers_count = Customer.objects.filter(customer_type='buyer').count()
    total_sellers_count = Customer.objects.filter(customer_type='seller').count()
    total_unassigned_count = Customer.objects.filter(assigned_to__isnull=True).count()
    my_assigned_total = Customer.objects.filter(assigned_to=request.user).count()

    # Pagination for contacts table
    paginator = Paginator(contacts_qs, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    employees = None
    if request.user.role in ['manager', 'admin'] or request.user.is_superuser:
        employees = User.objects.filter(is_active=True).exclude(is_superuser=True)

    existing_states = list(Customer.objects.exclude(state__isnull=True).exclude(state='').values_list('state', flat=True).distinct().order_by('state'))

    context = {
        'state_figures': state_figures,
        'city_figures': city_figures,
        'pincode_figures': pincode_figures,
        'contacts': page_obj,
        'total_filtered_contacts': contacts_qs.count(),
        'total_states_count': total_states_count,
        'total_cities_count': total_cities_count,
        'total_pincodes_count': total_pincodes_count,
        'total_buyers_count': total_buyers_count,
        'total_sellers_count': total_sellers_count,
        'total_unassigned_count': total_unassigned_count,
        'my_assigned_total': my_assigned_total,
        'search_query': search_query,
        'selected_state': selected_state,
        'selected_city': selected_city,
        'selected_pincode': selected_pincode,
        'selected_type': selected_type,
        'active_tab': active_tab,
        'employees': employees,
        'existing_states': existing_states,
    }
    return render(request, 'employee_portal/territory_directory.html', context)


@login_required
@employee_required
@attendance_required
def customer_detail(request, customer_id):
    """Comprehensive 360 view of a customer with reassignment request capability."""
    from core.models import LeadReassignmentRequest
    from authentication.models import Notification
    from core.forms import CustomerEditForm

    customer = get_object_or_404(Customer, id=customer_id)
    is_assigned_to_me = (customer.assigned_to_id == request.user.id)
    is_admin_user = (request.user.is_superuser or request.user.role == 'admin')

    # Check for pending reassignment request by this user
    pending_reassignment = LeadReassignmentRequest.objects.filter(
        customer=customer, requested_by=request.user, status='pending'
    ).first()
    
    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'request_reassignment':
            reason = request.POST.get('reason', '').strip()
            if pending_reassignment:
                messages.warning(request, "You already have a pending reassignment request for this customer.")
            else:
                req_obj = LeadReassignmentRequest.objects.create(
                    customer=customer,
                    requested_by=request.user,
                    current_assignee=customer.assigned_to,
                    reason=reason,
                    status='pending',
                )
                party_name = customer.company_name or f"{customer.first_name} {customer.last_name}".strip() or customer.phone
                
                # Notify Admins
                admin_users = User.objects.filter(Q(role='admin') | Q(is_superuser=True), is_active=True)
                for admin_u in admin_users:
                    Notification.objects.create(
                        recipient=admin_u,
                        message=f"Lead Reassignment Request: {request.user.get_display_name()} requested '{party_name}'",
                        url=reverse('dashboard_admin')
                    )
                CustomerActivityLog.objects.create(
                    customer=customer,
                    employee=request.user,
                    action="Reassignment Requested",
                    description=f"{request.user.get_display_name()} requested lead reassignment. Reason: {reason or 'Not specified'}"
                )
                messages.success(request, "Reassignment request submitted successfully! It has been sent to the Admin Dashboard for approval.")
            return redirect('employee_portal:customer_detail', customer_id=customer.id)

        elif action == 'edit_customer':
            if not is_assigned_to_me and not is_admin_user:
                messages.error(request, "You cannot edit this profile because it is not assigned to you. Please request reassignment first.")
                return redirect('employee_portal:customer_detail', customer_id=customer.id)

            edit_form = CustomerEditForm(request.POST, instance=customer, user=request.user)
            if edit_form.is_valid():
                updated_cust = edit_form.save()
                party_lbl = updated_cust.get_customer_type_display()
                CustomerActivityLog.objects.create(
                    customer=updated_cust,
                    employee=request.user,
                    action="Profile Updated",
                    description=f"{party_lbl} profile details updated by {request.user.username}."
                )
                messages.success(request, f"{party_lbl} profile updated successfully.")
                return redirect('employee_portal:customer_detail', customer_id=customer.id)
            else:
                messages.error(request, "Failed to update profile. Please check the errors.")
        
    edit_form = CustomerEditForm(instance=customer, user=request.user)
        
    # Fetch local records
    invoices = customer.invoices.all().order_by('-created_at')
    transactions = customer.transactions.all().order_by('-transaction_date')
    call_logs = customer.call_logs.select_related('employee').all().order_by('-created_at')
    activities = customer.activities.select_related('employee').all().order_by('-created_at')
    
    # Match remote Hostinger orders
    remote_orders = get_single_customer_remote_orders(customer)
    total_spent = sum(o.grandtotal for o in remote_orders) if remote_orders.exists() else 0
    
    context = {
        'customer': customer,
        'invoices': invoices,
        'transactions': transactions,
        'call_logs': call_logs,
        'activities': activities,
        'orders': remote_orders,
        'total_spent': total_spent,
        'edit_form': edit_form,
        'is_assigned_to_me': is_assigned_to_me,
        'is_admin_user': is_admin_user,
        'pending_reassignment': pending_reassignment,
    }
    return render(request, 'employee_portal/customer_detail.html', context)


@login_required
@employee_required
@attendance_required
def log_call(request, customer_id):
    """Enables employees to log calls for customers."""
    customer = get_object_or_404(Customer, id=customer_id)
    
    if request.method == 'POST':
        call_status = request.POST.get('call_status')
        remark = request.POST.get('remark')
        follow_up = request.POST.get('follow_up_date')
        
        log = CallLog.objects.create(
            customer=customer,
            employee=request.user,
            call_status=call_status,
            remark=remark,
            follow_up_date=follow_up if follow_up else None
        )
        
        # Log activity
        CustomerActivityLog.objects.create(
            customer=customer,
            employee=request.user,
            action="Call Logged",
            description=f"Status: {log.get_call_status_display()}. Remark: {remark}"
        )
        
        messages.success(request, "Call logged successfully.")
        
    return redirect('employee_portal:customer_detail', customer_id=customer_id)


@login_required
@employee_required
@attendance_required
def convert_lead(request, customer_id):
    """Converts a Lead status to Customer status or switches party type between Buyer and Seller."""
    if request.user.is_superuser or request.user.role == 'admin':
        customer = get_object_or_404(Customer, id=customer_id)
    else:
        customer = get_object_or_404(
            Customer,
            Q(id=customer_id) & (Q(assigned_to=request.user) | Q(created_by=request.user))
        )
    
    target_type = request.POST.get('target_type') or request.GET.get('target_type')
    target_status = request.POST.get('target_status') or request.GET.get('target_status')
    
    if target_type in ('buyer', 'seller'):
        customer.customer_type = target_type
        customer.save()
        type_label = "Buyer / Contractor" if target_type == 'buyer' else "Customer / Seller / Vendor"
        CustomerActivityLog.objects.create(
            customer=customer,
            employee=request.user,
            action="Classification Changed",
            description=f"Account classified as {type_label}."
        )
        messages.success(request, f"{customer.first_name} classification updated to {type_label}.")
        return redirect('employee_portal:customer_detail', customer_id=customer_id)
        
    if target_status == 'customer' or customer.status == 'lead' or customer.status == 'prospect':
        customer.status = 'customer'
        customer.save()
        type_label = customer.get_customer_type_display()
        CustomerActivityLog.objects.create(
            customer=customer,
            employee=request.user,
            action="Lead Converted",
            description=f"Status changed to Active {type_label}."
        )
        messages.success(request, f"{customer.first_name} converted to Active {type_label} successfully!")
    else:
        messages.info(request, "Account is already active.")
        
    return redirect('employee_portal:customer_detail', customer_id=customer_id)

# ==========================================
#             ORDERS MANAGEMENT
# ==========================================

@login_required
@employee_required
@attendance_required
def order_list(request):
    """Lists remote orders from hostinger_db placed by assigned customers."""
    query = request.GET.get('q', '')
    
    remote_orders_qs = get_employee_remote_orders(request.user)
    
    if query and remote_orders_qs.exists():
        remote_orders_qs = remote_orders_qs.filter(
            Q(orderno__icontains=query) | Q(address__icontains=query)
        )
        
    paginator = Paginator(remote_orders_qs, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Inject latest status dynamically
    for order in page_obj:
        latest_status = HostingerOrderStatus.objects.using('hostinger_db').filter(order_id=order.id).order_by('-created_at').first()
        order.current_status = latest_status.status if latest_status else "Pending"
        
        # Link back to local customer for templates
        # Match remote customer address or details to find local CRM customer
        order.crm_customer = None
        remote_cust = HostingerCustomer.objects.using('hostinger_db').filter(id=order.customer_id).first()
        if remote_cust:
            crm_cust = Customer.objects.filter(
                Q(phone=remote_cust.mobile) | Q(whatsapp_number=remote_cust.whatsappno)
            ).first()
            if crm_cust:
                order.crm_customer = crm_cust
                
    context = {
        'page_obj': page_obj,
        'query': query,
    }
    return render(request, 'employee_portal/order_list.html', context)


@login_required
@employee_required
@attendance_required
def order_detail(request, order_id):
    """Displays detailed order information and item specs."""
    # Read-only order query
    order = get_object_or_404(HostingerOrders.objects.using('hostinger_db'), pk=order_id)
    
    # Safety Check: Verify order belongs to an assigned customer
    remote_cust = get_object_or_404(HostingerCustomer.objects.using('hostinger_db'), pk=order.customer_id)
    crm_cust = Customer.objects.filter(
        Q(phone=remote_cust.mobile) | Q(whatsapp_number=remote_cust.whatsappno)
    ).first()
    
    if not crm_cust or crm_cust.assigned_to != request.user:
        if not request.user.is_superuser and request.user.role != 'admin':
            messages.error(request, "Permission Denied: Order belongs to unassigned customer.")
            return redirect('employee_portal:order_list')
            
    # Gather remote details
    order_details = HostingerOrderDetail.objects.using('hostinger_db').filter(order_id=order_id)
    IMAGE_PREFIX = "https://portal.apnifactory.co.in/storage/app/public/"
    
    for item in order_details:
        if item.attribute:
            try:
                item.parsed_attributes = json.loads(item.attribute)
            except Exception:
                item.parsed_attributes = None
        else:
            item.parsed_attributes = None
            
        # Enhance details with products
        product = HostingerProduct.objects.using('hostinger_db').filter(id=item.product_id).first()
        if product:
            item.product_obj = product
            item.product_image = f"{IMAGE_PREFIX}{product.image}" if product.image else None
            
    from core.services.hostinger_utils import fetch_order_tracks_safe
    order_tracks = fetch_order_tracks_safe(order_id)
    try:
        order_statuses = list(HostingerOrderStatus.objects.using('hostinger_db').filter(order_id=order_id).order_by('-created_at'))
    except Exception:
        order_statuses = []
    
    # Dynamic logistics timeline
    latest_status = order_statuses[0] if order_statuses else None
    latest_track = order_tracks[0] if order_tracks else None
    
    # Parse addresses & taxes
    address_data = None
    if order.address:
        try:
            address_data = json.loads(order.address)
        except Exception:
            address_data = None
            
    tax_details = None
    if order.taxdetail:
        try:
            tax_details = json.loads(order.taxdetail)
        except Exception:
            tax_details = None
            
    context = {
        'order': order,
        'order_details': order_details,
        'order_tracks': order_tracks,
        'order_statuses': order_statuses,
        'latest_status': latest_status,
        'latest_track': latest_track,
        'crm_customer': crm_cust,
        'address_data': address_data,
        'tax_details': tax_details,
    }
    return render(request, 'employee_portal/order_detail.html', context)

# ==========================================
#            INVOICES MANAGEMENT
# ==========================================

@login_required
@employee_required
@attendance_required
def invoice_list(request):
    """Lists local invoices generated by this employee."""
    # Fetch invoices belonging to assigned customers
    assigned_customers = Customer.objects.filter(assigned_to=request.user)
    invoices_qs = Invoice.objects.filter(
        Q(created_by=request.user) | Q(customer__in=assigned_customers)
    ).distinct().order_by('-created_at')
    
    paginator = Paginator(invoices_qs, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'employee_portal/invoice_list.html', {'page_obj': page_obj})


@login_required
@employee_required
@attendance_required
def create_invoice(request):
    """Enables employees to generate invoices for their assigned customers."""
    assigned_customers = Customer.objects.filter(assigned_to=request.user)
    
    if request.method == 'POST':
        customer_id = request.POST.get('customer')
        supply_type = request.POST.get('supply_type', 'B2B')
        place_of_supply = request.POST.get('place_of_supply')
        reverse_charge = request.POST.get('reverse_charge') == 'on'
        payment_mode = request.POST.get('payment_mode')
        
        # Descriptions and Values
        descriptions = request.POST.getlist('description[]')
        sac_codes = request.POST.getlist('sac_code[]')
        taxable_values = request.POST.getlist('taxable_value[]')
        gst_rates = request.POST.getlist('gst_rate[]')
        
        customer = get_object_or_404(Customer, id=customer_id, assigned_to=request.user)
        
        # Financial Totals Accumulator
        total_taxable_value = 0
        total_gst = 0
        total_cgst = 0
        total_sgst = 0
        total_igst = 0
        total_amount = 0
        
        items_to_save = []
        
        for i in range(len(descriptions)):
            desc = descriptions[i]
            sac = sac_codes[i]
            val = float(taxable_values[i] or 0)
            rate = float(gst_rates[i] or 18.0)
            
            if not desc or val <= 0:
                continue
                
            # GST Computation (Intra-state state code = Delhi/etc vs Inter-state)
            cgst, sgst, igst, total_item_amount = calculate_gst_values(
                val, rate, place_of_supply, customer.state
            )
            
            total_taxable_value += val
            total_gst += (cgst + sgst + igst)
            total_cgst += cgst
            total_sgst += sgst
            total_igst += igst
            total_amount += total_item_amount
            
            items_to_save.append({
                'description': desc,
                'sac_code': sac,
                'taxable_value': val,
                'gst_rate': rate,
                'cgst': cgst,
                'sgst': sgst,
                'igst': igst,
                'total_amount': total_item_amount
            })
            
        if not items_to_save:
            messages.error(request, "Invoices must contain at least one item.")
            return redirect('employee_portal:create_invoice')
            
        invoice = Invoice.objects.create(
            invoice_no=get_next_invoice_number(),
            customer=customer,
            created_by=request.user,
            client_name=customer.company_name or f"{customer.first_name} {customer.last_name}",
            client_gstin=customer.gst_number,
            client_state_code=place_of_supply[:2] if place_of_supply else '07', # Delhi fallback
            place_of_supply=place_of_supply or 'Delhi',
            supply_type=supply_type,
            reverse_charge=reverse_charge,
            taxable_value=total_taxable_value,
            gst_total=total_gst,
            cgst=total_cgst,
            sgst=total_sgst,
            igst=total_igst,
            total_amount=total_amount,
            payment_mode=payment_mode,
            payment_status='pending',
            is_finalized=False
        )
        
        # Save invoice items
        for item in items_to_save:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=item['description'],
                sac_code=item['sac_code'],
                taxable_value=item['taxable_value'],
                gst_rate=item['gst_rate'],
                cgst=item['cgst'],
                sgst=item['sgst'],
                igst=item['igst'],
                total_amount=item['total_amount']
            )
            
        messages.success(request, f"Invoice {invoice.invoice_no} drafted successfully.")
        return redirect('employee_portal:invoice_detail', invoice_id=invoice.id)
        
    context = {
        'customers': assigned_customers,
        'states': [
            'Andhra Pradesh', 'Arunachal Pradesh', 'Assam', 'Bihar', 'Chhattisgarh',
            'Goa', 'Gujarat', 'Haryana', 'Himachal Pradesh', 'Jharkhand', 'Karnataka',
            'Kerala', 'Madhya Pradesh', 'Maharashtra', 'Manipur', 'Meghalaya', 'Mizoram',
            'Nagaland', 'Odisha', 'Punjab', 'Rajasthan', 'Sikkim', 'Tamil Nadu',
            'Telangana', 'Tripura', 'Uttar Pradesh', 'Uttarakhand', 'West Bengal',
            'Delhi', 'Jammu and Kashmir', 'Ladakh', 'Puducherry'
        ]
    }
    return render(request, 'employee_portal/invoice_form.html', context)


@login_required
@employee_required
@attendance_required
def invoice_detail(request, invoice_id):
    """Detailed view of an invoice."""
    assigned_customers = Customer.objects.filter(assigned_to=request.user)
    invoice = get_object_or_404(Invoice, id=invoice_id)
    
    # Safety Check: Verify invoice belongs to employee
    if invoice.created_by != request.user and invoice.customer not in assigned_customers:
        if not request.user.is_superuser and request.user.role != 'admin':
            messages.error(request, "Permission Denied: Invoice details restricted.")
            return redirect('employee_portal:invoice_list')
            
    return render(request, 'employee_portal/invoice_detail.html', {'invoice': invoice})

# ==========================================
#           INVOICE CORE REDIRECTS
# ==========================================

@login_required
@employee_required
def finalize_invoice(request, invoice_id):
    """Drafts invoice ledger credit/debit records via core view helper."""
    response = core_finalize_invoice(request, invoice_id)
    return redirect('employee_portal:invoice_detail', invoice_id=invoice_id)


@login_required
@employee_required
def download_invoice_pdf(request, invoice_id):
    """Downloads invoice PDF card."""
    return core_download_invoice_pdf(request, invoice_id)


@login_required
@employee_required
def send_invoice_email(request, invoice_id):
    """Sends invoices to the client's email."""
    core_send_invoice_email(request, invoice_id)
    return redirect('employee_portal:invoice_detail', invoice_id=invoice_id)


@login_required
@employee_required
def send_invoice_whatsapp(request, invoice_id):
    """Sends invoices to the client's whatsapp."""
    core_send_invoice_whatsapp(request, invoice_id)
    return redirect('employee_portal:invoice_detail', invoice_id=invoice_id)


@login_required
@employee_required
def apply_leave(request):
    """Enables employees to apply for sick, casual, or earned leave requests."""
    if request.method == 'POST':
        leave_type = request.POST.get('leave_type')
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date')
        reason = request.POST.get('reason')
        
        try:
            leave = LeaveRequest.objects.create(
                employee=request.user,
                leave_type=leave_type,
                start_date=start_date,
                end_date=end_date,
                reason=reason,
                status='pending'
            )
            
            # Notify admins of a new leave request
            admins = User.objects.filter(Q(role='admin') | Q(is_superuser=True))
            for admin in admins:
                Notification.objects.create(
                    recipient=admin,
                    message=f"New Leave Request: {request.user.username} applied for {leave.get_leave_type_display()} from {start_date} to {end_date}.",
                    is_read=False
                )
                
            messages.success(request, "Leave request submitted successfully.")
        except Exception as e:
            messages.error(request, f"Failed to submit leave request: {e}")
            
        return redirect('employee_portal:apply_leave')
        
    leaves = LeaveRequest.objects.filter(employee=request.user).order_by('-created_at')
    return render(request, 'employee_portal/apply_leave.html', {'leaves': leaves})


@login_required
@employee_required
def lead_kanban(request):
    """Enables employees to view and manage their assigned leads in an optimized, paginated Kanban layout."""
    from core.forms import CustomerModalForm
    from core.services.kanban_service import get_kanban_board_data

    if request.method == 'POST':
        form = CustomerModalForm(request.POST)
        if form.is_valid():
            customer = form.save(commit=False)
            customer.created_by = request.user
            customer.assigned_to = request.user  # Auto-assign to self
            customer.save()
            messages.success(request, f"Lead {customer.first_name} manually added to your pipeline successfully.")
            return redirect('employee_portal:lead_kanban')
        else:
            messages.error(request, "Failed to create lead. Please check the form errors.")
    else:
        form = CustomerModalForm()

    board_data = get_kanban_board_data(request.user, is_admin=False, request_get=request.GET)
    board_data['form'] = form

    return render(request, 'employee_portal/lead_kanban.html', board_data)


@login_required
@employee_required
def kanban_column_content(request, status):
    """AJAX endpoint: Returns paginated cards for a single employee Kanban column."""
    from core.services.kanban_service import (
        get_kanban_base_queryset, get_kanban_column_page,
        KANBAN_COLUMNS_CONFIG, STATUS_COLOR_MAP
    )

    col_config = next((c for c in KANBAN_COLUMNS_CONFIG if c['status'] == status), None)
    if not col_config:
        return HttpResponse("Column not found", status=404)

    filters = {
        'q': request.GET.get('q', ''),
        'lead_source': request.GET.get('lead_source', ''),
    }
    base_qs = get_kanban_base_queryset(request.user, is_admin=False, filters=filters)
    page_num = request.GET.get('page', 1)

    page_obj, paginator, total_count = get_kanban_column_page(base_qs, status, page_number=page_num)

    col_data = {
        'status': status,
        'title': col_config['title'],
        'badge_color': col_config['badge_color'],
        'border_color': col_config['border_color'],
        'icon': col_config['icon'],
        'page_param': col_config['page_param'],
        'page_obj': page_obj,
        'paginator': paginator,
        'total_count': total_count,
    }

    context = {
        'col': col_data,
        'page_obj': page_obj,
        'badge_color': col_config['badge_color'],
        'is_employee': True,
    }

    if request.GET.get('append') == 'true' or request.GET.get('format') == 'cards':
        return render(request, 'core/partials/kanban_cards_batch.html', context)

    return render(request, 'core/partials/kanban_column_body.html', context)


@login_required
@employee_required
def kanban_transfer_card(request):
    """AJAX endpoint: Transfers card between stages for employee with ownership validation."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'POST method required.'}, status=405)

    import json
    customer_id = request.POST.get('customer_id')
    new_status = request.POST.get('new_status')

    if not customer_id and request.body:
        try:
            body_data = json.loads(request.body.decode('utf-8'))
            customer_id = body_data.get('customer_id')
            new_status = body_data.get('new_status')
        except Exception:
            pass

    if not customer_id or not new_status:
        return JsonResponse({'status': 'error', 'message': 'Missing customer_id or new_status.'}, status=400)

    from core.services.kanban_service import transfer_lead_stage
    res = transfer_lead_stage(customer_id, new_status, request.user, is_admin=False)
    return JsonResponse(res)


# ==============================================================================
# VENDOR SEARCH & SYNC (GOOGLE PLACES & OSM) - EMPLOYEE SCOPED
# ==============================================================================
from vendor_network.models import VendorProfile
from vendor_network.services.google_places_fetcher import fetch_and_save_google_places
from core.models import WhatsAppChat, WhatsAppLead

@login_required
@employee_required
def vendor_search(request):
    """
    Allows employees to search places using Google Places API (or OSM)
    and sync them as Buyer/Contractor or Seller/Vendor directly into CRM.
    Displays only records searched/synced by this employee.
    """
    my_vendors = VendorProfile.objects.filter(
        Q(created_by=request.user) | Q(assigned_to=request.user)
    ).order_by('-updated_at')[:50]

    status_msg = None
    message = None
    synced_count = None

    if request.method == 'POST':
        query = request.POST.get('search_query', '').strip()
        party_type = request.POST.get('party_type', 'SELLER').upper()
        if party_type not in ('SELLER', 'BUYER'):
            party_type = 'SELLER'

        if query:
            res = fetch_and_save_google_places(query=query, user=request.user, party_type=party_type)
            status_msg = res.get('status')
            synced_count = res.get('synced_count', 0)
            if status_msg == 'success':
                party_label = "Buyers / Contractors" if party_type == 'BUYER' else "Sellers / Vendors"
                message = f"Found and synced {synced_count} {party_label} for '{query}' successfully!"
                messages.success(request, message)
            else:
                message = res.get('message', 'Failed to fetch places.')
                messages.error(request, message)

            # Refresh list
            my_vendors = VendorProfile.objects.filter(
                Q(created_by=request.user) | Q(assigned_to=request.user)
            ).order_by('-updated_at')[:50]
        else:
            messages.warning(request, "Please enter a location or business name to search.")

    return render(request, 'employee_portal/vendor_search.html', {
        'vendors': my_vendors,
        'status_msg': status_msg,
        'message': message,
        'synced_count': synced_count,
    })


@login_required
@employee_required
def vendor_directory(request):
    """
    Directory of all vendors and buyers searched/assigned to the logged-in employee.
    Filterable by Party Type (All, Buyers, Sellers), Category, City, Status, and Search text.
    """
    party_type = request.GET.get('party_type', '').upper()
    category = request.GET.get('category', '')
    city = request.GET.get('city', '')
    status = request.GET.get('status', '')
    query = request.GET.get('q', '').strip()

    qs = VendorProfile.objects.filter(
        Q(created_by=request.user) | Q(assigned_to=request.user)
    ).order_by('-updated_at')

    if party_type in ('SELLER', 'BUYER'):
        qs = qs.filter(party_type=party_type)
    if category:
        qs = qs.filter(category__iexact=category)
    if city:
        qs = qs.filter(city__icontains=city)
    if status:
        qs = qs.filter(enrichment_status=status)
    if query:
        qs = qs.filter(
            Q(store_name__icontains=query) |
            Q(phone_number__icontains=query) |
            Q(mobile_number__icontains=query) |
            Q(street_address__icontains=query) |
            Q(city__icontains=query)
        )

    paginator = Paginator(qs, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Filter dropdown options (scoped to this employee's data)
    my_categories = VendorProfile.objects.filter(
        Q(created_by=request.user) | Q(assigned_to=request.user)
    ).exclude(category__isnull=True).exclude(category='').values_list('category', flat=True).distinct().order_by('category')

    my_cities = VendorProfile.objects.filter(
        Q(created_by=request.user) | Q(assigned_to=request.user)
    ).exclude(city__isnull=True).exclude(city='').values_list('city', flat=True).distinct().order_by('city')

    # Total counts for tabs
    total_all = VendorProfile.objects.filter(Q(created_by=request.user) | Q(assigned_to=request.user)).count()
    total_buyers = VendorProfile.objects.filter(Q(created_by=request.user) | Q(assigned_to=request.user), party_type='BUYER').count()
    total_sellers = VendorProfile.objects.filter(Q(created_by=request.user) | Q(assigned_to=request.user), party_type='SELLER').count()

    query_params = request.GET.copy()
    if 'page' in query_params:
        del query_params['page']

    return render(request, 'employee_portal/vendor_directory.html', {
        'page_obj': page_obj,
        'vendors': page_obj,
        'all_categories': my_categories,
        'all_cities': my_cities,
        'total_all': total_all,
        'total_buyers': total_buyers,
        'total_sellers': total_sellers,
        'current_party_type': party_type,
        'current_category': category,
        'current_city': city,
        'current_status': status,
        'current_query': query,
        'query_string': query_params.urlencode(),
    })


@login_required
@employee_required
def convert_vendor_to_customer(request, vendor_id):
    """
    Converts a searched Vendor/Buyer into an official Customer/Buyer lead in the employee's CRM pipeline.
    Allows passing ?target_type=buyer or ?target_type=seller.
    """
    from core.services.phone_utils import normalize_indian_phone_10, find_customer_by_phone
    vendor = get_object_or_404(VendorProfile, id=vendor_id)
    raw_phone = vendor.mobile_number or vendor.phone_number or ''
    phone = normalize_indian_phone_10(raw_phone)

    requested_type = request.GET.get('target_type') or request.POST.get('target_type')
    if requested_type in ('buyer', 'seller'):
        cust_type = requested_type
    else:
        cust_type = 'seller' if vendor.party_type == 'SELLER' else 'buyer'

    if phone:
        existing = find_customer_by_phone(phone)
        if existing:
            owner_name = (existing.assigned_to.get_full_name() or existing.assigned_to.username) if existing.assigned_to else 'Unassigned'
            latest_log = existing.call_logs.select_related('employee').order_by('-created_at').first()
            rem_note = ""
            if latest_log and latest_log.remark:
                rem_by = (latest_log.employee.get_full_name() or latest_log.employee.username) if latest_log.employee else 'Team'
                rem_note = f" Latest remark by {rem_by}: \"{latest_log.remark[:120]}\""
            elif existing.notes:
                rem_note = f" Notes: \"{existing.notes[:120]}\""
            messages.info(
                request,
                f"Contact {existing.phone} already exists as '{existing.display_title}' (Assigned to: {owner_name}).{rem_note}"
            )
            return redirect('employee_portal:customer_detail', customer_id=existing.id)

    new_cust = Customer.objects.create(
        first_name=vendor.store_name,
        phone=phone or f"TEMP_{vendor.id}",
        whatsapp_number=phone or '',
        email=vendor.email_address or None,
        company_name=vendor.store_name,
        address=vendor.street_address or '',
        city=vendor.city or '',
        state=vendor.state or '',
        pincode=vendor.pincode or '',
        customer_type=cust_type,
        lead_source='manual',
        status='lead',
        assigned_to=request.user,
        created_by=request.user,
        notes=f"Converted from {vendor.get_party_type_display()} search on {timezone.localdate().strftime('%d %b %Y')}. Category: {vendor.category or 'N/A'}"
    )

    vendor.enrichment_status = 'CONVERTED'
    vendor.save()

    messages.success(request, f"Successfully converted '{vendor.store_name}' into a {cust_type.title()} lead!")
    return redirect('employee_portal:customer_detail', customer_id=new_cust.id)


from django.views.decorators.csrf import csrf_exempt

# ==============================================================================
# WHATSAPP INBOX - EMPLOYEE SCOPED
# ==============================================================================
@login_required
@employee_required
def whatsapp_inbox(request):
    """
    Dedicated WhatsApp Inbox for employees.
    Strictly isolated: Displays only assigned/created customers and buyers.
    Filterable by Party Type (All, Buyers, Sellers) and customer search.
    """
    party_type = request.GET.get('party_type', '').lower()
    query = request.GET.get('q', '').strip()
    active_cust_id = request.GET.get('customer_id', '').strip()

    if active_cust_id and active_cust_id.isdigit():
        target_cust = Customer.objects.filter(id=active_cust_id).first()
        if target_cust and target_cust.assigned_to is None:
            target_cust.assigned_to = request.user
            target_cust.save(update_fields=['assigned_to'])

    # Scope to this employee
    from core.models import WhatsAppMessageStatus

    from core.utils import get_failed_whatsapp_customer_ids
    failed_cust_ids = get_failed_whatsapp_customer_ids()

    qs = Customer.objects.filter(
        Q(assigned_to=request.user) | Q(created_by=request.user) | (Q(id=active_cust_id) if active_cust_id and active_cust_id.isdigit() else Q(pk__in=[]))
    ).annotate(
        last_chat_time=Max('whatsapp_chats__timestamp'),
        unseen_count=Count('whatsapp_chats', filter=Q(whatsapp_chats__direction='incoming', whatsapp_chats__is_read=False), distinct=True)
    ).distinct().order_by('-last_chat_time', '-updated_at')

    if party_type in ('buyer', 'seller'):
        qs = qs.filter(customer_type=party_type)
    elif party_type in ('failed', 'unsent'):
        qs = qs.filter(id__in=failed_cust_ids)
    elif party_type in ('unread', 'unseen'):
        qs = qs.filter(whatsapp_chats__direction='incoming', whatsapp_chats__is_read=False)

    if query:
        qs = qs.filter(
            Q(first_name__icontains=query) |
            Q(last_name__icontains=query) |
            Q(phone__icontains=query) |
            Q(company_name__icontains=query)
        )

    # Counts
    my_base_qs = Customer.objects.filter(Q(assigned_to=request.user) | Q(created_by=request.user))
    my_total_customers = my_base_qs.count()
    my_buyers_count = my_base_qs.filter(customer_type='buyer').count()
    my_sellers_count = my_base_qs.filter(customer_type='seller').count()
    my_failed_count = my_base_qs.filter(id__in=failed_cust_ids).distinct().count()
    my_unread_count = my_base_qs.filter(
        whatsapp_chats__direction='incoming',
        whatsapp_chats__is_read=False
    ).distinct().count()

    paginator = Paginator(qs, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    for c in page_obj:
        c.has_failed_message = c.id in failed_cust_ids

    return render(request, 'employee_portal/whatsapp_inbox.html', {
        'page_obj': page_obj,
        'customers': page_obj,
        'total_count': my_total_customers,
        'buyers_count': my_buyers_count,
        'sellers_count': my_sellers_count,
        'failed_count': my_failed_count,
        'unread_count': my_unread_count,
        'current_party_type': party_type,
        'current_query': query,
        'active_customer_id': active_cust_id,
    })


@login_required
@employee_required
def get_whatsapp_chat(request, customer_id):
    """
    Fetches WhatsApp message thread for a customer.
    Ensures employee can access their own assigned/created customers or claim unassigned ones.
    """
    if request.user.is_superuser or request.user.role == 'admin':
        customer = get_object_or_404(Customer, id=customer_id)
    else:
        customer = Customer.objects.filter(id=customer_id).first()
        if not customer:
            return JsonResponse({'status': 'error', 'message': 'Customer not found.'}, status=404)
        if customer.assigned_to is None:
            customer.assigned_to = request.user
            customer.save(update_fields=['assigned_to'])
        elif customer.assigned_to != request.user and customer.created_by != request.user:
            return JsonResponse({'status': 'error', 'message': 'Permission denied. Customer is assigned to another employee.'}, status=403)

    from core.models import WhatsAppMessageStatus
    from core.utils import format_whatsapp_phone

    # Mark incoming unread messages as read
    WhatsAppChat.objects.filter(customer=customer, direction='incoming', is_read=False).update(is_read=True)
    from authentication.models import Notification
    Notification.objects.filter(url__contains=f"customer_id={customer.id}", is_read=False).update(is_read=True)

    chats = WhatsAppChat.objects.filter(customer=customer).order_by('timestamp')
    target_clean_phone = format_whatsapp_phone(customer.whatsapp_number or customer.phone)

    # Collect wamids to batch-fetch delivery statuses
    wamids = [c.wamid for c in chats if c.wamid]
    status_map = {}
    if wamids:
        for st in WhatsAppMessageStatus.objects.filter(wamid__in=wamids):
            status_map[st.wamid] = st

    from core.utils import get_whatsapp_window_status, format_india_time

    # Compute accurate 24h window status
    window_status = get_whatsapp_window_status(customer=customer)
    window_24h_expired = not window_status['is_open']

    # Check recipient latest error (e.g. 131047: Re-engagement message)
    latest_failed = WhatsAppMessageStatus.objects.filter(
        recipient_id=target_clean_phone,
        status='failed'
    ).order_by('-timestamp').first()

    chat_data = []
    from zoneinfo import ZoneInfo
    ist_tz = ZoneInfo("Asia/Kolkata")

    for chat in chats:
        st = status_map.get(chat.wamid)
        if chat.direction == 'outgoing':
            if not chat.wamid:
                delivery_status = 'failed'
                err_code = 'DISPATCH_FAILED'
                err_title = 'Message failed to dispatch to WhatsApp Meta API'
            else:
                delivery_status = st.status if st else 'sent'
                err_code = st.error_code if st else None
                err_title = st.error_title if st else None
        else:
            delivery_status = None
            err_code = None
            err_title = None

        if timezone.is_aware(chat.timestamp):
            chat_ist = chat.timestamp.astimezone(ist_tz)
        else:
            chat_ist = timezone.make_aware(chat.timestamp, timezone.utc).astimezone(ist_tz)

        attach_name = None
        attach_size = None
        if chat.attachment:
            try:
                attach_name = os.path.basename(chat.attachment.name)
                sz = chat.attachment.size
                if sz < 1024:
                    attach_size = f"{sz} B"
                elif sz < 1024 * 1024:
                    attach_size = f"{sz / 1024:.1f} KB"
                else:
                    attach_size = f"{sz / (1024 * 1024):.1f} MB"
            except Exception:
                attach_name = os.path.basename(chat.attachment.name) if chat.attachment.name else "attachment"

        chat_data.append({
            'id': chat.id,
            'message': chat.message,
            'direction': chat.direction,
            'attachment_url': chat.attachment.url if chat.attachment else None,
            'attachment_type': chat.attachment_type,
            'attachment_name': attach_name,
            'attachment_size': attach_size,
            'wamid': chat.wamid,
            'delivery_status': delivery_status,
            'error_code': err_code,
            'error_title': err_title,
            'time': chat_ist.strftime('%I:%M %p'),
            'date_str': chat_ist.strftime('%Y-%m-%d'),
            'timestamp': chat_ist.strftime('%I:%M %p'),
            'timestamp_iso': chat_ist.isoformat(),
            'timestamp_formatted': chat_ist.strftime('%I:%M %p | %d %b %Y'),
        })

    full_name = f"{customer.first_name} {customer.last_name}".strip()
    return JsonResponse({
        'status': 'success',
        'chats': chat_data,
        'customer_name': full_name or customer.first_name,
        'company_name': customer.company_name or '',
        'phone': customer.whatsapp_number or customer.phone,
        'customer_type': customer.get_customer_type_display(),
        'city': customer.city or '',
        'window_24h_expired': window_24h_expired,
        'window_is_open': window_status['is_open'],
        'window_remaining_str': window_status['formatted_remaining'],
        'window_status_mode': window_status['status_mode'],
        'latest_error_title': latest_failed.error_title if latest_failed else None,
    })


@login_required
@employee_required
def send_whatsapp_message(request, customer_id):
    """
    Sends an outgoing WhatsApp message to the customer from employee portal
    and immediately dispatches it to the recipient's phone via Meta Cloud API.
    Supports auto-attaching Seller Onboarding Guide PDF, custom documents, and images.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid request method.'}, status=400)

    if request.user.is_superuser or request.user.role == 'admin':
        customer = get_object_or_404(Customer, id=customer_id)
    else:
        customer = Customer.objects.filter(id=customer_id).first()
        if not customer:
            return JsonResponse({'status': 'error', 'message': 'Customer not found.'}, status=404)
        if customer.assigned_to is None:
            customer.assigned_to = request.user
            customer.save(update_fields=['assigned_to'])
        elif customer.assigned_to != request.user and customer.created_by != request.user:
            return JsonResponse({'status': 'error', 'message': 'Permission denied. Customer is assigned to another employee.'}, status=403)

    message_text = request.POST.get('message', '').strip()
    attachment_file = request.FILES.get('attachment')
    attach_seller_guide = request.POST.get('attach_seller_guide') in ('true', '1', True)
    quick_reply_media_ids = request.POST.get('quick_reply_media_ids', '').strip()
    quick_reply_meta_templates = request.POST.get('quick_reply_meta_templates', '').strip()
    meta_template_header_media_url = request.POST.get('meta_template_header_media_url', '').strip()

    # Check if message_text is a quick reply shortcut (e.g. "/start", "start", "/seller")
    cleaned_kw = message_text.lower().strip().lstrip('/')
    if message_text.startswith('/') or (cleaned_kw and not attachment_file and not quick_reply_media_ids and not quick_reply_meta_templates):
        from core.models import WhatsAppQuickReply
        qr_match = WhatsAppQuickReply.objects.filter(keyword__iexact=cleaned_kw, is_active=True).first()
        if qr_match:
            c_name = customer.first_name or customer.company_name or 'Customer'
            c_comp = customer.company_name or c_name
            c_phone = customer.whatsapp_number or customer.phone or ''
            c_city = customer.city or ''
            tpl_msg = qr_match.message or ''
            tpl_msg = tpl_msg.replace('{{customer_name}}', c_name)\
                             .replace('{{company_name}}', c_comp)\
                             .replace('{{phone}}', c_phone)\
                             .replace('{{city}}', c_city)
            message_text = tpl_msg.strip()
            if qr_match.meta_template_names and not quick_reply_meta_templates:
                quick_reply_meta_templates = qr_match.meta_template_names.strip()
            if not meta_template_header_media_url and qr_match.meta_template_header_media_url:
                meta_template_header_media_url = qr_match.meta_template_header_media_url.strip()
            if not quick_reply_media_ids and qr_match.media_files.exists():
                quick_reply_media_ids = ','.join(str(m.id) for m in qr_match.media_files.all())
            if qr_match.keyword == 'seller':
                attach_seller_guide = True

    if not message_text and not attachment_file and not attach_seller_guide and not quick_reply_media_ids and not quick_reply_meta_templates:
        return JsonResponse({'status': 'error', 'message': 'Message or attachment cannot be empty.'}, status=400)

    # 1. Target recipient phone number
    target_phone = customer.whatsapp_number or customer.phone

    # 2. Dispatch via Meta WhatsApp Cloud API
    from core.utils import (
        send_text_message,
        send_document_message,
        send_image_message,
        send_video_message,
        upload_media_to_meta,
        send_seller_onboarding_template,
        send_template_message,
        get_whatsapp_window_status,
        format_india_time,
        DEFAULT_SELLER_GUIDE_PUBLIC_URL,
        DEFAULT_SELLER_GUIDE_PDF_FILENAME,
        DEFAULT_SELLER_GUIDE_PDF_PATH,
        DEFAULT_TEMPLATE_IMAGE_PUBLIC_URL
    )

    api_dispatched = False
    chosen_wamid = None
    api_error = None
    chat = None
    chat_attachment = attachment_file
    chat_attachment_type = attachment_file.content_type if attachment_file else None

    # Check 24h window status
    window_status = get_whatsapp_window_status(customer=customer)
    is_window_open = window_status['is_open']

    # Staged Quick Reply media files (Images, Docs, Video)
    if quick_reply_media_ids:
        from core.models import WhatsAppQuickReplyMedia
        id_list = [int(x.strip()) for x in quick_reply_media_ids.split(',') if x.strip().isdigit()]
        staged_media = list(WhatsAppQuickReplyMedia.objects.filter(id__in=id_list))
        staged_media.sort(key=lambda m: id_list.index(m.id) if m.id in id_list else 999)

        for idx, sm in enumerate(staged_media):
            is_img = sm.is_image
            is_vid = (sm.media_type == 'video')
            cap = message_text if idx == 0 else None
            file_abs_url = request.build_absolute_uri(sm.file.url) if sm.file else None
            m_type = 'image/jpeg' if is_img else ('video/mp4' if is_vid else 'application/pdf')

            item_chat = WhatsAppChat.objects.create(
                customer=customer,
                message=cap or '',
                direction='outgoing',
                attachment=sm.file,
                attachment_type=m_type,
                timestamp=timezone.now()
            )
            chat = item_chat

            if is_window_open:
                if is_img:
                    ok, wamid, err = send_image_message(target_phone, image_url=file_abs_url, caption=cap, return_details=True)
                elif is_vid:
                    ok, wamid, err = send_video_message(target_phone, video_url=file_abs_url, caption=cap, return_details=True)
                else:
                    ok, wamid, err = send_document_message(target_phone, document_url=file_abs_url, filename=sm.file_name, caption=cap, return_details=True)

                if ok:
                    api_dispatched = True
                    chosen_wamid = wamid
                    item_chat.wamid = wamid
                    item_chat.save(update_fields=['wamid'])
                else:
                    api_error = err
            else:
                if not quick_reply_meta_templates:
                    api_error = "24-Hour WhatsApp Service Window is closed. Delivery via direct WhatsApp Web link recommended."

    # A. If seller guide PDF should be attached (or onboarding initiated)
    elif attach_seller_guide:
        chat_attachment = DEFAULT_SELLER_GUIDE_PDF_PATH
        chat_attachment_type = 'application/pdf'

        if is_window_open:
            # Inside 24h: Send single native document message with caption (Cost-saving session!)
            doc_ok, doc_wamid, doc_err = send_document_message(
                target_phone,
                DEFAULT_SELLER_GUIDE_PUBLIC_URL,
                DEFAULT_SELLER_GUIDE_PDF_FILENAME,
                caption=message_text,
                return_details=True
            )
            if doc_ok:
                api_dispatched = True
                chosen_wamid = doc_wamid
            elif doc_err and ('131047' in str(doc_err) or 'Re-engagement' in str(doc_err)):
                # If Meta rejected free-form due to 24h window closure, automatically fallback to approved template!
                tmpl_ok, tmpl_wamid, tmpl_err = send_seller_onboarding_template(target_phone, return_details=True)
                if tmpl_ok:
                    api_dispatched = True
                    chosen_wamid = tmpl_wamid
                else:
                    api_error = tmpl_err
            else:
                api_error = doc_err
        else:
            # Outside 24h: Meta blocks free-form, so immediately dispatch approved Meta template!
            tmpl_ok, tmpl_wamid, tmpl_err = send_seller_onboarding_template(target_phone, return_details=True)
            if tmpl_ok:
                api_dispatched = True
                chosen_wamid = tmpl_wamid
            else:
                api_error = tmpl_err

    # B. Custom Uploaded File (Image or Document)
    elif attachment_file:
        fn_lower = attachment_file.name.lower()
        if not chat_attachment_type:
            if fn_lower.endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif')):
                chat_attachment_type = 'image/jpeg'
            elif fn_lower.endswith('.pdf'):
                chat_attachment_type = 'application/pdf'
            elif fn_lower.endswith(('.doc', '.docx')):
                chat_attachment_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
            elif fn_lower.endswith(('.xls', '.xlsx', '.csv')):
                chat_attachment_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            else:
                chat_attachment_type = 'application/octet-stream'

        is_image = chat_attachment_type.startswith('image/') or fn_lower.endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif'))

        chat = WhatsAppChat.objects.create(
            customer=customer,
            message=message_text,
            direction='outgoing',
            attachment=attachment_file,
            attachment_type=chat_attachment_type,
            is_read=True,
            timestamp=timezone.now()
        )
        WhatsAppChat.objects.filter(customer=customer, direction='incoming', is_read=False).update(is_read=True)

        if is_window_open:
            up_ok, media_id, up_err = False, None, None
            try:
                chat.attachment.open('rb')
                file_bytes = chat.attachment.read()
                chat.attachment.close()
                up_ok, media_id, up_err = upload_media_to_meta(file_bytes, os.path.basename(chat.attachment.name), chat_attachment_type)
            except Exception as ex:
                up_err = str(ex)

            file_abs_url = request.build_absolute_uri(chat.attachment.url) if chat.attachment else None

            if is_image:
                if up_ok and media_id:
                    img_ok, img_wamid, img_err = send_image_message(target_phone, media_id=media_id, caption=message_text, return_details=True)
                else:
                    img_ok, img_wamid, img_err = send_image_message(target_phone, image_url=file_abs_url, caption=message_text, return_details=True)
                if img_ok:
                    api_dispatched = True
                    chosen_wamid = img_wamid
                else:
                    api_error = img_err
            else:
                doc_filename = os.path.basename(chat.attachment.name)
                if up_ok and media_id:
                    doc_ok, doc_wamid, doc_err = send_document_message(target_phone, media_id=media_id, filename=doc_filename, caption=message_text, return_details=True)
                else:
                    doc_ok, doc_wamid, doc_err = send_document_message(target_phone, document_url=file_abs_url, filename=doc_filename, caption=message_text, return_details=True)
                if doc_ok:
                    api_dispatched = True
                    chosen_wamid = doc_wamid
                else:
                    api_error = doc_err
        else:
            api_error = "24-Hour WhatsApp Service Window is closed. Delivery via direct WhatsApp Web link recommended."

        if chosen_wamid:
            chat.wamid = chosen_wamid
            chat.save(update_fields=['wamid'])

    # C. Send text message (if neither seller guide nor custom file was attached)
    elif message_text:
        txt_ok, txt_wamid, txt_err = send_text_message(target_phone, message_text, return_details=True)
        if txt_ok:
            api_dispatched = True
            chosen_wamid = txt_wamid
        elif txt_err and ('131047' in str(txt_err) or 'Re-engagement' in str(txt_err)):
            # If text was onboarding message, auto-recover with template
            if 'Welcome to Apni Factory' in message_text:
                tmpl_ok, tmpl_wamid, tmpl_err = send_seller_onboarding_template(target_phone, return_details=True)
                if tmpl_ok:
                    api_dispatched = True
                    chosen_wamid = tmpl_wamid
                    chat_attachment = DEFAULT_SELLER_GUIDE_PDF_PATH
                    chat_attachment_type = 'application/pdf'
                else:
                    api_error = tmpl_err
            else:
                api_error = txt_err
        else:
            api_error = txt_err

    # 3. Save to chat history if not already saved in attachment or quick_reply branch
    if not attachment_file and not quick_reply_media_ids and (message_text or chat_attachment):
        chat = WhatsAppChat.objects.create(
            customer=customer,
            direction='outgoing',
            message=message_text,
            attachment=chat_attachment,
            attachment_type=chat_attachment_type,
            wamid=chosen_wamid,
            is_read=True,
            timestamp=timezone.now()
        )
        WhatsAppChat.objects.filter(customer=customer, direction='incoming', is_read=False).update(is_read=True)

    if quick_reply_meta_templates:
        tmpl_names = [x.strip() for x in quick_reply_meta_templates.split(',') if x.strip()]
        for tmpl_name in tmpl_names:
            tmpl_header_img = None
            tmpl_header_doc = None
            tmpl_header_doc_fn = None

            from core.models import WhatsAppQuickReply
            matched_qr = WhatsAppQuickReply.objects.filter(
                Q(meta_template_names__icontains=tmpl_name) | Q(keyword__iexact=cleaned_kw)
            ).first()

            # 1. Direct explicit media link from request or matched quick reply
            explicit_url = meta_template_header_media_url or (matched_qr.meta_template_header_media_url if matched_qr else '')
            if explicit_url:
                explicit_url = explicit_url.strip()
                if any(explicit_url.lower().endswith(ext) or ext in explicit_url.lower() for ext in ['.pdf', '.doc', '.docx', '.xlsx']):
                    tmpl_header_doc = explicit_url
                    tmpl_header_doc_fn = explicit_url.split('/')[-1].split('?')[0] or 'document.pdf'
                else:
                    tmpl_header_img = explicit_url

            # 2. Check staged media from quick reply
            if not tmpl_header_img and not tmpl_header_doc and quick_reply_media_ids:
                id_list = [int(x.strip()) for x in quick_reply_media_ids.split(',') if x.strip().isdigit()]
                from core.models import WhatsAppQuickReplyMedia
                for sm in WhatsAppQuickReplyMedia.objects.filter(id__in=id_list):
                    if sm.is_image and not tmpl_header_img and sm.file:
                        tmpl_header_img = request.build_absolute_uri(sm.file.url)
                    elif sm.media_type == 'document' and not tmpl_header_doc and sm.file:
                        tmpl_header_doc = request.build_absolute_uri(sm.file.url)
                        tmpl_header_doc_fn = sm.file_name

            # 3. Check matched quick reply media files if not staged
            if not tmpl_header_img and not tmpl_header_doc and matched_qr and matched_qr.media_files.exists():
                for m in matched_qr.media_files.all():
                    if m.is_image and not tmpl_header_img and m.file:
                        tmpl_header_img = request.build_absolute_uri(m.file.url)
                        break
                    elif m.media_type == 'document' and not tmpl_header_doc and m.file:
                        tmpl_header_doc = request.build_absolute_uri(m.file.url)
                        tmpl_header_doc_fn = m.file_name
                        break

            # 4. Check custom uploaded file
            if not tmpl_header_img and not tmpl_header_doc and attachment_file:
                fn_lower = attachment_file.name.lower()
                if fn_lower.endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif')) and chat and chat.attachment:
                    tmpl_header_img = request.build_absolute_uri(chat.attachment.url)

            # 5. Default buyer/paint template header image if none provided
            if not tmpl_header_img and not tmpl_header_doc and ('buyer' in tmpl_name.lower() or 'paint' in tmpl_name.lower()):
                tmpl_header_img = getattr(settings, 'WHATSAPP_BUYER_TEMPLATE_IMAGE_URL', None) or \
                                  getattr(settings, 'WHATSAPP_DEFAULT_TEMPLATE_IMAGE_URL', None) or \
                                  DEFAULT_TEMPLATE_IMAGE_PUBLIC_URL

            ok, wamid, err = send_template_message(
                target_phone,
                tmpl_name,
                header_image_url=tmpl_header_img,
                header_document_url=tmpl_header_doc,
                header_document_filename=tmpl_header_doc_fn,
                return_details=True
            )
            item_chat = WhatsAppChat.objects.create(
                customer=customer,
                message=f"[Template Sent]: {tmpl_name}",
                direction='outgoing',
                wamid=wamid if ok else None,
                is_read=True,
                timestamp=timezone.now()
            )
            if not chat:
                chat = item_chat
            if ok:
                api_dispatched = True
                api_error = None
            elif not api_error:
                api_error = err

    if not chat:
        chat = WhatsAppChat.objects.filter(customer=customer, direction='outgoing').order_by('-timestamp').first()

    # 4. Update WhatsApp lead state for live human agent handoff
    try:
        from core.models import WhatsAppLead
        from core.utils import format_whatsapp_phone
        lead, _ = WhatsAppLead.objects.get_or_create(phone_number=format_whatsapp_phone(target_phone))
        lead.customer = customer
        lead.needs_human = True
        lead.save()
    except Exception:
        pass

    from zoneinfo import ZoneInfo
    ist_tz = ZoneInfo("Asia/Kolkata")
    chat_ist = chat.timestamp.astimezone(ist_tz) if timezone.is_aware(chat.timestamp) else timezone.make_aware(chat.timestamp, timezone.utc).astimezone(ist_tz)

    attach_name = None
    attach_size = None
    if chat.attachment:
        try:
            attach_name = os.path.basename(chat.attachment.name)
            sz = chat.attachment.size
            if sz < 1024:
                attach_size = f"{sz} B"
            elif sz < 1024 * 1024:
                attach_size = f"{sz / 1024:.1f} KB"
            else:
                attach_size = f"{sz / (1024 * 1024):.1f} MB"
        except Exception:
            attach_name = os.path.basename(chat.attachment.name) if chat.attachment.name else "attachment"

    return JsonResponse({
        'status': 'success',
        'message_id': chat.id,
        'text': chat.message,
        'dispatched': api_dispatched,
        'wamid': chosen_wamid,
        'api_error': api_error,
        'attachment_url': chat.attachment.url if chat.attachment else None,
        'attachment_type': chat.attachment_type,
        'attachment_name': attach_name,
        'attachment_size': attach_size,
        'time': chat_ist.strftime('%I:%M %p'),
        'date_str': chat_ist.strftime('%Y-%m-%d'),
        'timestamp': chat_ist.strftime('%I:%M %p'),
        'timestamp_iso': chat_ist.isoformat(),
        'has_failed_message': False if api_dispatched else True,
    })


@login_required
@employee_required
@csrf_exempt
def delete_whatsapp_message(request, chat_id):
    """
    Deletes a WhatsApp message from chat history (for outgoing sent messages or any message).
    Safely removes any associated file attachment.
    """
    if request.method in ('POST', 'DELETE'):
        chat = get_object_or_404(WhatsAppChat, id=chat_id)
        if not (request.user.is_superuser or request.user.role == 'admin'):
            customer = chat.customer
            if customer.assigned_to != request.user and customer.created_by != request.user:
                return JsonResponse({'status': 'error', 'message': 'Permission denied.'}, status=403)
        
        customer_id = chat.customer_id
        if chat.attachment:
            try:
                chat.attachment.delete(save=False)
            except Exception:
                pass
        chat.delete()
        from core.utils import get_failed_whatsapp_customer_ids
        has_failed = customer_id in get_failed_whatsapp_customer_ids([customer_id])
        return JsonResponse({
            'status': 'success',
            'message': 'Message deleted successfully.',
            'chat_id': chat_id,
            'customer_id': customer_id,
            'has_failed_message': has_failed,
        })
    return JsonResponse({'status': 'error', 'message': 'Invalid request method.'}, status=405)


@login_required
@employee_required
def start_whatsapp_chat(request):
    """
    Seamlessly initiates or redirects to a WhatsApp chat in the Employee CRM WhatsApp Inbox
    from vendor search, directory, or customer cards.
    """
    customer_id = request.GET.get('customer_id')
    vendor_id = request.GET.get('vendor_id')

    if customer_id:
        customer = get_object_or_404(
            Customer,
            Q(id=customer_id) & (Q(assigned_to=request.user) | Q(created_by=request.user))
        )
        return redirect(f"/employee/whatsapp/?customer_id={customer.id}")

    if vendor_id:
        vendor = get_object_or_404(
            VendorProfile,
            Q(id=vendor_id) & (Q(created_by=request.user) | Q(assigned_to=request.user))
        )
        from core.services.phone_utils import normalize_indian_phone_10, find_customer_by_phone
        raw_phone = vendor.mobile_number or vendor.phone_number or ''
        phone = normalize_indian_phone_10(raw_phone)

        # Check if customer already exists for this normalized phone
        existing = find_customer_by_phone(phone) if phone else None

        if not existing:
            cust_type = 'seller' if vendor.party_type == 'SELLER' else 'buyer'
            existing = Customer.objects.create(
                first_name=vendor.store_name,
                phone=phone or f"TEMP_{vendor.id}",
                whatsapp_number=phone or '',
                email=vendor.email_address or None,
                company_name=vendor.store_name,
                address=vendor.street_address or '',
                city=vendor.city or '',
                state=vendor.state or '',
                pincode=vendor.pincode or '',
                customer_type=cust_type,
                lead_source='manual',
                status='lead',
                assigned_to=request.user,
                created_by=request.user,
                notes=f"Auto-created from {vendor.get_party_type_display()} on {timezone.localdate().strftime('%d %b %Y')} for WhatsApp support."
            )

        return redirect(f"/employee/whatsapp/?customer_id={existing.id}")

    return redirect('employee_portal:whatsapp_inbox')


@login_required
@employee_required
def whatsapp_search_contacts(request):
    """
    Live AJAX search for WhatsApp contacts for employee.
    Detects if query is a phone number and checks if it exists in the database.
    """
    q = request.GET.get('q', '').strip()
    if not q:
        return JsonResponse({'status': 'success', 'results': [], 'is_phone': False, 'phone_in_db': False})

    digits = ''.join(c for c in q if c.isdigit())
    is_phone = len(digits) >= 7
    clean_10 = digits[-10:] if len(digits) >= 10 else digits

    # Find matching customers assigned to or created by this employee
    query_filter = (Q(assigned_to=request.user) | Q(created_by=request.user)) & (
        Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(company_name__icontains=q)
    )
    if digits:
        query_filter |= (Q(assigned_to=request.user) | Q(created_by=request.user)) & (
            Q(phone__icontains=digits) | Q(whatsapp_number__icontains=digits)
        )
        if len(digits) >= 10:
            query_filter |= (Q(assigned_to=request.user) | Q(created_by=request.user)) & (
                Q(phone__endswith=clean_10) | Q(whatsapp_number__endswith=clean_10)
            )

    matches = Customer.objects.filter(query_filter).distinct()[:15]
    
    results = []
    for c in matches:
        full_name = f"{c.first_name or ''} {c.last_name or ''}".strip()
        results.append({
            'id': c.id,
            'name': full_name or c.company_name or f"Customer {c.phone[-4:] if c.phone else ''}",
            'phone': c.whatsapp_number or c.phone or '',
            'company': c.company_name or '',
            'type': c.get_customer_type_display() if hasattr(c, 'get_customer_type_display') else c.customer_type,
            'city': c.city or '',
        })

    # Check specifically if the exact phone number is in the entire database
    phone_in_db = False
    existing_cust_data = None
    if len(digits) >= 10:
        existing_cust = Customer.objects.filter(
            Q(phone=clean_10) | Q(whatsapp_number=clean_10) |
            Q(phone__endswith=clean_10) | Q(whatsapp_number__endswith=clean_10)
        ).first()
        if existing_cust:
            phone_in_db = True
            is_mine = (existing_cust.assigned_to == request.user or existing_cust.created_by == request.user)
            existing_cust_data = {
                'id': existing_cust.id,
                'name': f"{existing_cust.first_name or ''} {existing_cust.last_name or ''}".strip() or existing_cust.company_name or f"Customer {existing_cust.phone[-4:]}",
                'phone': existing_cust.whatsapp_number or existing_cust.phone,
                'type': existing_cust.get_customer_type_display() if hasattr(existing_cust, 'get_customer_type_display') else existing_cust.customer_type,
                'is_mine': is_mine,
                'assigned_to_me': is_mine,
            }

    return JsonResponse({
        'status': 'success',
        'query': q,
        'is_phone': is_phone,
        'digits': digits,
        'clean_phone': clean_10,
        'phone_in_db': phone_in_db,
        'existing_customer': existing_cust_data,
        'results': results,
    })


@csrf_exempt
@login_required
@employee_required
def whatsapp_start_new_chat(request):
    """
    Employee initiates a WhatsApp conversation with a new or unsaved phone number.
    If customer not in database, creates a new Customer assigned to this employee.
    If customer exists and is unassigned, assigns to this employee.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'POST method required.'}, status=405)

    from core.utils import (
        send_text_message,
        send_document_message,
        send_seller_onboarding_template,
        get_whatsapp_window_status,
        format_india_time,
        format_whatsapp_phone,
        DEFAULT_SELLER_GUIDE_PUBLIC_URL,
        DEFAULT_SELLER_GUIDE_PDF_FILENAME,
        DEFAULT_SELLER_GUIDE_PDF_PATH
    )
    from core.models import WhatsAppLead

    raw_phone = request.POST.get('phone', '').strip()
    customer_name = request.POST.get('name', '').strip()
    customer_type = request.POST.get('customer_type', 'buyer').strip().lower()
    initial_message = request.POST.get('initial_message', '').strip()
    attach_seller_guide = request.POST.get('attach_seller_guide') in ('true', '1', True)

    from core.services.phone_utils import normalize_indian_phone_10, is_valid_10_digit_phone, find_customer_by_phone
    short_phone = normalize_indian_phone_10(raw_phone)
    if not is_valid_10_digit_phone(short_phone):
        return JsonResponse({'status': 'error', 'message': 'Please enter a valid 10-digit mobile number (without 0 or 91).'}, status=400)

    clean_phone = format_whatsapp_phone(short_phone)

    # Search for existing customer across all phone formats
    customer = find_customer_by_phone(short_phone)

    is_new = False
    if not customer:
        is_new = True
        customer = Customer.objects.create(
            first_name=customer_name or f"Lead {short_phone[-4:]}",
            phone=short_phone,
            whatsapp_number=short_phone,
            customer_type=customer_type,
            lead_source='whatsapp',
            assigned_to=request.user,
            created_by=request.user,
        )
    else:
        if customer_name and not customer.first_name:
            customer.first_name = customer_name
        if not customer.whatsapp_number:
            customer.whatsapp_number = short_phone
        customer.save()

    target_phone = customer.whatsapp_number or customer.phone
    lead, _ = WhatsAppLead.objects.get_or_create(phone_number=format_whatsapp_phone(target_phone))
    lead.customer = customer
    lead.needs_human = True
    lead.save()

    # Check 24h window
    window_status = get_whatsapp_window_status(customer=customer, phone=target_phone)
    is_window_open = window_status['is_open']

    sent_chat = None
    if initial_message or attach_seller_guide:
        chosen_wamid = None
        attachment_path = None
        attachment_type = None

        if attach_seller_guide:
            attachment_path = DEFAULT_SELLER_GUIDE_PDF_PATH
            attachment_type = 'application/pdf'

            if is_window_open:
                # Inside 24h window: send document with caption
                doc_ok, doc_wamid, doc_err = send_document_message(
                    target_phone,
                    DEFAULT_SELLER_GUIDE_PUBLIC_URL,
                    DEFAULT_SELLER_GUIDE_PDF_FILENAME,
                    caption=initial_message,
                    return_details=True
                )
                if doc_wamid:
                    chosen_wamid = doc_wamid
                elif doc_err and ('131047' in str(doc_err) or 'Re-engagement' in str(doc_err)):
                    tmpl_ok, tmpl_wamid, _ = send_seller_onboarding_template(target_phone, return_details=True)
                    if tmpl_wamid:
                        chosen_wamid = tmpl_wamid
            else:
                # Outside 24h window: send approved template
                tmpl_ok, tmpl_wamid, _ = send_seller_onboarding_template(target_phone, return_details=True)
                if tmpl_wamid:
                    chosen_wamid = tmpl_wamid
        elif initial_message:
            txt_ok, txt_wamid, txt_err = send_text_message(target_phone, initial_message, return_details=True)
            if txt_wamid:
                chosen_wamid = txt_wamid
            elif txt_err and ('131047' in str(txt_err) or 'Re-engagement' in str(txt_err)) and 'Welcome to Apni Factory' in initial_message:
                tmpl_ok, tmpl_wamid, _ = send_seller_onboarding_template(target_phone, return_details=True)
                if tmpl_wamid:
                    chosen_wamid = tmpl_wamid
                    attachment_path = DEFAULT_SELLER_GUIDE_PDF_PATH
                    attachment_type = 'application/pdf'

        chat = WhatsAppChat.objects.create(
            customer=customer,
            message=initial_message,
            direction='outgoing',
            attachment=attachment_path,
            attachment_type=attachment_type,
            wamid=chosen_wamid,
            timestamp=timezone.now()
        )
        from zoneinfo import ZoneInfo
        ist_tz = ZoneInfo("Asia/Kolkata")
        chat_ist = chat.timestamp.astimezone(ist_tz) if timezone.is_aware(chat.timestamp) else timezone.make_aware(chat.timestamp, timezone.utc).astimezone(ist_tz)

        sent_chat = {
            'id': chat.id,
            'message': chat.message,
            'wamid': chat.wamid,
            'attachment_url': chat.attachment.url if chat.attachment else None,
            'time': chat_ist.strftime('%I:%M %p'),
            'date_str': chat_ist.strftime('%Y-%m-%d'),
            'timestamp': chat_ist.strftime('%I:%M %p'),
            'timestamp_iso': chat_ist.isoformat(),
        }

    return JsonResponse({
        'status': 'success',
        'is_new': is_new,
        'customer': {
            'id': customer.id,
            'name': f"{customer.first_name or ''} {customer.last_name or ''}".strip() or customer.company_name or customer.phone,
            'first_name': customer.first_name,
            'phone': customer.whatsapp_number or customer.phone,
            'customer_type': customer.get_customer_type_display() if hasattr(customer, 'get_customer_type_display') else customer.customer_type,
        },
        'sent_chat': sent_chat,
        'redirect_url': f"/employee/whatsapp/?customer_id={customer.id}"
    })


# =========================================================================
# FOLLOW-UP GOOGLE CALENDAR & REMINDERS (EMPLOYEE SCOPED)
# =========================================================================

@login_required
@employee_required
def followup_calendar(request):
    """Interactive personal follow-up calendar for the employee."""
    from core.models import CallLog
    today = timezone.localdate()
    
    my_followups = CallLog.objects.filter(
        Q(employee=request.user) | Q(customer__assigned_to=request.user),
        follow_up_date__isnull=False
    )
    today_count = my_followups.filter(follow_up_date__date=today).count()
    overdue_count = my_followups.filter(follow_up_date__date__lt=today).count()
    upcoming_count = my_followups.filter(follow_up_date__date__gt=today).count()
    
    context = {
        'today_followups_count': today_count,
        'overdue_count': overdue_count,
        'upcoming_count': upcoming_count,
    }
    return render(request, 'employee_portal/followup_calendar.html', context)


@login_required
@employee_required
def download_followup_ics(request, call_log_id):
    """Downloads an .ics calendar file for standard import into Google Calendar or Outlook."""
    from core.models import CallLog
    from core.calendar_helpers import generate_ics_calendar
    
    f = get_object_or_404(CallLog, id=call_log_id)
    # Check permission
    if f.employee != request.user and f.customer.assigned_to != request.user and request.user.role not in ['admin', 'manager'] and not request.user.is_superuser:
        raise Http404("Not authorized")
        
    ics_text = generate_ics_calendar(f)
    response = HttpResponse(ics_text, content_type='text/calendar; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="followup-{f.id}.ics"'
    return response


@login_required
def followup_reminders_api(request):
    """
    Active polling endpoint for the Employee Dashboard Reminder Popup:
    Checks for scheduled follow-ups:
    1. Before 30 min ('due_soon'): 0 < (follow_up_date - now) <= 30 mins
    2. At time of follow-up / Due now ('due_now'): (follow_up_date - now) <= 0 and today/active
    """
    from core.models import CallLog
    from core.calendar_helpers import get_followup_google_calendar_url
    
    now = timezone.now()
    today = timezone.localdate()
    
    # Query follow-ups for this employee scheduled for today or overdue
    followups = CallLog.objects.filter(
        Q(employee=request.user) | Q(customer__assigned_to=request.user),
        follow_up_date__isnull=False,
        follow_up_date__date__lte=today
    ).select_related('customer').order_by('follow_up_date')
    
    reminders = []
    
    for f in followups:
        f_dt = f.follow_up_date
        f_dt_local = timezone.localtime(f_dt)
        diff_sec = (f_dt - now).total_seconds()
        diff_mins = int(diff_sec // 60)
        
        urgency = None
        urgency_label = ""
        
        if 0 < diff_sec <= 1800:  # Within 30 minutes (0 to 30 min)
            urgency = 'due_soon'
            urgency_label = f"Due in {diff_mins} min ({f_dt_local.strftime('%I:%M %p')})"
        elif -28800 <= diff_sec <= 0:  # Due now or up to 8 hours overdue today
            urgency = 'due_now'
            overdue_mins = abs(diff_mins)
            if overdue_mins <= 5:
                urgency_label = f"DUE RIGHT NOW! ({f_dt_local.strftime('%I:%M %p')})"
            else:
                urgency_label = f"Overdue by {overdue_mins} min ({f_dt_local.strftime('%I:%M %p')})"
                
        if urgency:
            c = f.customer
            c_name = getattr(c, 'display_title', '') or getattr(c, 'name', '') or getattr(c, 'phone', 'Client')
            reminders.append({
                'id': f.id,
                'customer_id': c.id,
                'customer_name': c_name,
                'customer_type': 'seller' if getattr(c, 'customer_type', '') == 'seller' else 'buyer',
                'phone': getattr(c, 'phone', ''),
                'scheduled_time': f_dt_local.strftime('%I:%M %p IST'),
                'scheduled_date': f_dt_local.strftime('%d %b %Y'),
                'minutes_diff': diff_mins,
                'urgency': urgency,  # 'due_soon' or 'due_now'
                'urgency_label': urgency_label,
                'remark': f.remark or 'Scheduled Follow-up Callback',
                'google_calendar_url': get_followup_google_calendar_url(f),
                'profile_url': reverse('employee_portal:customer_detail', kwargs={'customer_id': c.id}),
                'call_url': f"tel:{c.phone}" if getattr(c, 'phone', '') else "#",
                'whatsapp_url': f"{reverse('employee_portal:whatsapp_inbox')}?customer_id={c.id}",
                'ics_url': reverse('employee_portal:download_followup_ics', kwargs={'call_log_id': f.id}),
            })
            
    reminders.sort(key=lambda x: (0 if x['urgency'] == 'due_now' else 1, x['minutes_diff']))
    
    return JsonResponse({
        'status': 'success',
        'count': len(reminders),
        'reminders': reminders,
        'server_time': timezone.localtime(now).strftime('%I:%M %p')
    })


@login_required
@employee_required
def assigned_company_list(request):
    """Show companies assigned to the logged-in CRM employee (or all if Admin/Manager)."""
    from core.models import CompanyAssignment, VerifiedGST
    from core.services.company_service import (
        fetch_companies_raw,
        fetch_company_staff_counts,
        fetch_main_categories_map,
        is_company_active,
        is_purchase_allowed,
        resolve_company_media_url,
    )
    from core.services.product_detail_service import _to_float, _to_int

    is_privileged = request.user.is_superuser or request.user.role == 'admin'
    if is_privileged:
        assignments = CompanyAssignment.objects.select_related('assigned_to').all()
    else:
        assignments = CompanyAssignment.objects.select_related('assigned_to').filter(assigned_to=request.user)

    assign_map = {a.company_id: a for a in assignments}
    assigned_ids = list(assign_map.keys())
    raw_companies = fetch_companies_raw(company_ids=assigned_ids) if assigned_ids else []

    main_cat_map = fetch_main_categories_map()
    staff_counts = fetch_company_staff_counts(assigned_ids)
    gsts = [str(c.get('gst') or '').strip().upper() for c in raw_companies if c.get('gst')]
    verified_gst_set = set(VerifiedGST.objects.filter(gst_number__in=gsts).values_list('gst_number', flat=True))

    companies = []
    for c in raw_companies:
        cid = int(c['id'])
        mid = _to_int(c.get('maincategory_id'), 0)
        gst_val = str(c.get('gst') or '').strip().upper()
        ca = assign_map.get(cid)
        companies.append({
            'id': cid,
            'name': c.get('name') or f"Company #{cid}",
            'email': c.get('email') or '-',
            'mobile': c.get('mobile') or '-',
            'logo_url': resolve_company_media_url(c.get('logo')),
            'main_category_name': main_cat_map.get(mid, f"Category #{mid}" if mid else "Not Set"),
            'gst': gst_val or '-',
            'gst_legal_name': c.get('gst_legal_name') or '',
            'gst_verified': bool(c.get('gst_verified_at')) or (gst_val in verified_gst_set),
            'city': c.get('city') or '',
            'state': c.get('state') or '',
            'minordervalue': _to_float(c.get('minordervalue'), 0.0),
            'is_active': is_company_active(c.get('status')),
            'is_purchasable': is_purchase_allowed(c.get('allow_purchase')),
            'staff_count': staff_counts.get(cid, 0),
            'crm_notes': ca.crm_notes if ca else '',
            'assigned_to': ca.assigned_to if ca else None,
        })

    return render(request, 'employee_portal/assigned_company_list.html', {
        'companies': companies,
        'is_privileged': is_privileged,
    })


@login_required
@employee_required
def assigned_company_detail(request, company_id):
    """Show full Company Profile (details, GST, Staff, Brands) for an assigned company."""
    from core.models import CompanyAssignment
    from core.services.company_service import build_enriched_company_detail, fetch_single_company_raw

    is_privileged = request.user.is_superuser or request.user.role == 'admin'
    assignment = CompanyAssignment.objects.filter(company_id=company_id).first()
    if not is_privileged and (not assignment or assignment.assigned_to_id != request.user.id):
        messages.error(request, "You do not have access to this company profile.")
        return redirect('employee_portal:assigned_company_list')

    row = fetch_single_company_raw(company_id)
    if not row:
        messages.error(request, "Company record not found.")
        return redirect('employee_portal:assigned_company_list')

    cd = build_enriched_company_detail(row)
    can_view_commission = is_privileged or request.user.role == 'manager'
    return render(request, 'employee_portal/assigned_company_detail.html', {
        'cd': cd,
        'can_view_commission': can_view_commission,
    })



