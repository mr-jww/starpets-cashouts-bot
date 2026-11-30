"""
SPBBB auto-fill planner: pure logic, no Google API calls.

Builds a plan of cell changes for the personal ambassador sheets of
StarPets Big Bloggers Base from the integration reports:

  - WW report: "Integrations" (from 07.09.2026) and "Archive: blogger-week"
    (January-August, only weeks with at least one integration);
  - Manual Mode (StarPets Lite): monthly sheets January..December.

Rules:
  - A blogger belongs to every ambassador he ever had an integration with.
    A row is added to each such personal sheet; nothing is ever removed.
  - Within one personal sheet a blogger is identified by the channel name
    after technical normalisation (NFC, case, outer/invisible spaces, leading
    "@"). Styled Unicode letters are NOT folded ("ben" != "𝐁𝐄𝐍"). Names are
    never matched across sheets; rows of other ambassadors and their payment
    details are never copied.
  - The integration "Blogger" value is the ambassador's payee label: one label
    may cover several platforms/accounts. Platforms are merged only inside the
    row of that ambassador.
  - Language / Platform / Content are only extended with values confirmed by
    integrations of the same ambassador; existing tokens are kept.
  - PAUSE BLOGGERS (WW report) adds "(PAUSE)" to Comment where the match is
    unambiguous; doubtful cases go to the report. Marks are never removed
    automatically: lifting a pause needs a reliable confirmation (manual).
  - Payment columns (Sp ID, USDT-TRC20, PayPal, Payment Method, Old
    Addresses) are never written. Channel is written only into empty rows.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

SPBBB_HEADER = [
    "Channel", "Sp ID", "USDT-TRC20", "PayPal", "Payment Method",
    "Language", "Platform", "Content", "Old Addresses", "Comment",
]
COLUMN_LETTER = {name: "ABCDEFGHIJ"[i] for i, name in enumerate(SPBBB_HEADER)}
COLUMN_INDEX = {name: i for i, name in enumerate(SPBBB_HEADER)}
INFO_COLUMNS = ("Language", "Platform", "Content")
WRITABLE_COLUMNS = frozenset({"Language", "Platform", "Content", "Comment"})
WRITABLE_NEW_ROW_COLUMNS = WRITABLE_COLUMNS | {"Channel"}
PAYMENT_COLUMNS = frozenset({"Sp ID", "USDT-TRC20", "PayPal", "Payment Method", "Old Addresses"})
SERVICE_SHEETS = frozenset({"All", "Lists", "Unassigned"})

PAUSE_MARK = "(PAUSE)"
PAUSE_RE = re.compile(r"\(\s*PAUSE\s*\)", re.I)   # also recognises manual spellings
COMMENT_SEP = " + "
MIN_PAUSE_KEY_LEN = 4   # shorter pause names ("aoi", "ryn") are too generic to match

# Confirmed by the owner: same person, existing sheet.
CONFIRMED_ALIASES = {"vojtixx": "Vojtěch", "maxsp": "Max"}

MONTH_SHEETS = [
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
]

# WW "Game" -> SPBBB Content code. "Instant Sell" is a StarPets feature,
# not a game, and stays unmapped unless configured.
WW_GAME_TO_CONTENT = {
    "adopt me": "AM", "adopt me halloween": "AM", "adopt me swap": "AM",
    "mm2": "MM2", "mm2 halloween": "MM2", "mm2 swap": "MM2",
}
# WW rule (Read me, "Bloggers" tab): Instant Sell counts as MM2. Applied to
# WW integrations only.
WW_ONLY_GAME_TO_CONTENT = {"instant sell": "MM2"}
# Confirmed value spellings; a synonym works only if its target is in Lists.
DEFAULT_VALUE_SYNONYMS = {"Platform": {"x.com": "X"}, "Language": {"Fillipono": "Filipino"}}
# Old spellings already present in SPBBB, used only to decide whether a
# value is already there. Existing text is never rewritten.
EXISTING_EQUIVALENTS = {"sp": "spanish", "italy": "italian"}

SRC_WW = "WW"
SRC_WW_ARCHIVE = "WW archive"
SRC_MM = "Manual Mode"
WW_SOURCES = frozenset({SRC_WW, SRC_WW_ARCHIVE})


class StructureError(Exception):
    """A source does not look like expected; nothing must be written."""


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #
_INVISIBLE = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)


def clean_name(raw) -> str:
    """Display form: NFC, no invisible chars, single spaces, trimmed."""
    s = unicodedata.normalize("NFC", str(raw if raw is not None else "")).translate(_INVISIBLE)
    s = s.replace("\r", " ").replace("\t", " ").replace(" ", " ")
    return re.sub(r" {2,}", " ", s).strip()


def name_key(raw) -> str:
    """Identity key of a channel name within one personal sheet."""
    return clean_name(raw).casefold().lstrip("@").strip()


def loose_key(key: str) -> str:
    """Similarity key (styled letters folded, punctuation removed): report only."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", key).casefold())


