import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
import typer
from typer.testing import CliRunner

from dj_dl.cli import KNOWN_COMMANDS, app, get_provider, main
from dj_dl.config import Config, YouTubeConfig, load_config
from dj_dl.downloader import DownloadReport
from dj_dl.providers.base import ProviderError, ProviderResult, Track

runner = CliRunner()

URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@contextmanager
def _stub_download(config, report, tracks=None, *, extract_error: ProviderError | None = None):
    provider = MagicMock()
    provider.name = "youtube"
    provider.extract = AsyncMock(
        return_value=ProviderResult(
            tracks=[Track(title="Song", artist="Artist")] if tracks is None else tracks,
            source="youtube",
        ),
        side_effect=extract_error,
    )
    manager = MagicMock()
    manager.download = AsyncMock(return_value=report)
    with (
        patch("dj_dl.cli.load_config", return_value=config),
        patch("dj_dl.cli.get_provider", return_value=provider),
        patch("dj_dl.cli.DownloadManager", return_value=manager) as manager_cls,
    ):
        yield manager_cls


def test_download_exits_nonzero_when_a_track_fails(tmp_path):
    report = DownloadReport(total=1, failed=1, errors=["HTTP Error 403: Forbidden"])
    with _stub_download(Config(output_dir=tmp_path), report):
        result = runner.invoke(app, ["download", URL])
    assert result.exit_code == 1
    # The report stays visible even though the command now signals failure.
    assert "403" in result.output


def test_download_exits_zero_when_all_tracks_complete(tmp_path):
    with _stub_download(Config(output_dir=tmp_path), DownloadReport(total=1, completed=1)):
        result = runner.invoke(app, ["download", URL])
    assert result.exit_code == 0


def test_download_exits_zero_when_a_track_is_skipped(tmp_path):
    # A track already on disk is not a failure, so the exit status must stay clean.
    with _stub_download(Config(output_dir=tmp_path), DownloadReport(total=1, skipped=1)):
        result = runner.invoke(app, ["download", URL])
    assert result.exit_code == 0


def test_download_shows_the_provider_error_and_exits_nonzero(tmp_path):
    error = ProviderError("Apple Music rejected the saved token (HTTP 403). Run: djdl auth")
    with _stub_download(Config(output_dir=tmp_path), DownloadReport(), extract_error=error):
        result = runner.invoke(app, ["download", URL])
    assert result.exit_code == 1
    assert "Apple Music rejected the saved token (HTTP 403). Run: djdl auth" in result.output


def test_download_exits_nonzero_when_no_tracks_found(tmp_path):
    with _stub_download(Config(output_dir=tmp_path), DownloadReport(), tracks=[]):
        result = runner.invoke(app, ["download", URL])
    assert result.exit_code == 1
    assert "No tracks found" in result.output


def test_output_dir_option_overrides_the_configured_folder(tmp_path):
    configured = tmp_path / "configured"
    requested = tmp_path / "requested"
    config = Config(output_dir=configured)
    with _stub_download(config, DownloadReport(total=1, completed=1)) as manager_cls:
        result = runner.invoke(app, ["download", URL, "--output-dir", str(requested)])

    assert result.exit_code == 0
    # The manager is built from the overridden config, so the audio files land here.
    assert manager_cls.call_args.args[0].output_dir == requested.resolve()
    assert requested.is_dir()


def test_output_dir_option_is_not_written_back_to_config(tmp_path):
    config = Config(output_dir=tmp_path / "configured")
    with (
        _stub_download(config, DownloadReport(total=1, completed=1)),
        patch.object(Config, "save") as save,
    ):
        result = runner.invoke(app, ["download", URL, "--output-dir", str(tmp_path / "requested")])

    assert result.exit_code == 0
    save.assert_not_called()


