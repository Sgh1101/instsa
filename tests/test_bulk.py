"""여러 개 받기(bulk.py): 받은 것 가려내기, 목록 끝까지 불러오기, 받는 줄."""
import json
from types import SimpleNamespace

import pytest

from conftest import JPEG, MP4  # noqa: F401
from test_watch import FEED, OLD_FEED, clock, feed, instagram, old_feed, post  # noqa: F401

import android_api
import bulk
import igdl
import watch
import youtube

YT = "yt_YSLgx38227U"


@pytest.fixture(autouse=True)
def fresh(clock, monkeypatch, tmp_path):  # noqa: F811
    for name, value in (("_ids", None), ("_files", {}), ("_listings", {}), ("_media", {}), ("_asked", 0), ("_read_at", 0.0), ("_rest_until", 0.0)):
        monkeypatch.setattr(bulk, name, value)
    now = SimpleNamespace(now=1_800_000_000.0, slept=[])
    monkeypatch.setattr(bulk, "time", SimpleNamespace(time=lambda: now.now, sleep=now.slept.append, time_ns=iter(range(1, 999)).__next__))
    monkeypatch.setattr(bulk, "_free", lambda: 10 << 30)
    return now


def act(kind, **args):
    return bulk.action(kind, json.dumps(args))


def start(*codes, again=False, **options):
    r = act("start", posts=[{"code": c, "again": again} for c in codes], **options)
    assert r["ok"], r
    return r["job"]


def step(ok=True, status=0, network="free", message="오류"):
    item = bulk.next_item(network)
    return item and bulk.finished(item["code"], ok, False, message, status)


# ---- 있는지 없는지 ----


def test_state_from_record_and_gallery():
    igdl.record_saved("A", "x", count=1, uri="content://media/external/video/media/7")
    igdl.record_saved("B", "x", count=1, uri="content://media/external/video/media/8")
    igdl.record_saved("OLD", "x")
    assert bulk.have(["A", "N"]) == {"A": "have", "N": ""}  # 갤러리를 아직 모르면 기록을 믿음
    bulk.set_gallery(f"7\t이름을 바꿈.mp4\n9\tOLD_01.jpg\n10\tPART_02.jpg\n11\t제목 [{YT[3:]}] (1).mp4\n12\tC_D-_01 (2).mp4")
    assert bulk.have(["A", "B", "OLD", "PART", YT]) == {"A": "have", "B": "gone", "OLD": "have", "PART": "", YT: "have"}
    assert bulk.state_of("PART", 3) == "" and bulk.state_of("PART", 1) == "have" and bulk.state_of("C_D-", 1) == "have"


# ---- 목록 ----


def test_instagram_list_reads_page_by_page_with_rests(instagram, fresh):  # noqa: F811
    igdl.record_saved("P1", "nasa", count=1)
    pages = {None: feed(post("P1"), post("P2", kind=1), cursor="c1"), "c1": feed(post("P3", children=[1, 2]))}
    instagram.routes[FEED] = lambda q: (200, pages[q.get("after")])
    one = bulk.listing("nasa", "posts")
    assert [(i["code"], i["state"], i["video"], i["count"]) for i in one["items"]] == [("P1", "have", True, 1), ("P2", "", False, 1)]
    assert one["more"]
    two = bulk.listing("nasa", "posts", one["key"])
    assert [(i["code"], i["count"]) for i in two["items"]] == [("P3", 2)] and not two["more"]
    assert any(3 <= s <= 6 for s in fresh.slept)  # 쪽 사이에 쉼
    assert bulk.listing("nasa", "posts", "forgotten")["items"][0]["code"] == "P1"  # 앱을 다시 켜서 잊었으면 처음부터


def test_instagram_list_falls_back_to_the_old_way(instagram):  # noqa: F811
    instagram.routes[FEED] = (200, {"data": {}, "status": "ok"})
    instagram.routes[OLD_FEED] = (200, old_feed(post("X")))
    assert [i["code"] for i in bulk.listing("nasa", "posts")["items"]] == ["X"]


