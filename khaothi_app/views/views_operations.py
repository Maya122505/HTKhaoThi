from datetime import timedelta
from hashlib import sha256

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.response import Response

from ..models import (
    AccessEvent,
    AuditLog,
    CauHinhThoiGianDotThi,
    DeadlineState,
    KyThi,
    SemesterArchive,
    User,
)
from ..services.exam_backup import root_dir
from ..services.scheduling import semester_code
from .views_common import RoleAPIView
from ..services.firestore_repository import FirestoreRepository

DEADLINES = {
    "tg_nop_de_thi": ("Nộp đề thi", ("gv", "dvcm", "tkt")),
    "tg_nhap_diem_tp": ("Nhập điểm thành phần", ("gv", "tkt")),
    "tg_cau_hinh_trong_so": ("Cấu hình trọng số", ("dvcm", "cvht")),
    "tg_chot_dieu_kien_thi": ("Chốt điều kiện dự thi", ("tkt", "ldp")),
    "tg_chot_quy_doi": ("Chốt quy đổi", ("tkt", "ldp")),
    "tg_bat_dau_nhap": ("Mở nhập điểm", ("gv", "tkct", "dvcm", "tkt")),
    "tg_khoa_cong_nhap": ("Khóa nhập điểm", ("gv", "tkct", "dvcm", "tkt")),
    "tg_cong_bo_diem": ("Công bố điểm", ("tkt", "ldp")),
    "tg_mo_nhan_don_pk": ("Mở nhận đơn phúc khảo", ("tkt", "ldp")),
    "tg_khoa_nhan_don_pk": ("Khóa nhận đơn phúc khảo", ("tkt", "ldp")),
    "han_chot_cham_pk": ("Chốt chấm phúc khảo", ("gv", "tkct", "dvcm", "tkt", "ldp")),
}


def reminders(user, now):
    admin = user.role == "cvht"
    closed = set(
        SemesterArchive.objects.filter(reopened_at=None).values_list("year", "term")
    )
    states = {
        (item.key, item.owner_id): item
        for item in DeadlineState.objects.filter(Q(owner=user) | Q(owner=None))
    }
    if settings.FIREBASE_NATIVE_REMINDERS:
        from ..services.firestore_reminders import personal_states
        states.update(personal_states(user.pk))
    items = []
    # Empty and null periods are the same scope in the existing configuration API.
    closed_exams = KyThi.objects.annotate(period=Coalesce('dot_thi', Value(''))).filter(
        nam_hoc=OuterRef('nam_hoc'), hoc_ky=OuterRef('hoc_ky'),
        period=OuterRef('dot_thi'), trang_thai='DaKetThuc')
    for row in CauHinhThoiGianDotThi.objects.annotate(
        has_closed_exam=Exists(closed_exams)
    ).filter(has_closed_exam=False).order_by("pk"):
        if (row.nam_hoc, semester_code(row.hoc_ky)) in closed:
            continue
        for field, (label, roles) in DEADLINES.items():
            due = getattr(row, field)
            if not due or (not admin and user.role not in roles):
                continue
            if due < now - timedelta(days=7) or (
                not admin and due > now + timedelta(hours=settings.EXAM_REMINDER_HOURS)
            ):
                continue
            key = sha256(f"{row.pk}:{field}:{due.isoformat()}".encode()).hexdigest()
            personal = states.get((key, user.pk))
            global_state = states.get((key, None))
            paused = bool(global_state and global_state.state == "pause")
            if paused and not admin:
                continue
            state = "unread"
            until = None
            if personal:
                if personal.state == "read" and not personal.updated < due <= now:
                    state = "read"
                if personal.state == "later" and personal.until > now:
                    state = "later"
                    until = personal.until
            if (
                due > now + timedelta(hours=settings.EXAM_REMINDER_HOURS)
                and state == "unread"
            ):
                state = "upcoming"
            items.append(
                {
                    "key": key,
                    "title": label,
                    "scope": f"{row.nam_hoc} · HK {semester_code(row.hoc_ky)} · {row.dot_thi}",
                    "due": due,
                    "overdue": due <= now,
                    "paused": paused,
                    "state": state,
                    "until": until,
                    "roles": roles if admin else None,
                    "version": "|".join(
                        x.updated.isoformat() if x else "-"
                        for x in (personal, global_state)
                    ),
                }
            )
    return sorted(items, key=lambda x: x["due"])


