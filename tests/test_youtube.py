from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from dj_dl.providers.base import Track
from dj_dl.providers.youtube import YouTubeProvider


@dataclass
class _FakeDownloads:
    """Stands in for `yt_dlp.YoutubeDL`: patch it in with `patch("yt_dlp.YoutubeDL", downloads)`.

    Each download writes its files where the `outtmpl` option points, with `%(ext)s` replaced and,
    as yt-dlp does, `%%` read as `%`: `b"complete audio"` as the `.m4a`; with `conversion_fails`,
    the downloaded `.webm` and a partial `.m4a`, followed by the error yt-dlp raises when ffmpeg
    fails; with `skips_conversion`, only the downloaded `.webm`. Once its files exist, it records
    the folder they are in and the names of the `.m4a` files directly in `output_dir`.

    With `release`, a download first sets `started` and waits, at most 5 s, for `release` to be
    set; it then creates the folder `outtmpl` points into, as yt-dlp does when it is missing.
    """

    output_dir: Path
    conversion_fails: bool = False
    skips_conversion: bool = False
    release: threading.Event | None = None
    started: threading.Event = field(default_factory=threading.Event)
    download_folders: list[Path] = field(default_factory=list)
    m4a_files_seen_in_output_folder: list[str] = field(default_factory=list)

    def __call__(self, options: dict[str, Any]) -> _FakeYoutubeDL:
        return _FakeYoutubeDL(options, downloads=self)


class _FakeYoutubeDL:
    """One download made by `_FakeDownloads`, built with yt-dlp's options."""

    def __init__(self, options: dict[str, Any], *, downloads: _FakeDownloads) -> None:
        self._output_template: str = options["outtmpl"]
        self._downloads = downloads

    def __enter__(self) -> _FakeYoutubeDL:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
        m4a = Path(self._output_template.replace("%(ext)s", "m4a").replace("%%", "%"))
        if self._downloads.release is not None:
            self._downloads.started.set()
            self._downloads.release.wait(timeout=5)
            m4a.parent.mkdir(parents=True, exist_ok=True)

        if self._downloads.conversion_fails:
            m4a.with_suffix(".webm").write_bytes(b"downloaded audio")
            m4a.write_bytes(b"partial audio")
        elif self._downloads.skips_conversion:
            m4a.with_suffix(".webm").write_bytes(b"downloaded audio")
        else:
            m4a.write_bytes(b"complete audio")

        self._downloads.download_folders.append(m4a.parent)
        self._downloads.m4a_files_seen_in_output_folder.extend(
            path.name for path in self._downloads.output_dir.glob("*.m4a")
        )

        if self._downloads.conversion_fails:
            raise DownloadError("ERROR: Postprocessing: Conversion failed!")
        return {"id": "aaaaaaaaaaa", "ext": "m4a"}


def _mock_ydl(info: dict | None) -> MagicMock:
    ydl = MagicMock()
    ydl.extract_info.return_value = info
    ctx = MagicMock()
    ctx.__enter__.return_value = ydl
    ctx.__exit__.return_value = False
    return ctx


def _flat_entry(idx: int) -> dict:
    return {
        "url": f"https://www.youtube.com/watch?v=video{idx}",
        "title": f"Artist {idx} - Song {idx}",
        "duration": 200,
    }


@pytest.mark.asyncio
async def test_extract_uses_flat_playlist_extraction():
    info = {"_type": "playlist", "title": "P", "playlist_count": 1, "entries": [_flat_entry(1)]}
    with patch("yt_dlp.YoutubeDL", return_value=_mock_ydl(info)) as ydl_cls:
        await YouTubeProvider().extract("https://youtube.com/playlist?list=x")

    opts = ydl_cls.call_args.args[0]
    assert opts["extract_flat"] == "in_playlist"
    assert opts["ignoreerrors"] is True


@pytest.mark.asyncio
async def test_extract_large_playlist_is_not_capped():
    entries = [_flat_entry(i) for i in range(1, 501)]
    info = {"_type": "playlist", "title": "Big", "playlist_count": 500, "entries": entries}
    with patch("yt_dlp.YoutubeDL", return_value=_mock_ydl(info)):
        result = await YouTubeProvider().extract("https://youtube.com/playlist?list=x")

    assert len(result.tracks) == 500
    assert result.tracks[0].artist == "Artist 1"
    assert result.tracks[499].title == "Song 500"


@pytest.mark.asyncio
async def test_extract_warns_when_playlist_incomplete(caplog):
    entries = [_flat_entry(i) for i in range(1, 101)]
    info = {"_type": "playlist", "title": "Big", "playlist_count": 542, "entries": entries}
    with (
        patch("yt_dlp.YoutubeDL", return_value=_mock_ydl(info)),
        caplog.at_level(logging.WARNING, logger="dj_dl.providers.youtube"),
    ):
        result = await YouTubeProvider().extract("https://youtube.com/playlist?list=x")

    assert len(result.tracks) == 100
    assert "got 100 of 542 tracks" in caplog.text


