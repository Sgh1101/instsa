"""여러 개 받기: 계정이나 채널의 글을 끝까지 불러와 이미 받은 것을 가려내고, 고른 것을 차례로 받는 줄을 관리합니다(앱 전용).

줄은 bulk.json에 적어 두어서 앱이 꺼져도 이어서 받을 수 있습니다. 실제로 받아 갤러리에 넣는 일은 자바(SaveService)가 합니다.

인스타그램 목록은 자동 저장과 같은 비공개 API로 읽어서 로그인한 계정이 제한될 위험이 있습니다. 그래서 한 쪽씩 쉬어 가며
읽고, 요청 제한이나 본인 확인이 나오면 자동 저장까지 함께 멈춥니다. 목록에 파일 주소가 들어 있으면 글마다 다시 묻지 않습니다.
"""
from __future__ import annotations

import itertools
import json
import random
import re
import shutil
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlencode

import igdl
import watch
import youtube
from igdl import IgError
from yt_dlp.utils import YoutubeDLError

MAX_QUEUE = 5000
MAX_TRIES = 3  # 받다가 앱이 이만큼 꺼진 글은 포기합니다
MAX_FAILS = 5  # 연달아 이만큼 실패하면 멈춥니다
REST_EVERY = 30  # 인스타그램에 이만큼 물을 때마다 길게 쉽니다
REST = 180
KEEP_FREE = 500 << 20  # 폰에 이만큼은 남겨 둡니다
KINDS = ("posts", "reels")  # 인스타그램에서 고를 수 있는 목록
DEFAULT_ALBUM = "InstaSave"

_LOCK = threading.Lock()
_READ = threading.Lock()  # 목록은 한 번에 하나만 읽습니다
_ids: set[str] | None = None  # 갤러리에 있는, 이 앱이 받은 파일의 번호(아직 모르면 None)
_files: dict[str, set[int]] = {}  # 글의 코드 → 갤러리에 있는 파일의 순서 번호
_listings: dict[str, "_Instagram | _Youtube"] = {}
_media: dict[str, dict] = {}  # 글의 코드 → 목록에 들어 있던 파일 주소. 저장하지 않습니다(며칠이면 못 쓰게 됨)
_asked = 0  # 마지막으로 길게 쉰 뒤 글마다 인스타그램에 물은 횟수
_read_at = 0.0
_rest_until = 0.0


# ---- 있는지 없는지 ---------------------------------------------------------------


def set_gallery(rows: str) -> None:
    """자바가 읽은 갤러리 목록('번호 탭 파일 이름' 줄들). 폴더를 옮긴 파일도 들어 있고, 지우거나 휴지통에 넣은 것은 없습니다."""
    global _ids, _files
    ids, files = set(), {}
    for row in rows.splitlines():
        number, _, name = row.partition("\t")
        ids.add(number)
        # 같은 이름이 있으면 안드로이드가 끝에 (1)을 붙입니다.
        if m := re.search(r"\[([A-Za-z0-9_-]{11})\](?: ?\(\d+\))?\.\w+$", name):
            files.setdefault("yt_" + m[1], set()).add(1)
        elif m := re.fullmatch(r"([A-Za-z0-9_-]+)_(\d\d)(?: ?\(\d+\))?\.\w+", name):
            files.setdefault(m[1], set()).add(int(m[2]))
    _ids, _files = ids, files


def state_of(code: str, count: int = 0, done: dict | None = None) -> str:
    """"have": 갤러리에 있음, "gone": 받았지만 지금은 갤러리에 없음, "": 받은 적 없음. count는 글에 든 파일 수(모르면 0)."""
    entry = (igdl._load_library()["saved"] if done is None else done).get(code)
    files = _files.get(code, ())
    if entry is None:  # 기록을 지웠어도 파일이 다 있으면 받은 것입니다. 여러 장 중 일부만 있으면 아닙니다.
        return "have" if files and len(files) >= (1 if code.startswith("yt_") else count or 99) else ""
    if _ids is None or files or str(entry.get("uri", "")).rsplit("/", 1)[-1] in _ids:
        return "have"
    return "gone"


def have(codes: list[str]) -> dict[str, str]:
    done = igdl._load_library()["saved"]
    return {c: state_of(c, done=done) for c in codes}


# ---- 목록 불러오기 ---------------------------------------------------------------


class _Youtube:
    """채널의 한 종류. yt-dlp가 넘길 때마다 다음 쪽을 읽습니다."""

    size = 60

    def __init__(self, name: str, kind: str):
        self.info, self.posts = youtube.open_list(name, kind)
        self.title, self.uploader = self.info.get("channel") or "", youtube._name_from(self.info) or name

    def read(self) -> tuple[list[dict], bool]:
        try:
            page = list(itertools.islice(self.posts, self.size))
        except YoutubeDLError as e:
            raise youtube._translate(str(e)) from e
        return [p | {"count": 1, "video": True} for p in page], len(page) == self.size


