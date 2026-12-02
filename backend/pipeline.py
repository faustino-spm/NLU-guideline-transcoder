"""Find the ticked rows of the Base grid and process them.

CLI:
    python -m backend.pipeline --dry-run     # list the rows that would be processed, change nothing
    python -m backend.pipeline --run         # process the ticked rows and attach CSVs in Lark

Row lifecycle: ticked -> Queued (box unticked, so a second run cannot pick it up)
-> Integrated with the CSV(s) attached in the "Output CSV for NLU" column, or Failed on any error.
A failed row does not stop the others.

All state lives in the grid, and nothing is kept on the machine that runs this, so it also works
on a host where each request may run on a different instance.
"""

from __future__ import annotations

import argparse
import csv
import inspect
import io
import logging
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from .lark_base import (
    FIELD_ATTACHMENT,
    FIELD_DATE,
    FIELD_NLU_INGESTION,
    FIELD_OUTPUT,
    FIELD_PROCESS,
    FIELD_STATUS,
    FIELD_SUBCAMPAIGN,
    BaseClient,
    ConfigError,
    LarkApiError,
    client_from_env,
    field_text,
    ms_to_date,
)
from .llm import LLM, StubLLM, llm_from_env
from .nlu_rules import RULE_CSV_COLUMNS_V2, csv_slices_to_rules, csv_to_rules
from .phoenix_client import PhoenixClient
from .prompts import (
    DEFAULT_PROMPT_IDS,
    PROMPTS,
    PromptSpec,
    active_schema,
    compose_chained_prompt,
    compose_prompt,
    resolve_prompts,
    should_chain,
)

log = logging.getLogger("pipeline")

STATUS_NOT_PROCESSED = "Not Processed"
STATUS_QUEUED = "Queued"
STATUS_INTEGRATED = "Integrated"
STATUS_FAILED = "Failed"


@dataclass(frozen=True)
class Attachment:
    file_token: str
    name: str
    size: int
    mime_type: str


@dataclass(frozen=True)
class Row:
    record_id: str
    date: date | None
    sub_campaign: str
    attachments: tuple[Attachment, ...]
    outputs: tuple[Attachment, ...]
    process: bool
    status: str
    nlu_ingestion: str


def parse_attachments(value: Any) -> tuple[Attachment, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        Attachment(
            file_token=str(item["file_token"]),
            name=str(item.get("name") or item["file_token"]),
            size=int(item.get("size") or 0),
            mime_type=str(item.get("type") or ""),
        )
        for item in value
        if isinstance(item, dict) and item.get("file_token")
    )


def parse_row(record: dict[str, Any]) -> Row:
    fields = record.get("fields") or {}
    raw_date = fields.get(FIELD_DATE)
    return Row(
        record_id=str(record["record_id"]),
        date=ms_to_date(raw_date) if isinstance(raw_date, (int, float)) else None,
        sub_campaign=field_text(fields.get(FIELD_SUBCAMPAIGN)),
        attachments=parse_attachments(fields.get(FIELD_ATTACHMENT)),
        outputs=parse_attachments(fields.get(FIELD_OUTPUT)),
        process=fields.get(FIELD_PROCESS) is True,
        status=field_text(fields.get(FIELD_STATUS)),
        nlu_ingestion=field_text(fields.get(FIELD_NLU_INGESTION)),
    )


def all_rows(client: BaseClient) -> list[Row]:
    return [parse_row(record) for record in client.list_records()]


def ticked_rows(client: BaseClient) -> list[Row]:
    """Rows whose "Process Row?" box is ticked. Filtered here, not through the API."""
    return [row for row in all_rows(client) if row.process]


# -- processing --------------------------------------------------------------


@dataclass(frozen=True)
class CsvSlice:
    rule_name: str
    file_name: str
    csv_text: str


