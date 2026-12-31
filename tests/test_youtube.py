from __future__ import annotations

import asyncio
import contextlib
import http.cookiejar
import io
import logging
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.utils import DownloadError

from dj_dl.providers.base import ProviderError, Track
from dj_dl.providers.youtube import YouTubeProvider, _read_youtube_session, _YtDlpLogger

# The errors yt-dlp raises when YouTube asks the session to show it is an adult, and when it asks
# the session to show it is not a bot, as yt-dlp 2026.10.26 words them.
_LOGIN_HINT = (
    "Use --cookies-from-browser or --cookies for the authentication. See  "
    "https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  for how to "
    "manually pass cookies. Also see  "
    "https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies  for tips on "
    "effectively exporting YouTube cookies"
)
_AGE_RESTRICTED_ERROR = (
    "ERROR: [youtube] aaaaaaaaaaa: Sign in to confirm your age. This video may be inappropriate "
    f"for some users. {_LOGIN_HINT}"
)
_BOT_CHECK_ERROR = (
    f"ERROR: [youtube] aaaaaaaaaaa: Sign in to confirm you’re not a bot. {_LOGIN_HINT}"
)

# A browser's YouTube session as `_read_youtube_session` returns it, with a made-up value.
_SESSION = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t2000000000\tLOGIN_INFO\tfictional-login-info\n"
)
_READ_SESSION = "dj_dl.providers.youtube._read_youtube_session"

# What yt-dlp returns for a video, cut to the fields djdl reads.
_VIDEO_INFO = {
    "id": "aaaaaaaaaaa",
    "title": "Example Artist - Example Song",
    "webpage_url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
    "uploader": "Example Artist",
    "channel": "Example Artist",
    "duration": 200,
    "thumbnail": "https://i.ytimg.com/vi/aaaaaaaaaaa/maxresdefault.jpg",
    "thumbnails": [{"url": "https://i.ytimg.com/vi/aaaaaaaaaaa/maxresdefault.jpg"}],
}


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

    With `refusal`, YouTube refuses the video to a run without a session: the run first records in
    `sessions_seen` what it reads from the `cookiefile` stream, reading from where the stream
    stands as yt-dlp does, or None without one. A run with a session meets `refusal_with_session`
    instead, None letting it through. A refused run waits, at most 5 s, for `refused_together` if
    given, and reports the refusal as yt-dlp reports an error: to the `logger` option, or else to
    stderr. Before writing anything, it then returns None with the `ignoreerrors` option, or
    raises `DownloadError` without it.

    A run with `download=False` returns `_VIDEO_INFO` and writes nothing.
    """

    output_dir: Path
    conversion_fails: bool = False
    skips_conversion: bool = False
    release: threading.Event | None = None
    refusal: str | None = None
    refusal_with_session: str | None = None
    refused_together: threading.Barrier | None = None
    started: threading.Event = field(default_factory=threading.Event)
    download_folders: list[Path] = field(default_factory=list)
    m4a_files_seen_in_output_folder: list[str] = field(default_factory=list)
    sessions_seen: list[str | None] = field(default_factory=list)

    def __call__(self, options: dict[str, Any]) -> _FakeYoutubeDL:
        return _FakeYoutubeDL(options, downloads=self)


class _FakeYoutubeDL:
    """One download made by `_FakeDownloads`, built with yt-dlp's options."""

    def __init__(self, options: dict[str, Any], *, downloads: _FakeDownloads) -> None:
        self._output_template: str | None = options.get("outtmpl")
        self._cookie_file: io.StringIO | None = options.get("cookiefile")
        self._logger: _YtDlpLogger | None = options.get("logger")
        self._ignores_errors: bool = bool(options.get("ignoreerrors"))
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

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any] | None:
        if self._downloads.refusal is not None:
            session = self._cookie_file.read() if self._cookie_file is not None else None
            self._downloads.sessions_seen.append(session)
            refusal = self._downloads.refusal_with_session if session else self._downloads.refusal
            if refusal is not None:
                if self._downloads.refused_together is not None:
                    self._downloads.refused_together.wait(timeout=5)
                if self._logger is not None:
                    self._logger.error(refusal)
                else:
                    print(refusal, file=sys.stderr)
                if self._ignores_errors:
                    return None
                raise DownloadError(refusal)

        if not download:
            return dict(_VIDEO_INFO)

        assert self._output_template is not None, "a download needs the outtmpl option"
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
async def test_extract_skips_playlist_entries_without_a_title(caplog):
    entries = [_flat_entry(1), {"url": "https://youtu.be/private", "title": None}, _flat_entry(3)]
    info = {"_type": "playlist", "title": "P", "playlist_count": 3, "entries": entries}
    with (
        patch("yt_dlp.YoutubeDL", return_value=_mock_ydl(info)),
        caplog.at_level(logging.WARNING, logger="dj_dl.providers.youtube"),
    ):
        result = await YouTubeProvider().extract("https://youtube.com/playlist?list=x")

    assert [track.title for track in result.tracks] == ["Song 1", "Song 3"]
    assert [track.track_number for track in result.tracks] == [1, 3]
    assert "Skipping playlist entry 2 without a title" in caplog.text
    assert "got 2 of 3 tracks" in caplog.text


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