class ReminderAPI(RoleAPIView):
    required_roles = ("cvht", "gv", "ldp", "dvcm", "tkt", "tkct")

    def get(self, request):
        if settings.FIREBASE_NATIVE_REMINDERS:
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            from ..services.firebase_client import FirebaseConfigurationError
            try:
                items = reminders(request.user, timezone.now())
            except (GoogleAPICallError, RetryError, FirebaseConfigurationError):
                return Response({'error': 'Tạm thời chưa đọc được trạng thái nhắc hạn.'}, status=503)
            return Response({'items': items, 'hours': settings.EXAM_REMINDER_HOURS}, headers={'Cache-Control': 'no-store'})
        if getattr(settings, 'FIREBASE_READS', False):
            now = timezone.now()
            states = FirestoreRepository(DeadlineState).list()
            state_map = {(row.get('key'), row.get('owner_id')): row for row in states}
            configs = FirestoreRepository(CauHinhThoiGianDotThi).list()
            admin = request.user.role == 'cvht'
            closed = {(row['year'], row['term']) for row in FirestoreRepository(SemesterArchive).list() if not row.get('reopened_at')}
            closed_exams = {(row['nam_hoc'], row['hoc_ky'], row.get('dot_thi') or '') for row in FirestoreRepository(KyThi).list(filters={'trang_thai': 'DaKetThuc'})}
            items = []
            for config in configs:
                if (config['nam_hoc'], semester_code(config['hoc_ky'])) in closed or (config['nam_hoc'], config['hoc_ky'], config.get('dot_thi') or '') in closed_exams:
                    continue
                for field, (label, roles) in DEADLINES.items():
                    raw_due = config.get(field)
                    due = parse_datetime(raw_due) if isinstance(raw_due, str) else raw_due
                    if not due:
                        continue
                    if timezone.is_naive(due):
                        due = timezone.make_aware(due)
                    if request.user.role not in roles and request.user.role != 'cvht':
                        continue
                    if due < now - timedelta(days=7) or (not admin and due > now + timedelta(hours=settings.EXAM_REMINDER_HOURS)):
                        continue
                    key = sha256(f"{config.get('_source_pk')}:{field}:{due.isoformat()}".encode()).hexdigest()
                    personal = state_map.get((key, request.user.pk))
                    global_state = state_map.get((key, None))
                    paused = bool(global_state and global_state.get('state') == 'pause')
                    if paused and request.user.role != 'cvht':
                        continue
                    state, until = 'unread', None
                    if personal:
                        updated = parse_datetime(personal['updated'])
                        snooze = parse_datetime(personal['until']) if personal.get('until') else None
                        if personal.get('state') == 'read' and not updated < due <= now:
                            state = 'read'
                        if personal.get('state') == 'later' and snooze and snooze > now:
                            state, until = 'later', snooze
                    if due > now + timedelta(hours=settings.EXAM_REMINDER_HOURS) and state == 'unread':
                        state = 'upcoming'
                    items.append({
                        'key': key, 'title': label,
                        'scope': f"{config.get('nam_hoc')} · HK {semester_code(config.get('hoc_ky'))} · {config.get('dot_thi')}",
                        'due': due, 'overdue': due <= now, 'paused': paused,
                        'state': state, 'until': until, 'roles': roles if request.user.role == 'cvht' else None,
                        'version': '|'.join(parse_datetime(row['updated']).isoformat() if row else '-' for row in (personal, global_state)),
                    })
            return Response({'items': sorted(items, key=lambda item: item['due']), 'hours': settings.EXAM_REMINDER_HOURS}, headers={'Cache-Control': 'no-store'})
        return Response(
            {
                "items": reminders(request.user, timezone.now()),
                "hours": settings.EXAM_REMINDER_HOURS,
            },
            headers={"Cache-Control": "no-store"},
        )

    @transaction.atomic
    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or data.get("action") not in (
            "read",
            "reset",
            "later",
            "pause",
            "resume",
        ):
            return Response({"error": "Thao tác không hợp lệ."}, status=400)
        action = data["action"]
        shared = action in ("pause", "resume")
        if shared and request.user.role != "cvht":
            return Response(
                {"error": "Chỉ CVHT được điều chỉnh nhắc hạn chung."}, status=403
            )
        now = timezone.now()
        from google.api_core.exceptions import GoogleAPICallError, RetryError
        from ..services.firebase_client import FirebaseConfigurationError
        try:
            item = next((x for x in reminders(request.user, now) if x['key'] == data.get('key')), None)
        except (GoogleAPICallError, RetryError, FirebaseConfigurationError):
            return Response({'error': 'Tạm thời chưa đọc được trạng thái nhắc hạn.'}, status=503)
        if not item or data.get("version") != item["version"]:
            return Response(
                {"error": "Mốc hoặc trạng thái đã đổi. Tải lại thông báo."}, status=409
            )
        until = None
        if action == "later":
            try:
                until = parse_datetime(str(data.get("until", "")))
            except (ValueError, OverflowError):
                until = None
            if not until or timezone.is_naive(until) or not now < until <= item["due"]:
                return Response(
                    {"error": "Chọn giờ nhắc sau hiện tại và không quá hạn."},
                    status=400,
                )
        if shared:
            reason = data.get("reason")
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
                return Response({"error": "Nhập lý do từ 1 đến 500 ký tự."}, status=400)
            if item["paused"] == (action == "pause"):
                return Response({"error": "Trạng thái đã thay đổi."}, status=409)
            detail = f"{action} · {item['title']} · {item['scope']} · {item['due'].isoformat()} · {reason.strip()}"
            if settings.FIREBASE_NATIVE_REMINDERS:
                from ..services.firestore_reminders import change_shared, project_audit, ReminderConflict
                from django.db import DatabaseError
                personal_version, shared_version = item['version'].split('|')
                local = DeadlineState.objects.filter(key=item['key'], owner=None).first()
                personal = DeadlineState.objects.filter(key=item['key'], owner=request.user).first()
                try:
                    audit_id, audit = change_shared(item['key'], request.user.pk, action, shared_version,
                                                    local.updated.isoformat() if local else '-',
                                                    personal_expected=personal_version,
                                                    personal_legacy=personal.updated.isoformat() if personal else '-', detail=detail)
                    project_audit(audit_id, audit)
                except ReminderConflict as exc:
                    return Response({'error': str(exc)}, status=409)
                except (GoogleAPICallError, RetryError, FirebaseConfigurationError, ValueError, DatabaseError):
                    transaction.set_rollback(True)
                    return Response({'error': 'Chưa xác nhận được thao tác nhắc hạn. Vui lòng tải lại.'}, status=503)
                return Response({'ok': True})
            AuditLog.objects.create(
                actor=request.user,
                action=detail,
            )
        elif settings.FIREBASE_NATIVE_REMINDERS:
            from ..services.firestore_reminders import change_personal, ReminderConflict
            legacy = DeadlineState.objects.filter(key=item['key'], owner=request.user).first()
            global_legacy = DeadlineState.objects.filter(key=item['key'], owner=None).first()
            personal_version, shared_version = item['version'].split('|')
            try:
                change_personal(item['key'], request.user.pk, action, until, personal_version,
                                legacy.updated.isoformat() if legacy else '-', shared_expected=shared_version,
                                shared_legacy=global_legacy.updated.isoformat() if global_legacy else '-')
            except ReminderConflict as exc:
                return Response({'error': str(exc)}, status=409)
            except (GoogleAPICallError, RetryError, FirebaseConfigurationError, ValueError):
                return Response({'error': 'Chưa xác nhận được thao tác nhắc hạn. Vui lòng tải lại.'}, status=503)
            return Response({'ok': True})
        DeadlineState.objects.update_or_create(
            key=item["key"],
            owner=None if shared else request.user,
            defaults={"actor": request.user, "state": action, "until": until},
        )
        return Response({"ok": True})


