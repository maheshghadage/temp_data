import ipaddress
import json
import logging
import os
import time

from django.conf import settings
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin

from microservices.merchant_service.throttles import MerchantBurstThrottle
from microservices.merchant_service.model_dir.model_merchants import merchants
from utilities.security.rsa_checksum import verify_checksum
from utilities.security.merchant_request_replay import (
    ReplayStoreUnavailable, reserve_uuid,
)

logger = logging.getLogger(__name__)
print(
    f"[MERCHANT DEBUG] module loaded | source={__file__!r} | pid={os.getpid()} "
    f"| settings={settings.SETTINGS_MODULE!r} "
    f"| enabled={'microservices.merchant_service.middleware.MerchantChecksumMiddleware' in settings.MIDDLEWARE}",
)


def _clean_ip(value):
    """Normalize '1.2.3.4', '1.2.3.4:5678', '[::1]:80' -> plain IP string, or None."""
    value = (value or "").strip().strip('"')
    if not value:
        return None
    if value.startswith("["):
        value = value[1:value.find("]")] if "]" in value else value[1:]
    elif value.count(":") == 1:
        value = value.split(":")[0]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


class MerchantChecksumMiddleware(MiddlewareMixin):
    def __init__(self, get_response):
        self.debug_context = (
            f"service=merchant_service | app={settings.SETTINGS_MODULE} "
            f"| pid={os.getpid()} | middleware_instance_id={id(self)}"
        )
        print(f"[MERCHANT DEBUG] middleware init started | {self.debug_context}")
        logger.warning("[MERCHANT DEBUG] middleware init started | %s", self.debug_context)
        try:
            super().__init__(get_response)
        except Exception as exc:
            print(f"[MERCHANT DEBUG] middleware init FAILED | {self.debug_context} | error={exc!r}")
            logger.exception("[MERCHANT DEBUG] middleware init FAILED | %s", self.debug_context)
            raise
        print(f"[MERCHANT DEBUG] middleware initialized | {self.debug_context}")
        logger.warning("[MERCHANT DEBUG] middleware initialized | %s", self.debug_context)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not request.path.startswith("/merchant-api/public/merchant/"):
            return None

        print(
            f"[MERCHANT DEBUG] request entered | {self.debug_context} | path={request.path!r} "
            f"| content_type={request.content_type!r} | content_length={request.META.get('CONTENT_LENGTH')!r}",
        )
        logger.warning(
            "[MERCHANT DEBUG] request entered | %s | path=%s | content_type=%s | content_length=%s",
            self.debug_context, request.path, request.content_type, request.META.get("CONTENT_LENGTH"),
        )
        qa_log_marker = getattr(settings, "DERIDATA_MERCHANT_GATEWAY_QA_LOG_MARKER", None)
        if qa_log_marker:
            logger.warning(
                "[DERIDATA MERCHANT QA ONLY] marker=%s | settings_module=%s",
                qa_log_marker,
                settings.SETTINGS_MODULE,
            )

        stage = "read_body"
        body_length = None
        try:
            raw_body = request.body
            body_length = len(raw_body)
            stage = "decode_utf8"
            decoded_body = raw_body.decode("utf-8")
            stage = "parse_json"
            body = json.loads(decoded_body)
        except Exception as exc:
            print(
                f"[MERCHANT DEBUG] status=400 | {self.debug_context} | stage={stage} | body_bytes={body_length} "
                f"| error_type={type(exc)} | error={str(exc)!r}",
            )
            logger.exception(
                "[MERCHANT DEBUG] status=400 | %s | stage=%s | body_bytes=%s | failed to read or parse request JSON",
                self.debug_context, stage, body_length,
            )
            return JsonResponse({"error": "Invalid JSON body"}, status=400)

        print(
            f"[MERCHANT DEBUG] JSON parsed | {self.debug_context} | body_bytes={body_length} | body_type={type(body)}",
        )

        if request.path == "/merchant-api/public/merchant/v2/calculator/" and isinstance(body, dict):
            logged_payload = {
                key: '[REDACTED]' if key.lower() in ('checksum', 'secret_key', 'password', 'token', 'authorization') else value
                for key, value in body.items()
            }
            logger.warning("[MERCHANT V2 calculator] gateway request | body=%s", logged_payload)

        merchant_id       = body.get("merchant_id")
        received_checksum = body.get("checksum")
        uuid              = body.get("uuid")

        if not merchant_id or not received_checksum or not uuid:
            missing_fields = [name for name in ("merchant_id", "checksum", "uuid") if not body.get(name)]
            print(f"[MERCHANT DEBUG] status=400 | {self.debug_context} | missing_fields={missing_fields!r}")
            logger.warning(
                "[MERCHANT DEBUG] status=400 | %s | missing_fields=%s",
                self.debug_context, missing_fields,
            )
            return JsonResponse({"error": "merchant_id or checksum or uuid missing"}, status=400)

        try:
            merchant = merchants.objects.get(id=merchant_id)
        except merchants.DoesNotExist:
            return JsonResponse({"error": "Invalid merchant_id"}, status=401)

        # Real client IP: waitress sets REMOTE_ADDR from X-Forwarded-For
        # (--trusted-proxy=127.0.0.1 --trusted-proxy-count=3: client, CloudFront, ALB)
        client_ip = _clean_ip(request.META.get("REMOTE_ADDR"))

        # IP whitelist check
        if merchant.ip_whitelist_enabled:
            authorized_ips = {_clean_ip(ip) for ip in (merchant.public_ip or "").split(",")} - {None}
            if client_ip not in authorized_ips:
                logger.warning("IP REJECT merchant=%s client_ip=%r allowed=%r", merchant_id, client_ip, authorized_ips)
                return JsonResponse({"error": "IP not authorized."}, status=401)

        # Build message
        if merchant.ip_whitelist_enabled:
            message = f"{uuid}|{merchant_id}|{merchant.merchant_name}|{merchant.merchant_email}|{merchant.public_ip}"
        else:
            message = f"{uuid}|{merchant_id}|{merchant.merchant_name}|{merchant.merchant_email}"

        is_valid = verify_checksum(message, merchant.secret_key, received_checksum)
        logger.warning(
            "[MERCHANT V2] checksum result | merchant_id=%s | uuid=%s | valid=%s | path=%s",
            merchant_id,
            uuid,
            is_valid,
            request.path,
        )
        if not is_valid:
            logger.warning(
                "CHECKSUM FAIL merchant_id=%s | merchant_name=%s | merchant_email=%s",
                merchant_id,
                merchant.merchant_name,
                merchant.merchant_email,
            )
            return JsonResponse({"error": "Invalid checksum"}, status=401)

        logger.info(
            "CHECKSUM VERIFIED merchant_id=%s | merchant_name=%s | merchant_email=%s",
            merchant_id,
            merchant.merchant_name,
            merchant.merchant_email,
        )

        if request.path.endswith("/calculator/"):
            try:
                logger.warning("[MERCHANT V2 calculator] reserve_uuid | merchant_id=%s | uuid=%s", merchant_id, uuid)
                if not reserve_uuid(merchant_id, uuid):
                    logger.error("[MERCHANT V2 calculator] UUID REPLAYED | merchant_id=%s | uuid=%s", merchant_id, uuid)
                    return JsonResponse({"error": "Request UUID has already been used"}, status=409)
                logger.info("[MERCHANT V2 calculator] UUID RESERVED | merchant_id=%s | uuid=%s", merchant_id, uuid)
            except ReplayStoreUnavailable:
                logger.exception("[MERCHANT V2] replay store unavailable | merchant_id=%s | uuid=%s", merchant_id, uuid)
                return JsonResponse({"error": "Authentication service temporarily unavailable"}, status=503)

        # Attach merchant to request for local context
        request.merchant = merchant
        request._merchant_start_time = time.time()

        # Per-merchant burst throttle
        if merchant.throttle_enabled:
            throttle = MerchantBurstThrottle()
            if not throttle.allow_request(request, view_func):
                wait        = throttle.wait()
                retry_after = max(1, int(wait) + 1) if wait else throttle.block_seconds
                return JsonResponse(
                    {"error": f"Too many requests. Merchant blocked. Try again in {retry_after} seconds."},
                    status=429,
                    headers={"Retry-After": str(retry_after)},
                )

        return None

    def process_response(self, request, response):
        if request.path == "/merchant-api/public/merchant/v2/calculator/":
            response_body = '<streaming response>' if response.streaming else response.content.decode('utf-8', errors='replace')
            logger.warning(
                "[MERCHANT V2 calculator] gateway response | pid=%s | status=%s | body=%s",
                os.getpid(), response.status_code, response_body,
            )
        return response
