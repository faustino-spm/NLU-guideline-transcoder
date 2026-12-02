"""Map generated Phoenix rule CSVs to the Phoenix rule API schema."""

from __future__ import annotations

import csv
import io
import math
from typing import Any


RULE_CSV_COLUMNS_V1: tuple[str, ...] = (
    "Rule Name",
    "Placement Name",
    "Passing Score",
    "Speaker",
    "Component",
    "Component Score",
    "Component Condition ID",
    "Checklist Name",
    "Intent",
    "Special Condition",
    "Passing Component Remarks",
    "Failing Component Remarks",
    "Failing Intent Remarks",
    "Fail Recommendation",
)

RULE_CSV_COLUMNS_V2: tuple[str, ...] = (
    "Rule Name",
    "Placement Name",
    "Passing Score",
    "Speaker",
    "Component",
    "Component Score",
    "Component Condition ID",
    "Checklist Name",
    "Intent",
    "Intent Definition",
    "Special Condition",
    "Passing Component Remarks",
    "Failing Component Remarks",
    "Failing Intent Remarks",
    "Fail Recommendation",
)

# The v2 prompt adds context for the LLM, but Phoenix AI 3's current Rules
# schema has no corresponding database field. It is intentionally ignored.
_SOURCE_TO_PHOENIX: dict[str, str] = {
    "Rule Name": "rule_name",
    "Placement Name": "placement_name",
    "Passing Score": "passing_score",
    "Speaker": "speaker",
    "Component": "component",
    "Component Score": "component_score",
    "Component Condition ID": "component_condition_id",
    "Checklist Name": "checklist_name",
    "Intent": "intent",
    "Special Condition": "special_condition",
    "Passing Component Remarks": "passing_component_remarks",
    "Failing Component Remarks": "failing_component_remarks",
    "Failing Intent Remarks": "failing_intent_remarks",
    "Fail Recommendation": "fail_recommendation",
}

_REQUIRED_TEXT_FIELDS = {
    "Rule Name",
    "Placement Name",
    "Speaker",
    "Component",
    "Checklist Name",
    "Intent",
}
_OPTIONAL_TEXT_FIELDS = {
    "Special Condition",
    "Passing Component Remarks",
    "Failing Component Remarks",
    "Failing Intent Remarks",
    "Fail Recommendation",
}


class RuleMappingError(ValueError):
    """A generated CSV cannot be represented as Phoenix rule records."""


def _row_error(row_number: int, message: str) -> RuleMappingError:
    return RuleMappingError(f"CSV row {row_number}: {message}")


def _text(value: str, *, row_number: int, column: str, required: bool) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        if required:
            raise _row_error(row_number, f"{column} is required")
        return None
    return cleaned


def _number(value: str, *, row_number: int, column: str, integer: bool) -> int | float | None:
    cleaned = value.strip()
    if not cleaned:
        if integer:
            raise _row_error(row_number, f"{column} is required")
        return None
    try:
        parsed = float(cleaned)
    except ValueError as exc:
        raise _row_error(row_number, f"{column} must be numeric") from exc
    if not math.isfinite(parsed):
        raise _row_error(row_number, f"{column} must be finite")
    if integer:
        if not parsed.is_integer():
            raise _row_error(row_number, f"{column} must be an integer")
        return int(parsed)
    return parsed


def _header(row: list[str]) -> tuple[str, ...]:
    normalized = list(row)
    if normalized:
        normalized[0] = normalized[0].lstrip("\ufeff")
    return tuple(normalized)


def csv_to_rules(csv_text: str) -> list[dict[str, Any]]:
    """Convert one v1 or v2 transcoder CSV into Phoenix API records.

    The returned dictionaries contain every field required by ``RulesBase``.
    Empty optional cells become ``None`` and the v2 ``Intent Definition``
    context column is ignored because the current Phoenix model has no field
    for it.
    """
    rows = list(csv.reader(io.StringIO(csv_text)))
    if not rows:
        raise RuleMappingError("CSV is empty")
    header = _header(rows[0])
    if header not in (RULE_CSV_COLUMNS_V1, RULE_CSV_COLUMNS_V2):
        expected = " or ".join(", ".join(columns) for columns in (RULE_CSV_COLUMNS_V1, RULE_CSV_COLUMNS_V2))
        raise RuleMappingError(f"CSV header does not match the supported Phoenix schemas; expected {expected}")

    rules: list[dict[str, Any]] = []
    for row_number, values in enumerate(rows[1:], start=2):
        if not values or not any(value.strip() for value in values):
            continue
        if len(values) != len(header):
            raise _row_error(row_number, f"expected {len(header)} columns, got {len(values)}")
        source = dict(zip(header, values))
        rule: dict[str, Any] = {"entity": None}
        for column, field in _SOURCE_TO_PHOENIX.items():
            if column in _REQUIRED_TEXT_FIELDS:
                rule[field] = _text(source[column], row_number=row_number, column=column, required=True)
            elif column in _OPTIONAL_TEXT_FIELDS:
                rule[field] = _text(source[column], row_number=row_number, column=column, required=False)
            elif column == "Component Condition ID":
                rule[field] = _number(source[column], row_number=row_number, column=column, integer=True)
            elif column in ("Passing Score", "Component Score"):
                rule[field] = _number(source[column], row_number=row_number, column=column, integer=False)
        rules.append(rule)

    if not rules:
        raise RuleMappingError("CSV contains no data rows")
    return rules


def csv_slices_to_rules(slices: list[Any]) -> list[dict[str, Any]]:
    """Map sliced CSV objects and verify each slice contains its named rule."""
    rules: list[dict[str, Any]] = []
    for csv_slice in slices:
        mapped = csv_to_rules(csv_slice.csv_text)
        mismatched = [rule for rule in mapped if rule["rule_name"] != csv_slice.rule_name]
        if mismatched:
            raise RuleMappingError(
                f"CSV slice {csv_slice.file_name} contains a rule other than {csv_slice.rule_name!r}"
            )
        rules.extend(mapped)
    if not rules:
        raise RuleMappingError("no rule slices to ingest")
    return rules

