from secrets import compare_digest

from django.conf import settings
from django.db import transaction, connection, DatabaseError
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import BangDiemHocPhan, GradeAdjustment, GradePublication, GradeVersion, LopHocPhan, SinhVien, GiangVien
from ..services.component_grades import GradeError
from ..services.results import OPEN, change_result
from .views_common import RoleAPIView, apply_native_plan
from ..services.firestore_repository import FirestoreRepository


def enabled():
    return bool(
        settings.RESULTS_TOKEN
        and settings.RESULTS_TOKEN
        not in (settings.MIS_CATALOG_TOKEN, settings.STUDENT_PORTAL_TOKEN)
    )


def version_data(v):
    pub = getattr(v, "publication", None)
    return dict(
        id=v.pk,
        event=v.event,
        actor=v.actor_id,
        at=v.created_at,
        **v.snapshot,
        published=pub.published_at if pub else None,
        received=pub.acknowledged_at if pub else None,
        receipt=pub.receipt if pub else "",
        publisher=pub.published_by_id if pub else None,
        changes=[
            {
                "id": c.pk,
                "reason": c.reason,
                "status": c.status,
                "proposed": c.proposed,
                "note": c.note,
                "requester": c.requested_by_id,
                "reviewer": c.reviewed_by_id,
                "at": c.created_at,
                "reviewed": c.reviewed_at,
            }
            for c in v.changes.all()
        ],
    )


