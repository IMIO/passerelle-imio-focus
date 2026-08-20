# Transition du connecteur historique (ConnectorFocus, Django 2.2) vers le
# modèle Focus actuel. Écrite à la main plutôt que régénérée depuis zéro afin de
# préserver 0001_initial : une instance qui l'a déjà appliqué ne le rejouerait
# pas, et un 0001_initial réécrit laisserait la table absente. Les renommages
# (modèle, client_secret → secret_id) conservent les connecteurs déjà
# configurés au lieu de les recréer vides.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("passerelle_imio_focus", "0001_initial"),
    ]

    operations = [
        migrations.RenameModel(
            old_name="ConnectorFocus",
            new_name="Focus",
        ),
        migrations.AlterModelOptions(
            name="focus",
            options={"verbose_name": "Connecteur Focus"},
        ),
        migrations.RenameField(
            model_name="focus",
            old_name="client_secret",
            new_name="secret_id",
        ),
        migrations.RemoveField(
            model_name="focus",
            name="url_auth",
        ),
        migrations.AddField(
            model_name="focus",
            name="tenant",
            field=models.CharField(blank=True, max_length=255, verbose_name="Tenant"),
        ),
        migrations.AddField(
            model_name="focus",
            name="provider",
            field=models.CharField(blank=True, max_length=255, verbose_name="Provider"),
        ),
        migrations.AlterField(
            model_name="focus",
            name="url",
            field=models.URLField(blank=True, max_length=255, verbose_name="URL"),
        ),
        migrations.AlterField(
            model_name="focus",
            name="client_id",
            field=models.CharField(blank=True, max_length=255, verbose_name="Client ID"),
        ),
        migrations.AlterField(
            model_name="focus",
            name="secret_id",
            field=models.CharField(blank=True, max_length=1024, verbose_name="Secret ID"),
        ),
        migrations.AlterField(
            model_name="focus",
            name="users",
            field=models.ManyToManyField(
                blank=True,
                related_name="+",
                related_query_name="+",
                to="base.apiuser",
            ),
        ),
    ]
