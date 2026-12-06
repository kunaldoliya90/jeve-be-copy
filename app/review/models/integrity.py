"""The workbook integrity review: what a forensic read of the whole file found.

Written once with the review and served with it, like the other two work papers. It is
deterministic - formulas are inspected and values compared, never recalculated by Excel and
never read by a model - and it is unscored: a reviewer reads it beside the score, it does
not move it.

Exceptions are consolidated per column and kind, so a pattern repeated on 137 rows is one
exception listing all 137 cells rather than 137 lines nobody reads. Cells are references
only; a text value from the workbook is never copied into a finding.
"""

from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class IntegrityTheme(StrEnum):
    """The executive observations, in the order they are listed at equal severity."""

    FORMULAS = "formulas"
    HARDCODED = "hardcoded"
    NUMERICAL = "numerical"
    COMPLETENESS = "completeness"
    RECONCILIATION = "reconciliation"
    STRUCTURE = "structure"


class IntegrityCategory(StrEnum):
    """What one exception is. Each belongs to exactly one theme (see THEME_OF)."""

    FORMULA_DEVIATION = "formula_deviation"
    MISSING_FORMULA = "missing_formula"
    ERROR_VALUE = "error_value"
    BROKEN_REFERENCE = "broken_reference"
    CIRCULAR_REFERENCE = "circular_reference"
    RANGE_OMITS_ROWS = "range_omits_rows"
    RANGE_DOUBLE_COUNTS = "range_double_counts"
    HARDCODED_OVERRIDE = "hardcoded_override"
    HARDCODED_ZERO = "hardcoded_zero"
    HARDCODED_TOTAL = "hardcoded_total"
    REPEATED_VALUES = "repeated_values"
    OUTLIER = "outlier"
    RATE_DEVIATION = "rate_deviation"
    UNEXPECTED_NEGATIVE = "unexpected_negative"
    MISSING_VALUE = "missing_value"
    NUMBER_AS_TEXT = "number_as_text"
    TEXT_IN_NUMERIC = "text_in_numeric"
    DUPLICATE_ROW = "duplicate_row"
    DUPLICATE_IDENTIFIER = "duplicate_identifier"
    RECONCILIATION_DIFFERENCE = "reconciliation_difference"
    HIDDEN_SHEET = "hidden_sheet"
    HIDDEN_ROWS_COLUMNS = "hidden_rows_columns"
    MERGED_CELLS = "merged_cells"
    EXTERNAL_LINK = "external_link"
    MANUAL_CALCULATION = "manual_calculation"
    BROKEN_NAME = "broken_name"
    FORMAT_INCONSISTENCY = "format_inconsistency"


THEME_OF: dict[IntegrityCategory, IntegrityTheme] = {
    IntegrityCategory.FORMULA_DEVIATION: IntegrityTheme.FORMULAS,
    IntegrityCategory.MISSING_FORMULA: IntegrityTheme.FORMULAS,
    IntegrityCategory.ERROR_VALUE: IntegrityTheme.FORMULAS,
    IntegrityCategory.BROKEN_REFERENCE: IntegrityTheme.FORMULAS,
    IntegrityCategory.CIRCULAR_REFERENCE: IntegrityTheme.FORMULAS,
    IntegrityCategory.RANGE_OMITS_ROWS: IntegrityTheme.FORMULAS,
    IntegrityCategory.RANGE_DOUBLE_COUNTS: IntegrityTheme.FORMULAS,
    IntegrityCategory.HARDCODED_OVERRIDE: IntegrityTheme.HARDCODED,
    IntegrityCategory.HARDCODED_ZERO: IntegrityTheme.HARDCODED,
    IntegrityCategory.HARDCODED_TOTAL: IntegrityTheme.HARDCODED,
    IntegrityCategory.REPEATED_VALUES: IntegrityTheme.HARDCODED,
    IntegrityCategory.OUTLIER: IntegrityTheme.NUMERICAL,
    IntegrityCategory.RATE_DEVIATION: IntegrityTheme.NUMERICAL,
    IntegrityCategory.UNEXPECTED_NEGATIVE: IntegrityTheme.NUMERICAL,
    IntegrityCategory.MISSING_VALUE: IntegrityTheme.COMPLETENESS,
    IntegrityCategory.NUMBER_AS_TEXT: IntegrityTheme.COMPLETENESS,
    IntegrityCategory.TEXT_IN_NUMERIC: IntegrityTheme.COMPLETENESS,
    IntegrityCategory.DUPLICATE_ROW: IntegrityTheme.COMPLETENESS,
    IntegrityCategory.DUPLICATE_IDENTIFIER: IntegrityTheme.COMPLETENESS,
    IntegrityCategory.RECONCILIATION_DIFFERENCE: IntegrityTheme.RECONCILIATION,
    IntegrityCategory.HIDDEN_SHEET: IntegrityTheme.STRUCTURE,
    IntegrityCategory.HIDDEN_ROWS_COLUMNS: IntegrityTheme.STRUCTURE,
    IntegrityCategory.MERGED_CELLS: IntegrityTheme.STRUCTURE,
    IntegrityCategory.EXTERNAL_LINK: IntegrityTheme.STRUCTURE,
    IntegrityCategory.MANUAL_CALCULATION: IntegrityTheme.STRUCTURE,
    IntegrityCategory.BROKEN_NAME: IntegrityTheme.STRUCTURE,
    IntegrityCategory.FORMAT_INCONSISTENCY: IntegrityTheme.STRUCTURE,
}