@dataclass
class RowResult:
    record_id: str
    status: str  # STATUS_INTEGRATED or STATUS_FAILED
    detail: str = ""
    file_name: str | None = None  # combined CSV filename (or single uploaded filename)
    csv_text: str | None = None
    date: date | None = None
    sub_campaign: str = ""
    prompt_ids: tuple[str, ...] = DEFAULT_PROMPT_IDS
    slices: list[CsvSlice] = field(default_factory=list)
    ingestion: str = ""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class RunReport:
    started_at: str = field(default_factory=_now)
    finished_at: str | None = None
    results: list[RowResult] = field(default_factory=list)
    remaining: int = 0  # rows still ticked at the end: not reached in time, or could not be claimed


def safe_name(name: str) -> str:
    """A file name that is safe on Windows and cannot escape its folder (names are user-supplied)."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name.replace("\\", "/")).name).strip(" .")
    return cleaned or "file"


def csv_file_name(row: Row, suffix: str = "") -> str:
    base = f"{row.date.isoformat() if row.date else 'no-date'}_{safe_name(row.record_id)}"
    if suffix:
        return f"{base}_{safe_name(suffix)}.csv"
    return f"{base}.csv"


def _write_csv(header: list[str], data_rows: list[list[str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(data_rows)
    return buf.getvalue()


def merge_csvs(csv_texts: Sequence[str]) -> str:
    """Concatenate multiple CSVs that share the same header into one RFC-4180 CSV."""
    header: list[str] | None = None
    merged_rows: list[list[str]] = []
    for text in csv_texts:
        parsed = [r for r in csv.reader(io.StringIO(text)) if r]
        if len(parsed) < 2:
            raise ValueError("cannot merge CSV with no data rows")
        if header is None:
            header = parsed[0]
        elif parsed[0] != header:
            raise ValueError("CSV headers do not match across chained calls")
        merged_rows.extend(parsed[1:])
    if header is None:
        raise ValueError("no CSVs to merge")
    return _write_csv(header, merged_rows)


def slice_csv_by_rule_name(row: Row, csv_text: str) -> list[CsvSlice]:
    """Split a Phoenix AI 3 rule CSV into one CsvSlice per distinct `Rule Name` (column 1).

    Returns an empty list when the CSV does not have a `Rule Name` first column (e.g., StubLLM).
    """
    parsed = [r for r in csv.reader(io.StringIO(csv_text)) if r]
    if len(parsed) < 2 or not parsed[0] or parsed[0][0].strip().lower() != "rule name":
        return []
    header = parsed[0]
    grouped: dict[str, list[list[str]]] = {}
    for data_row in parsed[1:]:
        rule_name = data_row[0].strip() if data_row else ""
        if not rule_name:
            continue
        grouped.setdefault(rule_name, []).append(data_row)
    return [
        CsvSlice(
            rule_name=rule_name,
            file_name=csv_file_name(row, rule_name),
            csv_text=_write_csv(header, group_rows),
        )
        for rule_name, group_rows in grouped.items()
    ]


def _call_llm(llm: LLM, row_date: date | None, sub_campaign: str, files: list[Path], prompt_text: str) -> str:
    params = inspect.signature(llm.generate_csv).parameters
    accepts_prompt = "prompt_text" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if accepts_prompt:
        return llm.generate_csv(row_date, sub_campaign, files, prompt_text=prompt_text)
    return llm.generate_csv(row_date, sub_campaign, files)


def download_attachments(client: BaseClient, row: Row, folder: Path) -> list[Path]:
    """Download a row's attachments into `folder`. File names are prefixed with their position."""
    files: list[Path] = []
    for index, attachment in enumerate(row.attachments, start=1):
        dest = folder / f"{index}_{safe_name(attachment.name)}"
        files.append(client.download_media(attachment.file_token, dest))
    return files


RULE_CSV_COLUMNS: tuple[str, ...] = (
    "Rule Name", "Placement Name", "Passing Score", "Speaker", "Component", "Component Score",
    "Component Condition ID", "Checklist Name", "Intent", "Special Condition",
    "Passing Component Remarks", "Failing Component Remarks", "Failing Intent Remarks",
    "Fail Recommendation",
)
RPC_SUFFIX = "_RIGHT_PARTY_CONTACT"
PTP_SUFFIX = "_PTP"