def test_limit_stops_auto_save_too_and_no_more_requests(instagram):  # noqa: F811
    instagram.routes[FEED] = (429, {"message": "Please wait a few minutes"})
    with pytest.raises(igdl.IgError) as e:
        bulk.listing("nasa", "posts")
    assert e.value.status == 429 and watch._load()["paused"] == "limit"
    before = len(instagram.calls)
    with pytest.raises(igdl.IgError):
        bulk.listing("nasa", "posts")
    assert len(instagram.calls) == before


def test_youtube_list_is_lazy(monkeypatch):
    asked = []

    def posts():
        for n in range(130):
            asked.append(n)
            yield {"code": f"yt_{n:011d}", "time": n, "kind": "videos", "title": "", "duration": 1, "thumb": "", "wait": False}

    monkeypatch.setattr(youtube, "open_list", lambda name, kind: ({"channel": "NASA", "uploader_id": "@NASA"}, posts()))
    r = bulk.listing("yt:nasa", "videos")
    assert (len(r["items"]), len(asked), r["title"], r["uploader"]) == (60, 60, "NASA", "yt:nasa")
    bulk.listing("yt:nasa", "videos", r["key"])
    last = bulk.listing("yt:nasa", "videos", r["key"])
    assert (len(last["items"]), last["more"]) == (10, False)


def test_bad_names_and_kinds():
    for name, kind in (("yt:nasa", "posts"), ("nasa", "videos"), ("../x", "posts"), ("yt:../x", "videos")):
        with pytest.raises(igdl.IgError):
            bulk.listing(name, kind)


# ---- 받는 줄 ----


def test_queue_runs_to_the_end_with_options():
    igdl.record_saved("HAD", "x")
    job = start("A", "B", "HAD", "A", album="여행", folder="dcim", height=720, photos=False)
    assert (job["state"], job["total"], job["skipped"], job["left"]) == ("run", 3, 1, 2)
    item = bulk.next_item("free")
    assert item == {"code": "A", "url": "https://www.instagram.com/p/A/", "album": "여행", "folder": "dcim", "photos": False, "height": 720, "again": False}
    r = bulk.finished("A", True, False, "", 0)
    assert r["more"] and 3000 <= r["wait"] <= 6000
    assert step(ok=False, status=404, message="없음")["more"] is False
    s = bulk.status()
    assert (s["state"], s["saved"], s["failed"], s["reasons"], s["done"]) == ("done", 1, 1, ["없음"], 3)
    act("retry")
    assert bulk.next_item("free")["code"] == "B"
    step()
    assert bulk.status()["text"] == "2개 저장, 1개는 이미 있어서 건너뜀"


def test_saved_posts_can_be_chosen_again():
    igdl.record_saved("HAD", "x")
    assert start("HAD", again=True)["left"] == 1
    assert bulk.next_item("free")["again"] is True


def test_queue_survives_restart_and_gives_up_on_a_crashing_post():
    start("BAD", "GOOD")
    for _ in range(bulk.MAX_TRIES):  # 받다가 앱이 꺼짐: finished가 불리지 않음
        assert bulk.next_item("free")["code"] == "BAD"
    assert bulk.next_item("free")["code"] == "GOOD"
    assert bulk.status()["failed"] == 1


def test_adding_while_running_and_different_albums():
    start("A", album="하나")
    start("A", "B", album="둘")
    assert bulk.status()["total"] == 2
    assert bulk.next_item("free")["album"] == "하나"
    bulk.finished("A", True, False, "", 0)
    assert bulk.next_item("free")["album"] == "둘"


@pytest.mark.parametrize("status,left", [(429, 2), (503, 2), (507, 2), (401, 1)])
def test_outside_trouble_pauses(status, left):
    start("A", "B")
    assert step(ok=False, status=status, message="까닭")["more"] is False
    s = bulk.status()
    assert (s["state"], s["why"], s["left"]) == ("pause", "까닭", left)
    assert watch._load()["paused"] == ("limit" if status == 429 else "")
    assert bulk.next_item("free") == {}
    act("resume")
    assert bulk.next_item("free")["code"] == ("B" if status == 401 else "A")


