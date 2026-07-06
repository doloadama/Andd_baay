import json
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse

from baay.models import MouvementStock, StockRecolte
from baay.services.inventory_service import synchroniser_recoltes_projet


@pytest.mark.django_db
def test_synchroniser_recoltes_zeroes_stock_when_rendement_is_cleared(projet, projet_produit):
    projet_produit.rendement_final = Decimal("600.00")
    projet_produit.save(update_fields=["rendement_final"])

    synchroniser_recoltes_projet(projet)

    stock = StockRecolte.objects.get(projet=projet, produit=projet_produit.produit)
    assert stock.quantite == Decimal("600.00")

    projet_produit.rendement_final = None
    projet_produit.save(update_fields=["rendement_final"])

    synchroniser_recoltes_projet(projet)

    stock.refresh_from_db()
    assert stock.quantite == Decimal("0.00")
    sortie = MouvementStock.objects.get(
        stock_recolte=stock,
        type=MouvementStock.TYPE_SORTIE,
    )
    assert sortie.quantite == Decimal("600.00")


@pytest.mark.django_db
def test_project_linked_stock_recolte_is_unique_per_project_product(ferme, projet, produit):
    StockRecolte.objects.create(
        ferme=ferme,
        projet=projet,
        produit=produit,
        quantite=Decimal("120.00"),
        date_recolte="2026-05-01",
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        StockRecolte.objects.create(
            ferme=ferme,
            projet=projet,
            produit=produit,
            quantite=Decimal("120.00"),
            date_recolte="2026-05-01",
        )


@pytest.mark.django_db
@override_settings(SECURE_SSL_REDIRECT=False)
def test_cloture_rolls_back_rendements_when_inventory_sync_fails(
    client_logged,
    monkeypatch,
    projet,
    projet_produit,
):
    def fail_sync(*args, **kwargs):
        raise RuntimeError("inventory unavailable")

    monkeypatch.setattr("baay.views.synchroniser_recoltes_projet", fail_sync)

    response = client_logged.post(
        reverse("modifier_projet", args=[projet.id]),
        {"save_rendement": "1", f"rendement_{projet_produit.id}": "600"},
    )

    assert response.status_code == 200
    assert b"pas pu" in response.content
    projet.refresh_from_db()
    projet_produit.refresh_from_db()
    assert projet.statut == "en_cours"
    assert projet_produit.rendement_final is None
    assert not StockRecolte.objects.filter(projet=projet).exists()


@pytest.mark.django_db
@override_settings(SECURE_SSL_REDIRECT=False)
def test_mobile_finish_project_syncs_existing_rendement(client_logged, projet, projet_produit):
    projet_produit.rendement_final = Decimal("450.00")
    projet_produit.save(update_fields=["rendement_final"])

    response = client_logged.patch(
        reverse("mobile_projet_statut", args=[projet.id]),
        data=json.dumps({"statut": "fini"}),
        content_type="application/json",
    )

    assert response.status_code == 200
    stock = StockRecolte.objects.get(projet=projet, produit=projet_produit.produit)
    assert stock.quantite == Decimal("450.00")


@pytest.mark.django_db
@override_settings(SECURE_SSL_REDIRECT=False)
def test_mobile_rendement_update_syncs_finished_project(client_logged, projet, projet_produit):
    projet.statut = "fini"
    projet.save(update_fields=["statut"])

    response = client_logged.patch(
        reverse("mobile_pp_detail", args=[projet_produit.id]),
        data=json.dumps({"rendement_final": "700.00"}),
        content_type="application/json",
    )

    assert response.status_code == 200
    stock = StockRecolte.objects.get(projet=projet, produit=projet_produit.produit)
    assert stock.quantite == Decimal("700.00")
