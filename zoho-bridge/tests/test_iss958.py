# ISS-958 (conv 22518): a customer chasing the showroom for an update while the
# deal is still Qualified is emailed to the store team (cc the follow-up owner),
# not handled as a complaint with a Zoho Desk ticket.
import asyncio

import partnership_forward as pf
import social_agent as sa

QUALIFIED = "Qualified Deal (Please Select This )"


def _ctx(ca, latest):
    return {"conv": {"custom_attributes": ca}, "conv_id": 1, "surface": "",
            "latest_message": latest, "profile": {}}


def _deal_ca():
    return {"crm_deals": {"furniture": "555"}, "crm_deal_id": "555", "crm_deal_no": "D-1001",
            "retail_deal_owner": {"location": "Furniture - Pune - Baner",
                                  "crm_email": "pune.store@example.com"}}


def _stage(monkeypatch, stage, owner_email="pune.store@example.com"):
    async def fields(did, names):
        return {"Stage": stage, "Owner": {"name": "Pune Store", "email": owner_email}}
    monkeypatch.setattr(sa.zoho_crm, "get_deal_fields", fields)


def test_followup_detection():
    for t in ("When they can able to share the update?", "Any update?",
              "Please ask the showroom to call me", "When will the store confirm?",
              "No call from your store", "need a callback", "update kab doge"):
        assert sa.is_showroom_followup(t), t
    for t in ("The sofa arrived broken", "Any update on my refund?",
              "I want a bigger table", "When will my delivery come?"):
        assert not sa.is_showroom_followup(t), t


def test_qualified_deal_followup_is_not_a_complaint(monkeypatch):
    _stage(monkeypatch, QUALIFIED)
    ctx = _ctx(_deal_ca(), "When they can able to share the update?")
    res = asyncio.run(sa._sk_escalate(ctx, reason="waiting for update", category="complaint",
                                      details="waiting for stock confirmation"))
    assert res["escalated"] and ctx["escalate"]["category"] == "showroom_followup"
    deal = ctx["followup_deals"][0]
    assert deal["owner_email"] == "pune.store@example.com"
    assert deal["store"] == "Furniture - Pune - Baner" and deal["deal_no"] == "D-1001"


def test_contacted_deal_keeps_old_behaviour(monkeypatch):
    _stage(monkeypatch, "First Discussion Done")
    ctx = _ctx(_deal_ca(), "No call from your store")
    asyncio.run(sa._sk_escalate(ctx, category="complaint", details="no call from the store yet"))
    assert ctx["escalate"]["category"] == "chase_up"


def test_stored_stage_used_when_zoho_unreadable(monkeypatch):
    async def fields(did, names):
        return {}
    monkeypatch.setattr(sa.zoho_crm, "get_deal_fields", fields)
    ca = {**_deal_ca(), "crm_deal_stage": QUALIFIED}
    deals = asyncio.run(sa._qualified_deals(ca))
    assert deals and deals[0]["owner_email"] == "pune.store@example.com"


def test_forward_goes_to_store_cc_followup_owner(monkeypatch):
    sent, merged = [], []
    monkeypatch.setattr(pf.config, "PARTNERSHIP_FORWARD_INBOX_ID", 7)
    monkeypatch.setattr(pf.config, "SHOWROOM_FOLLOWUP_CC", "followup.owner@example.com")
    monkeypatch.delenv("LOCAL_FORWARD_OVERRIDE", raising=False)

    async def send(conv_id, category, source_id, to, cc, name, subject, body, pdf):
        sent.append((source_id, to, cc, subject, body))

    async def msgs(cid):
        return [{"message_type": 0, "content": "Any update?", "created_at": 1797500000}]

    async def merge(cid, attrs):
        merged.append(attrs)

    async def inbox_name(i):
        return "Whatsapp Furniture"
    monkeypatch.setattr(pf, "_send", send)
    monkeypatch.setattr(pf.chatwoot, "get_conversation_messages", msgs)
    monkeypatch.setattr(pf.chatwoot, "merge_custom_attributes", merge)
    monkeypatch.setattr(pf.chatwoot, "get_inbox_name", inbox_name)
    conv = {"inbox_id": 29, "meta": {"sender": {"name": "Ravi Kumar"}}, "custom_attributes": {}}
    deals = [{"deal_id": "555", "deal_no": "D-1001", "store": "Furniture - Pune - Baner",
              "owner_email": "Pune.Store@example.com"}]
    res = asyncio.run(pf.forward_followup(1, conv, "whatsapp", deals, "stock check"))
    assert res["forwarded"] and sent[0][1] == "pune.store@example.com"
    assert sent[0][2] == "followup.owner@example.com" and sent[0][0] == "followupfwd_1"
    assert "Qualified" in sent[0][4] and "D-1001" in sent[0][4] and "Ravi Kumar" in sent[0][3]
    assert pf._FOLLOWUP_ATTR in merged[0]

    # Same day again: already with the store, no second email.
    conv["custom_attributes"][pf._FOLLOWUP_ATTR] = merged[0][pf._FOLLOWUP_ATTR]
    again = asyncio.run(pf.forward_followup(1, conv, "whatsapp", deals))
    assert again.get("already") and len(sent) == 1


