from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("passerelle_imio_focus", "0002_rename_connectorfocus_focus_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="focus",
            name="token_url",
            field=models.URLField(
                blank=True,
                help_text=(
                    "Laisser vide pour utiliser la route OIDC de l'hôte de l'URL : "
                    "https://<hôte>/authentication/oidc/token"
                ),
                max_length=255,
                verbose_name="URL du token",
            ),
        ),
    ]
