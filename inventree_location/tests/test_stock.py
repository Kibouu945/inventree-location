"""Tests of the per-day stock availability computation (STK-01)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from inventree_location.models import (
    LignePrestation,
    LigneReservation,
    Lieu,
    Prestation,
    RentableItem,
    Reservation,
    StatutReservation,
)
from inventree_location.tests.factories import (
    make_manifestation,
    mettre_en_stock,
)
from inventree_location.stock import (
    compute_engaged_quantities,
    compute_engagement_details,
    compute_part_availability_calendar,
    compute_parts_availability,
    compute_prestation_stock,
    compute_stock_availability,
    day_ranges_overlap,
)

User = get_user_model()


@pytest.fixture
def base(db):
    # Local time, not UTC: the availability "of the day" is computed in the
    # business time zone, and a UTC fixture pointed at the previous evening.
    now = timezone.localtime().replace(hour=8, minute=0, second=0, microsecond=0)
    user = User.objects.create_user(username="bob", password="pwd12345")
    manifestation = make_manifestation(
        nom="Camp",
        date_debut=now,
        date_fin=now + timedelta(days=10),
    )
    lieu = Lieu.objects.create(nom="Terrain")
    return {
        "now": now,
        "user": user,
        "manifestation": manifestation,
        "lieu": lieu,
    }


def _make_part(name, *, stock, virtual=False):
    from part.models import Part

    part = Part.objects.create(name=name)
    RentableItem.objects.create(part=part, is_virtual=virtual)
    mettre_en_stock(part, stock)
    return part


def _prestation(base, *, day_offset_start, hours, part=None, qty=0, nom="P"):
    now = base["now"]
    start = now + timedelta(days=day_offset_start)
    presta = Prestation.objects.create(
        manifestation=base["manifestation"],
        lieu=base["lieu"],
        nom=nom,
        date_debut=start,
        date_fin=start + timedelta(hours=hours),
    )
    if part is not None:
        LignePrestation.objects.create(prestation=presta, part=part, quantite=qty)
    return presta


def _reservation(
    base,
    presta,
    part,
    qty,
    *,
    statut=StatutReservation.VALIDEE,
    day_offset_start=0,
    hours=4,
):
    """Create a reservation of a prestation, with one equipment line."""

    start = base["now"] + timedelta(days=day_offset_start)
    resa = Reservation.objects.create(
        prestation=presta,
        demandeur=base["user"],
        statut=statut,
        date_retrait_prevue=start,
        date_retour_prevue=start + timedelta(hours=hours),
    )
    LigneReservation.objects.create(
        reservation=resa, part=part, quantite_demandee=qty
    )
    return resa


class TestDayRangesOverlap:
    def test_same_day_overlap(self):
        base_day = timezone.now().replace(hour=9)
        assert day_ranges_overlap(
            base_day,
            base_day.replace(hour=10),
            base_day.replace(hour=18),
            base_day.replace(hour=20),
        )

    def test_adjacent_days_do_not_overlap(self):
        d = timezone.now().replace(hour=9)
        assert not day_ranges_overlap(
            d,
            d.replace(hour=23),
            d + timedelta(days=1),
            d + timedelta(days=1, hours=1),
        )

    def test_iso_string_dates(self):
        assert day_ranges_overlap(
            "2026-07-01T08:00:00",
            "2026-07-03T08:00:00",
            "2026-07-02",
            "2026-07-05",
        )


@pytest.mark.django_db
class TestComputeStock:
    def test_no_shortage(self, base):
        part = _make_part("Tente", stock=10)
        result = compute_stock_availability(
            base["now"],
            base["now"] + timedelta(hours=2),
            [{"part_id": part.pk, "quantite": 4}],
        )
        assert result["has_shortage"] is False
        assert result["lines"][0]["available"] == 10

    def test_shortage_when_other_prestation_overlaps_same_day(self, base):
        part = _make_part("Chaise", stock=10)
        # Another prestation on the same day already holds 8 chairs.
        _prestation(base, day_offset_start=0, hours=3, part=part, qty=8, nom="Autre")

        result = compute_stock_availability(
            base["now"],
            base["now"] + timedelta(hours=2),
            [{"part_id": part.pk, "quantite": 5}],
        )
        assert result["has_shortage"] is True
        line = result["lines"][0]
        assert line["reserved"] == 8
        assert line["available"] == 2
        assert line["missing"] == 3

    def test_no_shortage_when_other_prestation_on_different_day(self, base):
        part = _make_part("Table", stock=10)
        # The other prestation is 3 days later: no day overlap.
        _prestation(base, day_offset_start=3, hours=3, part=part, qty=9, nom="Autre")

        result = compute_stock_availability(
            base["now"],
            base["now"] + timedelta(hours=2),
            [{"part_id": part.pk, "quantite": 9}],
        )
        assert result["has_shortage"] is False
        assert result["lines"][0]["reserved"] == 0

    def test_virtual_article_ignored(self, base):
        part = _make_part("Nettoyage", stock=0, virtual=True)
        result = compute_stock_availability(
            base["now"],
            base["now"] + timedelta(hours=2),
            [{"part_id": part.pk, "quantite": 100}],
        )
        # No physical line: no shortage.
        assert result["has_shortage"] is False
        assert result["lines"] == []

    def test_compute_prestation_stock_excludes_self(self, base):
        part = _make_part("Barrière", stock=5)
        presta = _prestation(
            base, day_offset_start=0, hours=2, part=part, qty=5, nom="Cible"
        )
        # Its own 5 barriers must not count as competitors.
        result = compute_prestation_stock(presta)
        assert result["has_shortage"] is False
        assert result["lines"][0]["reserved"] == 0
        assert result["lines"][0]["available"] == 5


@pytest.mark.django_db
class TestComputePartsAvailability:
    """CAT-04: availability shown in the catalogue and the reservation picker."""

    def test_empty_part_ids_returns_empty_dict(self):
        assert compute_parts_availability([]) == {}

    def test_available_for_given_period(self, base):
        part = _make_part("Tente", stock=10)
        result = compute_parts_availability(
            [part.pk], base["now"], base["now"] + timedelta(hours=2)
        )
        assert result == {part.pk: 10}

    def test_excludes_quantity_engaged_by_overlapping_prestation(self, base):
        part = _make_part("Chaise", stock=10)
        _prestation(base, day_offset_start=0, hours=3, part=part, qty=8, nom="Autre")

        result = compute_parts_availability(
            [part.pk], base["now"], base["now"] + timedelta(hours=2)
        )
        assert result == {part.pk: 2}

    def test_defaults_to_today_when_no_period_given(self, base):
        part = _make_part("Table", stock=10)
        _prestation(base, day_offset_start=0, hours=3, part=part, qty=6, nom="Autre")

        result = compute_parts_availability([part.pk])
        assert result == {part.pk: 4}

    def test_virtual_parts_are_absent_from_result(self, base):
        part = _make_part("Nettoyage", stock=0, virtual=True)
        result = compute_parts_availability(
            [part.pk], base["now"], base["now"] + timedelta(hours=2)
        )
        assert result == {}

    def test_can_exclude_a_prestation_from_the_computation(self, base):
        part = _make_part("Barrière", stock=5)
        presta = _prestation(
            base, day_offset_start=0, hours=2, part=part, qty=5, nom="Cible"
        )

        result = compute_parts_availability(
            [part.pk],
            base["now"],
            base["now"] + timedelta(hours=2),
            exclude_prestation_id=presta.pk,
        )
        assert result == {part.pk: 5}


@pytest.mark.django_db
class TestEngagedQuantities:
    """How one part is split between forecast and reservations."""

    def _period(self, base, hours=2):
        return base["now"], base["now"] + timedelta(hours=hours)

    def test_reservations_are_counted_even_without_prestation_lines(self, base):
        """The original defect: two reservations of the same part were ignored."""

        part = _make_part("Tente", stock=10)
        presta_a = _prestation(base, day_offset_start=0, hours=4, nom="A")
        presta_b = _prestation(base, day_offset_start=0, hours=4, nom="B")
        _reservation(base, presta_a, part, 4)
        _reservation(base, presta_b, part, 4)

        start, end = self._period(base)

        assert compute_engaged_quantities([part.pk], start, end) == {part.pk: 8}
        assert compute_parts_availability([part.pk], start, end) == {part.pk: 2}

    def test_non_blocking_status_is_not_counted(self, base):
        """Un brouillon ne retient rien : il n'engage pas le stock."""

        part = _make_part("Tente", stock=10)
        presta = _prestation(base, day_offset_start=0, hours=4, nom="A")
        _reservation(base, presta, part, 4, statut=StatutReservation.BROUILLON)

        start, end = self._period(base)

        assert compute_engaged_quantities([part.pk], start, end) == {}

    def test_reservation_on_another_day_is_not_counted(self, base):
        part = _make_part("Tente", stock=10)
        presta = _prestation(base, day_offset_start=3, hours=4, nom="A")
        _reservation(base, presta, part, 4, day_offset_start=3)

        start, end = self._period(base)

        assert compute_engaged_quantities([part.pk], start, end) == {}

    def test_reservation_fulfilling_its_prestation_is_not_double_counted(self, base):
        """A prestation planning 6 plus its reservation of 6: 6 held, not 12."""

        part = _make_part("Chaise", stock=10)
        presta = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=6, nom="A"
        )
        _reservation(base, presta, part, 6)

        start, end = self._period(base)

        assert compute_engaged_quantities([part.pk], start, end) == {part.pk: 6}

    def test_partially_reserved_prestation_keeps_its_forecast(self, base):
        """Forecast 6, booked 2: the prestation still holds 6."""

        part = _make_part("Chaise", stock=10)
        presta = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=6, nom="A"
        )
        _reservation(base, presta, part, 2)

        start, end = self._period(base)

        assert compute_engaged_quantities([part.pk], start, end) == {part.pk: 6}

    def test_reservations_beyond_forecast_win_over_it(self, base):
        """Forecast 6, booked 4 + 5: the bookings (9) prevail."""

        part = _make_part("Chaise", stock=20)
        presta = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=6, nom="A"
        )
        _reservation(base, presta, part, 4)
        _reservation(base, presta, part, 5)

        start, end = self._period(base)

        assert compute_engaged_quantities([part.pk], start, end) == {part.pk: 9}

    def test_engagements_of_several_prestations_add_up(self, base):
        part = _make_part("Table", stock=20)
        presta_a = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=5, nom="A"
        )
        presta_b = _prestation(base, day_offset_start=0, hours=4, nom="B")
        _reservation(base, presta_a, part, 2)  # below the forecast of A
        _reservation(base, presta_b, part, 3)

        start, end = self._period(base)

        assert compute_engaged_quantities([part.pk], start, end) == {part.pk: 8}

    def test_excluded_prestation_drops_its_lines_and_its_reservations(self, base):
        """A prestation does not compete with itself, reservations included."""

        part = _make_part("Barrière", stock=10)
        presta = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=5, nom="Cible"
        )
        _reservation(base, presta, part, 5)

        start, end = self._period(base)

        assert (
            compute_engaged_quantities(
                [part.pk], start, end, exclude_prestation_id=presta.pk
            )
            == {}
        )

    def test_excluded_reservation_drops_its_prestation_forecast(self, base):
        """When editing, the reservation competes neither with itself nor its forecast."""

        part = _make_part("Tente", stock=10)
        presta = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=6, nom="A"
        )
        resa = _reservation(base, presta, part, 6)

        start, end = self._period(base)

        assert (
            compute_engaged_quantities(
                [part.pk], start, end, exclude_reservation_id=resa.pk
            )
            == {}
        )

    def test_excluded_reservation_still_faces_its_siblings(self, base):
        """The other reservations of the same prestation still count."""

        part = _make_part("Tente", stock=10)
        presta = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=6, nom="A"
        )
        resa = _reservation(base, presta, part, 6)
        _reservation(base, presta, part, 3)

        start, end = self._period(base)

        assert compute_engaged_quantities(
            [part.pk], start, end, exclude_reservation_id=resa.pk
        ) == {part.pk: 3}

    def test_availability_excludes_the_edited_reservation(self, base):
        part = _make_part("Tente", stock=10)
        presta = _prestation(base, day_offset_start=0, hours=4, nom="A")
        resa = _reservation(base, presta, part, 4)

        start, end = self._period(base)

        assert compute_parts_availability([part.pk], start, end) == {part.pk: 6}
        assert compute_parts_availability(
            [part.pk], start, end, exclude_reservation_id=resa.pk
        ) == {part.pk: 10}

    def test_details_name_the_prestation_holding_the_stock(self, base):
        """The detail names who holds the stock: a reservation or a mere forecast."""

        part = _make_part("Table", stock=20)
        forecast = _prestation(
            base, day_offset_start=0, hours=4, part=part, qty=5, nom="Prévision"
        )
        reserved_prestation = _prestation(base, day_offset_start=0, hours=4, nom="Réservée")
        resa = _reservation(base, reserved_prestation, part, 3)

        start, end = self._period(base)
        details = compute_engagement_details([part.pk], start, end)

        by_name = {entry["prestation_nom"]: entry for entry in details[part.pk]}
        assert by_name["Prévision"] == {
            "prestation_id": forecast.pk,
            "prestation_nom": "Prévision",
            "quantite": 5,
            "origine": "prevision",
            "reservation_numeros": [],
        }
        assert by_name["Réservée"] == {
            "prestation_id": reserved_prestation.pk,
            "prestation_nom": "Réservée",
            "quantite": 3,
            "origine": "reservations",
            "reservation_numeros": [resa.numero],
        }

    def test_shortage_is_raised_by_reservations_alone(self, base):
        part = _make_part("Tente", stock=5)
        presta = _prestation(base, day_offset_start=0, hours=4, nom="A")
        _reservation(base, presta, part, 4)

        start, end = self._period(base)
        result = compute_stock_availability(
            start, end, [{"part_id": part.pk, "quantite": 2}]
        )

        assert result["has_shortage"] is True
        line = result["lines"][0]
        assert line["reserved"] == 4
        assert line["available"] == 1
        assert line["missing"] == 1


