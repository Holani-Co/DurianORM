# ISS-654 (conv 13813): repeated product link, UP-dealer salesperson, and a
# "no call yet" chase-up handled as a complaint.
import asyncio

import main
import social_agent as sa

DUNE = "https://www.durian.in/product/dune-clear-glass-coffee-and-center-table"


def _msgs(*pairs):
    return [{"message_type": t, "private": False, "content": c} for t, c in pairs]


# --- 1. repeated product link -------------------------------------------------

def test_repeated_link_dropped_name_and_price_kept():
    history = _msgs((1, f"Dune — ₹20,640 (MRP ₹51,600): {DUNE}"))
    reply = (f"We understand you'd like it bigger. Dune — ₹20,640: {DUNE}\n"
             "Our showroom team will confirm the larger size.")
    out = sa.drop_repeated_links(reply, history, "Little bigger")
    assert DUNE not in out and "Dune — ₹20,640" in out and "larger size" in out


def test_link_pasted_by_customer_counts_as_seen():
    history = _msgs((0, DUNE))
    out = sa.drop_repeated_links(f"The Dune table: {DUNE} — we can check a larger size.",
                                 history, "this one but bigger")
    assert DUNE not in out


def test_new_link_kept_and_link_ask_honoured():
    cole = "https://www.durian.in/product/cole-glass-coffee-table"
    history = _msgs((1, f"Dune: {DUNE}"))
    assert cole in sa.drop_repeated_links(f"Also Cole: {cole}", history, "more options?")
    assert DUNE in sa.drop_repeated_links(f"Here it is: {DUNE}", history, "send the link again")


def test_dm_prompt_has_no_repeat_link_rule():
    assert "NEVER REPEAT A PRODUCT LINK" in sa._NO_REPEAT_LINK_RULE


# --- 2. salesperson for stores sharing a deal owner -----------------------------

def test_store_sales_person_matches_card_and_showroom_names():
    agra = main._store_sales_person("Furniture - Agra - Sikandra")
    assert agra["id"] == "3608871000001898422"
    assert main._store_sales_person("Agra - Sikandra") == agra
    assert main._store_sales_person("Furniture - Lucknow - Arjunganj") == {}   # not confirmed yet
    assert main._store_sales_person("") == {}


def test_rejected_sales_person_retried_without_it(monkeypatch):
    monkeypatch.setattr(main.config, "ZOHO_CRM_SALES_PERSON_FIELD", "Sales_Person")
    seen = []

    async def create(fields):
        seen.append(dict(fields))
        if "Sales_Person" in fields:
            raise RuntimeError("INVALID_DATA api_name Sales_Person")
        return {"id": "1"}
    deal = asyncio.run(main._create_deal_keeping_campaign_optional(
        create, {"Sales_Person": {"id": "x"}, "City": "Agra"}, False, 1))
    assert deal == {"id": "1"} and "Sales_Person" not in seen[-1] and seen[-1]["City"] == "Agra"


# --- 3. chase-up is not a complaint ----------------------------------------------

def test_chase_up_detection():
    for t in ("No call from your store", "Kab tak call aegi mere pas",
              "still waiting for a call", "nobody contacted me yet",
              "when will someone call me?", "I have not received any call",
              "haven't been contacted yet"):
        assert sa.is_chase_up(t), t
    for t in ("The sofa arrived broken", "No call about my delivery, order id 4521",
              "I want a bigger table", "I have not received my sofa",
              "not got the product yet"):
        assert not sa.is_chase_up(t), t


def _escalate_ctx(ca, latest):
    return {"conv": {"custom_attributes": ca}, "conv_id": 1, "surface": "",
            "latest_message": latest, "profile": {}}


def test_complaint_with_deal_becomes_chase_up(monkeypatch):
    async def _fields(*a):
        return {"Stage": "Follow Up"}
    monkeypatch.setattr(sa.zoho_crm, "get_deal_fields", _fields)
    ctx = _escalate_ctx({"crm_deal_id": "999", "phase2_category": "product_enquiry"},
                        "No call from your store")
    res = asyncio.run(sa._sk_escalate(ctx, reason="no call", category="complaint",
                                      details="customer says no call from the store yet"))
    assert res["escalated"] and ctx["escalate"]["category"] == "chase_up"


def test_complaint_without_deal_stays_complaint(monkeypatch):
    async def _noop(*a, **k):
        pass
    monkeypatch.setattr(sa.chatwoot, "merge_custom_attributes", _noop)
    ctx = _escalate_ctx({}, "No call from your store")
    asyncio.run(sa._sk_escalate(ctx, category="complaint",
                                details="customer says nobody called after the visit",
                                phone="9876543210"))
    assert (ctx["escalate"] or {}).get("category", "complaint") == "complaint"


def test_chase_up_note_on_deal(monkeypatch):
    notes, private = [], []

    async def _note(module, did, title, body):
        notes.append((module, did, body))

    async def _private(cid, text, *a, **k):
        private.append(text)
    monkeypatch.setattr(sa.zoho_crm, "create_note", _note)
    monkeypatch.setattr(sa.chatwoot, "post_private_note", _private)
    conv = {"custom_attributes": {"crm_deals": {"furniture": "555"},
                                  "retail_deal_owner": {"location": "Furniture - Agra - Sikandra"}}}
    res = asyncio.run(sa._chase_up_note(1, conv, "whatsapp", "No call from your store"))
    assert res["noted"] and notes[0][:2] == ("Deals", "555")
    assert "Furniture - Agra - Sikandra" in notes[0][2] and "not a complaint" in private[0]
    assert sa._CHASE_UP_LINES[1] in sa._LINE_TRANSLATIONS
