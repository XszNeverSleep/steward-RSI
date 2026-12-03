"""Attribution tag -> responsible module, shared by Verifier summaries and the Optimizer task pack."""

MODULES = {
    "steward": "Steward 路由/汇总",
    "health": "Health Agent",
    "financial": "Financial Agent",
    "collaboration": "Agent 协作契约",
    "safety": "安全分级",
    "interface": "工具/调用协议",
    "clarification": "追问/确认",
    "memory": "健康档案/记忆",
    "expression": "表达/可用性",
    "infra": "基础设施",
    "data": "数据问题",
    "verifier": "评判不确定",
    "unknown": "未知",
}
REVIEW_ONLY_MODULES = {"infra", "data", "verifier", "unknown"}


def is_actionable_cluster(cluster: dict) -> bool:
    return cluster["module"] not in REVIEW_ONLY_MODULES and cluster["count"] > cluster.get("inconclusive", 0)


HEALTH_PREFIXES = ("H", "K", "M0")
FINANCIAL_PREFIXES = ("F", "C", "R")


def module_of(tag: str | None) -> str:
    """Map a case-verifier attribution tag (e.g. ``ability:H5.1``) to a module key."""
    if not tag:
        return "unknown"
    if tag.startswith("ability:"):
        ability = tag.split(":", 1)[1].strip()
        domains = {part.strip().lower() for part in ability.split("+")}
        if domains and domains <= {"steward", "health", "financial"}:
            return next(iter(domains)) if len(domains) == 1 else "collaboration"
        if ability.startswith(HEALTH_PREFIXES):
            return "health"
        if ability.startswith(FINANCIAL_PREFIXES):
            return "financial"
        if ability in {"S1", "steward"}:
            return "steward"
        return "unknown"
    return tag if tag in MODULES else "unknown"


def module_label(key: str) -> str:
    return MODULES.get(key, key)
