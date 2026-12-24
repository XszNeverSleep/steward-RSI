# Health Agent、手机 App 与测试台

本文为健康模块的统一入口。仓库包含 **健康 Agent、iOS App、Mac 同步客户端、加密 MCP 缓存、USB 自动同步服务和网页测试台**，可随 `health/sub-agent` 分支一起检出；运行密钥、真实健康数据、开发者签名和构建产物不随 Git 提供。

> 当前是本机单用户研究/演示实现，不是医疗诊断系统或已完成全部验收的产品。健康规则需专业审阅；共享 Steward/工具注册仍有骨架部分。手动 USB 步数同步和连续自动同步曾做真机验证，不代表其它指标、后台锁屏或跨设备自动重连均已通过。

> DevCloud 部署不走 USB：登录后打开网关的 `/devices/` 生成上传令牌，手机用快捷指令或 App 经 `/health/api/v1/*` 上传（接收端 `personal_agent.cli.phone_upload`，见根目录 README §3）。下文的 USB / pull 模式只适用于 Mac 本机开发。

## 1. 代码在哪里

下列路径均相对 `steward-RSI` 仓库根目录：

| 组件 | 路径 | 职责 |
| --- | --- | --- |
| 健康 Agent | `src/personal_agent/agents/health/` | 领域规划、确定性工具执行、补全、安全确认与回复 |
| Agent Python 入口 | `src/personal_agent/agents/health/agent.py` | `HealthAgent.run()`，与共享执行协议对接 |
| 工具与 Schema | `src/personal_agent/agents/health/tools/`、`schemas.py`、`service.py` | 字段校验、H1–H6、K1–K4、工具分派 |
| 手机数据适配 | `src/personal_agent/agents/health/phone_data.py` | 身份/指标授权、stdio MCP、缓存覆盖和新鲜度检查 |
| 模型配置 | `configs/models.yaml`、`model_adapter.py`（Agent 目录内） | 当前 `sub_agent/hy4-flash` 模型适配 |
| iOS 项目 | `integrations/health/ai-health-sync-ios/iOS Health Sync App/iOS Health Sync App.xcodeproj` | Xcode 打开、选择自己的 Team 与真机安装 |
| iOS App 源码 | `integrations/health/ai-health-sync-ios/iOS Health Sync App/iOS Health Sync App/` | SwiftUI、HealthKit、共享服务、手机配对和前台上传 |
| Mac CLI | `integrations/health/ai-health-sync-ios/macOS/HealthSyncCLI/` | Swift Package、TLS 证书固定、Keychain 配对和数据拉取 |
| MCP 与同步服务 | `integrations/health/ai-health-sync-ios/mcp-server/` | 认证加密缓存、stdio MCP、USB 自动同步和 HTTPS 接收 |
| 测试台后端 | `src/personal_agent/evaluation/testbench/` | 批量评测、裁判、运行对比、RSI 任务包、聊天 HTTP API |
| 测试台前端 | `src/personal_agent/evaluation/testbench/static/` | `index.html`、`app.js/app.css`、`chat.js/chat.css` |
| 回归测试 | `tests/regression/health/`、`tests/regression/testbench/` | 工具、安全、补全、缓存、模型摘要与聊天路由测试 |

手机项目是 **源码快照，不是 Git 子模块**。保留上游 Apache-2.0 的 `LICENSE` 和 `NOTICE`；来源与本地修改见 [NOTICE](ai-health-sync-ios/NOTICE)。原项目目录不参与本仓库依赖，独立检出后按以下步骤配置即可。

## 2. 健康 Agent 功能与工具接口

### 功能范围

- **H1 健康档案**：草稿、核对、显式保存/删除、版本与所有权校验。
- **H2 身体指标**：BMI、BMR、TDEE、目标热量；家用设备读数的非诊断解读。
- **H3 报告解读**：文本/结构化指标、异常提示、复查建议；不确诊、不开处方。
- **H4 症状分诊**：补问信息、紧急程度与建议就诊科室。
- **H5 饮食管理**：热量估算、餐单、饮食纠偏；未知食品可受控模型估算并注明来源。
- **H6 运动计划**：按目标、频次、场地和限制生成计划。
- **K1–K4 组合任务**：报告解读并形成档案草稿、减脂饮食运动计划、餐食纠偏、结合档案的分诊。
- **手机数据**：查询本机 HealthKit 缓存，或在独立授权的 pull 模式发起同步；不自动写入档案。

