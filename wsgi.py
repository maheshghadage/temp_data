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

application = get_wsgi_application()
