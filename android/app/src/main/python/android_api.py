"""안드로이드 앱(Chaquopy) 안에서 igdl을 부르는 진입점. Flask도 서버도 없습니다.

화면(WebView)의 /api/* 요청은 자바가 가로채 `handle`로 넘기고, 저장은 `save`로 합니다.
"""
import json
import mimetypes
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import traceback
import urllib.parse
from pathlib import Path

_lib = None
_ERRORS = []  # 최근 오류(진단 화면에 보여 줌). 앱을 다시 켜면 비워집니다.
_MAX_ERRORS = 10


def _igdl():
    global _lib
    if _lib is None:
        import igdl

        # 안드로이드에는 ffmpeg이 없으므로 영상/음성을 합쳐야 하는 포맷은 받지 않습니다.
        # 인스타그램은 소리가 들어 있는 단일 mp4도 함께 제공합니다.
        igdl.VIDEO_FORMAT = "b[ext=mp4]/b"
        if ".ytimg.com" not in igdl.ALLOWED_MEDIA_SUFFIXES:
            igdl.ALLOWED_MEDIA_SUFFIXES += (".ytimg.com",)  # 유튜브 미리보기
        _lib = igdl
    return _lib


def _watch():
    _igdl()  # 안드로이드용 설정을 먼저 적용
    import watch

    return watch


def _youtube():
    _igdl()
    import youtube

    return youtube


def _bulk():
    _igdl()
    import bulk

    return bulk


def init(data_dir):
    os.makedirs(data_dir, mode=0o700, exist_ok=True)
    os.environ["IGDL_DATA_DIR"] = data_dir


def warmup():
    """첫 조회가 느리지 않도록 무거운 import를 미리 해 둡니다."""
    _igdl()
    import yt_dlp  # noqa: F401
    import yt_dlp.extractor.instagram  # noqa: F401


def log_error(where, url, message, detail=""):
    """실패를 기록합니다. 파이썬뿐 아니라 자바(갤러리 저장 등)에서도 부릅니다."""
    _ERRORS.append({"t": time.strftime("%m-%d %H:%M:%S"), "where": where, "url": url or "", "message": message, "detail": detail or ""})
    del _ERRORS[:-_MAX_ERRORS]


def _json(status, obj):
    return [status, "application/json", json.dumps(obj, ensure_ascii=False).encode("utf-8")]


def handle(method, path, query):
    """WebView의 /api/* 요청 처리. [상태코드, content-type, 본문 bytes]를 돌려줍니다."""
    lib = _igdl()
    q = urllib.parse.parse_qs(query or "")
    try:
        if method == "GET" and path == "/api/info":
            url = q.get("url", [""])[0]
            if _youtube().is_link(url):
                post = _youtube().get_post(url)
                post["saved"] = lib.is_saved(post["code"])
                for item in post["items"]:
                    item["thumbnail"] = "/api/thumb?" + urllib.parse.urlencode({"u": item["thumbnail"]})
                return _json(200, post)
            return _json(200, lib.post_for_ui(url))
        if method == "GET" and path == "/api/thumb":
            data, ctype = lib.fetch_thumbnail(q.get("u", [""])[0])
            return [200, ctype, data]
        if method == "GET" and path == "/api/cookies":
            return _json(200, lib.cookies_status())
        if method == "GET" and path == "/api/profiles":
            return _json(200, {"profiles": lib.list_profiles()})
        if method == "GET" and path == "/api/recent":
            limit = int(q.get("limit", ["30"])[0] or 30)
            return _json(200, {"items": lib.recent(limit, q.get("u", [None])[0])})
        if method == "GET" and path.startswith("/api/thumbs/"):
            data, ctype = lib.thumb_bytes(path.rsplit("/", 1)[-1])
            return [200, ctype, data]
        if method == "GET" and path == "/api/watch":
            return _json(200, _watch().status())
        if method == "GET" and path == "/api/feed":
            return _json(200, {"items": _watch().feed()})
        if method == "GET" and path == "/api/bulk/list":
            return _json(200, _bulk().listing(q.get("name", [""])[0], q.get("kind", [""])[0], q.get("key", [""])[0]))
        if method == "GET" and path == "/api/bulk/have":
            return _json(200, _bulk().have(q.get("codes", [""])[0].split(",")))
        if method == "GET" and path == "/api/diag":
            return _json(200, {"text": diagnose(q.get("url", [""])[0])})
        return _json(404, {"error": "없는 주소예요."})
    except lib.IgError as e:
        log_error("조회", q.get("url", [""])[0], e.message, e.detail)
        return _json(e.status, {"error": e.message, "detail": e.detail})
    except Exception as e:
        traceback.print_exc()
        detail = f"{type(e).__name__}: {e}"
        log_error("조회", q.get("url", [""])[0], "예상치 못한 오류", detail + "\n" + traceback.format_exc()[-800:])
        # 내 폰 안의 앱이라 오류 내용을 숨길 이유가 없습니다. '자세히'에서 볼 수 있게 detail로 돌려줍니다.
        return _json(500, {"error": "예상치 못한 오류가 났어요. '자세히'를 확인해 주세요.", "detail": detail})


