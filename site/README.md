# 大内总管 · 产品介绍页

纯静态单页，不依赖外网（无 CDN、无字体、无统计脚本）。

```text
steward-RSI/site/
├── index.html            # 页面（内联 CSS/JS，入口地址在脚本顶部 ENTRY 常量）
├── build_data.py         # 从测试台运行记录生成评测数据快照
├── serve.py              # 预览服务器（支持视频 Range 请求，可开放内网）
├── assets/
│   ├── data.js           # build_data.py 的输出（只有聚合指标）
│   ├── demo.mp4          # 演示视频（H.264 + AAC，约 61 MB）
│   ├── poster.jpg        # 视频封面
│   ├── chapters/*.jpg    # 视频章节缩略图
│   └── shot-1..4.png     # 界面截图（1600px 宽）
└── tools/frames.swift    # 抽帧工具（macOS AVFoundation，无需 ffmpeg）
```

## 预览与内网访问

```bash
cd /Users/finhe/大内总管/steward-RSI/site
python3 serve.py               # 默认 0.0.0.0:8080，内网可访问
python3 serve.py 8080 127.0.0.1   # 只在本机预览
```

当前内网地址：**http://10.2.39.114:8080/**（IP 由 DHCP 分配，会变；换地址后把 `index.html` 的 `ENTRY` 一起改掉）。

- 服务默认监听所有网卡，但只放行 `127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16` 来源，非私有网段一律 403。
- 目录列表已关闭，只服务本目录内的静态文件。
- 支持 HTTP Range，视频能拖动和按章节跳转。不要用 `python3 -m http.server`：它不支持 Range，Chrome 里视频跳不了。
- 需要确认 macOS 防火墙允许 Python 接收传入连接（当前「系统设置 → 网络 → 防火墙」为关闭状态）。
- 服务跑在笔记本上，合盖 / 离开公司 / IP 变化时同事就访问不了；要长期稳定请看下面「无 IP、无端口」。

也可以直接双击 `index.html` 本地看。

## 刷新评测数据

重跑评测后执行：

```bash
python3 build_data.py --tests 1398
```

脚本只读 `artifacts/testbench/runs/*/manifest.json` 和 `benchmarks/datasets/cases_v4.meta.json`，不读 `results.jsonl`，不会把用户原话或健康数值写进页面。`--tests` 是 `uv run pytest --collect-only -q` 收集到的测试数。

## 修改入口地址

打开 `index.html`，搜索 `var ENTRY`，修改两个地址即可：

```js
var ENTRY = {
  console: "https://10.2.39.114:8898/",
  testbench: "https://10.2.39.114:8898/testbench/"
};
```

## 给内网同事访问（无 IP、无端口）

1. 把整份 `steward-RSI/`（含 `site/`）放到一台**常驻**的内网机器（IDC / 开发云机器），而不是会带走的笔记本。
2. 用静态服务器在 80 端口提供文件：`cd site && python3 serve.py 80`，或 Nginx `root /path/to/steward-RSI/site;`（Nginx 默认支持 Range）。
3. 在 IAS（ias.woa.com）申请测试域名（如 `steward.testsite.woa.com`），回源指向这台机器的 80 端口；HTTPS 由太湖统一提供。
4. 页面上的「进入控制台 / 测试台」仍指向 `ENTRY` 中的地址。控制台和测试台本身也接入 IAS 后，把 `ENTRY` 改成新域名即可。

注意：演示视频包含个人健康数据（身高、体重、步数）、记忆面板中的收支信息和内网 IP，请只在内网范围发布。
