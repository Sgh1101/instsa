"""자동 저장: 정해 둔 계정에 새 글이 올라왔는지 확인하고, 받을 글의 목록을 관리합니다(안드로이드 앱 전용).

순서를 돌리고 갤러리에 넣는 일은 자바(WatchJobService)가 하고, 여기서는 무엇을 받을지와 언제 멈출지를 정합니다.

새 글 목록은 인스타그램의 비공개 API로만 볼 수 있어서, 로그인한 계정이 제한될 위험이 있습니다. 그래서
- 한 번 확인할 때 프로필 페이지를 한 번 열고, 계정마다 보통 요청 한 번(목록 첫 쪽, 릴스 탭도 보면 두 번)만 보내고,
- 요청 제한·로그인·본인 확인 요구가 나오면 인스타그램 전체를 멈춥니다. 사용자가 다시 시작하기 전에는 아무 요청도 보내지 않습니다.

유튜브 채널(이름이 yt:로 시작)은 로그인 없이 확인하고, 인스타그램이 멈춰 있어도 계속합니다.
"""
from __future__ import annotations

import copy
import html
import json
import math
import re
import threading
import time
import unicodedata
from contextlib import contextmanager
from urllib.parse import urlencode, urlparse

import requests

import igdl
import youtube
from igdl import IgError

BASE = "https://www.instagram.com"
APP_ID = "936619743392459"  # 인스타그램 웹이 쓰는 앱 번호(yt-dlp와 같은 값)

MAX_ACCOUNTS = 5  # 인스타그램 계정 수
MAX_CHANNELS = 10  # 유튜브 채널 수
KEEP_LATEST = 24  # 계정마다 화면에 보여 줄 최근 글 수
PAGE_SIZE = 12
PAGE_KEEP = 30 * 60  # 페이지에서 얻은 값을 다시 쓰는 시간(초)
MAX_PAGES = 3  # 한 번에 넘겨 볼 목록 쪽수. 보통은 첫 쪽에서 끝납니다.
PAGE_GAP = 3  # 목록 요청 사이에 쉬는 시간(초)
MAX_TRIES = 3  # 이만큼 실패한 글은 포기합니다.
KEEP_SEEN = 200  # 계정마다 기억할 '이미 본 글' 수
OFF_GRACE = 24 * 3600  # 이보다 오래 꺼 두었다가 켜면, 켠 뒤에 올라온 글만 받습니다.
MANUAL_GAP = 10 * 60  # '지금 확인'을 다시 누를 수 있기까지의 시간(초)

HOURS = (3, 6, 12, 24)  # 고를 수 있는 확인 간격(시간)
DEFAULT_HOURS = 6

MINUTES = (0, 3, 10, 30, 60, 180)  # 유튜브 영상 길이 제한(분). 0이면 제한 없음

FOLDERS = ("auto", "dcim", "download")  # Movies·Pictures / DCIM / Download

# 인스타그램 웹이 목록을 읽을 때 쓰는 요청의 이름과 번호. 번호는 가끔 바뀌어서, 페이지의 스크립트에서 새 번호를 찾으면 그것을 씁니다.
POSTS_QUERY = "PolarisProfilePostsTabContentQuery_connection"
REELS_QUERY = "PolarisProfileReelsTabContentQuery_connection"
QUERIES = {POSTS_QUERY: "28544666141895803", REELS_QUERY: "29285972954340351"}
SCRIPTS = "https://static.cdninstagram.com/rsrc.php/"
CODE_ABC = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

NOT_FOUND = "계정을 찾지 못했어요. 이름을 확인해 주세요."
CHANGED = "인스타그램 응답 형식이 바뀐 것 같아요. 앱 업데이트가 필요해요."
EMPTY = "게시물이 보이지 않아요. 비공개 계정이면 로그인한 계정으로 팔로우해 주세요."
REELS_FAILED = "릴스 탭을 확인하지 못했어요. 일반 게시물은 그대로 받아요."
PRIVATE = "비공개 계정이에요. 로그인한 계정으로 팔로우하면 받을 수 있어요."

# 멈춘 이유(알림에도 씀), 다시 시작하는 방법, 버튼 이름
PAUSES = {
    "login": ("인스타그램 로그인이 풀렸어요.", "부계정으로 다시 로그인하면 이어서 받아요.", "로그인"),
    "limit": ("인스타그램이 요청을 제한했어요.", "하루쯤 쉬었다가 다시 시작하는 편이 안전해요.", "다시 시작"),
    "verify": ("인스타그램이 본인 확인을 요청했어요.", "인스타그램 앱에서 확인을 마친 뒤 다시 시작해 주세요.", "다시 시작"),
}

# 계정 하나의 기록
_ACCOUNT = {
    "name": "", "id": "", "album": "", "folder": FOLDERS[0], "photos": False, "reels": False, "on": True,
    "start": 0,  # 이 시각 뒤에 올라온 글만 받습니다
    "reels_start": 0,  # 릴스 탭은 켠 뒤에 올라온 것만 받습니다
    "off_at": 0, "checked": 0, "saved_at": 0, "error": "",
    "detail": "",  # 마지막 오류의 원문. 앱을 닫아도 남아서 문제 진단에 나옵니다
    "queue": [],  # 아직 받지 못한 새 글: {"code", "video", "tries"}
    "seen": [],  # 이미 살펴본 글의 코드(받았든 안 받았든)
    "latest": [],  # 마지막으로 확인했을 때의 최근 글(화면에 보여 주는 용도)
    # 아래는 유튜브 채널에만 씁니다
    "kinds": ["shorts", "videos"], "height": youtube.HEIGHTS[0], "minutes": 60, "title": "", "uploader": "",
    "based": [],  # 지금까지 올라온 것을 '이미 본 글'로 적어 둔 종류. 그 뒤에 올라온 것만 받습니다
    "waiting": [],  # 라이브 중이거나 공개 전이라 끝나기를 기다리는 영상
}

