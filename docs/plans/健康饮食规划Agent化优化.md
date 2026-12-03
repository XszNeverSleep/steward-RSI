# 健康饮食规划 Agent 化优化

> 背景：用户输入「帮我搭配一下明天的三餐」，助手弹出追问卡，要求**必填** `target_kcal`（目标热量，还显示成英文）和**过敏**，不允许留空。用户反馈：
> 1. 我只是让你规划三餐，**我怎么知道卡路里**？
> 2. Agent 能不能**问我是想减肥还是想干嘛**，自己把热量算出来？
> 3. 应该**允许不填**，用户可能不知道填什么。
> 4. 「怎么感觉现在这个 agent 根本不像 agent」。

## 1. 现状与根因

走查结论（文件:行）：

| 现象 | 位置 | 说明 |
|---|---|---|
| 强制必填 `target_kcal` + 过敏 | `agents/health/tools/diet.py:302` | `missing = [name for name in ("target_kcal","allergies") if getattr(request,name) is None]`，任一为空就 `need_info` |
| 不会自己推算热量 | `diet.py:193-353` 全函数 | 没有任何 BMR/TDEE 公式，也不调用 `calculate_body_metrics`，直接把 `target_kcal` 当外部必给输入 |
| 不反问减肥意图 | `diet.py` 无相关分支 | `DietRequest.goal` 默认 `maintain`，在 `manage_diet` 里几乎没被用到，更不会据此追问 |
| 「没提过敏≠没过敏」→ 过敏也必填 | `diet.py:195-197, 309` | 无档案、本轮没提时 `allergies` 保持 `None`，被当作缺失 |
| 热量计算能力被隔离 | `tools/body_metrics.py:103-121` | `target_kcal` 只在 `calculate_body_metrics` 里由 `TDEE + GOAL_DELTA` 算出，且 `diet.yaml` 未声明依赖它 |
| 只有 K2/K3 才串联「先算热量→再规划」 | `service.py:568-579 / 637-667` | 用户只说「搭配三餐」走裸 `manage_diet(mode=plan)`，没有前置热量计算 |
| 追问字段默认必填 | `agents/steward/models.py:49` + `adapters.py:239-250` | `AskQuestion.required=True`，health 侧从不设 `False` |
| 字段以英文 + 纯文本框呈现 | `adapters.py:239-250` | `target_kcal` 不在中文标签表里回退英文；`goal/sex/activity` 本可做成单选却是文本框 |

**本质**：为了少问几个字段，旧设计把「身高/体重/年龄/性别/活动量/目标」这一串计算输入，压缩成了**一个用户根本不知道的 `target_kcal`**，再加一道「过敏必须显式声明」的安全闸。结果就是不像 agent。

另外存在一个工程约束：健康追问每轮**最多 3 个字段**（`service.py:333` `[:3]`）。所以不能一次把 6~7 个身体字段全问出来——这正是旧设计退化成「只问 target_kcal」的原因。

前端其实**已经支持** `single_choice`、`required=false` 和可空提交（`console/static/index.html:452/455/513/521`），无需改动，问题全在后端。

## 2. 优化目标

- 搭配三餐时**不再要求用户给热量**；由助手按「目标 + 身体数据」自己推算。
- **主动询问目标**：减脂 / 维持体重 / 增肌（单选，一键点）。用户没明说目标时才问，问一次即可，不死循环。
- 有档案（身高/体重/年龄/性别/活动量）→ **精确推算**；没有 → 用**一般成年人估算**先给出可用方案，并说明「给我身高体重可更精准」。
- **过敏改为可选**：可留空、可填「无 / 不知道」；不再硬卡。方案附带「如有过敏告诉我，我替换」的提示，安全性通过提示 + 可随时修订保证。
- 顺手把 `goal/sex/activity` 的追问做成**中文单选**，`target_kcal` 永不再直接问用户。

## 3. 方案（最小改动，均在可信后端）

1. **`schemas.py / DietRequest`**
   - `goal` 默认由 `"maintain"` 改为 `None`：用来区分「用户/规划器明确给了目标」与「没给」。`None` ⇒ 追问目标；非 `None` ⇒ 直接算。
   - 新增 `height_cm / weight_kg / activity` 字段（供精确推算与用户后续「身高175体重70减脂」的精调；也让 `_clarification_fields` 能把这些字段纳入追问/回填）。
   - 新增 `field_validator`：把 `allergies / conditions / excluded_foods` 的字符串输入（「花生,虾」「花生、虾」）切成列表；「无 / 没有 / 不知道 / none / 没」归一为 `[]`（= 已确认无）。解决「用户在文本框填过敏」时的类型不匹配，也让「不知道」可用。

