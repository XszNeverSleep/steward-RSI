import typer

from personal_agent.cli.commands.console import console_cmd
from personal_agent.cli.commands.rsi import rsi_cmd
from personal_agent.cli.commands.run import run_cmd
from personal_agent.cli.commands.testbench import testbench_cmd

app = typer.Typer(no_args_is_help=True, help="Hierarchical Personal Agent CLI")

app.command("run")(run_cmd)
app.command("console")(console_cmd)
app.command("testbench")(testbench_cmd)
app.command("rsi")(rsi_cmd)
