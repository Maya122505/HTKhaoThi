"""Firestore transactions for personal and shared reminder settings."""
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter

from .firebase_client import get_firestore_client


COLLECTION = 'khaothi_personal_reminder_state'
AUDIT_COLLECTION = 'khaothi_native_reminder_audit'


class ReminderConflict(ValueError):
    pass


def personal_states(owner_id):
    collection = get_firestore_client().collection(COLLECTION)
    result = {}
    for owner in (owner_id, None):
        for snapshot in collection.where(filter=FieldFilter('owner_id', '==', owner)).stream():
            row = snapshot.to_dict()
            if row['owner_id'] != owner:
                continue
            result[(row['key'], owner)] = SimpleNamespace(
                state=row['state'], updated=parse_datetime(row['updated']),
                until=parse_datetime(row['until']) if row.get('until') else None,
            )
    return result


def _change(tx, reference, *, key, owner_id, action, until, expected, legacy_version,
            companion=None, companion_expected=None, companion_legacy='-', audit_reference=None, audit=None):
    snapshot = reference.get(transaction=tx)
    current = snapshot.to_dict() if snapshot.exists else None
    if current and (current['key'] != key or current['owner_id'] != owner_id):
        raise ReminderConflict('Trạng thái nhắc hạn không khớp người dùng.')
    version = current['updated'] if current else legacy_version
    if version != expected:
        raise ReminderConflict('Mốc hoặc trạng thái đã đổi. Tải lại thông báo.')
    if companion is not None:
        other = companion.get(transaction=tx)
        other_version = other.to_dict()['updated'] if other.exists else companion_legacy
        if other_version != companion_expected:
            raise ReminderConflict('Mốc hoặc trạng thái đã đổi. Tải lại thông báo.')
    now = timezone.now()
    previous = parse_datetime(version) if version != '-' else None
    if previous and now <= previous:
        now = previous + timedelta(microseconds=1)
    tx.set(reference, {'key': key, 'owner_id': owner_id, 'state': action,
                       'until': until.isoformat() if until else None, 'updated': now.isoformat()})
    if audit_reference is not None:
        audit_record = {**audit, 'timestamp': now.isoformat()}
        tx.create(audit_reference, audit_record)
        return audit_record


def state_id(key, owner_id):
    return sha256(f'{owner_id}:{key}'.encode()).hexdigest()


def change_personal(key, owner_id, action, until, expected, legacy_version, *, shared_expected=None, shared_legacy='-'):
    if action not in ('read', 'reset', 'later'):
        raise ReminderConflict('Thao tác nhắc hạn cá nhân không hợp lệ.')
    client = get_firestore_client()
    collection = client.collection(COLLECTION)
    reference = collection.document(state_id(key, owner_id))
    companion = collection.document(state_id(key, None)) if shared_expected is not None else None
    transactional(_change)(client.transaction(), reference, key=key, owner_id=owner_id,
                           action=action, until=until, expected=expected, legacy_version=legacy_version,
                           companion=companion, companion_expected=shared_expected, companion_legacy=shared_legacy)


def change_shared(key, actor_id, action, expected, legacy_version, *, personal_expected, personal_legacy, detail):
    if action not in ('pause', 'resume'):
        raise ReminderConflict('Thao tác nhắc hạn chung không hợp lệ.')
    client = get_firestore_client()
    collection = client.collection(COLLECTION)
    reference = collection.document(state_id(key, None))
    companion = collection.document(state_id(key, actor_id))
    audit_id = sha256(f'{key}:{expected}:{actor_id}:{action}'.encode()).hexdigest()
    audit_ref = client.collection(AUDIT_COLLECTION).document(audit_id)
    record = transactional(_change)(client.transaction(), reference, key=key, owner_id=None, action=action,
                                    until=None, expected=expected, legacy_version=legacy_version,
                                    companion=companion, companion_expected=personal_expected, companion_legacy=personal_legacy,
                                    audit_reference=audit_ref, audit={'actor_id': actor_id, 'action': detail, 'key': key, 'projected': False})
    return audit_id, record


def project_audit(event_id, record):
    """Idempotently expose the native audit through existing AuditLog consumers."""
    from django.db import connection, transaction
    from ..models import AuditLog

    with transaction.atomic():
        with connection.cursor() as cursor:
            if connection.vendor == 'sqlite':
                cursor.execute('INSERT OR IGNORE INTO khaothi_native_reminder_audit_receipt(event_id) VALUES (%s)', [event_id])
            else:
                cursor.execute('INSERT INTO khaothi_native_reminder_audit_receipt(event_id) VALUES (%s) ON CONFLICT (event_id) DO NOTHING', [event_id])
            created = cursor.rowcount == 1
            if created:
                audit = AuditLog.objects.create(actor_id=record['actor_id'], action=record['action'])
                AuditLog.objects.filter(pk=audit.pk).update(timestamp=parse_datetime(record['timestamp']))
                cursor.execute('UPDATE khaothi_native_reminder_audit_receipt SET audit_id=%s WHERE event_id=%s', [audit.pk, event_id])
        transaction.on_commit(lambda: get_firestore_client().collection(AUDIT_COLLECTION).document(event_id).update({'projected': True}), robust=True)
    return created


def recover_audits(*, pending_only=True):
    collection = get_firestore_client().collection(AUDIT_COLLECTION)
    query = collection.where(filter=FieldFilter('projected', '==', False)) if pending_only else collection
    return sum(project_audit(doc.id, doc.to_dict()) for doc in query.stream())
