"""Tests de las funciones puras de media/downloader.py (Fase 1).

No tocan red ni disco: mockean socket.getaddrinfo donde hace falta.
"""
from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest import mock

import pytest
import yt_dlp

from media import downloader as dl


def _patch_settings(**overrides):
    """Sustituye settings en todos los módulos que lo leen (settings es frozen).

    Tras el split de media/downloader.py, cada submódulo hace
    `from config import settings`, así que hay que parchear el nombre en el
    módulo donde se lee (ver docs/refactor_downloader.md §5).
    """
    from config import settings as _real_settings
    from media import formats as _formats
    from media import recompress as _recompress
    from media import urls as _urls

    base = {
        f: getattr(_real_settings, f)
        for f in _real_settings.__dataclass_fields__
    }
    base.update(overrides)
    fake = SimpleNamespace(**base)

    class _MultiPatch:
        def __enter__(self):
            self._patchers = [
                mock.patch.object(dl, "settings", fake),
                mock.patch.object(_urls, "settings", fake),
                mock.patch.object(_formats, "settings", fake),
                mock.patch.object(_recompress, "settings", fake),
            ]
            for p in self._patchers:
                p.start()
            return fake

        def __exit__(self, *exc):
            for p in reversed(self._patchers):
                p.stop()
            return False

    return _MultiPatch()


# ---------------------------------------------------------------------------
# extract_youtube_id
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtube.com/watch?v=dQw4w9WgXcQ&t=10s", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?t=5", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ],
)
def test_extract_youtube_id_valid(url: str, expected: str) -> None:
    assert dl.extract_youtube_id(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=short",  # ID inválido
        "https://www.youtube.com/watch",  # sin v
        "https://youtu.be/",  # sin ID
        "https://youtu.be/abc",  # ID inválido
        "https://vimeo.com/123456",  # host no YouTube
        "https://example.com/watch?v=dQw4w9WgXcQ",  # host no YouTube
        "not a url",
        "",
    ],
)
def test_extract_youtube_id_invalid(url: str) -> None:
    assert dl.extract_youtube_id(url) is None


# ---------------------------------------------------------------------------
# _short_side
# ---------------------------------------------------------------------------

def test_short_side_both_dims() -> None:
    assert dl._short_side({"width": 1920, "height": 1080}) == 1080
    assert dl._short_side({"width": 1080, "height": 1920}) == 1080


def test_short_side_only_height() -> None:
    assert dl._short_side({"height": 720}) == 720


def test_short_side_only_width() -> None:
    assert dl._short_side({"width": 1280}) is None


def test_short_side_none() -> None:
    assert dl._short_side({}) is None
    assert dl._short_side({"width": 0, "height": 0}) is None
    assert dl._short_side({"width": -1, "height": 720}) == 720


# ---------------------------------------------------------------------------
# _estimate_size
# ---------------------------------------------------------------------------

def test_estimate_size_filesize() -> None:
    assert dl._estimate_size({"filesize": 1000}, 10) == 1000


def test_estimate_size_approx() -> None:
    assert dl._estimate_size({"filesize_approx": 2000}, 10) == 2000


def test_estimate_size_tbr() -> None:
    # tbr (kbps) * duration (s) * 125 = bytes
    assert dl._estimate_size({"tbr": 1000}, 10) == 1000 * 10 * 125


def test_estimate_size_none() -> None:
    assert dl._estimate_size({}, 10) is None
    assert dl._estimate_size({"tbr": 1000}, None) is None
    assert dl._estimate_size({"tbr": 1000}, 0) is None


# ---------------------------------------------------------------------------
# _is_mp4_video / _is_m4a_audio / _is_single_mp4
# ---------------------------------------------------------------------------

def test_is_mp4_video() -> None:
    assert dl._is_mp4_video({"vcodec": "avc1.4d401f", "ext": "mp4", "height": 720})
    assert not dl._is_mp4_video({"vcodec": "vp9", "ext": "webm", "height": 720})
    assert not dl._is_mp4_video({"vcodec": "none", "ext": "mp4", "height": 720})
    assert not dl._is_mp4_video({"vcodec": "avc1", "ext": "mp4"})  # sin height


