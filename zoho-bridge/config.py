# Centralised env loading. Fails fast at startup if anything required is missing.

import os
import re
import socket
from dotenv import load_dotenv

load_dotenv()


def _required(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"Missing required env var: {name}")
    return val


# ── Zoho Desk ─────────────────────────────────────────────────────────────
ZOHO_CLIENT_ID     = _required("ZOHO_CLIENT_ID")
ZOHO_CLIENT_SECRET = _required("ZOHO_CLIENT_SECRET")
ZOHO_REFRESH_TOKEN = _required("ZOHO_REFRESH_TOKEN")
ZOHO_ORG_ID        = _required("ZOHO_ORG_ID")
ZOHO_DEPARTMENT_ID = _required("ZOHO_DEPARTMENT_ID")
ZOHO_ACCOUNTS_URL  = os.environ.get("ZOHO_ACCOUNTS_URL", "https://accounts.zoho.in")
ZOHO_DESK_URL      = os.environ.get("ZOHO_DESK_URL", "https://desk.zoho.in")

# ── Zoho CRM ──────────────────────────────────────────────────────────────
# Uses a SEPARATE refresh token from Desk so a CRM-side auth issue can't
# knock out ticket creation. Optional — if not set, CRM features silently
# no-op (safe for staging where CRM isn't configured yet).
#
# CROSS-DC NOTE: Durian's CRM org lives on the US data center (zoho.com)
# while Desk runs on India (zoho.in). Zoho DCs are fully separate — a .in
# OAuth client can't mint tokens for a .com org — so the CRM client id /
# secret / accounts URL are their own settings. They DEFAULT to the Desk
# values for single-DC setups (local dev against the .in test org).
ZOHO_CRM_REFRESH_TOKEN = os.environ.get("ZOHO_CRM_REFRESH_TOKEN", "")
ZOHO_CRM_CLIENT_ID     = os.environ.get("ZOHO_CRM_CLIENT_ID", ZOHO_CLIENT_ID)
ZOHO_CRM_CLIENT_SECRET = os.environ.get("ZOHO_CRM_CLIENT_SECRET", ZOHO_CLIENT_SECRET)
ZOHO_CRM_ACCOUNTS_URL  = os.environ.get("ZOHO_CRM_ACCOUNTS_URL", ZOHO_ACCOUNTS_URL)
ZOHO_CRM_API_DOMAIN    = os.environ.get("ZOHO_CRM_API_DOMAIN", "https://www.zohoapis.in")
ZOHO_CRM_ENABLED       = bool(ZOHO_CRM_REFRESH_TOKEN)
# Dry-run: log CRM calls without executing them. Useful for pointing the
# bridge at prod without accidentally pushing test data into the real CRM.
ZOHO_CRM_DRY_RUN       = os.environ.get("ZOHO_CRM_DRY_RUN", "false").lower() == "true"
# Categories that trigger auto Contact+Note. Comma-separated, override via env.
# Default is EMPTY: no email auto-creates a CRM contact. The CRM is written to
# only via the manual "Create Deal" button (the bulk-order / sales-qualified
# flow). Set this env to re-enable auto Contact+Note for specific categories.
ZOHO_CRM_AUTO_CATEGORIES = tuple(
    c.strip() for c in os.environ.get(
        "ZOHO_CRM_AUTO_CATEGORIES",
        "",
    ).split(",") if c.strip()
)
# Categories that show the "Create Deal" button in the CRM sidebar panel.
# (There is deliberately NO "Create Lead" — the client treats Leads and Deals
# as the same thing, so Deal is the only manual CRM action.)
ZOHO_CRM_DEAL_CATEGORIES = tuple(
    c.strip() for c in os.environ.get(
        "ZOHO_CRM_DEAL_CATEGORIES",
        "project_bulk_order,doors_veneer_plywood,full_home_customization,"
        "product_enquiry,franchise_dealership",
    ).split(",") if c.strip()
)
# Categories whose Deals go on the "Home Studio" record layout (full home
# customization → designers). Everything else uses the "Standard" layout.
# The layout ids are resolved by name at runtime (needs the
# ZohoCRM.settings.layouts.READ scope); unresolvable → Zoho's default layout.
ZOHO_CRM_HOME_STUDIO_CATEGORIES = tuple(
    c.strip() for c in os.environ.get(
        "ZOHO_CRM_HOME_STUDIO_CATEGORIES", "full_home_customization",
    ).split(",") if c.strip()
)
# The Home Studio layout name to apply. EMPTY by default because the client's
# Home Studio layout currently has NO pipeline/stages configured — a deal
# created on it would fail stage validation. Run probe_home_studio_layout.py
# against the real org (needs the .com token) to find out empirically whether
# the layout accepts deals and with WHICH stage; then enable via env:
#   ZOHO_CRM_HOME_STUDIO_LAYOUT="Home Studio"
#   ZOHO_CRM_HOME_STUDIO_STAGE="<the stage the probe reported>"  # if different
ZOHO_CRM_HOME_STUDIO_LAYOUT = os.environ.get("ZOHO_CRM_HOME_STUDIO_LAYOUT", "")
# Entry stage for deals on the Home Studio layout (stages are validated per
# layout). Empty → falls back to ZOHO_CRM_DEAL_DEFAULT_STAGE.
ZOHO_CRM_HOME_STUDIO_STAGE = os.environ.get("ZOHO_CRM_HOME_STUDIO_STAGE", "")
# First-stage name in your Deals pipeline. If unset or wrong, Zoho returns
# INVALID_DATA on Stage; check Setup → Customization → Pipelines → Deals to find
# yours. Common defaults: 'Qualification', 'Enquiry Received', 'New'.
ZOHO_CRM_DEAL_DEFAULT_STAGE = os.environ.get(
    "ZOHO_CRM_DEAL_DEFAULT_STAGE", "Qualification"
)
# API name of the Deals field that holds the Business Vertical (Furniture /
# Doors, from the client's matrix). Empty = don't set any field — the vertical
# still appears in the Deal description. Fill this once the real org's field
# API name is confirmed (Setup → API → API Names → Deals), e.g.
# ZOHO_CRM_VERTICAL_FIELD=Business_Vertical
ZOHO_CRM_VERTICAL_FIELD = os.environ.get("ZOHO_CRM_VERTICAL_FIELD", "")

# API name of the Zoho Deals auto-number field shown as "Deal Id" in the daily
# ORM report (a "D-540071"-style number). Empty -> the report falls back to the
# internal record id. Find it in Zoho: Setup -> Modules -> Deals -> the field ->
# API name (discover live with scripts note in the daily-report PR).
ZOHO_CRM_DEAL_NUMBER_FIELD = os.environ.get("ZOHO_CRM_DEAL_NUMBER_FIELD", "")

# The value written to the standard Zoho Lead Source field on contacts + deals.
# Lead Source is a Zoho PICKLIST — this value must already exist as an option on
# it, or Zoho rejects the write. Defaults to the ORM's own brand; set to whatever
# option your Zoho Lead Source picklist actually has.
ZOHO_CRM_LEAD_SOURCE = os.environ.get("ZOHO_CRM_LEAD_SOURCE", "DurianORM")

# API name of the client's CUSTOM "Enquiry Source" picklist on Deals. When set,
# ORM deals are stamped with the option matching the conversation's CHANNEL (see
# ZOHO_CRM_SOURCE_MAP) so the client can filter by it using their existing values.
# Empty = field not stamped (only the standard Lead Source above is set).
# The mapped option must exist on that picklist AND be mapped under the deal's
# Business Type in the layout dependency, or Zoho rejects it (best-effort,
# post-create: the stamp is skipped, the deal is unaffected).
# e.g. ZOHO_CRM_SOURCE_FIELD=Enquiry_Source
ZOHO_CRM_SOURCE_FIELD = os.environ.get("ZOHO_CRM_SOURCE_FIELD", "")
# API name of the MANDATORY "Business Type" picklist on the client's Deals
# module — their Standard layout requires it at creation (MANDATORY_NOT_FOUND
# without it). Empty = not sent, for orgs without the field (e.g. the .in
# test org). Value derived per deal: "Project" for bulk orders / government
# buyers, "Retail" for everything else (org picklist: Retail / Project /
# Retail A & ID — the last is agent-set in CRM, not auto-detectable).
# Prod: ZOHO_CRM_BUSINESS_TYPE_FIELD=Business_Type_New
ZOHO_CRM_BUSINESS_TYPE_FIELD = os.environ.get("ZOHO_CRM_BUSINESS_TYPE_FIELD", "")
# API name of the "Business Verticals" multi-select on Deals. The Standard
# layout's B2C Stages Blueprint enters a deal only when this "DOESN'T CONTAIN
# Dealership / Franchise" — which Zoho treats as FALSE when the field is empty,
# so a deal created without it sits in no Blueprint (conv 11899, D-555209).
# Empty = not sent.
ZOHO_CRM_BUSINESS_VERTICALS_FIELD = os.environ.get(
    "ZOHO_CRM_BUSINESS_VERTICALS_FIELD", "Business_Verticals")
# API names of the Deals fields for the customer's phone / city / email. Empty
# = not sent — a wrong/unset api_name would fail the whole create, so set these
# to the REAL names from Setup → Developer Space → API Names → Deals. For this
# org (confirmed 2026-07): ZOHO_CRM_MOBILE_FIELD=Mobile, ZOHO_CRM_CITY_FIELD=City,
# ZOHO_CRM_EMAIL_FIELD=Email. Phone + city come from the customer (deal-details
# gate); email is the inbox sender's address.
ZOHO_CRM_MOBILE_FIELD = os.environ.get("ZOHO_CRM_MOBILE_FIELD", "")
ZOHO_CRM_CITY_FIELD   = os.environ.get("ZOHO_CRM_CITY_FIELD", "")
# Deals "Sales Person" lookup (Sales_User), set from store_sales_persons.yaml
# for stores that share one deal owner (ISS-654). Blank = never set.
ZOHO_CRM_SALES_PERSON_FIELD = os.environ.get("ZOHO_CRM_SALES_PERSON_FIELD", "Sales_Person")
ZOHO_CRM_EMAIL_FIELD  = os.environ.get("ZOHO_CRM_EMAIL_FIELD", "")

