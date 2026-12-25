from django.core.management.base import BaseCommand
from django.db import connection

from ...services.firebase_client import get_firestore_client
from ...services.firestore_reminders import AUDIT_COLLECTION, project_audit


class Command(BaseCommand):
    help = 'Inspect or restore native reminder audit records missing from the local audit timeline.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')

    def handle(self, *args, **options):
        with connection.cursor() as cursor:
            cursor.execute('SELECT event_id FROM khaothi_native_reminder_audit_receipt')
            known = {row[0] for row in cursor.fetchall()}
        documents = get_firestore_client().collection(AUDIT_COLLECTION).stream()
        missing = [(doc.id, doc.to_dict()) for doc in documents if doc.id not in known]
        self.stdout.write(f'Native reminder audits missing locally: {len(missing)}')
        if options['commit']:
            count = sum(project_audit(key, record) for key, record in missing)
            self.stdout.write(self.style.SUCCESS(f'Recovered {count} records.'))
