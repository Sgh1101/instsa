"""유튜브: 채널의 새 영상 목록과 영상 받기(안드로이드 앱 전용). 로그인하지 않고, 인스타그램 로그인도 쓰지 않습니다.

폰에는 ffmpeg이 없어서 영상과 소리를 따로 받아 두고, 합치는 일은 자바(Muxer)가 합니다.
"""
from __future__ import annotations

import re
import shutil
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
import yt_dlp
from yt_dlp.utils import DownloadError, YoutubeDLError

import igdl
from igdl import IgError

BASE = "https://www.youtube.com"
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
PREFIX = "yt:"  # 계정 이름 앞에 붙여 인스타그램 계정과 구분합니다: yt:handle, yt:channel/UC…, yt:c/이름, yt:user/이름

# 고를 수 있는 종류 → (채널 탭, 그 종류만 모은 재생목록 번호의 앞부분)
KINDS = {"shorts": ("shorts", "UUSH"), "videos": ("videos", "UULF"), "lives": ("streams", "UULV")}
HEIGHTS = (1080, 720, 480, 360)
PAGE_SIZE = 15

NOT_FOUND = "채널을 찾지 못했어요. 이름이나 링크를 확인해 주세요."
_ID = r"[A-Za-z0-9_-]{11}"
_HANDLE = re.compile(r"[\w.·-]{3,30}")


# ---- 주소와 이름 ----------------------------------------------------------------


def is_link(text: str) -> bool:
    text = (text or "").strip()
    try:
        return (urlparse(text if "://" in text else "https://" + text).hostname or "").lower() in HOSTS
    except ValueError:
        return False


def video_id(url: str) -> str:
    """영상·쇼츠·라이브 주소 → 영상 번호. 영상 주소가 아니면 빈 문자열."""
    u = urlparse(url if "://" in url else "https://" + url)
    parts = u.path.strip("/").split("/")
    if (u.hostname or "").lower() == "youtu.be":
        found = parts[0]
    elif parts[0] == "watch":
        found = parse_qs(u.query).get("v", [""])[0]
    else:
        found = parts[1] if len(parts) > 1 and parts[0] in ("shorts", "live", "embed") else ""
    return found if re.fullmatch(_ID, found) else ""


def code_of(url: str) -> str:
    """저장 기록에 쓰는 코드. 인스타그램 글의 코드와 겹치지 않게 앞에 yt_를 붙입니다."""
    found = video_id(url)
    if not found:
        raise IgError("유튜브 영상이나 쇼츠 링크를 넣어 주세요.")
    return "yt_" + found


def parse_channel(text: str) -> str:
    """채널 링크, @핸들 → 'yt:…' 이름. 알아볼 수 없으면 빈 문자열."""
    text = unquote((text or "").strip())
    link = re.search(r"(?:https?://)?(?:www\.|m\.)?youtube\.com/(\S*)", text, re.IGNORECASE)
    if link:
        parts = link[1].split("?")[0].split("#")[0].split("/")
        if parts[0] in ("channel", "c", "user"):
            tail = parts[1] if len(parts) > 1 else ""
            good = re.fullmatch(r"UC[\w-]{22}", tail, re.ASCII) if parts[0] == "channel" else _HANDLE.fullmatch(tail)
            return f"{PREFIX}{parts[0]}/{tail}" if good else ""
        if not parts[0].startswith("@"):
            return ""
        text = parts[0]
    handle = unicodedata.normalize("NFC", text.removeprefix("@")).lower()
    return PREFIX + handle if _HANDLE.fullmatch(handle) else ""


def channel_url(name: str) -> str:
    path = name.removeprefix(PREFIX)
    return f"{BASE}/{quote(path if '/' in path else '@' + path, safe='/@')}"


def _name_from(info: dict) -> str:
    """yt-dlp가 알려 준 채널 → 'yt:…' 이름(저장 기록의 계정)."""
    handle = info.get("uploader_id") or ""
    if handle.startswith("@"):
        return PREFIX + unicodedata.normalize("NFC", handle[1:]).lower()
    return f"{PREFIX}channel/{info['channel_id']}" if info.get("channel_id") else ""


# ---- 유튜브에 묻기 ---------------------------------------------------------------


def _ydl(**extra) -> yt_dlp.YoutubeDL:
    return yt_dlp.YoutubeDL({
        "quiet": True, "no_warnings": True, "no_color": True, "noprogress": True, "socket_timeout": 20, "retries": 2,
        "cachedir": False, "noplaylist": True, "js_runtimes": {}, **extra})


