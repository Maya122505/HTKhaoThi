from django.core.management.base import BaseCommand

from ...models import PhanCongCoiThi
from ...services.firebase_client import get_firestore_client
from ...services.firestore_invigilation import CONFIRMATION_COLLECTION, project_confirmation


class Command(BaseCommand):
    help = 'Inspect or recover native invigilation confirmations into the compatibility database.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')

    def handle(self, *args, **options):
        known = set(PhanCongCoiThi.objects.filter(is_confirmed=True).values_list('pk', flat=True))
        rows = [doc.to_dict() for doc in get_firestore_client().collection(CONFIRMATION_COLLECTION).stream()]
        missing = [row for row in rows if row['assignment_id'] not in known]
        self.stdout.write(f'Native invigilation confirmations missing locally: {len(missing)}')
        if options['commit']:
            for row in missing:
                project_confirmation(row)
            self.stdout.write(self.style.SUCCESS(f'Recovered {len(missing)} confirmations.'))
