from . import telegram_views
from django.urls import path
from . import views
from . import gst_api_view
from . import api_views
from . import file_views
from . import mobile_api_views

urlpatterns = [
    path('dashboard/admin/', views.admin_dashboard, name='dashboard_admin'),
    path('dashboard/admin/figure-details/', views.employee_figure_details, name='employee_figure_details'),
    path('dashboard/admin/scheduled-appointments/', views.scheduled_appointments_list, name='scheduled_appointments_list'),
    path('dashboard/admin/employee-map/', views.employee_map, name='employee_map'),
    path('dashboard/admin/approve-login/<int:request_id>/', views.approve_login_request, name='approve_login_request'),
    path('dashboard/admin/reject-login/<int:request_id>/', views.reject_login_request, name='reject_login_request'),
    path('dashboard/admin/approve-reassignment/<int:request_id>/', views.approve_reassignment_request, name='approve_reassignment_request'),
    path('dashboard/admin/bulk-approve-reassignments/', views.bulk_approve_reassignments, name='bulk_approve_reassignments'),
    path('dashboard/admin/reject-reassignment/<int:request_id>/', views.reject_reassignment_request, name='reject_reassignment_request'),
    path('dashboard/manager/', views.manager_dashboard, name='dashboard_manager'),
    path('dashboard/agent/', views.agent_dashboard, name='dashboard_agent'),
    path('users/', views.user_list, name='user_list'),
    path('users/create/', views.create_crm_user, name='create_crm_user'),
    path('users/delete/<int:user_id>/', views.delete_user, name='delete_user'),
    path('users/<int:user_id>/profile/', views.user_detail, name='user_detail'),
    path('profile/', views.user_profile, name='user_profile'),
    path('notifications/get/', views.get_notifications, name='get_notifications'),
    path('notifications/mark-read/', views.mark_notifications_read, name='mark_notifications_read'),
    path('notifications/check-new/', views.check_new_notifications, name='check_new_notifications'),
    path('notifications/history/', views.notification_history, name='notification_history'),
    path('customers/', views.customer_list, name='customer_list'),
    path('customers/check-duplicate/', views.check_customer_duplicate_admin, name='check_customer_duplicate_admin'),
    path('territory-analytics/', views.territory_analytics, name='territory_analytics'),
    path('customers/upload/', views.bulk_upload_customers, name='bulk_upload_customers'),
    path('customers/download-sample/', views.download_sample_file, name='download_sample_file'),
    path('customers/<int:customer_id>/', views.customer_detail, name='customer_detail'),
    path('customers/<int:customer_id>/log-call/', views.log_call, name='log_call'),
    path('customers/<int:customer_id>/convert/', views.convert_lead, name='convert_lead'),
    path('customers/<int:customer_id>/update-status/', views.update_customer_status, name='update_customer_status'),
    path('leads/kanban/', views.lead_kanban, name='lead_kanban'),
    path('leads/kanban/column/<str:status>/', views.kanban_column_content, name='kanban_column_content'),
    path('leads/kanban/transfer/', views.kanban_transfer_card, name='kanban_transfer_card'),
    path('global-search/', views.global_search, name='global_search'),
    path('dashboard/admin/manage-leaves/', views.manage_leaves, name='manage_leaves'),
    path('dashboard/admin/approve-leave/<int:leave_id>/', views.approve_leave, name='approve_leave'),
    path('dashboard/admin/reject-leave/<int:leave_id>/', views.reject_leave, name='reject_leave'),
    path('dashboard/admin/whatsapp-marketing/', views.whatsapp_marketing, name='whatsapp_marketing'),
    path('dashboard/admin/whatsapp-marketing/sample/', views.whatsapp_marketing_sample, name='whatsapp_marketing_sample'),

    # --- Attendance Management (Admin) ---
    path('attendance/', views.admin_attendance_dashboard, name='admin_attendance_dashboard'),
    path('attendance/approve-early-out/<int:pk>/', views.approve_early_punchout, name='approve_early_punchout'),
    path('attendance/reject-early-out/<int:pk>/', views.reject_early_punchout, name='reject_early_punchout'),
    path('attendance/review-missed-punchout/<int:pk>/', views.review_missed_punchout, name='review_missed_punchout'),
    path('users/<int:user_id>/toggle-active/', views.toggle_employee_active, name='toggle_employee_active'),
    
    # --- Holiday Calendar ---
    path('holidays/', views.holiday_calendar, name='holiday_calendar'),
    path('followup-calendar/', views.followup_calendar_view, name='followup_calendar'),
    path('api/followup-events/', views.followup_calendar_events_api, name='followup_calendar_events_api'),
    path('followup-ics/<int:call_log_id>/', views.download_followup_ics, name='download_followup_ics'),
    path('holidays/add/', views.add_holiday, name='add_holiday'),
    path('holidays/delete/<int:pk>/', views.delete_holiday, name='delete_holiday'),
    path('holidays/seed-defaults/', views.seed_default_holidays, name='seed_default_holidays'),
    
    # Order Routes
    path('orders/', views.order_list, name='order_list'),
    path('orders/<int:order_id>/', views.order_detail, name='order_detail'),
    path('products/', views.product_list, name='product_list'),
    path('products/<int:product_id>/', views.product_detail, name='product_detail'),
    path('products/process-images-start/', views.trigger_product_images_sync, name='trigger_product_images_sync'),
    path('products/process-images-status/', views.product_images_sync_status, name='product_images_sync_status'),
    path('products/process-images-reset/', views.reset_product_images_sync, name='reset_product_images_sync'),
    path('products/process-single-image/<int:product_id>/', views.process_single_product_image, name='process_single_product_image'),
    path('api/processed-images/', views.processed_product_images_api, name='processed_product_images_api'),

    # App Database Routes
    path('app-db/sellers/', views.app_user_list, name='app_user_list'),
    path('app-db/buyers/', views.app_customer_list, name='app_customer_list'),
    path('app-db/sellers/<int:user_id>/', views.app_user_detail, name='app_user_detail'),
    path('app-db/buyers/<int:customer_id>/', views.app_customer_detail, name='app_customer_detail'),
    path('banners/', views.banner_list, name='banner_list'),
    path('banners/add/', views.add_banner, name='add_banner'),
    path('banners/<int:banner_id>/edit/', views.edit_banner, name='edit_banner'),
    path('sliders/', views.slider_list, name='slider_list'),
    path('sliders/add/', views.add_slider, name='add_slider'),
    path('sliders/<int:slider_id>/edit/', views.edit_slider, name='edit_slider'),

    # Shade Cards Management Routes
    path('shade-cards/', views.shade_card_list, name='shade_card_list'),
    path('shade-cards/add/', views.add_shade_card, name='add_shade_card'),
    path('shade-cards/<int:pk>/edit/', views.edit_shade_card, name='edit_shade_card'),
    path('shade-cards/<int:pk>/delete/', views.delete_shade_card, name='delete_shade_card'),
    path('shade-cards/<int:pk>/toggle-status/', views.toggle_shade_card_status, name='toggle_shade_card_status'),
    path('shade-cards/download-sample/', views.download_shade_card_sample, name='download_shade_card_sample'),
    path('shade-cards/bulk-upload/', views.bulk_upload_shade_cards, name='bulk_upload_shade_cards'),
    path('api/categories-by-maincategory/', views.api_categories_by_maincategory, name='api_categories_by_maincategory'),
    path('api/shade-cards/check-duplicate/', views.api_check_shade_card_duplicate, name='api_check_shade_card_duplicate'),

    path('categories/', views.app_category_list, name='app_category_list'),
    path('categories/main/<int:main_category_id>/', views.app_category_detail, name='app_category_detail'),
    path('categories/category/<int:category_id>/', views.app_subcategory_list, name='app_subcategory_list'),
    path('brands/', views.app_brand_list, name='app_brand_list'),
    path('companies/', views.app_company_list, name='app_company_list'),
    path('support/tickets/', views.app_ticket_list, name='app_ticket_list'),
    path('wallet/transactions/', views.app_wallet_transactions, name='app_wallet_list'),
    path('faqs/', views.app_faq_list, name='app_faq_list'),

    # Invoice Routes
    path('invoices/', views.invoice_list, name='invoice_list'),
    path('invoices/create/', views.create_invoice, name='create_invoice'),
    path('invoices/<int:invoice_id>/', views.invoice_detail, name='invoice_detail'),
    path('invoices/<int:invoice_id>/finalize/', views.finalize_invoice, name='finalize_invoice'),
    path('invoices/<int:invoice_id>/pdf/', views.download_invoice_pdf, name='download_invoice_pdf'),
    path('invoices/<int:invoice_id>/send-email/', views.send_invoice_email, name='send_invoice_email'),
    path('invoices/<int:invoice_id>/send-whatsapp/', views.send_invoice_whatsapp, name='send_invoice_whatsapp'),
    path('settings/tracking/', views.tracking_dashboard, name='tracking_dashboard'),

    path('api/cities/', views.api_get_cities, name='api_get_cities'),
    path('api/pincode-details/', views.api_get_pincode_details, name='api_get_pincode_details'),
    path('api/city-pincodes/', views.api_get_pincodes_for_city, name='api_get_pincodes_for_city'),
    path('core-verify/', gst_api_view.gst_verify_view, name='core_verify'),
    path('verify-gst/', views.verify_gst_ajax, name='verify_gst_ajax'),
    path('whatsapp/webhook/', views.whatsapp_webhook, name='whatsapp_webhook'),
    path('whatsapp/inbox/', views.whatsapp_inbox, name='whatsapp_inbox'),
    path('whatsapp/search-contacts/', views.whatsapp_search_contacts, name='whatsapp_search_contacts'),
    path('whatsapp/start-chat/', views.whatsapp_start_new_chat, name='whatsapp_start_new_chat'),
    path('whatsapp/chat/<int:customer_id>/', views.get_whatsapp_chat, name='get_whatsapp_chat'),
    path('whatsapp/send/<int:customer_id>/', views.send_whatsapp_message_ajax, name='send_whatsapp_message_ajax'),
    path('whatsapp/message/<int:chat_id>/delete/', views.delete_whatsapp_message_ajax, name='delete_whatsapp_message_ajax'),
    path('whatsapp/templates/', views.whatsapp_quick_replies_view, name='whatsapp_quick_replies'),
    path('whatsapp/templates/<int:pk>/edit/', views.whatsapp_quick_reply_edit, name='whatsapp_quick_reply_edit'),
    path('whatsapp/templates/<int:pk>/delete/', views.whatsapp_quick_reply_delete, name='whatsapp_quick_reply_delete'),
    path('whatsapp/templates/api/', views.whatsapp_quick_replies_api, name='whatsapp_quick_replies_api'),
    path('whatsapp/meta-templates/api/', views.whatsapp_meta_templates_api, name='whatsapp_meta_templates_api'),
    path('api/login/', api_views.app_login),
    path('api/check-number/', api_views.check_number),
    path('api/save-log/', api_views.save_call_log),
    path('api/my-customers/', api_views.my_customers),
    path('api/customer-detail/<int:customer_id>/', api_views.get_customer_detail),
    path('api/mobile/gst-check/', mobile_api_views.mobile_gst_check, name='mobile_gst_check'), ## Mobile Application API end Points

    # File Manager Routes
    path('files/', file_views.file_manager_view, name='file_manager'),
    path('files/api/<int:customer_id>/folders/', file_views.get_customer_folders_api, name='get_customer_folders_api'),
    path('files/api/<int:customer_id>/create-folder/', file_views.create_folder_api, name='create_folder_api'),
    path('files/api/<int:customer_id>/upload/', file_views.upload_file_api, name='upload_file_api'),
    path('files/api/file/<int:file_id>/rename/', file_views.rename_file_api, name='rename_file_api'),
    path('files/api/file/<int:file_id>/delete/', file_views.delete_file_api, name='delete_file_api'),

    # Employee Onboarding Routes (Admin)
    path('onboarding/', views.onboarding_list, name='onboarding_list'),
    path('onboarding/create/', views.onboarding_create, name='onboarding_create'),
    path('onboarding/<int:pk>/', views.onboarding_detail, name='onboarding_detail'),
    path('onboarding/<int:pk>/send-link/', views.onboarding_send_link, name='onboarding_send_link'),
    path('onboarding/<int:pk>/create-user/', views.onboarding_create_user, name='onboarding_create_user'),

    # Public Onboarding Form (No login required — for candidates)
    path('join/<uuid:token>/', views.onboarding_public_form, name='onboarding_public_form'),
    path('join/<uuid:token>/submit/', views.onboarding_public_submit, name='onboarding_public_submit'),
    path('api/telegram/webhook/', telegram_views.telegram_webhook_view, name='telegram_webhook'),

    # Admin Automated WhatsApp Report Management
    path('dashboard/admin/whatsapp-reports/', views.whatsapp_report_settings, name='whatsapp_report_settings'),
    path('dashboard/admin/whatsapp-reports/<int:recipient_id>/test/', views.whatsapp_report_test_send, name='whatsapp_report_test_send'),
    path('dashboard/admin/whatsapp-reports/<int:recipient_id>/toggle/', views.whatsapp_report_toggle, name='whatsapp_report_toggle'),
    path('dashboard/admin/whatsapp-reports/<int:recipient_id>/delete/', views.whatsapp_report_delete, name='whatsapp_report_delete'),
]
