import asyncio

import pytest

from source.smartforward import config as cfgmod
from source.smartforward.engine import RouteRunner, Unit, run_all
from source.smartforward.sender import Sender
from source.smartforward.store import Store
from tests.fakes import FakeClient, FakeMsg

BASE = {"delay_seconds": 0, "settle_seconds": 0, "live": False}


def make(rules, extra=None, **route):
    data = {**BASE, **(extra or {}), "routes": [{"source": 1, "destination": 2, "rules": rules, **route}]}
    return cfgmod.parse(data)


RULES = [
    {"name": "vid", "match": {"media": ["video"]}, "topic": 11},
    {"name": "pdf", "match": {"media": ["document"]}, "topic": 12},
    {"name": "rest", "match": {}, "topic": 13},
]


def run(app, client, tmp_path, **kw):
    store = Store(str(tmp_path / "s.db"))
    runners = asyncio.run(run_all(client, app, store, mode=kw.pop("mode", "backfill"), media_dir=str(tmp_path / "media"), **kw))
    return store, runners


def test_topic_routing_order_and_albums(tmp_path):
    msgs = [FakeMsg(1, "Lecture", "video"), FakeMsg(2, "doc", "document"),
            FakeMsg(3, "a", "photo", grouped_id=9), FakeMsg(4, "", "photo", grouped_id=9),
            FakeMsg(5, "hello text")]
    c = FakeClient(msgs)
    run(make(RULES), c, tmp_path)
    kinds = [(x[0], x[3]) for x in c.calls]
    assert kinds == [("file_ref", 11), ("file_ref", 12), ("file_ref", 13), ("text", 13)]
    assert c.calls[2][4] == 2  # album of two photos stays ONE album, in order


def test_rerun_is_idempotent_and_resumes(tmp_path):
    msgs = [FakeMsg(1, "a", "video"), FakeMsg(2, "b", "photo")]
    c = FakeClient(msgs)
    app = make(RULES)
    store = Store(str(tmp_path / "s.db"))
    asyncio.run(run_all(c, app, store, mode="backfill", media_dir=str(tmp_path / "m")))
    assert len(c.calls) == 2
    c.messages[3] = FakeMsg(3, "new", "video", uid=33)
    asyncio.run(run_all(c, app, store, mode="backfill", media_dir=str(tmp_path / "m")))
    assert len(c.calls) == 3  # only the new message was sent


def test_dedupe_same_file_other_message(tmp_path):
    c = FakeClient([FakeMsg(1, "a", "video", uid=77), FakeMsg(2, "again", "video", uid=77)])
    run(make(RULES), c, tmp_path)
    assert len(c.calls) == 1
    c2 = FakeClient([FakeMsg(1, "a", "video", uid=77), FakeMsg(2, "again", "video", uid=77)])
    (tmp_path / "x").mkdir()
    run(make(RULES, dedupe_by_file=False), c2, tmp_path / "x")
    assert len(c2.calls) == 2


def test_caption_manipulation_and_followup(tmp_path):
    long_cap = "x " * 700 + "https://spam.com @chan"
    c = FakeClient([FakeMsg(1, long_cap, "video")])
    app = make(RULES, caption={"overflow": "followup", "ops": [{"op": "strip_links"}, {"op": "strip_usernames"},
                                                               {"op": "append", "text": " ✔{source}"}]})
    run(app, c, tmp_path)
    assert c.calls[0][0] == "file_ref" and len(c.calls[0][2]) <= 1024
    assert "spam.com" not in c.calls[0][2]
    assert c.calls[1][0] == "text" and c.calls[1][3] == 11  # overflow text goes to the same topic


def test_failed_reference_copy_falls_back_to_reupload(tmp_path):
    c = FakeClient([FakeMsg(1, "a", "video"), FakeMsg(2, "b", "document")], ref_error=True)
    run(make(RULES), c, tmp_path)
    assert [x[0] for x in c.calls] == ["file_upload", "file_upload"]
    assert not any((tmp_path / "media").glob("*/*"))  # temp files cleaned up


def test_protected_content_is_never_copied(tmp_path):
    with pytest.raises(RuntimeError):
        run(make(RULES), FakeClient([FakeMsg(1, "a", "video")], protected=True), tmp_path)

    for name, client in (("flag", FakeClient([FakeMsg(1, "a", "video", noforwards=True)])),
                         ("error", FakeClient([FakeMsg(1, "a", "video")], restricted_error=True))):
        (tmp_path / name).mkdir()
        run(make(RULES, max_retries=0), client, tmp_path / name)
        assert client.calls == []


def test_source_topic_filter(tmp_path):
    c = FakeClient([FakeMsg(1, "in", "video", topic=7), FakeMsg(2, "out", "video", topic=8)])
    run(make(RULES, source_topic=7), c, tmp_path)
    assert len(c.calls) == 1


def test_dry_run_sends_and_records_nothing(tmp_path):
    c = FakeClient([FakeMsg(1, "a", "video")])
    store, _ = run(make(RULES), c, tmp_path, dry_run=True)
    assert c.calls == [] and not store.was_sent(1, 1, 2) and store.get_checkpoint("1:0->2") == 0


def test_failure_is_recorded_and_sequence_continues(tmp_path):
    c = FakeClient([FakeMsg(1, "a", "video")], fail_all=True)
    store, runners = run(make(RULES, max_retries=0), c, tmp_path)
    assert runners[0].stats["failed"] == 1 and store.list_failed("1:0->2")
    c.fail_all = False
    asyncio.run(run_all(c, make(RULES), store, retry_failed=True, media_dir=str(tmp_path / "m")))
    assert len(c.calls) == 1 and store.list_failed("1:0->2") == []


def test_live_queue_preserves_id_order(tmp_path):
    async def go():
        c = FakeClient([])
        app = make(RULES)
        store = Store(str(tmp_path / "s.db"))
        r = RouteRunner(app.routes[0], c, store, Sender(c, str(tmp_path / "m")))
        await r.resolve()
        # album (ids 3,4) is delivered AFTER single message 5 but must be sent first
        r._push([FakeMsg(5, "five", "video", uid=5)])
        r._push([FakeMsg(3, "", "photo", uid=3, grouped_id=1), FakeMsg(4, "", "photo", uid=4, grouped_id=1)])
        r._push([FakeMsg(2, "two", "video", uid=2)])
        task = asyncio.create_task(r.run_live())
        await asyncio.sleep(0.2)
        task.cancel()
        return c.calls

    calls = asyncio.run(go())
    assert [x[4] for x in calls] == [1, 2, 1]  # msg 2, album 3-4, msg 5
