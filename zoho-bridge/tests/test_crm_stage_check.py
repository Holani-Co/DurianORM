"""ISS-907: ORM finds stage changes itself (Zoho's webhook only covers Qualified),
retries a new deal first seen without a mobile, and resends once after a
temporary WhatsApp error."""
import asyncio
import os
import tempfile
from datetime import timedelta

import config_store
import crm_automation as ca

WALKIN = {"id": "walkin_review", "name": "Walkin review", "enabled": True, "trigger": "deal_stage",
          "line": "furniture", "stage": "Walkin", "match": [], "template": "durian_store_review",
          "language": "en", "delay_hours": 0, "only_if_still_in_stage": False,
          "variables": [{"source": "text:https://g.page/r/test/review", "fallback": ""}]}
REGISTERED = {"id": "registered", "name": "Registered", "enabled": True, "trigger": "deal_created",
              "line": "furniture", "stage": "", "match": [], "template": "durian_store_review",
              "language": "en", "max_age_days": 3, "only_if_still_in_stage": False,
              "variables": [{"source": "text:D-100001", "fallback": ""}]}
TPL = {"name": "durian_store_review", "language": "en", "status": "approved", "category": "MARKETING",
       "components": [{"type": "BODY", "text": "Dear Customer, please review us: {{1}}"}]}


class CW:
    def __init__(self):
        self.sent, self.status = [], {}

    async def list_whatsapp_templates(self, inbox_id):
        return [TPL]

    async def ensure_whatsapp_conversation(self, inbox_id, phone, name=""):
        return 70, 700

    async def latest_whatsapp_consent(self, contact_id, inbox_id):
        return ""

    async def get_conversation(self, conv_id):
        return {"id": conv_id, "can_reply": False}

    async def get_conversation_messages_raw(self, conv_id, max_pages=10):
        return [{"id": mid, **st} for mid, st in self.status.items()]

    async def send_template_message(self, conv_id, content, template_params):
        self.sent.append(content)
        return {"id": len(self.sent)}

    async def post_private_note(self, conv_id, content):
        pass


def _ts(minutes_ago):
    return (ca._now() - timedelta(minutes=minutes_ago)).isoformat()


def _setup(monkeypatch, rules, deal, history):
    d = tempfile.mkdtemp()
    monkeypatch.setattr(config_store, "_DB_PATH", os.path.join(d, "cs.db"))
    monkeypatch.setattr(ca, "_DB_PATH", os.path.join(d, "auto.db"))
    config_store.init()
    ca.init()
    lines = [{"id": "furniture", "name": "Furniture", "enabled": True, "inbox_id": 29, "match": []}]
    config_store.publish({"enabled": True, "team": [], "lines": lines, "rules": rules},
                         domain=config_store.CRM_AUTOMATION)
    cw = CW()
    monkeypatch.setattr(ca, "chatwoot", cw)
    state = {"deal": deal, "history": history, "modified": [], "calls": []}

    async def fetch(deal_id):
        return dict(state["deal"])
    monkeypatch.setattr(ca, "_fetch_deal", fetch)

    async def req(method, path, params=None, json_body=None):
        state["calls"].append(path)
        if path.endswith("/Stage_History"):
            return {"data": [{"Stage": s, "Modified_Time": t} for s, t in state["history"]]}
        return {"data": sorted(state["modified"], key=lambda r: r["Modified_Time"], reverse=True),
                "info": {"more_records": False}}
    monkeypatch.setattr(ca.zoho_crm, "_crm_request", req)
    return cw, state


def _deal(**extra):
    return {"id": "d1", "Stage": "Walkin", "Layout": {"name": "Standard"}, "Mobile": "9876543210",
            "Deal_No": "D-100001", "Created_Time": _ts(30), **extra}


