import asyncio

from source.smartforward.bot import Controller, parse_admin_ids


class R:
    class cfg:
        name = "r1"
    stats = {"sent": 3}


def make(job=None):
    sent = []

    async def notify(text):
        sent.append(text)

    async def default_job(**kw):
        default_job.calls.append(kw)
        return [R()]

    default_job.calls = []
    c = Controller({1}, job or default_job, lambda: "STATUS", notify, lambda: "LOGS")
    return c, sent, default_job


def test_admin_ids_parsing():
    assert parse_admin_ids("1, 2;-3,x,") == {1, 2, -3}
    assert parse_admin_ids(None) == set()


def test_strangers_and_plain_text_get_no_answer():
    async def go():
        c, _, job = make()
        assert await c.handle(2, "/status") is None
        assert await c.handle(2, "/queue") is None
        assert await c.handle(1, "hello") is None
        assert job.calls == []
    asyncio.run(go())


def test_status_help_logs():
    async def go():
        c, _, _ = make()
        assert "STATUS" in await c.handle(1, "/status@MyBot")
        assert "/queue" in await c.handle(1, "/help")
        assert await c.handle(1, "/logs") == "LOGS"
    asyncio.run(go())


def test_queue_job_runs_and_reports():
    async def go():
        c, sent, job = make()
        assert "Started" in await c.handle(1, "/queue dry")
        await c.task
        assert job.calls == [{"mode": "backfill", "dry_run": True, "queue": True}]
        assert "Finished" in sent[0] and "r1" in sent[0]
    asyncio.run(go())


def test_one_job_at_a_time_and_stop():
    async def go():
        async def slow(**kw):
            await asyncio.sleep(60)

        c, sent, _ = make(slow)
        await c.handle(1, "/run live")
        assert "Already running" in await c.handle(1, "/queue")
        assert "Stopping" in await c.handle(1, "/stop")
        await asyncio.gather(c.task, return_exceptions=True)
        await asyncio.sleep(0)
        assert not c.running and sent == ["Stopped: run live"]

        await c.handle(1, "/run live")
        await asyncio.sleep(0.01)  # now it is really running
        await c.handle(1, "/stop")
        await asyncio.gather(c.task, return_exceptions=True)
        await asyncio.sleep(0)
        assert sent == ["Stopped: run live", "Stopped: run live"]
        assert "No job" in await c.handle(1, "/stop")
    asyncio.run(go())


def test_failure_is_reported():
    async def go():
        async def boom(**kw):
            raise RuntimeError("disk full")

        c, sent, _ = make(boom)
        await c.handle(1, "/retry")
        await asyncio.gather(c.task, return_exceptions=True)
        assert "Failed" in sent[0] and "disk full" in sent[0]
    asyncio.run(go())