图片输入通过共享 `MediaParser`/M0 注入，不接受模型提供任意本机文件路径。未接入 M0 时明确返回缺依赖；合成图片测试不等于真实图片验证。药盒/处方图片、K5、PDF 和真实医疗操作不在首版实现范围。

### 工具目录

下面是执行器支持的 **9 个基础工具 + 4 个组合入口**。原生工具 Schema 当前只暴露基础工具；默认模型规划使用受限 JSON 动作协议。

| 工具 ID | 关键输入（不足会追问，不应猜测） | 主要返回 |
| --- | --- | --- |
| `health.manage_profile` | `operation`、`patch`；保存/删除需用户确认 | 档案或草稿、版本、确认请求 |
| `health.calculate_body_metrics` | `metrics`；BMI：`height_cm/weight_kg`；BMR 加 `age/sex`；TDEE 加 `activity` | BMI/BMR/TDEE/目标热量 |
| `health.read_device_data` | `readings` 或 `media_ids`；读数含 `row_id/metric/value` | 候选读数、单位与规则解读 |
| `health.analyze_report` | `text`、`indicators` 或 `media_ids` | 指标、异常和非诊断解读 |
| `health.triage_symptoms` | `symptoms`；必要时补 `duration/accompanying` | 紧急程度、科室和注意事项 |
| `health.manage_diet` | 估算用 `items/media_ids`；计划用目标热量、过敏信息等 | 热量估算、餐单、纠偏 |
| `health.generate_exercise_plan` | `goal/sessions_per_week/minutes_per_session/venue/limitations` | 运动周计划与限制提示 |
| `health.query_phone_data` | `metrics`；可选 `start/end/limit/sync_mode/max_age_minutes` | 缓存样本、条数、覆盖、截断、新鲜度 |
| `health.sync_phone_data` | `metrics`、`days`（默认 1，最多 7） | 同步状态，不直接返回样本 |
| `health.k1` | 报告输入 | 解读与异常指标档案草稿 |
| `health.k2` | `profile` 与 `exercise` 参数 | 减脂饮食运动计划；存档另确认 |
| `health.k3` | 餐食、目标热量或 `body_metrics`、过敏信息 | 餐食估算和饮食纠偏 |
| `health.k4` | 症状输入 | 可结合档案的分诊 |

完整字段、枚举和条件要求以 `schemas.py`、`tools/`、`service.ABILITIES/COMBINATIONS` 为准。通用结果 `HealthAbilityResult`：

```json
{
  "status": "success",
  "sub_function": "BODY_METRICS",
  "safety_level": "L0",
  "data": {},
  "explanation": "结果说明"
}
```

`status` 为 `success/need_info/safety_confirm/fail`，安全级别为 `L0–L3`。组合结果通常含 `data.steps`。缺字段通过最多 3 项的 `missing_fields` 与单次 `resume_token` 继续；确认与补字段是不同授权流程，补字段不代表同意保存。

### Python 与 CLI 入口

`HealthAgent` 构造函数要求调用方注入可信 `owner`；未提供即阻断，不能由模型推断用户身份。异步 `run(ExecutionContext)` 返回共享 `AgentResult`。可注入存储、M0、手机适配器和确认/补全凭据管理器；模型发送、手机同步、原生工具默认关闭。

- 普通补全：同用户/任务的 `clarification_answers` 提交 `resume_token` 与被请求字段。
- 用户确认：提交该任务的 `confirmation_id` 和 `approved=true`；凭据单次有效、绑定主体和任务。
- 直接执行工具不创建模型客户端；自由文本回复撰写在模型授权后发送必要上下文/结果。

在仓库根目录：

```bash
uv sync --frozen
cp .env.example .env
chmod 600 .env
uv run python -m personal_agent.agents.health --help
uv run --env-file .env python -m personal_agent.agents.health --tool health.calculate_body_metrics
```

出现输入提示时，用 stdin 提供以下 **虚构示例**，不要把健康值放进 shell 参数：

```json
{"metrics":["bmi"],"height_cm":175,"weight_kg":70}
```

自由文本咨询：

```bash
uv run --env-file .env python -m personal_agent.agents.health --allow-model-data --no-phone-sync
```

输入健康问题即可；CLI 支持当前任务补全/确认，不是持久连续聊天。`--no-phone-sync` 仅禁止当前任务连接手机，不停止另行运行的 USB 自动同步。`--native-tools` 为可选模式，不代表已完成所有供应商协议验收。