@pytest.mark.asyncio
async def test_extract_returns_no_tracks_when_extraction_fails(caplog):
    with (
        patch("yt_dlp.YoutubeDL", return_value=_mock_ydl(None)),
        caplog.at_level(logging.WARNING, logger="dj_dl.providers.youtube"),
    ):
        result = await YouTubeProvider().extract("https://www.youtube.com/watch?v=aaaaaaaaaaa")

    assert result.tracks == []
    assert result.source == "youtube"
    assert "No metadata extracted" in caplog.text


def test_entry_to_track_falls_back_to_uploader():
    entry = {"url": "https://youtu.be/x", "title": "No Dash Title", "uploader": "Some Channel"}
    track = YouTubeProvider()._entry_to_track(entry, 1)
    assert track.artist == "Some Channel"
    assert track.title == "No Dash Title"


def test_entry_to_track_takes_artist_from_topic_channel_name():
    # A flat playlist entry has no artist field, and label-distributed tracks come from
    # YouTube's auto-generated "<Artist> - Topic" channels.
    entry = {
        "_type": "url",
        "ie_key": "Youtube",
        "id": "aaaaaaaaaaa",
        "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
        "title": "Example Song",
        "channel": "Example Artist - Topic",
        "channel_id": "UCaaaaaaaaaaaaaaaaaaaaaa",
        "channel_url": "https://www.youtube.com/channel/UCaaaaaaaaaaaaaaaaaaaaaa",
        "uploader": "Example Artist - Topic",
        "uploader_url": None,
        "duration": 199,
        "view_count": 1000,
        "thumbnails": [{"url": "https://i.ytimg.com/vi/aaaaaaaaaaa/hqdefault.jpg"}],
        "availability": None,
        "creators": None,
        "live_status": None,
        "timestamp": None,
    }
    track = YouTubeProvider()._entry_to_track(entry, 1)
    assert track.artist == "Example Artist"
    assert track.title == "Example Song"


def test_backfill_track_fills_missing_metadata():
    track = Track(title="Song", artist="Unknown Artist")
    info = {
        "artist": "Real Artist",
        "album": "Real Album",
        "genre": "House",
        "release_year": 2024,
        "isrc": "USRC12345678",
        "duration": 180,
        "thumbnails": [{"url": "https://img/low.jpg"}, {"url": "https://img/high.jpg"}],
    }
    YouTubeProvider()._backfill_track(track, info)
    assert track.artist == "Real Artist"
    assert track.album == "Real Album"
    assert track.genre == "House"
    assert track.year == 2024
    assert track.isrc == "USRC12345678"
    assert track.duration_ms == 180000
    assert track.cover_url == "https://img/high.jpg"


def test_backfill_track_keeps_existing_metadata():
    track = Track(title="Song", artist="Known Artist", album="Known Album", year=2020)
    info = {"artist": "Other", "album": "Other Album", "release_year": 1999}
    YouTubeProvider()._backfill_track(track, info)
    assert track.artist == "Known Artist"
    assert track.album == "Known Album"
    assert track.year == 2020


