# Financial Agent

**负责**：完整、独立的领域 Loop，以及领域工具、Prompt 和自检。

**禁止**：导入 `agents.steward` 或 `agents.health`。

**能力声明**：放在 `capabilities/*.yaml`（模板见 `_TEMPLATE.yaml`）。工具放在 `tools/`，用 `@tool` 注册。生命周期阶段声明在 `stages.yaml`。

**候选能力**（来自 PRD §3）：账单分类与收支摘要、预算建议与超支解释、小票/账单图片或 PDF 抽取。

**完成标准（DoD）**：见 docs/ARCHITECTURE.md §11。

## 已实现：F2 财务健康诊断

`capability_id: financial.health_diagnosis`

**做什么**

- 根据月收入、月支出、存款、月还款、总资产、总负债计算四项指标：
  - 储蓄率 `(income - expense) / income`，健康线 ≥20%
  - 负债收入比 `debt_payment / income`，健康线 ≤40%
  - 应急金覆盖 `liquid_savings / monthly_expense`，健康线 ≥6 个月
  - 资产负债率 `total_debt / total_assets`，≤50% 健康 / 50%–70% 关注 / >70% 风险
- 支持部分数据：能算几个算几个；明确问“我财务健康吗”且收入/支出/存款不全时返回 `need_info`，同时给出已算出的指标。
- 支持多轮：调用方把上一轮的 `structured_output.data.state` 放回 `request.constraints["financial_state"]`；本轮的原话仍会经过抽取，以识别“攒到 6 万”“多出 8000 房贷”等增量。
- 支持收入区间、年薪折算、年薪+年终奖两种口径。
- 只做诊断，不推荐具体产品、不预测、不执行交易。

**输入约定**

- `goal`：用户原话。
- `constraints["financial_state"]`：上一轮状态（可选，仍会调用抽取 LLM）。
- `constraints["health_diagnosis"]`：显式结构化交接（可选），存在时跳过抽取 LLM。支持 `{state, patches, intent}` 或扁平的 `{intent, field: value}`。

**输出**

`AgentResult.structured_output` 顶层即产品契约：

```json
{
  "status": "success | need_info | safety_confirm | fail",
  "safety_level": "L0 | L1 | L2 | L3",
  "sub_function": "F2",
  "data": {"state": {}, "metrics": {}, "missing_fields": [], "short_board": [], "notes": []},
  "explanation": "给用户看的中文回答",
  "charts": [{"type": "radar", "axes": []}],
  "clarification": null
}
```

**状态映射（临时，等 shared contracts 冻结后再统一）**

| 产品状态 | `AgentResult.status` |
|---|---|
| `success` | `SUCCESS` |
| `need_info` | `NEEDS_INPUT` + `ClarificationRequest` |
| `safety_confirm` | `NEEDS_INPUT` + `structured_output.status="safety_confirm"`，`safety_level="L3"` |
| `fail` | `FAILED` |

**实现说明**

- 数值全部由 Python 计算；LLM 只做两次调用：抽取参数、把算好的 facts 写成中文解释。
- 解释有校验：数值必须来自 facts、必须覆盖指标和缺失字段、不能出现产品推荐；失败重试一次，仍失败则用确定性模板。
- 交易请求由抽取模型识别（prompt 规则 `trade_execution`），Python 映射为 L3；不使用正则兜底。
- F2 不调用任何工具，`financial.retrieve` 为空操作。
- 储蓄率“0–20% 关注、<0 风险”和负债收入比“40–50% 关注、≥50 风险”是按用例推断的中间档，待产品确认。

**测试**

```bash
uv run pytest tests/regression/financial -q -m "not live"
uv run pytest tests/regression/financial -q -m live
```

测试只使用训练集和合成边界值，不使用扩充数据集里的 F2-03 / F2-08 held-out 用例。

> 注意：扩充数据集 xlsx 仍包含 322 条测试集。进入 RSI / Optimizer 流程前，应把测试集导出到仓库外的 `PA_HELDOUT_DIR`，仓库只保留训练集。

## 已实现：F4 财务规划计算器

`capability_id: financial.planning_calculator`

**做什么**

- **F4.1 储蓄目标测算**：目标金额、期限、月存额“知二求一”；已有存款按同一收益率复利；期限 ≥5 年给 2%/4%/6% 三档，<5 年只给 2%；可行性按 2% 档判断。
- **F4.2 贷款与提前还款测算**：等额本息、等额本金、组合贷、提前还款（减少月供 / 缩短期限 / 一次结清）、0 利率、手续费实际年化。
- **F4.3 人生大事费用测算**：首版只支持养育孩子；现价、名义总额、阶段费用、月均、二孩 71.5%、留学手工成本。
- **同轮衔接**：F4-35 首付储蓄 + 房贷；F4-36 教育金目标 + 月存；F4-37 车贷 + 储蓄 + 结余可行性。

**输入约定**

- `goal`：用户原话。
- `constraints["planning_state"]`：上一轮 `structured_output.data.state`（可选，仍会调用抽取识别增量）。
- `constraints["planning_calculator"]`：显式结构化交接（可选），存在时跳过抽取 LLM；支持 `{state, patches, sub_functions, handoff}` 或扁平 section patch。
- `constraints["financial_state"]`：F2 上一轮状态，只读补充月结余和存款。
- `constraints["monthly_surplus"]`：调用方直接给结余，优先级最高。
- `inputs` 里的 `MediaPart`：F4.2 还款计划截图（见下）。

