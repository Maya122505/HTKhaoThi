"""Replay committed SQLite changes to Firestore, including bulk ORM writes."""
from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from ...services.firebase_client import get_firestore_client
from .firestore_migrate import collection_name, document_for, document_id


class Command(BaseCommand):
    help = 'Inspect or replay the durable Firestore outbox.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')
        parser.add_argument('--limit', type=int, default=400)

    def handle(self, *args, **options):
        if connection.vendor != 'sqlite':
            raise CommandError('Firestore outbox currently requires SQLite.')
        limit = options['limit']
        if not 1 <= limit <= 400:
            raise CommandError('Limit must be between 1 and 400.')
        from ...services.firestore_attendance import native_events_enabled
        if options['commit'] and native_events_enabled():
            # A failed local projection must not let stale local rows overwrite
            # the authoritative attendance or close-session transaction.
            from ...services.firestore_attendance import recover_pending
            recover_pending()
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM khaothi_firestore_outbox')
            pending = cursor.fetchone()[0]
        self.stdout.write(f'Pending changes: {pending}')
        if not options['commit'] or not pending:
            return
        client = get_firestore_client()
        with transaction.atomic():
            with connection.cursor() as cursor:
                # Acquire the SQLite writer lock before selecting the next batch.
                cursor.execute('UPDATE khaothi_firestore_outbox SET model=model WHERE 0')
                cursor.execute('SELECT id, model, source_pk FROM khaothi_firestore_outbox ORDER BY id LIMIT %s', [limit])
                changes = cursor.fetchall()
                if not changes:
                    return
                batch = client.batch()
                has_writes = False
                for name, pk in dict.fromkeys((name, pk) for _, name, pk in changes):
                    model = apps.get_model('khaothi_app', name)
                    reference = client.collection(collection_name(model)).document(document_id(pk))
                    current = model.objects.filter(pk=pk).first()
                    if name == 'sukiencongsinhvien' and settings.FIREBASE_NATIVE_PORTAL:
                        # Native immutable events are authoritative in Firestore.
                        # Replaying the local compatibility copy must never replace them.
                        if current is None:
                            continue
                        from ...services.firestore_portal import _event_fields
                        _, data = document_for(model, current)
                        snapshot = reference.get()
                        if snapshot.exists:
                            if _event_fields(snapshot.to_dict()) != _event_fields(data):
                                raise CommandError('Native portal event conflicts with local record; replay retained.')
                        else:
                            batch.create(reference, data)
                            has_writes = True
                        continue
                    if current is None:
                        batch.delete(reference)
                    else:
                        _, data = document_for(model, current)
                        batch.set(reference, data)
                    has_writes = True
                if has_writes:
                    batch.commit(timeout=20)
                cursor.execute('DELETE FROM khaothi_firestore_outbox WHERE id <= %s', [changes[-1][0]])
        self.stdout.write(self.style.SUCCESS(f'Replayed {len(changes)} changes.'))
