import os
import json
import time
import random
import jwt
import requests
from django.conf import settings

GST_PARTNER_ID = getattr(settings, 'GST_PARTNER_ID', 'CORP00002370')
GST_SECRET_KEY = getattr(settings, 'GST_SECRET_KEY', '')
GST_LIVE_URL = getattr(settings, 'GST_LIVE_URL', 'https://api.verifya2z.com/api/v1/verification/gst_verify')
META_API_URL = getattr(settings, 'META_API_URL', 'https://graph.facebook.com/v17.0/960010463853608/messages')
META_ACCESS_TOKEN = getattr(settings, 'META_ACCESS_TOKEN', '')

def generate_live_token():
    """Generates JWT Token for SprintVerify"""
    payload = {
        "timestamp": int(time.time()),
        "partnerId": GST_PARTNER_ID,
        "reqid": str(random.randint(100000, 9999999))
    }
    token = jwt.encode(payload, GST_SECRET_KEY, algorithm="HS256")
    return token

DEFAULT_SELLER_ONBOARDING_TEXT = """🌟 *Welcome to Apni Factory!* 🌟

Dear Sir/Madam,

Greetings from *Apni Factory*! 👋
We are delighted to invite you to join Apni Factory as a Seller/Vendor and showcase your products to customers across India. 🛍️📦

To complete your Seller Registration & Verification, kindly keep the following documents/details ready:

🔗 *Complete Seller Registration Here:*
https://portal.apnifactory.co.in/register

Once you have completed the registration, please share the required documents/details with our team for verification and onboarding.

🤝 *Join Apni Factory and grow your business with a digital B2B marketplace.*

Thank you for choosing Apni Factory.
We look forward to welcoming you to our seller network! 🚀

*Apni Factory*
H Bose E-Commerce Pvt. Ltd.
📞 +91 7648911811
🌐 https://apnifactory.co.in/
📘 https://www.facebook.com/apnifactoryapp/
📷 https://www.instagram.com/apnifactory_app/
📧 communication@apnifactory.co.in"""

DEFAULT_SELLER_GUIDE_PDF_FILENAME = "Apni_Factory_Seller_Onboarding_Guide_Final.pdf"
DEFAULT_SELLER_GUIDE_PDF_PATH = "whatsapp_attachments/Apni_Factory_Seller_Onboarding_Guide_Final.pdf"
DEFAULT_SELLER_GUIDE_PUBLIC_URL = "https://crm.apnifactory.co.in/media/documents/Apni_Factory_Seller_Onboarding_Guide_Final.pdf"
DEFAULT_TEMPLATE_IMAGE_PUBLIC_URL = "https://crm.apnifactory.co.in/static/assets/img/icons/logo.png"

def format_whatsapp_phone(raw_phone):
    """Normalizes phone number to international E.164 without leading plus."""
    digits = ''.join(c for c in str(raw_phone) if c.isdigit())
    if len(digits) == 10:
        return '91' + digits
    elif len(digits) == 11 and digits.startswith('0'):
        return '91' + digits[1:]
    elif len(digits) == 12 and digits.startswith('91'):
        return digits
    return digits

def record_message_status(wamid, recipient_id, status='sent', error_code=None, error_title=None, error_message=None, conversation_category=None, raw_payload=None, timestamp=None):
    """
    Persists or updates message delivery status in WhatsAppMessageStatus immediately upon dispatch.
    Ensures that every sent or failed message from CRM is immediately tracked in the database
    and visible in the Admin/Reports status dashboard.
    """
    try:
        from core.models import WhatsAppMessageStatus
        from django.utils import timezone
        import time, random
        clean_recipient = format_whatsapp_phone(recipient_id) or str(recipient_id)
        ts = timestamp or timezone.now()

        assigned_wamid = wamid
        if not assigned_wamid:
            assigned_wamid = f"failed_{int(time.time())}_{random.randint(1000, 9999)}"

        obj, _ = WhatsAppMessageStatus.objects.update_or_create(
            wamid=assigned_wamid,
            status=status,
            defaults={
                "recipient_id": clean_recipient,
                "error_code": str(error_code) if error_code else None,
                "error_title": str(error_title) if error_title else None,
                "error_message": str(error_message) if error_message else None,
                "conversation_category": conversation_category,
                "raw_payload": raw_payload or {"source": "crm_dispatch"},
                "timestamp": ts,
            }
        )
        return obj
    except Exception as e:
        print(f"record_message_status Error: {e}")
        return None

