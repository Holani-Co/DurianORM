# CRM stage → WhatsApp template automation (Settings → CRM WhatsApp Automation).
#
# Zoho CRM calls the ORM when a Deal's Stage changes (a Zoho Workflow Rule
# webhook → Chatwoot's public /webhooks/crm_stage → this bridge). Each enabled
# RULE that matches the deal's new stage (and its field filters) sends an
# approved WhatsApp template to the deal's Mobile, from its product line's
# WhatsApp number, INSIDE the customer's ORM conversation — so it is logged and replies land in
# the ORM like any chat. A rule with a delay is scheduled instead and, when due,
# sent only if the deal is still in that stage (follow-ups stop once a lead
# moves on). Every rule fires at most once per deal.
#
# Rules are a versioned config_store document edited in the UI (rollback like
# the other Settings editors). DEFAULT_DOC pre-fills the rules, switched off.
#
# A PRODUCT LINE says who a set of rules is for: its filters pick the deals (FHC =
# the Home Studio layout) and its inbox is the number that speaks for it. Templates
# belong to one WhatsApp account, so a rule can only send what its own number has.
# A deal outside every line gets nothing, and each line has its own off switch.
#
# A rule can also fire when a Zoho LEAD is created (trigger "lead_created"; the
# same webhook, with lead_id instead of deal_id). The furniture number's nurture
# sequence (client sheet "Durian :: CURLs", tab 1) runs on deals: see _nurture.
#
# Consent: the CRM lead form counts as consent; anyone who replied STOP
# (Chatwoot records OPTED_OUT) is never sent an automated message.
#
# Delivery: when the customer wrote in the conversation in the last 24 hours, a
# rule goes as a plain chat message instead of its template — free, and not
# held back by Meta's per-person marketing limit (error 131049). A message
# WhatsApp turns away with a temporary error (131000 "Something went wrong" …)
# is sent once more about ten minutes later (check_deliveries).
#
# Stage changes reach ORM two ways: the Zoho webhook (only for the stages its
# workflow names — on Durian's CRM, Qualified Deal) and ORM's own stage check
# (poll_stage_changes), which reads each changed deal's Stage History — so a
# rule for any stage (Walkin, Interested …) runs without a Zoho change.

import asyncio
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import chatwoot
import config
import config_store
import owner_sync
import product_catalog
import store_locator
import store_maps
import zoho_crm

_DB_PATH = os.environ.get(
    "CRM_AUTOMATION_DB", os.path.join(os.path.dirname(__file__), "crm_automation.db"))
_lock = threading.Lock()

OPS = ("equals", "contains", "blank_or_contains", "not_empty", "not_contains",
       "one_of", "not_one_of")
# What starts a rule: a Deal reaching a stage, a new Lead, or a new Deal. New
# deals and leads are found by ORM itself (poll_new_records) — no Zoho workflow.
TRIGGERS = ("deal_stage", "lead_created", "deal_created")
NO_STAGE_TRIGGERS = ("lead_created", "deal_created")
# Where a template variable's value comes from. "field:<API_Name>" reads any
# Deal field; "text:<words>" is a fixed value.
SOURCES = {
    "contact_name": "Customer name (the deal's contact)",
    "first_name": "Customer first name",
    "owner_name": "Sales exec / store manager name (automatic from Stores and Zoho)",
    "owner_phone": "Sales exec / store manager phone (automatic from Stores and Zoho)",
    "deal_number": "Deal number",
    "deal_name": "Deal name",
    "stage": "Deal stage",
    "product_line": "Product line in words (furniture, doors, home interiors …)",
    "product_or_line": "The product they enquired about (e.g. Jacklin King Bed), else the product line",
    "reference": "Reference number (the deal number; a lead's mobile number)",
    "store_review_link": "Google review link of the deal owner's store (its own Google listing)",
}

_WS_STAGE_QUALIFIED = "Qualified Deal (Please Select This )"
_WS_VARS_NAME = [{"source": "contact_name", "fallback": "there"}]
_WS_VARS_EXEC = _WS_VARS_NAME + [{"source": "owner_name", "fallback": "our team"}]
_WS_VARS_EXEC_PHONE = _WS_VARS_EXEC + [{"source": "owner_phone", "fallback": "this number"}]
# The house order for template variables: {{1}} customer, {{2}} sales exec /
# store manager, {{3}} their phone. Used to fill in variables a rule is missing.
STANDARD_VARIABLES = _WS_VARS_EXEC_PHONE
_NO_FILTER = [{"field": "", "op": "contains", "value": ""}]

# Which WhatsApp number speaks for an enquiry: the FHC number for Home Studio /
# modular interiors, the furniture number for everything else (furniture, doors,
# franchise, plywood, veneer …). Not a Zoho field — worked out from the record,
# so a product line can filter on it like one.
NUMBER_FIELD = "ORM_WhatsApp_Number"
_FHC_WORDS = ("home studio", "wardrobe", "modular", "full home", "interior", "kitchen")
_LINE_WORDS = {"door": "doors", "doors": "doors", "door / plywood / veneer": "doors",
               "dealership / franchise": "franchise", "franchise": "franchise",
               "other verticals": "", "other internal business enquiry": ""}


def _rule(rid, line, name, stage, template, variables, delay_hours=0, *,
          trigger="deal_stage", delay_minutes=0, language="", match=None,
          still_in_stage=True, header_media_url="", max_age_days=0, once_per_phone_days=0):
    return {"id": rid, "line": line, "name": name, "enabled": False, "trigger": trigger,
            "stage": stage, "match": [dict(m) for m in (match or _NO_FILTER)],
            "template": template, "language": language,
            "delay_hours": delay_hours, "delay_minutes": delay_minutes,
            "only_if_still_in_stage": still_in_stage,
            "max_age_days": max_age_days, "once_per_phone_days": once_per_phone_days,
            "header_media_url": header_media_url, "variables": [dict(v) for v in variables]}


# Deals by vertical on the Standard layout: Furniture, plus blanks, because the
# Facebook lead forms (Durian Furniture Tier 1/2) leave Business Verticals empty.
# Doors, Franchise and Laminates deals carry their own value and stay out.
DEFAULT_LINES = [
    {"id": "fhc", "name": "Full Home Customisation", "enabled": True, "inbox_id": 25,
     "match": [{"field": "Layout", "op": "equals", "value": "Home Studio"}]},
    {"id": "furniture", "name": "Furniture", "enabled": False, "inbox_id": 29,
     "match": [{"field": "Layout", "op": "equals", "value": "Standard"},
               {"field": "Business_Verticals", "op": "blank_or_contains", "value": "Furniture"},
               {"field": "Business_Type_New", "op": "blank_or_contains", "value": "Retail"}]},
    # The same furniture number speaks for Doors and Franchise leads (tab 1).
    {"id": "doors", "name": "Doors", "enabled": False, "inbox_id": 29,
     "match": [{"field": "Layout", "op": "equals", "value": "Standard"},
               {"field": "Business_Verticals", "op": "contains", "value": "Doors"}]},
    {"id": "franchise", "name": "Franchise", "enabled": False, "inbox_id": 29,
     "match": [{"field": "Layout", "op": "equals", "value": "Standard"},
               {"field": "Business_Verticals", "op": "contains", "value": "Franchise"}]},
]
# The furniture number's lead nurture (client sheet "Durian :: CURLs", tab 1),
# on the templates already approved on that number. Every new Standard deal
# starts at Qualified Deal (a Zoho rule sets it on create), so the whole
# sequence hangs off that moment: 1 at once, 2 thirty minutes later, 3 and 4
# two and three days later — reaching website AND Facebook-form enquiries (the
# sheet's "lead created" would reach only the ~11 website leads a day; Zoho's own
# old M1–M4 rules also ran on deals). 2–4 still go if the deal moved on, never
# once it is Closed. Guards: a deal more than 3 days old (an old deal edited into
# Qualified) gets nothing, and one number gets each message at most once a week
# (Facebook forms often create several deals per person). Every fixed text is
# editable in Settings. Franchise gets message 1 only.
_COMPANY_PROFILE_PDF = ("https://view.publitas.com/29642/999116/pdfs/"
                        "7db48e0d-244e-4d78-b158-1a4f9b4aa28e.pdf")
_STILL_OPEN = [{"field": "Stage", "op": "not_contains", "value": "Closed"}]
_OUR_STORY = ("Watch the film to know more about us "
              "https://www.youtube.com/watch?v=yLOaDbgoZLA&feature=youtu.be")
_FACTORY = ("Witness our manufacturing capabilities "
            "https://www.youtube.com/watch?v=J1iiYauxLQs")


