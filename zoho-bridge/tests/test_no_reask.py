"""ISS-883 (chat 19295, website Furniture Bot): the customer sent name, number
and "Faridabad, 121006" seconds apart; the reply still asked for their city or
pincode, then offered four showrooms before knowing they had come about chairs
they bought. Dummy data only."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import social_agent as sa  # noqa: E402


def _in(i, text):
    return {"id": i, "message_type": 0, "private": False, "content": text}


def _out(i, text):
    return {"id": i, "message_type": 1, "private": False, "content": text}


_ASK = ("We'd be happy to connect you with a Durian expert. To assist you better, please "
        "share your full name, contact number, city or pincode, and what furniture "
        "you're looking for.")
_CHAT = [_in(1, "Hi"), _out(2, "Welcome to Durian!"), _in(3, "Talk to Durian Expert"),
         _out(4, _ASK), _in(5, "Ravi Kumar"), _in(6, "9876543210"), _in(7, "Pune, 411001")]


def test_details_typed_in_the_chat_are_held():
    held = sa.held_in_chat(_CHAT)
    assert held["phone"] == "9876543210" and held["pincode"] == "411001"
    assert held["city"] == "Pune"
    # an order number is not a pincode
    assert not sa.held_in_chat([_in(1, "order DE#234567")]).get("pincode")


def test_a_place_in_the_chat_is_never_asked_again_even_with_an_empty_profile():
    held = sa.held_in_chat(_CHAT)
    reask = "Thank you, Ravi. Please share your city or pincode."
    assert sa.reasks_known_details(reask, {}, conv_id=19295, chat_held=held)
    # each detail on its own: a phone alone is enough to flag a phone ask
    assert sa.reasks_known_details("Please share your contact number.", {},
                                   chat_held={"phone": "9876543210"})
    # nothing typed → asking is fine
    assert not sa.reasks_known_details(reask, {}, conv_id=19295, chat_held={})


def test_a_mixed_ask_keeps_the_question_we_still_need(monkeypatch):
    held = sa.held_in_chat(_CHAT)
    reply = ("Thank you, Ravi Kumar. Please share your city or pincode and tell us what "
             "furniture you're looking for, so we can assist you better.")

    async def rewrite(sentences, labels):
        assert "their city or pincode" in labels
        return ["Please tell us what furniture you're looking for, so we can assist you better."]
    monkeypatch.setattr(sa, "_rewrite_sentences", rewrite)
    out = asyncio.run(sa.without_reasks(reply, {}, conv_id=19295, chat_held=held))
    assert "city or pincode" not in out and "what furniture" in out
    assert out.startswith("Thank you, Ravi Kumar.")

    # a rewrite that still re-asks is not trusted → the sentence is dropped
    async def bad(sentences, labels):
        return ["Please share your pincode and what you need."]
    monkeypatch.setattr(sa, "_rewrite_sentences", bad)
    out = asyncio.run(sa.without_reasks(reply, {}, conv_id=19295, chat_held=held))
    assert out == "Thank you, Ravi Kumar."


def test_wait_while_details_are_still_coming():
    assert sa.details_still_coming(_CHAT[:5])          # name only so far
    assert sa.details_still_coming(_CHAT[:6])          # number, no place yet
    assert not sa.details_still_coming(_CHAT)          # everything is in
    assert not sa.details_still_coming(_CHAT[:3])      # we asked for nothing


def test_no_showroom_choice_before_we_know_what_they_want():
    ctx = {"all_messages": _CHAT, "conv": {"custom_attributes": {}}}
    res = {"routed": False, "options": ["Furniture - Pune - A", "Furniture - Pune - B"]}
    out = sa._need_first(ctx, dict(res), "", "Ravi Kumar")
    assert not out.get("options") and out["missing"] == ["what they are looking for"]
    assert "Do NOT list showrooms" in out["note"]
    # a past buyer is asked whether it is a new purchase at all
    ctx["conv"]["custom_attributes"]["crm_past_purchases"] = {"won": [{"deal": "x"}]}
    assert "something they bought" in sa._need_first(ctx, dict(res), "", "Ravi Kumar")["note"]
    # once they have said what they want, the choice is offered as before
    assert sa._need_first(ctx, dict(res), "a 3-seater sofa", "Ravi Kumar") == res
    said = _CHAT + [_in(8, "looking for a dining table")]
    assert sa._need_first({"all_messages": said, "conv": {}}, dict(res), "", "Ravi Kumar") == res


def test_stale_draft_is_never_sent_after_the_last_rerun(monkeypatch):
    calls = []

    async def handle(conv, conv_id, channel, surface, latest, latest_id, rerun_ok=True):
        calls.append(rerun_ok)
        return {"rerun": True, "latest_message": "x", "latest_msg_id": 9} if rerun_ok \
            else {"deferred": "newer_messages"}

    async def get_conv(cid):
        return {"id": cid}
    monkeypatch.setattr(sa, "_handle_locked", handle)
    monkeypatch.setattr(sa, "eligible", lambda c, ch: True)
    monkeypatch.setattr(sa.chatwoot, "get_conversation", get_conv)
    res = asyncio.run(sa.maybe_handle({"id": 19295}, "website"))
    assert res == {"deferred": "newer_messages"}
    assert calls == [True] + [True] * (sa._MAX_RERUNS - 1) + [False]
