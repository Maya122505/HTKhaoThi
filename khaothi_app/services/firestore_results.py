"""Native, idempotent acknowledgement of a published result version."""
import hashlib
import json
import logging
from datetime import timezone as utc_timezone

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter

from ..models import GradePublication
from ..management.commands.firestore_migrate import collection_name, document_id
from .firebase_client import get_firestore_client

RECEIPT_COLLECTION = 'khaothi_native_result_receipts'
logger = logging.getLogger(__name__)


class ReceiptConflict(ValueError):
    pass


def publication_fingerprint(version_id, payload, published_at):
    if isinstance(published_at, str):
        published_at = parse_datetime(published_at)
    value = [version_id, payload, published_at.astimezone(utc_timezone.utc).isoformat()]
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _fingerprint(publication):
    return publication_fingerprint(publication.version_id, publication.payload, publication.published_at)


def _acknowledge(tx, publication_ref, receipt_ref, proposed):
    publication = publication_ref.get(transaction=tx)
    receipt = receipt_ref.get(transaction=tx)
    if not publication.exists:
        raise ReceiptConflict('Phiên bản công bố chưa đồng bộ. Vui lòng tải lại.')
    source = publication.to_dict()
    if publication_fingerprint(source['version_id'], source['payload'], source['published_at']) != proposed['fingerprint']:
        raise ReceiptConflict('Phiên bản công bố đã thay đổi. Vui lòng tải lại.')
    if receipt.exists:
        current = receipt.to_dict()
        if any(current[key] != proposed[key] for key in ('publication_id', 'version_id', 'fingerprint', 'receipt')):
            raise ReceiptConflict('Phiên bản không còn hiệu lực hoặc biên nhận khác.')
        return current
    if source.get('receipt') and source['receipt'] != proposed['receipt']:
        raise ReceiptConflict('Phiên bản không còn hiệu lực hoặc biên nhận khác.')
    if source.get('acknowledged_at'):
        proposed = {**proposed, 'acknowledged_at': source['acknowledged_at']}
    tx.create(receipt_ref, proposed)
    return proposed


def acknowledge(publication, receipt):
    client = get_firestore_client()
    key = document_id(publication.pk)
    reference = client.collection(collection_name(GradePublication)).document(key)
    receipt_ref = client.collection(RECEIPT_COLLECTION).document(key)
    proposed = {'publication_id': publication.pk, 'version_id': publication.version_id,
                'fingerprint': _fingerprint(publication), 'receipt': receipt,
                'acknowledged_at': (publication.acknowledged_at or timezone.now()).isoformat(), 'projected': False}
    return transactional(_acknowledge)(client.transaction(), reference, receipt_ref, proposed)


def receipts_for(ids):
    keys = list(dict.fromkeys(ids))
    if not keys:
        return {}
    client = get_firestore_client()
    collection = client.collection(RECEIPT_COLLECTION)
    result = {}
    for offset in range(0, len(keys), 100):
        references = [collection.document(document_id(key)) for key in keys[offset:offset + 100]]
        for snapshot in client.get_all(references):
            if snapshot.exists:
                row = snapshot.to_dict()
                result[row['publication_id']] = row
    return result


def project_receipt(record):
    with transaction.atomic():
        publication = GradePublication.objects.select_for_update().filter(pk=record['publication_id'], version_id=record['version_id']).first()
        if not publication or _fingerprint(publication) != record['fingerprint']:
            raise ReceiptConflict('Biên nhận không khớp phiên bản công bố.')
        if publication.receipt and publication.receipt != record['receipt']:
            raise ReceiptConflict('Biên nhận không khớp dữ liệu hiện có.')
        received = parse_datetime(record['acknowledged_at'])
        if publication.acknowledged_at is None:
            publication.acknowledged_at = received
            publication.receipt = record['receipt']
            publication.save(update_fields=['acknowledged_at', 'receipt'])
        elif publication.acknowledged_at != received:
            raise ReceiptConflict('Thời điểm biên nhận không khớp dữ liệu hiện có.')
        transaction.on_commit(lambda: get_firestore_client().collection(RECEIPT_COLLECTION).document(document_id(publication.pk)).update({'projected': True}), robust=True)
    return publication


def recover_receipts():
    query = get_firestore_client().collection(RECEIPT_COLLECTION).where(filter=FieldFilter('projected', '==', False))
    for snapshot in query.stream():
        try:
            project_receipt(snapshot.to_dict())
        except ReceiptConflict:
            logger.error('Native receipt %s has no matching local publication; retained for reconciliation', snapshot.id)