def _nurture(line, label, interest, we_make, designers):
    name = [{"source": "contact_name", "fallback": "there"}]
    text = lambda v: {"source": f"text:{v}", "fallback": v}
    common = dict(language="en", match=_STILL_OPEN, still_in_stage=False,
                  max_age_days=3, once_per_phone_days=7)
    return [
        _rule(f"{line}_msg1", line, f"{label} · Message 1 (new enquiry)", _WS_STAGE_QUALIFIED,
              "message_1_new", name + [text(interest)], **common),
        _rule(f"{line}_msg2", line, f"{label} · Message 2 (after 30 min)", _WS_STAGE_QUALIFIED,
              "message__2", name + [text("crafting experiences"), text(_OUR_STORY)],
              delay_minutes=30, **common),
        _rule(f"{line}_msg3", line, f"{label} · Message 3 (after 2 days)", _WS_STAGE_QUALIFIED,
              "message_3_updated", name + [text(we_make)], delay_hours=48,
              header_media_url=_COMPANY_PROFILE_PDF, **common),
        _rule(f"{line}_msg4", line, f"{label} · Message 4 (after 3 days)", _WS_STAGE_QUALIFIED,
              "message4", name + [text(designers), text(designers), text(_FACTORY)],
              delay_hours=72, **common),
    ]


FURNITURE_RULES = (_nurture("furniture", "Furniture", "Furniture", "furniture", "Furniture")
                   + _nurture("doors", "Doors", "Doors", "doors", "Door")
                   + _nurture("franchise", "Franchise", "the Durian franchise",
                              "furniture", "Furniture")[:1])
# "Your enquiry is registered" (UTILITY template durian_enquiry_registered:
# {{1}} name, {{2}} the product they asked about — "Jacklin King Bed" from a
# website "Notify me" — else the product line, {{3}} reference). Meta rejects
# "thank you for your enquiry" wording as Utility (INCORRECT_CATEGORY, 1 Dec),
# so this confirmation wording stays. for every new enquiry in
# Zoho — Facebook / website forms, GMB, toll free, newspaper … — found by ORM
# itself, whatever stage it was created at. FHC / modular interiors enquiries
# go from the FHC number, everything else from the furniture number. Left out:
# closed deals, deals ORM created itself (the chat already confirmed them; their
# Description carries the "Chatwoot:" link) and the sources below (showroom
# walk-ins, the sales team's own leads, warranty / service). One number hears
# it at most once a week, whether from a lead or a deal.
ENQUIRY_LINES = [
    {"id": "new_enquiry_furniture", "name": "New enquiry · Furniture number", "enabled": True,
     "inbox_id": 29, "match": [{"field": NUMBER_FIELD, "op": "equals", "value": "furniture"}]},
    {"id": "new_enquiry_fhc", "name": "New enquiry · FHC number", "enabled": True,
     "inbox_id": 25, "match": [{"field": NUMBER_FIELD, "op": "equals", "value": "fhc"}]},
]
NOT_ONLINE_SOURCES = ("Showroom, Walk-In, Old Client, Old Contact, Cold Calling, Cold Call, GEM, "
                      "Tender Demand, KAM, Architect/Designer, Via Architect, Via Contractor, "
                      "PA - Self Source, Partner Onboarding, Referred By Door Team, "
                      "Referred by Project team, Employee Referral, Warranty Page, "
                      "Not Fit In Durian, Chatwoot, DurianORM, Durian0RM")
_ENQUIRY_MATCH = [{"field": "Stage", "op": "not_contains", "value": "Closed"},
                  {"field": "Lead_Source", "op": "not_one_of", "value": NOT_ONLINE_SOURCES},
                  {"field": "Description", "op": "not_contains", "value": "Chatwoot:"}]


def _enquiry_rules():
    out = []
    for line, label, word in (("new_enquiry_furniture", "Furniture number", "furniture"),
                              ("new_enquiry_fhc", "FHC number", "home interiors")):
        for trigger, what in (("deal_created", "new deal"), ("lead_created", "new lead")):
            rid = f"{line.replace('new_enquiry_', 'registered_')}_{trigger.split('_')[0]}"
            rule = _rule(rid, line, f"{label} · Enquiry registered ({what})", "",
                         "durian_enquiry_registered",
                         [{"source": "contact_name", "fallback": "there"},
                          {"source": "product_or_line", "fallback": word},
                          {"source": "reference", "fallback": ""}],
                         trigger=trigger, language="en", match=_ENQUIRY_MATCH,
                         still_in_stage=False, max_age_days=3, once_per_phone_days=7)
            rule["phone_group"] = "enquiry_registered"
            out.append(rule)
    return out


ENQUIRY_RULES = _enquiry_rules()

# Facebook campaign form: a Standard-layout furniture deal whose Enquiry Source
# (Lead_Source) is "FB Campaign Form", owned by a COCO (company-owned) store,
# gets template FB_CAMPAIGN_TEMPLATE from the furniture number — a picture, the
# message and a "Visit the store" button (campaign_buttons: the tap is asked
# for a pincode / area / store and answered with that store's address). It
# goes when the deal is at Qualified (every new Standard deal starts there) or
# moves to Interested, once per number a month, alongside the usual
# enquiry-registered message and nurture.
STORE_TYPE_FIELD = "ORM_Owner_Store_Type"
FB_CAMPAIGN_TEMPLATE = "durian_fb_campaign_store_visit"
FB_CAMPAIGN_IMAGE = "https://orm.durianos.in/campaign/fb-campaign-store-visit.jpg"
FB_CAMPAIGN_LINES = [
    {"id": "fb_campaign_furniture", "name": "FB campaign form · Furniture number (COCO stores)",
     "enabled": True, "inbox_id": 29,
     "match": [{"field": "Layout", "op": "equals", "value": "Standard"},
               {"field": "Business_Verticals", "op": "blank_or_contains", "value": "Furniture"},
               {"field": STORE_TYPE_FIELD, "op": "equals", "value": "coco"}]},
]


def _fb_campaign_rules():
    out = []
    for rid, label, stage, max_age in (("fb_campaign_qualified", "Qualified", _WS_STAGE_QUALIFIED, 3),
                                       ("fb_campaign_interested", "Interested", "Interested", 0)):
        rule = _rule(rid, "fb_campaign_furniture", f"FB campaign form · {label}", stage,
                     FB_CAMPAIGN_TEMPLATE, [],
                     language="en", still_in_stage=False, max_age_days=max_age,
                     once_per_phone_days=30, header_media_url=FB_CAMPAIGN_IMAGE,
                     match=[{"field": "Lead_Source", "op": "equals", "value": "FB Campaign Form"}]
                     + _STILL_OPEN)
        rule["phone_group"] = "fb_campaign"
        out.append(rule)
    return out


FB_CAMPAIGN_RULES = _fb_campaign_rules()

# ISS-907: a furniture deal that reaches Walkin (the customer visited the store)
# gets the Google review request from the furniture number, with the review
# link of the store that owns the deal. A deal whose owner is no store's is
# skipped (no link to send). Once per number a month.
WALKIN_REVIEW_RULES = [
    _rule("furniture_walkin_review", "furniture", "Furniture · Walkin → Google review request",
          "Walkin", "durian_store_review",
          [{"source": "store_review_link", "fallback": ""}],
          language="en", still_in_stage=False, once_per_phone_days=30),
]
# Every automation labels the chat it writes in, so the team can filter the
# WhatsApp inboxes by automation — one label per automation, not per message.
# A line not listed here gets "auto-<line id>"; a rule may set its own "label".
AUTOMATION_LABELS = {
    "new_enquiry_furniture": "auto-enquiry-registered",
    "new_enquiry_fhc": "auto-enquiry-registered",
    "furniture": "auto-furniture-nurture",
    "doors": "auto-doors-nurture",
    "franchise": "auto-franchise-nurture",
    "fb_campaign_furniture": "auto-fb-campaign-form",
    "fhc": "auto-fhc-workspaces",
}
REVIEW_LABEL = "auto-google-review"
_REVIEW_TEMPLATE = "durian_store_review"
_LABELS_ENSURED: set = set()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")


def automation_label(rule: dict) -> str:
    """The label of the automation `rule` belongs to ("" = none)."""
    if rule.get("label"):
        return _slug(rule["label"])
    if rule.get("template") == _REVIEW_TEMPLATE or "google review" in str(rule.get("name") or "").lower():
        return REVIEW_LABEL
    line = str(rule.get("line") or "")
    return AUTOMATION_LABELS.get(line) or (f"auto-{_slug(line)}" if _slug(line) else "")


async def label_chat(conv_id, rule: dict) -> None:
    """Best-effort: a label never stops or fails a send."""
    label = automation_label(rule)
    if not label:
        return
    try:
        if label not in _LABELS_ENSURED:
            await chatwoot.ensure_label(label, color="#7c3aed")
            _LABELS_ENSURED.add(label)
        await chatwoot.add_label(conv_id, label)
    except Exception as e:
        print(f"[crm-automation] conv {conv_id}: label {label} failed: {e}")


# Furniture rules of the first draft (fur_crm_* templates that were never
# created): replaced by the nurture rules while still switched off.
_LEGACY_FURNITURE_IDS = {"fur_qualified", "fur_followup_1", "fur_followup_2",
                         "fur_followup_3", "fur_interested", "fur_closed_lost",
                         "fur_closed_won"}
