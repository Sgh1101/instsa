"""유튜브 채널 자동 저장과 '새로 올라온 것'. 유튜브 대신 가짜 목록을 씁니다."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "android" / "app" / "src" / "main" / "python"))

import android_api  # noqa: E402
import igdl  # noqa: E402
import watch  # noqa: E402
import youtube  # noqa: E402

NAME = "yt:nasa"


def video(n, kind="videos", wait=False, duration=60):
    return {"code": f"yt_{n:011d}", "time": 1_800_000_000 + n, "kind": kind, "title": f"영상 {n}", "duration": duration,
            "thumb": f"https://i.ytimg.com/vi/{n}/a.jpg", "wait": wait}


def codes(*numbers):
    return [f"yt_{n:011d}" for n in numbers]


@pytest.fixture
def channel(monkeypatch, tmp_path):
    """종류 → 최신순 목록. 예외를 넣으면 그 오류가 납니다."""
    monkeypatch.setattr(igdl, "VIDEO_FORMAT", igdl.VIDEO_FORMAT)
    monkeypatch.setattr(igdl, "ALLOWED_MEDIA_SUFFIXES", igdl.ALLOWED_MEDIA_SUFFIXES)
    monkeypatch.setattr(android_api, "_lib", None)
    monkeypatch.setattr(watch, "_running", False)
    monkeypatch.setattr(watch.time, "sleep", lambda s: None)
    for k in ("IG_COOKIES_FILE", "IG_COOKIES_FROM_BROWSER"):
        monkeypatch.delenv(k, raising=False)
    android_api.init(str(tmp_path / "data"))
    lists = {"shorts": [], "videos": [video(2), video(1)], "lives": []}

    def list_posts(name, kind):
        if isinstance(lists[kind], Exception):
            raise lists[kind]
        return {"title": "NASA", "uploader": NAME, "posts": lists[kind]}

    monkeypatch.setattr(youtube, "list_posts", list_posts)
    return lists


def act(kind, **args):
    return watch.action(kind, json.dumps(args))


def add(name="@NASA", **args):
    r = act("add", site="youtube", name=name, **({"kinds": ["shorts", "videos"]} | args))
    assert r["ok"], r
    return r["name"]


def account():
    return watch._load()["accounts"][0]


@pytest.mark.parametrize("text,name", [
    ("@NASA", NAME), ("nasa", NAME), ("https://youtube.com/@NASA?si=abc", NAME), ("https://www.youtube.com/@nasa/shorts", NAME),
    ("https://m.youtube.com/@%EC%B9%A8%EC%B0%A9%EB%A7%A8", "yt:침착맨"),
    ("https://www.youtube.com/channel/UCBR8-60-B28hp2BmDPdntcQ", "yt:channel/UCBR8-60-B28hp2BmDPdntcQ"),
    ("https://www.youtube.com/watch?v=YSLgx38227U", ""), ("https://youtu.be/YSLgx38227U", ""), ("", ""), ("a b", ""), ("@x/../y", ""),
])
def test_parse_channel(text, name):
    assert youtube.parse_channel(text) == name


@pytest.mark.parametrize("url,code", [
    ("https://youtu.be/YSLgx38227U?si=x", "yt_YSLgx38227U"), ("https://www.youtube.com/watch?app=desktop&v=YSLgx38227U&t=3", "yt_YSLgx38227U"),
    ("https://youtube.com/shorts/0HCad9I0hag?si=x", "yt_0HCad9I0hag"), ("https://www.youtube.com/live/0HCad9I0hag", "yt_0HCad9I0hag"),
])
def test_video_links(url, code):
    assert youtube.is_link(url) and youtube.code_of(url) == code
    assert youtube.code_of(igdl.page_url(code)) == code


def test_other_hosts_are_not_youtube():
    for url in ("https://youtube.com.evil.com/watch?v=YSLgx38227U", "https://evil.com/?youtube.com", "http://[bad", None):
        assert not youtube.is_link(url)


def test_only_videos_after_adding(channel):
    name = add()
    assert watch.check(name) == {"posts": []}
    assert account()["title"] == "NASA" and account()["album"] == "nasa"
    channel["videos"] = [video(4), video(3), video(2), video(1)]
    channel["shorts"] = [video(5, "shorts")]
    assert watch.check(name)["posts"] == codes(3, 4, 5)


def test_old_video_that_slides_up_is_not_new(channel):
    name = add()
    channel["videos"] = [video(9), video(8)]
    watch.check(name)
    channel["videos"] = [video(8), video(7)]  # 9번이 지워져 옛 영상이 목록에 들어옴
    assert watch.check(name)["posts"] == []


def test_live_is_saved_after_it_ends(channel):
    name = add(kinds=["lives"])
    channel["lives"] = [video(3, "lives", wait=True), video(1, "lives")]
    assert watch.check(name)["posts"] == []
    channel["lives"] = [video(4, "lives"), video(3, "lives", wait=True), video(1, "lives")]
    assert watch.check(name)["posts"] == codes(4)
    channel["lives"] = [video(4, "lives"), video(3, "lives"), video(1, "lives")]
    assert watch.check(name)["posts"] == codes(4, 3)


def test_kinds_and_length_limit(channel):
    name = add(kinds=["videos"], minutes=10)
    watch.check(name)
    channel["shorts"] = [video(5, "shorts")]
    channel["videos"] = [video(4, duration=601), video(3, duration=600)]
    assert watch.check(name)["posts"] == codes(3)
    # 나중에 켠 종류는 켠 뒤에 올라온 것부터
    assert act("update", name=name, album="", kinds=["shorts", "videos"], height=720, minutes=0)["ok"]
    assert watch.check(name)["posts"] == codes(3)
    channel["shorts"] = [video(6, "shorts"), video(5, "shorts")]
    assert watch.check(name)["posts"] == codes(3, 6)
    assert account()["height"] == 720
    r = act("update", name=name, album="", kinds=[])
    assert (r["ok"], r["field"]) == (False, "kinds")


def test_channel_works_without_instagram_login_and_while_paused(channel):
    name = add()
    with watch._edit() as state:
        state["paused"] = "limit"
    assert watch.begin() == [name]
    watch.end()
    assert watch.wait_reason()["reason"] == ""
    assert "error" not in watch.check(name)


def test_refused_by_youtube_does_not_pause_instagram(channel):
    name = add()
    watch.check(name)
    channel["videos"] = [video(3), video(2)]
    code = watch.check(name)["posts"][0]
    assert watch.target(name, code)["url"] == igdl.page_url(code)
    assert watch.saved(name, code, False, 429) == {"stop": False, "skip": True, "gave_up": False}
    assert watch._load()["paused"] == ""
    for _ in range(2):  # 받다가 앱이 꺼져도 세어지도록, 시작할 때 셉니다
        watch.target(name, code)
    assert watch.saved(name, code, False, 0)["gave_up"]
    assert account()["queue"] == []


def test_error_keeps_settings_and_is_shown(channel):
    name = add()
    channel["videos"] = igdl.IgError(youtube.NOT_FOUND, 404, "HTTP Error 404")
    assert watch.check(name)["error"] == youtube.NOT_FOUND
    assert "@nasa (유튜브)" == watch.label(name) and watch.errors()[0]["error"] == youtube.NOT_FOUND
    channel["videos"] = ValueError("모양이 바뀜")
    assert "ValueError" in watch.check(name)["detail"]


def test_limits_are_separate(channel):
    for i in range(watch.MAX_CHANNELS):
        add(f"@channel{i}")
    assert "10개" in act("add", site="youtube", name="@one_more", kinds=["videos"])["error"]
    assert act("add", name="nasa")["ok"]
    assert "이미" in act("add", site="youtube", name="@Channel1", kinds=["videos"])["error"]


def test_feed_is_newest_first_and_makes_no_request(channel, monkeypatch):
    watch.check(add())
    igdl.record_saved(codes(1)[0], NAME)
    monkeypatch.setattr(youtube, "list_posts", None)
    status, _, data = android_api.handle("GET", "/api/feed", "")
    items = json.loads(data)["items"]
    assert status == 200 and [i["code"] for i in items] == codes(2, 1)
    assert [i["saved"] for i in items] == [False, True]
    assert items[0]["url"] == "https://www.youtube.com/watch?v=00000000002" and items[0]["thumb"].startswith("/api/thumb?u=https%3A")


def fmt(i, w=None, h=None, v="none", a="none", **more):
    return {"format_id": i, "width": w, "height": h, "vcodec": v, "acodec": a, "protocol": "https", "ext": "mp4" if w else "m4a", **more}


FORMATS = [fmt("360", 640, 360, "avc1.1"), fmt("720", 1280, 720, "avc1.1"), fmt("1080", 1920, 1080, "avc1.1"),
           fmt("4k", 3840, 2160, "vp9"), fmt("hls", 1920, 1080, "avc1.1", protocol="m3u8_native"),
           fmt("dub", a="mp4a.40.2", language_preference=-1, abr=200), fmt("a-drc", a="mp4a.40.2", language_preference=10, abr=130),
           fmt("a", a="mp4a.40.2", language_preference=10, abr=129), fmt("opus", a="opus", abr=160)]


@pytest.mark.parametrize("height,video_id", [(1080, "1080"), (720, "720"), (480, "360"), (100, "360")])
def test_choose_quality_and_original_sound(height, video_id):
    assert [f["format_id"] for f in youtube.choose(height)({"formats": FORMATS})] == [video_id, "a"]


def test_choose_for_vertical_and_single_file():
    tall = [fmt("s", 1080, 1920, "avc1.1"), fmt("t", 720, 1280, "avc1.1"), FORMATS[-2]]
    assert [f["format_id"] for f in youtube.choose(1080)({"formats": tall})] == ["s", "a"]
    assert [f["format_id"] for f in youtube.choose(1080)({"formats": [fmt("18", 640, 360, "avc1.1", "mp4a.40.2")]})] == ["18"]
    assert list(youtube.choose(1080)({"formats": []})) == []


def test_save_gives_java_two_files_to_merge(channel, monkeypatch, tmp_path):
    def fetch(url, dest, height):
        assert height == 720
        return {"video": dest / "137.mp4", "audio": dest / "140.m4a", "title": "a/b: 제목?", "uploader": NAME, "thumb_url": ""}

    monkeypatch.setattr(youtube, "fetch", fetch)
    r = json.loads(android_api.save("https://youtu.be/YSLgx38227U", 0, str(tmp_path), False, False, 720))
    assert r["code"] == "yt_YSLgx38227U" and r["files"][0]["audio"].endswith("140.m4a")
    assert r["files"][0]["name"] == "a b 제목 [YSLgx38227U].mp4"


def test_long_titles_fit_android_file_names():
    name = youtube.file_name("가" * 100, "yt_YSLgx38227U")
    assert len(name.encode()) < 255 and name.endswith("[YSLgx38227U].mp4")


@pytest.mark.parametrize("message,status", [
    ("ERROR: [youtube] x: Sign in to confirm you're not a bot", 429), ("ERROR: [youtube] x: Private video", 403),
    ("ERROR: [youtube] x: Requested format is not available", 502), ("ERROR: [youtube] x: Video unavailable", 404),
])
def test_errors_are_explained(message, status):
    assert youtube._translate(message).status == status
