import typer


def console_cmd(
    port: int = typer.Option(8766, help="Port for the local console."),
    open_browser: bool = typer.Option(False, "--open", help="Open the browser after starting."),
) -> None:
    """Serve the Steward console: chat, structured answers and the live call tree."""
    from personal_agent.cli.console.server import main

    raise SystemExit(main(["--port", str(port)] + (["--open"] if open_browser else [])))
