from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('baay', '0058_profile_account_type_cooperative_ferme_cooperative_and_more'),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='stockrecolte',
            constraint=models.UniqueConstraint(
                fields=('ferme', 'projet', 'produit'),
                condition=models.Q(projet__isnull=False),
                name='uniq_stock_recolte_par_projet_produit',
            ),
        ),
    ]