def name_problem(raw) -> str | None:
    s = clean_name(raw)
    if not s:
        return "empty"
    if "\n" in s:
        return "several names in one cell"
    low = s.lower()
    if "http" in low or "www." in low or "/" in s:
        return "link instead of name"
    if len(s) > 64:
        return "too long"
    return None


def parse_date(raw, today: date | None = None) -> date | None:
    s = str(raw or "").strip()
    try:
        d = datetime.strptime(s, "%d.%m.%Y").date()
    except ValueError:
        return None
    today = today or date.today()
    if d.year < 2020 or d > today + timedelta(days=7):   # typos like 2206 or 2027
        return None
    return d


def split_tokens(value: str) -> list[str]:
    return [t.strip() for t in re.split(r"[,\n]", value or "") if t.strip()]


_HANDLE_RES = [
    re.compile(r"(?:tiktok|youtube)\.com/@([\w.\-]+)", re.I),
    re.compile(r"instagram\.com/([\w.]+)", re.I),
]
_NOT_HANDLES = {"p", "reel", "reels", "stories", "tv", "share", "explore"}


def link_handles(text: str) -> set[str]:
    keys = set()
    for rx in _HANDLE_RES:
        for m in rx.finditer(text or ""):
            if m.group(1).lower() not in _NOT_HANDLES:
                keys.add(name_key(m.group(1)))
    return keys


# --------------------------------------------------------------------------- #
# Source parsing
# --------------------------------------------------------------------------- #
@dataclass
class Integration:
    source: str
    ref: str               # "<sheet>!<row>" for the report
    blogger: str           # display name
    key: str
    ambassador: str
    when: date | None
    platform: str = ""
    language: str = ""
    games: list[str] = field(default_factory=list)
    link: str = ""


@dataclass
class Issue:
    kind: str
    detail: str
    ref: str = ""


def _header_index(header: list, required: list[str], where: str) -> dict[str, int]:
    cells = [str(h).strip() for h in header]
    idx = {}
    for name in required:
        if name not in cells:
            raise StructureError(f"{where}: column '{name}' not found")
        idx[name] = cells.index(name)
    return idx


def _cell(row: list, i: int) -> str:
    return str(row[i]).strip() if i < len(row) and row[i] is not None else ""


def _integration(source, ref, raw_blogger, ambassador, when, issues, **extra):
    problem = name_problem(raw_blogger)
    if problem:
        if problem != "empty":
            issues.append(Issue("invalid blogger name", f"{problem}: {clean_name(raw_blogger)[:60]!r}", ref))
        return None
    return Integration(source=source, ref=ref, blogger=clean_name(raw_blogger),
                       key=name_key(raw_blogger), ambassador=ambassador.strip(),
                       when=when, **extra)


def parse_ww_integrations(values: list[list], issues: list[Issue], today=None) -> list[Integration]:
    if not values:
        raise StructureError("WW Integrations: sheet is empty")
    ix = _header_index(values[0], ["Release date", "Blogger", "Link", "Ambassador",
                                   "Game", "Platform", "Language"], "WW Integrations")
    out = []
    for n, row in enumerate(values[1:], start=2):
        raw = _cell(row, ix["Blogger"])
        if not raw:
            continue
        ref = f"Integrations!{n}"
        when = parse_date(_cell(row, ix["Release date"]), today)
        if when is None:
            issues.append(Issue("invalid date", _cell(row, ix["Release date"]) or "(empty)", ref))
        game = _cell(row, ix["Game"])
        it = _integration(SRC_WW, ref, raw, _cell(row, ix["Ambassador"]), when, issues,
                          platform=_cell(row, ix["Platform"]), language=_cell(row, ix["Language"]),
                          games=[game] if game else [], link=_cell(row, ix["Link"]))
        if it:
            out.append(it)
    return out


def parse_ww_archive(values: list[list], issues: list[Issue], today=None) -> list[Integration]:
    if not values:
        raise StructureError("WW Archive: sheet is empty")
    ix = _header_index(values[0], ["Week (Mon)", "Blogger", "Ambassador", "Integrations"], "WW Archive")
    out = []
    for n, row in enumerate(values[1:], start=2):
        raw = _cell(row, ix["Blogger"])
        if not raw:
            continue
        count = re.sub(r"[\s ]", "", _cell(row, ix["Integrations"]))
        if not count.isdigit() or int(count) == 0:
            continue  # revenue-only week (old promo code), not an integration
        it = _integration(SRC_WW_ARCHIVE, f"Archive: blogger-week!{n}", raw,
                          _cell(row, ix["Ambassador"]),
                          parse_date(_cell(row, ix["Week (Mon)"]), today), issues)
        if it:
            out.append(it)
    return out


def parse_mm_month(sheet: str, values: list[list], issues: list[Issue], today=None) -> list[Integration]:
    if not values:
        return []
    ix = _header_index(values[0], ["Blogger", "Language", "Platform", "Link to video",
                                   "Video release date", "Content", "Manager"], f"Manual Mode {sheet}")
    out = []
    for n, row in enumerate(values[1:], start=2):
        raw = _cell(row, ix["Blogger"])
        if not raw:
            continue  # empty and "NEW WEEK" separator rows
        it = _integration(SRC_MM, f"{sheet}!{n}", raw, _cell(row, ix["Manager"]),
                          parse_date(_cell(row, ix["Video release date"]), today), issues,
                          platform=_cell(row, ix["Platform"]), language=_cell(row, ix["Language"]),
                          games=split_tokens(_cell(row, ix["Content"])),
                          link=_cell(row, ix["Link to video"]))
        if it:
            out.append(it)
    return out