@pytest.mark.django_db
class TestComputePartAvailabilityCalendar:
    def test_one_entry_per_day_in_range(self, base):
        part = _make_part("Tente", stock=10)

        days = compute_part_availability_calendar(
            part, base["now"].date(), base["now"].date() + timedelta(days=3)
        )

        assert [day["date"] for day in days] == [
            (base["now"].date() + timedelta(days=offset)).isoformat()
            for offset in range(4)
        ]

    def test_each_day_reflects_its_own_engagement(self, base):
        part = _make_part("Chaise", stock=10)
        _prestation(base, day_offset_start=1, hours=3, part=part, qty=8, nom="Jour 1")

        days = compute_part_availability_calendar(
            part, base["now"].date(), base["now"].date() + timedelta(days=2)
        )

        by_date = {day["date"]: day for day in days}
        jour0 = base["now"].date().isoformat()
        jour1 = (base["now"].date() + timedelta(days=1)).isoformat()

        assert by_date[jour0]["reserved"] == 0
        assert by_date[jour0]["available"] == 10
        assert by_date[jour1]["reserved"] == 8
        assert by_date[jour1]["available"] == 2

    def test_tension_level_follows_occupation(self, base):
        part = _make_part("Projecteur", stock=10)
        _prestation(base, day_offset_start=0, hours=3, part=part, qty=10, nom="Complet")

        days = compute_part_availability_calendar(
            part, base["now"].date(), base["now"].date()
        )

        assert days[0]["occupation_rate"] == 100
        assert days[0]["tension_level"] == "red"

    def test_virtual_part_has_no_calendar(self, base):
        part = _make_part("Nettoyage", stock=0, virtual=True)

        days = compute_part_availability_calendar(
            part, base["now"].date(), base["now"].date() + timedelta(days=2)
        )

        assert days == []

    def test_reversed_dates_are_normalized(self, base):
        part = _make_part("Table", stock=5)
        start = base["now"].date()
        end = start + timedelta(days=2)

        assert compute_part_availability_calendar(
            part, end, start
        ) == compute_part_availability_calendar(part, start, end)

    def test_range_is_capped(self, base):
        part = _make_part("Banc", stock=5)
        start = base["now"].date()
        end = start + timedelta(days=400)

        days = compute_part_availability_calendar(part, start, end)

        from inventree_location.stock import MAX_HISTOGRAM_DAYS

        assert len(days) == MAX_HISTOGRAM_DAYS


