"""STK-01: stock availability computed per whole day."""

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
    """Reduce a date, a datetime or an ISO string to its calendar day."""

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    # ISO string coming from a request (stock preview before saving).
    text = str(value).strip()
    normalized = text.replace("Z", "+00:00")

    try:
        return datetime.fromisoformat(normalized).date()
    except ValueError:
        return date.fromisoformat(text[:10])


def day_ranges_overlap(start_a, end_a, start_b, end_b) -> bool:
    """Return True if both ranges share at least one whole day (bounds included)."""

    return _as_date(start_a) <= _as_date(end_b) and _as_date(end_a) >= _as_date(start_b)


class CommitmentLine(NamedTuple):
    """A quantity held over a period, either forecast or booked."""

    part_id: int
    prestation_id: int
    prestation_name: str
    quantity: int
    start: object
    end: object
    reservation_id: int | None
    number: str
    status: str


def load_commitment_lines(part_ids, start, end) -> list[CommitmentLine]:
    """Load, in two aggregated queries, everything that holds these parts."""

    from .models import LignePrestation, LigneReservation

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return []

    first_day, last_day = _as_date(start), _as_date(end)

    forecast = (
        LignePrestation.objects.filter(part_id__in=part_ids)
        .in_period(first_day, last_day)
        .forecast()
    )
    booked = (
        LigneReservation.objects.filter(part_id__in=part_ids)
        .blocking()
        .in_period(first_day, last_day)
        .booked_per_reservation()
    )

    return [
        CommitmentLine(
            part_id=row["part_id"],
            prestation_id=row["prestation_id"],
            prestation_name=row["prestation__nom"],
            quantity=row["total"],
            start=row["prestation__date_debut"],
            end=row["prestation__date_fin"],
            reservation_id=None,
            number="",
            status="",
        )
        for row in forecast
    ] + [
        CommitmentLine(
            part_id=row["part_id"],
            prestation_id=row["reservation__prestation_id"],
            prestation_name=row["reservation__prestation__nom"],
            quantity=row["total"],
            start=row["reservation__date_retrait_prevue"],
            end=row["reservation__date_retour_prevue"],
            reservation_id=row["reservation_id"],
            number=row["reservation__numero"],
            status=row["reservation__statut"],
        )
        for row in booked
    ]


@dataclass
class Commitment:
    """What a prestation holds of a part: its forecast or its reservations."""

    prestation_id: int
    part_id: int
    prestation_name: str = ""
    forecast: int = 0
    booked: int = 0
    reservation_numbers: list[str] = field(default_factory=list)

    @property
    def quantity(self) -> int:
        """A reservation fulfils the forecast: it replaces it, it does not add up."""

        return max(self.forecast, self.booked)

    @property
    def origin(self) -> str:
        """Which side sets the quantity: the reservations or the forecast."""

        return "reservations" if self.booked >= self.forecast else "prevision"

    def as_dict(self) -> dict:
        """Serialize to the API payload.

        The keys stay in French: they are part of the JSON contract read by the
        front end and by the refusal messages.
        """

        return {
            "prestation_id": self.prestation_id,
            "prestation_nom": self.prestation_name,
            "quantite": self.quantity,
            "origine": self.origin,
            "reservation_numeros": sorted(self.reservation_numbers),
        }


