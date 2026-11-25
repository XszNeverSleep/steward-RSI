# Health Agent

统一功能、接口、App/USB 同步与测试台使用说明见 [健康模块 README](../../../../integrations/health/README.md)。

**负责**：完整、独立的领域 Loop，以及领域工具、Prompt 和自检。

**禁止**：导入 `agents.steward` 或 `agents.financial`。

**首版范围已冻结**：H1–H6 文本、报告/饭菜图片适配、K1–K4；不含药盒/处方图片、K5、PDF、真实医疗操作。

**入口**：`uv run python -m personal_agent.agents.health --help`。使用 `--tool <工具ID>` 从标准输入提供JSON参数；不将健康字段放入shell历史。档案查看使用 `--tool health.manage_profile --read-profile`。交互终端遇缺字段会继续提示JSON补全，嵌套字段使用完整点号键（如 `profile.activity`、`exercise.venue`）；输入 `cancel` 取消。普通补全不代表存储同意，交互草稿仍需输入 `yes` 才保存/删除。

**普通多轮**：`HealthAgent.run()` 通过现有 `ClarificationRequest` 返回最多3个字段及随机 `resume_token`；调用方在同一用户/任务的 `clarification_answers` 中传回该token和列出的字段值。`HealthService.resume()` 合并原动作并重新执行Schema、工具权限及安全校验，不再次调用规划器。K2补全会话档案/运动字段；K3通过 `body_metrics.*` 获取会话参数并保留已核对餐食估算检查点，不要求先写H1。恢复凭据15分钟有效、单次消费，累计步数/token预算不能跨轮重置；任务只在内存，进程退出须重新发起。缺依赖或手机缓存待更新等无可补字段的状态不生成恢复凭据，需解决依赖后重新查询。共享Steward/注册仍为骨架，不宣称已完成总管多轮集成。

**持久化**：环境配置 `HEALTH_DATA_DIR`、`HEALTH_ENCRYPTION_KEY`（base64编码的32字节随机密钥）。密钥由使用者在环境或秘密管理系统注入；本地开发可放在 gitignore 的 `.env`（保持 0600，不进入 Git），后续启动使用同一密钥。`HEALTH_USER_ID` 为本地调用主体标识，缺省使用OS用户标识；这不是多用户认证系统。未配置存储时只允许临时咨询，不假报已保存。`health.sqlite3` 现在同时存放 Steward 的 `kind=memory` 记录；健康删除只删自己的 `profile`/`history`，不影响其他 kind。

**模型**：自由文本模式需 `--allow-model-data` 明确同意将请求与必要上下文发送到当前tokenlink，并在环境配置 `TOKENLINK_hy4_flash_API_KEY`。复用 `configs/models.yaml` 的 `sub_agent/hy4-flash`。当前主体采用受限JSON动作协议；未声称完成供应商原生function calling验证。

**函数与声明**：函数位于 `tools/`，`service.ABILITIES` 提供严格分派及 `tool_definitions()`。共享 `@tool` 当前仍为stub，未直接使用；不修改共享注册接口。能力YAML保留 `draft`，真实图片、完整Case与共享注册验收前不晋升 `active`。

**安全与限制**：字段确认、存储同意分离；确认绑定用户、任务和删除代际，单次有效。未确认草稿仅在内存，进程退出后须重新核对。SQLite载荷认证加密，所有权隔离、版本冲突、删除历史和旧凭据失效均有测试。删除仅覆盖本地，不能宣称清除外部记忆或自行复制的副本。

**图片**：通过 `MediaParser` 注入共享M0，不直接读取模型指定路径。未注入则明确提示未集成；合成媒体测试不等于真实图片已通过。医学规则/食品价格为产品Case演示基线，需专业审阅后用于真实建议；未知食品仅在获得模型数据发送授权后做显式标注的模型估算，否则返回缺信息，不伪称查表结果。

**手机主动上传（推荐）**：`HEALTHSYNC_DELIVERY_MODE=push` 时，Mac运行 `mcp-server/push_receiver.py` HTTPS接收端，手机在新版App中一次粘贴配对并同意后，前台每5分钟（可调整）主动上传；后台/锁屏停止，恢复前台补传，不需要Start Sharing。Agent通过MCP只读缓存，代码层将新鲜度收窄至最多10分钟；过期或不完整返回need_info，不假装完成实时同步。上传凭据在独立环境变量/手机Keychain，Mac缓存仍使用现有加密密钥；不自动发送健康数据到外部模型或写H1。首次Mac地址/固定端口设置见实施计划14.10，旧手机USB IPv6地址不能当Mac上传地址。

