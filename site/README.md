# 大内总管 · 产品介绍页

纯静态单页，不依赖外网（无 CDN、无字体、无统计脚本）。

```text
steward-RSI/site/
├── index.html            # 页面骨架与内联 CSS（亮色主题：瓷白底 + 靛蓝 / 青瓷点缀）
├── build_data.py         # 从测试台运行记录生成评测数据快照
├── serve.py              # 预览服务器（静态文件，可开放内网）
├── assets/
│   ├── data.js           # build_data.py 的输出（只有聚合指标）
│   ├── page.js           # 页面脚本：图表、架构/Gate 图示、入口地址、视频章节、滚动入场
│   ├── demo.mp4          # 演示视频（H.264/AAC，由 tour_media.py 生成）
│   ├── poster.jpg        # 视频封面
│   ├── chapters/dNN.jpg  # 章节缩略图，dNN 对应第 NN 章
│   └── steps/NN.png      # 「页面导览」六段配图（已裁掉浏览器边框）
└── ../scripts/tour_media.py        # 换录屏时重跑：转码 + 封面 + 缩略图 + 导览配图
```

## 预览与内网访问

```bash
cd /Users/finhe/大内总管/steward-RSI/site
python3 serve.py               # 默认 0.0.0.0:8080，内网可访问
python3 serve.py 8080 127.0.0.1   # 只在本机预览
```

当前统一入口：**https://steward-rsi.devcloud.woa.com/**（Console 在 `/console/`，Testbench 在 `/testbench/`）。平台分配给本环境的 `https://finhe-any1.devcloud.woa.com/` 仍可作为备用。

- `steward-rsi.devcloud.woa.com` 已有正式 DNS 记录（A 记录指向本机 `21.130.164.160`），内网 / iOA 下可直接访问。本机 `/etc/hosts` 另有 `steward-RSI` 短名，仅本机可用。
- `scripts/devcloud_gateway.py` 在 80/443 提供唯一对外入口，按路径转发到回环上的三个源站；公司内网或远程接入的客户端均可访问，不暴露 IP 和端口。
- 443 使用本机自签证书（SAN 覆盖新旧域名与短名）；若由 devcloud/IOA 网关终止 TLS，会直接回源到 80 端口，无证书告警。也可用 `http://` 访问。
- 介绍页绑 `0.0.0.0:8080`（内网可直接访问，见下方 `PA_BIND`）；控制台 `8766`、测试台引擎 `8765` 只绑 `127.0.0.1`，经网关对外。
- 目录列表已关闭，只服务本目录内的静态文件。
- 支持 HTTP Range，视频能拖动和按章节跳转。不要用 `python3 -m http.server`：它不支持 Range，Chrome 里视频跳不了。
- 需要确认 macOS 防火墙允许 Python 接收传入连接（当前「系统设置 → 网络 → 防火墙」为关闭状态）。
- 服务跑在笔记本上，合盖 / 离开公司 / IP 变化时同事就访问不了；要长期稳定请看下面「无 IP、无端口」。

也可以直接双击 `index.html` 本地看。

### 允许访问的网段

`serve.py` 默认只服务内网来源：`127/8`、`10/8`、`172.16/12`、`192.168/16`、`100.64/10`，以及
DevCloud 常用的 `9/8`、`11/8`、`21/8`、`30/8`。其他来源返回 403。调整方式：

```bash
PA_SITE_ALLOW="10.0.0.0/8 36.0.0.0/8" python3 serve.py 8080 0.0.0.0
PA_BIND=127.0.0.1 scripts/start_services.sh     # 只留网关一条对外路径
```

## 演示视频

`#tour` 区块左侧是播放器，右侧是章节轨道：顶部显示已播时间 / 总时长和进度条，下面按
时间列出每一章（缩略图 + `mm:ss` + 标题 + 一句说明），点任意章节跳到对应时间点，播放
到哪一章该行就高亮并自动滚进视野。页面读取 `index.html` 里内联的
`<script type="application/json" id="tour-data">`（页面 CSP 禁止 fetch，所以数据只能内联）。

换一段录屏（重新转码、重新抽图）：

```bash
PA_FFMPEG=/tmp/ffmpeg-7.0.2-amd64-static/ffmpeg \
  python3 scripts/tour_media.py 微信视频2026-12-11_014134_962.mp4
```

脚本做三件事，产物全部落在 `site/assets/`：