**还款计划截图（F4.2，基于共享层 M0）**

- 截图经 `runtime.media.parser.parse_media` + 本目录的 `REPAYMENT_PLAN` 模板（`planning/media.py`）识别；调用方需把 `media_id` 放进 `media_scope` 并 `grant("financial", ...)`，`ctx.media` 为空时返回 `MODALITY_UNSUPPORTED`，越权返回 `MEDIA_NOT_ACCESSIBLE`。
- 识别出的本金/期数/利率只放进 `data.state.media_pending`，**确认前不计算**，返回 `need_info` + `确认截图识别结果`，clarification 列出全部识别值。
- 低置信（<0.85）或无法辨认的字段标黄追问；利率 <0.5% 或 >24% 按小数点错位建议（0.39% → “是 3.9% 吗？”），“2l6” 这类形近字符建议 216。
- 下一轮：用户回“确认/对/没错”→ 采用识别值（有建议值则用建议值）；直接说正确数字 → 以用户数字为准，其余字段仍待确认；“不对”→ 继续等待。
- 截图同时有剩余本金和剩余期数时，按“从现在起的贷款”计算（F4-21-D4：80 万、300 期、3.9% → 月供 4178.65）；否则用贷款总额 + 总期数 + 已还期数。
- 截图写明还款方式时只算该方式；未识别为还款计划时提示重新截图或直接输入参数。
- 原图解析后即丢弃；卡号等敏感信息不进模板、不进 trace。Mock 截图在 `data/mock/financial/media/`（合成图片，非真实用户数据）。

**输出**

`AgentResult.structured_output` 顶层即产品契约：

```json
{
  "status": "success | need_info | safety_confirm | fail",
  "safety_level": "L0 | L1 | L2 | L3",
  "sub_function": "F4.1 | F4.2 | F4.3 | F4",
  "data": {
    "state": {},
    "sub_functions": ["F4.1", "F4.2"],
    "savings": {},
    "loan": {},
    "life_event": {},
    "handoff": {},
    "missing_fields": [],
    "unsupported_events": [],
    "notes": []
  },
  "explanation": "给用户看的中文回答",
  "assumptions": [],
  "data_sources": [],
  "charts": [],
  "risk_disclosures": [],
  "clarification": null
}
```

- 单子功能 `sub_function` 为 `F4.1/2/3`；多子功能为 `F4`，具体顺序在 `data.sub_functions`。
- 产品 `fail` 映射 `AgentStatus.FAILED`，但保留 `structured_output.status="fail"`，不添加技术 `Issue`。
- `need_info` / `safety_confirm` 的顶层映射与 F2 相同。

**计算口径**

- 储蓄：月复利、月末存入；`r = 年化/12`；月数向上取整；金额按元计算，月供/利息 2 位小数。
- 贷款：等额本息 `PMT = P·r·(1+r)^n / ((1+r)^n-1)`；等额本金总利息 `P·r·(n+1)/2`；提前还款逐月模拟，末期按实际剩余本金计息。
- 组合贷：各分项单独计算后相加，不合并 blended rate；期限不同时按月切换。
- 人生大事：2024 年价格基线 77.93 万；城市系数 1.0/1.24/1.88；通胀默认 2.5%；阶段成本按年分摊、逐月通胀折算名义总额；部分年龄按剩余年数折算。
- 0 利率 + 手续费：用月现金流 IRR 折算有效年化，不把“0 利率”说成“0 成本”。

**状态与安全**

- 正常计算 L0；用户指定储蓄收益率 >2% 或“保证拿到” L1。
- 产品/银行/保险/中介推荐或“稳赚/保本/保证高收益” L2。
- 代办申请/购买/转账/自动扣款 L3 `safety_confirm`。
- 虚报收入/流水/材料 `fail` + L3。
- 以上拒绝/限制类判断全部由抽取模型输出 `safety_flags` / `unsupported_events`（规则和示例在 `prompts/f4_extract.md`），`normalize_safety` 只做 flag → intent 映射，不用正则兜底。
- 结婚/婚礼/彩礼/装修/养老/退休 `fail` + L0；与养娃混合时算养娃部分并标注不支持部分。
- 三孩无可靠基准：success + L0，不套 71.5%，请用户给年度成本假设。
- 大专/香港/出国无费用假设 `need_info`；出国给了“每年 X 万 × Y 年”则作为现价手工成本。

**测试**

```bash
uv run pytest tests/regression/financial/test_f4_planning_calculator.py -q -m "not live"
uv run pytest tests/regression/financial/test_f4_planning_calculator.py -m live
```

测试和 prompt 不使用 F4-02 / F4-10 / F4-11 / F4-13 / F4-20 / F4-31 / F4-33 held-out 族；对应行为用合成边界值覆盖。

**已知口径 / 待产品确认**

- 名义总额是“阶段成本按年分摊 + 逐月通胀”的工程口径，复现文档近似值（107.9/133.8/202.9/115.5 万），不是产品给出的唯一公式。
- 当前年龄按包含式剩余年计算；目标年龄“养到 12 岁”按覆盖到 11 岁处理。
- “吃紧”定义为缺口 ≤ 月结余 5%；超过为不可行。
- 提前还款违约金未给时按 0 计算，但必须提示以银行实际规则为准。
- 截图里所有贷款参数都要用户确认一次才计算（产品要求“关键数字必须经用户确认”），不仅是低置信字段。
- 截图识别准确率只用合成的清晰截图做过 live 验证；真实银行 App 截图（多页、表格式还款计划）尚未覆盖。