@dataclass
class PauseEntry:
    ref: str
    label: str
    keys: set[str]
    ambassador: str
    added: date | None


def parse_pause(values: list[list], issues: list[Issue], today=None) -> list[PauseEntry]:
    if not values:
        raise StructureError("PAUSE BLOGGERS: sheet is empty")
    ix = _header_index(values[0], ["Date added", "Blogger", "Channel links", "Ambassador"], "PAUSE BLOGGERS")
    out = []
    for n, row in enumerate(values[1:], start=2):
        blogger = _cell(row, ix["Blogger"])
        links = _cell(row, ix["Channel links"])
        if not blogger and not links:
            continue
        keys = set()
        for part in re.split(r"[/,;\n]", re.sub(r"\([^)]*\)", " ", blogger)):
            if name_problem(part) is None:
                keys.add(name_key(part))
        keys |= link_handles(links)
        for part in re.split(r"[\s,]+", links):  # bare handle instead of a link
            if part and name_problem(part) is None and not re.search(r"\.(com|net|gg|be)\b", part, re.I):
                keys.add(name_key(part))
        keys.discard("")
        ref = f"PAUSE BLOGGERS!{n}"
        if not keys:
            issues.append(Issue("pause entry without usable name", blogger or links, ref))
            continue
        out.append(PauseEntry(ref=ref, label=blogger or links, keys=keys,
                              ambassador=_cell(row, ix["Ambassador"]),
                              added=parse_date(_cell(row, ix["Date added"]), today)))
    return out


@dataclass
class Vocab:
    languages: dict[str, str]
    platforms: dict[str, str]
    content: dict[str, str]
    synonyms: dict[str, dict[str, str]] = field(default_factory=dict)

    def table(self, kind: str) -> dict[str, str]:
        return {"Language": self.languages, "Platform": self.platforms, "Content": self.content}[kind]

    def canonical(self, kind: str, raw: str, ww: bool = False) -> str | None:
        r = raw.strip()
        r = self.synonyms.get(kind, {}).get(r.casefold(), r)
        if kind == "Content" and r.casefold() in WW_GAME_TO_CONTENT:
            r = WW_GAME_TO_CONTENT[r.casefold()]
        if kind == "Content" and ww and r.casefold() in WW_ONLY_GAME_TO_CONTENT:
            r = WW_ONLY_GAME_TO_CONTENT[r.casefold()]
        return self.table(kind).get(r.casefold())


def parse_lists(values: list[list], synonyms: dict | None = None) -> Vocab:
    """SPBBB Lists. synonyms (config) extend DEFAULT_VALUE_SYNONYMS;
    a synonym only works if its target exists in Lists."""
    if not values:
        raise StructureError("SPBBB Lists: sheet is empty")
    ix = _header_index(values[0], ["Languages", "Platforms", "Content"], "SPBBB Lists")

    def column(i):
        return {v.casefold(): v for v in (_cell(r, i) for r in values[1:]) if v}

    merged = {k: dict(v) for k, v in DEFAULT_VALUE_SYNONYMS.items()}
    for k, m in (synonyms or {}).items():
        merged.setdefault(k, {}).update(m)
    syn = {k: {s.casefold(): t for s, t in m.items()} for k, m in merged.items()}
    vocab = Vocab(column(ix["Languages"]), column(ix["Platforms"]), column(ix["Content"]), syn)
    if not (vocab.languages and vocab.platforms and vocab.content):
        raise StructureError("SPBBB Lists: Languages/Platforms/Content are empty")
    return vocab


@dataclass
class SheetRow:
    row: int
    cells: list[str]

    @property
    def channel(self) -> str:
        return self.cells[0]

    def get(self, column: str) -> str:
        return self.cells[COLUMN_INDEX[column]]


@dataclass
class PersonalSheet:
    title: str
    rows: list[SheetRow]
    grid_rows: int
    last_used_row: int


def parse_personal_sheet(title: str, values: list[list], grid_rows: int) -> PersonalSheet:
    """values must be read with valueRenderOption=FORMULA (formulas visible)."""
    if not values:
        raise StructureError(f"SPBBB '{title}': sheet is empty")
    header = [str(c).strip() for c in values[0][:len(SPBBB_HEADER)]]
    if header != SPBBB_HEADER:
        raise StructureError(f"SPBBB '{title}': unexpected header {header}")
    rows, last = [], 1
    for n, raw in enumerate(values[1:], start=2):
        cells = [str(c) if c is not None else "" for c in raw[:len(SPBBB_HEADER)]]
        cells += [""] * (len(SPBBB_HEADER) - len(cells))
        if any(c.strip() for c in cells):
            last = n           # any value in A:J makes the row used
        if cells[0].strip():
            rows.append(SheetRow(n, cells))
    return PersonalSheet(title, rows, grid_rows, last)


