"""Stock and place conflicts between reservations (US-03 / SCRUM-76)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import Iterable, List, Optional, Union

from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

DateOrDateTime = Union[date, datetime]
# Mirror of StatutReservation.blocking() for the in-memory algorithm, which does
# not load the models. A test checks that both stay identical.
CONFLICT_STATUSES = frozenset({"validee", "livree", "retournee"})


@dataclass(frozen=True)
class ReservationRecord:
    """A reservation reduced to what the in-memory algorithm needs."""

    id: int
    part_id: int
    qty: int
    start: DateOrDateTime
    end: DateOrDateTime
    status: str


def normalize_to_datetime(value: DateOrDateTime, *, end: bool = False) -> datetime:
    """Turn a date or a datetime into an aware datetime (end of day if ``end``)."""

    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.combine(value, time.max if end else time.min)

    if timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())

    return dt


def periods_overlap(
    start_a: DateOrDateTime,
    end_a: DateOrDateTime,
    start_b: DateOrDateTime,
    end_b: DateOrDateTime,
) -> bool:
    """Return True if both periods overlap, bounds included."""

    start_a = normalize_to_datetime(start_a)
    end_a = normalize_to_datetime(end_a, end=True)
    start_b = normalize_to_datetime(start_b)
    end_b = normalize_to_datetime(end_b, end=True)

    return start_a <= end_b and end_a >= start_b


def to_day_period(
    start: DateOrDateTime,
    end: DateOrDateTime,
) -> tuple[datetime, datetime]:
    """Widen a period to whole-day bounds."""

    start_dt = normalize_to_datetime(start)
    end_dt = normalize_to_datetime(end, end=True)

    start_day = datetime.combine(start_dt.date(), time.min, tzinfo=start_dt.tzinfo)
    end_day = datetime.combine(end_dt.date(), time.max, tzinfo=end_dt.tzinfo)

    return start_day, end_day


def find_conflicting_reservations(
    reservations: Iterable[ReservationRecord],
    part_id: int,
    start: DateOrDateTime,
    end: DateOrDateTime,
    exclude_resa_id: Optional[int] = None,
) -> List[ReservationRecord]:
    """Return the blocking reservations of the part that overlap the period."""

    conflicts: List[ReservationRecord] = []

    for reservation in reservations:
        if reservation.part_id != part_id:
            continue
        if exclude_resa_id is not None and reservation.id == exclude_resa_id:
            continue
        if reservation.status not in CONFLICT_STATUSES:
            continue
        if periods_overlap(start, end, reservation.start, reservation.end):
            conflicts.append(reservation)

    return conflicts


def compute_conflicts(
    part_id: int,
    qty: int,
    start: DateOrDateTime,
    end: DateOrDateTime,
    exclude_resa_id: Optional[int] = None,
) -> List:
    """Return the overlapping blocking reservations of the part, from the DB."""

    period_start, period_end = to_day_period(start, end)

    if period_start > period_end:
        raise ValueError("start must be before or equal to end")

    from .models import Reservation, StatutReservation

    reservations = Reservation.objects.filter(
        lignes__part_id=part_id,
        statut__in=StatutReservation.blocking(),
        date_retrait_prevue__isnull=False,
        date_retour_prevue__isnull=False,
    ).distinct()

    if exclude_resa_id is not None:
        reservations = reservations.exclude(pk=exclude_resa_id)

    return [
        reservation
        for reservation in reservations
        if periods_overlap(
            period_start,
            period_end,
            reservation.date_retrait_prevue,
            reservation.date_retour_prevue,
        )
    ]


def tension_level(occupation_rate: float) -> str:
    """Return the tension colour code for an occupation rate."""

    if occupation_rate > 98:
        return "red"
    if occupation_rate >= 90:
        return "orange"
    if occupation_rate >= 75:
        return "yellow"
    if occupation_rate >= 50:
        return "blue"
    return "green"


def compute_part_availability(
    part,
    requested_quantity: int,
    start: DateOrDateTime,
    end: DateOrDateTime,
    *,
    exclude_resa_id: Optional[int] = None,
) -> dict:
    """Return the forecast availability of a part over a period, per whole day."""

    from .models import RentableItem
    from .stock import CommitmentLedger

    rentable_item = RentableItem.objects.filter(part=part).first()

    if rentable_item is not None and rentable_item.is_virtual:
        return {
            "is_virtual": True,
            "total_stock": 0,
            "already_reserved_quantity": 0,
            "available_quantity": 0,
            "missing_quantity": 0,
            "has_conflict": False,
            "occupation_rate": 0.0,
            "tension_level": "green",
            "conflicting_reservations": [],
        }

    total_stock = get_part_total_stock(part, rentable_item=rentable_item)

    ledger = CommitmentLedger.load(
        [part.pk], start, end, exclude_reservation_id=exclude_resa_id
    )
    reserved = ledger.peak(part.pk, start, end)
    available = total_stock - reserved
    missing = max(requested_quantity - available, 0)
    base = max(total_stock, 1)
    occupation_rate = ((reserved + requested_quantity) / base) * 100

    return {
        "is_virtual": False,
        "total_stock": total_stock,
        "already_reserved_quantity": reserved,
        "available_quantity": available,
        "missing_quantity": missing,
        "has_conflict": missing > 0,
        "occupation_rate": occupation_rate,
        "tension_level": tension_level(occupation_rate),
        "conflicting_reservations": compute_conflicts(
            part.pk,
            requested_quantity,
            start,
            end,
            exclude_resa_id=exclude_resa_id,
        ),
    }


# ---------------------------------------------------------------------------
# Stock-based conflict detection (US-03 / SCRUM-76)
# Higher-level layer built on `compute_conflicts`: for a given reservation,
# each line's requested quantity is compared with the projected stock
# (total stock minus the quantities already held over the period).
# ---------------------------------------------------------------------------

RESERVATION_DIRECT_LINK = "/api/plugin/inventree-location/reservations/{pk}/"


#: InvenTree stock statuses whose items can actually be rented out.
RENTAL_STOCK_STATUSES = (
    10,  # OK
    85,  # Returned (back from a customer, rentable again)
)


class RentableStock:
    """The rentable physical stock of the parts, as InvenTree counts it.

    It holds the rentable ``StockItem`` queryset. A queryset is lazy: nothing
    is read until a quantity is asked for. Outside an InvenTree container the
    ``stock`` app is missing: the stock then falls back to the Part attributes.
    """

    def __init__(self, stock_items=None):
        self.stock_items = stock_items

    @classmethod
    def from_inventree(cls) -> RentableStock:
        """Build the stock on InvenTree's rentable ``StockItem`` rows."""

        try:
            from stock.models import StockItem
        except ImportError:  # pragma: no cover - depends on the environment
            return cls()

        stock_items = StockItem.objects.filter(status__in=RENTAL_STOCK_STATUSES)

        # `IN_STOCK_FILTER` holds InvenTree's definition of "physically in stock"
        # (not sold, not consumed, not at a customer's, quantity > 0).
        in_stock_filter = getattr(StockItem, "IN_STOCK_FILTER", None)

        if in_stock_filter is not None:
            stock_items = stock_items.filter(in_stock_filter)

        return cls(stock_items)

    def of(self, part) -> int:
        """Return the rentable quantity of one Part."""

        if self.stock_items is None:
            return self._from_attributes(part)

        total = self.stock_items.filter(part=part).aggregate(total=Sum("quantity"))

        return int(total["total"] or 0)

    def for_parts(self, parts) -> dict[int, int]:
        """Return the rentable quantity of several Parts in **one** query."""

        parts = list(parts)

        if not parts:
            return {}

        if self.stock_items is None:
            return {part.pk: self._from_attributes(part) for part in parts}

        rows = (
            self.stock_items.filter(part_id__in=[part.pk for part in parts])
            .values("part_id")
            .annotate(total=Sum("quantity"))
        )
        totals = {row["part_id"]: int(row["total"] or 0) for row in rows}

        return {part.pk: totals.get(part.pk, 0) for part in parts}

    @staticmethod
    def _from_attributes(part) -> int:
        """Fallback outside an InvenTree container: what the Part object knows."""

        for attr in ("total_stock", "in_stock", "stock", "quantity"):
            value = getattr(part, attr, None)

            if value is not None:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue

        stock_method = getattr(part, "get_stock_count", None)

        if callable(stock_method):
            try:
                return int(stock_method())
            except (TypeError, ValueError):
                return 0

        return 0