def send_text_message(to_number, text, return_details=False):
    """
    Sends a standard WhatsApp text message via Meta Cloud API.
    If return_details=True: returns (success: bool, wamid: str, error_msg: str)
    If return_details=False: returns success: bool
    """
    clean_number = format_whatsapp_phone(to_number)
    if not clean_number:
        return (False, None, "Invalid phone number") if return_details else False

    meta_url = getattr(settings, 'META_API_URL', os.environ.get('META_API_URL', 'https://graph.facebook.com/v17.0/960010463853608/messages'))
    meta_token = getattr(settings, 'META_ACCESS_TOKEN', os.environ.get('META_ACCESS_TOKEN', ''))

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_number,
        "type": "text",
        "text": {"body": text}
    }
    try:
        headers = {
            "Authorization": f"Bearer {meta_token}",
            "Content-Type": "application/json",
        }
        response = requests.post(meta_url, headers=headers, json=payload, timeout=10)
        resp_data = response.json() if response.text else {}
        if response.status_code == 200:
            messages = resp_data.get('messages', [])
            wamid = messages[0].get('id') if messages else None
            record_message_status(wamid=wamid, recipient_id=clean_number, status='sent', raw_payload={'source': 'send_text_message'})
            return (True, wamid, None) if return_details else True
        else:
            err_msg = resp_data.get('error', {}).get('message') or response.text
            err_code = resp_data.get('error', {}).get('code')
            record_message_status(wamid=None, recipient_id=clean_number, status='failed', error_code=err_code, error_message=err_msg, raw_payload={'source': 'send_text_message_failed', 'error': err_msg})
            print(f"Meta API Error ({response.status_code}): {err_msg}")
            return (False, None, err_msg) if return_details else False
    except Exception as e:
        print(f"Meta API Dispatch Exception: {e}")
        return (False, None, str(e)) if return_details else False

def upload_media_to_meta(file_content, filename, mime_type):
    """
    Uploads a media file directly to Meta WhatsApp Media endpoint.
    Returns: (success: bool, media_id: str, error_msg: str)
    """
    meta_url = getattr(settings, 'META_API_URL', os.environ.get('META_API_URL', 'https://graph.facebook.com/v17.0/960010463853608/messages'))
    # Extract base graph URL up to phone number ID: e.g. https://graph.facebook.com/v17.0/960010463853608/media
    media_url = meta_url.rstrip('/').rsplit('/', 1)[0] + '/media'
    meta_token = getattr(settings, 'META_ACCESS_TOKEN', os.environ.get('META_ACCESS_TOKEN', ''))

    headers = {
        "Authorization": f"Bearer {meta_token}",
    }
    files = {
        'file': (filename, file_content, mime_type),
    }
    data = {
        'messaging_product': 'whatsapp',
        'type': mime_type,
    }
    try:
        response = requests.post(media_url, headers=headers, files=files, data=data, timeout=25)
        resp_data = response.json() if response.text else {}
        if response.status_code == 200 and resp_data.get('id'):
            return (True, resp_data.get('id'), None)
        else:
            err_msg = resp_data.get('error', {}).get('message') or response.text
            print(f"Meta API Media Upload Error ({response.status_code}): {err_msg}")
            return (False, None, err_msg)
    except Exception as e:
        print(f"Meta API Media Upload Exception: {e}")
        return (False, None, str(e))