class BaselineError(ValueError):
    """A stored baseline exists but cannot safely be used."""


def sub_campaign_slug(value: str) -> str:
    """Convert the grid's sub-campaign label to the slug used in rule names."""
    return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").upper()


def _active_rule_columns() -> tuple[str, ...]:
    return RULE_CSV_COLUMNS_V2 if active_schema() == "v2" else RULE_CSV_COLUMNS


def validate_rule_csv(csv_text: str, row: Row, specs: Sequence[PromptSpec]) -> None:
    """Validate a generated CSV before it can be uploaded or ingested."""
    try:
        parsed = [values for values in csv.reader(io.StringIO(csv_text), strict=True) if values]
    except csv.Error as exc:
        raise ValueError(f"generated CSV is not valid CSV: {exc}") from exc

    expected_header = _active_rule_columns()
    if not parsed or tuple(parsed[0]) != expected_header:
        raise ValueError(
            f"generated CSV header does not match the active {active_schema()} rule schema"
        )
    if len(parsed) < 2:
        raise ValueError("generated rule CSV contains no data rows")

    # This validates row widths, required fields, numeric fields, and finite values.
    csv_to_rules(csv_text)

    slug = sub_campaign_slug(row.sub_campaign)
    if not slug:
        raise ValueError("row has no sub-campaign slug for rule validation")
    allowed = {f"{slug}_{suffix}" for spec in specs for suffix in spec.rule_suffixes}
    actual = {values[0].strip() for values in parsed[1:] if values and values[0].strip()}
    if actual != allowed:
        unexpected = sorted(actual - allowed)
        missing = sorted(allowed - actual)
        details = []
        if unexpected:
            details.append(f"unexpected rule name(s): {', '.join(unexpected)}")
        if missing:
            details.append(f"missing rule name(s): {', '.join(missing)}")
        raise ValueError("generated CSV disposition mismatch: " + "; ".join(details))


def find_baseline_outputs(row: Row) -> tuple[Attachment, Attachment] | None:
    """The row's stored RIGHT_PARTY_CONTACT and PTP CSVs in "Output CSV for NLU", if both exist.

    Matched by file name suffix, so `_PTP_FOLLOW_UP.csv` or `_PTP_REMINDER.csv` never count as PTP.
    When a suffix appears more than once, the last attachment wins.
    """
    rpc = ptp = None
    for item in row.outputs:
        lowered = item.name.lower()
        if lowered.endswith(f"{RPC_SUFFIX.lower()}.csv"):
            rpc = item
        elif lowered.endswith(f"{PTP_SUFFIX.lower()}.csv"):
            ptp = item
    return (rpc, ptp) if rpc and ptp else None


def _check_baseline_part(text: str, suffix: str) -> list[list[str]]:
    parsed = [r for r in csv.reader(io.StringIO(text)) if r]
    supported_headers = (RULE_CSV_COLUMNS, RULE_CSV_COLUMNS_V2)
    if len(parsed) < 2 or tuple(c.strip() for c in parsed[0]) not in supported_headers:
        raise ValueError(f"stored {suffix.lstrip('_')} CSV is not a supported rule CSV")
    header_length = len(parsed[0])
    for data_row in parsed[1:]:
        if len(data_row) != header_length or not data_row[0].strip().endswith(suffix):
            raise ValueError(f"stored {suffix.lstrip('_')} CSV has a malformed row")
    return parsed