### 环境与隐私

在可信 `.env` 或进程环境中配置，不在浏览器聊天、示例或 Git 中填写秘密：

| 环境变量 | 用途 |
| --- | --- |
| `TOKENLINK_hy4_flash_API_KEY` | 自由文本/聊天的模型密钥；由服务端加载 |
| `HEALTH_USER_ID` | 本机可信主体标识；无配置时使用 OS 用户标识，不能替代多用户认证 |
| `HEALTH_DATA_DIR`、`HEALTH_ENCRYPTION_KEY` | 可选真实档案目录和 base64 编码 32 字节随机密钥 |
| `HEALTHSYNC_OWNER_ID` | 手机缓存主体，需匹配 Agent 的可信身份 |
| `HEALTHSYNC_MCP_SCRIPT`、`HEALTHSYNC_CLI` | 可信绝对源码/CLI 路径 |
| `HEALTHSYNC_DATA_DIR` | 本机认证加密手机缓存目录 |
| `HEALTHSYNC_ENCRYPTION_KEY` | 缓存密钥，可回退 `HEALTH_ENCRYPTION_KEY`；重启需保留同一密钥 |
| `HEALTHSYNC_ALLOWED_TYPES`、`HEALTHSYNC_CACHE_CONSENT` | 明确指标白名单与缓存同意（`yes`） |
| `HEALTHSYNC_DELIVERY_MODE` | `pull` 用 USB/手机拉取，`push` 用手机主动上传；示例配置默认 push，USB 需显式改 pull |
| `HEALTHSYNC_ALLOW_PHONE_SYNC`、`HEALTHSYNC_PAIRED_HOST` | 同意连接手机及其精确、含作用域的配对地址；不能用整个内网网段 |

手机号、姓名、配对码/token、私钥和逐条样本不进入日志、模型样例或提交。手机样本不自动写 H1；H1 删除也不等于删除独立手机缓存。

## 3. iOS App 与 Mac 同步

### 数据路径

```text
USB：HealthKit → 手机已授权的前台 HTTPS 共享
    → Mac Swift CLI（USB IPv6、证书固定、Keychain）
    → AES-GCM 缓存 → stdio MCP → 健康 Agent

Wi-Fi push：HealthKit → 手机前台主动上传
    → Mac push_receiver.py → 同一加密缓存 → MCP → Agent
```

手机 App 提供 HealthKit 权限请求、共享指标选择、共享启停、配对、前台自动共享，以及独立的 Auto upload to Mac。USB 读取不需要点击「立即上传」。

### USB 首次准备与自动运行

1. 在 Xcode 打开前述 `.xcodeproj`，选择自己的开发者 Team 与真实 iPhone 安装，不上传个人签名。
2. 手机允许所选 HealthKit 指标与本地网络；USB 连接、解锁并信任 Mac。
3. 首次开启 `Start Sharing`，刷新配对码并复制到 Mac；在 Mac CLI 完成配对。配对码只交给本机 CLI/手机 App，不能粘贴到聊天。
4. 设置可信 MCP/CLI 绝对路径、`pull` 模式、精确配对手机地址及最小指标授权。已有配对需更新时可用 `scan --wait --paired-endpoint-only`，只接受同证书历史链路本地地址，不回退 Wi-Fi。
5. 手机新版 App 开启「前台自动共享（已配对USB自动读取）」；通常无需每次点共享或复制凭据。

CLI 构建（仓库根目录）：

```bash
cd integrations/health/ai-health-sync-ios/macOS/HealthSyncCLI
swift build -c release
```

产物为该目录下 `.build/release/healthsync`。回到仓库根目录，USB 自动同步默认仅步数，每 60 秒检查一次：

```bash
uv run --env-file .env python integrations/health/ai-health-sync-ios/mcp-server/usb_autosync.py --install "$PWD/.env" --types steps
uv run --env-file .env python integrations/health/ai-health-sync-ios/mcp-server/usb_autosync.py --status
uv run --env-file .env python integrations/health/ai-health-sync-ios/mcp-server/usb_autosync.py --uninstall
```

安装为用户级 LaunchAgent：`~/Library/LaunchAgents/local.healthsync.usb-autosync.plist`，Mac 登录后运行；已有服务不覆盖。日志在 `.env` 所在目录的 `.local/usb-autosync/`，状态在缓存目录 `.usb-auto-status.json` 中加密保存。`--uninstall` 停止服务但不删除缓存或配对。