def send_image_message(to_number, image_url=None, media_id=None, caption=None, return_details=False):
    """
    Sends a WhatsApp image via Meta Cloud API using either public link or media_id.
    """
    clean_number = format_whatsapp_phone(to_number)
    if not clean_number:
        return (False, None, "Invalid phone number") if return_details else False

    meta_url = getattr(settings, 'META_API_URL', os.environ.get('META_API_URL', 'https://graph.facebook.com/v17.0/960010463853608/messages'))
    meta_token = getattr(settings, 'META_ACCESS_TOKEN', os.environ.get('META_ACCESS_TOKEN', ''))

    img_obj = {}
    if media_id:
        img_obj["id"] = media_id
    elif image_url:
        img_obj["link"] = image_url
    else:
        return (False, None, "Neither image_url nor media_id provided") if return_details else False

    if caption:
        img_obj["caption"] = caption[:1024]

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_number,
        "type": "image",
        "image": img_obj
    }
    try:
        headers = {
            "Authorization": f"Bearer {meta_token}",
            "Content-Type": "application/json",
        }
        response = requests.post(meta_url, headers=headers, json=payload, timeout=12)
        resp_data = response.json() if response.text else {}
        if response.status_code == 200:
            messages = resp_data.get('messages', [])
            wamid = messages[0].get('id') if messages else None
            record_message_status(wamid=wamid, recipient_id=clean_number, status='sent', raw_payload={'source': 'send_image_message'})
            return (True, wamid, None) if return_details else True
        else:
            err_msg = resp_data.get('error', {}).get('message') or response.text
            err_code = resp_data.get('error', {}).get('code')
            record_message_status(wamid=None, recipient_id=clean_number, status='failed', error_code=err_code, error_message=err_msg, raw_payload={'source': 'send_image_message_failed', 'error': err_msg})
            print(f"Meta API Image Error ({response.status_code}): {err_msg}")
            return (False, None, err_msg) if return_details else False
    except Exception as e:
        print(f"Meta API Image Exception: {e}")
        return (False, None, str(e)) if return_details else False

def send_document_message(to_number, document_url=None, filename=None, caption=None, media_id=None, return_details=False):
    """
    Sends a WhatsApp document (e.g. PDF, Word, Excel) via Meta Cloud API using either public link or media_id.
    If return_details=True: returns (success: bool, wamid: str, error_msg: str)
    If return_details=False: returns success: bool
    """
    clean_number = format_whatsapp_phone(to_number)
    if not clean_number:
        return (False, None, "Invalid phone number") if return_details else False

    meta_url = getattr(settings, 'META_API_URL', os.environ.get('META_API_URL', 'https://graph.facebook.com/v17.0/960010463853608/messages'))
    meta_token = getattr(settings, 'META_ACCESS_TOKEN', os.environ.get('META_ACCESS_TOKEN', ''))

    # Meta limits document caption to 1024 characters
    truncated_caption = None
    if caption:
        truncated_caption = caption[:1024]

    doc_obj = {}
    if media_id:
        doc_obj["id"] = media_id
    elif document_url:
        doc_obj["link"] = document_url
    else:
        return (False, None, "Neither document_url nor media_id provided") if return_details else False

    if filename:
        doc_obj["filename"] = filename
    if truncated_caption:
        doc_obj["caption"] = truncated_caption

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_number,
        "type": "document",
        "document": doc_obj
    }
    try:
        headers = {
            "Authorization": f"Bearer {meta_token}",
            "Content-Type": "application/json",
        }
        response = requests.post(meta_url, headers=headers, json=payload, timeout=12)
        resp_data = response.json() if response.text else {}
        if response.status_code == 200:
            messages = resp_data.get('messages', [])
            wamid = messages[0].get('id') if messages else None
            record_message_status(wamid=wamid, recipient_id=clean_number, status='sent', raw_payload={'source': 'send_document_message', 'filename': filename})
            return (True, wamid, None) if return_details else True
        else:
            err_msg = resp_data.get('error', {}).get('message') or response.text
            err_code = resp_data.get('error', {}).get('code')
            record_message_status(wamid=None, recipient_id=clean_number, status='failed', error_code=err_code, error_message=err_msg, raw_payload={'source': 'send_document_message_failed', 'error': err_msg})
            print(f"Meta API Document Error ({response.status_code}): {err_msg}")
            return (False, None, err_msg) if return_details else False
    except Exception as e:
        print(f"Meta API Document Exception: {e}")
        return (False, None, str(e)) if return_details else False