def test_is_m4a_audio() -> None:
    assert dl._is_m4a_audio({"acodec": "mp4a.40.2", "vcodec": "none", "ext": "m4a"})
    assert dl._is_m4a_audio({"acodec": "mp4a.40.2", "ext": "mp4"})
    assert not dl._is_m4a_audio({"acodec": "opus", "ext": "webm"})
    assert not dl._is_m4a_audio({"acodec": "mp4a", "vcodec": "avc1", "ext": "mp4"})


def test_is_single_mp4() -> None:
    assert dl._is_single_mp4(
        {"vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "height": 720}
    )
    assert not dl._is_single_mp4(
        {"vcodec": "avc1", "acodec": "none", "ext": "mp4", "height": 720}
    )
    assert not dl._is_single_mp4(
        {"vcodec": "avc1", "acodec": "mp4a", "ext": "webm", "height": 720}
    )


# ---------------------------------------------------------------------------
# _build_candidates
# ---------------------------------------------------------------------------

def _fmt(
    format_id: str,
    *,
    vcodec: str | None = "avc1",
    acodec: str | None = "none",
    ext: str = "mp4",
    height: int | None = 720,
    tbr: float | None = 1000,
    abr: float | None = None,
    filesize: int | None = None,
) -> dict:
    f: dict = {"format_id": format_id, "ext": ext}
    if vcodec is not None:
        f["vcodec"] = vcodec
    if acodec is not None:
        f["acodec"] = acodec
    if height is not None:
        f["height"] = height
    if tbr is not None:
        f["tbr"] = tbr
    if abr is not None:
        f["abr"] = abr
    if filesize is not None:
        f["filesize"] = filesize
    return f


def test_build_candidates_orders_by_height_desc() -> None:
    info = {
        "formats": [
            _fmt("v720", height=720, tbr=2000),
            _fmt("v480", height=480, tbr=1000),
            _fmt("a128", vcodec="none", acodec="mp4a", ext="m4a", height=None, tbr=None, abr=128),
        ]
    }
    cands = dl._build_candidates(info, duration=60, limit_bytes=10**9)
    heights = [c.height for c in cands]
    assert heights == sorted(heights, reverse=True)
    assert all(c.height <= 720 for c in cands)


def test_build_candidates_caps_height() -> None:
    info = {
        "formats": [
            _fmt("v1080", height=1080, tbr=4000),
            _fmt("v720", height=720, tbr=2000),
            _fmt("a128", vcodec="none", acodec="mp4a", ext="m4a", height=None, tbr=None, abr=128),
        ]
    }
    cands = dl._build_candidates(info, duration=60, limit_bytes=10**9)
    assert all(c.height <= 720 for c in cands)


def test_build_candidates_pairs_best_and_worst_audio() -> None:
    info = {
        "formats": [
            _fmt("v720", height=720, tbr=2000),
            _fmt("a128", vcodec="none", acodec="mp4a", ext="m4a", height=None, tbr=None, abr=128),
            _fmt("a64", vcodec="none", acodec="mp4a", ext="m4a", height=None, tbr=None, abr=64),
        ]
    }
    cands = dl._build_candidates(info, duration=60, limit_bytes=10**9)
    labels = {c.label for c in cands}
    assert "720p+audio_best" in labels
    assert "720p+audio_min" in labels


def test_build_candidates_selectors_use_attributes() -> None:
    info = {
        "formats": [
            _fmt("v480", height=480, tbr=1000),
            _fmt("a128", vcodec="none", acodec="mp4a", ext="m4a", height=None, tbr=None, abr=128),
            _fmt("a64", vcodec="none", acodec="mp4a", ext="m4a", height=None, tbr=None, abr=64),
        ]
    }
    cands = {
        c.label: c
        for c in dl._build_candidates(info, duration=60, limit_bytes=10**9)
    }
    best = cands["480p+audio_best"].format_spec
    low = cands["480p+audio_min"].format_spec
    assert "v480" not in best and "a128" not in best
    assert "height=480" in best
    assert "ba" in best and "wa" in low


def test_build_candidates_selectors_parse_with_ytdlp() -> None:
    from yt_dlp import YoutubeDL

    ydl = YoutubeDL({"quiet": True})
    info = {
        "formats": [
            _fmt("v480", height=480, tbr=1000),
            _fmt(
                "a128",
                vcodec="none",
                acodec="mp4a",
                ext="m4a",
                height=None,
                tbr=None,
                abr=128,
            ),
            _fmt("single", vcodec="avc1", acodec="mp4a", ext="mp4", height=480, tbr=500),
        ]
    }
    cands = dl._build_candidates(info, duration=60, limit_bytes=10**9)
    assert cands
    for cand in cands:
        ydl.build_format_selector(cand.format_spec)


def test_build_candidates_single_fallback() -> None:
    info = {
        "formats": [
            _fmt("single", vcodec="avc1", acodec="mp4a", ext="mp4", height=480, tbr=1000),
        ]
    }
    cands = dl._build_candidates(info, duration=60, limit_bytes=10**9)
    assert any(c.label == "480p+single" for c in cands)


def test_build_candidates_empty() -> None:
    assert dl._build_candidates({"formats": []}, duration=60, limit_bytes=10**9) == []


# ---------------------------------------------------------------------------
# _pick_instagram_short_side
# ---------------------------------------------------------------------------

def test_pick_instagram_short_side_caps_480() -> None:
    info = {
        "formats": [
            _fmt("v720", height=720, tbr=2000),
            _fmt("v480", height=480, tbr=1000),
            _fmt("a128", vcodec="none", acodec="mp4a", ext="m4a", height=None, tbr=None, abr=128),
        ]
    }
    picked = dl._pick_instagram_short_side(info, duration=60, max_bytes=10**9)
    assert picked is not None
    video, audio, short_side, _ = picked
    assert short_side <= 480
    assert video["format_id"] == "v480"
    assert audio is not None


def test_pick_instagram_short_side_no_formats() -> None:
    assert dl._pick_instagram_short_side({"formats": []}, duration=60, max_bytes=10**9) is None


# ---------------------------------------------------------------------------
# _pick_title
# ---------------------------------------------------------------------------

def test_pick_title_uses_title() -> None:
    assert dl._pick_title({"title": "Mi video"}, "stem") == "Mi video"


def test_pick_title_generic_uses_uploader() -> None:
    info = {"title": "Instagram", "uploader": "user"}
    assert dl._pick_title(info, "stem") == "Video de @user"


def test_pick_title_uploader_with_at() -> None:
    info = {"title": "", "uploader": "@user"}
    assert dl._pick_title(info, "stem") == "Video de @user"


def test_pick_title_instagram_fallback() -> None:
    info = {"title": "", "webpage_url": "https://www.instagram.com/reel/abc/"}
    assert dl._pick_title(info, "stem") == "Video de Instagram"


def test_pick_title_stem_fallback() -> None:
    assert dl._pick_title({}, "stem") == "stem"


def test_pick_title_truncates() -> None:
    long = "x" * 200
    assert len(dl._pick_title({"title": long}, "stem")) == 100


# ---------------------------------------------------------------------------
# _normalize_thumbnail
# ---------------------------------------------------------------------------

def test_normalize_thumbnail_youtube_webp() -> None:
    url = "https://i.ytimg.com/vi/abc/hqdefault.webp"
    assert dl._normalize_thumbnail(url) == "https://i.ytimg.com/vi/abc/hqdefault.jpg"


def test_normalize_thumbnail_non_youtube_unchanged() -> None:
    url = "https://example.com/thumb.webp"
    assert dl._normalize_thumbnail(url) == url


def test_normalize_thumbnail_none() -> None:
    assert dl._normalize_thumbnail(None) is None


# ---------------------------------------------------------------------------
# _host_allowed / _is_safe_url
# ---------------------------------------------------------------------------

def test_host_allowed_exact_and_subdomain() -> None:
    with _patch_settings(allowed_video_domains=("youtube.com",)):
        assert dl._host_allowed("youtube.com")
        assert dl._host_allowed("www.youtube.com")
        assert dl._host_allowed("m.youtube.com")
        assert not dl._host_allowed("notyoutube.com")
        assert not dl._host_allowed("youtube.com.evil.com")


def test_is_safe_url_rejects_non_http() -> None:
    assert not dl._is_safe_url("ftp://youtube.com/watch?v=x")
    assert not dl._is_safe_url("file:///etc/passwd")


def test_is_safe_url_rejects_localhost() -> None:
    assert not dl._is_safe_url("http://localhost/watch")
    assert not dl._is_safe_url("http://127.0.0.1/watch")
    assert not dl._is_safe_url("http://[::1]/watch")


def test_is_safe_url_rejects_private_ip() -> None:
    with _patch_settings(allowed_video_domains=("example.com",)):
        with mock.patch(
            "socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 0))],
        ):
            assert not dl._is_safe_url("https://example.com/video")


def test_is_safe_url_accepts_public_ip() -> None:
    with _patch_settings(allowed_video_domains=("example.com",)):
        with mock.patch(
            "socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        ):
            assert dl._is_safe_url("https://example.com/video")


def test_is_safe_url_rejects_disallowed_host() -> None:
    with _patch_settings(allowed_video_domains=("youtube.com",)):
        assert not dl._is_safe_url("https://evil.com/video")


def test_is_safe_url_dns_failure() -> None:
    with _patch_settings(allowed_video_domains=("example.com",)):
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror):
            assert not dl._is_safe_url("https://example.com/video")


# ---------------------------------------------------------------------------
# _map_ytdlp_error
# ---------------------------------------------------------------------------

def _err(msg: str) -> yt_dlp.utils.DownloadError:
    return yt_dlp.utils.DownloadError(msg)


def test_map_error_timeout() -> None:
    e = dl._map_ytdlp_error(_err("timed out"), "https://example.com/v")
    assert isinstance(e, dl.VideoNetworkError)


def test_map_error_403() -> None:
    e = dl._map_ytdlp_error(_err("HTTP Error 403: Forbidden"), "https://example.com/v")
    assert isinstance(e, dl.VideoUnavailableError)


def test_map_error_login() -> None:
    e = dl._map_ytdlp_error(_err("Sign in to confirm"), "https://example.com/v")
    assert isinstance(e, dl.VideoLoginRequiredError)


def test_map_error_login_x() -> None:
    e = dl._map_ytdlp_error(_err("login required"), "https://x.com/user/status/1")
    assert isinstance(e, dl.VideoLoginRequiredError)


def test_map_error_login_instagram() -> None:
    e = dl._map_ytdlp_error(
        _err("login required"), "https://www.instagram.com/reel/abc/"
    )
    assert isinstance(e, dl.VideoLoginRequiredError)


def test_map_error_private() -> None:
    e = dl._map_ytdlp_error(_err("This video is private"), "https://example.com/v")
    assert isinstance(e, dl.VideoUnavailableError)


def test_map_error_age_restricted() -> None:
    e = dl._map_ytdlp_error(_err("age-restricted"), "https://example.com/v")
    # "age-restricted" cae en la rama de login (contiene "age-restricted").
    assert isinstance(e, dl.VideoLoginRequiredError)


def test_map_error_region() -> None:
    # BUG (B3): "not available in your country" cae en la rama "not available"
    # (VideoUnavailableError) antes que en la de "country" (VideoRestrictedError).
    # Se fija el comportamiento actual; se corregirá en una fase posterior.
    e = dl._map_ytdlp_error(_err("not available in your country"), "https://example.com/v")
    assert isinstance(e, dl.VideoUnavailableError)


def test_map_error_region_geo() -> None:
    # "geo" no contiene "not available", así que sí llega a la rama de región.
    e = dl._map_ytdlp_error(_err("geo restricted"), "https://example.com/v")
    assert isinstance(e, dl.VideoRestrictedError)


def test_map_error_unsupported() -> None:
    e = dl._map_ytdlp_error(_err("Unsupported URL"), "https://example.com/v")
    assert isinstance(e, dl.VideoUnsupportedError)


def test_map_error_network() -> None:
    e = dl._map_ytdlp_error(_err("connection reset"), "https://example.com/v")
    assert isinstance(e, dl.VideoNetworkError)


def test_map_error_youtube_antibot() -> None:
    e = dl._map_ytdlp_error(
        _err("Sign in to confirm you're not a bot"),
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    )
    assert isinstance(e, dl.VideoLoginRequiredError)


def test_map_error_fallback() -> None:
    e = dl._map_ytdlp_error(_err("something weird"), "https://example.com/v")
    assert isinstance(e, dl.VideoUnavailableError)
