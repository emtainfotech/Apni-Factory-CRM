from django.urls import path
from . import views

app_name = 'employee_portal'

urlpatterns = [
    # Dashboard Home
    path('dashboard/', views.dashboard, name='dashboard'),
    path('followup-calendar/', views.followup_calendar, name='followup_calendar'),
    path('followup-ics/<int:call_log_id>/', views.download_followup_ics, name='download_followup_ics'),
    path('api/followup-reminders/', views.followup_reminders_api, name='followup_reminders_api'),
    
    # Attendance Controls
    path('attendance/', views.attendance_history, name='attendance_history'),
    path('attendance/punch-in/', views.punch_in, name='punch_in'),
    path('attendance/punch-out/', views.punch_out, name='punch_out'),
    path('attendance/toggle-break/', views.toggle_break, name='toggle_break'),
    path('attendance/update-location/', views.update_location, name='update_location'),
    path('attendance/apply-leave/', views.apply_leave, name='apply_leave'),
    path('attendance/missed-punchout/', views.missed_punchout_form, name='missed_punchout_form'),
    path('attendance/request-early-out/', views.request_early_punchout, name='request_early_punchout'),
    
    # Customers
    path('customers/', views.customer_list, name='customer_list'),
    path('customers/add/', views.add_customer, name='add_customer'),
    path('customers/check-duplicate/', views.check_customer_duplicate, name='check_customer_duplicate'),
    path('territory-directory/', views.territory_directory, name='territory_directory'),
    path('leads/kanban/', views.lead_kanban, name='lead_kanban'),
    path('leads/kanban/column/<str:status>/', views.kanban_column_content, name='kanban_column_content'),
    path('leads/kanban/transfer/', views.kanban_transfer_card, name='kanban_transfer_card'),
    path('customers/<int:customer_id>/', views.customer_detail, name='customer_detail'),
    path('customers/<int:customer_id>/log-call/', views.log_call, name='log_call'),
    path('customers/<int:customer_id>/convert/', views.convert_lead, name='convert_lead'),
    
    # Orders (synced from hostinger)
    path('orders/', views.order_list, name='order_list'),
    path('orders/<int:order_id>/', views.order_detail, name='order_detail'),

    # Assigned Companies
    path('companies/', views.assigned_company_list, name='assigned_company_list'),
    path('companies/<int:company_id>/', views.assigned_company_detail, name='assigned_company_detail'),
    
    # Invoices (marketing invoices)
    path('invoices/', views.invoice_list, name='invoice_list'),
    path('invoices/create/', views.create_invoice, name='create_invoice'),
    path('invoices/<int:invoice_id>/', views.invoice_detail, name='invoice_detail'),
    path('invoices/<int:invoice_id>/finalize/', views.finalize_invoice, name='finalize_invoice'),
    path('invoices/<int:invoice_id>/pdf/', views.download_invoice_pdf, name='download_invoice_pdf'),
    path('invoices/<int:invoice_id>/send-email/', views.send_invoice_email, name='send_invoice_email'),
    path('invoices/<int:invoice_id>/send-whatsapp/', views.send_invoice_whatsapp, name='send_invoice_whatsapp'),

    # Vendor Search & Directory (Google Places & OSM Scoped)
    path('vendors/search/', views.vendor_search, name='vendor_search'),
    path('vendors/', views.vendor_directory, name='vendor_directory'),
    path('vendors/<int:vendor_id>/convert/', views.convert_vendor_to_customer, name='convert_vendor_to_customer'),
    
    # WhatsApp Inbox (Employee Scoped)
    path('whatsapp/', views.whatsapp_inbox, name='whatsapp_inbox'),
    path('whatsapp/search-contacts/', views.whatsapp_search_contacts, name='whatsapp_search_contacts'),
    path('whatsapp/start-chat/', views.whatsapp_start_new_chat, name='whatsapp_start_new_chat'),
    path('whatsapp/start/', views.start_whatsapp_chat, name='start_whatsapp_chat'),
    path('whatsapp/<int:customer_id>/', views.get_whatsapp_chat, name='get_whatsapp_chat'),
    path('whatsapp/<int:customer_id>/send/', views.send_whatsapp_message, name='send_whatsapp_message'),
    path('whatsapp/message/<int:chat_id>/delete/', views.delete_whatsapp_message, name='delete_whatsapp_message'),
]
