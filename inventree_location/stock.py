"""STK-01 — Calcul du stock disponible au jour entier."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import NamedTuple

from django.utils import timezone

from .conflicts import (
    get_part_total_stock,
    get_parts_total_stock,
    tension_level,
)


def _as_date(value) -> date:
    """Ramène une date/heure (objet ou chaîne ISO) au jour entier."""

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    # Chaîne ISO issue d'une requête (preview stock avant sauvegarde).
    text = str(value).strip()
    normalized = text.replace("Z", "+00:00")

    try:
        return datetime.fromisoformat(normalized).date()
    except ValueError:
        return date.fromisoformat(text[:10])


def day_ranges_overlap(start_a, end_a, start_b, end_b) -> bool:
    """Vrai si les deux plages se chevauchent au jour entier (bornes incluses)."""

    return _as_date(start_a) <= _as_date(end_b) and _as_date(end_a) >= _as_date(start_b)


class LigneDEngagement(NamedTuple):
    """Une quantité retenue sur une période, prévisionnelle ou réservée."""

    part_id: int
    prestation_id: int
    prestation_nom: str
    quantite: int
    debut: object
    fin: object
    reservation_id: int | None
    numero: str
    statut: str


def charger_lignes_engagement(part_ids, date_debut, date_fin) -> list:
    """Charge en deux requêtes agrégées tout ce qui engage ces articles."""

    from .models import LignePrestation, LigneReservation

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return []

    debut, fin = _as_date(date_debut), _as_date(date_fin)

    previsionnel = (
        LignePrestation.objects.filter(part_id__in=part_ids)
        .sur_periode(debut, fin)
        .previsionnel()
    )
    reserve = (
        LigneReservation.objects.filter(part_id__in=part_ids)
        .bloquantes()
        .sur_periode(debut, fin)
        .engage_par_bon()
    )

    return [
        LigneDEngagement(
            part_id=ligne["part_id"],
            prestation_id=ligne["prestation_id"],
            prestation_nom=ligne["prestation__nom"],
            quantite=ligne["total"],
            debut=ligne["prestation__date_debut"],
            fin=ligne["prestation__date_fin"],
            reservation_id=None,
            numero="",
            statut="",
        )
        for ligne in previsionnel
    ] + [
        LigneDEngagement(
            part_id=ligne["part_id"],
            prestation_id=ligne["reservation__prestation_id"],
            prestation_nom=ligne["reservation__prestation__nom"],
            quantite=ligne["total"],
            debut=ligne["reservation__date_retrait_prevue"],
            fin=ligne["reservation__date_retour_prevue"],
            reservation_id=ligne["reservation_id"],
            numero=ligne["reservation__numero"],
            statut=ligne["reservation__statut"],
        )
        for ligne in reserve
    ]


@dataclass
class Engagement:
    """Ce qu'une prestation retient d'un article : son prévu ou ses bons."""

    prestation_id: int
    part_id: int
    prestation_nom: str = ""
    prevu: int = 0
    reserve: int = 0
    numeros: list[str] = field(default_factory=list)

    @property
    def quantite(self) -> int:
        """Un bon matérialise le prévisionnel, il ne s'y ajoute pas."""

        return max(self.prevu, self.reserve)

    @property
    def origine(self) -> str:
        return "reservations" if self.reserve >= self.prevu else "prevision"

    def en_dict(self) -> dict:
        """Le format historique, attendu par les vues et les messages de refus."""

        return {
            "prestation_id": self.prestation_id,
            "prestation_nom": self.prestation_nom,
            "quantite": self.quantite,
            "origine": self.origine,
            "reservation_numeros": sorted(self.numeros),
        }