# Blueprint selector for FHC Deals. Zoho does not let its API choose a
# Blueprint by name; the record enters a Blueprint when its field values match
# that Blueprint's entry criteria. Set this to the API name of the client's
# Digital/Offline selector field. The Durian Home Studio Blueprints use an
# empty/non-empty criterion on "Integration Source": digital must write a
# valid non-empty source; offline must leave the field empty. An empty OFFLINE
# value therefore means "omit this field" (not the literal string "Offline").
# An empty selector field is fail-safe: the bridge still records the intended
# mode in Chatwoot and the Deal description, but does not risk INVALID_DATA
# from an unverified CRM API name.
ZOHO_CRM_BLUEPRINT_SELECTOR_FIELD = os.environ.get(
    "ZOHO_CRM_BLUEPRINT_SELECTOR_FIELD", ""
)
ZOHO_CRM_BLUEPRINT_DIGITAL_VALUE = os.environ.get(
    "ZOHO_CRM_BLUEPRINT_DIGITAL_VALUE", "DurianORM"
)
ZOHO_CRM_BLUEPRINT_OFFLINE_VALUE = os.environ.get(
    "ZOHO_CRM_BLUEPRINT_OFFLINE_VALUE", ""
)

# The client's Standard Deals layout has more REQUIRED fields the bridge
# can't infer from an email — filled with sensible defaults the agent
# refines during qualification:
#   Amount       → ZOHO_CRM_DEAL_AMOUNT_DEFAULT (currency; 0 = "unqualified")
#   Closing_Date → today + ZOHO_CRM_DEAL_CLOSING_DAYS
#   Pipeline     → the retail-vs-project split: ZOHO_CRM_PIPELINE_RETAIL /
#                  ZOHO_CRM_PIPELINE_PROJECT (empty = field not sent — Zoho
#                  then uses the layout's default pipeline). Prod values:
#                  "Retail" and "Standard (Standard)".
#   Anything else (e.g. the org's legacy Business_Type billing picklist) →
#   ZOHO_CRM_DEAL_EXTRA_FIELDS, a small JSON of field→value merged into
#   every deal, so future admin-added mandatory fields are an env edit:
#   ZOHO_CRM_DEAL_EXTRA_FIELDS='{"Business_Type": "Retail GST Billing"}'
ZOHO_CRM_DEAL_AMOUNT_DEFAULT = float(os.environ.get("ZOHO_CRM_DEAL_AMOUNT_DEFAULT", "0") or 0)
ZOHO_CRM_DEAL_CLOSING_DAYS   = int(os.environ.get("ZOHO_CRM_DEAL_CLOSING_DAYS", "30"))
ZOHO_CRM_PIPELINE_RETAIL     = os.environ.get("ZOHO_CRM_PIPELINE_RETAIL", "")
ZOHO_CRM_PIPELINE_PROJECT    = os.environ.get("ZOHO_CRM_PIPELINE_PROJECT", "")
# Billing-type picklist (the org's legacy `Business_Type` field — shown as
# "Billing Type" in the Deals UI). Retail deals bill as NON-GST; set the retail
# value here rather than the generic EXTRA_FIELDS so it can differ from the
# project/bulk default. Project/bulk deals keep whatever EXTRA_FIELDS sets. Set
# ZOHO_CRM_BILLING_TYPE_RETAIL="" to disable the override. Confirm the field API
# name matches the key used in ZOHO_CRM_DEAL_EXTRA_FIELDS.
ZOHO_CRM_BILLING_TYPE_FIELD  = os.environ.get("ZOHO_CRM_BILLING_TYPE_FIELD", "Business_Type")
ZOHO_CRM_BILLING_TYPE_RETAIL = os.environ.get("ZOHO_CRM_BILLING_TYPE_RETAIL", "Non-GST Billing")
import json as _json  # noqa: E402
try:
    ZOHO_CRM_DEAL_EXTRA_FIELDS = _json.loads(
        os.environ.get("ZOHO_CRM_DEAL_EXTRA_FIELDS", "") or "{}")
    if not isinstance(ZOHO_CRM_DEAL_EXTRA_FIELDS, dict):
        raise ValueError("must be a JSON object")
except Exception as _e:  # noqa: BLE001
    print(f"[config] ZOHO_CRM_DEAL_EXTRA_FIELDS invalid JSON ({_e}) — ignoring")
    ZOHO_CRM_DEAL_EXTRA_FIELDS = {}

# Conversation channel -> the client's existing "Enquiry Source" option, written
# to ZOHO_CRM_SOURCE_FIELD so each ORM deal carries its real channel. Keys:
# email / whatsapp / instagram / facebook, plus `default` for anything else.
# Defaults use the client's existing (already-mapped) options; override via
# ZOHO_CRM_SOURCE_MAP as JSON if a value is renamed.
_SOURCE_MAP_DEFAULT = {"email": "Email", "whatsapp": "Whats App Or SMS",
                       "instagram": "Instagram", "facebook": "Facebook",
                       "default": "Web Chatbot"}
try:
    ZOHO_CRM_SOURCE_MAP = _json.loads(os.environ.get("ZOHO_CRM_SOURCE_MAP", "") or "{}")
    if not isinstance(ZOHO_CRM_SOURCE_MAP, dict):
        raise ValueError("must be a JSON object")
    ZOHO_CRM_SOURCE_MAP = {**_SOURCE_MAP_DEFAULT, **ZOHO_CRM_SOURCE_MAP}
except Exception as _e:  # noqa: BLE001
    print(f"[config] ZOHO_CRM_SOURCE_MAP invalid JSON ({_e}) — using defaults")
    ZOHO_CRM_SOURCE_MAP = dict(_SOURCE_MAP_DEFAULT)

# WhatsApp campaign leads in the CRM: a conversation that opened with a Meta
# click-to-WhatsApp ad prefill (lead_source="whatsapp_campaign") or that replies
# to one of our own WhatsApp campaigns. Its deal follows the client's existing
# campaign convention (verified on 1,000 prod deals — their ad-form integrations
# fill Integration Source with the form/campaign, Campaign_Source1 with fb/ig,
# Campaign_Name / Campaign_Content with the campaign and creative):
#   Integration Source = ZOHO_CRM_CAMPAIGN_INTEGRATION_SOURCE, written AT CREATE.
#     It is free text. On FHC (Home Studio) deals a non-empty value selects the
#     Digital Blueprint — client-confirmed as right for ad leads. A confirmed
#     studio visit (fhc_blueprint=offline) keeps it empty, as before.
#   Campaign fields, best-effort after create.
# An empty value or field name = not written.
ZOHO_CRM_CAMPAIGN_INTEGRATION_SOURCE = os.environ.get(
    "ZOHO_CRM_CAMPAIGN_INTEGRATION_SOURCE", "Durian ORM - WhatsApp Campaign")
# Every ORM deal carries its channel in Integration Source ("DurianORM -
# WhatsApp", "DurianORM - Instagram", "DurianORM - Email", "DurianORM - Web
# Chat" …) and its title is just the customer's name (client ask, 13 Nov 2026).
# {channel} is the channel label. Written AT CREATE; WhatsApp campaign leads keep
# the campaign marker above, and a confirmed studio visit (Offline Home Studio
# Blueprint) keeps the field empty.
ZOHO_CRM_CHANNEL_INTEGRATION_SOURCE = os.environ.get(
    "ZOHO_CRM_CHANNEL_INTEGRATION_SOURCE", "DurianORM - {channel}")
ZOHO_CRM_INTEGRATION_SOURCE_FIELD = os.environ.get(
    "ZOHO_CRM_INTEGRATION_SOURCE_FIELD", "Integration_Source")
ZOHO_CRM_CAMPAIGN_SOURCE_FIELD = os.environ.get("ZOHO_CRM_CAMPAIGN_SOURCE_FIELD", "Campaign_Source1")
ZOHO_CRM_CAMPAIGN_MEDIUM_FIELD = os.environ.get("ZOHO_CRM_CAMPAIGN_MEDIUM_FIELD", "Campaign_Medium")
ZOHO_CRM_CAMPAIGN_NAME_FIELD = os.environ.get("ZOHO_CRM_CAMPAIGN_NAME_FIELD", "Campaign_Name")
ZOHO_CRM_CAMPAIGN_CONTENT_FIELD = os.environ.get("ZOHO_CRM_CAMPAIGN_CONTENT_FIELD", "Campaign_Content")

# Manual email-forward: the preset internal recipients the agent can pick from
# in the Forward dialog (they can also type any address). JSON array of
# {"name": "...", "email": "..."}; empty (default) = free-type only.
try:
    FORWARD_PRESET_RECIPIENTS = _json.loads(
        os.environ.get("FORWARD_PRESET_RECIPIENTS", "") or "[]")
    if not isinstance(FORWARD_PRESET_RECIPIENTS, list):
        raise ValueError("must be a JSON array")
    FORWARD_PRESET_RECIPIENTS = [
        {"name": str(r.get("name") or r.get("email") or ""),
         "email": str(r.get("email") or "")}
        for r in FORWARD_PRESET_RECIPIENTS
        if isinstance(r, dict) and r.get("email")]
except Exception as _e:  # noqa: BLE001
    print(f"[config] FORWARD_PRESET_RECIPIENTS invalid JSON ({_e}) — none set")
    FORWARD_PRESET_RECIPIENTS = []

# ── Chatwoot ──────────────────────────────────────────────────────────────
# CHATWOOT_BASE_URL is the address the bridge USES INTERNALLY to call the
# Chatwoot API. On a single-VM deployment this is `http://localhost:3000`
# (faster, no SSL handshake, no DNS) and that's the default.
#
# CHATWOOT_PUBLIC_URL is the USER-FACING address — what agents type into
# their browser to reach the dashboard (e.g., `https://orm.durianos.in`).
# This is the URL embedded in deep-links the bridge writes into other
# systems — the "Open conversation in Chatwoot" link in Zoho ticket
# descriptions, future webhook callback URLs, etc. It MUST be the public
# URL — a localhost link inside a Zoho ticket is useless to anyone who
# isn't SSH'd into the VM.
#
# Falls back to CHATWOOT_BASE_URL if unset, so existing dev setups where
# localhost IS the public address (e.g. running everything on a laptop)
# keep working without a config change.
CHATWOOT_BASE_URL       = os.environ.get("CHATWOOT_BASE_URL", "http://localhost:3000")
CHATWOOT_PUBLIC_URL     = os.environ.get("CHATWOOT_PUBLIC_URL", CHATWOOT_BASE_URL)
CHATWOOT_API_TOKEN      = _required("CHATWOOT_API_TOKEN")
CHATWOOT_ACCOUNT_ID     = int(os.environ.get("CHATWOOT_ACCOUNT_ID", "1"))
CHATWOOT_WEBHOOK_SECRET = os.environ.get("CHATWOOT_WEBHOOK_SECRET", "")

# ── Branding ──────────────────────────────────────────────────────────────
# PRODUCT_NAME: shown in Zoho ticket subjects ("[DurianORM] …") and in the
#   bridge's Chatwoot private notes, instead of the inbox name ("Chatwoot").
# AI_AGENT_NAME: the bridge's own identity — used to label its auto-replies in
#   the Zoho ticket transcript ("MiracleAI" instead of "Agent/Bot"). Keep this
#   in sync with the Chatwoot User the bridge posts as (rename that user too).
PRODUCT_NAME  = os.environ.get("PRODUCT_NAME", "DurianORM")
AI_AGENT_NAME = os.environ.get("AI_AGENT_NAME", "MiracleAI")

