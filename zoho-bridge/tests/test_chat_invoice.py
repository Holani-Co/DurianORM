"""ISS-858 (chat 18990, website Furniture Bot): a PDF invoice sent after the
complaint ticket was raised went to the photo check, and the reply said "We're
unable to check the attached invoice right now, so we won't guess its details".
Dummy data only."""
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chat_invoice  # noqa: E402
import social_agent as sa  # noqa: E402

_PDF = {"id": 1, "file_type": "file", "data_url": "https://orm.example.com/rails/x/invoice.pdf"}
_JPG = {"id": 2, "file_type": "image", "data_url": "https://orm.example.com/rails/x/photo.jpg"}
_NOW = datetime.now(timezone.utc).isoformat()
_CA = {"zoho_tickets": [{"id": "900001", "number": "12345", "created_at": _NOW,
                         "source": "auto_complaint"}]}


def _in(i, text="", atts=None):
    return {"id": i, "message_type": 0, "private": False, "content": text,
            "attachments": atts or []}


def _out(i, text):
    return {"id": i, "message_type": 1, "private": False, "content": text}


_CHAT = [_in(1, "The chair makes noise"),
         _out(2, "Thank you for letting us know. Your complaint reference number is #12345."),
         _in(3, "", [_PDF])]


def test_a_pdf_is_a_document_not_a_photo():
    assert chat_invoice.is_document(_PDF) and not chat_invoice.is_image(_PDF)
    assert chat_invoice.is_image(_JPG) and not chat_invoice.is_document(_JPG)
    assert chat_invoice.is_document({"file_type": "image", "file_name": "bill.pdf"})
    # a PDF-only message no longer goes down the silent-photo path
    assert sa._silent_photo_burst(_CHAT) is None


def test_what_is_read():
    assert [a["id"] for _m, a in chat_invoice.to_read(_CHAT, {})] == [1]
    photo = _CHAT[:2] + [_in(3, "", [_JPG])]
    assert chat_invoice.to_read(photo, {}) == []                     # a product photo
    assert [a["id"] for _m, a in chat_invoice.to_read(photo, _CA)] == [2]   # in a complaint
    billish = _CHAT[:2] + [_in(3, "here is my invoice", [_JPG])]
    assert [a["id"] for _m, a in chat_invoice.to_read(billish, {})] == [2]


def test_the_cant_read_line_never_goes_out():
    reply = ("We're unable to check the attached invoice right now, so we won't guess its "
             "details. Your complaint about noise from the chair has already been routed to "
             "customer support under reference #12345.")
    assert chat_invoice.CANT_READ_RE.search(reply)
    out = chat_invoice.drop_cant_read(reply)
    assert out == ("Your complaint about noise from the chair has already been routed to "
                   "customer support under reference #12345.")
    assert chat_invoice.CANT_READ_RE.search("Sorry, I can't open PDF files here.")
    assert not chat_invoice.CANT_READ_RE.search("Please check the attached brochure.")
    assert sa.hold_reason("We couldn't read the bill you sent.", surface="", prof={},
                          sources="")[0] == "reply says we can't read what the customer sent"


def test_only_about_the_file():
    assert chat_invoice.only_about_the_file(_CHAT)
    assert chat_invoice.only_about_the_file(_CHAT[:2] + [_in(3, "invoice attached", [_PDF])])
    assert not chat_invoice.only_about_the_file(
        _CHAT[:2] + [_in(3, "invoice attached, when will the technician come?", [_PDF])])


def test_marker_never_says_photo():
    doc = {"document_type": "invoice", "invoice_number": "INV-1001",
           "document_date": "2025-08-01", "amount": "24999", "currency": "INR"}
    m = chat_invoice.agent_marker([doc])
    assert "invoice no INV-1001" in m and "dated 2025-08-01" in m and "INR 24999" in m
    assert "NEVER say you cannot" in chat_invoice.agent_marker([])
    assert "type the number" in chat_invoice.agent_marker([])


def _run_step(monkeypatch, msgs, ca, docs):
    sent, added = [], []

    async def reader(conv_id, mid, content, atts):
        return docs

    async def files(ticket, conv_id, d, atts):
        added.append((ticket["number"], d, [a["id"] for a in atts]))
        return True

    async def send(conv_id, channel, reply, conf, trace, note=""):
        sent.append(reply)
    monkeypatch.setattr(sa, "document_reader_hook", reader)
    monkeypatch.setattr(sa, "complaint_files_hook", files)
    monkeypatch.setattr(sa, "_send", send)
    monkeypatch.setattr(sa.config, "SOCIAL_AUTO_SEND_ENABLED", True)
    res = asyncio.run(sa._invoice_step({"id": 7}, 7, "website", msgs, ca))
    return res, sent, added


