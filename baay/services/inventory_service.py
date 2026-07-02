"""
Services métier du module d'inventaire (intrants et récoltes).

Gère les mouvements de stock, les alertes de seuil et le lien automatique
avec les investissements de type 'intrant'.
"""

from decimal import Decimal
from typing import Optional

from django.db import transaction
from django.db.models import Sum, F, DecimalField
from django.utils import timezone

from baay.models import (
    Ferme,
    Investissement,
    MouvementStock,
    Profile,
    StockIntrant,
    StockRecolte,
)


_RAISON_RECOLTE_PROJET_PREFIX = "Récolte du projet"


def _normaliser_nom(nom: str) -> str:
    """Normalise un nom d'intrant pour le matching fuzzy."""
    import unicodedata
    nettoye = unicodedata.normalize('NFKD', nom).encode('ASCII', 'ignore').decode('ASCII')
    return nettoye.lower().strip()


def _raison_recolte_projet(projet) -> str:
    return f"{_RAISON_RECOLTE_PROJET_PREFIX} « {projet.nom} »"


def _cumuls_recoltes_synchronisees(stock_ids: list[str]) -> dict[str, Decimal]:
    """
    Calcule, par stock, la quantité nette déjà posée par la synchronisation projet.

    Le solde courant du stock peut ensuite avoir été modifié par des ventes ou
    ajustements manuels ; la source fiable pour l'idempotence est donc l'historique
    des mouvements créés par cette synchronisation.
    """
    if not stock_ids:
        return {}

    cumuls: dict[str, Decimal] = {}
    mouvements = (
        MouvementStock.objects.filter(
            stock_recolte_id__in=stock_ids,
            raison__startswith=_RAISON_RECOLTE_PROJET_PREFIX,
        )
        .values("stock_recolte_id", "type")
        .annotate(total=Sum("quantite"))
    )
    for mouvement in mouvements:
        stock_id = str(mouvement["stock_recolte_id"])
        total = mouvement["total"] or Decimal("0.00")
        signe = Decimal("1") if mouvement["type"] == MouvementStock.TYPE_ENTREE else Decimal("-1")
        cumuls[stock_id] = cumuls.get(stock_id, Decimal("0.00")) + (signe * total)
    return cumuls


@transaction.atomic
def ajuster_stock_intrant(
    stock_id: str,
    delta: Decimal,
    raison: str,
    utilisateur: Optional[Profile] = None,
) -> StockIntrant:
    """
    Ajuste la quantité d'un intrant et crée un MouvementStock.

    :param stock_id: UUID du StockIntrant.
    :param delta: Quantité à ajouter (positif = entrée, négatif = sortie).
    :param raison: Description du mouvement.
    :param utilisateur: Auteur du mouvement (optionnel).
    :return: Instance StockIntrant mise à jour.
    :raises StockIntrant.DoesNotExist: Si le stock n'existe pas.
    """
    stock = StockIntrant.objects.select_for_update().get(pk=stock_id)
    ancienne_qte = stock.quantite
    stock.quantite = max(Decimal('0.00'), stock.quantite + delta)
    stock.save(update_fields=["quantite", "date_modification"])

    MouvementStock.objects.create(
        ferme=stock.ferme,
        type=MouvementStock.TYPE_ENTREE if delta > 0 else MouvementStock.TYPE_SORTIE,
        stock_intrant=stock,
        quantite=abs(delta),
        raison=raison,
        utilisateur=utilisateur,
    )
    return stock


@transaction.atomic
def ajuster_stock_recolte(
    stock_id: str,
    delta: Decimal,
    raison: str,
    utilisateur: Optional[Profile] = None,
) -> StockRecolte:
    """
    Ajuste la quantité d'une récolte et crée un MouvementStock.

    :param stock_id: UUID du StockRecolte.
    :param delta: Quantité à ajouter (positif = entrée, négatif = sortie).
    :param raison: Description du mouvement.
    :param utilisateur: Auteur du mouvement (optionnel).
    :return: Instance StockRecolte mise à jour.
    :raises StockRecolte.DoesNotExist: Si le stock n'existe pas.
    """
    stock = StockRecolte.objects.select_for_update().get(pk=stock_id)
    stock.quantite = max(Decimal('0.00'), stock.quantite + delta)
    stock.save(update_fields=["quantite", "date_modification"])

    MouvementStock.objects.create(
        ferme=stock.ferme,
        type=MouvementStock.TYPE_ENTREE if delta > 0 else MouvementStock.TYPE_SORTIE,
        stock_recolte=stock,
        quantite=abs(delta),
        raison=raison,
        utilisateur=utilisateur,
    )
    return stock