def send_video_message(to_number, video_url=None, caption=None, media_id=None, return_details=False):
    """
    Sends a WhatsApp video (e.g. MP4) via Meta Cloud API using either public link or media_id.
    If return_details=True: returns (success: bool, wamid: str, error_msg: str)
    If return_details=False: returns success: bool
    """
    clean_number = format_whatsapp_phone(to_number)
    if not clean_number:
        return (False, None, "Invalid phone number") if return_details else False

    meta_url = getattr(settings, 'META_API_URL', os.environ.get('META_API_URL', 'https://graph.facebook.com/v17.0/960010463853608/messages'))
    meta_token = getattr(settings, 'META_ACCESS_TOKEN', os.environ.get('META_ACCESS_TOKEN', ''))

    video_obj = {}
    if media_id:
        video_obj["id"] = media_id
    elif video_url:
        video_obj["link"] = video_url
    else:
        return (False, None, "Neither video_url nor media_id provided") if return_details else False

    if caption:
        video_obj["caption"] = caption[:1024]

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_number,
        "type": "video",
        "video": video_obj
    }
    try:
        headers = {
            "Authorization": f"Bearer {meta_token}",
            "Content-Type": "application/json",
        }
        response = requests.post(meta_url, headers=headers, json=payload, timeout=18)
        resp_data = response.json() if response.text else {}
        if response.status_code == 200:
            messages = resp_data.get('messages', [])
            wamid = messages[0].get('id') if messages else None
            record_message_status(wamid=wamid, recipient_id=clean_number, status='sent', raw_payload={'source': 'send_video_message'})
            return (True, wamid, None) if return_details else True
        else:
            err_msg = resp_data.get('error', {}).get('message') or response.text
            print(f"Meta API Video Error ({response.status_code}): {err_msg}")
            return (False, None, err_msg) if return_details else False
    except Exception as e:
        print(f"Meta API Video Exception: {e}")
        return (False, None, str(e)) if return_details else False

