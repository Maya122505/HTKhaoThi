from django.core.management.base import BaseCommand
from django.db import connection

from ...services.firebase_client import get_firestore_client
from ...services.firestore_attendance import EVENT_COLLECTION, project


class Command(BaseCommand):
    help = 'Inspect or recover Firestore attendance and session-closing events.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')

    def handle(self, *args, **options):
        with connection.cursor() as cursor:
            cursor.execute('SELECT event_id FROM khaothi_native_attendance_receipt')
            known = {row[0] for row in cursor.fetchall()}
        events = [doc.to_dict() for doc in get_firestore_client().collection(EVENT_COLLECTION).stream() if doc.id not in known]
        self.stdout.write(f'Native attendance events missing locally: {len(events)}')
        if options['commit']:
            for event in sorted(events, key=lambda row: row['timestamp']):
                project(event)
            self.stdout.write(self.style.SUCCESS(f'Recovered {len(events)} events.'))
