import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.model_adapter import TokenlinkHealthClient
from personal_agent.agents.health.phone_data import StdioHealthSync
from personal_agent.agents.health.schemas import HealthAction
from personal_agent.agents.health.service import ABILITIES, COMBINATIONS, HealthService
from personal_agent.agents.health.storage import SQLiteHealthStore


async def run(args):
    store = SQLiteHealthStore.from_env() if os.environ.get("HEALTH_DATA_DIR") else None
    owner = os.environ.get("HEALTH_USER_ID", f"local-os-user:{os.getuid()}")
    phone = StdioHealthSync.from_env(owner)
    context = HealthContext(
        owner=owner,
        health_data=phone,
        phone_metrics=phone.allowed_metrics if phone else frozenset(),
        allow_phone_sync=os.environ.get("HEALTHSYNC_ALLOW_PHONE_SYNC") == "yes"
        and not args.no_phone_sync,
        auto_archive_daily=phone is not None
        and os.environ.get("HEALTHSYNC_AUTO_ARCHIVE_DAILY") == "yes",
        native_tools=args.native_tools,
        task_id="local-interactive",
        store=store,
        allow_model_data=args.allow_model_data,
    )
    service = HealthService()
    if args.tool:
        if args.tool == "health.manage_profile" and args.read_profile:
            arguments = {"operation": "read"}
        else:
            raw = (
                input("请输入能力参数JSON（通过标准输入，避免健康信息进入shell历史）：\n")
                if sys.stdin.isatty()
                else sys.stdin.read(40000)
            )
            arguments = json.loads(raw or "{}")
        result = await service.execute(context, HealthAction(tool=args.tool, arguments=arguments))
        print(result.model_dump_json(indent=2))
    else:
        if not args.allow_model_data:
            raise HealthError("自由文本会发送到已配置的tokenlink，请明确选择 --allow-model-data")
        context.model = TokenlinkHealthClient(args.models_config)
        goal = input("请输入健康请求：") if sys.stdin.isatty() else sys.stdin.read(10000)
        result = await service.run_goal(context, goal)
        print(result.model_dump_json(indent=2))
        print("\n回复：\n" + await service.compose_reply(context, goal, result))
    while sys.stdin.isatty():
        token = result.data.get("confirmation_id")
        resume_token = result.data.get("resume_token")
        if token:
            answer = input("以上仅是待核对内容。确认执行/保存？输入yes；其他输入拒绝：")
            if answer != "yes":
                context.confirmations.reject(token, context)
                print("已拒绝，未保存未确认数据。")
                break
            pending = context.confirmations.peek(token, context)
            action = HealthAction.model_validate(pending.action)
            action.arguments["confirmation_id"] = token
            context.accepted_confirmations = frozenset({token})
            result = await service.execute(context, action)
        elif resume_token:
            raw = input("请用JSON补充列出的字段（嵌套字段使用完整点号键），输入cancel取消：\n")
            if raw == "cancel":
                context.clarifications.discard(resume_token, context)
                print("已取消补全，未保存会话数据。")
                break
            try:
                answers = json.loads(raw)
                if not isinstance(answers, dict):
                    raise HealthError("答案必须是JSON对象")
                result = await service.resume(context, resume_token, answers)
            except (ValueError, HealthError):
                print("补全未完成，请检查字段、凭据或预算；未绕过校验。", file=sys.stderr)
                raise
        else:
            break
        print(result.model_dump_json(indent=2))


def main():
    parser = argparse.ArgumentParser(description="独立健康模块入口；未接共享M0时不处理真实图片")
    parser.add_argument("--tool", choices=list(ABILITIES) + list(COMBINATIONS))
    parser.add_argument("--read-profile", action="store_true")
    parser.add_argument(
        "--no-phone-sync",
        action="store_true",
        help="本次临时禁止连接手机；默认仅当HEALTHSYNC_ALLOW_PHONE_SYNC=yes时可同步已配对设备",
    )
    parser.add_argument(
        "--native-tools",
        action="store_true",
        help="向tokenlink发送工具Schema并接受原生function calling；默认使用已验证的受限JSON动作协议",
    )
    parser.add_argument(
        "--allow-model-data",
        action="store_true",
        help="明确允许当前请求及必要已授权上下文发往当前tokenlink",
    )
    parser.add_argument(
        "--models-config",
        type=Path,
        default=Path(__file__).resolve().parents[4] / "configs/models.yaml",
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (HealthError, ValueError, KeyError, OSError):
        print(
            "健康请求未完成：请检查输入协议、授权、存储密钥和模型环境配置；敏感信息不回显。",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
