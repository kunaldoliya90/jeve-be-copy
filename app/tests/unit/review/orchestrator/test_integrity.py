"""The workbook integrity review, on a small workbook built with one fault of each kind.

Every fault is planted on purpose and the assertions name the exact cell it was planted in,
so a check that drifts to a neighbouring cell, or that starts flagging the clean rows around
it, fails here rather than in front of a reviewer.
"""

from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest

from review.consts import WorkbookFormat
from review.extract.excel_reader import read_workbook
from review.extract.profiler import profile
from review.models.integrity import (
    FindingType,
    IntegrityCategory,
    IntegrityException,
    IntegrityReview,
    Severity,
)
from review.models.recalculation import (
    BookedAmount,
    BookedMethod,
    EntryRecalculation,
    RecalcBasis,
)
from review.models.split_summary import SplitBasis, SplitSummary, SplitTieOut
from review.models.verdicts import Status
from review.orchestrator.integrity import build_integrity_review, relative_formula

SHEET = "Data"
ROWS = 30
FIRST = 2
LAST = FIRST + ROWS - 1
MONEY = "#,##0.00"


def _workbook(*, faults: bool) -> bytes:
    """Thirty records of units times a rate, and a total row beneath them.

    With ``faults`` the amount column carries one differing formula and one typed value, the
    rate column one keyed-in outlier, the units column one number stored as text, the units
    total stops a row short, and a hidden sheet sits beside the data.
    """
    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = SHEET
    sheet.append(["Code", "Units", "Rate", "Amount", "Region"])
    for index in range(ROWS):
        row = FIRST + index
        sheet.cell(row, 1, f"K{index:03d}")
        sheet.cell(row, 2, 10 + index)
        sheet.cell(row, 3, 250 + (index % 7) * 5).number_format = MONEY
        sheet.cell(row, 4, f"=B{row}*C{row}").number_format = MONEY
        sheet.cell(row, 5, ("North", "South", "East")[index % 3])
    sheet.cell(LAST + 1, 1, "Total")
    sheet.cell(LAST + 1, 2, f"=SUM(B{FIRST}:B{LAST - 1 if faults else LAST})")
    if faults:
        sheet.cell(7, 4, 1234.5)
        sheet.cell(10, 4, "=B10+C10")
        sheet.cell(13, 3, 250000).number_format = MONEY
        sheet.cell(16, 2, "24")
        hidden = book.create_sheet("Notes")
        hidden.sheet_state = "hidden"
        hidden["A1"] = "working note"
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _review(
    content: bytes,
    *,
    split_summary: SplitSummary | None = None,
    recalculation: EntryRecalculation | None = None,
) -> IntegrityReview:
    data = read_workbook(content, WorkbookFormat.XLSX)
    return build_integrity_review(
        data=data,
        profile=profile(data),
        content=content,
        split_summary=split_summary,
        recalculation=recalculation,
    )


@pytest.fixture(scope="module")
def faulty() -> IntegrityReview:
    return _review(_workbook(faults=True))


def _only(review: IntegrityReview, category: IntegrityCategory) -> IntegrityException:
    found = [row for row in review.exceptions if row.category is category]
    assert len(found) == 1, [row.category for row in review.exceptions]
    return found[0]


def test_integrity_clean_workbook_reports_nothing() -> None:
    review = _review(_workbook(faults=False))

    assert review.exceptions == ()
    assert review.observations == ()
    assert review.formulas_inspected, "the clean formulas were still read"


def test_integrity_formula_unlike_its_column_is_a_deviation(faulty: IntegrityReview) -> None:
    row = _only(faulty, IntegrityCategory.FORMULA_DEVIATION)

    assert (row.sheet, row.cells, row.instances) == (SHEET, "D10", 1)
    assert row.finding_type is FindingType.PROBABLE_ERROR
    assert "=B10+C10" in row.actual


def test_integrity_value_typed_into_a_calculated_column_is_an_override(
    faulty: IntegrityReview,
) -> None:
    row = _only(faulty, IntegrityCategory.HARDCODED_OVERRIDE)

    assert (row.cells, row.severity) == ("D7", Severity.HIGH)


def test_integrity_keyed_in_order_of_magnitude_is_an_outlier(faulty: IntegrityReview) -> None:
    row = _only(faulty, IntegrityCategory.OUTLIER)

    assert row.cells == "C13"
    assert row.finding_type is FindingType.POTENTIAL_ANOMALY, "an outlier may be legitimate"


