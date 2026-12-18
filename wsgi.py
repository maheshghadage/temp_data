"""
WSGI config for trinity project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.1/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

# os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'trinity.settings')
# application = get_wsgi_application()


env = os.getenv('DJANGO_ENV', 'prod')  # Default to production
os.environ.setdefault('DJANGO_SETTINGS_MODULE', f'trinity.settings.{env}')

is_merchant_service = os.environ.get('DJANGO_SETTINGS_MODULE') == 'microservices.merchant_service.settings'

try:
    application = get_wsgi_application()
except Exception as exc:
    if is_merchant_service:
        print(
            f"[MERCHANT DEBUG] service=merchant_service | WSGI startup FAILED "
            f"| pid={os.getpid()} | error={exc!r}",
            flush=True,
        )
    raise

if is_merchant_service:
    merchant_middleware_initialized = any(
        type(getattr(callback, '__self__', None)).__module__ == 'microservices.merchant_service.middleware'
        and type(getattr(callback, '__self__', None)).__name__ == 'MerchantChecksumMiddleware'
        for callback in application._view_middleware
    )
    print(
        f"[MERCHANT DEBUG] service=merchant_service | WSGI ready "
        f"| merchant_middleware_initialized={merchant_middleware_initialized} "
        f"| settings={os.environ.get('DJANGO_SETTINGS_MODULE')} | pid={os.getpid()}",
        flush=True,
    )
