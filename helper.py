# microservices/merchant_service/utilities/helper.py
import re
import time
import logging
import requests
from datetime import datetime
from django.conf import settings
from rest_framework.response import Response
from decimal import Decimal, InvalidOperation
from PDB.model_dir.isin_records import isin_records
from microservices.merchant_service.utilities.merchant_limit import (          # project-level utilities (absolute import)
    check_merchant_limit, log_merchant_hit,
    increment_merchant_used, increment_merchant_failed, get_client_ip,
)
from microservices.merchant_service.utilities.merchant_tracker import track

logger = logging.getLogger(__name__)
_session = requests.Session()

# re-export so views can import it from here
__all__ = ['fail', 'succeed', 'resolve_did', 'call_user_api',
           'check_merchant_limit', 'reformat_date', 'fix_inner_dates',
           'fmt4', 'fmt_dec']


def fail(request, merchant, api_name, isin, payload, status):
    log_merchant_hit(request, api_name, 'failed', isin)
    increment_merchant_failed(merchant, api_name)
    return Response(payload, status=status)


def succeed(request, merchant, api_name, isin, payload, status=200):
    log_merchant_hit(request, api_name, 'success', isin)
    increment_merchant_used(merchant, api_name)
    track(merchant, isin, api_name, get_client_ip(request))
    return Response(payload, status=status)


def resolve_did(isin):
    rec = isin_records.objects.filter(isin=isin).values('did').first()
    return rec['did'] if rec else None


def call_user_api(path, payload, timeout=None):
    """Returns (status_code, data_dict) or (None, None) on connection failure."""
    t0 = time.time()
    base = getattr(settings, 'BACKEND_URL').rstrip('/')
    safe_payload = dict(payload or {})
    safe_payload.pop('checksum', None)
    logger.info(
        "[MERCHANT V2] request | path=%s | payload=%s",
        path,
        safe_payload,
    )
    try:
        r = _session.post(
            f"{base}{path}",
            json=payload,
            headers={
                "Content-Type": "application/json",
                "X-Microservice-Secret": settings.MICROSERVICE_SECRET_KEY,
            },
            timeout=timeout or getattr(settings, 'MICROSERVICE_TIMEOUT', 120),
        )
    except requests.RequestException as e:
        logger.error(f"[MERCHANT V2] upstream error {path}: {e}")
        return None, None
    logger.info(
        "[MERCHANT V2] response | path=%s | status=%s | elapsed=%.2fs | body=%s",
        path,
        r.status_code,
        time.time() - t0,
        r.text[:2000],
    )
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


def reformat_date(val, in_fmt='%d %b, %Y', out_fmt='%d-%b-%Y'):
    if not val or val == "NA":
        return val
    try:
        return datetime.strptime(str(val).strip(), in_fmt).strftime(out_fmt)
    except (ValueError, TypeError):
        return val

def fmt4(val):
    """Format a numeric value to 4 decimal places, matching v1 output."""
    if val in (None, "", "NA"):
        return val
    try:
        return f"{Decimal(str(val)):.4f}"
    except (InvalidOperation, ValueError, TypeError):
        return val

def fmt_dec(val, places=2):
    if val in (None, "", "NA"):
        return val
    try:
        return f"{Decimal(str(val)):.{places}f}"
    except (InvalidOperation, ValueError, TypeError):
        return val
_INNER_DATE = re.compile(r'(\d{2}) (\w{3}), (\d{4})')

def fix_inner_dates(items):
    """payin/redemption: lists of string-groups like 'payin_date : 05 Mar, 2025'."""
    if not items:
        return items
    return [[_INNER_DATE.sub(r'\1-\2-\3', s) for s in group] for group in items]
