"""ISS-930 (and ISS-263): an Instagram customer complained, was asked for their
number and bill, sent a photo of the invoice — and got "doesn't show a product",
no reply, no complaint. Dummy data only; no live LLM."""
import asyncio
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

import chat_invoice  # noqa: E402
import document_extractor as de  # noqa: E402
import social_agent as sa  # noqa: E402
import test_units as tu  # noqa: E402

_DAY = 86400
_IMG = {"id": 2, "file_type": "image", "data_url": "https://orm.example.com/rails/x/bill.jpg"}
_BILL = {"document_type": "invoice", "invoice_number": "DIL2627ABC0123",
         "document_date": "07-11-2026", "items": "BENJAMIN 3-seater sofa x1",
         "customer_phone": "9876543210", "message_id": 7}
_TEXT = "The sofa delivered has defects, loose cushioning and a cut underneath."


def _msgs(photo_at=1000 + 900, caption=""):
    return [
        {"id": 5, "message_type": 0, "content": _TEXT, "created_at": 1000},
        {"id": 6, "message_type": 1, "created_at": 1023,
         "content": "We're sorry. Please share your contact number and invoice number."},
        {"id": 7, "message_type": 0, "content": caption, "created_at": photo_at,
         "attachments": [_IMG]}]


def _turn(monkeypatch, docs, *, msgs=None, asked="complaint", verdict=None, calls=()):
    cap = {"details": None, "phone": None, "files": None}
    msgs = msgs or _msgs()

    async def reader(conv_id, mid, content, atts):
        return docs

    async def ticket(conv_id, conv, details, phone):
        cap.update(details=details, phone=phone)
        return {"ticket": {"id": "900001"}, "number": "12345"}

    async def files(tk, conv_id, d, atts):
        cap["files"] = (tk["id"], d, [a["id"] for a in atts])
        return True

    async def forward(*a, **k):
        return {"forwarded": False}

    async def look(url):
        return verdict
    monkeypatch.setattr(sa, "document_reader_hook", reader)
    monkeypatch.setattr(sa, "complaint_ticket_hook", ticket)
    monkeypatch.setattr(sa, "complaint_files_hook", files)
    monkeypatch.setattr(sa.partnership_forward, "run", forward)
    monkeypatch.setattr(sa, "_vision_verdict", look)
    monkeypatch.setattr(sa.config, "PRODUCT_VISION_ENABLED", True)
    monkeypatch.setattr(sa.config, "GEMINI_API_KEY", "k")
    base = tu._TurnChatwoot.__init__

    def with_chat(self, _msgs_ignored=None, **kw):
        base(self, msgs, **kw)
    monkeypatch.setattr(tu._TurnChatwoot, "__init__", with_chat)
    res, cw = tu._scripted_turn(
        monkeypatch, list(calls), surface="", latest="", teams={"complaint": 4},
        conv_extra={"custom_attributes": {"handoff_details_asked": asked} if asked else {}})
    return res, cw, cap


def test_the_bill_we_asked_for_raises_the_complaint(monkeypatch):
    # the photo check says "not a product" — it must not matter
    res, cw, cap = _turn(monkeypatch, [_BILL], verdict={"is_product": False})
    assert res["handled"] == "agent_escalated" and res["category"] == "complaint"
    assert cw.llm_calls == []                       # decided in code
    assert _TEXT in cap["details"] and "DIL2627ABC0123" in cap["details"]
    assert cap["phone"] == "9876543210"             # the buyer's number on the bill
    assert cap["files"] == ("900001", [_BILL], [2])  # the bill is on the ticket
    assert cw.team == 4 and "complaint" in cw.labels
    assert "#12345" in cw.public[0]["content"]
    assert "contact number" not in cw.public[0]["content"]
    assert not any("show a product" in m["content"] for m in cw.private)


def test_a_damage_photo_or_unreadable_bill_raises_it_too(monkeypatch):
    res, cw, cap = _turn(monkeypatch, [], verdict=None)
    assert res["handled"] == "agent_escalated" and cap["files"][2] == [2]
    assert "share your contact number" in cw.public[0]["content"]   # none known


def test_a_greeting_card_or_a_late_photo_raises_nothing(monkeypatch):
    card = {"is_product": False, "is_forward": True}
    monkeypatch.setattr(sa.config, "SPAM_PHOTO_RESOLVE_ENABLED", True)
    res, cw, cap = _turn(monkeypatch, [], verdict=card)
    assert res["handled"] in ("spam_photo_resolved", "non_product_photo_silent")
    assert cap["details"] is None


def test_the_answer_window():
    ca = {"handoff_details_asked": "complaint"}
    assert chat_invoice.completes_complaint(_msgs(), ca)
    assert not chat_invoice.completes_complaint(_msgs(photo_at=1023 + 30 * _DAY), ca)
    assert not chat_invoice.completes_complaint(_msgs(), {})
    assert not chat_invoice.completes_complaint(_msgs(), {"handoff_details_asked": "job"})
    # a question with the photo is for the agent
    assert not chat_invoice.completes_complaint(_msgs(caption="When will you come?"), ca)


@pytest.mark.parametrize("verdict", [{"is_product": False, "is_bill": True}, None])
def test_a_bill_out_of_the_blue_reaches_the_agent(monkeypatch, verdict):
    # None: the photo check is down — the invoice reader still recognises it
    res, cw, _ = _turn(monkeypatch, [_BILL], asked=None, verdict=verdict,
                       calls=[("finish", {"reply": "Thank you. How can we help with this "
                                          "purchase?", "confidence": 95, "action": "send"})])
    assert res.get("handled") != "non_product_photo_silent" and len(cw.llm_calls) == 1
    assert "DIL2627ABC0123" in cw.llm_calls[0]["input"][1]["content"]


def test_asking_for_details_labels_the_chat_complaint(monkeypatch):
    cw = tu._TurnChatwoot([])
    monkeypatch.setattr(sa, "chatwoot", cw)
    ctx = {"conv": {"custom_attributes": {}}, "conv_id": 77, "surface": "",
           "incoming_all": [_TEXT], "profile": {}, "latest_message": _TEXT}
    out = asyncio.run(sa._sk_escalate(ctx, category="complaint", details=_TEXT))
    assert out["missing"] == ["their contact number"]
    assert cw.labels == ["complaint"] and cw.team is None      # no person yet: AI keeps reading


def test_durian_invoice_prefix_is_put_right():
    assert de.fix_durian_invoice_no("DLI2627ABC0123") == "DIL2627ABC0123"
    assert de.fix_durian_invoice_no("D1L2627 ABC0123") == "DIL2627ABC0123"
    assert de.fix_durian_invoice_no("QT-DM-000022") == "QT-DM-000022"
    out = de._normalise({"customer_phone": "+91 98765 43210", "invoice_number": ""})
    assert out["customer_phone"] == "9876543210"
    assert de._normalise({"customer_phone": "1800 209 3242"})["customer_phone"] == ""


def test_a_sideways_photo_is_turned_before_it_is_read(monkeypatch):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (80, 40), "white").save(buf, "JPEG")

    async def top(data, mime):
        return "right"
    monkeypatch.setattr(de, "_page_top", top)
    data, mime = asyncio.run(de._upright(buf.getvalue(), "image/jpeg"))
    assert Image.open(io.BytesIO(data)).size == (40, 80) and mime == "image/jpeg"
    # bytes that are no image: read as they came
    assert asyncio.run(de._upright(b"xx", "image/png")) == (b"xx", "image/png")
