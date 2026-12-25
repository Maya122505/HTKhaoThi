"""Server-to-server intake and staff-only inbox for the separate student portal."""
from secrets import compare_digest

from django.conf import settings
from django.core.paginator import Paginator
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_naive
from rest_framework import serializers
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import DanhSachThiSinh, SinhVien, SuKienCongSinhVien, DonPhucKhao
from ..services.firestore_repository import FirestoreRepository
from .views_common import RoleAPIView


def portal_ready():
    token = settings.STUDENT_PORTAL_TOKEN
    return bool(token and token != settings.MIS_CATALOG_TOKEN)


class PortalEventSerializer(serializers.Serializer):
    ma_su_kien = serializers.CharField(max_length=100)
    ma_sinh_vien = serializers.CharField(max_length=50)
    ma_lich_thi = serializers.CharField(max_length=50, required=False, default='', allow_blank=True)
    loai_thao_tac = serializers.CharField(max_length=100)
    noi_dung = serializers.CharField(max_length=4000)
    thoi_diem = serializers.DateTimeField()

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) - self.fields.keys():
            raise serializers.ValidationError({'error': 'Cấu trúc sự kiện không hợp lệ.'})
        if any(not isinstance(value, str) for value in data.values()):
            raise serializers.ValidationError({'error': 'Các trường phải là chuỗi.'})
        if 'thoi_diem' in data:
            try:
                value = parse_datetime(data['thoi_diem'])
            except (ValueError, OverflowError):
                value = None
            if value is None or is_naive(value):
                raise serializers.ValidationError({'thoi_diem': ['Cần thời gian ISO 8601 kèm múi giờ.']})
        return super().to_internal_value(data)


class StudentPortalEventAPI(APIView):
    authentication_classes = ()
    permission_classes = ()
    parser_classes = (JSONParser,)
    http_method_names = ('post',)

    def post(self, request):
        token = settings.STUDENT_PORTAL_TOKEN
        if not portal_ready():
            return Response({'error': 'Chưa cấu hình khóa riêng cho cổng sinh viên.'}, status=503)
        supplied = request.headers.get('Authorization', '')
        if not compare_digest(supplied.encode(), ('Bearer ' + token).encode()):
            return Response({'error': 'Không có quyền gửi sự kiện.'}, status=401,
                            headers={'WWW-Authenticate': 'Bearer'})
        serializer = PortalEventSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        fields = dict(serializer.validated_data)
        key = fields.pop('ma_su_kien')
        if settings.FIREBASE_NATIVE_PORTAL:
            from ..services.firestore_portal import receive_event, PortalConflict
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            from django.db import DatabaseError
            from ..services.firebase_client import FirebaseConfigurationError
            try:
                created = receive_event(key, fields)
            except PortalConflict as exc:
                return Response({'error': str(exc)}, status=409)
            except (GoogleAPICallError, RetryError, DatabaseError, FirebaseConfigurationError, ValueError):
                return Response({'error': 'Chưa thể xác nhận tiếp nhận. Vui lòng gửi lại cùng mã sự kiện.'}, status=503)
            return Response({'ma_su_kien': key, 'da_nhan': True}, status=201 if created else 200)
        event, created = SuKienCongSinhVien.objects.get_or_create(pk=key, defaults=fields)
        if not created and any(getattr(event, k) != v for k, v in fields.items()):
            return Response({'error': 'Mã sự kiện đã được dùng cho nội dung khác.'}, status=409)
        return Response({'ma_su_kien': key, 'da_nhan': True}, status=201 if created else 200)


class StudentPortalInboxAPI(RoleAPIView):
    required_roles = ('tkt',)

    def get(self, request):
        if settings.FIREBASE_READS:
            code = request.query_params.get('ma_sinh_vien', '').strip()
            events = FirestoreRepository(SuKienCongSinhVien).list(filters={'ma_sinh_vien': code} if code else None)
            events.sort(key=lambda row: row['_source_pk'])
            events.sort(key=lambda row: row['ngay_nhan'], reverse=True)
            page = Paginator(events, 10).get_page(request.query_params.get('page', 1))
            students = {row['_source_pk']: row for row in FirestoreRepository(SinhVien).list()}
            schedules = {(row['sinh_vien_id'], row['lich_thi_id']) for row in FirestoreRepository(DanhSachThiSinh).list()}
            appeals = {row['su_kien_id']: row['_source_pk'] for row in FirestoreRepository(DonPhucKhao).list() if row.get('su_kien_id')}
            rows = []
            for event in page:
                student = students.get(event['ma_sinh_vien'])
                match = 'Đã khớp mã sinh viên'
                if not student:
                    match = 'Chưa có mã sinh viên'
                elif event['ma_lich_thi']:
                    match = 'Đã khớp lịch thi' if (event['ma_sinh_vien'], event['ma_lich_thi']) in schedules else 'Không khớp danh sách thi'
                payload = {key: event[key] for key in PortalEventSerializer().fields}
                payload['thoi_diem'] = parse_datetime(payload['thoi_diem'])
                rows.append({**PortalEventSerializer(payload).data, 'ho_ten': student['ho_ten'] if student else '',
                             'ma_don': appeals.get(event['_source_pk']),
                             'co_the_tiep_nhan': event['loai_thao_tac'] == 'DangKyPhucKhao' and match == 'Đã khớp lịch thi',
                             'doi_chieu': match, 'ngay_nhan': event['ngay_nhan']})
            return Response({'configured': portal_ready(), 'items': rows, 'page': page.number,
                             'pages': page.paginator.num_pages, 'total': page.paginator.count}, headers={'Cache-Control': 'private, no-store'})
        events = SuKienCongSinhVien.objects.select_related('don_phuc_khao')
        code = request.query_params.get('ma_sinh_vien', '').strip()
        if code:
            events = events.filter(ma_sinh_vien=code)
        page = Paginator(events, 10).get_page(request.query_params.get('page', 1))
        students = SinhVien.objects.in_bulk({e.ma_sinh_vien for e in page})
        schedules = set(DanhSachThiSinh.objects.filter(
            sinh_vien_id__in=students, lich_thi_id__in={e.ma_lich_thi for e in page if e.ma_lich_thi}
        ).values_list('sinh_vien_id', 'lich_thi_id'))
        rows = []
        for event in page:
            student = students.get(event.ma_sinh_vien)
            match = 'Đã khớp mã sinh viên'
            if not student:
                match = 'Chưa có mã sinh viên'
            elif event.ma_lich_thi:
                match = ('Đã khớp lịch thi' if (student.pk, event.ma_lich_thi) in schedules
                         else 'Không khớp danh sách thi')
            rows.append({**PortalEventSerializer(event).data, 'ho_ten': student.ho_ten if student else '',
                         'ma_don': getattr(getattr(event, 'don_phuc_khao', None), 'pk', None),
                         'co_the_tiep_nhan': event.loai_thao_tac == 'DangKyPhucKhao' and match == 'Đã khớp lịch thi',
                         'doi_chieu': match, 'ngay_nhan': event.ngay_nhan.isoformat()})
        return Response({'configured': portal_ready(), 'items': rows,
                         'page': page.number, 'pages': page.paginator.num_pages,
                         'total': page.paginator.count}, headers={'Cache-Control': 'private, no-store'})
