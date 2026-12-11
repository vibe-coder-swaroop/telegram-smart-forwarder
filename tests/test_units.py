import pytest

from source.smartforward import config as cfgmod
from source.smartforward.caption import apply_ops, chunk_text, split_for_limit
from source.smartforward.matcher import combine, matches
from source.smartforward.store import Store
from source.smartforward.tele_utils import MsgInfo, describe, source_topic_id
from tests.fakes import FakeMsg


def info(types, text="", name="", size=0, ext=""):
    return MsgInfo(media_types=set(types), text=text, filename=name, size=size, extensions={ext} if ext else set())


def test_matcher_media_keywords_ext_size():
    assert matches(info(["video"], "Lecture 1"), {"media": ["video"], "keywords": ["lecture"]})
    assert not matches(info(["video"], "fun"), {"media": ["video"], "keywords": ["lecture"]})
    assert matches(info(["document"], name="a.pdf", ext=".pdf"), {"extensions": ["pdf"]})
    assert matches(info(["photo"]), {"media": ["any_media"]})
    assert not matches(info(["text"], "hi"), {"media": ["any_media"]})
    assert matches(info(["text"], "hi"), {"media": ["text"]})
    assert matches(info(["video"], size=50 * 1024 * 1024), {"min_size_mb": 10, "max_size_mb": 100})
    assert not matches(info(["video"], size=5 * 1024 * 1024), {"min_size_mb": 10})
    assert matches(info(["video"], "week 3 recap"), {"regex": r"week \d"})
    assert not matches(info(["video"], "ad spam"), {"exclude_keywords": ["spam"]})
    assert matches(info(["x"]), {})


def test_combine_album():
    c = combine([info(["photo"], "a"), info(["video"], "b", size=9)])
    assert c.media_types == {"photo", "video"} and c.size == 9 and "a" in c.text and "b" in c.text


def test_caption_ops():
    ctx = {"source": "Chan", "date": "2026-01-01", "filename": "f.pdf"}
    t = "Join us @spammer https://x.com/a #tag [link](http://y.com) hello"
    out = apply_ops(t, [{"op": "strip_links"}, {"op": "strip_usernames"}, {"op": "strip_hashtags"},
                        {"op": "replace", "find": "join us", "with": "", "ignore_case": True}], ctx)
    assert out == "link hello"
    assert apply_ops("hi", [{"op": "append", "text": "\n\nFrom {source}"}], ctx) == "hi\n\nFrom Chan"
    assert apply_ops("hi", [{"op": "template", "text": "[{date}] {caption}"}], ctx) == "[2026-01-01] hi"
    assert apply_ops("anything", [{"op": "clear"}, {"op": "set_if_empty", "text": "{filename}"}], ctx) == "f.pdf"
    assert apply_ops("a\nbuy now\nb", [{"op": "remove_lines_containing", "text": "buy"}], ctx) == "a\nb"
    assert apply_ops("{unknown} x", [{"op": "prepend", "text": "{nope}"}], ctx).startswith("{nope}")


def test_split_and_chunk():
    head, rest = split_for_limit("word " * 300, 1024)
    assert len(head) <= 1024 and rest
    assert all(len(c) <= 100 for c in chunk_text("a" * 250, 100)) and len(chunk_text("a" * 250, 100)) == 3


def test_config_validation():
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.parse({"routes": []})
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.parse({"routes": [{"source": 1, "destination": 2, "rules": [{"match": {"bogus": 1}}]}]})
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.parse({"routes": [{"source": 1, "destination": 2, "caption": {"ops": [{"op": "nope"}]}}]})
    app = cfgmod.parse({"routes": [{"source": "-100123", "destination": "@grp",
                                    "caption": {"ops": [{"op": "strip_links"}]},
                                    "rules": [{"match": {}, "topic": 5,
                                               "caption": {"extend": True, "ops": [{"op": "clear"}]}}]}]})
    r = app.routes[0]
    assert r.source == -100123 and r.destination == "@grp" and [o["op"] for o in r.rules[0].ops] == ["strip_links", "clear"]


def test_example_config_valid():
    assert len(cfgmod.load("rules.example.json").routes) == 2


def test_store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    assert not s.was_sent(1, 2, 3)
    s.record_sent(1, 2, 3, 99, 5, "d:1", None)
    assert s.was_sent(1, 2, 3) and s.get_mapping(1, 2, 3) == (99, 5) and s.file_sent(3, None, "d:1")
    s.set_checkpoint("k", 10)
    s.set_checkpoint("k", 4)
    assert s.get_checkpoint("k") == 10  # never goes backwards
    s.record_failed("k", [1, 2], "err")
    rows = s.list_failed("k")
    assert rows[0][1] == [1, 2]
    s.clear_failed(rows[0][0])
    assert s.list_failed("k") == []


def test_describe_and_topic():
    m = FakeMsg(5, "cap", kind="video", name="v.mp4", size=10, ext=".mp4", topic=7)
    i = describe(m)
    assert i.media_types == {"video"} and i.extensions == {".mp4"} and i.uid == "d:5"
    assert source_topic_id(m) == 7 and source_topic_id(FakeMsg(6, "x")) is None
    assert describe(FakeMsg(7, "just text")).media_types == {"text"}
    assert describe(FakeMsg(8, "")).media_types == set()
