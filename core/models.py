import uuid
from django.db import models
from django.conf import settings
from django.contrib.auth import get_user_model

User = get_user_model()


from django.db import models
from authentication.models import User

from django.utils import timezone

# --- 1. CUSTOMER MODEL ---
class Customer(models.Model):
    LEAD_SOURCE_CHOICES = (
        ('website', 'Website'),
        ('whatsapp', 'WhatsApp'),
        ('call', 'Call'),
        ('manual', 'Manual Entry'),
        ('facebook', 'Facebook'),
        ('instagram', 'Instagram'),
    )

    STATUS_CHOICES = (
        ('lead', 'Lead'),
        ('prospect', 'Prospect'),
        ('customer', 'Customer'),
        ('inactive', 'Inactive'),
        ('lost', 'Lost'),
    )

    # Basic Details
    first_name = models.CharField(max_length=100, blank=True, null=True, default="")
    last_name = models.CharField(max_length=100, blank=True, null=True, default="")
    email = models.EmailField(blank=True, null=True)
    phone = models.CharField(max_length=20, unique=True)
    whatsapp_number = models.CharField(max_length=20, blank=True, null=True)

    # Business Details (Added for GST Sync)
    company_name = models.CharField(max_length=200, blank=True, null=True, default="")
    gst_number = models.CharField(max_length=20, blank=True, null=True)
    is_gst_verified = models.BooleanField(default=False, help_text="True if verified via WhatsApp or Manually by Employee")
    # Address (Optional / Non-mandatory)
    address = models.TextField(blank=True, null=True, default="")
    city = models.CharField(max_length=100, blank=True, null=True, default="")
    state = models.CharField(max_length=100, blank=True, null=True, default="")
    pincode = models.CharField(max_length=10, blank=True, null=True, default="")
    country = models.CharField(max_length=100, blank=True, null=True, default="India")

    CUSTOMER_TYPE_CHOICES = (
        ('buyer', 'Buyer / Contractor'),
        ('seller', 'Customer / Seller / Vendor'),
    )

    # CRM Fields
    customer_type = models.CharField(max_length=20, choices=CUSTOMER_TYPE_CHOICES, default='buyer', db_index=True)
    lead_source = models.CharField(max_length=20, choices=LEAD_SOURCE_CHOICES, default='manual')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='lead')
    assigned_to = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_customers"
    )
    notes = models.TextField(blank=True, null=True, default="")

    # Metadata
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="created_customers"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def clean_last_name(self):
        if not self.last_name or str(self.last_name).strip().lower() in ('none', 'null', 'undefined', '-', '--'):
            return ""
        return self.last_name.strip()

    def clean_first_name(self):
        if not self.first_name or str(self.first_name).strip().lower() in ('none', 'null', 'undefined', '-', '--'):
            return ""
        return self.first_name.strip()

    def clean_company_name(self):
        if not self.company_name or str(self.company_name).strip().lower() in ('none', 'null', 'undefined', '-', '--'):
            return ""
        return self.company_name.strip()

    @property
    def full_name(self):
        fn = self.clean_first_name()
        ln = self.clean_last_name()
        if fn and ln:
            return f"{fn} {ln}"
        return fn or ln or ""

    @property
    def display_title(self):
        """
        For Sellers: primary title is Company Name. If company name is missing, fall back to full name.
        For Buyers: primary title is Buyer full name. If missing, fall back to company name.
        """
        cn = self.clean_company_name()
        fn = self.full_name
        if self.customer_type == 'seller':
            return cn or fn or "Unnamed Seller"
        return fn or cn or "Unnamed Buyer"

    @property
    def display_subtitle(self):
        """
        Secondary line in table.
        For Sellers: show Contact Person name if available and not identical to company name.
        For Buyers: show Company name if available and not identical to buyer name.
        """
        cn = self.clean_company_name()
        fn = self.full_name
        if self.customer_type == 'seller':
            if fn and fn.lower() != cn.lower():
                return fn
            return ""
        if cn and cn.lower() != fn.lower():
            return cn
        return ""

    def save(self, *args, **kwargs):
        from core.services.phone_utils import normalize_indian_phone_10

        if self.last_name and str(self.last_name).strip().lower() in ('none', 'null', 'undefined', '-', '--'):
            self.last_name = ""
        if self.first_name and str(self.first_name).strip().lower() in ('none', 'null', 'undefined', '-', '--'):
            self.first_name = ""
        if self.company_name and str(self.company_name).strip().lower() in ('none', 'null', 'undefined', '-', '--'):
            self.company_name = ""

        if self.phone:
            norm_phone = normalize_indian_phone_10(self.phone)
            if norm_phone:
                self.phone = norm_phone
        if self.whatsapp_number:
            norm_wa = normalize_indian_phone_10(self.whatsapp_number)
            if norm_wa:
                self.whatsapp_number = norm_wa

        super().save(*args, **kwargs)

    def __str__(self):
        name = self.display_title or "Customer"
        return f"{name} - {self.phone}"

