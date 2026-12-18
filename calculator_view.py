import logging
from datetime import datetime
from rest_framework.views import APIView
from ..utilities.helper import (fail, succeed, resolve_did, call_user_api,
                                check_merchant_limit, reformat_date)
from ..serializers.calculator import (
    MerchantRequestCalculatorSerializer, MerchantResponseCalculatorSummarySerializer)

logger = logging.getLogger(__name__)
API_NAME = 'calculator'
USER_FIELDS = ['yield_to_price', 'cashflow_shut_flag', 'selected_yield',
               'ytc', 'ytm', 'ytp', 'amount', 'clean_price', 'dirty_price', 'decimal']


class MerchantCalculatorV2View(APIView):
    authentication_classes = []
    permission_classes = []

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        logger.warning(
            "[MERCHANT V2 calculator] response | status=%s | body=%s",
            response.status_code, getattr(response, 'data', None),
        )
        return response

    def post(self, request):
        merchant = getattr(request, 'merchant', None)
        isin = None
        try:
            logged_payload = {
                key: '[REDACTED]' if key.lower() in ('checksum', 'secret_key', 'password', 'token', 'authorization') else value
                for key, value in request.data.items()
            }
            logger.warning("[MERCHANT V2 calculator] request | body=%s", logged_payload)
            serializer = MerchantRequestCalculatorSerializer(data=request.data)
            if not serializer.is_valid():
                logger.error("[MERCHANT V2 calculator] validation failed | errors=%s", serializer.errors)
                return fail(request, merchant, API_NAME, None, serializer.errors, 400)
            vd = serializer.validated_data
            isin = vd['isin']

            if vd.get('type_field') != 'cashflow':
                return fail(request, merchant, API_NAME, isin,
                            {"message": "Invalid type. Must be 'cashflow'."}, 400)
            for f in ('value_date', 'amount', 'yield_to_price', 'selected_yield'):
                if vd.get(f) is None:
                    return fail(request, merchant, API_NAME, isin,
                                {"message": f"{f} is required for type cashflow."}, 400)

            allowed, msg = check_merchant_limit(merchant, isin, API_NAME)
            if not allowed:
                return fail(request, merchant, API_NAME, isin, {"message": msg}, 429)

            did = resolve_did(isin)
            if not did:
                return fail(request, merchant, API_NAME, isin,
                            {"message": f"No record found for ISIN: {isin}"}, 404)

            payload = {k: vd.get(k) for k in USER_FIELDS if vd.get(k) is not None}
            payload['did'] = did
            payload['cashflow_shut_flag'] = bool(vd.get('cashflow_shut_flag', False))
            payload['value_date'] = vd['value_date'].strftime('%d-%m-%Y')  # user serializer format

            logger.warning("[MERCHANT V2 calculator] cashflow2 request | body=%s", payload)
            status_code, data = call_user_api(
                "/api/public/auth/v1/cashflow2/", payload, timeout=90)
            logger.warning("[MERCHANT V2 calculator] cashflow2 response | status=%s | body=%s", status_code, data)
            if status_code is None:
                logger.error("[MERCHANT V2 calculator] internal API connection failed | isin=%s", isin)
                return fail(request, merchant, API_NAME, isin,
                            {"error": "Failed to connect to main application"}, 502)
            if status_code != 200:
                logger.error("[MERCHANT V2 calculator] internal API failed | isin=%s | status=%s | data=%s", isin, status_code, data)
                msg_txt = (data or {}).get('message', '')
                if 'did' in msg_txt.lower() and 'not available' in msg_txt:
                    data['message'] = f"Cashflow file is not available for ISIN {isin}"
                return fail(request, merchant, API_NAME, isin,
                            data or {"error": "Upstream error"}, status_code)

            for row in data.get('cashflows', []) or []:
                row['cash_flow_dates'] = reformat_date(row.get('cash_flow_dates'))

            summary = MerchantResponseCalculatorSummarySerializer(
                data.get('summary') or {}).data
            return succeed(request, merchant, API_NAME, isin, {
                "summary": summary,
                "cashflows": data.get('cashflows') or [],
                "cashflow_shut_flag": data.get('cashflow_shut_flag'),
                "shut_period_message": data.get('shut_period_message'),
                "record_date": reformat_date(data.get('record_date_im'), in_fmt='%d-%m-%Y', out_fmt='%d-%b-%Y'),
                # copy_table dropped — site-only
            })

        except Exception as e:
            logger.exception("[MERCHANT V2 calculator] exception | isin=%s", isin)
            logger.error(f"[MERCHANT CALCULATOR V2] error | error={str(e)}")
            return fail(request, merchant, API_NAME, isin,
                        {"error": f"An error occurred: {str(e)}"}, 500)
