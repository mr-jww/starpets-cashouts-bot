"""Tests for the SPBBB auto-fill planner and the guarded writer.

Run: python -m unittest tests.test_spbbb_fill
All names, ids and addresses below are synthetic.
"""

import json
import os
import tempfile
import unittest
from datetime import date

from services import spbbb_planner as P
from tools import spbbb_fill as T

H = P.SPBBB_HEADER
MARK = P.PAUSE_MARK
LISTS = [
    ["All Managers", "Active Managers", "Languages", "Platforms", "Content", "Payment Methods"],
    ["Ann", "Ann", "English", "TikTok", "AM", "Site"],
    ["Bob", "Bob", "Spanish", "YouTube", "MM2", "USDT-TRC20"],
    ["Old", "", "Turkish", "Instagram", "SaB", "PayPal"],
    ["", "", "Filipino", "", "GaG", ""],
    ["", "", "Italian", "", "", ""],
]
VOCAB = P.parse_lists(LISTS)
WW_HEAD = ["Release date", "Week (Mon)", "Month", "Blogger", "Link", "Ambassador", "Game",
           "Integration type", "Platform", "Language"]
MM_HEAD = ["Blogger", "Language", "Platform", "Link to video", "Status", "Video release date",
           "Number of views", "Rate", "Price", "Payment method", "Payment status", "Content",
           "Manager", "Comment"]
PAUSE_HEAD = ["Date added", "Blogger", "Channel links", "Discord", "Ambassador", "Reason", "Extra"]
ARCH_HEAD = ["Week (Mon)", "Month", "Blogger", "Ambassador", "Integrations"]
TODAY = date(2026, 11, 28)


def row(channel, sp="", usdt="", paypal="", method="", lang="", plat="", content="", old="", comment=""):
    return [channel, sp, usdt, paypal, method, lang, plat, content, old, comment]


def sheet(title, *rows, grid=50):
    return P.parse_personal_sheet(title, [H] + list(rows), grid)


def ww(d, blogger, amb, game="Adopt Me", plat="TikTok", lang="English", link=""):
    return [d, "", "", blogger, link, amb, game, "", plat, lang]


def mm(d, blogger, mgr, content="BF", plat="YouTube", lang="English"):
    return [blogger, lang, plat, "", "published", d, "", "", "", "", "", content, mgr, ""]


def integrations(ww_rows=(), mm_rows=(), archive_rows=()):
    issues = []
    out = P.parse_ww_integrations([WW_HEAD] + list(ww_rows), issues, today=TODAY)
    out += P.parse_mm_month("November", [MM_HEAD] + list(mm_rows), issues, today=TODAY)
    out += P.parse_ww_archive([ARCH_HEAD] + list(archive_rows), issues, today=TODAY)
    return out


def pause_list(*rows):
    return P.parse_pause([PAUSE_HEAD] + list(rows), [], today=TODAY)


def plan(sheets, its, pause=(), max_rows=None, vocab=VOCAB, **kw):
    sheets = {s.title: s for s in sheets}
    p = P.build_plan(sheets, its, list(pause), vocab, **kw)
    return P.finalize(p, sheets, max_rows)


def apply_in_memory(sheets, p):
    """Apply a plan to parsed sheets the way the writer would (cell by cell)."""
    out = []
    for s in sheets:
        grid = [H] + [[""] * 10 for _ in range(s.last_used_row - 1)]
        for r in s.rows:
            grid[r.row - 1] = list(r.cells)
        for op in p.ops:
            if op.sheet != s.title:
                continue
            while len(grid) < op.row:
                grid.append([""] * 10)
            for col, (_old, new) in op.cells.items():
                grid[op.row - 1][P.COLUMN_INDEX[col]] = new
        out.append(P.parse_personal_sheet(s.title, grid, s.grid_rows))
    return out


def ops_for(p, title):
    return [op for op in p.ops if op.sheet == title]


class NamesTest(unittest.TestCase):
    def test_key_normalises_technical_differences_only(self):
        self.assertEqual(P.name_key("  @Abc​  "), "abc")
        self.assertEqual(P.name_key("ABC"), P.name_key("abc"))
        self.assertNotEqual(P.name_key("abc_"), P.name_key("abc"))
        self.assertNotEqual(P.name_key("𝐁𝐄𝐍"), P.name_key("ben"))   # styled letters are not folded
        self.assertEqual(P.loose_key("𝐁𝐄𝐍"), P.loose_key("ben"))     # ... but reported as similar

    def test_invalid_names(self):
        self.assertEqual(P.name_problem("https://tiktok.com/@x"), "link instead of name")
        self.assertEqual(P.name_problem("a\nb"), "several names in one cell")
        self.assertIsNone(P.name_problem("good.name_1"))

    def test_link_handles_ignore_path_words(self):
        self.assertEqual(P.link_handles("https://www.instagram.com/reel/abc"), set())
        self.assertEqual(P.link_handles("https://www.tiktok.com/@Some.One/video/1"), {"some.one"})


class AddTest(unittest.TestCase):
    def test_new_blogger_added_with_confirmed_info_and_no_payment(self):
        ann = sheet("Ann", row("old1", sp="SP1", method="Site"))
        its = integrations(ww_rows=[ww("03.11.2026", "NewOne", "Ann", "MM2 Swap", "YouTube", "Spanish")])
        [op] = plan([ann], its).ops
        self.assertEqual((op.kind, op.row), ("add", 3))
        self.assertEqual({c: n for c, (_o, n) in op.cells.items()},
                         {"Channel": "NewOne", "Language": "Spanish", "Platform": "YouTube", "Content": "MM2"})

    def test_repeated_integrations_give_one_row_with_latest_spelling(self):
        its = integrations(ww_rows=[ww("01.11.2026", "blogger", "Ann"),
                                    ww("10.11.2026", "Blogger", "Ann", plat="YouTube"),
                                    ww("05.11.2026", " blogger ", "Ann")])
        [op] = plan([sheet("Ann")], its).ops
        self.assertEqual(op.channel, "Blogger")
        self.assertEqual(op.cells["Platform"][1], "TikTok, YouTube")

    def test_several_ambassadors_get_a_row_each(self):
        its = integrations(ww_rows=[ww("01.11.2026", "multi", "Ann")],
                           mm_rows=[mm("02.11.2026", "multi", "Bob", content="SaB")])
        p = plan([sheet("Ann"), sheet("Bob")], its)
        self.assertEqual(ops_for(p, "Ann")[0].cells["Content"][1], "AM")
        self.assertEqual(ops_for(p, "Bob")[0].cells["Content"][1], "SaB")

    def test_transfer_adds_to_new_sheet_and_keeps_old_row(self):
        ann = sheet("Ann", row("mover", sp="SP9", lang="English", plat="TikTok", content="AM"))
        its = integrations(archive_rows=[["06.07.2026", "7", "mover", "Ann", "3"]],
                           ww_rows=[ww("10.11.2026", "mover", "Bob")])
        p = plan([ann, sheet("Bob")], its)
        self.assertEqual(ops_for(p, "Ann"), [])
        [add] = ops_for(p, "Bob")
        self.assertEqual(add.kind, "add")
        self.assertFalse(set(add.cells) & P.PAYMENT_COLUMNS)  # SP9 is not copied

    def test_returning_blogger_is_not_added_twice(self):
        ann = sheet("Ann", row("back", lang="English", plat="TikTok", content="AM"))
        its = integrations(archive_rows=[["02.02.2026", "2", "back", "Ann", "1"]],
                           ww_rows=[ww("20.11.2026", "BACK", "Ann")])
        self.assertEqual(plan([ann], its).ops, [])

    def test_archive_weeks_without_integrations_are_ignored(self):
        its = integrations(archive_rows=[["02.02.2026", "2", "promo_only", "Ann", "0"]])
        self.assertEqual(plan([sheet("Ann")], its).ops, [])

    def test_same_name_on_other_sheet_is_not_matched_or_copied(self):
        ann = sheet("Ann", row("twin", sp="SP1", paypal="a@b.c", plat="TikTok"))
        its = integrations(ww_rows=[ww("03.11.2026", "twin", "Bob", plat="YouTube")])
        p = plan([ann, sheet("Bob")], its)
        self.assertEqual(ops_for(p, "Ann"), [])     # Ann's row is not extended with YouTube
        [add] = ops_for(p, "Bob")
        self.assertEqual(add.cells["Platform"][1], "YouTube")
        self.assertEqual(p.report["new_rows_for_names_on_other_sheets"][0]["already_on"], "Ann")

    def test_payee_label_with_other_account_handles_is_reported(self):
        its = integrations(ww_rows=[ww("03.11.2026", "lbl", "Ann", link="https://www.tiktok.com/@other_acc/video/1")])
        p = plan([sheet("Ann")], its)
        self.assertEqual(p.report["payee_label_covers_other_accounts"][0]["link_handles"], ["other_acc"])

    def test_styled_unicode_name_is_not_merged_but_held(self):
        ann = sheet("Ann", row("ben"))
        its = integrations(ww_rows=[ww("03.11.2026", "𝐁𝐄𝐍", "Ann", plat="YouTube")])
        p = plan([ann], its)
        self.assertEqual(p.ops, [])                 # neither merged into "ben" nor added blindly
        self.assertEqual(p.report["held_near_duplicate"][0]["similar"], ["ben"])

    def test_near_duplicate_is_held_unless_confirmed_distinct(self):
        ann = sheet("Ann", row("fusiiio_"))
        its = integrations(ww_rows=[ww("03.11.2026", "fusiiio", "Ann")])
        p = plan([ann], its)
        self.assertEqual(p.ops, [])
        self.assertEqual(p.report["held_near_duplicate"][0]["similar"], ["fusiiio_"])
        p = plan([ann], its, distinct_names=[{"sheet": "Ann", "names": ["fusiiio", "fusiiio_"]}])
        self.assertEqual([op.channel for op in p.ops], ["fusiiio"])
        p = plan([ann], its, distinct_names=[{"sheet": "Bob", "names": ["fusiiio", "fusiiio_"]}])
        self.assertEqual(p.ops, [])                 # confirmation is per sheet

    def test_similar_new_names_are_all_held(self):
        its = integrations(ww_rows=[ww("03.11.2026", "mary0", "Ann"), ww("04.11.2026", "mary.0", "Ann")])
        p = plan([sheet("Ann")], its)
        self.assertEqual(p.ops, [])
        self.assertEqual(len(p.report["held_near_duplicate"]), 2)

    def test_duplicate_rows_on_one_sheet_are_reported_not_touched(self):
        ann = sheet("Ann", row("dup"), row("Dup"))
        its = integrations(ww_rows=[ww("03.11.2026", "dup", "Ann", plat="YouTube")])
        p = plan([ann], its)
        self.assertEqual(p.ops, [])
        self.assertEqual(len(p.report["duplicates_same_sheet"]), 1)


