import typer


def testbench_cmd(
    port: int = typer.Option(8765, help="Port for the local testbench (loopback only)."),
) -> None:
    """Serve the RSI testbench: Steward runs, Verifier, Optimizer, versions, memory/profile."""
    from personal_agent.cli.testbench_app import serve

    serve(port=port)
