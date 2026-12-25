from django.core.management.base import BaseCommand, CommandError

from ...services.firebase_client import (
    FirebaseConfigurationError,
    list_collection_ids,
)


class Command(BaseCommand):
    help = 'Check read-only connectivity to the configured Cloud Firestore project.'

    def handle(self, *args, **options):
        try:
            collections = list_collection_ids()
        except (FirebaseConfigurationError, Exception) as exc:
            # Keep credentials and provider response details out of the console.
            raise CommandError(f'Không kết nối được Firestore: {exc.__class__.__name__}') from exc
        self.stdout.write(self.style.SUCCESS(
            f'Firestore connected; collections={collections}'
        ))