class AmbassadorTest(unittest.TestCase):
    def test_unmapped_and_ambiguous_ambassadors_are_reported(self):
        its = integrations(ww_rows=[ww("03.11.2026", "x1", "annx"), ww("03.11.2026", "x2", "")],
                           mm_rows=[mm("03.11.2026", "x3", "Ann, Bob")])
        p = plan([sheet("Ann"), sheet("Bob")], its)
        self.assertEqual(p.ops, [])
        reasons = {u["ambassador"]: u["reason"] for u in p.report["unmapped_ambassadors"]}
        self.assertEqual(reasons["annx"], "no personal sheet")
        self.assertEqual(reasons["Ann, Bob"], "several ambassadors in one cell")

    def test_confirmed_aliases_and_case_insensitive_names(self):
        its = integrations(ww_rows=[ww("03.11.2026", "a", "vojtixx"), ww("03.11.2026", "b", "MaxSP"),
                                    ww("03.11.2026", "c", "MAX"), ww("03.11.2026", "d", "MaxRU")])
        p = plan([sheet("Vojtěch"), sheet("Max"), sheet("MaxRU")], its)
        self.assertEqual(sorted((op.sheet, op.channel) for op in p.ops),
                         [("Max", "b"), ("Max", "c"), ("MaxRU", "d"), ("Vojtěch", "a")])

    def test_configured_alias_to_missing_sheet_fails(self):
        with self.assertRaises(P.StructureError):
            plan([sheet("Ann")], [], aliases={"x": "Nobody"})

    def test_assumed_new_sheet_receives_its_bloggers(self):
        its = integrations(mm_rows=[mm("03.11.2026", "lite1", "Entiti")])
        p = plan([sheet("Ann"), P.empty_sheet("Entiti")], its)
        self.assertEqual([(op.sheet, op.row) for op in p.ops], [("Entiti", 2)])


class InfoTest(unittest.TestCase):
    def test_existing_values_kept_and_only_new_confirmed_appended(self):
        ann = sheet("Ann", row("b1", lang="English, Sp", plat="TikTok", content="AM, GAG"))
        its = integrations(
            ww_rows=[ww("03.11.2026", "b1", "Ann", "MM2", "Instagram", "Spanish"),
                     ww("04.11.2026", "b1", "Ann", "Halloween Event", "X", "Georgian")],
            mm_rows=[mm("05.11.2026", "b1", "Ann", content="GaG, SaB", plat="TikTok", lang="Turkish")])
        [op] = plan([ann], its).ops
        self.assertEqual(op.cells["Language"], ("English, Sp", "English, Sp, Turkish"))
        self.assertEqual(op.cells["Platform"], ("TikTok", "TikTok, Instagram"))
        self.assertEqual(op.cells["Content"], ("AM, GAG", "AM, GAG, MM2, SaB"))

    def test_unknown_values_reported_not_written(self):
        its = integrations(ww_rows=[ww("03.11.2026", "b2", "Ann", "Halloween Event", "Pinterest", "Georgian")])
        p = plan([sheet("Ann")], its)
        [op] = p.ops
        self.assertEqual(set(op.cells), {"Channel"})
        unknown = {(u["column"], u["value"]) for u in p.report["unknown_values"]}
        self.assertEqual(unknown, {("Content", "Halloween Event"), ("Platform", "Pinterest"), ("Language", "Georgian")})

    def test_value_synonyms_from_config_only_map_to_existing_list_values(self):
        vocab = P.parse_lists(LISTS, {"Language": {"Fillipono": "Filipino"}, "Platform": {"X": "Twitter"}})
        its = integrations(ww_rows=[ww("03.11.2026", "b2", "Ann", plat="X", lang="Fillipono")])
        [op] = plan([sheet("Ann")], its, vocab=vocab).ops
        self.assertEqual(op.cells["Language"][1], "Filipino")
        self.assertNotIn("Platform", op.cells)      # "Twitter" is not in Lists

    def test_default_synonyms_and_instant_sell_rule(self):
        lists = [r[:] for r in LISTS]
        lists[4][3] = "X"
        vocab = P.parse_lists(lists)
        its = integrations(ww_rows=[ww("03.11.2026", "w1", "Ann", "Instant Sell", "X", "Fillipono")],
                           mm_rows=[mm("03.11.2026", "m1", "Ann", content="Instant Sell", plat="x.com")])
        p = plan([sheet("Ann")], its, vocab=vocab)
        cells = {op.channel: {c: n for c, (_o, n) in op.cells.items()} for op in p.ops}
        self.assertEqual(cells["w1"], {"Channel": "w1", "Language": "Filipino", "Platform": "X", "Content": "MM2"})
        self.assertNotIn("Content", cells["m1"])              # Instant Sell -> MM2 is a WW rule only
        self.assertEqual(cells["m1"]["Platform"], "X")

    def test_formula_cells_are_never_planned(self):
        ann = sheet("Ann", row("f1", plat="=X1", comment="=Y1"))
        its = integrations(ww_rows=[ww("03.11.2026", "f1", "Ann", plat="YouTube", lang="")])
        p = plan([ann], its, pause_list(["01.10.2026", "f1xx", "", "", "Ann", ""]))
        [op] = p.ops
        self.assertEqual(set(op.cells), {"Content"})
        self.assertEqual(len(p.report["skipped_formula_cells"]), 2)

    def test_merge_tokens(self):
        self.assertIsNone(P.merge_tokens("English", ["english"]))
        self.assertEqual(P.merge_tokens("", ["A", "B"]), "A, B")
        self.assertEqual(P.merge_tokens("Italy", ["Italian", "Spanish"]), "Italy, Spanish")


