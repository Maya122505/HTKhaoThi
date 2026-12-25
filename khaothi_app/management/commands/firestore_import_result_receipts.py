from django.core.management.base import BaseCommand

from ...models import GradePublication
from ...services.firebase_client import get_firestore_client
from ...services.firestore_results import RECEIPT_COLLECTION, project_receipt


class Command(BaseCommand):
    help = 'Inspect or recover native result acknowledgements into the compatibility database.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')

    def handle(self, *args, **options):
        known = set(GradePublication.objects.filter(acknowledged_at__isnull=False).values_list('pk', flat=True))
        rows = [doc.to_dict() for doc in get_firestore_client().collection(RECEIPT_COLLECTION).stream()]
        missing = [row for row in rows if row['publication_id'] not in known]
        self.stdout.write(f'Native result receipts missing locally: {len(missing)}')
        if options['commit']:
            for row in missing:
                project_receipt(row)
            self.stdout.write(self.style.SUCCESS(f'Recovered {len(missing)} receipts.'))