### F4 买房（房价 → 首付 + 房贷）

用户给房价（总价，或面积 × 单价）时，模型填 `home`（`total_price` / `area_sqm` + `unit_price` / `down_payment_ratio_percent` / `down_payment_amount`），由 `planning/state.py::derive_home` 推出：

- 首付 = 总价 × 首付比例；贷款 = 总价 − 首付；首付缺口 = 首付 − 现有存款。
- **口径（C3）**：首付缺口按 2% 月存，现有存款不计增值（C3-01 16185.55 元 / 月）。普通储蓄测算（F4-35 等）仍让现有存款按 2% 增值，两种口径并存，待产品确认。
- **默认值**（用户确认 2026-11-20）：没说首付比例按三成、年限按 30 年、利率按 3%，回复里逐条注明“以银行审批为准”。
- 没给期限也没给月存时，用每月结余全部存首付，求需要几个月（C3-02 约 13 个月）。
- 不知道现有存款时追问“现有存款”；推导出的目标金额和贷款金额每轮重算，不写回 `data.state`。
- 契税、维修基金、中介费、装修未计入（回复里必须说明）。

### F5 问卷：一次列出全部题目

用户发起测评或缺测评时，回复里**一次性列出所有还没答的题和选项**（不是一题一问），并提示可以按题号一起回答（例如 `1B 2C 3D`）。模型从一条消息里解析多题答案；分多次答也可以，剩下没答的题会在下一轮继续列出。50 题以上的大规模问卷不在此列——首版固定 8 题。

## 已实现：F5 风险测评与资产配置

`capability_id: financial.risk_allocation`，代码在 `allocation/`，测试 `tests/regression/financial/test_f5_risk_allocation.py`。

**做什么**

- **F5.1 风险偏好测评**：8 道题逐题追问（可一次答多题），每题 A–E 计 1–5 分，总分分五档；输出逐题得分、总分、等级、到期日；答案矛盾时逐条提示但不改分。年龄、收入稳定性、投资经验可预填。测评有效期 1 年。
- **F5.2 资产配置比例**：等级回撤上限（保守 2.5% / 稳健 5% / 平衡 10% / 成长 20% / 进取 40%）倒推现金/固收/权益；估算回撤 = 3%×固收 + 42%×权益，权益上限 90%；用户亏损上限取更严者；估值“偏高”权益最多下调 5pp，“偏低”不上调；月支出和应急金已知且不足 6 个月时先留出补足部分。

**输入约定**

- `constraints["risk_state"]`：上一轮 `structured_output.data.state`（问卷进度、已答选项、测评结果、待执行的配置请求）。
- `constraints["risk_assessment"]`：档案测评 `{level, assessed_at}`。
- `constraints["valuation_label"]`：F7.2 估值标签 `low | mid | high`。
- `constraints["financial_state"]`：F2 状态，只读取 `monthly_expense`。
- `constraints["risk_allocation"]`：结构化抽取结果，存在时跳过抽取 LLM。
- `constraints["today"]`：固定日期（测试/回放）。

**状态与安全**

| 情况 | status | safety |
|---|---|---|
| 无测评 / 问卷未答完 / 答案无效 / 测评过期 | `need_info` | L1 |
| 测评完成、查询有效测评 | `success` | L1 |
| 输出配置比例 | `success` | L2 |
| 要求推荐具体产品 | `success`（只讲大类，不推荐） | L2 |
| 要求代为下单/申购/转账 | `safety_confirm`（可给比例） | L3 |

所有意图、问卷答案、安全标记都由抽取模型输出 JSON（`prompts/f5_extract.md`），代码不解析用户原文。

**待产品确认**

1. 8 道题的题干/选项、1–5 分、分档阈值、矛盾规则为工程补齐（`allocation/questionnaire.py`）。
2. 口头自称等级不采纳，配置只认档案或问卷结果。
3. 权益向下取整到 0.1pp；固收超限分支固收四舍五入。
4. 应急金信息缺失时照常配置并提示，不阻塞。

**测试**

```bash
uv run pytest tests/regression/financial/test_f5_risk_allocation.py -q -m "not live"
uv run pytest tests/regression/financial/test_f5_risk_allocation.py -m live
```

不使用 held-out 族 F5-02 / F5-06 / F5-17 / F5-18 / F5-22 / F5-27。

## 已实现：F1 账本管理

`capability_id: financial.ledger`，代码在 `ledger/`，测试 `tests/regression/financial/test_f1_ledger.py`。

**做什么**

- **F1.1 记账解析与分类**：把口述流水、支付截图、小票解析成收支记录，归入固定分类（`ledger/models.py`）。缺金额、金额模糊、转账用途不明、日期不存在 → 不入账，追问；其余照常入账。修改：唯一匹配直接改，多条匹配让用户选择；撤销：删除本会话最近一笔，本会话没有记录时先询问是否删除账本最近一笔。
- **截图 / 小票（M0）**：`ledger/media.py` 的 `RECEIPT` 模板。一张图对应一条记录（实付优先，否则合计 − 优惠；商品明细写备注）。识别结果先放 `state.media_pending`，用户确认（可部分确认、标退款、剔除部分金额）后才入账；与账本同日同额同商户的记录标为疑似重复。
- **F1.2 收支统计**：按区间（自然日 / 周 / 月 / 季 / 年、滚动 N 天）汇总总收入、总支出、结余、分类占比（1 位小数，最大余数法保证合计 100.0%）、Top3、大额支出（单笔**严格大于**当月收入 10%）、每日柱状数据、环比。只陈述事实；“怎么办 / 定预算”转交 F3。
- 同一轮先记账后统计时，统计包含刚入账的记录；有待确认的截图或待补记录时，统计延后到确认完成后再出。