class PauseTest(unittest.TestCase):
    P1 = ["01.10.2026", "bad / bad_alt (old)", "https://www.tiktok.com/@bad_tt", "", "Ann", "reason"]

    def test_comment_helpers(self):
        self.assertEqual(P.add_comment_mark(""), MARK)
        self.assertEqual(P.add_comment_mark("note"), "note + (PAUSE)")
        self.assertIsNone(P.add_comment_mark("note + (PAUSE)"))
        self.assertIsNone(P.add_comment_mark("manual (pause)"))        # manual spelling counts
        self.assertIsNone(P.add_comment_mark("( Pause ) by hand"))

    def test_pause_aliases_from_name_and_links(self):
        [e] = pause_list(self.P1)
        self.assertEqual(e.keys, {"bad", "bad_alt", "bad_tt"})

    def test_pause_marks_row_and_keeps_manual_comment(self):
        ann = sheet("Ann", row("bad_alt", comment="manual note"))
        its = integrations(archive_rows=[["06.07.2026", "7", "bad_alt", "Ann", "2"]])
        [op] = plan([ann], its, pause_list(self.P1)).ops
        self.assertEqual(op.cells["Comment"], ("manual note", "manual note + (PAUSE)"))

    def test_new_paused_blogger_is_added_with_mark(self):
        its = integrations(ww_rows=[ww("05.09.2026", "bad_alt", "Ann")])
        [op] = plan([sheet("Ann")], its, pause_list(self.P1)).ops
        self.assertEqual((op.kind, op.cells["Comment"][1]), ("add", MARK))

    def test_rerun_does_not_duplicate_mark(self):
        ann = sheet("Ann", row("bad_alt", comment="x + (PAUSE)"))
        its = integrations(archive_rows=[["06.07.2026", "7", "bad_alt", "Ann", "2"]])
        self.assertEqual(plan([ann], its, pause_list(self.P1)).ops, [])

    def test_other_direction_is_not_marked(self):
        bob = sheet("Bob", row("bad_alt", lang="English", plat="YouTube", content="BF"))
        its = integrations(mm_rows=[mm("05.09.2026", "bad_alt", "Bob")])
        p = plan([bob], its, pause_list(self.P1))
        self.assertEqual(p.ops, [])
        self.assertEqual(len(p.report["pause_other_direction_not_marked"]), 1)

    def test_listing_ambassador_row_marked_without_integrations(self):
        [op] = plan([sheet("Ann", row("bad_alt"))], [], pause_list(self.P1)).ops
        self.assertEqual(op.cells["Comment"][1], MARK)

    def test_any_activity_after_pause_is_reported_not_marked(self):
        ann = sheet("Ann", row("bad_alt", lang="English", plat="TikTok", content="AM"))
        for its in (integrations(ww_rows=[ww("02.10.2026", "bad_alt", "Ann")]),       # no grace period
                    integrations(mm_rows=[mm("05.11.2026", "bad_alt", "Ann", content="AM", plat="TikTok")])):
            p = plan([ann], its, pause_list(self.P1))
            self.assertFalse(any("Comment" in op.cells for op in p.ops))
            self.assertEqual(len(p.report["pause_conflict_active_after_pause"]), 1)

    def test_future_pause_date_is_invalid(self):
        [e] = pause_list(["25.07.2027", "", "somehandle", "", "Ann", ""])
        self.assertIsNone(e.added)
        self.assertEqual(e.keys, {"somehandle"})

    def test_short_name_or_missing_date_is_ambiguous(self):
        ann = sheet("Ann", row("aoi"), row("longname", lang="English", plat="TikTok", content="AM"))
        its = integrations(ww_rows=[ww("05.09.2026", "longname", "Ann")])
        pause = pause_list(["01.10.2026", "AOI", "", "", "Ann", ""], ["", "longname", "", "", "Ann", ""])
        p = plan([ann], its, pause)
        self.assertEqual(p.ops, [])
        self.assertEqual(len(p.report["pause_ambiguous"]), 2)

    def test_manual_mark_is_never_removed(self):
        ann = sheet("Ann", row("manual", comment="(PAUSE) set by hand"))
        p = plan([ann], [], pause_list(self.P1))
        self.assertEqual(p.ops, [])
        self.assertEqual(len(p.report["pause_mark_kept_not_in_list"]), 1)

    def test_marks_are_never_removed_automatically(self):
        ann = sheet("Ann", row("freed", comment="keep this + (PAUSE)"))
        p = plan([ann], [], pause_list(self.P1), auto_marked={("Ann", "freed")})
        self.assertEqual(p.ops, [])
        self.assertEqual(len(p.report["pause_auto_mark_kept_entry_gone"]), 1)
        with self.assertRaises(ValueError):
            P.RowOp("Ann", "update", "freed", "freed", {"Comment": ("x + (PAUSE)", "x")}).pause_change

    def test_pause_state_tracks_script_marks_only(self):
        state = {"auto_pause": {"Ann\tgone": {"since": "2026-11-01"}}}
        op = P.RowOp("Ann", "update", "bad_alt", "bad_alt", {"Comment": ("", MARK)})
        sheets = {"Ann": sheet("Ann", row("bad_alt", comment=MARK))}
        T.update_pause_state(state, [op], sheets)
        self.assertEqual(set(state["auto_pause"]), {"Ann\tbad_alt"})   # "gone" was removed by a person
        self.assertEqual(T.auto_pause_marks(state), {("Ann", "bad_alt")})


class SafetyTest(unittest.TestCase):
    def test_rowop_refuses_payment_columns_and_non_empty_new_cells(self):
        for col in P.PAYMENT_COLUMNS:
            with self.assertRaises(ValueError):
                P.RowOp("Ann", "update", "k", "k", {col: ("", "x")})
        with self.assertRaises(ValueError):
            P.RowOp("Ann", "update", "k", "k", {"Channel": ("a", "b")})
        with self.assertRaises(ValueError):
            P.RowOp("Ann", "add", "k", "k", {"Channel": ("old", "k")})

    def test_no_plan_touches_payment_columns(self):
        ann = sheet("Ann", row("p1xx", sp="SP1", usdt="T1", paypal="p@x.y", method="PayPal", old="OLD"), row("p2"))
        its = integrations(ww_rows=[ww("01.09.2026", "p1xx", "Ann", "MM2", "YouTube", "Spanish"),
                                    ww("01.11.2026", "p3", "Ann")])
        ops = plan([ann], its, pause_list(["01.10.2026", "p1xx", "", "", "Ann", ""])).ops
        self.assertEqual(len(ops), 2)
        for op in ops:
            self.assertFalse(set(op.cells) & P.PAYMENT_COLUMNS)

    def test_rerun_after_apply_has_nothing_to_do(self):
        sheets = [sheet("Ann", row("a1", lang="English")), sheet("Bob")]
        its = integrations(
            ww_rows=[ww("01.09.2026", "a1", "Ann", "MM2", "YouTube"), ww("02.09.2026", "n1xx", "Ann"),
                     ww("02.09.2026", "n1xx", "Bob")],
            mm_rows=[mm("03.09.2026", "n2", "Bob")])
        pause = pause_list(["01.10.2026", "n1xx", "", "", "Bob", ""])
        first = plan(sheets, its, pause)
        self.assertTrue(first.ops)
        self.assertEqual(plan(apply_in_memory(sheets, first), its, pause).ops, [])

    def test_partial_run_continues_next_time(self):
        sheets = [sheet("Ann")]
        its = integrations(ww_rows=[ww(f"0{i}.11.2026", f"n{i}", "Ann") for i in range(1, 6)])
        first = plan(sheets, its, max_rows=2)
        self.assertEqual((len(first.ops), len(first.deferred)), (2, 3))
        second = plan(apply_in_memory(sheets, first), its, max_rows=2)
        self.assertEqual([op.row for op in second.ops], [4, 5])
        self.assertTrue({op.key for op in second.ops}.isdisjoint({op.key for op in first.ops}))

    def test_new_rows_go_below_any_used_cell(self):
        # row 3 has no Channel but data in another column: it still counts as used
        ann = sheet("Ann", row("x"), row("", paypal="leftover"), [""] * 10, grid=6)
        its = integrations(ww_rows=[ww(f"0{i}.11.2026", f"n{i}", "Ann") for i in range(1, 5)])
        p = plan([ann], its)
        self.assertEqual([op.row for op in p.ops], [4, 5, 6])
        self.assertEqual(len(p.report["no_free_rows"]), 1)


