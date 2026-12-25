from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from .catalog_excel import MAX_FILE, header, workbook_response
from .component_grades import GradeError, rule


def headings(book):
    return ["Mã sinh viên", "Họ tên"] + [
        f"{cfg.ten_cot_diem} [{key}] · {cfg.trong_so}% · /{cfg.thang_diem_toi_da}"
        for key, cfg in book.columns.items()
    ]


def export_marks(book):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Diem"
    header(sheet, headings(book))
    sheet.freeze_panes = "C2"
    for cell in sheet[1]:
        cell.data_type = "s"
    for index, (sid, student) in enumerate(book.students.items(), 2):
        for i, text in enumerate((sid, student.ho_ten), 1):
            cell = sheet.cell(index, i, text)
            cell.data_type = "s"
            cell.number_format = "@"
        for i, (key, cfg) in enumerate(book.columns.items(), 3):
            cell = sheet.cell(index, i)
            if (
                rule(student.ma_quy_che_dao_tao) != rule(cfg.ma_quy_che_dao_tao)
                or book.approved(sid)
                or not book.open_column(cfg)
            ):
                cell.fill = PatternFill("solid", fgColor="E2E8F0")
            val = book.scores.get((sid, key))
            if val is not None:
                cell.value = Decimal(val)
    info = workbook.create_sheet("HuongDan")
    info.append(["Lớp học phần", book.course.pk])
    info["B1"].data_type = "s"
    info.append(["Phiên bản", book.version()])
    info.append(
        [
            "Cách nhập",
            "Giữ nguyên tiêu đề và mã SV. Chỉ nhập số. Ô trống giữ nguyên điểm đã lưu.",
        ]
    )
    info.append(
        ["Ô màu xám", "Không áp dụng hoặc hiện bị khóa. Tệp không chứa điểm nháp."]
    )
    info.column_dimensions["A"].width = 24
    info.column_dimensions["B"].width = 100
    return workbook_response(workbook, "diem-thanh-phan")


def preview_marks(book, upload):
    if (
        not upload
        or Path(upload.name).suffix.lower() != ".xlsx"
        or upload.size > MAX_FILE
    ):
        raise GradeError("Chọn tệp .xlsx không quá 5 MB.", 400)
    wb = None
    try:
        raw = upload.read()
        with ZipFile(BytesIO(raw)) as archive:
            if (
                len(archive.infolist()) > 250
                or sum(i.file_size for i in archive.infolist()) > 24 * 1024 * 1024
                or any(n.lower().endswith("vbaproject.bin") for n in archive.namelist())
            ):
                raise GradeError("Tệp vượt giới hạn giải nén hoặc có macro.", 400)
        wb = load_workbook(
            BytesIO(raw), read_only=True, data_only=False, keep_links=False
        )
        if set(wb.sheetnames) != {"Diem", "HuongDan"}:
            raise GradeError("Hãy sử dụng đúng mẫu Excel xuất từ lớp.", 400)
        info = wb["HuongDan"]
        if info["B1"].value != book.course.pk:
            raise GradeError("Tệp thuộc lớp khác.", 400)
        book.check_version(info["B2"].value)
        sheet = wb["Diem"]
        sheet.reset_dimensions()
        rows = sheet.iter_rows()
        names = headings(book)
        if [c.value for c in next(rows, [])] != names:
            raise GradeError("Tiêu đề hoặc thứ tự cột không khớp mẫu.", 400)
        seen = set()
        changes = []
        for line, row in enumerate(rows, 2):
            if line > len(book.students) + 101:
                raise GradeError("Số dòng vượt danh sách lớp. Dùng mẫu mới.", 400)
            if all(c.value is None for c in row):
                continue
            if any(c.data_type in ("e", "f") for c in row) or any(
                c.value is not None for c in row[len(names) :]
            ):
                raise GradeError(f"Dòng {line} có công thức, lỗi hoặc thừa cột.", 400)
            sid = row[0].value
            if sid not in book.students or sid in seen:
                raise GradeError(f"Dòng {line} sai mã sinh viên hoặc bị trùng.", 400)
            if len(row) < 2 or row[1].value != book.students[sid].ho_ten:
                raise GradeError(
                    f"Dòng {line} không khớp họ tên với mã sinh viên.", 400
                )
            seen.add(sid)
            for key, cell in zip(book.columns, row[2:], strict=False):
                if cell.value is None:
                    continue
                old = book.scores.get((sid, key))
                try:
                    if old is not None and Decimal(
                        str(cell.value).replace(",", ".")
                    ) == Decimal(old):
                        continue
                except InvalidOperation:
                    pass
                changes.append(
                    {
                        "ma_sinh_vien": sid,
                        "cau_hinh": key,
                        "diem": cell.value,
                        "diem_cu": old,
                    }
                )
        if not changes:
            return {"cells": []}
        return {"cells": book.validate(changes)}
    except GradeError:
        raise
    except Exception as exc:
        raise GradeError(
            "Không đọc được Excel. Hãy tải lại mẫu .xlsx và bỏ mật khẩu tệp.", 400
        ) from exc
    finally:
        if wb:
            wb.close()
