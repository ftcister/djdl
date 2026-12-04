"""CLI entry point using Typer and Rich."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TaskProgressColumn
from rich.table import Table
from yt_dlp.cookies import SUPPORTED_BROWSERS

from dj_dl.auth import authenticate_apple_music_interactive
from dj_dl.config import Config, load_config
from dj_dl.downloader import DownloadJob, DownloadManager
from dj_dl.providers.applemusic import AppleMusicProvider
from dj_dl.providers.base import ProviderError, detect_provider
from dj_dl.providers.spotify import SpotifyProvider
from dj_dl.providers.youtube import YouTubeProvider

app = typer.Typer(no_args_is_help=True)
console = Console()

KNOWN_COMMANDS = {"download", "set-folder", "auth", "update"}


def get_provider(name: str, config: Config) -> Any:
    if name == "youtube":
        return YouTubeProvider(cookies_from_browser=config.youtube.cookies_from_browser)
    elif name == "spotify":
        return SpotifyProvider(
            client_id=config.spotify.client_id,
            client_secret=config.spotify.client_secret,
        )
    elif name == "apple_music":
        return AppleMusicProvider(cookies_path=config.apple_music.cookies_path)
    else:
        raise typer.BadParameter(f"Unknown provider: {name}")


@app.command()
def download(
    url: str = typer.Argument(..., help="YouTube / Spotify / Apple Music URL"),
    output_dir: str = typer.Option(
        None,
        "--output-dir",
        "-o",
        help="Download into this folder instead of the configured one, for this run only",
    ),
) -> None:
    config = load_config()

    # Overridden in memory and never saved, so the folder set by set-folder is untouched.
    if output_dir:
        config.output_dir = Path(output_dir).expanduser().resolve()
        config.output_dir.mkdir(parents=True, exist_ok=True)

    provider_name = detect_provider(url)

    if provider_name == "unknown":
        console.print("[red]Error:[/red] Could not detect platform from URL.")
        raise typer.Exit(1)

    provider = get_provider(provider_name, config)
    manager = DownloadManager(config)

    async def _download() -> None:
        with Progress(
            SpinnerColumn(),
            *Progress.get_default_columns(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            try:
                result = await provider.extract(url)
            except ProviderError as e:
                console.print(f"[red]Error:[/red] {e}")
                raise typer.Exit(1) from e
            if not result.tracks:
                console.print("[red]No tracks found.[/red]")
                raise typer.Exit(1)

            task = progress.add_task(
                f"[cyan]Downloading from {provider_name}...",
                total=len(result.tracks),
                completed=0,
            )

            async def _track_cb(job: DownloadJob) -> None:
                progress.update(task, advance=1)
                progress.print(f"[green]✓[/green] {job.track.title}")

            report = await manager.download(result, provider, _track_cb)

        table = Table(title="Download Report")
        table.add_column("Status", style="cyan")
        table.add_column("Count", style="magenta")
        table.add_row("Completed", str(report.completed))
        table.add_row("Failed", str(report.failed))
        table.add_row("Skipped", str(report.skipped))
        console.print(table)

        if report.errors:
            console.print("[red]Errors:[/red]")
            for err in report.errors:
                console.print(f"  - {err}")

        # Raised after the report is printed, so the counts stay visible. Without this a
        # run where every track failed is indistinguishable from a successful one to any
        # caller that checks the exit status.
        if report.failed:
            raise typer.Exit(1)

    asyncio.run(_download())


@app.command()
def set_folder(
    path: str = typer.Argument(None, help="Output directory path"),
) -> None:
    config = load_config()

    if path is None:
        console.print(f"Current output folder: [cyan]{config.output_dir}[/cyan]")
        return

    new_path = Path(path).expanduser().resolve()
    new_path.mkdir(parents=True, exist_ok=True)
    config.output_dir = new_path
    config.save()
    console.print(f"Output folder set to: [green]{new_path}[/green]")


@app.command()
def auth(
    token: str = typer.Option(
        None, "--token", help="Paste media-user-token directly (non-interactive)"
    ),
    youtube_browser: str = typer.Option(
        None,
        "--youtube-browser",
        help=(
            "Browser to read the YouTube session from, for videos only signed-in adults can see; "
            "'none' stops using one"
        ),
    ),
) -> None:
    """Save the Apple Music token, or choose the browser to read the YouTube session from."""
    if youtube_browser:
        if youtube_browser != "none" and youtube_browser not in SUPPORTED_BROWSERS:
            console.print(
                f"[red]djdl cannot read a YouTube session from {escape(youtube_browser)}. "
                f"Choose one of: {', '.join(sorted(SUPPORTED_BROWSERS))}, or none[/red]"
            )
            raise typer.Exit(1)
        config = load_config()
        config.youtube.cookies_from_browser = None if youtube_browser == "none" else youtube_browser
        config.save()
        if config.youtube.cookies_from_browser is None:
            console.print("[green]djdl downloads every YouTube video without a session.[/green]")
        else:
            console.print(
                "[green]Videos YouTube shows only to signed-in adults will be downloaded with "
                f"your {youtube_browser} session.[/green]\n"
                "yt-dlp warns that YouTube may suspend an account used with it. On macOS, run "
                "djdl from a terminal allowed to read other apps' data (System Settings, Privacy "
                "& Security), and click Allow, not Always Allow, if the Keychain asks."
            )

    if token:
        from dj_dl.auth import _save_cookies

        config = load_config()
        config.apple_music.cookies_path = _save_cookies(token)
        config.save()
        console.print("[green]Apple Music auth saved.[/green]")

    if youtube_browser or token:
        return

    success, message = authenticate_apple_music_interactive()
    if not success:
        console.print(f"[red]{message}[/red]")
        raise typer.Exit(1)


@app.command()
def update() -> None:
    repo_dir = Path.home() / ".djdl"

    if not (repo_dir / ".git").exists():
        console.print("[red]Error:[/red] Repository not found at ~/.djdl")
        raise typer.Exit(1)

    console.print("[cyan]Pulling latest changes...[/cyan]")
    result = subprocess.run(["git", "pull"], cwd=repo_dir, capture_output=True, text=True)
    if result.returncode != 0:
        console.print(f"[red]git pull failed:[/red] {result.stderr}")
        raise typer.Exit(1)
    console.print(result.stdout)

    console.print("[cyan]Upgrading djdl...[/cyan]")
    # uv leaves an installed package alone while it still satisfies the requirement. yt-dlp
    # and gamdl stop working when YouTube or Apple Music change their sites, so both are
    # upgraded explicitly.
    result = subprocess.run(
        ["uv", "tool", "install", "-e", ".", "--quiet"]
        + ["--upgrade-package", "yt-dlp", "--upgrade-package", "gamdl"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        console.print(f"[red]Upgrade failed:[/red] {result.stderr}")
        raise typer.Exit(1)
    console.print("[green]djdl updated successfully![/green]")


def main() -> None:
    args = sys.argv[1:]
    if args and not args[0].startswith("-") and args[0] not in KNOWN_COMMANDS:
        sys.argv.insert(1, "download")
    app()


if __name__ == "__main__":
    main()