# --- 2. WHATSAPP BOT STATE ---
class WhatsAppLead(models.Model):
    # Link to the Core Customer Record
    customer = models.OneToOneField(Customer, on_delete=models.CASCADE, related_name='whatsapp_state', null=True, blank=True)
    
    USER_TYPE_CHOICES = (
        ('seller', 'Seller'),
        ('buyer', 'Buyer'),
        ('enquiry', 'General Enquiry'),
        ('unknown', 'Unknown'),
    )
    
    GST_STATUS_CHOICES = (
        ('none', 'Not Checked'),
        ('pending', 'Pending Input'),
        ('verified', 'Verified'),
        ('failed', 'Verification Failed'),
        ('no_gst', 'User has no GST'),
    )
    
    BUSINESS_TYPE_CHOICES = (
        ('manufacturer', 'Manufacturer'),
        ('brand_owner', 'Brand Owner'),
        ('distributor', 'Distributor'),
        ('wholesaler', 'Wholesaler'),
        ('retailer', 'Retailer'),
        ('others', 'Others'),
    )

    phone_number = models.CharField(max_length=20, unique=True, db_index=True)
    
    # State Management
    user_type = models.CharField(max_length=20, choices=USER_TYPE_CHOICES, default='unknown')
    business_type = models.CharField(max_length=50, choices=BUSINESS_TYPE_CHOICES, blank=True, null=True)
    gst_status = models.CharField(max_length=20, choices=GST_STATUS_CHOICES, default='none')
    
    # The "Cursor"
    conversation_stage = models.CharField(max_length=50, default='W-001')
    
    needs_human = models.BooleanField(default=False)
    last_message_time = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Bot State: {self.phone_number}"

# --- 3. CHAT HISTORY ---
class WhatsAppChat(models.Model):
    DIRECTION_CHOICES = (
        ('incoming', 'Incoming'),
        ('outgoing', 'Outgoing'),
    )
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='whatsapp_chats')
    message = models.TextField(blank=True, null=True) # Making this optional if it's only a file
    direction = models.CharField(max_length=10, choices=DIRECTION_CHOICES)
    attachment = models.FileField(upload_to='whatsapp_attachments/', blank=True, null=True)
    attachment_type = models.CharField(max_length=50, blank=True, null=True)
    wamid = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    is_read = models.BooleanField(default=False, db_index=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.direction}: {self.message[:20]}"

class ScheduledAppointment(models.Model):
    TIME_SLOT_CHOICES = (
        ('Morning', 'Morning (10 AM - 12 PM)'),
        ('Afternoon', 'Afternoon (12 PM - 4 PM)'),
        ('Evening', 'Evening (4 PM - 7 PM)'),
    )
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='appointments', null=True, blank=True)
    whatsapp_lead = models.ForeignKey(WhatsAppLead, on_delete=models.CASCADE, related_name='appointments', null=True, blank=True)
    time_slot = models.CharField(max_length=20, choices=TIME_SLOT_CHOICES)
    status = models.CharField(max_length=20, default='Pending') # Pending, Completed, Cancelled
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.customer or self.whatsapp_lead} - {self.time_slot} ({self.status})"

# --- 4. PREFERENCES ---
class CustomerPreference(models.Model):
    customer = models.OneToOneField(Customer, on_delete=models.CASCADE)
    preferred_language = models.CharField(max_length=50, default='English')
    preferred_contact_method = models.CharField(max_length=50, default='call')
    marketing_email_opt_in = models.BooleanField(default=True)
    marketing_sms_opt_in = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

class VerifiedGST(models.Model):
    gst_number = models.CharField(max_length=20, unique=True)
    verified_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.gst_number


class Order(models.Model):
    ORDER_STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('confirmed', 'Confirmed'),
        ('shipped', 'Shipped'),
        ('delivered', 'Delivered'),
        ('cancelled', 'Cancelled'),
        ('returned', 'Returned'),
    )

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='orders')
    
    # Mapping to Hostinger Data
    hostinger_order_id = models.IntegerField(null=True, blank=True, db_index=True)
    order_number = models.CharField(max_length=50, unique=True) # Maps to Hostinger orderno
    
    status = models.CharField(max_length=20, choices=ORDER_STATUS_CHOICES, default='pending')

    # Financials (Synced from Hostinger)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    net_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    
    payment_mode = models.CharField(max_length=50, blank=True)
    payment_status = models.CharField(max_length=20, default='pending')

    # Logistics / Tracking (From Hostinger OrderTracks)
    transporter_name = models.CharField(max_length=255, blank=True, null=True)
    lr_number = models.CharField(max_length=100, blank=True, null=True)
    tracking_msg = models.TextField(blank=True, null=True)
    invoice_number = models.CharField(max_length=100, blank=True, null=True)

    # CRM Fields
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_orders')
    crm_notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.order_number


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items')
    
    # Sync from Hostinger Orderdetail
    hostinger_product_id = models.IntegerField(null=True, blank=True)
    product_name = models.CharField(max_length=255)
    hsn_code = models.CharField(max_length=20, blank=True, null=True)
    attribute = models.TextField(blank=True, null=True)
    
    quantity = models.PositiveIntegerField()
    price = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.product_name} ({self.quantity})"