_LOCK = threading.Lock()
_running = False
_paused_before = False  # 이번 확인을 시작할 때 이미 멈춰 있었는가(같은 알림을 되풀이하지 않으려고)
_page = None  # 마지막으로 연 프로필 페이지에서 얻은 값(목록 요청에 필요). 저장하지 않습니다
_scans: dict[str, tuple] = {}  # 요청 이름 → (찾은 시각, 찾은 번호와 추가 항목). 실패해도 계정마다 다시 찾지 않으려고
_removed = None  # 방금 지운 계정과 그 자리('되돌리기'용)


class FieldError(IgError):
    """입력칸 하나에 대한 오류. 화면이 그 칸 바로 아래에 보여 줍니다."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


class Pause(Exception):
    """더 요청하면 계정이 위험해지는 응답. 자동 저장 전체를 멈춥니다."""

    def __init__(self, reason: str, detail: str):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


# ---- 상태(watch.json) --------------------------------------------------------


def _path():
    return igdl.data_dir() / "watch.json"


def _load() -> dict:
    try:
        d = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict) or not isinstance(d.get("accounts"), list):
        d = {"accounts": []}
    # 다음 버전에서 항목이 늘어도 예전 파일을 그대로 읽을 수 있게 기본값을 채웁니다.
    accounts = [copy.deepcopy(_ACCOUNT) | a for a in d["accounts"] if isinstance(a, dict) and a.get("name")]
    return {"accounts": accounts, "wifi": bool(d.get("wifi", True)), "paused": d.get("paused") or "",
            "hours": d["hours"] if d.get("hours") in HOURS else DEFAULT_HOURS,
            "queries": d["queries"] if isinstance(d.get("queries"), dict) else {}}


@contextmanager
def _edit():
    """상태를 읽어서 고치고 저장합니다. 인스타그램에 요청하는 동안에는 잡고 있지 마세요."""
    with _LOCK:
        state = _load()
        yield state
        igdl.write_private_json(_path(), state)


def _find(state: dict, name: str) -> dict | None:
    return next((a for a in state["accounts"] if a["name"] == name), None)


def is_channel(name: str) -> bool:
    return name.startswith(youtube.PREFIX)


def profile_url(name: str) -> str:
    return youtube.channel_url(name) if is_channel(name) else f"{BASE}/{name}/"


def label(name: str) -> str:
    return "@" + name.removeprefix(youtube.PREFIX).split("/")[-1] + (" (유튜브)" if is_channel(name) else "")


def _logged_in() -> bool:
    return bool(igdl.cookies_status()["configured"])


def status() -> dict:
    """화면에 보여 줄 상태."""
    state = _load()
    shown = ("name", "album", "folder", "photos", "reels", "on", "error", "saved_at", "kinds", "height", "minutes", "title", "uploader")
    pause = PAUSES.get(state["paused"])
    return {
        "accounts": [{k: a[k] for k in shown} for a in state["accounts"]],
        "max": MAX_ACCOUNTS,
        "max_channels": MAX_CHANNELS,
        "wifi": state["wifi"],
        "hours": state["hours"],
        "login": _logged_in(),
        "running": _running,
        "checked": max((a["checked"] for a in state["accounts"]), default=0),
        "paused": {"why": state["paused"], "reason": pause[0], "advice": pause[1], "button": pause[2]} if pause else None,
    }


def feed() -> list[dict]:
    """등록한 계정들의 최근 글(최신순). 마지막 확인 때 받아 둔 목록이라 여기서는 아무 데도 요청하지 않습니다."""
    done = igdl._load_library()["saved"]
    items: dict[str, dict] = {}
    for account in _load()["accounts"]:
        for post in account["latest"]:
            file = done.get(post["code"], {})
            items.setdefault(post["code"], post | {
                "name": account["name"], "url": igdl.page_url(post["code"]), "saved": bool(file),
                "thumb": "/api/thumb?" + urlencode({"u": post["thumb"]}) if post["thumb"] else ""})
    return sorted(items.values(), key=lambda p: p["time"], reverse=True)


# ---- 설정 바꾸기 ---------------------------------------------------------------

_NAME_RE = re.compile(r"[a-z0-9_.]{1,30}")
_LINK_RE = re.compile(r"(?:https?://)?(?:www\.|m\.)?instagram\.com/\S*", re.IGNORECASE)
_NOT_ACCOUNTS = {"p", "reel", "reels", "tv", "explore", "stories", "accounts", "direct", "about", "web", "api"}
_ALBUM_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')


def parse_name(text: str) -> str:
    """계정 이름, @이름, 프로필 링크(공유 문구 속 링크 포함) → 소문자 계정 이름."""
    text = (text or "").strip()
    link = _LINK_RE.search(text)
    if link:
        url = link[0] if "://" in link[0] else "https://" + link[0]
        name = urlparse(url).path.strip("/").split("/")[0].lower()
        if not name or name in _NOT_ACCOUNTS:
            raise FieldError("name", "게시물이 아니라 프로필 링크를 넣어 주세요.")
    else:
        name = text.removeprefix("@").lower()
    if not _NAME_RE.fullmatch(name) or name in _NOT_ACCOUNTS or not name.strip("."):
        raise FieldError("name", "계정 이름은 영어, 숫자, 밑줄(_), 마침표(.)로 적어 주세요.")
    return name


def parse_channel(text: str) -> str:
    """유튜브 채널 링크나 @핸들 → 'yt:…' 이름."""
    name = youtube.parse_channel(text)
    if not name:
        raise FieldError("name", "영상이 아니라 채널 링크를 넣어 주세요. 예: youtube.com/@이름" if "/" in (text or "")
                         else "채널 주소에 있는 @이름을 그대로 적어 주세요.")
    return name


def clean_album(text: str, default: str) -> str:
    """앨범(=폴더) 이름. 비워 두면 계정 이름을 씁니다."""
    album = unicodedata.normalize("NFC", " ".join((text or "").split())).rstrip(".")
    album = album or default.strip(".")
    if _ALBUM_BAD.search(album):
        raise FieldError("album", '앨범 이름에서 \\ / : * ? " < > | 기호를 빼 주세요.')
    if album.startswith("."):
        raise FieldError("album", "앨범 이름은 마침표가 아닌 글자로 시작해 주세요.")
    if len(album) > 40:
        raise FieldError("album", "앨범 이름은 40자까지 쓸 수 있어요.")
    return album


def _options(args: dict, name: str) -> dict:
    folder = args.get("folder")
    where = {
        "album": clean_album(args.get("album"), name.removeprefix(youtube.PREFIX).split("/")[-1]),
        "folder": folder if folder in FOLDERS else FOLDERS[0],
    }
    if is_channel(name):
        kinds = [k for k in youtube.KINDS if k in (args.get("kinds") or [])]
        if not kinds:
            raise FieldError("kinds", "받을 영상 종류를 하나 이상 켜 주세요.")
        height, minutes = args.get("height"), args.get("minutes")
        return where | {"kinds": kinds, "height": height if height in youtube.HEIGHTS else youtube.HEIGHTS[0],
                        "minutes": minutes if minutes in MINUTES else _ACCOUNT["minutes"]}
    return where | {
        "photos": bool(args.get("photos")),
        "reels": bool(args.get("reels")),
    }


def _add(args: dict) -> dict:
    text = args.get("name")
    name = parse_channel(text) if args.get("site") == "youtube" or youtube.is_link(text) else parse_name(text)
    options = _options(args, name)
    with _edit() as state:
        if _find(state, name):
            raise FieldError("name", "이미 자동 저장하고 있는 계정이에요.")
        same = sum(is_channel(a["name"]) == is_channel(name) for a in state["accounts"])
        if is_channel(name) and same >= MAX_CHANNELS:
            raise FieldError("name", f"채널은 {MAX_CHANNELS}개까지 넣을 수 있어요. 하나를 빼고 추가해 주세요.")
        if not is_channel(name) and same >= MAX_ACCOUNTS:
            raise FieldError("name", f"인스타그램 계정은 {MAX_ACCOUNTS}개까지 넣을 수 있어요. 하나를 빼고 추가해 주세요.")
        state["accounts"].append(copy.deepcopy(_ACCOUNT) | {"name": name, "start": int(time.time()), **options})
    return {"name": name}


def _existing(state: dict, args: dict) -> dict:
    account = _find(state, args.get("name"))
    if account is None:
        raise IgError("목록에 없는 계정이에요.", 404)
    return account


def _update(args: dict) -> None:
    with _edit() as state:
        account = _existing(state, args)
        options = _options(args, account["name"])
        if options.get("reels") and not account["reels"]:
            account["reels_start"] = int(time.time())
        account.update(options)
        if is_channel(account["name"]):  # 껐다가 나중에 다시 켠 종류는 그때부터 올라온 것만 받습니다
            account["based"] = [k for k in account["based"] if k in account["kinds"]]
            return
        if not account["photos"]:  # 사진을 끄면, 기다리던 사진 글도 받지 않습니다
            account["queue"] = [q for q in account["queue"] if q["video"]]


def _toggle(args: dict) -> None:
    now = int(time.time())
    with _edit() as state:
        account = _existing(state, args)
        on = bool(args.get("on"))
        if on and not account["on"] and now - account["off_at"] > OFF_GRACE:
            # 오래 꺼 두었으면 그동안 쌓인 글을 한꺼번에 받지 않습니다. 실수로 껐다 켠 정도면 이어서 받습니다.
            account.update(start=now, queue=[], based=[], waiting=[])
        if account["on"] and not on:
            account["off_at"] = now
        account["on"] = on


def _remove(args: dict) -> None:
    global _removed
    with _edit() as state:
        account = _existing(state, args)
        _removed = (state["accounts"].index(account), account)
        state["accounts"].remove(account)


def _undo_remove(args: dict) -> None:
    global _removed
    with _edit() as state:
        if _removed and not _find(state, _removed[1]["name"]) and len(state["accounts"]) < MAX_ACCOUNTS + MAX_CHANNELS:
            state["accounts"].insert(*_removed)
        _removed = None


def _set_wifi(args: dict) -> None:
    with _edit() as state:
        state["wifi"] = bool(args.get("on"))


def _set_hours(args: dict) -> None:
    if args.get("hours") not in HOURS:
        raise IgError("고를 수 없는 간격이에요.", 400)
    with _edit() as state:
        state["hours"] = args["hours"]


def _resume(args: dict) -> None:
    with _edit() as state:
        state["paused"] = ""


_ACTIONS = {"add": _add, "update": _update, "toggle": _toggle, "remove": _remove, "undo_remove": _undo_remove,
            "wifi": _set_wifi, "hours": _set_hours, "resume": _resume}


def action(kind: str, args_json: str = "{}") -> dict:
    """화면의 설정 변경. {"ok", "state"}에, 실패하면 "error"와 "field"(문제가 있는 입력칸)를 더해 돌려줍니다."""
    try:
        extra = _ACTIONS[kind](json.loads(args_json or "{}")) or {}
        return {"ok": True, **extra, "state": status()}
    except IgError as e:
        return {"ok": False, "error": e.message, "field": getattr(e, "field", ""), "state": status()}


# ---- 확인하기(WatchJobService가 순서대로 부름) -----------------------------------------


def errors() -> list[dict]:
    """계정마다 마지막 오류(문제 진단용)."""
    return [{k: a[k] for k in ("name", "error", "detail")} for a in _load()["accounts"] if a["error"]]


def plan() -> dict:
    """주기 확인을 걸어 둘 필요가 있는지와 간격, 네트워크 조건."""
    state = _load()
    return {"active": any(a["on"] for a in state["accounts"]), "wifi": state["wifi"], "hours": state["hours"]}


def wait_reason() -> dict:
    """'지금 확인'을 지금 할 수 없는 이유. 할 수 있으면 빈 문자열."""
    state = _load()
    left = max((a["checked"] for a in state["accounts"]), default=0) + MANUAL_GAP - time.time()
    channels = any(a["on"] and is_channel(a["name"]) for a in state["accounts"])
    if _running:
        reason = "이미 확인하고 있어요."
    elif not channels and not _logged_in():
        reason = "먼저 인스타그램에 로그인해 주세요."
    elif not channels and state["paused"]:
        reason = "멈춘 자동 저장을 먼저 다시 시작해 주세요."
    elif not any(a["on"] for a in state["accounts"]):
        reason = "켜 둔 계정이 없어요."
    elif 0 < left <= MANUAL_GAP:
        reason = f"방금 확인했어요. {math.ceil(left / 60)}분 뒤에 다시 확인할 수 있어요."
    else:
        reason = ""
    return {"reason": reason, "wifi": state["wifi"]}


def begin() -> list[str]:
    """이번에 확인할 계정들. 인스타그램이 멈춰 있거나 로그인이 없으면 유튜브 채널만 남습니다."""
    global _running, _paused_before
    state = _load()
    _running = True
    _paused_before = bool(state["paused"])
    instagram = not _paused_before and _logged_in()
    # 지난번에 시간이 모자라 못 본 계정이 있으면 먼저 봅니다.
    return [a["name"] for a in sorted(state["accounts"], key=lambda a: a["checked"])
            if a["on"] and (instagram or is_channel(a["name"]))]


def end() -> dict:
    """확인을 끝냅니다. 이번에 새로 멈췄으면 그 이유를 돌려줍니다."""
    global _running
    _running = False
    pause = PAUSES.get(_load()["paused"])
    return {"reason": pause[0] if pause and not _paused_before else ""}


def _ready(name: str) -> dict | None:
    """지금 요청을 보내도 되는 계정이면 그 기록. 끄거나 뺐거나, 전체가 멈췄거나, 로그인이 없으면 None."""
    state = _load()
    account = _find(state, name)
    if account and account["on"] and (is_channel(name) or (not state["paused"] and _logged_in())):
        return account
    return None


def check(name: str) -> dict:
    """계정 하나에 새 글이 있는지 보고 받을 글을 돌려줍니다. {"posts": [코드]}에, 실패하면 "error", 전체를 멈췄으면 "stop"."""
    account = _ready(name)
    if account is None:
        return {"posts": []}
    if is_channel(name):
        return _check_channel(name, account)
    reels_error = None
    shown: dict[str, dict] = {}  # 목록에서 본 글 전부(화면에 보여 주는 용도)
    try:
        try:
            who = {"name": name, "id": account["id"]}
            if not who["id"]:
                who["id"] = _user_id(name)
            found = _list((_posts_page, _old_posts_page), who, account["seen"], account["start"], shown)
            if account["reels"]:
                time.sleep(PAGE_GAP)
                try:
                    reels = _list((_reels_page, _old_reels_page), who, account["seen"],
                                  max(account["start"], account["reels_start"]), shown)
                    found = sorted({p["code"]: p for p in reels + found}.values(), key=lambda p: p["time"])
                except IgError as e:  # 릴스 탭만 안 되면 일반 게시물은 그대로 받습니다
                    reels_error = e
        except (Pause, IgError):
            raise
        except Exception as e:  # 한 계정의 뜻밖의 응답 때문에 다른 계정까지 못 보는 일이 없게
            raise IgError("확인하다가 예상치 못한 오류가 났어요.", 500, f"{type(e).__name__}: {e}") from e
    except Pause as e:
        with _edit() as state:
            state["paused"] = e.reason
        return {"stop": True, "posts": [], "error": PAUSES[e.reason][0], "detail": e.detail}
    except IgError as e:
        with _edit() as state:
            if current := _find(state, name):
                current.update(error=e.message, detail=e.detail)
        return {"posts": [], "error": e.message, "detail": e.detail}

    with _edit() as state:
        current = _find(state, name)
        if current is None:  # 확인하는 사이에 목록에서 뺐음
            return {"posts": []}
        for post in found:
            if post["code"] in current["seen"]:
                continue
            current["seen"].append(post["code"])
            if (post["video"] or current["photos"]) and not igdl.is_saved(post["code"]):
                current["queue"].append({"code": post["code"], "video": post["video"], "tries": 0})
        reels_detail = f"{reels_error.message} {reels_error.detail}".strip() if reels_error else ""
        current.update(id=who["id"], checked=int(time.time()), error=REELS_FAILED if reels_error else "", detail=reels_detail,
                       seen=current["seen"][-KEEP_SEEN:],
                       latest=sorted(shown.values(), key=lambda p: p["time"], reverse=True)[:KEEP_LATEST])
        result = {"posts": [q["code"] for q in current["queue"]]}
    if reels_error:
        result |= {"error": REELS_FAILED, "detail": reels_detail}
    return result


def _check_channel(name: str, account: dict) -> dict:
    """유튜브 채널 하나. 종류마다 목록을 한 번씩 봅니다."""
    lists = {}
    try:
        for kind in account["kinds"]:
            if lists:
                time.sleep(1)
            lists[kind] = youtube.list_posts(name, kind)
    except Exception as e:
        error = e if isinstance(e, IgError) else IgError("확인하다가 예상치 못한 오류가 났어요.", 500, f"{type(e).__name__}: {e}")
        with _edit() as state:
            if current := _find(state, name):
                current.update(error=error.message, detail=error.detail)
        return {"posts": [], "error": error.message, "detail": error.detail}

    with _edit() as state:
        current = _find(state, name)
        if current is None:
            return {"posts": []}
        fresh = []
        for kind, found in lists.items():
            if kind not in current["kinds"]:  # 확인하는 사이에 껐음
                continue
            first = kind not in current["based"]  # 처음 보는 종류면 지금 있는 것은 모두 옛 글로 칩니다
            newest = True
            for post in found["posts"]:
                code = post["code"]
                if code in current["seen"]:
                    newest = False
                elif post["wait"]:
                    current["waiting"] = [*(c for c in current["waiting"] if c != code), code][-20:]
                elif first:
                    fresh.append((post, False))
                elif newest or code in current["waiting"]:
                    # 이미 본 글보다 뒤에 있는 것은 새 글이 아니라, 다른 글이 지워져 밀려 올라온 옛 글입니다.
                    fresh.append((post, not current["minutes"] or post["duration"] <= current["minutes"] * 60))
            if first:
                current["based"].append(kind)
        for post, wanted in sorted(fresh, key=lambda f: f[0]["time"]):
            current["seen"].append(post["code"])
            current["waiting"] = [c for c in current["waiting"] if c != post["code"]]
            if wanted and not igdl.is_saved(post["code"]):
                current["queue"].append({"code": post["code"], "video": True, "tries": 0})
        latest = [{k: p[k] for k in ("code", "time", "kind", "title", "thumb")} for found in lists.values() for p in found["posts"]]
        known = next((found for found in lists.values() if found["uploader"]), None)
        if known:
            current.update(title=known["title"], uploader=known["uploader"])
        current.update(checked=int(time.time()), error="", detail="", seen=current["seen"][-KEEP_SEEN:],
                       latest=sorted(latest, key=lambda p: p["time"], reverse=True)[:KEEP_LATEST])
        return {"posts": [q["code"] for q in current["queue"]]}


def target(name: str, code: str = "") -> dict:
    """글을 받기 직전에 부릅니다. 저장할 곳을 돌려주고, 그사이 계정을 끄거나 뺐으면 비어 있습니다."""
    account = _ready(name)
    if account is None:
        return {}
    if is_channel(name):
        # 큰 영상은 받다가 안드로이드가 앱을 끌 수 있어서, 끝난 뒤가 아니라 시작할 때 횟수를 셉니다.
        with _edit() as state:
            for q in (_find(state, name) or {"queue": []})["queue"]:
                q["tries"] += q["code"] == code
    where = {k: account[k] for k in ("album", "folder", "photos")}
    if is_channel(name):
        where["height"] = account["height"]
    return where | ({"url": igdl.page_url(code)} if code else {})


def saved(name: str, code: str, ok: bool, code_status: int = 0) -> dict:
    """글 하나를 받은 결과를 기록합니다. {"stop": 이번 확인을 여기서 끝낼지, "gave_up": 이 글을 포기했는지}"""
    gave_up = False
    with _edit() as state:
        if code_status == 429 and not is_channel(name):
            state["paused"] = "limit"
        account = _find(state, name)
        entry = next((q for q in account["queue"] if q["code"] == code), None) if account else None
        if entry and ok:
            account["queue"].remove(entry)
            account.update(saved_at=int(time.time()), error="")
        elif entry:
            entry["tries"] += not is_channel(name)  # 유튜브는 target에서 이미 셌습니다
            gave_up = entry["tries"] >= MAX_TRIES
            if gave_up:
                account["queue"].remove(entry)
            account["error"] = "받지 못한 새 게시물이 있어요." if gave_up else "새 게시물을 받지 못했어요. 다음 확인 때 다시 받아요."
    # 401은 그 글만의 문제일 수 있어 전체를 멈추지는 않고 이번 확인만 끝냅니다.
    # 정말 로그인이 풀렸다면 다음 확인의 첫 요청(목록)에서 드러나 그때 멈춥니다.
    refused = code_status in (401, 429)
    if is_channel(name):  # 유튜브가 막으면 이 채널만 건너뜁니다
        return {"stop": False, "skip": refused, "gave_up": gave_up}
    return {"stop": refused, "gave_up": gave_up}


# ---- 인스타그램에 묻기 ------------------------------------------------------------


def _user_id(name: str) -> str:
    """계정 이름 → 번호. 페이지에 번호가 없으면 빈 문자열(게시물 목록은 이름만으로도 읽을 수 있음)."""
    text = _open_page(name)
    return _first(r'"profile_id\\*":\\*"(\d+)', text) or _first(r'profilePage_(\d+)', text)


def _open_page(name: str) -> str:
    """프로필 페이지를 열고, 목록 요청에 필요한 값을 챙겨 둡니다."""
    global _page
    text = _get(f"/{name}/", html=True)
    m = re.search(r'<script[^>]*\bid="__eqmc"[^>]*>(.*?)</script>', text, re.S)
    try:
        tokens = json.loads(m[1]) if m else {}
    except ValueError:
        tokens = {}
    viewer = re.search(r'"IG_USER_EIMU":"(\d+)"', text)
    if viewer and viewer[1] == "0" and not tokens.get("f"):
        raise Pause("login", f"/{name}/ 페이지가 로그인하지 않은 상태로 열림")
    lsd = tokens.get("l") or _first(r'"LSD",\[\],\{"token":"([^"]+)"', text)
    dtsg = tokens.get("f") or _first(r'"DTSGInitialData",\[\],\{"token":"([^"]+)"', text) or _first(
        r'"dtsg":\{"token":"([^"]+)"', text)
    _page = {"login": igdl.cookie_values().get("sessionid"), "at": time.time(), "lsd": lsd, "dtsg": dtsg,
             "viewer": viewer[1] if viewer else "0", "scripts": _script_urls(text)}
    # 진단용 요약. 토큰이나 로그인한 계정의 번호는 넣지 않습니다.
    title = html.unescape(_first(r"<title[^>]*>\s*([^<]*)", text)).strip()[:60]
    _page["about"] = (f"페이지 {len(text)}자, 제목 '{title}', 로그인 {'?' if not viewer else 'X' if viewer[1] == '0' else 'O'}, "
                      f"lsd {'O' if lsd else 'X'}, dtsg {'O' if dtsg else 'X'}, 스크립트 {len(_page['scripts'])}개, "
                      f"profile_id {text.count('profile_id')}번")
    return text


def _script_urls(text: str) -> list[str]:
    urls = re.findall(rf'(?:href|src)="({re.escape(SCRIPTS)}[^"]+)"', text)
    return [u for u in map(html.unescape, urls) if ".js" in u]


def _first(pattern: str, text: str) -> str:
    m = re.search(pattern, text)
    return m[1] if m else ""


def _tokens(name: str) -> dict:
    """목록 요청에 필요한 값. 같은 확인 안에서는 처음 연 페이지의 값을 계속 씁니다."""
    fresh = _page and _page["login"] == igdl.cookie_values().get("sessionid") and 0 <= time.time() - _page["at"] < PAGE_KEEP
    if not fresh:
        _open_page(name)
        time.sleep(PAGE_GAP)
    return _page


def _query_info(query: str, name: str, scripts: list[str]) -> dict:
    """요청 번호와 함께 보낼 추가 항목. 한 번 찾으면 그 번호가 거절될 때까지 다시 찾지 않습니다."""
    known = _load()["queries"].get(query)
    if known:
        return known
    if query in _scans and 0 <= time.time() - _scans[query][0] < PAGE_KEEP:
        return _scans[query][1]
    if query == REELS_QUERY:  # 릴스 요청에 필요한 것은 릴스 탭 페이지의 스크립트에만 있습니다
        time.sleep(PAGE_GAP)
        scripts = _script_urls(_get(f"/{name}/reels/", html=True)) + scripts
    # 스크립트는 로그인과 상관없는 공개 파일이라 쿠키 없이 받습니다.
    found: dict = {}
    for url in dict.fromkeys(scripts):
        if "doc" in found and "extra" in found:
            break
        try:
            text = requests.get(url, headers={"User-Agent": igdl.USER_AGENT}, timeout=20).text
        except requests.RequestException:
            continue
        at = text.find(f'__d("{query}_instagramRelayOperation"')
        if at >= 0 and (m := re.search(r'exports\s*=\s*"(\d+)"', text[at:at + 600])):
            found["doc"] = m[1]
        # 같은 요청의 모듈이 여럿이고 일부에는 추가 항목이 없으므로 모두 모읍니다.
        for listed in re.findall(rf'__d\("{query}(?:\.graphql|\$Parameters)",\[([^\]]*)\]', text):
            names = re.findall(r'"(\w+)\.relayprovider"', listed)
            if names:
                found["extra"] = names
    info = {"doc": found.get("doc", QUERIES[query]), "extra": found.get("extra", [])}
    if found:
        with _edit() as state:
            state["queries"][query] = info
    _scans[query] = (time.time(), info)
    return info


def _graphql(query: str, root: str, name: str, variables: dict) -> tuple[dict, str]:
    """목록 한 쪽을 {"items": [...]} 모양으로, 다음 쪽 표시와 함께 돌려줍니다."""
    page = _tokens(name)
    info = _query_info(query, name, page["scripts"])
    # 웹 화면이 켜 두는 기능 표시. 로그인한 사람은 검색 로봇이 아니므로 그것만 끕니다.
    flags = {f"__relay_internal__pv__{x}relayprovider": x != "PolarisSEOIsCrawler" for x in info["extra"]}
    form = {
        "av": page["viewer"], "__user": "0", "__a": "1", "__comet_req": "7", "dpr": "1",
        "fb_dtsg": page["dtsg"], "jazoest": "2" + str(sum(map(ord, page["dtsg"]))), "lsd": page["lsd"],
        "fb_api_caller_class": "RelayModern", "fb_api_req_friendly_name": query, "server_timestamps": "true",
        "variables": json.dumps(variables | flags, separators=(",", ":")), "doc_id": info["doc"],
    }
    try:
        data = _get("/graphql/query", form=form, headers={
            "X-FB-Friendly-Name": query, "X-Root-Field-Name": root, "X-FB-LSD": page["lsd"], "X-ASBD-ID": "359341",
            "Referer": f"{BASE}/{name}/"})
        box = data.get("data")
        box = box.get(root) if isinstance(box, dict) else None
        if isinstance(box, dict) and "edges" not in box:  # 릴스 목록은 한 겹 더 싸여 있습니다
            box = next((v for v in box.values() if isinstance(v, dict) and "edges" in v), None)
        if not isinstance(box, dict) or not isinstance(box.get("edges"), list):
            raise IgError(CHANGED, 502, f"{query} 항목: {sorted(data)[:20]}")
    except IgError as e:
        if e.status == 502:  # 요청 번호나 토큰이 낡았을 수 있으니 다음에는 새로 찾습니다
            global _page
            e.detail = f"{e.detail} [{page['about']}; 요청 번호 {info['doc']}, 추가 항목 {info['extra']}]"
            _page = None
            with _edit() as state:
                state["queries"].pop(query, None)
        raise
    paging = box.get("page_info") or {}
    return ({"items": [e.get("node") if isinstance(e, dict) else None for e in box["edges"]]},
            (paging.get("end_cursor") or "") if paging.get("has_next_page") else "")


def _posts_page(who: dict, cursor: str) -> tuple[dict, str]:
    """프로필 화면의 게시물 목록 한 쪽과 다음 쪽 표시(마지막이면 빈 문자열)."""
    data, cursor = _graphql(POSTS_QUERY, "xdt_api__v1__feed__user_timeline_graphql_connection", who["name"], {
        "after": cursor or None, "before": None, "first": PAGE_SIZE, "last": None, "username": who["name"],
        "data": {"count": PAGE_SIZE, "include_reel_media_seen_timestamp": True, "include_relationship_info": True,
                 "latest_besties_reel_media": True, "latest_reel_media": True},
        "include_multi_captions": True, "__relay_internal__pv__PolarisSEOIsCrawlerrelayprovider": False})
    if not data["items"]:
        raise IgError(EMPTY, 403) if who["id"] else IgError(NOT_FOUND, 502, "새 목록이 비어 있음")
    _learn_id(who, data["items"])
    return data, cursor


def _reels_page(who: dict, cursor: str) -> tuple[dict, str]:
    """릴스 탭 목록 한 쪽."""
    if not who["id"]:
        raise IgError("계정 번호를 알아내지 못했어요.", 404)
    data, cursor = _graphql(REELS_QUERY, "fetch__XDTUserDict", who["name"], {
        "after": cursor or None, "first": PAGE_SIZE, "id": who["id"],
        "data": {"include_feed_video": True, "page_size": PAGE_SIZE, "target_user_id": who["id"]}})
    return _unwrap(data), cursor


def _old_posts_page(who: dict, cursor: str) -> tuple[dict, str]:
    """예전 방식의 게시물 목록. 새 방식의 모양이 바뀌어 읽지 못할 때만 씁니다."""
    path = f"/api/v1/feed/user/{who['id']}/" if who["id"] else f"/api/v1/feed/user/{who['name']}/username/"
    data = _get(path, {"count": PAGE_SIZE, **({"max_id": cursor} if cursor else {})})
    _learn_id(who, data.get("items"))
    return data, (data.get("next_max_id") or "") if data.get("more_available") else ""


def _old_reels_page(who: dict, cursor: str) -> tuple[dict, str]:
    """예전 방식의 릴스 탭 목록."""
    form = {"target_user_id": who["id"], "page_size": str(PAGE_SIZE), "include_feed_video": "true"}
    data = _get("/api/v1/clips/user/", form=form | ({"max_id": cursor} if cursor else {}))
    paging = data.get("paging_info") or {}
    return _unwrap(data), (paging.get("max_id") or "") if paging.get("more_available") else ""


def _learn_id(who: dict, items) -> None:
    """번호를 아직 모르면 글쓴이 정보에서 알아냅니다. 함께 올린 글은 글쓴이가 다를 수 있어 이름을 확인합니다."""
    for item in items if isinstance(items, list) and not who["id"] else []:
        user = item.get("user") if isinstance(item, dict) else None
        if isinstance(user, dict) and str(user.get("username", "")).lower() == who["name"]:
            who["id"] = next((str(v) for v in (user.get("pk"), user.get("id")) if str(v).isdigit()), "")
            return


def _unwrap(data: dict) -> dict:
    """릴스는 글이 media 안에 싸여 있고, 종류가 빠져 있을 수 있습니다(모두 영상)."""
    if isinstance(data.get("items"), list):
        media = [i.get("media") if isinstance(i, dict) else None for i in data["items"]]
        data["items"] = [m | {"media_type": m.get("media_type") or 2} if isinstance(m, dict) else None for m in media]
    return data


def _list(readers, who: dict, seen: list[str], start: int, shown: dict | None = None) -> list[dict]:
    """새 방식으로 읽고, 응답을 알아볼 수 없을 때만 예전 방식으로 한 번 더 읽습니다."""
    failed = None
    for read_page in readers:
        if failed:
            time.sleep(PAGE_GAP)
        try:
            return _new_posts(lambda cursor: read_page(who, cursor), seen, start, shown)
        except IgError as e:
            if _page and _page["about"] not in e.detail and not failed:
                e.detail = f"{e.detail} [{_page['about']}]".strip()
            if e.status != 502:
                raise
            failed = IgError(failed.message, 502, f"{failed.detail} / {e.detail}") if failed else e
    raise failed


def _new_posts(read_page, seen: list[str], start: int, shown: dict | None = None) -> list[dict]:
    """start 뒤에 올라왔고 아직 살펴보지 않은 글(오래된 것부터). shown을 주면 목록에 있던 글을 모두 담아 줍니다."""
    found: dict[str, dict] = {}
    cursor = ""
    for page in range(MAX_PAGES):
        if page:
            time.sleep(PAGE_GAP)
        data, cursor = read_page(cursor)
        items = data.get("items")
        posts = [p for p in map(_post, items) if p] if isinstance(items, list) else []
        for item in items if shown is not None and isinstance(items, list) else []:
            if (p := _post(item)) and p["code"] not in shown:
                shown[p["code"]] = {k: p[k] for k in ("code", "time")} | _preview(item, p["video"])
        if not posts and (items or items is None):
            raise IgError(CHANGED, 502, f"항목: {sorted(data)[:20]}")
        if not posts and (data.get("user") or {}).get("is_private"):
            raise IgError(PRIVATE, 403)
        new = {p["code"]: p for p in posts if p["time"] > start and p["code"] not in seen}
        found.update(new)
        # 새 글이 아닌 것이 나오면 그 뒤는 볼 필요가 없습니다. 맨 앞에 고정한 글은 날짜 순서가 아니라서 빼고 봅니다.
        reached_old = any(p["code"] not in new for p in posts if not p["pinned"])
        if reached_old or not cursor:
            break
    return sorted(found.values(), key=lambda p: p["time"])


def _post(item) -> dict | None:
    """목록의 글 하나에서 필요한 것만. 모르는 모양이면 None."""
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item["code"]):  # 주소와 파일 이름에 쓰입니다
            return None
        media = item.get("carousel_media") or [item]
        return {
            "code": item["code"],
            "time": int(item.get("taken_at") or _time_of(item["code"])),
            "video": any(m.get("media_type") == 2 for m in media),  # 1: 사진, 2: 영상, 8: 여러 장
            "pinned": bool(item.get("timeline_pinned_user_ids") or item.get("clips_tab_pinned_user_ids")),
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _preview(item: dict, video: bool) -> dict:
    """화면에 보여 줄 종류, 글 첫머리, 미리보기 주소. 없으면 빈 문자열입니다(받는 데는 쓰지 않음)."""
    first = (item.get("carousel_media") or [item])[0]
    images = first.get("image_versions2") or item.get("image_versions2")
    images = images.get("candidates") if isinstance(images, dict) else None
    images = [i for i in images if isinstance(i, dict) and i.get("url")] if isinstance(images, list) else []
    caption = item.get("caption")
    text = caption.get("text") if isinstance(caption, dict) else ""
    return {"kind": "reel" if item.get("product_type") == "clips" else "video" if video else "photo", "title": str(text or "")[:120],
            "thumb": (igdl._small_thumbnail({"thumbnails": images}) or {}).get("url", "")}


def _time_of(code: str) -> int:
    """글의 코드에 들어 있는 올린 시각(릴스 목록에는 시각이 없을 수 있음)."""
    number = 0
    for c in code[:11]:  # 비공개 글의 코드는 뒤에 다른 값이 더 붙습니다
        number = number * 64 + CODE_ABC.index(c)
    return ((number >> 23) + 1314220021721) // 1000


def _get(path: str, params: dict | None = None, html: bool = False, form: dict | None = None, headers: dict | None = None):
    """로그인한 계정으로 요청 한 번(form을 주면 POST, 아니면 GET). 멈춰야 하는 응답이면 Pause, 그 밖의 실패는 IgError."""
    cookies = igdl.cookie_values()
    # 로그인한 계정의 번호(sessionid의 앞부분)도 웹 브라우저처럼 함께 보냅니다.
    cookies.setdefault("ds_user_id", re.split(r"%3A|:", cookies.get("sessionid", ""))[0])
    more = headers or {}
    headers = {
        "User-Agent": igdl.USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9",  # 오류 문구를 영어로 받아 원인을 구분합니다
        "Referer": BASE + "/",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    if html:
        # Sec-Fetch가 없으면 계정 번호가 빠진 빈 페이지가 옵니다.
        headers |= {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-User": "?1", "Sec-Fetch-Dest": "document"}
    else:
        headers |= {"Accept": "*/*", "X-IG-App-ID": APP_ID, "X-CSRFToken": cookies.get("csrftoken", ""),
                    "X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Dest": "empty"}
    if form:
        headers["Origin"] = BASE
    headers |= more
    try:
        r = requests.request("POST" if form else "GET", BASE + path, params=params, data=form, headers=headers, timeout=20,
                             allow_redirects=False)
    except requests.RequestException as e:
        raise IgError("인스타그램에 연결하지 못했어요.", 503, f"{type(e).__name__}: {e}") from e

    try:
        data = None if html else json.loads(r.text.removeprefix("for (;;);"))
    except ValueError:
        data = None
    message = _message(data) if isinstance(data, dict) else ""
    moved_to = urlparse(r.headers.get("Location", "")).path
    detail = f"HTTP {r.status_code} {path} {message or moved_to}".strip()
    hint = f"{message} {moved_to}".lower()
    if r.status_code == 429 or "few minutes" in hint or "rate limit" in hint or "feedback_required" in hint:
        raise Pause("limit", detail)
    if any(k in hint for k in ("challenge", "checkpoint", "suspended")):
        raise Pause("verify", detail)
    if "not authorized" in hint:
        raise IgError(PRIVATE, 403, detail)
    if r.status_code in (401, 403) or "login" in hint:
        raise Pause("login", detail)
    if r.status_code == 404 and html:  # 목록 주소의 404는 계정이 아니라 주소가 없어진 것
        raise IgError(NOT_FOUND, 404, detail)
    if r.status_code == 200 and html:
        return r.text
    if r.status_code != 200 or not isinstance(data, dict) or data.get("status") == "fail" or (message and not data.get("data")):
        raise IgError("인스타그램이 예상과 다른 응답을 보냈어요.", 502, detail)
    return data


def _message(data: dict) -> str:
    """응답에 든 오류 문구. 새 목록 요청은 200으로 답하면서 본문에 오류를 넣기도 합니다."""
    errors = data.get("errors")
    first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
    parts = (data.get("message"), first.get("message"), data.get("errorSummary"), data.get("errorDescription"))
    return " ".join(str(p) for p in parts if p)[:300]