DEFAULT_DOC = {
    "enabled": False,
    "team": [],
    "lines": DEFAULT_LINES + ENQUIRY_LINES + FB_CAMPAIGN_LINES,
    "rules": [
        _rule("ws_qualified", "fhc", "Workspaces · Qualified", _WS_STAGE_QUALIFIED,
              "durian_ws_qualified", _WS_VARS_EXEC_PHONE),
        _rule("ws_followup_1", "fhc", "Workspaces · Follow-up 1", "Follow Up",
              "durian_ws_followup_1", _WS_VARS_EXEC_PHONE),
        _rule("ws_followup_2", "fhc", "Workspaces · Follow-up 2 (after 2 days)", "Follow Up",
              "durian_ws_followup_2", _WS_VARS_EXEC_PHONE, delay_hours=48),
        _rule("ws_followup_3", "fhc", "Workspaces · Follow-up 3 (after 5 days)", "Follow Up",
              "durian_ws_followup_3", _WS_VARS_EXEC_PHONE, delay_hours=120),
        _rule("ws_interested", "fhc", "Workspaces · Interested", "Interested",
              "durian_ws_interested", _WS_VARS_NAME),
        _rule("ws_closed_lost", "fhc", "Workspaces · Closed Lost", "Closed Lost",
              "durian_ws_closed_lost", _WS_VARS_NAME),
        _rule("ws_closed_won", "fhc", "Workspaces · Closed Won", "Closed Won",
              "durian_ws_closed_won", _WS_VARS_NAME),
    ] + FURNITURE_RULES + ENQUIRY_RULES + FB_CAMPAIGN_RULES + WALKIN_REVIEW_RULES,
}


def with_lines(doc: dict) -> dict:
    """`doc` with product lines. A document published before lines existed sent
    every rule from one inbox: those rules become FHC, on that inbox, with the
    Home Studio filter, and the furniture rules arrive switched off. A document
    from before the lead nurture gains the Doors / Franchise lines and the
    nurture rules (switched off), replacing the never-used fur_* rules."""
    if doc.get("lines"):
        return _with_walkin_review(_with_fb_campaign(_with_enquiry(_with_nurture(doc))))
    out = json.loads(json.dumps(doc))
    out["lines"] = json.loads(json.dumps(DEFAULT_LINES))
    out["lines"][0]["inbox_id"] = int(doc.get("inbox_id") or 25)
    out.pop("inbox_id", None)
    for rule in out.get("rules") or []:
        rule.setdefault("line", "fhc")
    out["rules"] = (out.get("rules") or []) + json.loads(json.dumps(FURNITURE_RULES))
    return _with_walkin_review(_with_fb_campaign(_with_enquiry(out)))


def _with_nurture(doc: dict) -> dict:
    ids = {r.get("id") for r in doc.get("rules") or []}
    have_lines = {ln.get("id") for ln in doc.get("lines") or []}
    if "furniture_msg1" in ids and {"doors", "franchise"} <= have_lines:
        return doc
    out = json.loads(json.dumps(doc))
    out["lines"] += [json.loads(json.dumps(ln)) for ln in DEFAULT_LINES
                     if ln["id"] not in have_lines]
    if "furniture_msg1" not in ids:
        out["rules"] = [r for r in out["rules"]
                        if not (r.get("id") in _LEGACY_FURNITURE_IDS and not r.get("enabled"))]
        out["rules"] += json.loads(json.dumps(FURNITURE_RULES))
    return out


def _with_enquiry(doc: dict) -> dict:
    """A document from before the "enquiry registered" rules gains their two
    number lines and the four rules, switched off."""
    ids = {r.get("id") for r in doc.get("rules") or []}
    have_lines = {ln.get("id") for ln in doc.get("lines") or []}
    if ENQUIRY_RULES[0]["id"] in ids and {ln["id"] for ln in ENQUIRY_LINES} <= have_lines:
        return doc
    out = json.loads(json.dumps(doc))
    out["lines"] += [json.loads(json.dumps(ln)) for ln in ENQUIRY_LINES if ln["id"] not in have_lines]
    out["rules"] += [json.loads(json.dumps(r)) for r in ENQUIRY_RULES if r["id"] not in ids]
    return out


def _with_fb_campaign(doc: dict) -> dict:
    """A document from before the FB campaign form message gains its line and
    its two rules, switched off."""
    ids = {r.get("id") for r in doc.get("rules") or []}
    have_lines = {ln.get("id") for ln in doc.get("lines") or []}
    if FB_CAMPAIGN_RULES[0]["id"] in ids and {ln["id"] for ln in FB_CAMPAIGN_LINES} <= have_lines:
        return doc
    out = json.loads(json.dumps(doc))
    out["lines"] += [json.loads(json.dumps(ln)) for ln in FB_CAMPAIGN_LINES
                     if ln["id"] not in have_lines]
    out["rules"] += [json.loads(json.dumps(r)) for r in FB_CAMPAIGN_RULES if r["id"] not in ids]
    return out


def _with_walkin_review(doc: dict) -> dict:
    """A document from before ISS-907 gains the Walkin review rule, switched off."""
    ids = {r.get("id") for r in doc.get("rules") or []}
    if all(r["id"] in ids for r in WALKIN_REVIEW_RULES):
        return doc
    out = json.loads(json.dumps(doc))
    out["rules"] += [json.loads(json.dumps(r)) for r in WALKIN_REVIEW_RULES if r["id"] not in ids]
    return out


def get_doc() -> dict:
    """The published rules document, or the pre-filled default."""
    doc = config_store.get_active_override(config_store.CRM_AUTOMATION)
    return with_lines(doc) if isinstance(doc.get("rules"), list) \
        else json.loads(json.dumps(DEFAULT_DOC))


# ── run log (sqlite): one row per (deal, rule) — the once-per-deal guarantee ──

@contextmanager
def _conn():
    c = sqlite3.connect(_DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


def init() -> None:
    with _lock, _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deal_id TEXT NOT NULL, rule_id TEXT NOT NULL, stage TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, due_at TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
            conv_id INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(deal_id, rule_id))""")
        cols = {r[1] for r in c.execute("PRAGMA table_info(runs)").fetchall()}
        if "snapshot" not in cols:      # the lead as it was, for a delayed send
            c.execute("ALTER TABLE runs ADD COLUMN snapshot TEXT NOT NULL DEFAULT ''")
        if "message_id" not in cols:    # the Chatwoot message, to check it was delivered
            c.execute("ALTER TABLE runs ADD COLUMN message_id INTEGER")
        if "checked" not in cols:       # 1 = delivery looked at (and resent once if needed)
            c.execute("ALTER TABLE runs ADD COLUMN checked INTEGER NOT NULL DEFAULT 0")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# A record seen before its mobile number was typed in (D-571148: the number
# went in 2 seconds after ORM looked) is not done with — the next look tries again.
NO_MOBILE = "the deal has no valid mobile number"


def _claim(deal_id: str, rule_id: str, stage: str, status: str, due_at: str,
           snapshot: str = "") -> bool:
    """Atomically take (record, rule). False = already sent / scheduled before.
    A run skipped only for a missing mobile number can be taken again."""
    now = _now().isoformat()
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO runs (deal_id, rule_id, stage, status, due_at, "
            "created_at, updated_at, snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (deal_id, rule_id, stage, status, due_at, now, now, snapshot))
        if cur.rowcount == 1:
            return True
        cur = c.execute(
            "UPDATE runs SET stage = ?, status = ?, due_at = ?, snapshot = ?, detail = '', "
            "phone = '', conv_id = NULL, message_id = NULL, checked = 0, updated_at = ? "
            "WHERE deal_id = ? AND rule_id = ? AND status = 'skipped' AND detail = ?",
            (stage, status, due_at, snapshot, now, deal_id, rule_id, NO_MOBILE))
        return cur.rowcount == 1


def _retryable(deal_id: str, rule_id: str) -> bool:
    """(record, rule) was skipped only because the mobile number was missing."""
    with _lock, _conn() as c:
        row = c.execute("SELECT status, detail FROM runs WHERE deal_id = ? AND rule_id = ?",
                        (deal_id, rule_id)).fetchone()
    return bool(row) and row["status"] == "skipped" and row["detail"] == NO_MOBILE


def _open(deal_id: str, rule_id: str) -> bool:
    """(record, rule) has not run yet — or may run again (see NO_MOBILE)."""
    with _lock, _conn() as c:
        row = c.execute("SELECT status, detail FROM runs WHERE deal_id = ? AND rule_id = ?",
                        (deal_id, rule_id)).fetchone()
    return row is None or (row["status"] == "skipped" and row["detail"] == NO_MOBILE)


def _finish(deal_id: str, rule_id: str, status: str, detail: str = "",
            phone: str = "", conv_id=None, message_id=None) -> None:
    with _lock, _conn() as c:
        c.execute("UPDATE runs SET status = ?, detail = ?, phone = ?, conv_id = ?, "
                  "message_id = COALESCE(?, message_id), updated_at = ? "
                  "WHERE deal_id = ? AND rule_id = ?",
                  (status, detail[:500], phone, conv_id, message_id, _now().isoformat(),
                   deal_id, rule_id))


def recent_runs(limit: int = 100) -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute("SELECT * FROM runs ORDER BY updated_at DESC LIMIT ?",
                         (int(limit),)).fetchall()
    return [dict(r) for r in rows]


def _due_jobs() -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute("SELECT * FROM runs WHERE status = 'scheduled' AND due_at <= ?",
                         (_now().isoformat(),)).fetchall()
    return [dict(r) for r in rows]


# ── matching + variables ──────────────────────────────────────────────────────

def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().casefold()


def _value(deal: dict, field: str) -> str:
    if field == NUMBER_FIELD:
        return whatsapp_number_of(deal)
    if field == STORE_TYPE_FIELD:
        owner = deal.get("Owner") or {}
        return store_locator.owner_store_type(owner.get("id"), owner.get("name") or "") \
            if isinstance(owner, dict) else ""
    v = deal.get(field)
    if isinstance(v, dict):
        v = v.get("name") or v.get("display_value") or v.get("id")
    elif isinstance(v, list):
        v = ", ".join(str((x or {}).get("name") if isinstance(x, dict) else x) for x in v)
    return "" if v is None else str(v)


def whatsapp_number_of(record: dict) -> str:
    """"fhc" for a Home Studio layout or a modular / interiors vertical, else "furniture"."""
    if _norm(_value(record, "Layout")) == "home studio":
        return "fhc"
    verticals = _norm(_value(record, "Business_Verticals"))
    return "fhc" if any(w in verticals for w in _FHC_WORDS) else "furniture"


def product_line(record: dict) -> str:
    """The enquiry's product line in plain words for a message ("doors")."""
    if whatsapp_number_of(record) == "fhc":
        return "home interiors"
    raw = record.get("Business_Verticals")
    first = (raw[0] if isinstance(raw, list) and raw else str(raw or "").split(",")[0])
    word = _norm(first)
    return _LINE_WORDS.get(word, word)


