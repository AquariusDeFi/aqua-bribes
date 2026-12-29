from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('rewards', '0014_contractdelegationsnapshot')]
    operations = [
        migrations.CreateModel(
            name='DailyVoteSource',
            fields=[
                ('day', models.DateField(primary_key=True, serialize=False)),
                ('contract', models.BooleanField()),
                ('classic_loaded', models.BooleanField(default=False)),
            ],
        ),
    ]