class ResultAPI(RoleAPIView):
    required_roles = ("gv", "ldp")

    def scope(self, user):
        rows = BangDiemHocPhan.objects.all()
        if user.role == "gv":
            return rows.filter(lop_hp__giang_vien__user=user)
        return rows if user.role == "ldp" else rows.none()

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(BangDiemHocPhan).list()
            if request.user.role == 'gv':
                permitted = set(self.scope(request.user).values_list('pk', flat=True))
                rows = [row for row in rows if row['_source_pk'] in permitted]
            classes = {r.get('_source_pk'): r for r in FirestoreRepository(LopHocPhan).list()}
            students = {r.get('_source_pk'): r for r in FirestoreRepository(SinhVien).list()}
            lecturers = {r.get('user_id'): r.get('_source_pk') for r in FirestoreRepository(GiangVien).list()}
            latest = {}
            for version in FirestoreRepository(GradeVersion).list():
                total_id = version['total_id']
                latest[total_id] = max(latest.get(total_id, 0), version['_source_pk'])
            pending = {row['base_id'] for row in FirestoreRepository(GradeAdjustment).list() if row['status'] in OPEN}
            result = []
            lecturer_id = lecturers.get(request.user.pk)
            if 'id' in request.query_params:
                key = request.query_params['id']
                if not key.isascii() or not key.isdigit() or len(key) > 18:
                    return Response({'error': 'Không tìm thấy bảng điểm.'}, status=404)
                total = next((row for row in rows if row['_source_pk'] == int(key)), None)
                if not total or (request.user.role == 'gv' and (not lecturer_id or classes.get(total['lop_hp_id'], {}).get('giang_vien_id') != lecturer_id)):
                    return Response({'error': 'Không tìm thấy bảng điểm.'}, status=404)
                versions = FirestoreRepository(GradeVersion).list(filters={'total_id': int(key)})
                publications = {row['version_id']: row for row in FirestoreRepository(GradePublication).related('version_id', [row['_source_pk'] for row in versions])}
                if settings.FIREBASE_NATIVE_RESULTS:
                    from ..services.firestore_results import receipts_for, publication_fingerprint
                    receipts = receipts_for(row['_source_pk'] for row in publications.values())
                    for row in publications.values():
                        receipt = receipts.get(row['_source_pk'])
                        if receipt and receipt['fingerprint'] == publication_fingerprint(row['version_id'], row['payload'], row['published_at']):
                            row.update(acknowledged_at=receipt['acknowledged_at'], receipt=receipt['receipt'])
                changes = FirestoreRepository(GradeAdjustment).list()
                result = []
                for version in sorted(versions, key=lambda row: row['_source_pk'], reverse=True):
                    pk = version['_source_pk']
                    pub = publications.get(pk, {})
                    result.append(dict(id=pk, event=version['event'], actor=version['actor_id'], at=version['created_at'],
                                       **version['snapshot'], published=pub.get('published_at'), received=pub.get('acknowledged_at'),
                                       receipt=pub.get('receipt', ''), publisher=pub.get('published_by_id'), changes=[
                        dict(id=c['_source_pk'], reason=c['reason'], status=c['status'], proposed=c['proposed'], note=c['note'],
                             requester=c['requested_by_id'], reviewer=c['reviewed_by_id'], at=c['created_at'], reviewed=c['reviewed_at'])
                        for c in sorted(changes, key=lambda row: row['_source_pk'], reverse=True) if c['base_id'] == pk
                    ]))
                return Response({'versions': result, 'enabled': enabled()}, headers={'Cache-Control': 'no-store'})
            if request.user.role == 'gv' and not lecturer_id:
                return Response({'rows': []}, headers={'Cache-Control': 'no-store'})
            for row in sorted(rows, key=lambda row: (row['lop_hp_id'], row['sinh_vien_id'])):
                course = classes.get(row.get('lop_hp_id'), {})
                if request.user.role == 'gv' and course.get('giang_vien_id') != lecturer_id:
                    continue
                student = students.get(row.get('sinh_vien_id'), {})
                result.append({
                    'id': row.get('_source_pk'),
                    'label': f"{course.get('nam_hoc')} · HK {course.get('hoc_ky')} · {row.get('lop_hp_id')} · {row.get('sinh_vien_id')} · {student.get('ho_ten')}",
                    'pending': latest.get(row['_source_pk']) in pending,
                })
            result.sort(key=lambda item: tuple(item['label'].split(' · ')[:2]), reverse=True)
            return Response({'rows': result}, headers={'Cache-Control': 'no-store'})
        rows = (
            self.scope(request.user)
            .select_related("lop_hp", "sinh_vien")
            .order_by(
                "-lop_hp__nam_hoc", "-lop_hp__hoc_ky", "lop_hp_id", "sinh_vien_id"
            )
        )
        if "id" in request.query_params:
            key = request.query_params["id"]
            if (
                not key.isascii()
                or not key.isdigit()
                or len(key) > 18
                or not rows.filter(pk=key).exists()
            ):
                return Response({"error": "Không tìm thấy bảng điểm."}, status=404)
            versions = (
                GradeVersion.objects.filter(total_id=key)
                .select_related("publication")
                .prefetch_related("changes")
            )
            return Response(
                {"versions": [version_data(v) for v in versions], "enabled": enabled()},
                headers={"Cache-Control": "no-store"},
            )
        latest = GradeVersion.objects.filter(total=OuterRef("pk"))
        rows = rows.annotate(latest_id=Subquery(latest.values("pk")[:1])).annotate(
            pending=Exists(
                GradeAdjustment.objects.filter(
                    base_id=OuterRef("latest_id"), status__in=OPEN
                )
            )
        )
        return Response(
            {
                "rows": [
                    {
                        "id": r.pk,
                        "label": f"{r.lop_hp.nam_hoc} · HK {r.lop_hp.hoc_ky} · {r.lop_hp_id} · {r.sinh_vien_id} · {r.sinh_vien.ho_ten}",
                        "pending": r.pending,
                    }
                    for r in rows
                ]
            },
            headers={"Cache-Control": "no-store"},
        )

    def post(self, request):
        data = request.data
        if (
            not isinstance(data, dict)
            or type(data.get("id")) != int
            or not 0 < data["id"] < 10**18
            or type(data.get("version")) != int
        ):
            return Response({"error": "Thiếu mã bảng điểm hoặc phiên bản."}, status=400)
        if data.get("action") == "request":
            if request.user.role != "gv":
                return Response({"error": "Chỉ giảng viên được đề nghị."}, status=403)
        elif (
            request.user.role != "ldp"
            or not isinstance(data.get("password"), str)
            or not request.user.check_password(data["password"])
        ):
            return Response(
                {"error": "Cần xác nhận bằng mật khẩu lãnh đạo phòng."}, status=403
            )
        try:
            with transaction.atomic():
                row = (
                    self.scope(request.user)
                    .select_for_update()
                    .filter(pk=data["id"])
                    .first()
                )
                if not row:
                    return Response({"error": "Không tìm thấy bảng điểm."}, status=404)
                if settings.FIREBASE_NATIVE_RESULTS:
                    from ..models import ComponentSheet, DiemThanhPhan, LichSuDiemThanhPhan

                    def _tracked():
                        specs = [
                            (BangDiemHocPhan, {"pk": row.pk}),
                            (GradeVersion, {"total_id": row.pk}),
                        ]
                        version_ids = list(
                            GradeVersion.objects.filter(total_id=row.pk).values_list("pk", flat=True)
                        )
                        for vid in version_ids:
                            specs.append((GradeAdjustment, {"base_id": vid}))
                            specs.append((GradePublication, {"version_id": vid}))
                        specs.append((ComponentSheet, {"course_id": row.lop_hp_id}))
                        specs.append(
                            (DiemThanhPhan, {"lop_hp_id": row.lop_hp_id, "sinh_vien_id": row.sinh_vien_id})
                        )
                        mark_ids = list(
                            DiemThanhPhan.objects.filter(
                                lop_hp_id=row.lop_hp_id, sinh_vien_id=row.sinh_vien_id
                            ).values_list("pk", flat=True)
                        )
                        for mid in mark_ids:
                            specs.append((LichSuDiemThanhPhan, {"diem_thanh_phan_id": mid}))
                        return specs

                    def _apply():
                        cur = self.scope(request.user).select_for_update().get(pk=row.pk)
                        change_result(cur, request.user, data)
                        return {"ok": True}

                    apply_native_plan(
                        f"result_{data.get('action') or 'change'}",
                        request.user,
                        tracked=_tracked,
                        execute=_apply,
                    )
                else:
                    change_result(row, request.user, data)
        except GradeError as exc:
            return Response({"error": str(exc)}, status=exc.status)
        return Response({"ok": True})


