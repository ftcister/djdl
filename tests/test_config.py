from pathlib import Path

import pytest
import yaml

from dj_dl.config import AppleMusicConfig, Config, SpotifyConfig, YouTubeConfig, load_config


def test_load_config_defaults():
    config = Config()
    assert config.output_dir == Path.home() / "Music" / "DJ"
    assert config.concurrent_downloads == 3


def test_load_config_from_yaml(tmp_path):
    yaml_content = (
        'output_dir: /custom/path\nspotify:\n  client_id: "abc123"\n  client_secret: "secret456"\n'
    )
    temp_file = tmp_path / "config.yaml"
    temp_file.write_text(yaml_content)

    config = load_config(temp_file)
    assert config.output_dir == Path("/custom/path")
    assert config.spotify.client_id == "abc123"


class TestConfigWithUnknownKeys:
    def test_unknown_keys_are_ignored_and_named_in_one_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A key that is not a field, at top level or in a section, is dropped and named."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            "output_dir: /custom/path\n"
            "ouput_dir: /typo\n"
            "spotify:\n"
            "  client_id: abc123\n"
            "  region: cl\n"
        )

        # ACT
        config = load_config(config_file)

        # ASSERT
        assert config.output_dir == Path("/custom/path")
        assert config.spotify.client_id == "abc123"
        [record] = caplog.records
        assert record.name == "dj_dl.config"
        assert record.levelname == "WARNING"
        assert "ouput_dir" in record.getMessage()
        assert "spotify.region" in record.getMessage()

    def test_key_that_is_not_text_is_ignored_and_named(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A key YAML reads as a number, at top level or in a section, is dropped and named."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"
        config_file.write_text("output_dir: /custom/path\n2024: x\nspotify:\n  1: x\n")

        # ACT
        config = load_config(config_file)

        # ASSERT
        assert config.output_dir == Path("/custom/path")
        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert "2024" in record.getMessage()
        assert "spotify.1" in record.getMessage()

    def test_unknown_key_in_the_youtube_section_is_ignored_and_named(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A key that is not a field of the `youtube` section is dropped and named."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"
        config_file.write_text("youtube:\n  cookies_from_browser: chrome\n  browser: brave\n")

        # ACT
        config = load_config(config_file)

        # ASSERT
        assert config.youtube.cookies_from_browser == "chrome"
        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert "youtube.browser" in record.getMessage()

    def test_section_with_nothing_under_it_loads_as_defaults(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A section key with no value loads as that section's defaults, without a warning."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"
        config_file.write_text("output_dir: /custom/path\nspotify:\napple_music:\nyoutube:\n")

        # ACT
        config = load_config(config_file)

        # ASSERT
        assert config.spotify == SpotifyConfig()
        assert config.apple_music == AppleMusicConfig()
        assert config.youtube == YouTubeConfig()
        assert caplog.records == []


class TestConfigWrittenByEarlierVersions:
    def test_retired_key_loads_without_a_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A file holding `auto_analyze`, which earlier versions wrote, loads without a warning."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"
        config_file.write_text("output_dir: /custom/path\nauto_analyze: true\n")

        # ACT
        config = load_config(config_file)

        # ASSERT
        assert config.output_dir == Path("/custom/path")
        assert caplog.records == []

    def test_file_written_by_an_earlier_version_loads_without_a_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A file holding every key earlier versions wrote loads without a warning."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            "output_dir: /custom/path\n"
            "audio_format: m4a\n"
            "audio_quality: 0\n"
            "organize_by: artist\n"
            "concurrent_downloads: 3\n"
            "auto_analyze: true\n"
            "spotify:\n"
            "  client_id: null\n"
            "  client_secret: null\n"
            "apple_music:\n"
            "  cookies_path: null\n"
        )

        # ACT
        config = load_config(config_file)

        # ASSERT
        assert config.output_dir == Path("/custom/path")
        assert config.concurrent_downloads == 3
        assert caplog.records == []

    def test_saved_file_holds_only_the_fields_config_has(self, tmp_path: Path) -> None:
        """`Config.save` writes the fields of `Config` and no other key."""
        # ARRANGE
        saved_path = tmp_path / "config.yaml"

        # ACT
        Config().save(saved_path)

        # ASSERT
        assert set(yaml.safe_load(saved_path.read_text())) == {
            "output_dir",
            "concurrent_downloads",
            "spotify",
            "apple_music",
            "youtube",
        }


class TestYouTubeBrowser:
    def test_browser_is_kept_through_a_save_and_a_load(self, tmp_path: Path) -> None:
        """The browser chosen for the YouTube session is written to the file and read back."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"

        # ACT
        Config(youtube=YouTubeConfig(cookies_from_browser="chrome")).save(config_file)
        config = load_config(config_file)

        # ASSERT
        assert config.youtube.cookies_from_browser == "chrome"

    def test_no_browser_is_chosen_by_default(self, tmp_path: Path) -> None:
        """A config file written without the `youtube` section loads with no browser chosen."""
        # ARRANGE
        config_file = tmp_path / "config.yaml"
        config_file.write_text("output_dir: /custom/path\n")

        # ACT
        config = load_config(config_file)

        # ASSERT
        assert config.youtube.cookies_from_browser is None