class TestDownloadKeepsUnfinishedFilesOutOfTheOutputFolder:
    @pytest.fixture
    def track(self) -> Track:
        return Track(
            title="Example Song",
            artist="Example Artist",
            download_url="https://www.youtube.com/watch?v=aaaaaaaaaaa",
        )

    @pytest.mark.asyncio
    async def test_finished_download_is_moved_to_the_final_name(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A finished download ends up as `<title> - <artist>.m4a`, alone in the output folder."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads):
            saved = await YouTubeProvider().download(track, tmp_path)

        # ASSERT
        assert saved == tmp_path / "Example Song - Example Artist.m4a"
        assert saved.read_bytes() == b"complete audio"
        assert [p.name for p in tmp_path.iterdir()] == ["Example Song - Example Artist.m4a"]

    @pytest.mark.asyncio
    async def test_nothing_is_under_the_final_name_while_the_download_runs(
        self, tmp_path: Path, track: Track
    ) -> None:
        """While yt-dlp writes, the output folder holds no `.m4a` for a later run to skip."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads):
            await YouTubeProvider().download(track, tmp_path)

        # ASSERT
        assert downloads.m4a_files_seen_in_output_folder == []

    @pytest.mark.asyncio
    async def test_failed_conversion_leaves_nothing_in_the_output_folder(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A conversion that fails leaves no file behind, and yt-dlp's error reaches the caller."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, conversion_fails=True)

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            pytest.raises(DownloadError, match="Postprocessing"),
        ):
            await YouTubeProvider().download(track, tmp_path)

        # ASSERT
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_finished_download_replaces_a_file_already_under_the_final_name(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A finished download replaces the file already under its final name."""
        # ARRANGE
        (tmp_path / "Example Song - Example Artist.m4a").write_bytes(b"older")
        downloads = _FakeDownloads(output_dir=tmp_path)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads):
            saved = await YouTubeProvider().download(track, tmp_path)

        # ASSERT
        assert saved == tmp_path / "Example Song - Example Artist.m4a"
        assert saved.read_bytes() == b"complete audio"
        assert [p.name for p in tmp_path.iterdir()] == ["Example Song - Example Artist.m4a"]

    @pytest.mark.asyncio
    async def test_file_yt_dlp_names_differently_is_saved_under_the_final_name(
        self, tmp_path: Path
    ) -> None:
        """A file yt-dlp writes under an unexpected name is saved under the final name, alone.

        yt-dlp reads `%%` in its template as `%`, so it writes `100%% Pure` as `100% Pure`.
        """
        # ARRANGE
        track = Track(
            title="100%% Pure",
            artist="Example Artist",
            download_url="https://www.youtube.com/watch?v=aaaaaaaaaaa",
        )
        downloads = _FakeDownloads(output_dir=tmp_path)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads):
            saved = await YouTubeProvider().download(track, tmp_path)

        # ASSERT
        assert saved == tmp_path / "100%% Pure - Example Artist.m4a"
        assert saved.read_bytes() == b"complete audio"
        assert [p.name for p in tmp_path.iterdir()] == ["100%% Pure - Example Artist.m4a"]

    @pytest.mark.asyncio
    async def test_download_without_an_m4a_raises_and_leaves_nothing(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A download that ends without an `.m4a` raises `FileNotFoundError` and leaves nothing."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, skips_conversion=True)

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            pytest.raises(FileNotFoundError, match="Downloaded file not found"),
        ):
            await YouTubeProvider().download(track, tmp_path)

        # ASSERT
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_each_download_gets_its_own_folder(self, tmp_path: Path, track: Track) -> None:
        """Downloads running together write into separate folders inside the output folder.

        Each download deletes its folder when it ends, and must not take another's files with it.
        """
        # ARRANGE
        other_track = Track(
            title="Other Song",
            artist="Example Artist",
            download_url="https://www.youtube.com/watch?v=bbbbbbbbbbb",
        )
        downloads = _FakeDownloads(output_dir=tmp_path)
        provider = YouTubeProvider()

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads):
            await asyncio.gather(
                provider.download(track, tmp_path), provider.download(other_track, tmp_path)
            )

        # ASSERT
        download_folders = downloads.download_folders
        assert len(set(download_folders)) == 2
        assert all(folder.parent == tmp_path for folder in download_folders)

    @pytest.mark.asyncio
    async def test_cancelled_download_leaves_nothing_once_yt_dlp_stops(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A download cancelled while yt-dlp runs leaves nothing behind once yt-dlp stops.

        yt-dlp keeps running in its thread after the cancel, as on Ctrl-C, and recreates its folder.
        """
        # ARRANGE
        release = threading.Event()
        downloads = _FakeDownloads(output_dir=tmp_path, release=release)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads):
            download_task = asyncio.create_task(YouTubeProvider().download(track, tmp_path))
            await asyncio.to_thread(downloads.started.wait, 5)
            download_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await download_task
            release.set()
            # Returns once every thread asyncio.to_thread started has stopped, or after 5 s.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(), 5)

        # ASSERT
        # The fake wrote its file after the cancel, so the scenario under test happened.
        assert len(downloads.download_folders) == 1
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_yt_dlp_stopping_while_download_removes_the_folder_leaves_nothing(
        self, tmp_path: Path, track: Track
    ) -> None:
        """yt-dlp stopping while a cancelled `download` removes its folder leaves nothing behind.

        yt-dlp's thread removes the folder it recreated only if `download` has already said it
        stopped waiting, so `download` must say so before removing the folder itself.
        """
        # ARRANGE
        release = threading.Event()
        downloads = _FakeDownloads(output_dir=tmp_path, release=release)
        thread_removed_folder = threading.Event()
        real_rmtree = shutil.rmtree
        loop_thread = threading.current_thread()

        def rmtree(path: str | Path, ignore_errors: bool = False) -> None:
            real_rmtree(path, ignore_errors=ignore_errors)
            if threading.current_thread() is loop_thread:
                # `download`'s own removal: yt-dlp recreates the folder and stops before this
                # call returns, which waits at most 5 s for yt-dlp's thread to remove it in turn.
                release.set()
                thread_removed_folder.wait(timeout=5)
            else:
                thread_removed_folder.set()

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads), patch("shutil.rmtree", rmtree):
            download_task = asyncio.create_task(YouTubeProvider().download(track, tmp_path))
            await asyncio.to_thread(downloads.started.wait, 5)
            download_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await download_task
            # Returns once every thread asyncio.to_thread started has stopped, or after 5 s.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(), 5)

        # ASSERT
        # The fake wrote its file during `download`'s removal, so the scenario under test happened.
        assert len(downloads.download_folders) == 1
        assert list(tmp_path.iterdir()) == []