def get_part_total_stock(part, rentable_item=None) -> int:
    """Return the rentable physical stock of a Part (shortcut for the callers)."""

    return RentableStock.from_inventree().of(part)


def get_parts_total_stock(parts) -> dict[int, int]:
    """Return the rentable physical stock of several Parts in one query."""

    return RentableStock.from_inventree().for_parts(parts)


class ConflictContext:
    """Everything needed to arbitrate conflicts, loaded once.

    Built by composition: the context computes nothing itself, it holds the
    objects that know and delegates to them.

    - ``stock``: a :class:`RentableStock`, how many of each part exist;
    - ``ledger``: a ``CommitmentLedger``, who holds the parts, and when.

    Both are given to the constructor, so a test can pass fakes and check the
    arbitration without a database. :meth:`load` builds the real ones.
    """

    def __init__(self, *, parts, rentables, stock, ledger):
        self.parts = parts
        self.rentables = rentables
        self.stock = stock
        self.ledger = ledger
        self._stock_by_part: dict[int, int] | None = None

    @classmethod
    def load(cls, part_ids, start, end) -> ConflictContext:
        """Load the parts, their stock and their commitments over the period."""

        from part.models import Part

        from .models import RentableItem
        from .stock import CommitmentLedger, load_commitment_lines

        part_ids = sorted({int(pid) for pid in part_ids})

        return cls(
            # Parts are held here instead of being joined to each reservation's
            # lines: a join set on the related manager is ignored by the prefetch.
            parts={part.pk: part for part in Part.objects.filter(pk__in=part_ids)},
            rentables={
                item.part_id: item
                for item in RentableItem.objects.filter(part_id__in=part_ids)
            },
            stock=RentableStock.from_inventree(),
            ledger=CommitmentLedger(load_commitment_lines(part_ids, start, end)),
        )

    def stock_of(self, part_id) -> int:
        """Return the rentable stock of the part, from a single grouped query."""

        if self._stock_by_part is None:
            self._stock_by_part = self.stock.for_parts(self.parts.values())

        return self._stock_by_part.get(part_id, 0)

    def name_of(self, part_id) -> str:
        """Return the name of the part, for the shortage label."""

        part = self.parts.get(part_id)

        return getattr(part, "name", str(part_id)) if part is not None else str(part_id)

    def commitments(
        self,
        part_id,
        start,
        end,
        *,
        exclude_reservation_id=None,
        exclude_prestation_forecast_id=None,
    ) -> list[dict]:
        """Return the detailed commitments of a part over a window."""

        ledger = self.ledger.for_part(
            part_id,
            exclude_reservation_id=exclude_reservation_id,
            excluded_forecast_id=exclude_prestation_forecast_id,
        )

        return [
            commitment.as_dict()
            for commitment in ledger.commitments(start, end).get(part_id, [])
        ]

    def peak(
        self,
        part_id,
        start,
        end,
        *,
        exclude_reservation_id=None,
        exclude_prestation_forecast_id=None,
    ) -> int:
        """Return what the part has committed on the busiest day of the window."""

        ledger = self.ledger.for_part(
            part_id,
            exclude_reservation_id=exclude_reservation_id,
            excluded_forecast_id=exclude_prestation_forecast_id,
        )

        return ledger.peak(part_id, start, end)

    def competing_reservations(
        self, part_id, start, end, *, exclude_reservation_id=None
    ):
        """Return the blocking reservations that share the part over the period."""

        from .stock import day_ranges_overlap

        seen = {}

        for line in self.ledger.lines_of(part_id):
            if line.reservation_id is None:
                continue
            if line.reservation_id == exclude_reservation_id:
                continue
            if line.reservation_id in seen:
                continue
            if not day_ranges_overlap(start, end, line.start, line.end):
                continue

            seen[line.reservation_id] = {
                "reservation_id": line.reservation_id,
                "numero": line.number,
                "statut": line.status,
                "direct_link": RESERVATION_DIRECT_LINK.format(pk=line.reservation_id),
            }

        return [seen[key] for key in sorted(seen)]


