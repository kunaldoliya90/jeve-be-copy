"""Step 18: the workbook integrity review, a forensic read of the whole file.

The business's brief, built as code: formula consistency, typed values among formulas,
ranges that leave rows out, error values, outliers, missing and duplicated records, hidden
content and links, with the reconciliations the review already performed carried alongside.
Unscored, and beside the score rather than inside it.

Three rules hold it together, the same three as the rest of the harness:

- Nothing here asks a model. Every finding is a comparison code made, so the same file
  always produces the same findings.
- Patterns are learned from the workbook itself - a column's own formulas, its own spread,
  its own fill rate - never from a rule nobody stated. Where the right logic cannot be
  established, a finding is a potential anomaly to explain, not an error.
- Cells are quoted by reference. A number may be shown; a text value from the workbook (a
  name, an employee number) never is.

Like the category split, this is not a tool: a figure is one measurement, and this is a
report over hundreds of them.
"""

import io
import logging
import math
import re
import statistics
import zipfile
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from review.consts import (
    EXCEL_ERROR_VALUES,
    GENERAL_NUMBER_FORMAT,
    INTEGRITY_BALANCED_SHARE,
    INTEGRITY_COMPLETENESS_SHARE,
    INTEGRITY_CONSTANT_SHARE,
    INTEGRITY_DOMINANT_SHARE,
    INTEGRITY_FORMAT_SHARE,
    INTEGRITY_IDENTIFIER_SHARE,
    INTEGRITY_MIN_PATTERN,
    INTEGRITY_MIN_STAT_ROWS,
    INTEGRITY_OUTLIER_HIGH_RATIO,
    INTEGRITY_OUTLIER_LOW_RATIO,
    INTEGRITY_OUTLIER_Z,
    INTEGRITY_RECORD_ROW_SHARE,
    INTEGRITY_REPEAT_DISTINCT_SHARE,
    INTEGRITY_REPEAT_RUN,
    INTEGRITY_SIGN_SHARE,
    INTEGRITY_SYSTEMATIC_CELLS,
    INTEGRITY_TOP_ITEMS,
    MAD_TO_SIGMA,
    MIN_HEADER_COLUMNS,
    TOTAL_ROW_WORD,
    WorkbookFormat,
)
from review.extract.package import Package, attr, every, local, safe_xml
from review.models.integrity import (
    THEME_OF,
    Confidence,
    FindingType,
    IntegrityAssessment,
    IntegrityCategory,
    IntegrityException,
    IntegrityObservation,
    IntegrityReview,
    IntegrityTheme,
    ReconciliationLine,
    Severity,
    SheetCoverage,
    TestCoverage,
)
from review.models.recalculation import EntryRecalculation
from review.models.split_summary import SplitSummary
from review.models.workbook import ColumnProfile, ColumnType, TableProfile, WorkbookProfile
from review.models.workbook_data import Cell, Sheet, WorkbookData
from review.utils.sheet_utils import column_index, column_letter

logger = logging.getLogger(__name__)

Category = IntegrityCategory

_A1 = re.compile(r"(?<![A-Za-z0-9_.])(\$?[A-Z]{1,3})(\$?)(\d{1,7})(?![A-Za-z0-9_(!])")
"""A cell reference inside a formula. Not a function name (LOG10 is followed by a bracket) and
not a sheet name (Q1 is followed by an exclamation mark)."""

_REF = re.compile(
    r"(?<![A-Za-z0-9_.])(?:(?:'((?:[^']|'')+)'|([A-Za-z_][\w.]*))!)?"
    r"\$?([A-Z]{1,3})\$?(\d{1,7})(?::\$?([A-Z]{1,3})\$?(\d{1,7}))?(?![A-Za-z0-9_(!])"
)
"""A reference or range with its optional sheet: groups quoted sheet, bare sheet, then the
start column and row and the optional end column and row."""

_TOTAL_FUNCTION = re.compile(r"\b(SUM|SUBTOTAL)\s*\(", re.IGNORECASE)
_EXTERNAL = re.compile(r"\[\d+\]|'\[[^\]]+\]")
"""An external workbook reference, in either of the two forms Excel writes."""

_NUMBER_TEXT = re.compile(r"^[-+(]?[\d\s.,']+\)?%?$")
_TRUE = ("1", "true")


@dataclass
class _Finding:
    """An exception while it is being collected, before observations are numbered."""

    category: IntegrityCategory
    sheet: str
    description: str
    severity: Severity
    confidence: Confidence
    finding_type: FindingType
    action: str
    cells: list[tuple[int, int]] = field(default_factory=list)
    cells_text: str = ""
    instances: int = 0
    field: str = ""
    expected: str = ""
    actual: str = ""
    impact: str = "Not quantified."
    impact_amount: Decimal | None = None

    @property
    def count(self) -> int:
        return self.instances or len(self.cells) or 1


@dataclass
class _PackageFacts:
    """What the zip says beyond the cells: hidden content, links, settings."""

    findings: list[_Finding] = field(default_factory=list)
    notes: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    limitations: list[str] = field(default_factory=list)
    read: bool = False


def build_integrity_review(
    *,
    data: WorkbookData,
    profile: WorkbookProfile,
    content: bytes,
    split_summary: SplitSummary | None = None,
    recalculation: EntryRecalculation | None = None,
) -> IntegrityReview:
    """The whole review over one workbook. Never raises on a malformed part."""
    findings: list[_Finding] = []
    records: dict[str, list[tuple[TableProfile, list[int]]]] = defaultdict(list)

    for table in profile.tables:
        sheet = data.sheet(table.sheet)
        if sheet is None:
            continue
        rows = _record_rows(sheet, table)
        records[sheet.name].append((table, rows))
        findings.extend(_table_findings(sheet, table, rows, data.formulas_available))

    for sheet in data.sheets:
        findings.extend(_sheet_findings(sheet, records.get(sheet.name, [])))

    package = _package_facts(content, data, records)
    findings.extend(package.findings)
    if not package.read:
        findings.extend(
            _hidden_sheet(sheet.name, very=False) for sheet in data.sheets if sheet.hidden
        )

    reconciliation, carried = _reconciliations(split_summary, recalculation)
    findings.extend(carried)

    limitations = [*_LIMITATIONS, *package.limitations]
    if not data.formulas_available:
        limitations.insert(0, _NO_FORMULAS)
    review = _assemble(
        findings,
        reconciliation=reconciliation,
        sheets=_sheet_coverage(data, records, package),
        tests=_test_coverage(data, package, reconciliation),
        limitations=limitations,
        formulas_inspected=data.formulas_available,
    )
    logger.info(
        "integrity review observations=%d exceptions=%d",
        len(review.observations),
        len(review.exceptions),
    )
    return review


# ------------------------------------------------------------------------------- tables


def _record_rows(sheet: Sheet, table: TableProfile) -> list[int]:
    """The rows of a table that are records, not the blank and total rows around them."""
    letters = [column_index(column.letter) for column in table.columns]
    needed = max(1, math.ceil(len(letters) * INTEGRITY_RECORD_ROW_SHARE))
    return [
        row
        for row in range(table.first_row, table.last_row + 1)
        if sum(1 for col in letters if not sheet.cell(row, col).is_blank) >= needed
        and not any(
            isinstance(value := sheet.cell(row, col).value, str)
            and TOTAL_ROW_WORD in value.casefold()
            for col in letters
        )
    ]


def _table_findings(
    sheet: Sheet, table: TableProfile, rows: list[int], formulas_available: bool
) -> list[_Finding]:
    found: list[_Finding] = []
    if not rows:
        return found
    negatives: list[tuple[int, int, Decimal, str]] = []
    for column in table.columns:
        col = column_index(column.letter)
        cells = [(row, sheet.cell(row, col)) for row in rows]
        calculated = False
        if formulas_available:
            column_findings, calculated = _formula_column(sheet.name, column, col, cells)
            found.extend(column_findings)
        if column.column_type is ColumnType.NUMERIC:
            found.extend(_numeric_column(sheet.name, column, col, cells, negatives))
        found.extend(_completeness(sheet.name, column, col, cells, calculated=calculated))
    if negatives:
        found.append(_negatives(sheet.name, negatives))
    found.extend(_duplicate_rows(sheet, table, rows))
    return found


