from personal_agent.contracts.verification import Verdict, VerificationReport
from personal_agent.verification.attribution.modules import is_actionable_cluster


def select_targets(reports: list[VerificationReport]) -> list[VerificationReport]:
    """Pick actionable, well-evidenced failures; route inconclusive ones to human analysis."""
    out = []
    for report in reports:
        if report.verdict != Verdict.FAILED:
            continue
        owners = {a.suspected_owner for a in report.attributions}
        if owners and owners <= {"infra", "data", "verifier", "unknown"}:
            continue
        out.append(report)
    return out


def full_training_clusters(summary: dict) -> list[dict]:
    if summary.get("source") != "train" or not summary.get("optimizer_visible"):
        raise ValueError("全轮优化仅接受训练集总结")
    return [cluster for cluster in summary.get("clusters", []) if is_actionable_cluster(cluster)]


def select_clusters(
    summary: dict, *, max_clusters: int = 1, wanted: list[str] | None = None
) -> list[dict]:
    """From a Verifier round summary pick the clusters an Optimizer task may target.

    Infra / data / verifier-uncertainty clusters go to humans, never to code changes; acceptance
    summaries are rejected outright (their evidence must not reach the Optimizer).
    """
    if not summary.get("optimizer_visible", False):
        raise ValueError("验收（acceptance）总结不能交给 Optimizer")
    if summary.get("low_sample"):
        raise ValueError("用户样本量不足：该批次仅用于诊断")
    if not 1 <= max_clusters <= 3:
        raise ValueError("优化目标数量必须为 1–3")
    eligible = [cluster for cluster in summary.get("clusters", []) if is_actionable_cluster(cluster)]
    if not wanted:
        return eligible[:max_clusters]
    if not isinstance(wanted, list) or any(not isinstance(x, str) for x in wanted):
        raise ValueError("clusters 必须是问题簇 ID 列表")
    ids = set(wanted)
    selected = [cluster for cluster in eligible if cluster["cluster_id"] in ids]
    if len(ids) != len(selected) or len(ids) > max_clusters:
        raise ValueError("指定问题簇不可优化，或超过本次目标数量上限")
    return selected