def _translate(message: str) -> IgError:
    msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[^\s:]+:\s*)?", "", message).strip()
    low = msg.lower()
    if "not a bot" in low or "429" in low or "too many requests" in low or "rate-limit" in low:
        return IgError("유튜브가 요청을 잠시 막았어요. 몇 시간 뒤에 다시 시도해 주세요.", 429, msg)
    if "confirm your age" in low or "age-restricted" in low:
        return IgError("나이 확인이 필요한 영상이라 받을 수 없어요.", 403, msg)
    if "members" in low and ("join" in low or "only" in low):
        return IgError("채널 멤버십 회원만 볼 수 있는 영상이에요.", 403, msg)
    if "private" in low:
        return IgError("비공개 영상이에요.", 403, msg)
    if "premieres in" in low or "will begin" in low:
        return IgError("아직 공개되지 않은 영상이에요.", 409, msg)
    if "requested format" in low or "no video formats" in low:
        return IgError("받을 수 있는 화질이 없어요.", 502, msg)
    if "404" in low or "unavailable" in low or "not available" in low or "does not exist" in low or "removed" in low:
        return IgError("영상을 찾을 수 없어요. 삭제되었거나 볼 수 없는 영상이에요.", 404, msg)
    if any(k in low for k in ("timed out", "resolve", "connection", "network")):
        return IgError("유튜브에 연결하지 못했어요.", 503, msg)
    return IgError("유튜브에서 가져오지 못했어요.", 502, msg)


def list_posts(name: str, kind: str) -> dict:
    """채널의 한 종류를 최신순으로. {"title", "uploader", "posts": [...]}. 그 종류가 없는 채널이면 목록이 비어 있습니다."""
    tab, playlist = KINDS[kind]
    try:
        # approximate_date: 목록에 적힌 "3일 전" 같은 글로 날짜를 짐작합니다. 정확한 시각은 아래에서 채웁니다.
        with _ydl(extract_flat=True, playlistend=PAGE_SIZE, noplaylist=False,
                  extractor_args={"youtubetab": {"approximate_date": [""]}}) as ydl:
            info = ydl.extract_info(f"{channel_url(name)}/{tab}", download=False)
    except DownloadError as e:
        if "does not have a" in str(e):
            return {"title": "", "uploader": "", "posts": []}
        error = _translate(str(e))
        raise IgError(NOT_FOUND, 404, error.detail) if error.status == 404 else error from e
    entries = [e for e in (info or {}).get("entries") or [] if e and re.fullmatch(_ID, e.get("id") or "")]
    times = _times(playlist, info.get("channel_id")) if entries else {}
    return {"title": info.get("channel") or "", "uploader": _name_from(info), "posts": [_post(e, kind, times) for e in entries]}


def _post(e: dict, kind: str, times: dict[str, int]) -> dict:
    thumb = igdl._small_thumbnail(e) or {}
    return {
        "code": "yt_" + e["id"], "time": times.get(e["id"]) or int(e.get("timestamp") or 0), "kind": kind,
        "title": (e.get("title") or "")[:120], "thumb": thumb.get("url") or f"https://i.ytimg.com/vi/{e['id']}/hqdefault.jpg",
        "duration": int(e.get("duration") or 0),
        "wait": e.get("live_status") in ("is_upcoming", "is_live", "post_live"),  # 끝나거나 공개된 뒤에 받습니다
    }


def open_list(name: str, kind: str) -> tuple[dict, Iterator[dict]]:
    """채널의 한 종류를 끝까지 볼 수 있는 목록. 꺼내는 만큼만 유튜브에 묻습니다."""
    tab, playlist = KINDS[kind]
    ydl = _ydl(extract_flat=True, noplaylist=False, extractor_args={"youtubetab": {"approximate_date": [""]}})
    try:
        info = ydl.extract_info(f"{channel_url(name)}/{tab}", download=False, process=False) or {}
    except YoutubeDLError as e:
        if "does not have a" in str(e):
            return {}, iter(())
        error = _translate(str(e))
        raise IgError(NOT_FOUND, 404, error.detail) if error.status == 404 else error from e
    times = _times(playlist, info.get("channel_id"))
    return info, (_post(e, kind, times) for e in info.get("entries") or () if e and re.fullmatch(_ID, e.get("id") or ""))


def _times(playlist: str, channel_id: str | None) -> dict[str, int]:
    """영상 번호 → 올린 시각. 화면에 보여 주는 용도라 실패해도 그냥 넘어갑니다."""
    if not (channel_id or "").startswith("UC"):
        return {}
    try:
        text = requests.get(f"{BASE}/feeds/videos.xml", params={"playlist_id": playlist + channel_id[2:]}, timeout=10,
                            headers={"User-Agent": igdl.USER_AGENT}).text
        found = re.findall(rf"<yt:videoId>({_ID})</yt:videoId>.*?<published>([^<]+)</published>", text, re.S)
        return {i: int(datetime.fromisoformat(t).timestamp()) for i, t in found}
    except (requests.RequestException, ValueError):
        return {}