def active():
    newest = GradeVersion.objects.filter(total_id=OuterRef("version__total_id")).values(
        "pk"
    )[:1]
    return GradePublication.objects.filter(
        version_id=Subquery(newest), version__total__trang_thai="DaDuyet"
    ).exclude(version__changes__status__in=OPEN)


class ResultsFeed(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    http_method_names = ("get", "post")

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from rest_framework.exceptions import APIException, PermissionDenied

        if not enabled():
            error = APIException("Chưa cấu hình token kết quả riêng.")
            error.status_code = 503
            raise error
        if not compare_digest(
            request.headers.get("Authorization", "").encode(),
            ("Bearer " + settings.RESULTS_TOKEN).encode(),
        ):
            raise PermissionDenied("Token không hợp lệ.")

    def get(self, request):
        if settings.FIREBASE_NATIVE_RESULTS:
            from ..services.firestore_results import receipts_for, publication_fingerprint
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            from ..services.firebase_client import FirebaseConfigurationError
            batch = list(active().filter(acknowledged_at=None).order_by('pk')[:100])
            try:
                receipts = receipts_for(row.pk for row in batch)
                publications = FirestoreRepository(GradePublication).get_many(row.pk for row in batch) if settings.FIREBASE_READS else {}
            except (GoogleAPICallError, RetryError, FirebaseConfigurationError):
                return Response({'error': 'Tạm thời chưa đọc được biên nhận công bố.'}, status=503)
            results = []
            for row in batch:
                receipt = receipts.get(row.pk)
                if receipt and receipt['version_id'] == row.version_id and receipt['fingerprint'] == publication_fingerprint(row.version_id, row.payload, row.published_at):
                    continue
                if settings.FIREBASE_READS:
                    publication = publications.get(row.pk)
                    if not publication or publication['version_id'] != row.version_id or publication['payload'] != row.payload:
                        continue
                    results.append(dict(id=row.pk, **publication['payload']))
                else:
                    results.append(dict(id=row.pk, **row.payload))
            return Response({'results': results}, headers={'Cache-Control': 'no-store'})
        if settings.FIREBASE_READS:
            # Publication eligibility is still authoritative in the transactional
            # database. Recheck it until grade changes are migrated as a unit.
            permitted = dict(active().filter(acknowledged_at=None).order_by('pk').values_list('pk', 'version_id')[:100])
            repository = FirestoreRepository(GradePublication)
            results = []
            for pk, version_id in permitted.items():
                publication = repository.get(pk)
                if publication and publication['version_id'] == version_id and not publication['acknowledged_at']:
                    results.append(dict(id=pk, **publication['payload']))
            return Response({'results': results}, headers={'Cache-Control': 'no-store'})
        batch = active().filter(acknowledged_at=None).order_by("pk")[:100]
        return Response(
            {"results": [dict(id=x.pk, **x.payload) for x in batch]},
            headers={"Cache-Control": "no-store"},
        )

    @transaction.atomic
    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or any(
            type(data.get(k)) != int or not 0 < data[k] < 10**18
            for k in ("id", "version")
        ):
            return Response({"error": "Thiếu mã công bố hoặc phiên bản."}, status=400)
        receipt = data.get("receipt")
        if not isinstance(receipt, str) or not 1 <= len(receipt.strip()) <= 200:
            return Response({"error": "Biên nhận cần từ 1 đến 200 ký tự."}, status=400)
        if settings.FIREBASE_NATIVE_RESULTS and connection.vendor == 'sqlite':
            # Keep publication eligibility stable while acknowledging the cloud version.
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_bangdiemhocphan SET id=id WHERE 0')
        BangDiemHocPhan.objects.select_for_update().filter(
            versions__pk=data["version"]
        ).first()
        pub = (
            active()
            .select_for_update()
            .filter(pk=data["id"], version_id=data["version"])
            .first()
        )
        if not pub or (pub.receipt and pub.receipt != receipt.strip()):
            return Response(
                {"error": "Phiên bản không còn hiệu lực hoặc biên nhận khác."},
                status=409,
            )
        if settings.FIREBASE_NATIVE_RESULTS:
            from ..services.firestore_results import acknowledge, project_receipt, ReceiptConflict
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            from ..services.firebase_client import FirebaseConfigurationError
            try:
                record = acknowledge(pub, receipt.strip())
                pub = project_receipt(record)
            except ReceiptConflict as exc:
                transaction.set_rollback(True)
                return Response({'error': str(exc)}, status=409)
            except (GoogleAPICallError, RetryError, FirebaseConfigurationError, DatabaseError, ValueError):
                transaction.set_rollback(True)
                return Response({'error': 'Chưa xác nhận được biên nhận. Vui lòng gửi lại cùng nội dung.'}, status=503)
            return Response({'acknowledged_at': pub.acknowledged_at})
        if not pub.acknowledged_at:
            pub.acknowledged_at = timezone.now()
            pub.receipt = receipt.strip()
            pub.save(update_fields=["receipt", "acknowledged_at"])
        return Response({"acknowledged_at": pub.acknowledged_at})
