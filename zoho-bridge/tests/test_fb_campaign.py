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


_STORES = [
    {"id": "fofo-near", "name": "Varanasi", "card_name": "Furniture - Varanasi", "city": "Varanasi",
     "primary_vertical": "furniture", "verticals": ["furniture"], "store_type": "fofo",
     "lat": 25.32, "lon": 82.97},
    {"id": "coco-patna", "name": "Patna", "card_name": "Furniture - Patna", "city": "Patna",
     "primary_vertical": "furniture", "verticals": ["furniture"], "store_type": "coco",
     "lat": 25.62, "lon": 85.05},
    {"id": "coco-pune", "name": "Baner", "card_name": "Furniture - Pune - Baner", "city": "Pune",
     "primary_vertical": "furniture", "verticals": ["furniture"], "store_type": "COCO",
     "lat": 18.56, "lon": 73.78},
    {"id": "coco-doors", "name": "Doors Lucknow", "card_name": "Doors - Lucknow", "city": "Lucknow",
     "primary_vertical": "doors", "verticals": ["doors", "furniture"], "store_type": "coco",
     "lat": 26.85, "lon": 80.95},
    {"id": "coco-pune-doors", "name": "Doors Baner", "card_name": "Doors - Pune - Baner", "city": "Pune",
     "primary_vertical": "doors", "verticals": ["doors"], "store_type": "coco",
     "lat": 18.561, "lon": 73.781},
]


def _stub_stores(monkeypatch):
    import pincode_resolver
    monkeypatch.setattr(store_locator, "_stores", lambda: [dict(x) for x in _STORES])
    pins = {"221105": (25.33, 82.98), "411045": (18.56, 73.79)}
    monkeypatch.setattr(pincode_resolver, "coords", lambda pin: pins.get(pin))

    async def no_llm(area, city):
        return {}
    monkeypatch.setattr(store_answer, "_area_pincode_llm", no_llm)


def test_store_visit_sends_coco_stores_of_any_vertical(monkeypatch):
    _stub_stores(monkeypatch)
    import pincode_resolver
    monkeypatch.setattr(pincode_resolver, "is_approximate", lambda pin: False)
    run = lambda t: asyncio.run(social_agent.store_visit_find(t))
    got = run("221105")                       # nearest is FOFO → nearest COCO, however far
    assert [st["id"] for st in got["stores"]] == ["coco-patna"] and got["how"] == "pincode"
    assert [st["id"] for st in run("my pincode is 411 045")["stores"]] == ["coco-pune", "coco-pune-doors"]
    assert run("Varanasi")["stores"][0]["id"] == "coco-patna"     # FOFO-only city
    assert run("Lucknow")["stores"][0]["id"] == "coco-doors"      # a COCO Doors store counts
    assert run("blah blah") is None
    monkeypatch.setattr(store_locator, "_tagged_store_ids", lambda pin: {"fofo-near"} if pin == "221999" else set())
    assert run("221999")["stores"][0]["id"] == "coco-patna"     # unmapped pincode, placed by the sheet
    assert {st["id"] for st in store_locator.coco_stores()} == {
        "coco-patna", "coco-pune", "coco-doors", "coco-pune-doors"}


def test_store_visit_reply_sends_card_reasks_once_then_ai(monkeypatch):
    sent, attrs = [], []

    async def merge(conv_id, a):
        attrs.append(a)

    async def send(conv_id, channel, msg, conf, trace, note=""):
        sent.append(msg)

    async def found(text):
        return {"stores": [{"card_name": "Durian Pune"}], "how": "pincode"} if "411001" in text else None

    monkeypatch.setattr(social_agent.chatwoot, "merge_custom_attributes", merge)
    monkeypatch.setattr(social_agent, "_send", send)
    monkeypatch.setattr(social_agent, "store_visit_find", found)
    monkeypatch.setattr(store_locator, "format_card", lambda st: st["card_name"])
    msgs = [{"id": 1, "message_type": 1, "content": campaign_buttons.DEFAULTS["Visit the store"]["reply"]},
            {"id": 2, "message_type": 0, "content": "411001"}]
    reply = lambda ca_: asyncio.run(social_agent._store_visit_reply(5, "whatsapp", "furniture", msgs, ca_))
    res = reply({})
    assert res["handled"] == "store_visit_reply" and "Durian Pune" in sent[-1]
    assert attrs[-1] == {"store_visit_ask_at": None, "store_visit_reasked": None}
    msgs[1]["content"] = "Xyzpur"                                   # short, not found → ask pincode once
    assert reply({})["handled"] == "store_visit_reask" and sent[-1] == social_agent.STORE_VISIT_REASK
    assert attrs[-1] == {"store_visit_reasked": True}
    assert reply({"store_visit_reasked": True}) is None             # second miss → the AI
    msgs[1]["content"] = "400999"                                   # a pincode we can't place → area asked
    assert reply({})["handled"] == "store_visit_reask" and sent[-1] == social_agent.STORE_VISIT_REASK_AREA
    msgs[1]["content"] = "what is the price of a sofa?"
    assert reply({}) is None and len(sent) == 3
