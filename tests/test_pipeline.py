from tests.fakes import FakeClient, FakeMsg
from tests.test_engine import RULES, make, run


class SlowFirst(FakeClient):
    events: list = []

    async def download_media(self, msg, file=None, thumb=None, progress_callback=None):
        self.events.append(f"down{msg.id}")
        return await super().download_media(msg, file, thumb)

    async def send_file(self, *a, **kw):
        self.events.append("up")
        return await super().send_file(*a, **kw)


def test_download_ahead_keeps_order_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setenv("QUEUE_SIZE", "2")
    SlowFirst.events = []
    msgs = [FakeMsg(i, f"v{i}", "document") for i in range(1, 6)]
    run(make(RULES, send_mode="reupload"), SlowFirst(msgs), tmp_path)
    ev = SlowFirst.events
    assert [e for e in ev if e != "up"] == [f"down{i}" for i in range(1, 6)]  # each fetched once
    assert ev.count("up") == 5
    assert ev.index("down2") < ev.index("up")  # downloading runs ahead of uploading
    assert not any(p.is_file() for p in (tmp_path / "media").rglob("*"))  # delivered, so nothing is left saved