def test_integrity_number_stored_as_text_is_confirmed(faulty: IntegrityReview) -> None:
    row = _only(faulty, IntegrityCategory.NUMBER_AS_TEXT)

    assert row.cells == "B16"
    assert row.finding_type is FindingType.CONFIRMED_ERROR


def test_integrity_total_stopping_short_names_the_row_and_its_amount(
    faulty: IntegrityReview,
) -> None:
    row = _only(faulty, IntegrityCategory.RANGE_OMITS_ROWS)

    assert row.cells == f"B{LAST}"
    assert row.impact_amount == Decimal(10 + ROWS - 1)


def test_integrity_hidden_sheet_is_reported_low(faulty: IntegrityReview) -> None:
    row = _only(faulty, IntegrityCategory.HIDDEN_SHEET)

    assert (row.sheet, row.severity) == ("Notes", Severity.LOW)


def test_integrity_observations_are_numbered_worst_first(faulty: IntegrityReview) -> None:
    numbers = [item.number for item in faulty.observations]
    ranks = [item.severity.rank for item in faulty.observations]

    assert numbers == list(range(1, len(numbers) + 1))
    assert ranks == sorted(ranks, reverse=True)
    assert {row.observation_no for row in faulty.exceptions} == set(numbers)
    assert sum(item.exceptions for item in faulty.observations) == len(faulty.exceptions)


def test_integrity_assessment_counts_agree_with_the_annexure(faulty: IntegrityReview) -> None:
    assessment = faulty.assessment

    assert assessment.exceptions == len(faulty.exceptions)
    assert sum(assessment.by_severity.values()) == len(faulty.exceptions)
    assert sum(assessment.by_finding_type.values()) == len(faulty.exceptions)
    assert assessment.limitations, "what was not tested is always stated"


def test_integrity_carries_a_failed_recalculation_as_critical() -> None:
    recalculation = EntryRecalculation(
        basis=RecalcBasis(table="working", formula="units x rate"),
        status=Status.FAIL,
        booked=BookedAmount(
            method=BookedMethod.POSTING_DEBITS, sheet="Posting", total=Decimal("1000.00")
        ),
        recomputed_total=Decimal("900.00"),
        difference=Decimal("100.00"),
        within_tolerance=False,
    )

    review = _review(_workbook(faults=False), recalculation=recalculation)

    row = _only(review, IntegrityCategory.RECONCILIATION_DIFFERENCE)
    assert (row.severity, row.impact_amount) == (Severity.CRITICAL, Decimal("100.00"))
    assert [line.agrees for line in review.reconciliation] == [False]


def test_integrity_carries_a_typed_control_total_as_potential() -> None:
    split = SplitSummary(
        basis=SplitBasis(table="working", sheet=SHEET, header_row=1, first_row=2, last_row=3),
        tie_outs=(
            SplitTieOut(
                cell="D1",
                label="Amount",
                stated=Decimal("5.00"),
                recomputed=Decimal("5.00"),
                variance=Decimal("0.00"),
                within_tolerance=True,
                stated_is_formula=False,
            ),
        ),
    )

    review = _review(_workbook(faults=False), split_summary=split)

    row = _only(review, IntegrityCategory.HARDCODED_TOTAL)
    assert row.finding_type is FindingType.POTENTIAL_ANOMALY
    assert [line.agrees for line in review.reconciliation] == [True]


def test_relative_formula_same_shape_on_every_row_keeps_absolute_rows() -> None:
    assert relative_formula("=B2*C2", 2) == relative_formula("=B3*C3", 3)
    assert relative_formula("=B2*$D$10", 2) != relative_formula("=B3*$D$11", 3)


def test_integrity_conclusion_lists_only_the_kinds_found(faulty: IntegrityReview) -> None:
    conclusion = faulty.assessment.conclusion

    assert "6 exception(s): 1 confirmed error(s), 3 probable error(s) and 2 potential" in conclusion
    hidden = _review(_hidden_sheet_only()).assessment.conclusion
    assert hidden.endswith("1 exception(s): 1 potential anomalies that may be legitimate.")


def _hidden_sheet_only() -> bytes:
    book = openpyxl.Workbook()
    assert book.active is not None
    book.active["A1"] = "note"
    book.create_sheet("Notes").sheet_state = "hidden"
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
