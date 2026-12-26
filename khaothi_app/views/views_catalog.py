import json
from secrets import compare_digest

from django.conf import settings
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import (
    AuditLog,
    CatalogChange,
    CatalogConflict,
    CatalogSource,
    LopHocPhan,
    PhongThi,
    LopHocPhanSinhVien,
    GiangVien,
    User, BoMon, FacultyAssignmentMixin,
)
from ..services.catalog import (
    CATALOGS,
    CatalogError,
    as_dict,
    lock_source,
    save_record,
    schema,
)
from ..services.mis_catalog import current_data, digest, process_records
from .views_common import RoleAPIView, apply_native_plan
from ..services.firestore_repository import FirestoreRepository


def integration_ready():
    token = settings.MIS_CATALOG_TOKEN
    return bool(token and token != settings.STUDENT_PORTAL_TOKEN)


def apply_record(request, catalog):
    if catalog not in CATALOGS:
        return Response({"error": "Không có danh mục này."}, status=404)
    body = request.data
    allowed = {"data", "operation", "reason"}
    if not isinstance(body, dict) or set(body) - allowed:
        return Response({"error": "Cấu trúc bản ghi không hợp lệ."}, status=400)
    reason = body.get("reason", "")
    if not isinstance(reason, str) or len(reason) > 500:
        return Response({"error": "Lý do tối đa 500 ký tự."}, status=400)
    def _apply():
        _, action = save_record(
            catalog,
            body.get("data"),
            source="LOCAL",
            actor=request.user,
            reason=reason.strip(),
            operation=body.get("operation", "create"),
        )
        return Response({"operation": action}, status=201 if action == "CREATE" else 200)

    try:
        if settings.FIREBASE_NATIVE_CATALOG:
            spec = CATALOGS[catalog]
            with transaction.atomic():
                _, res = apply_native_plan(
                    f"catalog_record_{catalog}",
                    request.user,
                    tracked=[
                        (CatalogSource, {"pk": catalog}),
                        (spec.model, {}),
                        (CatalogChange, {"catalog": catalog}),
                    ],
                    execute=_apply,
                    allow_delete=True,
                )
            return res
        return _apply()
    except CatalogError as exc:
        return Response({"error": str(exc)}, status=exc.status)