# What a seater is, by catalog category ("Vivian 3 Seater Recliner").
_SEATER_NOUN = {"sofas": "Sofa", "reclining sofas": "Recliner", "dining sets": "Dining Set",
                "sofa cum beds": "Sofa Cum Bed"}
_PRODUCT_MAX = 60


def _as_list(v) -> list[str]:
    if isinstance(v, list):
        return [str((x or {}).get("name") if isinstance(x, dict) else x or "").strip() for x in v]
    return [x.strip() for x in str(v or "").split(",")]


def _sku_name(sku: str) -> str:
    """A website SKU as words: "JACKLIN/A/KB" → "Jacklin King Bed" from the
    product catalog, else the collection name ("MALIBU/CT" → "Malibu")."""
    p = product_catalog.get(sku)
    if p and p.get("family"):
        name = f"{p['family']} {p.get('name') or ''}".strip()
        noun = _SEATER_NOUN.get(_norm(p.get("category")))
        if noun and "seater" in _norm(p.get("name")):
            name += f" {noun}"
        return name.title()
    family = str(sku or "").split("/")[0].strip()
    return family.title() if len(family) >= 4 and family.isalpha() else ""


def enquired_product(record: dict) -> str:
    """The product the customer enquired about, when the form recorded one: the
    website's "Notify me" / office-furniture SKU, an FHC form's requirements, a
    Facebook form's sub-category or "what are you looking for". "" if none."""
    for sku in _as_list(record.get("SKU_Name")) + _as_list(record.get("Product_SKU_Name")):
        if sku and (name := _sku_name(sku)):
            return name[:_PRODUCT_MAX]
    for field in ("Requirements", "Sub_Products_Category", "what_are_you_looking_for"):
        items = [x.replace("_", " ").strip().lower() for x in _as_list(record.get(field))]
        items = [x for x in items if x and x != "-none-" and not any(
            w in x for w in ("recommend", "expert", "other", "not sure"))][:3]
        if items:
            text = items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
            if len(text) <= _PRODUCT_MAX:
                return text
    return ""


def trigger_of(rule: dict) -> str:
    return rule.get("trigger") if rule.get("trigger") in TRIGGERS else "deal_stage"


def stage_matches(rule: dict, deal: dict) -> bool:
    """A stage rule: the deal is at the rule's stage. New-deal / new-lead rules have none."""
    if trigger_of(rule) in NO_STAGE_TRIGGERS:
        return True
    return bool(rule.get("stage")) and _norm(rule["stage"]) == _norm(deal.get("Stage"))


def delay_of(rule: dict) -> timedelta:
    return timedelta(hours=max(0, int(rule.get("delay_hours") or 0)),
                     minutes=max(0, int(rule.get("delay_minutes") or 0)))


def filters_match(rule: dict, deal: dict) -> tuple[bool, str]:
    """(matches, why-not). Empty filter rows are ignored."""
    for m in rule.get("match") or []:
        field, op, want = (m.get("field") or "").strip(), m.get("op") or "equals", m.get("value") or ""
        if not field:
            continue
        have = _value(deal, field)
        options = [_norm(x) for x in str(want).split(",") if x.strip()]
        ok = (bool(have.strip()) if op == "not_empty"
              else _norm(have) in options if op == "one_of"
              else _norm(have) not in options if op == "not_one_of"
              else _norm(want) in _norm(have) if op == "contains"
              else _norm(want) not in _norm(have) if op == "not_contains"
              else not have.strip() or _norm(want) in _norm(have) if op == "blank_or_contains"
              else _norm(have) == _norm(want))
        if not ok:
            return False, f"{field} is {have!r}, rule needs {op} {want!r}"
    return True, ""


def line_of(doc: dict, rule: dict) -> dict | None:
    return next((ln for ln in doc.get("lines") or [] if ln.get("id") == rule.get("line")), None)


def rule_applies(doc: dict, rule: dict, deal: dict) -> tuple[bool, str]:
    """(applies, why-not): the rule's product line is on and takes this deal, and
    the rule's own filters match."""
    line = line_of(doc, rule)
    if not line:
        return False, "the rule has no product line"
    if not line.get("enabled"):
        return False, f"{line.get('name') or line.get('id')} is switched off"
    ok, why = filters_match(line, deal)
    return filters_match(rule, deal) if ok else (False, why)


def _team_entry(deal: dict, team: list) -> dict:
    """The Sales team row for the deal's owner (matched by Zoho name or email)."""
    owner = deal.get("Owner") or {}
    keys = {_norm(owner.get("name")), _norm(owner.get("email"))} - {""}
    return next((t for t in team or [] if _norm(t.get("owner")) in keys), {})


def exec_contact(deal: dict, team: list) -> dict:
    """The sales exec / store manager the customer is pointed to: {name, phone}.
    First found wins, per value: a Sales team row (manual override) → the store
    this owner runs in Settings → Stores (manager + store phone) → the owner's
    Zoho user (Manager Name / Manager Phone fields, else their own number) →
    the Zoho owner's name. A studio login such as "Durian Full Home
    Customisation Goregaon" is not a person, so its store's manager is shown."""
    owner = deal.get("Owner") or {}
    row = _team_entry(deal, team)
    store = store_locator.store_for_owner(owner.get("id"), owner.get("name") or "") or {}
    zoho = owner_sync.contact(owner.get("id"))
    pick = lambda *vals: next((str(v).strip() for v in vals if str(v or "").strip()), "")
    return {"name": pick(row.get("name"), store.get("manager"), zoho["manager_name"],
                         _value(deal, "Owner")),
            "phone": pick(row.get("phone"), store.get("phone"), zoho["manager_phone"],
                          zoho["phone"])}


def fit_variables(variables: list, count: int) -> list:
    """`variables` sized to a template's `count`: extras dropped, missing ones
    filled in the house order (customer, sales exec, phone)."""
    out = [dict(v) for v in (variables or [])[:count]]
    while len(out) < count:
        i = len(out)
        out.append(dict(STANDARD_VARIABLES[i]) if i < len(STANDARD_VARIABLES)
                   else {"source": "contact_name", "fallback": ""})
    return out


def _on_number(doc: dict, rule: dict, templates: list) -> list:
    """The templates this rule can use: only those on its line's WhatsApp number."""
    inbox_id = (line_of(doc, rule) or {}).get("inbox_id")
    return [t for t in templates or [] if t.get("inbox_id") in (None, inbox_id)]


def template_mismatches(doc: dict, templates: list) -> list[str]:
    """Switched-on rules whose variable count differs from their approved template."""
    out = []
    for r in (doc or {}).get("rules") or []:
        tpl = find_template(_on_number(doc, r, templates), r) if r.get("enabled") else None
        if not tpl:
            continue
        want, have = template_summary(tpl)["var_count"], len(r.get("variables") or [])
        if want != have:
            out.append(f"{r.get('name') or r.get('id')}: template {r.get('template')} has "
                       f"{want} variables but the rule fills {have}. Pick the template "
                       f"again to size the list, then check each variable.")
    return out


