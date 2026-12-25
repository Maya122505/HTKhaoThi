from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('khaothi_app', '0062_firestore_outbox')]
    operations = [migrations.RunSQL(
        'CREATE TABLE khaothi_native_reminder_audit_receipt (event_id VARCHAR(64) PRIMARY KEY, audit_id BIGINT REFERENCES khaothi_app_auditlog(id) ON DELETE RESTRICT)',
        reverse_sql='DROP TABLE khaothi_native_reminder_audit_receipt',
    )]
