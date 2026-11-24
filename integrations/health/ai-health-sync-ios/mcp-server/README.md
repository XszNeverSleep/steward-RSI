# HealthSync：本地配对同步与加密缓存 MCP

## 当前实现（2026-11-19，优先使用本节）

当前推荐路线是 iPhone HealthKit → 手机前台定时HTTPS上传 → Mac `push_receiver.py` → 加密缓存 → stdio MCP → 健康Agent。旧“Start Sharing + Mac CLI拉取”保留为 `pull` 模式。不使用iCloud Drive，不提供常驻手机后台服务，也不能保证无视VPN；手机离线只能查询已有缓存。

### 前台自动上传（推荐）

- 在Agent环境设置 `HEALTHSYNC_DELIVERY_MODE=push`。Agent只读取手机最近上传的缓存，新鲜度最多10分钟；过期/缺失提示打开本App，不再反向拉取或要求Start Sharing。
- 一次性配置：用Agent的Python执行 `push_receiver.py --init-env <可信.env绝对路径> --host <Mac私有IPv4> --port 8765`。脚本只生成独立上传token、30天凭据、90天自签TLS证书及私钥，保存env不输出密钥，不覆盖已有接收凭据；不改变档案加密密钥。现有配对手机IPv6地址不是Mac接收地址。
- 加载同一env后执行 `push_receiver.py --copy-pairing`，配置进入本机剪贴板。重新安装新版App，在Auto upload to Mac区粘贴、核对指纹，再打开同意前台自动上传开关。上传凭据仅存手机Keychain，不放普通偏好、模型或日志；配对内容勿截图/分享。
- Mac运行 `push_receiver.py --serve`，只监听env里的具体IPv4和8765端口，不绑定所有接口、不开公网隧道。该API只收上传，没有健康数据HTTP读取接口；认证、设备和指标scope、日期/单位/负载校验通过后才写AES-GCM缓存。
- 手机打开本App自动上传今天/昨天的指标交集；默认5分钟，可选1–60分钟；恢复前台立即尝试。后台/锁屏/撤回开关会取消在途任务。失败下个前台周期从HealthKit重查重传，不落盘明文队列；没有完整长期离线补传保证。
- Mac与手机需网络互通。公司Wi-Fi的客户端隔离、VPN、Mac防火墙或Mac休眠会阻止上传；不需要外网，但需允许固定Mac端口入站。首版主动上传只支持规范私有IPv4；原USB IPv6配对只能用于旧pull模式。
- 停用/清理先关手机自动上传开关并停接收进程，避免清理后自动重建缓存；取消手机配对不删除Mac已有缓存。token过期/地址变化/证书轮换需单独重新配对，初始化器不会静默覆盖旧凭据。
- 已验证50条Agent测试、25条MCP/接收端测试及1条模拟器新配对测试；回环HTTPS集成只使用合成数据，没有真实手机端到端或企业网络互通验证。完整运行步骤见实施计划第14.10节。