class OrderStatusHistory(models.Model):
    """Tracks status changes for CRM visibility (from Hostinger OrderStatus)"""
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='status_history')
    status = models.CharField(max_length=100)
    message = models.TextField(blank=True)
    
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.order.order_number} - {self.status}"


# --- 5. APP DATA CRM SYNC ---
class CompanyAssignment(models.Model):
    """Allows assigning Application Companies to CRM Team Members"""
    company_id = models.IntegerField(unique=True, help_text="ID from App Database (hostinger_data.Companies)")
    company_name = models.CharField(max_length=255)
    
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_companies')
    crm_notes = models.TextField(blank=True)
    
    last_sync = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.company_name


class TicketInternalNote(models.Model):
    """Allows CRM team to add internal notes to Support Tickets"""
    ticket_id = models.IntegerField(help_text="ID from App Database (hostinger_data.Tickets)")
    note = models.TextField()
    
    created_by = models.ForeignKey(User, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Note on Ticket #{self.ticket_id} by {self.created_by}"


# --- 6. ATTENDANCE SYSTEM ---
class Attendance(models.Model):
    STATUS_PRESENT = 'present'
    STATUS_HALF_DAY = 'half_day'
    STATUS_ABSENT = 'absent'
    STATUS_ON_LEAVE = 'on_leave'
    STATUS_HOLIDAY = 'holiday'
    STATUS_CHOICES = (
        ('present', 'Present'),
        ('half_day', 'Half Day'),
        ('absent', 'Absent'),
        ('on_leave', 'On Leave'),
        ('holiday', 'Holiday'),
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='attendances')
    date = models.DateField(auto_now_add=True)
    punch_in = models.DateTimeField(null=True, blank=True)
    punch_out = models.DateTimeField(null=True, blank=True)

    # Daily status label (computed/set at punch-out or by admin)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='present')

    # Track working status
    is_punched_in = models.BooleanField(default=False)
    on_break = models.BooleanField(default=False)

    # Audit trail & Accuracy
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.TextField(blank=True, null=True)
    is_late = models.BooleanField(default=False)

    # Live Location Tracking
    current_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    current_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    last_location_update = models.DateTimeField(null=True, blank=True)

    # Totals
    total_working_hours = models.DurationField(null=True, blank=True)
    total_break_duration = models.DurationField(null=True, blank=True)

    # --- Early Punch-Out Approval Workflow ---
    # Employee submits reason; admin approves/rejects before punch-out is finalised.
    early_out_reason = models.TextField(blank=True, null=True,
        help_text="Reason submitted by employee for early punch-out.")
    early_out_requested_at = models.DateTimeField(null=True, blank=True)
    early_out_approval_status = models.CharField(
        max_length=20,
        choices=(
            ('none', 'Not Requested'),
            ('pending', 'Pending Approval'),
            ('approved', 'Approved'),
            ('rejected', 'Rejected'),
        ),
        default='none'
    )
    early_out_approved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='approved_early_outs'
    )
    early_out_rejection_reason = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Attendances"
        ordering = ['-date', '-punch_in']

    def get_worked_seconds(self):
        """Return total worked seconds so far (excludes breaks)."""
        if not self.punch_in:
            return 0
        end = self.punch_out or timezone.now()
        total = (end - self.punch_in).total_seconds()
        break_secs = sum(
            b.duration.total_seconds() for b in self.breaks.all() if b.duration
        )
        return max(0, total - break_secs)

    def __str__(self):
        return f"{self.user.username} - {self.date}"