# Names staff type when the caller gave none (GMB DashLoc calls, toll free …):
# never greet a customer as "Hi Not Mentioned" — the variable's fallback
# ("there") is used instead.
_PLACEHOLDER_NAMES = {"not mentioned", "notmentioned", "not available", "na", "n a", "none",
                      "unknown", "customer", "no name", "noname", "test", "nil", "null"}


def person_name(raw) -> str:
    """A customer name fit for a greeting: placeholders and bare punctuation
    dropped, a doubled surname ("Hiral Shah Shah") said once, an all-lowercase
    name capitalised. "" when nothing usable is left."""
    words = re.sub(r"[^\w\s.'-]", " ", str(raw or "")).replace(".", " ").split()
    words = [w for w in words if w.strip("'-")]
    out = []
    for w in words:
        if not out or w.casefold() != out[-1].casefold():
            out.append(w)
    name = " ".join(out)
    if not re.search(r"[^\W\d_]", name) or _norm(name).replace("/", " ") in _PLACEHOLDER_NAMES \
            or re.fullmatch(r"\+?\d[\d\s-]*", name):
        return ""
    return name.title() if name == name.lower() else name


def resolve_variable(var: dict, deal: dict, team: list) -> str:
    src = str(var.get("source") or "")
    exec_ = exec_contact(deal, team) if src in ("owner_name", "owner_phone") else {}
    contact = next((n for n in (
        person_name(_value(deal, "Contact_Name")), person_name(_value(deal, "Full_Name")),
        person_name(" ".join(x for x in (_value(deal, "First_Name"), _value(deal, "Last_Name")) if x)),
        person_name(str(deal.get("Deal_Name") or "").split(" — ")[0])) if n), "")
    value = {
        "contact_name": contact,
        "first_name": contact.split()[0] if contact.split() else "",
        "owner_name": exec_.get("name"),
        "owner_phone": exec_.get("phone"),
        "deal_number": _value(deal, config.ZOHO_CRM_DEAL_NUMBER_FIELD or "Deal_No"),
        "deal_name": _value(deal, "Deal_Name"),
        "stage": _value(deal, "Stage"),
        "product_line": product_line(deal) if src == "product_line" else "",
        "product_or_line": (enquired_product(deal) or product_line(deal))
        if src == "product_or_line" else "",
        "reference": _reference(deal) if src == "reference" else "",
        "store_review_link": store_review_link(deal) if src == "store_review_link" else "",
    }.get(src)
    if value is None and src.startswith("field:"):
        value = _value(deal, src[6:].strip())
    if value is None and src.startswith("text:"):
        value = src[5:]
    return (value or "").strip() or str(var.get("fallback") or "").strip()


def store_review_link(deal: dict) -> str:
    """The "write a review" link of the Google listing of the store that owns the
    deal (Settings → Stores CRM owner), or "" when the owner is no store's."""
    owner = deal.get("Owner") or {}
    if not isinstance(owner, dict):
        return ""
    store = store_locator.store_for_owner(owner.get("id"), owner.get("name") or "")
    return store_maps.review_link_for(store) if store else ""


def _reference(record: dict) -> str:
    """What the customer quotes on the helpline: the Deal No, or for a lead (Zoho
    Leads have no number) the mobile the lead is filed under."""
    if _is_lead(record):
        return customer_phone(record)[-10:]
    return _value(record, config.ZOHO_CRM_DEAL_NUMBER_FIELD or "Deal_No")


def customer_phone(deal: dict) -> str:
    """The deal's mobile as country-code digits (Indian 10-digit numbers get 91)."""
    raw = re.sub(r"\D", "", _value(deal, config.ZOHO_CRM_MOBILE_FIELD or "Mobile")
                 or _value(deal, "Phone"))
    raw = raw.lstrip("0")
    if len(raw) == 10 and raw[0] in "6789":
        return "91" + raw
    return raw if 11 <= len(raw) <= 15 else ""


# ── templates ─────────────────────────────────────────────────────────────────

def template_summary(t: dict) -> dict:
    comps = t.get("components") or []
    body = next((c.get("text") or "" for c in comps if str(c.get("type")).upper() == "BODY"), "")
    header = next((c for c in comps if str(c.get("type")).upper() == "HEADER"), None)
    return {"name": t.get("name"), "language": t.get("language"), "status": t.get("status"),
            "category": t.get("category"), "body": body, "inbox_id": t.get("inbox_id"),
            "var_count": len(set(re.findall(r"\{\{\s*(\d+)\s*\}\}", body))),
            "header_format": str((header or {}).get("format") or "").upper()}


def find_template(templates: list, rule: dict) -> dict | None:
    lang = _norm(rule.get("language"))
    for t in templates or []:
        if t.get("name") == rule.get("template") and str(t.get("status")).upper() == "APPROVED" \
                and (not lang or _norm(t.get("language")) == lang):
            return t
    return None


async def doc_templates(doc: dict) -> list:
    """Templates on every line's number, each carrying the inbox it belongs to."""
    out = []
    for inbox_id in sorted({int(ln.get("inbox_id") or 0) for ln in doc.get("lines") or []} - {0}):
        out += [{**t, "inbox_id": inbox_id}
                for t in await chatwoot.list_whatsapp_templates(inbox_id)]
    return out


def _render(body: str, values: list) -> str:
    return re.sub(r"\{\{\s*(\d+)\s*\}\}",
                  lambda m: values[int(m.group(1)) - 1] if 0 < int(m.group(1)) <= len(values)
                  else m.group(0), body)


# ── the send ──────────────────────────────────────────────────────────────────

async def _fetch_deal(deal_id: str) -> dict:
    r = await zoho_crm._crm_request("GET", f"/Deals/{deal_id}")
    data = (r.get("data") or [{}])[0]
    if not data.get("id"):
        raise RuntimeError(f"deal {deal_id} not found in Zoho")
    return data


async def _fetch_lead(lead_id: str) -> dict:
    r = await zoho_crm._crm_request("GET", f"/Leads/{lead_id}")
    data = (r.get("data") or [{}])[0]
    if not data.get("id"):
        raise RuntimeError(f"lead {lead_id} not found in Zoho (converted or deleted)")
    return {**data, "_module": "Leads"}


# Lead fields kept with a delayed lead message: a lead converted to a deal
# before message 2 is due is gone from Leads, and the message still goes out.
_LEAD_SNAPSHOT_FIELDS = ("id", "Full_Name", "First_Name", "Last_Name", "Mobile", "Phone",
                         "Lead_Status", "Business_Verticals", "Layout", "Business_Type_New",
                         "Lead_Source", "Owner")
_LEAD_KEY = "lead:"


def _is_lead(record: dict) -> bool:
    return record.get("_module") == "Leads"


COMPLAINT_PAUSE_DAYS = 30


async def _complaint_open(conv_id) -> bool:
    """A complaint / after-sales hand-over or a complaint ticket in this chat in
    the last COMPLAINT_PAUSE_DAYS: no nurture messages to that customer (ISS-849,
    conv 18694: "We're crafting experiences…" arrived 20 minutes after a formal
    complaint)."""
    try:
        ca = (await chatwoot.get_conversation(conv_id)).get("custom_attributes") or {}
    except Exception:
        return False
    since = datetime.now(timezone.utc) - timedelta(days=COMPLAINT_PAUSE_DAYS)

    def recent(iso) -> bool:
        try:
            t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
            return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)) >= since
        except ValueError:
            return False
    if recent((ca.get("after_sales") or {}).get("at")):
        return True
    return any("complaint" in str(t.get("source") or "") and recent(t.get("created_at"))
               for t in ca.get("zoho_tickets") or [])


