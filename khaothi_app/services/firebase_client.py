"""Lazy Firestore client used by the Django integration layer.

The service-account path is read only from the environment.  It is never
stored in Django settings, source code, or the repository.
"""

import os
from functools import lru_cache

import firebase_admin
from firebase_admin import credentials, firestore


class FirebaseConfigurationError(RuntimeError):
    """Raised when Firestore credentials are not configured."""


@lru_cache(maxsize=1)
def get_firestore_client():
    credentials_path = os.environ.get('FIREBASE_CREDENTIALS', '').strip()
    if not credentials_path:
        raise FirebaseConfigurationError(
            'Set FIREBASE_CREDENTIALS to the Firebase service-account JSON path.'
        )
    if not os.path.isfile(credentials_path):
        raise FirebaseConfigurationError(
            f'Firebase credentials file not found: {credentials_path}'
        )

    project_id = os.environ.get('FIREBASE_PROJECT_ID', '').strip() or None
    try:
        app = firebase_admin.get_app()
    except ValueError:
        options = {'projectId': project_id} if project_id else None
        app = firebase_admin.initialize_app(
            credentials.Certificate(credentials_path), options=options
        )
    return firestore.client(app=app)


def list_collection_ids():
    """Read-only diagnostic helper; it does not create or mutate data."""
    return sorted(collection.id for collection in get_firestore_client().collections())