- 转成浏览器能解的 H.264（`yuv420p`、`profile high`、`+faststart`），**保持源分辨率**、
  `CRF 18`、`preset slow`，音轨直接拷贝，输出 `demo.mp4`。源片常见 HEVC，Chromium 无法解码，
  必须转。录屏以文字为主，别再缩分辨率或调高 CRF，否则字边发糊；体积要压可设
  `PA_TOUR_CRF=20`。另外对亮度做一次 `unsharp`（`PA_TOUR_SHARPEN`，默认 `1.2`，
  填 `0` 关闭），补回微信压缩与网页缩放损失的字边锐度，色度不处理以免彩边。缩略图和导览配图直接从源片抽帧，不经过二次压缩。
- 按 `tour-data` 里的章节表给每章切一张 320×180 缩略图 `chapters/dNN.jpg`；
  `THUMB_AT` 按内容指定取帧秒数（章节起点常落在转场里，直接取 `start` 会糊）。
- 按 `STEPS` 给「页面导览」六段各切一张 1400px 配图 `steps/NN.png`，并用
  `CROP=(11, 88, 1426, 928)` 裁掉录屏里的标签页和地址栏。

章节时间点要跟着新片改：编辑 `index.html` 里的 `tour-data`（`start` 单位是秒，
`thumb` 相对 `site/`，`total` 是显示用的总长），再重跑上面的命令刷缩略图。章节数量
会自己填进页面上的「章节 · NN 段」。

## 刷新评测数据

重跑评测后执行：

```bash
python3 build_data.py --tests 1398
```

脚本只读 `artifacts/testbench/runs/*/manifest.json` 和 `benchmarks/datasets/cases_v4.meta.json`，不读 `results.jsonl`，不会把用户原话或健康数值写进页面。`--tests` 是 `uv run pytest --collect-only -q` 收集到的测试数。

## 修改入口地址

打开 `index.html`，搜索 `var ENTRY`。入口与当前页面同源，按路径区分，无需填写 IP 或端口：

```js
var BASE = window.location.origin;
var ENTRY = {
  console: BASE + "/console/",
  testbench: BASE + "/testbench/"
};
```

## 给内网同事访问（无 IP、无端口）

1. 把整份 `steward-RSI/`（含 `site/`）放到一台**常驻**的内网机器（IDC / 开发云机器），而不是会带走的笔记本。
2. 用静态服务器在 80 端口提供文件：`cd site && python3 serve.py 80`，或 Nginx `root /path/to/steward-RSI/site;`（Nginx 默认支持 Range）。
3. 在 IAS（ias.woa.com）申请测试域名（如 `steward.testsite.woa.com`），回源指向这台机器的 80 端口；HTTPS 由太湖统一提供。
4. 页面上的「进入控制台 / 测试台」仍指向 `ENTRY` 中的地址。控制台和测试台本身也接入 IAS 后，把 `ENTRY` 改成新域名即可。

注意：演示视频包含个人健康数据（身高、体重、步数）、记忆面板中的收支信息和内网 IP，请只在内网范围发布。

## 启动 / 重启

```bash
scripts/start_services.sh          # 停掉旧进程并全部重启（介绍页 8080 · Console 8766 · Testbench 8765 · 手机接收 8767 · 网关 80/443）
scripts/start_services.sh status   # 只看端口与健康检查
scripts/start_services.sh stop     # 全部停止
```

换 DevCloud 环境（改名、新建实例、迁移机器）后直接跑一次即可，网关会按当前环境的
IP 与域名，用本机根证书（`artifacts/devcloud/ca.pem`，装到手机/电脑并信任后不再报不安全）自动重签网关证书。可选环境变量：

- `PA_PUBLIC_DOMAIN`：对外主域名，默认 `steward-rsi.devcloud.woa.com`
- `PA_EXTRA_DOMAINS`：证书里额外域名，逗号分隔，默认保留旧环境名 `finhe-any1.devcloud.woa.com`
- `PA_OPTIMIZER_COMMAND`：tclaude 不在 `PATH` 里时指向它的绝对路径
- `PA_BIND`：介绍页监听地址，默认 `0.0.0.0`（内网可直连）；填 `127.0.0.1` 则只经网关访问
- `PA_SITE_ALLOW`：允许访问介绍页的来源网段，空格分隔，默认见上文
- `PA_AUTH_REGISTER`：`1`（默认）登录页开放自助注册；`0` 只能由管理员开通
- `PA_TESTBENCH_ROLE`：`admin`（默认）Testbench 仅管理员；`any` 所有登录账号
- `PA_HEALTH_LEGACY_ACCOUNT`：沿用本机原有健康数据的账号，默认 `finhe`
- `PA_PHONE_LEGACY_DIR` / `PA_PHONE_ACCOUNTS_DIR`：手机数据目录，默认 `.local/phone-health` / `.local/phone-accounts`

