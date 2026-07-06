from decimal import Decimal

from django.db import migrations, models
from django.db.models import Count, Q


def dedupliquer_recoltes_projet(apps, schema_editor):
    StockRecolte = apps.get_model("baay", "StockRecolte")
    MouvementStock = apps.get_model("baay", "MouvementStock")
    ProjetProduit = apps.get_model("baay", "ProjetProduit")

    doublons = (
        StockRecolte.objects.filter(projet__isnull=False)
        .values("ferme_id", "projet_id", "produit_id")
        .annotate(total=Count("id"))
        .filter(total__gt=1)
    )

    for groupe in doublons:
        recoltes = list(
            StockRecolte.objects.filter(
                ferme_id=groupe["ferme_id"],
                projet_id=groupe["projet_id"],
                produit_id=groupe["produit_id"],
            ).order_by("date_creation", "id")
        )
        if not recoltes:
            continue

        principale = recoltes[0]
        projet_produit = (
            ProjetProduit.objects.filter(
                projet_id=groupe["projet_id"],
                produit_id=groupe["produit_id"],
            )
            .order_by("id")
            .first()
        )

        if projet_produit and projet_produit.rendement_final is not None:
            principale.quantite = (
                projet_produit.rendement_final
                if projet_produit.rendement_final > 0
                else Decimal("0.00")
            )
            if projet_produit.date_recolte_effective:
                principale.date_recolte = projet_produit.date_recolte_effective
        else:
            principale.quantite = max(recolte.quantite for recolte in recoltes)

        principale.unite = "kg"
        principale.save(update_fields=["quantite", "unite", "date_recolte", "date_modification"])

        for doublon in recoltes[1:]:
            MouvementStock.objects.filter(stock_recolte_id=doublon.id).update(
                stock_recolte_id=principale.id
            )
            doublon.delete()


class Migration(migrations.Migration):

    dependencies = [
        ("baay", "0058_profile_account_type_cooperative_ferme_cooperative_and_more"),
    ]

    operations = [
        migrations.RunPython(dedupliquer_recoltes_projet, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="stockrecolte",
            constraint=models.UniqueConstraint(
                condition=Q(projet__isnull=False),
                fields=("ferme", "projet", "produit"),
                name="uniq_stock_recolte_projet_produit",
            ),
        ),
    ]
