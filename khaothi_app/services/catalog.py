"""Canonical catalog writes. Adapters translate transport fields to local business codes."""
import json
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from .. import models as db


@dataclass(frozen=True)
class Catalog:
    label: str
    model: type
    keys: tuple
    fields: tuple


CATALOGS = {
    'khoa': Catalog('Khoa', db.Khoa, ('ma_khoa',), ('ten_khoa',)),
    'bo-mon': Catalog('Bộ môn', db.BoMon, ('ma_bo_mon',), ('ten_bo_mon', 'khoa')),
    'lop-hanh-chinh': Catalog('Lớp hành chính', db.LopHanhChinh, ('ma_lop',), ('ten_lop', 'nganh')),
    'sinh-vien': Catalog('Sinh viên', db.SinhVien, ('ma_sinh_vien',), ('ho_ten', 'lop_hanh_chinh')),
    'giang-vien': Catalog('Giảng viên', db.GiangVien, ('ma_giang_vien',), ('ho_ten', 'khoa', 'bo_mon', 'sdt')),
    'nhan-vien': Catalog('Nhân viên', db.NhanVien, ('ma_nhan_vien',), ('ho_ten', 'khoa', 'don_vi', 'sdt')),
    'hoc-phan': Catalog('Học phần', db.HocPhan, ('ma_hoc_phan',),
                         ('ten_hoc_phan', 'so_tin_chi', 'khoa', 'bo_mon')),
    'lop-hoc-phan': Catalog('Lớp học phần', db.LopHocPhan, ('ma_lop_hp',),
                             ('hoc_phan', 'nam_hoc', 'hoc_ky', 'giang_vien')),
    'phong-thi': Catalog('Phòng thi', db.PhongThi, ('ma_phong',),
                          ('ten_phong', 'loai_phong', 'suc_chua', 'vi_tri')),
    'dang-ky': Catalog('Đăng ký và điều kiện dự thi', db.LopHocPhanSinhVien,
                        ('lop_hp', 'sinh_vien'), ('is_eligible',)),
}


class CatalogError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def schema(spec):
    for name in spec.keys + spec.fields:
        field = spec.model._meta.get_field(name)
        kind = ('boolean' if isinstance(field, models.BooleanField) else
                'integer' if isinstance(field, models.IntegerField) else 'text')
        yield {'name': name, 'type': kind, 'key': name in spec.keys, 'required': not field.blank,
               'max_length': field.max_length}


def normalize(spec, data):
    if not isinstance(data, dict) or set(data) - set(spec.keys + spec.fields):
        raise CatalogError('Dữ liệu chứa trường không được phép.', 400)
    result = {}
    errors = []
    for field in schema(spec):
        name = field['name']
        value = data.get(name)
        if value is None or value == '':
            if field['required']:
                errors.append(name)
            elif name in data:
                result[name] = None
            continue
        if field['type'] == 'boolean':
            valid = type(value) is bool
        elif field['type'] == 'integer':
            valid = type(value) is int and 0 < value <= 2147483647
        else:
            valid = isinstance(value, str) and value.strip() and len(value) <= (field['max_length'] or 50)
            if valid:
                value = value.strip()
                valid = value.isprintable() and not any(c in value for c in '<>')
                if name in spec.keys:
                    valid = valid and not any(c in value for c in "'\"/\\?#")
        if not valid:
            errors.append(name)
        else:
            result[name] = value
    if errors:
        raise CatalogError('Thiếu hoặc sai định dạng: ' + ', '.join(errors), 400)
    return result


def as_dict(spec, row):
    return {name: (row.effective_khoa_id if name == 'khoa' and isinstance(row, db.FacultyAssignmentMixin)
                   else getattr(row, spec.model._meta.get_field(name).attname))
            for name in spec.keys + spec.fields}


def lock_source(catalog):
    return db.CatalogSource.objects.select_for_update().get_or_create(catalog=catalog)[0]


def check_references(row, changed, original, manual_reason):
    if getattr(row, 'bo_mon_id', None) and row.khoa_id and row.bo_mon.khoa_id != row.khoa_id:
        raise CatalogError('Bộ môn không thuộc khoa đã chọn.', 400)
    if not changed:
        return
    if isinstance(row, db.LopHocPhanSinhVien):
        if row._state.adding and manual_reason:
            # Record an independently confirmed enrollment only. Never regenerate a roster here.
            return
        if db.LichThi.objects.filter(lop_hp_id=row.lop_hp_id).exists():
            raise CatalogError('Lớp đã xếp lịch. Chỉ được bổ sung đăng ký còn thiếu từ nguồn đã đối chiếu, kèm lý do.')
    if row._state.adding:
        return
    if (isinstance(row, db.LopHocPhan) and changed == ['giang_vien']
            and not original['giang_vien'] and manual_reason):
        return
    # Do not rewrite information displayed on existing exam records.
    filters = {
        db.PhongThi: {'phong_thi': row.pk},
        db.SinhVien: {'danh_sach_thi_sinh__sinh_vien': row.pk},
        db.HocPhan: {'lop_hp__hoc_phan': row.pk},
        db.LopHocPhan: {'lop_hp': row.pk},
    }
    if type(row) in filters and db.LichThi.objects.filter(**filters[type(row)]).exists():
        raise CatalogError('Dữ liệu đã dùng trong lịch thi. Cần đối chiếu thủ công để bảo toàn lịch sử.')
    if isinstance(row, db.BoMon) and 'khoa' in changed and (row.giang_vien.exists() or row.hoc_phan.exists()):
        raise CatalogError('Bộ môn đang có giảng viên hoặc học phần thuộc khoa cũ.')
    if isinstance(row, db.GiangVien) and row.user_id and row.effective_khoa_id != original['khoa']:
        raise CatalogError('Đổi khoa sẽ thay đổi phạm vi tài khoản. Cần kiểm tra quyền trước.')
    if isinstance(row, db.NhanVien) and row.user_id and 'khoa' in changed:
        raise CatalogError('Đổi khoa sẽ thay đổi phạm vi tài khoản. Cần kiểm tra quyền trước.')