def load_baseline(client: BaseClient, row: Row, folder: Path) -> tuple[str | None, str]:
    """Download and check the row's stored RPC + PTP CSVs.

    A missing pair is allowed to use ungrounded generation. Once a pair is present,
    every read and validation error is fatal so a transient failure cannot silently
    change the generation mode.
    """
    found = find_baseline_outputs(row)
    if found is None:
        return None, "no stored RPC + PTP CSV"

    texts = []
    for suffix, item in zip((RPC_SUFFIX, PTP_SUFFIX), found):
        path = client.download_media(item.file_token, folder / f"baseline_{safe_name(item.name)}")
        text = path.read_bytes().decode("utf-8-sig")
        _check_baseline_part(text, suffix)
        texts.append(text)

    rpc_rules = {r[0].strip() for r in csv.reader(io.StringIO(texts[0])) if r}
    ptp_rules = {r[0].strip() for r in csv.reader(io.StringIO(texts[1])) if r}
    rpc_prefixes = {name[: -len(RPC_SUFFIX)] for name in rpc_rules if name.endswith(RPC_SUFFIX)}
    ptp_prefixes = {name[: -len(PTP_SUFFIX)] for name in ptp_rules if name.endswith(PTP_SUFFIX)}
    if rpc_prefixes != ptp_prefixes:
        raise BaselineError("stored RPC and PTP CSVs use different sub-campaign slugs")
    expected_slug = sub_campaign_slug(row.sub_campaign)
    if expected_slug and rpc_prefixes != {expected_slug}:
        raise BaselineError(
            f"stored RPC and PTP CSVs do not belong to sub-campaign {expected_slug}"
        )
    return merge_csvs(texts), "stored RPC + PTP baseline"


def drop_baseline_rules(csv_text: str) -> str:
    """Remove RPC/PTP rows the model re-emitted, so the stored baseline is never overwritten."""
    parsed = [r for r in csv.reader(io.StringIO(csv_text)) if r]
    if len(parsed) < 2 or not parsed[0] or parsed[0][0].strip().lower() != "rule name":
        return csv_text
    kept = [
        r for r in parsed[1:]
        if not (r and (r[0].strip().endswith(RPC_SUFFIX) or r[0].strip().endswith(PTP_SUFFIX)))
    ]
    if not kept:
        raise ValueError("the LLM returned only RPC/PTP rows, none for the requested dispositions")
    return _write_csv(parsed[0], kept)


def _fail(client: BaseClient, row: Row, exc: Exception,
          prompt_ids: tuple[str, ...] = DEFAULT_PROMPT_IDS) -> RowResult:
    detail = f"{type(exc).__name__}: {exc}"
    log.warning("row %s failed: %s", row.record_id, detail)
    try:
        client.update_record(row.record_id, {FIELD_STATUS: STATUS_FAILED})
    except Exception as status_exc:  # the grid could not be updated either
        detail += f" (and could not set Status=Failed: {status_exc})"
    return RowResult(
        row.record_id,
        STATUS_FAILED,
        detail,
        date=row.date,
        sub_campaign=row.sub_campaign,
        prompt_ids=prompt_ids,
    )


def _replaced_suffixes(specs: Sequence[PromptSpec], slices: Sequence[CsvSlice]) -> tuple[str, ...]:
    """Rule-name suffixes whose attachments are superseded by this run's sliced outputs."""
    if not slices:
        return ()
    suffixes = {suffix for spec in specs for suffix in spec.rule_suffixes}
    suffixes.update(s.rule_name for s in slices)
    return tuple(suffixes)


def _should_replace_output(
    existing: Attachment,
    new_names: set[str],
    replaced_suffixes: tuple[str, ...],
) -> bool:
    if existing.name in new_names:
        return True
    lowered = existing.name.lower()
    return any(lowered.endswith(f"_{suffix.lower()}.csv") for suffix in replaced_suffixes)


def _merge_output_attachments(
    existing_outputs: Sequence[Attachment],
    new_uploads: Sequence[tuple[str, str]],
    replaced_suffixes: tuple[str, ...],
) -> list[dict[str, str]]:
    """Preserve untouched attachments in `Output CSV for NLU` while replacing superseded ones."""
    new_names = {fname for fname, _ in new_uploads}
    kept = [
        {"file_token": item.file_token}
        for item in existing_outputs
        if not _should_replace_output(item, new_names, replaced_suffixes)
    ]
    added = [{"file_token": token} for _, token in new_uploads]
    return kept + added


