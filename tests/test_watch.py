"""자동 저장(watch.py). 인스타그램 대신 로컬 HTTP 서버가 목록 API를 흉내 냅니다."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "android" / "app" / "src" / "main" / "python"))

import android_api  # noqa: E402
import igdl  # noqa: E402
import watch  # noqa: E402

SID = "12345678901%3AabcDEFghiJKL%3A27%3AAYfSignatureValue123"
CSRF = "csrfTOKENcsrfTOKEN1234"
START = 1_800_000_000  # 계정을 추가한 시각
PAGE = "/nasa/"
REELS_PAGE = "/nasa/reels/"
FEED, REELS = watch.POSTS_QUERY, watch.REELS_QUERY  # 둘 다 /graphql/query 로 가고, 요청 이름으로 구분합니다
OLD_FEED = "/api/v1/feed/user/77/"
OLD_REELS = "/api/v1/clips/user/"


def page(user_id="77", viewer="17840000000000001", dtsg="DTSGtoken", scripts=""):
    """프로필 페이지에서 앱이 읽는 부분만."""
    tokens = json.dumps({"f": dtsg, "l": "LSDtoken"})
    return (f'<html>{scripts}<script id="__eqmc" type="application/json" nonce="x">{tokens}</script>'
            f'<script>{{"IG_USER_EIMU":"{viewer}"}}{{"profile_id":"{user_id}"}}</script></html>')


class FakeInstagram:
    """경로 → 응답. 응답은 (상태, 본문, 헤더) 또는 쿼리를 받아 그것을 돌려주는 함수."""

    def __init__(self):
        self.calls = []
        self.headers = []
        self.forms = []
        self.routes = {PAGE: (200, page()), REELS_PAGE: (200, page()), "/esa/": (200, page("88")), FEED: (200, feed(post("OLD", -5)))}

    def paths(self):
        return [path for path, _ in self.calls]


def post(code, age=60, kind=2, pinned=False, children=None):
    """age: 계정을 추가하고 몇 초 뒤에 올라왔는지(음수면 그 전)."""
    item = {"code": code, "taken_at": START + age, "media_type": kind}
    if children:
        item |= {"media_type": 8, "carousel_media": [{"media_type": k} for k in children]}
    if pinned:
        item["timeline_pinned_user_ids"] = [77]
    return item


def edges(items, cursor):
    return {"edges": [{"node": i, "cursor": ""} for i in items], "page_info": {"end_cursor": cursor, "has_next_page": bool(cursor)}}


def feed(*items, cursor=None):
    return {"data": {"xdt_api__v1__feed__user_timeline_graphql_connection": edges(items, cursor)}, "status": "ok"}


def old_feed(*items, cursor=None, private=False):
    return {"items": list(items), "more_available": bool(cursor), "next_max_id": cursor,
            "user": {"username": "nasa", "is_private": private}, "status": "ok"}


@pytest.fixture
def instagram(monkeypatch):
    fake = FakeInstagram()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.answer(urlparse(self.path).query)

        def do_POST(self):
            self.answer(self.rfile.read(int(self.headers["Content-Length"])).decode())

        def answer(self, sent):
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(sent).items()}
            path = url.path
            if path == "/graphql/query":
                fake.forms.append(query)
                path = query["fb_api_req_friendly_name"]
                query = json.loads(query["variables"])
                query = {k: v for k, v in query.items() if v is not None}
            fake.calls.append((path, query))
            fake.headers.append(dict(self.headers))
            reply = fake.routes.get(path, (404, {"message": "", "status": "fail"}))
            status, body, *headers = reply(query) if callable(reply) else reply
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            for k, v in (headers[0] if headers else {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(watch, "BASE", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield fake
    server.shutdown()


@pytest.fixture(autouse=True)
def clock(monkeypatch, tmp_path):
    """시계를 START에 멈춰 두고, 테스트가 clock.now를 바꿔 시간을 보냅니다."""
    monkeypatch.setenv("IGDL_DATA_DIR", str(tmp_path / "data"))
    for k in ("IG_COOKIES_FILE", "IG_COOKIES_FROM_BROWSER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(igdl, "VIDEO_FORMAT", igdl.VIDEO_FORMAT)
    monkeypatch.setattr(android_api, "_lib", None)
    for name, value in (("_running", False), ("_paused_before", False), ("_removed", None), ("_page", None), ("_scans", {})):
        monkeypatch.setattr(watch, name, value)

    class Clock:
        now = START
        slept = []

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.slept.append(seconds)

    c = Clock()
    c.slept = []
    monkeypatch.setattr(watch, "time", c)
    igdl.save_cookies(SID, CSRF)
    return c


def add(name="nasa", **options):
    r = watch.action("add", json.dumps({"name": name, **options}))
    assert r["ok"], r
    return r


def account(name="nasa"):
    return next(a for a in watch._load()["accounts"] if a["name"] == name)


# ---- 계정 추가와 입력 확인 -----------------------------------------------------------


@pytest.mark.parametrize("text", [
    "nasa", "@nasa", " NASA ", "https://www.instagram.com/nasa/", "instagram.com/nasa?igsh=abc",
    "https://www.instagram.com/nasa/reels/", "이 프로필 보세요 https://www.instagram.com/nasa?igsh=x 좋아요",
])
def test_account_name_from_text_or_profile_link(text):
    assert add(text)["name"] == "nasa"


@pytest.mark.parametrize("text", ["", "나사", "na sa", "..", "a" * 31, "https://www.instagram.com/p/ABC/",
                                  "https://www.instagram.com/reel/ABC/", "https://www.instagram.com/", "explore"])
def test_bad_account_name_is_reported_on_the_name_field(text):
    r = watch.action("add", json.dumps({"name": text}))
    assert (r["ok"], r["field"]) == (False, "name") and r["error"]
    assert r["state"]["accounts"] == []


def test_defaults_are_account_album_and_videos_only():
    [a] = add()["state"]["accounts"]
    assert (a["album"], a["folder"], a["photos"], a["on"]) == ("nasa", "auto", False, True)


def test_album_is_cleaned_and_unknown_folder_falls_back():
    [a] = add(album="  우주   여행. ", folder="/etc")["state"]["accounts"]
    assert (a["album"], a["folder"]) == ("우주 여행", "auto")


@pytest.mark.parametrize("album", ["a/b", "..\\x", ".숨김", "a:b", "x" * 41, "a\x00b"])
def test_bad_album_is_reported_on_the_album_field(album):
    r = watch.action("add", json.dumps({"name": "nasa", "album": album}))
    assert (r["ok"], r["field"]) == (False, "album")


def test_duplicate_and_too_many_accounts():
    add()
    assert "이미" in watch.action("add", '{"name": "@NASA"}')["error"]
    for i in range(watch.MAX_ACCOUNTS - 1):
        add(f"user{i}")
    r = watch.action("add", '{"name": "onemore"}')
    assert not r["ok"] and str(watch.MAX_ACCOUNTS) in r["error"]


def test_update_keeps_what_was_already_seen(instagram):
    add()
    instagram.routes[FEED] = (200, feed(post("NEW1")))
    watch.check("nasa")
    r = watch.action("update", json.dumps({"name": "nasa", "album": "우주", "folder": "dcim", "photos": True}))
    assert r["ok"]
    a = account()
    assert (a["album"], a["folder"], a["photos"]) == ("우주", "dcim", True)
    assert a["seen"] == ["NEW1"] and a["start"] == START and a["id"] == "77"


def test_remove_can_be_undone_with_everything_intact(instagram):
    add(album="우주")
    add("esa")
    instagram.routes[FEED] = (200, feed(post("NEW1")))
    watch.check("nasa")
    before = watch._load()["accounts"]
    assert [a["name"] for a in watch.action("remove", '{"name": "nasa"}')["state"]["accounts"]] == ["esa"]
    assert watch.action("undo_remove")["ok"]
    assert watch._load()["accounts"] == before  # 순서까지 그대로
    watch.action("undo_remove")  # 두 번 눌러도 하나만
    assert watch._load()["accounts"] == before


# ---- 새 글 찾기 -----------------------------------------------------------------


def test_only_posts_after_adding_are_queued_oldest_first(instagram):
    add(album="우주", folder="dcim")
    instagram.routes[FEED] = (200, feed(post("OLDPIN", -9999, pinned=True), post("C", 300), post("B", 200), post("OLD", -5)))
    assert watch.check("nasa") == {"posts": ["B", "C"]}


def test_requests_are_minimal_and_logged_in(instagram):
    add()
    watch.check("nasa")
    watch.check("nasa")
    # 계정 번호는 처음 한 번만 찾고, 그 뒤로는 확인할 때마다 목록 요청 한 번
    assert instagram.paths() == [PAGE, FEED, FEED]
    assert instagram.headers[0]["Sec-Fetch-Mode"] == "navigate"  # 없으면 계정 번호가 빠진 페이지가 옴
    form = instagram.forms[-1]
    assert (form["fb_dtsg"], form["lsd"], form["doc_id"]) == ("DTSGtoken", "LSDtoken", watch.QUERIES[FEED])
    assert form["jazoest"] == "2" + str(sum(map(ord, "DTSGtoken")))
    h = instagram.headers[-1]
    assert f"sessionid={SID}" in h["Cookie"] and "ds_user_id=12345678901" in h["Cookie"] and h["X-CSRFToken"] == CSRF and h["X-IG-App-ID"] == watch.APP_ID


def test_one_page_serves_every_account_until_it_gets_old(instagram, clock):
    add()
    add("esa")
    watch.check("nasa"), watch.check("esa")
    instagram.calls.clear()
    clock.now += watch.PAGE_KEEP
    watch.check("nasa"), watch.check("esa")
    assert instagram.paths() == [PAGE, FEED, FEED]


def test_logged_out_page_asks_to_log_in_instead_of_blaming_the_name(instagram):
    instagram.routes[PAGE] = (200, page(viewer="0", dtsg=None))
    add()
    assert watch.check("nasa")["stop"] and watch.status()["paused"]["why"] == "login"


def test_old_address_is_tried_once_when_the_new_list_is_unreadable(instagram):
    add()
    instagram.routes[FEED] = (200, {"errors": [{"message": "missing_required_variable_value"}]})
    instagram.routes[OLD_FEED] = (200, old_feed(post("A")))
    assert watch.check("nasa") == {"posts": ["A"]}
    assert instagram.paths() == [PAGE, FEED, OLD_FEED]


def test_both_failures_are_kept_for_diagnosis(instagram):
    add()
    instagram.routes[FEED] = (200, {"errors": [{"message": "missing_required_variable_value"}]})
    r = watch.check("nasa")
    assert "missing_required_variable_value" in r["detail"] and "HTTP 404 /api/v1/feed" in r["detail"]


def test_new_query_number_is_read_from_the_page_scripts(instagram, monkeypatch):
    monkeypatch.setattr(watch, "SCRIPTS", watch.BASE + "/rsrc.php/")
    instagram.routes[PAGE] = (200, page(scripts=f'<link rel="preload" href="{watch.BASE}/rsrc.php/a.js?x=1&amp;y=2" as="script"/>'))
    instagram.routes["/rsrc.php/a.js"] = (200, (
        f'__d("{FEED}_instagramRelayOperation",[],(function(t,n,r,o,a,i){{a.exports="555"}}),null);'
        f'__d("{FEED}.graphql",["PolarisSEOIsCrawler.relayprovider","PolarisNew.relayprovider","x"],(function(){{}}),null);'))
    add()
    watch.check("nasa"), watch.check("nasa")
    assert [p for p in instagram.paths() if p.endswith(".js")] == ["/rsrc.php/a.js"]  # 한 번 찾은 번호는 기억함
    assert "Cookie" not in instagram.headers[1]
    sent = json.loads(instagram.forms[-1]["variables"])
    assert instagram.forms[-1]["doc_id"] == "555"
    assert sent["__relay_internal__pv__PolarisNewrelayprovider"] is True
    assert sent["__relay_internal__pv__PolarisSEOIsCrawlerrelayprovider"] is False


def test_photos_are_skipped_unless_asked_for(instagram):
    posts = [post("PHOTO", 30, kind=1), post("VIDEO", 20), post("MIXED", 10, children=[1, 2]), post("ALBUM", 5, children=[1, 1])]
    instagram.routes[FEED] = (200, feed(*posts))
    add()
    assert watch.check("nasa")["posts"] == ["MIXED", "VIDEO"]
    # 나중에 '사진도 받기'를 켜도 이미 지나간 사진을 거슬러 받지는 않음
    watch.action("update", '{"name": "nasa", "photos": true}')
    assert watch.check("nasa")["posts"] == ["MIXED", "VIDEO"]
    instagram.routes[FEED] = (200, feed(post("PHOTO2", 60, kind=1), *posts))
    assert watch.check("nasa")["posts"] == ["MIXED", "VIDEO", "PHOTO2"]


def test_turning_photos_off_drops_waiting_photo_posts(instagram):
    add(photos=True)
    instagram.routes[FEED] = (200, feed(post("VIDEO", 2), post("PHOTO", 1, kind=1)))
    assert watch.check("nasa")["posts"] == ["PHOTO", "VIDEO"]
    watch.action("update", '{"name": "nasa", "photos": false}')
    assert watch.check("nasa")["posts"] == ["VIDEO"]


def test_posts_already_saved_by_hand_are_not_saved_again(instagram):
    igdl.record_saved("A", "nasa")
    instagram.routes[FEED] = (200, feed(post("B", 20), post("A", 10)))
    add()
    assert watch.check("nasa")["posts"] == ["B"]


def test_next_page_is_read_only_while_everything_is_new(instagram, clock):
    pages = {"": feed(post("PIN", -99, pinned=True), post("D", 40), post("C", 30), cursor="p2"),
             "p2": feed(post("B", 20), post("OLD", -1), cursor="p3"), "p3": feed(post("X", -9))}
    instagram.routes[FEED] = lambda q: (200, pages[q.get("after", "")])
    add()
    assert watch.check("nasa")["posts"] == ["B", "C", "D"]
    assert [q.get("after") for p, q in instagram.calls if p == FEED] == [None, "p2"]
    assert clock.slept == [watch.PAGE_GAP]
    instagram.calls.clear()
    watch.check("nasa")
    assert len(instagram.calls) == 1  # 이미 본 글이 나오므로 첫 쪽에서 끝


def test_pages_are_capped(instagram):
    n = iter(range(100))
    instagram.routes[FEED] = lambda q: (200, feed(post(f"P{next(n)}", 50), cursor="more"))
    add()
    assert len(watch.check("nasa")["posts"]) == watch.MAX_PAGES


def test_accounts_that_only_post_photos_stay_at_one_request(instagram):
    instagram.routes[FEED] = (200, feed(*[post(f"P{i}", 50 - i, kind=1) for i in range(12)], cursor="more"))
    add()
    watch.check("nasa")
    instagram.calls.clear()
    assert watch.check("nasa")["posts"] == [] and len(instagram.calls) == 1


# ---- 릴스 탭 --------------------------------------------------------------------


def reels(*items, cursor=None):
    return {"data": {"fetch__XDTUserDict": {"id": "77", "clips": edges([{"media": i} for i in items], cursor)}}, "status": "ok"}


def test_reels_without_a_date_use_the_time_inside_their_code(instagram):
    # 실제 릴스 목록에는 올린 시각과 종류가 없을 수 있음
    def code(at):
        number, out = (at * 1000 - 1314220021721) << 23, ""
        while number:
            number, i = divmod(number, 64)
            out = watch.CODE_ABC[i] + out
        return out
    assert abs(watch._time_of("DMNvOGvIzEU") - 1752710400) < 7 * 86400  # 2025년 7월에 올라온 실제 릴스 코드
    add(reels=True)
    instagram.routes[REELS] = (200, reels({"code": code(START + 50)}, {"code": code(START - 50), "taken_at": None}))
    assert watch.check("nasa")["posts"] == [code(START + 50)]


def test_old_reels_address_is_tried_when_the_new_one_is_unreadable(instagram):
    add(reels=True)
    instagram.routes[OLD_REELS] = (200, {"items": [{"media": post("R")}], "paging_info": {}, "status": "ok"})
    assert watch.check("nasa") == {"posts": ["R"]}


def test_reels_tab_adds_reels_missing_from_the_profile_once(instagram):
    add(reels=True)
    instagram.routes[FEED] = (200, feed(post("BOTH", 30), post("OLD", -1)))
    pinned = post("PIN", -99) | {"clips_tab_pinned_user_ids": [77]}
    instagram.routes[REELS] = (200, reels(pinned, post("ONLY", 40), post("BOTH", 30), post("OLD", -1), cursor="p2"))
    assert watch.check("nasa") == {"posts": ["BOTH", "ONLY"]}
    path, form = instagram.calls[-1]
    assert (path, form["data"]["target_user_id"], instagram.paths()) == (REELS, "77", [PAGE, FEED, REELS_PAGE, REELS])
    assert instagram.headers[-1]["X-CSRFToken"] == CSRF


def test_reels_query_details_come_from_the_reels_page(instagram, monkeypatch):
    # 실제 폰에서 missing_required_variable_value로 거절됨: 추가 항목은 릴스 탭 페이지의 스크립트에만 있음
    monkeypatch.setattr(watch, "SCRIPTS", watch.BASE + "/rsrc.php/")
    instagram.routes[REELS_PAGE] = (200, page(scripts=f'<link href="{watch.BASE}/rsrc.php/r.js"/>'))
    # 프로필 페이지에는 릴스 요청의 번호만 있음. 이것만 믿고 릴스 탭 페이지를 건너뛰면 안 됨
    instagram.routes[PAGE] = (200, page(scripts=f'<link href="{watch.BASE}/rsrc.php/p.js"/>'))
    instagram.routes["/rsrc.php/p.js"] = (200, f'__d("{REELS}_instagramRelayOperation",[],(function(t,n,r,o,a,i){{a.exports="777"}}),null);')
    instagram.routes["/rsrc.php/r.js"] = (200, (
        f'__d("{REELS}.graphql",["{REELS}_instagramRelayOperation"],(function(){{}}),null);'
        f'__d("{REELS}$Parameters",["PolarisNew.relayprovider"],(function(){{}}),null);'
        f'__d("{REELS}_instagramRelayOperation",[],(function(t,n,r,o,a,i){{a.exports="777"}}),null);'))

    def answer(variables):
        if variables.get("__relay_internal__pv__PolarisNewrelayprovider") is not True:
            return 200, {"errors": [{"message": "A server error missing_required_variable_value occured."}]}
        return 200, reels(post("R"))
    instagram.routes[REELS] = answer
    add(reels=True)
    assert watch.check("nasa") == {"posts": ["R"]} and instagram.forms[-1]["doc_id"] == "777"
    watch.check("nasa")
    assert instagram.paths().count(REELS_PAGE) == 1  # 한 번 찾으면 기억함


def test_failing_reels_query_is_not_looked_up_again_for_every_account(instagram):
    instagram.routes[REELS] = (200, {"errors": [{"message": "missing_required_variable_value"}]})
    add(reels=True)
    add("esa", reels=True)
    watch.check("nasa"), watch.check("esa")
    assert sum(p.endswith("/reels/") for p in instagram.paths()) == 1
    assert "추가 항목 []" in account()["detail"]


def test_reels_tab_reads_the_next_page_while_everything_is_new(instagram):
    pages = {"": reels(post("C", 30), cursor="p2"), "p2": reels(post("B", 20), post("OLD", -1), cursor="p3")}
    instagram.routes[REELS] = lambda q: (200, pages[q.get("after", "")])
    add(reels=True)
    assert watch.check("nasa")["posts"] == ["B", "C"]


def test_reels_turned_on_later_do_not_go_back(instagram, clock):
    add()
    clock.now += 100
    watch.action("update", '{"name": "nasa", "reels": true}')
    clock.now += 100
    watch.action("update", '{"name": "nasa", "reels": true, "album": "우주"}')  # 다른 설정을 바꿔도 기준은 그대로
    instagram.routes[REELS] = (200, reels(post("AFTER", 150), post("BEFORE", 50)))
    assert watch.check("nasa")["posts"] == ["AFTER"]


@pytest.mark.parametrize("reply", [(500, "oops"), (200, {"status": "ok"}), (200, {"items": ["x"], "status": "ok"})])
def test_reels_failure_keeps_normal_posts(instagram, reply):
    add(reels=True)
    instagram.routes[FEED] = (200, feed(post("A")))
    instagram.routes[REELS] = reply
    r = watch.check("nasa")
    assert r["posts"] == ["A"] and r["error"] == account()["error"] == watch.REELS_FAILED and r["detail"]


def test_warning_on_the_reels_tab_pauses_and_loses_nothing(instagram):
    add(reels=True)
    instagram.routes[FEED] = (200, feed(post("A")))
    instagram.routes[REELS] = (429, "")
    assert watch.check("nasa")["stop"] and watch.status()["paused"]["why"] == "limit"
    watch.action("resume")
    instagram.routes[REELS] = (200, reels())
    assert watch.check("nasa") == {"posts": ["A"]}


def test_interval_can_be_chosen_from_the_list():
    assert watch.action("hours", '{"hours": 12}')["state"]["hours"] == watch.plan()["hours"] == 12
    assert not watch.action("hours", '{"hours": 0}')["ok"] and watch.plan()["hours"] == 12


# ---- 껐다 켜기 ------------------------------------------------------------------


def test_off_account_is_not_requested(instagram):
    add()
    watch.action("toggle", '{"name": "nasa", "on": false}')
    assert watch.begin() == [] and watch.check("nasa") == {"posts": []}
    assert watch.plan()["active"] is False and instagram.calls == []


@pytest.mark.parametrize("hours,expected", [(1, ["WHILE_OFF"]), (48, [])])
def test_short_off_keeps_new_posts_long_off_starts_over(instagram, clock, hours, expected):
    add()
    watch.action("toggle", '{"name": "nasa", "on": false}')
    instagram.routes[FEED] = (200, feed(post("WHILE_OFF", 60)))
    clock.now += hours * 3600
    watch.action("toggle", '{"name": "nasa", "on": true}')
    assert watch.check("nasa")["posts"] == expected


# ---- 멈춰야 하는 응답 --------------------------------------------------------------


@pytest.mark.parametrize("reply,why", [
    ((429, "Too many"), "limit"),
    ((401, {"message": "Please wait a few minutes before you try again.", "require_login": True, "status": "fail"}), "limit"),
    ((400, {"message": "feedback_required", "status": "fail"}), "limit"),
    ((400, {"message": "checkpoint_required", "status": "fail"}), "verify"),
    ((302, "", {"Location": "https://www.instagram.com/challenge/?next=/"}), "verify"),
    ((302, "", {"Location": "https://www.instagram.com/accounts/login/?next=/api/"}), "login"),
    ((403, {"message": "login_required", "status": "fail"}), "login"),
    ((401, {"message": "", "require_login": True, "status": "fail"}), "login"),
])
def test_warning_responses_stop_everything_until_resumed(instagram, reply, why):
    add()
    add("esa")
    instagram.routes[FEED] = reply
    assert watch.begin() == ["nasa", "esa"]
    assert watch.check("nasa")["stop"] is True
    assert watch.end()["reason"] == watch.PAUSES[why][0]
    assert watch.status()["paused"]["why"] == why

    # 멈춘 뒤에는 어떤 경로로 불러도 요청이 나가지 않고, 같은 알림을 되풀이하지도 않음
    instagram.calls.clear()
    assert watch.begin() == [] and watch.end()["reason"] == ""
    assert watch.check("esa") == {"posts": []} and instagram.calls == []

    watch.action("resume")
    instagram.routes[FEED] = (200, feed(post("A")))
    assert watch.begin() == ["nasa", "esa"] and watch.check("nasa")["posts"] == ["A"]


@pytest.mark.parametrize("reply,text", [
    ((404, {"message": "", "status": "fail"}), "예상과 다른"),
    ((400, {"message": "Not authorized to view user", "status": "fail"}), "비공개"),
    ((200, feed()), "비공개"),
    ((500, "oops"), "예상과 다른"),
    ((200, "<html>"), "예상과 다른"),
    ((200, {"status": "ok"}), "형식이 바뀐"),
    ((200, feed({"unknown": 1})), "형식이 바뀐"),
    ((200, {"data": {"xdt_api__v1__feed__user_timeline_graphql_connection": None}}), "형식이 바뀐"),
])
def test_other_failures_only_mark_that_account(instagram, reply, text):
    add()
    instagram.routes[FEED] = reply
    r = watch.check("nasa")
    assert r["posts"] == [] and text in r["error"] and not r.get("stop")
    s = watch.status()
    assert s["paused"] is None and text in s["accounts"][0]["error"]
    instagram.routes[FEED] = (200, feed(post("A")))
    watch.check("nasa")
    assert watch.status()["accounts"][0]["error"] == ""  # 다시 되면 오류 표시가 사라짐


NO_ID = page().replace("profile_id", "other")


def test_unknown_account(instagram):
    instagram.routes[PAGE] = (200, NO_ID)
    instagram.routes[FEED] = (200, feed())
    add()
    assert "찾지 못했어요" in watch.check("nasa")["error"]


@pytest.mark.parametrize("new", [True, False])
def test_account_works_even_if_its_page_has_no_number(instagram, new):
    # 실제 폰에서 로그인한 상태로 연 페이지에 번호가 없어서 모든 계정이 실패한 적이 있음
    mine = {"user": {"pk": 77, "username": "nasa"}}
    items = [post("A", 20) | {"user": {"pk": 5, "username": "friend"}}, post("B", 10) | mine]
    instagram.routes[PAGE] = (200, NO_ID)
    instagram.routes[FEED] = (200, feed(*items)) if new else (500, "")
    instagram.routes["/api/v1/feed/user/nasa/username/"] = (200, old_feed(*items))
    add()
    assert watch.check("nasa") == {"posts": ["B", "A"]} and account()["id"] == "77"


def test_diagnosis_keeps_the_reason_without_secrets(instagram):
    instagram.routes[PAGE] = (200, NO_ID)
    instagram.routes[FEED] = (500, "")
    add()
    watch.check("nasa")
    detail = watch.errors()[0]["detail"]  # 파일에 남으므로 앱을 다시 켜도 보임
    assert "로그인 O" in detail and "dtsg O" in detail and "HTTP 500" in detail and "HTTP 404" in detail
    assert not any(x in detail for x in (SID, CSRF, "DTSGtoken", "LSDtoken", "17840000000000001"))
    instagram.routes[FEED] = (200, feed(post("A")))
    watch.check("nasa")
    assert watch.errors() == []


def test_no_connection_is_not_a_reason_to_pause(monkeypatch):
    monkeypatch.setattr(watch, "BASE", "http://127.0.0.1:9")
    add()
    r = watch.check("nasa")
    assert "연결하지 못했어요" in r["error"] and SID not in json.dumps(r)
    assert watch.status()["paused"] is None and account()["checked"] == 0


def test_one_odd_item_does_not_hide_the_others(instagram):
    instagram.routes[FEED] = (200, feed({"ad": True}, post("../../x", 30), post("A", 20)))
    add()
    assert watch.check("nasa")["posts"] == ["A"]


def test_without_login_nothing_is_requested(instagram):
    igdl.clear_cookies()
    add()
    assert watch.begin() == [] and watch.check("nasa") == {"posts": []} and instagram.calls == []
    assert watch.status()["login"] is False and watch.status()["paused"] is None


def test_new_login_resumes_but_same_login_does_not(instagram):
    add()
    instagram.routes[FEED] = (429, "slow down")
    watch.check("nasa")
    # 둘러보기 화면은 열 때마다 같은 로그인을 다시 저장하므로, 그것만으로 풀리면 안 됨
    assert json.loads(android_api.save_cookies(SID, CSRF))["ok"]
    assert watch.status()["paused"]["why"] == "limit"
    assert json.loads(android_api.save_cookies(SID.replace("1234", "9876"), CSRF))["ok"]
    assert watch.status()["paused"] is None


def test_login_again_works_even_if_the_cookie_file_is_broken(tmp_path):
    igdl._stored_cookie_file().write_text("깨진 파일", encoding="utf-8")
    assert json.loads(android_api.save_cookies(SID, CSRF)) == {"ok": True}
    assert igdl.cookie_values()["sessionid"] == SID


def test_wifi_only_is_the_default_and_can_be_changed():
    assert watch.plan() == {"active": False, "wifi": True, "hours": 6}
    add()
    watch.action("wifi", '{"on": false}')
    assert watch.plan() == {"active": True, "wifi": False, "hours": 6} and watch.status()["wifi"] is False


# ---- 받은 결과 -------------------------------------------------------------------


def test_target_follows_settings_changed_while_saving():
    add(album="우주", folder="dcim")
    assert watch.target("nasa") == {"album": "우주", "folder": "dcim", "photos": False}
    watch.action("update", '{"name": "nasa", "album": "달", "photos": true}')
    assert watch.target("nasa") == {"album": "달", "folder": "auto", "photos": True}


@pytest.mark.parametrize("stop", [
    lambda: watch.action("toggle", '{"name": "nasa", "on": false}'),
    lambda: watch.action("remove", '{"name": "nasa"}'),
    lambda: watch.saved("nasa", "A", False, 429),
    igdl.clear_cookies,
], ids=["off", "removed", "paused", "logged-out"])
def test_nothing_more_is_saved_once_stopped(stop):
    add()
    stop()
    assert watch.target("nasa") == {}


def test_saved_posts_leave_the_queue(instagram, clock):
    instagram.routes[FEED] = (200, feed(post("B", 20), post("A", 10)))
    add()
    watch.check("nasa")
    clock.now += 100
    assert watch.saved("nasa", "A", True) == {"stop": False, "gave_up": False}
    assert watch.check("nasa")["posts"] == ["B"]
    assert watch.status()["accounts"][0]["saved_at"] == START + 100


def test_failed_post_is_retried_then_given_up(instagram):
    instagram.routes[FEED] = (200, feed(post("A")))
    add()
    for last in (False, False, True):
        assert watch.check("nasa")["posts"] == ["A"]
        assert watch.saved("nasa", "A", False, 404) == {"stop": False, "gave_up": last}
    assert watch.check("nasa")["posts"] == []


def test_rate_limit_while_saving_pauses_but_keeps_the_post(instagram):
    instagram.routes[FEED] = (200, feed(post("A")))
    add()
    watch.begin()
    watch.check("nasa")
    assert watch.saved("nasa", "A", False, 429)["stop"] is True
    assert watch.status()["paused"]["why"] == "limit"
    watch.action("resume")
    assert watch.check("nasa")["posts"] == ["A"]


def test_login_error_on_one_post_ends_the_run_without_pausing(instagram):
    # 목록은 보이는데 글 하나만 401이면 그 글의 문제일 수 있음. 진짜 로그인 문제면 다음 목록 요청에서 드러남
    instagram.routes[FEED] = (200, feed(post("A")))
    add()
    watch.check("nasa")
    assert watch.saved("nasa", "A", False, 401)["stop"] is True
    assert watch.status()["paused"] is None


def test_result_for_an_account_removed_meanwhile_is_ignored(instagram):
    instagram.routes[FEED] = (200, feed(post("A")))
    add()
    watch.check("nasa")
    watch.action("remove", '{"name": "nasa"}')
    assert watch.saved("nasa", "A", True) == {"stop": False, "gave_up": False}


# ---- 순서, 지금 확인, 저장 파일 -------------------------------------------------------


def test_accounts_not_reached_last_time_go_first(instagram, clock):
    add()
    add("esa")
    clock.now += 100
    watch.check("nasa")
    assert watch.begin() == ["esa", "nasa"]


def test_check_now_waits_ten_minutes(instagram, clock):
    add()
    assert watch.wait_reason() == {"reason": "", "wifi": True}
    watch.check("nasa")
    assert "10분 뒤" in watch.wait_reason()["reason"]
    clock.now += 9 * 60 + 30
    assert "1분 뒤" in watch.wait_reason()["reason"]
    clock.now += 30
    assert watch.wait_reason()["reason"] == ""
    watch.begin()
    assert "이미" in watch.wait_reason()["reason"]
    watch.end()
    igdl.clear_cookies()
    assert "로그인" in watch.wait_reason()["reason"]


def test_broken_or_older_state_file_is_tolerated(tmp_path):
    path = tmp_path / "data" / "watch.json"
    path.write_text("{broken", encoding="utf-8")
    assert watch.status()["accounts"] == []
    path.write_text('{"accounts": [{"name": "nasa", "album": "우주"}, "x", {}]}', encoding="utf-8")
    [a] = watch.status()["accounts"]
    assert (a["name"], a["album"], a["on"], a["photos"]) == ("nasa", "우주", True, False)


def test_status_through_the_app_entry_points_hides_cookies(instagram):
    r = json.loads(android_api.watch_call("action", "add", '{"name": "nasa"}'))
    assert r["ok"] and r["name"] == "nasa"
    status, ctype, body = android_api.handle("GET", "/api/watch", "")
    assert (status, ctype) == (200, "application/json") and json.loads(body)["accounts"][0]["name"] == "nasa"
    assert SID.encode() not in body and CSRF.encode() not in body


def test_failed_check_appears_in_diagnosis_log(instagram, monkeypatch):
    monkeypatch.setattr(android_api, "_ERRORS", [])
    instagram.routes[FEED] = (429, "slow down")
    add()
    android_api.watch_call("check", "nasa")
    [e] = android_api._ERRORS
    assert e["where"] == "자동 저장" and "HTTP 429" in e["detail"] and SID not in json.dumps(e)


# ---- 영상만 받기 -----------------------------------------------------------------


def test_videos_only_leaves_photos_out(fake_instagram, tmp_path):
    r = json.loads(android_api.save("https://www.instagram.com/p/CAR1/", 0, str(tmp_path), True, True))
    assert [f["name"] for f in r["files"]] == ["CAR1_01.mp4"]


def test_videos_only_on_a_photo_post_is_an_error_without_leftovers(fake_instagram, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    r = json.loads(android_api.save("https://www.instagram.com/p/IMG1/", 0, str(cache), True, True))
    assert r["status"] == 404 and "영상" in r["error"] and list(cache.iterdir()) == []


def test_feed_keeps_old_and_new_posts_with_previews(instagram):
    item = post("NEW", 5) | {"caption": {"text": "안녕"}, "product_type": "clips",
                             "image_versions2": {"candidates": [{"url": "https://x.cdninstagram.com/a.jpg", "width": 480, "height": 480}]}}
    add()
    instagram.routes[FEED] = (200, feed(item, post("OLD", -5)))
    watch.check("nasa")
    items = watch.feed()
    assert [(i["code"], i["kind"], i["title"], bool(i["thumb"])) for i in items] == [("NEW", "reel", "안녕", True), ("OLD", "video", "", False)]
    assert items[0]["url"] == "https://www.instagram.com/p/NEW/"
