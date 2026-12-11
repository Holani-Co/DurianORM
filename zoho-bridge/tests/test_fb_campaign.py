"""FB campaign form message (furniture number, COCO stores) and the
"Visit the store" button → store address."""
import asyncio

import campaign_buttons
import crm_automation as ca
import social_agent
import store_answer
import store_locator


def _deal(**kw):
    deal = {"id": "1", "Layout": {"name": "Standard"}, "Business_Verticals": "",
            "Lead_Source": "FB Campaign Form", "Stage": "Qualified Deal (Please Select This )",
            "Owner": {"id": "9", "name": "Pune Showroom"}}
    deal.update(kw)
    return deal


def _rules(doc):
    return {r["id"]: r for r in doc["rules"] if r["id"].startswith("fb_campaign_")}


def test_default_doc_has_the_two_rules_switched_off():
    rules = _rules(ca.DEFAULT_DOC)
    assert set(rules) == {"fb_campaign_qualified", "fb_campaign_interested"}
    for r in rules.values():
        assert not r["enabled"] and r["template"] == ca.FB_CAMPAIGN_TEMPLATE
        assert r["phone_group"] == "fb_campaign" and r["once_per_phone_days"] == 30
        assert not r.get("exclusive")
    line = next(ln for ln in ca.DEFAULT_DOC["lines"] if ln["id"] == "fb_campaign_furniture")
    assert line["inbox_id"] == 29


def test_an_older_doc_gains_the_line_and_rules():
    old = {"enabled": True, "team": [], "lines": [dict(ln) for ln in ca.DEFAULT_LINES],
           "rules": []}
    doc = ca.with_lines(old)
    assert set(_rules(doc)) == {"fb_campaign_qualified", "fb_campaign_interested"}
    assert ca.with_lines(doc) == doc


def test_only_fb_form_deals_of_coco_stores_on_qualified_or_interested(monkeypatch):
    kinds = {"9": "coco", "8": "fofo"}
    monkeypatch.setattr(store_locator, "owner_store_type", lambda oid, name="": kinds.get(str(oid), ""))
    doc = ca.with_lines({"enabled": True, "team": [],
                         "lines": [dict(ln) for ln in ca.DEFAULT_LINES], "rules": []})
    rules = _rules(doc)
    qual, inter = rules["fb_campaign_qualified"], rules["fb_campaign_interested"]
    deal = _deal()
    assert ca.stage_matches(qual, deal) and not ca.stage_matches(inter, deal)
    assert ca.rule_applies(doc, qual, deal)[0]
    assert ca.stage_matches(inter, _deal(Stage="Interested"))
    assert ca.rule_applies(doc, inter, _deal(Stage="Interested"))[0]
    assert not ca.rule_applies(doc, qual, _deal(Owner={"id": "8", "name": "X Dealer Showroom"}))[0]
    assert not ca.rule_applies(doc, qual, _deal(Lead_Source="Website"))[0]
    assert not ca.rule_applies(doc, qual, _deal(Layout={"name": "Home Studio"}))[0]
    assert not ca.rule_applies(doc, qual, _deal(Business_Verticals="Doors"))[0]
    assert not ca.rule_applies(doc, inter, _deal(Stage="Closed Lost"))[0]


def test_visit_the_store_button_asks_where_and_stays_open_48h():
    spec = campaign_buttons.match("Visit the Store")
    assert spec and spec["store_visit"] and "pincode" in spec["reply"]
    now = 1_000_000.0
    assert campaign_buttons.store_visit_pending({"store_visit_ask_at": now - 3600}, now)
    assert not campaign_buttons.store_visit_pending({"store_visit_ask_at": now - 49 * 3600}, now)
    assert not campaign_buttons.store_visit_pending({}, now)
    assert not campaign_buttons.store_visit_pending({"store_visit_ask_at": None}, now)


def test_store_visit_find_pincode_then_name(monkeypatch):
    seen = {}

    def resolve(line, pincode=None, **_):
        seen["pin"] = pincode
        return {"card_name": "Durian Pune", "name": "Pune"}

    async def find(line, text, earlier=None, lookup=None):
        return {"stores": [{"card_name": "Durian Baner"}], "how": "named"}

    monkeypatch.setattr(store_locator, "resolve", resolve)
    monkeypatch.setattr(store_answer, "find", find)
    got = asyncio.run(social_agent.store_visit_find("furniture", "my pincode is 411 001"))
    assert got["how"] == "pincode" and seen["pin"] == "411001"
    got = asyncio.run(social_agent.store_visit_find("furniture", "Baner store"))
    assert got["how"] == "named"


def test_store_visit_reply_sends_card_and_clears_the_ask(monkeypatch):
    sent, attrs = [], []

    async def merge(conv_id, a):
        attrs.append(a)

    async def send(conv_id, channel, msg, conf, trace, note=""):
        sent.append(msg)

    async def found(line, text):
        return {"stores": [{"card_name": "Durian Pune"}], "how": "pincode"} if "411001" in text else None

    monkeypatch.setattr(social_agent.chatwoot, "merge_custom_attributes", merge)
    monkeypatch.setattr(social_agent, "_send", send)
    monkeypatch.setattr(social_agent, "store_visit_find", found)
    monkeypatch.setattr(store_locator, "format_card", lambda s: s["card_name"])
    msgs = [{"id": 1, "message_type": 1, "content": campaign_buttons.DEFAULTS["Visit the store"]["reply"]},
            {"id": 2, "message_type": 0, "content": "411001"}]
    res = asyncio.run(social_agent._store_visit_reply(5, "whatsapp", "furniture", msgs))
    assert res["handled"] == "store_visit_reply" and "Durian Pune" in sent[0]
    assert attrs == [{"store_visit_ask_at": None}]
    msgs[1]["content"] = "what is the price of a sofa"
    assert asyncio.run(social_agent._store_visit_reply(5, "whatsapp", "furniture", msgs)) is None
    assert len(sent) == 1 and len(attrs) == 2