def watch_call(name, *args):
    """자바가 부르는 자동 저장 기능(watch.py의 함수). 결과는 JSON 문자열입니다."""
    result = getattr(_watch(), name)(*args)
    if name == "check" and result.get("error"):
        log_error("자동 저장", _watch().profile_url(args[0]), result["error"], result.get("detail", ""))
    return json.dumps(result, ensure_ascii=False)


def bulk_call(name, *args):
    """자바가 부르는 여러 개 받기 기능(bulk.py의 함수). 결과는 JSON 문자열입니다."""
    return json.dumps(getattr(_bulk(), name)(*args), ensure_ascii=False)


def _clean_leftovers(cache_dir):
    """받는 도중에 앱이 꺼져서 남은 임시 폴더를 지웁니다(하루 지난 것만)."""
    for old in Path(cache_dir).glob("save-*"):
        try:
            if time.time() - old.stat().st_mtime > 24 * 3600:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass


def save(url, index, cache_dir, skip_saved=False, videos_only=False, height=0):
    """게시물을 cache_dir 아래 임시 폴더에 받고 JSON 문자열로 결과를 돌려줍니다.

    {"dir", "files": [{"path", "name", "mime"}], "code", "uploader"} / {"skipped": true} /
    {"error": "...", "status": 429}. 갤러리 저장과 임시 폴더 정리는 자바가 하고, 갤러리 저장이 끝나면
    자바가 mark_saved를 불러 '저장한 게시물'로 기록합니다(저장이 실패했는데 기록되는 일이 없도록).
    skip_saved=True면 이미 받은 게시물은 인스타그램에 요청하지 않고 건너뜁니다(묶음 저장용).
    videos_only=True면 사진은 빼고 영상만 받습니다(자동 저장용). height는 유튜브 영상의 화질(0이면 가장 좋은 것)입니다.
    유튜브는 소리를 따로 받으므로 files에 "audio"가 붙고, 자바가 합칩니다.
    """
    lib = _igdl()
    try:
        youtube = _youtube() if _youtube().is_link(url) else None
        code = youtube.code_of(url) if youtube else lib.shortcode(url)
        index = int(index)
        if skip_saved and not index and lib.is_saved(code):
            return json.dumps({"skipped": True, "code": code})
        _clean_leftovers(cache_dir)
        dest = Path(tempfile.mkdtemp(prefix="save-", dir=cache_dir))
        meta = {}
        try:
            if youtube:
                got = youtube.fetch(url, dest, int(height))
                return json.dumps({
                    "dir": str(dest), "code": code, "uploader": got["uploader"], "thumb_url": got["thumb_url"], "kind": "video",
                    "files": [{"path": str(got["video"]), "audio": str(got["audio"] or ""), "mime": "video/mp4",
                               "name": youtube.file_name(got["title"], code)}],
                }, ensure_ascii=False)
            files = [] if index else _bulk().fetch(code, dest, videos_only, meta)
            files = files or lib.fetch_post(url, dest, only=index or None, meta=meta, videos_only=videos_only)
        except BaseException:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        return json.dumps(
            {
                "dir": str(dest),
                "code": code,
                "uploader": meta.get("uploader") or "",
                "thumb_url": meta.get("thumb_url") or "",
                "kind": meta.get("kind") or "",
                "files": [
                    {
                        "path": str(p),
                        "name": f"{code}_{n:02d}{p.suffix}",
                        "mime": mimetypes.guess_type(p.name)[0] or "application/octet-stream",
                    }
                    for n, p in files
                ],
            },
            ensure_ascii=False,
        )
    except lib.IgError as e:
        # status: 429(요청 제한)나 401(로그인 필요)이면 묶음 저장을 멈추는 신호로 씁니다.
        log_error("저장", url, e.message, e.detail)
        return json.dumps({"error": e.message, "status": e.status, "detail": e.detail}, ensure_ascii=False)
    except Exception as e:
        traceback.print_exc()
        detail = f"{type(e).__name__}: {e}"
        log_error("저장", url, "예상치 못한 오류", detail + "\n" + traceback.format_exc()[-800:])
        return json.dumps({"error": "저장 중 예상치 못한 오류가 났어요. '자세히'를 확인해 주세요.", "status": 500, "detail": detail}, ensure_ascii=False)


