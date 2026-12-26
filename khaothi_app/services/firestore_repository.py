"""Small read repository for the Firestore migration boundary.

Firestore documents use the same collection/document convention as
``firestore_migrate``.  This class deliberately exposes plain dictionaries;
it does not pretend that Firestore is a Django ORM backend.
"""

from ..management.commands.firestore_migrate import collection_name, document_id
from .firebase_client import get_firestore_client
from google.cloud.firestore_v1.base_query import FieldFilter
from google.api_core.exceptions import FailedPrecondition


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

    def by_source_key(self, *, after, fields, limit):
        """String primary keys only. A cursor avoids billing for skipped pages."""
        query = self.collection.select(['_source_pk', *fields]).order_by('_source_pk')
        if after:
            query = query.start_after({'_source_pk': after})
        for snapshot in query.limit(limit).stream():
            yield self._decode(snapshot)

    @staticmethod
    def _count(query):
        return query.count().get()[0][0].value

    def catalog_stats(self):
        """Count records and non-empty MIS IDs without downloading each record."""
        latest = self.collection.select(['last_synced_at']).order_by(
            'last_synced_at', direction='DESCENDING').limit(1)
        last = next(iter(latest.stream()), None)
        return {
            'total': self._count(self.collection),
            'linked': self._count(self.collection.where(filter=FieldFilter('external_id', '>', ''))),
            'last_sync': last.to_dict().get('last_synced_at') if last else None,
        }

    def exact_catalog_matches(self, keys, value):
        """A code can match both an internal key and a MIS ID."""
        matches = {}
        for field in (*keys, 'external_id'):
            for row in self.list(filters={field: value}):
                matches[row['_source_pk']] = row
        return list(matches.values())

    def catalog_page(self, number, after=None, *, keys=('_source_pk',)):
        """Order by a unique tuple. Older clients may still use page numbers."""
        from django.core.paginator import Paginator
        query = self.collection
        for field in keys:
            query = query.order_by(field)
        total = self._count(self.collection)
        page = Paginator(range(total), 10).get_page(number)
        if not total:
            return page, []
        if page.number > 1:
            if after and str(page.number) == str(number):
                values = (after,) if len(keys) == 1 else after
                query = query.start_after(dict(zip(keys, values, strict=True)))
            else:
                query = query.offset(page.start_index() - 1)
        try:
            rows = [self._decode(s) for s in query.limit(10).stream()]
        except FailedPrecondition as exc:
            if len(keys) == 1 or 'index' not in str(exc).lower():
                raise
            # Older Firestore projects may not have the composite index yet.
            rows = sorted(self.list(), key=lambda r: tuple(r[k] for k in keys))
            page = Paginator(rows, 10).get_page(number)
            rows = list(page)
        return page, rows

    def recent(self, limit, *, before=None, filters=None, failed=False):
        """Order by integer id, including legacy collections with string ids."""
        filters = filters or {}
        base = self.collection
        for key, value in filters.items():
            base = base.where(filter=FieldFilter(key, '==', value))
        indexed = self.collection.where(filter=FieldFilter('_sequence', '>=', 0))
        # order_by excludes documents missing its field. Never silently omit old logs.
        if self._count(indexed) == self._count(self.collection):
            query = base.order_by('_sequence', direction='DESCENDING')
            if before is not None:
                query = query.start_after({'_sequence': before})
            try:
                result = []
                while True:
                    snapshots = list(query.limit(limit).stream())
                    for snapshot in snapshots:
                        row = self._decode(snapshot)
                        if not failed or (row.get('status') or 0) >= 400:
                            result.append(row)
                            if len(result) == limit:
                                return result
                    if len(snapshots) < limit:
                        return result
                    query = query.start_after(snapshots[-1])
            except FailedPrecondition as exc:
                if 'index' not in str(exc).lower():
                    raise
        rows = (self._decode(s) for s in base.stream())
        import heapq
        return heapq.nlargest(limit, (r for r in rows
            if (before is None or r['_source_pk'] < before)
            and (not failed or (r.get('status') or 0) >= 400)),
            key=lambda r: r['_source_pk'])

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