def _cookie(domain: str, name: str, value: str) -> http.cookiejar.Cookie:
    """The secure cookie `name` of `domain`, holding `value` and sent on every path.

    It is built the way yt-dlp builds a cookie it reads from a browser.
    """
    return http.cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=True,
        expires=2_000_000_000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )


class TestDownloadOfAnAgeRestrictedVideo:
    @pytest.fixture
    def track(self) -> Track:
        return Track(
            title="Example Song",
            artist="Example Artist",
            download_url="https://www.youtube.com/watch?v=aaaaaaaaaaa",
        )

    @pytest.fixture
    def other_track(self) -> Track:
        return Track(
            title="Other Song",
            artist="Example Artist",
            download_url="https://www.youtube.com/watch?v=bbbbbbbbbbb",
        )

    @pytest.mark.asyncio
    async def test_video_is_downloaded_with_the_browser_session(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A video refused for age is downloaded again with the chosen browser's session."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_AGE_RESTRICTED_ERROR)

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION, return_value=_SESSION) as read_session,
        ):
            saved = await YouTubeProvider(cookies_from_browser="chrome").download(track, tmp_path)

        # ASSERT
        assert saved.read_bytes() == b"complete audio"
        assert [p.name for p in tmp_path.iterdir()] == ["Example Song - Example Artist.m4a"]
        # The download without a session, then the one with the browser's.
        assert downloads.sessions_seen == [None, _SESSION]
        read_session.assert_called_once_with("chrome")

    @pytest.mark.asyncio
    async def test_without_a_browser_the_error_names_the_command_that_chooses_one(
        self, tmp_path: Path, track: Track
    ) -> None:
        """With no browser chosen, a video refused for age fails with how to choose one."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_AGE_RESTRICTED_ERROR)

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION) as read_session,
            pytest.raises(ProviderError, match="djdl auth --youtube-browser"),
        ):
            await YouTubeProvider().download(track, tmp_path)

        # ASSERT
        assert downloads.sessions_seen == [None]
        read_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_video_refused_for_another_reason_is_not_retried_with_the_session(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A refusal for another reason reaches the caller as yt-dlp raised it, with no session.

        YouTube's bot check also asks to sign in, so only the reason tells the two apart.
        """
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_BOT_CHECK_ERROR)

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION) as read_session,
            pytest.raises(DownloadError, match="not a bot"),
        ):
            await YouTubeProvider(cookies_from_browser="chrome").download(track, tmp_path)

        # ASSERT
        assert downloads.sessions_seen == [None]
        read_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_video_refused_with_the_session_fails_naming_the_browser(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A video YouTube refuses even with the session fails with an error naming the browser."""
        # ARRANGE
        downloads = _FakeDownloads(
            output_dir=tmp_path,
            refusal=_AGE_RESTRICTED_ERROR,
            refusal_with_session=_AGE_RESTRICTED_ERROR,
        )

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION, return_value=_SESSION),
            pytest.raises(ProviderError) as raised,
        ):
            await YouTubeProvider(cookies_from_browser="chrome").download(track, tmp_path)

        # ASSERT
        assert "still refuses" in str(raised.value)
        assert "chrome" in str(raised.value)
        assert downloads.sessions_seen == [None, _SESSION]

    @pytest.mark.asyncio
    async def test_later_downloads_reuse_the_first_read(
        self, tmp_path: Path, track: Track, other_track: Track
    ) -> None:
        """The browser is read once, and every later retry still gets the whole session.

        Reading the browser can make macOS ask for its Keychain entry.
        """
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_AGE_RESTRICTED_ERROR)
        provider = YouTubeProvider(cookies_from_browser="chrome")

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION, return_value=_SESSION) as read_session,
        ):
            await provider.download(track, tmp_path)
            await provider.download(other_track, tmp_path)

        # ASSERT
        assert downloads.sessions_seen == [None, _SESSION, None, _SESSION]
        read_session.assert_called_once_with("chrome")

    @pytest.mark.asyncio
    async def test_downloads_refused_together_wait_for_one_read(
        self, tmp_path: Path, track: Track, other_track: Track
    ) -> None:
        """Two downloads refused at the same moment are both retried after a single read."""
        # ARRANGE
        downloads = _FakeDownloads(
            output_dir=tmp_path,
            refusal=_AGE_RESTRICTED_ERROR,
            refused_together=threading.Barrier(2),
        )
        browsers_read: list[str] = []

        def read_session(browser: str) -> str:
            browsers_read.append(browser)
            # As slow as a read waiting on the Keychain prompt can be: the other download, refused
            # at the same moment, asks for the session while this read runs.
            time.sleep(0.3)
            return _SESSION

        provider = YouTubeProvider(cookies_from_browser="chrome")

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads), patch(_READ_SESSION, read_session):
            saved = await asyncio.gather(
                provider.download(track, tmp_path), provider.download(other_track, tmp_path)
            )

        # ASSERT
        assert [path.name for path in saved] == [
            "Example Song - Example Artist.m4a",
            "Other Song - Example Artist.m4a",
        ]
        assert browsers_read == ["chrome"]

    @pytest.mark.asyncio
    async def test_browser_that_could_not_be_read_is_not_read_again(
        self, tmp_path: Path, track: Track, other_track: Track
    ) -> None:
        """Once the browser could not be read, later retries fail with that error without a read."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_AGE_RESTRICTED_ERROR)
        unreadable = ProviderError("Could not read the YouTube session from chrome.")
        provider = YouTubeProvider(cookies_from_browser="chrome")

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION, side_effect=unreadable) as read_session,
        ):
            for refused_track in (track, other_track):
                with pytest.raises(ProviderError, match="Could not read"):
                    await provider.download(refused_track, tmp_path)

        # ASSERT
        read_session.assert_called_once_with("chrome")

    @pytest.mark.asyncio
    async def test_retry_refused_for_another_reason_reaches_the_caller_as_yt_dlp_raised_it(
        self, tmp_path: Path, track: Track
    ) -> None:
        """A retry YouTube refuses for another reason raises yt-dlp's own error, not djdl's."""
        # ARRANGE
        downloads = _FakeDownloads(
            output_dir=tmp_path,
            refusal=_AGE_RESTRICTED_ERROR,
            refusal_with_session=_BOT_CHECK_ERROR,
        )

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION, return_value=_SESSION),
            pytest.raises(DownloadError, match="not a bot"),
        ):
            await YouTubeProvider(cookies_from_browser="chrome").download(track, tmp_path)

        # ASSERT
        assert downloads.sessions_seen == [None, _SESSION]

    @pytest.mark.asyncio
    async def test_refusal_for_age_is_not_written_to_stderr(
        self, tmp_path: Path, track: Track, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """yt-dlp's line for the refusal djdl retries stays out of the terminal."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_AGE_RESTRICTED_ERROR)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads), patch(_READ_SESSION, return_value=_SESSION):
            await YouTubeProvider(cookies_from_browser="chrome").download(track, tmp_path)

        # ASSERT
        assert "confirm your age" not in capsys.readouterr().err

    @pytest.mark.asyncio
    async def test_refusal_for_another_reason_is_written_to_stderr(
        self, tmp_path: Path, track: Track, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """yt-dlp's line for any other refusal reaches stderr, as yt-dlp writes it."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_BOT_CHECK_ERROR)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads), pytest.raises(DownloadError):
            await YouTubeProvider(cookies_from_browser="chrome").download(track, tmp_path)

        # ASSERT
        assert _BOT_CHECK_ERROR in capsys.readouterr().err


class TestReadYoutubeSession:
    def test_only_youtube_cookies_are_kept(self) -> None:
        """Of the cookies the browser holds, only those of youtube.com and its subdomains remain."""
        # ARRANGE
        browser_cookies = YoutubeDLCookieJar()
        for domain, name, value in [
            (".youtube.com", "LOGIN_INFO", "fictional-login-info"),
            ("music.youtube.com", "PREF", "fictional-pref"),
            ("youtube.com", "VISITOR_INFO1_LIVE", "fictional-visitor"),
            (".google.com", "SID", "fictional-google-sid"),
            (".notyoutube.com", "SID", "fictional-other-sid"),
        ]:
            browser_cookies.set_cookie(_cookie(domain, name, value))
        ydl = _mock_ydl(None)
        ydl.__enter__.return_value.cookiejar = browser_cookies

        # ACT
        with patch("yt_dlp.YoutubeDL", return_value=ydl) as ydl_cls:
            session = _read_youtube_session("chrome")

        # ASSERT
        assert ydl_cls.call_args.args[0]["cookiesfrombrowser"] == ("chrome",)
        kept = YoutubeDLCookieJar(io.StringIO(session))
        kept.load()
        assert sorted((c.domain, c.name, c.value) for c in kept) == [
            (".youtube.com", "LOGIN_INFO", "fictional-login-info"),
            ("music.youtube.com", "PREF", "fictional-pref"),
            ("youtube.com", "VISITOR_INFO1_LIVE", "fictional-visitor"),
        ]

    def test_browser_that_cannot_be_read_raises_an_error_naming_it(self) -> None:
        """A browser yt-dlp cannot read raises `ProviderError`, whose message the report shows."""
        # ARRANGE
        ydl = _mock_ydl(None)
        type(ydl.__enter__.return_value).cookiejar = PropertyMock(
            side_effect=DownloadError(
                "ERROR: could not find chrome cookies database in "
                '"/Users/someone/Library/Application Support/Google/Chrome"'
            )
        )

        # ACT
        with patch("yt_dlp.YoutubeDL", return_value=ydl), pytest.raises(ProviderError) as raised:
            _read_youtube_session("chrome")

        # ASSERT
        assert "chrome" in str(raised.value)


class TestExtractOfAnAgeRestrictedVideo:
    """A link to one video is read in full when djdl lists its tracks, where YouTube refuses it."""

    URL = "https://www.youtube.com/watch?v=aaaaaaaaaaa"

    @pytest.mark.asyncio
    async def test_link_is_read_with_the_browser_session(self, tmp_path: Path) -> None:
        """A link refused for age is read again with the chosen browser's session."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_AGE_RESTRICTED_ERROR)

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION, return_value=_SESSION) as read_session,
        ):
            result = await YouTubeProvider(cookies_from_browser="chrome").extract(self.URL)

        # ASSERT
        assert [(t.artist, t.title) for t in result.tracks] == [("Example Artist", "Example Song")]
        # The read without a session, then the one with the browser's.
        assert downloads.sessions_seen == [None, _SESSION]
        read_session.assert_called_once_with("chrome")

    @pytest.mark.asyncio
    async def test_without_a_browser_the_error_names_the_command_that_chooses_one(
        self, tmp_path: Path
    ) -> None:
        """With no browser chosen, a link refused for age fails with how to choose one."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_AGE_RESTRICTED_ERROR)

        # ACT
        with (
            patch("yt_dlp.YoutubeDL", downloads),
            patch(_READ_SESSION) as read_session,
            pytest.raises(ProviderError, match="djdl auth --youtube-browser"),
        ):
            await YouTubeProvider().extract(self.URL)

        # ASSERT
        read_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_link_refused_for_another_reason_gives_no_tracks(self, tmp_path: Path) -> None:
        """A link refused for another reason gives no tracks, and the browser is not read."""
        # ARRANGE
        downloads = _FakeDownloads(output_dir=tmp_path, refusal=_BOT_CHECK_ERROR)

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads), patch(_READ_SESSION) as read_session:
            result = await YouTubeProvider(cookies_from_browser="chrome").extract(self.URL)

        # ASSERT
        assert result.tracks == []
        read_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_link_whose_retry_is_refused_for_another_reason_gives_no_tracks(
        self, tmp_path: Path
    ) -> None:
        """A link refused for age, then refused with the session for another reason, gives no
        tracks, as a link refused for that reason alone does.
        """
        # ARRANGE
        downloads = _FakeDownloads(
            output_dir=tmp_path,
            refusal=_AGE_RESTRICTED_ERROR,
            refusal_with_session=_BOT_CHECK_ERROR,
        )

        # ACT
        with patch("yt_dlp.YoutubeDL", downloads), patch(_READ_SESSION, return_value=_SESSION):
            result = await YouTubeProvider(cookies_from_browser="chrome").extract(self.URL)

        # ASSERT
        assert result.tracks == []
        assert downloads.sessions_seen == [None, _SESSION]