class CarnetDEngagements:
    """Tout ce qui engage des articles, chargé une fois puis interrogé en mémoire.

    Deux questions différentes, deux méthodes :
    - ``engagements`` : QUI retient l'article pendant la période ;
    - ``pic`` : COMBIEN au pire jour de la période. Deux prestations qui ne se
      croisent jamais ne s'additionnent pas.
    """

    def __init__(
        self,
        lignes,
        *,
        exclude_prestation_id=None,
        exclude_reservation_id=None,
        excluded_forecast_id=None,
    ):
        self.lignes = [
            ligne
            for ligne in lignes
            if not self._exclue(
                ligne,
                exclude_prestation_id,
                exclude_reservation_id,
                excluded_forecast_id,
            )
        ]

    @staticmethod
    def _exclue(ligne, prestation_id, reservation_id, forecast_id) -> bool:
        if prestation_id is not None and ligne.prestation_id == prestation_id:
            return True

        if ligne.reservation_id is None:
            # Le prévisionnel de la prestation dont on exclut le bon : ce bon en
            # est justement la matérialisation.
            return forecast_id is not None and ligne.prestation_id == forecast_id

        return reservation_id is not None and ligne.reservation_id == reservation_id

    @classmethod
    def charger(
        cls,
        part_ids,
        date_debut,
        date_fin,
        *,
        exclude_prestation_id=None,
        exclude_reservation_id=None,
    ) -> "CarnetDEngagements":
        """Charge les engagements des articles sur la période, exclusions faites."""

        from .models import Reservation

        excluded_forecast_id = None

        if exclude_reservation_id is not None:
            excluded_forecast_id = (
                Reservation.objects.filter(pk=exclude_reservation_id)
                .values_list("prestation_id", flat=True)
                .first()
            )

        return cls(
            charger_lignes_engagement(part_ids, date_debut, date_fin),
            exclude_prestation_id=exclude_prestation_id,
            exclude_reservation_id=exclude_reservation_id,
            excluded_forecast_id=excluded_forecast_id,
        )

    def engagements(self, date_debut, date_fin) -> dict[int, list[Engagement]]:
        """Par article, les prestations qui le retiennent pendant la période."""

        par_cle: dict[tuple[int, int], Engagement] = {}

        for ligne in self.lignes:
            if not day_ranges_overlap(date_debut, date_fin, ligne.debut, ligne.fin):
                continue

            cle = (ligne.prestation_id, ligne.part_id)
            engagement = par_cle.setdefault(
                cle,
                Engagement(ligne.prestation_id, ligne.part_id, ligne.prestation_nom),
            )

            if ligne.reservation_id is None:
                engagement.prevu += ligne.quantite
            else:
                engagement.reserve += ligne.quantite
                engagement.numeros.append(ligne.numero)

        resultat: dict[int, list[Engagement]] = {}

        for cle in sorted(par_cle):
            engagement = par_cle[cle]
            resultat.setdefault(engagement.part_id, []).append(engagement)

        return resultat

    def engage_le(self, part_id, jour) -> int:
        """Ce qui est retenu de l'article ce jour-là."""

        return sum(
            engagement.quantite
            for engagement in self.engagements(jour, jour).get(part_id, [])
        )

    def pic(self, part_id, date_debut, date_fin) -> int:
        """Le jour le plus chargé de la période, et non la somme de la période.

        La charge ne monte que le jour où un engagement commence : on ne teste
        que ces jours-là, plus le premier jour de la période.
        """

        debut, fin = _as_date(date_debut), _as_date(date_fin)
        jours = {debut}

        for ligne in self.lignes:
            if ligne.part_id != part_id:
                continue
            if not day_ranges_overlap(debut, fin, ligne.debut, ligne.fin):
                continue

            jours.add(max(debut, _as_date(ligne.debut)))

        return max(self.engage_le(part_id, jour) for jour in jours)


def reduire_engagements(
    lignes,
    date_debut,
    date_fin,
    *,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
    excluded_forecast_id=None,
) -> dict[int, list[dict]]:
    """Réconcilie prévisionnel et réalisé sur une fenêtre, sans toucher la base."""

    carnet = CarnetDEngagements(
        lignes,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
        excluded_forecast_id=excluded_forecast_id,
    )

    return {
        part_id: [engagement.en_dict() for engagement in engagements]
        for part_id, engagements in carnet.engagements(date_debut, date_fin).items()
    }


