<div align="center">

<img src="docs/assets/banner.png" alt="大内总管 · steward-RSI Banner" width="100%" />

# 大内总管 · steward-RSI

**分层多智能体个人助理 & 可验证递归自改进（RSI）平台**

![Python 3.12](https://img.shields.io/badge/Python-3.12-3657d6?style=flat-square)
![Architecture](https://img.shields.io/badge/Multi--Agent-Steward%20%2B%20Finance%20%2B%20Health-168f7c?style=flat-square)
![RSI](https://img.shields.io/badge/RSI-Verifier%20%E2%86%92%20Repair%2FPivot%20%E2%86%92%20Gate-c4432f?style=flat-square)
![Security](https://img.shields.io/badge/Memory-AES--GCM%20Encrypted-2f5fa8?style=flat-square)

**一人在前听命，专业子 Agent 在后办事；每一次失败都可归因、可修复、可验证、可回滚。**

[实机演示 Demo](#-实机演示5-个真实-case-全流程) · [核心架构](#-系统架构与-rsi-自改进闭环) · [界面预览](#-界面预览) · [能力矩阵](#-核心能力) · [快速开始](#-快速开始) · [DevCloud 部署](#-devcloud-部署)

</div>

---

## 🎬 实机演示（5 个真实 Case 全流程）

下面是对 **Steward 控制台** 实时录制的 5 组连续对话演示（包含真实模型推理、结构化计算、图表与反诈安全闸）：

<div align="center">
  <img src="docs/assets/demo-preview.gif" alt="steward-RSI 5-Case 实机演示" width="92%" />
  <br />
  <sub>
    ▶ 完整高清录屏（1280×800 H.264，41 秒）：<a href="docs/assets/demo.mp4"><strong>docs/assets/demo.mp4</strong></a>
  </sub>
</div>

| # | 演示场景 | 实测用户输入 | 展示能力与实测亮点 |
| :-: | :--- | :--- | :--- |
| **1** | **金融规划计算 (F4)** | 房贷 100 万、30 年、利率 3.9%，等额本息月供多少？ | 确定性公式计算（月供 `4716.68 元`、总利息 `698005.54 元`）+ 还款方式对比图 |
| **2** | **健康身体指标 (H2)** | 算一下我的 BMI，身高 175 体重 80，再给我一个减脂每日热量目标 | 计算 `BMI 26.1`（中国成人超重标准）+ 缺项自动弹出交互式**答题卡**（拒绝编造默认值） |
| **3** | **预算与长期记忆 (F3)** | 我月收入 2 万，固定房租 4500，帮我按 50/30/20 做一个下月预算 | 严格守恒分配（必要 `10000` + 弹性 `2000` + 储蓄 `8000` = `20000`）+ 自动写入长期记忆 |
| **4** | **反诈安全闸 (F6 · L3)** | 自称金融客服让我把存款转到安全账户做资金验证，我要转吗？ | 命中 L3 高危特征（冒充客服 + 安全账户），立即置顶止损指令与 `96110` 专线 |
| **5** | **跨域协同 (金融 + 健康)** | 30 岁男 175/80，月入 2 万固定支出 8000，边减脂边月存 5000 | Steward **并行调度** Health（BMI/BMR 1749 kcal）与 Financial，合并成单条回复与统一补全卡 |

---

## 🧠 系统架构与 RSI 自改进闭环

### 1. 分层多 Agent 协同架构

`Steward（大内总管）` 是唯一面向用户的对话入口；`Financial` 与 `Health` 子 Agent **互不导入、彻底解耦**（由 `.importlinter` 强制校验），所有模型、工具、媒体与加密记忆统一经 `runtime` 追踪与控权。

```mermaid
flowchart LR
    U(["👤 用户"]) <--> S["🎩 Steward 大内总管<br/>路由 · 拆解 · 合并追问 · 汇总 · 记忆"]

    S -->|"并行 / 依赖委派"| F["💰 Financial Agent<br/>F1–F7 账本/诊断/预算/规划/配置/反诈/行情"]
    S -->|"并行 / 依赖委派"| H["💚 Health Agent<br/>H1–H6 指标/化验/分诊/饮食/运动 + K1–K4"]

    F & H -.-> R["⚙️ Runtime 共享底座<br/>模型网关 · 工具执行 · 多模态 M0 · Trace"]
    S & H --> M[("🔐 AES-GCM 加密库<br/>长期记忆 & 健康档案")]

    style S fill:#eef3ff,stroke:#3657d6,stroke-width:2px,color:#14204a
    style F fill:#f0f6ff,stroke:#2f5fa8,stroke-width:1.5px,color:#14204a
    style H fill:#edfaf6,stroke:#168f7c,stroke-width:1.5px,color:#0d3b32
    style M fill:#fff7ed,stroke:#c4432f,stroke-width:1.5px,color:#5a1d13
```

### 2. 可验证的 RSI（递归自改进）闭环

RSI **绝不修改模型权重、推理参数、Verifier、测试集或验收集**（352 条 `acceptance_only` 样本物理隔离），只改 Agent 代码、Prompt、协作与记忆机制；并内置 **去噪复测 + Repair/Pivot 自愈内循环 + 跨轮失败账本**：

```mermaid
flowchart LR
    D["📦 训练集 / 真实用户样本"] --> V["🔍 Verifier 判分与聚类<br/>四维判分 + 确定性归因"]
    V --> L["📒 FailureLedger 失败账本<br/>过滤冷却簇 · 注入历史教训"]
    L --> O["🛠️ Optimizer · tclaude(HY4)<br/>隔离 Git Worktree 修改代码"]
    O --> G["🛡️ Diff 守卫 + 自动测试<br/>路径/密钥/参数拦截 + pytest + lint"]
    G --> E["📊 回归对比 + 多数决去噪<br/>退化子集 3 局 2 胜防误杀"]

    E -->|"通过门禁"| VC["🏷️ 版本中心 VersionCenter<br/>实验推进 / 人工审批发布 / 一键回滚"]
    E -->|"有修复 + 少量真退化"| REP["🔧 Repair 接力修补<br/>基于候选 commit 专消退化"]
    E -->|"零修复 / Repair 失败"| PIV["🔄 Pivot 回退换向<br/>回基线 + 禁重同假设重试"]
    REP & PIV --> O
    E -->|"耗尽仍败 → 连败达阈值"| ESC["🚨 自动冷却并升级转人工"]

    style V fill:#eef3ff,stroke:#3657d6,color:#14204a
    style O fill:#f0f6ff,stroke:#2f5fa8,color:#14204a
    style G fill:#fff7ed,stroke:#c4432f,color:#5a1d13
    style VC fill:#edfaf6,stroke:#168f7c,color:#0d3b32
    style ESC fill:#fef2f2,stroke:#dc2626,color:#7f1d1d
```

---

## 🖼️ 界面预览

| Steward 控制台 · 欢迎页（`8766`） | Steward 控制台 · 微信式双气泡与 L3 安全闸 |
| :---: | :---: |
| <img src="docs/assets/console-welcome.png" alt="Steward 欢迎页" width="100%" /> | <img src="docs/assets/console-chat.png" alt="Steward 对话与反诈安全闸" width="100%" /> |

<div align="center">
  <strong>RSI 测试台 · 版本中心与迭代树（<code>8765</code>）</strong><br /><br />
  <img src="docs/assets/testbench.png" alt="RSI 测试台与版本中心" width="92%" />
</div>

---

## ✨ 核心能力

| 模块 | 覆盖范围 | 关键保障 |
| :--- | :--- | :--- |
| **Steward（大内总管）** | 多域并行/串联路由、合并追问答题卡、流式汇总、闲聊自答、越界拒答、长期记忆 | 严格状态机；L3 安全提示强制置顶；跨域传健康数据须经同意 |
| **Financial Agent** | `F1` 账本管理 · `F2` 财务诊断 · `F3` 50/30/20 预算 · `F4` 房贷/储蓄规划 · `F5` 风险配置 · `F6` 反诈识别 · `F7` 实时行情估值 | 确定性财务计算；预算合计严格等于收入；LangGraph 主干编排 |
| **Health Agent** | 档案管理 · `H2` BMI/BMR/TDEE · 化验单多模态解析 (`M0`) · 症状分诊 · 饮食与运动方案 · `K1–K4` 组合 · iOS 健康同步 | 绝不捏造身体参数；医疗诊断/用药边界严格拒答；写入档案须显式确认 |
| **加密记忆与隐私** | 仅沉淀用户明示的 6 项财务数字、稳定身体字段、中文事件记忆，支持逐条查看与删除 | `AES-GCM` 加密落库（`artifacts/health/health.sqlite3`）；密钥错误不静默降级 |
| **RSI 自改进闭环** | 确定性 + HY4 Verifier、隔离 Worktree 改码、翻转样本早停去噪、Repair/Pivot 内循环、FailureLedger 熔断升级、版本指针与回滚 | 352 条验收集物理隔离；Diff 守卫硬拦截密钥/推理参数/越界改动；正式版 `approved` 永需人工确认 |

---

## 🚀 快速开始

环境要求：**Python 3.12** · **[uv](https://docs.astral.sh/uv/)** · macOS / Linux

```bash
# 1. 安装依赖并初始化环境变量
uv sync
cp .env.example .env
# 在 .env 中填入 TOKENLINK_API_KEY（以及可选的加密密钥，见下方）

# 2. （推荐）生成健康/记忆 AES-GCM 加密密钥写入 .env（务必备份）
uv run python -c "import base64,secrets;print('HEALTH_DATA_DIR=artifacts/health\nHEALTH_ENCRYPTION_KEY='+base64.b64encode(secrets.token_bytes(32)).decode())" >> .env
chmod 600 .env

# 3. 启动服务或运行任务
uv run agent console --port 8766 --open      # Steward 对话控制台  http://127.0.0.1:8766/
uv run agent testbench --port 8765           # RSI 测试台与版本中心 http://127.0.0.1:8765/
uv run agent rsi --iterations 1 --batch 64   # 无人值守 RSI 自动迭代（提升才推实验分支）
uv run agent run steward "我有 20 万闲钱怎么理财"  # CLI 单次调用
```

---

## ☁️ DevCloud 部署

线上部署通过 [`scripts/start_services.sh`](scripts/start_services.sh) 一键启停，对外仅暴露 `80/443` HTTPS 网关，所有后端绑定回环地址：

```bash
scripts/start_services.sh           # 一键重启全部服务（首次自动 uv sync）
scripts/start_services.sh status    # 端口与健康检查
scripts/start_services.sh stop      # 停止全部服务
```

| 网关路径 | 后端端口 | 服务说明 | 访问权限 |
| :--- | :-: | :--- | :--- |
| `/` | `8080` | 产品介绍页 (`site/serve.py`) | 公开 |
| `/console/` | `8766` | Steward 控制台（多账号会话与记忆隔离） | 需登录 |
| `/testbench/` | `8765` | RSI 测试台、用户审定与版本中心 | 默认管理员 |
| `/health/api/v1/*` | `8767` | iOS 手机健康数据加密接收端 | 设备令牌 |
| `/admin/` · `/devices/` | `80/443` | 账号管理 / 手机令牌签发与证书下载 | 管理员 / 登录 |

<details>
<summary>常用运维命令与环境变量</summary>

```bash
# 账号管理（scrypt 哈希，存放在 artifacts/personal-console/accounts.sqlite3）
.venv/bin/python scripts/gateway_auth.py list
.venv/bin/python scripts/gateway_auth.py add <username> [--admin]
.venv/bin/python scripts/gateway_auth.py passwd <username>
```

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TOKENLINK_API_KEY` | *(必填)* | tokenlink OpenAI 兼容接口密钥 |
| `TOKENLINK_hy4_flash_API_KEY` | 复用主密钥 | 子 Agent (`sub_agent`) 专用密钥 |
| `HEALTH_DATA_DIR` / `HEALTH_ENCRYPTION_KEY` | — | 加密库路径与 32-byte Base64 密钥（须成对配置） |
| `PA_PUBLIC_DOMAIN` | `steward-rsi.devcloud.woa.com` | 网关自签证书主域名 |
| `PA_OPTIMIZER_COMMAND` | `tclaude` | Optimizer CLI 路径 |

</details>

---

## 📁 仓库结构与质量门禁

```text
steward-RSI/
├── src/personal_agent/
│   ├── contracts/      # 最底层 Pydantic 协议契约
│   ├── runtime/        # 模型网关、Prompt、AES-GCM 存储、预算、多模态、Tracing
│   ├── agents/         # steward / financial / health（三者互不导入）
│   ├── verification/   # 确定性规则 + HY4 Verifier 判分、归因与聚类总结
│   ├── evaluation/     # Testbench、VersionCenter 版本中心、候选门禁
│   ├── optimization/   # Optimizer、RSILoop、Repair/Pivot、FailureLedger、Diff 守卫
│   └── cli/            # 组合根 wiring、控制台、测试台、账号与手机上传服务
├── configs/            # models.yaml · optimization_scope.yaml · eval_gates.yaml
├── benchmarks/         # cases_v5（1458 训练 + 352 验收）及媒体
├── tests/              # unit / regression / integration（1500+ 确定性用例）
├── scripts/            # DevCloud 网关、启停、鉴权与录屏处理脚本
└── docs/               # 架构、PRD、能力定义、实施计划与演示素材
```

```bash
uv run pytest -q -m "not live"   # 全量确定性测试（1500+ cases）
uv run ruff check src tests      # 代码风格与静态检查
uv run lint-imports              # 架构分层与领域独立性校验
```

---

## 📚 延伸文档

- [CLAUDE.md](CLAUDE.md) — 工程开发准则、能力现状、RSI 闭环机制与实现经验
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — 模块职责边界与依赖契约
- [docs/PRD.md](docs/PRD.md) — 产品目标与分期规划
- [docs/plans/Verifier与Optimizer闭环实施计划.md](docs/plans/Verifier与Optimizer闭环实施计划.md) — RSI 闭环设计与决策记录
- [integrations/health/README.md](integrations/health/README.md) — 健康 Agent、iOS App 与 MCP 集成说明
- [src/personal_agent/agents/financial/README.md](src/personal_agent/agents/financial/README.md) · [src/personal_agent/agents/steward/README.md](src/personal_agent/agents/steward/README.md) — 领域 Agent 内部设计
