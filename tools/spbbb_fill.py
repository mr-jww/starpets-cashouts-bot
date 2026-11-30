#!/usr/bin/env python3
"""
Fill StarPets Big Bloggers Base (SPBBB) from the integration reports.

    python tools/spbbb_fill.py                       # dry-run (default), read-only access
    python tools/spbbb_fill.py --apply               # write the planned changes
    python tools/spbbb_fill.py --snapshot DIR        # dry-run on saved data, no Google access

One-off setup commands (dry-run unless --apply):
    python tools/spbbb_fill.py --create-sheets Entiti Eithan [--template Max] [--update-lists]
    python tools/spbbb_fill.py --add-list-values Platforms X Pinterest
    python tools/spbbb_fill.py --setup-pause-format

Environment (the bot's .env is read automatically):
    SHEETS_ID           SPBBB spreadsheet id (same as the bot)
    SHEETS_CREDENTIALS  service account json (same as the bot)
    SPBBB_WW_ID         Advertising Bloggers report (WW)
    SPBBB_MM_ID         StarPets Manual Mode
    SPBBB_STATE_DIR     reports, journal, state, lock (default data/spbbb_fill)
    SPBBB_FILL_CONFIG   optional json kept outside git:
        {"ambassador_aliases": {"name in reports": "SPBBB sheet"},
         "distinct_names": [{"sheet": "Alex" | "*", "names": ["fusiiio", "fusiiio_"]}],
         "value_synonyms": {"Language": {"Fillipono": "Filipino"}}}

Exit codes: 0 ok, 1 error or failed writes, 2 source check failed (nothing written), 3 already running.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import sys
import time
from collections import Counter
from dataclasses import asdict, replace
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from services import spbbb_planner as P  # noqa: E402

WW_INTEGRATIONS = "Integrations"
WW_ARCHIVE = "Archive: blogger-week"
WW_PAUSE = "PAUSE BLOGGERS"
SPBBB_LISTS = "Lists"

# Absolute minimums for a first run; later runs compare with the previous one.
MIN_ROWS = {"ww": 1000, "ww_archive": 1000, "mm": 1000, "spbbb_rows": 1000, "spbbb_sheets": 30}
MAX_DROP = 0.2          # a source may not shrink by more than 20 % between runs
DEFAULT_MAX_ROWS = 200  # ready-to-write row operations per --apply run

# Temporary Google Sheets API errors: bounded exponential backoff.
TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 6      # calls in total, i.e. up to 5 waits
RETRY_BASE = 2.0        # seconds before the first repeat, doubled each time
RETRY_CAP = 60.0        # longest single wait
_sleep = time.sleep     # replaced in tests


class UncertainWrite(Exception):
    """A write hit a temporary error and its outcome could not be established."""


def _status(exc) -> int | None:
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None) or getattr(exc, "code", None)
    return code if isinstance(code, int) else None


def is_transient(exc) -> bool:
    """Quota (429), server-side (5xx) and network errors; not 400/403/404."""
    if _status(exc) in TRANSIENT_STATUS:
        return True
    try:
        import requests
        if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
            return True
    except ImportError:
        pass
    return isinstance(exc, (ConnectionError, TimeoutError))


def backoff_delay(attempt: int, exc=None) -> float:
    """Wait before repeat number attempt+1: RETRY_BASE * 2**attempt with jitter,
    at least a Retry-After header, never more than RETRY_CAP."""
    delay = RETRY_BASE * (2 ** attempt) * random.uniform(1.0, 1.25)
    try:
        delay = max(delay, float(getattr(getattr(exc, "response", None), "headers", {}).get("Retry-After")))
    except (TypeError, ValueError):
        pass
    return min(delay, RETRY_CAP)


def with_retry(fn, what: str):
    """Call fn(); repeat only on temporary errors. For idempotent calls (reads) only."""
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return fn()
        except Exception as e:
            if not is_transient(e) or attempt == RETRY_ATTEMPTS - 1:
                raise
            delay = backoff_delay(attempt, e)
            print(f"  {what}: temporary error ({_status(e) or type(e).__name__}), "
                  f"retry {attempt + 1}/{RETRY_ATTEMPTS - 1} in {delay:.0f}s", file=sys.stderr)
            _sleep(delay)


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #
def a1(sheet: str, rng: str) -> str:
    return "'" + sheet.replace("'", "''") + "'!" + rng


class SnapshotBackend:
    """Reads {book}.json files: {"sheets": {title: {"grid_rows": n, "values": [[...]]}}}."""

    def __init__(self, directory: str):
        self.books = {}
        for book in ("spbbb", "ww", "mm"):
            with open(os.path.join(directory, f"{book}.json"), encoding="utf-8") as f:
                self.books[book] = json.load(f)["sheets"]

    def titles(self, book):
        return list(self.books[book])

    def grid_rows(self, book):
        return {t: s.get("grid_rows", len(s["values"])) for t, s in self.books[book].items()}

    def values_many(self, book, sheet_ranges, render="FORMATTED_VALUE"):
        return [self.books[book][sheet]["values"] for sheet, _rng in sheet_ranges]


class GoogleBackend:
    def __init__(self, ids: dict[str, str], credentials: str, write: bool):
        import gspread
        from google.oauth2.service_account import Credentials

        scope = "https://www.googleapis.com/auth/spreadsheets" + ("" if write else ".readonly")
        gc = gspread.authorize(Credentials.from_service_account_file(credentials, scopes=[scope]))
        self.sh = {book: with_retry(lambda k=key: gc.open_by_key(k), f"open {book}") for book, key in ids.items()}
        self._meta = {}

    # Reads are repeated on temporary errors (with_retry). Writes are not: write()
    # and batch_update() raise, and the caller checks the cells before any repeat.
    def _worksheets(self, book):
        if book not in self._meta:
            wss = with_retry(self.sh[book].worksheets, f"{book} sheet list")
            self._meta[book] = {ws.title: ws.row_count for ws in wss}
        return self._meta[book]

    def titles(self, book):
        return list(self._worksheets(book))

    def grid_rows(self, book):
        return dict(self._worksheets(book))

    def values_many(self, book, sheet_ranges, render="FORMATTED_VALUE"):
        return self.batch(book, [a1(s, r) for s, r in sheet_ranges], render)

    def batch(self, book, ranges, render="FORMATTED_VALUE"):
        out = []
        for i in range(0, len(ranges), 60):
            chunk = ranges[i:i + 60]
            resp = with_retry(lambda: self.sh[book].values_batch_get(chunk, params={"valueRenderOption": render}),
                              f"{book} read")
            out += [vr.get("values", []) for vr in resp.get("valueRanges", [])]
        return out

    def metadata(self, book, ranges=None, fields="sheets.properties"):
        params = {"fields": fields}
        if ranges:
            params.update({"ranges": ranges, "includeGridData": "true"})
        return with_retry(lambda: self.sh[book].fetch_sheet_metadata(params=params), f"{book} metadata")

    def cell_meta(self, book, ranges):
        """{(title, row, col_index): cell} with hyperlinks, rich text links and validation."""
        fields = ("sheets(properties(title),data(startRow,startColumn,rowData(values("
                  "hyperlink,textFormatRuns(format(link)),dataValidation))))")
        out = {}
        for i in range(0, len(ranges), 40):
            meta = self.metadata(book, ranges[i:i + 40], fields)
            for s in meta.get("sheets", []):
                title = s["properties"]["title"]
                for block in s.get("data", []):
                    r0, c0 = block.get("startRow", 0), block.get("startColumn", 0)
                    for dr, rd in enumerate(block.get("rowData", [])):
                        for dc, v in enumerate(rd.get("values", [])):
                            if v:
                                out[(title, r0 + dr + 1, c0 + dc)] = v
        return out

    def write(self, book, data):
        return self.sh[book].values_batch_update({"valueInputOption": "RAW", "data": data})

    def batch_update(self, book, requests):
        return self.sh[book].batch_update({"requests": requests})


# --------------------------------------------------------------------------- #
# Loading and checks
# --------------------------------------------------------------------------- #
def load_sources(backend, issues, synonyms=None, assume_sheets=()):
    counts = {}
    sp_grid = backend.grid_rows("spbbb")
    if SPBBB_LISTS not in sp_grid:
        raise P.StructureError("SPBBB: sheet 'Lists' not found")
    vocab = P.parse_lists(backend.values_many("spbbb", [(SPBBB_LISTS, "A1:F")])[0], synonyms)
    personal = [t for t in backend.titles("spbbb") if t not in P.SERVICE_SHEETS]
    values = backend.values_many("spbbb", [(t, "A1:J") for t in personal], render="FORMULA")
    sheets = {t: P.parse_personal_sheet(t, v, sp_grid[t]) for t, v in zip(personal, values)}
    counts["spbbb_sheets"] = len(sheets)
    counts["spbbb_rows"] = sum(len(s.rows) for s in sheets.values())
    for t in assume_sheets:  # dry-run preview of sheets that do not exist yet
        sheets.setdefault(t, P.empty_sheet(t))

    ww_titles = set(backend.titles("ww"))
    for need in (WW_INTEGRATIONS, WW_ARCHIVE, WW_PAUSE):
        if need not in ww_titles:
            raise P.StructureError(f"WW report: sheet '{need}' not found")
    ww_v, arch_v, pause_v = backend.values_many(
        "ww", [(WW_INTEGRATIONS, "A1:J"), (WW_ARCHIVE, "A1:E"), (WW_PAUSE, "A1:G")])
    ww = P.parse_ww_integrations(ww_v, issues)
    arch = P.parse_ww_archive(arch_v, issues)
    pause = P.parse_pause(pause_v, issues)
    counts.update(ww=len(ww), ww_archive=len(arch), pause=len(pause))

    months = [m for m in P.MONTH_SHEETS if m in set(backend.titles("mm"))]
    if not months:
        raise P.StructureError("Manual Mode: no monthly sheets found")
    mm = []
    for m, v in zip(months, backend.values_many("mm", [(m, "A1:N") for m in months])):
        mm += P.parse_mm_month(m, v, issues)
    counts["mm"] = len(mm)
    return sheets, ww + arch + mm, pause, vocab, counts


def check_counts(counts, previous):
    """Problems abort the run. The pause list only adds marks, so it is not checked."""
    problems = []
    for name, n in counts.items():
        if name == "pause":
            continue
        prev = previous.get(name)
        floor = MIN_ROWS.get(name, 0) if prev is None else int(prev * (1 - MAX_DROP))
        if n < floor:
            problems.append(f"{name}: {n} rows, expected at least {floor}")
    return problems


def _key(sheet, key):
    return f"{sheet}\t{key}"


def auto_pause_marks(state):
    """(sheet, key) of pause marks written by this script (for the report only)."""
    return {tuple(sk.split("\t", 1)) for sk in state.get("auto_pause", {})}


def update_pause_state(state, written_ops, sheets):
    """Remember marks written by the script; forget the ones a person removed.
    Marks are never removed automatically."""
    auto = state.setdefault("auto_pause", {})
    for op in written_ops:
        if op.pause_change == "mark":
            auto[_key(op.sheet, op.key)] = {"since": date.today().isoformat()}
    present = {(t, P.name_key(r.channel)) for t, s in sheets.items()
               for r in s.rows if P.has_pause_mark(r.get("Comment"))}
    for sk in list(auto):
        if tuple(sk.split("\t", 1)) not in present:
            auto.pop(sk)


# --------------------------------------------------------------------------- #
# Pre-write checks
# --------------------------------------------------------------------------- #
def _allowed_values(backend, dv, cache):
    cond = dv.get("condition", {})
    vals = [v.get("userEnteredValue", "") for v in cond.get("values", [])]
    if cond.get("type") == "ONE_OF_LIST":
        return {v.casefold() for v in vals}
    if cond.get("type") == "ONE_OF_RANGE" and vals:
        ref = vals[0].lstrip("=")
        if ref not in cache:
            got = backend.batch("spbbb", [ref])[0]
            cache[ref] = {str(c).strip().casefold() for row in got for c in row if str(c).strip()}
        return cache[ref]
    return None


def cell_problem(backend, meta, new_value, cache) -> tuple[str | None, str | None]:
    """(blocking problem, warning) for writing new_value into a cell.

    The Sheets API (DataValidationRule: condition, inputMessage, strict, showCustomUi)
    does not say whether a dropdown allows multiple selections, so a multi-value
    write into a strict dropdown cannot be proven acceptable and is refused.
    """
    if not meta:
        return None, None
    if meta.get("hyperlink") or any(r.get("format", {}).get("link") for r in meta.get("textFormatRuns", [])):
        return "cell contains a link", None
    dv = meta.get("dataValidation")
    if not dv:
        return None, None
    allowed = _allowed_values(backend, dv, cache)
    tokens = P.split_tokens(new_value) or [new_value]
    if allowed is None:
        return ("strict validation of unsupported type", None) if dv.get("strict") else (None, None)
    bad = [t for t in tokens if t.casefold() not in allowed]
    if dv.get("strict"):
        if bad:
            return f"strict dropdown rejects {bad}", None
        if len(tokens) > 1:
            return "multiple values in a strict dropdown (multi-select is not visible via the API)", None
        return None, None
    return None, (f"outside dropdown: {bad}" if bad else None)


def precheck(backend, ops):
    """Re-read target rows (FORMULA render) and cell properties right before writing.

    Returns (ready, skipped, warnings, held). skipped/warnings are [(op, text)].
    A Language/Platform/Content cell that cannot be written safely does not block
    the row: it is dropped from the op and listed in held as (op, column, value, text).
    Ops in ready are trimmed copies. Held values stay unwritten, so the next run
    plans them again.
    Re-reading narrows, but cannot fully close, the window for concurrent edits.
    """
    by_sheet: dict[str, list] = {}
    for op in ops:
        by_sheet.setdefault(op.sheet, []).append(op)
    titles = list(by_sheet)
    grid = backend.grid_rows("spbbb")
    values_all = backend.batch("spbbb", [a1(t, "A1:J") for t in titles], render="FORMULA")
    meta_ranges = [a1(t, f"A{min(o.row for o in by_sheet[t])}:J{max(o.row for o in by_sheet[t])}")
                   for t in titles]
    meta = backend.cell_meta("spbbb", meta_ranges) if titles else {}
    cache: dict = {}

    ready, skipped, warnings, held = [], [], [], []
    for sheet, values in zip(titles, values_all):
        current = P.parse_personal_sheet(sheet, values, grid[sheet])
        by_row = {r.row: r for r in current.rows}
        present = {P.name_key(r.channel) for r in current.rows}
        used = {n for n, raw in enumerate(values[1:], start=2) if any(str(c).strip() for c in raw[:10])}
        for op in by_sheet[sheet]:
            why = None
            if op.kind == "add":
                if op.row in used:
                    why = "target row A:J is not empty"
                elif op.key in present:
                    why = "blogger appeared on the sheet meanwhile"
                elif op.row > grid[sheet]:
                    why = "row outside the grid"
            else:
                row = by_row.get(op.row)
                if not row or P.name_key(row.channel) != op.key:
                    why = "row moved or changed (sheet sorted/edited?)"
                else:
                    for col, (old, _new) in op.cells.items():
                        cur = row.get(col)
                        if cur.startswith("="):
                            why = f"{col} contains a formula"
                        elif cur != old:
                            why = f"{col} changed meanwhile"
            if why:
                skipped.append((op, why))
                continue
            keep, op_held, op_warn = {}, [], []
            for col, (old, new) in op.cells.items():
                if op.kind == "add" and new == "":
                    keep[col] = (old, new)
                    continue
                prob, warn = cell_problem(backend, meta.get((sheet, op.row, P.COLUMN_INDEX[col])), new, cache)
                if prob and col in P.INFO_COLUMNS:
                    op_held.append((col, new, prob))
                    continue
                if prob:
                    why = f"{col}: {prob}"
                    break
                keep[col] = (old, new)
                if warn:
                    op_warn.append(f"{col}: {warn}")
            if why:
                skipped.append((op, why))
                continue
            held += [(op, col, new, prob) for col, new, prob in op_held]
            warnings += [(op, w) for w in op_warn]
            if any(new != "" for _old, new in keep.values()):
                ready.append(replace(op, cells=keep) if op_held else op)
    return ready, skipped, warnings, held


def _describe(exc) -> str:
    code = _status(exc)
    return (f"HTTP {code}: " if code else f"{type(exc).__name__}: ") + str(exc)[:200]


def _cell_states(values, targets) -> set[str]:
    """targets: [(row, col_index, old, new)] -> {"new", "old", "other"} found in values."""
    states = set()
    for r, c, old, new in targets:
        raw = values[r - 1] if r - 1 < len(values) else []
        cur = str(raw[c]) if c < len(raw) else ""
        states.add("new" if cur == new else "old" if cur == old else "other")
    return states


def write_checked(backend, sheet, data, targets):
    """Write one batch. A temporary error leaves the outcome unknown, so the target
    cells are read before anything else: all new -> the write landed; all still old
    -> nothing was written, wait (exponential backoff) and write again; anything
    else -> UncertainWrite, no repeat. Other errors are raised unchanged (the batch
    is rejected as a whole)."""
    for attempt in range(RETRY_ATTEMPTS):
        try:
            backend.write("spbbb", data)
            return
        except Exception as e:
            if not is_transient(e):
                raise
            err = e
        try:
            current = backend.batch("spbbb", [a1(sheet, "A1:J")], render="FORMULA")[0]
        except Exception as e:
            raise UncertainWrite(f"write hit {_describe(err)}; target cells could not be read: {_describe(e)}")
        states = _cell_states(current, targets)
        if states <= {"new"}:
            return
        if states != {"old"}:
            raise UncertainWrite(f"write hit {_describe(err)}; target cells are partly written or changed")
        if attempt == RETRY_ATTEMPTS - 1:
            raise UncertainWrite(f"not written after {RETRY_ATTEMPTS} attempts: {_describe(err)} "
                                 "(target cells verified unchanged)")
        delay = backoff_delay(attempt, err)
        print(f"  {sheet}: write not applied ({_describe(err)}), cells unchanged; "
              f"retry in {delay:.0f}s", file=sys.stderr)
        _sleep(delay)


def _op_id(op):
    return (op.sheet, op.kind, op.key)


def limit_after_precheck(backend, plan, sheets, max_rows, only_sheets, exclude_sheets=()):
    """Plan rows, pre-check every op, then apply max_rows to the writable ones only.

    1. All ops get rows (no limit) and are pre-checked. Ops with nothing writable
       left (all fields held) or skipped (concurrent edits) do not use the limit.
    2. The writable ops are planned again with the limit, so new rows stay
       contiguous, and pre-checked once more right before writing.
    Returns (plan, ready, skipped, warnings, held); plan.deferred holds writable
    ops over the limit, plan.report["not_writable"] counts the rest.
    """
    all_ops = list(plan.ops)
    P.finalize(plan, sheets, None, only_sheets)
    first = [op for op in plan.ops if op.sheet not in exclude_sheets]
    ready1, skipped1, _w, held1 = precheck(backend, first)
    writable = {_op_id(op) for op in ready1}

    # Sheets that do not exist yet (--assume-sheets preview) cannot be pre-checked.
    candidates = [op for op in all_ops if _op_id(op) in writable or op.sheet in exclude_sheets]
    for op in candidates:
        if op.kind == "add":
            op.row = None
    plan.ops = candidates
    P.finalize(plan, sheets, max_rows, only_sheets)
    ready, skipped, warnings, held = precheck(backend, [op for op in plan.ops if op.sheet not in exclude_sheets])

    # Ops that did not reach the second check: report the first check's findings.
    chosen = {_op_id(op) for op in plan.ops}
    skipped += [(op, why) for op, why in skipped1 if _op_id(op) not in chosen]
    not_writable = [op for op in first if _op_id(op) not in writable and _op_id(op) not in
                    {_op_id(o) for o, _ in skipped1}]
    nw_ids = {_op_id(op) for op in not_writable}
    held += [h for h in held1 if _op_id(h[0]) in nw_ids]
    plan.report["not_writable"] = len(not_writable)
    return plan, ready, skipped, warnings, held


def write_ops(backend, ops, journal):
    """Write ready ops sheet by sheet, read back, journal. Returns (written, failed).

    Every op gets a journal line, flushed at once. After an uncertain write or a
    failed read-back the rest of the run is not attempted (journalled as such);
    the next run plans it again from the actual sheet contents."""
    written, failed = [], []
    by_sheet: dict[str, list] = {}
    for op in ops:
        by_sheet.setdefault(op.sheet, []).append(op)
    now = datetime.now().isoformat(timespec="seconds")
    stop = None
    with open(journal, "a", encoding="utf-8") as jf:
        def log(op, status, error, mismatch=()):
            (written if status == "written" else failed).append(op)
            jf.write(json.dumps({
                "time": now, "status": status, "error": error, "mismatch": list(mismatch),
                "sheet": op.sheet, "row": op.row, "kind": op.kind, "blogger": op.channel,
                "cells": {c: {"old": o, "new": n} for c, (o, n) in op.cells.items()},
            }, ensure_ascii=False) + "\n")
            jf.flush()

        for sheet, sheet_ops in by_sheet.items():
            if stop:
                for op in sheet_ops:
                    log(op, "not attempted", stop)
                continue
            data, targets = [], []
            for op in sheet_ops:
                for col, (old, new) in op.cells.items():
                    if col in P.PAYMENT_COLUMNS:
                        raise RuntimeError("payment column in a write request")  # never reached
                    if op.kind == "add" and new == "":
                        continue
                    data.append({"range": a1(sheet, f"{P.COLUMN_LETTER[col]}{op.row}"), "values": [[new]]})
                    targets.append((op.row, P.COLUMN_INDEX[col], old, new))
            error = None
            try:
                write_checked(backend, sheet, data, targets)
            except UncertainWrite as e:      # the read-back below shows what landed
                error = stop = str(e)[:300]
            except Exception as e:           # one rejected cell fails the whole sheet batch
                for op in sheet_ops:
                    log(op, "failed", str(e)[:300])
                continue
            try:
                back = backend.batch("spbbb", [a1(sheet, "A1:J")], render="FORMULA")[0]
            except Exception as e:
                stop = f"read-back failed: {_describe(e)}"
                for op in sheet_ops:
                    log(op, "unverified", stop)
                continue
            for op in sheet_ops:
                raw = list(back[op.row - 1]) if op.row - 1 < len(back) else []
                raw += [""] * (10 - len(raw))
                mismatch = [c for c, (_o, n) in op.cells.items() if str(raw[P.COLUMN_INDEX[c]]) != n]
                status = "read-back mismatch" if mismatch else "written"
                if mismatch and error and all(str(raw[P.COLUMN_INDEX[c]]) == o for c, (o, _n) in op.cells.items()):
                    status = "failed"
                log(op, status, error, mismatch)
    if stop:
        print(f"Writing stopped: {stop}", file=sys.stderr)
    return written, failed


# --------------------------------------------------------------------------- #
# One-off commands
# --------------------------------------------------------------------------- #
def _sheet_props(backend):
    meta = backend.metadata("spbbb", fields="properties.locale,sheets(properties,conditionalFormats,protectedRanges)")
    return meta.get("properties", {}).get("locale", ""), meta.get("sheets", [])


def _uncertain(what, exc):
    print(f"{what}: {_describe(exc)}; outcome unknown, checking the spreadsheet (no repeat).",
          file=sys.stderr)


def _lists_written(backend, cells) -> bool:
    got = backend.batch("spbbb", [a1(SPBBB_LISTS, f"{c}{r}") for c, r, _ in cells])
    return all(g and g[0] and str(g[0][0]) == v for g, (_c, _r, v) in zip(got, cells))


def write_lists(backend, cells) -> int:
    """Write Lists cells once. After a temporary error the cells are read: written ->
    0, otherwise 1 (the dry-run shows what is still missing; nothing is repeated)."""
    try:
        backend.write("spbbb", [{"range": a1(SPBBB_LISTS, f"{c}{r}"), "values": [[v]]} for c, r, v in cells])
        return 0
    except Exception as e:
        if not is_transient(e):
            raise
        _uncertain("Lists write", e)
    if _lists_written(backend, cells):
        print("Lists cells contain the new values: the write was applied.")
        return 0
    print("Lists not (fully) updated; run the same command without --apply to see what is left.", file=sys.stderr)
    return 1


def _pause_requests(backend):
    locale, sheets = _sheet_props(backend)
    sep = P.formula_separator(locale)
    meta = [{"sheetId": s["properties"]["sheetId"], "title": s["properties"]["title"],
             "rowCount": s["properties"]["gridProperties"]["rowCount"],
             "conditionalFormats": s.get("conditionalFormats", [])} for s in sheets]
    return locale, sep, *P.pause_format_requests(meta, sep)


def cmd_setup_pause_format(backend, apply):
    locale, sep, requests, done = _pause_requests(backend)
    print(f"Locale {locale!r}, formula: {P.pause_rule_formula(sep)}")
    print(f"Sheets to configure: {len(requests)}; already configured: {len(done)}")
    if apply and requests:
        try:
            backend.batch_update("spbbb", requests)
        except Exception as e:
            if not is_transient(e):
                raise
            _uncertain("Conditional formatting", e)
            left = _pause_requests(backend)[2]     # batchUpdate is all or nothing
            if left:
                print(f"Not applied: {len(left)} sheets still without the rule. Nothing was repeated.",
                      file=sys.stderr)
                return 1
        print("Conditional formatting added.")
    elif requests:
        print("Dry-run: nothing was changed.")
    return 0


def cmd_create_sheets(backend, names, template_title, update_lists, apply):
    locale, sheets = _sheet_props(backend)
    by_title = {s["properties"]["title"]: s for s in sheets}
    existing_ids = {s["properties"]["sheetId"] for s in sheets}
    if template_title not in by_title:
        print(f"Template sheet '{template_title}' not found", file=sys.stderr)
        return 2
    lower = {t.casefold() for t in by_title}
    clash = [n for n in names if n.casefold() in lower]
    if clash:
        print(f"Sheets already exist: {', '.join(clash)}", file=sys.stderr)
        return 2
    t = by_title[template_title]["properties"]
    header = backend.batch("spbbb", [a1(template_title, "A1:J1")])[0]
    if not header or [str(c).strip() for c in header[0]] != P.SPBBB_HEADER:
        print("Template header does not match SPBBB layout", file=sys.stderr)
        return 2
    widths_meta = backend.metadata("spbbb", [a1(template_title, "A1:J1")],
                                   "sheets(data(columnMetadata(pixelSize)))")
    widths = [c.get("pixelSize") for c in widths_meta["sheets"][0]["data"][0].get("columnMetadata", [])]
    protected = by_title[template_title].get("protectedRanges", [])
    template = {"sheetId": t["sheetId"], "rowCount": t["gridProperties"]["rowCount"],
                "columnCount": t["gridProperties"]["columnCount"],
                "frozenRowCount": t["gridProperties"].get("frozenRowCount", 0),
                "frozenColumnCount": t["gridProperties"].get("frozenColumnCount", 0),
                "columnWidths": widths, "tabColor": t.get("tabColor"), "protectedRanges": protected}

    # Does the template look like the other personal sheets?
    def signature(s):
        g = s["properties"]["gridProperties"]
        return (g.get("columnCount"), g.get("frozenRowCount", 0), len(s.get("conditionalFormats", [])),
                len(s.get("protectedRanges", [])))
    personal = [s for s in sheets if s["properties"]["title"] not in P.SERVICE_SHEETS]
    sigs = Counter(signature(s) for s in personal)
    usual = sigs.most_common(1)[0][0]
    print("Personal sheets by (columns, frozen rows, conditional rules, protected ranges):")
    for sig, n in sigs.most_common():
        print(f"  {sig}: {n} sheets")
    for pr in protected:
        print(f"  template protection: {pr.get('description', '')!r} warningOnly={bool(pr.get('warningOnly'))} "
              f"editors={len(pr.get('editors', {}).get('users', []))} users")
    conforms = signature(by_title[template_title]) == usual
    print(f"Template '{template_title}': {template['rowCount']} rows, signature "
          f"{signature(by_title[template_title])} {'= usual' if conforms else '!= usual ' + str(usual)}")

    requests = []
    try:
        for name in names:
            new_id = random.randint(10**8, 2**31 - 1)
            while new_id in existing_ids:
                new_id = random.randint(10**8, 2**31 - 1)
            existing_ids.add(new_id)
            requests += P.new_sheet_requests(template, name, new_id)
    except P.StructureError as e:
        print(f"Cannot create sheets: {e}", file=sys.stderr)
        return 2
    print(f"Requests: {len(requests)} for {', '.join(names)}")
    if apply and not conforms:
        print("Template differs from the usual personal sheet; choose another --template.", file=sys.stderr)
        return 2
    lists_cells = []
    if update_lists:
        lists_values = backend.batch("spbbb", [a1(SPBBB_LISTS, "A1:M")])[0]
        lists_cells = P.lists_additions(lists_values, names)
        for col, row, name in lists_cells:
            print(f"Lists!{col}{row} <- {name}")
    print("Dropdowns carried over from the template (row 2):")
    for col, dv in sorted(_validation_rows(backend, template_title, [2]).get(2, {}).items()):
        cond = dv.get("condition", {})
        print(f"  {col}: {cond.get('type')} {[v.get('userEnteredValue') for v in cond.get('values', [])][:2]} "
              f"strict={bool(dv.get('strict'))}")
    if not apply:
        print("Dry-run: nothing was changed.")
        return 0
    try:
        backend.batch_update("spbbb", requests)
    except Exception as e:
        if not is_transient(e):
            raise
        _uncertain("Sheet creation", e)
        now = {s["properties"]["title"] for s in _sheet_props(backend)[1]}
        made = [n for n in names if n in now]
        if len(made) != len(names):     # batchUpdate is all or nothing
            print(f"Sheets not created (present now: {made or 'none'}); nothing was repeated.", file=sys.stderr)
            return 1
        print("All sheets exist: the request was applied.")
    bad = verify_new_sheets(backend, template_title, names, template["rowCount"])
    for problem in bad:
        print(f"  {problem}", file=sys.stderr)
    if lists_cells:
        check = backend.batch("spbbb", [a1(SPBBB_LISTS, f"{c}{r}") for c, r, _ in lists_cells])
        if any(v for v in check):
            print("Lists cells are not empty any more; Lists not updated.", file=sys.stderr)
            return 1
        if write_lists(backend, lists_cells):
            return 1
    if bad:
        print("Sheets created, but the settings above differ from the template.", file=sys.stderr)
        return 1
    print("Sheets created.")
    return 0


_GRID_FIELDS = ("sheets(properties(title),data(startRow,startColumn,rowData(values("
                "userEnteredValue,hyperlink,textFormatRuns(format(link)),"
                "userEnteredFormat(textFormat(link)),dataValidation))))")


def _grid_cells(backend, title, row_count) -> dict[tuple[int, int], dict]:
    """{(row, col_index): cell} for every row of the sheet, all columns."""
    meta = backend.metadata("spbbb", [a1(title, f"1:{row_count}")], _GRID_FIELDS)
    out = {}
    for s in meta.get("sheets", []):
        for block in s.get("data", []):
            r0, c0 = block.get("startRow", 0), block.get("startColumn", 0)
            for dr, rd in enumerate(block.get("rowData", [])):
                for dc, v in enumerate(rd.get("values", [])):
                    if v:
                        out[(r0 + dr + 1, c0 + dc)] = v
    return out


def _validation_rows(backend, title, rows) -> dict[int, dict[str, dict]]:
    """{row: {column name: dataValidation}} for A:J of the given rows (dry-run listing)."""
    meta = backend.cell_meta("spbbb", [a1(title, f"A{r}:J{r}") for r in rows])
    out = {r: {} for r in rows}
    for (t, r, ci), cell in meta.items():
        if t == title and r in out and ci < len(P.SPBBB_HEADER) and cell.get("dataValidation"):
            out[r][P.SPBBB_HEADER[ci]] = cell["dataValidation"]
    return out


def _cell_ref(r, c):
    s = ""
    c += 1
    while c:
        c, m = divmod(c - 1, 26)
        s = chr(65 + m) + s
    return f"{s}{r}"


def verify_new_sheets(backend, template_title, names, row_count) -> list[str]:
    """Every cell of each new sheet is compared with the template:
    - data validation must be identical in all rows and columns;
    - rows 2.. must hold no value, formula or link (cell hyperlink, rich text
      link or explicit textFormat.link).
    Returns one line per sheet and kind of difference, with a count and examples."""
    want = {k: c.get("dataValidation") for k, c in _grid_cells(backend, template_title, row_count).items()}
    problems = []
    for name in names:
        got = _grid_cells(backend, name, row_count)
        found: dict[str, list] = {}
        for k in sorted(set(want) | set(got)):
            cell = got.get(k, {})
            if want.get(k) != cell.get("dataValidation"):
                found.setdefault("dropdown differs from the template", []).append(k)
            if k[0] == 1:
                continue
            if "userEnteredValue" in cell:
                found.setdefault("value or formula copied", []).append(k)
            if (cell.get("hyperlink") or any(r.get("format", {}).get("link") for r in cell.get("textFormatRuns", []))
                    or cell.get("userEnteredFormat", {}).get("textFormat", {}).get("link")):
                found.setdefault("hyperlink copied", []).append(k)
        for what, cells in found.items():
            examples = ", ".join(_cell_ref(*k) for k in cells[:5])
            problems.append(f"{name}: {what} in {len(cells)} cells (e.g. {examples})")
    return problems


def check_all_sheet(backend, sheets):
    """Compare 'All' with the personal sheets. Repeated after a run with changes,
    this shows whether 'All' is rebuilt automatically (it is never written here)."""
    if "All" not in backend.titles("spbbb"):
        return {"present": False}
    values = backend.batch("spbbb", [a1("All", "A1:F")])[0]
    all_pairs = set()
    for r in values[1:]:
        if r and str(r[0]).strip():
            mgrs = str(r[5]).split(",") if len(r) > 5 else []
            all_pairs |= {(P.name_key(r[0]), m.strip().casefold()) for m in mgrs if m.strip()}
    sheet_pairs = {(P.name_key(r.channel), t.casefold()) for t, s in sheets.items() for r in s.rows}
    missing = sorted(sheet_pairs - all_pairs)
    extra = sorted(all_pairs - sheet_pairs)
    return {"present": True, "all_rows": len(values) - 1,
            "personal_rows_missing_in_all": len(missing), "all_rows_not_on_personal_sheets": len(extra),
            "examples_missing": missing[:10], "examples_extra": extra[:10]}


def cmd_add_list_values(backend, column, values, apply):
    lists_values = backend.batch("spbbb", [a1(SPBBB_LISTS, "A1:M")])[0]
    try:
        cells = P.lists_additions(lists_values, values, columns=(column,))
    except P.StructureError as e:
        print(str(e), file=sys.stderr)
        return 2
    for col, row, value in cells:
        print(f"Lists!{col}{row} <- {value}")
    if not cells:
        print("Nothing to add.")
        return 0
    if not apply:
        print("Dry-run: nothing was changed.")
        return 0
    check = backend.batch("spbbb", [a1(SPBBB_LISTS, f"{c}{r}") for c, r, _ in cells])
    if any(v for v in check):
        print("Lists cells are not empty any more; nothing written.", file=sys.stderr)
        return 1
    if write_lists(backend, cells):
        return 1
    print("Lists updated.")
    return 0


def inspect_settings(backend, titles):
    """Real validation rules and settings of the personal sheets (for the report)."""
    _locale, sheets = _sheet_props(backend)
    props = {s["properties"]["title"]: s for s in sheets}
    meta = backend.cell_meta("spbbb", [a1(t, "A2:J2") for t in titles])
    out = {}
    for t in titles:
        rules = {}
        for col in P.SPBBB_HEADER:
            dv = meta.get((t, 2, P.COLUMN_INDEX[col]), {}).get("dataValidation")
            if dv:
                cond = dv.get("condition", {})
                rules[col] = {"type": cond.get("type"), "strict": bool(dv.get("strict")),
                              "values": [v.get("userEnteredValue") for v in cond.get("values", [])][:3]}
        s = props.get(t, {})
        out[t] = {"validation_row2": rules,
                  "frozen_rows": s.get("properties", {}).get("gridProperties", {}).get("frozenRowCount", 0),
                  "conditional_rules": len(s.get("conditionalFormats", [])),
                  "pause_rule": any("PAUSE" in json.dumps(r).upper() for r in s.get("conditionalFormats", [])),
                  "protected_ranges": len(s.get("protectedRanges", []))}
    return out


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def print_summary(ops, counts, deferred, report):
    print("Sources:", ", ".join(f"{k}={v}" for k, v in counts.items()))
    per_sheet = P.summarize(ops)
    total = Counter()
    print(f"\n{'Sheet':<14} {'new':>5} {'lang+':>6} {'plat+':>6} {'cont+':>6} {'pause':>6}")
    for sheet in sorted(per_sheet, key=lambda s: -per_sheet[s]["new rows"]):
        c = per_sheet[sheet]
        total.update(c)
        print(f"{sheet:<14} {c['new rows']:>5} {c['Language extended']:>6} {c['Platform extended']:>6} "
              f"{c['Content extended']:>6} {c['pause marked']:>6}")
    print(f"{'TOTAL':<14} {total['new rows']:>5} {total['Language extended']:>6} {total['Platform extended']:>6} "
          f"{total['Content extended']:>6} {total['pause marked']:>6}")
    print(f"\nRow operations: {len(ops)} selected, {deferred} writable ones deferred by the limit")
    for key, val in report.items():
        if isinstance(val, dict):
            continue
        n = val if isinstance(val, int) else len(val)
        print(f"  {key}: {n}")


def _jsonable(o):
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, set):
        return sorted(o)
    raise TypeError(type(o))


def _load_json(path, default):
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    ap.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS,
                    help=f"ready-to-write row operations per run, counted after the pre-write check "
                         f"(default {DEFAULT_MAX_ROWS}, 0 = no limit)")
    ap.add_argument("--only-sheets", nargs="+", help="limit changes to these personal sheets")
    ap.add_argument("--assume-sheets", nargs="+", default=[],
                    help="dry-run preview as if these empty personal sheets existed")
    ap.add_argument("--snapshot", help="read sources from a saved snapshot directory (dry-run only)")
    ap.add_argument("--save-snapshot", help="save the data read from Google into this directory")
    ap.add_argument("--create-sheets", nargs="+", metavar="NAME", help="one-off: create personal sheets")
    ap.add_argument("--template", default="Max", help="template sheet for --create-sheets")
    ap.add_argument("--update-lists", action="store_true", help="with --create-sheets: add names to Lists")
    ap.add_argument("--add-list-values", nargs="+", metavar=("COLUMN", "VALUE"),
                    help="one-off: append values to an SPBBB Lists column, e.g. Platforms X Pinterest")
    ap.add_argument("--setup-pause-format", action="store_true", help="one-off: (PAUSE) row colouring")
    ap.add_argument("--state-dir", default=None)
    args = ap.parse_args(argv)

    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(ROOT, ".env"))
    except ImportError:
        pass

    if args.add_list_values and len(args.add_list_values) < 2:
        ap.error("--add-list-values needs a column and at least one value")
    if args.snapshot and (args.apply or args.create_sheets or args.setup_pause_format or args.add_list_values):
        ap.error("--snapshot is read-only and supports only the fill dry-run")
    if args.apply and args.assume_sheets:
        ap.error("--assume-sheets is for dry-run only")

    state_dir = args.state_dir or os.getenv("SPBBB_STATE_DIR") or os.path.join(ROOT, "data", "spbbb_fill")
    os.makedirs(state_dir, exist_ok=True)
    lock = open(os.path.join(state_dir, "spbbb_fill.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another spbbb_fill run is in progress.", file=sys.stderr)
        return 3

    config = _load_json(os.getenv("SPBBB_FILL_CONFIG"), {})

    if args.snapshot:
        backend = SnapshotBackend(args.snapshot)
    else:
        ids = {"spbbb": os.getenv("SHEETS_ID", ""), "ww": os.getenv("SPBBB_WW_ID", ""),
               "mm": os.getenv("SPBBB_MM_ID", "")}
        missing = [k for k, v in ids.items() if not v]
        if missing:
            print(f"Missing spreadsheet ids for: {', '.join(missing)}", file=sys.stderr)
            return 1
        creds = os.getenv("SHEETS_CREDENTIALS", os.path.join(ROOT, "google_credentials.json"))
        backend = GoogleBackend(ids, creds, write=args.apply)

    if args.setup_pause_format:
        return cmd_setup_pause_format(backend, args.apply)
    if args.add_list_values:
        return cmd_add_list_values(backend, args.add_list_values[0], args.add_list_values[1:], args.apply)
    if args.create_sheets:
        return cmd_create_sheets(backend, args.create_sheets, args.template, args.update_lists, args.apply)

    state_path = os.path.join(state_dir, "state.json")
    state = _load_json(state_path, {})

    issues = []
    try:
        sheets, integrations, pause, vocab, counts = load_sources(
            backend, issues, config.get("value_synonyms"), args.assume_sheets)
    except P.StructureError as e:
        print(f"Source check failed: {e}", file=sys.stderr)
        return 2
    if args.save_snapshot and not args.snapshot:
        _save_snapshot(backend, args.save_snapshot)

    problems = check_counts(counts, state.get("counts", {}))
    if problems:
        print("Source check failed:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2

    try:
        plan = P.build_plan(sheets, integrations, pause, vocab,
                            aliases=config.get("ambassador_aliases"),
                            distinct_names=config.get("distinct_names"),
                            auto_marked=auto_pause_marks(state), issues=issues)
    except P.StructureError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 2
    total_ops = len(plan.ops)
    only = set(args.only_sheets or [])

    checked = None
    if args.snapshot:   # no cell properties offline: the limit counts planned ops
        plan = P.finalize(plan, sheets, args.max_rows or None, only)
    else:
        plan, ready, skipped, warnings, held = limit_after_precheck(
            backend, plan, sheets, args.max_rows or None, only, set(args.assume_sheets))
        checked = {"ready": len(ready), "not_writable": plan.report["not_writable"],
                   "skipped": [{"sheet": o.sheet, "row": o.row, "blogger": o.channel, "why": w} for o, w in skipped],
                   "warnings": [{"sheet": o.sheet, "row": o.row, "blogger": o.channel, "why": w}
                                for o, w in warnings],
                   "held_fields": [{"sheet": o.sheet, "row": o.row, "blogger": o.channel, "column": c,
                                    "value": v, "why": w} for o, c, v, w in held]}
        real_sheets = {t: s for t, s in sheets.items() if t not in args.assume_sheets}
        plan.report["sheet_settings"] = inspect_settings(backend, sorted(real_sheets))
        plan.report["all_sheet_check"] = check_all_sheet(backend, real_sheets)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = os.path.join(state_dir, f"report_{stamp}{'' if args.apply else '_dry'}.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump({"mode": "apply" if args.apply else "dry-run", "counts": counts,
                   "planned_total": total_ops, "precheck": checked,
                   "ops": [asdict(op) for op in plan.ops],
                   "deferred": [asdict(op) for op in plan.deferred],
                   "report": plan.report}, f, ensure_ascii=False, indent=1, default=_jsonable)

    print_summary(plan.ops, counts, len(plan.deferred), plan.report)
    if checked:
        print(f"\nPre-write check: {checked['ready']} ready, {len(checked['skipped'])} would be skipped, "
              f"{checked['not_writable']} with nothing writable (not counted in --max-rows), "
              f"{len(checked['held_fields'])} fields held back, {len(checked['warnings'])} warnings")
        for col, n in sorted(Counter(h["column"] for h in checked["held_fields"]).items()):
            print(f"  held {col}: {n}")
    print(f"Report: {report_path}")

    if not args.apply:
        print("Dry-run: nothing was written.")
        return 0

    for op, why in skipped:
        print(f"  skipped {op.sheet}!{op.row} {op.channel}: {why}")
    for op, col, value, why in held:
        print(f"  held {op.sheet}!{op.row} {op.channel} {col}={value!r}: {why}")
    written, failed = write_ops(backend, ready, os.path.join(state_dir, "journal.jsonl"))
    print(f"Written: {len(written)} row operations, skipped: {len(skipped)}, "
          f"fields held back: {len(held)}, failed: {len(failed)}")

    # Re-read SPBBB for the pause bookkeeping, then save the state.
    fresh, *_ = load_sources(backend, [], config.get("value_synonyms"))
    update_pause_state(state, written, fresh)
    state["counts"] = counts
    state["time"] = datetime.now().isoformat(timespec="seconds")
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    return 1 if failed else 0


def _save_snapshot(backend, directory):
    os.makedirs(directory, exist_ok=True)
    wanted = {"spbbb": None, "ww": [WW_INTEGRATIONS, WW_ARCHIVE, WW_PAUSE], "mm": P.MONTH_SHEETS}
    ranges = {WW_INTEGRATIONS: "A1:J", WW_ARCHIVE: "A1:E", WW_PAUSE: "A1:G", SPBBB_LISTS: "A1:F"}
    for book, names in wanted.items():
        grid = backend.grid_rows(book)
        titles = [t for t in backend.titles(book)
                  if (names is None or t in names) and t not in ("All", "Unassigned")]
        default = "A1:N" if book == "mm" else "A1:J"
        render = "FORMULA" if book == "spbbb" else "FORMATTED_VALUE"
        values = backend.values_many(book, [(t, ranges.get(t, default)) for t in titles], render)
        out = {t: {"grid_rows": grid[t], "values": v} for t, v in zip(titles, values)}
        with open(os.path.join(directory, f"{book}.json"), "w", encoding="utf-8") as f:
            json.dump({"sheets": out}, f, ensure_ascii=False)


if __name__ == "__main__":
    sys.exit(main())
