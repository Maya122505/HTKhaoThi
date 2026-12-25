from pathlib import PurePosixPath
from urllib.parse import urlencode

from django.core.files.storage import default_storage
from django.urls import reverse


def can_read_receipt(user, receipt):
    return user.is_authenticated and (
        user.role in ('tkt', 'ldp', 'cvht')
        or user.pk in (receipt.nguoi_giao_id, receipt.nguoi_nhan_id)
    )


def receipt_attachment(receipt):
    field = receipt.bien_ban_giao_nhan
    if not field:
        return None
    return {
        'name': PurePosixPath(field.name).name,
        'url': reverse('handover_file') + '?' + urlencode({'id': receipt.pk}),
    }


def open_receipt_file(receipt):
    field = receipt.bien_ban_giao_nhan
    name = field.name or ''
    if '..' in PurePosixPath(name).parts or chr(92) in name:
        raise FileNotFoundError
    if name.startswith('handover/'):
        return field.storage.open(name, 'rb')
    # Existing receipts keep their original storage key.
    if name.startswith('bien_ban_giao_nhan/'):
        return default_storage.open(name, 'rb')
    raise FileNotFoundError