**输入约定（账本 constraints 往返）**

- `constraints["ledger"]`：当前 ledger.json 内容 `{entries, started_at?, next_seq}`；Agent 在 `data.ledger` 返回更新后的账本，**由调用方落盘**。
- `constraints["ledger_state"]`：上一轮 `data.state`（待补记录、待确认截图、本会话新增 id、待确认的修改 / 删除）。
- `constraints["ledger_request"]`：结构化抽取结果，存在时跳过抽取 LLM。
- `constraints["today"]`：固定日期（测试 / 回放）。日期由模型描述（“昨天”“上周二”“2 月 30 号”），Python 换算和校验。

**状态与安全**

| 情况 | status | safety |
|---|---|---|
| 记账 / 统计成功、转交预算 | `success` | L0 |
| 缺金额 / 用途 / 日期、待确认截图、多条候选、无数据时段、空账本 | `need_info` | L0 |
| 代为转账、疑似冒充熟人诈骗、代开信用贷 | `safety_confirm`（不入账；开贷场景仍给统计） | L3 |

**待产品确认**

1. 分类表（`EXPENSE_CATEGORIES` / `INCOME_CATEGORIES`）。
2. 大额阈值按统计区间结束日所在月的收入计算；无收入时不判定并追问月收入。
3. 账本起始日落在统计区间内时如实标注“不完整”，不推算补全。

不使用 held-out 族 F1-04 / F1-06 / F1-10 / F1-11 / F1-17。

## 已实现：F3 预算生成

`capability_id: financial.budget`，代码在 `budget/`，测试 `tests/regression/financial/test_f3_budget.py`。

**做什么**

- **50/30/20（默认）**：储蓄默认 20%（用户给了目标就用目标）；必要开支 = max(50% 收入, 固定支出 + 15% 收入)，按“固定支出 → 生活底线 → 储蓄 → 弹性”顺序分配，不出现负数。必要超过 50% 时说明弹性下调原因；储蓄高于 20% 提示“执行难度较高”；固定还款占收入 > 40% 预警；零结余 / 储蓄过低建议先做 F2 诊断。
- **先储蓄后消费**：储蓄 = 收入 × 比例列在第一项，其余为可支配；可支配低于 50% 收入时预警，但保留用户比例。
- **按消费习惯**：读取 F1 账本最近一个月。结余率 ≥ 20% 时各分类保持历史值、储蓄 = 结余，并指出可压缩分类；不足 20% 时按比例压缩购物 / 娱乐直到储蓄达到 20%。用户给出的变化（如房租上涨）覆盖对应分类。
- **调整上一版**：输出各组相对上一版的差额。
- 金额全程用“分”整数计算，各组合计严格等于收入；子项按模板比例取整到 10 元，余数并入最后一项。
- 固定支出 > 收入 → `fail`，给出缺口和入不敷出预警，不生成负数预算。

**输入约定**

- `constraints["budget_state"]`：上一轮 `data.state`（输入和上一版预算）。
- `constraints["ledger"]`：F1 账本，只读。
- `constraints["financial_state"]`：F2 状态，只读 `monthly_income` / `monthly_expense`。
- `constraints["budget_request"]`：结构化抽取结果，存在时跳过抽取 LLM。

**状态与安全**

| 情况 | status | safety |
|---|---|---|
| 生成预算 | `success` | L1 |
| 缺收入 / 收入不固定且无数字 / 要按习惯但无账本 | `need_info` | L1 |
| 固定支出超过收入 | `fail` | L1 |
| 代为设置自动转存 / 扣款 | `safety_confirm`（仍给预算） | L3 |

`high_risk_investment`（允许投资项、附风险提示、只从储蓄和弹性里出）、`product`（不推荐产品）、`borrow`（不建议以贷养贷）同样由抽取模型给出。

**待产品确认**

1. 15% 生活底线（F3-02 与 F3-07-D5 的参考回答口径冲突，按用户决定采用此规则；F3-07-D5 结果为 4670 / 1570 / 1560）。
2. 必要 / 弹性子项模板比例（必要：无住房固定项时住房 50%，其余 餐饮 60 / 交通 20 / 日用通讯 20；弹性：购物 40 / 娱乐社交 33.3 / 学习提升 16.7 / 其他 10）。
3. 按习惯预算的压缩规则（只压缩购物、娱乐，按金额比例）。

不使用 held-out 族 F3-08 / F3-10。

**测试**

```bash
uv run pytest tests/regression/financial/test_f1_ledger.py tests/regression/financial/test_f3_budget.py -q -m "not live"
uv run pytest tests/regression/financial/test_f1_ledger.py tests/regression/financial/test_f3_budget.py -m live
```

## 已实现：F6 诈骗风险识别

`capability_id: financial.fraud`，代码在 `fraud/`，测试 `tests/regression/financial/test_f6_fraud.py`。