def test_update_upgrades_yt_dlp_and_gamdl_when_reinstalling(tmp_path):
    (tmp_path / ".djdl" / ".git").mkdir(parents=True)
    ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    with (
        patch.object(Path, "home", return_value=tmp_path),
        patch("dj_dl.cli.subprocess.run", return_value=ok) as run,
    ):
        result = runner.invoke(app, ["update"])

    assert result.exit_code == 0
    # The last call reinstalls djdl from the pulled clone.
    reinstall = run.call_args_list[-1].args[0]
    assert reinstall[:3] == ["uv", "tool", "install"]
    upgraded = [reinstall[i + 1] for i, arg in enumerate(reinstall) if arg == "--upgrade-package"]
    assert sorted(upgraded) == ["gamdl", "yt-dlp"]


class TestCommands:
    def test_known_commands_are_the_registered_commands(self) -> None:
        """`KNOWN_COMMANDS`, the names `main` does not take for a URL, are the app's commands."""
        # ACT
        command = typer.main.get_command(app)

        # ASSERT
        assert isinstance(command, click.Group)
        assert set(command.commands) == KNOWN_COMMANDS

    def test_analyze_is_taken_as_a_url_and_rejected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """`djdl analyze` runs as `djdl download analyze`, and `analyze` matches no platform."""
        # ARRANGE
        monkeypatch.setattr(sys, "argv", ["djdl", "analyze"])
        # Keeps the real config file from being read or created.
        monkeypatch.setattr("dj_dl.cli.load_config", lambda: Config(output_dir=tmp_path))

        # ACT
        with pytest.raises(SystemExit) as exit_info:
            main()

        # ASSERT
        assert exit_info.value.code == 1
        assert "Could not detect platform" in capsys.readouterr().out


class TestAuthYouTubeBrowser:
    @pytest.fixture
    def config_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """The file `load_config` and `Config.save` use, in place of the one in the home folder."""
        path = tmp_path / "config.yaml"
        monkeypatch.setattr("dj_dl.config.DEFAULT_CONFIG_PATH", path)
        return path

    def test_browser_is_saved_with_the_risk_stated(self, config_file: Path) -> None:
        """`djdl auth --youtube-browser chrome` saves chrome and states that YouTube may suspend
        an account used with yt-dlp.
        """
        # ACT
        result = runner.invoke(app, ["auth", "--youtube-browser", "chrome"])

        # ASSERT
        assert result.exit_code == 0
        assert load_config(config_file).youtube.cookies_from_browser == "chrome"
        assert "suspend" in result.output

    def test_browser_yt_dlp_cannot_read_is_rejected(self, config_file: Path) -> None:
        """A browser yt-dlp cannot read is refused, naming those it can read, and is not saved."""
        # ACT
        result = runner.invoke(app, ["auth", "--youtube-browser", "netscape"])

        # ASSERT
        assert result.exit_code == 1
        assert "chrome" in result.output
        assert load_config(config_file).youtube.cookies_from_browser is None

    def test_none_stops_using_a_session(self, config_file: Path) -> None:
        """`djdl auth --youtube-browser none` leaves no browser chosen, and says so."""
        # ARRANGE
        runner.invoke(app, ["auth", "--youtube-browser", "chrome"])

        # ACT
        result = runner.invoke(app, ["auth", "--youtube-browser", "none"])

        # ASSERT
        assert result.exit_code == 0
        assert load_config(config_file).youtube.cookies_from_browser is None
        assert "without a session" in result.output

    def test_token_given_with_the_browser_is_saved_too(
        self, config_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An Apple Music token given in the same command as the browser is saved as well."""
        # ARRANGE
        # The token file is written under the home folder.
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        # ACT
        result = runner.invoke(
            app, ["auth", "--youtube-browser", "chrome", "--token", "fictional-token"]
        )

        # ASSERT
        assert result.exit_code == 0
        config = load_config(config_file)
        assert config.youtube.cookies_from_browser == "chrome"
        assert config.apple_music.cookies_path is not None
        assert "fictional-token" in Path(config.apple_music.cookies_path).read_text()

    def test_youtube_provider_reads_the_browser_in_the_config(self) -> None:
        """The YouTube provider djdl builds reads the session from the browser the config names."""
        # ARRANGE
        config = Config(youtube=YouTubeConfig(cookies_from_browser="chrome"))

        # ACT
        provider = get_provider("youtube", config)

        # ASSERT
        assert provider.cookies_from_browser == "chrome"
