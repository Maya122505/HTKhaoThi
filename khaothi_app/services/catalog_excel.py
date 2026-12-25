"""Import one catalog per workbook. No workbook or preview data is persisted."""
import hashlib
import json
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from django.core import signing
from django.db import transaction
from django.http import HttpResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from ..models import AuditLog, CatalogChange, CatalogSource
from .catalog import CATALOGS, CatalogError, as_dict, lock_source, save_record, schema

MAX_ROWS = 1000
MAX_FILE = 5 * 1024 * 1024
PREVIEW_TTL = 15 * 60
SALT = 'catalog-xlsx-v1'


def workbook_response(book, filename):
    output = BytesIO()
    book.save(output)
    response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{filename}.xlsx"'
    response['Cache-Control'] = 'private, no-store'
    return response


def header(sheet, names):
    sheet.append(names)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='9E1C22')
        sheet.column_dimensions[cell.column_letter].width = max(20, len(cell.value) + 5)
    sheet.freeze_panes = 'A2'


def template(catalog, *, with_data=False):
    spec = CATALOGS[catalog]
    fields = list(schema(spec))
    book = Workbook()
    sheet = book.active
    sheet.title = 'DuLieu'
    header(sheet, ['thao_tac', *spec.keys, *spec.fields])
    info = book.create_sheet('HuongDan')
    header(info, ['Cột', 'Yêu cầu', 'Cách nhập'])
    info.column_dimensions['C'].width = 95
    info.append(['thao_tac', 'Tùy chọn', 'THEM hoặc để trống để tạo mới. SUA để cập nhật theo mã và ghi lý do trên màn hình.'])
    for cell, field in zip(sheet[1], [{'type': 'operation'}, *fields]):
        col = cell.column_letter
        kind = field['type']
        if kind == 'text':
            sheet.column_dimensions[col].number_format = '@'
            # Some Excel clients ignore the column format when pasting.
            for i in range(2, MAX_ROWS + 2):
                sheet.cell(i, cell.column).number_format = '@'
        if kind in ('operation', 'boolean'):
            values = 'THEM,SUA' if kind == 'operation' else 'Có,Không'
            validation = DataValidation(type='list', formula1=f'"{values}"', allow_blank=kind == 'operation')
            validation.showErrorMessage = True
            validation.error = 'Chọn giá trị trong danh sách.'
            sheet.add_data_validation(validation)
            validation.add(f'{col}2:{col}{MAX_ROWS + 1}')
        if kind != 'operation':
            hint = {'text': 'Văn bản. Mã tham chiếu phải tồn tại trong danh mục liên quan.',
                    'integer': 'Số nguyên dương.', 'boolean': 'Chọn Có hoặc Không.'}[kind]
            info.append([field['name'], 'Bắt buộc' if field['required'] else 'Tùy chọn', hint])
    info.append(['SUA', 'Cập nhật', 'Cột tùy chọn để trống giữ nguyên giá trị cũ. Không nhập công thức.'])
    info.append(['DuLieu', spec.label, f'Tối đa {MAX_ROWS} dòng. Không đổi tên cột hoặc tên trang DuLieu.'])
    if with_data:
        if CatalogSource.objects.filter(pk=catalog, mode='MIS').exists():
            raise CatalogError('Danh mục chỉ nhận dữ liệu từ MIS.')
        records = list(spec.model.objects.filter(external_id__isnull=True).order_by(*spec.keys)[:MAX_ROWS + 1])
        if len(records) > MAX_ROWS:
            raise CatalogError('Danh mục vượt giới hạn tệp cập nhật. Hãy dùng mẫu trống và chia nhỏ các lô.')
        if not records:
            raise CatalogError('Không có bản ghi nội bộ để xuất.', 400)
        for number, record in enumerate(records, 2):
            values = as_dict(spec, record)
            sheet.cell(number, 1, 'SUA')
            for column, field in enumerate(fields, 2):
                value = values[field['name']]
                if isinstance(value, bool):
                    value = 'Có' if value else 'Không'
                cell = sheet.cell(number, column, value)
                if isinstance(value, str):
                    cell.data_type = 's'
        return workbook_response(book, 'doi-chieu-' + catalog)
    return workbook_response(book, 'mau-' + catalog)