class CommitmentLedger:
    """Everything that holds some parts, loaded once and then queried in memory.

    Two different questions, two methods:
    - ``commitments``: WHO holds the part during the period;
    - ``peak``: HOW MANY are held on the busiest day of the period. Two
      prestations that never meet do not add up.
    """

    def __init__(
        self,
        lines,
        *,
        exclude_prestation_id=None,
        exclude_reservation_id=None,
        excluded_forecast_id=None,
    ):
        self.lines = [
            line
            for line in lines
            if not self._is_excluded(
                line,
                exclude_prestation_id,
                exclude_reservation_id,
                excluded_forecast_id,
            )
        ]
        self._lines_by_part: dict[int, list[CommitmentLine]] | None = None

    @staticmethod
    def _is_excluded(line, prestation_id, reservation_id, forecast_id) -> bool:
        """Return True if the line must be ignored by this ledger."""

        if prestation_id is not None and line.prestation_id == prestation_id:
            return True

        if line.reservation_id is None:
            # The forecast of the prestation whose reservation is excluded: that
            # reservation is precisely what fulfils it.
            return forecast_id is not None and line.prestation_id == forecast_id

        return reservation_id is not None and line.reservation_id == reservation_id

    @classmethod
    def load(
        cls,
        part_ids,
        start,
        end,
        *,
        exclude_prestation_id=None,
        exclude_reservation_id=None,
    ) -> CommitmentLedger:
        """Load the commitments of the parts over the period, exclusions applied."""

        from .models import Reservation

        excluded_forecast_id = None

        if exclude_reservation_id is not None:
            excluded_forecast_id = (
                Reservation.objects.filter(pk=exclude_reservation_id)
                .values_list("prestation_id", flat=True)
                .first()
            )

        return cls(
            load_commitment_lines(part_ids, start, end),
            exclude_prestation_id=exclude_prestation_id,
            exclude_reservation_id=exclude_reservation_id,
            excluded_forecast_id=excluded_forecast_id,
        )

    def lines_of(self, part_id) -> list[CommitmentLine]:
        """Return the lines of one part, indexed once on first use."""

        if self._lines_by_part is None:
            self._lines_by_part = {}

            for line in self.lines:
                self._lines_by_part.setdefault(line.part_id, []).append(line)

        return self._lines_by_part.get(part_id, [])

    def for_part(
        self, part_id, *, exclude_reservation_id=None, excluded_forecast_id=None
    ) -> CommitmentLedger:
        """Return the ledger of one part, as a reservation under check sees it.

        Its own lines and the forecast it fulfils are left out: a reservation
        never competes with itself.
        """

        return CommitmentLedger(
            self.lines_of(part_id),
            exclude_reservation_id=exclude_reservation_id,
            excluded_forecast_id=excluded_forecast_id,
        )

    def commitments(self, start, end) -> dict[int, list[Commitment]]:
        """Return, per part, the prestations that hold it during the period."""

        by_key: dict[tuple[int, int], Commitment] = {}

        for line in self.lines:
            if not day_ranges_overlap(start, end, line.start, line.end):
                continue

            key = (line.prestation_id, line.part_id)
            commitment = by_key.setdefault(
                key,
                Commitment(line.prestation_id, line.part_id, line.prestation_name),
            )

            if line.reservation_id is None:
                commitment.forecast += line.quantity
            else:
                commitment.booked += line.quantity
                commitment.reservation_numbers.append(line.number)

        result: dict[int, list[Commitment]] = {}

        for key in sorted(by_key):
            commitment = by_key[key]
            result.setdefault(commitment.part_id, []).append(commitment)

        return result

    def committed_on(self, part_id, day) -> int:
        """Return the quantity of the part held on that day."""

        return sum(
            commitment.quantity
            for commitment in self.commitments(day, day).get(part_id, [])
        )

    def peak(self, part_id, start, end) -> int:
        """Return the load of the busiest day of the period, not its sum.

        The load only rises on a day when a commitment starts, so only those
        days are checked, plus the first day of the period.
        """

        first_day, last_day = _as_date(start), _as_date(end)
        days = {first_day}

        for line in self.lines:
            if line.part_id != part_id:
                continue
            if not day_ranges_overlap(first_day, last_day, line.start, line.end):
                continue

            days.add(max(first_day, _as_date(line.start)))

        return max(self.committed_on(part_id, day) for day in days)