def empty_sheet(title: str, grid_rows: int = 2001) -> PersonalSheet:
    return PersonalSheet(title, [], grid_rows, 1)


# --------------------------------------------------------------------------- #
# Value and comment helpers
# --------------------------------------------------------------------------- #
def _equiv(token: str) -> str:
    t = token.strip().casefold()
    return EXISTING_EQUIVALENTS.get(t, t)


def merge_tokens(existing: str, new_tokens: list[str]) -> str | None:
    """Append tokens that are not present yet. None when nothing changes."""
    present = {_equiv(t) for t in split_tokens(existing)}
    add = []
    for t in new_tokens:
        if _equiv(t) not in present:
            present.add(_equiv(t))
            add.append(t)
    if not add:
        return None
    head = existing.rstrip()
    return f"{head}, {', '.join(add)}" if head else ", ".join(add)


def has_pause_mark(comment: str) -> bool:
    return bool(PAUSE_RE.search(comment or ""))


def add_comment_mark(comment: str, mark: str = PAUSE_MARK) -> str | None:
    if has_pause_mark(comment):
        return None
    head = comment.rstrip()
    return f"{head}{COMMENT_SEP}{mark}" if head else mark


# --------------------------------------------------------------------------- #
# Planning
# --------------------------------------------------------------------------- #
@dataclass
class Evidence:
    names: Counter = field(default_factory=Counter)
    name_latest: dict = field(default_factory=dict)
    latest: date | None = None
    sources: set = field(default_factory=set)
    values: dict = field(default_factory=lambda: {k: Counter() for k in INFO_COLUMNS})
    handles: set = field(default_factory=set)
    count: int = 0

    def add(self, it: Integration, vocab: Vocab, unknown: Counter):
        self.count += 1
        self.sources.add(it.source)
        self.names[it.blogger] += 1
        self.handles |= link_handles(it.link)
        if it.when and (it.blogger not in self.name_latest or it.when > self.name_latest[it.blogger]):
            self.name_latest[it.blogger] = it.when
        if it.when and (self.latest is None or it.when > self.latest):
            self.latest = it.when
        for kind, raws in (("Language", split_tokens(it.language)),
                           ("Platform", split_tokens(it.platform)),
                           ("Content", it.games)):
            for raw in raws:
                canon = vocab.canonical(kind, raw, ww=it.source in WW_SOURCES)
                if canon:
                    self.values[kind][canon] += 1
                else:
                    unknown[(kind, raw)] += 1

    @property
    def display_name(self) -> str:
        # Spelling of the most recent integration, then the most frequent one.
        return max(self.names, key=lambda n: (self.name_latest.get(n, date.min), self.names[n], n))

    @property
    def has_ww(self) -> bool:
        return bool(self.sources & WW_SOURCES)

    def tokens(self, kind: str) -> list[str]:
        c = self.values[kind]
        return sorted(c, key=lambda t: (-c[t], t.casefold()))


@dataclass
class RowOp:
    sheet: str
    kind: str                         # "add" | "update"
    key: str
    channel: str
    cells: dict[str, tuple[str, str]]  # column -> (old, new)
    reasons: list[str] = field(default_factory=list)
    latest: date | None = None
    row: int | None = None            # assigned in finalize() for "add"

    def __post_init__(self):
        allowed = WRITABLE_NEW_ROW_COLUMNS if self.kind == "add" else WRITABLE_COLUMNS
        bad = set(self.cells) - allowed
        if bad:
            raise ValueError(f"refusing to write columns {sorted(bad)}")
        if self.kind == "add" and any(old != "" for old, _ in self.cells.values()):
            raise ValueError("new rows may only be written into empty cells")

    @property
    def pause_change(self) -> str | None:
        if "Comment" not in self.cells:
            return None
        old, new = self.cells["Comment"]
        if PAUSE_MARK in old or PAUSE_MARK not in new:
            raise ValueError("only adding the pause mark is allowed")
        return "mark"


@dataclass
class Plan:
    ops: list[RowOp]
    report: dict
    deferred: list[RowOp] = field(default_factory=list)


class AmbassadorResolver:
    def __init__(self, sheet_titles, aliases: dict[str, str] | None = None):
        self.by_lower = {t.casefold(): t for t in sheet_titles if t not in SERVICE_SHEETS}
        self.aliases = {}
        configured = aliases or {}
        for src, dst in {**CONFIRMED_ALIASES, **configured}.items():
            if dst.casefold() not in self.by_lower:
                if src not in configured:
                    continue  # built-in alias whose sheet is absent (e.g. in tests)
                raise StructureError(f"alias '{src}' points to missing sheet '{dst}'")
            self.aliases[src.strip().casefold()] = self.by_lower[dst.casefold()]

    def resolve(self, ambassador: str) -> tuple[str | None, str]:
        a = (ambassador or "").strip()
        if not a:
            return None, "empty ambassador"
        if "," in a or "/" in a:
            return None, "several ambassadors in one cell"
        if a.casefold() in self.aliases:
            return self.aliases[a.casefold()], ""
        if a.casefold() in self.by_lower:
            return self.by_lower[a.casefold()], ""
        return None, "no personal sheet"


