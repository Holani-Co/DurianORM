# ISS-944: thousands of CRM-automation chats the customer never wrote in filled
# WhatsApp Furniture, and the idle sweep only ever read the newest 500 — older
# chats where the customer did reply were never followed up or closed.
import asyncio

import pytest

import idle_followup as idle

H = 3600


class Chatwoot:
    def __init__(self, convs, msgs):
        self.convs, self.msgs, self.read, self.resolved = convs, msgs, [], []

    async def get_conversation_messages_raw(self, cid):
        self.read.append(cid)
        return self.msgs[cid]

    async def toggle_status(self, cid, status):
        self.resolved.append(cid)

    async def post_private_note(self, cid, text):
        pass


@pytest.fixture
def sweep(monkeypatch):
    def run(cw, now):
        async def listing(inbox_id, max_pages=400):
            return cw.convs
        monkeypatch.setattr(idle, "chatwoot", cw)
        monkeypatch.setattr(idle, "_list_open", listing)
        monkeypatch.setattr(idle.config, "IDLE_FOLLOWUP_INBOXES", [29])
        real_sleep = asyncio.sleep
        monkeypatch.setattr(idle.asyncio, "sleep", lambda s: real_sleep(0))
        return asyncio.run(idle.sweep_once(now))
    idle._silent.clear()
    return run


def test_every_page_is_read(monkeypatch):
    pages = []

    class Resp:
        status_code = 200

        def __init__(self, page):
            self.page = page

        def json(self):
            return {"data": {"payload": [{"id": self.page}] if self.page <= 160 else []}}

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None, params=None):
            pages.append(params["page"])
            return Resp(params["page"])
    monkeypatch.setattr(idle.httpx, "AsyncClient", Client)
    monkeypatch.setattr(idle.chatwoot, "_acct_url", lambda p: p)
    monkeypatch.setattr(idle.chatwoot, "_headers", lambda: {})
    assert len(asyncio.run(idle._list_open(29))) == 160          # was cut at 20 pages (500 chats)


def test_silent_chats_are_read_once_and_replied_ones_closed(sweep):
    now = 1_000_000
    old = now - 4 * 24 * H
    silent = {"id": 1, "last_activity_at": old, "custom_attributes": {}, "meta": {}}
    replied = {"id": 2, "last_activity_at": old, "custom_attributes": {}, "meta": {}}
    msgs = {1: [{"id": 10, "message_type": 1, "created_at": old}],
            2: [{"id": 20, "message_type": 0, "created_at": old - H},
                {"id": 21, "message_type": 1, "created_at": old}]}
    cw = Chatwoot([silent, replied], msgs)
    sweep(cw, now)
    assert cw.read == [1, 2] and cw.resolved == [2]
    cw.read = []
    sweep(cw, now + 900)
    assert cw.read == [2]                       # the silent chat is not read again
    silent["last_activity_at"] = old + H        # until something happens in it
    sweep(cw, now + 1800)
    assert 1 in cw.read
