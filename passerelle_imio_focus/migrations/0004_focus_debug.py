from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("passerelle_imio_focus", "0003_focus_token_url"),
    ]

    operations = [
        migrations.AddField(
            model_name="focus",
            name="debug",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Joint le payload envoyé (données personnelles comprises) aux erreurs "
                    "renvoyées par Focus. À ne pas activer en production."
                ),
                verbose_name="Mode debug",
            ),
        ),
    ]
