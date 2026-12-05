# djdl

Multi-platform DJ music downloader for YouTube, Spotify, and Apple Music. Downloads tracks and playlists at maximum Rekordbox-compatible quality (AAC M4A) with full metadata.

## Features

- **YouTube** — Download single tracks or playlists
- **Spotify** — Extract metadata via API or embed fallback, match audio on YouTube
- **Apple Music** — Direct AAC 256kbps download with subscription auth
- **Flat output** — All files land directly in your configured folder
- **Metadata embedding** — Title, artist, album, artwork, genre via mutagen

## Installation

### Prerequisites

You need these installed **before** running the installer:

**1. Python 3.12+**

```bash
# macOS (usually pre-installed, or install via Homebrew)
brew install python

# Check version
python3 --version
```

**2. uv (Python package manager)**

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

**3. ffmpeg (audio conversion)**

```bash
# macOS
brew install ffmpeg

# Ubuntu/Debian
sudo apt-get install ffmpeg
```

**4. deno (optional — for best YouTube audio quality)**

```bash
# macOS
brew install deno
```

Deno enables yt-dlp to decode YouTube's highest quality audio streams. Without it, downloads still work but may use lower quality fallback formats.

### Install djdl

```bash
curl -sL https://raw.githubusercontent.com/ftcister/djdl/main/install.sh | bash
```

**What it installs:**
- Clones repo to `~/.djdl/`
- Installs `djdl` via `uv tool install` (isolated environment, no global pollution)
- Installs Deno (if missing) for best YouTube audio quality
- Ensures `~/.local/bin` is on your PATH

Then restart your terminal or run `source ~/.zshrc`.

## Usage

### 1. Install (one time)

```bash
curl -sL https://raw.githubusercontent.com/ftcister/djdl/main/install.sh | bash
```

Restart your terminal or run `source ~/.zshrc`.

### 2. First time setup

```bash
# Tell djdl where to save your music
djdl set-folder ~/Music/DJ

# Authenticate Apple Music (only if you want Apple Music downloads)
djdl auth

# Choose the browser whose YouTube session downloads age-restricted videos (optional)
djdl auth --youtube-browser chrome
```

**Apple Music auth** shows step-by-step instructions to copy your `media-user-token` cookie from the browser. Paste it and done. The token expires: when a download stops with `Apple Music rejected the saved token`, run `djdl auth` again.