def compute_engagement_details(
    part_ids,
    date_debut,
    date_fin,
    *,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict[int, list[dict]]:
    """Détail, par article, des prestations qui l'engagent sur la période."""

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return {}

    carnet = CarnetDEngagements.charger(
        part_ids,
        date_debut,
        date_fin,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    return {
        part_id: [engagement.en_dict() for engagement in engagements]
        for part_id, engagements in carnet.engagements(date_debut, date_fin).items()
    }


def compute_engaged_quantities(
    part_ids,
    date_debut,
    date_fin,
    *,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict[int, int]:
    """Quantités engagées par article au jour le plus chargé de la période."""

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return {}

    carnet = CarnetDEngagements.charger(
        part_ids,
        date_debut,
        date_fin,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    return {
        part_id: carnet.pic(part_id, date_debut, date_fin)
        for part_id in carnet.engagements(date_debut, date_fin)
    }


def compute_stock_availability(
    date_debut,
    date_fin,
    requested_lines,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict:
    """Disponibilité au jour de chaque article demandé."""

    from part.models import Part

    from .models import RentableItem

    normalized = [
        {"part_id": int(line["part_id"]), "quantite": int(line["quantite"])}
        for line in requested_lines
        if line.get("part_id") is not None
    ]

    part_ids = [line["part_id"] for line in normalized]

    rentables = {
        item.part_id: item for item in RentableItem.objects.filter(part_id__in=part_ids)
    }
    parts = {part.pk: part for part in Part.objects.filter(pk__in=part_ids)}

    reserved_by_part = compute_engaged_quantities(
        part_ids,
        date_debut,
        date_fin,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    # Le stock de tous les articles en une requête.
    stock_par_part = get_parts_total_stock(parts.values())

    result_lines = []
    has_shortage = False

    for line in normalized:
        part_id = line["part_id"]
        requested = line["quantite"]
        rentable = rentables.get(part_id)

        # Les articles virtuels n'ont pas de stock physique à arbitrer.
        if rentable is not None and rentable.is_virtual:
            continue

        part = parts.get(part_id)
        total_stock = stock_par_part.get(part_id, 0)
        reserved = reserved_by_part.get(part_id, 0)
        available = total_stock - reserved
        shortage = requested > available

        if shortage:
            has_shortage = True

        result_lines.append({
            "part_id": part_id,
            "part_name": getattr(part, "name", str(part_id)),
            "requested": requested,
            "total_stock": total_stock,
            "reserved": reserved,
            "available": available,
            "missing": max(requested - available, 0),
            "shortage": shortage,
        })

    return {"has_shortage": has_shortage, "lines": result_lines}


def compute_parts_availability(
    part_ids,
    date_debut=None,
    date_fin=None,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict[int, int]:
    """Disponibilité au jour d'un ensemble de parts, hors prestation existante."""

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return {}

    if date_debut is None or date_fin is None:
        today = timezone.localdate()
        date_debut = date_debut or today
        date_fin = date_fin or today

    requested_lines = [{"part_id": pid, "quantite": 0} for pid in part_ids]

    result = compute_stock_availability(
        date_debut,
        date_fin,
        requested_lines,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    return {line["part_id"]: line["available"] for line in result["lines"]}


def compute_prestation_stock(prestation) -> dict:
    """Disponibilité au jour des articles d'une prestation enregistrée."""

    lignes = [
        {"part_id": ligne.part_id, "quantite": ligne.quantite}
        for ligne in prestation.lignes_prestation.all()
    ]

    return compute_stock_availability(
        prestation.date_debut,
        prestation.date_fin,
        lignes,
        exclude_prestation_id=prestation.pk,
    )


MAX_HISTOGRAM_DAYS = 92


def compute_part_availability_calendar(part, date_debut, date_fin) -> list[dict]:
    """Disponibilité d'un article jour par jour, pour l'histogramme (CDC §99)."""

    from .models import RentableItem

    rentable_item = RentableItem.objects.filter(part=part).first()

    if rentable_item is not None and rentable_item.is_virtual:
        return []

    total_stock = get_part_total_stock(part, rentable_item=rentable_item)

    start_date = _as_date(date_debut)
    end_date = _as_date(date_fin)

    if end_date < start_date:
        start_date, end_date = end_date, start_date

    end_date = min(end_date, start_date + timedelta(days=MAX_HISTOGRAM_DAYS - 1))

    carnet = CarnetDEngagements(
        charger_lignes_engagement([part.pk], start_date, end_date)
    )

    # Un stock nul ne doit pas diviser par zéro, et `tension_level` lit un
    # pourcentage : même base que `compute_part_availability`.
    base = max(total_stock, 1)
    days = []
    current = start_date

    while current <= end_date:
        reserved = carnet.engage_le(part.pk, current)
        occupation_rate = (reserved / base) * 100

        days.append({
            "date": current.isoformat(),
            "total_stock": total_stock,
            "reserved": reserved,
            "available": total_stock - reserved,
            "occupation_rate": occupation_rate,
            "tension_level": tension_level(occupation_rate),
        })

        current += timedelta(days=1)

    return days
