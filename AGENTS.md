# AGENTS.md

## Project Overview

djdl is a multi-platform DJ music downloader CLI tool. Users interact with it via the `djdl` terminal command. It downloads tracks and playlists from YouTube, Spotify, and Apple Music, outputting AAC M4A files with full metadata.

**User-facing command:** `djdl` (installed via `uv tool install`)
**Installation:** `curl -sL .../install.sh | bash`

## Architecture

### Tech Stack
- Python 3.12+
- uv (package manager)
- typer (CLI framework)
- rich (terminal UI)
- yt-dlp (YouTube downloading)
- gamdl (Apple Music downloading)
- mutagen (metadata embedding)
- httpx (HTTP client)

### Project Structure
```
dj_dl/
  __init__.py         # Version info
  cli.py              # Typer CLI commands
  config.py           # YAML config with dataclasses
  downloader.py       # DownloadManager with asyncio concurrency
  metadata.py         # M4A/MP3/FLAC metadata embedder
  auth.py             # Apple Music browser auth
  providers/
    __init__.py
    base.py           # BaseProvider ABC, Track/ProviderResult
    youtube.py        # YouTubeProvider (yt-dlp API)
    spotify.py        # SpotifyProvider (API/embed → YouTube)
    applemusic.py     # AppleMusicProvider (gamdl)
tests/
  fixtures/
    urls.csv          # Test URLs for all platforms
```

### Key Patterns

**Provider Pattern**: All providers extend `BaseProvider` with:
- `can_handle(url: str) -> bool` — URL detection
- `extract(url: str) -> ProviderResult` — Metadata extraction
- `download(track, output_dir) -> Path` — Audio download

**Config**: YAML at `~/.config/dj-dl/config.yaml` with dataclasses:
```python
@dataclass
class Config:
    output_dir: Path = ~/Music/DJ
    apple_music: AppleMusicConfig
    youtube: YouTubeConfig
```

**Flat Output**: Finished downloads land directly in `config.output_dir`, no subfolders. While a track downloads, its files sit in a hidden folder there (`.ytdlp-*` for YouTube and Spotify, `.gamdl-*` for Apple Music) that is removed when the download ends.

## Development Workflow

All development tasks are run through the Makefile.

### Running Tests
```bash
make test
```

### Lint/Format
```bash
make lint
make lint-fix
make format
```

### Type Check
```bash
make typecheck
```

### Full Quality Check
```bash
make check      # lint + format-check + typecheck
make validate   # lint-fix + format + typecheck + test
```

### Adding Dependencies
```bash
uv add <package>
```

## Testing

- Integration tests use real URLs (YouTube/Spotify public, Apple Music with auth)
- Apple Music tests skip if no auth configured
- Test fixtures in `tests/fixtures/urls.csv`

## Auth System

**YouTube**: No auth required, except for videos YouTube shows only to signed-in adults.
- User runs `djdl auth --youtube-browser <browser>`, naming a browser yt-dlp reads cookies
  from, which saves it in `youtube.cookies_from_browser`; `none` clears it
- When YouTube refuses a video for age, in `extract` or in `download`, `YouTubeProvider`
  reads that browser's youtube.com cookies, at most once per run, and retries just that
  video with them; the cookies stay in memory
- On macOS the terminal running djdl needs access to other apps' data, and Chromium browsers
  ask for the Keychain entry that decrypts their cookies

**Spotify**: No auth required. Spotify uses public embed pages as fallback. Its YouTube
matches download without a YouTube session.

**Apple Music**: Requires `media-user-token` cookie from browser.
- User runs `djdl auth`
- Interactive prompt guides cookie extraction
- Cookie saved to `~/.config/dj-dl/apple_music_cookies.txt`, readable only by its owner
- Token checked before overwriting existing auth
- A token Apple no longer accepts makes the download stop with `Run: djdl auth`

## Known Limitations

1. **Apple Music**: Requires active subscription + cookie export
2. **Spotify**: Audio sourced from YouTube (not native Spotify streams)
3. **Type Checker**: gamdl types may show errors in ty (external library)

## Extension Points

**Adding a new provider**:
1. Create `dj_dl/providers/<name>.py`
2. Extend `BaseProvider`
3. Implement `can_handle`, `extract`, `download`
4. Add tests in `tests/providers/test_<name>.py`
5. Register in `dj_dl/cli.py:get_provider()`

**Adding a new CLI command**:
1. Add `@app.command()` in `dj_dl/cli.py`
2. Add to `KNOWN_COMMANDS` set (this is required for URL auto-detection to work correctly)
3. Add tests if needed

## Dependencies with Versions

Runtime dependencies use `~=` (compatible release) in `pyproject.toml`, except yt-dlp:

- yt-dlp[default] >= 2026.10.26 — no upper bound, because YouTube changes break older
  yt-dlp releases; `djdl update` upgrades it on every run. The `default` extra installs
  `yt-dlp-ejs`, the scripts yt-dlp runs in a JavaScript runtime such as Deno to solve
  YouTube's challenges.
- gamdl ~= 3.9 — `djdl update` upgrades it within 3.x on every run, because changes to
  the Apple Music website break older releases. 4.x rewrote the API djdl calls.
- mutagen ~= 1.47.0
- pillow ~= 12.2.0
- structlog ~= 25.5.0
- httpx ~= 0.28.1
- typer ~= 0.25.1
- rich ~= 15.0.0
- pyyaml ~= 6.0.3
- spotipy ~= 2.26.0
- ytmusicapi ~= 1.12.0
- rapidfuzz ~= 3.13.0

## Installation & Distribution

**Primary install method (for users):**
```bash
curl -sL https://raw.githubusercontent.com/ftcister/djdl/main/install.sh | bash
```

This installs `djdl` via `uv tool install` (isolated environment). The binary is placed in `~/.local/bin` and `~/.local/bin` is added to PATH if missing.

**Files involved:**
- `install.sh` — One-liner installer script