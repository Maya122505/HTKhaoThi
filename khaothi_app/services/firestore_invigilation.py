"""Native confirmation of a single invigilation assignment."""
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter

from ..models import AuditLog, PhanCongCoiThi
from ..management.commands.firestore_migrate import collection_name, document_id
from .firebase_client import get_firestore_client

CONFIRMATION_COLLECTION = 'khaothi_native_invigilation_confirmations'


class ConfirmationConflict(ValueError):
    pass


def _identity(row):
    return (row['assignment_id'], row['can_bo_id'], row['lich_thi_id'], parse_datetime(row['created_at']))


def _assignment_identity(assignment):
    return (assignment.pk, assignment.can_bo_id, assignment.lich_thi_id, assignment.created_at)


def _confirm(tx, assignment_ref, confirmation_ref, proposed):
    assignment = assignment_ref.get(transaction=tx)
    confirmation = confirmation_ref.get(transaction=tx)
    if confirmation.exists:
        record = confirmation.to_dict()
        if _identity(record) != _identity(proposed) or record['actor_id'] != proposed['actor_id']:
            raise ConfirmationConflict('Phân công không khớp bản xác nhận.')
        return record
    if not assignment.exists:
        raise ConfirmationConflict('Phân công chưa đồng bộ. Vui lòng tải lại.')
    row = assignment.to_dict()
    source = {**row, 'assignment_id': int(row['_source_pk'])}
    if _identity(source) != _identity(proposed) or row['trang_thai'] != 'HieuLuc' or row['is_confirmed']:
        raise ConfirmationConflict('Phân công không còn ở trạng thái cho phép xác nhận.')
    tx.create(confirmation_ref, proposed)
    return proposed


def confirm(assignment, actor):
    client = get_firestore_client()
    key = document_id(assignment.pk)
    source = client.collection(collection_name(PhanCongCoiThi)).document(key)
    reference = client.collection(CONFIRMATION_COLLECTION).document(key)
    proposed = {'assignment_id': assignment.pk, 'can_bo_id': assignment.can_bo_id, 'lich_thi_id': assignment.lich_thi_id,
                'created_at': assignment.created_at.isoformat(), 'actor_id': actor.pk,
                'confirmed_at': timezone.now().isoformat(), 'projected': False}
    return transactional(_confirm)(client.transaction(), source, reference, proposed)


def project_confirmation(record):
    with transaction.atomic():
        assignment = PhanCongCoiThi.objects.select_for_update().filter(pk=record['assignment_id']).first()
        if not assignment or _assignment_identity(assignment) != _identity(record):
            raise ConfirmationConflict('Không tìm thấy phân công gốc của bản xác nhận.')
        when = parse_datetime(record['confirmed_at'])
        if not assignment.is_confirmed:
            assignment.is_confirmed = True
            assignment.ngay_xac_nhan = when
            assignment.save(update_fields=['is_confirmed', 'ngay_xac_nhan', 'updated_at'])
            audit = AuditLog.objects.create(actor_id=record['actor_id'], action=f'Xác nhận phân công coi thi {assignment.pk}')
            AuditLog.objects.filter(pk=audit.pk).update(timestamp=when)
        elif assignment.ngay_xac_nhan != when:
            raise ConfirmationConflict('Phân công đã có bản xác nhận khác.')
        transaction.on_commit(lambda: get_firestore_client().collection(CONFIRMATION_COLLECTION).document(document_id(assignment.pk)).update({'projected': True}), robust=True)
    return assignment


def recover_confirmations():
    collection = get_firestore_client().collection(CONFIRMATION_COLLECTION)
    import logging
    logger = logging.getLogger(__name__)
    for snapshot in collection.where(filter=FieldFilter('projected', '==', False)).stream():
        try:
            project_confirmation(snapshot.to_dict())
        except ConfirmationConflict:
            logger.error('Native confirmation %s has no matching assignment; retained for reconciliation', snapshot.id)


def overlay_confirmations(assignments):
    rows = {row['_source_pk']: row for row in assignments if not row['is_confirmed']}
    if not rows:
        return
    client = get_firestore_client()
    collection = client.collection(CONFIRMATION_COLLECTION)
    keys = list(rows)
    for offset in range(0, len(keys), 100):
        references = [collection.document(document_id(key)) for key in keys[offset:offset + 100]]
        for snapshot in client.get_all(references):
            if not snapshot.exists:
                continue
            confirmation = snapshot.to_dict()
            row = rows.get(confirmation['assignment_id'])
            if row and _identity({**row, 'assignment_id': row['_source_pk']}) == _identity(confirmation):
                row.update(is_confirmed=True, ngay_xac_nhan=confirmation['confirmed_at'])