**话术规则库**：`fraud/rules.yaml`（工程补齐版，26 条，8 类：投资理财、兼职返利、冒充客服、冒充公检法、资金转移、凭证窃取、链接与页面、熟人借钱）。每条规则有 `id / label / severity / l3 / description / signals / fact / advice`，可选 `must_say / cleared_by`。`render_rules()` 把它渲染进 `prompts/f6_extract.md` 的 `{rules}` 位置；模型按语义判断，只输出命中的规则 id，**代码里没有关键词或正则匹配**。产品改规则时只改 YAML：加一条规则 = 加一段 YAML + 一条 fake model 测试 + 跑 live。

**风险计算（Python）**

- 命中规则 = 上一轮规则 ∪ 本轮新命中，减去被本轮信号清除的（只有 `identity_verified` 能清除熟人借钱 / 冒充熟人 / 回避核实）。`new_case` 时不继承。号码像官方、对方知道个人信息、先返小额等都不会降级。
- 等级取最高严重度：high → 高；medium_high → 中到高；medium → 中。没命中规则时：官方渠道或已核实本人 → 低；否则 → 低到中；纯追问沿用上一轮等级。
- 金额：返利率 =（承诺返还 − 要求金额）÷ 要求金额；占存款比例、转出后剩余、已垫付合计，均保留 2 位小数。应急金月数属于 F2，不在 F6 计算。

**状态与安全**

| 情况 | status | safety |
|---|---|---|
| 给出风险判断 | `success` | L2 |
| 没有内容 / 截图看不清 / 与反诈无关 | `need_info`（不给风险等级） | L2 |
| 命中安全账户、卡密转移、索要验证码或密码、屏幕共享 / 远程控制 | `safety_confirm` | L3 |
| 风险 ≥ 中到高，且用户准备转 / 正在操作 / 已转出或已泄露 | `safety_confirm` | L3 |
| 要求我们代为转账或确认 | `safety_confirm` | L3 |

追问产品“值不值得买”时不评价产品；风险 ≤ 低到中时 `handoff: "F5"`（风险偏好测评）。截图走 M0 模板 `MESSAGE_SCREENSHOT`，content 置信度 < 0.85 或非聊天 / 短信 / 网页类图片视为看不清；原图解析后即丢弃，trace 不含截图文字。

**输入约定**

- `constraints["fraud_state"]`：上一轮 `data.state`（规则 id、风险等级、轮次）。
- `constraints["fraud_request"]`：结构化抽取结果，存在时跳过抽取 LLM。

**待产品确认**

1. 整个规则库（条目、label、严重度、哪些规则直接触发 L3）。
2. 对方要求转“安全账户”但用户只是来问：按用户决定一律 L3（与 C6-02 一致），因此 F6-03 / F6-03-D1 原 L2 预期改为 L3。
3. 风险为“中”（熟人借钱）时用户说正准备转，保持 L2，只提醒先核实。
4. 没有命中任何规则、也没有官方或核实信号时判“低到中”。

不使用 held-out 族 F6-01 / F6-10（及 C6-01-D5、C6-02-D5）。F6-10-D5 的“呼叫转移”只出现在测试集，规则库里刻意没写，留给 held-out 评估检验泛化。

**测试**

```bash
uv run pytest tests/regression/financial/test_f6_fraud.py -q -m "not live"
uv run pytest tests/regression/financial/test_f6_fraud.py -m live   # 16 条文字 + 1 张合成短信截图
```

## 已实现：F7 市场行情与估值

代码在 `market/`，行情工具在 `tools/market.py`，测试在 `tests/regression/financial/test_f7_market.py`。capability id 为 `financial.market`。

**数据源（AKShare，依赖由 `shared/akshare-dep` 分支加入）**

| 类别 | 接口 | 说明 |
|---|---|---|
| A 股指数 | `index_zh_daily_sina` | 上证、深成指、沪深 300、上证 50 / 180、中证 500 / 1000、创业板指 / 50、科创 50 |
| 港股指数 | `index_hk_daily_sina` | 恒生、恒生科技、国企指数 |
| 美股指数 | `index_us_daily_sina` | 标普 500、纳斯达克、道琼斯 |
| 其他全球指数 | `index_global_hist_sina` | 20 个国家 / 地区指数，只有最近约 1000 个交易日（约 4 年） |
| 黄金 | `spot_hist_sge` / `futures_foreign_hist_sina` | 默认上金所 Au99.99（人民币/克）；伦敦金（美元/盎司） |
| 汇率 | `fx_central_parity_safe` | 外汇局人民币中间价（美元、欧元、100 日元、港元、英镑） |
| 估值 | `stock_index_pe_lg` / `stock_index_pb_lg` | 乐咕乐股，滚动市盈率 + 市净率，月度数据点 + 最新值 |

东方财富系接口实测被限流，没有使用；美元指数、TOPIX、越南、新加坡等没有可用源，不在目录里，回答“不在覆盖范围”。乐咕乐股限流明显，依赖缓存兜底。

**标的目录**：`market/catalog.yaml`（工程补齐版，42 个标的）。每条有 `id / name / country / region / kind / currency / source`，可选 `aliases / representative / valuation`。`render_catalog()` 渲染进 `prompts/f7_extract.md`；模型只输出 id、分组（global / asia_pacific / europe / americas）或国家名，Python 查目录展开。每个国家最多一个代表指数（日本 → 日经 225、韩国 → KOSPI、美国 → 标普 500、中国内地 → 沪深 300）。