- `ok`：最近一轮同步完成；`samplesWritten` 是记录条数，不是总步数。
- `waiting_usb`：等待原配对手机的 USB 接口。
- `waiting_phone`：等待手机解锁、App 前台共享。
- `pairing_required`：授权失效，需要本人重新配对。
- `configuration_error/sync_failed`：配置或同步异常，保留旧缓存，不假装数据实时。

自动重连只在已确认 iPhone USB 网络接口发现同一精确手机地址，用旧证书与授权认证后更新端口；接口编号/手机地址或证书变化则保守暂停。**插线不能唤醒后台或已关闭的 App；锁屏、后台、Mac 休眠时不能保证同步。** 每分钟同步只是读取 HealthKit 已有记录，不是每分钟主动测量；跨来源去重与长期增量仍有待完善。睡眠自动同步昨天、今天两天，避免只按今天取数漏掉昨晚开始的记录；未指定日期的Agent睡眠查询也默认这两天，混合查询的步数等仍限今天，明确日期不会覆盖。睡眠授权视图额外提供 `sleep_summary`：对全部返回记录的睡眠/分期时间区间取并集，类别0卧床和2清醒不当作实际睡眠，避免来源重叠和20条展示上限导致错算时长。

### MCP / 本地查询

`healthsync_server.py` 暴露 stdio JSON-RPC MCP 工具 `get_health_data`、`health_data_summary`、`list_available_data`、`sync_from_iphone`。不把 MCP 直接开放为公网 HTTP 服务。

```bash
uv run --env-file .env python -m personal_agent.agents.health --tool health.query_phone_data
```

stdin：

```json
{"metrics":["steps"],"sync_mode":"cache_only","max_age_minutes":10,"limit":200}
```

本地工具结果可包含逐条样本；查询覆盖不足、截断或过期时不能据此假报完整实时数据。默认新鲜度与模式有关，应显式设置所需阈值；`max_age_minutes=10` 用于上述近实时查询。

### Wi-Fi 上传（可选替代，不与 USB 混用）

`push_receiver.py --init-env <可信env> --host <Mac私有IPv4>` 生成接收端凭据，`--copy-pairing` 复制，`--serve` 运行。手机在 Auto upload to Mac 粘贴并同意后，前台默认每 5 分钟上传。该流程绑定 Mac 地址和证书，地址变化需更新配对；不要把 USB 手机地址当 Mac 接收地址。公司网络隔离可阻断上传。本机 USB 自动服务仅接受 `pull`，不会静默切换模式。

## 4. 网页测试台与连续聊天

启动后端（从仓库根目录）：

```bash
uv run --env-file .env python -m personal_agent.evaluation.testbench serve --port 8765
```

打开 **http://127.0.0.1:8765/**。页面不需要前端构建，静态资源随源码提供。

### 健康聊天

点击顶部「健康聊天」：

1. 模型发送授权默认关闭，先勾选同意；输入、会话上下文和必要结果会发往已配置模型，产生调用费用。
2. 如需查询手机，另勾选本机健康缓存授权；新会话创建后该选项固定，改变需结束会话。
3. 输入文字、Enter 发送，Shift+Enter 换行。可连续追问、更正身体参数。
4. 缺字段时填写 JSON；保存/删除等需点击「确认执行」，也可以取消。新问题取消旧待办。
5. 「结束并清空」释放内存上下文；取消模型授权也会结束会话。收起面板不等于清空。

聊天档案仅内存临时保存，不影响真实档案；会话不写入批量评测记录。闲置 15 分钟失效，最多 24 轮/48 次模型调用，单会话串行，有总并发和容量限制。

**手机缓存查询严格 cache_only**，不直接连接手机；USB 服务独立更新缓存。默认 `compose_reply` 与网页只提供元信息，不发送手机数值。若要模型读取具体数据，另勾选「同意将下列健康指标的数值、单位和采样时间发送给外部模型」，可全选全部10项已支持指标（默认步数）；服务端再次校验本机指标授权。每项最多20条白名单测量记录，并提供当前查询返回记录的有限统计，不含标识、设备名、metadata或配对凭据。授权后的数值可用于本会话回复及后续上下文，模型服务商可能按其政策处理这些数据；撤销会清空本机会话，但不能撤回已发送的数据。

