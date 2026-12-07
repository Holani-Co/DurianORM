# ISS-796 (conv 17375): a complaint email during the OpenAI outage. The gate
# treated "AI failed" as "nothing given": it asked for all three details
# (including the description the customer had written), flagged no one, and
# left the chat waiting after the team raised the ticket by hand.
import asyncio

import main

_COMPLAINT = ("Sir, my order was delivered yesterday. The installer opened the sealed "
              "pack and found the glass mirror cracked along its length. Please replace it.")


def _env(monkeypatch, gate, phones=(), order_ids=(), attrs=None):
    calls = {"merges": [], "sent": [], "flagged": 0, "removed": []}

    class _CW:
        async def merge_custom_attributes(self, cid, a):
            calls["merges"].append(a)

        async def remove_label(self, cid, label):
            calls["removed"].append(label)

        async def send_outgoing_message(self, cid, text, to_emails=None, **k):
            calls["sent"].append(text)

        async def get_conversation(self, cid):
            return {"custom_attributes": attrs or {}}

    async def _llm(name, text, have_phone):
        return dict(gate)

    async def _flag(cid, channel):
        calls["flagged"] += 1

    async def _noop(*a, **k):
        pass
    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main, "_complaint_gate_llm", _llm)
    monkeypatch.setattr(main, "_extract_phones", lambda text, cap=3: list(phones))
    monkeypatch.setattr(main, "_extract_order_ids", lambda text: list(order_ids))
    monkeypatch.setattr(main, "_flag_agent_needed", _flag)
    monkeypatch.setattr(main, "_label_conversation", _noop)
    monkeypatch.setattr(main.config, "COMPLAINT_DETAILS_MAX_ASKS", 3)
    return calls


_DOWN = {"reason": "", "order_ref": "", "ask_reply": "", "failed": True}


def test_ai_down_uses_customer_text_and_asks_only_missing(monkeypatch):
    calls = _env(monkeypatch, _DOWN)
    audit, proceed = asyncio.run(main._run_complaint_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Broken mirror", _COMPLAINT, attempt=0))
    assert proceed is False and len(calls["sent"]) == 1
    ask = calls["sent"][0]
    assert "order ID" in ask and "phone number" in ask
    assert "description of the issue" not in ask       # they already described it
    assert calls["flagged"] == 1                         # a person must look
    assert "reason" not in audit[0]


def test_ai_down_with_order_and_phone_proceeds(monkeypatch):
    calls = _env(monkeypatch, _DOWN, phones=["9876543210"], order_ids=["D#12345"])
    audit, proceed = asyncio.run(main._run_complaint_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Broken mirror", _COMPLAINT, attempt=0))
    assert proceed is True and calls["sent"] == []
    details = next(m["complaint_details"] for m in calls["merges"] if "complaint_details" in m)
    assert details["reason"].startswith("Sir, my order was delivered")


def test_ai_down_on_reply_does_not_repeat_ask(monkeypatch):
    calls = _env(monkeypatch, _DOWN)
    audit, proceed = asyncio.run(main._run_complaint_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Re: Broken mirror", "ok", attempt=1))
    assert proceed is False and calls["sent"] == [] and calls["flagged"] == 1
    assert "not sent again" in audit[0].lower()


def test_vague_text_is_not_a_reason():
    assert main._complaint_text_reason("Very bad service") == ""
    assert main._complaint_text_reason(_COMPLAINT)


def test_ai_working_keeps_its_own_ask(monkeypatch):
    calls = _env(monkeypatch, {"reason": "", "order_ref": "", "ask_reply": "Please describe it."})
    asyncio.run(main._run_complaint_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Hi", "Hi", attempt=0))
    assert calls["sent"] == ["Please describe it."] and calls["flagged"] == 0


def test_team_action_ends_the_wait(monkeypatch):
    calls = _env(monkeypatch, _DOWN, attrs={"pending_complaint_details": {"attempts": 1}})
    asyncio.run(main._end_complaint_wait(1, "ticket raised (manual)"))
    assert {"pending_complaint_details": None} in calls["merges"]
    assert main.COMPLAINT_DETAILS_NEEDED_LABEL in calls["removed"]


def test_end_wait_is_a_noop_when_not_waiting(monkeypatch):
    calls = _env(monkeypatch, _DOWN, attrs={})
    asyncio.run(main._end_complaint_wait(1, "forwarded by the team"))
    assert calls["merges"] == [] and calls["removed"] == []


def test_failed_classifier_card(monkeypatch):
    notes = []

    class _CW:
        async def get_conversation(self, cid):
            return {"custom_attributes": {}}

        async def merge_custom_attributes(self, cid, a):
            pass

        async def post_private_note(self, cid, text, *a, **k):
            notes.append(text)

    async def _noop(*a, **k):
        pass
    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main, "_label_conversation", _noop)
    monkeypatch.setattr(main, "_flag_agent_needed", _noop)
    asyncio.run(main._post_category_decision(
        1, {"category": "fallback", "confidence": 0.0, "failed": True}))
    assert notes and "couldn't read this email" in notes[0] and "****" not in notes[0]