def _version(module):
    try:
        from importlib.metadata import version

        return version(module)
    except Exception:
        return "?"


def _writable(directory):
    try:
        os.makedirs(directory, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory):
            pass
        return "쓰기 가능"
    except Exception as e:
        return f"쓰기 실패 ({type(e).__name__}: {e})"


def diagnose(url=""):
    """문제가 생겼을 때 원인을 좁히기 위한 점검 결과를 글로 돌려줍니다(복사해서 보낼 수 있게).

    인스타그램에 보내는 요청은 홈페이지 GET 1번이고, url을 주면 그 게시물 조회를 1번 더 합니다.
    """
    lines = [f"[진단 {time.strftime('%Y-%m-%d %H:%M:%S')}]"]
    add = lines.append
    add(f"파이썬 {sys.version.split()[0]} / {platform.platform()}")
    add("패키지: " + ", ".join(f"{m} {_version(m)}" for m in ("yt-dlp", "requests", "urllib3", "certifi", "idna", "charset-normalizer")))
    try:
        import certifi

        add(f"인증서 파일: {'있음' if os.path.exists(certifi.where()) else '없음'} ({certifi.where()})")
    except Exception as e:
        add(f"인증서(certifi) 불러오기 실패: {type(e).__name__}: {e}")
    lib = _igdl()
    add(f"앱 데이터 폴더: {lib.data_dir()} → {_writable(str(lib.data_dir()))}")
    add(f"임시 폴더: {tempfile.gettempdir()} → {_writable(tempfile.gettempdir())}")
    st = lib.cookies_status()
    add(f"인스타그램 로그인 쿠키: {'등록됨' if st['configured'] else '없음'}")
    try:
        import requests

        r = requests.get("https://www.instagram.com/", timeout=10, allow_redirects=False,
                         headers={"User-Agent": lib.USER_AGENT})
        add(f"인스타그램 접속: HTTP {r.status_code}")
    except Exception as e:
        add(f"인스타그램 접속 실패: {type(e).__name__}: {e}")
    if url:
        try:
            post = (_youtube() if _youtube().is_link(url) else lib).get_post(url)
            add(f"게시물 조회 시험: 성공 (항목 {len(post['items'])}개, 계정 {post['uploader']})")
        except lib.IgError as e:
            add(f"게시물 조회 시험: 실패 [{e.status}] {e.message}")
            add(f"  원문: {e.detail or '-'}")
        except Exception as e:
            add(f"게시물 조회 시험: 예외 {type(e).__name__}: {e}")
    for account in _watch().errors():
        add(f"자동 저장 {_watch().label(account['name'])}: {account['error']}")
        add(f"  원문: {account['detail'] or '-'}")
    if _ERRORS:
        add("")
        add(f"최근 오류 {len(_ERRORS)}건:")
        for err in reversed(_ERRORS):
            add(f"- {err['t']} [{err['where']}] {err['message']}")
            if err["url"]:
                add(f"    주소: {err['url']}")
            if err["detail"]:
                add("    원문: " + err["detail"].replace("\n", "\n          "))
    else:
        add("")
        add("최근 오류: 없음")
    return "\n".join(lines)


def mark_saved(code, uploader, thumb_url="", count=0, kind="", uri="", mime=""):
    _igdl().record_saved(code, uploader, count=count, kind=kind, thumb_url=thumb_url, uri=uri, mime=mime)


def is_saved(code):
    """인앱 브라우저가 '이 게시물 저장'/'다시 저장' 표시를 정할 때 씁니다(인스타그램에 요청하지 않음)."""
    lib = _igdl()
    return bool(_valid_code(code) and lib.is_saved(code))


def _valid_code(code):
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code or ""))


def remove_profile(name):
    _igdl().remove_profile(name)


def _session():
    lib = _igdl()
    try:
        return lib.cookie_values().get("sessionid")
    except lib.IgError:
        return None  # 읽을 수 없는 파일은 곧 새로 씁니다


def save_cookies(sessionid, csrftoken):
    lib = _igdl()
    before = _session()
    try:
        lib.save_cookies(sessionid, csrftoken or "")
        if _session() != before:
            _watch().action("resume")  # 새로 로그인했으면 멈춰 있던 자동 저장을 이어서 합니다
        return json.dumps({"ok": True})
    except lib.IgError as e:
        return json.dumps({"ok": False, "error": e.message}, ensure_ascii=False)


def clear_cookies():
    _igdl().clear_cookies()