def _negatives(sheet: str, negatives: list[tuple[int, int, Decimal, str]]) -> _Finding:
    """Negatives in otherwise positive columns, one exception per table.

    One record with a negative balance shows in every column built from it, and ten
    exceptions for one employee is the noise a reader learns to skip.
    """
    headers = list(dict.fromkeys(_one_line(header) for *_, header in negatives))
    rows = sorted({row for row, *_ in negatives})
    row, col, value, header = min(negatives, key=lambda item: item[2])
    named = ", ".join(h for h in headers[:4] if h)
    return _Finding(
        category=Category.UNEXPECTED_NEGATIVE,
        sheet=sheet,
        field=named + (f" and {len(headers) - 4} more" if len(headers) > 4 else ""),
        cells=[(r, c) for r, c, _, _ in negatives],
        description=(
            f"{len(rows)} row(s) carry negative values in {len(headers)} column(s) that are "
            f"zero or positive in at least {INTEGRITY_SIGN_SHARE:.0%} of their rows."
        ),
        expected="Zero or positive, as the rest of each column is",
        actual=f"Largest: {value:,.2f} in {column_letter(col)}{row}"
        + (f" ({_one_line(header)})" if header else ""),
        impact="Negative values reduce the totals they feed.",
        severity=Severity.MEDIUM,
        confidence=Confidence.MEDIUM,
        finding_type=FindingType.POTENTIAL_ANOMALY,
        action="Obtain the reason for each negative row (a reversal, a correction, an overdraw).",
    )


def relative_formula(formula: str, row: int) -> str:
    """A formula in relative form, so the same formula filled down a column reads as one.

    A relative row becomes its offset from the cell (``W9`` on row 9 is ``W[+0]``); an
    absolute one keeps its number (``$D$10`` stays ``$D$10``), which is what lets 428 cells
    all reading one fixed cell count as one pattern rather than 428.
    """

    def replace(match: re.Match[str]) -> str:
        letters, dollar, digits = match.groups()
        return f"{letters}${digits}" if dollar else f"{letters}[{int(digits) - row:+d}]"

    return _A1.sub(replace, formula)


def _formula_column(
    sheet: str, column: ColumnProfile, col: int, cells: list[tuple[int, Cell]]
) -> tuple[list[_Finding], bool]:
    """Formulas that differ from the column's own pattern, values typed among them, blanks.

    A column is calculated when it holds enough formulas to be a pattern and more formulas
    than typed values. Returns the findings and whether the column is calculated.
    """
    formulas = [(row, cell) for row, cell in cells if cell.formula]
    typed = [(row, cell) for row, cell in cells if cell.formula is None and not cell.is_blank]
    if len(formulas) < INTEGRITY_MIN_PATTERN or len(formulas) <= len(typed):
        return [], False

    shapes: dict[str, list[tuple[int, Cell]]] = defaultdict(list)
    for row, cell in formulas:
        shapes[relative_formula(cell.formula or "", row)].append((row, cell))
    dominant = max(shapes, key=lambda shape: len(shapes[shape]))
    peers = shapes[dominant]
    peer_rows = [row for row, _ in peers]
    letter = column_letter(col)

    def pattern_near(row: int) -> str:
        index = min(bisect_left(peer_rows, row), len(peers) - 1)
        if index and abs(peer_rows[index - 1] - row) < abs(peer_rows[index] - row):
            index -= 1
        peer_row, peer = peers[index]
        return f"{peer.formula} (as in {letter}{peer_row})"

    found: list[_Finding] = []
    share = len(peers) / len(formulas)
    if share >= INTEGRITY_DOMINANT_SHARE:
        for shape, group in shapes.items():
            if shape == dominant:
                continue
            first_row, first = group[0]
            more = f", and {len(group) - 1} more like it" if len(group) > 1 else ""
            found.append(
                _Finding(
                    category=Category.FORMULA_DEVIATION,
                    sheet=sheet,
                    field=_one_line(column.header),
                    cells=[(row, col) for row, _ in group],
                    description=(
                        f"{_cells(len(group))} calculate differently from the "
                        f"{len(peers)} formulas that share this column's pattern."
                    ),
                    expected=pattern_near(first_row),
                    actual=f"{first.formula} (in {letter}{first_row}){more}",
                    impact="Not quantified: formulas are inspected, not recalculated.",
                    severity=Severity.HIGH,
                    confidence=Confidence.MEDIUM,
                    finding_type=FindingType.PROBABLE_ERROR,
                    action=(
                        "Ask the preparer whether the different formula is intended; if not, "
                        "copy the column's formula into these cells."
                    ),
                )
            )

    zeros = [(row, c) for row, c in typed if isinstance(c.value, Decimal) and c.value == 0]
    others = [(row, c) for row, c in typed if not (isinstance(c.value, Decimal) and c.value == 0)]
    if others:
        row, first = others[0]
        amount = sum((c.value for _, c in others if isinstance(c.value, Decimal)), Decimal(0))
        shown = first.value if isinstance(first.value, Decimal) else "typed text"
        found.append(
            _Finding(
                category=Category.HARDCODED_OVERRIDE,
                sheet=sheet,
                field=_one_line(column.header),
                cells=[(r, col) for r, _ in others],
                description=(
                    f"{_cells(len(others))} hold a typed value in a column calculated by "
                    f"formula in {len(formulas)} other rows."
                ),
                expected=f"A formula such as {pattern_near(row)}",
                actual=f"{shown} typed in {letter}{row}"
                + (f", and {len(others) - 1} more" if len(others) > 1 else ""),
                impact=f"Typed amounts total {amount:,.2f}; they will not follow their inputs."
                if amount
                else "Not quantified.",
                impact_amount=amount or None,
                severity=Severity.HIGH,
                confidence=Confidence.MEDIUM,
                finding_type=FindingType.PROBABLE_ERROR,
                action=(
                    "Obtain the reason for each override; restore the formula where there is "
                    "none, or document the approved adjustment."
                ),
            )
        )
    if zeros:
        row = zeros[0][0]
        found.append(
            _Finding(
                category=Category.HARDCODED_ZERO,
                sheet=sheet,
                field=_one_line(column.header),
                cells=[(r, col) for r, _ in zeros],
                description=(
                    f"{_cells(len(zeros))} hold a typed zero in a column calculated by formula "
                    f"in {len(formulas)} other rows."
                ),
                expected=f"A formula such as {pattern_near(row)}",
                actual=f"0 typed in {letter}{row}"
                + (f", and {len(zeros) - 1} more" if len(zeros) > 1 else ""),
                impact="None today; a typed zero stays zero if the inputs on its row change.",
                severity=Severity.MEDIUM,
                confidence=Confidence.LOW,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action=(
                    "Confirm these rows are meant to carry nothing (for example, not eligible), "
                    "or restore the formula."
                ),
            )
        )

    blanks = [row for row, cell in cells if cell.is_blank]
    if blanks:
        found.append(
            _Finding(
                category=Category.MISSING_FORMULA,
                sheet=sheet,
                field=_one_line(column.header),
                cells=[(row, col) for row in blanks],
                description=(
                    f"{_cells(len(blanks))} on populated rows are empty in a column calculated "
                    f"by formula in {len(formulas)} rows."
                ),
                expected=f"A formula such as {pattern_near(blanks[0])}",
                actual=f"{letter}{blanks[0]} is empty",
                impact="Rows with no calculation drop out of any total over this column.",
                severity=Severity.MEDIUM,
                confidence=Confidence.MEDIUM,
                finding_type=FindingType.PROBABLE_ERROR,
                action="Confirm whether these rows need the calculation and fill the formula in.",
            )
        )
    return found, True


def _numeric_column(
    sheet: str,
    column: ColumnProfile,
    col: int,
    cells: list[tuple[int, Cell]],
    negatives: list[tuple[int, int, Decimal, str]],
) -> list[_Finding]:
    """Text among numbers, then sign, spread, repeats and format for a measured column."""
    found: list[_Finding] = []
    values = [(row, cell.value) for row, cell in cells if isinstance(cell.value, Decimal)]
    texts = [
        (row, cell.value.strip())
        for row, cell in cells
        if isinstance(cell.value, str)
        and cell.value.strip()
        and cell.value.strip() not in EXCEL_ERROR_VALUES
    ]
    populated = len(values) + len(texts)
    if (
        values
        and texts
        and populated >= INTEGRITY_MIN_PATTERN
        and len(values) / populated >= INTEGRITY_DOMINANT_SHARE
    ):
        found.extend(_text_among_numbers(sheet, column, col, texts, populated))

    if _is_code_column(cells) or len(values) < INTEGRITY_MIN_STAT_ROWS:
        return found
    found.extend(_repeats(sheet, column, col, cells))
    found.extend(_formats(sheet, column, col, cells))
    gross = sum((abs(value) for _, value in values), Decimal(0))
    net = sum((value for _, value in values), Decimal(0))
    if gross and abs(net) <= gross * Decimal(str(INTEGRITY_BALANCED_SHARE)):
        return found  # debits and credits: a negative is a credit, the largest line balances

    below = [(row, value) for row, value in values if value < 0]
    if below and 1 - len(below) / len(values) >= INTEGRITY_SIGN_SHARE:
        negatives.extend((row, col, value, column.header) for row, value in below)
    found.extend(_spread(sheet, column, col, values))
    return found