@dataclass(frozen=True)
class StockShortage:
    """A line of a reservation that the stock cannot cover over its slot.

    It holds the measured facts; every derived figure is a property, so the
    figures can never disagree with each other.
    """

    part_id: int
    part_name: str
    requested: int
    total_stock: int
    reserved: int
    conflicting_reservations: list[dict] = field(default_factory=list)
    conflicting_prestations: list[dict] = field(default_factory=list)

    @property
    def available(self) -> int:
        """Stock left on the busiest day, before this request."""

        return self.total_stock - self.reserved

    @property
    def missing(self) -> int:
        """How many the stock lacks to serve the request."""

        return max(self.requested - self.available, 0)

    @property
    def occupation_rate(self) -> float:
        """Share of the stock in use if the request were accepted, in percent."""

        return ((self.reserved + self.requested) / max(self.total_stock, 1)) * 100

    @property
    def tension(self) -> str:
        """Colour code of the occupation rate."""

        return tension_level(self.occupation_rate)

    def suggestions(self) -> list[str]:
        """Return what the manager can do about it, shown to the users."""

        return [
            _("Reduce the requested quantity to {available}.").format(
                available=max(self.available, 0)
            ),
            _("Choose another reservation period."),
            _("Release or edit a conflicting reservation."),
        ]

    def describe(self) -> str:
        """One sentence for the refusal: what is missing and who holds it."""

        numbers = [r["numero"] for r in self.conflicting_reservations]
        more = " …" if len(numbers) > 3 else ""
        taken = (
            _("already taken by {numbers}").format(
                numbers=", ".join(numbers[:3]) + more
            )
            if numbers
            else _("already planned by other prestations")
        )

        return _("{missing} × “{part}” missing over this slot ({taken})").format(
            missing=self.missing, part=self.part_name, taken=taken
        )

    def as_dict(self) -> dict:
        """Serialize to the API payload read by the front end."""

        return {
            "part_id": self.part_id,
            "part_name": self.part_name,
            "requested_quantity": self.requested,
            "total_stock": self.total_stock,
            "already_reserved_quantity": self.reserved,
            "available_quantity": self.available,
            "missing_quantity": self.missing,
            "occupation_rate": self.occupation_rate,
            "tension_level": self.tension,
            "conflicting_reservations": self.conflicting_reservations,
            "conflicting_prestations": self.conflicting_prestations,
            "suggestions": self.suggestions(),
        }


