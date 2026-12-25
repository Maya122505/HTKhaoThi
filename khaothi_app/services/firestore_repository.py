"""Small read repository for the Firestore migration boundary.

Firestore documents use the same collection/document convention as
``firestore_migrate``.  This class deliberately exposes plain dictionaries;
it does not pretend that Firestore is a Django ORM backend.
"""

from ..management.commands.firestore_migrate import collection_name, document_id
from .firebase_client import get_firestore_client
from google.cloud.firestore_v1.base_query import FieldFilter


def model_from_record(model, row):
    """Materialize a typed, unsaved model for existing read calculations."""
    values = {}
    for field in model._meta.concrete_fields:
        if field.attname in row:
            converter = field.target_field if field.is_relation else field
            values[field.attname] = converter.to_python(row[field.attname])
    return model(**values)


class FirestoreRepository:
    def __init__(self, model):
        self.model = model
        self.collection = get_firestore_client().collection(collection_name(model))

    def _decode(self, snapshot):
        data = snapshot.to_dict() or {}
        field = self.model._meta.pk
        pk = field.to_python(data.get('_source_pk', snapshot.id))
        data['_source_pk'] = pk
        data[field.attname] = pk
        return data

    def get(self, pk):
        snapshot = self.collection.document(document_id(pk)).get()
        if not snapshot.exists:
            return None
        return self._decode(snapshot)

    def get_many(self, keys):
        references = [self.collection.document(document_id(pk)) for pk in dict.fromkeys(keys) if pk is not None]
        result = {}
        client = get_firestore_client()
        for offset in range(0, len(references), 100):
            for snapshot in client.get_all(references[offset:offset + 100]):
                if snapshot.exists:
                    row = self._decode(snapshot)
                    result[row['_source_pk']] = row
        return result

    def related(self, field, keys):
        values = list(dict.fromkeys(key for key in keys if key is not None))
        result = []
        for offset in range(0, len(values), 10):
            query = self.collection.where(filter=FieldFilter(field, 'in', values[offset:offset + 10]))
            result.extend(self._decode(snapshot) for snapshot in query.stream())
        return result

    def list(self, *, filters=None, limit=None):
        query = self.collection
        for field, value in (filters or {}).items():
            query = query.where(filter=FieldFilter(field, '==', value))
        if limit is not None:
            query = query.limit(int(limit))
        result = []
        for snapshot in query.stream():
            result.append(self._decode(snapshot))
        return result