def test_a_deal_that_went_through_walkin_gets_the_walkin_rule(monkeypatch):
    # Qualified → Follow Up → Walkin → Closed Won within one look: Walkin still counts
    history = [("Qualified Deal (Please Select This )", _ts(9)), ("Walkin", _ts(5)),
               ("Closed Won", _ts(4))]
    cw, state = _setup(monkeypatch, [WALKIN], _deal(Stage="Closed Won"), history)
    assert asyncio.run(ca.poll_stage_changes()) == 0             # first look: start point only
    ca._set_cursor(ca.STAGE_CURSOR, ca._now() - timedelta(minutes=8))
    state["modified"] = [{"id": "d1", "Modified_Time": _ts(3), "Created_Time": _ts(30)}]
    assert asyncio.run(ca.poll_stage_changes()) == 1
    assert len(cw.sent) == 1 and "g.page/r/test/review" in cw.sent[0]
    ca._set_cursor(ca.STAGE_CURSOR, ca._now() - timedelta(minutes=8))
    asyncio.run(ca.poll_stage_changes())
    assert len(cw.sent) == 1                                      # never twice


def test_an_old_walkin_deal_that_only_got_a_note_gets_nothing(monkeypatch):
    history = [("Walkin", (ca._now() - timedelta(days=40)).isoformat())]
    cw, state = _setup(monkeypatch, [WALKIN], _deal(), history)
    ca._set_cursor(ca.STAGE_CURSOR, ca._now() - timedelta(minutes=5))
    state["modified"] = [{"id": "d1", "Modified_Time": _ts(2), "Created_Time": _ts(60 * 24 * 40)}]
    asyncio.run(ca.poll_stage_changes())
    assert cw.sent == []


def test_a_new_deal_seen_before_its_mobile_is_tried_again(monkeypatch):
    cw, state = _setup(monkeypatch, [REGISTERED], _deal(Mobile=""), [])
    res = asyncio.run(ca.handle_new_deal("d1"))
    assert res[0]["status"] == "skipped" and res[0]["detail"] == ca.NO_MOBILE
    state["deal"] = _deal()                                       # number typed in afterwards
    ca._set_cursor("Deals", ca._now())                            # the new-deal look has passed it
    ca._set_cursor(ca.STAGE_CURSOR, ca._now() - timedelta(minutes=5))
    state["modified"] = [{"id": "d1", "Modified_Time": _ts(2), "Created_Time": _ts(4)}]
    asyncio.run(ca.poll_stage_changes())
    assert len(cw.sent) == 1
    assert asyncio.run(ca.handle_new_deal("d1"))[0]["status"] == "already handled"


def test_a_message_whatsapp_turned_away_goes_once_more(monkeypatch):
    cw, state = _setup(monkeypatch, [REGISTERED], _deal(), [])
    assert asyncio.run(ca.handle_new_deal("d1"))[0]["status"] == "sent"
    cw.status[1] = {"status": "failed",
                    "content_attributes": {"external_error": "(#131000) Something went wrong"}}
    assert asyncio.run(ca.check_deliveries()) == 0                # too soon to look
    monkeypatch.setattr(ca, "DELIVERY_CHECK_AFTER", timedelta(seconds=-60))
    assert asyncio.run(ca.check_deliveries()) == 1 and len(cw.sent) == 2
    run = next(r for r in ca.recent_runs() if r["rule_id"] == "registered")
    assert run["status"] == "sent" and "131000" in run["detail"] and run["message_id"] == 2
    cw.status[2] = dict(cw.status[1])
    assert asyncio.run(ca.check_deliveries()) == 0 and len(cw.sent) == 2      # only once


def test_a_number_not_on_whatsapp_is_not_retried(monkeypatch):
    cw, state = _setup(monkeypatch, [REGISTERED], _deal(), [])
    asyncio.run(ca.handle_new_deal("d1"))
    cw.status[1] = {"status": "failed",
                    "content_attributes": {"external_error": "131026: Message undeliverable"}}
    monkeypatch.setattr(ca, "DELIVERY_CHECK_AFTER", timedelta(seconds=-60))
    assert asyncio.run(ca.check_deliveries()) == 0 and len(cw.sent) == 1
