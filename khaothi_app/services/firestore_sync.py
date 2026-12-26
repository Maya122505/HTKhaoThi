"""Drain the durable SQLite outbox after completed HTTP requests."""
import io
import logging
from threading import Lock
from time import monotonic

from django.conf import settings
from django.core.management import call_command

logger = logging.getLogger(__name__)
_recovery_lock = Lock()
_last_recovery = float('-inf')


def recover_native_projections():
    global _last_recovery
    if not _recovery_lock.acquire(blocking=False):
        return
    try:
        if monotonic() - _last_recovery < 30:
            return
        _last_recovery = monotonic()
        if settings.FIREBASE_NATIVE_REMINDERS:
            try:
                from .firestore_reminders import recover_audits
                recover_audits()
            except Exception:
                logger.exception('Native reminder audit recovery failed; changes retained')
        if settings.FIREBASE_NATIVE_RESULTS:
            try:
                from .firestore_results import recover_receipts
                recover_receipts()
            except Exception:
                logger.exception('Native result receipt recovery failed; changes retained')
        if settings.FIREBASE_NATIVE_INVIGILATION:
            try:
                from .firestore_invigilation import recover_confirmations
                recover_confirmations()
            except Exception:
                logger.exception('Native invigilation confirmation recovery failed; changes retained')
    finally:
        _recovery_lock.release()


class FirestoreSyncMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (settings.FIREBASE_NATIVE_REMINDERS or settings.FIREBASE_NATIVE_RESULTS or settings.FIREBASE_NATIVE_INVIGILATION) and settings.FIREBASE_DUAL_WRITE:
            recover_native_projections()
        if settings.FIREBASE_DUAL_WRITE:
            from django.db import connection
            if connection.vendor == 'sqlite':
                try:
                    call_command('firestore_flush', commit=True, stdout=io.StringIO())
                except Exception:
                    logger.exception('Firestore outbox replay failed; changes retained')
        return response


def register():
    # SQLite triggers capture every committed write, including bulk operations.
    return None