class MISCatalogAPI(APIView):
    """Normalized inbound contract. No access via interactive user credentials."""

    authentication_classes = ()
    permission_classes = ()
    parser_classes = (JSONParser,)
    http_method_names = ("post",)

    def post(self, request, catalog, batch=False):
        if not integration_ready():
            return Response(
                {"error": "Chưa cấu hình khóa riêng cho danh mục MIS."}, status=503
            )
        if not compare_digest(
            request.headers.get("Authorization", "").encode(),
            ("Bearer " + settings.MIS_CATALOG_TOKEN).encode(),
        ):
            return Response(
                {"error": "Không có quyền đồng bộ."},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        if catalog not in CATALOGS:
            return Response({"error": "Không có danh mục này."}, status=404)
        if batch:
            return batch_response(request, catalog, preview=False)

        def _apply():
            report, code = process_records(catalog, [request.data], preview=False)
            row = report["rows"][0]
            if not report["committed"]:
                return Response({"error": row["error"]}, status=code)
            return Response(
                {"operation": row["operation"]},
                status=201 if row["operation"] == "CREATE" else 200,
            )

        try:
            if settings.FIREBASE_NATIVE_CATALOG:
                spec = CATALOGS[catalog]
                with transaction.atomic():
                    _, res = apply_native_plan(
                        f"mis_catalog_{catalog}",
                        None,
                        tracked=[
                            (CatalogSource, {"pk": catalog}),
                            (spec.model, {}),
                            (CatalogConflict, {"catalog": catalog}),
                            (CatalogChange, {"catalog": catalog}),
                        ],
                        execute=_apply,
                        allow_delete=True,
                    )
                return res
            return _apply()
        except CatalogError as exc:
            return Response({"error": str(exc)}, status=exc.status)


def batch_response(request, catalog, *, preview):
    if not isinstance(request.data, dict) or set(request.data) != {"records"}:
        return Response({"error": "Cần mảng records."}, status=400)

    def _apply():
        report, code = process_records(
            catalog, request.data["records"], preview=preview
        )
        return Response(report, status=code, headers={"Cache-Control": "private, no-store"})

    try:
        if not preview and settings.FIREBASE_NATIVE_CATALOG:
            spec = CATALOGS[catalog]
            with transaction.atomic():
                _, res = apply_native_plan(
                    f"mis_catalog_batch_{catalog}",
                    None,
                    tracked=[
                        (CatalogSource, {"pk": catalog}),
                        (spec.model, {}),
                        (CatalogConflict, {"catalog": catalog}),
                        (CatalogChange, {"catalog": catalog}),
                    ],
                    execute=_apply,
                    allow_delete=True,
                )
            return res
        return _apply()
    except CatalogError as exc:
        return Response({"error": str(exc)}, status=exc.status)


class CatalogPreviewAPI(RoleAPIView):
    required_roles = ("cvht",)
    parser_classes = (JSONParser,)

    def post(self, request, catalog):
        if catalog not in CATALOGS:
            return Response({"error": "Không có danh mục này."}, status=404)
        return batch_response(request, catalog, preview=True)


class CatalogConflictsAPI(RoleAPIView):
    required_roles = ("cvht",)
    parser_classes = (JSONParser,)

    def get(self, request, catalog):
        state = request.query_params.get("status", "OPEN")
        if catalog not in CATALOGS or state not in CatalogConflict.Status.values:
            return Response(
                {"error": "Danh mục hoặc trạng thái không hợp lệ."}, status=400
            )
        if settings.FIREBASE_READS:
            spec = CATALOGS[catalog]
            conflicts = FirestoreRepository(CatalogConflict).list(filters={'catalog': catalog, 'status': state})
            page = Paginator(sorted(conflicts, key=lambda row: row['_source_pk'], reverse=True), 10).get_page(request.query_params.get('page', 1))
            users = FirestoreRepository(User).get_many(row.get('handled_by_id') for row in page)
            repository = FirestoreRepository(spec.model)
            departments = {row['_source_pk']: row for row in FirestoreRepository(BoMon).list()} if issubclass(spec.model, FacultyAssignmentMixin) else {}
            rows = []
            for conflict in page:
                lookup = {spec.model._meta.get_field(key).attname: conflict['proposed'][key] for key in spec.keys}
                pk_name = spec.model._meta.pk.attname
                if tuple(lookup) == (pk_name,):
                    record = repository.get(lookup[pk_name])
                else:
                    record = next(iter(repository.list(filters=lookup, limit=1)), None)
                current = None
                if record:
                    current = {name: record.get(spec.model._meta.get_field(name).attname) for name in spec.keys + spec.fields}
                    if 'khoa' in current and record.get('bo_mon_id') in departments:
                        current['khoa'] = departments[record['bo_mon_id']]['khoa_id']
                rows.append({'id': conflict['_source_pk'], 'external_id': conflict['external_id'],
                             'revision': conflict['revision'], 'issue': conflict['issue'], 'proposed': conflict['proposed'],
                             'current': current, 'version': digest(current), 'created_at': conflict['created_at'],
                             'reason': conflict['reason'], 'handled_at': conflict['handled_at'],
                             'actor': users.get(conflict.get('handled_by_id'), {}).get('username')})
            return Response({'rows': rows, 'total': page.paginator.count, 'page': page.number,
                             'pages': page.paginator.num_pages}, headers={'Cache-Control': 'private, no-store'})
        qs = CatalogConflict.objects.filter(
            catalog=catalog, status=state
        ).select_related("handled_by")
        page = Paginator(qs, 10).get_page(request.query_params.get("page", 1))
        rows = []
        for conflict in page:
            current = current_data(catalog, conflict)
            rows.append(
                {
                    "id": conflict.pk,
                    "external_id": conflict.external_id,
                    "revision": conflict.revision,
                    "issue": conflict.issue,
                    "proposed": conflict.proposed,
                    "current": current,
                    "version": digest(current),
                    "created_at": conflict.created_at,
                    "reason": conflict.reason,
                    "handled_at": conflict.handled_at,
                    "actor": conflict.handled_by.username
                    if conflict.handled_by
                    else None,
                }
            )
        return Response(
            {
                "rows": rows,
                "total": page.paginator.count,
                "page": page.number,
                "pages": page.paginator.num_pages,
            },
            headers={"Cache-Control": "private, no-store"},
        )

    @transaction.atomic
    def post(self, request, catalog):
        data = request.data
        if (
            catalog not in CATALOGS
            or not isinstance(data, dict)
            or set(data) != {"id", "reason", "version"}
        ):
            return Response({"error": "Cần mã hồ sơ, phiên bản và lý do."}, status=400)
        reason = data["reason"]
        if (
            type(data["id"]) is not int
            or not 0 < data["id"] < 2**63
            or not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 500
        ):
            return Response(
                {"error": "Kiểm tra mã hồ sơ và lý do từ 1 đến 500 ký tự."}, status=400
            )
        lock_source(catalog)
        conflict = (
            CatalogConflict.objects.select_for_update()
            .filter(catalog=catalog, pk=data["id"])
            .first()
        )
        if not conflict:
            return Response({"error": "Không tìm thấy hồ sơ."}, status=404)
        if conflict.status != "OPEN" or data["version"] != digest(
            current_data(catalog, conflict)
        ):
            return Response(
                {"error": "Hồ sơ đã thay đổi. Vui lòng tải lại để đối chiếu."},
                status=409,
            )
        def _apply():
            cur = CatalogConflict.objects.select_for_update().get(pk=conflict.pk)
            cur.status = "DISMISSED"
            cur.handled_by = request.user
            cur.handled_at = timezone.now()
            cur.reason = reason.strip()
            cur.save(update_fields=["status", "reason", "handled_at", "handled_by"])
            CatalogChange.objects.create(
                catalog=catalog,
                source="LOCAL",
                actor=request.user,
                operation="DISMISS",
                record_key=str(cur.pk),
                detail=cur.reason,
            )
            return Response({"status": cur.status})

        if settings.FIREBASE_NATIVE_CATALOG:
            _, res = apply_native_plan(
                f"catalog_conflict_dismiss_{catalog}",
                request.user,
                tracked=[
                    (CatalogConflict, {"pk": conflict.pk}),
                    (CatalogChange, {"catalog": catalog}),
                ],
                execute=_apply,
            )
            return res
        return _apply()


class SourceAPI(RoleAPIView):
    required_roles = ("cvht",)
    parser_classes = (JSONParser,)

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            source_rows = {row.get('_source_pk'): row for row in FirestoreRepository(CatalogSource).list()}
            conflict_rows = FirestoreRepository(CatalogConflict).list(filters={'status': 'OPEN'})
            conflict_counts = {}
            for row in conflict_rows:
                conflict_counts[row.get('catalog')] = conflict_counts.get(row.get('catalog'), 0) + 1
            data = []
            shared = {}
            for name, spec in CATALOGS.items():
                repository = FirestoreRepository(spec.model)
                if spec.model in (LopHocPhan, PhongThi, LopHocPhanSinhVien, GiangVien):
                    rows = shared[spec.model] = repository.list()
                    stats = {
                        'total': len(rows), 'linked': sum(bool(row.get('external_id')) for row in rows),
                        'last_sync': max((row.get('last_synced_at') for row in rows if row.get('last_synced_at')), default=None),
                    }
                else:
                    stats = repository.catalog_stats()
                config = source_rows.get(name, {})
                data.append({
                    'catalog': name, 'label': spec.label, 'mode': config.get('mode', 'LOCAL'),
                    'fields': list(schema(spec)), 'conflicts': conflict_counts.get(name, 0),
                    **stats,
                })
            classes = shared[LopHocPhan]
            rooms = shared[PhongThi]
            enrollments = shared[LopHocPhanSinhVien]
            enrolled_classes = {row.get('lop_hp_id') for row in enrollments}
            lecturers = {row.get('_source_pk') for row in shared[GiangVien]}
            return Response({
                'configured': integration_ready(), 'catalogs': data,
                'issues': {
                    'missing_enrollments': sum(row.get('_source_pk') not in enrolled_classes for row in classes),
                    'missing_lecturer': sum(not row.get('giang_vien_id') or row.get('giang_vien_id') not in lecturers for row in classes),
                    'missing_capacity': sum(not row.get('suc_chua') for row in rooms),
                },
            }, headers={'Cache-Control': 'private, no-store'})
        sources = {s.catalog: s for s in CatalogSource.objects.all()}
        pending = dict(
            CatalogConflict.objects.filter(status="OPEN")
            .values_list("catalog")
            .annotate(n=Count("pk"))
        )
        data = []
        for name, spec in CATALOGS.items():
            config = sources.get(name)
            counts = spec.model.objects.aggregate(
                total=Count("pk"),
                linked=Count("external_id"),
                last_sync=Max("last_synced_at"),
            )
            data.append(
                {
                    "catalog": name,
                    "label": spec.label,
                    "mode": config.mode if config else "LOCAL",
                    "fields": list(schema(spec)),
                    "conflicts": pending.get(name, 0),
                    **counts,
                }
            )
        issues = {
            "missing_enrollments": LopHocPhan.objects.filter(
                sinh_vien_lien_ket__isnull=True
            ).count(),
            "missing_lecturer": LopHocPhan.objects.filter(
                giang_vien__isnull=True
            ).count(),
            "missing_capacity": PhongThi.objects.filter(suc_chua=0).count(),
        }
        return Response(
            {"configured": integration_ready(), "catalogs": data, "issues": issues},
            headers={"Cache-Control": "private, no-store"},
        )

    @transaction.atomic
    def post(self, request):
        if not isinstance(request.data, dict):
            return Response({"error": "Dữ liệu không hợp lệ."}, status=400)
        name, mode = request.data.get("catalog"), request.data.get("mode")
        reason = request.data.get("reason")
        if (
            not isinstance(name, str)
            or name not in CATALOGS
            or mode not in CatalogSource.Mode.values
        ):
            return Response({"error": "Danh mục hoặc chế độ không hợp lệ."}, status=400)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            return Response(
                {"error": "Vui lòng nhập lý do từ 1 đến 500 ký tự."}, status=400
            )
        if mode != "LOCAL" and not integration_ready():
            return Response(
                {"error": "Cần cấu hình khóa riêng cho kết nối MIS trước khi bật."},
                status=409,
            )
        config = lock_source(name)
        if config.mode != request.data.get("previous"):
            return Response(
                {"error": "Cấu hình đã thay đổi. Vui lòng tải lại."}, status=409
            )
        def _apply():
            cur = lock_source(name)
            if cur.mode != mode:
                detail = f"{cur.mode} → {mode} · {reason.strip()}"
                cur.mode, cur.updated_by = mode, request.user
                cur.save()
                CatalogChange.objects.create(
                    catalog=name,
                    source="LOCAL",
                    operation="CONFIG",
                    detail=detail,
                    actor=request.user,
                )
                AuditLog.objects.create(
                    actor=request.user, action=f"Nguồn dữ liệu {name}: {detail}"
                )
            return Response({"mode": mode})

        if settings.FIREBASE_NATIVE_CATALOG:
            _, res = apply_native_plan(
                f"catalog_source_{name}",
                request.user,
                tracked=[
                    (CatalogSource, {"pk": name}),
                    (CatalogChange, {"catalog": name}),
                ],
                execute=_apply,
            )
            return res
        return _apply()


class CatalogAPI(RoleAPIView):
    required_roles = ("cvht",)
    parser_classes = (JSONParser,)

    def get(self, request, catalog):
        spec = CATALOGS.get(catalog)
        if not spec:
            return Response({"error": "Không có danh mục này."}, status=404)
        query = request.query_params.get('q', '').strip()
        exact = request.query_params.get('exact') == '1'
        if getattr(settings, 'FIREBASE_READS', False):
            repository = FirestoreRepository(spec.model)
            keys = tuple('_source_pk' if key == spec.model._meta.pk.name
                         else spec.model._meta.get_field(key).attname for key in spec.keys)
            page = None
            next_after = None
            if not query:
                after = request.query_params.get('after')
                if after and len(keys) > 1:
                    try:
                        after = json.loads(after)
                        if (not isinstance(after, list) or len(after) != len(keys)
                                or not all(isinstance(v, str) and v for v in after)):
                            raise ValueError
                    except (ValueError, RecursionError):
                        return Response({'error': 'Mốc phân trang không hợp lệ.'}, status=400)
                page, rows = repository.catalog_page(request.query_params.get('page', 1), after, keys=keys)
                if rows and page.has_next():
                    next_after = (rows[-1][keys[0]] if len(keys) == 1 else
                                  json.dumps([rows[-1][k] for k in keys], ensure_ascii=False))
            elif exact:
                rows = repository.exact_catalog_matches(keys, query)
            else:
                query = query.lower()
                rows = repository.list()
            source_labels = dict(spec.model._meta.get_field('data_source').choices)
            def row_data(row):
                data = {}
                for name in spec.keys + spec.fields:
                    field = spec.model._meta.get_field(name)
                    data[name] = row.get(field.attname)
                return data
            records = []
            for row in rows:
                data = row_data(row)
                if query and not exact:
                    values = [row.get('external_id'), *(data[key] for key in spec.keys)]
                    if not any(query in str(v or '').lower() for v in values):
                        continue
                records.append({
                    'data': data, 'source': source_labels.get(row.get('data_source'), row.get('data_source')), 'external_id': row.get('external_id'),
                    'last_sync': row.get('last_synced_at'),
                })
            if page is None:
                records.sort(key=lambda item: tuple(str(item['data'].get(key) or '') for key in spec.keys))
                page = Paginator(records, 10).get_page(request.query_params.get('page', 1))
                records = list(page)
            if issubclass(spec.model, FacultyAssignmentMixin):
                departments = FirestoreRepository(BoMon).get_many(item['data'].get('bo_mon') for item in records)
                for item in records:
                    data = item['data']
                    if data.get('bo_mon') in departments:
                        data['khoa'] = departments[data['bo_mon']]['khoa_id']
            changes = FirestoreRepository(CatalogChange).recent(10, filters={'catalog': catalog})
            users = FirestoreRepository(User).get_many(row.get('actor_id') for row in changes)
            log_rows = []
            for row in changes:
                log_rows.append({**{key: row.get(key) for key in ('operation', 'source', 'record_key', 'detail', 'created_at')}, 'actor__username': users.get(row.get('actor_id'), {}).get('username')})
            return Response({
                'rows': records, 'page': page.number,
                'next_after': next_after,
                'pages': page.paginator.num_pages, 'total': page.paginator.count,
                'logs': log_rows,
            }, headers={'Cache-Control': 'private, no-store'})
        records = spec.model.objects.order_by(*spec.keys)
        if query:
            lookup = '__exact' if exact else '__icontains'
            condition = Q(**{'external_id' + lookup: query})
            for key in spec.keys:
                field = spec.model._meta.get_field(key)
                path = key + "__pk" if field.is_relation else key
                condition |= Q(**{path + lookup: query})
            records = records.filter(condition)
        page = Paginator(records, 10).get_page(request.query_params.get("page", 1))
        logs = CatalogChange.objects.filter(catalog=catalog).values(
            "operation",
            "source",
            "record_key",
            "actor__username",
            "detail",
            "created_at",
        )[:10]
        return Response(
            {
                "rows": [
                    {
                        "data": as_dict(spec, r),
                        "source": r.get_data_source_display(),
                        "external_id": r.external_id,
                        "last_sync": r.last_synced_at,
                    }
                    for r in page
                ],
                "page": page.number,
                "pages": page.paginator.num_pages,
                "total": page.paginator.count,
                "logs": list(logs),
            },
            headers={"Cache-Control": "private, no-store"},
        )

    def post(self, request, catalog):
        return apply_record(request, catalog)


class CatalogExcelAPI(RoleAPIView):
    required_roles = ("cvht",)
    parser_classes = (MultiPartParser,)

    def get(self, request, catalog):
        from ..services.catalog_excel import template

        if catalog not in CATALOGS:
            return Response({"error": "Không có danh mục này."}, status=404)
        try:
            return template(
                catalog, with_data=request.query_params.get("current") == "1"
            )
        except CatalogError as exc:
            return Response({"error": str(exc)}, status=exc.status)

    def post(self, request, catalog):
        from ..services.catalog_excel import process

        if catalog not in CATALOGS:
            return Response({"error": "Không có danh mục này."}, status=404)
        stage = request.data.get("stage")
        if stage not in ("preview", "errors", "confirm"):
            return Response({"error": "Bước nhập dữ liệu không hợp lệ."}, status=400)
        reason = request.data.get("reason", "")
        token = request.data.get("token", "")
        if (
            not isinstance(reason, str)
            or len(reason) > 500
            or not isinstance(token, str)
        ):
            return Response(
                {"error": "Kiểm tra mã xác nhận và lý do, tối đa 500 ký tự cho lý do."},
                status=400,
            )
        def _apply():
            result = process(
                catalog,
                request.FILES.get("file"),
                request.user,
                reason.strip(),
                stage,
                token,
            )
            if stage == "errors":
                return result
            return Response(result, headers={"Cache-Control": "private, no-store"})

        try:
            if stage == "confirm" and settings.FIREBASE_NATIVE_CATALOG:
                spec = CATALOGS[catalog]
                with transaction.atomic():
                    _, res = apply_native_plan(
                        f"catalog_excel_{catalog}",
                        request.user,
                        tracked=[
                            (CatalogSource, {"pk": catalog}),
                            (spec.model, {}),
                            (CatalogChange, {"catalog": catalog}),
                        ],
                        execute=_apply,
                        allow_delete=True,
                    )
                return res
            return _apply()
        except CatalogError as exc:
            return Response({"error": str(exc)}, status=exc.status)