def _ingestion_status(
    phoenix: PhoenixClient | None,
    slices: list[CsvSlice],
) -> str:
    """Map and, when configured, ingest this run's complete rule slices."""
    if phoenix is None:
        return "Not configured"
    if not slices:
        return "Skipped: no rule slices"
    try:
        rules = csv_slices_to_rules(slices)
        response = phoenix.replace_rules(rules)
        groups = response.get("replaced") if isinstance(response, dict) else None
        group_count = len(groups) if isinstance(groups, list) else len({
            (rule["rule_name"], rule["placement_name"]) for rule in rules
        })
        return f"Ingested {len(rules)} rule row(s) across {group_count} rule(s)"
    except Exception as exc:
        return f"Failed: {type(exc).__name__}: {exc}"


def _process_row(
    client: BaseClient,
    llm: LLM,
    row: Row,
    selected_prompts: tuple[PromptSpec, ...] | None = None,
    phoenix: PhoenixClient | None = None,
    strict_rule_output: bool = True,
) -> RowResult:
    """Download, run the LLM, attach the CSV(s) and mark the row Integrated. Any error marks it Failed.

    Re-running replaces only the matching disposition/filename attachments in `Output CSV for NLU`,
    keeping attachments from other dispositions intact. A failed re-run leaves all previous CSVs in
    place and sets Status to Failed.
    """
    specs = selected_prompts if selected_prompts is not None else resolve_prompts(None)
    prompt_ids = tuple(spec.id for spec in specs)
    try:
        if not row.attachments:
            raise ValueError("row has no attachment")
        with tempfile.TemporaryDirectory(prefix="lark-row-") as tmp:
            files = download_attachments(client, row, Path(tmp))
            if should_chain(specs):
                rpc_ptp_spec = next(spec for spec in specs if spec.id == "rpc_ptp")
                non_rpc_specs = tuple(spec for spec in specs if spec.id != "rpc_ptp")
                baseline_prompt = compose_prompt((rpc_ptp_spec,), row.date, row.sub_campaign)
                baseline_csv = _call_llm(llm, row.date, row.sub_campaign, files, baseline_prompt)
                if not baseline_csv.strip():
                    raise ValueError("the LLM returned an empty CSV")
                chained_prompt = compose_chained_prompt(non_rpc_specs, baseline_csv, row.date, row.sub_campaign)
                derived_csv = _call_llm(llm, row.date, row.sub_campaign, [], chained_prompt)
                if not derived_csv.strip():
                    raise ValueError("the LLM returned an empty CSV")
                csv_text = merge_csvs((baseline_csv, derived_csv))
                detail = f"{len(files)} file(s) read (chained 2 calls)"
            elif not any(spec.id == "rpc_ptp" for spec in specs):
                baseline_csv, note = load_baseline(client, row, Path(tmp) / "baseline")
                if baseline_csv is not None:
                    prompt_text = compose_chained_prompt(
                        specs, baseline_csv, row.date, row.sub_campaign, with_attachments=True,
                    )
                else:
                    prompt_text = compose_prompt(specs, row.date, row.sub_campaign)
                csv_text = _call_llm(llm, row.date, row.sub_campaign, files, prompt_text)
                if not csv_text.strip():
                    raise ValueError("the LLM returned an empty CSV")
                if baseline_csv is not None:
                    csv_text = drop_baseline_rules(csv_text)
                    detail = f"{len(files)} file(s) read Â· grounded on {note}"
                else:
                    detail = f"{len(files)} file(s) read Â· ungrounded ({note}; select RPC + PTP to ground it)"
            else:
                prompt_text = compose_prompt(specs, row.date, row.sub_campaign)
                csv_text = _call_llm(llm, row.date, row.sub_campaign, files, prompt_text)
                if not csv_text.strip():
                    raise ValueError("the LLM returned an empty CSV")
                detail = f"{len(files)} file(s) read"
        slices = slice_csv_by_rule_name(row, csv_text)
        if strict_rule_output:
            validate_rule_csv(csv_text, row, specs)
        if slices:
            detail = f"{detail} Â· {len(slices)} disposition(s)"
        name = csv_file_name(row)
        to_upload = [(s.file_name, s.csv_text) for s in slices] if slices else [(name, csv_text)]
        uploaded = [
            (fname, client.upload_media(fname, text.encode("utf-8")))
            for fname, text in to_upload
        ]
        merged_outputs = _merge_output_attachments(
            row.outputs,
            uploaded,
            _replaced_suffixes(specs, slices),
        )
        client.update_record(row.record_id, {
            FIELD_STATUS: STATUS_INTEGRATED,
            FIELD_OUTPUT: merged_outputs,
        })
        ingestion = _ingestion_status(phoenix, slices)
        if phoenix is not None:
            try:
                client.update_record(row.record_id, {
                    FIELD_NLU_INGESTION: f"{datetime.now().isoformat(timespec='seconds')} â€” {ingestion}",
                })
            except Exception as ingestion_update_exc:
                ingestion += f" (could not update grid: {ingestion_update_exc})"
        detail = f"{detail}; NLU: {ingestion}"
        return RowResult(
            row.record_id,
            STATUS_INTEGRATED,
            detail,
            name,
            csv_text,
            row.date,
            row.sub_campaign,
            prompt_ids=prompt_ids,
            slices=slices,
            ingestion=ingestion,
        )
    except Exception as exc:  # one bad row must not stop the others
        return _fail(client, row, exc, prompt_ids=prompt_ids)


