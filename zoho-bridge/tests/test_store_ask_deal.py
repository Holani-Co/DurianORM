# ISS-932 (chat 21729): a customer gave name, number, pincode and requirement,
# was asked which studio is nearest, answered "Goregaon" — and got the studio's
# address with no deal in Zoho. A store question from a customer whose number we
# hold now creates the deal with that store. All names / numbers are dummies.
import asyncio

import pytest

import social_agent as sa
import store_locator

PHONE = "9876543210"


class Chat:
    def __init__(self, monkeypatch, ca=None, channel="instagram", deals=None, contact="Ravi Kumar",
                 create_ok=True, deals_by_phone=None):
        self.sent, self.created, self.notes, self.private = [], [], [], []
        self.channel = channel
        sender = {"id": 7, "name": contact}
        if channel == "whatsapp":
            sender["phone_number"] = f"+91{PHONE}"
        self.conv = {"custom_attributes": dict(ca or {}), "meta": {"sender": sender}}

        async def send(conv_id, ch, text, conf, trace, note=""):
            self.sent.append(text)

        async def merge(conv_id, attrs):
            self.conv["custom_attributes"].update(attrs)

        async def ok(*a, **k):
            return None

        async def private(conv_id, text):
            self.private.append(text)

        async def get_conv(conv_id):
            return self.conv

        async def load(contact_id):
            return None

        async def create(conv_id, agent_name="", **kw):
            if not create_ok:
                raise RuntimeError("Zoho is down")
            self.created.append(dict(self.conv["custom_attributes"]))
            return {"deal_id": "D1", "created": True}

        async def search(phone):
            assert phone == PHONE
            return {"id": "C1"} if deals else None

        async def contact_deals(cid, limit=10):
            return deals or []

        async def by_phone(phone):
            return deals_by_phone or []

        async def note(module, rec, title, body):
            self.notes.append((rec, body))

        monkeypatch.setattr(sa, "_send", send)
        monkeypatch.setattr(sa, "_deal_creator", create)
        monkeypatch.setattr(sa.chatwoot, "merge_custom_attributes", merge)
        monkeypatch.setattr(sa.chatwoot, "get_conversation", get_conv)
        monkeypatch.setattr(sa.chatwoot, "post_private_note", private)
        for f in ("add_label", "remove_label"):
            monkeypatch.setattr(sa.chatwoot, f, ok)
        monkeypatch.setattr(sa.profile_mod, "load", load)
        monkeypatch.setattr(sa.zoho_crm, "search_contact_by_phone", search)
        monkeypatch.setattr(sa.zoho_crm, "get_contact_deals", contact_deals)
        monkeypatch.setattr(sa.zoho_crm, "search_deals_by_phone", by_phone)
        monkeypatch.setattr(sa.zoho_crm, "create_note", note)
        for k, v in (("STORE_LOCATOR_ENABLED", True), ("STORE_ASK_DEAL_ENABLED", True),
                     ("SOCIAL_AGENT_AUTO_DEAL", True), ("SOCIAL_AGENT_DEAL_NOTES", True),
                     ("SOCIAL_AGENT_STORE_VISIT_ENABLED", True)):
            monkeypatch.setattr(sa.config, k, v)

    def ask(self, *chat, vertical="furniture", meaning="", kind="durian_enquiry"):
        """chat: "D: …" lines are ours, the rest the customer's."""
        msgs = [{"id": i, "message_type": 1 if t.startswith("D: ") else 0, "private": False,
                 "content": t[3:] if t.startswith("D: ") else t} for i, t in enumerate(chat, 1)]
        return asyncio.run(sa._store_fast_path(
            1, self.channel, vertical, msgs,
            {"meaning": meaning, "language": "english", "kind": kind}, conv=self.conv))


PICK_CHAT = ("Hi", "D: Could you share your full name, contact number, city or pincode?",
         f"Ravi Kumar\n{PHONE}\nMumbai",
         "D: What are you planning?", "Complete home interior",
         "D: Which studio is nearest to you?\n1. Full Home Customisation - Mumbai - Goregaon\n"
         "2. Full Home Customisation - Thane - Subhash Nagar", "Goregaon")
PICKED = "The customer says the Goregaon studio is nearest to them."


def test_the_studio_they_pick_gets_the_deal(monkeypatch):
    c = Chat(monkeypatch, {"enquiry_line": "fhc", "enquiry_customer_name": "Ravi Kumar",
                           "retail_customer_phone": PHONE})
    res = c.ask(*PICK_CHAT, vertical="fhc", meaning=PICKED)
    assert res["deal_created"] and len(c.created) == 1
    at_create = c.created[0]
    assert at_create["phase2_category"] == "full_home_customization"
    assert at_create["deal_customer_details"]["phone"] == PHONE
    assert at_create["deal_customer_details"]["city"] == "Mumbai"
    assert c.conv["custom_attributes"]["crm_deals"] == {"fhc": "D1"}
    assert len(c.sent) == 1 and "enquiry is registered" in c.sent[0]
    assert "Full Home Customisation - Mumbai - Goregaon" in c.sent[0]


def test_home_studio_pick_in_the_furniture_account_stays_home_studio(monkeypatch):
    c = Chat(monkeypatch, {"enquiry_line": "fhc"}, channel="whatsapp")
    res = c.ask("Goregaon", meaning="The Goregaon store is nearest to them.")
    assert res["stores"] == "Full Home Customisation - Mumbai - Goregaon" and res["deal_created"]


