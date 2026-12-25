from django.db import migrations


def install_outbox(apps, schema_editor):
    if schema_editor.connection.vendor != 'sqlite':
        return
    quote = schema_editor.quote_name
    schema_editor.execute('CREATE TABLE IF NOT EXISTS khaothi_firestore_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, model TEXT NOT NULL, source_pk TEXT NOT NULL)')
    for model in apps.get_app_config('khaothi_app').get_models():
        table = quote(model._meta.db_table)
        column = quote(model._meta.pk.column)
        name = model._meta.model_name
        for action, row in (('INSERT', 'NEW'), ('UPDATE', 'NEW'), ('DELETE', 'OLD')):
            trigger = quote(f'firestore_{name}_{action.lower()}')
            statements = f"INSERT INTO khaothi_firestore_outbox(model, source_pk) VALUES ('{name}', CAST({row}.{column} AS TEXT));"
            if action == 'UPDATE':
                statements += f" INSERT INTO khaothi_firestore_outbox(model, source_pk) SELECT '{name}', CAST(OLD.{column} AS TEXT) WHERE OLD.{column} <> NEW.{column};"
            schema_editor.execute(f'CREATE TRIGGER {trigger} AFTER {action} ON {table} BEGIN {statements} END')


def remove_outbox(apps, schema_editor):
    if schema_editor.connection.vendor != 'sqlite':
        return
    for model in apps.get_app_config('khaothi_app').get_models():
        for action in ('insert', 'update', 'delete'):
            schema_editor.execute(f'DROP TRIGGER IF EXISTS {schema_editor.quote_name(f"firestore_{model._meta.model_name}_{action}")}')
    schema_editor.execute('DROP TABLE IF EXISTS khaothi_firestore_outbox')


class Migration(migrations.Migration):
    dependencies = [('khaothi_app', '0061_normalize_appeal_source_references')]
    operations = [migrations.RunPython(install_outbox, remove_outbox)]
