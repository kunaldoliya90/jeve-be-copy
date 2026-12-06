"""Excel_Anomaly_Review.xlsx: the seven sheets the brief names, and no live formula in it."""

from io import BytesIO

import openpyxl

from review.models.integrity import (
    Confidence,
    FindingType,
    IntegrityAssessment,
    IntegrityCategory,
    IntegrityException,
    IntegrityReview,
    IntegrityTheme,
    Severity,
)
from review.orchestrator.integrity_workbook import integrity_workbook

QUOTED = '=WEBSERVICE("http://example.invalid")'


def _review() -> IntegrityReview:
    row = IntegrityException(
        observation_no=1,
        theme=IntegrityTheme.FORMULAS,
        category=IntegrityCategory.FORMULA_DEVIATION,
        sheet="Data",
        cells="D10",
        instances=1,
        field="Amount",
        description="Differs from its column.",
        expected="=B10*C10",
        actual=QUOTED,
        impact="Unknown.",
        severity=Severity.HIGH,
        confidence=Confidence.MEDIUM,
        finding_type=FindingType.PROBABLE_ERROR,
        action="Restore the column's formula.",
    )
    return IntegrityReview(
        exceptions=(row,),
        assessment=IntegrityAssessment(conclusion="One concern."),
    )


def test_integrity_workbook_has_the_seven_sheets_in_order() -> None:
    book = openpyxl.load_workbook(
        BytesIO(integrity_workbook(_review(), file_name="a.xlsx", review_id="rev_1"))
    )

    assert book.sheetnames == [
        "Executive Summary",
        "Detailed Findings",
        "Formula Exceptions",
        "Hardcoded Exceptions",
        "Data Anomalies",
        "Reconciliation",
        "Review Coverage",
    ]


def test_integrity_workbook_quoted_formula_stays_text() -> None:
    """A formula quoted from the upload must never run on the reviewer's machine."""
    book = openpyxl.load_workbook(
        BytesIO(integrity_workbook(_review(), file_name="a.xlsx", review_id="rev_1"))
    )
    cells = [cell for row in book["Detailed Findings"].iter_rows() for cell in row]

    quoted = [cell for cell in cells if cell.value == QUOTED]
    assert quoted, "the formula is quoted in the annexure"
    assert all(cell.data_type == "s" for cell in quoted)
    assert book["Formula Exceptions"].max_row == 2, "the row is filed under its theme"
    assert book["Hardcoded Exceptions"].max_row == 1, "and nowhere else"