**旧手机拉取模式（HEALTHSYNC_DELIVERY_MODE=pull）**：配置 `HEALTHSYNC_MCP_SCRIPT` 和 `HEALTHSYNC_ALLOWED_TYPES` 后，模型可按需调用 `health.query_phone_data` 或 `health.sync_phone_data`。自由文本启动 `uv run --env-file .env python -m personal_agent.agents.health --allow-model-data`，输入“同步今天的步数并告诉我”，规划器选择 `sync_mode=sync_now`，函数会自行发起手机同步、重查缓存并返回样本，无需手工执行同步命令或输入JSON。`sync_mode=cache_only` 只查缓存；`sync_if_stale` 在缓存过期时同步；显式同步工具只写缓存、不返回样本。

启动自由文本还需要 `--allow-model-data`（把本次请求及必要档案上下文发往tokenlink）；手机联网只由 `HEALTHSYNC_ALLOW_PHONE_SYNC=yes`、精确 `HEALTHSYNC_PAIRED_HOST` 与 `HEALTHSYNC_CACHE_CONSENT=yes` 共同决定，可用 `--no-phone-sync` 临时关闭。默认使用受限JSON动作协议；`--native-tools` 会发送全部工具Schema并接受原生function calling，真实tokenlink支持情况尚未联调。未授权或同步失败时 `sync_now` 明确返回fail，不把旧缓存当最新结果。手机须解锁、App前台共享；身份由运行时注入，模型不能指定。手机数据不自动上传模型或写H1，H1删除也不删除独立手机缓存，需单独清理。此接口只适用于可信本机单用户进程，不是多租户认证服务。

**测试台聊天**：在仓库根目录执行 `uv run --env-file .env python -m personal_agent.evaluation.testbench serve --port 8765`，访问 `http://127.0.0.1:8765/`，点击「健康聊天」。模型发送授权默认关闭，需本人勾选；手机缓存读取是独立可选授权，只读缓存、不触发手机连接。支持连续文字问题、最多3个字段的JSON补全、显式确认/取消和结束清空。会话闲置15分钟过期、最多24轮；临时档案不写入真实存储，聊天不进入评测记录。默认手机数值不发送给模型或前端，只返回元信息。另勾选敏感健康数值外发授权并选择指标（可全选10项）后，回复模型可获得所选指标最多20条白名单数值/单位/采样时间及当前查询统计；不含标识、设备名和metadata。每轮重申同意，撤销或调整需清空旧会话，已发给模型的数据无法撤回。支持全选10类指标，自动服务可同步全部所选类型；手机仍需授权对应指标。普通步数回复一行直接报当前已记录步数，仅真实过期/不完整时简短提示；去重等技术元信息保留在工具结果中。网页仅本机同源访问，不是多用户认证系统。

**内置手机项目**：`integrations/health/ai-health-sync-ios/` 是保留 Apache-2.0 LICENSE/NOTICE 的上游修改源码快照，不是子模块；iOS App、Swift CLI、加密MCP缓存和USB自动同步均在此。先在该目录的 `macOS/HealthSyncCLI` 执行 `swift build -c release`，然后按 `.env.example` 设置绝对MCP/CLI路径、身份、密钥及缓存同意。首次配对后，`HEALTHSYNC_DELIVERY_MODE=pull` 且精确手机地址已授权时，可运行 `uv run --env-file .env python integrations/health/ai-health-sync-ios/mcp-server/usb_autosync.py --install "$PWD/.env" --types steps` 启用每分钟步数同步；`--status` 查看、`--uninstall` 停止。手机新版App开启「前台自动共享（已配对USB自动读取）」且保持USB连接/解锁/前台。仅插线不能唤醒后台App；授权失效仍需重新配对，接口/地址变化时保守暂停，不回退Wi-Fi。构建产物、真实缓存、密钥与本机LaunchAgent不上传Git。

**验证**：`uv run pytest tests/regression/health -q`、`uv run ruff check src/personal_agent/agents/health tests/regression/health`、`uv run lint-imports`。完整DoD见 `docs/ARCHITECTURE.md` §11；当前不宣称全部504条健康Case已通过。
