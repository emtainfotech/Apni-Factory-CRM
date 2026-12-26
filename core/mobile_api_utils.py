import random
import re
import time
import jwt
import requests
from django.conf import settings

GST_REGEX = re.compile(r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$')
GST_CHECKSUM_CHARS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'


def is_valid_gstin_checksum(gst_number):
    """Validate Indian GSTIN 15th check digit using Mod-36 weighted algorithm."""
    clean = str(gst_number or '').upper().strip()
    if not GST_REGEX.match(clean):
        return False
    factor = 1
    total = 0
    for ch in clean[:14]:
        code = GST_CHECKSUM_CHARS.find(ch)
        if code < 0:
            return False
        prod = code * factor
        factor = 2 if factor == 1 else 1
        total += (prod // 36) + (prod % 36)
    expected = GST_CHECKSUM_CHARS[(36 - (total % 36)) % 36]
    return clean[14] == expected


def _get_gst_config():
    """Read GST gateway settings dynamically so runtime env/override_settings apply."""
    return {
        'partner_id': (getattr(settings, 'GST_PARTNER_ID', 'CORP00002370') or 'CORP00002370').strip(),
        'secret_key': (getattr(settings, 'GST_SECRET_KEY', '') or '').strip(),
        'authorised_key': (getattr(settings, 'GST_AUTHORISED_KEY', '') or '').strip(),
        'live_url': (
            getattr(settings, 'GST_LIVE_URL', 'https://api.verifya2z.com/api/v1/verification/gst_verify')
            or 'https://api.verifya2z.com/api/v1/verification/gst_verify'
        ).strip(),
        'gstincheck_key': (getattr(settings, 'GSTINCHECK_API_KEY', '') or '').strip(),
        'gstincheck_url': (
            getattr(settings, 'GSTINCHECK_URL', 'https://sheet.gstincheck.co.in/check')
            or 'https://sheet.gstincheck.co.in/check'
        ).strip().rstrip('/'),
    }


def generate_mobile_token(partner_id=None, secret_key=None):
    """Generates HS256 JWT Token for SprintVerify API verification."""
    cfg = _get_gst_config()
    pid = (partner_id or cfg['partner_id']).strip()
    sec = (secret_key if secret_key is not None else cfg['secret_key']).strip()
    payload = {
        "timestamp": int(time.time()),
        "partnerId": pid,
        "reqid": str(random.randint(100000, 9999999)),
    }
    return jwt.encode(payload, sec, algorithm="HS256")


def _extract_address_fields(result):
    """Normalize address across legacy SprintVerify (`address`) and GSTN (`pradr`) payloads."""
    address_obj = result.get('address')
    pradr = result.get('pradr') if isinstance(result.get('pradr'), dict) else {}
    pradr_addr = pradr.get('addr') if isinstance(pradr.get('addr'), dict) else {}

    building_no = ''
    building_name = ''
    floor_no = ''
    street = ''
    locality = ''
    district = ''
    city = ''
    state = ''
    pincode = ''
    full_address = ''

    if isinstance(address_obj, dict) and address_obj:
        addr1 = address_obj.get('addr1', '') or address_obj.get('building_no', '')
        addr2 = address_obj.get('addr2', '') or address_obj.get('street', '')
        locality = address_obj.get('locality', '')
        city = address_obj.get('city', '')
        district = address_obj.get('district', '') or city
        state = address_obj.get('state', '')
        pincode = str(address_obj.get('pin', '') or address_obj.get('pincode', '') or '').strip()
        full_address = str(address_obj.get('full', '') or '').strip()
        if not full_address:
            full_address = ", ".join([p for p in [addr1, addr2, locality] if p])
    elif isinstance(pradr_addr, dict) and pradr_addr:
        building_no = str(pradr_addr.get('bno', '') or '').strip()
        building_name = str(pradr_addr.get('bnm', '') or '').strip()
        floor_no = str(pradr_addr.get('flno', '') or '').strip()
        street = str(pradr_addr.get('st', '') or '').strip()
        locality = str(pradr_addr.get('loc', '') or '').strip()
        district = str(pradr_addr.get('dst', '') or '').strip()
        city = district or locality
        state = str(pradr_addr.get('stcd', '') or '').strip()
        pincode = str(pradr_addr.get('pncd', '') or '').strip()
        full_address = str(pradr.get('adr', '') or '').strip()
        if not full_address:
            full_address = ", ".join([p for p in [building_no, building_name, floor_no, street, locality, city, state, pincode] if p])
    elif address_obj:
        full_address = str(address_obj).strip()
        city = str(result.get('city', '') or '').strip()
        state = str(result.get('state', '') or '').strip()
    elif pradr.get('adr'):
        full_address = str(pradr.get('adr')).strip()

    return {
        'full': full_address,
        'building_no': building_no,
        'building_name': building_name,
        'floor_no': floor_no,
        'street': street,
        'locality': locality,
        'district': district,
        'city': city or str(result.get('city', '') or '').strip(),
        'state': state or str(result.get('state', '') or '').strip(),
        'pincode': pincode or str(result.get('pincode', '') or '').strip(),
    }


def _normalize_verified_payload(clean_gst, result, provider='crm_sprintverify'):
    addr_dict = _extract_address_fields(result)

    nature_raw = result.get('nature_of_business') or result.get('nature') or result.get('nba') or ''
    if isinstance(nature_raw, list):
        nature_raw = ", ".join([str(x).strip() for x in nature_raw if str(x).strip()])

    legal_name = str(result.get('legal_name') or result.get('lgnm') or '').strip()
    trade_name = str(result.get('trade_name') or result.get('tradeNam') or result.get('business_name') or legal_name).strip()

    return {
        'gstin': str(result.get('gstin') or clean_gst).strip(),
        'legal_name': legal_name,
        'trade_name': trade_name,
        'business_name': str(result.get('business_name') or trade_name or legal_name).strip(),
        'status': str(result.get('gstin_status') or result.get('status') or result.get('sts') or 'Active').strip(),
        'taxpayer_type': str(result.get('taxpayer_type') or result.get('dty') or 'Regular').strip(),
        'registration_date': str(result.get('date_of_registration') or result.get('registration_date') or result.get('rgdt') or '').strip(),
        'constitution_of_business': str(result.get('constitution_of_business') or result.get('constitution') or result.get('ctb') or '').strip(),
        'nature_of_business': str(nature_raw).strip(),
        'state_jurisdiction': str(result.get('state_jurisdiction') or result.get('stj') or '').strip(),
        'central_jurisdiction': str(result.get('central_jurisdiction') or result.get('ctj') or '').strip(),
        'einvoice_status': str(result.get('einvoice_status') or result.get('einvoiceStatus') or '').strip(),
        'cancellation_date': str(result.get('cancellation_date') or result.get('cxdt') or '').strip(),
        'last_updated_date': str(result.get('last_updated_date') or result.get('lstupdt') or '').strip(),
        'address': addr_dict,
        'provider': provider,
        'raw_payload': result,
    }


def _parse_json_response(response, gateway_label='GST upstream gateway'):
    """Safely parse upstream HTTP response without exposing raw JSONDecodeError on empty/HTML bodies."""
    status_code = getattr(response, 'status_code', 0)
    raw_text = (getattr(response, 'text', '') or '').strip()

    if not raw_text:
        if status_code == 403:
            return None, f"{gateway_label} rejected the request (HTTP 403: check API key/secret or server IP allowlist)."
        return None, f"{gateway_label} returned an empty response (HTTP {status_code})."

    try:
        return response.json(), None
    except (ValueError, TypeError):
        lowered = raw_text.lower()
        if '<html' in lowered or '<!doctype' in lowered:
            if status_code == 403 or '403 forbidden' in lowered:
                return None, f"{gateway_label} rejected the request (HTTP 403 Forbidden: check API credentials or server IP allowlist)."
            return None, f"{gateway_label} returned an unexpected HTML response (HTTP {status_code})."
        return None, f"{gateway_label} returned invalid non-JSON response (HTTP {status_code})."


def _verify_via_sprintverify(clean_gst, cfg):
    if not cfg['secret_key']:
        return False, {}, "GST API secret (GST_SECRET_KEY) is not configured in CRM environment."

    try:
        token = generate_mobile_token(cfg['partner_id'], cfg['secret_key'])
        if isinstance(token, bytes):
            token = token.decode('utf-8')

        headers = {
            "Token": token,
            "User-Agent": cfg['partner_id'],
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if cfg['authorised_key']:
            headers["authorisedkey"] = cfg['authorised_key']

        payload = {
            "refid": str(random.randint(100000, 999999)),
            "id_number": clean_gst,
        }

        response = requests.post(
            cfg['live_url'],
            json=payload,
            headers=headers,
            timeout=15,
        )

        data, parse_err = _parse_json_response(response, 'SprintVerify')
        if parse_err:
            return False, {}, parse_err

        if not isinstance(data, dict):
            return False, {}, "Unexpected response format from SprintVerify GST gateway."

        is_ok = (
            data.get('status') is True
            or data.get('statuscode') == 200
            or data.get('response_code') == 1
        )
        if is_ok and isinstance(data.get('data'), dict):
            return True, _normalize_verified_payload(clean_gst, data['data'], 'crm_sprintverify'), None

        return False, {}, data.get('message') or "Invalid GST or SprintVerify API Error"
    except requests.exceptions.Timeout:
        return False, {}, "SprintVerify GST request timed out. Please try again."
    except requests.exceptions.RequestException as e:
        return False, {}, f"Unable to connect to SprintVerify GST gateway: {e}"
    except Exception as e:
        return False, {}, str(e)


def _verify_via_gstincheck(clean_gst, cfg):
    if not cfg['gstincheck_key']:
        return False, {}, "GSTINCHECK_API_KEY is not configured."

    try:
        url = f"{cfg['gstincheck_url']}/{cfg['gstincheck_key']}/{clean_gst}"
        response = requests.get(
            url,
            headers={"Accept": "application/json"},
            timeout=15,
        )
        data, parse_err = _parse_json_response(response, 'GSTINCheck')
        if parse_err:
            return False, {}, parse_err

        if not isinstance(data, dict):
            return False, {}, "Unexpected response format from GSTINCheck gateway."

        if data.get('flag') is True and isinstance(data.get('data'), dict):
            return True, _normalize_verified_payload(clean_gst, data['data'], 'crm_gstincheck'), None

        return False, {}, data.get('message') or "GSTIN not found or inactive on GSTINCheck."
    except requests.exceptions.Timeout:
        return False, {}, "GSTINCheck request timed out."
    except requests.exceptions.RequestException as e:
        return False, {}, f"Unable to connect to GSTINCheck gateway: {e}"
    except Exception as e:
        return False, {}, str(e)


def verify_gst_for_mobile(gst_number):
    """
    Standalone GST Verification utility for CRM, Portal & Mobile App.
    Tries configured live providers (SprintVerify -> GSTINCheck) safely.
    Returns: (is_valid: bool, data: dict, error_message: str)
    """
    clean_gst = (gst_number or '').upper().strip()
    if not clean_gst:
        return False, {}, "GST number is required"

    if not GST_REGEX.match(clean_gst):
        return False, {}, "Invalid GSTIN format. Must be 15 characters (e.g. 23AAHCH5310E1Z5)."

    cfg = _get_gst_config()
    last_err = None

    if cfg['secret_key']:
        ok, data, err = _verify_via_sprintverify(clean_gst, cfg)
        if ok:
            return True, data, None
        last_err = err

    if cfg['gstincheck_key']:
        ok, data, err = _verify_via_gstincheck(clean_gst, cfg)
        if ok:
            return True, data, None
        last_err = last_err or err

    if not cfg['secret_key'] and not cfg['gstincheck_key']:
        last_err = "GST API secret (GST_SECRET_KEY) or GSTINCHECK_API_KEY is not configured in CRM environment."

    if last_err and not is_valid_gstin_checksum(clean_gst):
        last_err = f"{last_err} (Note: GSTIN check digit also fails Mod-36 validation — verify the 15th character.)"

    return False, {}, last_err or "GST verification failed."