class OperationsAPI(RoleAPIView):
    required_roles = ("cvht",)

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            query = request.query_params
            before = query.get('before', '')
            if before and (not before.isascii() or not before.isdigit() or len(before) > 18):
                return Response({'error': 'Mốc phân trang không hợp lệ.'}, status=400)
            business = query.get('kind') == 'business'
            model = AuditLog if business else AccessEvent
            actor_filter = query.get('actor', '').strip()
            accounts = FirestoreRepository(User)
            filters = {}
            users = {}
            if actor_filter:
                users = {r['_source_pk']: r for r in accounts.list(filters={'username': actor_filter}, limit=1)}
                if users:
                    filters['actor_id'] = next(iter(users))
            logs = [] if actor_filter and not users else FirestoreRepository(model).recent(
                51, before=int(before) if before else None, filters=filters,
                failed=not business and query.get('failed') == '1')
            if not actor_filter:
                users = accounts.get_many(r.get('actor_id') for r in logs[:50])
            result = []
            for row in logs:
                actor = users.get(row.get('actor_id'), {})
                result.append({
                    'id': row.get('_source_pk'),
                    'actor': actor.get('username'),
                    'at': row.get('timestamp') if business else row.get('at'),
                    'detail': row.get('action') if business else f"{row.get('role')} · {row.get('method')} {row.get('endpoint')} · HTTP {row.get('status')}",
                })
            batch = result[:51]
            rows = batch[:50]
        else:
            rows, batch = self.orm_rows(request)
            if isinstance(rows, Response):
                return rows
        root = root_dir()
        try:
            last = max((p.name for p in root.glob('????-??-??*') if (p / 'manifest.json').is_file() and (p / 'db.sqlite3').is_file()), default=None)
        except OSError:
            last = None
        return Response({'rows': rows, 'before': rows[-1]['id'] if len(batch) > 50 else None,
                         'last': last, 'automatic': settings.EXAM_BACKUP_ENABLED,
                         'today': (root / timezone.localdate().isoformat() / 'manifest.json').is_file()}, headers={'Cache-Control': 'no-store'})

    def orm_rows(self, request):
        query = request.query_params
        before = query.get("before", "")
        if before and (
            not before.isascii() or not before.isdigit() or len(before) > 18
        ):
            return Response({"error": "Mốc phân trang không hợp lệ."}, status=400), []
        business = query.get("kind") == "business"
        records = (
            (AuditLog if business else AccessEvent)
            .objects.select_related("actor")
            .order_by("-pk")
        )
        if before:
            records = records.filter(pk__lt=before)
        if query.get("actor"):
            records = records.filter(actor__username=query["actor"].strip())
        if not business and query.get("failed") == "1":
            records = records.filter(status__gte=400)
        batch = list(records[:51])
        rows = [
            {
                "id": r.pk,
                "actor": r.actor.username,
                "at": r.timestamp if business else r.at,
                "detail": r.action
                if business
                else f"{r.role} · {r.method} {r.endpoint} · HTTP {r.status}",
            }
            for r in batch[:50]
        ]
        return rows, batch