@transaction.atomic
def synchroniser_recoltes_projet(projet, utilisateur: Optional[Profile] = None) -> list[StockRecolte]:
    """
    Alimente l'inventaire de récoltes à partir des rendements finaux saisis
    lorsqu'un projet est terminé.

    Pour chaque produit du projet ayant un ``rendement_final`` > 0, crée (ou met
    à jour) un StockRecolte rattaché à la ferme + projet + produit. La fonction
    est idempotente : re-saisir un rendement ajuste la quantité et enregistre
    l'écart comme MouvementStock, sans créer de doublon.

    :param projet: instance Projet terminé.
    :param utilisateur: Profile auteur de l'opération (optionnel).
    :return: liste des StockRecolte créés ou mis à jour.
    """
    projet = (
        type(projet)
        .objects.select_for_update()
        .select_related("ferme")
        .get(pk=projet.pk)
    )
    ferme = projet.ferme
    resultats: list[StockRecolte] = []
    projet_produits = list(projet.projet_produits.select_related("produit").all())
    produit_ids = [pp.produit_id for pp in projet_produits]
    stocks_existants = (
        StockRecolte.objects.select_for_update()
        .filter(ferme=ferme, projet=projet, produit_id__in=produit_ids)
        .order_by("date_creation")
    )
    stocks_par_produit = {}
    for stock in stocks_existants:
        stocks_par_produit.setdefault(stock.produit_id, stock)

    cumuls_synchronises = _cumuls_recoltes_synchronisees(
        [str(stock.id) for stock in stocks_par_produit.values()]
    )

    for pp in projet_produits:
        rendement = pp.rendement_final
        if rendement is None or rendement <= 0:
            continue

        date_recolte = pp.date_recolte_effective or timezone.localdate()
        stock = stocks_par_produit.get(pp.produit_id)
        if stock is None:
            stock = StockRecolte.objects.create(
                ferme=ferme,
                projet=projet,
                produit=pp.produit,
                quantite=Decimal("0.00"),
                unite=StockRecolte.UNITE_KG,
                date_recolte=date_recolte,
            )
            stocks_par_produit[pp.produit_id] = stock

        quantite_deja_synchronisee = cumuls_synchronises.get(str(stock.id), Decimal("0.00"))
        delta = Decimal(rendement) - quantite_deja_synchronisee
        if delta == 0:
            if stock.date_recolte != date_recolte:
                stock.date_recolte = date_recolte
                stock.save(update_fields=["date_recolte", "date_modification"])
            resultats.append(stock)
            continue

        stock.quantite = max(Decimal("0.00"), stock.quantite + delta)
        stock.date_recolte = date_recolte
        stock.save(update_fields=["quantite", "date_recolte", "date_modification"])

        if delta != 0:
            MouvementStock.objects.create(
                ferme=ferme,
                type=MouvementStock.TYPE_ENTREE if delta > 0 else MouvementStock.TYPE_SORTIE,
                stock_recolte=stock,
                quantite=abs(delta),
                raison=_raison_recolte_projet(projet),
                utilisateur=utilisateur,
            )

        resultats.append(stock)

    return resultats


def stocks_en_alerte(ferme: Ferme) -> list[StockIntrant]:
    """
    Retourne les intrants dont la quantité est inférieure au seuil d'alerte.
    """
    return list(
        StockIntrant.objects.filter(
            ferme=ferme,
            quantite__lt=F("seuil_alerte"),
        ).order_by("nom")
    )


def volume_total_recoltes(ferme: Ferme) -> Decimal:
    """
    Retourne la somme totale des quantités de récoltes (en kg, conversion approximative).
    """
    from django.db.models import Case, Value, When

    total = StockRecolte.objects.filter(ferme=ferme).aggregate(
        total=Sum(
            Case(
                When(unite=StockRecolte.UNITE_TONNES, then=F("quantite") * 1000),
                default=F("quantite"),
                output_field=DecimalField(),
            )
        )
    )["total"]
    return total or Decimal("0.00")


def historique_mouvements(ferme: Ferme, limit: int = 50) -> list[MouvementStock]:
    """
    Retourne les derniers mouvements de stock d'une ferme.
    """
    return list(
        MouvementStock.objects.filter(ferme=ferme)
        .select_related("stock_intrant", "stock_recolte", "utilisateur__user")
        .order_by("-date_mouvement")[:limit]
    )


@transaction.atomic
def lier_investissement_a_stock(investissement: Investissement) -> Optional[MouvementStock]:
    """
    Lorsqu'un investissement de type 'intrant' est validé,
    incrémente automatiquement le stock correspondant (match par nom normalisé).

    :param investissement: L'instance Investissement créée ou mise à jour.
    :return: Le MouvementStock créé, ou None si non applicable.
    """
    if investissement.categorie != "intrant":
        return None

    ferme = investissement.projet.ferme
    nom_normalise = _normaliser_nom(investissement.libelle)

    # Recherche d'un StockIntrant existant par nom normalisé
    stock = None
    for candidat in StockIntrant.objects.filter(ferme=ferme):
        if _normaliser_nom(candidat.nom) == nom_normalise:
            stock = candidat
            break

    if stock is None:
        # Création d'un nouveau stock d'intrant
        stock = StockIntrant.objects.create(
            ferme=ferme,
            nom=investissement.libelle.strip() or "Intrant",
            categorie=StockIntrant.CATEGORIE_AUTRE,
            quantite=Decimal("0.00"),
            unite=StockIntrant.UNITE_KG,
            seuil_alerte=Decimal("10.00"),
        )

    # Le montant de l'investissement ne donne pas directement une quantité en kg :
    # on utilise une heuristique simple (1 unité = 1 kg si pas d'info).
    # Dans un cas réel, cela nécessiterait un mapping produit → unité/prix.
    quantite_estimee = Decimal("1.00")  # Valeur par défaut conservatrice

    stock.quantite += quantite_estimee
    stock.save(update_fields=["quantite", "date_modification"])

    mouvement = MouvementStock.objects.create(
        ferme=ferme,
        type=MouvementStock.TYPE_ENTREE,
        stock_intrant=stock,
        quantite=quantite_estimee,
        raison=f"Achat lié à l'investissement {investissement.libelle}",
        investissement=investissement,
    )
    return mouvement
