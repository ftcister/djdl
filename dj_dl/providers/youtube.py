"""YouTube provider using yt-dlp Python API."""

from __future__ import annotations

import asyncio
import io
import logging
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar

from dj_dl.providers.base import (
    BaseProvider,
    ProviderError,
    ProviderResult,
    Track,
    filename_stem,
)

logger = logging.getLogger(__name__)

logging.getLogger("yt_dlp").setLevel(logging.ERROR)

# yt-dlp can convert straight into the name its template gives, so a conversion cut short can
# look like a finished file. Each download runs in a folder of its own named with this prefix,
# and only a finished file leaves it.
_DOWNLOAD_FOLDER_PREFIX = ".ytdlp-"


class YouTubeProvider(BaseProvider):
    name = "youtube"

    def __init__(self, *, cookies_from_browser: str | None = None) -> None:
        """`cookies_from_browser` names the browser, as yt-dlp names it, whose YouTube session
        downloads the videos YouTube shows only to signed-in adults. None downloads every video
        without a session.
        """
        self.cookies_from_browser = cookies_from_browser
        # The read of the browser, started by the first video that needs the session.
        self._session: asyncio.Task[str] | None = None

    def can_handle(self, url: str) -> bool:
        return any(
            pattern in url
            for pattern in (
                "youtube.com/watch",
                "youtu.be/",
                "youtube.com/playlist",
                "music.youtube.com",
            )
        )

    async def extract(self, url: str) -> ProviderResult:
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            # Flat extraction walks the playlist's continuation pages in one pass
            # instead of fully resolving every video; full extraction of large
            # playlists is slow and gets silently truncated at 100 entries when
            # a continuation request fails.
            "extract_flat": "in_playlist",
            "extractor_retries": 3,
            "ignoreerrors": True,
            "skip_download": True,
        }

        def _extract(options: dict[str, Any]) -> dict[str, Any] | None:
            log = _YtDlpLogger()
            with yt_dlp.YoutubeDL({**options, "logger": log}) as ydl:
                info = ydl.extract_info(url, download=False)
            # ignoreerrors hands the refusal for age to the logger instead of raising it. Raised
            # here, it is retried with the session as a download's refusal is.
            if info is None and log.age_refusal is not None:
                raise yt_dlp.utils.DownloadError(log.age_refusal)
            return info

        info = await self._run_retrying_age_restriction(run=_extract, options=ydl_opts)

        # ignoreerrors reports a URL that cannot be extracted at all — deleted, private or
        # region-blocked — by returning None rather than by raising.
        if info is None:
            logger.warning("No metadata extracted for %s", url)
            return ProviderResult(tracks=[], source="youtube")

        if info.get("_type") == "playlist":
            tracks = []
            for idx, entry in enumerate(info.get("entries", []), 1):
                if entry:
                    if not entry.get("title"):
                        logger.warning(
                            "Skipping playlist entry %d without a title for %s", idx, url
                        )
                        continue
                    tracks.append(self._entry_to_track(entry, idx))
            expected = info.get("playlist_count") or 0
            if expected and len(tracks) < expected:
                logger.warning(
                    "Playlist extraction incomplete: got %d of %d tracks for %s",
                    len(tracks),
                    expected,
                    url,
                )
            return ProviderResult(
                tracks=tracks,
                playlist_name=info.get("title", "Unknown Playlist"),
                source="youtube",
            )

        return ProviderResult(
            tracks=[self._entry_to_track(info, 1)],
            source="youtube",
        )

    def _entry_to_track(self, entry: dict[str, Any], index: int) -> Track:
        title = entry.get("title", "")
        artist = entry.get("artist", "")

        if not artist and " - " in title:
            parts = title.split(" - ", 1)
            artist = parts[0].strip()
            title = parts[1].strip()

        cover_url = entry.get("thumbnail", "")
        thumbnails = entry.get("thumbnails", [])
        if thumbnails and isinstance(thumbnails, list):
            cover_url = thumbnails[-1].get("url", cover_url)

        # Label-distributed tracks are published on YouTube's auto-generated
        # "<Artist> - Topic" channels.
        channel = (entry.get("uploader") or entry.get("channel") or "").removesuffix(" - Topic")

        return Track(
            title=title,
            artist=artist or channel or "Unknown Artist",
            album=entry.get("album", ""),
            source_url=entry.get("webpage_url", entry.get("url", "")),
            download_url=entry.get("webpage_url", entry.get("url", "")),
            duration_ms=(entry.get("duration") or 0) * 1000,
            track_number=index,
            cover_url=cover_url,
            genre=entry.get("genre", ""),
            year=entry.get("release_year") or 0,
            isrc=entry.get("isrc", ""),
        )

    def _backfill_track(self, track: Track, info: dict[str, Any]) -> None:
        """Fill metadata that flat playlist entries lack, using the full video info."""
        if info.get("artist") and track.artist in ("", "Unknown Artist"):
            track.artist = info["artist"]
        if not track.album:
            track.album = info.get("album", "")
        if not track.genre:
            track.genre = info.get("genre", "")
        if not track.year:
            track.year = info.get("release_year") or 0
        if not track.isrc:
            track.isrc = info.get("isrc", "")
        if not track.duration_ms:
            track.duration_ms = (info.get("duration") or 0) * 1000
        if not track.cover_url:
            thumbnails = info.get("thumbnails")
            if thumbnails and isinstance(thumbnails, list):
                track.cover_url = thumbnails[-1].get("url", "")
            else:
                track.cover_url = info.get("thumbnail", "")

    async def download(
        self,
        track: Track,
        output_dir: Path,
        progress_callback: Callable | None = None,
    ) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        base_name = filename_stem(track)
        # The folder sits inside output_dir so the finished file reaches its final name by a
        # rename, which is atomic and works only within one filesystem.
        download_dir = Path(tempfile.mkdtemp(prefix=_DOWNLOAD_FOLDER_PREFIX, dir=output_dir))

        ydl_opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": str(download_dir / f"{base_name}.%(ext)s"),
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "m4a",
                    "preferredquality": "256",
                }
            ],
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "logger": _YtDlpLogger(),
        }

        loop = asyncio.get_running_loop()

        if progress_callback:

            def _hook(info_dict: dict[str, Any]) -> None:
                if info_dict.get("status") == "downloading":
                    total = info_dict.get("total_bytes") or info_dict.get("total_bytes_estimate", 0)
                    downloaded = info_dict.get("downloaded_bytes", 0)
                    if total > 0:
                        pct = downloaded / total
                        asyncio.run_coroutine_threadsafe(
                            progress_callback(track, pct),
                            loop,
                        )
                elif info_dict.get("status") == "finished":
                    asyncio.run_coroutine_threadsafe(
                        progress_callback(track, 1.0),
                        loop,
                    )

            ydl_opts["progress_hooks"] = [_hook]

        stopped_waiting = threading.Event()

        def _download(options: dict[str, Any]) -> dict[str, Any] | None:
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    return ydl.extract_info(track.download_url, download=True)
            finally:
                # yt-dlp keeps running after `download` stops waiting for it, as on Ctrl-C, and
                # can recreate the folder. `download` sets the event before removing the folder,
                # so whichever of the two finishes last removes it. What yt-dlp wrote is not
                # moved: untagged under its final name, the file would be skipped by later runs.
                if stopped_waiting.is_set():
                    shutil.rmtree(download_dir, ignore_errors=True)

        try:
            info = await self._run_retrying_age_restriction(run=_download, options=ydl_opts)
            if info:
                self._backfill_track(track, info)

            audio_file: Path | None = download_dir / f"{base_name}.m4a"
            if not audio_file.exists():
                # yt-dlp does not always write the name the template spells; the folder holds
                # only this download.
                audio_file = next(download_dir.glob("*.m4a"), None)
            if audio_file is None:
                logger.error(
                    "Downloaded file not found in %s for track: %s", output_dir, track.title
                )
                raise FileNotFoundError(f"Downloaded file not found in {output_dir}")

            return audio_file.replace(output_dir / f"{base_name}.m4a")
        finally:
            stopped_waiting.set()
            shutil.rmtree(download_dir, ignore_errors=True)

    async def _run_retrying_age_restriction(
        self,
        *,
        run: Callable[[dict[str, Any]], dict[str, Any] | None],
        options: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Call `run` with `options` in a thread, and again with the browser's YouTube session if
        YouTube refuses the video for age.

        The refusal raises `ProviderError` when no browser is chosen, when the browser cannot be
        read, or when YouTube refuses the session too. Any other failure is raised as it comes,
        so the account is used only for the videos that need it.
        """
        browser = self.cookies_from_browser
        try:
            return await asyncio.to_thread(run, options)
        except yt_dlp.utils.DownloadError as e:
            if not _is_age_restricted(str(e)):
                raise
            if browser is None:
                raise ProviderError(
                    "YouTube shows this video only to signed-in adults. For YouTube links, djdl "
                    "can use your browser's YouTube session: run djdl auth --youtube-browser "
                    "BROWSER"
                ) from e

        # Reading the browser can make macOS ask for its Keychain entry, so every video that
        # needs the session waits for one read, and a read that failed is not repeated.
        if self._session is None:
            self._session = asyncio.create_task(asyncio.to_thread(_read_youtube_session, browser))
        session = await self._session

        try:
            # yt-dlp reads a cookie stream from where it stands and writes its cookies back into
            # it when it closes, so each run gets a stream of its own.
            return await asyncio.to_thread(run, {**options, "cookiefile": io.StringIO(session)})
        except yt_dlp.utils.DownloadError as e:
            if not _is_age_restricted(str(e)):
                raise
            raise ProviderError(
                f"YouTube still refuses this video with the {browser} session: sign in to "
                f"YouTube in {browser} with an adult account, and click Allow if macOS asks for "
                "the Keychain."
            ) from e


class _YtDlpLogger:
    """Takes the messages of a `quiet` yt-dlp run in place of its own output.

    An error reaches stderr as yt-dlp would write it, unless it is YouTube's refusal for age,
    which djdl retries or reports itself; `age_refusal` keeps the last such refusal.
    """

    def __init__(self) -> None:
        self.age_refusal: str | None = None

    def debug(self, msg: str) -> None:
        """Drops `msg`, a line yt-dlp writes to the screen, which a `quiet` run does not show."""

    def warning(self, msg: str) -> None:
        """Drops `msg`, a warning, which a run with `no_warnings` does not show."""

    def error(self, msg: str) -> None:
        """Keeps `msg` as `age_refusal` if it is the refusal for age, and writes it otherwise."""
        if _is_age_restricted(msg):
            self.age_refusal = msg
        else:
            print(msg, file=sys.stderr)


def _is_age_restricted(message: str) -> bool:
    """Whether `message`, an error of yt-dlp, is YouTube refusing a video until the session shows
    it belongs to an adult.

    yt-dlp's error carries the reason YouTube gave, in English: yt-dlp asks YouTube for English
    unless its `lang` extractor argument says otherwise.
    """
    return "confirm your age" in message


def _read_youtube_session(browser: str) -> str:
    """The youtube.com cookies `browser` holds, as the text of a Netscape cookie file.

    yt-dlp reads every cookie the browser holds; only YouTube's are kept. Raises `ProviderError`
    when yt-dlp cannot read the browser.
    """
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "cookiesfrombrowser": (browser,),
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            cookies = [
                cookie
                for cookie in ydl.cookiejar
                if cookie.domain == "youtube.com" or cookie.domain.endswith(".youtube.com")
            ]
    except yt_dlp.utils.YoutubeDLError as e:
        raise ProviderError(
            f"Could not read the YouTube session from {browser}. On macOS, run djdl from a "
            "terminal allowed to read other apps' data (System Settings, Privacy & Security)."
        ) from e

    session = YoutubeDLCookieJar()
    for cookie in cookies:
        session.set_cookie(cookie)
    text = io.StringIO()
    session.save(text)
    return text.getvalue()
