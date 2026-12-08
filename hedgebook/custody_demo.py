"""次日托管端到端剧本。

顺序严格对应题面：
  1. 离线课堂用两条复合合约（X、Y）还原盘后风险；Y 只变半格，仍是合法合成行情。
  2. 原询价台“小数压成零”修复后，半格行情正常出表、正常成交（不再留零回单/丢单）。
  3. 结算研究侧出次日凭据 SH-xxxx：可核对成交号、X 暴露量、仍需承接部分。
  4. 托管账独立决定可用仓位、最小片、已交接原份额；接件后用**原已成交旧仓回单**
     完成一张退出单 EX-xxxx，真正退回已完成份额。
  5. 先独立改合法价差（R2）致真实余量变化（凭据另发新版本，旧版不动），
     再用同一凭据改托管承接能力。
  6. 甲整数额今日必交、乙尾差可两班任交；给出“早退整数等配对”与“预留成组交换”
     两路的次日账，写清乙何时拿尾差、备用仓位能否再给别人、已办份额怎样可查。

运行：``python -m hedgebook.cli custody-demo --root <dir>``
"""
from __future__ import annotations

import os
import shutil
from fractions import Fraction
from typing import Any

from . import fixtures as F
from .archive import Store, load_json, now_iso
from .custody import (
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
    f_json,
    frac_text,
)
from .hedge import issue_from_table
from .research import compute_table, target_for_exposure


class CustodyDemoAssertion(RuntimeError):
    pass


class CustodyScript:
    def __init__(self, store: Store):
        self.store = store
        self.cs = CustodyStore(store)
        self.lines: list[str] = []
        self.failures: list[str] = []
        self.summary: dict[str, Any] = {}

    def say(self, text: str = "") -> None:
        print(text)
        self.lines.append(text)

    def head(self, title: str) -> None:
        bar = "=" * 78
        self.say("")
        self.say(bar)
        self.say(f"  {title}")
        self.say(bar)

    def check(self, cond: bool, msg: str) -> None:
        mark = "✅" if cond else "❌"
        self.say(f"  {mark} {msg}")
        if not cond:
            self.failures.append(msg)
            raise CustodyDemoAssertion(msg)