def run_ticked_rows(
    client: BaseClient,
    llm: LLM,
    budget_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    selected_prompts: tuple[PromptSpec, ...] | None = None,
    phoenix: PhoenixClient | None = None,
    strict_rule_output: bool = True,
) -> Iterator[RowResult]:
    """Process ticked rows one at a time, yielding each row's result as soon as it is done.

    The grid is read again before every row, so a row another run already claimed is not taken
    twice and a newly ticked row is picked up. A row is claimed (Queued, box unticked) just before
    it is processed. Once `budget_seconds` have passed no new row is started; rows not reached stay
    ticked for the next run. A row already started is not interrupted, so keep the budget well
    below the host's time limit.
    """
    specs = selected_prompts if selected_prompts is not None else resolve_prompts(None)
    prompt_ids = tuple(spec.id for spec in specs)
    deadline = None if budget_seconds is None else clock() + budget_seconds
    seen: set[str] = set()
    while deadline is None or clock() < deadline:
        row = next((r for r in ticked_rows(client) if r.record_id not in seen), None)
        if row is None:
            return
        seen.add(row.record_id)
        try:
            client.update_record(row.record_id, {FIELD_STATUS: STATUS_QUEUED, FIELD_PROCESS: False})
        except Exception as exc:  # the row stays ticked and is picked up by the next run
            yield RowResult(
                row.record_id,
                STATUS_FAILED,
                f"could not claim row: {exc}",
                date=row.date,
                sub_campaign=row.sub_campaign,
                prompt_ids=prompt_ids,
            )
            continue
        yield _process_row(
            client,
            llm,
            row,
            selected_prompts=specs,
            phoenix=phoenix,
            strict_rule_output=strict_rule_output,
        )


def process_ticked_rows(
    client: BaseClient,
    llm: LLM,
    budget_seconds: float | None = None,
    report: RunReport | None = None,
    selected_prompts: tuple[PromptSpec, ...] | None = None,
    phoenix: PhoenixClient | None = None,
    strict_rule_output: bool = True,
) -> RunReport:
    """Run `run_ticked_rows` to the end and collect the results. Pass a `report` to fill your own."""
    report = report if report is not None else RunReport()
    try:
        for result in run_ticked_rows(
            client,
            llm,
            budget_seconds,
            selected_prompts=selected_prompts,
            phoenix=phoenix,
            strict_rule_output=strict_rule_output,
        ):
            report.results.append(result)
        report.remaining = len(ticked_rows(client))
    finally:
        report.finished_at = _now()
    return report