def _mask(value: str) -> str:
    v = value.strip()
    return v if len(v) <= 8 else f"{v[:4]}…{v[-4:]}"


def _distinct_index(groups) -> dict[str, list[set[str]]]:
    """Config "distinct_names": [{"sheet": "Alex" | "*", "names": [...]}, ...]."""
    out: dict[str, list[set[str]]] = defaultdict(list)
    for g in groups or []:
        out[g.get("sheet", "*")].append({name_key(n) for n in g.get("names", [])})
    return out


def build_plan(
    sheets: dict[str, PersonalSheet],
    integrations: list[Integration],
    pause: list[PauseEntry],
    vocab: Vocab,
    aliases: dict[str, str] | None = None,
    distinct_names=None,
    auto_marked: set[tuple[str, str]] | None = None,
    issues: list[Issue] | None = None,
) -> Plan:
    issues = list(issues or [])
    auto_marked = auto_marked or set()
    resolver = AmbassadorResolver(sheets, aliases)
    distinct = _distinct_index(distinct_names)
    unknown_values: Counter = Counter()
    unmapped: dict[str, dict] = defaultdict(lambda: {"integrations": 0, "bloggers": set(), "reason": "",
                                                     "latest": None})
    report: dict = defaultdict(list)

    def confirmed_distinct(sheet: str, a: str, b: str) -> bool:
        return any({a, b} <= g for g in distinct.get(sheet, []) + distinct.get("*", []))

    # Evidence per (sheet, key), only from integrations of that ambassador.
    evidence: dict[tuple[str, str], Evidence] = defaultdict(Evidence)
    all_keys: dict[str, set[str]] = defaultdict(set)    # key -> raw ambassadors (any)
    for it in integrations:
        all_keys[it.key].add(it.ambassador or "(empty)")
        sheet, why = resolver.resolve(it.ambassador)
        if not sheet:
            u = unmapped[it.ambassador or "(empty)"]
            u["integrations"] += 1
            u["bloggers"].add(it.key)
            u["reason"] = why
            if it.when and (u["latest"] is None or it.when > u["latest"]):
                u["latest"] = it.when
            continue
        evidence[(sheet, it.key)].add(it, vocab, unknown_values)

    # Index of existing rows.
    index: dict[str, dict[str, list[SheetRow]]] = {}
    loose: dict[str, dict[str, set[str]]] = {}
    for title, sh in sheets.items():
        idx: dict[str, list[SheetRow]] = defaultdict(list)
        lo: dict[str, set[str]] = defaultdict(set)
        for r in sh.rows:
            k = name_key(r.channel)
            idx[k].append(r)
            lo[loose_key(k)].add(k)
        index[title], loose[title] = idx, lo
        for k, rows in idx.items():
            if len(rows) > 1:
                report["duplicates_same_sheet"].append(
                    {"sheet": title, "names": [r.channel for r in rows], "rows": [r.row for r in rows]})
        for lk, ks in lo.items():
            ks = sorted(ks)
            if len(ks) > 1 and lk and not all(confirmed_distinct(title, a, b)
                                              for i, a in enumerate(ks) for b in ks[i + 1:]):
                report["near_duplicates_same_sheet"].append(
                    {"sheet": title, "names": sorted({r.channel for k in ks for r in idx[k]})})

    # Pause lookup.
    pause_by_key: dict[str, list[PauseEntry]] = defaultdict(list)
    for p in pause:
        for k in p.keys:
            pause_by_key[k].append(p)
    matched_pause: set[str] = set()

    def pause_change(sheet: str, key: str, comment: str, ev: Evidence | None) -> tuple[str, str] | None:
        entries = pause_by_key.get(key, [])
        if entries:
            for e in entries:
                matched_pause.add(e.ref)
            if has_pause_mark(comment):
                return None                                    # never duplicate
            listing = {resolver.resolve(e.ambassador)[0] for e in entries}
            ww_here = bool(ev and ev.has_ww)
            base = {"sheet": sheet, "blogger": key, "pause": ", ".join(e.ref for e in entries)}
            if sheet not in listing and not ww_here:
                report["pause_other_direction_not_marked"].append(base)
                return None
            if len(key) < MIN_PAUSE_KEY_LEN:
                report["pause_ambiguous"].append({**base, "why": "name too short to match safely"})
                return None
            dates = [e.added for e in entries if e.added]
            if not dates and ev and ev.latest:
                report["pause_ambiguous"].append({**base, "why": "pause date missing or invalid"})
                return None
            if dates and ev and ev.latest and ev.latest > max(dates):
                report["pause_conflict_active_after_pause"].append(
                    {**base, "paused": str(max(dates)), "last_integration": str(ev.latest),
                     "sources": sorted(ev.sources)})
                return None
            new = add_comment_mark(comment)
            return (comment, new) if new is not None else None
        if has_pause_mark(comment):   # not in PAUSE BLOGGERS any more (or set by hand): kept
            kind = "pause_auto_mark_kept_entry_gone" if (sheet, key) in auto_marked else "pause_mark_kept_not_in_list"
            report[kind].append({"sheet": sheet, "blogger": key})
        return None

    ops: list[RowOp] = []
    # Loose keys shared by several new names on one sheet.
    new_loose: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for (sheet, key) in evidence:
        if key not in index[sheet] and loose_key(key):
            new_loose[sheet][loose_key(key)].add(key)

    def info_cells(row: SheetRow, ev: Evidence, sheet: str) -> dict:
        cells = {}
        for kind in INFO_COLUMNS:
            cur = row.get(kind)
            if cur.startswith("="):
                report["skipped_formula_cells"].append({"sheet": sheet, "row": row.row, "column": kind})
                continue
            new = merge_tokens(cur, ev.tokens(kind))
            if new is not None:
                cells[kind] = (cur, new)
        return cells

    # Existing rows and new rows backed by evidence.
    for (sheet, key), ev in sorted(evidence.items()):
        if any(loose_key(h) != loose_key(key) for h in ev.handles):
            report["payee_label_covers_other_accounts"].append(
                {"sheet": sheet, "blogger": ev.display_name, "link_handles": sorted(ev.handles)})
        existing = index[sheet].get(key, [])
        if len(existing) > 1:
            report["skipped_duplicate_rows"].append({"sheet": sheet, "blogger": key})
            continue
        if existing:
            row = existing[0]
            cells, reasons = info_cells(row, ev, sheet), []
            if row.get("Comment").startswith("="):
                report["skipped_formula_cells"].append({"sheet": sheet, "row": row.row, "column": "Comment"})
            else:
                pc = pause_change(sheet, key, row.get("Comment"), ev)
                if pc:
                    cells["Comment"] = pc
                    reasons.append("pause")
            if cells:
                op = RowOp(sheet, "update", key, row.channel, cells, reasons, ev.latest)
                op.row = row.row
                ops.append(op)
            continue

        lk = loose_key(key)
        similar = set()
        if lk:
            for k in loose[sheet].get(lk, set()) | new_loose[sheet].get(lk, set()):
                if k != key and not confirmed_distinct(sheet, key, k):
                    if k in index[sheet]:
                        similar |= {r.channel for r in index[sheet][k]}
                    else:
                        similar.add(evidence[(sheet, k)].display_name + " (new)")
        if similar:
            report["held_near_duplicate"].append(
                {"sheet": sheet, "new": ev.display_name, "similar": sorted(similar)})
            continue
        cells = {"Channel": ("", ev.display_name)}
        for kind in INFO_COLUMNS:
            toks = ev.tokens(kind)
            if toks:
                cells[kind] = ("", ", ".join(toks))
        reasons = [f"{ev.count} integration(s): {', '.join(sorted(ev.sources))}"]
        pc = pause_change(sheet, key, "", ev)
        if pc:
            cells["Comment"] = pc
            reasons.append("pause")
        ops.append(RowOp(sheet, "add", key, ev.display_name, cells, reasons, ev.latest))

    # Existing rows without evidence: pause marks only.
    for title, idx in index.items():
        for key, rows in idx.items():
            if (title, key) in evidence or len(rows) != 1:
                continue
            row = rows[0]
            if row.get("Comment").startswith("="):
                continue
            pc = pause_change(title, key, row.get("Comment"), None)
            if pc:
                op = RowOp(title, "update", key, row.channel, {"Comment": pc},
                           ["pause"])
                op.row = row.row
                ops.append(op)

    # New rows for bloggers already present on other sheets (second ambassador,
    # transfer, or a different person with the same name: never merged).
    elsewhere = Counter()
    for op in ops:
        if op.kind == "add":
            for other in index:
                if other != op.sheet and op.key in index[other]:
                    elsewhere[(op.sheet, other)] += 1
    report["new_rows_for_names_on_other_sheets"] = [
        {"new_on": a, "already_on": b, "count": n} for (a, b), n in elsewhere.most_common()]

    report["unmapped_ambassadors"] = [
        {"ambassador": a, "integrations": u["integrations"], "bloggers": len(u["bloggers"]),
         "last_integration": str(u["latest"]) if u["latest"] else "", "reason": u["reason"]}
        for a, u in sorted(unmapped.items(), key=lambda x: -x[1]["integrations"])
    ]
    report["unknown_values"] = [
        {"column": k, "value": v, "count": n} for (k, v), n in unknown_values.most_common()
    ]
    # Pause entries that matched nothing on the personal sheets.
    all_loose: dict[str, set[str]] = defaultdict(set)
    for k in all_keys:
        all_loose[loose_key(k)].add(k)
    for p in pause:
        if p.ref in matched_pause:
            continue
        found = {k: sorted(all_keys[k]) for k in p.keys if k in all_keys}
        similar = sorted({k2 for k in p.keys for k2 in all_loose.get(loose_key(k), set())} - set(found))
        report["pause_entries_not_matched"].append({
            "pause": p.ref, "label": p.label, "ambassador": p.ambassador,
            "integrations_by": found,          # e.g. only ambassadors without a sheet
            "similar_names_in_integrations": similar,
        })
    sheets_per_key: dict[str, set[str]] = defaultdict(set)
    for (sheet, key) in evidence:
        sheets_per_key[key].add(sheet)
    report["bloggers_with_several_ambassadors"] = sum(1 for s in sheets_per_key.values() if len(s) > 1)
    report["shared_payment_details"] = _shared_payment_details(sheets)
    report["issues"] = [{"kind": i.kind, "detail": i.detail, "ref": i.ref} for i in issues]
    return Plan(ops=ops, report=dict(report))