脚本最后会打印当前**能解析**的域名——优先 `PA_PUBLIC_DOMAIN`，失败则退到 `PA_EXTRA_DOMAINS`
里第一个有 DNS 的名字。当前 `steward-rsi.devcloud.woa.com` 已可解析，对外地址以它为准。

## 登录与账号管理

介绍页公开；`/console/` 与 `/testbench/` 由网关（`scripts/gateway_auth.py`）统一要求登录，
未登录的页面请求跳到 `/login`，接口请求返回 `401`。

- 账号库：`artifacts/personal-console/accounts.sqlite3`（权限 0600，scrypt 加盐哈希，
  会话 12 小时，库里只存会话 token 的哈希），与原 LAN 版 Console / Testbench 共用，老账号可直接登录。
- 权限：所有登录账号可用 Console；Testbench 与 `/admin/` 仅管理员。
- 登录后页面右下角有账号按钮（当前账号、角色、账号管理入口、退出登录）。
- 安全：cookie `steward_gw` 为 `HttpOnly; SameSite=Lax`，HTTPS 下加 `Secure`；登录 / 注册校验同源，
  退出与管理操作另带 CSRF token；登录按 IP 和账号限流；转发给后端时剥掉会话 cookie，
  只带 `X-Steward-User`（URL 编码的用户名）和 `X-Steward-Account`（账号 ID），客户端自带的同名头一律丢弃。
- Console 按账号隔离：每个账号各自的会话列表、记忆、健康档案和手机数据。`PA_HEALTH_LEGACY_ACCOUNT`
  （默认 `finhe`）这个账号沿用本机原有的数据（`HEALTH_USER_ID`），其他账号是 `acct-<账号ID>`。

管理员在 **`/admin/`** 新建账号、重置密码（该账号所有会话立即失效）、设 / 取消管理员、删除账号。
也可以用命令行：

```bash
.venv/bin/python scripts/gateway_auth.py list
.venv/bin/python scripts/gateway_auth.py add 名字 [--admin]   # 交互输入密码
.venv/bin/python scripts/gateway_auth.py passwd 名字
.venv/bin/python scripts/gateway_auth.py admin|unadmin|remove 名字
```

## 手机健康数据（不再需要 USB）

手机连 iOA 后直接把健康数据传到自己的账号，Agent 在 Console 里按账号读取。

1. 登录后打开 **`/devices/`**（右下角账号按钮里的「连接手机」），新建设备，拿到上传令牌（只显示一次）。
2. 手机 Safari 打开 `/devices/ca.crt` 安装根证书，并在「设置 → 通用 → 关于本机 → 证书信任设置」里打开。
3. 按页面步骤做一个快捷指令（查找健康样本 → 逐条拼成 `值,开始,结束` → POST 到
   `https://steward-rsi.devcloud.woa.com/health/api/v1/shortcut`，头部 `Authorization: Bearer 令牌`），
   再在「自动化」里设成每天定时运行。页面底部能看到最近 14 天收到了哪些数据。

接口与存储：

| 路径 | 说明 |
|---|---|
| `POST /health/api/v1/shortcut` | 快捷指令：`{"type":"steps","lines":"值,开始ISO,结束ISO[,来源]\n..."}`，也接受 `samples` 列表；`type` 可写中文名 |
| `POST /health/api/v1/upload` | HealthSync App 日快照（与原 Mac 接收端同一结构） |
| `GET /devices/ca.crt` | 本机根证书（公开）；网关证书由它签发，存在 `artifacts/devcloud/` |

- 令牌只能往签发它的账号**写入**，不能读取；有效期 180 天，每账号最多 10 台，可随时撤销；只接受 HTTPS。
- 网关校验令牌后转发到回环地址上的接收端 `personal_agent.cli.phone_upload`（`127.0.0.1:8767`），
  按账号加密写入 HealthSync 缓存：`PA_HEALTH_LEGACY_ACCOUNT` 写 `.local/phone-health`，
  其他账号写 `.local/phone-accounts/<账号ID>`，密文与账号绑定，换账号无法解密。
- 快捷指令数据按「同一起止时间 + 来源」覆盖（按小时分组的步数会随时间增长）；
  某天已有 App 传来的完整快照时以 App 为准，不重复计数。
- 云开发机上 `HEALTHSYNC_DELIVERY_MODE=upload`：Agent 按已上传的数据回答，缺的时段会提示在手机上运行一次快捷指令。