- 复用四个工具：`list_available_data`、`get_health_data`、`health_data_summary`、`sync_from_iphone`；同步最长45秒，按日期和指标重拉，不是真正anchor增量。
- 缓存为AES-GCM认证加密。安装本目录 `requirements.txt`，或使用 `steward-RSI/.venv/bin/python`；不可直接用没有cryptography的系统Python。
- 环境配置：`HEALTHSYNC_DATA_DIR` 私有缓存目录、`HEALTHSYNC_OWNER_ID` 固定用户、`HEALTHSYNC_ALLOWED_TYPES` 逗号分隔指标、`HEALTHSYNC_CACHE_CONSENT=yes` 明确授权本地缓存。密钥用 `HEALTHSYNC_ENCRYPTION_KEY` 或默认复用 `HEALTH_ENCRYPTION_KEY`（base64的32字节密钥）；不得写入MCP参数或日志。
- 以下CLI同步配置仅适用于旧 `HEALTHSYNC_DELIVERY_MODE=pull`：需要 `HEALTHSYNC_ALLOW_PHONE_SYNC=yes`、`HEALTHSYNC_PAIRED_HOST` 精确数字IP和 `HEALTHSYNC_CLI`。可用 `--no-phone-sync` 临时禁止旧拉取；不存在旧 `--allow-phone-sync` 参数。push模式不使用手机端口白名单或Start Sharing；上传目的地另由Mac接收凭据控制。
- 当前默认CLI为 `macOS/HealthSyncCLI/.build/release/healthsync`。`swift build -c release`可生成；旧shell脚本可能指向不同Python或 `.build/healthsync-local`，不要混用。
- MCP命令使用可信Python，参数只传当前 `healthsync_server.py` 的绝对路径；环境注入以上配置，不需要tokenlink API Key，手机配对token仍由CLI存Keychain。
- Agent使用 `health.query_phone_data`，每次限定指标、日期及条数；默认仅查缓存，带新鲜度、覆盖和截断标记。查询结果不自动发往模型，也不自动保存为H1档案。
- 旧明文缓存不会自动读取、迁移或覆盖；若存在，先在用户确认下安排迁移/清理，不能改密钥强行绕过。
- 手动清理本地加密缓存：在加载对应环境后运行 `local_sync.py --clear-cache --confirm-clear yes`，此时缓存授权和正确密钥需可用。先停止共享/同步；清理完成再撤回缓存同意。不会删除手机健康数据或H1档案，模型没有缓存删除工具。
- 手机撤销HealthKit权限/配对不自动删除已落盘缓存。多来源步数/能量求和不是Apple官方去重总量；睡眠类别不等于小时，跨午夜和来源聚合仍待完善。
- 首次真机安装与授权步骤见 `/Users/finhe/大内总管/健康Agent_后续实施计划_v1.md` 第14节。模拟器/合成测试不代表真实数据同步成功。

## 历史iCloud方案（已停用，以下仅作历史记录，不要按此配置）

原方案曾计划通过iCloud导出；当前App已禁用该路线，旧教程的自动后台/无视VPN等表述不适用于现在的代码。

## 架构

```
iPhone HealthKit
    │  (App 定时/手动导出)
    ▼
iCloud Drive: Documents/HealthSync/daily/YYYY-MM-DD-<type>.json
    │  (iCloud 自动同步到 Mac)
    ▼
~/Library/Mobile Documents/iCloud~.../Documents/HealthSync/daily/
    │  (MCP Server 本地读取)
    ▼
MCP tools → 在对话里直接查询
```

数据格式（每个文件一个"日期 × 类型"，内容为 envelope）：

```json
{
  "version": 1,
  "exportedAt": "2026-11-17T14:00:00Z",
  "deviceName": "HealthSync-ABCD",
  "day": "2026-11-17",
  "type": "steps",
  "samples": [
    {"id": "...", "type": "steps", "value": 608, "unit": "count",
     "startDate": "...", "endDate": "...", "sourceName": "jollyfin", "metadata": null}
  ]
}
```

---

## 第一部分：iOS 端（需你用 Xcode 操作，我无法代做）

已改好的代码：
- `Core/CloudSync/iCloudExporter.swift`（新增）— 导出器
- `App/AppState.swift`（改）— 接入生命周期 + 导出方法
- `ContentView.swift`（改）— 新增 "iCloud Health Sync" 区块（两个按钮）
- `Resources/HealthSync.entitlements`（改）— 加了 iCloud Documents 能力

### 1. Apple Developer 后台注册 iCloud 容器（一次性）

1. 登录 https://developer.apple.com/account → **证书、标识符与描述文件**（Certificates, Identifiers & Profiles）→ 左侧选 **标识符**（Identifiers）
2. 在列表里找到 App ID `org.mvneves.iosappsynchealthappdata.iOS-Health-Sync-App.finhe`（中文站里"App ID"和"标识符"指同一个东西）
3. 勾选 **iCloud** 这一项，点右侧的 **配置**（Configure），添加一个 **iCloud 容器**（iCloud Container）：
   - 容器 ID 填：`iCloud.org.mvneves.iosappsynchealthappdata.iOS-Health-Sync-App.finhe`
   - 若提示该 ID 已被占用（被原作者注册过），就换一个你自己的唯一后缀（例如加上你的团队 ID），并同步修改 entitlements 文件里的两个字符串