def save_record(catalog, data, *, source, actor=None, external_id=None, revision=None,
                operation='create', reason='', preview=False, simulate_mis=False):
    if source != 'MIS' and (not actor or not actor.is_active or (actor.role != 'cvht')):
        raise CatalogError('Chỉ CVHT được nhập danh mục.', 403)
    spec = CATALOGS[catalog]
    key = ''
    try:
        values = normalize(spec, data)
        key = json.dumps([values[k] for k in spec.keys], ensure_ascii=False, separators=(',', ':'))
        with transaction.atomic():
            if preview:
                mode = db.CatalogSource.objects.filter(pk=catalog).values_list('mode', flat=True).first() or 'LOCAL'
            else:
                mode = lock_source(catalog).mode
            if source == 'MIS':
                if mode == 'LOCAL' and not (preview and simulate_mis):
                    raise CatalogError('Danh mục đang dùng nguồn nội bộ.')
                if (not isinstance(external_id, str) or not external_id.strip() or len(external_id) > 128
                        or not external_id.isprintable() or type(revision) is not int or not 0 < revision < 2**63):
                    raise CatalogError('Cần external_id và revision nguyên dương hợp lệ.', 400)
                external_id = external_id.strip()
            elif source not in ('LOCAL', 'EXCEL') or actor is None or operation not in ('create', 'update'):
                raise CatalogError('Nguồn hoặc thao tác không hợp lệ.', 400)
            elif mode == 'MIS':
                raise CatalogError('Danh mục do MIS quản lý, chỉ được đọc.')
            lookup = {spec.model._meta.get_field(k).attname: values[k] for k in spec.keys}
            rows = spec.model.objects.all() if preview else spec.model.objects.select_for_update()
            row = rows.filter(**lookup).first()
            created = row is None
            if created:
                row = spec.model(**lookup)
            original = as_dict(spec, row)
            changed = [name for name in spec.fields if name in values and values[name] != original[name]]
            action = 'CREATE' if created else 'UPDATE'
            if source == 'MIS':
                if row.external_id and row.external_id != external_id:
                    raise CatalogError('Mã nghiệp vụ đã liên kết với ID MIS khác.')
                if rows.filter(external_id=external_id).exclude(**lookup).exists():
                    raise CatalogError('ID MIS đã liên kết với mã nghiệp vụ khác.')
                if not created and not row.external_id:
                    if changed:
                        raise CatalogError('Thông tin MIS khác dữ liệu nội bộ. Chưa liên kết hoặc ghi đè.')
                    action = 'LINK'
                if row.mis_revision is not None and revision <= row.mis_revision:
                    if revision == row.mis_revision and not changed:
                        return row, 'UNCHANGED'
                    raise CatalogError('Phiên bản MIS cũ hoặc trùng phiên bản nhưng khác dữ liệu.')
                row.external_id = external_id
                row.mis_revision = revision
                row.last_synced_at = timezone.now()
            else:
                if row.external_id:
                    raise CatalogError('Bản ghi đã liên kết MIS, không được sửa trực tiếp.')
                if operation == 'create' and not created:
                    raise CatalogError('Mã nghiệp vụ đã tồn tại.')
                if operation == 'update' and created:
                    raise CatalogError('Không tìm thấy bản ghi cần sửa.', 404)
                if operation == 'update' and not reason.strip():
                    raise CatalogError('Cần ghi lý do chỉnh sửa.', 400)
                if not created and not changed:
                    return row, 'UNCHANGED'
            for name in spec.fields:
                if name in values:
                    setattr(row, spec.model._meta.get_field(name).attname, values[name])
            row.data_source = source
            row.full_clean(validate_unique=False, validate_constraints=False)
            check_references(row, changed or created, original, source in ('LOCAL', 'EXCEL') and reason.strip())
            if preview:
                return row, action
            row.save(force_insert=created, force_update=not created)
            db.CatalogChange.objects.create(catalog=catalog, source=source, actor=actor, record_key=key,
                                            operation=action, detail=' · '.join(filter(None, [', '.join(changed), reason])))
            return row, action
    except (CatalogError, ValidationError, IntegrityError) as exc:
        if isinstance(exc, ValidationError):
            error = CatalogError('Dữ liệu không hợp lệ, kiểm tra mã tham chiếu và các trường: ' +
                                 ', '.join(exc.message_dict), 400)
        elif isinstance(exc, IntegrityError):
            error = CatalogError('Trùng mã hoặc tham chiếu không hợp lệ.')
        else:
            error = exc
        if preview:
            raise error
        db.CatalogChange.objects.create(catalog=catalog, source=source, actor=actor, record_key=key,
                                        operation='REJECT', detail=str(error))
        raise error


def eligible_enrollments(lop_hp, *, with_review=False):
    from .eligibility import resolve
    course = lop_hp if isinstance(lop_hp, db.LopHocPhan) else db.LopHocPhan.objects.get(pk=lop_hp)
    ids, review, block = resolve(course)
    enrollments = db.LopHocPhanSinhVien.objects.filter(lop_hp=course).select_related('sinh_vien').order_by('sinh_vien_id')
    eligible = enrollments.filter(is_eligible=True) if ids is None else enrollments.filter(sinh_vien_id__in=ids)
    return (eligible, review, block) if with_review else eligible
