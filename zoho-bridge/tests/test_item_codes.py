# ISS-647 (conv 13665): "RlCH/37827 /HB.. wheels" is a Workspaces office chair's
# item code; the agent asked whether it was an order or invoice number.
import asyncio

import pytest

import item_codes
import main
import social_agent as sa

_DOC = {"products": [
    {"code": "RICH/37826/HB", "name": "RICH/37826", "category": "Revolving Leatherette Chair",
     "range": "Workspaces (office)", "url": "https://www.durian.in/product/rich37826",
     "back": "High Back", "material": "Leatherette", "colour": "Black"},
    {"code": "RICH/37826/LB", "name": "RICH/37826", "category": "Revolving Leatherette Chair",
     "range": "Workspaces (office)", "url": "https://www.durian.in/product/rich378262",
     "back": "Low Back"},
    {"code": "ADILON/CT", "name": "Adilon", "category": "Coffee & Center Tables",
     "range": "Furniture", "url": "https://www.durian.in/product/adilon"},
]}


@pytest.fixture(autouse=True)
def _codes():
    old = (item_codes._index, item_codes._families)
    item_codes._load(_DOC)
    yield
    item_codes._index, item_codes._families = old


def test_typo_code_resolves_to_family():
    hits = item_codes.find("RlCH/37827 /HB.. wheels")
    assert len(hits) == 1 and hits[0]["match"] == "family"
    line = item_codes.describe(hits[0])
    assert "RICH/37827/HB" in line and "Revolving Leatherette Chair" in line and "High Back" in line


def test_exact_parent_and_spaced_codes():
    assert item_codes.find("RICH/37826/HB")[0]["match"] == "exact"
    hit = item_codes.find("model RICH/37826 please")[0]
    assert hit["match"] in ("exact", "variants") and "rich37826" in item_codes.describe(hit)
    assert item_codes.find("ADILON / CT top cracked")[0]["code"] == "ADILON/CT"


def test_not_codes():
    for t in ("and/or", "12/05/2024", "24/7 support", "w/o glass",
              "Invoice No. DIL2021UN12725", "sofa 3/2 seater"):
        assert item_codes.find(t) == [], t


def test_agent_gets_item_code_block_and_code_is_not_gibberish():
    block = sa.item_code_block(["repair", "RlCH/37827 /HB.. wheels"])
    assert "NOT order or invoice numbers" in block and "RICH/37827/HB" in block
    assert sa.item_code_block(["hello"]) == ""
    assert sa._could_be_real("RICH/37826/HB")


def test_complaint_gate_drops_item_code_as_order_ref(monkeypatch):
    merges, sent = [], []

    class _CW:
        async def merge_custom_attributes(self, cid, a):
            merges.append(a)

        async def send_outgoing_message(self, cid, text, **k):
            sent.append(text)

        async def remove_label(self, *a):
            pass

    async def _llm(name, text, have_phone):
        return {"reason": "chair wheels broken", "order_ref": "RICH/37826/HB", "ask_reply": "Order ID?"}

    async def _noop(*a, **k):
        pass
    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main, "_complaint_gate_llm", _llm)
    monkeypatch.setattr(main, "_extract_phones", lambda t, cap=3: ["9876543210"])
    monkeypatch.setattr(main, "_extract_order_ids", lambda t: [])
    monkeypatch.setattr(main, "_label_conversation", _noop)
    monkeypatch.setattr(main, "_flag_agent_needed", _noop)
    audit, proceed = asyncio.run(main._run_complaint_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Chair repair",
        "RICH/37826/HB wheels broken", attempt=0))
    assert proceed is False and "order id" in audit[0]          # still asks for the real order id
    pending_or_capture = [m for m in merges if "pending_complaint_details" in m]
    assert pending_or_capture


def test_ticket_shows_product(monkeypatch):
    import zoho
    assert "Product (item code)" in open(zoho.__file__).read()
