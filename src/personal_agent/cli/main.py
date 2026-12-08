import typer

from personal_agent.cli.commands.compare import compare_cmd
from personal_agent.cli.commands.console import console_cmd
from personal_agent.cli.commands.eval import eval_cmd
from personal_agent.cli.commands.optimize import optimize_cmd
from personal_agent.cli.commands.review import review_cmd
from personal_agent.cli.commands.rsi import rsi_cmd
from personal_agent.cli.commands.run import run_cmd
from personal_agent.cli.commands.testbench import testbench_cmd
from personal_agent.cli.commands.trace import trace_cmd
from personal_agent.cli.commands.verify import verify_cmd

app = typer.Typer(no_args_is_help=True, help="Hierarchical Personal Agent CLI")

app.command("run")(run_cmd)
app.command("console")(console_cmd)
app.command("trace")(trace_cmd)
app.command("verify")(verify_cmd)
app.command("eval")(eval_cmd)
app.command("optimize")(optimize_cmd)
app.command("compare")(compare_cmd)
app.command("review")(review_cmd)
app.command("testbench")(testbench_cmd)
app.command("rsi")(rsi_cmd)