def _shared_payment_details(sheets: dict[str, PersonalSheet]) -> list[dict]:
    """Same Sp ID / wallet / PayPal on different channel names (masked). Information only."""
    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    for sh in sheets.values():
        for r in sh.rows:
            for col in ("Sp ID", "USDT-TRC20", "PayPal"):
                for v in split_tokens(r.get(col)):
                    owners[(col, v.casefold())].add(clean_name(r.channel))
    out = []
    for (col, v), names in owners.items():
        if len({name_key(n) for n in names}) > 1:
            out.append({"column": col, "value": _mask(v), "channels": sorted(names)})
    out.sort(key=lambda x: -len(x["channels"]))
    return out


def finalize(plan: Plan, sheets: dict[str, PersonalSheet], max_rows: int | None,
             only_sheets: set[str] | None = None) -> Plan:
    """Apply the per-run limit and assign row numbers to new rows.

    Every run recomputes the plan from the current sheets, so whatever is
    deferred here is picked up by the next run.
    """
    def priority(op: RowOp):
        pause_first = 0 if op.pause_change else 1
        kind = 0 if op.kind == "add" else 1
        return (pause_first, kind, -(op.latest or date.min).toordinal(), op.sheet, op.key)

    ordered = sorted((op for op in plan.ops if not only_sheets or op.sheet in only_sheets), key=priority)
    chosen = ordered if max_rows is None else ordered[:max_rows]
    deferred = [] if max_rows is None else ordered[max_rows:]

    next_row = {t: sh.last_used_row + 1 for t, sh in sheets.items()}
    final = []
    for op in sorted(chosen, key=lambda o: (o.sheet, o.kind != "add", o.channel.casefold())):
        if op.kind == "add":
            row = next_row[op.sheet]
            if row > sheets[op.sheet].grid_rows:
                plan.report.setdefault("no_free_rows", []).append({"sheet": op.sheet, "blogger": op.channel})
                continue
            op.row = row
            next_row[op.sheet] = row + 1
        final.append(op)
    plan.ops = final
    plan.deferred = deferred
    return plan


