# ISS-849 (conv 18694): an existing customer's warranty complaint got product
# links, a new sales deal (to a deactivated showroom → reporting manager) and a
# nurture message 20 minutes after a formal complaint.
import asyncio
from datetime import datetime, timedelta, timezone

import crm_automation
import social_agent as sa


def test_existing_customer_block():
    won = [{"deal": "Ravi Kumar", "stage": "Closed Won", "since": "2025-04"}]
    block = sa.existing_customer_block(won)
    assert "EXISTING CUSTOMER" in block and "Closed Won, 2025-04" in block
    assert sa.existing_customer_block([]) == ""


def test_past_purchases_checked_once_and_cached(monkeypatch):
    calls, merged = [], []

    async def search(phone):
        calls.append(phone)
        return {"id": "c1"}

    async def deals(cid, limit=10):
        return [{"Deal_Name": "Ravi Kumar", "Stage": "Closed Won", "Created_Time": "2025-04-29T10:00:00"},
                {"Deal_Name": "Ravi Kumar", "Stage": "Qualified Deal", "Created_Time": "2026-12-01T10:00:00"}]

    async def merge(cid, a):
        merged.append(a)
    monkeypatch.setattr(sa.zoho_crm, "search_contact_by_phone", search)
    monkeypatch.setattr(sa.zoho_crm, "get_contact_deals", deals)
    monkeypatch.setattr(sa.chatwoot, "merge_custom_attributes", merge)
    conv = {"meta": {"sender": {"phone_number": "+919876543210"}}, "custom_attributes": {}}
    won = asyncio.run(sa._past_purchases(conv, 1, "whatsapp", {}))
    assert won == [{"deal": "Ravi Kumar", "stage": "Closed Won", "since": "2025-04"}]
    assert asyncio.run(sa._past_purchases(conv, 1, "whatsapp", {})) == won and calls == ["9876543210"]
    assert merged and "crm_past_purchases" in merged[0]


def test_no_deal_for_after_sales_chat(monkeypatch):
    made = []

    async def creator(*a, **k):
        made.append(1)
        return {"deal_id": "1", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    ctx = {"conv_id": 1, "conv": {"custom_attributes": {"after_sales": {"category": "complaint"}}}}
    assert asyncio.run(sa._create_deal_or_defer(ctx)) is False
    ctx = {"conv_id": 1, "conv": {"custom_attributes": {}}, "escalate": {"category": "complaint"}}
    assert asyncio.run(sa._create_deal_or_defer(ctx)) is False and made == []


def test_after_sales_marks_chat_and_notes_existing_deal(monkeypatch):
    notes, merged = [], []

    async def note(module, did, title, body):
        notes.append((did, body))

    async def merge(cid, a):
        merged.append(a)
    monkeypatch.setattr(sa.zoho_crm, "create_note", note)
    monkeypatch.setattr(sa.chatwoot, "merge_custom_attributes", merge)
    conv = {"custom_attributes": {"crm_deals": {"furniture": "555"}}}
    asyncio.run(sa._mark_after_sales(1, conv, "complaint", "116000"))
    asyncio.run(sa._mark_after_sales(1, conv, "complaint", "116000"))      # once only
    assert len(notes) == 1 and notes[0][0] == "555" and "#116000" in notes[0][1]
    assert conv["custom_attributes"]["after_sales"]["category"] == "complaint"


def test_warranty_routes_to_complaint_in_prompt():
    prompt = sa._system_prompt("", "Whatsapp Furniture", "furniture", datetime.now(timezone.utc),
                               "", "", 1, "", "", channel="whatsapp")
    assert "AFTER-SALES OR A NEW PURCHASE" in prompt and "WARRANTY question (category order_status)" not in prompt


def test_nurture_paused_for_open_complaint(monkeypatch):
    now = datetime.now(timezone.utc)
    attrs = {}

    async def conv(cid):
        return {"custom_attributes": attrs}
    monkeypatch.setattr(crm_automation.chatwoot, "get_conversation", conv)
    assert asyncio.run(crm_automation._complaint_open(1)) is False
    attrs["zoho_tickets"] = [{"source": "auto_complaint", "created_at": now.isoformat()}]
    assert asyncio.run(crm_automation._complaint_open(1)) is True
    attrs["zoho_tickets"] = [{"source": "auto_complaint",
                              "created_at": (now - timedelta(days=45)).isoformat()}]
    assert asyncio.run(crm_automation._complaint_open(1)) is False
    attrs["after_sales"] = {"category": "complaint", "at": now.isoformat()}
    assert asyncio.run(crm_automation._complaint_open(1)) is True