def test_no_store_email_goes_to_followup_owner(monkeypatch):
    sent = []
    monkeypatch.setattr(pf.config, "PARTNERSHIP_FORWARD_INBOX_ID", 7)
    monkeypatch.setattr(pf.config, "SHOWROOM_FOLLOWUP_CC", "followup.owner@example.com")
    monkeypatch.delenv("LOCAL_FORWARD_OVERRIDE", raising=False)

    async def send(conv_id, category, source_id, to, cc, *a):
        sent.append((to, cc))

    async def noop(*a, **k):
        return []
    monkeypatch.setattr(pf, "_send", send)
    monkeypatch.setattr(pf.chatwoot, "get_conversation_messages", noop)
    monkeypatch.setattr(pf.chatwoot, "merge_custom_attributes", noop)
    res = asyncio.run(pf.forward_followup(1, {"custom_attributes": {}}, "whatsapp",
                                          [{"deal_id": "555", "owner_email": ""}]))
    assert res["forwarded"] and sent == [("followup.owner@example.com", "")]


def test_followup_line_translated():
    assert sa._FOLLOWUP_LINE in sa._LINE_TRANSLATIONS


# ── ISS-1020: nobody in Cc by default, the customer's number in the email, the
#    chat labelled for a call, and the customer told even when an earlier
#    hand-over is still open ──────────────────────────────────────────────────

def test_store_email_has_the_phone_and_no_cc_by_default(monkeypatch):
    import config
    assert config.SHOWROOM_FOLLOWUP_CC == "" and config.FOLLOWUP_CALL_LABEL == "follow-up-call"
    sent = []
    monkeypatch.setattr(pf.config, "PARTNERSHIP_FORWARD_INBOX_ID", 7)
    monkeypatch.delenv("LOCAL_FORWARD_OVERRIDE", raising=False)

    async def send(conv_id, category, source_id, to, cc, name, subject, body, pdf):
        sent.append((to, cc, body))

    async def noop(*a, **k):
        return []
    monkeypatch.setattr(pf, "_send", send)
    monkeypatch.setattr(pf.chatwoot, "get_conversation_messages", noop)
    monkeypatch.setattr(pf.chatwoot, "merge_custom_attributes", noop)
    deals = [{"deal_id": "555", "owner_email": "pune.store@example.com"}]
    conv = {"custom_attributes": {}, "meta": {"sender": {"phone_number": "+919876543210"}}}
    asyncio.run(pf.forward_followup(1, conv, "whatsapp", deals))
    to, cc, body = sent[0]
    assert to == "pune.store@example.com" and cc == ""
    assert "Phone: +919876543210" in body and "today on the number above" in body
    # no number known → the email doesn't point at one
    asyncio.run(pf.forward_followup(2, {"custom_attributes": {}}, "instagram", deals))
    assert "Phone:" not in sent[1][2] and "number above" not in sent[1][2]
    # no store email and nobody in Cc → not sent, a person is flagged
    res = asyncio.run(pf.forward_followup(3, {"custom_attributes": {}}, "whatsapp",
                                          [{"deal_id": "555", "owner_email": ""}]))
    assert res == {"forwarded": False, "reason": "no_recipient"} and len(sent) == 2


def _label_env(monkeypatch, forward):
    labels, notes = [], []

    async def add_label(cid, lb):
        labels.append((cid, lb))

    async def note(cid, text):
        notes.append(text)

    async def noop(*a, **k):
        return None

    async def fwd(*a, **k):
        return forward
    monkeypatch.setattr(sa.chatwoot, "ensure_label", noop)
    monkeypatch.setattr(sa.chatwoot, "add_label", add_label)
    monkeypatch.setattr(sa.chatwoot, "post_private_note", note)
    monkeypatch.setattr(sa.zoho_crm, "create_note", noop)
    monkeypatch.setattr(sa.partnership_forward, "forward_followup", fwd)
    return labels, notes


def test_waiting_customer_is_labelled_for_a_call(monkeypatch):
    deals = [{"deal_id": "555", "store": "Furniture - Pune - Baner"}]
    labels, notes = _label_env(monkeypatch, {"forwarded": True,
                                             "recipient": "pune.store@example.com", "cc": ""})
    asyncio.run(sa._showroom_followup(1, {}, "whatsapp", "When will they call?", deals))
    assert labels == [(1, "follow-up-call")]
    assert "`follow-up-call` added" in notes[0] and "(cc" not in notes[0]
    # deal past Qualified (chase-up) → same label
    asyncio.run(sa._chase_up_note(2, {"custom_attributes": _deal_ca()}, "whatsapp", "No call yet"))
    assert labels[-1] == (2, "follow-up-call") and "`follow-up-call` added" in notes[1]
    # asked again the same day: no second email or note, but labelled again
    labels, notes = _label_env(monkeypatch, {"forwarded": True, "already": True})
    asyncio.run(sa._showroom_followup(1, {}, "whatsapp", "Still no call", deals))
    assert labels == [(1, "follow-up-call")] and notes == []


def test_followup_call_chat_is_not_auto_resolved():
    assert sa.waiting_on_a_person({"labels": ["follow-up-call"]})
    assert sa.waiting_on_a_person({"labels": ["agent-needed-whatsapp"]})
    assert not sa.waiting_on_a_person({"labels": ["follow-up", "deal-created"]})
    assert not sa.waiting_on_a_person({})
