#!/usr/bin/env bash
# 一键（重）启动 steward-RSI 的全部服务：介绍页、Console、Testbench 和 80/443 网关。
#
# 用法（在仓库根目录）：
#   scripts/start_services.sh            # 停掉旧进程并全部重启
#   scripts/start_services.sh status     # 只看端口与健康检查
#   scripts/start_services.sh stop       # 全部停止
#
# 换 DevCloud 环境（改名 / 新建 / 迁移）后直接执行即可：网关会按当前环境的 IP 与域名
# 自动重签自签证书。可选环境变量：
#   PA_PUBLIC_DOMAIN      对外主域名，默认 steward-rsi.devcloud.woa.com
#   PA_EXTRA_DOMAINS      证书里额外的域名，逗号分隔，默认 finhe-any1.devcloud.woa.com
#   PA_OPTIMIZER_COMMAND  tclaude 不在 PATH 时，指向它的绝对路径
#   PA_BIND               介绍页监听地址，默认 0.0.0.0（内网可直接打开 :8080）
#   PA_AUTH_REGISTER      1（默认）登录页开放自助注册；0 只能由管理员在 /admin/ 开通
#   PA_TESTBENCH_ROLE     admin（默认）Testbench 仅管理员；any 所有登录账号
#   PA_HEALTH_LEGACY_ACCOUNT  沿用本机原有健康档案/手机数据（HEALTH_USER_ID）的网关账号，默认 finhe
#   PA_PHONE_LEGACY_DIR   上面那个账号的手机数据目录，默认 .local/phone-health
#   PA_PHONE_ACCOUNTS_DIR 其他账号的手机数据根目录，默认 .local/phone-accounts/<账号ID>
#
# 手机健康数据不再走 USB：登录后打开 /devices/ 生成上传令牌，用快捷指令（或 App）经
# /health/api/v1/... 上传；接收端 127.0.0.1:8767 只经网关鉴权后访问。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PATH="$HOME/.local/bin:$PATH"
LOGS="$ROOT/artifacts/logs"
mkdir -p "$LOGS"
PY="$ROOT/.venv/bin/python"
BIND="${PA_BIND:-0.0.0.0}"

# 端口 -> 名称；网关最后起，后端全部就绪后再对外。
PORTS=(8080 8766 8765 8767 80 443)

name_of() {
  case "$1" in
    8080) echo "site" ;; 8766) echo "console" ;; 8765) echo "testbench" ;; 8767) echo "phone" ;;
    80|443) echo "gateway" ;;
  esac
}

# .env 里的 HealthSync 路径是 Mac 上的；云开发机上改用仓库内路径，且只收手机主动上传。
export HEALTHSYNC_MCP_SCRIPT="$ROOT/integrations/health/ai-health-sync-ios/mcp-server/healthsync_server.py"
export HEALTHSYNC_DATA_DIR="${PA_PHONE_LEGACY_DIR:-$ROOT/.local/phone-health}"
export HEALTHSYNC_DELIVERY_MODE=upload
export HEALTHSYNC_ALLOW_PHONE_SYNC=no
export PA_HEALTH_LEGACY_ACCOUNT="${PA_HEALTH_LEGACY_ACCOUNT-finhe}"
export PA_PHONE_ACCOUNTS_DIR="${PA_PHONE_ACCOUNTS_DIR:-$ROOT/.local/phone-accounts}"

pids_on() {
  ss -ltnpH "sport = :$1" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u || true
}

stop_all() {
  local port pids
  for port in "${PORTS[@]}"; do
    pids="$(pids_on "$port")"
    if [ -n "$pids" ]; then
      echo "stop $(name_of "$port") (:$port) pid $pids"
      # shellcheck disable=SC2086
      kill $pids 2>/dev/null || true
    fi
  done
  for _ in $(seq 1 20); do
    local busy=0
    for port in "${PORTS[@]}"; do [ -n "$(pids_on "$port")" ] && busy=1; done
    [ "$busy" = 0 ] && return 0
    sleep 0.5
  done
  for port in "${PORTS[@]}"; do
    pids="$(pids_on "$port")"
    # shellcheck disable=SC2086
    [ -n "$pids" ] && kill -9 $pids 2>/dev/null || true
  done
}

wait_http() {  # url, 名称, 最长秒数, 期望状态码（默认 200）
  local url="$1" label="$2" limit="${3:-40}" expect="${4:-200}" code
  for _ in $(seq 1 "$limit"); do
    code="$(curl -sk -o /dev/null -w '%{http_code}' --max-time 3 "$url" || true)"
    if [ "$code" = "$expect" ]; then echo "  ok  $label  $url"; return 0; fi
    sleep 1
  done
  echo "  FAIL $label  $url (last HTTP $code)，见 $LOGS" >&2
  return 1
}