def _text_among_numbers(
    sheet: str, column: ColumnProfile, col: int, texts: list[tuple[int, str]], populated: int
) -> list[_Finding]:
    found: list[_Finding] = []
    numbers = [(row, number) for row, text in texts if (number := _as_number(text)) is not None]
    other = [row for row, text in texts if _as_number(text) is None]
    letter = column_letter(col)
    if numbers:
        row, number = numbers[0]
        amount = sum((n for _, n in numbers), Decimal(0))
        found.append(
            _Finding(
                category=Category.NUMBER_AS_TEXT,
                sheet=sheet,
                field=_one_line(column.header),
                cells=[(r, col) for r, _ in numbers],
                description=f"{_cells(len(numbers))} hold a number stored as text.",
                expected="A number, as the rest of the column holds",
                actual=f"{number:,.2f} stored as text in {letter}{row}",
                impact=f"Excel leaves these out of SUM: {amount:,.2f} in total.",
                impact_amount=amount,
                severity=Severity.MEDIUM,
                confidence=Confidence.HIGH,
                finding_type=FindingType.CONFIRMED_ERROR,
                action="Convert the cells to numbers and re-check every total over the column.",
            )
        )
    if other and populated >= INTEGRITY_MIN_STAT_ROWS:
        found.append(
            _Finding(
                category=Category.TEXT_IN_NUMERIC,
                sheet=sheet,
                field=_one_line(column.header),
                cells=[(r, col) for r in other],
                description=f"{_cells(len(other))} hold text in a numeric column.",
                expected="A number, as the rest of the column holds",
                actual=f"Text in {letter}{other[0]} (not shown)",
                impact="Rows with text in place of a number drop out of totals.",
                severity=Severity.LOW,
                confidence=Confidence.MEDIUM,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Replace the text with the number it stands for, or explain it.",
            )
        )
    return found


def _spread(
    sheet: str, column: ColumnProfile, col: int, values: list[tuple[int, Decimal]]
) -> list[_Finding]:
    """Outliers on a log scale, or values that leave a column's standard rate."""
    magnitudes = [(row, value, math.log10(abs(float(value)))) for row, value in values if value]
    if len(magnitudes) < INTEGRITY_MIN_STAT_ROWS:
        return []
    letter = column_letter(col)
    logs = [log for _, _, log in magnitudes]
    centre = statistics.median(logs)
    scale = statistics.median(abs(log - centre) for log in logs)

    if scale == 0:
        counts = Counter(abs(value) for _, value, _ in magnitudes)
        standard, held = counts.most_common(1)[0]
        odd = [(row, value) for row, value, _ in magnitudes if abs(value) != standard]
        if not odd or held / len(magnitudes) < INTEGRITY_CONSTANT_SHARE:
            return []
        row, value = odd[0]
        return [
            _Finding(
                category=Category.RATE_DEVIATION,
                sheet=sheet,
                field=_one_line(column.header),
                cells=[(r, col) for r, _ in odd],
                description=(
                    f"{_cells(len(odd))} differ from {standard}, the value {held} of "
                    f"{len(magnitudes)} rows in this column hold."
                ),
                expected=f"{standard}, as {held / len(magnitudes):.1%} of the column holds",
                actual=f"{value} in {letter}{row}"
                + (f", and {len(odd) - 1} more" if len(odd) > 1 else ""),
                severity=Severity.MEDIUM,
                confidence=Confidence.MEDIUM,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Confirm the different rate applies to these rows and is approved.",
            )
        ]

    typical = statistics.median(abs(value) for _, value, _ in magnitudes)
    high = math.log10(INTEGRITY_OUTLIER_HIGH_RATIO)
    low = math.log10(INTEGRITY_OUTLIER_LOW_RATIO)
    subtotals = _subtotal_rows(values)
    flagged = []
    for row, value, log in magnitudes:
        z = MAD_TO_SIGMA * (log - centre) / scale
        far = (z >= INTEGRITY_OUTLIER_Z and log - centre >= high) or (
            z <= -INTEGRITY_OUTLIER_Z and log - centre <= low
        )
        if far and row not in subtotals:
            flagged.append((row, value, z))
    if not flagged:
        return []
    row, value, worst = max(flagged, key=lambda item: abs(item[2]))
    return [
        _Finding(
            category=Category.OUTLIER,
            sheet=sheet,
            field=_one_line(column.header),
            cells=[(r, col) for r, _, _ in flagged],
            description=(
                f"{_cells(len(flagged))} sit far outside the range of the other "
                f"{len(magnitudes) - len(flagged)} values in this column."
            ),
            expected=f"Values around {typical:,.2f} (the column's median size)",
            actual=f"Most extreme: {value:,.2f} in {letter}{row}",
            impact="Not quantified: an outlier may be a keying error or a genuine exception.",
            # Two orders of magnitude above its peers is the shape of a keying error.
            severity=(
                Severity.HIGH
                if abs(value) >= typical * INTEGRITY_OUTLIER_HIGH_RATIO**2
                else Severity.MEDIUM
            ),
            confidence=(
                Confidence.MEDIUM if abs(worst) >= 2 * INTEGRITY_OUTLIER_Z else Confidence.LOW
            ),
            finding_type=FindingType.POTENTIAL_ANOMALY,
            action="Trace each value to its source document and confirm it was keyed correctly.",
        )
    ]


def _subtotal_rows(values: list[tuple[int, Decimal]]) -> set[int]:
    """Rows whose value is the sum of the two or more values straight above it: subtotals.

    A pivot or a grouped working carries its subtotals in the same column as the detail, and
    every one of them is an order of magnitude larger than a detail line without being an
    outlier of any kind.
    """
    cents = Decimal("0.01")
    seen: dict[Decimal, int] = {Decimal(0): 0}
    running = Decimal(0)
    found: set[int] = set()
    for index, (row, value) in enumerate(values, start=1):
        start = seen.get((running - value).quantize(cents))
        if start is not None and index - 1 - start >= 2 and value:
            found.add(row)
        running += value
        seen.setdefault(running.quantize(cents), index)
    return found


def _repeats(
    sheet: str, column: ColumnProfile, col: int, cells: list[tuple[int, Cell]]
) -> list[_Finding]:
    """Runs of one typed value down consecutive rows of a column that otherwise varies."""
    typed = [
        (row, cell.value)
        for row, cell in cells
        if cell.formula is None and isinstance(cell.value, Decimal) and cell.value != 0
    ]
    if len(typed) < INTEGRITY_MIN_STAT_ROWS:
        return []
    if len({value for _, value in typed}) / len(typed) < INTEGRITY_REPEAT_DISTINCT_SHARE:
        return []
    runs: list[list[int]] = []
    current = [typed[0][0]]
    for (row, value), (previous_row, previous) in zip(typed[1:], typed, strict=False):
        if value == previous and row == previous_row + 1:
            current.append(row)
            continue
        if len(current) >= INTEGRITY_REPEAT_RUN:
            runs.append(current)
        current = [row]
    if len(current) >= INTEGRITY_REPEAT_RUN:
        runs.append(current)
    if not runs:
        return []
    letter = column_letter(col)
    first = runs[0]
    return [
        _Finding(
            category=Category.REPEATED_VALUES,
            sheet=sheet,
            field=_one_line(column.header),
            cells=[(row, col) for run in runs for row in run],
            description=(
                f"{len(runs)} run(s) of one typed value repeated down consecutive rows, in a "
                "column whose values otherwise vary."
            ),
            expected="Values that vary row by row, as the rest of the column does",
            actual=f"The same value in {letter}{first[0]}:{letter}{first[-1]}",
            severity=Severity.LOW,
            confidence=Confidence.LOW,
            finding_type=FindingType.POTENTIAL_ANOMALY,
            action="Check the block against its source; a pasted block can carry one row's value.",
        )
    ]


def _formats(
    sheet: str, column: ColumnProfile, col: int, cells: list[tuple[int, Cell]]
) -> list[_Finding]:
    formats = Counter(
        cell.number_format
        for _, cell in cells
        if isinstance(cell.value, Decimal) and cell.number_format
    )
    if len(formats) < 2:
        return []
    usual, held = formats.most_common(1)[0]
    if held / sum(formats.values()) < INTEGRITY_FORMAT_SHARE:
        return []
    odd = [
        row
        for row, cell in cells
        if isinstance(cell.value, Decimal) and cell.number_format not in (usual, None)
    ]
    others = ", ".join(f"'{fmt}' ({n})" for fmt, n in formats.most_common()[1:4])
    return [
        _Finding(
            category=Category.FORMAT_INCONSISTENCY,
            sheet=sheet,
            field=_one_line(column.header),
            cells=[(row, col) for row in odd],
            description=f"{_cells(len(odd))} carry a different number format from the column.",
            expected=f"The format '{usual}', as {held} cells carry",
            actual=f"Other formats: {others}",
            impact="None on the figures; a differently formatted cell can mark a manual edit.",
            severity=Severity.LOW,
            confidence=Confidence.LOW,
            finding_type=FindingType.POTENTIAL_ANOMALY,
            action="Check whether these cells were edited by hand.",
        )
    ]