def summarize(ops: list[RowOp]) -> dict[str, Counter]:
    per_sheet: dict[str, Counter] = defaultdict(Counter)
    for op in ops:
        c = per_sheet[op.sheet]
        if op.kind == "add":
            c["new rows"] += 1
        for col in op.cells:
            if op.kind == "update" and col in INFO_COLUMNS:
                c[f"{col} extended"] += 1
        if op.pause_change == "mark":
            c["pause marked"] += 1
    return per_sheet


# --------------------------------------------------------------------------- #
# One-off sheet setup (requests only; executed by tools/spbbb_fill.py)
# --------------------------------------------------------------------------- #
PAUSE_COLOR = {"red": 0.91764706, "green": 0.6, "blue": 0.6}   # as "(-!)" in Manual Mode


def formula_separator(locale: str) -> str:
    """Argument separator Google Sheets uses in formulas for the spreadsheet locale."""
    lang = (locale or "en_US").split("_")[0].lower()
    dot_decimal = {"en", "ja", "zh", "ko", "th", "he", "iw", "hi", "ms", "fil", "ga", "sw"}
    return "," if lang in dot_decimal and locale != "en_ZA" else ";"


def pause_rule_formula(sep: str) -> str:
    """Case-insensitive, also matches manual spellings such as "(pause)" or "( PAUSE )"."""
    return f'=REGEXMATCH($J2{sep} "(?i)\\(\\s*pause\\s*\\)")'


def pause_format_requests(sheet_meta: list[dict], sep: str) -> tuple[list[dict], list[str]]:
    """addConditionalFormatRule for personal sheets that have no PAUSE rule yet.

    sheet_meta: [{"sheetId", "title", "rowCount", "conditionalFormats": [...]}]
    Existing rules are kept; the new rule goes first so it wins over them.
    Returns (requests, titles_already_configured).
    """
    requests, skipped = [], []
    for s in sheet_meta:
        if s["title"] in SERVICE_SHEETS:
            continue
        formulas = [v.get("userEnteredValue", "")
                    for rule in s.get("conditionalFormats", [])
                    for v in rule.get("booleanRule", {}).get("condition", {}).get("values", [])]
        if any("PAUSE" in f.upper() for f in formulas):
            skipped.append(s["title"])
            continue
        requests.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [{"sheetId": s["sheetId"], "startRowIndex": 1, "endRowIndex": s["rowCount"],
                        "startColumnIndex": 0, "endColumnIndex": len(SPBBB_HEADER)}],
            "booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                          "values": [{"userEnteredValue": pause_rule_formula(sep)}]},
                            "format": {"backgroundColor": PAUSE_COLOR}},
        }}})
    return requests, skipped