async def send_rule(rule: dict, deal: dict, doc: dict, *, to_phone: str = "",
                    test: bool = False) -> dict:
    """Send one rule's template for this deal. Returns {status, detail, phone,
    conv_id}; status = sent | skipped | failed. `to_phone` + test=True sends to
    a test number instead of the customer (consent not checked)."""
    inbox_id = int((line_of(doc, rule) or {}).get("inbox_id") or 0)
    phone = re.sub(r"\D", "", to_phone) if to_phone else customer_phone(deal)
    if not phone:
        return {"status": "skipped", "detail": NO_MOBILE, "phone": ""}
    if not test and _sent_to_phone_recently(_phone_group(doc, rule), phone,
                                            int(rule.get("once_per_phone_days") or 0)):
        return {"status": "skipped", "phone": phone,
                "detail": f"this number already got this message in the last "
                          f"{rule.get('once_per_phone_days')} days (another deal)"}
    try:
        tpl = find_template(await chatwoot.list_whatsapp_templates(inbox_id), rule)
    except Exception as e:
        return {"status": "failed", "phone": phone, "detail": f"could not read templates: {e}"}
    if not tpl:
        return {"status": "skipped", "phone": phone,
                "detail": f"template {rule.get('template')!r} is not approved / synced in the inbox"}
    info = template_summary(tpl)
    values = [resolve_variable(v, deal, doc.get("team") or []) for v in rule.get("variables") or []]
    if len(values) != info["var_count"]:
        return {"status": "failed", "phone": phone,
                "detail": f"template has {info['var_count']} variables, rule fills {len(values)}"
                          " — open the rule in Settings and publish it again"}
    empty = [v.get("source") for v, val in zip(rule.get("variables") or [], values) if not val]
    if empty:
        return {"status": "skipped", "phone": phone,
                "detail": "the deal owner isn't linked to a store with a Google listing "
                          "(Settings → Stores), so there is no review link"
                if "store_review_link" in empty else "a variable has no value and no fallback"}
    processed = {"body": {str(i + 1): v for i, v in enumerate(values)}}
    if info["header_format"] in ("IMAGE", "VIDEO", "DOCUMENT"):
        url = str(rule.get("header_media_url") or "").strip()
        if not url:
            return {"status": "skipped", "phone": phone,
                    "detail": f"template has a {info['header_format'].lower()} header — set its media URL on the rule"}
        processed["header"] = {"media_url": url, "media_type": info["header_format"].lower()}
    try:
        _contact_id, conv_id = await chatwoot.ensure_whatsapp_conversation(
            inbox_id, phone, "" if test else resolve_variable({"source": "contact_name"}, deal, []))
        if not test and await chatwoot.latest_whatsapp_consent(_contact_id, inbox_id) == "OPTED_OUT":
            return {"status": "skipped", "phone": phone, "conv_id": conv_id,
                    "detail": "customer opted out (replied STOP)"}
        if not test and await _complaint_open(conv_id):
            return {"status": "skipped", "phone": phone, "conv_id": conv_id,
                    "detail": "the customer has an open complaint in this chat — "
                              "no automated message (ISS-849)"}
        as_chat = not test and await _chat_window_open(conv_id)
        if as_chat:
            msg = await chatwoot.send_outgoing_message(
                conv_id, chat_text(tpl, _render(info["body"], values),
                                   (processed.get("header") or {}).get("media_url", "")))
        else:
            msg = await chatwoot.send_template_message(conv_id, _render(info["body"], values), {
                "name": tpl.get("name"), "language": tpl.get("language"),
                "category": tpl.get("category"), "processed_params": processed})
        message_id = msg.get("id") if isinstance(msg, dict) else None
        source = f" ({_value(deal, 'Lead_Source')})" if _value(deal, "Lead_Source") else ""
        if _is_lead(deal):
            where = f"new lead {deal.get('id')}{source}"
        elif trigger_of(rule) == "deal_created":
            where = (f"new deal {_value(deal, config.ZOHO_CRM_DEAL_NUMBER_FIELD or 'Deal_No') or deal.get('id')}"
                     f"{source}")
        else:
            where = (f"deal {_value(deal, config.ZOHO_CRM_DEAL_NUMBER_FIELD or 'Deal_No') or deal.get('id')} "
                     f"is at stage “{_value(deal, 'Stage')}”")
        how = (" as a normal chat message (the customer wrote in the last 24 hours, "
               "so WhatsApp needs no template)") if as_chat else ""
        await chatwoot.post_private_note(
            conv_id, f"📲 CRM automation{' TEST' if test else ''}: sent `{tpl.get('name')}`{how} — "
                     f"{where} (rule “{rule.get('name') or rule.get('id')}”).")
        if not test:
            await label_chat(conv_id, rule)
    except Exception as e:
        return {"status": "failed", "phone": phone, "detail": str(e)[:300]}
    return {"status": "sent", "phone": phone, "conv_id": conv_id, "message_id": message_id,
            "detail": "sent as a chat message (customer's 24-hour window was open)" if as_chat else ""}


async def _chat_window_open(conv_id: int) -> bool:
    """The customer wrote in this conversation in the last 24 hours, so WhatsApp
    takes a normal message. A marketing template can be held back by Meta's
    per-person marketing limit (error 131049); a chat message is not, and costs
    nothing. Unknown = closed (the template still goes)."""
    try:
        return bool((await chatwoot.get_conversation(conv_id)).get("can_reply"))
    except Exception:
        return False


def chat_text(tpl: dict, body: str, header_url: str = "") -> str:
    """The template as a plain chat message: its filled body, its header file's
    link and its link / call buttons written out (a chat message has no buttons)."""
    parts = [body.strip().strip('"').strip()]
    if header_url:
        parts.append(header_url)
    for comp in tpl.get("components") or []:
        if str(comp.get("type")).upper() != "BUTTONS":
            continue
        for b in comp.get("buttons") or []:
            target = b.get("url") or b.get("phone_number") or ""
            if target and "{{" not in target:
                parts.append(f"{b.get('text') or 'Link'}: {target}")
    return "\n\n".join(p for p in parts if p)


NEW_DEAL_STAGE_WAIT_SECONDS = 15


def _too_old(rule: dict, record: dict) -> bool:
    """The record was created more than the rule's max_age_days ago — an old
    deal edited into the stage, not a new enquiry. 0 = no limit."""
    days = int(rule.get("max_age_days") or 0)
    created = str(record.get("Created_Time") or "")
    if not days or not created:
        return False
    try:
        ts = datetime.fromisoformat(created)
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return _now() - ts > timedelta(days=days)


def _phone_group(doc: dict, rule: dict) -> list[str]:
    """The rules that count as "this message" for the once-per-number limit: the
    rule itself, or every rule sharing its phone_group (the new-deal and new-lead
    "enquiry registered" rules — a website lead later converted to a deal, or a
    person with two Facebook deals, hears it once)."""
    group = str(rule.get("phone_group") or "").strip()
    if not group:
        return [str(rule.get("id"))]
    return [str(r.get("id")) for r in doc.get("rules") or []
            if str(r.get("phone_group") or "").strip() == group] or [str(rule.get("id"))]


def _sent_to_phone_recently(rule_ids, phone: str, days: int) -> bool:
    """One of these rules already reached this number within `days` (another
    deal / lead for the same person)."""
    if not days or not phone:
        return False
    ids = [rule_ids] if isinstance(rule_ids, str) else list(rule_ids)
    since = (_now() - timedelta(days=days)).isoformat()
    marks = ",".join("?" * len(ids))
    with _lock, _conn() as c:
        row = c.execute(f"SELECT 1 FROM runs WHERE rule_id IN ({marks}) AND phone = ? "
                        "AND status = 'sent' AND updated_at >= ? LIMIT 1",
                        (*ids, phone, since)).fetchone()
    return row is not None


def _active_rules(doc: dict, trigger: str = "deal_stage") -> list:
    return [r for r in doc.get("rules") or []
            if r.get("enabled") and r.get("id") and trigger_of(r) == trigger]


async def handle_deal(deal_id: str) -> list[dict]:
    """A deal changed stage: send or schedule every matching rule (once each)."""
    doc = get_doc()
    if not doc.get("enabled"):
        return [{"status": "skipped", "detail": "automation is switched off"}]
    deal = await _fetch_deal(str(deal_id))
    if not _value(deal, "Stage").strip():
        # A brand-new deal: Zoho's own "Update Stage to Qualified Deal" rule sets
        # the stage a moment after the create that called us — read it again.
        await asyncio.sleep(NEW_DEAL_STAGE_WAIT_SECONDS)
        deal = await _fetch_deal(str(deal_id))
    return await _run_rules(doc, _active_rules(doc, "deal_stage"), deal, str(deal_id),
                            _value(deal, "Stage"))


async def handle_new_deal(deal_id: str) -> list[dict]:
    """A deal was created: send or schedule every matching new-deal rule (once each)."""
    doc = get_doc()
    if not doc.get("enabled"):
        return [{"status": "skipped", "detail": "automation is switched off"}]
    deal = await _fetch_deal(str(deal_id))
    return await _run_rules(doc, _active_rules(doc, "deal_created"), deal, str(deal_id),
                            _value(deal, "Stage") or "deal created")


async def handle_lead(lead_id: str) -> list[dict]:
    """A lead was created: send or schedule every matching lead rule (once each)."""
    doc = get_doc()
    if not doc.get("enabled"):
        return [{"status": "skipped", "detail": "automation is switched off"}]
    lead = await _fetch_lead(str(lead_id))
    snap = json.dumps({k: lead.get(k) for k in _LEAD_SNAPSHOT_FIELDS}, default=str)
    return await _run_rules(doc, _active_rules(doc, "lead_created"), lead,
                            _LEAD_KEY + str(lead_id), "lead created", snap)


async def _run_rules(doc: dict, rules: list, record: dict, key: str, stage: str,
                     snapshot: str = "") -> list[dict]:
    out = []
    deal, deal_id = record, key
    for rule in rules:
        if not stage_matches(rule, deal) or not rule_applies(doc, rule, deal)[0]:
            continue
        if _too_old(rule, deal):
            out.append({"rule": rule["id"], "status": "skipped",
                        "detail": f"created more than {rule.get('max_age_days')} days ago"})
            continue
        delay = delay_of(rule)
        due = (_now() + delay).isoformat()
        if not _claim(str(deal_id), rule["id"], stage, "scheduled" if delay else "sending", due,
                      snapshot if delay else ""):
            out.append({"rule": rule["id"], "status": "already handled"})
            continue
        if delay:
            out.append({"rule": rule["id"], "status": "scheduled", "due_at": due})
            continue
        res = await send_rule(rule, deal, doc)
        _finish(str(deal_id), rule["id"], res["status"], res.get("detail", ""),
                res.get("phone", ""), res.get("conv_id"), res.get("message_id"))
        out.append({"rule": rule["id"], **res})
    return out