def _completeness(
    sheet: str,
    column: ColumnProfile,
    col: int,
    cells: list[tuple[int, Cell]],
    *,
    calculated: bool,
) -> list[_Finding]:
    """Blanks in a column that is otherwise complete, and repeats in an identifier column."""
    found: list[_Finding] = []
    populated = [(row, cell) for row, cell in cells if not cell.is_blank]
    blanks = [row for row, cell in cells if cell.is_blank]
    letter = column_letter(col)
    filled = len(populated) / len(cells)
    if not calculated and blanks and filled >= INTEGRITY_COMPLETENESS_SHARE:
        found.append(
            _Finding(
                category=Category.MISSING_VALUE,
                sheet=sheet,
                field=_one_line(column.header),
                cells=[(row, col) for row in blanks],
                description=(
                    f"{_cells(len(blanks))} are empty in a column filled on {filled:.1%} of "
                    "the records."
                ),
                expected="A value, as the other records carry",
                actual=f"{letter}{blanks[0]} is empty"
                + (f", and {len(blanks) - 1} more" if len(blanks) > 1 else ""),
                impact="A record missing this value may be misclassified or left out.",
                severity=Severity.LOW,
                confidence=Confidence.MEDIUM,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Complete the value from the source record, or confirm it does not apply.",
            )
        )

    identifier = column.column_type is ColumnType.TEXT or (
        column.column_type is ColumnType.NUMERIC and _is_code_column(cells)
    )
    if identifier and len(populated) >= INTEGRITY_MIN_STAT_ROWS:
        keys = [(row, _key(cell.value)) for row, cell in populated]
        counts = Counter(key for _, key in keys)
        if INTEGRITY_IDENTIFIER_SHARE <= len(counts) / len(keys) < 1:
            repeated = [row for row, key in keys if counts[key] > 1]
            found.append(
                _Finding(
                    category=Category.DUPLICATE_IDENTIFIER,
                    sheet=sheet,
                    field=_one_line(column.header),
                    cells=[(row, col) for row in repeated],
                    description=(
                        f"{sum(1 for n in counts.values() if n > 1)} value(s) appear more than "
                        f"once in a column that is otherwise unique across {len(keys)} rows."
                    ),
                    expected="Each value once, as the column identifies its rows",
                    actual=f"Repeated values in {_compress([(r, col) for r in repeated[:6]])} "
                    "(values not shown)",
                    impact="A repeated record may be counted twice in totals.",
                    severity=Severity.MEDIUM,
                    confidence=Confidence.MEDIUM,
                    finding_type=FindingType.POTENTIAL_ANOMALY,
                    action="Confirm whether each repeat is a separate record or a duplicate.",
                )
            )
    return found


def _duplicate_rows(sheet: Sheet, table: TableProfile, rows: list[int]) -> list[_Finding]:
    """Records identical in every column to an earlier record of the same table."""
    columns = [column_index(column.letter) for column in table.columns]
    if len(columns) < MIN_HEADER_COLUMNS:
        return []
    first_seen: dict[tuple[str, ...], int] = {}
    repeats: list[tuple[int, int]] = []
    for row in rows:
        signature = tuple(_key(sheet.cell(row, col).value) for col in columns)
        if signature in first_seen:
            repeats.append((row, first_seen[signature]))
        else:
            first_seen[signature] = row
    if not repeats:
        return []
    shown = ", ".join(f"row {row} (= row {first})" for row, first in repeats[:20])
    return [
        _Finding(
            category=Category.DUPLICATE_ROW,
            sheet=sheet.name,
            cells_text=shown + (f", and {len(repeats) - 20} more" if len(repeats) > 20 else ""),
            instances=len(repeats),
            field=f"Table under row {table.header_row}",
            description=f"{len(repeats)} row(s) repeat an earlier row in every column.",
            expected="Each record once",
            actual=f"Row {repeats[0][0]} repeats row {repeats[0][1]}",
            impact="A duplicated record is counted twice in every total over the table.",
            severity=Severity.MEDIUM,
            confidence=Confidence.MEDIUM,
            finding_type=FindingType.POTENTIAL_ANOMALY,
            action="Confirm whether the repeated rows are separate records; remove duplicates.",
        )
    ]


# ------------------------------------------------------------------------- whole sheets


def _sheet_findings(sheet: Sheet, tables: list[tuple[TableProfile, list[int]]]) -> list[_Finding]:
    """Error values, broken, external and circular references, and total ranges."""
    errors: dict[tuple[int, str], list[int]] = defaultdict(list)
    broken: dict[int, list[int]] = defaultdict(list)
    external: dict[int, list[int]] = defaultdict(list)
    circular: dict[int, list[int]] = defaultdict(list)
    found: list[_Finding] = []

    for (row, col), cell in sorted(sheet.cells.items(), key=lambda item: (item[0][1], item[0][0])):
        if isinstance(cell.value, str) and (code := cell.value.strip()) in EXCEL_ERROR_VALUES:
            errors[(col, code)].append(row)
        if not cell.formula:
            continue
        if "#REF!" in cell.formula.upper():
            broken[col].append(row)
        if _EXTERNAL.search(cell.formula):
            external[col].append(row)
        if _refers_to_itself(cell.formula, row, col, sheet.name):
            circular[col].append(row)
        elif _totals_column(cell.formula, sheet.name, col):
            found.extend(_total_range(sheet, row, col, cell.formula, tables))

    for (col, code), rows in errors.items():
        found.append(
            _Finding(
                category=Category.ERROR_VALUE,
                sheet=sheet.name,
                field=_header(tables, col, rows[0]),
                cells=[(row, col) for row in rows],
                description=f"{_cells(len(rows))} show the Excel error {code}.",
                expected="A value",
                actual=f"{code} in {column_letter(col)}{rows[0]}",
                impact="An error value cannot be added, so totals over it are wrong or fail.",
                severity=Severity.HIGH,
                confidence=Confidence.HIGH,
                finding_type=FindingType.CONFIRMED_ERROR,
                action="Trace the error to its cause (a missing lookup key, a deleted range) "
                "and correct it.",
            )
        )
    for col, rows in broken.items():
        found.append(
            _reference_finding(
                Category.BROKEN_REFERENCE,
                sheet,
                col,
                rows,
                tables,
                description="formulas refer to a deleted cell or range (#REF!).",
                expected="A formula whose references all resolve",
                severity=Severity.HIGH,
                finding_type=FindingType.CONFIRMED_ERROR,
                action="Rebuild the reference to the range the formula is meant to read.",
            )
        )
    for col, rows in external.items():
        found.append(
            _reference_finding(
                Category.EXTERNAL_LINK,
                sheet,
                col,
                rows,
                tables,
                description="formulas read from another workbook.",
                expected="A formula that reads only cells inside this workbook",
                severity=Severity.MEDIUM,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Confirm the linked workbook is the approved version, or paste values "
                "with a note of the source.",
            )
        )
    for col, rows in circular.items():
        found.append(
            _reference_finding(
                Category.CIRCULAR_REFERENCE,
                sheet,
                col,
                rows,
                tables,
                description="formulas include their own cell, a circular reference.",
                expected="A formula that reads cells other than its own",
                severity=Severity.HIGH,
                finding_type=FindingType.CONFIRMED_ERROR,
                action="Remove the cell from its own formula.",
            )
        )
    return found


def _reference_finding(
    category: IntegrityCategory,
    sheet: Sheet,
    col: int,
    rows: list[int],
    tables: list[tuple[TableProfile, list[int]]],
    *,
    description: str,
    expected: str,
    severity: Severity,
    finding_type: FindingType,
    action: str,
) -> _Finding:
    row = rows[0]
    return _Finding(
        category=category,
        sheet=sheet.name,
        field=_header(tables, col, row),
        cells=[(r, col) for r in rows],
        description=f"{len(rows)} {description}",
        expected=expected,
        actual=f"{sheet.cell(row, col).formula} (in {column_letter(col)}{row})",
        impact="Not quantified.",
        severity=severity,
        confidence=Confidence.HIGH,
        finding_type=finding_type,
        action=action,
    )