def test_furniture_showroom_pick(monkeypatch):
    c = Chat(monkeypatch, {"enquiry_line": "furniture"}, channel="whatsapp")
    res = c.ask("Shivaji Nagar", meaning="They choose the Shivaji Nagar showroom in Bengaluru, nearest.")
    assert res["deal_created"]
    assert c.created[0]["retail_deal_owner"]["location"] == "Furniture - Bengaluru - Shivaji Nagar"
    assert c.created[0]["retail_customer_phone"] == PHONE


def test_bare_store_question_on_whatsapp_makes_a_deal(monkeypatch):
    c = Chat(monkeypatch, channel="whatsapp")
    res = c.ask("I want to visit the JP Nagar showroom, please share the address")
    assert res["deal_created"] and "enquiry is registered" in c.sent[0]


def test_number_typed_with_the_question(monkeypatch):
    c = Chat(monkeypatch)
    res = c.ask(f"Ravi Kumar {PHONE}, share JP Nagar showroom address")
    assert res["deal_created"] and c.created[0]["retail_customer_phone"] == PHONE


def test_no_number_gets_the_card_and_no_deal(monkeypatch):
    c = Chat(monkeypatch)
    res = c.ask("JP Nagar showroom address please")
    assert not res["deal_created"] and not c.created
    assert "registered" not in c.sent[0] and "📍" in c.sent[0] and "book a store visit" in c.sent[0]


def test_several_stores_are_asked_then_registered(monkeypatch):
    c = Chat(monkeypatch, channel="whatsapp")
    res = c.ask("Where are you located in Mumbai")
    assert not res["deal_created"] and "nearest to you" in c.sent[0]
    res = c.ask("Where are you located in Mumbai", "D: " + c.sent[0], "Worli",
                meaning="The Worli store is nearest to them.")
    assert res["deal_created"]
    assert c.created[0]["retail_deal_owner"]["location"] == "Furniture - Mumbai - Worli"


def test_open_zoho_lead_gets_a_note_not_a_second_deal(monkeypatch):
    c = Chat(monkeypatch, channel="whatsapp",
             deals=[{"id": "Z9", "Stage": "Follow Up", "Deal_Name": "Ravi Kumar"}])
    c.ask("JP Nagar showroom address please")
    assert not c.created and [n[0] for n in c.notes] == ["Z9"] and "registered" not in c.sent[0]
    c.ask("Kirti Nagar showroom address please")
    assert len(c.notes) == 1 and len(c.sent) == 2


def test_ad_lead_whose_contact_has_no_number_is_found(monkeypatch):
    c = Chat(monkeypatch, channel="whatsapp",
             deals_by_phone=[{"id": "Z5", "Stage": "First Discussion Done"}])
    c.ask("JP Nagar showroom address please")
    assert not c.created and c.notes[0][0] == "Z5"


def test_only_closed_lost_in_zoho_is_a_new_deal(monkeypatch):
    c = Chat(monkeypatch, channel="whatsapp", deals=[{"id": "Z1", "Stage": "Closed Lost"}])
    assert c.ask("JP Nagar showroom address please")["deal_created"]


@pytest.mark.parametrize("ca,kind,deals,text", [
    ({"crm_deals": {"furniture": "D0"}, "crm_deal_id": "D0"}, "durian_enquiry", None, ""),
    ({"after_sales": {"category": "complaint"}}, "durian_enquiry", None, ""),
    ({"handoff_details_asked": "complaint"}, "durian_enquiry", None, ""),
    ({"partnership_forwarded": "job"}, "durian_enquiry", None, ""),
    ({}, "order_or_complaint", None, ""),
    ({}, "durian_enquiry", [{"id": "Z2", "Stage": "Closed Won"}], ""),
    ({}, "durian_enquiry", None, "I want a Durian dealership. "),
])
def test_no_deal_for_these(monkeypatch, ca, kind, deals, text):
    c = Chat(monkeypatch, ca, channel="whatsapp", deals=deals)
    res = c.ask(text + "JP Nagar showroom address please", kind=kind)
    assert not res["deal_created"] and not c.created and not c.notes
    assert len(c.sent) == 1 and "📍" in c.sent[0] and "registered" not in c.sent[0]


def test_zoho_down_still_sends_the_address(monkeypatch):
    c = Chat(monkeypatch, channel="whatsapp", create_ok=False)
    res = c.ask("JP Nagar showroom address please")
    assert not res["deal_created"] and "📍" in c.sent[0] and "registered" not in c.sent[0]
    assert "auto_deal_deferred" in c.conv["custom_attributes"]      # the team is told
    assert any("NOT auto-created" in p for p in c.private)


def test_product_question_is_not_a_store_question(monkeypatch):
    c = Chat(monkeypatch, channel="whatsapp")
    res = c.ask("But can I know the type of animal leather",
                meaning="Asking the leather type before visiting the Kirti Nagar showroom.")
    assert res is None and not c.sent


def test_gurgaon_furniture_is_not_the_doors_store():
    assert store_locator.named_store("furniture", "Gurgaon 67a") is None
    assert all(s["card_name"].startswith("Furniture")
               for s in store_locator.city_stores("furniture", "Gurgaon 67a"))
    assert store_locator.named_store("doors", "Gurgaon MG Road")["card_name"].startswith("Doors")