@pytest.mark.django_db
class TestPeakDayOverAPeriod:
    """Over a period of several days, the busiest day is what counts.

    Two prestations that never meet must not add up just because they fall
    within the same period.
    """

    def _period_of_ten_days(self, base):
        return base["now"], base["now"] + timedelta(days=9)

    def test_prestations_without_a_common_day_do_not_add_up(self, base):
        part = _make_part("Projecteur", stock=8)
        _prestation(base, day_offset_start=1, hours=2, part=part, qty=5, nom="Jour 1")
        _prestation(base, day_offset_start=6, hours=2, part=part, qty=5, nom="Jour 6")

        result = compute_parts_availability([part.pk], *self._period_of_ten_days(base))

        # Real peak: 5 spotlights held on the same day, so 3 available.
        assert result == {part.pk: 3}

    def test_no_false_shortage_over_a_long_period(self, base):
        part = _make_part("Projecteur", stock=8)
        _prestation(base, day_offset_start=1, hours=2, part=part, qty=5, nom="Jour 1")
        _prestation(base, day_offset_start=6, hours=2, part=part, qty=5, nom="Jour 6")

        result = compute_stock_availability(
            *self._period_of_ten_days(base), [{"part_id": part.pk, "quantite": 3}]
        )

        assert result["has_shortage"] is False
        assert result["lines"][0]["reserved"] == 5

    def test_prestations_with_a_common_day_add_up(self, base):
        # Safeguard: the fix must not hide a real overlap.
        part = _make_part("Projecteur", stock=8)
        _prestation(base, day_offset_start=1, hours=50, part=part, qty=5, nom="J1-J3")
        _prestation(base, day_offset_start=3, hours=2, part=part, qty=5, nom="J3")

        result = compute_parts_availability([part.pk], *self._period_of_ten_days(base))

        assert result == {part.pk: -2}


def test_blocking_statuses_are_the_same_everywhere():
    """The in-memory algorithm and the queries use the same statuses."""

    from inventree_location.conflicts import CONFLICT_STATUSES

    assert CONFLICT_STATUSES == set(StatutReservation.blocking())