class FakeBackend:
    def __init__(self, grid, meta=None, ranges=None, fail_write=False):
        self.grid = grid            # rows of sheet "Ann"
        self.meta = meta or {}
        self.ranges = ranges or {}
        self.fail_write = fail_write
        self.writes = []

    def grid_rows(self, book):
        return {"Ann": 50}

    def batch(self, book, ranges, render="FORMATTED_VALUE"):
        return [self.ranges[r] if r in self.ranges else [list(x) for x in self.grid] for r in ranges]

    def cell_meta(self, book, ranges):
        return self.meta

    def write(self, book, data):
        if self.fail_write:
            raise RuntimeError("Invalid value: violates data validation")
        self.writes.append(data)
        for item in data:
            ref = item["range"].split("!")[1]
            col, rownum = "ABCDEFGHIJ".index(ref[0]), int(ref[1:])
            while len(self.grid) < rownum:
                self.grid.append([""] * 10)
            r = self.grid[rownum - 1]
            r += [""] * (10 - len(r))
            r[col] = item["values"][0][0]


class WriterTest(unittest.TestCase):
    def setUp(self):
        self.journal = os.path.join(tempfile.mkdtemp(), "journal.jsonl")

    def _plan(self, grid, its, pause=()):
        return plan([P.parse_personal_sheet("Ann", grid, 50)], its, pause)

    def _run(self, backend, ops):
        ready, skipped, warnings, self.held = T.precheck(backend, ops)
        written, failed = T.write_ops(backend, ready, self.journal)
        return ready, skipped, warnings, written, failed

    def test_writes_only_target_cells_and_journals(self):
        grid = [H, row("a1", sp="SP1", lang="English")]
        its = integrations(ww_rows=[ww("01.11.2026", "a1", "Ann", plat="YouTube"),
                                    ww("01.11.2026", "new1", "Ann")])
        backend = FakeBackend([list(r) for r in grid])
        _ready, skipped, _w, written, failed = self._run(backend, self._plan(grid, its).ops)
        self.assertEqual((len(written), skipped, failed), (2, [], []))
        ranges = sorted(d["range"] for d in backend.writes[0])
        self.assertEqual(ranges, ["'Ann'!A3", "'Ann'!F3", "'Ann'!G2", "'Ann'!G3", "'Ann'!H2", "'Ann'!H3"])
        self.assertEqual(backend.grid[1][:6], ["a1", "SP1", "", "", "", "English"])
        with open(self.journal, encoding="utf-8") as f:
            self.assertEqual([json.loads(line)["status"] for line in f], ["written", "written"])

    def test_concurrent_changes_are_skipped(self):
        grid = [H, row("a1", plat="TikTok")]
        ops = self._plan(grid, integrations(ww_rows=[ww("01.11.2026", "a1", "Ann", plat="YouTube")])).ops
        cases = {
            "Platform changed meanwhile": [H, row("a1", plat="Instagram")],
            "row moved": [H, row("zz")],
            "formula": [H, row("a1", plat="=X1")],
        }
        for expected, current in cases.items():
            backend = FakeBackend(current)
            _r, skipped, _w, written, _f = self._run(backend, ops)
            self.assertIn(expected, skipped[0][1])
            self.assertEqual((written, backend.writes), ([], []))

    def test_new_row_target_checked_across_whole_row(self):
        grid = [H, row("a1")]
        ops = self._plan(grid, integrations(ww_rows=[ww("01.11.2026", "new1", "Ann")])).ops
        for current, expected in (([H, row("a1"), row("", paypal="x")], "not empty"),
                                  ([H, row("a1"), [""] * 9 + ["note"]], "not empty"),
                                  ([H, row("a1"), [""] * 10, row("NEW1")], "appeared")):
            _r, skipped, *_ = self._run(FakeBackend(current), ops)
            self.assertIn(expected, skipped[0][1])

    STRICT_LANG = {"strict": True, "condition": {
        "type": "ONE_OF_RANGE", "values": [{"userEnteredValue": "=Lists!$C$2:$C"}]}}

    def _strict(self, rows, col=5):
        return {("Ann", r, col): {"dataValidation": self.STRICT_LANG} for r in rows}

    def test_link_in_info_cell_holds_only_that_field(self):
        grid = [H, row("a1", lang="English")]
        its = integrations(ww_rows=[ww("01.11.2026", "a1", "Ann", lang="Spanish", plat="YouTube")])
        ops = self._plan(grid, its).ops
        backend = FakeBackend([list(r) for r in grid], {("Ann", 2, 5): {"hyperlink": "https://x"}})
        _r, skipped, _w, written, _f = self._run(backend, ops)
        self.assertEqual((skipped, len(written)), ([], 1))
        self.assertEqual([(c, w) for _o, c, _v, w in self.held], [("Language", "cell contains a link")])
        self.assertEqual(backend.grid[1][5:8], ["English", "YouTube", "AM"])

    def test_multi_value_in_strict_dropdown_is_held_despite_commas_in_column(self):
        # Commas elsewhere in the column do not prove that the dropdown allows multiple values.
        grid = [H, row("a1", lang="English"), row("z", lang="English, Spanish")]
        its = integrations(ww_rows=[ww("01.11.2026", "a1", "Ann", lang="Spanish", plat="YouTube")])
        ops = self._plan(grid, its).ops
        lists = {"Lists!$C$2:$C": [["English"], ["Spanish"]]}
        backend = FakeBackend([list(r) for r in grid], self._strict([2]), lists)
        _r, skipped, _w, written, failed = self._run(backend, ops)
        self.assertEqual((skipped, len(written), failed), ([], 1, []))
        self.assertEqual(len(self.held), 1)
        _op, col, value, why = self.held[0]
        self.assertEqual((col, value), ("Language", "English, Spanish"))
        self.assertIn("multi-select", why)
        self.assertEqual(sorted(d["range"] for d in backend.writes[0]), ["'Ann'!G2", "'Ann'!H2"])
        self.assertEqual(backend.grid[1][5:8], ["English", "YouTube", "AM"])
        with open(self.journal, encoding="utf-8") as f:
            self.assertEqual(sorted(json.loads(f.readline())["cells"]), ["Content", "Platform"])

    def test_single_allowed_value_in_strict_dropdown_is_written(self):
        grid = [H, row("a1")]
        ops = self._plan(grid, integrations(ww_rows=[ww("01.11.2026", "new1", "Ann", lang="Spanish")])).ops
        lists = {"Lists!$C$2:$C": [["English"], ["Spanish"]]}
        backend = FakeBackend([list(r) for r in grid], self._strict([3]), lists)
        _r, skipped, _w, written, _f = self._run(backend, ops)
        self.assertEqual((skipped, self.held, len(written)), ([], [], 1))
        self.assertEqual(backend.grid[2][5], "Spanish")

    def test_rejected_value_does_not_block_new_row_and_is_planned_again(self):
        grid = [H, row("a1")]
        its = integrations(ww_rows=[ww("01.11.2026", "new1", "Ann", lang="Spanish", plat="YouTube")])
        ops = self._plan(grid, its).ops
        lists = {"Lists!$C$2:$C": [["English"]]}
        backend = FakeBackend([list(r) for r in grid], self._strict([3]), lists)
        _r, skipped, _w, written, _f = self._run(backend, ops)
        self.assertEqual((skipped, len(written)), ([], 1))
        self.assertEqual([(c, v) for _o, c, v, _w in self.held], [("Language", "Spanish")])
        self.assertIn("rejects", self.held[0][3])
        self.assertEqual(backend.grid[2][:8], ["new1", "", "", "", "", "", "YouTube", "AM"])
        written_cols = {d["range"].split("!")[1][0] for d in backend.writes[0]}
        self.assertTrue(written_cols.isdisjoint({P.COLUMN_LETTER[c] for c in P.PAYMENT_COLUMNS}))
        # Next run: the blogger exists, the held value is proposed again and held again.
        again = self._plan([list(r) for r in backend.grid], its).ops
        self.assertEqual([(o.kind, o.row, o.cells) for o in again], [("update", 3, {"Language": ("", "Spanish")})])
        _r, skipped, _w, written, _f = self._run(backend, again)
        self.assertEqual((skipped, written, len(self.held)), ([], [], 1))
        # Once Lists allows the value, it is written.
        backend.ranges = {"Lists!$C$2:$C": [["English"], ["Spanish"]]}
        _r, _s, _w, written, _f = self._run(backend, again)
        self.assertEqual((len(written), self.held, backend.grid[2][5]), (1, [], "Spanish"))

    def test_problem_in_channel_or_comment_still_blocks_the_row(self):
        grid = [H, row("a1")]
        ops = self._plan(grid, integrations(ww_rows=[ww("01.11.2026", "new1", "Ann")])).ops
        strict_channel = {("Ann", 3, 0): {"dataValidation": dict(self.STRICT_LANG)}}
        backend = FakeBackend([list(r) for r in grid], strict_channel, {"Lists!$C$2:$C": [["x"]]})
        _r, skipped, _w, written, _f = self._run(backend, ops)
        self.assertEqual((written, backend.writes, self.held), ([], [], []))
        self.assertIn("Channel", skipped[0][1])

    def test_value_outside_non_strict_dropdown_is_a_warning(self):
        grid = [H, row("a1", lang="English")]
        ops = self._plan(grid, integrations(ww_rows=[ww("01.11.2026", "a1", "Ann", lang="Spanish")])).ops
        loose = {("Ann", 2, 5): {"dataValidation": dict(self.STRICT_LANG, strict=False)}}
        backend = FakeBackend([list(r) for r in grid], loose, {"Lists!$C$2:$C": [["English"]]})
        _r, skipped, warnings, written, _f = self._run(backend, ops)
        self.assertEqual((skipped, self.held, len(written)), ([], [], 1))
        self.assertIn("outside dropdown", warnings[0][1])

    def test_failed_batch_is_reported_and_nothing_claimed(self):
        grid = [H, row("a1")]
        ops = self._plan(grid, integrations(ww_rows=[ww("01.11.2026", "a1", "Ann", plat="YouTube")])).ops
        _r, _s, _w, written, failed = self._run(FakeBackend([list(r) for r in grid], fail_write=True), ops)
        self.assertEqual((written, len(failed)), ([], 1))


