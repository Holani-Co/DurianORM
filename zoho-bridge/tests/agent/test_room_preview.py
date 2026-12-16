"""ISS-655: the Fairmont sofa was being discussed, the customer sent a photo of
the room ("I want to see how it will look here") and got a preview of a chair
picked from that photo, after 3.5 minutes of silence. Dummy data; no live LLM."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

import room_preview as rp  # noqa: E402
import social_agent as sa  # noqa: E402
import test_units as tu  # noqa: E402

ROOM = "https://orm.example.com/rails/x/room.jpg"
ASK = "I want to see how it will look here"
FAIRMONT = ("Yes, we found Fairmont sofa options:\n"
            "https://www.durian.in/product/fairmont-ash-grey-premium-leatherette-1-seater-sofa\n"
            "https://www.durian.in/product/fairmont-camel-brown-premium-leatherette-2-seater-sofa")
INVITE = "Your enquiry is registered. Please share a photo of your space to see it there."
SEEN_CHAIR = {"is_product": True, "is_room": False, "category": "chair",
              "suggested_query": "black mesh office chair"}


def _photo(mid, text="", url=ROOM):
    return {"id": mid, "message_type": 0, "content": text,
            "attachments": [{"id": mid, "file_type": "image", "data_url": url}]}


def _in(mid, text):
    return {"id": mid, "message_type": 0, "content": text}


def _out(mid, text, code="agent_reply"):
    return {"id": mid, "message_type": 1, "content": text,
            "content_attributes": {"source": "ai_auto_reply", "short_code": code}}


CHAT = [_in(1, "fairmont sofa ?"), _out(2, FAIRMONT), _photo(6), _in(7, ASK)]


def _find(msgs, verdict=None, meaning=""):
    looked = []

    async def look(url):
        looked.append(url)
        return verdict
    return asyncio.run(rp.find(msgs, sa._is_photo, look, meaning)), looked


@pytest.mark.parametrize("text", [
    ASK, "how will this sofa look in this room?", "will it suit here", "Yahan kaisa lagega?",
    "yaha pe kaisa dikhega", "यहाँ कैसा लगेगा", "can you show how it looks in this living room",
    "Instead of the chair I want the bed here, please create image"])
def test_here_means_the_photo_is_the_room(text):
    room, looked = _find([_in(1, "fairmont sofa ?"), _out(2, FAIRMONT), _photo(3, text)],
                         verdict=SEEN_CHAIR)
    assert room["url"] == ROOM and room["products"] == ["Fairmont"] and room["new"]
    assert looked == []             # settled by the words, no photo check needed


@pytest.mark.parametrize("text", [
    "Looking for a sofa like this, do you have a store here?", "Is this available here?",
    "price of this?", "Please look into this, the leg is broken", "deliver here?", ""])
def test_other_photos_are_not_a_room(text):
    assert _find([_in(1, "hi"), _out(2, "Hello!"), _photo(3, text)])[0] is None


def test_in_my_room_may_still_be_a_product_screenshot():
    text = "How will this look in my living room?"
    chat = [_in(1, "fairmont sofa ?"), _out(2, FAIRMONT), _photo(3, text)]
    assert _find(chat, verdict={"is_room": False})[0] is None
    assert _find(chat, verdict={"is_room": True})[0]
    assert _find(chat, verdict=None)[0]                     # check down, a product is discussed
    assert _find([_photo(3, text)], verdict=None)[0] is None


def test_the_photo_we_asked_for_needs_no_words():
    chat = [_in(1, "fairmont sofa ?"), _out(2, FAIRMONT), _in(3, "ok"), _out(4, INVITE), _photo(7)]
    assert _find(chat, verdict={"is_product": False, "is_room": True})[0]["products"] == ["Fairmont"]
    assert _find(chat, verdict={"is_product": False, "is_room": False})[0] is None    # a selfie
    assert _find(chat, verdict=None)[0]                     # the photo check is down
    other = chat[:-1] + [_photo(7, "Is this one available?")]
    assert _find(other, verdict=None)[0] is None            # their words say otherwise


def test_the_room_is_remembered_for_the_next_answer():
    chat = CHAT + [_out(8, "Which one would you like to see: the 1 seater or the 2 seater?"),
                   _in(9, "2 seater")]
    room, _ = _find(chat)
    assert room["url"] == ROOM and not room["new"]          # no second "got your photo"


def test_the_english_meaning_counts():
    chat = [_in(1, "fairmont sofa ?"), _out(2, FAIRMONT), _photo(3, "इकडे कसा दिसेल")]
    assert _find(chat, meaning="How will it look here?")[0]


def test_products_being_discussed():
    two = _out(2, FAIRMONT + "\nhttps://www.durian.in/product/meagan-slate-grey-fabric-3-seater-sofa")
    assert rp.in_play([two]) == ["Fairmont", "Meagan"]
    assert rp.in_play([_in(1, "meagan price"), two]) == ["Meagan"]      # the one they named
    assert rp.in_play([_in(1, "fairmont sofa ?"), _out(2, FAIRMONT),
                       _in(3, "My name is Jessica")]) == ["Fairmont"]   # a person, not a model
    assert rp.was_discussed("FAIRMONT", CHAT) and not rp.was_discussed("SYNERGY", CHAT)


# ── The preview skill ────────────────────────────────────────────────────────

def _visualize(monkeypatch, family, msgs=None, events=()):
    monkeypatch.setattr(sa.config, "VISUALIZER_ENABLED", True)
    monkeypatch.setattr(sa.config, "VISUALIZER_CONTACT_ALLOWLIST", [])
    ctx = {"conv": {"custom_attributes": {"retail_deal_owner": {"location": "Pune"}}},
           "conv_id": 77, "all_messages": msgs or CHAT, "latest_message": ASK,
           "profile": {"identity": {"phone": {"value": "9876543210"}}, "events": list(events)},
           "room": {"ids": {6}, "url": ROOM, "products": ["Fairmont"], "new": True}}
    return asyncio.run(sa.SKILLS["visualize_in_room"]["handler"](ctx, family=family))


def test_a_product_nobody_asked_about_is_never_previewed(monkeypatch):
    out = _visualize(monkeypatch, "Synergy")
    assert out["sent"] is False and out["denied"] == "wrong_product" and "Fairmont" in out["note"]


def test_the_discussed_product_goes_ahead(monkeypatch):
    out = _visualize(monkeypatch, "Fairmont")
    assert out["denied"] == "need_variant" and "Seater" in out["note"]      # which size / colour


def test_an_earlier_interest_counts(monkeypatch):
    out = _visualize(monkeypatch, "Meagan",
                     events=[{"kind": "interest", "what": "interested in the Meagan sofa"}])
    assert out["denied"] != "wrong_product"


def test_looking_at_the_room_photo_never_suggests_what_stands_in_it(monkeypatch):
    async def look(url):
        raise AssertionError("the room photo must not be read as a product")
    monkeypatch.setattr(sa, "_vision_verdict", look)
    monkeypatch.setattr(sa.config, "PRODUCT_VISION_ENABLED", True)
    monkeypatch.setattr(sa.config, "GEMINI_API_KEY", "k")
    out = asyncio.run(sa.SKILLS["look_at_photo"]["handler"](
        {"all_messages": CHAT, "room": {"ids": {6}, "url": ROOM, "products": ["Fairmont"]}}))
    assert out["is_product"] is False and "suggested_query" not in out
    assert "Fairmont" in out["note"]


# ── The whole turn ───────────────────────────────────────────────────────────

def _turn(monkeypatch, msgs, calls, verdict=None, understood=None, latest=ASK, during=None):
    async def look(url):
        return verdict

    async def no_files(*a, **k):
        return None, {}
    monkeypatch.setattr(sa, "_vision_verdict", look)
    monkeypatch.setattr(sa, "_invoice_step", no_files)
    for k, v in (("PRODUCT_VISION_ENABLED", True), ("GEMINI_API_KEY", "k"),
                 ("VISUALIZER_ENABLED", True), ("VISUALIZER_CONTACT_ALLOWLIST", []),
                 ("VISUALIZER_DAILY_CAP", 10), ("SOCIAL_AUTO_SEND_ENABLED", True)):
        monkeypatch.setattr(sa.config, k, v)
    base = tu._TurnChatwoot.__init__
    monkeypatch.setattr(tu._TurnChatwoot, "__init__",
                        lambda self, _m=None, **kw: base(self, msgs, **kw))
    return tu._scripted_turn(
        monkeypatch, calls, surface="", latest=latest, channel="whatsapp",
        understood=understood or {"kind": "durian_enquiry", "language": "english"}, during=during)


DONE = ("finish", {"reply": "Which one would you like to see: the 1 seater or the 2 seater?",
                   "confidence": 95, "action": "send"})


def test_iss_655_replay(monkeypatch):
    res, cw = _turn(monkeypatch, CHAT, [("look_at_photo", {}), DONE], verdict=SEEN_CHAIR)
    assert "checking how the Fairmont would look in your space" in cw.public[0]["content"]
    prompt = cw.llm_calls[0]["input"][1]["content"]
    assert "THEIR OWN SPACE" in prompt and "Fairmont" in prompt
    assert cw.public[-1]["content"].startswith("Which one") and len(cw.public) == 2


def test_the_empty_room_we_asked_for_is_answered(monkeypatch):
    chat = [_in(1, "fairmont sofa ?"), _out(2, FAIRMONT), _in(3, "ok"), _out(4, INVITE), _photo(7)]
    res, cw = _turn(monkeypatch, chat, [DONE], latest="",
                    verdict={"is_product": False, "is_room": True})
    assert res.get("handled") != "non_product_photo_silent" and len(cw.public) == 2


def test_a_message_sent_after_the_line_still_reruns_the_turn(monkeypatch):
    def more(cw):
        cw.msgs = cw.msgs + [_out(8, "Got your photo", code=rp.ACK_CODE), _in(9, "the 2 seater")]
    res, cw = _turn(monkeypatch, CHAT, [DONE], during=more)
    assert res.get("rerun") and len(cw.public) == 1


def test_the_rerun_does_not_thank_them_twice(monkeypatch):
    res, cw = _turn(monkeypatch, CHAT + [_out(8, "Got your photo", code=rp.ACK_CODE),
                                         _in(9, "the 2 seater")], [DONE])
    assert [m["content"] for m in cw.public] == [DONE[1]["reply"]]


def test_a_complaint_photo_gets_no_preview_line(monkeypatch):
    chat = [_in(1, "fairmont sofa ?"), _out(2, FAIRMONT), _photo(7, "see how bad it looks here")]
    res, cw = _turn(monkeypatch, chat, [DONE], verdict=SEEN_CHAIR, latest="see how bad it looks here",
                    understood={"kind": "order_or_complaint", "language": "english"})
    assert not any("Got your photo" in m["content"] for m in cw.public)
    assert "THEIR OWN SPACE" not in cw.llm_calls[0]["input"][1]["content"]
