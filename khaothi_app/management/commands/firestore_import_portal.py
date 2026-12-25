"""Recover Firestore-first events whose local compatibility write did not finish."""
from django.core.management.base import BaseCommand, CommandError

from ...models import SuKienCongSinhVien
from ...services.firestore_portal import materialize_event, PortalConflict
from ...services.firestore_repository import FirestoreRepository


class Command(BaseCommand):
    help = 'Inspect or recover Firebase student-portal events into the local compatibility database.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')

    def handle(self, *args, **options):
        local = set(SuKienCongSinhVien.objects.values_list('pk', flat=True))
        rows = FirestoreRepository(SuKienCongSinhVien).list()
        missing = [row for row in rows if row['_source_pk'] not in local]
        self.stdout.write(f'Cloud events missing locally: {len(missing)}')
        if not options['commit']:
            return
        count = 0
        for row in missing:
            try:
                materialize_event(row['_source_pk'], row)
            except PortalConflict as exc:
                raise CommandError(str(exc)) from exc
            count += 1
        self.stdout.write(self.style.SUCCESS(f'Recovered {count} events.'))