# ── Tracing: which instance produced a trace ──────────────────────────────
# The same bridge code runs in several places (the prod ORM server, and dev
# laptops) that can all point at the SAME Langfuse project. TRACE_SOURCE labels
# which machine handled a conversation so its traces are told apart. Set it
# explicitly per machine in that machine's env / systemd unit —
#   TRACE_SOURCE=orm-server        (prod)
#   TRACE_SOURCE=siddharth-macbook (dev)
#   TRACE_SOURCE=aditya-macbook    (dev)
# — falling back to the OS hostname when unset. Surfaced as a `source:<value>`
# tag on every conversation trace (see tracing.py).
TRACE_SOURCE = (os.environ.get("TRACE_SOURCE") or socket.gethostname() or "unknown").strip()

# ── OpenAI (used for team classification) ─────────────────────────────────
OPENAI_API_KEY = _required("OPENAI_API_KEY")
OPENAI_MODEL   = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

# ── Document extraction (bills / receipts / order screenshots) ────────────
# Kill-switch for the attachment/bill extraction pipeline. Vision calls on
# images are the priciest LLM calls the bridge makes (~$0.002-0.01 each vs
# ~$0.0002 for a classification) — gated by attachment presence / a regex
# text filter, but if costs ever surprise you, flip this off and restart.
def _bool_early(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes")


DOC_EXTRACTION_ENABLED = _bool_early("DOC_EXTRACTION_ENABLED", "true")
# Must be a VISION-capable model (gpt-4o-mini / gpt-4o). Defaults to the
# shared OPENAI_MODEL, override independently if you ever split models.
DOC_EXTRACTION_MODEL = os.environ.get("DOC_EXTRACTION_MODEL", OPENAI_MODEL)
# Photos of bills need a stronger reader: gpt-4o-mini misread or invented the
# invoice number even on a clear photo (ISS-930).
DOC_EXTRACTION_IMAGE_MODEL = os.environ.get("DOC_EXTRACTION_IMAGE_MODEL", "gpt-5.6-luna")

# ── Team routing (Chatwoot team IDs) ──────────────────────────────────────
# Find IDs with: curl -H "api_access_token: $TOKEN" http://localhost:3000/api/v1/accounts/1/teams
TEAM_IDS = {
    "legal":     int(_required("TEAM_ID_LEGAL")),
    "marketing": int(_required("TEAM_ID_MARKETING")),
    "hr":        int(_required("TEAM_ID_HR")),
    "support":   int(_required("TEAM_ID_SUPPORT")),
}


# ── Google Reviews (OPTIONAL) ──────────────────────────────────────────────
# All optional so the service still boots before GBP API access is granted.
# Set GOOGLE_REVIEWS_ENABLED=true once you have credentials + the inbox.
def _bool(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes")


GOOGLE_REVIEWS_ENABLED = _bool("GOOGLE_REVIEWS_ENABLED")
GOOGLE_CLIENT_ID       = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET   = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REFRESH_TOKEN   = os.environ.get("GOOGLE_REFRESH_TOKEN", "")
GOOGLE_TOKEN_URL       = os.environ.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
# Store cards use each store's own Google Business Profile Maps link
# (store_maps.py), refreshed daily from the GBP accounts above. Kill switch.
STORE_MAPS_FROM_GBP    = _bool("STORE_MAPS_FROM_GBP", "true")
# Optional: pin a single GBP account id (e.g. "accounts/123"); blank = auto-discover all.
GBP_ACCOUNT_ID         = os.environ.get("GBP_ACCOUNT_ID", "")

# Chatwoot API-channel inbox that holds reviews (create it once — see setup guide).
REVIEWS_INBOX_ID       = int(os.environ.get("REVIEWS_INBOX_ID", "0") or 0)
# Email inbox (e.g. hello@durian.in) used to SEND review-escalation emails.
# The reviews inbox is an API channel and cannot send email itself, so the
# "Escalate to team" button routes the email through this email inbox. Set to
# its numeric id; 0 disables the escalate endpoint.
REVIEW_ESCALATION_INBOX_ID = int(os.environ.get("REVIEW_ESCALATION_INBOX_ID", "0") or 0)
# The escalation thread's contact — the address the team's replies on it go to
# (ISS-613: the old placeholder review-escalations@durian.in bounced).
REVIEW_ESCALATION_CONTACT_EMAIL = (os.environ.get(
    "REVIEW_ESCALATION_CONTACT_EMAIL", "escalation@durian.in") or "").strip().lower()
# Team to route handed-off (negative) reviews to. Defaults to the support team.
REVIEWS_TEAM_ID        = int(os.environ.get("REVIEWS_TEAM_ID", "0") or 0) or TEAM_IDS.get("support", 0)

# ── Partnership / pitch forwarding from social (OPTIONAL, dark-launched) ────
# When a social (IG/FB) DM is a marketing/advertising or collaboration/
# sponsorship/media pitch, the agent forwards it to the routing category's team
# — an email (through PARTNERSHIP_FORWARD_INBOX_ID, e.g. hello@durian.in) with
# the Chatwoot conversation link + the full transcript as a PDF, and the
# conversation is assigned to that category's Chatwoot team. Dark-launched.
PARTNERSHIP_FORWARD_ENABLED  = _bool("PARTNERSHIP_FORWARD_ENABLED", "false")
# Job seekers on IG/FB/WhatsApp: once the agent has their details, email them to
# the career_job_enquiry category's forward_to / cc (HR) the same way. Kill switch.
JOB_HR_FORWARD_ENABLED       = _bool("JOB_HR_FORWARD_ENABLED", "true")
# Complaints / service & repair requests the agent hands over on WhatsApp, IG/FB
# DMs and the website: also email the `complaint` routing category's forward_to
# (customer support) with the link + transcript PDF (ISS-391, conv 11680). Kill
# switch; a new complaint in the same chat re-forwards after this many days.
COMPLAINT_SUPPORT_FORWARD_ENABLED = _bool("COMPLAINT_SUPPORT_FORWARD_ENABLED", "true")
COMPLAINT_REFORWARD_DAYS = int(os.environ.get("COMPLAINT_REFORWARD_DAYS", "7") or 7)
# A customer chasing the showroom (a follow-up call, an update on a product or a
# store visit) while their Zoho deal is still Qualified — the store hasn't
# contacted them — is NOT a complaint (ISS-958, conv 22518): no Desk ticket, no
# customer-support email. The query is emailed to the deal owner's store team,
# at most once a day per chat. Kill switch. SHOWROOM_FOLLOWUP_CC: optional extra
# recipient, nobody by default (Durian, 23 Dec 2026 — ISS-1020: Sujitha removed).
SHOWROOM_FOLLOWUP_ENABLED = _bool("SHOWROOM_FOLLOWUP_ENABLED", "true")
SHOWROOM_FOLLOWUP_CC = os.environ.get("SHOWROOM_FOLLOWUP_CC", "").strip()
# Put on the customer's own chat when they are waiting for a call (ISS-1020), so
# the ORM team can call them. A person removes it after the call; until then the
# chat is never auto-resolved.
FOLLOWUP_CALL_LABEL = "follow-up-call"
# Put on a chat where the customer could not use the website (ISS-1116). It is
# answered as an enquiry; the label lets the team see when many report it.
WEBSITE_ISSUE_LABEL = "website-issue"
# The email-channel inbox used to SEND the forward (a social inbox can't email).
# Defaults to the review-escalation inbox (both are hello@durian.in).
PARTNERSHIP_FORWARD_INBOX_ID = int(os.environ.get("PARTNERSHIP_FORWARD_INBOX_ID", "0") or 0) \
    or REVIEW_ESCALATION_INBOX_ID

REVIEWS_POLL_INTERVAL_SECONDS = int(os.environ.get("REVIEWS_POLL_INTERVAL_SECONDS", "300"))
REVIEWS_AUTO_REPLY            = _bool("REVIEWS_AUTO_REPLY", "true")
REVIEWS_AUTO_REPLY_MIN_STARS  = int(os.environ.get("REVIEWS_AUTO_REPLY_MIN_STARS", "1"))
# Zero-touch review policy: reviews of ALL ratings (>= MIN_STARS, now 1) auto-
# reply with their rating-appropriate template and resolve, UNLESS the template
# call flags the content needs_human — really bad content (legal/suing, fraud,
# abuse/defamation, safety hazard) — which is held as a card in the reviews
# inbox for a person. The needs_human judgment rides on the single template-pick
# call (no separate classifier), so there is no extra AI cost per review.
# Cap on how many NEW reviews one sweep will ingest. Mainly protects the
# Chatwoot inbox from a flood on the very first sweep after enabling the
# poller (years of historical reviews × dozens of locations). Subsequent
# sweeps catch the rest, paced by REVIEWS_POLL_INTERVAL_SECONDS. Set to 0
# to disable the cap entirely.
REVIEWS_MAX_PER_SWEEP         = max(0, int(os.environ.get("REVIEWS_MAX_PER_SWEEP", "20")))


# ── Website (durian.in) product reviews ────────────────────────────────────
# Ingests durian.in on-site product reviews into a DEDICATED Chatwoot inbox and
# posts agent replies back via the client's review-reply API. Independent of the
# Google Reviews poller above. Dark-launched — set WEBSITE_REVIEWS_ENABLED=true
# once the token + inbox exist.
WEBSITE_REVIEWS_ENABLED        = _bool("WEBSITE_REVIEWS_ENABLED")
WEBSITE_REVIEWS_API_BASE_URL   = os.environ.get("WEBSITE_REVIEWS_API_BASE_URL", "https://www.durian.in/backend").rstrip("/")
WEBSITE_REVIEWS_API_TOKEN      = os.environ.get("WEBSITE_REVIEWS_API_TOKEN", "")
# Chatwoot API-channel inbox that holds website reviews (create it once).
WEBSITE_REVIEWS_INBOX_ID       = int(os.environ.get("WEBSITE_REVIEWS_INBOX_ID", "0") or 0)
WEBSITE_REVIEWS_POLL_INTERVAL_SECONDS = int(os.environ.get("WEBSITE_REVIEWS_POLL_INTERVAL_SECONDS", "300"))
# Cap ingested-per-sweep so the first run doesn't flood the inbox with the whole
# historical backlog (the GET returns every review). 0 disables the cap.
WEBSITE_REVIEWS_MAX_PER_SWEEP  = max(0, int(os.environ.get("WEBSITE_REVIEWS_MAX_PER_SWEEP", "20")))
# The GET returns the ENTIRE review history (~23k, no since/pagination). Set
# this to an ISO date (e.g. 2026-09-18) to ingest only reviews created on/after
# it — reviews older than this are recorded as seen and skipped, so the inbox
# isn't flooded with years of backlog. Empty = ingest all (not recommended).
WEBSITE_REVIEWS_SINCE          = os.environ.get("WEBSITE_REVIEWS_SINCE", "").strip()
# Auto-reply to website reviews with the client's two approved templates
# (positive / negative), chosen by MESSAGE INTENT (LLM sentiment) and falling
# back to the star rating only for rating-only reviews. Dark-launched — reviews
# stay human-only until this is true.
WEBSITE_REVIEWS_AUTO_REPLY     = _bool("WEBSITE_REVIEWS_AUTO_REPLY")
# For a rating-only review (no text to classify), this star rating and above
# gets the positive template; below it gets the negative one.
WEBSITE_REVIEWS_POSITIVE_MIN_STARS = int(os.environ.get("WEBSITE_REVIEWS_POSITIVE_MIN_STARS", "4"))


# ── Product catalog (Settings → Product Catalog) ────────────────────────────
# A linked Google Sheet is re-read once a day at this IST time (when its
# auto-sync switch is on in the UI — no env flag needed to enable it).
CATALOG_SYNC_HOUR   = int(os.environ.get("CATALOG_SYNC_HOUR", "6"))
CATALOG_SYNC_MINUTE = int(os.environ.get("CATALOG_SYNC_MINUTE", "30"))
# The agent quotes a price-list (showroom) price for a named product that isn't
# on durian.in only while the list was published in the UI within this many
# days; older or built-in → "the team will confirm the price" instead.
CATALOG_QUOTE_MAX_AGE_DAYS = int(os.environ.get("CATALOG_QUOTE_MAX_AGE_DAYS", "45"))

# ── CRM stage → WhatsApp template automation (crm_automation.py) ─────────────
# Zoho's Workflow webhook calls the public /webhooks/crm_stage (Chatwoot), which
# forwards here; this secret must be in that webhook URL (?key=…). Empty = the
# webhook is refused. Rules themselves live in Settings → CRM WhatsApp Automation.
CRM_AUTOMATION_WEBHOOK_SECRET = os.environ.get("CRM_AUTOMATION_WEBHOOK_SECRET", "")
CRM_AUTOMATION_POLL_SECONDS = int(os.environ.get("CRM_AUTOMATION_POLL_SECONDS", "60"))
# How often ORM looks in Zoho for newly created Deals / Leads (the "a new deal /
# lead is created" rules, e.g. "your enquiry is registered"). Only while such a
# rule is switched on.
CRM_NEW_RECORD_POLL_SECONDS = int(os.environ.get("CRM_NEW_RECORD_POLL_SECONDS", "120"))

# ── Deal stage sync ─────────────────────────────────────────────────────────
# Once-a-day sweep that reads each open ORM deal's CURRENT Zoho Stage and writes
# it onto its Chatwoot conversation (custom attribute crm_deal_stage), so the
# stage is visible in the ORM and the daily report. Read-only in Zoho. Dark by
# default — set DEAL_STAGE_SYNC_ENABLED=true to start it.
DEAL_STAGE_SYNC_ENABLED = _bool("DEAL_STAGE_SYNC_ENABLED")
# Local (Asia/Kolkata) time to run the sweep — before the 9 AM daily report.
DEAL_STAGE_SYNC_HOUR    = int(os.environ.get("DEAL_STAGE_SYNC_HOUR", "8"))
DEAL_STAGE_SYNC_MINUTE  = int(os.environ.get("DEAL_STAGE_SYNC_MINUTE", "30"))
# Skip conversations quiet longer than this (their deals are likely done). 0 = no cap.
DEAL_STAGE_SYNC_MAX_AGE_DAYS = int(os.environ.get("DEAL_STAGE_SYNC_MAX_AGE_DAYS", "90"))
# Politeness pause between per-deal Zoho reads during the sweep.
DEAL_STAGE_SYNC_PAUSE_SECONDS = float(os.environ.get("DEAL_STAGE_SYNC_PAUSE_SECONDS", "0.3"))
# Stored stages treated as terminal — once a deal reaches one, stop re-syncing it.
ZOHO_CRM_DEAL_CLOSED_STAGES = {s.strip() for s in os.environ.get(
    "ZOHO_CRM_DEAL_CLOSED_STAGES", "Closed Won,Closed Lost").split(",") if s.strip()}


# ── Spam-classifier safeguards ────────────────────────────────────────────
# Defaults are conservative — the system biases toward NEVER losing a real
# customer (false-positives cost more than false-negatives).

def _csv(name: str, default: str = "") -> set[str]:
    raw = os.environ.get(name, default).strip()
    if not raw:
        return set()
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


# Inbox NAMES (lowercase, comma-separated) that bypass the classifier
# entirely. Sensitive inboxes where a mis-classification would cost real
# money (legal, complaints, escalations, abuse reports).
NEVER_SPAM_INBOXES = _csv(
    "NEVER_SPAM_INBOXES",
    "legal-notices,complaints,abuse-reports,escalations",
)

# Inbox NAMES or NUMERIC IDS (comma-separated) the bridge leaves completely
# ALONE: no classification card, customer ack, auto-forward or Zoho ticket —
# mail still lands in Chatwoot for agents to read, but zero automation runs.
# Use to connect a new email inbox for OBSERVATION (e.g. to study its mail
# before defining categories) without starting hello@-style handling. Set by
# name (matched case-insensitively against the Chatwoot inbox name) so it can be
# in place BEFORE the inbox is connected; numeric entries match the inbox id.
SILENT_EMAIL_INBOXES = _csv("SILENT_EMAIL_INBOXES")

# info@durian.in routing (info_routing.py + info_routing_rules.yaml): the general
# mailbox gets its OWN categories and owners — an email is forwarded to its
# category's owner when one is set, otherwise labelled and left in the inbox.
# Runs INSTEAD of the hello@ pipeline and AHEAD of SILENT_EMAIL_INBOXES, so with
# INFO_ROUTING_ENABLED off the inbox stays observation-only exactly as before.
# INFO_ROUTING_DRY_RUN=true (the default) is a trial run: the private note says
# "would forward to …" and nothing is emailed.
INFO_ROUTING_ENABLED = _bool("INFO_ROUTING_ENABLED", "false")
INFO_ROUTING_INBOXES = _csv("INFO_ROUTING_INBOXES", "Durian Info")   # names or ids
INFO_ROUTING_DRY_RUN = _bool("INFO_ROUTING_DRY_RUN", "true")
# The AI forwards on its own only at/above this confidence; below it the email
# is left in the inbox with a "not sure" note.
INFO_ROUTING_AUTO_CONFIDENCE = float(os.environ.get("INFO_ROUTING_AUTO_CONFIDENCE", "0.60"))
# A later email from the outside sender in a thread we forwarded goes to the
# same owners (internal senders and bounces never do), at most N per thread/24h.
INFO_ROUTING_FOLLOWUPS_ENABLED = _bool("INFO_ROUTING_FOLLOWUPS_ENABLED", "true")
INFO_ROUTING_FOLLOWUP_MAX_PER_DAY = int(os.environ.get("INFO_ROUTING_FOLLOWUP_MAX_PER_DAY", "3"))


# Minimum classifier confidence (1-10) required to AUTO-SNOOZE a spam
# conversation. Below this, the message gets the "spam" label but stays in
# the open queue so an agent can verify. Default 8 = high bar.
SPAM_CONFIDENCE_THRESHOLD = int(os.environ.get("SPAM_CONFIDENCE_THRESHOLD", "8"))

# Prior NON-spam conversations a sender needs for the LOW-confidence-spam
# tiebreaker to downgrade their message to 'promotional' instead of
# leaving it labeled spam. NOT a bypass — high-confidence spam from a
# known sender still gets snoozed (compromised-account scenario).
WHITELIST_MIN_PRIOR_CONVERSATIONS = int(
    os.environ.get("WHITELIST_MIN_PRIOR_CONVERSATIONS", "1")
)

# Existing conversation ID to drop the spam-review digest into. Leave 0 to
# disable digest delivery (you can still hit /spam-digest manually).
SPAM_DIGEST_INBOX_ID = int(os.environ.get("SPAM_DIGEST_INBOX_ID", "0") or 0)

# Shared secret protecting the /spam-digest endpoint. The webhook route is
# already HMAC-verified via CHATWOOT_WEBHOOK_SECRET; this is a SEPARATE
# token for ops/cron endpoints we expose, since whoever schedules the
# digest doesn't have the webhook signing payload to sign with.
# When unset, /spam-digest refuses to run (fail-closed) rather than being
# silently open as it was pre-review.
BRIDGE_OPS_TOKEN = os.environ.get("BRIDGE_OPS_TOKEN", "")


# ── Priority-based SLA / auto-escalation ──────────────────────────────────
# When an agent flags a conversation 'urgent' or 'high', the bridge listens
# on Chatwoot's `conversation_updated` webhook and creates a Zoho Desk
# ticket with a dueDate computed from PRIORITY_SLA_HOURS.

def _parse_sla_map(raw: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        k, _, v = pair.partition(":")
        try:
            out[k.strip().lower()] = int(v.strip())
        except (TypeError, ValueError):
            continue
    return out


_DEFAULT_SLA = {"urgent": 1, "high": 4, "medium": 12, "low": 24}
PRIORITY_SLA_HOURS = {**_DEFAULT_SLA, **_parse_sla_map(os.environ.get("PRIORITY_SLA_HOURS", ""))}

# Priority levels that auto-escalate to Zoho. SINGLE source of truth — used
# by both the conversation_updated handler and the message_created Option-D
# decision (pre-review there were two separate sets, HIGH_PRIORITY_LEVELS
# and PRIORITY_ESCALATION_LEVELS, that could drift apart silently).
PRIORITY_ESCALATION_LEVELS = _csv("PRIORITY_ESCALATION_LEVELS", "urgent,high")

# How long (minutes) to suppress duplicate priority-escalation tickets for
# the same conversation. Two roles:
#
#  1. INFINITE-LOOP GUARD (mandatory): when the bridge creates a Zoho ticket
#     it writes custom_attributes back to the conversation, which fires
#     ANOTHER conversation_updated webhook within milliseconds. Without this
#     cooldown the handler would create a fresh ticket on every loop
#     iteration — the bug fixed in PR #8.
#
#  2. DEDUP WINDOW (intended): if an agent bumps priority high → urgent
#     within the window, don't fire a second ticket — the original one is
#     still actively being worked. Outside the window (e.g. conversation
#     resolved months ago, now re-opened + flagged urgent), a fresh ticket
#     IS what we want.
#
# Default 60 minutes — generous enough to handle role 1 reliably and tight
# enough that genuine re-escalations weeks/months later land a new ticket.
# Setting this below ~1 minute risks re-enabling the loop (Chatwoot can
# retry webhooks for up to that long); guard against it with max(1, ...).
PRIORITY_ESCALATION_COOLDOWN_MINUTES = max(
    1, int(os.environ.get("PRIORITY_ESCALATION_COOLDOWN_MINUTES", "60"))
)

# ── Human-in-the-loop Zoho ticket approval ─────────────────────────────────
# When true (DEFAULT), the bridge NEVER auto-creates a Zoho ticket. Every
# escalation path (categorizer complaint/legal, priority bump, manual handoff,
# Option-D signal) instead pauses and asks an agent to Approve / Attach-to-
# existing / Reject via the Pending Ticket Decision panel in the sidebar.
# Set ZOHO_TICKET_REQUIRE_APPROVAL=false to restore fully-automatic ticket
# creation (e.g. once out of the prod-test phase).
ZOHO_TICKET_REQUIRE_APPROVAL = _bool("ZOHO_TICKET_REQUIRE_APPROVAL", "true")

# The generic email-handoff "Zoho ticket decision" card (manual_handoff) used to
# fire on EVERY email reopen/handoff — noise on deal / product / general emails
# that resolve without a Desk ticket. Now it surfaces ONLY when the email's
# category is one of these support/ticket-worthy ones. Complaints still get their
# ticket via their own complaint-escalation path; this just stops the card on
# everything else. Comma-separated category keys; blank disables the card entirely.
TICKET_DECISION_CATEGORIES = {
    c.strip().lower() for c in
    os.environ.get("TICKET_DECISION_CATEGORIES", "complaint,legal_complaint").split(",")
    if c.strip()
}

# ── Product-complaint auto-ticket ──────────────────────────────────────────
# When a `complaint` email is classified, auto-create a Zoho Desk ticket
# assigned to the client's customersupport agent, in ADDITION to the existing
# email forward + customer ack. Fully automatic — bypasses
# ZOHO_TICKET_REQUIRE_APPROVAL for this one category only.
#
# COMPLAINT_TICKET_OWNER_DESK_ID: Desk AGENT id the ticket is assigned to
# (the customersupport agent the client provided). Empty → ticket is created
# unassigned in the global department. This is a Desk agent id, NOT a CRM id.
# The agent must belong to ZOHO_DEPARTMENT_ID or Zoho ignores the assignment.
COMPLAINT_AUTO_TICKET_ENABLED     = _bool("COMPLAINT_AUTO_TICKET_ENABLED", "false")
COMPLAINT_TICKET_OWNER_DESK_ID    = os.environ.get("COMPLAINT_TICKET_OWNER_DESK_ID", "").strip()
# The same automatic ticket for complaints / service requests the AI agent hands
# over on WhatsApp, Instagram / Facebook DMs and the website (conv 12622). Needs
# COMPLAINT_AUTO_TICKET_ENABLED too; this switch turns off just the chat side.
SOCIAL_COMPLAINT_TICKET_ENABLED   = _bool("SOCIAL_COMPLAINT_TICKET_ENABLED", "true")

# ── BMS order lookup (existing_order_enquiry flow) ─────────────────────────
# When enabled, existing-order enquiries get an automatic BMS lookup: order id
# from the email → get-orders-by-order-id; else phone → get-orders-by-customer;
# else a drafted "please share your order no. / phone" ask. Everything lands
# as PRIVATE notes / drafts for the agent — nothing is auto-sent to the
# customer (testing phase; also, BMS returns orders for whatever phone you
# query, so a human must verify before anything customer-facing goes out).
#
# BMS_API_TOKEN is the FULL Authorization header value, passed verbatim
# (DRF TokenAuthentication — the value already carries its scheme prefix).
ORDER_LOOKUP_ENABLED   = _bool("ORDER_LOOKUP_ENABLED", "false")
BMS_API_BASE_URL       = os.environ.get("BMS_API_BASE_URL", "").strip()
BMS_API_TOKEN          = os.environ.get("BMS_API_TOKEN", "").strip()

# EMI (Snapmint) — auto-answer "can I get EMI on this?" on social. Product-wise
# EMI plans via the Snapmint calculation API (prices in rupees). Dark-launched.
EMI_ENABLED            = _bool("EMI_ENABLED", "false")
SNAPMINT_BASE_URL      = os.environ.get("SNAPMINT_BASE_URL", "https://emis.snapmint.com").strip()
# Durian's Snapmint merchant id — verified live 2026-08-04 (open GET, no auth):
# merchant_id=12 returns valid EMI for real Durian SKUs (MEAGAN/1, RIHANNA/A/2, …).
# Override via env only if Snapmint reissues it.
SNAPMINT_MERCHANT_ID   = os.environ.get("SNAPMINT_MERCHANT_ID", "12").strip()
SNAPMINT_SUBVENTION    = _bool("SNAPMINT_SUBVENTION", "false")
# Fallback SKU for a price-only EMI enquiry (customer gives a price but names no
# product). Snapmint requires a skuid; leave empty to instead ask for the product.
SNAPMINT_DEFAULT_SKUID = os.environ.get("SNAPMINT_DEFAULT_SKUID", "").strip()
# How many times the bridge drafts a "please share your details" ask before
# giving up and leaving the conversation to the agent entirely.
ORDER_LOOKUP_MAX_ASKS  = int(os.environ.get("ORDER_LOOKUP_MAX_ASKS", "2"))
# When true, the "please share your order number + phone" ASK email is sent
# to the customer AUTOMATICALLY (it carries no order data, so it's safe). The
# order DETAILS reply is ALWAYS an agent review-send card regardless of this
# flag — order PII (name, phone, address) must never auto-email. False (test
# mode) makes the ask an agent card too, so nothing goes out without a click.
ORDER_LOOKUP_AUTO_SEND = _bool("ORDER_LOOKUP_AUTO_SEND", "false")

# ── Deal-details gate (bulk order / FHC / door) ────────────────────────────
# Client rule: before a CRM deal can be created for these sales categories the
# customer must have provided BOTH a phone AND a city. When enabled, the bridge
# checks each enquiry for both; if either is missing it AI-drafts and auto-sends
# a single "to register your enquiry we need your phone + city + requirements"
# email (which REPLACES the generic acknowledgment) and waits for the reply.
# The "Create Deal" button/endpoint stays blocked until both are captured.
DEAL_DETAILS_GATE_ENABLED = _bool("DEAL_DETAILS_GATE_ENABLED", "false")
DEAL_DETAILS_MAX_ASKS     = int(os.environ.get("DEAL_DETAILS_MAX_ASKS", "5"))

# EMAIL channel only: the client validated the deal flow, so once an enquiry is
# fully qualified (deal-details gate captured phone + city, or the retail gate
# settled a showroom owner) the bridge creates the CRM deal automatically —
# no agent Create-Deal click. Instagram / Facebook / other channels keep the
# manual button. Any case needing a human (buyer-type unclear, unresolvable
# location, an existing-deal warning) falls back to the manual flow untouched.
# Kill switch: set AUTO_DEAL_EMAIL_ENABLED=false to revert to fully manual.
AUTO_DEAL_EMAIL_ENABLED = _bool("AUTO_DEAL_EMAIL_ENABLED", "true")

# Retail showroom enquiries: add the chosen showroom's address (Google Map link)
# to the customer acknowledgement — folded into the existing retail confirm /
# social-agent reply, or sent once by the manual Create-Deal button (which has
# no ack of its own). WhatsApp FHC adds its studio map to its own ack. Only when
# a single store's map resolves; never for doors / bulk / govt / central owners.
# Kill switch: DEAL_ACK_STORE_LINE_ENABLED=false.
DEAL_ACK_STORE_LINE_ENABLED = _bool("DEAL_ACK_STORE_LINE_ENABLED", "true")

# ── Retail routing gate ────────────────────────────────────────────────────
# Retail furniture product enquiries (a few pieces, NOT bulk) route by
# city -> showroom -> CRM owner (retail_showrooms.yaml). The gate asks the
# customer's city, lists that city's showrooms, and on their pick captures the
# showroom owner for the agent's Create Deal. City not in the directory ->
# customer support.
RETAIL_ROUTING_ENABLED = _bool("RETAIL_ROUTING_ENABLED", "false")
RETAIL_SUPPORT_EMAIL = os.environ.get("RETAIL_SUPPORT_EMAIL", "customersupport@durian.in")
# Durian's toll-free customer care number (the client's approved templates use
# it). The agent gives it whenever a customer asks for a customer care /
# helpline / toll-free number (ISS-425, conv 13266).
CUSTOMER_CARE_NUMBER = os.environ.get("CUSTOMER_CARE_NUMBER", "1800 209 3242").strip()
# When the toll-free line is answered — given with the number every time
# (ISS-610). Empty = the number is given without timings.
CUSTOMER_CARE_HOURS = os.environ.get("CUSTOMER_CARE_HOURS", "10:15 AM to 6:30 PM").strip()

# Social store-address enquiries: on IG/FB DMs, a "do you have a store near
# <city/pincode>?" gets the nearest store's address template (pincode_resolver +
# social_store_templates) auto-sent, instead of the generic drafter reply.
# Dark-launched: off until the data + flow are verified in prod.
SOCIAL_STORE_TEMPLATES_ENABLED = _bool("SOCIAL_STORE_TEMPLATES_ENABLED", "false")

# Social retail purchase → deal: on IG/FB DMs a buying intent ("I want to buy a
# sofa") runs the same retail gate the email flow uses (ask city → showroom →
# phone → capture CRM owner for the agent's Create Deal), in-thread. Independent
# of the email gate's RETAIL_ROUTING_ENABLED so social can be enabled separately.
SOCIAL_RETAIL_DEAL_ENABLED = _bool("SOCIAL_RETAIL_DEAL_ENABLED", "false")

# Comment product-reply: on an IG/FB *comment* on a product post, identify the
# product from the POST CAPTION (Chatwoot stores it on
# additional_attributes.caption) and post a brand-safe public reply that names
# the product and invites the customer to DM — where the enquiry flow captures
# their contact + location. Public-safe: never posts price or stock. Dark-launched.
COMMENT_PRODUCT_REPLY_ENABLED = _bool("COMMENT_PRODUCT_REPLY_ENABLED", "false")

# ── Social auto-send (Instagram / Facebook DM + comment) ───────────────────
# The drafter (review_reply.draft) rates 0-100 how sure it is that the chosen
# Durian template is the right, safe reply for a social message. At/above this
# threshold the reply is SENT to the customer automatically; below it — or
# anything the drafter flags as handoff (abuse / legal / spam / serious
# complaint) — is posted as a review card for an agent instead. On by default;
# set SOCIAL_AUTO_SEND_ENABLED=false to revert to review-card-only, or raise the
# confidence bar to auto-send less.
SOCIAL_AUTO_SEND_ENABLED = _bool("SOCIAL_AUTO_SEND_ENABLED", "true")
SOCIAL_AUTO_SEND_MIN_CONFIDENCE = int(os.environ.get("SOCIAL_AUTO_SEND_MIN_CONFIDENCE", "80"))

# Message-burst debounce: customers on IG/FB DM fire several short messages in a
# row ("Hi" / "I am X" / "builder from Y"). Without a settle window each one is a
# separate agent turn → a separate reply, which feels like spam. When an incoming
# DM arrives the agent waits this many seconds for the burst to finish, then runs
# ONE turn on the latest message (it reads the whole transcript, so one reply
# covers them all). A newer message during the window restarts the timer. Set to
# 0 to disable (revert to a reply per message, no redeploy needed).
SOCIAL_DEBOUNCE_SECONDS = float(os.environ.get("SOCIAL_DEBOUNCE_SECONDS", "6"))
# After we asked for their contact number / city and only part of it has come,
# the quiet window stretches to this many seconds so the rest — usually typed
# as separate messages — is answered in one reply (ISS-883). <= the window
# above turns it off.
SOCIAL_DETAILS_WAIT_SECONDS = float(os.environ.get("SOCIAL_DETAILS_WAIT_SECONDS", "15"))
# Understand-then-decide gate: before the agent replies, one quick call reads
# the customer's new message(s) in any language (Hindi, Hinglish, Devanagari),
# writes its English meaning for the agent, and leaves out-of-scope messages
# (vendor offers, spam/scams, pure abuse, political/religious remarks, unrelated
# chat, mid-chat bare greetings) unanswered with a private note + resolve.
SOCIAL_SCOPE_GATE_ENABLED = _bool("SOCIAL_SCOPE_GATE_ENABLED", "false")
# The agent replies in the customer's language and script (English / Hinglish in
# English letters / Hindi in Devanagari) — client request ISS-413 (conv 13244:
# "3 pcs chahiye haridwar me" got an English reply). false → the earlier
# English-only voice (client decision 2026-08-13).
REPLY_IN_CUSTOMER_LANGUAGE = _bool("REPLY_IN_CUSTOMER_LANGUAGE", "true")
# A bare greeting is left unanswered as mid-chat small talk only when Durian's
# last reply is at most this many hours old; after a longer gap "Hi" opens a new
# conversation and gets a reply (conv 12547: a returning customer's "Hi" days
# later was silenced and the chat resolved, twice).
GREETING_SILENT_WINDOW_HOURS = float(os.environ.get("GREETING_SILENT_WINDOW_HOURS", "6") or 6)

# ── Agent mode (social_agent.py) — Instagram DMs + comments ────────────────
# Skills-based loop on gpt-5.6-luna (Responses API, low reasoning). Dark by
# default; first enablement is per test contact:
#   SOCIAL_AGENT_ENABLED=true
#   SOCIAL_AGENT_CONTACT_ALLOWLIST=1589,projectvaibhav   (ids/names; empty = all)
SOCIAL_AGENT_ENABLED = _bool("SOCIAL_AGENT_ENABLED", "false")
SOCIAL_AGENT_MODEL = os.environ.get("SOCIAL_AGENT_MODEL", "gpt-5.6-luna")
# Alternative OpenAI-compatible provider for the agent loop (e.g. Ollama
# cloud). Empty = OpenAI. The judge/legacy flows stay on OpenAI regardless.
SOCIAL_AGENT_BASE_URL = os.environ.get("SOCIAL_AGENT_BASE_URL", "")
SOCIAL_AGENT_API_KEY = os.environ.get("SOCIAL_AGENT_API_KEY", "") or OPENAI_API_KEY
SOCIAL_AGENT_REASONING = os.environ.get("SOCIAL_AGENT_REASONING", "low")
# Channels the LLM skills agent owns end-to-end. A channel listed here is
# `eligible()` → the agent handles its DMs and the legacy template-drafter +
# retail/deal/EMI gates stand down for it (handle_template_suggest returns
# ignored for any eligible channel, and the webhook dispatches the agent before
# those gates). Instagram + Facebook both run the agent; WhatsApp runs it only
# on the inboxes named in SOCIAL_AGENT_WHATSAPP_INBOXES.
SOCIAL_AGENT_CHANNELS = tuple(
    c.strip() for c in os.environ.get(
        "SOCIAL_AGENT_CHANNELS", "instagram,facebook").split(",")
    if c.strip())
SOCIAL_AGENT_CONTACT_ALLOWLIST = [
    s.strip() for s in os.environ.get("SOCIAL_AGENT_CONTACT_ALLOWLIST", "").split(",")
    if s.strip()]


def _inbox_vertical_map(name: str) -> dict:
    """Parse "25:fhc, Durian Furniture WA:furniture" → {"25":"fhc", ...}: the
    WhatsApp inboxes the LLM agent runs on, each with its vertical. Keyed by
    inbox id or lowercased name; a bare entry with no ":" defaults to furniture.
    Empty → the agent never runs on WhatsApp (every inbox keeps today's flow)."""
    out = {}
    for part in os.environ.get(name, "").split(","):
        part = part.strip()
        if not part:
            continue
        key, _, vert = part.partition(":")
        key = key.strip().lower()
        if key:
            out[key] = (vert.strip().lower() or "furniture")
    return out


# WhatsApp inboxes the agent owns, inbox→vertical. FHC WhatsApp first:
#   SOCIAL_AGENT_WHATSAPP_INBOXES=25:fhc
# Scopes the agent to just those inboxes and tells it the vertical (a WhatsApp
# inbox name isn't detected by _inbox_vertical). Empty = WhatsApp stays on its
# deterministic flows. SOCIAL_AGENT_ENABLED must also be on.
SOCIAL_AGENT_WHATSAPP_INBOXES = _inbox_vertical_map("SOCIAL_AGENT_WHATSAPP_INBOXES")
# Website chat (Chatwoot web-widget) inboxes the LLM agent runs on, each with its
# vertical — e.g. SOCIAL_AGENT_WEBSITE_INBOXES=32:furniture for the furniture
# pages of durian.in. Same "id:vertical" form. Empty → no website agent (other
# web-widget inboxes, like the Website FHC Bot, keep their own flow).
SOCIAL_AGENT_WEBSITE_INBOXES = _inbox_vertical_map("SOCIAL_AGENT_WEBSITE_INBOXES")
# Live durian.in product search (Unbxd — the storefront's own search
# service; see website_search.py). These are the site's PUBLIC client-side
# keys, visible in durian.in's frontend JS — env-overridable if rotated.
UNBXD_SEARCH_URL = os.environ.get("UNBXD_SEARCH_URL", "https://search.unbxd.io")
UNBXD_API_KEY = os.environ.get(
    "UNBXD_API_KEY", "43a7c1955241b3c05198d691468d896b")
UNBXD_SITE_KEY = os.environ.get(
    "UNBXD_SITE_KEY", "ss-unbxd-prod-Durian27261637909420")
# Conversation ownership follows the ASSIGNEE: assigned to any human agent →
# the agent stays out; assigned to one of these bot logins (or unassigned) →
# the agent handles every new message, manual human replies included. Names
# are compared case/punctuation-insensitively. The agent_mode_standdown
# conversation attribute remains a manual opt-out — code never stamps it.
SOCIAL_AGENT_DEBUG_PROFILE = _bool("SOCIAL_AGENT_DEBUG_PROFILE", "false")
SOCIAL_AGENT_BOT_AGENT_NAMES = tuple(
    s for s in (re.sub(r"[^a-z0-9]", "", n.lower()) for n in
                os.environ.get("SOCIAL_AGENT_BOT_AGENT_NAMES",
                               "DurianAI").split(","))
    if s)
SOCIAL_AGENT_MAX_STEPS = int(os.environ.get("SOCIAL_AGENT_MAX_STEPS", "6"))
SOCIAL_AGENT_CONVERGE_AFTER = int(os.environ.get("SOCIAL_AGENT_CONVERGE_AFTER", "5"))
# OPTIONAL loop-safety backstop: hard-hand off after this many customer messages
# in a conversation. 0 (the default) = OFF — the agent keeps engaging like a
# person for as long as the customer talks, and hands off only case-based
# (escalate_to_human when it genuinely can't help, or no-reply). It was counting
# the conversation's WHOLE history, so a long/reused thread or a returning
# customer who just said "Hi" was handed to a human on the first message — not
# what we want. Set a positive number to re-enable the blunt cap.
SOCIAL_AGENT_HANDOFF_AFTER = int(os.environ.get("SOCIAL_AGENT_HANDOFF_AFTER", "0"))
SOCIAL_AGENT_AUTO_DEAL = _bool("SOCIAL_AGENT_AUTO_DEAL", "true")
# What a customer tells the agent AFTER their deal exists (which product, a
# budget, a change) is posted onto that deal in Zoho as a note. Kill switch.
SOCIAL_AGENT_DEAL_NOTES = _bool("SOCIAL_AGENT_DEAL_NOTES", "true")
# Store-visit booking (book_store_visit skill): when a customer agrees to come
# in, the agent books an appointment at their nearest store/studio — creating a
# Zoho Meeting owned by that store, linked to the deal — across all verticals
# (the WhatsApp FHC bot had this FHC-only; this brings it to the LLM agent).
# Dark-launched OFF. Reuses FHC_SLOT_HOURS for the slot → hour mapping.
SOCIAL_AGENT_STORE_VISIT_ENABLED = _bool("SOCIAL_AGENT_STORE_VISIT_ENABLED", "false")
# Per-vertical client guidance (Settings → Agent Prompts) the social agent reads
# each turn. Advisory: injected below the hard rules, and the send-time guardrails
# still apply. Off by default until the client has reviewed what they wrote; the
# cap keeps the per-turn prompt size in check.
SOCIAL_AGENT_VERTICAL_PROMPTS_ENABLED = _bool("SOCIAL_AGENT_VERTICAL_PROMPTS_ENABLED", "false")
SOCIAL_AGENT_VERTICAL_PROMPT_MAX_CHARS = int(
    os.environ.get("SOCIAL_AGENT_VERTICAL_PROMPT_MAX_CHARS", "1500"))
SOCIAL_AGENT_HANDOFF_TEAM_ID = int(os.environ.get("SOCIAL_AGENT_HANDOFF_TEAM_ID", "0") or 0)
# Hand-over category → Chatwoot team NAME, overriding social_agent's defaults
# (complaint / order_status / legal / job / bulk / dealer; "complaint@fhc" for
# a per-vertical team). ";"-separated because team names contain "/" and ",":
#   SOCIAL_HANDOFF_TEAMS=job=career/job enquiry;complaint@doors=doors complaints
SOCIAL_HANDOFF_TEAMS = {
    k.strip().lower(): v.strip()
    for k, _, v in (part.partition("=") for part in
                    os.environ.get("SOCIAL_HANDOFF_TEAMS", "").split(";"))
    if k.strip() and v.strip()}

# ── Online orders (register_online_order skill, ISS-705) ──────────────────
# A chat customer who wants to buy ONLINE gets a deal owned by the Zoho
# "E-COMMERCE" user (Sushil Kanoujia's CRM login) — a showroom deal already made
# in the chat is moved to it — and the ORM conversation is assigned to the
# e-commerce person (Sushil Kanoujia), labelled online-order, no agent-needed.
ECOM_CRM_OWNER_ID = os.environ.get("ECOM_CRM_OWNER_ID", "3608871000223842094")
ECOM_CRM_OWNER_NAME = os.environ.get("ECOM_CRM_OWNER_NAME", "E-COMMERCE")
ECOM_CRM_OWNER_EMAIL = os.environ.get("ECOM_CRM_OWNER_EMAIL", "sushil.k@durian.in")
ECOM_ASSIGNEE_ID = int(os.environ.get("ECOM_ASSIGNEE_ID", "7") or 0)
ECOM_LABEL = os.environ.get("ECOM_LABEL", "online-order")

# ── Room visualizer (visualize_in_room skill) ──────────────────────────────
# Dark until GEMINI_API_KEY exists. Gated: enquiry registered first, then
# VISUALIZER_DAILY_CAP previews per customer per day (client-configurable);
# beyond the cap the customer is routed to the sales team for more mock-ups.
VISUALIZER_ENABLED = _bool("VISUALIZER_ENABLED", "false")
VISUALIZER_DAILY_CAP = int(os.environ.get("VISUALIZER_DAILY_CAP", "1"))
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_IMAGE_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image")
# Cheap vision model for room analysis (placement obviousness) and
# reference-image vetting — never generates pixels.
GEMINI_ANALYSIS_MODEL = os.environ.get("GEMINI_ANALYSIS_MODEL", "gemini-3.5-flash")
# Which model composes room previews: "gpt-image-2" (OpenAI key, active
# today) or "gemini" (GEMINI_IMAGE_MODEL / Nano Banana — needs the Google
# project billed). Trial both, then pick on quality.
VISUALIZER_ENGINE = os.environ.get("VISUALIZER_ENGINE", "gpt-image-2")
# Dark-launch scope for room previews: contact ids/names that may use (and
# be offered) the visualizer while agent mode itself is broadly live.
# Empty = every agent-mode contact.
VISUALIZER_CONTACT_ALLOWLIST = [
    s.strip() for s in
    os.environ.get("VISUALIZER_CONTACT_ALLOWLIST", "").split(",")
    if s.strip()]

# ── Product-photo vision (look_at_photo skill) ─────────────────────────────
# When a customer sends a photo/screenshot of a product (e.g. after we ask for
# one because they shared an unviewable reel), the agent can call look_at_photo
# to actually SEE it — a cheap Gemini vision pass returns the product category +
# a description the agent turns into a search_products query. SAFE by design:
# it describes at the CATEGORY level and never claims a specific SKU/price for
# the photographed item unless the image literally shows our branding. Fail
# safe: any vision error (no key, timeout, unparseable) → the skill tells the
# agent to hand off to a human, never to guess. Reuses GEMINI_API_KEY /
# GEMINI_ANALYSIS_MODEL (already live for the visualizer). Dark-launched OFF.
PRODUCT_VISION_ENABLED = _bool("PRODUCT_VISION_ENABLED", "false")
# When a customer's photo shows a product, compare it with Durian's own listings
# of that kind (live search images) so "this model" is recognised as e.g. Avery
# instead of answered with a "comparable" (conv 12162). One extra Gemini call
# per product photo; needs PRODUCT_VISION_ENABLED. Kill switch.
PHOTO_CATALOG_MATCH_ENABLED = _bool("PHOTO_CATALOG_MATCH_ENABLED", "true")
# Photo-only spam (festival / religious wishes, good-morning images, invitations,
# memes, chain forwards — ISS-390, conv 8072) is resolved with a private note
# instead of sitting open. Needs PRODUCT_VISION_ENABLED; on by default (client
# request), set false to only note it as before.
SPAM_PHOTO_RESOLVE_ENABLED = _bool("SPAM_PHOTO_RESOLVE_ENABLED", "true")

# ── WhatsApp FHC flow (whatsapp_fhc.py) ────────────────────────────────────
# Deterministic button-menu bot for the Full Home Customisation WhatsApp inbox:
# greet → [Product enquiry | Store address | Other help] → collect details →
# create the Home Studio deal (nearest of the 7 FHC studios) / send a store card
# / hand to a human. Dark-launched OFF; turn on once the deal owner-routing is
# verified against the CRM. Separate from the IG/FB LLM agent.
WHATSAPP_FHC_FLOW_ENABLED = _bool("WHATSAPP_FHC_FLOW_ENABLED", "false")

# Unified store/showroom locator (store_locator.py over data/store_registry.json,
# editable in Settings via config_store domain "stores"). THE toggle the client
# flips to switch the whole store-address experience onto the new vertical-scoped
# engine; off → the legacy per-channel resolvers run as before. Dark-launched.
STORE_LOCATOR_ENABLED = _bool("STORE_LOCATOR_ENABLED", "false")
# Store questions ("JP Nagar showroom contact?") answered in code with the store
# card before the AI runs (ISS-784, store_answer.py). Needs STORE_LOCATOR_ENABLED.
STORE_FAST_PATH_ENABLED = _bool("STORE_FAST_PATH_ENABLED", "true")
# …and a customer whose number we hold gets a CRM deal with that store (ISS-932).
STORE_ASK_DEAL_ENABLED = _bool("STORE_ASK_DEAL_ENABLED", "true")
# Per-vertical serviceable radius (km): within it we send that store; beyond it
# we tell the customer there's none nearby and capture the lead (never a far
# store). Doors/FHC are sparse, so wider. Client-tunable (env JSON, or live in
# the Settings override under "radius_km").
_STORE_RADIUS_DEFAULT = {"furniture": 60.0, "doors": 250.0, "fhc": 300.0}
try:
    _sr = _json.loads(os.environ.get("STORE_LOCATOR_RADIUS_KM", "") or "{}")
    STORE_LOCATOR_RADIUS_KM = {**_STORE_RADIUS_DEFAULT,
                               **{k: float(v) for k, v in (_sr or {}).items()}}
except Exception as _e:
    print(f"[config] STORE_LOCATOR_RADIUS_KM invalid ({_e}) — using defaults")
    STORE_LOCATOR_RADIUS_KM = dict(_STORE_RADIUS_DEFAULT)

# Meta click-to-WhatsApp (CTWA) ad-lead tracking. Chatwoot drops the ad referral
# metadata, so the only signal we have is the ad's prefilled opening message. A
# WhatsApp conversation whose first inbound message matches a known prefill is
# tagged with WHATSAPP_CAMPAIGN_LABEL + lead_source="whatsapp_campaign", which
# makes it trackable in Chatwoot's native Label report (Reports → Labels, CSV)
# and flows into the CRM deal. Prefills are lower-cased, whitespace-collapsed and
# matched as a prefix; override via env JSON array when a campaign uses another.
WHATSAPP_CAMPAIGN_TRACKING_ENABLED = _bool("WHATSAPP_CAMPAIGN_TRACKING_ENABLED", "true")
WHATSAPP_CAMPAIGN_LABEL = os.environ.get("WHATSAPP_CAMPAIGN_LABEL", "whatsapp-campaign")
# On a WhatsApp chat the CUSTOMER started (their text is the first message), so
# the team can tell real customer messages from the chats our CRM automations
# and campaigns opened (those carry auto-* labels). Durian, 24 Dec 2026.
CUSTOMER_MESSAGE_LABEL = "customer-message"
try:
    _wcp = _json.loads(os.environ.get("WHATSAPP_CAMPAIGN_PREFILLS", "") or "[]")
    WHATSAPP_CAMPAIGN_PREFILLS = [str(s).strip().lower() for s in _wcp
                                  if isinstance(_wcp, list) and str(s).strip()]
except Exception as _e:
    print(f"[config] WHATSAPP_CAMPAIGN_PREFILLS invalid JSON ({_e}) — using default")
    WHATSAPP_CAMPAIGN_PREFILLS = []
if not WHATSAPP_CAMPAIGN_PREFILLS:
    WHATSAPP_CAMPAIGN_PREFILLS = ["hello! can i get more information on this?"]
# Ad prefills that vary per city / creative ("Hi, saw your ad on Meta and want to
# know more about modular interiors in Delhi.") are matched by these regexes
# (searched anywhere in the opening message, case-insensitive) on top of the
# prefixes above. Env JSON array to override.
try:
    _wcr = _json.loads(os.environ.get("WHATSAPP_CAMPAIGN_PATTERNS", "") or "[]")
    WHATSAPP_CAMPAIGN_PATTERNS = [str(s) for s in _wcr
                                  if isinstance(_wcr, list) and str(s).strip()]
except Exception as _e:
    print(f"[config] WHATSAPP_CAMPAIGN_PATTERNS invalid JSON ({_e}) — using default")
    WHATSAPP_CAMPAIGN_PATTERNS = []
if not WHATSAPP_CAMPAIGN_PATTERNS:
    WHATSAPP_CAMPAIGN_PATTERNS = [r"\bsaw your ad\b"]
# Capture EVERY campaign lead on an agent-run FHC WhatsApp inbox as a CRM deal on
# its first message — before the customer replies again — owned by the studio of
# the city named in the ad prefill ("... in Delhi." → the Delhi studio).
# Dark-launched.
WHATSAPP_CAMPAIGN_AUTO_DEAL = _bool("WHATSAPP_CAMPAIGN_AUTO_DEAL", "false")
# Once that deal is created: send a short "registered, our team will call"
# confirmation (with the studio's card when the ad names a city) and resolve the
# chat, instead of letting the agent re-ask for details it holds (ISS-633).
WHATSAPP_CAMPAIGN_ACK_AND_RESOLVE = _bool("WHATSAPP_CAMPAIGN_ACK_AND_RESOLVE", "true")

# Post a one-time agent-only private note showing the Meta click-to-WhatsApp ad
# a lead came from (headline + embedded creative), so a human agent isn't left
# guessing why the customer's first line is "Hi! Can I get more information on
# this?". (Replies to OUR OWN campaigns are noted by Chatwoot's
# CampaignInboundActivityService — same env flag name, read there too, so set
# this on BOTH chatwoot and zoho-bridge to disable all campaign-context notes.)
WHATSAPP_CAMPAIGN_NOTE_ENABLED = _bool("WHATSAPP_CAMPAIGN_NOTE_ENABLED", "true")

# The same FHC flow on the Chatwoot website widget (FHC section of durian.in) —
# the widget renders the same interactive buttons, so it reuses whatsapp_fhc.
# Separate flag so website and WhatsApp roll out independently. Dark-launched.
WEBSITE_FHC_FLOW_ENABLED = _bool("WEBSITE_FHC_FLOW_ENABLED", "false")
# Zoho CRM owner (user id) for FHC enquiries that fall OUTSIDE the 7-studio
# network — the deal is created and assigned to Customer Support instead of
# being dropped. Empty → out-of-coverage stays a Chatwoot-only handoff (no
# CRM deal). Client's Customer Support user: 352472000003347003.
FHC_SUPPORT_OWNER_ID = os.environ.get("FHC_SUPPORT_OWNER_ID", "")
# Studio-visit booking in the FHC flow: after showing a studio, offer to book a
# visit → creates a Zoho Meeting (Events) hosted by the studio owner. Writes to
# the CRM, so dark-launched separately. Morning/Afternoon/Evening map to these
# 24h start hours (valid 30-min slots in the client's picker); each visit is 1h.
FHC_BOOKING_ENABLED = _bool("FHC_BOOKING_ENABLED", "false")
FHC_SLOT_HOURS = {"morning": 11, "afternoon": 14, "evening": 17}

# ── Offers on greeting ─────────────────────────────────────────────────────
# When a customer greets, share the client-managed top-priority offer (image +
# caption) right after the greeting. Offers are managed from the ORM Offers tab.
# Dark-launched OFF; set OFFERS_ENABLED=true once the client has added offers.
OFFERS_ENABLED = _bool("OFFERS_ENABLED", "false")
# The greeting reply and the offer are two separate messages; Chatwoot dispatches
# each to the channel as its own async job, so we pause briefly before the offer
# to keep the greeting first on the customer's screen. Tunable via env.
OFFER_GREETING_DELAY_SECONDS = float(os.environ.get("OFFER_GREETING_DELAY_SECONDS", "1.5"))

# ── Complaint-details gate ─────────────────────────────────────────────────
# Client rule: before a complaint is forwarded to support AND a Zoho ticket is
# created, the customer must have provided all three of order id + registered
# phone + reason. When enabled, the bridge checks each complaint; if any of the
# three is missing it auto-sends ONE empathetic AI-drafted ask (replacing the
# generic acknowledgment) and holds the forward + ticket until the reply. After
# COMPLAINT_DETAILS_MAX_ASKS the complaint is forwarded + ticketed ANYWAY (with
# whatever's present) so an upset customer's complaint is never lost. The ticket
# is populated with the captured order id / phone / reason.
COMPLAINT_DETAILS_GATE_ENABLED = _bool("COMPLAINT_DETAILS_GATE_ENABLED", "false")
COMPLAINT_DETAILS_MAX_ASKS     = int(os.environ.get("COMPLAINT_DETAILS_MAX_ASKS", "2"))

# ── Human-in-the-loop email categorisation ─────────────────────────────────
# The categoriser auto-acts (forward + label + team) ONLY when its confidence
# is at or above this bar. Below it, the email is NOT forwarded — instead a
# "Category decision" card is posted in the conversation showing the AI's best
# guess + alternatives, and an agent confirms the category before any action.
# 0.85 = 85%. Tune on the VM (e.g. CATEGORY_AUTO_CONFIDENCE=0.8) without a code
# change. Note: this is a HIGHER bar than the classifier's own
# `confidence_threshold` (0.6) which only decides fallback vs a real category.
CATEGORY_AUTO_CONFIDENCE = float(os.environ.get("CATEGORY_AUTO_CONFIDENCE", "0.85"))

# Auto-resolve a conversation once its email has been successfully forwarded
# to the internal team — auto-forwarded AND agent-confirmed sends alike. The
# open queue then means "still needs a human here" (clean reports). Customer
# replies auto-reopen the conversation in Chatwoot. Set to false to disable
# without a code change.
RESOLVE_AFTER_FORWARD = os.environ.get("RESOLVE_AFTER_FORWARD", "true").lower() == "true"

# Auto-resolve a conversation once an agent creates a CRM Deal from it — a
# created deal means the enquiry is qualified and handled, so it drops out of
# the open queue (e.g. bulk orders, which no longer forward, are closed by
# creating the deal). Customer replies auto-reopen. Set false to disable.
RESOLVE_AFTER_DEAL = os.environ.get("RESOLVE_AFTER_DEAL", "true").lower() == "true"

# Bulk orders are sub-classified into government vs private buyers and routed to
# different handlers. At/above this bar the sector is auto-routed; below it the
# email is flagged for an agent to confirm the sector before forwarding (so an
# ambiguous buyer never auto-routes to the wrong handler). Defaults to 0.9 to
# stay conservative — anything the LLM isn't very sure about (Trust, Society,
# Co-operative, ambiguous .ac.in, etc.) drops to the sector picker. The .gov.in
# / .nic.in domain shortcut stays at 0.99, so confirmed government emails still
# auto-route. Lower only if too much is being held for review in practice.
BULK_SECTOR_AUTO_CONFIDENCE = float(os.environ.get("BULK_SECTOR_AUTO_CONFIDENCE", "0.9"))

# Private bulk orders route by the customer's state/region to a region-specific
# handler. At/above this bar AND when the region is one we have a handler for,
# it auto-forwards; otherwise (region unclear, or a state with no configured
# handler) the conversation is left in-channel for an agent to decide — we
# never guess a region handler.
BULK_REGION_AUTO_CONFIDENCE = float(os.environ.get("BULK_REGION_AUTO_CONFIDENCE", "0.9"))

# How many subject-keyword anchors per category to feed the classifier prompt.
# The client's Email-Keywords sheet has up to ~160 per category; default 200
# effectively includes them ALL so the model weighs the full list when scoring
# confidence. Lower it (e.g. =40) to trim prompt size/cost if needed. Applied
# at startup — restart the bridge after changing.
CATEGORY_KEYWORDS_IN_PROMPT = int(os.environ.get("CATEGORY_KEYWORDS_IN_PROMPT", "200"))

# Shared secret guarding the /admin/routing-config API (the routing-config UI).
# The Chatwoot Rails proxy — which has already checked the user is an admin —
# sends it as the X-Routing-Admin-Secret header. Empty => the admin API is
# DISABLED (returns 503), so the endpoints are never open without a secret set.
ROUTING_ADMIN_SECRET = os.environ.get("ROUTING_ADMIN_SECRET", "")

# Domains that belong to Durian itself. Used to spot a colleague forwarding a
# customer's email into hello@durian.in — an address on one of these is staff,
# never the customer behind the forward. Comma-separated.
INTERNAL_EMAIL_DOMAINS = tuple(
    d.strip().lower().lstrip("@")
    for d in os.environ.get("INTERNAL_EMAIL_DOMAINS", "durian.in").split(",")
    if d.strip()
)

# Staff whose forwards get an email confirmation back ("logged, categorised as X,
# routed to the Y team"). Comma-separated exact addresses (lowercased), e.g.
# somesh@durian.in,shilpi@durian.in,saharsh@durian.in. EMPTY = feature off — any
# other forwarder just gets the normal handling with no confirmation. This is the
# allow-list that gates the whole feature, so no separate on/off flag is needed.
FORWARD_CONFIRM_SENDERS = _csv("FORWARD_CONFIRM_SENDERS")

# ── Zoho owner sync (owner_sync.py) ────────────────────────────────────────
# Daily re-read of Zoho's users (needs the ZohoCRM.users.READ scope). Runs at
# boot and then daily at this IST time — before the 9:15 owner-alert email.
OWNER_SYNC_HOUR   = int(os.environ.get("OWNER_SYNC_HOUR", "8"))
OWNER_SYNC_MINUTE = int(os.environ.get("OWNER_SYNC_MINUTE", "45"))

# ── Open stores from durian.in (website_stores.py) ─────────────────────────
# The website's own store locator decides which stores are open (ISS-889):
# a store it no longer lists is not shown to customers or used for deals; one
# it lists that we don't have is added. Settings → Stores still wins. A fetch
# that fails or looks wrong (fewer than MIN_COUNT, or under MIN_RATIO of the
# last good list) is not applied. Off → the built-in registry as before.
WEBSITE_STORES_SYNC_ENABLED = _bool("WEBSITE_STORES_SYNC_ENABLED", "true")
WEBSITE_STORES_URL = os.environ.get(
    "WEBSITE_STORES_URL", "https://www.durian.in/backend/api/front/v1/store-locator/")
WEBSITE_STORES_MIN_COUNT = int(os.environ.get("WEBSITE_STORES_MIN_COUNT", "40"))
WEBSITE_STORES_MIN_RATIO = float(os.environ.get("WEBSITE_STORES_MIN_RATIO", "0.8"))
WEBSITE_STORES_MATCH_KM = float(os.environ.get("WEBSITE_STORES_MATCH_KM", "0.5"))
WEBSITE_STORES_HOUR = int(os.environ.get("WEBSITE_STORES_HOUR", "8"))

# ── WhatsApp idle follow-up + auto-resolve (idle_followup.py) ──────────────
# Chats the AI owns whose customer went quiet: ONE chat-aware follow-up ~N hours
# after their last message (inside WhatsApp's 24h window, never at night), then
# resolved if still silent M hours after it. A reply reopens the chat.
IDLE_FOLLOWUP_ENABLED     = _bool("IDLE_FOLLOWUP_ENABLED", "false")
IDLE_FOLLOWUP_INBOXES     = [int(x) for x in os.environ.get(
    "IDLE_FOLLOWUP_INBOXES", "25,29").split(",") if x.strip().isdigit()]
IDLE_FOLLOWUP_AFTER_HOURS = float(os.environ.get("IDLE_FOLLOWUP_AFTER_HOURS", "20"))
IDLE_RESOLVE_AFTER_HOURS  = float(os.environ.get("IDLE_RESOLVE_AFTER_HOURS", "24"))
IDLE_SWEEP_MINUTES        = int(os.environ.get("IDLE_SWEEP_MINUTES", "15"))

# ── Store-locator link follow-up (store_link_followup.py) ──────────────────
# Customer asked where a store is, DurianAI asked something back (pincode /
# city / details) and they went quiet → after N minutes ONE message with the
# vertical's all-stores page. IG/FB DMs + WhatsApp only, once per conversation.
# A vertical missing from the links map (Doors today) gets nothing.
STORE_LINK_FOLLOWUP_ENABLED = _bool("STORE_LINK_FOLLOWUP_ENABLED", "false")
STORE_LINK_FOLLOWUP_MINUTES = int(os.environ.get("STORE_LINK_FOLLOWUP_MINUTES", "20"))
STORE_LINK_FOLLOWUP_LINKS   = os.environ.get(
    "STORE_LINK_FOLLOWUP_LINKS",
    "furniture:https://www.durian.in/stores,fhc:https://www.durian.in/stores")
