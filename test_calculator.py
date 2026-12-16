import base64
import hashlib
import hmac
import uuid

import requests


CALCULATOR_URL = (
    "https://deridata.sodelsolutions.com/"
    "merchant-api/public/merchant/v2/calculator/"
)

# QA sample values.
MERCHANT_ID = 31
MERCHANT_NAME = "REPLACE_WITH_QA_MERCHANT_NAME"
MERCHANT_EMAIL = "REPLACE_WITH_QA_MERCHANT_EMAIL"
MERCHANT_SECRET_KEY = "REPLACE_WITH_QA_MERCHANT_SECRET_KEY"
MICROSERVICE_SECRET = "REPLACE_WITH_QA_MICROSERVICE_SECRET"


def create_checksum(request_uuid):
    message = f"{request_uuid}|{MERCHANT_ID}|{MERCHANT_NAME}|{MERCHANT_EMAIL}"
    return base64.b64encode(
        hmac.new(
            MERCHANT_SECRET_KEY.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256,
        ).digest()
    ).decode("utf-8")


request_uuid = str(uuid.uuid4())

payload = {
    "merchant_id": MERCHANT_ID,
    "uuid": request_uuid,
    "checksum": create_checksum(request_uuid),
    "isin": "INE007N07041",
    "value_date": "2026-12-16",
    "amount": 1,
    "yield_to_price": True,
    "selected_yield": "ytm",
    "ytm": 8.5,
    "ytc": None,
    "ytp": None,
    "clean_price": None,
    "cashflow_shut_flag": False,
    "type_field": "cashflow",
    "decimal": 6,
}

response = requests.post(
    CALCULATOR_URL,
    json=payload,
    headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Microservice-Secret": MICROSERVICE_SECRET,
    },
    timeout=90,
)

print(f"HTTP {response.status_code}")
print(response.text)