class SetupTest(unittest.TestCase):
    TEMPLATE = {"sheetId": 7, "rowCount": 2001, "columnCount": 10, "frozenRowCount": 1,
                "frozenColumnCount": 0, "columnWidths": [150, None, 220]}

    def test_new_sheet_copies_only_header_values(self):
        reqs = P.new_sheet_requests(self.TEMPLATE, "Entiti", 123)
        add = reqs[0]["addSheet"]["properties"]
        self.assertEqual((add["title"], add["gridProperties"]["frozenRowCount"]), ("Entiti", 1))
        pastes = [r["copyPaste"] for r in reqs if "copyPaste" in r]
        normal = [p for p in pastes if p["pasteType"] == "PASTE_NORMAL"]
        self.assertEqual(len(normal), 1)
        self.assertEqual((normal[0]["source"]["startRowIndex"], normal[0]["source"]["endRowIndex"]), (0, 1))
        self.assertEqual({p["pasteType"] for p in pastes},
                         {"PASTE_NORMAL", "PASTE_FORMAT", "PASTE_DATA_VALIDATION", "PASTE_CONDITIONAL_FORMATTING"})
        dv = [p for p in pastes if p["pasteType"] == "PASTE_DATA_VALIDATION"][0]
        self.assertEqual((dv["source"]["sheetId"], dv["destination"]["sheetId"]), (7, 123))
        self.assertEqual((dv["destination"]["startRowIndex"], dv["destination"]["endRowIndex"]), (1, 2001))
        self.assertEqual(dv["destination"]["endColumnIndex"], 10)
        widths = [r["updateDimensionProperties"]["properties"]["pixelSize"]
                  for r in reqs if "updateDimensionProperties" in r]
        self.assertEqual(widths, [150, 220])

    def test_pause_format_is_idempotent(self):
        meta = [{"sheetId": 1, "title": "Ann", "rowCount": 100, "conditionalFormats": [{"booleanRule": {
                    "condition": {"values": [{"userEnteredValue": "=X"}]}}}]},
                {"sheetId": 2, "title": "Bob", "rowCount": 100, "conditionalFormats": [{"booleanRule": {
                    "condition": {"values": [{"userEnteredValue": P.pause_rule_formula(";")}]}}}]},
                {"sheetId": 3, "title": "All", "rowCount": 100}]
        reqs, done = P.pause_format_requests(meta, ";")
        self.assertEqual((len(reqs), done), (1, ["Bob"]))
        rule = reqs[0]["addConditionalFormatRule"]["rule"]
        self.assertEqual(rule["ranges"][0], {"sheetId": 1, "startRowIndex": 1, "endRowIndex": 100,
                                             "startColumnIndex": 0, "endColumnIndex": 10})
        self.assertEqual(rule["booleanRule"]["condition"]["values"][0]["userEnteredValue"],
                         '=REGEXMATCH($J2; "(?i)\\(\\s*pause\\s*\\)")')

    def test_protected_ranges_are_recreated_on_new_sheet(self):
        pr = {"protectedRangeId": 5, "range": {"sheetId": 7, "startColumnIndex": 1, "endColumnIndex": 5},
              "description": "payments", "warningOnly": False, "requestingUserCanEdit": True,
              "editors": {"users": ["owner@example.com"], "domainUsersCanEdit": False}}
        warn = {"range": {"sheetId": 7, "startRowIndex": 0, "endRowIndex": 1}, "warningOnly": True,
                "editors": {"users": ["x@example.com"]}}
        reqs = P.new_sheet_requests(dict(self.TEMPLATE, protectedRanges=[pr, warn]), "Kitti", 99)
        added = [r["addProtectedRange"]["protectedRange"] for r in reqs if "addProtectedRange" in r]
        self.assertEqual(added[0], {"range": {"startColumnIndex": 1, "endColumnIndex": 5, "sheetId": 99},
                                    "warningOnly": False, "description": "payments",
                                    "editors": {"users": ["owner@example.com"], "domainUsersCanEdit": False}})
        self.assertNotIn("editors", added[1])                 # not allowed with warningOnly
        with self.assertRaises(P.StructureError):
            P.new_sheet_requests(dict(self.TEMPLATE, protectedRanges=[{"namedRangeId": "n1"}]), "Kitti", 99)

    def test_formula_separator(self):
        self.assertEqual(P.formula_separator("ru_RU"), ";")
        self.assertEqual(P.formula_separator("en_US"), ",")

    def test_lists_additions_skip_existing(self):
        self.assertEqual(P.lists_additions(LISTS, ["Entiti", "ann"]), [("A", 5, "Entiti"), ("B", 4, "Entiti")])
        self.assertEqual(P.lists_additions(LISTS, ["X", "youtube"], columns=("Platforms",)), [("D", 5, "X")])


class FakeWorksheet:
    def __init__(self, title, rows):
        self.title, self.row_count = title, rows


