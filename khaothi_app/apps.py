from django.apps import AppConfig


class KhaothiAppConfig(AppConfig):
    name = 'khaothi_app'

    def ready(self):
        from .services.exam_lock import register
        register()
        from .services import semester_lock
        semester_lock.register()
        from .services import firestore_sync
        firestore_sync.register()