def test_youtube_limit_does_not_pause_instagram():
    start(YT)
    step(ok=False, status=429)
    assert bulk.status()["state"] == "pause" and watch._load()["paused"] == ""


def test_many_failures_in_a_row_pause():
    start(*"ABCDEFGH")
    for _ in range(bulk.MAX_FAILS):
        r = step(ok=False, status=404)
    assert not r["more"] and bulk.status()["left"] == 3


def test_network_and_space(monkeypatch):
    start("A", wifi=True)
    assert bulk.next_item("metered") == {} and "와이파이" in bulk.status()["why"]
    act("resume", any_network=True)
    assert bulk.next_item("metered")["code"] == "A"
    assert bulk.next_item("none") == {}
    act("resume")
    monkeypatch.setattr(bulk, "_free", lambda: 1 << 20)
    assert bulk.next_item("free") == {} and "공간" in bulk.status()["why"]


def test_pause_or_cancel_while_a_post_is_being_saved():
    start("A", "B")
    bulk.next_item("free")
    act("pause")
    assert bulk.finished("A", True, False, "", 0)["more"] is False
    assert bulk.status()["saved"] == 1 and bulk.status()["left"] == 1
    act("resume")
    bulk.next_item("free")
    act("clear")
    assert bulk.finished("B", True, False, "", 0)["more"] is False
    assert bulk.status()["state"] == ""


def test_long_rest_after_many_questions(monkeypatch):
    start("A", "B", "C")
    monkeypatch.setattr(bulk, "_asked", bulk.REST_EVERY)
    assert step()["wait"] == bulk.REST * 1000 and bulk.status()["resting"]
    assert step()["wait"] < 7000


def test_links_and_errors():
    r = act("start", urls=["https://youtu.be/YSLgx38227U", "https://www.instagram.com/reel/ABC/"], album="")
    assert r["ok"] and r["job"]["total"] == 2
    assert bulk.next_item("free")["code"] == YT and bulk._load()["targets"][0]["album"] == "InstaSave"
    assert act("start", posts=[])["ok"] is False
    assert act("start", posts=[{"code": "A"}], album="a/b")["field"] == "album"
    assert act("start", posts=[{"code": "../x"}])["ok"] is False


# ---- 목록에 있던 주소로 바로 받기 ----


def listed(media_server, video="big.mp4", width=1080):
    image = {"image_versions2": {"candidates": [{"url": f"{media_server}/small.jpg", "width": 100, "height": 100},
                                                {"url": f"{media_server}/big.jpg", "width": width, "height": 1350}]}, "original_width": 1440}
    return {"carousel_media": [{"media_type": 1, **image},
                               {"media_type": 2, "video_versions": [{"url": f"{media_server}/{video}", "width": 720, "height": 1280}]}],
            "user": {"username": "owner"}}


def test_listed_files_need_no_question(fake_instagram, media_server, monkeypatch, tmp_path):
    seen = []

    def download(url, stem, video=False):
        seen.append((url.rsplit("/", 1)[-1], video))
        path = stem.with_suffix(".mp4" if video else ".jpg")
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(igdl, "_download_image", download)
    bulk._remember(listed(media_server), "nasa", {"code": "CAR9", "thumb": "t"})
    r = json.loads(android_api.save("https://www.instagram.com/p/CAR9/", 0, str(tmp_path)))
    assert [f["name"] for f in r["files"]] == ["CAR9_01.jpg", "CAR9_02.mp4"] and r["uploader"] == "owner"
    assert seen == [("big.jpg", False), ("big.mp4", True)] and bulk._asked == 0


def test_small_or_expired_addresses_fall_back_to_reading_the_post(fake_instagram, media_server, tmp_path):
    bulk._remember(listed(media_server, width=480), "nasa", {"code": "CAR1", "thumb": ""})
    assert bulk._media == {}  # 원본보다 작은 사진만 있음
    bulk._remember(listed(media_server, video="expired.mp4"), "nasa", {"code": "CAR1", "thumb": ""})
    r = json.loads(android_api.save("https://www.instagram.com/p/CAR1/", 0, str(tmp_path)))
    assert len(r["files"]) == 3 and r["uploader"] == "tester" and bulk._asked == 1
