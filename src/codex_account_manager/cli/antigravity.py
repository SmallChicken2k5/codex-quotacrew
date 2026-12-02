"""Commands for the experimental Windows Antigravity CLI integration."""

from pathlib import Path
from typing import Annotated

import typer

from codex_account_manager import antigravity_rotation as rotation

app = typer.Typer(no_args_is_help=True, help="Experimental Antigravity CLI rotation on Windows.")


def _run(coro):
    from codex_account_manager.cli.main import _run as run

    return run(coro)


@app.command()
def capture() -> None:
    """Save the current Google sign-in using Windows credential protection."""
    email = _run(rotation.capture_signin())
    typer.echo(f"Saved Antigravity sign-in for {email}.")


@app.command()
def rotate(
    group: Annotated[str, typer.Argument(help="Quota group: gemini or 3p (Claude/GPT).")],
    agy: Annotated[Path | None, typer.Option(help="Path to agy.exe.")] = None,
) -> None:
    """Check live quota and switch only if the current group is exhausted."""
    result = _run(_rotate(group, agy))
    if result.switched:
        typer.echo(f"Antigravity switched to {result.email}.")
    else:
        typer.echo(f"{result.email} has remaining quota for {group}.")


async def _rotate(group: str, agy: Path | None) -> rotation.Rotation:
    return await rotation.rotate(rotation.find_cli(agy), group)


@app.command()
def run(
    group: Annotated[str, typer.Argument(help="Quota group for the selected model: gemini or 3p.")],
    prompt: Annotated[str, typer.Argument(help="One Antigravity prompt.")],
    model: Annotated[str, typer.Option(help="Antigravity model slug from agy models.")],
    agy: Annotated[Path | None, typer.Option(help="Path to agy.exe.")] = None,
    continue_on_quota: Annotated[
        bool,
        typer.Option(
            help="Continue the same conversation once after a verified quota interruption."
        ),
    ] = False,
) -> None:
    """Check quota, rotate if needed and run one prompt on the selected account."""
    exit_code = _run(_run_turn(group, model, prompt, agy, continue_on_quota))
    if exit_code:
        raise typer.Exit(exit_code)


async def _run_turn(
    group: str, model: str, prompt: str, agy: Path | None, continue_on_quota: bool = False
) -> int:
    return await rotation.run_turn(
        rotation.find_cli(agy), group, model, prompt, continue_on_quota=continue_on_quota
    )