class FakeSpreadsheet:
    """Minimal stand-in for gspread.Spreadsheet: values by sheet, A1 ranges 'Title'!A1:J."""

    def __init__(self, sheets, locale="ru_RU"):
        self.sheets = sheets          # title -> {"values": [[...]], "rows": n, "id": int}
        self.locale = locale
        self.batch_requests = []

    @staticmethod
    def _split(rng):
        title, cells = rng.rsplit("!", 1)
        return title.strip("'").replace("''", "'"), cells

    def worksheets(self):
        return [FakeWorksheet(t, s["rows"]) for t, s in self.sheets.items()]

    def values_batch_get(self, ranges, params=None):
        out = []
        for rng in ranges:
            title, cells = self._split(rng)
            vals = [list(r) for r in self.sheets[title]["values"]]
            start = cells.split(":")[0]
            r0 = int("".join(ch for ch in start if ch.isdigit()) or 1)
            if ":" in cells:
                out.append({"values": vals[r0 - 1:]})
            else:                                   # single cell, as the API returns it
                col = "ABCDEFGHIJKLM".index(start[0])
                row_ = vals[r0 - 1] if r0 - 1 < len(vals) else []
                v = row_[col] if col < len(row_) else ""
                out.append({"values": [[v]]} if str(v).strip() else {})
        return {"valueRanges": out}

    def fetch_sheet_metadata(self, params=None):
        sheets = [{"properties": {"title": t, "sheetId": s["id"],
                                  "gridProperties": {"rowCount": s["rows"], "columnCount": 10,
                                                     "frozenRowCount": 1}},
                   "conditionalFormats": s.get("cf", []), "protectedRanges": [],
                   "data": [{"columnMetadata": [{"pixelSize": 120}] * 10}]}
                  for t, s in self.sheets.items()]
        return {"properties": {"locale": self.locale}, "sheets": sheets}

    def values_batch_update(self, body):
        assert body["valueInputOption"] == "RAW"
        for item in body["data"]:
            title, cell = self._split(item["range"])
            col, row = "ABCDEFGHIJKLM".index(cell[0]), int(cell[1:])
            vals = self.sheets[title]["values"]
            while len(vals) < row:
                vals.append([])
            vals[row - 1] += [""] * (col + 1 - len(vals[row - 1]))
            vals[row - 1][col] = item["values"][0][0]

    def batch_update(self, body):
        self.batch_requests += body["requests"]
        by_id = {s["id"]: s for s in self.sheets.values()}
        for r in body["requests"]:
            if "addConditionalFormatRule" in r:
                rule = r["addConditionalFormatRule"]["rule"]
                by_id[rule["ranges"][0]["sheetId"]].setdefault("cf", []).append(rule)


class LiveFlowTest(unittest.TestCase):
    """main() end to end through the real GoogleBackend wrappers on fake spreadsheets."""

    def setUp(self):
        self.state = tempfile.mkdtemp()
        sp = {"All": {"values": [["Channel", "Sp ID", "USDT-TRC20", "PayPal", "Payment Method", "Manager"],
                                 ["a1", "SP1", "", "", "Site", "Ann"]], "rows": 10, "id": 1},
              "Lists": {"values": [r[:] for r in LISTS], "rows": 100, "id": 2},
              "Ann": {"values": [H, row("a1", sp="SP1", method="Site", lang="English")], "rows": 50, "id": 3},
              "Bob": {"values": [H], "rows": 50, "id": 4}}
        ww_rows = [ww("01.11.2026", "a1", "Ann", plat="YouTube")] + \
                  [ww("02.11.2026", f"new{i}", "Ann" if i % 2 else "Bob") for i in range(1, 6)]
        wwb = {"Integrations": {"values": [WW_HEAD] + ww_rows, "rows": 100, "id": 1},
               "Archive: blogger-week": {"values": [ARCH_HEAD], "rows": 10, "id": 2},
               "PAUSE BLOGGERS": {"values": [PAUSE_HEAD, ["05.11.2026", "new1", "", "", "Ann", ""]],
                                  "rows": 10, "id": 3}}
        mmb = {"November": {"values": [MM_HEAD, mm("03.11.2026", "lite1", "Bob")], "rows": 10, "id": 1}}
        self.books = {"spbbb": FakeSpreadsheet(sp), "ww": FakeSpreadsheet(wwb), "mm": FakeSpreadsheet(mmb)}

        self._min, T.MIN_ROWS = T.MIN_ROWS, {}
        os.environ.update(SHEETS_ID="x", SPBBB_WW_ID="y", SPBBB_MM_ID="z")

    def tearDown(self):
        T.MIN_ROWS = self._min

    def test_dry_run_apply_and_rerun(self):
        from unittest.mock import patch
        orig = T.GoogleBackend
        with patch.object(T, "GoogleBackend", lambda ids, creds, write: self._backend(orig)):
            self.assertEqual(T.main(["--state-dir", self.state]), 0)
            ann = self.books["spbbb"].sheets["Ann"]["values"]
            self.assertEqual(len(ann), 2)                       # dry-run wrote nothing
            self.assertEqual(T.main(["--state-dir", self.state, "--apply", "--max-rows", "3"]), 0)
            self.assertEqual(T.main(["--state-dir", self.state, "--apply"]), 0)
            ann = self.books["spbbb"].sheets["Ann"]["values"]
            bob = self.books["spbbb"].sheets["Bob"]["values"]
            self.assertEqual([r[0] for r in ann[1:]], ["a1", "new1", "new3", "new5"])
            self.assertEqual(ann[1][:8], ["a1", "SP1", "", "", "Site", "English", "YouTube", "AM"])
            self.assertEqual(ann[2][9], MARK)                   # paused new blogger
            self.assertEqual(sorted(r[0] for r in bob[1:]), ["lite1", "new2", "new4"])
            before = json.dumps(self.books["spbbb"].sheets)
            self.assertEqual(T.main(["--state-dir", self.state, "--apply"]), 0)
            self.assertEqual(json.dumps(self.books["spbbb"].sheets), before)   # nothing left to do
            with open(os.path.join(self.state, "state.json"), encoding="utf-8") as f:
                self.assertIn("Ann\tnew1", json.load(f)["auto_pause"])

    def test_one_off_commands_dry_run_and_apply(self):
        from unittest.mock import patch
        orig = T.GoogleBackend
        with patch.object(T, "GoogleBackend", lambda ids, creds, write: self._backend(orig)):
            self.assertEqual(T.main(["--state-dir", self.state, "--create-sheets", "Entiti", "--template", "Ann",
                                     "--update-lists"]), 0)
            self.assertEqual(self.books["spbbb"].batch_requests, [])
            self.assertEqual(T.main(["--state-dir", self.state, "--create-sheets", "Ann", "--template", "Ann"]), 2)
            self.assertEqual(T.main(["--state-dir", self.state, "--setup-pause-format", "--apply"]), 0)
            reqs = self.books["spbbb"].batch_requests
            self.assertEqual({next(iter(r)) for r in reqs}, {"addConditionalFormatRule"})
            self.assertEqual(len(reqs), 2)                      # Ann and Bob, not All/Lists
            formula = reqs[0]["addConditionalFormatRule"]["rule"]["booleanRule"]["condition"]["values"][0]
            self.assertEqual(formula["userEnteredValue"], '=REGEXMATCH($J2; "(?i)\\(\\s*pause\\s*\\)")')
            self.assertEqual(T.main(["--state-dir", self.state, "--setup-pause-format", "--apply"]), 0)
            self.assertEqual(len(self.books["spbbb"].batch_requests), 2)   # idempotent: nothing added
            lists = self.books["spbbb"].sheets["Lists"]["values"]
            self.assertEqual(T.main(["--state-dir", self.state, "--add-list-values", "Platforms", "X", "Pinterest"]), 0)
            self.assertEqual([r[3] for r in lists[1:4]], ["TikTok", "YouTube", "Instagram"])   # dry-run
            self.assertEqual(T.main(["--state-dir", self.state, "--apply",
                                     "--add-list-values", "Platforms", "X", "Pinterest", "youtube"]), 0)
            self.assertEqual([r[3] for r in lists[4:6]], ["X", "Pinterest"])
            self.assertEqual(T.main(["--state-dir", self.state, "--apply", "--create-sheets", "Kitti",
                                     "--template", "Ann", "--update-lists"]), 0)
            reqs = self.books["spbbb"].batch_requests
            self.assertEqual(reqs[2]["addSheet"]["properties"]["title"], "Kitti")
            self.assertFalse(any(r.get("copyPaste", {}).get("pasteType") == "PASTE_NORMAL"
                                 and r["copyPaste"]["source"]["endRowIndex"] > 1 for r in reqs))
            self.assertEqual([r[0] for r in lists if r and r[0] == "Kitti"], ["Kitti"])

    def _backend(self, cls):
        b = cls.__new__(cls)
        b.sh, b._meta = self.books, {}
        return b


