# 盘终半格对冲 · 次日托管交接结论

> 工作树：`/workspace/.worktrees/custody`（分支 `custody-pilot`，与主工作树 `/workspace` 隔离）
> 一键复现：`python3 -m hedgebook.cli custody-demo --root <dir>`
> 测试：`python3 -m unittest discover -s tests`（33 项：原 18 + 新增 15）

## 0. 一句话回答开头一问：托管组记入明日的是哪档余量？

盘终纸面差的那**半格**，托管组记入明日的不是“被压成零”的空单，而是**目标净卖 − 成交后净卖
的仍需承接部分**，落在次日凭据 `SH-0001` 的 `remaining` 字段。半格演练里目标 4 手、实卖 3 手，
所以**记入明日的是 1 手尾差（OPEN）**，挂在订单 `ORD-0001` / 回单 `RCPT-0001` 名下。
旧询价台把 `0.5` 用 `int()` 截成 `0` 并抛 `Fraction(0,0)`，才会丢单/留零回单；修复后半格全程
按 `Fraction` 精确记账（见第 1 节）。

## 1. 先修原询价台“小数压成零”

- 病灶：`hedgebook/research.py` 的 `target_for_exposure` 原写
  `Fraction(int(co_movement), int(y_ss))`。Y 只变半格时 `C=0.5、S=0.25` 被截成 `0/0`，
  直接 `ZeroDivisionError: Fraction(0, 0)`，合法合成行情丢单。
- 修复：改为 `Fraction(co_movement) / Fraction(y_ss) * exposure`，半格/ quarter 格精确表示，
  整数口径与原黄金结果逐字节一致（18 项老测试全过）。
- 回归：`known_issues/decimal_lots.py` 由失败转绿；新增 `DecimalHalfGridFixTests` 4 项，
  含“半格出真实回单 RCPT-0001 实卖 3 手、未成交差 1，而非零回单”。

| 行情 | ΔY | C | S | E | 修复前 | 修复后目标 |
|---|---:|---:|---:|---:|---|---:|
| 半格 | +0.5 | 0.5 | 0.25 | 2 | `Fraction(0,0)` 崩 | **4** |
| quarter 格 | +0.25 | 0.25 | 0.0625 | 1 | 崩 | **4** |
| 整数对照 | +1 | 1 | 1 | 2 | 2 | **2**（不变） |

## 2. 两套独立账本与凭据链（顺序对应题面）

**结算研究侧（凭据，不可变 + 修订另发新版）**

| 凭据 | series | 版本 | supersedes | 成交号 | E（暴露） | 仍需承接 | 状态 |
|---|---|---:|---|---|---:|---:|---|
| SH-0001 | CARRY-CUSTODY-01 | v1 | — | RCPT-0001 / ORD-0001 | 2 | **1** | OPEN |
| SH-0002 | CARRY-CUSTODY-01 | v2 | SH-0001 | RCPT-0002 / ORD-0002 | 2 | **0** | SETTLED |
| SH-0003 | CARRY-CUSTODY-02 | v1 | — | RCPT-0001（甲乙合同演练） | 2 | 1 | OPEN |

- 三要素齐备且可核对：成交号（回单/订单）、X 暴露量 `x_exposure`、仍需承接
  `remaining = 目标 − 成交后净卖`；凭据内嵌引用表 `table_sha256`，可 `audit` 回查到两段行情。
- **先独立改合法价差**：R2 把 Y 收盘 20.5→21（半格→整格，ΔY +0.5→+1），C/S 变 1/1、目标降到 2。
  托管据 R2 新表产生 `RCPT-0002` 买回 1 手，净卖 3→2 对齐新目标；研究侧**另发 SH-0002**，
  旧 SH-0001 原样不动（修订号必须更高，否则 `revise_voucher` 拒绝）。
- **后用同一凭据改托管承接能力**：托管侧只改自己账户的可用仓位/最小片（5→6、最小片保持 1/2
  半格相容），研究表 sha 与旧凭据均不触碰——两边职责互不串改。

**托管账（独立决定仓位/最小片/已交接原份额，接件后真退回）**

