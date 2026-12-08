"""Start the personal-account console or manage invitations locally."""

from __future__ import annotations

import argparse
import os
import re

from dotenv import dotenv_values

from personal_agent.agents.health.context import HealthError
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.cli.accounts import Accounts
from personal_agent.cli.console.account_server import account_handler
from personal_agent.cli.console.server import open_transcript
from personal_agent.cli.lan_security import LanTransport, lan_binding, tls_context
from personal_agent.cli.wiring import (
    DEFAULT_OWNER,
    REPO_ROOT,
    build_health_store,
    build_models,
    ensure_api_key,
    load_local_env,
)
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.runtime.storage.encrypted import StoreError, decode_key

ROOT = REPO_ROOT / "artifacts" / "personal-console"
KEY_ENV = "STEWARD_ACCOUNT_ENCRYPTION_KEY"
BRIDGE_ENV = "STEWARD_LOCAL_BRIDGE_ACCOUNT_IDS"
ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")


def local_bridge():
    """Optional, explicit per-account bridge to this machine's encrypted health data.

    Only exact account ids listed in .env.personal-console (0600) share the local
    owner/profile/phone cache. Every other account keeps its isolated runtime.
    """
    raw = os.getenv(BRIDGE_ENV)
    if raw is None:
        env_file = REPO_ROOT / ".env.personal-console"
        if env_file.is_symlink() or (env_file.exists() and env_file.stat().st_mode & 0o077):
            raise ValueError("个人控制台的环境文件不能是链接，且须只允许文件所有者访问")
        if env_file.is_file():
            raw = dotenv_values(env_file, interpolate=False).get(BRIDGE_ENV)
    ids = frozenset(
        item.strip() for item in (raw or "").replace(";", ",").split(",")
        if ACCOUNT_ID.fullmatch(item.strip())
    )
    if not ids:
        return None
    load_local_env()
    owner = os.environ.get("HEALTH_USER_ID") or DEFAULT_OWNER
    if os.environ.get("HEALTHSYNC_OWNER_ID", "") != owner:
        raise ValueError("本机健康数据主体与 HEALTH_USER_ID 不一致，拒绝桥接")
    return {"accounts": ids, "owner": owner, "store": build_health_store()}


def judge_for(models):
    async def judge(system: str, user: str) -> str:
        response = await models.complete(ModelRequest(
            role="verifier",
            messages=[Message(role="system", content=system), Message(role="user", content=user)],
            response_format={"type": "json_object"},
            params={"temperature": 0, "max_tokens": 1500},
        ))
        return response.content or ""

    return judge


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Steward 个人账号控制台")
    commands = parser.add_subparsers(dest="command", required=True)
    grant = commands.add_parser("set-admin", help="将已注册账号设为或取消管理员")
    grant.add_argument("username", help="目标账号用户名")
    grant.add_argument("--revoke", action="store_true", help="取消该账号的管理员权限")
    reviewer = commands.add_parser("set-reviewer", help="将已注册账号设为或取消审核员")
    reviewer.add_argument("username", help="目标账号用户名")
    reviewer.add_argument("--revoke", action="store_true", help="取消该账号的审核员权限")
    serve = commands.add_parser("serve", help="开启个人账号 HTTPS 控制台")
    serve.add_argument("--host", required=True)
    serve.add_argument("--subnet", required=True)
    serve.add_argument("--port", type=int, default=8886)
    serve.add_argument("--persist-traces", action="store_true",
                       help="落盘调用链 trace 与模型原文日志（默认关闭，保护登录用户隐私）")
    args = parser.parse_args(argv)
    try:
        if ROOT.is_symlink():
            raise ValueError("账号数据目录不能是符号链接")
        if args.command == "set-admin":
            accounts = Accounts(ROOT / "accounts.sqlite3")
            updated = accounts.set_admin(args.username, admin=not args.revoke)
            print(f"已{'取消' if args.revoke else '授予'}管理员权限：{args.username}" if updated else "未找到该账号")
            return 0
        if args.command == "set-reviewer":
            accounts = Accounts(ROOT / "accounts.sqlite3")
            updated = accounts.set_reviewer(args.username, reviewer=not args.revoke)
            print(f"已{'取消' if args.revoke else '授予'}审核员权限：{args.username}" if updated else "未找到该账号")
            return 0
        address, network = lan_binding(args.host, args.subnet)
        if not 1024 <= args.port <= 65535:
            raise ValueError("端口须在 1024–65535 之间")
        raw_key = os.getenv(KEY_ENV)
        if raw_key is None:
            env_file = REPO_ROOT / ".env.personal-console"
            if env_file.is_symlink() or (env_file.exists() and env_file.stat().st_mode & 0o077):
                raise ValueError("个人控制台的环境文件不能是链接，且须只允许文件所有者访问")
            if env_file.is_file():
                value = dotenv_values(env_file, interpolate=False).get(KEY_ENV)
                if value:
                    raw_key = os.environ.setdefault(KEY_ENV, value)
        if not raw_key or len(key := decode_key(raw_key)) != 32:
            raise ValueError(f"请在环境中设置 {KEY_ENV}（32 字节随机密钥的 base64 编码）")
        if not ensure_api_key():
            raise ValueError("请先配置模型密钥")
        store = SQLiteHealthStore(ROOT / "data.sqlite3", key)
        accounts = Accounts(ROOT / "accounts.sqlite3", session_scope="site")
        models = build_models()
        bridge = local_bridge()
        handler = account_handler(accounts, store, models, judge_for(models),
                                  transcript=open_transcript(), bridge=bridge,
                                  persist_traces=args.persist_traces)
        cert_path = ROOT / "certificate.pem"
        context, fingerprint = tls_context(address, cert_path)
        with LanTransport(address, args.port, handler, network=network, context=context) as server:
            print(f"Steward 个人账号控制台：https://{server.authority}/", flush=True)
            print(f"公开证书：{cert_path}\nSHA-256：{fingerprint}", flush=True)
            if bridge:
                print(f"本机健康数据桥接：{len(bridge['accounts'])} 个账号，主体 {bridge['owner']}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    except (OSError, ValueError, HealthError, StoreError) as exc:
        parser.exit(1, f"个人账号服务未启动：{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