4. 点 **保存**。回到该 App ID 的 iCloud 配置，确认刚建的容器处于**已勾选**状态

> entitlements 文件（HealthSync.entitlements）里现在写的是 `iCloud.org.mvneves.iosappsynchealthappdata.iOS-Health-Sync-App.finhe`，必须与后台注册的**完全一致**，一个字符都不能差。

### 2. Xcode 配置

1. 打开 `iOS Health Sync App.xcodeproj`
2. 选 Target → **Signing & Capabilities**
3. 确认 **HealthKit** 能力在（原有）
4. 点 **+ Capability** → 添加 **iCloud** → 勾选 **Cloud Documents**
5. 确认容器被勾选（应与 entitlements 一致）。Xcode 可能自动生成/覆盖 entitlements，若覆盖则检查 `com.apple.developer.icloud-container-identifiers` 和 `com.apple.developer.ubiquity-container-identifiers` 的值
6. Team 选你自己的（`BXV3S9KHRX`）

### 3. 编译安装

真机连上，选你的 iPhone 作为目标设备，⌘R 编译安装。

> 注意：改了 entitlements + bundle id 对应的 iCloud 容器，通常需要**卸载旧 App 重装**，否则 iCloud 权限不生效。

### 4. 触发首次导出

打开 App → "iCloud Health Sync" 区块 → 点 **Backfill Last 7 Days**（回填最近 7 天）。
之后每次 App 进后台会自动导出当天数据；也可随时点 **Sync Today to iCloud**。

等 iCloud 同步完成（几分钟，取决于网络），Mac 的 `~/Library/Mobile Documents/` 下会出现容器目录。

---

## 第二部分：MCP Server（已配好，需重启生效）

- 脚本：`mcp-server/healthsync_server.py`（零第三方依赖，纯标准库）
- 已写入 `~/.workbuddy/mcp.json`，server 名 `healthsync`

**重启 WorkBuddy 后**，新会话里会出现 MCP 连接，需要你在连接器管理页对它点"信任/启用"（新 MCP 不会自动激活）。

### 提供的工具

| 工具 | 作用 |
|------|------|
| `list_available_data` | 列出本地有哪些日期、哪些数据类型的导出文件 |
| `get_health_data` | 按日期范围 + 类型查询明细（参数：`start`, `end`, `type`, `limit`，日期 `YYYY-MM-DD`） |
| `health_data_summary` | 按类型汇总（count/sum/avg/min/max，参数：`start`, `end`） |

### 手动验证 MCP Server

```bash
printf '%s\n' \
'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
| python3 "mcp-server/healthsync_server.py"
```

### 路径自动发现

MCP 会自动扫描 `~/Library/Mobile Documents/iCloud~*/Documents/HealthSync/daily/`。若你的容器名特殊，可用环境变量覆盖：

```json
"env": {
  "HEALTHSYNC_DATA_DIR": "/绝对路径/HealthSync/daily"
}
```
或直接指定容器根：`HEALTHSYNC_ICLOUD_CONTAINER`。

---

## 常见问题

- **MCP 查不到数据**：先确认 iOS App 已成功导出（App 里能看到导出动作），且 Mac 的 iCloud 已同步下来。用 `list_available_data` 看它搜索的目录是否正确。
- **iCloud 容器路径不对**：Mac 上容器名 = `iCloud~` + bundle id 把 `.` 换成 `~`。可用环境变量指定。
- **HealthKit 数据为空**：确认 App 已请求健康权限（原 App 的 Permissions 区块），且数据源（Apple Watch/iPhone）确实有记录。
- **导出延迟**：iCloud 同步非实时，刚导出可能要等一会儿才在 Mac 出现。

## 与旧 fetch 的关系

旧的 `healthsync fetch`（走局域网 mTLS）仍保留可用，但受 VPN/端口漂移影响。新方案完全绕开它——数据走 iCloud，MCP 直接读本地文件，不再依赖手机在线或网络直连。