- 开户 `custody-pool`：可用 5、最小片 1/2。
- 登记已交接原份额：回单 RCPT-0001 的 3 手旧仓（HELD）。
- 退出单 **EX-0001**：用**原已成交旧仓回单 RCPT-0001** 真正退回 3 手已完成份额，
  账户累计退回 3、免费仓位 5+3=**8**；同一旧仓重复退出被幂等保护拒绝。

## 3. 选一路：乙何时拿到尾差、备用仓位能否再给别人、已办份额怎样查

次日账把 1 手余量守恒拆为 **甲整数 1/2（含无论如何可领保底 1/2）+ 乙尾差 1/2**。
系统把两路都实现并落盘，**主选路径 A（早退整数、尾差等配对）**：

### 路径 A（采用）：早退整数把尾差等配对 — 次日账 v1
| 行 | 户 | 数量 | 状态 | 班 | 含义 |
|---|---|---:|---|---|---|
| L-JIA | 甲 | 1/2 | **DONE** | 早班 | 整数额（含保底 1/2）今日必交，**已办完** |
| L-YI | 乙 | 1/2 | **WAITING_PAIR** | **任一班** | 尾差等配对，早班或晚班交付均可 |

- **乙什么时候拿到尾差**：今日不占仓位、不交付；挂 `WAITING_PAIR`，**次日早班或晚班任一有配对即交**。
- **备用仓位能否再给别人**：**能**。本路径不预留，分配后免费仓位 17/2（演示账）/15/2（CLI 账）
  仍可分给他人，`reusable_spare.can_give_others = true`。
- **已办份额怎样查**：甲的 1/2 在次日账 `L-JIA=DONE`；3 手已完成份额在退出单
  `EX-0001`（引用 RCPT-0001）；回单 `receipt show RCPT-0001`、凭据 `custody show`、
  事件流 `events.jsonl`（`custody_exit_completed` / `next_day_allocation`）四处可回查。

### 路径 B（备选，系统同样可跑）：预留相容仓位后成组交换 — 次日账 v2
| 行 | 户 | 数量 | 状态 | 班 | 含义 |
|---|---|---:|---|---|---|
| L-RESERVE | POOL | 1/2 | **RESERVED** | — | 相容仓位冻结，专等乙尾差成组 |
| L-JIA | 甲 | 1/2 | **DONE** | 早班 | 整数今日照交 |
| L-YI | 乙 | 1/2 | **WAITING_SWAP** | **晚班** | 与预留成组，约定晚班交换 |

- 乙在**晚班**随成组交换拿到尾差；交换完成前**预留仓位不得另给他人**
  （`can_give_others = false`）。

> 切换命令：`custody allocate --path early` 或 `--path reserve`。次日账每次分配版本号 +1，
> 行状态（DONE / WAITING_PAIR / WAITING_SWAP / RESERVED）全部留痕。

## 4. 哪行已办完、哪户等接（次日账结论）

- **已办完**：甲的整数行 `L-JIA = DONE`（今日早班，保底在内）；退出单 EX-0001 的 3 手旧仓已退回。
- **等接的户**：**乙**（路径 A 为 `WAITING_PAIR` 任一班等配对；路径 B 为 `WAITING_SWAP` 晚班等交换）。
- 余量守恒在引擎内强校验：甲整数 + 乙尾差必须等于凭据 `remaining`，否则拒绝记账；
  甲保底仓位若超过免费仓位同样拒绝（库存有限）。

## 5. 落盘布局与命令

```
<root>/custody/
  vouchers/SH-xxxx.json + vouchers.jsonl   次日凭据（不可变，supersedes 修订链）
  accounts/<id>.json                        可用仓位/最小片/已交接/已退回/免费仓位
  exits/EX-xxxx.json                        退出单（引用原回单成交号）
  ledger/next_day_ledger.json               次日账（版本化，逐行状态）
CUSTODY_REPORT.md                           剧本全程报告
```

```bash
python3 -m hedgebook.cli custody-demo --root /workspace/custody_demo
python3 -m hedgebook.cli custody show --root <root>
# 手工：account-open / handover / exit / voucher / revise / capacity / allocate --path early|reserve
```