def reduce_commitments(
    lines,
    start,
    end,
    *,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
    excluded_forecast_id=None,
) -> dict[int, list[dict]]:
    """Reconcile forecast and bookings over a window, without querying the DB."""

    ledger = CommitmentLedger(
        lines,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
        excluded_forecast_id=excluded_forecast_id,
    )

    return {
        part_id: [commitment.as_dict() for commitment in commitments]
        for part_id, commitments in ledger.commitments(start, end).items()
    }


def compute_engagement_details(
    part_ids,
    start,
    end,
    *,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict[int, list[dict]]:
    """Return, per part, the prestations that hold it during the period."""

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return {}

    ledger = CommitmentLedger.load(
        part_ids,
        start,
        end,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    return {
        part_id: [commitment.as_dict() for commitment in commitments]
        for part_id, commitments in ledger.commitments(start, end).items()
    }


def compute_engaged_quantities(
    part_ids,
    start,
    end,
    *,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict[int, int]:
    """Return the quantity held per part on the busiest day of the period."""

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return {}

    ledger = CommitmentLedger.load(
        part_ids,
        start,
        end,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    return {
        part_id: ledger.peak(part_id, start, end)
        for part_id in ledger.commitments(start, end)
    }


def compute_stock_availability(
    start,
    end,
    requested_lines,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict:
    """Return the per-day availability of each requested part."""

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
        start,
        end,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    # The stock of every part in a single query.
    stock_by_part = get_parts_total_stock(parts.values())

    result_lines = []
    has_shortage = False

    for line in normalized:
        part_id = line["part_id"]
        requested = line["quantite"]
        rentable = rentables.get(part_id)

        # Virtual parts have no physical stock to arbitrate.
        if rentable is not None and rentable.is_virtual:
            continue

        part = parts.get(part_id)
        total_stock = stock_by_part.get(part_id, 0)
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
    start=None,
    end=None,
    exclude_prestation_id=None,
    exclude_reservation_id=None,
) -> dict[int, int]:
    """Return the per-day availability of a set of parts, excluding a prestation."""

    part_ids = [int(pid) for pid in part_ids]

    if not part_ids:
        return {}

    if start is None or end is None:
        today = timezone.localdate()
        start = start or today
        end = end or today

    requested_lines = [{"part_id": pid, "quantite": 0} for pid in part_ids]

    result = compute_stock_availability(
        start,
        end,
        requested_lines,
        exclude_prestation_id=exclude_prestation_id,
        exclude_reservation_id=exclude_reservation_id,
    )

    return {line["part_id"]: line["available"] for line in result["lines"]}


def compute_prestation_stock(prestation) -> dict:
    """Return the per-day availability of the parts of a saved prestation."""

    lines = [
        {"part_id": line.part_id, "quantite": line.quantite}
        for line in prestation.lignes_prestation.all()
    ]

    return compute_stock_availability(
        prestation.date_debut,
        prestation.date_fin,
        lines,
        exclude_prestation_id=prestation.pk,
    )


MAX_HISTOGRAM_DAYS = 92


def compute_part_availability_calendar(part, start, end) -> list[dict]:
    """Return the availability of a part day by day, for the histogram."""

    from .models import RentableItem

    rentable_item = RentableItem.objects.filter(part=part).first()

    if rentable_item is not None and rentable_item.is_virtual:
        return []

    total_stock = get_part_total_stock(part, rentable_item=rentable_item)

    start_date = _as_date(start)
    end_date = _as_date(end)

    if end_date < start_date:
        start_date, end_date = end_date, start_date

    end_date = min(end_date, start_date + timedelta(days=MAX_HISTOGRAM_DAYS - 1))

    ledger = CommitmentLedger(load_commitment_lines([part.pk], start_date, end_date))

    # A zero stock must not divide by zero, and `tension_level` reads a
    # percentage: same base as `compute_part_availability`.
    base = max(total_stock, 1)
    days = []
    current = start_date

    while current <= end_date:
        reserved = ledger.committed_on(part.pk, current)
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