def new_sheet_requests(template: dict, title: str, new_sheet_id: int) -> list[dict]:
    """Requests that create an empty personal sheet shaped like the template.

    template: {"sheetId", "rowCount", "columnCount", "frozenRowCount",
               "frozenColumnCount", "columnWidths": [px, ...], "tabColor"?,
               "protectedRanges": [...]}
    Only the header row is copied with values; rows 2.. get formats (without
    hyperlinks), data validation (dropdowns, copied explicitly) and conditional
    formatting, but no values, formulas or links. Protected ranges of
    the template are recreated on the new sheet with the same settings.
    """
    t_id, rows, cols = template["sheetId"], template["rowCount"], template["columnCount"]
    props = {"sheetId": new_sheet_id, "title": title, "gridProperties": {
        "rowCount": rows, "columnCount": cols,
        "frozenRowCount": template.get("frozenRowCount", 0),
        "frozenColumnCount": template.get("frozenColumnCount", 0)}}
    if template.get("tabColor"):
        props["tabColor"] = template["tabColor"]

    def rng(sheet_id, r0, r1):
        return {"sheetId": sheet_id, "startRowIndex": r0, "endRowIndex": r1,
                "startColumnIndex": 0, "endColumnIndex": cols}

    reqs = [
        {"addSheet": {"properties": props}},
        {"copyPaste": {"source": rng(t_id, 0, 1), "destination": rng(new_sheet_id, 0, 1),
                       "pasteType": "PASTE_NORMAL"}},
        {"copyPaste": {"source": rng(t_id, 1, rows), "destination": rng(new_sheet_id, 1, rows),
                       "pasteType": "PASTE_FORMAT"}},
        # PASTE_FORMAT also carries explicit hyperlinks (textFormat.link): clear only that field.
        {"repeatCell": {"range": rng(new_sheet_id, 1, rows), "cell": {"userEnteredFormat": {"textFormat": {}}},
                        "fields": "userEnteredFormat.textFormat.link"}},
        # Dropdowns explicitly (strict flag, Lists ranges and all), not left to PASTE_FORMAT.
        {"copyPaste": {"source": rng(t_id, 1, rows), "destination": rng(new_sheet_id, 1, rows),
                       "pasteType": "PASTE_DATA_VALIDATION"}},
        {"copyPaste": {"source": rng(t_id, 0, rows), "destination": rng(new_sheet_id, 0, rows),
                       "pasteType": "PASTE_CONDITIONAL_FORMATTING"}},
    ]
    for i, px in enumerate(template.get("columnWidths", [])):
        if px:
            reqs.append({"updateDimensionProperties": {
                "range": {"sheetId": new_sheet_id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
                "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    for pr in template.get("protectedRanges", []):
        reqs.append({"addProtectedRange": {"protectedRange": copy_protected_range(pr, t_id, new_sheet_id)}})
    return reqs


def copy_protected_range(pr: dict, template_id: int, new_sheet_id: int) -> dict:
    """Same protection on the new sheet. Ranges bound to named ranges are refused."""
    if "namedRangeId" in pr or pr.get("range", {}).get("sheetId", template_id) != template_id:
        raise StructureError(f"protected range '{pr.get('description', '')}' cannot be copied automatically")

    def retarget(r):
        r = {k: v for k, v in r.items() if k != "sheetId"}
        r["sheetId"] = new_sheet_id
        return r

    out = {"range": retarget(pr["range"]), "warningOnly": bool(pr.get("warningOnly"))}
    if pr.get("description"):
        out["description"] = pr["description"]
    if pr.get("unprotectedRanges"):
        out["unprotectedRanges"] = [retarget(r) for r in pr["unprotectedRanges"]]
    if not out["warningOnly"] and pr.get("editors"):
        out["editors"] = {k: v for k, v in pr["editors"].items() if k in ("users", "groups", "domainUsersCanEdit")}
    return out


def lists_additions(lists_values: list[list], names: list[str],
                    columns=("All Managers", "Active Managers")) -> list[tuple[str, int, str]]:
    """(column letter, row, value) cells to append to SPBBB Lists below the last value of
    each column; existing values are skipped. Only the first occurrence of a header is used."""
    header = [str(h).strip() for h in (lists_values[0] if lists_values else [])]
    out = []
    for col_name in columns:
        if col_name not in header:
            raise StructureError(f"SPBBB Lists: column '{col_name}' not found")
        ci = header.index(col_name)
        col = [_cell(r, ci) for r in lists_values[1:]]
        present = {v.casefold() for v in col if v}
        row = 2 + max((i for i, v in enumerate(col) if v), default=-1) + 1
        for name in names:
            if name.casefold() in present:
                continue
            out.append((chr(ord("A") + ci), row, name))
            present.add(name.casefold())
            row += 1
    return out