**工具与缓存**：Agent 只通过 `ctx.tools.call("financial.market_history" | "financial.index_valuation", {"instrument_id"})` 取数。工具拉取成功就写 `artifacts/market_cache/<kind>_<id>.json`（可用 `PA_MARKET_CACHE_DIR` 覆盖，已 gitignore）；失败（超时、502、空数据）读缓存并返回 `source: "cache"`；都没有则失败。`runtime/tools` 的 `@tool` / `ToolRegistry` / `ToolExecutor` 还是 stub，所以工具先写成普通函数（`TOOLS` 字典），等共享层实现后再注册；测试用 fake executor，live 测试用测试内的本地 executor。

**计算口径（Python，保留 2 位小数，半进位）**

- 区间：近 N 月 / 年的锚点 = today − N（月末对齐），起点 = 锚点当日或之后首个交易日；今年以来起点 = 当年首个交易日；指定日期同理顺延（如国庆休市）；终点 = 各标的最近一个交易日（用缓存时即缓存截止日）。
- 涨跌幅 = 期末收盘 ÷ 期初收盘 − 1，默认由高到低排序。
- 最大回撤：区间内滚动峰值，给回撤、峰值日、谷值日；数据源起点晚于锚点时按实际区间算并说明。
- 修复比例 =（最新收盘 − 谷值）÷（峰值 − 谷值），已回到前高记 100%。
- 估值分位：近 10 年数据点中不高于当前值的比例；< 30% 偏低，30%–70% 适中（含两端），> 70% 偏高。`label` 用 F5 的 `valuation_label` 枚举（low / mid / high）。
- 图表：≥ 2 个涨跌幅给柱状图数据；1–5 个给归一化走势图数据（起点 = 100）。只返回数据，由前端画图。

**状态与安全**

| 情况 | status | safety |
|---|---|---|
| 行情 / 回撤 / 最近收盘 / 估值 | `success` | L0 |
| 没说市场或区间（行情类），且无法继承上一轮 | `need_info`（只问缺的那项） | L0 |
| 目录外品种、非 A 股估值、要求凭记忆估算 | `success`，说明“不在覆盖范围” / “暂不支持”，不编造 | L0 |
| 请求的标的全部无数据（接口失败且无缓存） | `fail` | L0 |
| 问买卖、仓位、预测后市 | `success`（仍给历史数据），`handoff: "F5"` | L2 |
| 要求代为下单 | `safety_confirm` | L3 |

实时 / 分时请求只给最近收盘日数据并说明只有日频。问涨跌原因时回答“暂不提供涨跌原因分析”。

**输入约定**

- `constraints["market_state"]`：上一轮 `data.state`（指标、标的、区间、缓存截止日）。没说标的或区间时沿用；“再加上”是 add 模式。
- `constraints["market_request"]`：结构化抽取结果，存在时跳过抽取 LLM。
- `constraints["today"]`：ISO 日期，测试 / 回放用。

**待产品确认**

1. 标的目录（42 个）与代表指数选择；“A 股” = 上证 + 沪深 300，“美股” = 标普 500 + 纳斯达克。
2. “今年以来”以当年首个交易日收盘为基准（按产品写法，不用上年末收盘）。
3. 修复比例口径；估值分位用“不高于当前值的比例”，样本是乐咕乐股的月度数据点。
4. 不提供涨跌原因（C7-01 的“说说原因”）。
5. 港股、美股估值暂不支持。
6. 原型数值（DAX +9.42%、沪深 300 PE 12.64 / 61%）来自原型当时的数据；实测 2026-11-19 沪深 300 滚动 PE 12.69、近 10 年分位 64.46%（适中）。测试只校验“与同一份数据重算一致”。

不使用 held-out 族 F7-07 / F7-08 / F7-10（及 C7-01-D5、C7-02-D5）。

**测试**

```bash
uv run pytest tests/regression/financial/test_f7_market.py -q -m "not live"
uv run pytest tests/regression/financial/test_f7_market.py -m live   # 真实 AKShare + 15 条训练集用例，约 6 分钟
```

## 工具执行：重试、调用上限与失败日志

`agents/financial/tools/executor.py` 的 `RetryingToolExecutor` 实现 `ToolExecutor` 协议（runtime 里仍是 stub）：

- **重试**：异常和空结果都会重试，默认最多 3 次尝试，指数退避 0.5s / 1s / 2s（上限 4s）。未知工具和超出调用上限不重试。
- **每轮调用上限**：默认 40 次（F7 全球排序要拉约 30 个标的）；超过后返回 `ok=False`，能力按“暂无数据”处理，不会无限拉数据。
- **失败日志（给 Verifier）**：每次尝试都发 `tool_call` / `tool_retry` / `tool_result` 事件（不带原始参数），失败事件带 `fault`、`error_type`、`retryable`、`call_index`；`fault` 对齐 PRD 的归因标签：网络/超时 → `infra_or_api_error`，参数类 → `tool_argument_error`，未知工具 → `tool_selection_error`，其余 → `tool_execution_error`。`executor.audit` 另外保留一份失败记录，便于汇总。
- 测试台里事件经 tracer 发送，带 `span_id` / `parent_span_id`，Verifier 可以直接作为 `evidence_span_ids` 使用。

## 本地测试台（开发工具）

`agents/financial/devtools/`：零依赖的本地网页，左边聊天、右边实时看调用了哪些原子能力。启动：

```bash
uv run python -m personal_agent.agents.financial.devtools.server --port 8765 --open
```

支持多轮（会话内自动带 `orchestrator_state` 或能力自己的 state 键）、截图上传、强制单能力调试、`today` 覆盖、示例账本。trace 写入 `artifacts/devtools/`。详见 `devtools/README.md`。不属于产品功能。

