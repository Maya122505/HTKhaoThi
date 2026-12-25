"""Export the proposed inbound contract without requiring credentials or database data."""

import json

from django.core.management.base import BaseCommand
from django.urls import reverse

from ...services.catalog import CATALOGS, schema
from ...services.mis_catalog import MAX_ROWS
from ...views.views_sinh_vien import PortalEventSerializer

SAMPLES = {
    "khoa": {"ma_khoa": "K", "ten_khoa": "Khoa"},
    "bo-mon": {"ma_bo_mon": "B", "ten_bo_mon": "Bộ môn", "khoa": "K"},
    "lop-hanh-chinh": {"ma_lop": "L", "ten_lop": "Lớp"},
    "sinh-vien": {"ma_sinh_vien": "S", "ho_ten": "Sinh viên", "lop_hanh_chinh": "L"},
    "giang-vien": {
        "ma_giang_vien": "G",
        "ho_ten": "Giảng viên",
        "khoa": "K",
        "bo_mon": "B",
    },
    "nhan-vien": {"ma_nhan_vien": "N", "ho_ten": "Nhân viên", "khoa": "K"},
    "hoc-phan": {
        "ma_hoc_phan": "H",
        "ten_hoc_phan": "Học phần",
        "so_tin_chi": 2,
        "khoa": "K",
        "bo_mon": "B",
    },
    "lop-hoc-phan": {
        "ma_lop_hp": "C",
        "hoc_phan": "H",
        "nam_hoc": "2026",
        "hoc_ky": "1",
        "giang_vien": "G",
    },
    "phong-thi": {"ma_phong": "P", "ten_phong": "Phòng", "suc_chua": 25},
    "dang-ky": {"lop_hp": "C", "sinh_vien": "S", "is_eligible": False},
}

EVENT = {
    "ma_su_kien": "DEMO-1",
    "ma_sinh_vien": "S",
    "loai_thao_tac": "DangKyVangThi",
    "noi_dung": "Đề nghị đối chiếu hồ sơ",
    "thoi_diem": "2026-12-14T09:00:00+07:00",
}


def obj(properties, required=None):
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties) if required is None else required,
    }


def catalog_record(spec):
    fields = {}
    required = []
    for field in schema(spec):
        name = field["name"]
        kind = field["type"]
        prop = {"type": "string" if kind == "text" else kind}
        if kind == "text":
            prop["maxLength"] = field["max_length"] or 50
            prop["minLength"] = 1
        if kind == "integer":
            prop.update(minimum=1, maximum=2147483647)
        if field["required"]:
            required.append(name)
        else:
            prop["type"] = [prop["type"], "null"]
        model_field = spec.model._meta.get_field(name)
        if model_field.is_relation:
            prop["x-reference-catalog"] = next(
                k for k, v in CATALOGS.items() if v.model == model_field.related_model
            )
        fields[name] = prop
    return obj(
        {
            "external_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "revision": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
            "data": {**obj(fields, required), "x-business-key": list(spec.keys)},
        }
    )


def route(operation, auth, body, example, result, *, batch=False):
    success = {
        "description": "Đã tiếp nhận",
        "content": {"application/json": {"schema": result}},
    }
    responses = {"200": success}
    if not batch:
        responses["201"] = success
    for code, message in (
        ("400", "Dữ liệu sai"),
        ("401", "Khóa sai"),
        ("409", "Xung đột hoặc nguồn bị khóa"),
        ("415", "Cần JSON"),
        ("503", "Chưa có khóa riêng"),
    ):
        responses[code] = {
            "description": message,
            "content": {"application/json": {"schema": {"type": "object"}}},
        }
    return {
        "post": {
            "operationId": operation,
            "security": [{auth: []}],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": body, "example": example}},
            },
            "responses": responses,
        }
    }


def contract():
    paths = {}
    schemas = {}
    action = {"type": "string", "enum": ["CREATE", "UPDATE", "LINK", "UNCHANGED"]}
    batch_result = obj(
        {
            "rows": {
                "type": "array",
                "items": obj({"row": {"type": "integer"}, "operation": action}),
            },
            "preview": {"const": False},
            "committed": {"const": True},
            "invalid": {"const": 0},
        }
    )
    for name, spec in CATALOGS.items():
        schemas[name] = catalog_record(spec)
        ref = {"$ref": "#/components/schemas/" + name}
        sample = {"external_id": "DEMO-" + name, "revision": 1, "data": SAMPLES[name]}
        paths[reverse("mis_catalog", args=[name])] = route(
            "receive-" + name, "MisBearer", ref, sample, obj({"operation": action})
        )
        paths[reverse("mis_catalog_batch", args=[name])] = route(
            "batch-" + name,
            "MisBearer",
            obj(
                {
                    "records": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_ROWS,
                        "items": ref,
                    }
                }
            ),
            {"records": [sample]},
            batch_result,
            batch=True,
        )
    fields = PortalEventSerializer().fields
    properties = {
        k: {
            "type": "string",
            "maxLength": v.max_length,
            "minLength": int(not v.allow_blank),
        }
        for k, v in fields.items()
        if k != "thoi_diem"
    }
    properties["thoi_diem"] = {"type": "string", "format": "date-time"}
    paths[reverse("student_portal:events")] = route(
        "student-event",
        "PortalBearer",
        obj(properties, [k for k, v in fields.items() if v.required]),
        EVENT,
        obj({"ma_su_kien": {"type": "string"}, "da_nhan": {"const": True}}),
    )
    return {
        "openapi": "3.1.0",
        "info": {"title": "Khảo thí KTHP · API tiếp nhận đề xuất", "version": "0.1.0"},
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {
                key: {"type": "http", "scheme": "bearer"}
                for key in ("MisBearer", "PortalBearer")
            },
        },
    }


class Command(BaseCommand):
    help = "Export the proposed OpenAPI contract to stdout"

    def handle(self, *args, **options):
        return json.dumps(contract(), ensure_ascii=False, indent=2)
