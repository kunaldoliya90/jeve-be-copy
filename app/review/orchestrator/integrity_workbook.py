"""The integrity review as the workbook the business asked for: Excel_Anomaly_Review.xlsx.

Seven sheets in the order the brief names them. Written from the stored review only, so the
download and the page can never disagree.

Every string goes in as text, never as a formula. The annexure quotes formulas from an
uploaded workbook, and a quoted ``=WEBSERVICE(...)`` or external link written as a live
formula would run on the reviewer's machine the moment the download is opened.
"""

import io
from collections.abc import Iterable, Sequence
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from review.models.integrity import (
    IntegrityException,
    IntegrityReview,
    IntegrityTheme,
)

Value = str | int | Decimal | None

_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="1F3864")
_TITLE_FONT = Font(bold=True, size=14)
_WRAP = Alignment(wrap_text=True, vertical="top")
_MAX_WIDTH = 60
_MIN_WIDTH = 10
_CELL_LIMIT = 32_000
"""Excel holds 32,767 characters in a cell; a longer cell list is cut with a note."""

_EXCEPTION_COLUMNS = (
    "Observation No.",
    "Worksheet",
    "Cell / Range",
    "Column / Field",
    "Issue Category",
    "Description",
    "Expected Pattern",
    "Actual Observation",
    "Potential Impact",
    "Impact Amount",
    "Severity",
    "Confidence",
    "Finding Type",
    "Recommended Action",
    "Instances",
)


def integrity_workbook(review: IntegrityReview, *, file_name: str, review_id: str) -> bytes:
    """The seven-sheet workbook, as bytes ready to serve."""
    book = Workbook()
    summary = book.worksheets[0]
    summary.title = "Executive Summary"
    _executive_summary(summary, review, file_name=file_name, review_id=review_id)

    _exceptions(book.create_sheet("Detailed Findings"), review.exceptions)
    _exceptions(book.create_sheet("Formula Exceptions"), _of(review, IntegrityTheme.FORMULAS))
    _exceptions(book.create_sheet("Hardcoded Exceptions"), _of(review, IntegrityTheme.HARDCODED))
    _exceptions(
        book.create_sheet("Data Anomalies"),
        _of(
            review,
            IntegrityTheme.NUMERICAL,
            IntegrityTheme.COMPLETENESS,
            IntegrityTheme.STRUCTURE,
        ),
    )
    _reconciliation(book.create_sheet("Reconciliation"), review)
    _coverage(book.create_sheet("Review Coverage"), review)

    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _of(review: IntegrityReview, *themes: IntegrityTheme) -> list[IntegrityException]:
    return [row for row in review.exceptions if row.theme in themes]


def _executive_summary(
    sheet: Worksheet, review: IntegrityReview, *, file_name: str, review_id: str
) -> None:
    assessment = review.assessment
    _put(sheet, 1, 1, "Excel workbook integrity, anomaly and formula consistency review")
    sheet.cell(1, 1).font = _TITLE_FONT
    _put(sheet, 2, 1, f"Workbook: {file_name}")
    _put(sheet, 3, 1, f"Review: {review_id}")
    _put(sheet, 4, 1, assessment.conclusion)

    row = _table(
        sheet,
        6,
        (
            "Observation No.",
            "Major Observation",
            "Description",
            "Instances",
            "Worksheet(s)",
            "Potential Implication",
            "Severity",
            "Annexure",
        ),
        [
            (
                item.number,
                item.title,
                item.description,
                item.instances,
                ", ".join(item.sheets),
                item.implication,
                item.severity.value.title(),
                f"Detailed Findings, observation {item.number} ({item.exceptions} rows)",
            )
            for item in review.observations
        ],
    )

    row += 2
    _put(sheet, row, 1, "Overall assessment")
    sheet.cell(row, 1).font = _TITLE_FONT
    facts: list[tuple[str, str]] = [
        ("Executive observations", str(assessment.observations)),
        ("Individual exceptions", str(assessment.exceptions)),
        ("Cells affected", str(assessment.instances)),
        (
            "Findings by severity",
            ", ".join(f"{k.value.title()}: {v}" for k, v in assessment.by_severity.items()),
        ),
        (
            "Findings by type",
            ", ".join(
                f"{k.value.replace('_', ' ').capitalize()}: {v}"
                for k, v in assessment.by_finding_type.items()
            ),
        ),
        ("Sheets with most issues", "\n".join(assessment.top_sheets)),
        ("Most significant formula inconsistencies", "\n".join(assessment.formula_inconsistencies)),
        ("Potential hardcoded overrides", "\n".join(assessment.hardcoded_overrides)),
        ("Material reconciliation differences", "\n".join(assessment.reconciliation_differences)),
        ("Systematic or isolated", "\n".join(assessment.systematic)),
        ("Overall conclusion", assessment.conclusion),
        ("Recommended priority actions", "\n".join(assessment.priority_actions)),
        ("Limitations of the review", "\n".join(assessment.limitations)),
    ]
    for label, value in facts:
        row += 1
        _put(sheet, row, 1, label)
        sheet.cell(row, 1).font = Font(bold=True)
        _put(sheet, row, 2, value or "None")
    _fit(sheet)