def test_file_after_the_complaint_goes_on_the_ticket(monkeypatch):
    doc = {"document_type": "invoice", "invoice_number": "INV-1001"}
    (done, read), sent, added = _run_step(monkeypatch, _CHAT, _CA, [doc])
    assert done["handled"] == "file_added_to_complaint" and done["ticket"] == "12345"
    assert added == [("12345", [doc], [1])]
    assert sent == [chat_invoice.added_line("12345")]
    assert "#12345" in sent[0] and "unable" not in sent[0].lower()
    # unreadable: still added, same line — never "we can't read it"
    (done, read), sent, added = _run_step(monkeypatch, _CHAT, _CA, [])
    assert done and sent == [chat_invoice.added_line("12345")] and read == {3: []}


def test_no_ticket_or_a_question_goes_to_the_agent_with_what_was_read(monkeypatch):
    doc = {"document_type": "invoice", "invoice_number": "INV-1001"}
    (done, read), sent, _ = _run_step(monkeypatch, _CHAT, {}, [doc])
    assert done is None and sent == [] and read == {3: [doc]}
    ask = _CHAT[:2] + [_in(3, "when will the technician come?", [_PDF])]
    (done, read), sent, _ = _run_step(monkeypatch, ask, _CA, [doc])
    assert done is None and sent == []
    # an old ticket (outside the reuse window) is not added to
    old = {"zoho_tickets": [{"id": "1", "number": "9", "created_at": "2025-01-01T00:00:00+00:00"}]}
    (done, _), sent, _ = _run_step(monkeypatch, _CHAT, old, [doc])
    assert done is None and sent == []


# ── ISS-1003: scam files, payment proof, letters ─────────────────────────────

def _f(name, text=""):
    return [_in(1, text, [{"id": 1, "file_type": "file",
                           "data_url": f"https://orm.example.com/rails/x/{name}"}])]


def test_dangerous_files():
    for name, text in (("SOA_3.zip", ""), ("T.No.1_2.zip", "forward this invoice to your "
                       "finance manager"), ("57-PR.img", ""), ("a.zip%3Bfilename*=", "Statement "
                       "of Account, apni company ke Finance Head ko"), ("Reconciliation_Report.zip", ""),
                       ("setup.exe", "sofa photos"),
                       ("2026_1_9.zip-filename*=", "Please open it on a computer and review it")):
        assert chat_invoice.dangerous_file(_f(name, text)), (name, text)
    for name, text in (("floor-plan.zip", "drawings of my flat"), ("photos.zip", ""),
                       ("invoice.pdf", "forward to your finance manager"), ("bill.jpg", "")):
        assert chat_invoice.dangerous_file(_f(name, text)) == "", (name, text)


def test_just_paid():
    for t in ("", "Payment done", "Hey, I paid \u20b9800.00 to Durian Industries Limited using paytm."):
        assert chat_invoice.just_paid(_f("p.pdf", t)), t
    for t in ("payment done please confirm", "paid but not delivered", "amount deducted twice",
              "paid, delivery kab hogi", "Is this ok?"):
        assert not chat_invoice.just_paid(_f("p.pdf", t)), t


def test_only_payment_proof():
    paid = {"document_type": "payment_screenshot", "payment_status": "paid"}
    msgs = _f("p.pdf")
    assert chat_invoice.only_payment_proof(msgs, [paid])
    assert chat_invoice.only_payment_proof(msgs, [{"document_type": "payment_screenshot"}])
    assert not chat_invoice.only_payment_proof(msgs, [])
    assert not chat_invoice.only_payment_proof(msgs, [{**paid, "payment_status": "failed"}])
    assert not chat_invoice.only_payment_proof(msgs, [{"document_type": "invoice"}])
    two = [_in(1, "", [_PDF]), _in(2, "", [_JPG])]           # and a photo that isn't one
    assert not chat_invoice.only_payment_proof(two, [paid])


def test_letter_wins_over_a_bill_and_photos_of_letters_are_read():
    legal = {"document_type": "legal_notice", "summary": "S"}
    assert chat_invoice.letter([{"document_type": "complaint_letter"}, legal])[0] == "legal"
    assert chat_invoice.letter([{"document_type": "invoice"}]) == ("", {})
    for t in ("legal notice from my advocate", "payment done", "gpay"):
        assert chat_invoice.to_read([_in(1, t, [_JPG])], {}), t
    assert not chat_invoice.to_read([_in(1, "price of this sofa", [_JPG])], {})


def test_reader_schema_lists_every_field():
    import document_extractor as de
    schema = de.DOCUMENT_RESPONSE_SCHEMA["schema"]
    assert set(schema["required"]) == set(schema["properties"])
    assert {"legal_notice", "complaint_letter"} <= set(
        schema["properties"]["document_type"]["enum"])
