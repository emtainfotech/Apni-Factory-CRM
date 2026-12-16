from django.db import migrations


def run_customer_phone_merge(apps, schema_editor):
    from core.services.phone_cleanup_service import normalize_and_merge_duplicate_customers
    normalize_and_merge_duplicate_customers(dry_run=False)


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0035_whatsappquickreply_meta_template_header_media_url'),
    ]

    operations = [
        migrations.RunPython(run_customer_phone_merge, migrations.RunPython.noop),
    ]