class _Instagram:
    """계정의 게시물 또는 릴스 탭."""

    def __init__(self, name: str, kind: str):
        self.title, self.uploader = "", name
        self.readers = [watch._reels_page, watch._old_reels_page] if kind == "reels" else [watch._posts_page, watch._old_posts_page]
        self.cursor = ""
        account = watch._find(watch._load(), name)
        self.who = {"name": name, "id": account["id"] if account else ""}

    def read(self) -> tuple[list[dict], bool]:
        global _read_at
        paused = watch.PAUSES.get(watch._load()["paused"])
        if not watch._logged_in():
            raise IgError("먼저 인스타그램에 로그인해 주세요. 부계정을 쓰세요.", 401)
        if paused:
            raise IgError(f"{paused[0]} {paused[1]}", 429)
        time.sleep(max(0.0, min(_read_at + random.uniform(3, 6) - time.time(), 6)))
        try:
            data = self._page()
        except watch.Pause as e:
            with watch._edit() as state:
                state["paused"] = e.reason
            raise IgError(" ".join(watch.PAUSES[e.reason][:2]), 429, e.detail) from e
        finally:
            _read_at = time.time()
        items = data.get("items")
        posts = []
        for item in items if isinstance(items, list) else []:
            if post := watch._post(item):
                count = len(item.get("carousel_media") or [1])
                posts.append({k: post[k] for k in ("code", "time", "video")} | watch._preview(item, post["video"])
                             | {"count": count, "duration": 0, "wait": False})
                _remember(item, self.who["name"], posts[-1])
        if not posts and (data.get("user") or {}).get("is_private"):
            raise IgError(watch.PRIVATE, 403)
        if not posts and (items or items is None):
            raise IgError(watch.CHANGED, 502, f"항목: {sorted(data)[:20]}")
        return posts, bool(self.cursor)

    def _page(self) -> dict:
        if not self.who["id"]:
            self.who["id"] = watch._user_id(self.who["name"])
            time.sleep(watch.PAGE_GAP)
        while True:
            try:
                data, cursor = self.readers[0](self.who, self.cursor)
                if cursor == self.cursor:  # 같은 쪽을 끝없이 되풀이하지 않게
                    cursor = ""
                self.cursor = cursor
                return data
            except IgError as e:
                if self.cursor and e.message == watch.EMPTY:  # 마지막 쪽이 비어 있음
                    self.cursor = ""
                    return {"items": []}
                # 새 방식을 알아볼 수 없으면 예전 방식으로. 두 방식의 쪽 표시가 달라서 첫 쪽에서만 바꿉니다.
                if e.status != 502 or self.cursor or len(self.readers) == 1:
                    raise
                self.readers.pop(0)
                time.sleep(watch.PAGE_GAP)


def _remember(item: dict, name: str, post: dict) -> None:
    """목록에 원본 크기의 파일 주소가 모두 들어 있으면 적어 둡니다. 하나라도 모자라면 받을 때 글을 따로 읽습니다."""
    files = []
    for m in item.get("carousel_media") or [item]:
        video = m.get("media_type") == 2
        found = m.get("video_versions") if video else (m.get("image_versions2") or {}).get("candidates")
        found = [f for f in found or [] if isinstance(f, dict) and f.get("url")]
        best = max(found, key=lambda f: (f.get("width") or 0) * (f.get("height") or 0), default=None)
        if best is None or (not video and (best.get("width") or 0) < min(m.get("original_width") or 0, 1080)):
            return
        files.append({"url": best["url"], "video": video})
    owner = (item.get("user") or {}).get("username")
    _media[post["code"]] = {"files": files, "uploader": owner or name, "thumb_url": post["thumb"]}
    while len(_media) > MAX_QUEUE:
        del _media[next(iter(_media))]