def _ranges(formula: str, sheet_name: str) -> list[tuple[int, int, int, int]]:
    """Every reference on this sheet, as (first row, first col, last row, last col)."""
    found = []
    for match in _REF.finditer(formula):
        quoted, bare, start_col, start_row, end_col, end_row = match.groups()
        named = quoted.replace("''", "'") if quoted else bare
        if named and named != sheet_name:
            continue
        rows = sorted((int(start_row), int(end_row or start_row)))
        cols = sorted((column_index(start_col), column_index(end_col or start_col)))
        found.append((rows[0], cols[0], rows[1], cols[1]))
    return found


def _refers_to_itself(formula: str, row: int, col: int, sheet_name: str) -> bool:
    return any(
        top <= row <= bottom and left <= col <= right
        for top, left, bottom, right in _ranges(formula, sheet_name)
    )


def _total_range(
    sheet: Sheet,
    row: int,
    col: int,
    formula: str,
    tables: list[tuple[TableProfile, list[int]]],
) -> list[_Finding]:
    """A SUM or SUBTOTAL down its own column that stops short of, or swallows, a total."""
    found: list[_Finding] = []
    letter = column_letter(col)
    subtotal = "SUBTOTAL" in formula.upper()
    for top, left, bottom, right in _ranges(formula, sheet.name):
        if left != right or left != col or top == bottom:
            continue
        omitted: list[int] = []
        above = top - 1
        while above >= 1 and above != row and _is_figure(sheet.cell(above, col), sheet.name, col):
            omitted.append(above)
            above -= 1
        below = bottom + 1
        while (
            below <= sheet.max_row
            and below != row
            and _is_figure(sheet.cell(below, col), sheet.name, col)
        ):
            omitted.append(below)
            below += 1
        if omitted:
            amount = _sum_values(sheet, col, omitted)
            low, high = min(top, *omitted), max(bottom, *omitted)
            found.append(
                _Finding(
                    category=Category.RANGE_OMITS_ROWS,
                    sheet=sheet.name,
                    field=_header(tables, col, top),
                    cells=[(r, col) for r in sorted(omitted)],
                    description=(
                        f"The total in {letter}{row} adds {letter}{top}:{letter}{bottom} and "
                        f"leaves out {_cells(len(omitted)).lower()} of figures next to it."
                    ),
                    expected=f"A range covering {letter}{low}:{letter}{high}",
                    actual=f"{formula} (in {letter}{row})",
                    impact=f"The rows left out hold {amount:,.2f}.",
                    impact_amount=amount,
                    severity=Severity.HIGH,
                    confidence=Confidence.MEDIUM,
                    finding_type=FindingType.PROBABLE_ERROR,
                    action="Extend the range to the whole block, or document the exclusion.",
                )
            )
        nested = [
            inner
            for inner in range(top, bottom + 1)
            if (inner_formula := sheet.cell(inner, col).formula)
            and _totals_column(inner_formula, sheet.name, col)
            and not (subtotal and "SUBTOTAL" in inner_formula.upper())
        ]
        if nested:
            amount = _sum_values(sheet, col, nested)
            found.append(
                _Finding(
                    category=Category.RANGE_DOUBLE_COUNTS,
                    sheet=sheet.name,
                    field=_header(tables, col, top),
                    cells=[(r, col) for r in nested],
                    description=(
                        f"The total in {letter}{row} includes {_cells(len(nested)).lower()} "
                        "that are themselves totals of the same column."
                    ),
                    expected="A total over the detail rows only",
                    actual=f"{formula} (in {letter}{row})",
                    impact=f"The included subtotals hold {amount:,.2f}, counted twice.",
                    impact_amount=amount,
                    severity=Severity.HIGH,
                    confidence=Confidence.MEDIUM,
                    finding_type=FindingType.PROBABLE_ERROR,
                    action="Exclude the subtotal rows from the range, or use SUBTOTAL throughout.",
                )
            )
    return found


def _is_figure(cell: Cell, sheet_name: str, col: int) -> bool:
    """A number in a column that is not itself a total of that column."""
    if not isinstance(cell.value, Decimal):
        return False
    return not (cell.formula and _totals_column(cell.formula, sheet_name, col))


def _totals_column(formula: str, sheet_name: str, col: int) -> bool:
    """A SUM or SUBTOTAL down this column - not a row total across other columns."""
    return bool(_TOTAL_FUNCTION.search(formula)) and any(
        left == right == col and top < bottom
        for top, left, bottom, right in _ranges(formula, sheet_name)
    )


# ------------------------------------------------------------------------------ package


