# Replies to our WhatsApp campaigns (sent to existing interested leads) never
# open a second deal for someone already in Zoho — the reply is noted on their
# deal instead.
import asyncio

import campaign_leads as cl


def _env(monkeypatch, conv, deal=None):
    calls = {"notes": [], "merged": [], "private": []}

    class _CW:
        async def get_conversation(self, cid):
            return conv

        async def merge_custom_attributes(self, cid, attrs):
            calls["merged"].append(attrs)

        async def post_private_note(self, cid, text):
            calls["private"].append(text)

    async def search(phone):
        return {"id": "c1"} if deal else None

    async def deals(cid, limit=5):
        return [deal] if deal else []

    async def note(module, did, title, body):
        calls["notes"].append((did, body))
    monkeypatch.setattr(cl, "chatwoot", _CW())
    monkeypatch.setattr(cl.zoho_crm, "search_contact_by_phone", search)
    monkeypatch.setattr(cl.zoho_crm, "get_contact_deals", deals)
    monkeypatch.setattr(cl.zoho_crm, "create_note", note)
    return calls


CAMPAIGN_CONV = {"additional_attributes": {"reply_campaign": {"title": "Franchise WOFX - 7 Dec"}},
                 "meta": {"sender": {"phone_number": "+919876543210"}}, "custom_attributes": {}}


def test_existing_lead_reply_is_noted_and_blocks_a_new_deal(monkeypatch):
    calls = _env(monkeypatch, CAMPAIGN_CONV, {"id": "555", "Deal_Name": "Ravi Kumar", "Stage": "Qualified"})
    deal = asyncio.run(cl.existing_lead_reply(1, None, "Yes I am interested"))
    assert deal["id"] == "555"
    assert calls["notes"][0][0] == "555" and "Franchise WOFX - 7 Dec" in calls["notes"][0][1]
    assert "Yes I am interested" in calls["notes"][0][1]
    assert {"campaign_existing_deal": "555"} in calls["merged"]


def test_new_lead_goes_the_normal_way(monkeypatch):
    calls = _env(monkeypatch, CAMPAIGN_CONV, None)
    assert asyncio.run(cl.existing_lead_reply(1, None, "Yes")) is None and calls["notes"] == []


def test_not_a_campaign_reply(monkeypatch):
    conv = {"meta": {"sender": {"phone_number": "+919876543210"}}, "custom_attributes": {}}
    calls = _env(monkeypatch, conv, {"id": "555"})
    assert asyncio.run(cl.existing_lead_reply(1, None, "hi")) is None and calls["notes"] == []


def test_button_tap_is_named_in_the_note(monkeypatch):
    conv = {**CAMPAIGN_CONV, "custom_attributes": {"campaign_button": "I'll Visit the Expo"}}
    calls = _env(monkeypatch, conv, {"id": "555"})
    asyncio.run(cl.existing_lead_reply(1, None, "I'll Visit the Expo"))
    assert "tapped “I'll Visit the Expo”" in calls["notes"][0][1]


def test_agent_creates_no_deal_for_an_existing_lead(monkeypatch):
    import social_agent as sa
    _env(monkeypatch, CAMPAIGN_CONV, {"id": "555"})
    made = []

    async def creator(*a, **k):
        made.append(1)
        return {"deal_id": "9", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    ctx = {"conv_id": 1, "conv": dict(CAMPAIGN_CONV), "latest_message": "interested"}
    assert asyncio.run(sa._create_deal_or_defer(ctx)) is False and made == []