def errors_file(catalog, rows):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Loi'
    spec = CATALOGS[catalog]
    header(sheet, ['Dòng Excel', 'Lỗi', 'thao_tac', *spec.keys, *spec.fields])
    sheet.column_dimensions['B'].width = 75
    for item in rows:
        if item['error']:
            sheet.append([item['line'], item['error'], *item['cells']])
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
    return workbook_response(book, 'loi-' + catalog)


def parse_upload(upload, spec):
    if not upload or Path(upload.name).suffix.lower() != '.xlsx' or upload.size > MAX_FILE:
        raise CatalogError('Chọn tệp .xlsx không quá 5 MB.', 400)
    raw = upload.read()
    book = None
    try:
        with ZipFile(BytesIO(raw)) as archive:
            if len(archive.infolist()) > 250 or sum(i.file_size for i in archive.infolist()) > 24 * 1024 * 1024:
                raise CatalogError('Tệp Excel vượt giới hạn giải nén.', 400)
            if any(n.lower().endswith('vbaproject.bin') for n in archive.namelist()):
                raise CatalogError('Không hỗ trợ tệp chứa macro.', 400)
        book = load_workbook(BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        if 'DuLieu' not in book.sheetnames:
            raise CatalogError('Thiếu trang DuLieu. Hãy tải mẫu của danh mục đã chọn.', 400)
        sheet = book['DuLieu']
        names = ['thao_tac', *spec.keys, *spec.fields]
        sheet.reset_dimensions()
        result = []
        for number, cells in enumerate(sheet.iter_rows(), start=1):
            if number > MAX_ROWS + 1:
                raise CatalogError(f'Chỉ nhận dữ liệu đến dòng {MAX_ROWS + 1} của trang DuLieu.', 400)
            if any(c.value is not None for c in cells[len(names):]):
                raise CatalogError(f'Dòng {number} có cột ngoài mẫu.', 400)
            values = [c.value for c in cells[:len(names)]]
            if number == 1:
                if values != names:
                    raise CatalogError('Tên hoặc thứ tự cột không đúng mẫu danh mục.', 400)
                continue
            if all(v is None or str(v).strip() == '' for v in values):
                continue
            values += [None] * (len(names) - len(values))
            error = 'Không nhận công thức hoặc ô lỗi Excel.' if any(c.data_type in ('f','e') for c in cells) else ''
            result.append((number, values, error))
        if not result:
            raise CatalogError('Trang DuLieu chưa có bản ghi.', 400)
        return hashlib.sha256(raw).hexdigest(), result
    except CatalogError:
        raise
    except Exception as exc:
        raise CatalogError('Không đọc được tệp Excel. Hãy dùng mẫu .xlsx và bỏ mật khẩu tệp.', 400) from exc
    finally:
        if book is not None:
            book.close()


def convert(fields, values):
    data = {}
    for field, value in zip(fields, values):
        name = field['name']
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == '':
            continue
        if field['type'] == 'text' and not isinstance(value, str):
            raise CatalogError(f'Cột {name} phải ở dạng văn bản để giữ nguyên mã và số 0 đầu.', 400)
        if field['type'] == 'boolean' and type(value) is not bool:
            choices = {'có': True, 'không': False, 'true': True, 'false': False, '1': True, '0': False}
            key = str(value).casefold()
            if key not in choices:
                raise CatalogError(f'Cột {name} cần chọn Có hoặc Không.', 400)
            value = choices[key]
        if field['type'] == 'integer' and isinstance(value, str) and value.isdecimal() and len(value) <= 10:
            value = int(value)
        data[name] = value
    return data


def inspect_rows(catalog, records, actor, reason, *, locking=False):
    spec = CATALOGS[catalog]
    fields = list(schema(spec))
    results = []
    groups = defaultdict(list)
    for number, values, error in records:
        item = {'line': number, 'cells': [str(v)[:300] if v is not None else '' for v in values],
                'error': error, 'action': '', 'before': {}, 'after': {}}
        results.append(item)
        key = tuple(str(v).strip() if v is not None else '' for v in values[1:1+len(spec.keys)])
        if all(key):
            groups[key].append(item)
        if error:
            continue
        try:
            operation = {'THEM':'create', 'SUA':'update', '':'create'}.get(
                str(values[0] if values[0] is not None else '').strip().upper())
            if not operation:
                raise CatalogError('Cột thao_tac chỉ nhận THEM hoặc SUA.')
            data = convert(fields, values[1:])
            if operation == 'update':
                query = spec.model.objects
                if locking:
                    query = query.select_for_update()
                old = query.filter(**{k:data.get(k) for k in spec.keys}).first()
                if old:
                    item['before'] = as_dict(spec, old)
            row, action = save_record(catalog, data, source='EXCEL', actor=actor, operation=operation,
                                      reason=reason, preview=True)
            item.update(action=action, after=as_dict(spec, row), data=data)
        except CatalogError as exc:
            item['error'] = str(exc)
    for duplicates in groups.values():
        if len(duplicates) > 1:
            lines = ', '.join(str(r['line']) for r in duplicates[:6])
            for item in duplicates:
                item['error'] = 'Trùng mã trong tệp tại các dòng ' + lines + ('…' if len(duplicates)>6 else '')
    return results


def fingerprint(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def preview_info(rows):
    counts = Counter('ERROR' if r['error'] else r['action'] for r in rows)
    return {key: counts[key] for key in ('CREATE', 'UPDATE', 'UNCHANGED', 'ERROR')}


def process(catalog, upload, actor, reason, stage, token):
    file_hash, records = parse_upload(upload, CATALOGS[catalog])
    identity = [catalog, actor.pk, file_hash, hashlib.sha256(reason.encode()).hexdigest()]
    if stage == 'confirm':
        try:
            signed = signing.loads(token, salt=SALT, max_age=PREVIEW_TTL)
        except signing.BadSignature as exc:
            raise CatalogError('Bản xem trước không hợp lệ hoặc đã hết hạn. Vui lòng kiểm tra lại.') from exc
        if signed['identity'] != identity:
            raise CatalogError('Tệp, người nhập hoặc lý do đã thay đổi. Vui lòng xem trước lại.')
        with transaction.atomic():
            mode = lock_source(catalog).mode
            if mode == 'MIS' or mode != signed['mode']:
                raise CatalogError('Nguồn dữ liệu đã thay đổi. Vui lòng xem trước lại.')
            rows = inspect_rows(catalog, records, actor, reason, locking=True)
            if any(r['error'] for r in rows) or fingerprint(rows) != signed['state']:
                raise CatalogError('Dữ liệu đã thay đổi sau khi xem trước. Chưa ghi dòng nào.')
            for row in rows:
                if row['action'] == 'UNCHANGED':
                    continue
                save_record(catalog, row['data'], source='EXCEL', actor=actor, reason=reason,
                            operation='create' if row['action'] == 'CREATE' else 'update')
            counts = preview_info(rows)
            summary = (f"Thêm {counts['CREATE']}, sửa {counts['UPDATE']}, giữ nguyên {counts['UNCHANGED']}"
                       + (' · ' + reason if reason else ''))
            CatalogChange.objects.create(catalog=catalog, source='EXCEL', actor=actor,
                                         record_key=file_hash, operation='IMPORT', detail=summary)
            AuditLog.objects.create(actor=actor, action=f'Nhập Excel {catalog} · {summary}')
            return {'counts': counts}
    mode = CatalogSource.objects.filter(pk=catalog).values_list('mode', flat=True).first() or 'LOCAL'
    if mode == 'MIS':
        raise CatalogError('Danh mục chỉ nhận dữ liệu từ MIS.')
    rows = inspect_rows(catalog, records, actor, reason)
    counts = preview_info(rows)
    if stage == 'errors':
        if not counts['ERROR']:
            raise CatalogError('Không còn lỗi. Vui lòng xem trước lại.')
        return errors_file(catalog, rows)
    result = {'counts': counts, 'rows': rows}
    if not counts['ERROR'] and (counts['CREATE'] or counts['UPDATE']):
        result['token'] = signing.dumps({'identity':identity, 'mode':mode, 'state':fingerprint(rows)}, salt=SALT)
    return result