async def run_due() -> int:
    """Send scheduled follow-ups that are due — only if the deal is still where
    the rule expects it. Returns how many were processed."""
    jobs = _due_jobs()
    if not jobs:
        return 0
    doc = get_doc()
    rules = {r["id"]: r for r in doc.get("rules") or [] if r.get("id")}
    for job in jobs:
        rule = rules.get(job["rule_id"])
        if not doc.get("enabled") or not rule or not rule.get("enabled"):
            _finish(job["deal_id"], job["rule_id"], "cancelled", "rule or automation switched off")
            continue
        try:
            if str(job["deal_id"]).startswith(_LEAD_KEY):
                deal = await _lead_for_job(job)
            else:
                deal = await _fetch_deal(job["deal_id"])
        except Exception as e:
            _finish(job["deal_id"], job["rule_id"], "failed", f"could not read the record: {e}")
            continue
        if rule.get("only_if_still_in_stage", True) and not stage_matches(rule, deal):
            _finish(job["deal_id"], job["rule_id"], "cancelled",
                    f"deal moved to “{_value(deal, 'Stage')}” before this was due")
            continue
        applies, why = rule_applies(doc, rule, deal)
        if not applies:
            _finish(job["deal_id"], job["rule_id"], "cancelled", why)
            continue
        _finish(job["deal_id"], job["rule_id"], "sending")
        res = await send_rule(rule, deal, doc)
        _finish(job["deal_id"], job["rule_id"], res["status"], res.get("detail", ""),
                res.get("phone", ""), res.get("conv_id"), res.get("message_id"))
    return len(jobs)


async def _lead_for_job(job: dict) -> dict:
    """The lead behind a delayed lead message: fresh from Zoho, or — once it was
    converted to a deal and left the Leads module — as it was when created."""
    lead_id = str(job["deal_id"])[len(_LEAD_KEY):]
    try:
        return await _fetch_lead(lead_id)
    except Exception:
        snap = json.loads(job.get("snapshot") or "{}")
        if not snap:
            raise
        return {**snap, "_module": "Leads"}


async def preview(deal_id: str) -> dict:
    """What each rule would do for this deal right now — nothing is sent."""
    doc = get_doc()
    deal = await _fetch_deal(str(deal_id))
    templates = await doc_templates(doc)
    rows = []
    for rule in doc.get("rules") or []:
        ok_f, why = rule_applies(doc, rule, deal)
        tpl = find_template(_on_number(doc, rule, templates), rule)
        lead_rule = trigger_of(rule) == "lead_created"
        rows.append({
            "rule": rule.get("id"), "name": rule.get("name"), "enabled": bool(rule.get("enabled")),
            "stage_matches": False if lead_rule else stage_matches(rule, deal),
            "trigger": trigger_of(rule),
            "filters_match": ok_f,
            "why_not": "runs when a new lead is created, not for deals" if lead_rule else why,
            "template_found": bool(tpl),
            "message": _render(template_summary(tpl)["body"],
                               [resolve_variable(v, deal, doc.get("team") or [])
                                for v in rule.get("variables") or []]) if tpl else ""})
    return {"deal": {"id": deal.get("id"), "name": _value(deal, "Deal_Name"),
                     "stage": _value(deal, "Stage"), "owner": _value(deal, "Owner"),
                     "phone": customer_phone(deal)},
            "automation_enabled": bool(doc.get("enabled")), "rules": rows}


def validate(doc) -> dict:
    """{ok, errors, warnings} for a rules document."""
    errors, warnings = [], []
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list):
        return {"ok": False, "errors": ["The document must have a rules list."], "warnings": []}
    doc = with_lines(doc)
    for ln in doc["lines"]:
        label = ln.get("name") or ln.get("id") or "A product line"
        try:
            int(ln.get("inbox_id") or 0) or errors.append(f"{label}: choose the WhatsApp number.")
        except (TypeError, ValueError):
            errors.append(f"{label}: the inbox must be a number.")
        if not any((m.get("field") or "").strip() for m in ln.get("match") or []):
            errors.append(f"{label}: needs a filter, or its rules would reach every deal.")
        for m in ln.get("match") or []:
            if m.get("op") not in OPS:
                errors.append(f"{label}: unknown filter {m.get('op')!r}.")
    seen = set()
    for i, r in enumerate(doc["rules"], 1):
        label = r.get("name") or f"rule {i}"
        if not r.get("id") or r["id"] in seen:
            errors.append(f"{label}: needs a unique id.")
        seen.add(r.get("id"))
        if not line_of(doc, r):
            errors.append(f"{label}: choose a product line.")
        if r.get("trigger", "deal_stage") not in TRIGGERS:
            errors.append(f"{label}: unknown trigger {r.get('trigger')!r}.")
        elif trigger_of(r) == "deal_stage" and not str(r.get("stage") or "").strip():
            errors.append(f"{label}: set the CRM stage.")
        if not str(r.get("template") or "").strip():
            errors.append(f"{label}: choose a template.")
        try:
            if not 0 <= int(r.get("delay_hours") or 0) <= 24 * 30:
                errors.append(f"{label}: the delay must be 0–720 hours.")
            if not 0 <= int(r.get("delay_minutes") or 0) <= 59:
                errors.append(f"{label}: the extra minutes must be 0–59.")
            if not 0 <= int(r.get("max_age_days") or 0) <= 365 \
                    or not 0 <= int(r.get("once_per_phone_days") or 0) <= 365:
                errors.append(f"{label}: day limits must be 0–365.")
        except (TypeError, ValueError):
            errors.append(f"{label}: the delay must be a number of hours.")
        for v in r.get("variables") or []:
            src = str(v.get("source") or "")
            if src not in SOURCES and not src.startswith(("field:", "text:")):
                errors.append(f"{label}: unknown variable source {src!r}.")
        for m in r.get("match") or []:
            if m.get("op") not in OPS:
                errors.append(f"{label}: unknown filter {m.get('op')!r}.")
    for t in doc.get("team") or []:
        if not str(t.get("owner") or "").strip() and (t.get("phone") or t.get("name")):
            errors.append("Sales team: every row needs the deal owner's Zoho name or email.")
        if t.get("phone") and len(re.sub(r"\D", "", str(t["phone"]))) < 10:
            errors.append(f"Sales team: {t.get('owner') or '?'} has an invalid phone.")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


# ── new deals / leads, found by ORM (no Zoho workflow needed) ─────────────────
#
# Every CRM_NEW_RECORD_POLL_SECONDS ORM lists the Deals and Leads created since
# it last looked and runs the "deal_created" / "lead_created" rules on each —
# Facebook forms, website forms, toll-free and GMB entries alike, at whatever
# stage they were created. A record is picked up once it is NEW_RECORD_SETTLE
# old (Zoho's own create rules — stage, owner — have run by then). The first
# look, or any look while no such rule is on, only sets the starting point:
# switching a rule on never messages older enquiries.

NEW_RECORD_SETTLE = timedelta(seconds=90)
_POLL_MODULES = (("Deals", "deal_created"), ("Leads", "lead_created"))
_POLL_MAX_PAGES = 10


def _cursor(module: str) -> datetime | None:
    with _lock, _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS cursors (module TEXT PRIMARY KEY, at TEXT NOT NULL)")
        row = c.execute("SELECT at FROM cursors WHERE module = ?", (module,)).fetchone()
    return datetime.fromisoformat(row["at"]) if row else None


def _set_cursor(module: str, at: datetime) -> None:
    with _lock, _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS cursors (module TEXT PRIMARY KEY, at TEXT NOT NULL)")
        c.execute("INSERT INTO cursors (module, at) VALUES (?, ?) "
                  "ON CONFLICT(module) DO UPDATE SET at = excluded.at", (module, at.isoformat()))


def _created(record: dict, field: str = "Created_Time") -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(record.get(field) or ""))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


async def _created_between(module: str, after: datetime, until: datetime,
                           field: str = "Created_Time", extra: str = "") -> list[dict]:
    """[{id, <field>}] whose `field` time is in (after, until], oldest first."""
    out, token = [], None
    for _ in range(_POLL_MAX_PAGES):
        params = {"fields": ",".join(x for x in (field, extra) if x), "sort_by": field,
                  "sort_order": "desc", "per_page": 200}
        if token:
            params["page_token"] = token
        r = await zoho_crm._crm_request("GET", f"/{module}", params=params)
        older = False
        for rec in r.get("data") or []:
            ts = _created(rec, field)
            if ts is None:
                continue
            if ts <= after:
                older = True
                break
            if ts <= until:
                out.append(rec)
        info = r.get("info") or {}
        token = info.get("next_page_token")
        if older or not info.get("more_records") or not token:
            break
    return sorted(out, key=lambda rec: _created(rec, field))