def _package_facts(
    content: bytes,
    data: WorkbookData,
    records: dict[str, list[tuple[TableProfile, list[int]]]],
) -> _PackageFacts:
    """Hidden sheets, rows and columns, merges, calculation mode, names and links."""
    facts = _PackageFacts()
    if data.workbook_format is WorkbookFormat.XLSB:
        facts.limitations.append(
            "Hidden rows and columns, merged cells, named ranges, the calculation setting and "
            "workbook links were not read: the binary (.xlsb) format does not expose them here."
        )
        return facts
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            package = Package(archive)
            book_part = next(
                (r.target for r in package.rels("").values() if r.kind == "officeDocument"),
                "xl/workbook.xml",
            )
            rels = package.rels(book_part)
            book = package.xml(book_part)
            _book_facts(facts, book, package)
            for node in every(book, "sheet"):
                name = node.get("name", "")
                relationship = rels.get(attr(node, "id"))
                if relationship is None or relationship.target not in package.names:
                    continue
                _sheet_part_facts(facts, name, package.read(relationship.target), records)
            facts.read = True
    except (ValueError, KeyError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        logger.warning("integrity review could not read the package: %s", type(exc).__name__)
        facts.limitations.append(
            "Part of the workbook package could not be read, so hidden content, links and "
            "settings may be incomplete."
        )
    return facts


def _book_facts(facts: _PackageFacts, book: ElementTree.Element, package: Package) -> None:
    for node in every(book, "sheet"):
        state = node.get("state", "")
        if state in ("hidden", "veryHidden"):
            facts.findings.append(_hidden_sheet(node.get("name", ""), very=state == "veryHidden"))
    if any(node.get("calcMode") == "manual" for node in every(book, "calcPr")):
        facts.findings.append(
            _Finding(
                category=Category.MANUAL_CALCULATION,
                sheet="Workbook",
                cells_text="Workbook settings",
                description="The workbook is set to calculate manually.",
                expected="Automatic calculation",
                actual="Calculation mode: manual",
                impact="Values saved under manual calculation may not reflect the formulas.",
                severity=Severity.MEDIUM,
                confidence=Confidence.HIGH,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Recalculate (F9) and save; check whether any figure moves.",
            )
        )
    broken = [
        node.get("name", "")
        for node in every(book, "definedName")
        if "#REF!" in (node.text or "").upper()
    ]
    if broken:
        facts.findings.append(
            _Finding(
                category=Category.BROKEN_NAME,
                sheet="Workbook",
                cells_text=", ".join(broken),
                instances=len(broken),
                description=f"{len(broken)} named range(s) point at a deleted range (#REF!).",
                expected="Named ranges that resolve",
                actual="Refers to #REF!",
                impact="None unless a formula uses one; any that does shows #REF! itself.",
                severity=Severity.MEDIUM,
                confidence=Confidence.HIGH,
                finding_type=FindingType.CONFIRMED_ERROR,
                action="Delete or repoint the broken names; check formulas that use them.",
            )
        )
    links = sorted(n for n in package.names if re.fullmatch(r"xl/externalLinks/[^/]+\.xml", n))
    if links:
        facts.findings.append(
            _Finding(
                category=Category.EXTERNAL_LINK,
                sheet="Workbook",
                cells_text="Workbook links",
                instances=len(links),
                description=f"The workbook keeps links to {len(links)} other workbook(s).",
                expected="A self-contained workbook, or links to approved sources",
                actual=f"{len(links)} external link part(s)",
                impact="Linked values can change, or go stale, outside this file.",
                severity=Severity.MEDIUM,
                confidence=Confidence.HIGH,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Confirm each linked source; break links that are no longer needed.",
            )
        )
    if any(name.endswith("vbaProject.bin") for name in package.names):
        facts.limitations.append("The workbook contains macros (VBA), which were not inspected.")


def _sheet_part_facts(
    facts: _PackageFacts,
    name: str,
    data: bytes,
    records: dict[str, list[tuple[TableProfile, list[int]]]],
) -> None:
    """One worksheet part, streamed: hidden rows and columns, merges, protection."""
    hidden_rows: list[int] = []
    hidden_cols: list[tuple[int, int]] = []
    merges: list[str] = []
    protected = False
    conditional = validations = 0
    for _, node in ElementTree.iterparse(io.BytesIO(safe_xml(data)), events=("end",)):  # noqa: S314
        tag = local(node.tag)
        if tag in ("c", "v", "f", "is"):
            node.clear()
        elif tag == "row":
            if node.get("hidden") in _TRUE and node.get("r", "").isdigit():
                hidden_rows.append(int(node.get("r", "0")))
            node.clear()
        elif tag == "col" and node.get("hidden") in _TRUE:
            hidden_cols.append((int(node.get("min", "1")), int(node.get("max", "1"))))
        elif tag == "mergeCell":
            merges.append(node.get("ref", ""))
        elif tag == "sheetProtection":
            protected = node.get("sheet") in _TRUE
        elif tag == "conditionalFormatting":
            conditional += 1
        elif tag == "dataValidation":
            validations += 1

    notes = facts.notes[name]
    notes.append("protected" if protected else "not protected")
    if conditional:
        notes.append(f"{conditional} conditional format rule(s)")
    if validations:
        notes.append(f"{validations} data validation rule(s)")

    if hidden_rows or hidden_cols:
        parts = []
        if hidden_rows:
            parts.append("rows " + _runs(hidden_rows))
        if hidden_cols:
            parts.append(
                "columns "
                + ", ".join(
                    column_letter(a) if a == b else f"{column_letter(a)}:{column_letter(b)}"
                    for a, b in hidden_cols
                )
            )
        count = len(hidden_rows) + sum(b - a + 1 for a, b in hidden_cols)
        facts.findings.append(
            _Finding(
                category=Category.HIDDEN_ROWS_COLUMNS,
                sheet=name,
                cells_text="; ".join(parts),
                instances=count,
                description=f"{count} row(s) or column(s) are hidden on this sheet.",
                expected="Every row and column visible, or a note of why some are hidden",
                actual="Hidden: " + "; ".join(parts),
                impact="Hidden rows still count in SUM; hidden data is easy to overlook.",
                severity=Severity.LOW,
                confidence=Confidence.HIGH,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Unhide and review the hidden rows and columns.",
            )
        )

    spans = [(min(rows), max(rows)) for _, rows in records.get(name, []) if rows]
    inside = [ref for ref in merges if _merge_inside(ref, spans)]
    if inside:
        facts.findings.append(
            _Finding(
                category=Category.MERGED_CELLS,
                sheet=name,
                cells_text=", ".join(inside[:20]) + (" ..." if len(inside) > 20 else ""),
                instances=len(inside),
                description=f"{len(inside)} merged range(s) sit inside a data table.",
                expected="One value per cell in a data table",
                actual=f"Merged: {inside[0]}",
                impact="Merged cells hide all but one value and break sorting and filtering.",
                severity=Severity.LOW,
                confidence=Confidence.MEDIUM,
                finding_type=FindingType.POTENTIAL_ANOMALY,
                action="Unmerge the cells and fill each row with its own value.",
            )
        )


def _merge_inside(ref: str, spans: list[tuple[int, int]]) -> bool:
    rows = [int(m.group(2)) for m in re.finditer(r"([A-Z]{1,3})(\d+)", ref)]
    return bool(rows) and any(low <= rows[0] <= high for low, high in spans)


def _hidden_sheet(name: str, *, very: bool) -> _Finding:
    return _Finding(
        category=Category.HIDDEN_SHEET,
        sheet=name,
        cells_text="Whole sheet",
        description="This sheet is very hidden: it does not appear in Excel's Unhide list."
        if very
        else "This sheet is hidden.",
        expected="Visible sheets, or a note of why one is hidden",
        actual="Very hidden" if very else "Hidden",
        impact="Its formulas and data still feed the workbook; they are easy to overlook.",
        severity=Severity.MEDIUM if very else Severity.LOW,
        confidence=Confidence.HIGH,
        finding_type=FindingType.POTENTIAL_ANOMALY,
        action="Unhide the sheet and confirm what it holds and why it is hidden.",
    )


# ------------------------------------------------------------------------ reconciliation


def _reconciliations(
    split: SplitSummary | None, recalculation: EntryRecalculation | None
) -> tuple[list[ReconciliationLine], list[_Finding]]:
    """The reconciliations the review already performed, carried rather than recomputed."""
    lines: list[ReconciliationLine] = []
    found: list[_Finding] = []
    if recalculation is not None:
        booked = recalculation.booked
        lines.append(
            ReconciliationLine(
                source="Entry rebuilt from its inputs",
                sheet=booked.sheet,
                label="Amount posted, against the amount rebuilt",
                stated=booked.total,
                recomputed=recalculation.recomputed_total,
                difference=recalculation.difference,
                agrees=recalculation.within_tolerance,
            )
        )
        if recalculation.within_tolerance is False and recalculation.difference is not None:
            difference = recalculation.difference
            found.append(
                _Finding(
                    category=Category.RECONCILIATION_DIFFERENCE,
                    sheet=booked.sheet or "Posting",
                    cells_text="Entry total",
                    field="Posted amount",
                    description="The amount posted does not agree with the amount rebuilt from "
                    "the working, beyond the tolerance.",
                    expected=f"{recalculation.recomputed_total:,.2f} (rebuilt from the inputs)",
                    actual=f"{booked.total:,.2f} posted"
                    if booked.total is not None
                    else "Posted amount not read",
                    impact=f"A difference of {difference:,.2f}.",
                    impact_amount=abs(difference),
                    severity=Severity.CRITICAL,
                    confidence=Confidence.HIGH,
                    finding_type=FindingType.CONFIRMED_ERROR,
                    action="Resolve the difference before the entry is relied on; see the "
                    "entry recalculation for the rows behind it.",
                )
            )
    if split is not None:
        for tie in split.tie_outs:
            lines.append(
                ReconciliationLine(
                    source="Control total above the working",
                    sheet=split.basis.sheet,
                    cell=tie.cell,
                    label=tie.label,
                    stated=tie.stated,
                    recomputed=tie.recomputed,
                    difference=tie.variance,
                    agrees=tie.within_tolerance,
                )
            )
            if tie.within_tolerance is False and tie.variance is not None:
                found.append(
                    _Finding(
                        category=Category.RECONCILIATION_DIFFERENCE,
                        sheet=split.basis.sheet,
                        cells_text=tie.cell,
                        field=tie.label,
                        description="A control total stated above the working does not agree "
                        "with the rows beneath it.",
                        expected=f"{tie.recomputed:,.2f} (the rows re-added)",
                        actual=f"{tie.stated:,.2f} stated in {tie.cell}"
                        if tie.stated is not None
                        else tie.cell,
                        impact=f"A difference of {tie.variance:,.2f}.",
                        impact_amount=abs(tie.variance),
                        severity=Severity.HIGH,
                        confidence=Confidence.HIGH,
                        finding_type=FindingType.CONFIRMED_ERROR,
                        action="Correct the control total or find the rows it does not cover.",
                    )
                )
            if tie.stated_is_formula is False:
                found.append(
                    _Finding(
                        category=Category.HARDCODED_TOTAL,
                        sheet=split.basis.sheet,
                        cells_text=tie.cell,
                        field=tie.label,
                        description="A control total above the working is typed, not calculated.",
                        expected="A formula over the rows it totals",
                        actual=f"Typed value in {tie.cell}",
                        impact="A typed total does not move when the rows change.",
                        severity=Severity.MEDIUM,
                        confidence=Confidence.HIGH,
                        finding_type=FindingType.POTENTIAL_ANOMALY,
                        action="Replace the typed total with a formula over its rows.",
                    )
                )
    return lines, found


# ----------------------------------------------------------------------------- assembly

_TITLES: dict[IntegrityTheme, str] = {
    IntegrityTheme.FORMULAS: "Formula inconsistencies and missing calculations",
    IntegrityTheme.HARDCODED: "Hardcoded values and potential manual overrides",
    IntegrityTheme.NUMERICAL: "Unusual numerical patterns and outliers",
    IntegrityTheme.COMPLETENESS: "Data completeness and integrity issues",
    IntegrityTheme.RECONCILIATION: "Reconciliation differences",
    IntegrityTheme.STRUCTURE: "Structural and metadata characteristics",
}

_IMPLICATIONS: dict[IntegrityTheme, str] = {
    IntegrityTheme.FORMULAS: "A calculation that differs from its neighbours, is missing or "
    "returns an error can change the figures the entry is built from with no visible sign.",
    IntegrityTheme.HARDCODED: "A typed value does not follow its inputs, so a figure can stop "
    "matching its own calculation without anyone noticing.",
    IntegrityTheme.NUMERICAL: "Values far outside their peers may be keying errors or genuine "
    "exceptions; either way they need a reason on file.",
    IntegrityTheme.COMPLETENESS: "Missing, duplicated or mistyped records can drop out of "
    "totals or be counted twice.",
    IntegrityTheme.RECONCILIATION: "Totals the workbook states do not agree with the detail "
    "behind them.",
    IntegrityTheme.STRUCTURE: "Hidden content, links to other files and calculation settings "
    "make the workbook harder to verify and can hide stale or excluded data.",
}

LABELS: dict[IntegrityCategory, str] = {
    Category.FORMULA_DEVIATION: "formulas that differ from their column's pattern",
    Category.MISSING_FORMULA: "blank cells in calculated columns",
    Category.ERROR_VALUE: "cells showing an Excel error",
    Category.BROKEN_REFERENCE: "formulas with a broken reference",
    Category.CIRCULAR_REFERENCE: "formulas that include their own cell",
    Category.RANGE_OMITS_ROWS: "rows left out of a total's range",
    Category.RANGE_DOUBLE_COUNTS: "subtotals counted inside another total",
    Category.HARDCODED_OVERRIDE: "typed values in calculated columns",
    Category.HARDCODED_ZERO: "typed zeros in calculated columns",
    Category.HARDCODED_TOTAL: "control totals typed rather than calculated",
    Category.REPEATED_VALUES: "repeated typed values (possible copy-paste)",
    Category.OUTLIER: "values far outside their column's range",
    Category.RATE_DEVIATION: "values that differ from a column's standard rate",
    Category.UNEXPECTED_NEGATIVE: "negative values in otherwise positive columns",
    Category.MISSING_VALUE: "blanks in otherwise complete columns",
    Category.NUMBER_AS_TEXT: "numbers stored as text",
    Category.TEXT_IN_NUMERIC: "text in numeric columns",
    Category.DUPLICATE_ROW: "duplicated rows",
    Category.DUPLICATE_IDENTIFIER: "repeated values in identifier columns",
    Category.RECONCILIATION_DIFFERENCE: "totals that disagree with their detail",
    Category.HIDDEN_SHEET: "hidden sheets",
    Category.HIDDEN_ROWS_COLUMNS: "hidden rows or columns",
    Category.MERGED_CELLS: "merged ranges inside data tables",
    Category.EXTERNAL_LINK: "links to other workbooks",
    Category.MANUAL_CALCULATION: "manual calculation setting",
    Category.BROKEN_NAME: "named ranges pointing at #REF!",
    Category.FORMAT_INCONSISTENCY: "cells formatted differently from their column",
}

_CONFIDENCE_RANK = {Confidence.HIGH: 3, Confidence.MEDIUM: 2, Confidence.LOW: 1}
_TYPE_RANK = {
    FindingType.CONFIRMED_ERROR: 3,
    FindingType.PROBABLE_ERROR: 2,
    FindingType.POTENTIAL_ANOMALY: 1,
}

_NO_FORMULAS = (
    "This is a binary (.xlsb) workbook, which exposes values but no formulas: formula "
    "consistency, typed overrides, total ranges and references could not be tested."
)
_LIMITATIONS = (
    "Formulas are inspected as written and compared with their neighbours; the workbook is "
    "not recalculated, so values are taken as Excel last saved them.",
    "Macros, Power Query, pivot caches and data models are not inspected; fonts, fills and "
    "borders are not compared.",
    "Only a formula that includes its own cell is detected as circular; longer chains are "
    "not traced.",
    "Outlier and pattern thresholds are statistical: a flagged value may be legitimate, and "
    "an unflagged one may still be wrong.",
    "Business rules are tested by the scored checks in this report; this review does not "
    "invent them, and relationships between sheets are not assumed beyond the "
    "reconciliations carried from the review.",
)


def _assemble(
    findings: list[_Finding],
    *,
    reconciliation: list[ReconciliationLine],
    sheets: list[SheetCoverage],
    tests: list[TestCoverage],
    limitations: list[str],
    formulas_inspected: bool,
) -> IntegrityReview:
    by_theme: dict[IntegrityTheme, list[_Finding]] = defaultdict(list)
    for finding in findings:
        by_theme[THEME_OF[finding.category]].append(finding)
    order = list(IntegrityTheme)
    themes = sorted(
        by_theme,
        key=lambda theme: (-max(f.severity.rank for f in by_theme[theme]), order.index(theme)),
    )

    observations: list[IntegrityObservation] = []
    exceptions: list[IntegrityException] = []
    for number, theme in enumerate(themes, start=1):
        items = sorted(by_theme[theme], key=_worst_first)
        rows = [_exception(item, number, theme) for item in items]
        observations.append(
            IntegrityObservation(
                number=number,
                theme=theme,
                title=_TITLES[theme],
                description=_describe(rows),
                instances=sum(row.instances for row in rows),
                exceptions=len(rows),
                sheets=tuple(dict.fromkeys(row.sheet for row in rows)),
                implication=_IMPLICATIONS[theme],
                severity=max((row.severity for row in rows), key=lambda s: s.rank),
            )
        )
        exceptions.extend(rows)

    return IntegrityReview(
        observations=tuple(observations),
        exceptions=tuple(exceptions),
        reconciliation=tuple(reconciliation),
        sheets=tuple(sheets),
        tests=tuple(tests),
        assessment=_assess(observations, exceptions, reconciliation, limitations),
        formulas_inspected=formulas_inspected,
    )


def _worst_first(finding: _Finding) -> tuple[int, int, int, int]:
    return (
        -finding.severity.rank,
        -_TYPE_RANK[finding.finding_type],
        -_CONFIDENCE_RANK[finding.confidence],
        -finding.count,
    )


def _exception(finding: _Finding, number: int, theme: IntegrityTheme) -> IntegrityException:
    return IntegrityException(
        observation_no=number,
        theme=theme,
        category=finding.category,
        sheet=finding.sheet,
        cells=finding.cells_text or _compress(finding.cells),
        instances=finding.count,
        field=finding.field,
        description=finding.description,
        expected=finding.expected,
        actual=finding.actual,
        impact=finding.impact,
        impact_amount=finding.impact_amount,
        severity=finding.severity,
        confidence=finding.confidence,
        finding_type=finding.finding_type,
        action=finding.action,
    )


def _describe(rows: list[IntegrityException]) -> str:
    """One sentence per observation, from the counts: what, how many, where."""
    by_category: Counter[IntegrityCategory] = Counter()
    for row in rows:
        by_category[row.category] += row.instances
    parts = [f"{LABELS[category]} ({count})" for category, count in by_category.most_common(4)]
    rest = len(by_category) - len(parts)
    sheets = list(dict.fromkeys(row.sheet for row in rows))
    where = ", ".join(sheets[:3]) + (f" and {len(sheets) - 3} more" if len(sheets) > 3 else "")
    return (
        f"{_sentence('; '.join(parts))}{f'; and {rest} other kind(s)' if rest else ''}. "
        f"Found on {where}."
    )


def _assess(
    observations: list[IntegrityObservation],
    exceptions: list[IntegrityException],
    reconciliation: list[ReconciliationLine],
    limitations: list[str],
) -> IntegrityAssessment:
    by_severity = Counter(row.severity for row in exceptions)
    by_type = Counter(row.finding_type for row in exceptions)
    per_sheet: Counter[str] = Counter()
    for row in exceptions:
        per_sheet[row.sheet] += row.instances

    def line(row: IntegrityException) -> str:
        field = f" ({row.field})" if row.field else ""
        return f"{_where(row.sheet, row.cells)}{field}: {row.description}"

    def of(theme: IntegrityTheme) -> list[IntegrityException]:
        return [row for row in exceptions if row.theme is theme]

    differences = [line(row) for row in of(IntegrityTheme.RECONCILIATION)]
    if not differences:
        differences = [
            "Every reconciliation carried from the review agreed."
            if reconciliation
            else "No reconciliation was available to carry for this workbook."
        ]
    systematic = [
        f"{row.instances} cells: {LABELS[row.category]} on {row.sheet}"
        + (f" ({row.field})" if row.field else "")
        for row in sorted(exceptions, key=lambda r: -r.instances)
        if row.instances >= INTEGRITY_SYSTEMATIC_CELLS
    ]
    isolated = sum(1 for row in exceptions if row.instances < INTEGRITY_SYSTEMATIC_CELLS)
    if isolated:
        systematic.append(
            f"{isolated} other exception(s) are isolated (fewer than "
            f"{INTEGRITY_SYSTEMATIC_CELLS} cells each)."
        )

    actions: list[str] = []
    for row in sorted(exceptions, key=_exception_rank):
        text = f"{_where(row.sheet, row.cells)}: {row.action}"
        if row.action and text not in actions:
            actions.append(text)
        if len(actions) == INTEGRITY_TOP_ITEMS:
            break

    return IntegrityAssessment(
        observations=len(observations),
        exceptions=len(exceptions),
        instances=sum(row.instances for row in exceptions),
        by_severity={severity: by_severity.get(severity, 0) for severity in Severity},
        by_finding_type={kind: by_type.get(kind, 0) for kind in FindingType},
        top_sheets=tuple(f"{sheet}: {count} cell(s)" for sheet, count in per_sheet.most_common(3)),
        formula_inconsistencies=tuple(
            line(row) for row in of(IntegrityTheme.FORMULAS)[:INTEGRITY_TOP_ITEMS]
        ),
        hardcoded_overrides=tuple(
            line(row) for row in of(IntegrityTheme.HARDCODED)[:INTEGRITY_TOP_ITEMS]
        ),
        reconciliation_differences=tuple(differences),
        systematic=tuple(systematic),
        conclusion=_conclusion(by_severity, by_type, len(exceptions)),
        priority_actions=tuple(actions),
        limitations=tuple(limitations),
    )


def _exception_rank(row: IntegrityException) -> tuple[int, int, int]:
    return (-row.severity.rank, -_TYPE_RANK[row.finding_type], -row.instances)


def _conclusion(by_severity: Counter[Severity], by_type: Counter[FindingType], total: int) -> str:
    """Evidence-based wording, chosen by what was found and how sure the review is."""
    if not total:
        return (
            "No anomalies were detected by the tests that ran. That is not a statement that "
            "the workbook is free of error: see the limitations."
        )
    confirmed = by_type.get(FindingType.CONFIRMED_ERROR, 0)
    probable = by_type.get(FindingType.PROBABLE_ERROR, 0)
    if by_severity.get(Severity.CRITICAL):
        opening = (
            "The workbook shows a material integrity concern: a reconciliation fails beyond "
            "its tolerance."
        )
    elif by_severity.get(Severity.HIGH):
        opening = (
            "The workbook shows significant integrity concerns that need validation before "
            "its figures are relied on."
        )
    else:
        opening = (
            "No high-severity issue was found; the exceptions below are inconsistencies and "
            "unusual patterns that need a preparer's explanation."
        )
    parts = [
        f"{count} {label}"
        for count, label in (
            (confirmed, "confirmed error(s)"),
            (probable, "probable error(s)"),
            (total - confirmed - probable, "potential anomalies that may be legitimate"),
        )
        if count
    ]
    listed = ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]
    return f"{opening} {total} exception(s): {listed}."


