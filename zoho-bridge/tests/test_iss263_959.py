# ISS-263: the email complaint gate counts what the customer's attachment shows
# and never asks for something it already has. ISS-959: an info@ email already
# sent to the right team is not forwarded again — it is resolved.
import asyncio

import info_routing
import main

DOC = {"document_type": "invoice", "invoice_number": "INV-1001, INV-1002",
       "other_details": [{"label": "Contact Number", "value": "98765 43210"}]}


def test_document_refs_from_attachment():
    ref, phones = main._document_refs([DOC])
    assert ref == "INV-1001" and phones == ["9876543210"]
    assert main._document_refs([]) == ("", [])


def test_ask_repeating_known_detail_is_caught():
    asks_order = "Could you please provide your order ID or invoice/bill number?"
    assert main._ask_repeats_known(asks_order, have_order=True, have_phone=False)
    assert not main._ask_repeats_known(asks_order, have_order=False, have_phone=True)
    asks_phone = "Please share the phone number the order was registered with."
    assert main._ask_repeats_known(asks_phone, have_order=False, have_phone=True)
    assert not main._ask_repeats_known("Our team will contact you soon.", True, True)


def _gate(monkeypatch, docs, llm_ask):
    sent, merged = [], []

    async def llm(name, text, have_phone):
        return {"reason": "sofa leg broken on delivery", "order_ref": "", "ask_reply": llm_ask}

    async def documents(conv_id, wait=20.0):
        return docs

    async def send(conv_id, body, to_emails=None, **_):
        sent.append(body)

    async def merge(conv_id, attrs):
        merged.append(attrs)

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(main, "_complaint_gate_llm", llm)
    monkeypatch.setattr(main, "_extracted_documents", documents)
    monkeypatch.setattr(main.chatwoot, "send_outgoing_message", send)
    monkeypatch.setattr(main.chatwoot, "merge_custom_attributes", merge)
    monkeypatch.setattr(main.chatwoot, "remove_label", noop)
    monkeypatch.setattr(main, "_label_conversation", noop)
    audit, proceed = asyncio.run(main._run_complaint_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Broken sofa", "The sofa leg broke on delivery.",
        attempt=0))
    return audit, proceed, sent, merged


def test_attachment_details_complete_the_complaint(monkeypatch):
    audit, proceed, sent, merged = _gate(monkeypatch, [DOC], "")
    assert proceed and not sent
    assert merged[0]["complaint_details"]["order_id"] == "INV-1001"
    assert merged[0]["complaint_details"]["phone"] == "9876543210"


def test_ask_only_for_what_is_missing(monkeypatch):
    docs = [{"invoice_number": "INV-1001"}]             # order known, phone not
    audit, proceed, sent, _ = _gate(
        monkeypatch, docs, "Thank you. Could you please provide your order ID or invoice/bill number?")
    assert not proceed and len(sent) == 1
    assert "phone number" in sent[0] and "invoice/bill number" not in sent[0]


def test_already_addressed_to_team():
    rules = {"categories": {"customer_complaint": {"action": "hold",
                                                   "handled_by": ["customersupport@example.com"]},
                            "finance": {"action": "forward", "forward_to": "accounts@example.com"}}}
    to_cc = info_routing.email_addresses(["CustomerSupport@example.com"],
                                         "info@example.com, Store <store@example.com>")
    assert to_cc == {"customersupport@example.com", "info@example.com", "store@example.com"}
    hold = {"route": "hold", "category": "customer_complaint"}
    assert info_routing.already_addressed(hold, rules, to_cc) == ["customersupport@example.com"]
    fwd = {"route": "forward", "category": "finance"}
    assert info_routing.already_addressed(fwd, rules, to_cc) == []
    assert info_routing.already_addressed(fwd, rules, {"accounts@example.com"}) == ["accounts@example.com"]
    review = {"route": "review", "category": "customer_complaint"}
    assert info_routing.already_addressed(review, rules, to_cc) == []


def test_info_email_already_with_team_is_resolved_not_forwarded(monkeypatch):
    calls = {"sent": 0, "status": [], "notes": []}
    rules = {"categories": {"customer_complaint": {"action": "hold", "display_name": "Customer complaint",
                                                   "handled_by": ["customersupport@example.com"]}}}

    async def decide(*a, **k):
        return info_routing.route({"category": "customer_complaint", "confidence": 0.9}, rules, 0.6)

    async def conv(cid):
        return {"id": cid, "custom_attributes": {}, "meta": {"sender": {"email": "ravi@example.com"}}}

    async def send(*a, **k):
        calls["sent"] += 1

    async def status(cid, s):
        calls["status"].append(s)

    async def note(cid, text):
        calls["notes"].append(text)

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(main.info_routing, "decide", decide)
    monkeypatch.setattr(main.info_routing, "load_rules", lambda *a, **k: rules)
    monkeypatch.setattr(main.chatwoot, "get_conversation", conv)
    monkeypatch.setattr(main.chatwoot, "toggle_status", status)
    monkeypatch.setattr(main.chatwoot, "post_private_note", note)
    monkeypatch.setattr(main.chatwoot, "merge_custom_attributes", noop)
    monkeypatch.setattr(main.chatwoot, "add_label", noop)
    monkeypatch.setattr(main, "_info_send", send)
    monkeypatch.setattr(main, "_info_label", noop)
    monkeypatch.setattr(main.config, "INFO_ROUTING_DRY_RUN", False)
    monkeypatch.setattr(main.config, "RESOLVE_AFTER_FORWARD", True)
    data = {"id": 5, "content": "My sofa arrived broken.", "conversation": {"id": 9},
            "content_attributes": {"email": {"to": ["customersupport@example.com"],
                                             "cc": ["info@example.com"]}}}
    res = asyncio.run(main._handle_info_inbox(data))
    assert res["info_routing"] == "already_addressed" and calls["sent"] == 0
    assert calls["status"] == ["resolved"]
    assert "Already sent to customersupport@example.com" in calls["notes"][0]