def send_template_message(to_number, template_name, language_code=None, components=None, header_image_url=None, header_document_url=None, header_document_filename=None, return_details=False):
    """
    Sends an approved Meta WhatsApp template message via Meta Cloud API.
    Handles:
    - Auto-detection of language (e.g. 'hi' for '_hindi' or '_hi' templates, 'en' default).
    - Auto-construction of media header components (IMAGE or DOCUMENT).
    - Intelligent self-healing retries for language mismatches (en / en_US / hi).
    - Intelligent self-healing retries for missing IMAGE/DOCUMENT headers (error 132012).
    """
    clean_number = format_whatsapp_phone(to_number)
    if not clean_number:
        return (False, None, "Invalid phone number") if return_details else False

    meta_url = getattr(settings, 'META_API_URL', os.environ.get('META_API_URL', 'https://graph.facebook.com/v17.0/960010463853608/messages'))
    meta_token = getattr(settings, 'META_ACCESS_TOKEN', os.environ.get('META_ACCESS_TOKEN', ''))

    # 1. Determine initial language code
    if not language_code:
        tmpl_lower = template_name.lower()
        if '_hindi' in tmpl_lower or '_hi' in tmpl_lower or tmpl_lower.endswith('hi'):
            language_code = 'hi'
        else:
            language_code = 'en'

    # 2. Build components if not explicitly provided but media headers are given
    if components is None:
        components = []
        if header_image_url:
            lower_url = header_image_url.lower()
            if any(lower_url.endswith(ext) or ext in lower_url for ext in ['.mp4', '.mov', '.3gp', '.mkv']):
                components.append({
                    "type": "header",
                    "parameters": [
                        {
                            "type": "video",
                            "video": {"link": header_image_url}
                        }
                    ]
                })
            elif any(lower_url.endswith(ext) or ext in lower_url for ext in ['.pdf', '.doc', '.docx', '.xlsx']):
                components.append({
                    "type": "header",
                    "parameters": [
                        {
                            "type": "document",
                            "document": {
                                "link": header_image_url,
                                "filename": header_document_filename or header_image_url.split('/')[-1].split('?')[0] or "document.pdf"
                            }
                        }
                    ]
                })
            else:
                components.append({
                    "type": "header",
                    "parameters": [
                        {
                            "type": "image",
                            "image": {"link": header_image_url}
                        }
                    ]
                })
        elif header_document_url:
            doc_param = {
                "type": "document",
                "document": {"link": header_document_url}
            }
            if header_document_filename:
                doc_param["document"]["filename"] = header_document_filename
            components.append({
                "type": "header",
                "parameters": [doc_param]
            })

    def _post_template(lang, comps):
        t_obj = {
            "name": template_name,
            "language": {"code": lang}
        }
        if comps:
            t_obj["components"] = comps

        p = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": clean_number,
            "type": "template",
            "template": t_obj
        }
        hdrs = {
            "Authorization": f"Bearer {meta_token}",
            "Content-Type": "application/json",
        }
        return requests.post(meta_url, headers=hdrs, json=p, timeout=12)

    try:
        current_lang = language_code
        current_components = list(components) if components else None
        response = _post_template(current_lang, current_components)
        resp_data = response.json() if response.text else {}

        if response.status_code == 200:
            messages = resp_data.get('messages', [])
            wamid = messages[0].get('id') if messages else None
            record_message_status(
                wamid=wamid,
                recipient_id=clean_number,
                status='sent',
                conversation_category='utility' if 'utility' in template_name.lower() else 'marketing',
                raw_payload={'source': 'send_template_message', 'template': template_name}
            )
            return (True, wamid, None) if return_details else True

        err_obj = resp_data.get('error', {})
        err_code = err_obj.get('code')
        err_subcode = err_obj.get('error_subcode')
        err_details = str(err_obj.get('error_data', {}).get('details') or '')
        err_msg = err_obj.get('message') or response.text

        # Fallback 1: Language translation mismatch (132000, 132001)
        if err_code in (132000, 132001) or err_subcode in (132000, 132001):
            retry_languages = []
            if current_lang == 'en':
                retry_languages = ['hi', 'en_US']
            elif current_lang == 'hi':
                retry_languages = ['en', 'en_US']
            elif current_lang == 'en_US':
                retry_languages = ['en', 'hi']

            for alt_lang in retry_languages:
                resp_alt = _post_template(alt_lang, current_components)
                resp_alt_data = resp_alt.json() if resp_alt.text else {}
                if resp_alt.status_code == 200:
                    messages = resp_alt_data.get('messages', [])
                    wamid = messages[0].get('id') if messages else None
                    record_message_status(
                        wamid=wamid,
                        recipient_id=clean_number,
                        status='sent',
                        conversation_category='utility' if 'utility' in template_name.lower() else 'marketing',
                        raw_payload={'source': 'send_template_message_fallback_lang', 'template': template_name, 'lang': alt_lang}
                    )
                    return (True, wamid, None) if return_details else True
                
                alt_err_code = resp_alt_data.get('error', {}).get('code')
                if alt_err_code == 132012:
                    current_lang = alt_lang
                    err_code = 132012
                    err_details = str(resp_alt_data.get('error', {}).get('error_data', {}).get('details') or '')
                    break

        # Fallback 2: Component format mismatch (132012)
        if err_code == 132012:
            if 'expected IMAGE' in err_details:
                default_img = getattr(settings, 'WHATSAPP_BUYER_TEMPLATE_IMAGE_URL', None) or \
                              getattr(settings, 'WHATSAPP_DEFAULT_TEMPLATE_IMAGE_URL', None) or \
                              DEFAULT_TEMPLATE_IMAGE_PUBLIC_URL
                img_comp = [
                    {
                        "type": "header",
                        "parameters": [
                            {
                                "type": "image",
                                "image": {"link": default_img}
                            }
                        ]
                    }
                ]
                resp_img = _post_template(current_lang, img_comp)
                resp_img_data = resp_img.json() if resp_img.text else {}
                if resp_img.status_code == 200:
                    messages = resp_img_data.get('messages', [])
                    wamid = messages[0].get('id') if messages else None
                    record_message_status(
                        wamid=wamid,
                        recipient_id=clean_number,
                        status='sent',
                        conversation_category='utility' if 'utility' in template_name.lower() else 'marketing',
                        raw_payload={'source': 'send_template_message_fallback_img', 'template': template_name}
                    )
                    return (True, wamid, None) if return_details else True
                err_msg = resp_img_data.get('error', {}).get('message') or resp_img.text

            elif 'expected DOCUMENT' in err_details:
                doc_comp = [
                    {
                        "type": "header",
                        "parameters": [
                            {
                                "type": "document",
                                "document": {
                                    "link": DEFAULT_SELLER_GUIDE_PUBLIC_URL,
                                    "filename": DEFAULT_SELLER_GUIDE_PDF_FILENAME
                                }
                            }
                        ]
                    }
                ]
                resp_doc = _post_template(current_lang, doc_comp)
                resp_doc_data = resp_doc.json() if resp_doc.text else {}
                if resp_doc.status_code == 200:
                    messages = resp_doc_data.get('messages', [])
                    wamid = messages[0].get('id') if messages else None
                    record_message_status(
                        wamid=wamid,
                        recipient_id=clean_number,
                        status='sent',
                        conversation_category='utility' if 'utility' in template_name.lower() else 'marketing',
                        raw_payload={'source': 'send_template_message_fallback_doc', 'template': template_name}
                    )
                    return (True, wamid, None) if return_details else True
                err_msg = resp_doc_data.get('error', {}).get('message') or resp_doc.text

        record_message_status(
            wamid=None,
            recipient_id=clean_number,
            status='failed',
            error_code=err_code or 'TEMPLATE_FAILED',
            error_title=err_msg,
            error_message=err_msg,
            conversation_category='utility' if 'utility' in template_name.lower() else 'marketing',
            raw_payload={'source': 'send_template_message_failed', 'template': template_name, 'error': err_msg}
        )
        print(f"Meta API Template Error ({response.status_code}): {err_msg}")
        return (False, None, err_msg) if return_details else False
    except Exception as e:
        print(f"Meta API Template Exception: {e}")
        return (False, None, str(e)) if return_details else False