class MissedPunchOutRecord(models.Model):
    """Created when an employee submits a reason for a missed punch-out on the previous day."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='missed_punchouts')
    missed_date = models.DateField(help_text="The date on which punch-out was missed.")
    reported_exit_time = models.TimeField(help_text="Exit time reported by the employee.")
    reason = models.TextField()
    submitted_at = models.DateTimeField(auto_now_add=True)
    is_reviewed = models.BooleanField(default=False,
        help_text="Admin has acknowledged this record.")
    reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_missed_punchouts'
    )

    class Meta:
        ordering = ['-missed_date']
        verbose_name = "Missed Punch-Out Record"
        verbose_name_plural = "Missed Punch-Out Records"

    def __str__(self):
        return f"{self.user.username} missed punch-out on {self.missed_date}"


class Break(models.Model):
    BREAK_TYPES = (
        ('short_break', 'Short Break'),
        ('lunch', 'Lunch'),
        ('meeting', 'Meeting'),
        ('eod', 'EOD'),
    )
    attendance = models.ForeignKey(Attendance, on_delete=models.CASCADE, related_name='breaks')
    break_start = models.DateTimeField(auto_now_add=True)
    break_end = models.DateTimeField(null=True, blank=True)
    duration = models.DurationField(null=True, blank=True)
    break_type = models.CharField(max_length=20, choices=BREAK_TYPES, default='short_break')

    def __str__(self):
        return f"Break for {self.attendance.user.username} on {self.attendance.date}"


class CallLog(models.Model):
    CALL_STATUS_CHOICES = (
        ('connected', 'Connected'),
        ('not_connected', 'Not Connected'),
        ('busy', 'Busy'),
        ('no_answer', 'No Answer'),
        ('follow_up', 'Follow Up Required'),
    )

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='call_logs')
    employee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    
    call_status = models.CharField(max_length=20, choices=CALL_STATUS_CHOICES)
    remark = models.TextField()
    follow_up_date = models.DateTimeField(blank=True, null=True)

    call_duration = models.PositiveIntegerField(help_text="Duration in seconds", blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Call - {self.customer.phone}"



# class WhatsAppChat(models.Model):
#     MESSAGE_TYPE_CHOICES = (
#         ('sent', 'Sent'),
#         ('received', 'Received'),
#     )

#     customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='whatsapp_chats')
#     employee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)

#     message_type = models.CharField(max_length=10, choices=MESSAGE_TYPE_CHOICES)
#     message = models.TextField()
#     media_url = models.URLField(blank=True, null=True)

#     whatsapp_message_id = models.CharField(max_length=255, blank=True, null=True)
#     timestamp = models.DateTimeField()

#     synced_at = models.DateTimeField(auto_now_add=True)

#     def __str__(self):
#         return f"WhatsApp - {self.customer.phone}"


class CustomerActivityLog(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='activities')
    employee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)

    action = models.CharField(max_length=255)
    description = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.action

# --- 5. INVOICE SYSTEM ---
class Invoice(models.Model):
    PAYMENT_STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('paid', 'Paid'),
        ('cancelled', 'Cancelled'),
    )

    SUPPLY_TYPE_CHOICES = (
        ('B2B', 'B2B'),
        ('B2C', 'B2C'),
    )

    invoice_no = models.CharField(max_length=50, unique=True)
    invoice_date = models.DateField(auto_now_add=True)
    
    # Relationships
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='invoices', null=True, blank=True)
    hostinger_user_id = models.IntegerField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='generated_invoices')

    # Client details at time of invoice (for history)
    client_name = models.CharField(max_length=255)
    client_gstin = models.CharField(max_length=15, blank=True, null=True)
    client_state_code = models.CharField(max_length=2)
    place_of_supply = models.CharField(max_length=100)
    
    supply_type = models.CharField(max_length=10, choices=SUPPLY_TYPE_CHOICES, default='B2B')
    reverse_charge = models.BooleanField(default=False)
    
    # Financials
    taxable_value = models.DecimalField(max_digits=12, decimal_places=2)
    gst_total = models.DecimalField(max_digits=12, decimal_places=2)
    cgst = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    sgst = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    igst = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    
    payment_mode = models.CharField(max_length=50, blank=True, null=True)
    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default='pending')
    
    is_finalized = models.BooleanField(default=False)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.invoice_no

class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='items')
    description = models.TextField()
    sac_code = models.CharField(max_length=10, default="998361")
    taxable_value = models.DecimalField(max_digits=12, decimal_places=2)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=18.00)
    cgst = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    sgst = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    igst = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)

    def __str__(self):
        return f"{self.invoice.invoice_no} - {self.description[:30]}"

# --- 6. CRM TRANSACTIONS ---
class Transaction(models.Model):
    TRANSACTION_TYPE_CHOICES = (
        ('credit', 'Credit (Income)'),
        ('debit', 'Debit (Expense)'),
    )
    
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='transactions')
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name='transactions')
    
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_TYPE_CHOICES)
    payment_method = models.CharField(max_length=50, help_text="UPI, Cheque, Bank Transfer, etc.")
    transaction_id = models.CharField(max_length=100, unique=True, blank=True, null=True)
    
    remark = models.TextField(blank=True)
    transaction_date = models.DateTimeField(default=timezone.now)
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return f"{self.transaction_type.upper()} - {self.amount} ({self.customer.first_name})"


# # --- Preferences Model ---
# class CustomerPreference(models.Model):
#     customer = models.OneToOneField(Customer, on_delete=models.CASCADE)
#     preferred_language = models.CharField(max_length=50, default='English')
#     preferred_contact_method = models.CharField(max_length=50, default='call')
#     marketing_email_opt_in = models.BooleanField(default=True)
#     marketing_sms_opt_in = models.BooleanField(default=True)
#     created_at = models.DateTimeField(auto_now_add=True)
#     updated_at = models.DateTimeField(auto_now=True)


class LeaveRequest(models.Model):
    LEAVE_TYPE_CHOICES = (
        ('casual', 'Casual Leave'),
        ('sick', 'Sick Leave'),
        ('earned', 'Earned Leave'),
        ('half_day', 'Half Day'),
    )

    STATUS_CHOICES = (
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    )

    employee = models.ForeignKey(User, on_delete=models.CASCADE, related_name='leave_requests')
    leave_type = models.CharField(max_length=20, choices=LEAVE_TYPE_CHOICES, default='casual')

    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.TextField()

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_leaves')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.employee.username} - {self.get_leave_type_display()} ({self.start_date} to {self.end_date})"

    @property
    def is_half_day(self):
        return self.leave_type == 'half_day'


class Holiday(models.Model):
    HOLIDAY_TYPES = (
        ('public', 'Public Holiday'),
        ('national', 'National Holiday'),
        ('company', 'Company Holiday'),
        ('festival', 'Festival'),
    )

    name = models.CharField(max_length=150, help_text="Holiday Name / Occasion")
    date = models.DateField(unique=True, help_text="Date of the holiday")
    holiday_type = models.CharField(max_length=20, choices=HOLIDAY_TYPES, default='public')
    description = models.TextField(blank=True, null=True, help_text="Optional holiday details or notes")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_holidays')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date']
        verbose_name = 'Holiday'
        verbose_name_plural = 'Holidays'

    def __str__(self):
        return f"{self.name} ({self.date})"


class EmployeeProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='employee_profile')
    
    # Photo & Personal Details
    photo = models.ImageField(upload_to='photos/', blank=True, null=True)
    dob = models.DateField(blank=True, null=True)
    gender = models.CharField(max_length=20, blank=True, null=True)
    marital_status = models.CharField(max_length=20, blank=True, null=True)
    blood_group = models.CharField(max_length=10, blank=True, null=True)
    permanent_address = models.TextField(blank=True, null=True)
    current_address = models.TextField(blank=True, null=True)
    emergency_contact_name = models.CharField(max_length=100, blank=True, null=True)
    emergency_contact_phone = models.CharField(max_length=20, blank=True, null=True)
    
    # Education Details
    qualification = models.CharField(max_length=100, blank=True, null=True)
    institution = models.CharField(max_length=100, blank=True, null=True)
    passing_year = models.CharField(max_length=10, blank=True, null=True)
    
    # Experience Details
    previous_company = models.CharField(max_length=100, blank=True, null=True)
    previous_designation = models.CharField(max_length=100, blank=True, null=True)
    experience_duration = models.CharField(max_length=50, blank=True, null=True)
    
    # Documents
    aadhar_number = models.CharField(max_length=20, blank=True, null=True)
    pan_number = models.CharField(max_length=20, blank=True, null=True)
    aadhar_file = models.FileField(upload_to='documents/', blank=True, null=True)
    pan_file = models.FileField(upload_to='documents/', blank=True, null=True)
    resume = models.FileField(upload_to='documents/', blank=True, null=True)
    other_document = models.FileField(upload_to='documents/', blank=True, null=True)
    
    # Family Members (Stored as list of dicts e.g. [{'name': 'John', 'relation': 'Father', 'age': 55}])
    family_members_json = models.JSONField(default=list, blank=True)
    
    # Salary & Payslip
    salary = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    previous_month_salary_slip = models.FileField(upload_to='salary_slips/', blank=True, null=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Profile of {self.user.username}"


# --- 13. HRMS LOGIN APPROVALS ---

class ApprovedIPAddress(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='approved_ips')
    ip_address = models.GenericIPAddressField()
    approved_at = models.DateTimeField(auto_now_add=True)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='ip_approvals')

    class Meta:
        unique_together = ('user', 'ip_address')

    def __str__(self):
        return f"{self.user.username} - {self.ip_address}"

class LoginApprovalRequest(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='login_requests')
    ip_address = models.GenericIPAddressField()
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_logins')

    def __str__(self):
        return f"{self.user.username} from {self.ip_address} - {self.status}"


class LeadReassignmentRequest(models.Model):
    """
    Tracks lead reassignment requests submitted by employees when discovering duplicate/unassigned leads
    or requesting client portfolio transfers for Admin approval.
    """
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    )
    customer = models.ForeignKey('Customer', on_delete=models.CASCADE, related_name='reassignment_requests')
    requested_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reassignment_requests_made')
    current_assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reassignment_requests_received')
    reason = models.TextField(blank=True, default="", help_text="Reason for reassignment request")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True)
    admin_notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_reassignments')

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Lead Reassignment Request"
        verbose_name_plural = "Lead Reassignment Requests"

    def __str__(self):
        party = self.customer.company_name or f"{self.customer.first_name} {self.customer.last_name}".strip() or self.customer.phone
        return f"Reassignment: {party} -> {self.requested_by.username} ({self.status})"



# Add this to your models.py

from django.db import models


class WhatsAppMessageStatus(models.Model):
    wamid = models.CharField(max_length=255, db_index=True)          # message id, e.g. wamid.HBgM...
    recipient_id = models.CharField(max_length=20, db_index=True)     # wa_id, e.g. 919589292377
    status = models.CharField(max_length=20)                          # sent / delivered / read / failed
    error_code = models.CharField(max_length=20, blank=True, null=True)
    error_title = models.CharField(max_length=255, blank=True, null=True)
    error_message = models.TextField(blank=True, null=True)
    conversation_category = models.CharField(max_length=50, blank=True, null=True)  # marketing/utility/etc
    pricing_billable = models.BooleanField(default=False)
    raw_payload = models.JSONField(blank=True, null=True)
    timestamp = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["recipient_id", "status"]),
            models.Index(fields=["wamid"]),
        ]

    def __str__(self):
        return f"{self.recipient_id} -> {self.status}"


# --- EMPLOYEE ONBOARDING SYSTEM ---

class CandidateOnboarding(models.Model):
    """Created by admin to invite a candidate to fill onboarding documentation."""

    EXPERIENCE_CHOICES = (
        ('fresher', 'Fresher'),
        ('experienced', 'Experienced'),
    )

    STATUS_CHOICES = (
        ('pending', 'Pending (Link Sent)'),
        ('submitted', 'Submitted'),
        ('user_created', 'User Account Created'),
    )

    # Basic candidate info filled by admin
    candidate_name = models.CharField(max_length=200)
    mobile = models.CharField(max_length=15)
    email = models.EmailField()
    experience_type = models.CharField(max_length=20, choices=EXPERIENCE_CHOICES, default='fresher')
    total_experience = models.CharField(max_length=50, blank=True, help_text="e.g. 2 years 3 months")
    reference_name = models.CharField(max_length=200, blank=True)
    reporting_manager = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='managed_candidates'
    )
    position_applied = models.CharField(max_length=200, blank=True)
    department = models.CharField(max_length=100, blank=True)

    # System fields
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True,
        related_name='created_onboardings'
    )
    created_user = models.OneToOneField(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='onboarding_source'
    )
    link_sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Candidate Onboarding"
        verbose_name_plural = "Candidate Onboardings"

    def __str__(self):
        return f"{self.candidate_name} ({self.email}) - {self.get_status_display()}"

    def get_public_link(self):
        from django.urls import reverse
        return reverse('onboarding_public_form', kwargs={'token': self.token})


class OnboardingSubmission(models.Model):
    """Filled by the candidate via the emailed link. No login required."""

    candidate = models.OneToOneField(
        CandidateOnboarding, on_delete=models.CASCADE, related_name='submission'
    )

    # Personal Information
    full_name = models.CharField(max_length=200)
    dob = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=20, blank=True)
    marital_status = models.CharField(max_length=30, blank=True)
    blood_group = models.CharField(max_length=10, blank=True)
    personal_email = models.EmailField(blank=True)
    personal_mobile = models.CharField(max_length=15, blank=True)

    # Address
    permanent_address = models.TextField(blank=True)
    permanent_city = models.CharField(max_length=100, blank=True)
    permanent_state = models.CharField(max_length=100, blank=True)
    permanent_pincode = models.CharField(max_length=10, blank=True)
    current_address = models.TextField(blank=True)
    current_city = models.CharField(max_length=100, blank=True)
    current_state = models.CharField(max_length=100, blank=True)
    current_pincode = models.CharField(max_length=10, blank=True)

    # Emergency Contact
    emergency_contact_name = models.CharField(max_length=200, blank=True)
    emergency_contact_phone = models.CharField(max_length=15, blank=True)
    emergency_contact_relation = models.CharField(max_length=50, blank=True)

    # Education
    qualification = models.CharField(max_length=100, blank=True)
    institution = models.CharField(max_length=200, blank=True)
    passing_year = models.CharField(max_length=10, blank=True)
    specialization = models.CharField(max_length=100, blank=True)
    percentage_cgpa = models.CharField(max_length=20, blank=True)

    # Work Experience (if experienced)
    previous_company = models.CharField(max_length=200, blank=True)
    previous_designation = models.CharField(max_length=100, blank=True)
    previous_salary = models.CharField(max_length=50, blank=True)
    previous_experience_duration = models.CharField(max_length=50, blank=True)
    reason_for_leaving = models.TextField(blank=True)

    # Identity Documents
    aadhar_number = models.CharField(max_length=20, blank=True)
    pan_number = models.CharField(max_length=20, blank=True)
    aadhar_file = models.FileField(upload_to='onboarding/documents/', blank=True, null=True)
    pan_file = models.FileField(upload_to='onboarding/documents/', blank=True, null=True)
    resume = models.FileField(upload_to='onboarding/documents/', blank=True, null=True)
    passport_photo = models.ImageField(upload_to='onboarding/photos/', blank=True, null=True)
    educational_certificate = models.FileField(upload_to='onboarding/documents/', blank=True, null=True)
    experience_letter = models.FileField(upload_to='onboarding/documents/', blank=True, null=True)
    other_document = models.FileField(upload_to='onboarding/documents/', blank=True, null=True)

    # Bank Details
    bank_name = models.CharField(max_length=100, blank=True)
    account_holder_name = models.CharField(max_length=200, blank=True)
    account_number = models.CharField(max_length=30, blank=True)
    ifsc_code = models.CharField(max_length=20, blank=True)
    account_type = models.CharField(max_length=20, blank=True, help_text="Savings / Current")

    # Declaration
    declaration_accepted = models.BooleanField(default=False)
    declaration_accepted_at = models.DateTimeField(null=True, blank=True)

    # Meta
    submitted_at = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(blank=True, null=True)

    class Meta:
        verbose_name = "Onboarding Submission"
        verbose_name_plural = "Onboarding Submissions"

    def __str__(self):
        return f"Submission: {self.candidate.candidate_name}"


# --- 13. SELLER ONBOARDING & CATALOGUE TRACKER ---
class SellerOnboardingTracker(models.Model):
    """
    Tracks the two-track lifecycle status and welcome communications for external
    sellers registered in the Hostinger application database.
    """
    ONBOARDING_STATUS_CHOICES = (
        ('registered', 'Registered'),
        ('documents_verified', 'Documents Verified'),
        ('approved', 'Approved'),
        ('onboarded', 'Onboarded'),
    )

    CATALOGUE_STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('data_collection', 'Data Collection'),
        ('data_entry', 'Data Entry'),
        ('seller_confirmation', 'Seller Confirmation'),
        ('live', 'Live'),
    )

    hostinger_user_id = models.IntegerField(unique=True, db_index=True, help_text="Hostinger User ID (users.id)")
    
    # Track 1: Seller Onboarding
    onboarding_status = models.CharField(
        max_length=30,
        choices=ONBOARDING_STATUS_CHOICES,
        default='registered',
        db_index=True,
        help_text="Seller onboarding lifecycle status"
    )

    # Track 2: Catalogue Lifecycle
    catalogue_status = models.CharField(
        max_length=30,
        choices=CATALOGUE_STATUS_CHOICES,
        default='pending',
        db_index=True,
        help_text="Catalogue onboarding lifecycle status"
    )

    # Communication tracking
    welcome_whatsapp_sent = models.BooleanField(default=False)
    welcome_whatsapp_sent_at = models.DateTimeField(null=True, blank=True)
    welcome_whatsapp_error = models.TextField(blank=True, null=True)

    welcome_email_sent = models.BooleanField(default=False)
    welcome_email_sent_at = models.DateTimeField(null=True, blank=True)
    welcome_email_error = models.TextField(blank=True, null=True)

    # Management
    assigned_to = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="managed_sellers"
    )
    notes = models.TextField(blank=True, null=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Seller Onboarding Tracker"
        verbose_name_plural = "Seller Onboarding Trackers"
        ordering = ['-updated_at']

    def __str__(self):
        return f"Seller #{self.hostinger_user_id} [Onboarding: {self.get_onboarding_status_display()} | Catalogue: {self.get_catalogue_status_display()}]"


# --- 16. WHATSAPP QUICK REPLIES & KEYWORD TEMPLATES ---

class WhatsAppQuickReply(models.Model):
    """
    Keyword-triggered quick reply templates for WhatsApp messaging.
    Supports text, single/multiple images, documents/PDFs, and videos.
    """
    CONTENT_TYPE_CHOICES = (
        ('text', 'Text Only'),
        ('image', 'Image + Text'),
        ('multiple_images', 'Multiple Images + Text'),
        ('document', 'Document + Text'),
        ('video', 'Video + Text'),
    )

    title = models.CharField(max_length=150, help_text="Template title e.g. 'Seller Onboarding Welcome'")
    keyword = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Trigger shortcut without spaces e.g. 'seller', 'catalog', 'bank' (type /keyword in chat)"
    )
    content_type = models.CharField(max_length=20, choices=CONTENT_TYPE_CHOICES, default='text')
    message = models.TextField(
        blank=True,
        default="",
        help_text="Formatted message/caption. Supports *bold*, _italic_, ~strike~, code, and placeholders: {{customer_name}}, {{company_name}}, {{phone}}, {{city}}"
    )
    meta_template_names = models.TextField(blank=True, default='', help_text='Comma-separated list of approved Meta Template names to send along with this quick reply.')
    meta_template_header_media_url = models.CharField(max_length=500, blank=True, default='', help_text='Direct public URL or image/document link for the Meta Template header.')
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='quick_replies_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['keyword']
        verbose_name = "WhatsApp Quick Reply"
        verbose_name_plural = "WhatsApp Quick Replies"

    def clean_keyword(self):
        k = (self.keyword or '').strip().lstrip('/').lower()
        return k

    def save(self, *args, **kwargs):
        self.keyword = self.clean_keyword()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"/{self.keyword} - {self.title} ({self.get_content_type_display()})"

    @property
    def media_count(self):
        return self.media_files.count()

    @property
    def first_media(self):
        return self.media_files.first()


class WhatsAppQuickReplyMedia(models.Model):
    """
    Media attachments associated with a WhatsApp Quick Reply template.
    Supports images, documents (PDF, DOCX, XLSX), and videos.
    """
    MEDIA_TYPE_CHOICES = (
        ('image', 'Image'),
        ('document', 'Document'),
        ('video', 'Video'),
    )

    quick_reply = models.ForeignKey(WhatsAppQuickReply, on_delete=models.CASCADE, related_name='media_files')
    file = models.FileField(upload_to='whatsapp_templates/%Y/%m/')
    media_type = models.CharField(max_length=20, choices=MEDIA_TYPE_CHOICES, default='image')
    file_name = models.CharField(max_length=255, blank=True)
    file_size = models.PositiveIntegerField(default=0)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'id']
        verbose_name = "Quick Reply Media"
        verbose_name_plural = "Quick Reply Media Files"

    def save(self, *args, **kwargs):
        if self.file:
            if not self.file_name:
                self.file_name = os.path.basename(self.file.name)
            if not self.file_size:
                try:
                    self.file_size = self.file.size
                except Exception:
                    pass
        super().save(*args, **kwargs)

    @property
    def url(self):
        return self.file.url if self.file else ''

    @property
    def is_image(self):
        return self.media_type == 'image'

    @property
    def formatted_size(self):
        if not self.file_size:
            return "0 KB"
        if self.file_size < 1024 * 1024:
            return f"{self.file_size / 1024:.1f} KB"
        return f"{self.file_size / (1024 * 1024):.1f} MB"

    def __str__(self):
        return f"{self.file_name} ({self.media_type}) for /{self.quick_reply.keyword}"

class CustomerFolder(models.Model):
    customer = models.ForeignKey('Customer', on_delete=models.CASCADE, related_name='folders')
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='subfolders')
    name = models.CharField(max_length=255)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_system_folder = models.BooleanField(default=False)

    class Meta:
        ordering = ['name']
        unique_together = ('customer', 'parent', 'name')

    def __str__(self):
        return f"{self.name} ({self.customer.get_display_name()})"


def customer_directory_path(instance, filename):
    return f'customer_docs/customer_{instance.folder.customer.id}/{filename}'


class CustomerFile(models.Model):
    folder = models.ForeignKey(CustomerFolder, on_delete=models.CASCADE, related_name='files')
    file = models.FileField(upload_to=customer_directory_path)
    name = models.CharField(max_length=255)
    file_type = models.CharField(max_length=50, blank=True)
    size = models.BigIntegerField(default=0)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return self.name


# --- 17. ADMIN WHATSAPP REPORT RECIPIENTS ---

class AdminReportRecipient(models.Model):
    """
    Stores phone numbers that should receive the automated WhatsApp
    dashboard reports. Designed so the admin can add / remove numbers
    from the CRM settings page without touching code.
    """
    REPORT_TYPE_CHOICES = (
        ('morning',   'Morning Daily Report (6 AM)'),
        ('evening',   'Evening Daily Report (8 PM)'),
        ('both',      'Both Morning & Evening'),
    )

    name           = models.CharField(max_length=100, help_text="Label for this recipient (e.g. 'Sagar – Owner')")
    phone          = models.CharField(
        max_length=20,
        unique=True,
        help_text="10-digit Indian mobile number or full E.164 (e.g. 9340547135)"
    )
    report_type    = models.CharField(max_length=10, choices=REPORT_TYPE_CHOICES, default='morning')
    include_employee_detail = models.BooleanField(
        default=True,
        help_text="Include per-employee scorecard in the report"
    )
    is_active      = models.BooleanField(default=True, help_text="Uncheck to pause reports for this number")
    # Allow receiving on-demand commands (/report, overall, yesterday, etc.)
    allow_commands = models.BooleanField(
        default=True,
        help_text="Allow this number to trigger reports by sending WhatsApp commands"
    )
    created_by     = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='report_recipients_created'
    )
    created_at     = models.DateTimeField(auto_now_add=True)
    updated_at     = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = "Admin Report Recipient"
        verbose_name_plural = "Admin Report Recipients"

    def __str__(self):
        return f"{self.name} ({self.phone}) — {self.get_report_type_display()}"

    def clean_phone(self):
        """Normalise to 10-digit string for display; actual sending uses format_whatsapp_phone()."""
        digits = ''.join(c for c in str(self.phone) if c.isdigit())
        if digits.startswith('91') and len(digits) == 12:
            return digits[2:]
        return digits[-10:] if len(digits) >= 10 else digits


class OrderActivityLog(models.Model):
    """
    CRM-side audit & operational activity log for shared Hostinger App Orders.
    Stored in the CRM default database so shared Laravel tables remain untouched.
    """
    EVENT_CHOICES = (
        ('viewed', 'Viewed Order'),
        ('note_added', 'CRM Note Added'),
        ('call_followup', 'Call / Buyer Follow-up'),
        ('status_updated', 'Status / Tracking Note'),
        ('log_generated', 'Audit Log Generated'),
        ('invoice_printed', 'Order Receipt / Invoice Printed'),
        ('shared', 'Order Summary Shared'),
        ('exported', 'Audit Log Exported'),
    )

    hostinger_order_id = models.BigIntegerField(db_index=True)
    orderno = models.CharField(max_length=120, db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_activity_logs',
    )
    actor_name = models.CharField(max_length=150, default='System')
    actor_role = models.CharField(max_length=50, default='system')
    event_type = models.CharField(max_length=32, choices=EVENT_CHOICES, default='note_added', db_index=True)
    title = models.CharField(max_length=200)
    details = models.TextField(blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['hostinger_order_id', '-created_at']),
            models.Index(fields=['orderno', '-created_at']),
        ]

    def __str__(self):
        return f"Order #{self.orderno} [{self.event_type}] by {self.actor_name}"