status() {
  local port
  for port in "${PORTS[@]}"; do
    printf '  %-9s :%-4s %s\n' "$(name_of "$port")" "$port" "$(pids_on "$port" | tr '\n' ' ')"
  done
  local ok=0
  wait_http "http://127.0.0.1:8080/" site 1 || ok=1
  wait_http "http://127.0.0.1:8766/" console 1 || ok=1
  wait_http "http://127.0.0.1:8765/" testbench 1 || ok=1
  wait_http "http://127.0.0.1:8767/api/v1/status" "phone (未带身份应 401)" 1 401 || ok=1
  wait_http "https://127.0.0.1/" "gateway /" 1 || ok=1
  wait_http "https://127.0.0.1/login" "gateway /login" 1 || ok=1
  wait_http "https://127.0.0.1/console/" "gateway /console/ (未登录跳登录)" 1 303 || ok=1
  wait_http "https://127.0.0.1/testbench/" "gateway /testbench/ (未登录跳登录)" 1 303 || ok=1
  return $ok
}

ensure_env() {
  if [ ! -x "$PY" ]; then
    echo "首次运行：安装 Python 依赖（uv sync）"
    uv sync
  fi
  if [ ! -f "$ROOT/.env" ]; then
    echo "提示：缺少 .env（模型密钥与 HEALTH_ENCRYPTION_KEY），Console 对话与加密记录将不可用" >&2
  fi
}

start_all() {
  ensure_env
  stop_all
  echo "start site / console / testbench / phone"
  nohup "$PY" site/serve.py 8080 "$BIND" >> "$LOGS/site-serve.log" 2>&1 &
  # Console 按登录账号各用各的会话、记忆与手机数据（见 PA_HEALTH_LEGACY_ACCOUNT）。
  nohup "$PY" -m personal_agent.cli.console.server \
    --host 127.0.0.1 --port 8766 >> "$LOGS/console-8766.log" 2>&1 &
  # Testbench 不读手机数据。
  nohup env HEALTHSYNC_MCP_SCRIPT= "$ROOT/.venv/bin/agent" testbench --port 8765 \
    >> "$LOGS/testbench-8765.log" 2>&1 &
  nohup "$PY" -m personal_agent.cli.phone_upload --host 127.0.0.1 --port 8767 \
    >> "$LOGS/phone-upload-8767.log" 2>&1 &

  wait_http "http://127.0.0.1:8080/" site
  wait_http "http://127.0.0.1:8766/" console 60
  wait_http "http://127.0.0.1:8765/" testbench 60
  wait_http "http://127.0.0.1:8767/api/v1/status" "phone (未带身份应 401)" 30 401

  echo "start gateway (80/443)"
  nohup "$PY" scripts/devcloud_gateway.py >> "$LOGS/devcloud-gateway.log" 2>&1 &
  wait_http "https://127.0.0.1/" "gateway /"
  wait_http "https://127.0.0.1/login" "gateway /login"
  wait_http "https://127.0.0.1/console/" "gateway /console/ (未登录跳登录)" 10 303
  wait_http "https://127.0.0.1/testbench/" "gateway /testbench/ (未登录跳登录)" 10 303

  local domain="${PA_PUBLIC_DOMAIN:-steward-rsi.devcloud.woa.com}"
  local extras="${PA_EXTRA_DOMAINS:-finhe-any1.devcloud.woa.com}"
  local ip entry="" cand
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  # 优先用 DNS 能解析出来的名字，保证贴给同事的地址一定打得开。
  for cand in $domain $(echo "$extras" | tr ',' ' '); do
    if getent -s dns hosts "$cand" >/dev/null 2>&1; then entry="$cand"; break; fi
  done
  echo
  if [ -n "$entry" ]; then
    echo "全部就绪：https://$entry/   （/console/ 与 /testbench/ 需登录，账号管理在 /admin/）"
  else
    echo "全部就绪，但没有可解析的域名；本机只能用 https://127.0.0.1/ 访问" >&2
  fi
  if [ "$entry" != "$domain" ]; then
    echo "提示：$domain 还没有 DNS 记录（需平台加 A 记录指向 $ip），上线前请用 $entry。" >&2
  fi
  echo "本机直连：http://$ip:8080/ 介绍页     https://$ip/ 网关（Host 校验需带域名）"
  echo "手机健康数据：登录后打开 https://${entry:-$domain}/devices/ 生成令牌，按页面步骤配置快捷指令"
}

case "${1:-start}" in
  start|restart) start_all ;;
  stop) stop_all; echo "stopped" ;;
  status) status ;;
  *) echo "用法：$0 [start|stop|status]" >&2; exit 2 ;;
esac