def listing(name: str, kind: str, key: str = "") -> dict:
    """목록의 다음 쪽. key가 없거나 앱을 다시 켜서 잊어버린 것이면 처음부터 읽습니다."""
    channel = watch.is_channel(name)
    if kind not in (youtube.KINDS if channel else KINDS):
        raise IgError("고를 수 없는 종류예요.", 400)
    name = watch.parse_channel(youtube.channel_url(name)) if channel else watch.parse_name(name)
    with _READ:
        source = _listings.get(key)
        if source is None:
            source = (_Youtube if channel else _Instagram)(name, kind)
            key = f"{time.time_ns():x}"
            _listings[key] = source
            while len(_listings) > 6:
                del _listings[next(iter(_listings))]
        try:
            posts, more = source.read()
        except IgError:
            if channel:  # 유튜브 목록은 한 번 끊기면 이어 읽을 수 없습니다
                _listings.pop(key, None)
            raise
    done = igdl._load_library()["saved"]
    for p in posts:
        p["state"] = state_of(p["code"], p["count"], done)
        p["thumb"] = "/api/thumb?" + urlencode({"u": p["thumb"]}) if p["thumb"] else ""
    return {"key": key, "items": posts, "more": more, "title": source.title, "uploader": source.uploader, "free": _free()}


# ---- 받는 줄 -------------------------------------------------------------------


def _free() -> int:
    igdl.data_dir().mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(igdl.data_dir()).free


def _path():
    return igdl.data_dir() / "bulk.json"


def _empty() -> dict:
    # items: {"c": 코드, "o": targets의 번호, "again": 이미 받은 것도 다시 받기, "n": 시작한 횟수}
    # state: ""(없음) / "run"(받는 중) / "pause"(멈춤) / "done"(끝남)
    return {"items": [], "targets": [], "failed": [], "total": 0, "saved": 0, "skipped": 0, "fails": 0, "state": "", "why": "", "wifi": True}


def _load() -> dict:
    try:
        d = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return _empty() | d if isinstance(d, dict) else _empty()


@contextmanager
def _edit():
    with _LOCK:
        job = _load()
        yield job
        igdl.write_private_json(_path(), job)


def _start(args: dict) -> None:
    """고른 글을 줄 끝에 세웁니다. posts: [{"code", "again"}] 또는 urls: [주소]"""
    if args.get("urls"):
        posts = [{"code": youtube.code_of(u) if youtube.is_link(u) else igdl.shortcode(u), "again": bool(args.get("again"))}
                 for u in args["urls"]]
    else:
        posts = args.get("posts") or []
    posts = [p for p in posts if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(p.get("code")))]
    if not posts:
        raise IgError("받을 것을 하나 이상 골라 주세요.")
    folder, height = args.get("folder"), args.get("height")
    target = {
        "album": watch.clean_album(args.get("album"), DEFAULT_ALBUM),
        "folder": folder if folder in watch.FOLDERS else watch.FOLDERS[0],
        "photos": bool(args.get("photos", True)),
        "height": height if height in youtube.HEIGHTS else youtube.HEIGHTS[0],
    }
    done = igdl._load_library()["saved"]
    with _edit() as job:
        if job["state"] in ("", "done"):
            job.update(_empty())
        queued = {i["c"] for i in job["items"]}
        posts = [p for p in {p["code"]: p for p in posts}.values() if p["code"] not in queued]
        if len(queued) + len(posts) > MAX_QUEUE:
            raise IgError(f"한 번에 {MAX_QUEUE}개까지 받을 수 있어요. 나눠서 받아 주세요.")
        if target not in job["targets"]:
            job["targets"].append(target)
        at = job["targets"].index(target)
        for p in posts:
            if not p.get("again") and state_of(p["code"], done=done):
                job["skipped"] += 1
            else:
                job["items"].append({"c": p["code"], "o": at, "again": bool(p.get("again")), "n": 0})
        job["total"] += len(posts)
        codes = {p["code"] for p in posts}
        again = [f for f in job["failed"] if f["c"] in codes]  # 실패했던 것을 다시 고르면 두 번 세지 않습니다
        job["failed"] = [f for f in job["failed"] if f["c"] not in codes]
        job["total"] -= len(again)
        job.update(state="run" if job["items"] else "done", why="", fails=0, wifi=bool(args.get("wifi", True)))


def _pause(args: dict) -> None:
    with _edit() as job:
        if job["state"] == "run":
            job.update(state="pause", why=str(args.get("why") or ""))


def _resume(args: dict) -> None:
    with _edit() as job:
        if job["items"]:
            job.update(state="run", why="", fails=0)
            if args.get("any_network"):
                job["wifi"] = False


def _retry(args: dict) -> None:
    with _edit() as job:
        job["items"] += [{k: f[k] for k in ("c", "o", "again")} | {"n": 0} for f in job["failed"]]
        job.update(failed=[], state="run" if job["items"] else "done", why="", fails=0)


def _clear(args: dict) -> None:
    with _edit() as job:
        job.update(_empty())


_ACTIONS = {"start": _start, "pause": _pause, "resume": _resume, "retry": _retry, "clear": _clear,
            "status": None, "open": None}  # open: 앱을 열었을 때. 자바가 끊긴 줄을 이어서 받습니다