# ------------------------------------------------------------------------------ coverage


def _sheet_coverage(
    data: WorkbookData,
    records: dict[str, list[tuple[TableProfile, list[int]]]],
    package: _PackageFacts,
) -> list[SheetCoverage]:
    return [
        SheetCoverage(
            sheet=sheet.name,
            hidden=sheet.hidden,
            rows=sheet.max_row,
            columns=sheet.max_column,
            formula_cells=sum(1 for cell in sheet.cells.values() if cell.formula)
            if data.formulas_available
            else None,
            tables=len(records.get(sheet.name, [])),
            record_rows=sum(len(rows) for _, rows in records.get(sheet.name, [])),
            notes=tuple(package.notes.get(sheet.name, ())),
        )
        for sheet in data.sheets
    ]


def _test_coverage(
    data: WorkbookData, package: _PackageFacts, reconciliation: list[ReconciliationLine]
) -> list[TestCoverage]:
    formulas = data.formulas_available
    no_formulas = "Not run: the format exposes no formulas."
    return [
        TestCoverage(
            test="Formula consistency down each column (relative-reference comparison)",
            ran=formulas,
            note="" if formulas else no_formulas,
        ),
        TestCoverage(
            test="Typed values and zeros in calculated columns; blanks among formulas",
            ran=formulas,
            note="" if formulas else no_formulas,
        ),
        TestCoverage(
            test="SUM and SUBTOTAL ranges that omit adjacent rows or include other totals",
            ran=formulas,
            note="" if formulas else no_formulas,
        ),
        TestCoverage(
            test="Broken (#REF!), external and circular references",
            ran=formulas,
            note="" if formulas else no_formulas,
        ),
        TestCoverage(test="Excel error values in any cell", ran=True),
        TestCoverage(
            test="Outliers, standard-rate deviations and unexpected negatives",
            ran=True,
            note="Per numeric column with at least "
            f"{INTEGRITY_MIN_STAT_ROWS} values; code columns are excluded.",
        ),
        TestCoverage(test="Repeated typed values (possible copy-paste)", ran=True),
        TestCoverage(
            test="Missing values, numbers stored as text, duplicate rows and identifiers",
            ran=True,
        ),
        TestCoverage(
            test="Number format consistency",
            ran=any(cell.number_format for s in data.sheets for cell in s.cells.values()),
        ),
        TestCoverage(test="Hidden sheets", ran=True),
        TestCoverage(
            test="Hidden rows and columns, merged cells, calculation mode, named ranges, links",
            ran=package.read,
            note="" if package.read else "Not read for this file; see the limitations.",
        ),
        TestCoverage(
            test="Reconciliations, carried from the category split and entry recalculation",
            ran=bool(reconciliation),
            note="" if reconciliation else "None was produced for this workbook.",
        ),
        TestCoverage(
            test="Business-rule logic",
            ran=False,
            note="Tested by the scored checks in this report, not re-derived here.",
        ),
    ]