@dataclass(frozen=True)
class ConflictReport:
    """The stock check of a reservation: its shortages, if any."""

    reservation_id: int
    shortages: tuple[StockShortage, ...] = ()

    @classmethod
    def of(cls, reservation, context: ConflictContext | None = None) -> ConflictReport:
        """Check every line of the reservation against the stock of its slot.

        A ``context`` already loaded can be shared by several reservations,
        so that a whole list is checked with the same few queries.
        """

        start = reservation.date_retrait_prevue
        end = reservation.date_retour_prevue

        if not start or not end:
            return cls(reservation.pk)

        if normalize_to_datetime(start) > normalize_to_datetime(end, end=True):
            return cls(reservation.pk)

        lines = list(reservation.lignes.all())

        if context is None:
            context = ConflictContext.load([line.part_id for line in lines], start, end)

        # The reservation is left out of what competes with it, and so is the
        # forecast of its prestation, which this reservation fulfils.
        excluded = {
            "exclude_reservation_id": reservation.pk,
            "exclude_prestation_forecast_id": reservation.prestation_id,
        }
        shortages = []

        for line in lines:
            part_id = line.part_id
            rentable_item = context.rentables.get(part_id)

            # Virtual parts have no physical stock to arbitrate.
            if rentable_item is not None and rentable_item.is_virtual:
                continue

            shortage = StockShortage(
                part_id=part_id,
                part_name=context.name_of(part_id),
                requested=line.quantite_demandee,
                total_stock=context.stock_of(part_id),
                reserved=context.peak(part_id, start, end, **excluded),
            )

            if shortage.missing <= 0:
                continue

            # Who holds the part is only looked up for an actual shortage.
            shortages.append(
                replace(
                    shortage,
                    conflicting_reservations=context.competing_reservations(
                        part_id, start, end, exclude_reservation_id=reservation.pk
                    ),
                    # Names the responsible prestation when the shortage only
                    # comes from a forecast, with no competing reservation.
                    conflicting_prestations=context.commitments(
                        part_id, start, end, **excluded
                    ),
                )
            )

        return cls(reservation.pk, tuple(shortages))

    @property
    def has_conflict(self) -> bool:
        """True if at least one line lacks stock."""

        return bool(self.shortages)

    def refusal_message(self) -> str:
        """Build the refusal: what is missing, who holds it, and what to do.

        The texts are shown to the users: they go through gettext and are
        translated in ``locale/fr/LC_MESSAGES/django.po``.
        """

        return _(
            "Validation refused: {shortages}. Reduce the quantity, choose another "
            "part or add stock."
        ).format(
            shortages=_("; ").join(shortage.describe() for shortage in self.shortages)
        )

    def as_dict(self) -> dict:
        """Serialize to the API payload (the contract read by the front end)."""

        return {
            "has_conflict": self.has_conflict,
            "reservation": self.reservation_id,
            "conflicts": [shortage.as_dict() for shortage in self.shortages],
        }


