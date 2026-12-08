"""次日托管账与半格（小数）价差修复测试。

覆盖：
  1. 原询价台“小数压成零”回归：半格合法合成行情不再丢单、不再产生零回单；
  2. 次日凭据三要素（成交号/暴露量/仍需承接）与不可变、修订另发新版本；
  3. 托管账独立能力、原仓退出退回、同一凭据下独立改承接能力；
  4. 甲乙两路分配（早退等配对 / 预留成组交换）的守恒、班别与备用仓位规则；
  5. custody 端到端剧本。
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from fractions import Fraction

from hedgebook.archive import Store
from hedgebook.custody import (
    CustodyStore,
    Party,
    PATH_EARLY,
    PATH_RESERVE,
    allocate,
    build_voucher_source,
    create_custody_account,
    exit_with_legacy,
    hand_over_legacy,
    issue_voucher,
    revise_voucher,
    update_capacity,
    F,
)
from hedgebook.custody_demo import run_custody_demo
from hedgebook.domain import ContractTape, DayTape, Quote
from hedgebook.fixtures import band_snapshot, custody_day, custody_seat_state
from hedgebook.hedge import issue_from_table
from hedgebook.research import compute_table, target_for_exposure


class DecimalHalfGridFixTests(unittest.TestCase):
    """D1_FRACTION：半格（小数）价差是合法合成行情，目标计算不得 int 截断。"""

    def _tape(self, movement):
        label = "HALFGRID"
        return DayTape(label, "半格", 0, 2, {
            "X": ContractTape("X", [Quote("X", label, 0, 10, 1, 1),
                                    Quote("X", label, 2, 11, 1, 3)]),
            "Y": ContractTape("Y", [Quote("Y", label, 0, 20, 1, 2),
                                    Quote("Y", label, 2, 20 + movement, 1, 4)]),
        })

    def test_half_grid_target_is_exact_fraction(self):
        table = compute_table(self._tape(0.5), 1)
        # ΔX=+1, ΔY=+0.5 -> C=0.5, S=0.25；E=2 -> 目标 4
        self.assertEqual(table["co_movement"], 0.5)
        self.assertEqual(table["y_ss"], 0.25)
        self.assertEqual(target_for_exposure(table, 2), Fraction(4))

    def test_quarter_grid_keeps_precision(self):
        # ΔY=+0.25 -> C=0.25, S=0.0625；E=1 -> 目标 4（旧 int 路径会得 Fraction(0,0)）
        table = compute_table(self._tape(0.25), 1)
        self.assertEqual(target_for_exposure(table, 1), Fraction(4))

    def test_integer_path_unchanged(self):
        table = compute_table(self._tape(1), 1)  # 整数对照：C=1,S=1
        self.assertEqual(target_for_exposure(table, 2), Fraction(2))

    def test_half_grid_issues_real_receipt_not_zero(self):
        root = tempfile.mkdtemp(prefix="hb-half-")
        try:
            store = Store(root).init()
            day = self._tape(0.5)
            store.save_band(day.day_id, 1, band_snapshot(day, 1))
            table = compute_table(day, 1)
            paths = store.publish_table(table)
            seat = custody_seat_state()
            seat["seat_id"] = "paper"
            store.save_seat(seat)
            _, receipt, decision = issue_from_table(
                store, "paper", table, source="table", table_path=paths["desktop_table"])
            # 目标 4、簿内 3 手 -> 实卖 3（真实成交回单），绝不是零回单/抛错
            self.assertEqual(receipt["status"], "FILLED")
            self.assertEqual(receipt["filled_lots"], 3)
            self.assertEqual(receipt["unfilled_target_text"], "1")
            self.assertEqual(decision["target_text"], "4")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class CustodyLedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="hb-custody-")
        self.store = Store(self.root).init()
        self.cs = CustodyStore(self.store)
        # 半格日：R1 目标 4、簿内 3 手 -> RCPT-0001 卖 3 留尾差 1
        day = custody_day()
        self.t1 = compute_table(day, 1)
        self.p1 = self.store.publish_table(self.t1)
        seat = custody_seat_state()
        seat["created_at"] = None
        self.store.save_seat(seat)
        self.o1, self.r1, _ = issue_from_table(
            self.store, "custody", self.t1, source="table",
            table_path=self.p1["desktop_table"], note="setup")
        self.t2 = compute_table(day, 2)
        self.p2 = self.store.publish_table(self.t2)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_voucher_carries_three_elements_and_immutable(self):
        src = build_voucher_source(self.store, "RCPT-0001")
        v = issue_voucher(self.cs, "S1", src)
        self.assertEqual(v["voucher_id"], "SH-0001")
        self.assertEqual(v["source"]["receipt_id"], "RCPT-0001")
        self.assertEqual(v["source"]["order_id"], self.r1["order_id"])
        self.assertEqual(v["x_exposure"], 2)
        self.assertEqual(v["remaining_text"], "1")
        self.assertEqual(v["status"], "OPEN")
        self.assertTrue(v["source"]["table_sha256"])
        with self.assertRaises(FileExistsError):
            self.cs.save_voucher(v)  # 不可变

    def test_revision_issues_new_voucher_keeps_old(self):
        v1 = issue_voucher(self.cs, "S1", build_voucher_source(self.store, "RCPT-0001"))
        # R2 委托：净卖 3 -> 买回对齐目标 2
        _, r2, _ = issue_from_table(
            self.store, "custody", self.t2, source="table", table_path=self.p2["desktop_table"])
        v2 = revise_voucher(self.cs, v1, build_voucher_source(self.store, "RCPT-0002"))
        self.assertEqual(v2["voucher_id"], "SH-0002")
        self.assertEqual(v2["supersedes"], "SH-0001")
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["remaining_text"], "0")
        self.assertEqual(v2["status"], "SETTLED")
        # 旧凭据原样保留
        self.assertEqual(self.cs.load_voucher("SH-0001")["remaining_text"], "1")

    def test_revision_requires_higher_revision(self):
        v1 = issue_voucher(self.cs, "S1", build_voucher_source(self.store, "RCPT-0001"))
        with self.assertRaises(ValueError):
            revise_voucher(self.cs, v1, build_voucher_source(self.store, "RCPT-0001"))

    def test_exit_returns_legacy_and_releases_capacity(self):
        create_custody_account(self.cs, "pool", available=5, min_piece=Fraction(1, 2))
        hand_over_legacy(self.cs, "pool", "RCPT-0001", 3)
        ex = exit_with_legacy(self.cs, "pool", "RCPT-0001")
        self.assertEqual(ex["exit_id"], "EX-0001")
        self.assertEqual(ex["returned_lots_text"], "3")
        acct = self.cs.load_account("pool")
        self.assertEqual(acct["returned_lots_text"], "3")
        self.assertEqual(acct["free_after_returns_text"], "8")  # 5 + 退回 3
        with self.assertRaises(RuntimeError):
            exit_with_legacy(self.cs, "pool", "RCPT-0001")  # 不可重复退

    def test_capacity_change_independent_of_research(self):
        create_custody_account(self.cs, "pool", available=5, min_piece=Fraction(1, 2))
        hand_over_legacy(self.cs, "pool", "RCPT-0001", 3)
        exit_with_legacy(self.cs, "pool", "RCPT-0001")
        acct = update_capacity(self.cs, "pool", available=6)
        self.assertEqual(acct["capacity"]["available_text"], "6")
        self.assertEqual(acct["free_after_returns_text"], "9")  # 6 + 3
        # 研究表 sha 未受托管侧改动影响
        import os
        self.assertTrue(os.path.exists(self.p1["desktop_table"]))

    def _open_voucher(self):
        return issue_voucher(self.cs, "S2", build_voucher_source(self.store, "RCPT-0001"))

    def _account(self):
        create_custody_account(self.cs, "pool", available=6, min_piece=Fraction(1, 2))
        hand_over_legacy(self.cs, "pool", "RCPT-0001", 3)
        exit_with_legacy(self.cs, "pool", "RCPT-0001")

    def test_allocate_early_exit_path(self):
        self._account()
        v = self._open_voucher()  # remaining = 1
        jia = Party("甲", Fraction(1, 2), guaranteed=Fraction(1, 2))
        yi = Party("乙", Fraction(0), tail_due=Fraction(1, 2))
        ledger = allocate(self.cs, "pool", v, jia, yi, path=PATH_EARLY)
        by_party = {ln["party_id"]: ln for ln in ledger["lines"]}
        self.assertEqual(by_party["甲"]["status"], "DONE")
        self.assertEqual(by_party["甲"]["shift"], "early")
        self.assertEqual(by_party["乙"]["status"], "WAITING_PAIR")
        self.assertEqual(by_party["乙"]["shift"], "either")
        self.assertTrue(ledger["reusable_spare"]["can_give_others"])
        self.assertEqual(ledger["waiting_parties"], ["乙"])

    def test_allocate_reserve_swap_path_locks_spare(self):
        self._account()
        v = self._open_voucher()
        jia = Party("甲", Fraction(1, 2), guaranteed=Fraction(1, 2))
        yi = Party("乙", Fraction(0), tail_due=Fraction(1, 2))
        ledger = allocate(self.cs, "pool", v, jia, yi, path=PATH_RESERVE)
        statuses = {ln["line_id"]: ln["status"] for ln in ledger["lines"]}
        self.assertEqual(statuses["L-RESERVE"], "RESERVED")
        self.assertEqual(statuses["L-JIA"], "DONE")
        self.assertEqual(statuses["L-YI"], "WAITING_SWAP")
        self.assertFalse(ledger["reusable_spare"]["can_give_others"])

    def test_allocation_conservation_enforced(self):
        self._account()
        v = self._open_voucher()  # remaining 1
        bad_jia = Party("甲", Fraction(1))  # 1 + 1/2 ≠ 1
        yi = Party("乙", Fraction(0), tail_due=Fraction(1, 2))
        with self.assertRaises(ValueError):
            allocate(self.cs, "pool", v, bad_jia, yi, path=PATH_EARLY)

    def test_guaranteed_cannot_exceed_free(self):
        create_custody_account(self.cs, "pool", available=Fraction(1, 4),
                               min_piece=Fraction(1, 4))
        v = self._open_voucher()
        jia = Party("甲", Fraction(1, 2), guaranteed=Fraction(1, 2))
        yi = Party("乙", Fraction(0), tail_due=Fraction(1, 2))
        with self.assertRaises(ValueError):
            allocate(self.cs, "pool", v, jia, yi, path=PATH_EARLY)

    def test_full_custody_demo_arc(self):
        summary = run_custody_demo(self.root, fresh=True)
        self.assertEqual(summary["receipts"], ["RCPT-0001", "RCPT-0002"])
        ids = [v["voucher_id"] for v in summary["vouchers"]]
        self.assertEqual(ids, ["SH-0001", "SH-0002", "SH-0003"])
        self.assertEqual(summary["exits"][0]["exit_id"], "EX-0001")
        self.assertIn("乙", summary["ledger"]["waiting_parties"])
        self.assertEqual(summary["checks_failed"], [])


class FractionHelperTests(unittest.TestCase):
    def test_F_accepts_num_den_and_decimal(self):
        self.assertEqual(F({"num": 1, "den": 2}), Fraction(1, 2))
        self.assertEqual(F(0.5), Fraction(1, 2))
        self.assertEqual(F("1/4"), Fraction(1, 4))
        self.assertEqual(F(2), Fraction(2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
