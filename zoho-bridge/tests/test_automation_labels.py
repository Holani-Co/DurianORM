# Each CRM automation labels the WhatsApp chat it writes in, so the team can
# filter WhatsApp Furniture / FHC chats by automation.
import asyncio

import crm_automation as ca


def _rule(rid):
    return next(r for r in ca.DEFAULT_DOC["rules"] if r["id"] == rid)


def test_every_default_rule_has_its_automation_label():
    labels = {r["id"]: ca.automation_label(r) for r in ca.DEFAULT_DOC["rules"]}
    assert all(labels.values())
    assert labels["ws_qualified"] == "auto-fhc-workspaces"
    assert labels["fb_campaign_qualified"] == labels["fb_campaign_interested"] == "auto-fb-campaign-form"
    assert labels["furniture_walkin_review"] == "auto-google-review"
    enquiry = {labels[r["id"]] for r in ca.DEFAULT_DOC["rules"] if r["line"].startswith("new_enquiry_")}
    assert enquiry == {"auto-enquiry-registered"}
    nurture = {r["line"]: labels[r["id"]] for r in ca.DEFAULT_DOC["rules"]
               if r["line"] in ("furniture", "doors", "franchise") and "review" not in r["id"]}
    assert nurture == {"furniture": "auto-furniture-nurture", "doors": "auto-doors-nurture",
                       "franchise": "auto-franchise-nurture"}


def test_review_rule_added_in_settings_and_new_lines():
    showroom = {"id": "x1", "line": "furniture", "template": "durian_store_review",
                "name": "Furniture · New showroom walk-in deal → Google review request"}
    assert ca.automation_label(showroom) == "auto-google-review"
    assert ca.automation_label({"id": "x2", "line": "laminates_new"}) == "auto-laminates-new"
    assert ca.automation_label({"id": "x3", "line": "furniture", "label": "Festive Offer"}) == "festive-offer"
    assert ca.automation_label({"id": "x4"}) == ""


def test_label_chat_creates_the_label_once_and_never_raises(monkeypatch):
    ensured, added = [], []

    async def ensure(title, color="", show_on_sidebar=True):
        ensured.append(title)

    async def add(conv_id, label):
        added.append((conv_id, label))

    monkeypatch.setattr(ca.chatwoot, "ensure_label", ensure)
    monkeypatch.setattr(ca.chatwoot, "add_label", add)
    monkeypatch.setattr(ca, "_LABELS_ENSURED", set())
    asyncio.run(ca.label_chat(11, _rule("fb_campaign_qualified")))
    asyncio.run(ca.label_chat(12, _rule("fb_campaign_interested")))
    assert ensured == ["auto-fb-campaign-form"]
    assert added == [(11, "auto-fb-campaign-form"), (12, "auto-fb-campaign-form")]

    async def broken(conv_id, label):
        raise RuntimeError("chatwoot down")

    monkeypatch.setattr(ca.chatwoot, "add_label", broken)
    asyncio.run(ca.label_chat(13, _rule("ws_qualified")))  # no exception