2. **`tools/body_metrics.py`**：新增纯函数 `resolve_target_kcal(height_cm, weight_kg, age, sex, activity, goal) -> (target_kcal, basis)`。
   - 身高/体重/年龄/性别齐全 → Mifflin-St Jeor 算 BMR，乘活动系数（缺活动量默认 `light` 并标注假设）得 TDEE，`+ GOAL_DELTA[goal]`。
   - 不齐全 → 用人群默认 TDEE（男 2200 / 女 1800 / 未知 2000）`+ GOAL_DELTA[goal]`，标注为估算。
   - 安全：`fat_loss` 且可算出 BMI<18.5 → 自动改 `maintain` 并说明；应用 `INTAKE_FLOOR`（女 1200 / 男 1500）下限。
   - 复用既有常量 `ACTIVITY_FACTORS / GOAL_DELTA / INTAKE_FLOOR`，口径与 `calculate_body_metrics` 一致。

3. **`tools/diet.py / manage_diet`**（plan / estimate_then_plan 分支）
   - 合并档案里的 `height_cm / weight_kg / activity`（原来只合并了 sex/age）。
   - `target_kcal is None` 时：
     - `goal is None` → `need_info`，问 `goal`（减脂/维持/增肌）+ 过敏（可选），文案不含「热量」。
     - 否则 → `resolve_target_kcal` 自算 `target_kcal`，继续原有「扣已吃、校验、生成方案」。
   - 删除原 `("target_kcal","allergies")` 必填块。
   - 成功方案的解释里说明：按什么目标、每日约多少 kcal、是精算还是估算；`allergies is None` 时追加「方案按常见食材搭配，如有过敏告诉我」。
   - 保留孕期/未成年人保护、女性 <1200 下限等安全闸。

4. **`agents/steward/adapters.py`**
   - `_health_ask`：`goal/sex/activity` 渲染为 `single_choice`（中文选项，值用枚举），数值字段保留 number；`allergies` 设 `required=False`；补 `target_kcal → 每日目标热量` 中文标签（防御）。
   - `answers_to_resume`：被问到的 `allergies` 若留空（前端会丢弃空值）→ 回填 `[]`，表示「已确认无」，避免重复追问。

5. **`prompts/plan.md`**：补一句——「搭配三餐 / 安排一天饮食」选 `manage_diet(mode=plan)`，不要向用户要热量，`target_kcal` 留空由函数按目标推算；目标未明说就留空 `goal`，由函数追问。

## 4. 不改动 / 保留

- 前端追问卡组件（已支持单选、可选、可空提交）。
- K2/K3 编排：它们显式传入 `target_kcal`，不受本次 None 分支影响。
- 热量公式口径、安全下限、特殊人群限制。
- 352 条验收集与分层契约。

## 5. 改完后的体验

输入「帮我搭配一下明天的三餐」：
1. 助手问一句（单选）：**你的目标是？减脂 / 维持体重 / 增肌**；过敏可留空。
2. 选「减脂」后：有档案就按你的身高体重精确算每日目标，没有就按一般成年人估算先给出三餐方案，并说明「告诉我身高体重年龄可更精准」。
3. 全程不需要你知道卡路里；过敏不填也能出方案，且方案提示「如有过敏告诉我，我替换」。

## 6. 补充：方案内容要显示出来

首轮上线后发现：三餐算出来了（`data.plan`），但控制台只显示免责声明，看不到具体吃什么。根因是 steward 的展示段落只取子 Agent 的 `explanation`，而 `manage_diet` 的 explanation 原本不含餐食清单。

修复：`tools/diet.py` 新增 `format_plan()`，把 `plan.items` 按早/午/晚/加餐分组成可读文字（含每餐克重与热量、全天合计），拼进成功方案的 `explanation`。这样控制台、CLI、测试台都能看到三餐，无需改前端。

## 7. 已知的无关缺陷（本次未改）

`tests/regression/health/test_phone_sharing.py::test_compose_requires_both_consents_and_scope_intersection` 在个别 `PYTHONHASHSEED` 下偶发失败（断言未授权的心率值不应进入发给模型的内容）。经核实此失败在本次改动前就存在（去掉本次改动后 seed=0/3 同样失败），属于 `external_reply_view` 的字典遍历顺序隐患，是潜在的隐私过滤缺陷，建议单独排查修复。
