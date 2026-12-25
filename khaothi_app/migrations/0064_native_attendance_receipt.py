from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('khaothi_app', '0063_native_reminder_audit_receipt')]
    operations = [migrations.RunSQL(
        'CREATE TABLE khaothi_native_attendance_receipt (event_id VARCHAR(64) PRIMARY KEY)',
        reverse_sql='DROP TABLE khaothi_native_attendance_receipt',
    )]