# -- CLI ---------------------------------------------------------------------


def describe(row: Row) -> str:
    files = ", ".join(f"{a.name} ({a.size} bytes)" for a in row.attachments) or "no attachment"
    return (f"{row.record_id}  {row.date.isoformat() if row.date else '-'}  "
            f"{row.sub_campaign or '-'}  [{row.status or 'no status'}]  {files}")


def cmd_dry_run(client: BaseClient) -> int:
    rows = ticked_rows(client)
    print(f"{len(rows)} row(s) would be processed.")
    for row in rows:
        print("  " + describe(row))
    return 0


def cmd_list_prompts() -> int:
    print("Available disposition prompt blocks:")
    for spec in PROMPTS:
        print(f"  {spec.id:<20} {spec.label} â€” {spec.description}")
    return 0


def cmd_run(
    client: BaseClient,
    llm: LLM,
    output_dir: Path | None = None,
    selected_prompts: tuple[PromptSpec, ...] | None = None,
    phoenix: PhoenixClient | None = None,
    strict_rule_output: bool = True,
) -> int:
    report = process_ticked_rows(
        client,
        llm,
        selected_prompts=selected_prompts,
        phoenix=phoenix,
        strict_rule_output=strict_rule_output,
    )
    failed = [r for r in report.results if r.status == STATUS_FAILED]
    print(f"Processed {len(report.results)} row(s): "
          f"{len(report.results) - len(failed)} {STATUS_INTEGRATED}, {len(failed)} {STATUS_FAILED}.")
    for result in report.results:
        where = ""
        if result.status == STATUS_INTEGRATED and result.file_name and result.csv_text is not None:
            uploaded = [s.file_name for s in result.slices] if result.slices else [result.file_name]
            where = "  -> " + ", ".join(uploaded)
            if output_dir is not None:
                output_dir.mkdir(parents=True, exist_ok=True)
                saved_paths: list[str] = []
                dest = output_dir / result.file_name
                dest.write_text(result.csv_text, encoding="utf-8")
                saved_paths.append(str(dest))
                for csv_slice in result.slices:
                    slice_dest = output_dir / csv_slice.file_name
                    slice_dest.write_text(csv_slice.csv_text, encoding="utf-8")
                    saved_paths.append(str(slice_dest))
                where = "  -> " + ", ".join(saved_paths)
        print(f"  {result.record_id}  {result.status}  {result.detail}{where}".rstrip())
    if report.remaining:
        print(f"{report.remaining} row(s) are still ticked.")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Process the ticked rows of the Base grid.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="list ticked rows, change nothing")
    mode.add_argument("--run", action="store_true", help="process the ticked rows")
    mode.add_argument("--list-prompts", action="store_true", help="list available disposition prompt blocks")
    parser.add_argument("--output-dir", type=Path, default=None,
                        help="optional directory to also save generated CSV files locally")
    parser.add_argument(
        "--prompt",
        action="append",
        dest="prompts",
        help="disposition prompt ID (repeatable, comma-separated, or 'all'; default: rpc_ptp)",
    )
    args = parser.parse_args(argv)
    if args.list_prompts:
        return cmd_list_prompts()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        selected = resolve_prompts(args.prompts)
        client = client_from_env()
        phoenix = PhoenixClient.from_env()
        if args.dry_run:
            return cmd_dry_run(client)
        llm = llm_from_env()
        return cmd_run(
            client,
            llm,
            args.output_dir,
            selected,
            phoenix,
            strict_rule_output=not isinstance(llm, StubLLM),
        )
    except (ConfigError, LarkApiError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