class MaxRowsAfterPrecheckTest(unittest.TestCase):
    """--max-rows counts only ops that are writable after the pre-write check."""

    LINKS = {("Ann", r, c): {"hyperlink": "https://x"} for r in (2, 3, 4) for c in (5, 6, 7)}

    def _limit(self, grid, its, max_rows, meta=None):
        sheets = {"Ann": P.parse_personal_sheet("Ann", grid, 50)}
        p = P.build_plan(sheets, its, [], VOCAB)
        backend = FakeBackend([list(r) for r in grid], meta or {})
        return backend, T.limit_after_precheck(backend, p, sheets, max_rows, set())

    def test_fully_held_ops_do_not_use_the_limit(self):
        grid = [H] + [row(f"a{i}", lang="English") for i in range(1, 6)]
        # a1..a3 are newest (planned first) but every info cell holds a link
        its = integrations(ww_rows=[ww("10.11.2026", f"a{i}", "Ann") for i in (1, 2, 3)] +
                                   [ww("01.11.2026", f"a{i}", "Ann") for i in (4, 5)])
        old = P.finalize(P.build_plan({"Ann": P.parse_personal_sheet("Ann", grid, 50)}, its, [], VOCAB),
                         {"Ann": P.parse_personal_sheet("Ann", grid, 50)}, 2)
        self.assertEqual({o.key for o in old.ops}, {"a1", "a2"})      # what the limit used to take
        backend, (p, ready, skipped, _w, held) = self._limit(grid, its, 2, self.LINKS)
        self.assertEqual(sorted(o.key for o in ready), ["a4", "a5"])
        self.assertEqual((skipped, p.deferred, p.report["not_writable"]), ([], [], 3))
        self.assertEqual(len(held), 6)                                # Platform + Content of a1..a3 stay reported
        self.assertEqual({o.channel for o, *_ in held}, {"a1", "a2", "a3"})
        written, failed = T.write_ops(backend, ready, os.path.join(tempfile.mkdtemp(), "j.jsonl"))
        self.assertEqual((len(written), failed), (2, []))
        self.assertEqual([backend.grid[r][6:8] for r in (4, 5)], [["TikTok", "AM"], ["TikTok", "AM"]])

    def test_limit_keeps_new_rows_contiguous_and_defers_the_rest(self):
        grid = [H, row("a1", lang="English")]
        its = integrations(ww_rows=[ww("01.11.2026", "a1", "Ann")] +
                                   [ww(f"0{i}.11.2026", f"n{i}", "Ann") for i in (2, 3, 4)])
        meta = {("Ann", 2, c): {"hyperlink": "https://x"} for c in (5, 6, 7)}
        _b, (p, ready, _s, _w, _h) = self._limit(grid, its, 2, meta)
        self.assertEqual(sorted(o.row for o in ready), [3, 4])
        self.assertEqual(sorted(o.key for o in ready), ["n3", "n4"])   # newest first
        self.assertEqual([o.key for o in p.deferred], ["n2"])
        self.assertEqual(p.report["not_writable"], 1)

    def test_no_limit_writes_every_writable_op(self):
        grid = [H] + [row(f"a{i}", lang="English") for i in range(1, 6)]
        its = integrations(ww_rows=[ww("01.11.2026", f"a{i}", "Ann") for i in range(1, 6)])
        _b, (p, ready, *_rest) = self._limit(grid, its, None, self.LINKS)
        self.assertEqual((sorted(o.key for o in ready), p.deferred), (["a4", "a5"], []))


class FakeAPIError(Exception):
    """Shaped like gspread.exceptions.APIError: .response.status_code / headers."""

    def __init__(self, code, retry_after=None):
        super().__init__(f"APIError [{code}]")
        self.response = type("R", (), {"status_code": code,
                                       "headers": {"Retry-After": retry_after} if retry_after else {}})()


class FlakyBackend(FakeBackend):
    """write_errors / read_errors: errors raised by successive calls (None = succeed).
    land: write the data before raising (the request reached Google)."""

    def __init__(self, grid, write_errors=(), read_errors=(), land=False, tamper=None):
        super().__init__(grid)
        self.write_errors, self.read_errors = list(write_errors), list(read_errors)
        self.land, self.tamper = land, tamper
        self.write_calls = self.read_calls = 0

    def write(self, book, data):
        self.write_calls += 1
        err = self.write_errors.pop(0) if self.write_errors else None
        if err is None or self.land:
            super().write(book, data)
        if self.tamper:
            self.tamper(self.grid)
        if err:
            raise err

    def batch(self, book, ranges, render="FORMATTED_VALUE"):
        self.read_calls += 1
        err = self.read_errors.pop(0) if self.read_errors else None
        if err:
            raise err
        return super().batch(book, ranges, render)


