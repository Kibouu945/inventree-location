"""Tests of the stock-based conflict detection (US-03 / SCRUM-76)."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from rest_framework import serializers, status
from rest_framework.test import APIRequestFactory, force_authenticate

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation

from inventree_location import roles
from inventree_location.conflicts import (
    ConflictReport,
    StockShortage,
    detect_reservation_conflicts,
    list_current_conflicts,
    reservation_has_conflicts,
    lock_parts,
)
from inventree_location.tests.factories import (
    fixer_stock,
    make_manifestation,
    mettre_en_stock,
)
from inventree_location.models import (
    Lieu,
    LignePrestation,
    LigneReservation,
    Prestation,
    RentableItem,
    Reservation,
    StatutReservation,
)
from inventree_location.serializers import ReservationSerializer
from inventree_location.services.workflow_service import (
    transition_reservation_status,
)
from inventree_location.views import (
    ConflictHistoryResolveView,
    ReservationConflictCheckView,
)
from inventree_location.views import StockAvailabilityCheckView

from part.models import Part, PartCategory

User = get_user_model()

WORKFLOW = "inventree_location.services.workflow_service"
SERIALIZERS = "inventree_location.serializers"


@pytest.fixture
def gestionnaire(db):
    group, _created = Group.objects.get_or_create(name=roles.GESTIONNAIRE)
    account = User.objects.create_user(username="alice", password="pwd12345")
    account.groups.add(group)
    return account


@pytest.fixture
def stock_setup(db):
    """A part with 1 item in stock and one validated reservation."""

    user = User.objects.create_user(username="bob", password="pwd12345")
    now = timezone.now().replace(microsecond=0)
    manifestation = make_manifestation(
        nom="Camp",
        date_debut=now,
        date_fin=now + timedelta(days=5),
    )
    prestation = Prestation.objects.create(
        manifestation=manifestation,
        nom="P",
        date_debut=now,
        date_fin=now + timedelta(days=5),
    )
    part = Part.objects.create(name="Tente")
    RentableItem.objects.create(part=part, is_rentable=True)
    mettre_en_stock(part, 1)

    existing = Reservation.objects.create(
        prestation=prestation,
        demandeur=user,
        date_demande=now,
        statut=StatutReservation.VALIDEE,
        date_retrait_prevue=now,
        date_retour_prevue=now + timedelta(days=2),
    )
    LigneReservation.objects.create(
        reservation=existing, part=part, quantite_demandee=1
    )

    return {
        "user": user,
        "prestation": prestation,
        "part": part,
        "existing": existing,
        "now": now,
    }


def _make_candidate(
    stock_setup, *, qty, statut=StatutReservation.SOUMISE, forced=False
):
    now = stock_setup["now"]
    candidate = Reservation.objects.create(
        prestation=stock_setup["prestation"],
        demandeur=stock_setup["user"],
        date_demande=now,
        statut=statut,
        forced=forced,
        date_retrait_prevue=now + timedelta(days=1),
        date_retour_prevue=now + timedelta(days=3),
    )
    LigneReservation.objects.create(
        reservation=candidate, part=stock_setup["part"], quantite_demandee=qty
    )
    return candidate


@pytest.mark.django_db
def test_no_conflict_when_enough_stock(stock_setup):
    """Stock 1, already 1 booked: a request on a disjoint period goes through."""

    now = stock_setup["now"]
    candidate = Reservation.objects.create(
        prestation=stock_setup["prestation"],
        demandeur=stock_setup["user"],
        date_demande=now,
        statut=StatutReservation.SOUMISE,
        date_retrait_prevue=now + timedelta(days=10),
        date_retour_prevue=now + timedelta(days=12),
    )
    LigneReservation.objects.create(
        reservation=candidate, part=stock_setup["part"], quantite_demandee=1
    )

    result = detect_reservation_conflicts(candidate)

    assert result["has_conflict"] is False
    assert result["conflicts"] == []


@pytest.mark.django_db
def test_total_conflict_when_stock_exhausted(stock_setup):
    """Stock 1, already 1 booked on an overlapping period: request 1 -> conflict."""

    candidate = _make_candidate(stock_setup, qty=1)

    result = detect_reservation_conflicts(candidate)

    assert result["has_conflict"] is True
    assert len(result["conflicts"]) == 1
    conflict = result["conflicts"][0]
    assert conflict["part_id"] == stock_setup["part"].pk
    assert conflict["total_stock"] == 1
    assert conflict["already_reserved_quantity"] == 1
    assert conflict["available_quantity"] == 0
    assert conflict["missing_quantity"] == 1
    ids = [c["reservation_id"] for c in conflict["conflicting_reservations"]]
    assert stock_setup["existing"].pk in ids
    assert conflict["suggestions"]


@pytest.mark.django_db
def test_partial_conflict_when_requesting_more_than_available(stock_setup):
    """Stock 3, already 1 booked: a request of 3 exceeds what is available (2)."""

    fixer_stock(stock_setup["part"], 3)

    candidate = _make_candidate(stock_setup, qty=3)

    result = detect_reservation_conflicts(candidate)

    assert result["has_conflict"] is True
    conflict = result["conflicts"][0]
    assert conflict["total_stock"] == 3
    assert conflict["available_quantity"] == 2
    assert conflict["missing_quantity"] == 1


@pytest.mark.django_db
def test_other_prestation_forecast_is_counted(stock_setup):
    """The forecast of another prestation holds stock, without any reservation."""

    now = stock_setup["now"]
    part = stock_setup["part"]
    fixer_stock(part, 5)

    other = Prestation.objects.create(
        manifestation=stock_setup["prestation"].manifestation,
        nom="Autre",
        date_debut=now,
        date_fin=now + timedelta(days=5),
    )
    LignePrestation.objects.create(prestation=other, part=part, quantite=3)

    candidate = _make_candidate(stock_setup, qty=2)

    result = detect_reservation_conflicts(candidate)

    # 1 booked by the existing reservation + 3 planned by the other prestation.
    assert result["has_conflict"] is True
    conflict = result["conflicts"][0]
    assert conflict["already_reserved_quantity"] == 4
    assert conflict["available_quantity"] == 1

    # The prestation holding the stock without a reservation is named.
    par_nom = {
        entry["prestation_nom"]: entry
        for entry in conflict["conflicting_prestations"]
    }
    assert par_nom["Autre"]["quantite"] == 3
    assert par_nom["Autre"]["origine"] == "prevision"
    assert par_nom["Autre"]["reservation_numeros"] == []
    assert par_nom["P"]["origine"] == "reservations"
    assert par_nom["P"]["reservation_numeros"] == [stock_setup["existing"].numero]


@pytest.mark.django_db
def test_own_prestation_forecast_does_not_block_its_reservation(stock_setup):
    """A reservation does not compete with the forecast it fulfils."""

    part = stock_setup["part"]
    fixer_stock(part, 5)
    LignePrestation.objects.create(
        prestation=stock_setup["prestation"], part=part, quantite=4
    )

    candidate = _make_candidate(stock_setup, qty=4)

    result = detect_reservation_conflicts(candidate)

    # Only the existing reservation (1) counts, not the 4 planned.
    assert result["has_conflict"] is False


@pytest.mark.django_db
def test_virtual_item_is_ignored(stock_setup):
    """A virtual part (a service) never causes a stock conflict."""

    now = stock_setup["now"]
    virtual_part = Part.objects.create(name="Nettoyage")
    RentableItem.objects.create(
        part=virtual_part, is_rentable=True, is_virtual=True
    )
    candidate = Reservation.objects.create(
        prestation=stock_setup["prestation"],
        demandeur=stock_setup["user"],
        date_demande=now,
        statut=StatutReservation.SOUMISE,
        date_retrait_prevue=now + timedelta(days=1),
        date_retour_prevue=now + timedelta(days=3),
    )
    LigneReservation.objects.create(
        reservation=candidate, part=virtual_part, quantite_demandee=5
    )

    assert reservation_has_conflicts(candidate) is False


@pytest.mark.django_db
def test_endpoint_returns_409_on_conflict(gestionnaire, stock_setup):
    candidate = _make_candidate(stock_setup, qty=1)
    factory = APIRequestFactory()
    request = factory.get(
        f"/plugin/inventree-location/reservations/{candidate.pk}/conflicts/"
    )
    force_authenticate(request, user=gestionnaire)

    response = ReservationConflictCheckView.as_view()(request, pk=candidate.pk)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data["has_conflict"] is True


@pytest.mark.django_db
def test_endpoint_returns_200_without_conflict(gestionnaire, stock_setup):
    now = stock_setup["now"]
    candidate = Reservation.objects.create(
        prestation=stock_setup["prestation"],
        demandeur=stock_setup["user"],
        date_demande=now,
        statut=StatutReservation.SOUMISE,
        date_retrait_prevue=now + timedelta(days=20),
        date_retour_prevue=now + timedelta(days=22),
    )
    LigneReservation.objects.create(
        reservation=candidate, part=stock_setup["part"], quantite_demandee=1
    )
    factory = APIRequestFactory()
    request = factory.get(
        f"/plugin/inventree-location/reservations/{candidate.pk}/conflicts/"
    )
    force_authenticate(request, user=gestionnaire)

    response = ReservationConflictCheckView.as_view()(request, pk=candidate.pk)

    assert response.status_code == status.HTTP_200_OK
    assert response.data["has_conflict"] is False


@pytest.mark.django_db
def test_validation_refused_when_validee_and_conflict(stock_setup):
    """Moving to `validee` with an unforced conflict raises a ValidationError."""

    candidate = _make_candidate(stock_setup, qty=1, statut=StatutReservation.VALIDEE)

    with pytest.raises(serializers.ValidationError):
        ReservationSerializer()._validate_stock_conflicts_if_needed(candidate)


@pytest.mark.django_db
def test_forced_reservation_bypasses_the_block(stock_setup):
    """`forced=True` validates despite the conflict (US-03, "force anyway")."""

    candidate = _make_candidate(
        stock_setup, qty=1, statut=StatutReservation.VALIDEE, forced=True
    )

    ReservationSerializer()._validate_stock_conflicts_if_needed(candidate)


@pytest.mark.django_db
def test_non_validee_status_is_saved_despite_conflict(stock_setup):
    """A non-validated reservation is saved despite the conflict."""

    candidate = _make_candidate(stock_setup, qty=1, statut=StatutReservation.SOUMISE)

    # Must not raise despite the underlying conflict.
    ReservationSerializer()._validate_stock_conflicts_if_needed(candidate)


@pytest.mark.django_db
def test_transition_to_validee_blocked_on_conflict(stock_setup):
    """Le garde-fou stock s'applique aussi via l'endpoint de transition."""

    candidate = _make_candidate(stock_setup, qty=1, statut=StatutReservation.SOUMISE)

    with pytest.raises(serializers.ValidationError):
        transition_reservation_status(candidate, StatutReservation.VALIDEE)

    candidate.refresh_from_db()
    assert candidate.statut == StatutReservation.SOUMISE
    assert candidate.status_logs.count() == 0


@pytest.mark.django_db
def test_transition_to_validee_allowed_when_forced(stock_setup):
    """`forced=True` validates despite the conflict, through the transition too."""

    candidate = _make_candidate(
        stock_setup, qty=1, statut=StatutReservation.SOUMISE, forced=True
    )

    transition_reservation_status(candidate, StatutReservation.VALIDEE)

    candidate.refresh_from_db()
    assert candidate.statut == StatutReservation.VALIDEE


@pytest.mark.django_db
def test_refusal_says_what_is_missing_and_who_holds_it(stock_setup):
    """The message speaks to the manager: no API parameter to "pass"."""

    candidate = _make_candidate(stock_setup, qty=1, statut=StatutReservation.SOUMISE)

    with translation.override("fr"), pytest.raises(
        serializers.ValidationError
    ) as refused:
        transition_reservation_status(candidate, StatutReservation.VALIDEE)

    message = str(refused.value.detail["detail"])

    assert "il manque 1 « Tente » sur ce créneau" in message
    assert stock_setup["existing"].numero in message
    assert "Réduisez la quantité" in message
    assert "forced" not in message


def test_refusal_without_competing_reservation_names_the_prestations():
    """A shortage caused by a forecast alone has no reservation number to quote."""

    report = ConflictReport(
        reservation_id=1,
        shortages=(
            StockShortage(
                part_id=1,
                part_name="Projecteur lyre",
                requested=2,
                total_stock=0,
                reserved=0,
            ),
        ),
    )

    with translation.override("fr"):
        message = report.refusal_message()

    assert "il manque 2 « Projecteur lyre »" in message
    assert "déjà prévus par d'autres prestations" in message


def test_refusal_is_written_in_english_in_the_code():
    """The code holds the English text; French comes from the catalogue."""

    report = ConflictReport(
        reservation_id=1,
        shortages=(
            StockShortage(
                part_id=1,
                part_name="Projecteur lyre",
                requested=2,
                total_stock=0,
                reserved=0,
            ),
        ),
    )

    with translation.override("en"):
        message = report.refusal_message()

    assert message.startswith("Validation refused: 2 × “Projecteur lyre” missing")
    assert "already planned by other prestations" in message


@pytest.mark.django_db
def test_validation_locks_the_parts_before_reading_the_stock(stock_setup):
    """The lock is taken inside the transaction, before the stock check."""

    candidate = _make_candidate(stock_setup, qty=1, statut=StatutReservation.SOUMISE)
    order = []

    def lock(reservation):
        assert connection.in_atomic_block
        order.append(("verrou", reservation.pk))

    def detection(reservation):
        assert connection.in_atomic_block
        order.append(("detection", reservation.pk))
        return ConflictReport(reservation.pk)

    with (
        patch(f"{WORKFLOW}.lock_parts", side_effect=lock),
        patch(f"{WORKFLOW}.ConflictReport.of", side_effect=detection),
    ):
        transition_reservation_status(candidate, StatutReservation.VALIDEE)

    assert order == [("verrou", candidate.pk), ("detection", candidate.pk)]


@pytest.mark.django_db
def test_forced_validation_locks_nothing(stock_setup):
    """Forcing does not read the stock: no need to make the others wait."""

    candidate = _make_candidate(
        stock_setup, qty=1, statut=StatutReservation.SOUMISE, forced=True
    )

    with patch(f"{WORKFLOW}.lock_parts") as lock:
        transition_reservation_status(candidate, StatutReservation.VALIDEE)

    lock.assert_not_called()


@pytest.mark.django_db
def test_serializer_locks_before_validating(stock_setup):
    """Creating or editing a reservation straight to `validee` takes the same lock."""

    candidate = _make_candidate(stock_setup, qty=1, statut=StatutReservation.VALIDEE)

    with patch(f"{SERIALIZERS}.lock_parts") as lock:
        with pytest.raises(serializers.ValidationError):
            ReservationSerializer()._validate_stock_conflicts_if_needed(candidate)

    lock.assert_called_once_with(candidate)


@pytest.mark.django_db
def test_lock_targets_the_reservation_parts_in_a_fixed_order(stock_setup):
    """One `SELECT ... FOR UPDATE` per validation, on the parts sorted by key."""

    other = Part.objects.create(name="Marabout")
    candidate = _make_candidate(stock_setup, qty=1)
    LigneReservation.objects.create(
        reservation=candidate, part=other, quantite_demandee=1
    )

    with patch.object(
        Part.objects, "select_for_update", wraps=Part.objects.select_for_update
    ) as select_for_update, CaptureQueriesContext(connection) as queries:
        lock_parts(candidate)

    select_for_update.assert_called_once_with()

    # SQLite ignores FOR UPDATE: check the target and the order of the query.
    lock = queries.captured_queries[-1]["sql"]
    table = Part._meta.db_table
    assert f'FROM "{table}"' in lock
    assert f'ORDER BY "{table}"."id" ASC' in lock
    for pk in (stock_setup["part"].pk, other.pk):
        assert str(pk) in lock


@pytest.mark.django_db
def test_day_granularity_detects_same_day_conflict(stock_setup):
    """Same-day conflict even when the hours do not strictly overlap."""

    now = stock_setup["now"]
    candidate = Reservation.objects.create(
        prestation=stock_setup["prestation"],
        demandeur=stock_setup["user"],
        date_demande=now,
        statut=StatutReservation.SOUMISE,
        date_retrait_prevue=now.replace(hour=23, minute=0),
        date_retour_prevue=now.replace(hour=23, minute=30),
    )
    LigneReservation.objects.create(
        reservation=candidate, part=stock_setup["part"], quantite_demandee=1
    )

    result = detect_reservation_conflicts(candidate)
    assert result["has_conflict"] is True


@pytest.mark.django_db
def test_stock_availability_endpoint_returns_409_on_shortage(gestionnaire, stock_setup):
    now = stock_setup["now"]
    factory = APIRequestFactory()
    request = factory.get(
        "/plugin/inventree-location/reservations/check-stock/",
        {
            "part": stock_setup["part"].pk,
            "quantity": 1,
            "date_retrait_prevue": (now + timedelta(hours=1)).isoformat(),
            "date_retour_prevue": (now + timedelta(hours=2)).isoformat(),
        },
    )
    force_authenticate(request, user=gestionnaire)

    response = StockAvailabilityCheckView.as_view()(request)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data["has_conflict"] is True


@pytest.mark.django_db
def test_stock_availability_endpoint_returns_200_when_available(gestionnaire, stock_setup):
    now = stock_setup["now"]
    factory = APIRequestFactory()
    request = factory.get(
        "/plugin/inventree-location/reservations/check-stock/",
        {
            "part": stock_setup["part"].pk,
            "quantity": 1,
            "date_retrait_prevue": (now + timedelta(days=7)).isoformat(),
            "date_retour_prevue": (now + timedelta(days=8)).isoformat(),
        },
    )
    force_authenticate(request, user=gestionnaire)

    response = StockAvailabilityCheckView.as_view()(request)

    assert response.status_code == status.HTTP_200_OK
    assert response.data["has_conflict"] is False


@pytest.mark.django_db
def test_resolving_a_stock_conflict_requires_the_shortage_to_be_gone(
    gestionnaire, stock_setup
):
    """"Resolve" must never hide a shortage that is still real."""

    from inventree_location.models import ConflictHistory, ConflictState, ConflictType

    candidate = _make_candidate(stock_setup, qty=1)
    entry = ConflictHistory.objects.create(
        conflict_type=ConflictType.STOCK,
        state=ConflictState.OPEN,
        reservation=candidate,
        part=stock_setup["part"],
        period_start=candidate.date_retrait_prevue,
        period_end=candidate.date_retour_prevue,
    )

    factory = APIRequestFactory()

    def resolve():
        request = factory.patch(
            f"/plugin/inventree-location/conflicts/history/{entry.pk}/resolve/",
            {"note": "handled"},
            format="json",
        )
        force_authenticate(request, user=gestionnaire)
        return ConflictHistoryResolveView.as_view()(request, pk=entry.pk)

    with translation.override("fr"):
        refused = resolve()

    assert refused.status_code == status.HTTP_409_CONFLICT
    assert "il manque" in refused.data["reason"]
    assert "Tente" in refused.data["reason"]

    entry.refresh_from_db()
    assert entry.state == ConflictState.OPEN

    # Cause removed: restocking makes the shortage disappear.
    fixer_stock(stock_setup["part"], 10)

    accepted = resolve()

    assert accepted.status_code == status.HTTP_200_OK
    entry.refresh_from_db()
    assert entry.state == ConflictState.RESOLVED


@pytest.mark.django_db
def test_shortage_born_afterwards_enters_the_registry(gestionnaire, stock_setup):
    """The stock can drop outside of any reservation write."""

    from inventree_location.conflicts import sync_conflict_registry
    from inventree_location.models import ConflictHistory, ConflictState, ConflictType

    # The validated reservation of the fixture fits in the existing stock.
    assert ConflictHistory.objects.count() == 0

    # The stock disappears afterwards.
    fixer_stock(stock_setup["part"], 0)

    opened = sync_conflict_registry()

    assert opened >= 1
    entry = ConflictHistory.objects.filter(
        conflict_type=ConflictType.STOCK,
        state=ConflictState.OPEN,
        reservation=stock_setup["existing"],
    ).first()
    assert entry is not None
    assert entry.part_id == stock_setup["part"].pk
    assert entry.details["missing_quantity"] >= 1

    # Idempotent: a second run opens no duplicate.
    assert sync_conflict_registry() == 0
    assert ConflictHistory.objects.filter(state=ConflictState.OPEN).count() == 1


@pytest.mark.django_db
def test_synchronization_closes_nothing(gestionnaire, stock_setup):
    """Closing stays a human action, checked by `conflict_still_active`."""

    from inventree_location.conflicts import sync_conflict_registry
    from inventree_location.models import ConflictHistory, ConflictState

    fixer_stock(stock_setup["part"], 0)
    sync_conflict_registry()

    fixer_stock(stock_setup["part"], 50)
    sync_conflict_registry()

    assert ConflictHistory.objects.filter(state=ConflictState.OPEN).count() == 1


class TestConflictWidgetCost:
    """The cost of `list_current_conflicts` must not grow with the volume."""

    @staticmethod
    def _seed(reservation_count, part_count=6):
        """Overlapping reservations, on a stock that is large enough."""

        category = PartCategory.objects.create(
            name=f"Charge {PartCategory.objects.count()}"
        )
        parts = []

        for rank in range(part_count):
            part = Part.objects.create(name=f"Article {rank}", category=category)
            RentableItem.objects.create(part=part, is_rentable=True)
            mettre_en_stock(part, 10_000)
            parts.append(part)

        requester = User.objects.create_user(
            username=f"semeur-{User.objects.count()}", password="pwd"
        )
        origin = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
        place = Lieu.objects.create(nom=f"Lieu {Lieu.objects.count()}", adresse="1 rue")
        manifestation = make_manifestation(
            nom=f"Saison {Prestation.objects.count()}",
            date_debut=origin,
            date_fin=origin + timedelta(days=60),
        )

        for rank in range(reservation_count):
            start = origin + timedelta(days=rank % 10)
            prestation = Prestation.objects.create(
                manifestation=manifestation,
                lieu=place,
                nom=f"Presta {Prestation.objects.count()}",
                date_debut=start,
                date_fin=start + timedelta(days=2),
            )
            reservation = Reservation.objects.create(
                prestation=prestation,
                demandeur=requester,
                statut=StatutReservation.VALIDEE,
                date_retrait_prevue=start,
                date_retour_prevue=start + timedelta(days=2),
            )

            for offset in range(2):
                reservation.lignes.create(
                    part=parts[(rank + offset) % part_count],
                    quantite_demandee=1,
                )

    @staticmethod
    def _measure():
        with CaptureQueriesContext(connection) as queries:
            assert list_current_conflicts() == []

        return len(queries)

    @pytest.mark.django_db
    def test_cost_does_not_depend_on_the_number_of_reservations(self):
        """Two measures rather than a ceiling: twenty reservations, then eighty."""

        self._seed(20)
        self._measure()  # the first run warms up the caches
        twenty = self._measure()

        self._seed(60)

        assert self._measure() == twenty


@pytest.mark.django_db
def test_multi_day_validation_uses_the_busiest_day(stock_setup):
    """Two reservations that never meet do not add up at validation."""

    now = stock_setup["now"]
    part = Part.objects.create(name="Groupe électrogène")
    RentableItem.objects.create(part=part, is_rentable=True)
    mettre_en_stock(part, 2)

    for day in (1, 6):
        booking = Reservation.objects.create(
            prestation=stock_setup["prestation"],
            demandeur=stock_setup["user"],
            date_demande=now,
            statut=StatutReservation.VALIDEE,
            date_retrait_prevue=now + timedelta(days=day),
            date_retour_prevue=now + timedelta(days=day, hours=2),
        )
        LigneReservation.objects.create(reservation=booking, part=part, quantite_demandee=1)

    candidate_booking = Reservation.objects.create(
        prestation=stock_setup["prestation"],
        demandeur=stock_setup["user"],
        date_demande=now,
        statut=StatutReservation.SOUMISE,
        date_retrait_prevue=now,
        date_retour_prevue=now + timedelta(days=9),
    )
    LigneReservation.objects.create(reservation=candidate_booking, part=part, quantite_demandee=1)

    # On the worst day, 1 generator out of 2 is taken: one is left for the candidate.
    assert detect_reservation_conflicts(candidate_booking)["has_conflict"] is False