class Severity(StrEnum):
    """Potential impact, not how unusual the item looks."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @property
    def rank(self) -> int:
        """Higher is worse. Declaration order is not relied on."""
        return {"critical": 4, "high": 3, "medium": 2, "low": 1}[self.value]


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class FindingType(StrEnum):
    """How sure the review is that something is wrong, as opposed to merely unusual."""

    CONFIRMED_ERROR = "confirmed_error"
    PROBABLE_ERROR = "probable_error"
    POTENTIAL_ANOMALY = "potential_anomaly"


class IntegrityException(BaseModel):
    """One consolidated exception: one kind of problem in one column (or one sheet)."""

    model_config = ConfigDict(frozen=True)

    observation_no: int = Field(..., ge=1, description="The executive observation it supports")
    theme: IntegrityTheme
    category: IntegrityCategory
    sheet: str = Field(..., min_length=1)
    cells: str = Field(
        default="", description='Every affected cell, runs compressed: "AL9:AL20, AL31"'
    )
    instances: int = Field(default=1, ge=1, description="Cells (or items) affected")
    field: str = Field(default="", description="The column header as written, where there is one")
    description: str
    expected: str = Field(default="", description="The pattern or logic expected, if determinable")
    actual: str = Field(default="", description="What the workbook holds: a formula or a number")
    impact: str = Field(default="")
    impact_amount: Decimal | None = Field(
        default=None, description="The money involved, where it can be quantified"
    )
    severity: Severity
    confidence: Confidence
    finding_type: FindingType
    action: str = Field(default="", description="The validation or correction recommended")


class IntegrityObservation(BaseModel):
    """One executive observation: a theme, consolidated."""

    model_config = ConfigDict(frozen=True)

    number: int = Field(..., ge=1)
    theme: IntegrityTheme
    title: str
    description: str
    instances: int = Field(..., ge=1, description="Cells affected across its exceptions")
    exceptions: int = Field(..., ge=1, description="Annexure rows behind it")
    sheets: tuple[str, ...] = Field(default=())
    implication: str
    severity: Severity


class ReconciliationLine(BaseModel):
    """A reconciliation another part of the review already performed, carried here.

    Never recomputed: the figures are the ones the category split and the entry
    recalculation reached, so this annexure cannot disagree with the sections above it.
    """

    model_config = ConfigDict(frozen=True)

    source: str = Field(..., description="Which part of the review performed it")
    sheet: str = Field(default="")
    cell: str = Field(default="")
    label: str = Field(default="")
    stated: Decimal | None = Field(default=None)
    recomputed: Decimal | None = Field(default=None)
    difference: Decimal | None = Field(default=None)
    agrees: bool | None = Field(default=None, description="None when nothing could be compared")


class SheetCoverage(BaseModel):
    """What was reviewed on one sheet. Hidden sheets are reviewed, never skipped."""

    model_config = ConfigDict(frozen=True)

    sheet: str
    hidden: bool = False
    rows: int = Field(default=0, ge=0)
    columns: int = Field(default=0, ge=0)
    formula_cells: int | None = Field(
        default=None, description="None on a format that carries no formulas, not zero"
    )
    tables: int = Field(default=0, ge=0, description="Data tables found and tested")
    record_rows: int = Field(default=0, ge=0, description="Populated rows tested in them")
    notes: tuple[str, ...] = Field(default=())


class TestCoverage(BaseModel):
    """One test the review runs, and whether it ran on this file."""

    model_config = ConfigDict(frozen=True)

    test: str
    ran: bool
    note: str = ""


class IntegrityAssessment(BaseModel):
    """Part 3: the counts, the patterns and the conclusion, all written by code."""

    model_config = ConfigDict(frozen=True)

    observations: int = Field(default=0, ge=0)
    exceptions: int = Field(default=0, ge=0)
    instances: int = Field(default=0, ge=0)
    by_severity: dict[Severity, int] = Field(default_factory=dict)
    by_finding_type: dict[FindingType, int] = Field(default_factory=dict)
    top_sheets: tuple[str, ...] = Field(default=())
    formula_inconsistencies: tuple[str, ...] = Field(default=())
    hardcoded_overrides: tuple[str, ...] = Field(default=())
    reconciliation_differences: tuple[str, ...] = Field(default=())
    systematic: tuple[str, ...] = Field(default=())
    conclusion: str = ""
    priority_actions: tuple[str, ...] = Field(default=())
    limitations: tuple[str, ...] = Field(default=())


class IntegrityReview(BaseModel):
    """The whole review: executive summary, annexure, reconciliations, coverage, assessment."""

    model_config = ConfigDict(frozen=True)

    observations: tuple[IntegrityObservation, ...] = Field(default=())
    exceptions: tuple[IntegrityException, ...] = Field(default=())
    reconciliation: tuple[ReconciliationLine, ...] = Field(default=())
    sheets: tuple[SheetCoverage, ...] = Field(default=())
    tests: tuple[TestCoverage, ...] = Field(default=())
    assessment: IntegrityAssessment = Field(default_factory=IntegrityAssessment)
    formulas_inspected: bool = Field(
        default=True, description="False on .xlsb, which exposes no formulas to read"
    )