def lock_parts(reservation) -> None:
    """Lock the parts of the reservation until the current transaction ends."""

    from part.models import Part

    part_ids = sorted({line.part_id for line in reservation.lignes.all()})

    # Two validations on the same part wait for each other instead of reading
    # the stock at the same time; the fixed order prevents a deadlock.
    list(Part.objects.select_for_update().filter(pk__in=part_ids).order_by("pk"))


def detect_reservation_conflicts(reservation, context=None) -> dict:
    """Return the stock check of a reservation as the API payload."""

    return ConflictReport.of(reservation, context).as_dict()


def reservation_has_conflicts(reservation) -> bool:
    """Return True if the reservation has at least one stock conflict."""

    return ConflictReport.of(reservation).has_conflict


def list_current_conflicts() -> List[dict]:
    """List the reservations currently short of stock, grouped."""

    from django.db.models import Max, Min

    from .models import Reservation, StatutReservation

    queryset = (
        Reservation.objects.select_related("prestation", "demandeur")
        .prefetch_related("lignes")
        .filter(
            statut__in=StatutReservation.blocking(),
            date_retrait_prevue__isnull=False,
            date_retour_prevue__isnull=False,
        )
        .order_by("date_retrait_prevue", "date_retour_prevue", "pk")
    )

    # A single load for the whole walk.
    bounds = queryset.aggregate(
        start=Min("date_retrait_prevue"), end=Max("date_retour_prevue")
    )

    if bounds["start"] is None:
        return []

    reservations = list(queryset)
    part_ids = {
        line.part_id
        for reservation in reservations
        for line in reservation.lignes.all()
    }

    context = ConflictContext.load(part_ids, bounds["start"], bounds["end"])

    payload = []
    processed_ids = set()

    for reservation in reservations:
        if reservation.pk in processed_ids:
            continue

        report = ConflictReport.of(reservation, context)

        if not report.has_conflict:
            continue

        conflicting_ids = set()
        # A count is not enough to arbitrate: one must know against whom.
        numbers_by_id = {}
        shortages = []

        for shortage in report.shortages:
            for item in shortage.conflicting_reservations:
                conflicting_ids.add(item["reservation_id"])
                numbers_by_id[item["reservation_id"]] = item["numero"]
            shortages.append({
                "part_id": shortage.part_id,
                "part_name": shortage.part_name,
                "missing_quantity": shortage.missing,
            })

        conflicting_ids.discard(reservation.pk)
        processed_ids.update({reservation.pk, *conflicting_ids})

        payload.append({
            "id": reservation.pk,
            "numero": reservation.numero,
            "statut": reservation.statut,
            "date_retrait_prevue": reservation.date_retrait_prevue,
            "date_retour_prevue": reservation.date_retour_prevue,
            "prestation_nom": reservation.prestation.nom,
            "demandeur_nom": (
                reservation.demandeur.get_full_name() or reservation.demandeur.username
            ),
            "conflict_count": len(conflicting_ids),
            "conflicting_reservation_ids": sorted(conflicting_ids),
            "conflicting_reservation_numeros": [
                numbers_by_id[pk] for pk in sorted(conflicting_ids)
            ],
            "shortages": shortages,
        })

    return payload