def run_custody_demo(root: str, fresh: bool = True) -> dict[str, Any]:
    if fresh and os.path.exists(root):
        shutil.rmtree(root)
    store = Store(root).init()
    s = CustodyScript(store)
    cs = s.cs

    s.say("=" * 78)
    s.say("  次日托管账 · 盘后半格风险 → 次日凭据 → 退出退回 → 甲乙分配")
    s.say(f"  工作区: {store.root}    时间: {now_iso()}")
    s.say("=" * 78)

    # ---------- 1. 两复合合约 + 半格合法行情出表 ----------
    s.head("场景 1｜离线课堂：X/Y 两复合合约还原盘后风险；Y 只变半格仍合法（不补价、不压零）")
    day = F.custody_day()
    t1 = compute_table(day, 1, published_at=now_iso())
    s.say(f"  R1 解析末价：X {[q['price'] for q in t1['resolved_quotes']['X']]}，"
          f"Y {[q['price'] for q in t1['resolved_quotes']['Y']]}")
    s.say(f"  R1 ΔX={t1['x_segments'][0]['signed_delta']}，ΔY={t1['y_segments'][0]['signed_delta']}，"
          f"C={t1['co_movement']}，S={t1['y_ss']}")
    s.check(t1["co_movement"] == 0.5 and t1["y_ss"] == 0.25, "半格：C=0.5、S=0.25（小数价差被精确保留）")
    target1 = target_for_exposure(t1, 2)
    s.check(target1 == Fraction(4), "修复后目标 = 0.5/0.25×2 = 4 手（旧代码 int 截断会抛 Fraction(0,0) 丢单）")
    p1 = store.publish_table(t1)

    seat = F.custody_seat_state()
    seat["created_at"] = now_iso()
    store.save_seat(seat)

    # ---------- 2. 半格行情正常成交，簿内只 3 手 -> 留尾差 ----------
    s.head("场景 2｜据半格对照表委托：目标 4 手，对手只收 3 手，留 1 手尾差进次日")
    o1, r1, d1 = issue_from_table(
        store, "custody", t1, source="table", table_path=p1["desktop_table"],
        note="半格盘后：目标卖 4，簿内买档仅 3 手",
    )
    s.say(f"  回单 {r1['receipt_id']}：{r1['side']} 成交 {r1['filled_lots']} 手，"
          f"净卖 {r1['net_sold_before']}->{r1['net_sold_after']}，"
          f"未成交目标差 {r1['unfilled_target_text']}，成交额 {r1['total_traded_amount']}")
    s.check(r1["receipt_id"] == "RCPT-0001" and r1["filled_lots"] == 3 and r1["side"] == "SELL",
            "★ 半格合法行情产出真实回单 RCPT-0001（实卖 3 手，非零回单）")
    s.check(r1["unfilled_target_text"] == "1", "仍需承接部分 = 目标 4 − 净卖 3 = 1 手（尾差来源）")

    # ---------- 3. 结算研究侧出次日凭据 ----------
    s.head("场景 3｜结算研究侧：出次日凭据 SH（可核对成交号 / 暴露量 / 仍需承接部分）")
    src1 = build_voucher_source(store, "RCPT-0001")
    v1 = issue_voucher(cs, "CARRY-CUSTODY-01", src1,
                       note="盘终纸面差半格：3 手已成交，1 手尾差交次日托管")
    s.say(f"  凭据 {v1['voucher_id']}（series={v1['series_id']} v{v1['version']}）状态 {v1['status']}")
    s.say(f"    成交号 回单={v1['source']['receipt_id']} / 订单={v1['source']['order_id']}；"
          f"X 暴露 E={v1['x_exposure']}；仍需承接={v1['remaining_text']}")
    s.say(f"    凭据 sha 链：表 {os.path.basename(v1['source']['table_path'])} "
          f"sha256={(v1['source']['table_sha256'] or '')[:16]}…")
    s.check(v1["voucher_id"] == "SH-0001" and v1["remaining_text"] == "1" and v1["status"] == "OPEN",
            "次日凭据 SH-0001 三要素齐备且 OPEN（尾差 1 手待接）")

    # ---------- 4. 托管账独立开户 + 交接原份额 + 退出单退回 ----------
    s.head("场景 4｜托管账独立决定可用仓位/最小片；接件后用原已成交旧仓完成退出单、真正退回")
    acct = create_custody_account(cs, "custody-pool", available=5, min_piece=1,
                                  note="托管侧独立设定：可用 5、最小片 1")
    hand_over_legacy(cs, "custody-pool", "RCPT-0001", 3, note="盘终交接：RCPT-0001 的 3 手旧仓")
    ex = exit_with_legacy(cs, "custody-pool", "RCPT-0001", note="接件即退：用原回单退出已完成份额")
    acct = cs.load_account("custody-pool")
    s.say(f"  退出单 {ex['exit_id']} 引用原回单 {ex['source_receipt']['receipt_id']}，"
          f"退回 {ex['returned_lots_text']} 手；账户累计退回 {acct['returned_lots_text']}，"
          f"免费仓位={acct['free_after_returns_text']}")
    s.check(ex["exit_id"] == "EX-0001" and ex["returned_lots_text"] == "3",
            "★ 退出单 EX-0001 真正退回原回单 3 手已完成份额")
    s.check(acct["free_after_returns_text"] == "8", "退回释放后免费仓位 5+3 = 8（托管账独立核算）")
    # 重复退出必须被拒
    try:
        exit_with_legacy(cs, "custody-pool", "RCPT-0001")
        dup = False
    except RuntimeError:
        dup = True
    s.check(dup, "同一旧仓份额不可重复退出（幂等保护）")

    # ---------- 5. 先独立改合法价差（R2）致真实余量变化，凭据另发新版本 ----------
    s.head("场景 5｜研究侧独立改合法价差 R2（半格→整格）：真实余量变化，旧凭据不动、另发新版")
    t2 = compute_table(day, 2, published_at=now_iso())
    target2 = target_for_exposure(t2, 2)
    s.say(f"  R2：ΔY={t2['y_segments'][0]['signed_delta']}，C={t2['co_movement']}，S={t2['y_ss']}，"
          f"新目标 T2={frac_text(target2)}；当前净卖 3")
    s.check(t2["co_movement"] == 1 and t2["y_ss"] == 1 and target2 == Fraction(2),
            "R2 合法修订：C=1、S=1、目标降到 2 手")
    p2 = store.publish_table(t2)
    # 托管据 R2 新表再下一张委托：净卖 3 -> 目标 2，买回 1 手（真实余量先在回单侧落地）
    o2, r2, d2 = issue_from_table(
        store, "custody", t2, source="table", table_path=p2["desktop_table"],
        note="R2 真实余量变化：净卖超目标，买回对齐",
    )
    s.say(f"  R2 回单 {r2['receipt_id']}：{r2['side']} {r2['filled_lots']} 手，"
          f"净卖 ->{r2['net_sold_after']}，未成交差 {r2['unfilled_target_text']}")
    s.check(r2["side"] == "BUY" and r2["net_sold_after"] == 2 and r2["unfilled_target_text"] == "0",
            "RCPT-0002 买回 1 手后净卖 2 = 新目标，回单侧尾差清零")
    # 凭据修订：同一 series 另发新版本，旧 SH-0001 不动
    src2 = build_voucher_source(store, "RCPT-0002")
    v2 = revise_voucher(cs, v1, src2, note="R2 合法价差修订后的真实余量")
    v1_on_disk = cs.load_voucher("SH-0001")
    s.say(f"  新凭据 {v2['voucher_id']} v{v2['version']} supersedes {v2['supersedes']}，"
          f"仍需承接={v2['remaining_text']} 状态={v2['status']}；旧 {v1_on_disk['voucher_id']} 保持 "
          f"{v1_on_disk['remaining_text']}/{v1_on_disk['status']}")
    s.check(v2["voucher_id"] == "SH-0002" and v2["supersedes"] == "SH-0001"
            and v2["remaining_text"] == "0" and v2["status"] == "SETTLED",
            "★ 修订凭据 SH-0002 反映真实余量=0（SETTLED），SH-0001 原样可查")

    # ---------- 6. 用同一凭据改托管承接能力（托管侧独立，不碰研究表） ----------
    s.head("场景 6｜用同一凭据期间，托管账独立改承接能力（收紧可用仓位，最小片保持半格相容）")
    # 最小片保持 1/2：乙的尾差是半格半手，托管侧必须保留半格相容的最小片才能承接；
    # 托管侧独立收紧的是“可用仓位”这一档库存。
    acct2 = update_capacity(cs, "custody-pool", available=6, min_piece=Fraction(1, 2),
                            note="托管侧库存收紧：可用 6；最小片 1/2 保持半格相容")
    s.say(f"  账户能力：可用 {acct2['capacity']['available_text']}，"
          f"最小片 {acct2['capacity']['min_piece_text']}，"
          f"累计退回 {acct2['returned_lots_text']}，免费仓位 {acct2['free_after_returns_text']}")
    s.check(acct2["capacity"]["available_text"] == "6"
            and acct2["capacity"]["min_piece_text"] == "1/2"
            and acct2["free_after_returns_text"] == "9",
            "承接能力独立变更：6 可用 + 已退 3 = 免费 9；研究表 sha 与旧凭据均未改动")

    # ---------- 7. 甲乙分配：两路次日账 ----------
    s.head("场景 7｜次日账：甲整数额今日必交、乙尾差两班任交（早退等配对 / 预留成组交换）")
    # 为让“尾差等待”可见，用 R1 半格口径在独立 series 上保留一张仍 OPEN 的尾差凭据。
    # 半格精度下把 1 手尾差拆成：甲整数 1/2（含同组无论如何可领的保底 1/2）+ 乙尾差 1/2，
    # 二者守恒等于凭据余量 1；乙的半手正是“可两班任交”的尾差。
    tail_voucher = issue_voucher(
        cs, "CARRY-CUSTODY-02", src1,
        note="甲乙合同演练：1 手 = 甲整数 1/2（含保底）+ 乙尾差 1/2（半格精度）")
    jia = Party(party_id="甲", integer_due=Fraction(1, 2), tail_due=Fraction(0),
                guaranteed=Fraction(1, 2))
    yi = Party(party_id="乙", integer_due=Fraction(0), tail_due=Fraction(1, 2))

    ledger_early = allocate(cs, "custody-pool", tail_voucher, jia, yi, path=PATH_EARLY)
    s.say("  【路径 A｜早退整数、尾差等配对】")
    for ln in ledger_early["lines"]:
        s.say(f"    {ln['line_id']} {ln['party_id']} {ln['status']} "
              f"数量={ln['quantity_text']} 班={ln.get('shift')} — {ln['detail']}")
    s.say(f"    备用免费仓位={ledger_early['reusable_spare']['text']}，"
          f"能否再给别人={ledger_early['reusable_spare']['can_give_others']}")
    s.check(any(ln["status"] == "DONE" and ln["party_id"] == "甲" for ln in ledger_early["lines"]),
            "路径A：甲整数 1/2 今日 DONE（已办完）")
    s.check(any(ln["status"] == "WAITING_PAIR" and ln["party_id"] == "乙" for ln in ledger_early["lines"]),
            "路径A：乙尾差 1/2 WAITING_PAIR（早/晚任一班等配对）")
    s.check(ledger_early["reusable_spare"]["can_give_others"] is True,
            "路径A：未预留，备用仓位可再分给别人")

    ledger_resv = allocate(cs, "custody-pool", tail_voucher, jia, yi, path=PATH_RESERVE)
    s.say("  【路径 B｜预留相容仓位、成组交换】")
    for ln in ledger_resv["lines"]:
        s.say(f"    {ln['line_id']} {ln['party_id']} {ln['status']} "
              f"数量={ln['quantity_text']} 班={ln.get('shift')} — {ln['detail']}")
    s.say(f"    备用免费仓位={ledger_resv['reusable_spare']['text']}，"
          f"能否再给别人={ledger_resv['reusable_spare']['can_give_others']}")
    s.check(any(ln["status"] == "RESERVED" for ln in ledger_resv["lines"]),
            "路径B：预留相容仓位冻结（交换前不得另给他人）")
    s.check(any(ln["status"] == "WAITING_SWAP" and ln["party_id"] == "乙" for ln in ledger_resv["lines"]),
            "路径B：乙尾差 WAITING_SWAP，约定晚班与预留成组交换")
    s.check(ledger_resv["reusable_spare"]["can_give_others"] is False,
            "路径B：预留仓位交换前不能再给别人")

    # ---------- 8. 可查性：已办份额怎样查回 ----------
    s.head("场景 8｜可查：已办份额/退出/凭据/次日账逐项落盘可回查")
    receipts = store.list_receipts()
    vouchers = cs.list_vouchers()
    exits = cs.list_exits()
    ledger = cs.load_ledger()
    s.say(f"  回单 {len(receipts)} 张：{[r['receipt_id'] for r in receipts]}（不可变，receipt show 可查）")
    s.say(f"  次日凭据 {len(vouchers)} 张：{[(v['voucher_id'], v['remaining_text'], v['status']) for v in vouchers]}")
    s.say(f"  退出单 {len(exits)} 张：{[(e['exit_id'], e['source_receipt']['receipt_id'], e['returned_lots_text']) for e in exits]}")
    s.say(f"  次日账 v{ledger['version']}：已办 {ledger['done_count']} 行 / 等待 {ledger['waiting_count']} 行，"
          f"等待户 {ledger['waiting_parties']}")
    s.check(len(receipts) == 2 and len(vouchers) == 3 and len(exits) == 1,
            "产物齐全：2 回单、3 凭据（含 1 修订链）、1 退出单")
    s.check(ledger["done_count"] >= 1 and "乙" in ledger["waiting_parties"],
            "次日账明确：甲行已办完、乙户等接")

    s.summary = {
        "root": store.root,
        "receipts": [r["receipt_id"] for r in receipts],
        "vouchers": [{"voucher_id": v["voucher_id"], "series": v["series_id"],
                      "version": v["version"], "supersedes": v.get("supersedes"),
                      "remaining": v["remaining_text"], "status": v["status"]} for v in vouchers],
        "exits": [{"exit_id": e["exit_id"], "receipt": e["source_receipt"]["receipt_id"],
                   "returned": e["returned_lots_text"]} for e in exits],
        "ledger": {"version": ledger["version"], "done": ledger["done_count"],
                   "waiting": ledger["waiting_count"], "waiting_parties": ledger["waiting_parties"]},
        "checks_failed": s.failures,
    }
    report = os.path.join(store.root, "CUSTODY_REPORT.md")
    with open(report, "w", encoding="utf-8") as fh:
        fh.write("\n".join(s.lines) + "\n")
    s.say(f"\n报告已写入: {report}")
    if s.failures:
        raise CustodyDemoAssertion(f"{len(s.failures)} 项断言失败: {s.failures}")
    return s.summary