def send_seller_onboarding_template(to_number, document_url=None, document_filename=None, return_details=False):
    """
    Sends the pre-approved Meta template 'seller_onboarding_details_template'
    with the Seller Onboarding Guide PDF in the document header.
    """
    doc_url = document_url or DEFAULT_SELLER_GUIDE_PUBLIC_URL
    doc_fn = document_filename or DEFAULT_SELLER_GUIDE_PDF_FILENAME

    components = [
        {
            "type": "header",
            "parameters": [
                {
                    "type": "document",
                    "document": {
                        "link": doc_url,
                        "filename": doc_fn
                    }
                }
            ]
        }
    ]
    template_name = getattr(settings, 'WHATSAPP_SELLER_ONBOARDING_TEMPLATE', 'seller_onboarding_details_template')
    return send_template_message(
        to_number,
        template_name=template_name,
        language_code='en',
        components=components,
        return_details=return_details
    )

def get_whatsapp_window_status(customer=None, phone=None):
    """
    Checks whether the Meta WhatsApp 24-hour customer service window is open.
    The window opens when a customer sends an incoming message and stays open for 24h.
    Outside the window, Meta rejects free-form messages with error 131047 (Re-engagement message).
    """
    from core.models import WhatsAppChat, WhatsAppMessageStatus
    from django.utils import timezone
    from django.db.models import Q

    clean_phone = format_whatsapp_phone(phone) if phone else None
    if not clean_phone and customer:
        clean_phone = format_whatsapp_phone(customer.whatsapp_number or customer.phone)

    # 1. Find latest incoming message
    incoming_query = WhatsAppChat.objects.filter(direction='incoming')
    if customer:
        incoming_query = incoming_query.filter(customer=customer)
    elif clean_phone:
        short_phone = clean_phone[2:] if clean_phone.startswith('91') and len(clean_phone) == 12 else clean_phone
        incoming_query = incoming_query.filter(
            Q(customer__phone__in=[clean_phone, short_phone]) |
            Q(customer__whatsapp_number__in=[clean_phone, short_phone])
        )

    last_incoming = incoming_query.order_by('-timestamp').first()

    # 2. Check latest 131047 failure
    last_131047 = None
    if clean_phone:
        last_131047 = WhatsAppMessageStatus.objects.filter(
            recipient_id=clean_phone,
            status='failed',
            error_code='131047'
        ).order_by('-timestamp').first()

    now = timezone.now()
    if last_incoming and last_incoming.timestamp:
        # If a 131047 occurred after the last incoming message, window is closed
        if last_131047 and last_131047.timestamp and last_131047.timestamp > last_incoming.timestamp:
            return {
                'is_open': False,
                'remaining_seconds': 0,
                'formatted_remaining': 'Expired (Template Mode)',
                'last_incoming_time': last_incoming.timestamp,
                'status_mode': 'template',
            }

        elapsed = (now - last_incoming.timestamp).total_seconds()
        if elapsed < 86400:
            remaining = int(86400 - elapsed)
            hours = remaining // 3600
            minutes = (remaining % 3600) // 60
            formatted = f"{hours}h {minutes}m left" if hours > 0 else f"{minutes}m left"
            return {
                'is_open': True,
                'remaining_seconds': remaining,
                'formatted_remaining': formatted,
                'last_incoming_time': last_incoming.timestamp,
                'status_mode': 'freeform',
            }

    return {
        'is_open': False,
        'remaining_seconds': 0,
        'formatted_remaining': 'Expired (Template Mode)',
        'last_incoming_time': last_incoming.timestamp if last_incoming else None,
        'status_mode': 'template',
    }

