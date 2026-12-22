"""Tests of the conflict objects, in memory: no database involved.

``ConflictContext`` is built by composition, so the real stock and ledger can
be swapped for in-memory ones. These tests carry no ``django_db`` mark:
pytest-django would make any query fail.
"""

from datetime import date
from types import SimpleNamespace

from django.utils import translation

from inventree_location.conflicts import ConflictContext, ConflictReport, StockShortage
from inventree_location.stock import CommitmentLedger, CommitmentLine

BORNE = 11


class FakeStock:
    """Stands in for ``RentableStock``: same method, no query."""

    def __init__(self, quantities):
        self.quantities = quantities

    def for_parts(self, parts):
        return {part.pk: self.quantities.get(part.pk, 0) for part in parts}


def _forecast(prestation_id, name, quantity, day):
    """A prestation planning ``quantity`` bornes on one day."""

    return CommitmentLine(
        part_id=BORNE,
        prestation_id=prestation_id,
        prestation_name=name,
        quantity=quantity,
        start=day,
        end=day,
        reservation_id=None,
        number="",
        status="",
    )


def _context(stock=8):
    """8 bornes; 5 taken on 5 January, 5 more on 10 January."""

    ledger = CommitmentLedger([
        _forecast(1, "Soirée du 5 janvier", 5, date(2027, 1, 5)),
        _forecast(2, "Soirée du 10 janvier", 5, date(2027, 1, 10)),
    ])

    return ConflictContext(
        parts={BORNE: SimpleNamespace(pk=BORNE, name="Borne électrique")},
        rentables={},
        stock=FakeStock({BORNE: stock}),
        ledger=ledger,
    )


def _reservation(quantity):
    """A reservation over the whole period, for a third prestation."""

    line = SimpleNamespace(part_id=BORNE, quantite_demandee=quantity)

    return SimpleNamespace(
        pk=99,
        prestation_id=3,
        date_retrait_prevue=date(2027, 1, 4),
        date_retour_prevue=date(2027, 1, 13),
        lignes=SimpleNamespace(all=lambda: [line]),
    )


def test_shortage_figures_are_derived_from_the_facts():
    shortage = StockShortage(
        part_id=BORNE, part_name="Borne", requested=5, total_stock=8, reserved=5
    )

    assert shortage.available == 3
    assert shortage.missing == 2
    assert shortage.occupation_rate == 125
    assert shortage.tension == "red"


def test_shortage_keeps_the_api_payload_keys():
    payload = StockShortage(
        part_id=BORNE, part_name="Borne", requested=5, total_stock=8, reserved=5
    ).as_dict()

    assert list(payload) == [
        "part_id",
        "part_name",
        "requested_quantity",
        "total_stock",
        "already_reserved_quantity",
        "available_quantity",
        "missing_quantity",
        "occupation_rate",
        "tension_level",
        "conflicting_reservations",
        "conflicting_prestations",
        "suggestions",
    ]


def test_context_delegates_the_stock_and_the_peak():
    context = _context()

    assert context.stock_of(BORNE) == 8
    # The two evenings never meet: the busiest day holds 5, not 10.
    assert context.peak(BORNE, date(2027, 1, 4), date(2027, 1, 13)) == 5


def test_request_within_the_peak_is_accepted():
    report = ConflictReport.of(_reservation(3), _context())

    assert report.has_conflict is False
    assert report.as_dict() == {
        "has_conflict": False,
        "reservation": 99,
        "conflicts": [],
    }


def test_request_above_the_peak_is_refused_with_the_missing_quantity():
    report = ConflictReport.of(_reservation(4), _context())

    assert report.has_conflict is True
    (shortage,) = report.shortages
    assert shortage.missing == 1
    assert [p["prestation_nom"] for p in shortage.conflicting_prestations] == [
        "Soirée du 5 janvier",
        "Soirée du 10 janvier",
    ]

    with translation.override("en"):
        message = report.refusal_message()

    assert message.startswith("Validation refused: 1 × “Borne électrique” missing")
