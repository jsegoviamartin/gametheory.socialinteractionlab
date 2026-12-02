from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('common_pool', '0002_auto_20260623_1005')]
    operations = [migrations.AddField(
        model_name='commonpoolgamedata', name='waiting_seen',
        field=models.JSONField(default=dict, blank=True))]