**YouTube session**: see [Age-restricted YouTube videos](#age-restricted-youtube-videos).

### 3. Download music (daily usage)

Paste any URL:

```bash
# YouTube
djdl https://www.youtube.com/watch?v=xxx

# Spotify (finds audio on YouTube, embeds Spotify metadata)
djdl https://open.spotify.com/track/xxx

# Apple Music (requires subscription + auth)
djdl https://music.apple.com/cl/song/xxx

# YouTube playlist
djdl https://youtube.com/playlist?list=xxx
```

**What happens:**
- Downloads AAC M4A at best available quality
- Embeds metadata (title, artist, album, artwork, genre)
- All files land **flat** in your configured folder (no subfolders)

### 4. After downloading

```bash
open ~/Music/DJ
```

You will see:
```
Bass Rider - Sidney Charles.m4a
Knock2 - dashstar＊ (VIP).m4a
```

### 5. Update

```bash
djdl update                 # Pull latest changes and upgrade
```

### 6. Other commands

```bash
djdl --help                 # Show all available commands
```

### Authentication

| Platform | Required | Command |
|----------|----------|---------|
| YouTube | Only for age-restricted videos | `djdl auth --youtube-browser <browser>` |
| Spotify | No | Optional API keys for better metadata |
| Apple Music | Yes | `djdl auth` |

### Apple Music Auth

```bash
$ djdl auth
============================================================
  Apple Music Authentication
============================================================

To download from Apple Music, you need to provide your
media-user-token cookie.

Steps:
  1. Open Chrome and go to: https://music.apple.com
  2. Make sure you are logged in to your Apple Music account
  3. Press F12 (or right-click → Inspect)
  4. Go to: Application → Cookies → https://music.apple.com
  5. Find the row named: media-user-token
  6. Right-click on the value → Copy value

============================================================

Paste your media-user-token here: [paste-token]
```

### Age-restricted YouTube videos

YouTube shows some videos only to signed-in adults. Without a session, such a video fails with `YouTube shows this video only to signed-in adults`, whether it is a playlist track or a link to one video. To download them, choose the browser where you are signed in to YouTube:

```bash
djdl auth --youtube-browser chrome
```

It accepts the browsers yt-dlp reads: brave, chrome, chromium, edge, firefox, opera, safari, vivaldi and whale. To stop using the session, run `djdl auth --youtube-browser none`.

- djdl reads the browser only when YouTube refuses a video for age, at most once per run, and retries just that video with the session. Every other video downloads without your account.
- Of the cookies the browser holds, djdl keeps only youtube.com's, in memory, and never saves them. To read Firefox or a Chromium browser, yt-dlp copies its cookie database to a temporary folder that it then deletes; Safari's cookie file is read where it is.
- Spotify tracks are not retried: their YouTube matches always download without a session.
- yt-dlp warns that YouTube may suspend, for a while or for good, an account used with it.
- On macOS, the browser's data is protected: run djdl from a terminal allowed to read other apps' data (System Settings → Privacy & Security). For Chrome, Brave and other Chromium browsers, macOS asks for the Keychain entry that decrypts the cookies: click **Allow**, not **Always Allow**, which would let any program read it without asking.
- If a track fails with `YouTube still refuses this video`, sign in to YouTube in that browser with an adult account.

### Command Reference

```
djdl <url>              # Download track/playlist (auto-detect platform)
djdl set-folder [path]  # Set output directory
djdl auth               # Authenticate Apple Music
djdl auth --youtube-browser <browser>  # Use a browser's YouTube session for age-restricted videos
djdl update             # Update djdl to latest version
djdl --help             # Show help
```

## Development

All development tasks are run through the Makefile:

```bash
cd ~/.djdl

# Install the tool locally
make install

# Run tests
make test

# Lint
make lint

# Auto-fix lint issues
make lint-fix

# Format
make format

# Type check
make typecheck

# Run all quality checks (lint + format-check + typecheck)
make check

# Full validation (lint-fix + format + typecheck + test)
make validate

# Clean test artifacts
make clean
```

### Makefile targets

```
make install        # Install djdl via uv tool install
make uninstall      # Remove djdl tool
make test           # Run all tests
make test-q         # Run tests quietly
make lint           # Run ruff linter
make lint-fix       # Auto-fix ruff issues
make format         # Run ruff formatter
make format-check   # Check formatting without modifying
make typecheck      # Run type checker
make check          # lint + format-check + typecheck
make validate       # lint-fix + format + typecheck + test
make clean          # Remove test artifacts and pycache
make test-auth      # Run auth tests only
make test-integration   # Run integration tests only
```

## Architecture

```
dj_dl/
  cli.py              # Typer CLI entry point
  config.py           # YAML configuration
  downloader.py       # Download manager with concurrency
  metadata.py         # Mutagen metadata embedder
  auth.py             # Apple Music authentication
  providers/
    base.py           # BaseProvider ABC
    youtube.py        # YouTube provider (yt-dlp)
    spotify.py        # Spotify provider (metadata → YouTube)
    applemusic.py     # Apple Music provider (gamdl)
```

## Update

```bash
djdl update
```

## Uninstall

```bash
cd ~/.djdl
make uninstall
```

To fully remove everything including the repo:
```bash
make uninstall
rm -rf ~/.djdl
# Remove the export PATH line from ~/.zshrc if added
```

## License

MIT