async def poll_new_records() -> int:
    """Run the new-deal / new-lead rules on records created since the last look."""
    doc = get_doc()
    done = 0
    for module, trigger in _POLL_MODULES:
        until = _now() - NEW_RECORD_SETTLE
        after = _cursor(module)
        if after is None or not doc.get("enabled") or not _active_rules(doc, trigger):
            _set_cursor(module, until)
            continue
        for rec in await _created_between(module, after, until):
            try:
                res = await (handle_new_deal(rec["id"]) if module == "Deals"
                             else handle_lead(rec["id"]))
                if res:
                    print(f"[crm-automation] new {module[:-1].lower()} {rec['id']}: {res}")
            except Exception as e:
                print(f"[crm-automation] new {module[:-1].lower()} {rec.get('id')} failed: {e}")
            done += 1
        _set_cursor(module, until)
    return done


# ── stage changes, found by ORM ───────────────────────────────────────────────
#
# Zoho's workflow calls the webhook only for the stages it names (on Durian's
# CRM: Qualified Deal), so a rule for any other stage never heard of its deals
# (ISS-907: two Walkin deals, no review message — the deals went Qualified →
# Follow Up → Interested → Walkin in 40 seconds). Every
# CRM_NEW_RECORD_POLL_SECONDS ORM lists the deals modified since it last looked,
# reads each one's Stage History, and runs the stage rules for every stage the
# deal ENTERED since then — what the webhook would have done for each, so a deal
# that only had a note added (its stage unchanged for months) gets nothing. The
# webhook still works; the once-per-deal claim means nothing goes twice. The same
# look gives a new deal first seen without a mobile number another try.

STAGE_CURSOR = "Deals:stage"
STAGE_SETTLE = timedelta(seconds=60)
STAGE_OVERLAP = timedelta(minutes=10)       # clock skew between Zoho and us
_RETRY_NEW_FOR = timedelta(days=3)


async def _stage_entries(deal_id: str) -> list[tuple[str, datetime]]:
    """[(stage, entered at)] from the deal's Stage History, oldest first."""
    r = await zoho_crm._crm_request("GET", f"/Deals/{deal_id}/Stage_History",
                                    params={"fields": "Stage,Modified_Time"})
    out = []
    for row in (r or {}).get("data") or []:
        at = _created(row, "Modified_Time")
        if at and str(row.get("Stage") or "").strip():
            out.append((str(row["Stage"]), at))
    return sorted(out, key=lambda e: e[1])


async def _check_deal(doc: dict, rec: dict, since: datetime, stage_rules: list,
                      new_rules: list, new_seen: datetime | None) -> list[dict]:
    deal_id, deal, out = str(rec["id"]), None, []
    if stage_rules:
        for stage, at in await _stage_entries(deal_id):
            if at <= since:
                continue
            rules = [r for r in stage_rules
                     if _norm(r.get("stage")) == _norm(stage) and _open(deal_id, r["id"])]
            if not rules:
                continue
            deal = deal or await _fetch_deal(deal_id)
            # judged as it was on entering the stage (it may have moved on since)
            out += await _run_rules(doc, rules, {**deal, "Stage": stage}, deal_id, stage)
    created = _created(rec)
    if (new_rules and new_seen and created and created <= new_seen
            and _now() - created <= _RETRY_NEW_FOR):
        rules = [r for r in new_rules if _retryable(deal_id, r["id"])]
        if rules:
            deal = deal or await _fetch_deal(deal_id)
            out += await _run_rules(doc, rules, deal, deal_id, _value(deal, "Stage") or "deal created")
    return out


async def poll_stage_changes() -> int:
    """Run the stage rules for every stage a deal entered since the last look
    (and retry new-deal rules that met no mobile number). The first look, or any
    look while automation is off, only sets the starting point."""
    doc = get_doc()
    until = _now() - STAGE_SETTLE
    after = _cursor(STAGE_CURSOR)
    stage_rules = _active_rules(doc, "deal_stage")
    new_rules = _active_rules(doc, "deal_created")
    if after is None or not doc.get("enabled") or not (stage_rules or new_rules):
        _set_cursor(STAGE_CURSOR, until)
        return 0
    new_seen, done = _cursor("Deals"), 0
    for rec in await _created_between("Deals", after, until, "Modified_Time", "Created_Time"):
        try:
            res = await _check_deal(doc, rec, after - STAGE_OVERLAP, stage_rules, new_rules, new_seen)
        except Exception as e:
            print(f"[crm-automation] stage check of deal {rec.get('id')} failed: {e}")
            continue
        if res:
            done += 1
            print(f"[crm-automation] stage check deal {rec['id']}: {res}")
    _set_cursor(STAGE_CURSOR, until)
    return done


# ── delivery: one more try after a temporary WhatsApp error ──────────────────
#
# Meta sometimes turns a message away with a passing error — 131000 "Something
# went wrong" hit 12 of 877 enquiry-registered messages in 3 days (D-571122),
# while the next message to the same phone went through. About ten minutes
# after a send ORM looks at the message once; if it failed with one of these,
# it is sent again (once). Errors that won't pass (131026 not on WhatsApp,
# 131049 marketing limit …) are left alone.

RETRY_ERRORS = ("131000", "131016", "130429")
DELIVERY_CHECK_AFTER = timedelta(minutes=10)
DELIVERY_CHECK_WITHIN = timedelta(hours=6)


async def _send_error(conv_id, message_id) -> str:
    """The WhatsApp error of a failed message, "" if it did not fail."""
    msgs = await chatwoot.get_conversation_messages_raw(int(conv_id), max_pages=3)
    m = next((x for x in msgs if str(x.get("id")) == str(message_id)), None)
    if not m or str(m.get("status")) not in ("failed", "3"):
        return ""
    attrs = m.get("content_attributes") or {}
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except ValueError:
            attrs = {}
    return str((attrs or {}).get("external_error") or "failed")


async def check_deliveries() -> int:
    """Send again the automated messages WhatsApp turned away with a temporary
    error. Returns how many were sent again."""
    now = _now()
    with _lock, _conn() as c:
        jobs = [dict(r) for r in c.execute(
            "SELECT * FROM runs WHERE status = 'sent' AND checked = 0 AND message_id IS NOT NULL "
            "AND conv_id IS NOT NULL AND updated_at <= ? AND updated_at >= ?",
            ((now - DELIVERY_CHECK_AFTER).isoformat(),
             (now - DELIVERY_CHECK_WITHIN).isoformat())).fetchall()]
    if not jobs:
        return 0
    doc = get_doc()
    rules = {r["id"]: r for r in doc.get("rules") or [] if r.get("id")}
    resent = 0
    for job in jobs:
        with _lock, _conn() as c:
            c.execute("UPDATE runs SET checked = 1 WHERE id = ?", (job["id"],))
        try:
            err = await _send_error(job["conv_id"], job["message_id"])
        except Exception as e:
            print(f"[crm-automation] delivery check {job['deal_id']}/{job['rule_id']}: {e}")
            continue
        rule = rules.get(job["rule_id"])
        if (not any(code in err for code in RETRY_ERRORS) or not doc.get("enabled")
                or not rule or not rule.get("enabled")):
            continue
        try:
            rec = (await _lead_for_job(job) if str(job["deal_id"]).startswith(_LEAD_KEY)
                   else await _fetch_deal(job["deal_id"]))
        except Exception as e:
            print(f"[crm-automation] delivery retry {job['deal_id']}: could not read it: {e}")
            continue
        if not _is_lead(rec) and not rule_applies(doc, rule, rec)[0]:
            continue
        _finish(job["deal_id"], job["rule_id"], "sending", "", job["phone"], job["conv_id"])
        res = await send_rule(rule, rec, doc)
        detail = (f"sent again — WhatsApp turned the first one away ({err[:80]})"
                  if res["status"] == "sent" else res.get("detail", ""))
        _finish(job["deal_id"], job["rule_id"], res["status"], detail,
                res.get("phone", ""), res.get("conv_id"), res.get("message_id"))
        resent += 1
    return resent


async def run_forever():
    """Every minute: send the follow-ups that are due; every
    CRM_NEW_RECORD_POLL_SECONDS: look for new deals and leads, stage changes,
    and messages WhatsApp turned away. Boot-safe."""
    init()
    last_poll = None
    while True:
        try:
            await run_due()
        except Exception as e:
            print(f"[crm-automation] due-run error: {e}")
        if last_poll is None or _now() - last_poll >= timedelta(
                seconds=max(30, config.CRM_NEW_RECORD_POLL_SECONDS)):
            last_poll = _now()
            try:
                await poll_new_records()
            except Exception as e:
                print(f"[crm-automation] new-record poll error: {e}")
            try:
                await poll_stage_changes()
            except Exception as e:
                print(f"[crm-automation] stage check error: {e}")
            try:
                await check_deliveries()
            except Exception as e:
                print(f"[crm-automation] delivery check error: {e}")
        await asyncio.sleep(max(15, config.CRM_AUTOMATION_POLL_SECONDS))