def sync_conflict_registry(current_conflicts=None) -> int:
    """Record the current shortages that are not in the registry yet."""

    from .models import ConflictHistory, ConflictState, ConflictType, Reservation

    if current_conflicts is None:
        current_conflicts = list_current_conflicts()

    opened = 0

    for entry in current_conflicts:
        reservation = Reservation.objects.filter(pk=entry["id"]).first()

        if reservation is None:
            continue

        # A shortage may only come from a prestation's forecast: in that case
        # there is no competing reservation to point at.
        competitors = entry.get("conflicting_reservation_ids") or [None]

        for shortage in entry.get("shortages", []):
            for competitor_id in competitors:
                _, created = ConflictHistory.objects.get_or_create(
                    conflict_type=ConflictType.STOCK,
                    state=ConflictState.OPEN,
                    reservation_id=reservation.pk,
                    conflicting_reservation_id=competitor_id,
                    part_id=shortage["part_id"],
                    period_start=reservation.date_retrait_prevue,
                    period_end=reservation.date_retour_prevue,
                    defaults={
                        "details": {
                            "part_name": shortage["part_name"],
                            "missing_quantity": shortage["missing_quantity"],
                            "source": "registre synchronisé",
                        }
                    },
                )

                if created:
                    opened += 1

    return opened


def register_stock_conflict_history(reservation, conflict_result: dict) -> None:
    """Record the detected stock conflicts in the history."""

    from .models import ConflictHistory, ConflictState, ConflictType

    if not conflict_result.get("has_conflict"):
        return

    for conflict in conflict_result.get("conflicts", []):
        conflicting_ids = [
            item.get("reservation_id")
            for item in conflict.get("conflicting_reservations", [])
            if item.get("reservation_id")
        ]

        if not conflicting_ids:
            conflicting_ids = [None]

        for conflicting_id in conflicting_ids:
            # Foreign keys are passed by `_id`, never by instance: the plugin
            # loader imports `models` twice, and an instance of the other copy
            # would be rejected.
            ConflictHistory.objects.get_or_create(
                conflict_type=ConflictType.STOCK,
                state=ConflictState.OPEN,
                reservation_id=reservation.pk,
                conflicting_reservation_id=conflicting_id,
                part_id=conflict.get("part_id"),
                period_start=reservation.date_retrait_prevue,
                period_end=reservation.date_retour_prevue,
                defaults={
                    "details": {
                        "part_name": conflict.get("part_name"),
                        "requested_quantity": conflict.get("requested_quantity"),
                        "available_quantity": conflict.get("available_quantity"),
                        "missing_quantity": conflict.get("missing_quantity"),
                        "occupation_rate": conflict.get("occupation_rate"),
                        "tension_level": conflict.get("tension_level"),
                    }
                },
            )


