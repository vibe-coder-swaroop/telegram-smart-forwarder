import datetime
import os


class Doc:
    def __init__(self, id, attributes=None):
        self.id, self.attributes = id, attributes or []


class File:
    def __init__(self, name="", size=0, ext=""):
        self.name, self.size, self.ext = name, size, ext


class FakeMsg:
    def __init__(self, id, text="", kind=None, uid=None, name="", size=0, ext="", grouped_id=None,
                 topic=None, date=None, noforwards=False):
        self.id, self.message, self.text, self.raw_text = id, text, text, text
        self.grouped_id, self.action, self.is_reply, self.reply_to_msg_id = grouped_id, None, False, None
        self.date = date or datetime.datetime(2026, 1, 1)
        self.kind = kind
        self.media = object() if kind else None
        self.photo = Doc(uid or id) if kind == "photo" else None
        self.video = Doc(uid or id) if kind == "video" else None
        self.document = Doc(uid or id) if kind in ("video", "document") else None
        self.voice = self.audio = self.gif = self.sticker = self.video_note = None
        self.file = File(name, size, ext) if kind else None
        self.reply_to = None
        if topic:
            self.reply_to = type("RT", (), {"forum_topic": True, "reply_to_top_id": topic, "reply_to_msg_id": topic})()
        self.noforwards = noforwards


class Entity:
    def __init__(self, id, title="Chat", noforwards=False):
        self.id, self.title, self.noforwards = id, title, noforwards


class Sent:
    _n = 1000

    def __init__(self):
        Sent._n += 1
        self.id = Sent._n


class FakeClient:
    def __init__(self, messages, restricted_error=False, fail_all=False, protected=False, ref_error=False):
        self.messages = {m.id: m for m in messages}
        self.calls = []
        self.restricted_error = restricted_error
        self.fail_all = fail_all
        self.protected, self.ref_error = protected, ref_error

    async def get_dialogs(self):
        return []

    async def get_entity(self, ref):
        return Entity(ref, noforwards=self.protected)

    async def iter_messages(self, entity, reverse=True, min_id=0, reply_to=None, limit=None, offset_date=None):
        for mid in sorted(self.messages):
            m = self.messages[mid]
            if mid <= min_id:
                continue
            if reply_to and (m.reply_to is None or m.reply_to.reply_to_top_id != reply_to):
                continue
            yield m

    async def get_messages(self, entity, ids):
        return [self.messages.get(i) for i in ids]

    async def send_message(self, dest, text, reply_to=None):
        if self.fail_all:
            raise RuntimeError("boom")
        self.calls.append(("text", dest, text, reply_to))
        return Sent()

    async def send_file(self, dest, file, caption=None, reply_to=None, **kw):
        if self.fail_all:
            raise RuntimeError("boom")
        by_ref = not isinstance(file, (str, list)) or (isinstance(file, list) and file and not isinstance(file[0], str))
        if by_ref and self.restricted_error:
            raise RuntimeError("CHAT_FORWARDS_RESTRICTED")
        if by_ref and self.ref_error:
            raise RuntimeError("FILE_REFERENCE_EXPIRED")
        self.calls.append(("file_ref" if by_ref else "file_upload", dest, caption, reply_to,
                           len(file) if isinstance(file, list) else 1))
        return [Sent() for _ in file] if isinstance(file, list) else Sent()

    async def download_media(self, msg, file=None, thumb=None, progress_callback=None):
        if thumb is not None:
            return None
        os.makedirs(file, exist_ok=True)
        p = os.path.join(file, f"m{msg.id}.bin")
        open(p, "wb").write(b"x")
        return p
