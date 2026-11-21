"""YouTube provider using yt-dlp Python API."""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yt_dlp

from dj_dl.providers.base import BaseProvider, ProviderResult, Track, filename_stem

logger = logging.getLogger(__name__)

logging.getLogger("yt_dlp").setLevel(logging.ERROR)

# yt-dlp can convert straight into the name its template gives, so a conversion cut short can
# look like a finished file. Each download runs in a folder of its own named with this prefix,
# and only a finished file leaves it.
_DOWNLOAD_FOLDER_PREFIX = ".ytdlp-"


class YouTubeProvider(BaseProvider):
    name = "youtube"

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
        ydl_opts = {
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

        def _extract() -> dict[str, Any] | None:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)

        info = await asyncio.to_thread(_extract)

        # ignoreerrors reports a URL that cannot be extracted at all — deleted, private or
        # region-blocked — by returning None rather than by raising.
        if info is None:
            logger.warning("No metadata extracted for %s", url)
            return ProviderResult(tracks=[], source="youtube")

        if info.get("_type") == "playlist":
            tracks = []
            for idx, entry in enumerate(info.get("entries", []), 1):
                if entry:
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

        def _download() -> dict[str, Any] | None:
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    return ydl.extract_info(track.download_url, download=True)
            finally:
                # yt-dlp keeps running after `download` stops waiting for it, as on Ctrl-C, and
                # can recreate the folder. `download` sets the event before removing the folder,
                # so whichever of the two finishes last removes it. What yt-dlp wrote is not
                # moved: untagged under its final name, the file would be skipped by later runs.
                if stopped_waiting.is_set():
                    shutil.rmtree(download_dir, ignore_errors=True)

        try:
            info = await asyncio.to_thread(_download)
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
