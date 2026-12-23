from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('core', '0036_normalize_and_merge_customer_phones'),
    ]

    operations = [
        migrations.CreateModel(
            name='OrderActivityLog',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('hostinger_order_id', models.BigIntegerField(db_index=True)),
                ('orderno', models.CharField(db_index=True, max_length=120)),
                ('actor_name', models.CharField(default='System', max_length=150)),
                ('actor_role', models.CharField(default='system', max_length=50)),
                ('event_type', models.CharField(
                    choices=[
                        ('viewed', 'Viewed Order'),
                        ('note_added', 'CRM Note Added'),
                        ('call_followup', 'Call / Buyer Follow-up'),
                        ('status_updated', 'Status / Tracking Note'),
                        ('log_generated', 'Audit Log Generated'),
                        ('invoice_printed', 'Order Receipt / Invoice Printed'),
                        ('shared', 'Order Summary Shared'),
                        ('exported', 'Audit Log Exported'),
                    ],
                    db_index=True,
                    default='note_added',
                    max_length=32,
                )),
                ('title', models.CharField(max_length=200)),
                ('details', models.TextField(blank=True, default='')),
                ('metadata', models.JSONField(blank=True, default=dict)),
                ('ip_address', models.GenericIPAddressField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('actor', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='order_activity_logs',
                    to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                'ordering': ['-created_at', '-id'],
            },
        ),
        migrations.AddIndex(
            model_name='orderactivitylog',
            index=models.Index(fields=['hostinger_order_id', '-created_at'], name='core_ordera_hosting_38fb05_idx'),
        ),
        migrations.AddIndex(
            model_name='orderactivitylog',
            index=models.Index(fields=['orderno', '-created_at'], name='core_ordera_orderno_9c8436_idx'),
        ),
    ]