def format_india_time(dt, format_str='%I:%M %p | %d %b'):
    """
    Safely converts any datetime to India Standard Time (Asia/Kolkata, UTC+05:30)
    and returns a formatted string.
    """
    if not dt:
        return ''
    from zoneinfo import ZoneInfo
    from django.utils import timezone
    ist = ZoneInfo("Asia/Kolkata")
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.utc)
    return dt.astimezone(ist).strftime(format_str)

def verify_gst_number_live(gst_number):
    """
    Verifies GST via SprintVerify API and maps response to CRM fields.
    Returns: (is_valid: bool, data: dict)
    """
    if not gst_number:
        return False, {}

    try:
        # 1. Prepare Request
        token = generate_live_token()
        refid = str(random.randint(100000, 999999))
        
        headers = {
            "Token": token,
            "User-Agent": GST_PARTNER_ID,
            "Accept": "application/json",
            "Content-Type": "application/json"
        }
        
        payload = {
            "refid": refid,
            "id_number": gst_number
        }

        # 2. Call API
        response = requests.post(
            GST_LIVE_URL,
            json=payload,
            headers=headers,
            timeout=10
        )
        
        data = response.json()
        
        # --- DEBUG PRINT ---
        # Keep this for a while to ensure you see the response in terminal
        print(f"GST API Response: {data}")

        # 3. Check Success (UPDATED LOGIC)
        # Your log shows: {'status': True, 'data': {...}}
        if data.get('status') is True and 'data' in data:
            result = data['data']
            
            address_obj = result.get('address', {})
            
            if isinstance(address_obj, dict):
                addr1 = address_obj.get('addr1', '')
                addr2 = address_obj.get('addr2', '')
                locality = address_obj.get('locality', '')
                city = address_obj.get('city', '')
                state = address_obj.get('state', '')
                pincode = address_obj.get('pin', '')
                
                parts = [p for p in [addr1, addr2, locality] if p]
                full_address = ", ".join(parts)
            else:
                full_address = str(address_obj)
                city = ''
                state = ''
                pincode = full_address.split()[-1] if full_address and full_address[-1].isdigit() else ''

            crm_data = {
                'legal_name': result.get('legal_name', ''),
                'trade_name': result.get('business_name', ''),
                'address': full_address,
                'city': city or result.get('city', ''),
                'state': state or result.get('state', ''),
                'pincode': pincode
            }
            return True, crm_data

        print(f"GST Verification Failed Logic. Data: {data}")
        return False, {}

    except Exception as e:
        print(f"GST Verification Error: {e}")
        return False, {}

