
from tests.fakes import FakeClient, FakeMsg
from tests.test_engine import RULES, make, run


def msgs():
    return [FakeMsg(1, "a", "video", topic=5), FakeMsg(2, "note"), FakeMsg(3, "b", "document", topic=7),
            FakeMsg(4, "c", "video", topic=5)]


def test_queue_reuploads_media_in_source_order(tmp_path):
    c = FakeClient(msgs())
    run(make(RULES), c, tmp_path, queue=True)
    assert [(x[0], x[2]) for x in c.calls] == [("file_upload", "a"), ("file_upload", "b"), ("file_upload", "c")]


def test_queue_dry_run_only_scans(tmp_path):
    c = FakeClient(msgs())
    run(make(RULES), c, tmp_path, queue=True, dry_run=True)
    assert c.calls == []


def test_queue_stops_at_first_failure(tmp_path):
    _, runners = run(make(RULES, max_retries=0), FakeClient(msgs(), fail_all=True), tmp_path, queue=True)
    assert "Queue stopped" in runners[0].error  # reported as a problem of the route; running again resumes
