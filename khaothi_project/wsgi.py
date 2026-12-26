"""
WSGI config for khaothi_project project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'khaothi_project.settings')

_application = get_wsgi_application()


def application(environ, start_response):
    if not os.environ.get('VERCEL'):
        from khaothi_app.services.exam_backup import start_worker
        start_worker()
    return _application(environ, start_response)


# Vercel Python runtime looks for a module-level ``app`` WSGI callable.
app = application
