"""Backfill the numeric log sort key without replacing cloud documents."""
from django.core.management.base import BaseCommand, CommandError

from ...models import AccessEvent, AuditLog, CatalogChange
from ...services.firebase_client import get_firestore_client
from .firestore_migrate import collection_name


class Command(BaseCommand):
    help = 'Inspect legacy log keys. Only --commit writes missing numeric sort keys.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')
        parser.add_argument('--max-writes', type=int, default=100)

    def handle(self, *args, **options):
        remaining = options['max_writes']
        if remaining < 1:
            raise CommandError('--max-writes must be positive')
        client = get_firestore_client()
        for model in (AuditLog, AccessEvent, CatalogChange):
            collection = client.collection(collection_name(model))
            query = collection.select(['_source_pk', '_sequence']).order_by('__name__')
            missing = written = 0
            while True:
                page = list(query.limit(200).stream())
                for snapshot in page:
                    data = snapshot.to_dict()
                    key = str(data.get('_source_pk', snapshot.id))
                    if not key.isascii() or not key.isdigit() or key != snapshot.id:
                        raise CommandError(f'Invalid log id in {collection.id}')
                    if '_sequence' in data:
                        if type(data['_sequence']) is not int or data['_sequence'] != int(key):
                            raise CommandError(f'Inconsistent sequence in {collection.id}/{key}')
                        continue
                    missing += 1
                    if options['commit'] and remaining:
                        snapshot.reference.update(
                            {'_sequence': int(key)},
                            option=client.write_option(last_update_time=snapshot.update_time))
                        remaining -= 1
                        written += 1
                if len(page) < 200:
                    break
                query = query.start_after(page[-1])
            self.stdout.write(f'{collection.id}: missing_before={missing} updated={written}')