import mimetypes
from django.core.files.base import ContentFile

def download_whatsapp_media(media_id):
    """Downloads media from WhatsApp API and returns a Django ContentFile and mime_type."""
    try:
        headers = {
            "Authorization": f"Bearer {META_ACCESS_TOKEN}",
        }
        # 1. Get media URL
        url_response = requests.get(f"https://graph.facebook.com/v17.0/{media_id}", headers=headers)
        url_response.raise_for_status()
        url_data = url_response.json()
        
        media_url = url_data.get('url')
        mime_type = url_data.get('mime_type')
        
        if not media_url:
            return None, None
            
        # 2. Download actual binary data
        media_response = requests.get(media_url, headers=headers)
        media_response.raise_for_status()
        
        # Determine extension
        ext = mimetypes.guess_extension(mime_type) or '.bin'
        filename = f"{media_id}{ext}"
        
        content_file = ContentFile(media_response.content, name=filename)
        return content_file, mime_type
    except Exception as e:
        print(f"Error downloading media: {e}")
        return None, None


def get_failed_whatsapp_customer_ids(customer_ids=None):
    """
    Returns a set of customer IDs that currently have an unresolved failed WhatsApp message.
    If any message was sent successfully after a failure (or if the latest outgoing message
    succeeded, or the customer replied), the failed tag is removed.
    """
    from core.models import WhatsAppChat, WhatsAppMessageStatus
    from django.db.models import Max, Q

    failed_wamids = set(
        WhatsAppMessageStatus.objects.filter(status='failed').values_list('wamid', flat=True)
    )
    success_wamids = set(
        WhatsAppMessageStatus.objects.filter(status__in=['sent', 'delivered', 'read']).values_list('wamid', flat=True)
    )
    unresolved_failed_wamids = failed_wamids - success_wamids

    outgoing_qs = WhatsAppChat.objects.filter(direction='outgoing')
    if customer_ids is not None:
        outgoing_qs = outgoing_qs.filter(customer_id__in=customer_ids)

    # 1. Latest outgoing message ID per customer
    latest_outgoing_per_customer = (
        outgoing_qs
        .values('customer_id')
        .annotate(max_id=Max('id'))
    )
    if not latest_outgoing_per_customer:
        return set()

    latest_chat_map = {item['customer_id']: item['max_id'] for item in latest_outgoing_per_customer}
    latest_chat_ids = list(latest_chat_map.values())

    # 2. Check which of these latest outgoing messages failed
    failed_latest_chats = dict(
        WhatsAppChat.objects.filter(id__in=latest_chat_ids)
        .filter(
            Q(wamid__isnull=True) | Q(wamid='') | Q(wamid__in=unresolved_failed_wamids)
        )
        .values_list('customer_id', 'id')
    )

    # 3. If customer replied with an incoming message AFTER that failed outgoing chat,
    # then communication succeeded and 24h window re-opened; exclude them.
    final_failed_cust_ids = set()
    for cust_id, chat_id in failed_latest_chats.items():
        has_subsequent_incoming = WhatsAppChat.objects.filter(
            customer_id=cust_id,
            direction='incoming',
            id__gt=chat_id
        ).exists()
        if not has_subsequent_incoming:
            final_failed_cust_ids.add(cust_id)

    return final_failed_cust_ids

def get_approved_meta_templates():
    import requests
    from django.conf import settings
    waba_id = getattr(settings, 'WHATSAPP_BUSINESS_ACCOUNT_ID', None)
    access_token = getattr(settings, 'WHATSAPP_API_TOKEN', None)
    if not waba_id or not access_token:
        return []
    try:
        t_url = f'https://graph.facebook.com/v17.0/{waba_id}/message_templates?limit=100'
        t_res = requests.get(t_url, headers={'Authorization': f'Bearer {access_token}'}, timeout=5)
        if t_res.status_code == 200:
            all_templates = t_res.json().get('data', [])
            return [t for t in all_templates if t.get('status') == 'APPROVED']
    except Exception:
        pass
    return []
