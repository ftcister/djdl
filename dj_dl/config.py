"""Configuration system for dj-dl."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "dj-dl" / "config.yaml"


@dataclass
class SpotifyConfig:
    """Spotify API credentials."""

    client_id: str | None = None
    client_secret: str | None = None


@dataclass
class AppleMusicConfig:
    """Apple Music configuration."""

    cookies_path: str | None = None


@dataclass
class YouTubeConfig:
    """YouTube configuration.

    `cookies_from_browser` names the browser, as yt-dlp names it, whose YouTube session djdl uses
    for a video YouTube shows only to signed-in adults. None downloads every video without one.
    """

    cookies_from_browser: str | None = None


@dataclass
class Config:
    """Main configuration for dj-dl."""

    output_dir: Path = field(default_factory=lambda: Path.home() / "Music" / "DJ")
    concurrent_downloads: int = 3
    spotify: SpotifyConfig = field(default_factory=SpotifyConfig)
    apple_music: AppleMusicConfig = field(default_factory=AppleMusicConfig)
    youtube: YouTubeConfig = field(default_factory=YouTubeConfig)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Config:
        """Create Config from the mapping a config file holds.

        A key that is not a field of `Config` or of its section is left out. All such keys but
        those in `_RETIRED_KEYS` are named in one warning, a section's as `section.key`. A
        section that is missing or holds nothing loads as its defaults.
        """
        unknown: list[str] = []

        def known(
            values: dict[str, Any] | None,
            *,
            of: type[Config] | type[SpotifyConfig] | type[AppleMusicConfig] | type[YouTubeConfig],
            prefix: str = "",
        ) -> dict[str, Any]:
            """The entries of `values` that are fields of `of`.

            Records every other key in `unknown`, prefixed with `prefix`, unless the prefixed
            key is in `_RETIRED_KEYS`.
            """
            names = {f.name for f in fields(of)}
            values = values or {}
            unknown.extend(
                f"{prefix}{key}"
                for key in values
                if key not in names and f"{prefix}{key}" not in _RETIRED_KEYS
            )
            return {key: value for key, value in values.items() if key in names}

        data = known(data, of=cls)
        spotify = SpotifyConfig(
            **known(data.pop("spotify", None), of=SpotifyConfig, prefix="spotify.")
        )
        apple_music = AppleMusicConfig(
            **known(data.pop("apple_music", None), of=AppleMusicConfig, prefix="apple_music.")
        )
        youtube = YouTubeConfig(
            **known(data.pop("youtube", None), of=YouTubeConfig, prefix="youtube.")
        )
        if unknown:
            logger.warning(
                "Ignoring unknown keys in the config file: %s", ", ".join(sorted(unknown))
            )

        if "output_dir" in data:
            data["output_dir"] = Path(data["output_dir"]).expanduser()

        return cls(**data, spotify=spotify, apple_music=apple_music, youtube=youtube)

    def to_dict(self) -> dict[str, Any]:
        """Convert Config to dictionary."""
        return {
            "output_dir": str(self.output_dir),
            "concurrent_downloads": self.concurrent_downloads,
            "spotify": {
                "client_id": self.spotify.client_id,
                "client_secret": self.spotify.client_secret,
            },
            "apple_music": {
                "cookies_path": self.apple_music.cookies_path,
            },
            "youtube": {
                "cookies_from_browser": self.youtube.cookies_from_browser,
            },
        }

    def save(self, path: Path | None = None) -> None:
        """Save config to YAML file."""
        save_path = path or DEFAULT_CONFIG_PATH
        save_path.parent.mkdir(parents=True, exist_ok=True)
        with open(save_path, "w") as f:
            yaml.dump(self.to_dict(), f, default_flow_style=False)


def load_config(path: str | Path | None = None) -> Config:
    """Load configuration from YAML file."""
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH

    if not config_path.exists():
        config = Config()
        config.save(config_path)
        return config

    with open(config_path) as f:
        data = yaml.safe_load(f) or {}

    return Config.from_dict(data)


# Keys that config files written by earlier versions hold. `Config.from_dict` drops them without
# naming them in its warning, since djdl wrote them and the user has nothing to fix.
_RETIRED_KEYS: frozenset[str] = frozenset(
    {"audio_format", "audio_quality", "auto_analyze", "organize_by"}
)