def _exceptions(sheet: Worksheet, rows: Sequence[IntegrityException]) -> None:
    _table(
        sheet,
        1,
        _EXCEPTION_COLUMNS,
        [
            (
                row.observation_no,
                row.sheet,
                row.cells,
                row.field,
                row.category.value.replace("_", " ").capitalize(),
                row.description,
                row.expected,
                row.actual,
                row.impact,
                row.impact_amount,
                row.severity.value.title(),
                row.confidence.value.title(),
                row.finding_type.value.replace("_", " ").capitalize(),
                row.action,
                row.instances,
            )
            for row in rows
        ],
    )
    _fit(sheet)


def _reconciliation(sheet: Worksheet, review: IntegrityReview) -> None:
    _table(
        sheet,
        1,
        (
            "Source",
            "Worksheet",
            "Cell",
            "What is compared",
            "Stated",
            "Recomputed",
            "Difference",
            "Agrees",
        ),
        [
            (
                line.source,
                line.sheet,
                line.cell,
                line.label,
                line.stated,
                line.recomputed,
                line.difference,
                {True: "Yes", False: "No", None: "Not compared"}[line.agrees],
            )
            for line in review.reconciliation
        ],
    )
    if not review.reconciliation:
        _put(sheet, 3, 1, "No reconciliation was available to carry for this workbook.")
    _fit(sheet)


def _coverage(sheet: Worksheet, review: IntegrityReview) -> None:
    row = _table(
        sheet,
        1,
        (
            "Worksheet",
            "Hidden",
            "Rows",
            "Columns",
            "Formula cells",
            "Tables tested",
            "Record rows tested",
            "Notes",
        ),
        [
            (
                item.sheet,
                "Yes" if item.hidden else "No",
                item.rows,
                item.columns,
                item.formula_cells if item.formula_cells is not None else "Not readable",
                item.tables,
                item.record_rows,
                "; ".join(item.notes),
            )
            for item in review.sheets
        ],
    )
    row = _table(
        sheet,
        row + 2,
        ("Test", "Ran", "Note"),
        [(test.test, "Yes" if test.ran else "No", test.note) for test in review.tests],
    )
    row += 2
    _put(sheet, row, 1, "Limitations")
    sheet.cell(row, 1).font = Font(bold=True)
    for limitation in review.assessment.limitations:
        row += 1
        _put(sheet, row, 1, limitation)
    _fit(sheet)


def _table(
    sheet: Worksheet, start: int, headers: Sequence[str], rows: Iterable[Sequence[Value]]
) -> int:
    """A header row and its rows from ``start``; returns the last row written."""
    for col, header in enumerate(headers, start=1):
        cell = sheet.cell(start, col)
        _put(sheet, start, col, header)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = _WRAP
    last = start
    for last, values in enumerate(rows, start=start + 1):
        for col, value in enumerate(values, start=1):
            _put(sheet, last, col, value)
    if start == 1:
        sheet.freeze_panes = "A2"
    return last


def _put(sheet: Worksheet, row: int, col: int, value: Value) -> None:
    """Write one value; a string is always text, never a formula."""
    cell = sheet.cell(row, col)
    if isinstance(value, str):
        cell.value = value[:_CELL_LIMIT] + (" ..." if len(value) > _CELL_LIMIT else "")
        cell.data_type = "s"
    else:
        cell.value = value
        if isinstance(value, Decimal):
            cell.number_format = "#,##0.00"
    cell.alignment = _WRAP


def _fit(sheet: Worksheet) -> None:
    """Column widths from the content, capped so a long description wraps instead."""
    widths: dict[int, int] = {}
    for row in sheet.iter_rows():
        for cell in row:
            if cell.value is not None:
                longest = max(len(line) for line in str(cell.value).split("\n"))
                widths[cell.column] = max(widths.get(cell.column, 0), longest)
    for col, width in widths.items():
        sheet.column_dimensions[get_column_letter(col)].width = max(
            _MIN_WIDTH, min(_MAX_WIDTH, width + 2)
        )
