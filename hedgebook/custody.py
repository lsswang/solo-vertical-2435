"""次日托管账：把盘后“仍需承接”的部分做成可核对、可交接的次日凭据。

两套账本彼此独立，顺序对应题面口径：

* **结算研究侧（settlement / 凭据）**：依据盘后两张复合合约（X、Y）还原出的
  逐段对照表与套保回单，产出**次日凭据 SH-xxxx**，逐项可核对
  成交号（回单/订单）、X 暴露量 E、以及“仍需承接部分”= 目标 − 成交后净卖。
  凭据一经写出即不可变；研究侧合法价差修订导致真实余量变化时，**另发新版本**，
  旧凭据不动，链上可回溯。
* **托管账（custody / 仓位）**：独立决定可用仓位、最小片、已交接原份额；
  接件后用**原已成交旧仓回单**真正退回已完成份额（退出单 EX-xxxx），
  再把次日余量按“甲的整数额今日必交、乙的尾差可两班任交”的合同分配到户。

数量一律用 :class:`fractions.Fraction` 精确表示：半格（小数）价差带来的
半手尾差（如 1/2、5/2）全程不丢精度，落盘用 num/den 结构。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from .archive import Store, now_iso, safe_day
from .domain import load_json, sha256_file, write_json

# 班别：早班/晚班，乙的尾差允许在其中任一班交付
SHIFTS = ("early", "late")
SHIFT_LABEL = {"early": "早班", "late": "晚班", "either": "任一班"}

# 分配路径
PATH_EARLY = "early_exit_pair"      # 早退整数、尾差等配对
PATH_RESERVE = "reserve_swap"       # 预留相容仓位后成组交换


def F(value: Any) -> Fraction:
    """把 int/float/str/num-den 结构统一转成 Fraction（半格值精确，不做截断）。"""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, dict) and "num" in value and "den" in value:
        return Fraction(int(value["num"]), int(value["den"]))
    return Fraction(value)


def f_json(q: Fraction) -> dict[str, Any]:
    return {"__fraction__": True, "num": q.numerator, "den": q.denominator,
            "text": str(q.numerator) if q.denominator == 1 else f"{q.numerator}/{q.denominator}"}


def frac_text(q: Fraction) -> str:
    return str(q.numerator) if q.denominator == 1 else f"{q.numerator}/{q.denominator}"


# --------------------------------------------------------------------------- #
# 存储：凭据 / 托管账户 / 退出单 / 次日账
# --------------------------------------------------------------------------- #
class CustodyStore:
    """在标准 :class:`Store` 工作区里开辟 custody/ 子树，复用同一事件流与 ID 规则。"""

    def __init__(self, store: Store):
        self.store = store
        self.root = store.root
        self.vouchers_dir = os.path.join(self.root, "custody", "vouchers")
        self.accounts_dir = os.path.join(self.root, "custody", "accounts")
        self.exits_dir = os.path.join(self.root, "custody", "exits")
        self.ledger_dir = os.path.join(self.root, "custody", "ledger")
        for d in (self.vouchers_dir, self.accounts_dir, self.exits_dir, self.ledger_dir):
            os.makedirs(d, exist_ok=True)
        self.vouchers_index = os.path.join(self.root, "custody", "vouchers.jsonl")
        self.ledger_path = os.path.join(self.ledger_dir, "next_day_ledger.json")
        if not os.path.exists(self.vouchers_index):
            open(self.vouchers_index, "a", encoding="utf-8").close()

    def _next_id(self, prefix: str, directory: str) -> str:
        return self.store.allocate_id(prefix, directory)

    # ---- 次日凭据（不可变，修订另发新版本） ----
    def voucher_path(self, voucher_id: str) -> str:
        return os.path.join(self.vouchers_dir, f"{voucher_id}.json")

    def save_voucher(self, voucher: dict[str, Any]) -> str:
        vid = voucher["voucher_id"]
        path = self.voucher_path(vid)
        if os.path.exists(path):
            raise FileExistsError(f"次日凭据 {vid} 已存在且不可变，拒绝覆盖（修订请另发新版本）")
        write_json(path, voucher)
        with open(self.vouchers_index, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(
                {"voucher_id": vid, "series": voucher["series_id"], "version": voucher["version"],
                 "supersedes": voucher.get("supersedes"), "remaining": voucher["remaining_text"],
                 "status": voucher["status"], "ts": voucher["created_at"]}, ensure_ascii=False) + "\n")
        self.store.event("next_day_voucher_issued", voucher_id=vid, series=voucher["series_id"],
                         version=voucher["version"], supersedes=voucher.get("supersedes"),
                         day_id=voucher["source"]["day_id"], revision=voucher["source"]["revision"],
                         remaining=voucher["remaining_text"], status=voucher["status"])
        return path

    def load_voucher(self, voucher_id: str) -> dict[str, Any]:
        return load_json(self.voucher_path(voucher_id))

    def list_vouchers(self) -> list[dict[str, Any]]:
        if not os.path.isdir(self.vouchers_dir):
            return []
        return [load_json(os.path.join(self.vouchers_dir, n))
                for n in sorted(os.listdir(self.vouchers_dir)) if n.endswith(".json")]

    # ---- 托管账户（独立决定可用仓位/最小片/已交接原份额） ----
    def account_path(self, account_id: str) -> str:
        return os.path.join(self.accounts_dir, f"{safe_day(account_id)}.json")

    def save_account(self, account: dict[str, Any]) -> str:
        path = self.account_path(account["account_id"])
        write_json(path, account)
        return path

    def load_account(self, account_id: str) -> dict[str, Any]:
        return load_json(self.account_path(account_id))

    def account_exists(self, account_id: str) -> bool:
        return os.path.exists(self.account_path(account_id))

    def list_accounts(self) -> list[dict[str, Any]]:
        if not os.path.isdir(self.accounts_dir):
            return []
        return [load_json(os.path.join(self.accounts_dir, n))
                for n in sorted(os.listdir(self.accounts_dir)) if n.endswith(".json")]

    # ---- 退出单（用原已成交旧仓回单退回已完成份额） ----
    def exit_path(self, exit_id: str) -> str:
        return os.path.join(self.exits_dir, f"{exit_id}.json")

    def save_exit(self, ex: dict[str, Any]) -> str:
        path = self.exit_path(ex["exit_id"])
        if os.path.exists(path):
            raise FileExistsError(f"退出单 {ex['exit_id']} 已存在且不可变")
        write_json(path, ex)
        self.store.event("custody_exit_completed", exit_id=ex["exit_id"],
                         receipt_id=ex["source_receipt"]["receipt_id"],
                         returned_lots=ex["returned_lots_text"], account_id=ex["account_id"])
        return path

    def load_exit(self, exit_id: str) -> dict[str, Any]:
        return load_json(self.exit_path(exit_id))

    def list_exits(self) -> list[dict[str, Any]]:
        if not os.path.isdir(self.exits_dir):
            return []
        return [load_json(os.path.join(self.exits_dir, n))
                for n in sorted(os.listdir(self.exits_dir)) if n.endswith(".json")]

    # ---- 次日账（每次分配覆盖写，带版本号；行状态留痕） ----
    def save_ledger(self, ledger: dict[str, Any]) -> str:
        write_json(self.ledger_path, ledger)
        self.store.event("next_day_ledger_updated", version=ledger["version"],
                         lines=len(ledger["lines"]), waiting=ledger["waiting_count"],
                         done=ledger["done_count"])
        return self.ledger_path

    def load_ledger(self) -> dict[str, Any] | None:
        return load_json(self.ledger_path) if os.path.exists(self.ledger_path) else None


# --------------------------------------------------------------------------- #
# 结算研究侧：从回单 + 对照表构造次日凭据
# --------------------------------------------------------------------------- #
@dataclass
class VoucherSource:
    receipt_id: str
    order_id: str
    day_id: str
    revision: int
    revision_label: str
    table_path: str
    table_sha256: str | None
    co_movement: Any
    y_ss: Any
    x_exposure: int
    target: Fraction
    net_sold_after: int
    unfilled: Fraction                       # 仍需承接部分 = 目标 − 成交后净卖
    filled_lots: int
    side: str
    receipt_status: str


def build_voucher_source(store: Store, receipt_id: str) -> VoucherSource:
    """从一张已落盘回单还原次日凭据所需的全部可核对字段。"""
    r = store.load_receipt(receipt_id)
    rr = r["research_ref"]
    tpath = rr.get("table_path") or ""
    digest = rr.get("table_sha256")
    if digest is None and os.path.exists(tpath):
        digest = sha256_file(tpath)
    target = F(r["target"]) if r.get("target") is not None else Fraction(0)
    unfilled = F(r["unfilled_target"]) if r.get("unfilled_target") is not None else Fraction(0)
    return VoucherSource(
        receipt_id=r["receipt_id"], order_id=r["order_id"],
        day_id=rr["day_id"], revision=int(rr["revision"]),
        revision_label=rr.get("revision_label", f"R{rr['revision']}"),
        table_path=tpath, table_sha256=digest,
        co_movement=rr.get("co_movement"), y_ss=rr.get("y_ss"),
        x_exposure=int(r["x_exposure"]), target=target,
        net_sold_after=int(r["net_sold_after"]), unfilled=unfilled,
        filled_lots=int(r["filled_lots"]), side=r["side"],
        receipt_status=r["status"],
    )


def issue_voucher(cs: CustodyStore, series_id: str, source: VoucherSource,
                  *, version: int = 1, supersedes: str | None = None,
                  note: str = "") -> dict[str, Any]:
    """结算研究侧出一张次日凭据；不可变，修订（真实余量变化）走 supersedes 链。"""
    vid = cs._next_id("SH", cs.vouchers_dir)
    # 仍需承接 > 0 才是待接；=0 表示盘终纸面已对齐，无需托管承接
    status = "OPEN" if source.unfilled > 0 else "SETTLED"
    voucher = {
        "schema": "hedgebook.next_day_voucher/v1",
        "voucher_id": vid,
        "series_id": series_id,
        "version": version,
        "supersedes": supersedes,
        "created_at": now_iso(),
        "kind": "next_day_carry_voucher",
        "status": status,
        "note": note,
        # 三要素：成交号 / 暴露量 / 仍需承接部分
        "source": {
            "receipt_id": source.receipt_id,
            "order_id": source.order_id,
            "day_id": source.day_id,
            "revision": source.revision,
            "revision_label": source.revision_label,
            "table_path": source.table_path,
            "table_sha256": source.table_sha256,
            "receipt_status": source.receipt_status,
            "side": source.side,
            "filled_lots": source.filled_lots,
        },
        "x_exposure": source.x_exposure,
        "co_movement": source.co_movement,
        "y_ss": source.y_ss,
        "target": f_json(source.target),
        "target_text": frac_text(source.target),
        "net_sold_after": source.net_sold_after,
        "remaining": f_json(source.unfilled),
        "remaining_text": frac_text(source.unfilled),
        "trace_note": "仍需承接 = 目标净卖 − 成交后净卖；回单/订单/对照表 sha256 逐项可回查。",
    }
    cs.save_voucher(voucher)
    return voucher


def revise_voucher(cs: CustodyStore, prior: dict[str, Any], new_source: VoucherSource,
                   *, note: str = "") -> dict[str, Any]:
    """研究侧独立改合法价差导致真实余量变化：旧凭据不动，另发同 series 的新版本。"""
    if new_source.revision <= int(prior["source"]["revision"]):
        raise ValueError("修订凭据必须引用更高修订号的合法行情（真实余量变化）")
    return issue_voucher(
        cs, prior["series_id"], new_source,
        version=int(prior["version"]) + 1, supersedes=prior["voucher_id"],
        note=note or f"合法价差修订：余量 {prior['remaining_text']} -> {frac_text(new_source.unfilled)}",
    )


# --------------------------------------------------------------------------- #
# 托管账：账户、退出退回、甲乙分配、次日账
# --------------------------------------------------------------------------- #
def create_custody_account(cs: CustodyStore, account_id: str, *, available: Any,
                           min_piece: Any, note: str = "") -> dict[str, Any]:
    """托管账独立开立承接账户：可用仓位、最小片由托管侧自行决定。"""
    if cs.account_exists(account_id):
        raise FileExistsError(f"托管账户 {account_id} 已存在")
    avail, piece = F(available), F(min_piece)
    if piece <= 0:
        raise ValueError("最小片必须为正")
    account = {
        "schema": "hedgebook.custody_account/v1",
        "account_id": account_id,
        "created_at": now_iso(),
        "note": note,
        "capacity": {"available": f_json(avail), "available_text": frac_text(avail),
                     "min_piece": f_json(piece), "min_piece_text": frac_text(piece)},
        # 已交接原份额：盘终从套保席交到托管账、等待次日处理的旧仓
        "handed_over": [],
        "returned_lots": f_json(Fraction(0)),
        "returned_lots_text": "0",
        "free_after_returns": f_json(avail),
        "free_after_returns_text": frac_text(avail),
        # 免费仓位 = 可用仓位 + 已退回释放的份额；初始无退回即等于可用仓位
        "updated_at": now_iso(),
    }
    cs.save_account(account)
    cs.store.event("custody_account_opened", account_id=account_id,
                   available=frac_text(avail), min_piece=frac_text(piece))
    return account


def hand_over_legacy(cs: CustodyStore, account_id: str, receipt_id: str, lots: Any,
                     *, note: str = "") -> dict[str, Any]:
    """登记一笔“已交接原份额”（引用原已成交旧仓回单），尚未退回。"""
    account = cs.load_account(account_id)
    lots = F(lots)
    if any(h["receipt_id"] == receipt_id for h in account["handed_over"]):
        raise ValueError(f"回单 {receipt_id} 的原份额已登记交接，不得重复")
    account["handed_over"].append({
        "receipt_id": receipt_id, "lots": f_json(lots), "lots_text": frac_text(lots),
        "status": "HELD", "handed_at": now_iso(), "note": note,
    })
    account["updated_at"] = now_iso()
    cs.save_account(account)
    cs.store.event("custody_handed_over", account_id=account_id, receipt_id=receipt_id,
                   lots=frac_text(lots))
    return account


def _apply_capacity(account: dict[str, Any], available: Fraction | None = None,
                    min_piece: Fraction | None = None) -> None:
    """托管侧独立改承接能力：只动可用仓位/最小片，不碰研究侧凭据。"""
    cap = account["capacity"]
    if available is not None:
        cap["available"], cap["available_text"] = f_json(available), frac_text(available)
    if min_piece is not None:
        if min_piece <= 0:
            raise ValueError("最小片必须为正")
        cap["min_piece"], cap["min_piece_text"] = f_json(min_piece), frac_text(min_piece)
    free = F(cap["available"]) + F(account["returned_lots"])
    account["free_after_returns"], account["free_after_returns_text"] = f_json(free), frac_text(free)
    account["updated_at"] = now_iso()


def update_capacity(cs: CustodyStore, account_id: str, *, available: Any = None,
                    min_piece: Any = None, note: str = "") -> dict[str, Any]:
    """用同一凭据期间，托管账独立调整承接能力（可用仓位/最小片）。"""
    account = cs.load_account(account_id)
    _apply_capacity(account,
                    None if available is None else F(available),
                    None if min_piece is None else F(min_piece))
    cs.save_account(account)
    cs.store.event("custody_capacity_changed", account_id=account_id,
                   available=account["capacity"]["available_text"],
                   min_piece=account["capacity"]["min_piece_text"], note=note)
    return account


def exit_with_legacy(cs: CustodyStore, account_id: str, receipt_id: str,
                     *, note: str = "") -> dict[str, Any]:
    """接件后用原已成交旧仓完成一张退出单：真正退回该回单的已完成份额。

    退回后该笔交接份额标记 RETURNED，账户 free_after_returns 相应增加，
    退出单 EX-xxxx 不可变，全程引用原回单成交号。
    """
    account = cs.load_account(account_id)
    held = next((h for h in account["handed_over"] if h["receipt_id"] == receipt_id), None)
    if held is None:
        raise KeyError(f"账户 {account_id} 没有回单 {receipt_id} 的已交接原份额，无法退出")
    if held["status"] != "HELD":
        raise RuntimeError(f"回单 {receipt_id} 份额状态 {held['status']}，已退出不可重复退")
    receipt = cs.store.load_receipt(receipt_id)
    lots = F(held["lots"])
    held["status"] = "RETURNED"
    held["returned_at"] = now_iso()
    returned = F(account["returned_lots"]) + lots
    account["returned_lots"], account["returned_lots_text"] = f_json(returned), frac_text(returned)
    _apply_capacity(account)  # 重算 free = available − returned
    ex_id = cs._next_id("EX", cs.exits_dir)
    ex = {
        "schema": "hedgebook.custody_exit/v1",
        "exit_id": ex_id,
        "created_at": now_iso(),
        "account_id": account_id,
        "kind": "legacy_position_exit",
        "note": note,
        "source_receipt": {
            "receipt_id": receipt["receipt_id"], "order_id": receipt["order_id"],
            "seat_id": receipt["seat_id"], "side": receipt["side"],
            "filled_lots": receipt["filled_lots"],
            "day_id": receipt["research_ref"]["day_id"],
            "revision": receipt["research_ref"]["revision"],
        },
        "returned_lots": f_json(lots),
        "returned_lots_text": frac_text(lots),
        "account_returned_total": f_json(returned),
        "account_returned_total_text": frac_text(returned),
        "free_after_returns": account["free_after_returns"],
        "free_after_returns_text": account["free_after_returns_text"],
    }
    cs.save_account(account)
    cs.save_exit(ex)
    return ex


# --------------------------------------------------------------------------- #
# 甲乙合同分配
# --------------------------------------------------------------------------- #
@dataclass
class Party:
    party_id: str
    integer_due: Fraction = Fraction(0)     # 甲：整数额，今日必须交；乙路径里作为成组整数部分
    tail_due: Fraction = Fraction(0)        # 乙：尾差，可两班任一班交付
    guaranteed: Fraction = Fraction(0)      # 同一组输入里“无论如何可领”的保底仓位（甲）


def _can_place(qty: Fraction, free: Fraction, min_piece: Fraction) -> bool:
    return qty == 0 or (qty >= min_piece and qty <= free)


def allocate(cs: CustodyStore, account_id: str, voucher: dict[str, Any],
             jia: Party, yi: Party, *, path: str) -> dict[str, Any]:
    """把凭据里的次日余量分配到甲/乙两户，落次日账。

    合同约束：
      * 甲的整数额今天必须交（DONE，今日班）；
      * 乙的尾差允许在早/晚任一班交付（OPEN/WAITING，等配对或等成组交换）；
      * 同一组输入保留一份甲无论如何可领的保底仓位；库存有限，超出免费仓位的部分排队。
    两条路径：
      * early_exit_pair：早退整数把尾差等配对——甲整数今日交，乙尾差挂次日等配对，
        不额外预留；
      * reserve_swap：预留相容仓位后成组交换——先冻结一份与尾差相容的预留仓位，
        甲整数照交，乙尾差与预留仓位成组，在选定班别交换。
    """
    account = cs.load_account(account_id)
    remaining = F(voucher["remaining"])
    free0 = F(account["free_after_returns"])
    piece = F(account["capacity"]["min_piece"])
    guaranteed = jia.guaranteed

    # 保底校验：甲无论如何可领的仓位必须落在账户可用范围内
    if guaranteed > free0:
        raise ValueError(f"甲保底仓位 {frac_text(guaranteed)} 超过免费仓位 {frac_text(free0)}")

    lines: list[dict[str, Any]] = []
    free = free0
    reserved = Fraction(0)

    if path == PATH_RESERVE:
        # 预留相容仓位：至少能容纳乙尾差，且满足最小片
        reserved = max(yi.tail_due, piece) if yi.tail_due > 0 else Fraction(0)
        if reserved > free - guaranteed:
            raise ValueError(f"库存不足：预留 {frac_text(reserved)} 后无法保住甲保底 {frac_text(guaranteed)}")
        lines.append({
            "line_id": "L-RESERVE", "kind": "reserve", "party_id": "POOL",
            "quantity": f_json(reserved), "quantity_text": frac_text(reserved),
            "status": "RESERVED", "shift": None,
            "detail": f"预留相容仓位 {frac_text(reserved)}，专等乙尾差成组交换，未交换前不得另给他人",
        })
        free -= reserved

    # 甲：整数额今日必交（含保底那份）
    jia_qty = jia.integer_due
    if not _can_place(jia_qty, free, piece):
        raise ValueError(f"甲整数 {frac_text(jia_qty)} 无法在免费仓位 {frac_text(free)}（最小片 {frac_text(piece)}）内今日交付")
    free -= jia_qty
    lines.append({
        "line_id": "L-JIA", "kind": "delivery", "party_id": jia.party_id,
        "quantity": f_json(jia_qty), "quantity_text": frac_text(jia_qty),
        "status": "DONE", "shift": "early",
        "guaranteed_included": f_json(guaranteed),
        "detail": f"甲整数额今日必交（含无论如何可领保底 {frac_text(guaranteed)}），已办完",
    })

    # 乙：尾差两班任交
    yi_qty = yi.tail_due
    allocated_total = jia_qty + reserved
    if yi_qty <= 0:
        yi_status, yi_shift, yi_detail = "DONE", "early", "乙无尾差，无需承接"
    elif path == PATH_EARLY:
        # 尾差等配对：今日不占额外仓位，挂次日
        yi_status, yi_shift = "WAITING_PAIR", "either"
        yi_detail = (f"早退整数后乙尾差 {frac_text(yi_qty)} 等配对；可在早班或晚班交付，"
                     f"今日未占仓位，免费仓位 {frac_text(free)} 可另给他人")
    else:
        # 成组交换：尾差与预留仓位相容，排队到选定班别交换
        if yi_qty > reserved:
            raise ValueError("预留相容仓位不足以容纳乙尾差")
        yi_status, yi_shift = "WAITING_SWAP", "late"
        yi_detail = (f"乙尾差 {frac_text(yi_qty)} 与预留 {frac_text(reserved)} 成组，"
                     f"约定晚班交换；交换完成前预留仓位不得另给他人")
    lines.append({
        "line_id": "L-YI", "kind": "tail", "party_id": yi.party_id,
        "quantity": f_json(yi_qty), "quantity_text": frac_text(yi_qty),
        "status": yi_status, "shift": yi_shift, "detail": yi_detail,
    })

    # 余量守恒核对：甲整数 + 乙尾差 = 凭据仍需承接部分
    if jia_qty + yi_qty != remaining:
        raise ValueError(
            f"分配不守恒：甲 {frac_text(jia_qty)} + 乙尾差 {frac_text(yi_qty)} "
            f"≠ 凭据余量 {frac_text(remaining)}")

    done = [ln for ln in lines if ln["status"] == "DONE"]
    waiting = [ln for ln in lines if ln["status"] != "DONE"]
    prior = cs.load_ledger()
    version = 1 if prior is None else int(prior["version"]) + 1
    ledger = {
        "schema": "hedgebook.next_day_ledger/v1",
        "version": version,
        "updated_at": now_iso(),
        "account_id": account_id,
        "path": path,
        "path_label": "早退整数、尾差等配对" if path == PATH_EARLY else "预留相容仓位、成组交换",
        "voucher_ref": {"voucher_id": voucher["voucher_id"], "series_id": voucher["series_id"],
                        "version": voucher["version"], "remaining_text": voucher["remaining_text"]},
        "capacity_snapshot": {
            "available": account["capacity"]["available_text"],
            "min_piece": account["capacity"]["min_piece_text"],
            "free_before": frac_text(free0),
            "reserved": frac_text(reserved),
            "free_after_alloc": frac_text(free),
        },
        "lines": lines,
        "done_count": len(done),
        "waiting_count": len(waiting),
        "waiting_parties": [ln["party_id"] for ln in waiting],
        "reusable_spare": {
            "text": frac_text(free),
            "can_give_others": path == PATH_EARLY and free > 0,
            "rule": ("早退路径：未预留，免费仓位可再分给他人" if path == PATH_EARLY
                     else "预留路径：预留仓位冻结，交换前不得另给他人"),
        },
    }
    cs.save_ledger(ledger)
    cs.store.event("next_day_allocation", account_id=account_id, path=path,
                   voucher_id=voucher["voucher_id"], jia=frac_text(jia_qty),
                   yi_tail=frac_text(yi_qty), waiting=len(waiting))
    return ledger