本机会话建立后指标固定，改变需结束并清空；数值发送授权变更会清空旧会话，每轮请求还需重申同意。`phone_values_reply_completed=true`表示本轮带数值的模型调用取得响应，不等于供应商无留存；失败/缺测不能假报已完成。自动服务可按 `--types` 同步全部10类支持指标，本机已启用全指标；每项独立同步，未获手机授权的类型不会阻断其它数据。勾选不会代替手机HealthKit授权或实际测量。普通步数回复直接说「根据最新数据，今天已记录X步」，不重复加密/外发/档案/诊断说明；确实过期或不完整时才一句提示。来源去重状态仍保留在可展开工具结果中，不声称Apple官方日总量；睡眠类别码不能求和成小时。

### 聊天 HTTP 接口

仅接受本页面的同源请求，不是多租户/公网 API。通用 Header：`Content-Type: application/json`、`X-Testbench: 1`，`Origin` 与本机 `Host` 对应，例如 `http://127.0.0.1:8765`。

| POST 路径 | 请求 JSON | 用途 |
| --- | --- | --- |
| `/api/chat/create` | `{"allow_model_data":true,"read_phone_cache":false}` | 返回随机 `session_id`，未明确同意则拒绝 |
| `/api/chat/message` | `{"allow_model_data":true,"action":"message","message":"健康问题"}` | 连续聊天 |
| `/api/chat/message` | `{"allow_model_data":true,"action":"resume","answers":{"height_cm":175,"weight_kg":70}}` | 补充本轮列出的字段，最多 3 项 |
| `/api/chat/message` | `{"allow_model_data":true,"action":"confirm"}` 或 `"reject"` | 本人确认或取消当前待办 |
| `/api/chat/clear` | `{}` | 结束会话 |

若允许外发测量值，创建体还需 `"allow_health_values_to_model":true,"health_value_metrics":["steps"]` 并同时 `read_phone_cache=true`；之后每轮 `message` 都需带 `allow_health_values_to_model=true`。不带字段默认为关闭；会话中改值被拒，需先 clear，新建会话。只发所选且在服务端授权白名单的指标，支持全部10项。回复 `result.data.phone_values_reply_completed` 说明带测量值的模型调用是否取得响应。

`message/clear` 需加 `X-Chat-Session: <session_id>`，不要分享该凭据。模型不能生成有效用户确认。回复通常含 `reply/result/pending/missing_fields/usage/persistent_profile`；`pending` 为 `resume/confirm/null`。模型错误只返回安全诊断，不回显敏感异常。

### 批量评测

测试台支持导入 XLSX、可选图片素材，按能力/类型/Case 筛选，运行模型/裁判、取消运行、看明细、比较门禁、生成训练集 RSI 任务包。例如：

```bash
uv run --env-file .env python -m personal_agent.evaluation.testbench import --xlsx <脱敏用例.xlsx>
uv run --env-file .env python -m personal_agent.evaluation.testbench run --dataset cases_v2 --split test --limit 5
```

真实数据集/图片及运行输出不包含在本次提交，检出后需要自行导入**合法脱敏测试资料**；无数据集不影响聊天框使用。默认 `media-mode=simulated`，评测确认策略不等于真实用户存储同意；模拟图片成功不代表 M0 真图已验收。网页聊天目前仅文字与字段补全，没有直接上传真实图片的聊天功能。

## 5. 验证与提交边界

仓库根目录可运行：

```bash
uv run pytest tests/regression/health tests/regression/testbench -q
uv run lint-imports
uv run python -m unittest discover -s integrations/health/ai-health-sync-ios/mcp-server -p 'test_*.py'
cd integrations/health/ai-health-sync-ios/macOS/HealthSyncCLI
swift test
```

iOS 条件测试已做模拟器验证；曾出现一项既有模拟器 Keychain 权限错误，不能声称所有 iOS 测试已通过。真机签名由使用者配置，不修改权限或跳过失败来冒充成功。

推送包含 Python/Swift/网页源码、必要配置模板、测试、LICENSE/NOTICE 和本文；排除 `.env`、token/私钥、健康 SQLite/缓存、评测数据与输出、用户 Xcode 状态、`.build/DerivedData`、本机 LaunchAgent 和浏览器会话。源码提交不等于把本机运行状态/数据上传给 Git。

更详细的 Agent 设计说明见 [Health Agent README](../../src/personal_agent/agents/health/README.md)，手机服务细节见 [MCP README](ai-health-sync-ios/mcp-server/README.md)。