# ---- 영상 하나 ------------------------------------------------------------------


def _extract(ydl: yt_dlp.YoutubeDL, url: str) -> dict:
    info = ydl.extract_info(f"{BASE}/watch?v={code_of(url)[3:]}", download=False)
    if not info:
        raise IgError("영상 정보를 가져오지 못했어요.", 502)
    if info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
        raise IgError("아직 끝나지 않은 라이브나 공개 전인 영상이에요. 끝난 뒤에 받아 주세요.", 409)
    return info


def _thumbnail(info: dict) -> str:
    return f"https://i.ytimg.com/vi/{info['id']}/hqdefault.jpg"  # 모든 영상에 항상 있는 크기


def get_post(url: str) -> dict:
    """화면에 보여 줄 영상 정보(igdl.get_post와 같은 모양)."""
    try:
        with _ydl(format=choose(HEIGHTS[0])) as ydl:
            info = _extract(ydl, url)
    except DownloadError as e:
        raise _translate(str(e)) from e
    return {
        "url": f"{BASE}/watch?v={info['id']}", "code": "yt_" + info["id"], "title": info.get("title"), "uploader": _name_from(info),
        "caption": info.get("title"),
        "items": [{"index": 1, "kind": "video", "thumbnail": _thumbnail(info), "width": info.get("width"),
                   "height": info.get("height"), "duration": info.get("duration")}],
    }


def choose(height: int):
    """폰의 갤러리에서 재생되고 다시 압축하지 않아도 합칠 수 있는 형식(H.264 + AAC) 중 고른 화질 이하의 가장 좋은 것."""
    def short(f):  # 세로 영상(쇼츠)은 너비가 화질입니다
        return min(f.get("width") or 0, f.get("height") or 0)

    def pick(ctx):
        direct = [f for f in ctx["formats"] if f.get("protocol") == "https"]
        videos = [f for f in direct if str(f.get("vcodec")).startswith("avc1") and f.get("acodec") == "none"]
        videos = [f for f in videos if short(f) <= height] or sorted(videos, key=short)[:1]
        # 더빙된 소리가 여러 개면 원래 언어가 우선이고, 음량을 고른 것(drc)은 뒤로 미룹니다.
        audios = [f for f in direct if str(f.get("acodec")).startswith("mp4a") and f.get("vcodec") == "none"]
        if videos and audios:
            yield max(videos, key=lambda f: (short(f), f.get("fps") or 0, f.get("tbr") or 0))
            yield max(audios, key=lambda f: (f.get("language_preference") or -1, "drc" not in f["format_id"], f.get("abr") or 0))
            return
        both = [f for f in direct if f.get("ext") == "mp4" and "none" not in (f.get("vcodec"), f.get("acodec"))]
        if both:
            yield max(both, key=lambda f: (short(f) <= height, short(f)))

    return pick


def fetch(url: str, dest: Path, height: int = 0) -> dict:
    """영상을 dest에 받습니다. {"video": 파일, "audio": 따로 받은 소리 파일(없으면 None), "title", "uploader", "thumb_url"}"""
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with _ydl(format=choose(height or HEIGHTS[0]), outtmpl=str(dest / "%(format_id)s.%(ext)s")) as ydl:
            info = _extract(ydl, url)
            picked = list(choose(height or HEIGHTS[0])(info))
            # 따로 받은 파일, 합친 파일, 갤러리에 넣는 파일이 잠깐 함께 있어야 합니다.
            size = sum(f.get("filesize") or f.get("filesize_approx") or 0 for f in picked)
            if shutil.disk_usage(dest).free < size * 3 + (200 << 20):
                raise IgError("폰에 남은 공간이 모자라요.", 507, f"필요한 크기 약 {size * 3 >> 20}MB")
            ydl.process_ie_result(info, download=True)
    except DownloadError as e:
        raise _translate(str(e)) from e
    files = {("audio" if f.get("vcodec") == "none" else "video"): dest / f"{f['format_id']}.{f['ext']}" for f in picked}
    if "video" not in files or not all(p.is_file() for p in files.values()):
        raise IgError("받을 수 있는 화질이 없어요.", 502, f"형식 {[f.get('format_id') for f in info.get('formats') or []][:40]}")
    return {"video": files["video"], "audio": files.get("audio"), "title": info.get("title") or "", "uploader": _name_from(info),
            "thumb_url": _thumbnail(info)}


def file_name(title: str, code: str) -> str:
    """갤러리에서 알아보기 쉽게 제목을 넣은 파일 이름."""
    clean = " ".join(re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', " ", unicodedata.normalize("NFC", title)).split()).strip(". ")
    while len(clean.encode("utf-8")) > 150:  # 안드로이드의 파일 이름은 255바이트까지
        clean = clean[:-1]
    return f"{clean.strip()} [{code[3:]}].mp4".strip()
