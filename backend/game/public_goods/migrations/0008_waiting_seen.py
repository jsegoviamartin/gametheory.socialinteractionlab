from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('public_goods', '0007_auto_20260420_0842')]
    operations = [migrations.AddField(
        model_name='publicgoodsgamedata', name='waiting_seen',
        field=models.JSONField(default=dict, blank=True))]