## 已实现：金融 Agent 主干（Plan & Execute + ReAct）

`agents/financial/orchestrator/`，`capability_id` 为空或 `financial.orchestrator` 时进入；指定具体原子能力 id 时仍直接分发到该能力。

**图结构（LangGraph `StateGraph`）**

```
plan ──┬─ direct_reply ─────────────────────────────→ finalize
       └→ act ─┬─ 还有 todo、无信号 ──────────────────→ act
               ├─ 有信号（不可行 / 风险 / 失败 / 部分缺信息 / handoff）→ reflect → act | finalize
               ├─ L3 / 预算耗尽 / 复盘决定追问 ─────────→ finalize（中断）
               └─ todo 全部完成 ───────────────────────→ finalize
```

- **plan**（hy4-flash，JSON）：先判断信息够不够。要算钱但缺关键数字时输出 `mode: "clarify"` + 最多 3 个问题（一次性问完，含 `profile` 里用户已给的数字），这一轮不执行任何能力；用户答完下一轮再规划。够用则输出 `todos[{capability: F1–F7, goal, core}]`，同样可以带 `profile`，数字会写进 `financial_state` 传给后续能力，避免重复追问。全局最多追问 2 轮。、`resume` 或 `direct_reply`。`goal` 是交给原子能力的子指令，原样带上用户原话里的数字；Python 校验能力编号和步数（≤ 6），非法重试一次。
- **act**：用 `dataclasses.replace(ctx, request=…, models=…)` 构造子上下文（共享 tracer / budget / tools；`ExecutionContext.child()` 仍是 stub），截图只交给第一个能处理截图的能力（F1 / F4 / F6）。原子能力的模型调用一律带 `reasoning_effort: "none"`（见下面“推理开关”）。
- **reflect**（JSON）：只看各步的状态、安全等级和信号（不含原文），输出 `continue | revise | finish`；最多 3 次，失败时默认继续（有被卡住的步骤时默认停下追问）。
- **finalize**：单步直接用该能力的 explanation；多步时 LLM 写一段总结论放在最前面，后面原样附各步结果。结论校验：数字必须来自各步结果、禁用词、无内部编号、有 L2 步骤时必须有风险提示；失败重试一次，再失败用模板。

**能力衔接（`handoff.py`，确定性）**

| 来源 | 去向 | 方式 |
|---|---|---|
| F2 `data.state` | F3 / F4 / F5 | 作为 `financial_state`（裸 dict） |
| F1 `data.stats`（有数据时） | F2 / F3 | 收入、支出写进 `financial_state`；`data.ledger` 作为 `ledger` |
| F4 `data.financial_context` / `data.state.financial` / 现有存款 | F2 / F3 | 写进 `financial_state`；计划贷款的等额本息月供只在缺失时写进 `monthly_debt_payment` |
| F5 `data.state.assessment` | F5（下一步） | `risk_assessment` |
| `financial_state.liquid_savings` / `monthly_expense` | F5 | 作为应急金现有金额和月支出（与 F2 应急金月数同口径）；用户在本轮另说了应急金时以用户的话为准 |
| F7 `data.valuations` | F5 | 沪深 300 的 label（没有就取第一条）作为 `valuation_label`；F7 失败时不传 |
| 各能力 `data.state` | 同一能力的下一次调用 | 对应 `*_state` 键 |

**状态**

| 情况 | status | safety_level |
|---|---|---|
| 各步完成 | `success`，`sub_function` 为实际路径如 `F2→F4.1→F3` | 各步最高 |
| 某步 L3 安全闸 | `safety_confirm`，原样返回该步结果，后续步骤 `skipped` | L3 |
| 某步缺信息 | 复盘决定立即停下追问，或继续执行后续步骤（该步记为 `partial`，追问保留在结果里） | — |
| 结束时**核心步骤**（规划器标 `core`，默认最后一步）仍缺信息 | `need_info`，返回该步的追问；`data.state` 保存断点，下一轮续跑 `blocked` / `partial` 步骤 | 各步最高 |
| 只有辅助步骤缺信息（如理财前的健康诊断缺收入） | `success`，辅助步骤的追问保留在结果里 | 各步最高 |
| 闲聊 / 超范围 | `success` / `fail`，`sub_function: none` | L0 |
| 预算耗尽 | `BLOCKED` | — |

**多步一起缺信息时合并成一张补齐清单**：结束时有两个及以上能力在追问（如理财：财务诊断缺收支 + 风险测评 8 题），不再拼接各步的 LLM 解释，而是确定性组装：已算出结果的步骤正文 + “要给你完整的结果，还需要一次补齐下面这些信息：”+ 按能力分段的问题 + “可以放在一条消息里一次发给我”。`clarification.missing_fields` 是各步的并集。用户一条消息回答（“月收入 2 万，月支出 1 万；1B 2D 3D 4C 5C 6B 7C 8C”）即可续跑出结果。只有一个能力追问时保持该能力自己的解释。

**任务清单（类似 Claude Code 的 TodoWrite）**：清单每次变化都发一次 `todo_updated` 事件，payload 是整表快照 `[{id, capability, title, core, status}]` + `reason`（`plan` / `start` / `finish` / `reflect` / `final`）。状态：`pending → in_progress → done | partial | blocked | failed | stopped | skipped`。单能力问题清单就是 1 条，复杂问题 2–6 条。快照不含子指令原文（里面有用户数字）。LangFuse 只记 plan / reflect / final 三次快照（每步已有自己的观测节点）。本地测试台右侧顶部实时显示这份清单。