def action(kind: str, args_json: str = "{}") -> dict:
    """화면의 버튼. {"ok", "job"}에, 실패하면 "error"와 "field"를 더해 돌려줍니다."""
    try:
        if _ACTIONS[kind]:
            _ACTIONS[kind](json.loads(args_json or "{}"))
        return {"ok": True, "job": status()}
    except IgError as e:
        return {"ok": False, "error": e.message, "field": getattr(e, "field", ""), "job": status()}


def status() -> dict:
    job = _load()
    failed = len(job["failed"])
    reasons = list(dict.fromkeys(f["error"] for f in job["failed"]))[:3]
    parts = [f"{job['saved']}개 저장"]
    if job["skipped"]:
        parts.append(f"{job['skipped']}개는 이미 있어서 건너뜀")
    if failed:
        parts.append(f"{failed}개 실패")
    return {k: job[k] for k in ("state", "why", "total", "saved", "skipped", "wifi")} | {
        "failed": failed, "reasons": reasons, "left": len(job["items"]), "done": job["total"] - len(job["items"]),
        "text": ", ".join(parts), "resting": job["state"] == "run" and time.time() < _rest_until}


def next_item(network: str) -> dict:
    """다음에 받을 것. 멈췄거나 다 받았으면 비어 있습니다. network: free(와이파이) / metered(데이터) / none"""
    with _edit() as job:
        if job["state"] != "run":
            return {}
        if network == "none":
            job.update(state="pause", why="인터넷에 연결되어 있지 않아요.")
        elif network == "metered" and job["wifi"]:
            job.update(state="pause", why="와이파이가 끊겼어요.")
        elif _free() < KEEP_FREE:
            job.update(state="pause", why="폰에 남은 공간이 모자라요.")
        while job["state"] == "run" and job["items"]:
            item = job["items"][0]
            if item["n"] >= MAX_TRIES:
                job["failed"].append(job["items"].pop(0) | {"error": "받다가 앱이 여러 번 꺼졌어요."})
                continue
            item["n"] += 1
            return job["targets"][item["o"]] | {"code": item["c"], "url": igdl.page_url(item["c"]), "again": item["again"]}
        if job["state"] == "run":
            job["state"] = "done"
    return {}


def finished(code: str, ok: bool, skipped: bool, message: str, code_status: int) -> dict:
    """하나를 받은 결과. {"more": 계속할지, "wait": 다음 것까지 쉴 시간(밀리초)}"""
    global _asked, _rest_until
    channel = code.startswith("yt_")
    with _edit() as job:
        item = next((i for i in job["items"] if i["c"] == code), None)
        if item and ok:
            job["items"].remove(item)
            job["skipped" if skipped else "saved"] += 1
            job["fails"] = 0
        elif item and code_status in (429, 503, 507):  # 글이 아니라 바깥 사정이라, 멈췄다가 같은 것부터 다시 받습니다
            item["n"] = 0
            job.update(state="pause", why=message)
        elif item:
            job["items"].remove(item)
            job["failed"].append(item | {"error": message})
            job["fails"] += 1
            if code_status == 401 or job["fails"] >= MAX_FAILS:
                job.update(state="pause", why=message if code_status == 401 else f"연달아 {MAX_FAILS}개를 받지 못했어요. {message}")
        if not job["items"] and job["state"] == "run":
            job["state"] = "done"
        more = job["state"] == "run"
    if code_status == 429 and not channel:  # 자동 저장도 함께 쉽니다
        with watch._edit() as state:
            state["paused"] = "limit"
    wait = 0.0 if skipped else random.uniform(3, 6)
    if more and _asked >= REST_EVERY:
        _asked = 0
        wait = REST
        _rest_until = time.time() + wait
    return {"more": more, "wait": int(wait * 1000)}


# ---- 목록에 있던 주소로 바로 받기 ----------------------------------------------------


def fetch(code: str, dest, videos_only: bool, meta: dict) -> list:
    """목록에서 본 파일 주소로 받습니다(인스타그램 계정으로 묻지 않음). 주소가 없거나 못 쓰게 됐으면 빈 목록."""
    global _asked
    known = _media.pop(code, None)
    files = []
    if known:
        try:
            for n, f in enumerate(known["files"], start=1):
                if f["video"] or not videos_only:
                    files.append((n, igdl._download_image(f["url"], dest / str(n), video=f["video"])))
        except (IgError, OSError):
            for old in dest.iterdir():
                old.unlink()
            files = []
    if files:
        meta.update(uploader=known["uploader"], thumb_url=known["thumb_url"],
                    kind="video" if any(f["video"] for f in known["files"]) else "image")
    else:
        _asked += 1
    return files
