"""Validate normalized MIS records before committing one catalog at a time."""

import hashlib
import json
from collections import Counter

from django.db import transaction
from django.utils import timezone

from ..models import CatalogChange, CatalogConflict
from .catalog import (
    CATALOGS,
    CatalogError,
    as_dict,
    lock_source,
    normalize,
    save_record,
)

MAX_ROWS = 100


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def prepare(catalog, item):
    if not isinstance(item, dict) or set(item) != {"external_id", "revision", "data"}:
        raise CatalogError("Mỗi dòng cần external_id, revision và data.", 400)
    code, revision = item["external_id"], item["revision"]
    if (
        not isinstance(code, str)
        or not code.strip()
        or not code.isprintable()
        or len(code) > 128
        or type(revision) is not int
        or not 0 < revision < 2**63
    ):
        raise CatalogError("Kiểm tra ID MIS và phiên bản nguyên dương.", 400)
    return {
        "external_id": code.strip(),
        "revision": revision,
        "data": normalize(CATALOGS[catalog], item["data"]),
    }


def identity(spec, item):
    return tuple(item["data"][key] for key in spec.keys)


def queue(catalog, item, issue):
    conflict, _ = CatalogConflict.objects.get_or_create(
        catalog=catalog,
        fingerprint=digest(item),
        status="OPEN",
        defaults={
            "external_id": item["external_id"],
            "revision": item["revision"],
            "proposed": item["data"],
            "issue": issue,
        },
    )
    return conflict.pk


def reconcile(catalog, item):
    # Only a successful write or exact replay for this business key may clear an issue.
    spec = CATALOGS[catalog]
    pending = CatalogConflict.objects.filter(
        catalog=catalog,
        external_id=item["external_id"],
        revision__lte=item["revision"],
        status="OPEN",
    ).select_for_update()
    for conflict in pending:
        if any(conflict.proposed[k] != item["data"][k] for k in spec.keys):
            continue
        if conflict.revision == item["revision"] and conflict.fingerprint != digest(
            item
        ):
            continue
        conflict.status = "RESOLVED"
        conflict.handled_at = timezone.now()
        conflict.reason = f"MIS đã gửi thành công phiên bản {item['revision']}."
        conflict.save(update_fields=["status", "handled_at", "reason"])


def current_data(catalog, conflict):
    spec = CATALOGS[catalog]
    lookup = {
        spec.model._meta.get_field(k).attname: conflict.proposed[k] for k in spec.keys
    }
    row = spec.model.objects.filter(**lookup).first()
    return as_dict(spec, row) if row else None


@transaction.atomic
def process_records(catalog, records, *, preview):
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_ROWS:
        raise CatalogError(f"Gửi từ 1 đến {MAX_ROWS} dòng trong mỗi lô.", 400)
    if not preview and lock_source(catalog).mode == "LOCAL":
        raise CatalogError("Danh mục đang dùng nguồn nội bộ.")
    spec = CATALOGS[catalog]
    keys, ids = Counter(), Counter()
    items, results = [], []
    for number, raw in enumerate(records, 1):
        result = {"row": number}
        results.append(result)
        try:
            item = prepare(catalog, raw)
            keys[identity(spec, item)] += 1
            ids[item["external_id"]] += 1
            items.append((result, item))
        except CatalogError as error:
            result.update(operation="REJECT", error=str(error), status=error.status)
    for result, item in items:
        try:
            if keys[identity(spec, item)] > 1 or ids[item["external_id"]] > 1:
                raise CatalogError("Trùng mã nghiệp vụ hoặc ID MIS trong lô.", 400)
            _, action = save_record(
                catalog, source="MIS", preview=True, simulate_mis=preview, **item
            )
            result["operation"] = action
        except CatalogError as error:
            result.update(operation="REJECT", error=str(error), status=error.status)
            if not preview and error.status == 409:
                result["conflict_id"] = queue(catalog, item, str(error))
    errors = [result for result in results if "error" in result]
    if errors and not preview:
        CatalogChange.objects.create(
            catalog=catalog,
            source="MIS",
            operation="REJECT",
            record_key=json.dumps(
                identity(spec, items[0][1]), ensure_ascii=False, separators=(",", ":")
            )
            if len(records) == 1 and items
            else "",
            detail=errors[0]["error"]
            if len(records) == 1
            else f"Từ chối lô có {len(errors)}/{len(records)} dòng lỗi. Không ghi danh mục.",
        )
    if not preview and not errors:
        for result, item in items:
            _, action = save_record(catalog, source="MIS", **item)
            result["operation"] = action
            reconcile(catalog, item)
    report = {
        "rows": results,
        "preview": preview,
        "committed": not preview and not errors,
        "invalid": len(errors),
    }
    if errors:
        report["error"] = "Có dòng không hợp lệ. Chưa ghi danh mục."
    return report, (200 if preview or not errors else max(r["status"] for r in errors))