# ---------------------------------------------------------------------------- helpers


def _is_code_column(cells: list[tuple[int, Cell]]) -> bool:
    """Whole numbers on the default format: account codes, ids, years - not quantities."""
    numbers = [cell for _, cell in cells if isinstance(cell.value, Decimal)]
    return bool(numbers) and all(
        cell.value == cell.value.to_integral_value()
        and cell.number_format in (None, GENERAL_NUMBER_FORMAT)
        for cell in numbers
        if isinstance(cell.value, Decimal)
    )


def _as_number(text: str) -> Decimal | None:
    if not _NUMBER_TEXT.match(text):
        return None
    cleaned = text.replace(",", "").replace(" ", "").replace("'", "").rstrip("%")
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    cleaned = cleaned.strip("()")
    try:
        number = Decimal(cleaned)
    except InvalidOperation:
        return None
    return -number if negative else number


def _key(value: object) -> str:
    if isinstance(value, Decimal):
        return str(value.normalize())
    if isinstance(value, str):
        return value.strip().casefold()
    return "" if value is None else str(value)


def _sum_values(sheet: Sheet, col: int, rows: list[int]) -> Decimal:
    return sum(
        (v for row in rows if isinstance(v := sheet.cell(row, col).value, Decimal)), Decimal(0)
    )


def _header(tables: list[tuple[TableProfile, list[int]]], col: int, row: int) -> str:
    """The header of the table a cell sits in, if it sits in one."""
    letter = column_letter(col)
    for table, _ in tables:
        if table.header_row <= row <= table.last_row:
            return next((_one_line(c.header) for c in table.columns if c.letter == letter), "")
    return ""


def _one_line(text: str) -> str:
    """A header as written can hold line breaks ('Total Provision\\nCP'); quoted, it is one line."""
    return " ".join(text.split())


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _where(sheet: str, cells: str) -> str:
    """'GPAY!AL9' for a cell reference, 'Workbook (Workbook settings)' for anything else."""
    first = _first(cells)
    return f"{sheet}!{first}" if re.match(r"[A-Z]{1,3}\d", first) else f"{sheet} ({first})"


def _cells(count: int) -> str:
    return f"{count} cell" if count == 1 else f"{count} cells"


def _runs(rows: list[int]) -> str:
    """[12, 13, 14, 20] -> '12-14, 20'."""
    ordered = sorted(set(rows))
    parts: list[str] = []
    start = previous = ordered[0]
    for row in [*ordered[1:], None]:
        if row is not None and row == previous + 1:
            previous = row
            continue
        parts.append(str(start) if start == previous else f"{start}-{previous}")
        if row is not None:
            start = previous = row
    return ", ".join(parts)


def _compress(cells: list[tuple[int, int]]) -> str:
    """Cells as a reviewer types them, consecutive rows of a column run together."""
    by_column: dict[int, list[int]] = defaultdict(list)
    for row, col in cells:
        by_column[col].append(row)
    parts: list[str] = []
    for col in sorted(by_column):
        letter = column_letter(col)
        for run in _runs(by_column[col]).split(", "):
            start, _, end = run.partition("-")
            parts.append(f"{letter}{start}:{letter}{end}" if end else f"{letter}{start}")
    return ", ".join(parts)


def _first(cells: str) -> str:
    return cells.split(", ", 1)[0] if cells else ""
