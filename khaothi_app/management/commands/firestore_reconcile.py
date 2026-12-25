from django.apps import apps
from django.core.management.base import BaseCommand, CommandError

from ...services.firebase_client import FirebaseConfigurationError, get_firestore_client
from .firestore_migrate import collection_name, document_id, document_for


class Command(BaseCommand):
    help = 'Compare SQLite records with Firestore document IDs and field values.'

    def add_arguments(self, parser):
        parser.add_argument('--model', help='Only reconcile one model name.')

    def handle(self, *args, **options):
        selected = options.get('model')
        models_to_check = list(apps.get_app_config('khaothi_app').get_models())
        if selected:
            models_to_check = [m for m in models_to_check if m.__name__ == selected]
            if not models_to_check:
                raise CommandError(f'Không tìm thấy model: {selected}')
        try:
            client = get_firestore_client()
        except (FirebaseConfigurationError, Exception) as exc:
            raise CommandError(f'Không kết nối được Firestore: {exc.__class__.__name__}') from exc

        total_source = total_target = 0
        failures = 0
        for model in models_to_check:
            source = {}
            for row in model.objects.iterator():
                pk, data = document_for(model, row)
                source[document_id(pk)] = data
            target = {doc.id: doc.to_dict() for doc in client.collection(collection_name(model)).stream()}
            expected_ids = set(source)
            target_ids = set(target)
            source_ids = expected_ids
            missing = expected_ids - target_ids
            extra = target_ids - expected_ids
            total_source += len(source_ids)
            total_target += len(target_ids)
            changed = sum(source[key] != target[key] for key in expected_ids & target_ids)
            if missing or extra or changed:
                failures += 1
                self.stdout.write(self.style.ERROR(
                    f'{collection_name(model)}: source={len(source_ids)} target={len(target_ids)} '
                    f'missing={len(missing)} extra={len(extra)} changed={changed}'
                ))
            elif source_ids:
                self.stdout.write(f'{collection_name(model)}: OK ({len(source_ids)})')
        if failures:
            raise CommandError(f'{failures} collection không khớp dữ liệu.')
        self.stdout.write(self.style.SUCCESS(
            f'Reconciled: source={total_source} target={total_target}'
        ))
