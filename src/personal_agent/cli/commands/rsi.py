import typer


def rsi_cmd(
    iterations: int = typer.Option(1, "--iterations", "-n", min=1, max=50, help="连续迭代的轮数。"),
    batch: int = typer.Option(64, "--batch", "-b", min=1, max=64, help="每轮随机抽取的训练样本数。"),
    seed: int | None = typer.Option(None, "--seed", help="抽样种子；默认随机并打印出来，便于复现。"),
    dataset: str = typer.Option("cases_v4", "--dataset", help="训练数据集名称（验收样本不会被抽到）。"),
) -> None:
    """RSI 自动迭代：随机抽样跑 Verifier → tclaude(HY4) 改代码 → 提升才提交到 rsi/auto-<日期> 分支。"""
    import secrets

    from personal_agent.cli.testbench_app import TestbenchExtension
    from personal_agent.cli.wiring import REPO_ROOT, ensure_api_key, load_local_env
    from personal_agent.optimization.rsi_loop import RSILoop

    load_local_env()
    ensure_api_key()
    chosen = seed if seed is not None else secrets.randbelow(9_000_000) + 1_000_000
    extension = TestbenchExtension(REPO_ROOT)
    extension.versions.ensure_baseline()
    loop = RSILoop(REPO_ROOT, extension.manager, extension.versions,
                   backend_factory=extension._optimizer_backend())
    loop_id = loop.new_loop_id()
    typer.echo(f"RSI 循环 {loop_id}：{iterations} 轮 × {batch} 条，seed={chosen}，数据集 {dataset}")
    try:
        for round_no in range(1, iterations + 1):
            record = loop.iterate(loop_id, round_no=round_no, seed=chosen + round_no - 1,
                                  batch=batch, dataset=dataset, progress=typer.echo)
            if record["decision"] == "committed":
                typer.echo(f"第 {round_no} 轮已提交：{record['commit'][:10]}（{record['branch']}）")
            else:
                typer.echo(f"第 {round_no} 轮未提交：{record.get('reason') or record['decision']}")
    finally:
        extension.pool.close()
