# ADR 0001：初始工程决策（2026-11-17）

**状态**：已采纳。契约字段仍是 DRAFT，到 P0 才冻结。

| 决策 | 选择 | 备注 |
|---|---|---|
| 仓库 | 仓库根就是 `steward-RSI/`，包名 `personal_agent` | 单包 Monorepo |
| 技术栈 | Python 3.12、Pydantic v2、Typer、uv | 依赖源为腾讯 PyPI 镜像 |
| 可扩展边界 | 领域固定为 financial/health；Capability/Tool/Stage 用声明式注册 | 原子能力尚未冻结 |
| 模型 | tokenlink 的 OpenAI 兼容接口；steward=hy4、judge=hy4、sub_agent=hy4-flash | 只按 role 引用；Judge 存在自评偏差风险 |
| 并发 | async 优先 | Steward 可以并行委派 |
| 澄清 | `status=needs_input` 加 `ClarificationRequest` | 评测时用预置答案模拟用户 |
| 用户画像 | 只读 `UserProfileStore`，首版用 mock JSON | 不写回 |
| 多模态 | 图片 + PDF；媒体按引用传递（MediaRef）；用户输入和工具都可能产生媒体 | PDF 的处理方式待定 |
| 编码后端 | 只定义 `CodingBackend` 接口，`codex_cli` 作为占位 | 最终选型待定 |
| 数据格式 | 运行数据用 JSONL，配置和声明用 YAML；首版不建 SQLite | JSONL 是唯一的事实来源 |
| 密钥 | 只放在 `.env`（已 gitignore），仓库里只有 `.env.example` | Trace 中不得出现凭证 |