class TransientErrorTest(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self._sleep, T._sleep = T._sleep, self.sleeps.append
        self.journal = os.path.join(tempfile.mkdtemp(), "journal.jsonl")
        self.grid = [H, row("a1")]
        self.ops = plan([P.parse_personal_sheet("Ann", self.grid, 50)],
                        integrations(ww_rows=[ww("01.11.2026", "a1", "Ann", plat="YouTube"),
                                              ww("01.11.2026", "new1", "Ann")])).ops

    def tearDown(self):
        T._sleep = self._sleep

    def _journal(self):
        with open(self.journal, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def _backend(self, **kw):
        return FlakyBackend([list(r) for r in self.grid], **kw)

    def test_classification(self):
        for code in (429, 500, 503):
            self.assertTrue(T.is_transient(FakeAPIError(code)))
        for code in (400, 403, 404):
            self.assertFalse(T.is_transient(FakeAPIError(code)))
        self.assertTrue(T.is_transient(ConnectionResetError()))
        self.assertFalse(T.is_transient(ValueError()))

    def test_backoff_grows_and_is_bounded(self):
        delays = [T.backoff_delay(a) for a in range(10)]
        self.assertTrue(all(b >= a for a, b in zip(delays, delays[1:5])))
        self.assertTrue(all(d <= T.RETRY_CAP for d in delays))
        self.assertGreaterEqual(T.backoff_delay(0), T.RETRY_BASE)
        self.assertEqual(T.backoff_delay(0, FakeAPIError(429, retry_after="30")), 30)
        self.assertEqual(T.backoff_delay(0, FakeAPIError(429, retry_after="999")), T.RETRY_CAP)

    def test_read_retries_are_bounded(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise FakeAPIError(429)
            return "ok"
        self.assertEqual(T.with_retry(flaky, "read"), "ok")
        self.assertEqual(len(self.sleeps), 2)
        calls.clear()
        with self.assertRaises(FakeAPIError):
            T.with_retry(lambda: (calls.append(1), (_ for _ in ()).throw(FakeAPIError(503)))[1], "read")
        self.assertEqual(len(calls), T.RETRY_ATTEMPTS)
        with self.assertRaises(FakeAPIError):          # permanent errors are not repeated
            T.with_retry(lambda: (_ for _ in ()).throw(FakeAPIError(400)), "read")

    def test_429_on_read_back_after_successful_write_is_retried_and_journalled(self):
        # The incident: the write succeeded, the control read got 429, rows were not journalled.
        sp = {"Ann": {"values": [list(r) for r in self.grid], "rows": 50, "id": 3}}
        book = FakeSpreadsheet(sp)
        real_get, fails = book.values_batch_get, [FakeAPIError(429), FakeAPIError(429)]
        written_once = []

        def get(ranges, params=None):
            if written_once and fails:
                raise fails.pop(0)
            return real_get(ranges, params)
        real_update = book.values_batch_update

        def update(body):
            written_once.append(1)
            return real_update(body)
        book.values_batch_get, book.values_batch_update = get, update
        backend = T.GoogleBackend.__new__(T.GoogleBackend)
        backend.sh, backend._meta = {"spbbb": book}, {}
        written, failed = T.write_ops(backend, self.ops, self.journal)
        self.assertEqual((len(written), failed, len(written_once)), (2, [], 1))
        self.assertEqual([e["status"] for e in self._journal()], ["written", "written"])
        self.assertEqual(len(self.sleeps), 2)

    def test_rejected_write_is_checked_then_repeated(self):
        backend = self._backend(write_errors=[FakeAPIError(429), FakeAPIError(503)])
        written, failed = T.write_ops(backend, self.ops, self.journal)
        self.assertEqual((len(written), failed, backend.write_calls), (2, [], 3))
        self.assertEqual(len(self.sleeps), 2)
        self.assertGreater(self.sleeps[1], self.sleeps[0] * 1.5)       # exponential
        self.assertEqual(backend.grid[2][0], "new1")

    def test_write_that_landed_despite_error_is_not_repeated(self):
        backend = self._backend(write_errors=[FakeAPIError(503)], land=True)
        written, failed = T.write_ops(backend, self.ops, self.journal)
        self.assertEqual((len(written), failed, backend.write_calls, self.sleeps), (2, [], 1, []))
        self.assertEqual([e["status"] for e in self._journal()], ["written", "written"])

    def test_uncertain_state_stops_without_repeating(self):
        def someone_edits(grid):
            grid[1][6] = "Instagram"           # target cell changed by a person meanwhile
        extra = [replace_sheet(op, "Bob") for op in self.ops if op.kind == "update"]
        backend = self._backend(write_errors=[FakeAPIError(503)], tamper=someone_edits)
        written, failed = T.write_ops(backend, self.ops + extra, self.journal)
        self.assertEqual((backend.write_calls, self.sleeps), (1, []))
        statuses = {(e["sheet"], e["blogger"]): e["status"] for e in self._journal()}
        self.assertEqual(statuses[("Ann", "a1")], "read-back mismatch")
        self.assertEqual(statuses[("Bob", "a1")], "not attempted")
        self.assertEqual(len(written) + len(failed), 3)
        self.assertNotIn(("Bob", "a1"), {(o.sheet, o.channel) for o in written})

    def test_persistent_rejection_gives_up_after_bounded_attempts(self):
        backend = self._backend(write_errors=[FakeAPIError(429)] * 10)
        written, failed = T.write_ops(backend, self.ops, self.journal)
        self.assertEqual((written, len(failed), backend.write_calls), ([], 2, T.RETRY_ATTEMPTS))
        self.assertEqual(len(self.sleeps), T.RETRY_ATTEMPTS - 1)
        self.assertEqual({e["status"] for e in self._journal()}, {"failed"})
        self.assertEqual(backend.grid, [H, row("a1")])

    def test_unreadable_target_after_error_is_not_repeated(self):
        backend = self._backend(write_errors=[FakeAPIError(503)], read_errors=[FakeAPIError(503)] * 2)
        written, failed = T.write_ops(backend, self.ops, self.journal)
        self.assertEqual((written, len(failed), backend.write_calls), ([], 2, 1))
        self.assertEqual({e["status"] for e in self._journal()}, {"unverified"})

    def test_permanent_error_is_not_retried(self):
        backend = self._backend(write_errors=[FakeAPIError(400)])
        written, failed = T.write_ops(backend, self.ops, self.journal)
        self.assertEqual((written, len(failed), backend.write_calls, backend.read_calls), ([], 2, 1, 0))

    def test_lists_write_error_is_checked_not_repeated(self):
        lists = [["Platforms"], ["TikTok"]]

        class ListsBackend:
            def __init__(self, land):
                self.land, self.calls = land, 0

            def write(self, book, data):
                self.calls += 1
                if self.land:
                    lists.append([data[0]["values"][0][0]])
                raise FakeAPIError(503)

            def batch(self, book, ranges, render=None):
                return [[lists[2]] if len(lists) > 2 else []]
        for land, rc in ((True, 0), (False, 1)):
            del lists[2:]
            b = ListsBackend(land)
            self.assertEqual(T.write_lists(b, [("A", 3, "X")]), rc)
            self.assertEqual(b.calls, 1)


def replace_sheet(op, sheet):
    from dataclasses import replace
    return replace(op, sheet=sheet)


class NewSheetDropdownTest(unittest.TestCase):
    DV = {"strict": True, "condition": {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": "=Lists!$C$2:$C"}]}}
    ROWS = 2001

    class GridBackend:
        """metadata() for '<title>'!1:N: cells given as {title: {(row, col): cell}}."""

        def __init__(self, by_title):
            self.by_title = by_title
            self.ranges = []

        def metadata(self, book, ranges, fields):
            self.ranges += ranges
            title = ranges[0].rsplit("!", 1)[0].strip("'")
            cells = self.by_title.get(title, {})
            n = max((r for r, _c in cells), default=0)
            rows = [{"values": [cells.get((r, c), {}) for c in range(12)]} for r in range(1, n + 1)]
            return {"sheets": [{"properties": {"title": title}, "data": [{"rowData": rows}]}]}

    def _template(self):
        cells = {(r, c): {"dataValidation": self.DV} for r in range(2, self.ROWS + 1) for c in (5, 6)}
        cells[(2, 0)] = {"userEnteredValue": {"stringValue": "maxblogger"}, "hyperlink": "https://t.me/x"}
        cells[(3, 2)] = {"userEnteredValue": {"stringValue": "TXYZ"}}          # payment details
        cells[(4, 8)] = {"userEnteredFormat": {"textFormat": {"link": {"uri": "https://x"}}}}
        cells[(1, 0)] = {"userEnteredValue": {"stringValue": "Channel"}}
        return cells

    def _clean_copy(self):
        return {k: {"dataValidation": c["dataValidation"]} if "dataValidation" in c else
                ({"userEnteredValue": c["userEnteredValue"]} if k[0] == 1 else {})
                for k, c in self._template().items()}

    def test_clean_copy_passes_and_whole_grid_is_read(self):
        b = self.GridBackend({"Max": self._template(), "Eithan": self._clean_copy()})
        self.assertEqual(T.verify_new_sheets(b, "Max", ["Eithan"], self.ROWS), [])
        self.assertEqual(b.ranges, ["'Max'!1:2001", "'Eithan'!1:2001"])

    def test_difference_in_any_row_is_found(self):
        lost = self._clean_copy()
        lost[(1500, 6)] = {}                                          # not row 1, 2 or the last one
        loose = self._clean_copy()
        loose[(777, 5)] = {"dataValidation": dict(self.DV, strict=False)}
        b = self.GridBackend({"Max": self._template(), "Kitti": lost, "Entiti": loose})
        self.assertEqual(T.verify_new_sheets(b, "Max", ["Kitti", "Entiti"], self.ROWS), [
            "Kitti: dropdown differs from the template in 1 cells (e.g. G1500)",
            "Entiti: dropdown differs from the template in 1 cells (e.g. F777)"])

    def test_copied_links_values_and_payment_details_are_found(self):
        b = self.GridBackend({"Max": self._template(), "Luvcukes": self._template()})
        self.assertEqual(sorted(T.verify_new_sheets(b, "Max", ["Luvcukes"], self.ROWS)), [
            "Luvcukes: hyperlink copied in 2 cells (e.g. A2, I4)",
            "Luvcukes: value or formula copied in 2 cells (e.g. A2, C3)"])

    def test_new_sheet_requests_clear_explicit_links_after_format_paste(self):
        reqs = P.new_sheet_requests(SetupTest.TEMPLATE, "Catfood", 55)
        kinds = [r["copyPaste"]["pasteType"] if "copyPaste" in r else next(iter(r)) for r in reqs]
        self.assertLess(kinds.index("PASTE_FORMAT"), kinds.index("repeatCell"))
        rc = reqs[kinds.index("repeatCell")]["repeatCell"]
        self.assertEqual(rc["fields"], "userEnteredFormat.textFormat.link")   # nothing else is reset
        self.assertEqual((rc["range"]["sheetId"], rc["range"]["startRowIndex"], rc["range"]["endRowIndex"]),
                         (55, 1, 2001))
        normal = [r["copyPaste"] for r in reqs if r.get("copyPaste", {}).get("pasteType") == "PASTE_NORMAL"]
        self.assertEqual([(p["source"]["startRowIndex"], p["source"]["endRowIndex"]) for p in normal], [(0, 1)])


class ChecksTest(unittest.TestCase):
    def test_first_run_minimums_and_drop_detection(self):
        ok = {"ww": 5000, "ww_archive": 5000, "mm": 5000, "spbbb_rows": 5000, "spbbb_sheets": 50, "pause": 100}
        self.assertEqual(T.check_counts(ok, {}), [])
        self.assertTrue(T.check_counts(dict(ok, ww=100), ok))
        self.assertEqual(T.check_counts(dict(ok, pause=0), ok), [])   # pause list only adds marks


if __name__ == "__main__":
    unittest.main()
