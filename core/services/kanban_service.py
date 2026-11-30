import logging
from django.db.models import Q, Count
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.contrib.auth import get_user_model
from core.models import Customer, CustomerActivityLog

User = get_user_model()

logger = logging.getLogger(__name__)

KANBAN_COLUMNS_CONFIG = [
    {
        'status': 'lead',
        'title': 'Leads',
        'badge_color': 'primary',
        'border_color': 'primary',
        'icon': 'fas fa-bullhorn',
        'page_param': 'page_lead',
    },
    {
        'status': 'prospect',
        'title': 'Prospects',
        'badge_color': 'warning',
        'border_color': 'warning',
        'icon': 'fas fa-hourglass-half',
        'page_param': 'page_prospect',
    },
    {
        'status': 'customer',
        'title': 'Buyers',
        'badge_color': 'success',
        'border_color': 'success',
        'icon': 'fas fa-check-circle',
        'page_param': 'page_customer',
    },
    {
        'status': 'inactive',
        'title': 'Inactive',
        'badge_color': 'secondary',
        'border_color': 'secondary',
        'icon': 'fas fa-user-slash',
        'page_param': 'page_inactive',
    },
    {
        'status': 'lost',
        'title': 'Lost Leads',
        'badge_color': 'danger',
        'border_color': 'danger',
        'icon': 'fas fa-times-circle',
        'page_param': 'page_lost',
    },
]

STATUS_COLOR_MAP = {col['status']: col['badge_color'] for col in KANBAN_COLUMNS_CONFIG}
STATUS_TITLE_MAP = {col['status']: col['title'] for col in KANBAN_COLUMNS_CONFIG}
DEFAULT_PAGE_SIZE = 12


def get_kanban_base_queryset(user, is_admin=False, filters=None):
    """
    Builds optimized filtered Customer queryset based on permissions and filter params.
    """
    filters = filters or {}
    
    if is_admin:
        qs = Customer.objects.all()
        # Admin can filter by assigned employee
        assigned_to = filters.get('assigned_to')
        if assigned_to:
            if assigned_to == 'unassigned':
                qs = qs.filter(assigned_to__isnull=True)
            elif str(assigned_to).isdigit():
                qs = qs.filter(assigned_to_id=int(assigned_to))
    else:
        # Employee view: strictly scoped to assigned or created by this employee
        qs = Customer.objects.filter(
            Q(assigned_to=user) | Q(created_by=user)
        ).distinct()

    # Optimized select_related to prevent N+1 queries
    qs = qs.select_related('assigned_to', 'created_by')

    # Search keyword filter (name, phone, company, email, city)
    q = filters.get('q', '').strip()
    if q:
        qs = qs.filter(
            Q(first_name__icontains=q) |
            Q(last_name__icontains=q) |
            Q(company_name__icontains=q) |
            Q(phone__icontains=q) |
            Q(whatsapp_number__icontains=q) |
            Q(email__icontains=q) |
            Q(city__icontains=q)
        )

    # Lead source filter
    lead_source = filters.get('lead_source', '').strip()
    if lead_source and lead_source != 'all':
        qs = qs.filter(lead_source__iexact=lead_source)

    # Order by recently updated or created first
    return qs.order_by('-updated_at', '-id')


def get_kanban_column_page(base_qs, status, page_number=1, page_size=DEFAULT_PAGE_SIZE):
    """
    Returns (page_obj, paginator, total_count) for a specific Kanban column status.
    """
    status_qs = base_qs.filter(status=status)
    total_count = status_qs.count()
    paginator = Paginator(status_qs, page_size)

    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        # If page is out of range, deliver last page of results
        page_obj = paginator.page(max(1, paginator.num_pages))

    return page_obj, paginator, total_count


def get_kanban_board_data(user, is_admin=False, request_get=None):
    """
    Assembles complete data structure for initial Lead Kanban board rendering.
    Executes a single aggregated query for all status counts.
    """
    request_get = request_get or {}
    filters = {
        'q': request_get.get('q', ''),
        'assigned_to': request_get.get('assigned_to', ''),
        'lead_source': request_get.get('lead_source', ''),
    }

    base_qs = get_kanban_base_queryset(user, is_admin=is_admin, filters=filters)

    # Single aggregated query for exact status counts across all 5 columns
    counts_map = dict(
        base_qs.values('status').annotate(total=Count('id')).values_list('status', 'total')
    )

    columns = []
    grand_total = 0

    for col in KANBAN_COLUMNS_CONFIG:
        status_key = col['status']
        page_param_name = col['page_param']
        page_num = request_get.get(page_param_name, 1)

        page_obj, paginator, total_count = get_kanban_column_page(
            base_qs, status_key, page_number=page_num, page_size=DEFAULT_PAGE_SIZE
        )

        grand_total += total_count
        columns.append({
            'status': status_key,
            'title': col['title'],
            'badge_color': col['badge_color'],
            'border_color': col['border_color'],
            'icon': col['icon'],
            'page_param': page_param_name,
            'page_obj': page_obj,
            'paginator': paginator,
            'total_count': total_count,
        })

    # Available employees for Admin filter dropdown
    employees = []
    if is_admin:
        employees = User.objects.filter(is_active=True).exclude(is_superuser=True).order_by('first_name', 'username')

    # Available lead sources
    lead_sources = Customer.objects.values_list('lead_source', flat=True).exclude(lead_source__isnull=True).exclude(lead_source='').distinct()

    return {
        'columns': columns,
        'grand_total': grand_total,
        'filters': filters,
        'employees': employees,
        'lead_sources': sorted(list(set(s.lower() for s in lead_sources if s))),
        'is_employee': not is_admin,
    }


def transfer_lead_stage(customer_id, new_status, user, is_admin=False):
    """
    Safely transitions customer lead to a new Kanban stage, logs activity,
    and returns a structured JSON payload for instantaneous UI updates.
    """
    valid_statuses = dict(Customer.STATUS_CHOICES)
    if new_status not in valid_statuses:
        return {'status': 'error', 'message': f"Invalid status: '{new_status}'."}

    try:
        if is_admin:
            customer = Customer.objects.get(id=customer_id)
        else:
            # Employee must be assigned or creator
            customer = Customer.objects.filter(
                Q(id=customer_id) & (Q(assigned_to=user) | Q(created_by=user))
            ).first()
            if not customer:
                return {'status': 'error', 'message': 'Permission denied: Lead is not assigned to you.'}

        old_status = customer.status
        old_status_display = customer.get_status_display()
        
        if old_status != new_status:
            customer.status = new_status
            customer.save(update_fields=['status', 'updated_at'])

            CustomerActivityLog.objects.create(
                customer=customer,
                employee=user,
                action="Status Updated (Kanban)",
                description=f"Stage transitioned from {old_status_display} to {valid_statuses[new_status]} via Kanban board."
            )

        new_status_display = valid_statuses[new_status]
        badge_color = STATUS_COLOR_MAP.get(new_status, 'primary')

        return {
            'status': 'success',
            'customer_id': customer.id,
            'customer_name': f"{customer.first_name} {customer.last_name}".strip() or customer.company_name or f"Lead #{customer.id}",
            'old_status': old_status,
            'new_status': new_status,
            'new_status_display': new_status_display,
            'badge_color': badge_color,
            'message': f"Successfully transferred to {new_status_display}.",
        }
    except Customer.DoesNotExist:
        return {'status': 'error', 'message': f"Customer #{customer_id} not found."}
    except Exception as e:
        logger.error(f"Error transferring customer #{customer_id} to status '{new_status}': {e}")
        return {'status': 'error', 'message': str(e)}
