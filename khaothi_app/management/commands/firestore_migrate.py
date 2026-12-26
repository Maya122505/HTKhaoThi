"""Copy Django records to Firestore with a safe dry-run default.

This command preserves the current Django schema as document collections. It
does not delete anything in Firestore. Decimal values are strings so exam
scores do not lose precision during the first migration.
"""

import base64
import datetime as dt
import json
from decimal import Decimal
from urllib.parse import quote

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import models

from ...services.firebase_client import FirebaseConfigurationError, get_firestore_client


def firestore_value(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return {'_type': 'bytes', 'base64': base64.b64encode(value).decode('ascii')}
    if isinstance(value, (dict, list, tuple)):
        return json.loads(json.dumps(value, default=str))
    return str(value)


def collection_name(model):
    return f"khaothi_{model._meta.model_name}"


def document_id(value):
    encoded = quote(str(value), safe='')
    if encoded in ('.', '..'):
        return encoded.replace('.', '%2E')
    if encoded.startswith('__') and encoded.endswith('__'):
        return '%5F' + encoded[1:]
    return encoded


def document_for(model, row):
    data = {'_source_pk': str(row.pk), '_model': model._meta.label}
    if model._meta.model_name in {'auditlog', 'accessevent', 'catalogchange'}:
        data['_sequence'] = int(row.pk)
    for field in model._meta.concrete_fields:
        if field.primary_key:
            continue
        data[field.attname] = firestore_value(getattr(row, field.attname))
    return str(row.pk), data


class Command(BaseCommand):
    help = 'Dry-run or copy Django records into Cloud Firestore.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true', help='Actually write documents to Firestore.')
        parser.add_argument('--model', help='Only migrate one model name, e.g. DonPhucKhao.')

    def handle(self, *args, **options):
        selected = options.get('model')
        models_to_copy = list(apps.get_app_config('khaothi_app').get_models())
        if selected:
            models_to_copy = [m for m in models_to_copy if m.__name__ == selected]
            if not models_to_copy:
                raise CommandError(f'Không tìm thấy model: {selected}')

        client = None
        if options['commit']:
            try:
                client = get_firestore_client()
            except (FirebaseConfigurationError, Exception) as exc:
                raise CommandError(f'Không kết nối được Firestore: {exc.__class__.__name__}') from exc

        total = 0
        for model in models_to_copy:
            rows = model.objects.all().iterator()
            count = 0
            batch = client.batch() if client else None
            pending = 0
            for row in rows:
                doc_id, data = document_for(model, row)
                count += 1
                if batch is not None:
                    batch.set(client.collection(collection_name(model)).document(document_id(doc_id)), data)
                    pending += 1
                    if pending == 400:
                        batch.commit()
                        batch = client.batch()
                        pending = 0
            if batch is not None and pending:
                batch.commit()
            total += count
            mode = 'written' if client else 'would-write'
            self.stdout.write(f'{collection_name(model)}: {count} documents ({mode})')
        self.stdout.write(self.style.SUCCESS(
            f'Total documents: {total}; mode={"commit" if client else "dry-run"}'
        ))
