"""Generic savepoint-based Firestore-first transaction planner.

Executes existing Django domain logic inside a rolled-back savepoint, captures
the exact document diffs and audit records, commits them atomically to Cloud
Firestore with optimistic checks, and replays them into the local SQLite
projection via ``firestore_attendance.project``.
"""
from uuid import uuid4

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from ..models import AuditLog
from .firestore_attendance import AttendanceConflict, project
from .firestore_reconciliation import _change, _commit
from .firestore_scores import _snapshot, lock_writer


def _snapshot_groups(specs):
    groups = []
    for spec in specs:
        if len(spec) == 2:
            model, filters = spec
            fields = None
            full = True
        else:
            model, filters, fields = spec
            full = fields is None
        groups.append(_snapshot(model, full=full, fields=fields, **filters))
    return groups


def _index(groups):
    result = {}
    for group in groups:
        for key, data in group['rows'].items():
            result[(group['model'], key)] = data
    return result


def execute_native(kind, actor, *, tracked, execute, extra_checks=(), allow_delete=False):
    """Plan, commit to Firestore, and replay into SQLite.

    ``tracked`` is an ordered sequence of ``(Model, filters_dict)`` pairs
    ordered parents-before-children so FK constraints hold on replay.
    ``extra_checks`` is an optional sequence of ``(Model, filters_dict)`` or
    ``(Model, filters_dict, fields_list)`` preconditions checked in Firestore.
    """
    lock_writer()
    before_specs = tracked() if callable(tracked) else tracked
    before_tracked = _snapshot_groups(before_specs)
    extra = _snapshot_groups(extra_checks)
    old_rows = _index(before_tracked)

    last_audit = AuditLog.objects.aggregate(last=Max('pk'))['last'] or 0
    with transaction.atomic():
        result = execute()
        after_specs = tracked() if callable(tracked) else tracked
        after_tracked = _snapshot_groups(after_specs)
        new_rows = _index(after_tracked)
        audits = list(
            AuditLog.objects.filter(pk__gt=last_audit)
            .order_by('pk')
            .values_list('action', flat=True)
        )
        transaction.set_rollback(True)

    all_specs = [*before_specs, *after_specs]
    model_map = {model.__name__: model for model, _ in all_specs}
    order = list(dict.fromkeys(model.__name__ for model, _ in all_specs))

    deleted_keys = set(old_rows) - set(new_rows)
    if deleted_keys and not allow_delete:
        raise AttendanceConflict('Thao tác không được phép xóa hồ sơ đã lưu.')

    event = {
        'event_id': uuid4().hex,
        'kind': kind,
        'use_reconciliation': True,
        'timestamp': timezone.now().isoformat(),
        'projected': False,
        'actor_id': actor.pk if getattr(actor, 'pk', None) else None,
        'checks': [*extra, *before_tracked],
        'changes': [],
        'audits': audits,
    }

    # Deletions: children before parents.
    for name in reversed(order):
        model = model_map[name]
        for (row_model, key) in sorted(deleted_keys):
            if row_model == name:
                typed_pk = model._meta.pk.to_python(key)
                _change(event, model, typed_pk, None, new=False, deleted=True)

    # Creations and updates: parents before children.
    for name in order:
        model = model_map[name]
        for (row_model, key), data in new_rows.items():
            if row_model != name:
                continue
            old = old_rows.get((row_model, key))
            if old != data:
                typed_pk = model._meta.pk.to_python(key)
                _change(event, model, typed_pk, data, new=old is None)

    if not event['changes'] and not event['audits']:
        return None, result

    _commit(event)
    project(event)
    return event, result