def detect_location_reservation_conflicts(reservation) -> dict:
    """Detect place conflicts (same address or GPS, same day)."""

    from .models import Reservation, StatutReservation

    empty = {"has_conflict": False, "reservation": reservation.pk, "conflicts": []}

    start = reservation.date_retrait_prevue
    end = reservation.date_retour_prevue

    if not start or not end or not reservation.prestation_id:
        return empty

    # ORG-02: a prestation takes place in a *single* place.
    current_place = reservation.prestation.lieu

    if current_place is None:
        return empty

    period_start, period_end = to_day_period(start, end)

    candidates = (
        Reservation.objects.select_related(
            "prestation", "prestation__lieu", "demandeur"
        )
        .filter(
            statut__in=StatutReservation.blocking(),
            date_retrait_prevue__isnull=False,
            date_retour_prevue__isnull=False,
        )
        .exclude(pk=reservation.pk)
    )

    conflicts = []

    for candidate in candidates:
        if not periods_overlap(
            period_start,
            period_end,
            candidate.date_retrait_prevue,
            candidate.date_retour_prevue,
        ):
            continue

        existing_place = candidate.prestation.lieu

        if existing_place is None:
            continue

        current_address = (current_place.adresse or "").strip().lower()
        other_address = (existing_place.adresse or "").strip().lower()

        same_address = bool(current_address and current_address == other_address)
        same_gps = (
            current_place.latitude is not None
            and current_place.longitude is not None
            and existing_place.latitude is not None
            and existing_place.longitude is not None
            and str(current_place.latitude) == str(existing_place.latitude)
            and str(current_place.longitude) == str(existing_place.longitude)
        )

        if not same_address and not same_gps:
            continue

        conflicts.append({
            "reservation_id": candidate.pk,
            "numero": candidate.numero,
            "statut": candidate.statut,
            "prestation_nom": candidate.prestation.nom,
            "lieu_nom": existing_place.nom,
            "adresse": existing_place.adresse,
            "latitude": existing_place.latitude,
            "longitude": existing_place.longitude,
        })

    return {
        "has_conflict": bool(conflicts),
        "reservation": reservation.pk,
        "conflicts": conflicts,
    }


def location_key_of(conflict: dict) -> str:
    """Return the key of a place: its normalized address, else its coordinates."""

    address = (conflict.get("adresse") or "").strip().lower()

    return address or f"{conflict.get('latitude')}:{conflict.get('longitude')}"


def conflict_still_active(conflict) -> tuple[bool, str]:
    """Tell whether the cause of a history entry still holds, and which one."""

    from .models import ConflictType

    reservation = conflict.reservation

    if reservation is None:
        return False, ""

    if conflict.conflict_type == ConflictType.STOCK:
        for shortage in ConflictReport.of(reservation).shortages:
            if conflict.part_id and shortage.part_id != conflict.part_id:
                continue

            return True, (
                _("{missing} × {part} missing").format(
                    missing=shortage.missing, part=shortage.part_name
                )
            )

        return False, ""

    for detail in detect_location_reservation_conflicts(reservation)["conflicts"]:
        if conflict.location_key and location_key_of(detail) != conflict.location_key:
            continue

        return True, _("{number} already occupies {place}").format(
            number=detail["numero"], place=detail["lieu_nom"]
        )

    return False, ""


def register_location_conflict_history(reservation, conflict_result: dict) -> None:
    """Record the detected place conflicts in the history."""

    from .models import ConflictHistory, ConflictState, ConflictType

    if not conflict_result.get("has_conflict"):
        return

    for conflict in conflict_result.get("conflicts", []):
        location_key = location_key_of(conflict)

        # Same reason as above: foreign keys by `_id`, not by instance.
        ConflictHistory.objects.get_or_create(
            conflict_type=ConflictType.LOCATION,
            state=ConflictState.OPEN,
            reservation_id=reservation.pk,
            conflicting_reservation_id=conflict.get("reservation_id"),
            period_start=reservation.date_retrait_prevue,
            period_end=reservation.date_retour_prevue,
            location_key=location_key,
            defaults={
                "details": {
                    "prestation_nom": conflict.get("prestation_nom"),
                    "lieu_nom": conflict.get("lieu_nom"),
                    "adresse": conflict.get("adresse"),
                    "latitude": str(conflict.get("latitude") or ""),
                    "longitude": str(conflict.get("longitude") or ""),
                }
            },
        )


def count_current_conflicts() -> int:
    """Return the number of current conflict groups (see ``list_current_conflicts``)."""

    return len(list_current_conflicts())