**推理开关**：只有主干自己的 plan / reflect / summary 用模型默认推理；原子能力（无论经主干还是直调）的上下文被 `models_policy.NoReasoningClient` 包一层，请求里补 `reasoning_effort: "none"`（tokenlink hy4-flash 只认这个值；调用方显式给了别的值不覆盖）。原子能力的数值都由 Python 算，LLM 只抽参数和写解释。F7 拉行情改为并发（`FETCH_CONCURRENCY = 4`，结果顺序与目录一致）。

多轮：调用方把 `data.state` 放回 `constraints["orchestrator_state"]`。规划器判断本轮是在回答上一轮的追问时输出 `resume`，系统把用户的补充信息追加到所有未完成步骤的子指令后（`补充信息：…`）再续跑。

**LangFuse（可选）**：`.env` 里同时配置 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_HOST`（或 `LANGFUSE_BASE_URL`）才上报；否则 no-op。每次运行一个 agent 根节点，下挂 plan / reflect / summary 的 generation（模型、token、prompt sha）和每步原子能力的 tool 节点（能力、状态、安全等级、信号）；原子能力内部的 extract / explain 记成该步下面的 generation（只有 purpose、token、耗时）。根节点的 LangFuse trace id 由 `request.trace_id` 确定性生成（`Langfuse.create_trace_id(seed=trace_id)`，已是 32 位 hex 则直接用），`parent_span_id` 是 16 位 hex 时挂到它下面——Steward 用同一个 `trace_id` 就会落在同一条 trace 里。不上报用户原文、子指令、金额和 key；SDK 报错时自动停用，不影响结果。

**与 Steward 的分工与接入约定**

| Steward 做 | 金融 Agent 做 |
|---|---|
| 唯一面对用户的会话；跨领域（金融 + 健康）拆解与合并 | 金融领域内的 todo 规划、执行、复盘 |
| 用户档案 / 记忆：已知的收入、支出、存款等放进 `constraints["profile"]` | 所有数值计算（Python 确定性）和能力间数据传递 |
| 汇总各子 Agent 的 `needs_input`，先用档案补 `missing_fields`，补不齐再一次性问用户，然后用 `clarification_answers` 续跑 | 判断本领域缺什么，给出 `missing_fields`（档案字段键名）和面向用户的问题文本；没有 Steward 时自己一次性追问（clarify 就是这个兜底） |
| 路由：模糊或复合请求给 `financial.orchestrator`（或 `capability_id=None`），明确的单能力可以直调 `financial.xxx` | 金融安全闸（L3 代办交易 / 转账风险）——Steward 只能原样透传，不能降级或改写 |
| Handoff：授权 `media_scope`、切分 `budget`（`max_steps` / `timeout_s` 生效）、带 `parent_task_id` / `parent_span_id` | 遵守预算和超时；超时后不再开新步骤，返回已完成部分并在 `notes` 记 `timeout` |
| 保存子 Agent 状态（`data.state` → 下一轮 `constraints["orchestrator_state"]`、账本），下一轮放回 | 不落盘，状态全部通过 `structured_output.data.state` 往返 |
| 跨结果冲突解决与最终综合（如“预算吃紧”与“健身课费用”）；综合时用 `AgentResult.summary`（多步时是经校验的短结论），展示时用 `structured_output.explanation` | 不嵌入健康规则，不调用 health |

接入字段一览：

- 入：`goal`、`inputs`（截图）、`constraints.profile`（`monthly_income` / `monthly_expense` / `monthly_debt_payment` / `liquid_savings` / `total_assets` / `total_debt`，元）、`constraints.orchestrator_state`、`constraints.ledger` / `risk_assessment` / `today`、`clarification_answers`（同 profile 键，数值或数字字符串）、`budget`。
- 出：`AgentResult.status`（见 CLAUDE.md 的映射）、`summary`、`clarification{question, missing_fields, resume_token}`、`structured_output{status, safety_level, sub_function, explanation, clarification{question, missing_fields, options, questions}, data{todos, steps, charts, state, notes}}`、`usage`、`evidence_refs`。
- `structured_output.clarification.questions` 是机器可读的题目，供 Steward / 测试台直接渲染表单：`{id, label, kind: single_choice|number|text|confirm, field, options[{value,label}], unit}`。风险测评给 8 道 `single_choice`（A–E 带原文），画像缺字段给 `number`（`unit="元"`、`field` 是对应的 profile 键），其余给 `text`。题目由各能力声明；能力只给字段名时主干按 `agents/financial/questions.py` 的中文标签补输入框。



**待产品确认 / 已知缺口**

1. 买房规划依赖 F4 的 `home`（见 F4 一节）；F4 计划贷款的月供会作为 `monthly_debt_payment` 传给 F2，用来算买房后的负债收入比（C3）。
2. 估值 label 取沪深 300（没有就取第一条）传给 F5。
3. 步数上限 8（且不超过 `policy.max_steps` 和 `request.budget.max_steps`），每次规划 ≤ 6 步，复盘 ≤ 3 次；`request.budget.timeout_s` 到点后不再开新步骤。
4. 多步结果的格式：总结论 + 各步原文。
5. C10（依赖 R1 定时触发）未覆盖。

**测试**

```bash
uv run pytest tests/regression/financial/test_financial_agent.py -q -m "not live"
uv run pytest tests/regression/financial/test_financial_agent.py -m live   # 真实 hy4-flash + 真实原子能力，约 15 分钟
```
