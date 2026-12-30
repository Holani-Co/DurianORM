# Chatwoot webhook receiver. Handlers (one per event type):
#
#   1. message_created (first incoming)         → spam pipeline + classify
#                                                 + team-route + Option-D
#                                                 Zoho escalation
#   2. conversation_status_changed (→ "open")   → manual bot handoff →
#                                                 Zoho ticket
#   3. conversation_updated                     → priority flagged high /
#                                                 urgent → Zoho ticket with
#                                                 SLA dueDate
#   4. message_created (outgoing on reviews)    → post agent reply back to
#                                                 Google Business Profile
#   5. message_updated (marked store reply)      → record Meta send success /
#                                                 surface delivery failure
#
# Each handler is self-contained; add more by writing a function and
# wiring it in the dispatcher at the bottom.

import asyncio
import base64
import binascii
import difflib
import hashlib
import hmac
import html
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
import yaml
from fastapi import FastAPI, Header, HTTPException, Query, Request
from langfuse import get_client

import bms
import item_codes
import config
import chatwoot
import classifier
import pincode_resolver
import social_store_templates
from customer_profile import msg_attrs
import product_catalog
import snapmint
import partnership_forward
import social_agent
import whatsapp_fhc
import retail_showrooms as retail
import document_extractor
import chat_invoice
import summarizer
import tracing
import zoho
import zoho_crm
import google_reviews as gr
import forwarded_email
import email_html
import info_routing
import deal_stage_sync
import idle_followup
import store_link_followup
import campaign_buttons
import campaign_leads
import owner_sync
import review_reply
import reviews_poller
import website_reviews
import website_reviews_poller
import website_reviews_state
import reviews_state
import crm_state
import config_store
import catalog_import
import catalog_sync
import crm_automation
import store_locator
import website_stores
import store_maps

crm_state.init()     # round-robin counters for govt/bulk owner rotation
config_store.init()  # routing-config override layer edited from the ORM UI
crm_automation.init()  # CRM stage → WhatsApp automation run log

app = FastAPI()


def _now_iso() -> str:
    """UTC timestamp in ISO 8601, suitable for logging and persisting on
    Chatwoot custom_attributes."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_campaign_label_ensured = False


def _campaign_referral(content_attributes) -> dict:
    """The Meta click-to-WhatsApp ad referral Chatwoot now stores on the first
    message's content_attributes (headline/body/source_url/ids), or {}. Handles
    the dict or the legacy JSON-string form."""
    ca = content_attributes
    if isinstance(ca, str):
        try:
            ca = json.loads(ca)
        except Exception:
            return {}
    ref = ca.get("referral") if isinstance(ca, dict) else None
    return ref if isinstance(ref, dict) and ref else {}


def _is_campaign_prefill(text: str) -> bool:
    """The message is a Meta click-to-WhatsApp ad prefill: a known prefix, or a
    pattern for the prefills that vary per city / creative."""
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not norm:
        return False
    if any(norm.startswith(p) for p in config.WHATSAPP_CAMPAIGN_PREFILLS):
        return True
    for pat in config.WHATSAPP_CAMPAIGN_PATTERNS:
        try:
            if re.search(pat, norm, re.I):
                return True
        except re.error:
            continue
    return False


# "...customisation services in Delhi." / "...modular interiors in Noida"
_CAMPAIGN_CITY_RE = re.compile(r"\bin\s+([a-z][a-z .&-]{1,40}?)\s*[.!?]*\s*$", re.I)


def _campaign_prefill_city(text: str) -> str:
    """The city an ad prefill names at its end ("... in Delhi." → "Delhi")."""
    m = _CAMPAIGN_CITY_RE.search(re.sub(r"\s+", " ", (text or "").strip()))
    return m.group(1).strip().title() if m else ""


# Chats already checked since the bridge started (labelled or not).
_CUSTOMER_START_CHECKED: set = set()


async def _maybe_label_customer_message(conv_id: int) -> None:
    """Label a WhatsApp chat whose first message is the customer's own. A chat
    one of our automations or campaigns opened is left alone, also when the
    customer replies in it. Looked up once per chat. Best-effort."""
    if conv_id in _CUSTOMER_START_CHECKED:
        return
    _CUSTOMER_START_CHECKED.add(conv_id)       # before the first await: a burst labels once
    try:
        messages = await chatwoot.get_conversation_messages(conv_id)
        if not messages:                       # could not be read: look again next time
            _CUSTOMER_START_CHECKED.discard(conv_id)
            return
        if messages[0].get("message_type") in (0, "incoming"):
            await chatwoot.ensure_label(config.CUSTOMER_MESSAGE_LABEL, color="#16a34a")
            await chatwoot.add_label(conv_id, config.CUSTOMER_MESSAGE_LABEL)
    except Exception as e:  # noqa: BLE001
        _CUSTOMER_START_CHECKED.discard(conv_id)
        print(f"[whatsapp] conv {conv_id}: customer-message label failed: {e}")


async def _maybe_tag_whatsapp_campaign(conv: dict, conv_id: int, text: str,
                                       content_attributes=None) -> bool:
    """Tag a WhatsApp conversation whose opening message is a Meta click-to-
    WhatsApp ad prefill, so campaign leads are trackable: a label (for Chatwoot's
    native Label report) + lead_source="whatsapp_campaign" (rides into the CRM
    deal). When the ad referral is present (Chatwoot now keeps it), the ad itself
    is stored too (campaign_ad) so the deal description names it. Best-effort and
    idempotent — never blocks message handling."""
    global _campaign_label_ensured
    if not config.WHATSAPP_CAMPAIGN_TRACKING_ENABLED:
        return False
    if not _is_campaign_prefill(text):
        return False
    if (conv.get("custom_attributes") or {}).get("lead_source") == "whatsapp_campaign":
        return True                             # already tagged
    if not _campaign_label_ensured:
        try:
            await chatwoot.ensure_label(config.WHATSAPP_CAMPAIGN_LABEL)
            _campaign_label_ensured = True
        except Exception as e:
            print(f"[campaign] ensure_label failed: {e}")
    try:
        await chatwoot.add_label(conv_id, config.WHATSAPP_CAMPAIGN_LABEL)
    except Exception as e:
        print(f"[campaign] add_label failed for conv {conv_id}: {e}")
    attrs = {"lead_source": "whatsapp_campaign", "campaign_detected_at": _now_iso()}
    referral = _campaign_referral(content_attributes)
    if referral:
        attrs["campaign_ad"] = referral
    try:
        await chatwoot.merge_custom_attributes(conv_id, attrs)
    except Exception as e:
        print(f"[campaign] attr merge failed for conv {conv_id}: {e}")
    print(f"[campaign] conv {conv_id}: tagged Meta WhatsApp campaign lead"
          + (f" (ad: {referral.get('headline') or referral.get('source_url')})" if referral else ""))
    return True


async def _send_campaign_button_reply(conv_id: int, button: dict) -> dict:
    """The fixed reply to a campaign button tap (campaign_buttons). The chat is
    stamped so no automatic deal is opened for it (these leads are already in
    Zoho) and labelled so the team can see who answered."""
    await chatwoot.send_outgoing_message(
        conv_id, button["reply"],
        content_attributes={"source": "campaign_button_reply", "button": button["button"]})
    try:
        attrs = {"campaign_button": button["button"],
                 "no_new_deal_until": campaign_buttons.no_deal_until(button)}
        if button.get("store_visit"):
            attrs["store_visit_ask_at"] = int(datetime.now(timezone.utc).timestamp())
        await chatwoot.merge_custom_attributes(conv_id, attrs)
        if button.get("label"):
            await chatwoot.add_label(conv_id, button["label"])
        await chatwoot.post_private_note(
            conv_id, f"📣 Campaign button “{button['button']}” — "
                     f"{button.get('note') or 'fixed reply sent'}. Durian's reply was sent; "
                     + ("their next message gets the store address; no new deal is created "
                        "from this chat." if button.get("store_visit") else
                        "the AI stays out and no deal is created from this chat."))
    except Exception as e:  # noqa: BLE001
        print(f"[campaign] conv {conv_id}: button reply bookkeeping failed ({e})")
    # An existing lead's tap goes on their Zoho deal as a note.
    await campaign_leads.existing_lead_reply(conv_id, None, button["button"])
    print(f"[campaign] conv {conv_id}: button reply sent for {button['button']!r}")
    return {"handled": "campaign_button_reply", "button": button["button"]}


async def _capture_whatsapp_campaign_lead(conv: dict, conv_id: int, text: str) -> dict | None:
    """Every campaign lead on an agent-run FHC WhatsApp inbox becomes a CRM deal
    on its FIRST message — leads that never reply again are still captured. The
    owner is the studio of the city the prefill names ("... in Delhi." → Delhi
    studio), via the usual FHC owner routing; the deal carries the campaign
    marks (Integration Source + campaign columns) because the conversation is
    already tagged. The agent then sees the FHC enquiry as registered and only
    adds details to it. Best-effort — never blocks message handling. Returns
    {deal_id, city} when a deal was created now, else None."""
    if not (config.WHATSAPP_CAMPAIGN_AUTO_DEAL and config.ZOHO_CRM_ENABLED):
        return None
    inbox_id = str(conv.get("inbox_id") or (conv.get("inbox") or {}).get("id") or "")
    if config.SOCIAL_AGENT_WHATSAPP_INBOXES.get(inbox_id) != "fhc":
        return
    try:
        full = await chatwoot.get_conversation(int(conv_id))
    except Exception as e:
        print(f"[campaign] conv {conv_id}: could not read conversation ({e}) — no deal")
        return
    ca = full.get("custom_attributes") or {}
    if ca.get("crm_deal_id") or (ca.get("crm_deals") or {}).get("fhc") \
            or campaign_buttons.deals_blocked(ca):
        return
    # A reply to our own campaign from someone already in Zoho is an existing
    # lead answering — noted on their deal, no new deal.
    if await campaign_leads.existing_lead_reply(int(conv_id), full, text):
        return
    sender = (full.get("meta") or {}).get("sender") or {}
    phone = str(sender.get("phone_number") or "")
    city = _campaign_prefill_city(text)
    details = {**(ca.get("deal_customer_details") or {}),
               "phone": phone or None, "captured_at": _now_iso(),
               "source": "whatsapp_campaign"}
    if city:
        details["city"] = city
    attrs = {"phase2_category": "full_home_customization", "enquiry_line": "fhc",
             "retail_customer_phone": phone, "deal_customer_details": details}
    if city:
        attrs["campaign_city"] = city
    try:
        await chatwoot.merge_custom_attributes(int(conv_id), attrs)
    except Exception as e:
        print(f"[campaign] conv {conv_id}: attr merge failed ({e}) — no deal")
        return
    try:
        result = await _create_crm_deal(int(conv_id), agent_name="the bridge (WhatsApp campaign)",
                                        resolve=False)
    except HTTPException as e:
        print(f"[campaign] conv {conv_id}: deal needs a human ({e.status_code}: {e.detail})")
        return
    except Exception as e:
        print(f"[campaign] conv {conv_id}: deal failed ({e})")
        return
    deal_id = str((result or {}).get("deal_id") or "")
    if deal_id:
        try:
            await chatwoot.merge_custom_attributes(int(conv_id),
                                                   {"crm_deals": {"fhc": deal_id}})
        except Exception as e:
            print(f"[campaign] conv {conv_id}: crm_deals merge failed ({e})")
    print(f"[campaign] conv {conv_id}: campaign lead deal {deal_id or '?'}"
          f" (city {city or 'not in prefill'})")
    return {"deal_id": deal_id, "city": city} if deal_id else None


_CAMPAIGN_ACK = ("Hello! 👋 Thank you for your interest in Durian Full Home Customisation. "
                 "Your enquiry is registered and our team will call you shortly to "
                 "understand your requirements.")


async def _campaign_ack_and_resolve(conv_id: int, city: str) -> None:
    """ISS-633: a campaign lead whose deal we just created gets one confirmation
    — with the studio's card when the ad named a city that has one — and the
    chat is resolved. The agent used to answer instead, asking for details the
    deal already holds; that reply was held and the chat flagged agent-needed.
    A later message reopens the chat and the agent carries on."""
    card = social_agent._deal_store_card("fhc", city) if city else ""
    text = _CAMPAIGN_ACK + (f"\n\nYour nearest studio:\n{card}" if card else "")
    await chatwoot.send_outgoing_message(conv_id, text)
    try:
        await chatwoot.post_private_note(
            conv_id, "📣 Campaign lead: deal created and the customer told our team will "
                     "call — chat resolved. It reopens if they write again.")
        await chatwoot.toggle_status(conv_id, "resolved")
    except Exception as e:
        print(f"[campaign] conv {conv_id}: resolve after ack failed ({e})")


def _ad_note_body(ref: dict) -> str:
    """Human-facing agent note for a click-to-WhatsApp ad lead."""
    headline = " — ".join(b for b in (ref.get("headline"), ref.get("body")) if b)
    lines = ["📣 WhatsApp Ad lead — context for the agent",
             "They messaged by tapping a Durian ad; their first line is the ad's default prefill."]
    if headline:
        lines.append(f"• Ad: “{headline}”")
    if ref.get("source_url"):
        lines.append(f"• Landing page: {ref['source_url']}")
    return "\n".join(lines)


async def _fetch_ad_creative(url: str) -> tuple[bytes | None, str]:
    """Download an ad creative from Meta's (public) CDN. Caps size so a large
    video never blows up the note. Returns (bytes, content_type) or (None, "")."""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            r = await c.get(url)
            if r.status_code < 300 and r.content and len(r.content) <= 15_000_000:
                return r.content, (r.headers.get("content-type") or "")
    except Exception as e:
        print(f"[campaign-note] creative fetch failed: {e}")
    return None, ""


async def _maybe_post_ad_note(conv: dict, conv_id: int, data: dict) -> None:
    """Post a ONE-TIME agent-only private note with the ad behind a click-to-
    WhatsApp lead (headline + embedded creative), so a human agent isn't
    blindsided by a bare 'Hi! Can I get more information on this?'. The referral
    rides on THIS message's content_attributes, so the webhook snapshot is
    reliable. (Replies to OUR OWN campaigns are noted from Chatwoot instead —
    that stamp lands after the webhook, so a snapshot read here would miss it.)
    Best-effort, idempotent (skips once campaign_note_posted is set)."""
    if not config.WHATSAPP_CAMPAIGN_NOTE_ENABLED:
        return
    if (conv.get("custom_attributes") or {}).get("campaign_note_posted"):
        return
    ref = _campaign_referral(data.get("content_attributes"))
    if not ref:
        return

    posted = False
    try:
        posted = await _post_ad_note(conv_id, ref)
    except Exception as e:
        print(f"[campaign-note] ad note failed for conv {conv_id}: {e}")

    if posted:
        try:
            await chatwoot.merge_custom_attributes(conv_id, {"campaign_note_posted": True})
        except Exception as e:
            print(f"[campaign-note] flag merge failed for conv {conv_id}: {e}")


async def _post_ad_note(conv_id: int, ref: dict) -> bool:
    """Post the ad note, embedding the creative when we can fetch it, else a text
    note with the creative link. Returns True once a note is posted."""
    body = _ad_note_body(ref)
    if ref.get("image_url"):
        media_url, kind = ref["image_url"], "image"
    elif ref.get("video_url"):
        media_url, kind = ref["video_url"], "video"
    elif ref.get("thumbnail_url"):
        media_url, kind = ref["thumbnail_url"], "image"
    else:
        media_url, kind = "", ""
    if media_url:
        content, ctype = await _fetch_ad_creative(media_url)
        if content:
            ext = "mp4" if kind == "video" else "jpg"
            ctype = ctype or ("video/mp4" if kind == "video" else "image/jpeg")
            res = await chatwoot.post_private_note_media(
                conv_id, body, content, f"ad-creative.{ext}", ctype)
            if res:
                return True
        body += f"\n• Creative: {media_url}"
    await chatwoot.post_private_note(conv_id, body)
    return True


@app.on_event("startup")
async def _start_reviews_poller():
    # Boot-safe: run_forever() no-ops if Google isn't configured yet.
    asyncio.create_task(reviews_poller.run_forever())
    # Website (durian.in) product reviews — independent poller, own inbox.
    asyncio.create_task(website_reviews_poller.run_forever())
    # Daily refresh of each open deal's current Zoho Stage onto its conversation.
    asyncio.create_task(deal_stage_sync.run_forever())
    # Daily re-read of a linked Google Sheet price list (Settings → Product
    # Catalog) — each run no-ops unless auto-sync is switched on there.
    asyncio.create_task(catalog_sync.run_forever())
    # CRM stage → WhatsApp automation: sends the scheduled follow-ups when due.
    asyncio.create_task(crm_automation.run_forever())
    # WhatsApp: one follow-up to a customer who went quiet, then auto-resolve.
    asyncio.create_task(idle_followup.run_forever())
    # IG/FB/WhatsApp: the all-stores link to a customer who asked about a store
    # and went quiet after we asked them something (store_link_followup.py).
    asyncio.create_task(store_link_followup.run_forever())
    # Each store's own Google listing Maps link for the store cards (store_maps.py).
    asyncio.create_task(store_maps.run_forever())
    # Daily Zoho user snapshot — swaps deactivated/deleted deal owners at deal
    # time and lists them in Settings → Routing config (owner_sync.py).
    asyncio.create_task(owner_sync.run_forever())
    # Durian item codes (Workspaces + main range) from durian.in, daily — so a
    # code like RICH/37827/HB is read as a product, not an order (ISS-647).
    asyncio.create_task(item_codes.run_forever())
    # Which stores are open, from durian.in's own store locator, daily (ISS-889).
    asyncio.create_task(website_stores.run_forever())


@app.on_event("shutdown")
async def _flush_langfuse():
    # Langfuse batches trace exports in the background; flush on shutdown so
    # in-flight generations aren't lost when the worker exits.
    get_client().flush()


# ── Option-D Zoho-Desk escalation decision ────────────────────────────────
# Decides whether an auto-classified, team-routed message ALSO creates a
# Zoho Desk ticket. Three signals (in priority order):
#
#   1. UNIVERSAL HIGH-PRIORITY OVERRIDE — any conversation flagged high/urgent
#      always escalates, regardless of team or content.
#   2. LEGAL TEAM ALWAYS — anything classified to the legal team escalates
#      (compliance / audit trail).
#   3. CLASSIFIER ESCALATION_SIGNAL — the AI classifier returns a structured
#      escalation_signal field (legal_or_compliance / hr_sensitive /
#      financial_dispute / brand_or_contract / none) and an audit-trail
#      escalation_reason. This REPLACED a hand-maintained per-team keyword
#      regex list after review feedback ("manual regex matching? can we use
#      AI?"). Since we already pay for the classifier call, adding two JSON
#      fields to that response was free and far more accurate than keyword
#      matching — see classifier.EMAIL_TYPE_SYSTEM_PROMPT for the rubric.
#   4. MANUAL HANDOFF — bot transitions pending → open. Handled separately
#      in handle_status_changed() (always escalates).

# Map classifier escalation_signal → human-friendly reason suffix on the
# private-note label. Keeps the routing logic decoupled from the prose.
_ESCALATION_SIGNAL_LABELS = {
    "legal_or_compliance": "legal/compliance signal",
    "hr_sensitive":        "HR-sensitive signal",
    "financial_dispute":   "financial-dispute signal",
    "brand_or_contract":   "brand/contract signal",
}


def _should_create_zoho_ticket(
    team_key: str,
    priority: Optional[str],
    escalation_signal: str = "none",
    escalation_reason: str = "",
) -> tuple[bool, str]:
    """Return (should_escalate, reason). The reason flows into the private-
    note label so agents see WHY a ticket was raised.

    Pure function: no I/O, no LLM call. Decisions are based on data already
    in scope (team routing + agent-set priority + classifier output)."""
    # 1. Universal high-priority override — bypasses team / signal rules.
    if priority and priority.lower() in config.PRIORITY_ESCALATION_LEVELS:
        return True, f"high_priority({priority})"

    # 2. Legal team always escalates (compliance + audit trail).
    if (team_key or "").lower() == "legal":
        return True, "team_legal"

    # 3. Classifier-detected escalation signal.
    sig = (escalation_signal or "none").lower()
    if sig != "none":
        label = _ESCALATION_SIGNAL_LABELS.get(sig, sig)
        # Quote the model's reason verbatim (truncated) — that's the audit
        # trail compliance will eventually ask for.
        reason_snippet = (escalation_reason or "").strip().replace('"', "'")[:120]
        suffix = f": \"{reason_snippet}\"" if reason_snippet else ""
        return True, f"signal_{sig}({label}{suffix})"

    return False, f"no_escalation_for_team({team_key!r})"


# ── Priority-ticket cooldown helper ───────────────────────────────────────
def _has_recent_priority_ticket(tickets: list, cooldown_minutes: int) -> bool:
    """True if any priority-sourced ticket in `tickets` was created within
    the cooldown window.

    Replaces the "any ticket exists, never escalate again" guard from
    PR #8. That guard stopped the infinite loop but also blocked legitimate
    re-escalations forever — if the AI classifier already raised a
    `auto_signal_*` ticket, an agent bumping priority later would silently
    do nothing.

    The smarter rule: only block when the SAME source-type (priority_*)
    fired recently. That way:
      * AI-signal ticket exists + agent bumps priority → fires NEW priority
        ticket (different source, no conflict).
      * Priority ticket exists + the immediate self-fired
        conversation_updated webhook from our own write → blocked
        (loop guard, fires within milliseconds, well inside window).
      * Conversation resolved months ago, re-opened, re-flagged urgent →
        fires NEW ticket (outside window).

    Defensive on bad timestamps: anything we can't parse is treated as
    RECENT — better to skip a re-escalation than to re-enable the loop.
    """
    if cooldown_minutes <= 0 or not tickets:
        return False
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=cooldown_minutes)
    for t in tickets:
        source = str((t or {}).get("source") or "")
        if not source.startswith("priority_"):
            continue
        created_raw = (t or {}).get("created_at") or ""
        try:
            created = datetime.fromisoformat(created_raw)
        except (TypeError, ValueError):
            # Unparseable timestamp on a priority ticket → treat as recent
            # (loop-safety bias).
            return True
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created >= cutoff:
            return True
    return False


def _priority_changed(data: dict) -> bool:
    """True if this conversation_updated event's `changed_attributes` says
    the priority changed — or if we can't tell.

    Chatwoot's payload shape for changed_attributes varies by version:
      * list of one-key dicts:  [{"priority": {"current_value": "urgent",
                                               "previous_value": None}}]
      * flat dict:              {"priority": ["high", "urgent"], ...}
    Both are handled. A missing/empty key returns True (can't-tell →
    proceed), which degrades gracefully to cooldown-only filtering — the
    exact behaviour before this check existed, never stricter than that.
    """
    changed = data.get("changed_attributes")
    if not changed:
        return True   # can't tell → let the cooldown guard decide
    if isinstance(changed, dict):
        return "priority" in changed
    if isinstance(changed, list):
        return any(
            isinstance(c, dict) and "priority" in c
            for c in changed
        )
    return True       # unknown shape → fail open to cooldown guard


# ── Webhook signature (optional) ──────────────────────────────────────────
def _verify_signature(signature: Optional[str], timestamp: Optional[str], body: bytes):
    if not config.CHATWOOT_WEBHOOK_SECRET:
        return
    if not signature or not timestamp:
        raise HTTPException(status_code=401, detail="missing signature")
    expected = "sha256=" + hmac.new(
        config.CHATWOOT_WEBHOOK_SECRET.encode(),
        f"{timestamp}.{body.decode()}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="bad signature")


# ── Comment-conversation detection ────────────────────────────────────────
def _is_comment_conversation(conv: dict) -> bool:
    """True for Instagram/Facebook *comment* conversations (someone commenting
    on a post), as opposed to direct messages.

    These are owned entirely by the in-Chatwoot DM bot, which auto-replies
    with a comment-specific prompt (thank / redirect-to-DM / HANDOFF on spam).
    The bridge must NOT create Zoho tickets or run the spam/team-routing
    pipeline for them — otherwise a public comment that transitions to `open`
    (e.g. the bot hands off a spam comment) spawns a support ticket, which is
    exactly the behaviour we want to stop.

    Chatwoot tags the kind on conversation.additional_attributes.type
    (observed values: 'instagram_comment', 'facebook_comment')."""
    t = (conv.get("additional_attributes") or {}).get("type") or ""
    return "comment" in str(t).lower()


# ── Handler: bot handoff → Zoho ticket ────────────────────────────────────
# Fetch the real transcript + an AI summary for a conversation about to be
# ticketed. Both best-effort: returns ([], {}) on failure so create_ticket
# falls back to its existing payload-based behaviour. Centralised so all
# three escalation paths (manual handoff, priority bump, Option-D) produce
# tickets headlined by the customer's actual issue, not the bot's handoff
# line.
async def _ticket_context(conv_id) -> tuple[list, dict]:
    if not conv_id:
        return [], {}
    messages = await chatwoot.get_conversation_messages(conv_id)
    if not messages:
        return messages, {}
    # Conversation-level action (not tied to one incoming message) → span with
    # no message_id, nested under the conversation trace. Created only when the
    # summariser actually runs, so no empty grouping spans.
    _lf = tracing.message_parent(conv_id, name="ticket-summary")
    summary = await summarizer.summarize_conversation(messages, lf_parent=_lf)
    return messages, summary


async def handle_status_changed(data: dict) -> dict:
    conv       = data.get("conversation") or data
    conv_id    = conv.get("id") or data.get("id")
    new_status = (conv.get("status") or data.get("status") or "").lower()
    if new_status == "resolved":
        # Handoff handled → clear the agent-needed markers so the unified section
        # only shows conversations still awaiting a human. Pass the payload conv
        # so only labels actually present get a remove_label call (the frequent
        # auto-resolves that were never handoffs stay cheap).
        removed = await _clear_agent_needed(conv_id, conv)
        # A routed hand-over carries no agent-needed flag, only its marker —
        # clear it too, so a fresh enquiry after this gets its own hand-over line.
        if (conv.get("custom_attributes") or {}).get(social_agent._HANDOFF_ROUTED_ATTR):
            try:
                await chatwoot.merge_custom_attributes(conv_id, {
                    social_agent._HANDOFF_ROUTED_ATTR: None,
                    social_agent._HANDOFF_SENT_ATTR: None})
                removed = removed + ["handoff-marker"]
            except Exception as e:
                print(f"[status] handoff marker clear failed for conv {conv_id}: {e}")
        return {"handled": "agent_needed_cleared", "removed": removed} if removed \
            else {"ignored": True, "reason": "resolved_no_agent_labels"}
    if new_status != "open":
        return {"ignored": True, "reason": f"status={new_status}"}

    # Fetch the full conversation up front: its meta.channel tells social from
    # email, and its additional_attributes reliably carry the comment marker
    # (the webhook payload often omits it). One API call, only on handoff.
    try:
        full_conv = await chatwoot.get_conversation(conv_id)
    except Exception as e:
        print(f"[handoff] could not load conv {conv_id}: {e} — falling back to Zoho")
        full_conv = conv

    # Google Reviews inbox is handled end-to-end by the reviews poller and must
    # NEVER raise a Zoho ticket. A review conversation reopens whenever the
    # customer EDITS their review (the poller re-surfaces it), which fires this
    # status→open webhook — without this guard that edit would spawn a spurious
    # "Zoho ticket" card on the review. (Same guard as handle_message_created.)
    review_inbox_id = (full_conv.get("inbox_id")
                       or (conv.get("inbox") or {}).get("id"))
    if config.REVIEWS_INBOX_ID and review_inbox_id == config.REVIEWS_INBOX_ID:
        print(f"[handoff] conv {conv_id} is a review — handled by reviews poller, skipping")
        return {"ignored": True, "reason": "reviews_inbox"}

    # Comments are handled by the DM bot — never raise a Zoho ticket or post a
    # DM-style template card on a public comment thread. Check both the payload
    # and the fetched conversation so the marker is never missed.
    if _is_comment_conversation(full_conv) or _is_comment_conversation(conv):
        print(f"[handoff] conv {conv_id} is a comment — handled by DM bot")
        return {"ignored": True, "reason": "comment_conversation"}

    # Social DM (Instagram / Facebook / WhatsApp) handoff: the DM bot just
    # passed the baton to a human. Post the Durian template-suggestion card so
    # the agent gets a ready-to-edit reply — NOT a Zoho ticket.
    channel_type   = ((full_conv.get("meta") or {}).get("channel")) or ""
    social_channel = TEMPLATE_CHANNEL_FOR_INBOX_TYPE.get(channel_type)
    if social_channel:
        return await handle_template_suggest(full_conv, social_channel)

    # Email handoff → Zoho ticket. Only surface the ticket-decision card for
    # genuinely ticket-worthy (support) categories — complaints / legal and any
    # others in TICKET_DECISION_CATEGORIES. A deal / product / general / forward
    # email that reopens resolves without a Desk ticket, so no card (that was the
    # noise: every email reopen spawned a "Zoho ticket decision" banner).
    category = ((full_conv.get("custom_attributes") or {}).get("email_category_v2") or {}).get("category")
    if str(category or "").lower() not in config.TICKET_DECISION_CATEGORIES:
        print(f"[handoff] conv {conv_id}: category {category!r} is not ticket-worthy — no ticket card")
        return {"ignored": True, "reason": "category_not_ticket_worthy"}

    # With the approval gate on, pause for an agent decision instead of auto-creating.
    sender_email = ((full_conv.get("meta") or {}).get("sender") or {}).get("email") or ""
    if config.ZOHO_TICKET_REQUIRE_APPROVAL:
        return await _pause_ticket_for_approval(conv_id, sender_email, "manual_handoff")
    try:
        messages, summary = await _ticket_context(conv_id)
        ticket = await zoho.create_ticket(data, messages=messages, summary=summary)
        await _surface_ticket_in_chatwoot(conv_id, ticket, source="manual_handoff")
        return {"created": True, "ticket_id": ticket.get("id"),
                "ticket_number": ticket.get("ticketNumber")}
    except Exception as e:
        print(f"[handoff] ERROR creating Zoho ticket: {e}")
        return {"created": False, "error": str(e)}


# ── Handler: agent flags conversation high / urgent → create Zoho ticket ──
# Fires from Chatwoot's `conversation_updated` webhook. That event triggers
# on ANY field change (assignee, labels, attributes, priority...), so we
# filter aggressively here.
def _assignee_changed(data: dict) -> bool:
    """True only when changed_attributes clearly reports an assignee change
    (both Chatwoot payload shapes). Missing/empty → False: this event fires
    on every conversation mutation and a handback catch-up costs API calls."""
    changed = data.get("changed_attributes")
    if isinstance(changed, dict):
        return "assignee_id" in changed
    if isinstance(changed, list):
        return any(isinstance(c, dict) and "assignee_id" in c for c in changed)
    return False


async def handle_conversation_updated(data: dict) -> dict:
    conv     = data.get("conversation") or data
    conv_id  = conv.get("id") or data.get("id")
    priority = (conv.get("priority") or "").lower()

    # Assignment handback → agent catch-up. A human assigning the
    # conversation to DurianAI (or unassigning it) hands it to the agent —
    # if the customer's latest message is still unanswered, handle it NOW
    # instead of waiting for their next message. maybe_handle's own
    # assignee/standdown/msgid guards make this idempotent.
    if conv_id and _assignee_changed(data):
        try:
            full_conv = await chatwoot.get_conversation(int(conv_id))
            meta = full_conv.get("meta") or {}
            social_channel = _social_channel_for(meta.get("channel") or "", full_conv)
            assignee = meta.get("assignee") or {}
            if (social_channel
                    and social_agent.eligible(full_conv, social_channel)
                    and (not assignee or social_agent.is_bot_agent(assignee))):
                msgs = await chatwoot.get_conversation_messages_raw(int(conv_id))
                pending = social_agent.last_unanswered_incoming(msgs)
                if pending:
                    surface = "comment" if "comment" in (
                        full_conv.get("labels") or []) else ""
                    handled = await social_agent.maybe_handle(
                        full_conv, social_channel, surface=surface,
                        latest_message=pending.get("content") or "",
                        latest_msg_id=pending.get("id"))
                    if handled is not None:
                        print(f"[agent] handback catch-up on conv {conv_id}: "
                              f"{handled}")
                        return {"handled": "agent_handback", "result": handled}
        except Exception as e:
            print(f"[agent] handback catch-up failed for conv {conv_id}: {e}")

    if priority not in config.PRIORITY_ESCALATION_LEVELS:
        return {"ignored": True, "reason": f"priority_not_critical({priority!r})"}

    # Intent check: only escalate when THIS event actually changed the
    # priority. conversation_updated fires on EVERY conversation mutation —
    # resolve, label, reassign, snooze, and the bridge's own
    # custom_attributes writes. Without this check, a conversation left
    # sitting at priority=urgent would spawn a fresh ticket on ANY of those
    # updates once the cooldown window lapsed (e.g. "agent resolves a
    # 2-hour-old urgent conversation → surprise new Zoho ticket").
    #
    # Chatwoot includes `changed_attributes` on conversation_updated
    # payloads. Observed shapes vary by version — list of one-key dicts
    # ([{"priority": {...}}]) or a flat dict ({"priority": [old, new]}) —
    # so _priority_changed() handles both. When the key is absent entirely
    # (older Chatwoot / partial payloads) we fall through to the cooldown
    # guard alone, which is exactly the pre-fix behaviour — no worse.
    if not _priority_changed(data):
        return {"ignored": True, "reason": "priority_unchanged"}

    # Smart idempotency — see _has_recent_priority_ticket() for the full
    # design. Short version: PR #8 blocked ALL re-tickets ("any ticket
    # exists, skip"). That fixed the infinite loop but broke the legitimate
    # case of "AI classifier already raised an auto_signal ticket → agent
    # bumps priority → should fire a SECOND, separately-sourced ticket."
    #
    # New rule: only block when a priority_* ticket fired inside the
    # cooldown window (default 60 min, config.PRIORITY_ESCALATION_COOLDOWN_MINUTES).
    # That still kills the self-fired conversation_updated loop (the second
    # webhook arrives in milliseconds, well inside the window) while
    # allowing AI-signal + priority tickets to coexist and re-escalations
    # of stale conversations months later to land fresh tickets.
    custom_attrs = conv.get("custom_attributes") or {}
    zoho_tickets = list(custom_attrs.get("zoho_tickets") or [])
    # Legacy compat: pre-migration conversations only had the singular key.
    if not zoho_tickets and custom_attrs.get("zoho_ticket"):
        legacy = custom_attrs["zoho_ticket"]
        if isinstance(legacy, dict):
            zoho_tickets = [legacy]
    if _has_recent_priority_ticket(
        zoho_tickets, config.PRIORITY_ESCALATION_COOLDOWN_MINUTES
    ):
        return {"ignored": True, "reason": "recent_priority_escalation"}

    print(f"[priority] conv {conv_id} flagged {priority.upper()} — escalating to Zoho")

    # Approval gate: pause for an agent decision instead of auto-creating.
    if config.ZOHO_TICKET_REQUIRE_APPROVAL:
        sender_email = ((conv.get("meta") or {}).get("sender") or {}).get("email") or ""
        return await _pause_ticket_for_approval(
            conv_id, sender_email, f"priority_{priority}")

    sla_hours = config.PRIORITY_SLA_HOURS.get(priority, 24)
    now    = datetime.now(timezone.utc)
    due_at = now + timedelta(hours=sla_hours)

    # NOTE: zoho.create_ticket signature is in this repo — no need to
    # backwards-compat-shim it. Pre-review there was an `except TypeError`
    # fallback to the no-kwargs path, but that quietly swallowed any
    # TypeError raised INSIDE create_ticket (e.g., a None field arithmetic
    # bug), dropping the SLA entirely. Removed.
    try:
        messages, summary = await _ticket_context(conv_id)
        ticket = await zoho.create_ticket(data, priority=priority, due_at=due_at,
                                          messages=messages, summary=summary)
    except Exception as e:
        print(f"[priority] ERROR creating Zoho ticket for conv {conv_id}: {e}")
        return {"created": False, "error": str(e)}

    sla_meta = {
        "level":   priority,
        "hours":   sla_hours,
        "set_at":  now.isoformat(timespec="seconds"),
        "due_at":  due_at.isoformat(timespec="seconds"),
    }
    await _surface_ticket_in_chatwoot(
        conv_id, ticket, source=f"priority_{priority}", sla=sla_meta,
    )
    return {
        "created":       True,
        "ticket_id":     ticket.get("id"),
        "ticket_number": ticket.get("ticketNumber"),
        "priority":      priority,
        "sla":           sla_meta,
    }


def _priority_from_label(label: Optional[str]) -> Optional[str]:
    """If an escalation label encodes a Chatwoot priority ("priority_<level>"),
    return that level ("urgent"/"high"/…) so create_ticket can map it onto the
    Zoho ticket. Returns None for non-priority escalations (complaint, legal,
    etc.) — those keep the default Medium."""
    if label and label.startswith("priority_"):
        return label.split("_", 1)[1] or None
    return None


# ── Helper: visible bubble + sidebar pane data after ticket creation ──────
async def _surface_ticket_in_chatwoot(
    conv_id: Optional[int],
    ticket: dict,
    source: str,
    sla: Optional[dict] = None,
) -> None:
    """After a Zoho ticket is created, do three things in Chatwoot:
      1. Search Zoho for past tickets matching the new subject → surfaced as
         'possibly related' to help spot duplicates.
      2. Post a private note ('🎫 Zoho Desk ticket #X created' + related list
         + optional SLA deadline) so agents see a bubble inline.
      3. Merge ticket metadata + related-ticket list + optional SLA into
         conversation.custom_attributes for the sidebar panels.
    All steps are best-effort and never raise — a ticket exists in Zoho
    either way.
    """
    if not conv_id:
        return
    ticket_id     = ticket.get("id")
    ticket_number = ticket.get("ticketNumber") or ticket.get("ticket_number")
    subject       = ticket.get("subject") or ""
    web_url       = ticket.get("webUrl") or (
        f"{config.ZOHO_DESK_URL}/agent/tickets/details/{ticket_id}"
        if ticket_id else None
    )

    # Render the escalation source as a human-readable suffix on the note.
    # `source` shapes (set by callers):
    #   "manual_handoff"                            (handle_status_changed)
    #   "priority_<level>"                          (handle_conversation_updated)
    #   "auto_high_priority(<level>)"               (Option-D priority)
    #   "auto_team_legal"                           (Option-D legal-team always)
    #   "auto_signal_<sig>(<label>: \"<reason>\")"  (Option-D classifier signal)
    #   "attached_to_existing(<escalation_label>)"  (ticket-dedup attach path)
    raw = source or ""
    is_attach = raw.startswith("attached_to_existing")

    if raw == "manual_handoff":
        label_source = " (manual handoff)"
    elif raw.startswith("auto_high_priority"):
        label_source = " (high-priority escalation)"
    elif raw == "auto_team_legal":
        label_source = " (auto-routed: Legal)"
    elif raw.startswith("auto_signal_"):
        # The classifier already produced a human-friendly summary inside
        # the parens — surface it verbatim so the agent sees WHY the AI
        # escalated, not just an opaque enum.
        if "(" in raw and raw.endswith(")"):
            inner = raw[raw.index("(") + 1: -1]
        else:
            inner = raw[len("auto_signal_"):]
        label_source = f" (AI escalation: {inner})"
    elif raw.startswith("priority_"):
        level = raw.split("_", 1)[1] if "_" in raw else raw
        label_source = f" (🚨 priority escalation: {level.upper()})"
    elif is_attach:
        # Render the inner escalation label via the pretty-name lookup so
        # the agent reads "Legal / compliance" instead of "team_legal".
        if "(" in raw and raw.endswith(")"):
            inner = raw[raw.index("(") + 1: -1]
        else:
            inner = ""
        pretty = _ESCALATION_LABEL_PRETTY.get(inner, inner.replace("_", " ").title())
        label_source = f" ({pretty})" if pretty else ""
    elif raw.startswith("auto_priority_"):
        level = raw[len("auto_priority_"):]
        label_source = f" (🚨 auto-escalated: {level.upper()} priority)"
    elif raw.startswith("auto_"):
        # Generic auto-escalation (auto_complaint, auto_legal_complaint, …) —
        # prettify the inner label instead of dumping the raw enum.
        inner = raw[len("auto_"):]
        pretty = _ESCALATION_LABEL_PRETTY.get(inner, inner.replace("_", " ").title())
        label_source = f" (auto-escalated: {pretty})"
    else:
        label_source = f" ({raw})" if raw else ""

    # Related-ticket search makes sense ONLY when a new ticket was just
    # created — for the attach path the agent has already picked their
    # target from the dedup panel, so a "possibly related tickets" list
    # below would be redundant noise.
    if is_attach:
        related = []
    else:
        # 1. Hunt for related tickets (best-effort)
        related = await zoho.search_tickets(subject, exclude_id=ticket_id, limit=3)
        if related:
            print(f"[zoho] found {len(related)} related tickets for conv {conv_id}: "
                  + ", ".join(f"#{r.get('number') or r.get('id')}" for r in related))
        else:
            print(f"[zoho] no related tickets found for conv {conv_id} "
                  f"(subject={subject[:60]!r})")

    # 2. Compose the private note. Header differs for the attach path:
    # the ticket wasn't created just now — the agent linked this conv to
    # an existing ticket — so saying "ticket created" would be misleading.
    if is_attach:
        note = f"🔗 **{config.PRODUCT_NAME} — conversation attached to Zoho Desk ticket**"
    else:
        note = f"🎫 **{config.PRODUCT_NAME} — Zoho Desk ticket created**"
    if ticket_number:
        note += f" — [#{ticket_number}]({web_url})" if web_url else f" — #{ticket_number}"
    elif ticket_id:
        note += f" — [{ticket_id}]({web_url})" if web_url else f" — {ticket_id}"
    note += label_source

    if related:
        bullets = "\n".join(
            f"• [#{r.get('number') or r.get('id')}]({r.get('url')}) — "
            f"{(r.get('subject') or '')[:80]}"
            for r in related
        )
        note += f"\n\n_Possibly related tickets:_\n{bullets}"

    if sla and sla.get("due_at"):
        try:
            due_dt    = datetime.fromisoformat(sla["due_at"])
            due_local = due_dt.astimezone().strftime("%b %d, %H:%M %Z")
        except (ValueError, TypeError):
            due_local = sla["due_at"]
        note += (
            f"\n\n⏱ **Needs reply by {due_local}** "
            f"(SLA: {sla.get('hours')}h for {sla.get('level','').upper()})"
        )

    try:
        await chatwoot.post_private_note(conv_id, note)
    except Exception as e:
        print(f"[zoho] post_private_note failed for conv {conv_id}: {e}")

    # 3. Persist structured data on the conversation.
    #
    # A conversation can spawn MULTIPLE Zoho tickets over its lifetime
    # (re-opens, priority bumps, new escalations weeks apart, separate
    # issues raised in the same thread). Persist the full history as an
    # array, newest first, deduped by ticket id, capped at MAX_TRACKED.
    #
    # `zoho_tickets` is the single source of truth. The legacy `zoho_ticket`
    # (singular) key is no longer written — a one-shot backfill script
    # (scripts/backfill_zoho_tickets.py) migrates any existing conversations
    # that still have the singular key into the array and removes it.
    # The read-side legacy seed below is kept as a defense-in-depth measure
    # for any conversation the backfill missed (created between deploy and
    # script run, etc.) — costs ~5 lines and prevents silent data loss.
    new_entry = {
        "id":         ticket_id,
        "number":     ticket_number,
        "url":        web_url,
        "subject":    subject,
        "source":     source,
        "created_at": _now_iso(),
        "status":     ticket.get("status") or "Open",  # last known; refresh via sync job
    }

    # Read existing tickets array. Best-effort: if the fetch fails (network,
    # 4xx, conv vanished), we treat the array as empty rather than blocking
    # the whole surface step — the new ticket still lands as the head.
    MAX_TRACKED = 20
    existing_tickets: list[dict] = []
    try:
        conv_data = await chatwoot.get_conversation(conv_id)
        existing_attrs = conv_data.get("custom_attributes") or {}
        existing_tickets = existing_attrs.get("zoho_tickets") or []
        # Defense-in-depth: if a conversation was missed by the backfill
        # script and still has the legacy singular key, fold it in so the
        # old ticket isn't lost from history on the next write.
        if not existing_tickets and existing_attrs.get("zoho_ticket"):
            legacy = existing_attrs["zoho_ticket"]
            if isinstance(legacy, dict) and legacy.get("id"):
                existing_tickets = [legacy]
    except Exception as e:
        print(f"[zoho] get_conversation failed for {conv_id}: {e} — "
              f"proceeding with empty tickets history")

    # Dedup by id (idempotency — same webhook can fire twice); keep the
    # latest version of any duplicate, place it at the head.
    deduped = [t for t in existing_tickets
               if str(t.get("id") or "") != str(ticket_id or "")]
    tickets_array = [new_entry] + deduped
    tickets_array = tickets_array[:MAX_TRACKED]

    payload_attrs = {
        "zoho_tickets":    tickets_array,
        "related_tickets": related,
    }
    if sla:
        payload_attrs["priority_sla"] = sla
    try:
        await chatwoot.merge_custom_attributes(conv_id, payload_attrs)
    except Exception as e:
        print(f"[zoho] merge_custom_attributes failed for conv {conv_id}: {e}")

    # Permanent marker so every ticket-raising conversation is filterable — the
    # ORM Overview report's "Tickets raised" tile drills into this label.
    await _label_conversation(conv_id, ZOHO_TICKET_LABEL)
    # A ticket now exists: stop waiting for complaint details (the team raised
    # it by hand, or via the dedup decision panel), so no second ticket later.
    if conv_id:
        await _end_complaint_wait(conv_id, f"ticket raised ({source})")


# ── Ticket dedup: pause auto-create when contact has open ticket ──────────
# Flow:
#   1. handle_message_created decides this conv warrants a Zoho ticket.
#   2. Before calling zoho.create_ticket, bridge calls
#      zoho.search_open_tickets_by_email — if any open tickets exist for the
#      contact, this function sets conversation.custom_attributes.pending_zoho_ticket
#      (read by PendingTicketDecisionPanel in the sidebar) and posts a
#      private note. NO ticket gets created until an agent decides.
#   3. Agent clicks [Attach to #N] or [Create new] in the sidebar.
#   4. /chatwoot/resolve-ticket-decision (below) acts on that choice.
#
# Idempotency: if pending_zoho_ticket is already set on this conv we don't
# overwrite it — the existing decision context is preserved verbatim so
# subsequent webhook fires don't add noise.
async def _pause_ticket_for_approval(conv_id: int, sender_email: str,
                                     escalation_label: str) -> dict:
    """Look up any open tickets for the contact, then pause for an agent
    decision (Approve / Attach-to-existing / Reject). Used by the direct-create
    escalation paths (manual handoff, priority bump) when
    ZOHO_TICKET_REQUIRE_APPROVAL is on, so no ticket is created without a human.
    Returns a small JSON-friendly dict for the handler to relay back."""
    candidates = []
    if sender_email:
        try:
            candidates = await zoho.search_open_tickets_by_email(sender_email, limit=5)
        except Exception as e:
            print(f"[zoho] open-ticket lookup failed for {sender_email!r}: {e}")
    await _pause_for_agent_decision(
        conv_id=conv_id, sender_email=sender_email,
        escalation_label=escalation_label, candidates=candidates,
    )
    return {"created": False, "awaiting_approval": True,
            "candidates": [t.get("id") for t in candidates],
            "escalation_label": escalation_label}


async def _pause_for_agent_decision(conv_id: int,
                                    sender_email: str,
                                    escalation_label: str,
                                    candidates: list[dict],
                                    attach_only: bool = False,
                                    manual_overrides: dict | None = None) -> None:
    """Write pending_zoho_ticket onto the conversation + post a private note.

    Best-effort: failure here means an agent might not see the banner, but
    the bridge will still skip ticket creation — better than blocking the
    webhook with an exception."""
    # Read-then-write: if a previous webhook already paused this conv, leave
    # the existing pending state alone so the candidates list stays stable.
    try:
        conv_data = await chatwoot.get_conversation(conv_id)
        existing = (conv_data.get("custom_attributes") or {}).get("pending_zoho_ticket")
        if existing:
            print(f"[zoho-dedup] conv {conv_id}: pending decision already set "
                  f"({len(existing.get('candidates') or [])} candidates) — leaving as-is")
            return
    except Exception as e:
        print(f"[zoho-dedup] get_conversation failed for {conv_id}: {e} — "
              f"continuing with fresh pending state")

    pending = {
        "sender_email":     sender_email,
        "escalation_label": escalation_label,
        "candidates":       candidates,
        "attach_only":      attach_only,
        "suggested_at":     _now_iso(),
    }
    # Manual create paused by the dedup check: carry the agent's edited
    # title/description/priority so "Create new" in the decision panel uses
    # them instead of re-deriving from the AI summary.
    if manual_overrides:
        pending["manual_overrides"] = manual_overrides
    try:
        await chatwoot.merge_custom_attributes(conv_id, {"pending_zoho_ticket": pending})
    except Exception as e:
        print(f"[zoho-dedup] merge_custom_attributes failed for {conv_id}: {e}")

    # Ticket creation is now waiting on a human → surface in the unified
    # "Agent needs" section (Email channel). Cleared in _resolve_ticket_decision.
    await _flag_agent_needed(conv_id, "email")

    # Post a private note so agents notice without watching the sidebar. The
    # wording differs for the two pause reasons: a possible duplicate (open
    # tickets exist) vs. the approval gate (no duplicate, just needs sign-off).
    lines = [
        f"🎫 **{config.PRODUCT_NAME} — Zoho ticket creation paused, agent decision needed**",
        "",
    ]
    if candidates:
        # attach_only: the customer named an existing ticket, so this is a
        # follow-up on THAT ticket — the agent attaches, never creates a
        # duplicate. The plain path is a possible-duplicate judgement call.
        if attach_only:
            lines.append(
                f"This message from {sender_email} refers to an existing Zoho "
                f"ticket. Attach this conversation to it rather than creating a "
                f"new one.")
        else:
            lines.append(
                f"Existing Zoho tickets look related to this message from "
                f"{sender_email}. The bridge would have escalated this "
                f"conversation as **{escalation_label}**, but it's waiting for "
                f"you to decide.")
        lines.append("")
        lines.append("Possibly related tickets:")
        for t in candidates[:5]:
            num = f"#{t.get('number')}" if t.get("number") else (t.get("id") or "?")
            subj = (t.get("subject") or "")[:80]
            url = t.get("url")
            entry = f"- [{num}]({url}) — {subj}" if url else f"- {num} — {subj}"
            # Say WHY it surfaced (same contact / #N referenced / similar
            # content) + status, so the agent can judge a cross-contact match
            # — e.g. the same person writing from a second email address.
            why = t.get("match")
            status = t.get("status")
            tag = ", ".join(x for x in (why, status) if x)
            lines.append(f"{entry} _({tag})_" if tag else entry)
        lines.append("")
        lines.append("Attach this conversation to the referenced ticket, or reject:"
                     if attach_only else
                     "Attach to one of the above, create a new ticket, or reject:")
        lines.append("")
        lines.append("[**Open the Ticket decision panel →**](#cw-panel/ticket-decision)")
    else:
        lines.append(
            f"This conversation was flagged for a Zoho ticket "
            f"(**{escalation_label}**). No ticket has been created yet — "
            f"approve to create it, or reject:")
        lines.append("")
        lines.append("[**Open the Ticket decision panel →**](#cw-panel/ticket-decision)")
    try:
        await chatwoot.post_private_note(conv_id, "\n".join(lines))
    except Exception as e:
        print(f"[zoho-dedup] post_private_note failed for {conv_id}: {e}")


async def _resolve_ticket_decision(conv_id: int, choice: str,
                                   target_ticket_id: Optional[str] = None) -> dict:
    """Execute the agent's choice on a paused ticket. Idempotent on success
    (clears pending_zoho_ticket regardless of which branch ran). Returns a
    small JSON-friendly dict for the HTTP endpoint to relay back."""
    if choice not in ("use_existing", "create_new", "reject"):
        raise ValueError(f"invalid choice: {choice!r}")

    # Pull the paused-decision context off the conversation.
    conv_data = await chatwoot.get_conversation(conv_id)
    attrs = conv_data.get("custom_attributes") or {}
    pending = attrs.get("pending_zoho_ticket") or {}
    if not pending:
        return {"resolved": False, "reason": "no_pending_decision"}

    escalation_label = pending.get("escalation_label") or "manual_handoff"
    candidates       = pending.get("candidates") or []
    sender           = (conv_data.get("meta") or {}).get("sender") or {}
    sender_email     = pending.get("sender_email") or sender.get("email") or ""
    customer_name    = _resolve_customer_name(sender.get("name") or "", sender_email)

    # We reconstruct a synthetic webhook payload from the live conversation
    # so the existing create_ticket + _surface_ticket_in_chatwoot helpers
    # work unchanged. Cheaper than refactoring those to accept a Conversation
    # record directly.
    synthetic_payload = {"conversation": conv_data}

    result: dict = {"resolved": True, "choice": choice}

    if choice == "reject":
        # Agent declined the ticket — create nothing, just record the decision.
        print(f"[zoho] conv {conv_id}: agent REJECTED ticket creation "
              f"({escalation_label})")
        try:
            await chatwoot.post_private_note(
                conv_id,
                "🚫 **Zoho ticket creation rejected** — no ticket was created "
                "for this conversation.",
            )
        except Exception as e:
            print(f"[zoho] reject note failed for conv {conv_id}: {e}")
        result["rejected"] = True

    elif choice == "create_new":
        try:
            # A manual create that paused for dedup carries the agent's edited
            # title/description/priority — use them (and skip the AI summary
            # block so it doesn't duplicate the agent's description).
            manual = pending.get("manual_overrides") or {}
            messages, summary = await _ticket_context(conv_id)
            # Complaint tickets carry the client's dedicated owner — preserve
            # that when the paused complaint path lands here (the direct
            # auto-create in _maybe_create_complaint_ticket does the same).
            assignee_id = (config.COMPLAINT_TICKET_OWNER_DESK_ID or None) \
                if escalation_label == "complaint" else None
            cdetails = None
            if escalation_label == "complaint":
                try:
                    cdetails = ((await chatwoot.get_conversation(conv_id)).get(
                        "custom_attributes") or {}).get("complaint_details") or None
                except Exception:
                    pass
            ticket = await zoho.create_ticket(
                synthetic_payload, messages=messages,
                summary=None if manual else summary,
                priority=(manual.get("priority")
                          or _priority_from_label(escalation_label)),
                assignee_id=assignee_id, complaint_details=cdetails,
                subject_override=manual.get("subject"),
                description_override=manual.get("description"),
            )
            print(f"[zoho-dedup] conv {conv_id}: agent chose CREATE_NEW → "
                  f"ticket {ticket.get('id')}")
            await _surface_ticket_in_chatwoot(
                conv_id, ticket,
                source="manual" if manual else f"auto_{escalation_label}"
            )
            # The paused-complaint customer got a number-less ack at pause
            # time — deliver their reference number now the ticket exists.
            if escalation_label == "complaint":
                await _send_complaint_reference_ack(
                    conv_id, sender_email, customer_name,
                    ticket.get("ticketNumber"))
            result["ticket_id"] = ticket.get("id")
        except Exception as e:
            print(f"[zoho-dedup] create_new path failed for conv {conv_id}: {e}")
            result["resolved"] = False
            result["error"]    = str(e)

    elif choice == "use_existing":
        target = next(
            (c for c in candidates if str(c.get("id")) == str(target_ticket_id)),
            None,
        )
        if not target:
            return {"resolved": False, "reason": "target_not_in_candidates"}
        ticket_id = str(target.get("id"))
        try:
            messages, summary = await _ticket_context(conv_id)
            comment_html = _format_attach_comment(
                conv_id          = conv_id,
                escalation_label = escalation_label,
                summary          = summary,
                messages         = messages,
            )
            # is_public=False keeps the comment internal (the "Private" badge
            # in Zoho's UI). All agents in the org see it regardless of team;
            # only the customer is excluded. Public would risk emailing the
            # customer their own complaint summary back, depending on Zoho's
            # workflow rules.
            await zoho.add_comment_to_ticket(ticket_id, comment_html, is_public=False)
            # Synthesize a ticket-like dict so _surface_ticket_in_chatwoot
            # can post the standard confirmation + update the sidebar.
            ticket_for_surface = {
                "id":           ticket_id,
                "ticketNumber": target.get("number"),
                "subject":      target.get("subject") or "",
                "status":       target.get("status") or "Open",
                "webUrl":       target.get("url"),
            }
            await _surface_ticket_in_chatwoot(
                conv_id, ticket_for_surface,
                source=f"attached_to_existing({escalation_label})",
            )
            # Attaching links this conversation to an existing ticket — give
            # the customer that ticket's number as their reference too.
            if escalation_label == "complaint":
                await _send_complaint_reference_ack(
                    conv_id, sender_email, customer_name, target.get("number"))
            print(f"[zoho-dedup] conv {conv_id}: agent chose USE_EXISTING → "
                  f"appended comment to ticket {ticket_id}")
            result["ticket_id"] = ticket_id
        except Exception as e:
            print(f"[zoho-dedup] use_existing path failed for conv {conv_id} "
                  f"ticket {ticket_id}: {e}")
            result["resolved"] = False
            result["error"]    = str(e)

    # Clear the pending flag whether or not the action succeeded — leaving
    # it set would block subsequent webhooks. On error, the agent can still
    # re-trigger via a manual handoff.
    try:
        await chatwoot.merge_custom_attributes(
            conv_id, {"pending_zoho_ticket": None}
        )
    except Exception as e:
        print(f"[zoho-dedup] failed to clear pending flag on {conv_id}: {e}")

    # Agent acted on the ticket decision → drop it from the "Agent needs" section.
    await _clear_agent_needed(conv_id)

    return result


# ── Manual (agent-initiated) ticket creation ──────────────────────────────
# A user can open a Zoho ticket on demand — not only from an AI suggestion.
# The AI pre-fills title/description (from the conversation summary), the agent
# edits, and creation flows through the SAME create_ticket + dedup + surface
# pipeline as the automatic path.
def _draft_description_from_summary(summary: dict, fallback_body: str) -> str:
    """Readable plain-text ticket description from the AI summary; falls back to
    the customer's first message when the summariser had nothing usable."""
    parts = []
    if summary.get("summary"):
        parts.append(str(summary["summary"]).strip())
    if summary.get("customer_goal"):
        parts.append(f"Customer wants: {str(summary['customer_goal']).strip()}")
    if summary.get("next_step"):
        parts.append(f"Suggested next step: {str(summary['next_step']).strip()}")
    return "\n\n".join(p for p in parts if p).strip() or (fallback_body or "").strip()


async def _draft_ticket_fields(conv_id: int) -> dict:
    """AI autofill for a manual ticket: {subject, description, priority}. Best-
    effort — returns editable text even if the summariser fails."""
    try:
        messages, summary = await _ticket_context(conv_id)
    except Exception as e:
        print(f"[ticket-draft] context failed for conv {conv_id}: {e}")
        messages, summary = [], {}
    subj, body = _conv_first_incoming_body(messages)
    subject = (summary.get("subject") or subj or "New support ticket").strip()[:120]
    return {"subject": subject,
            "description": _draft_description_from_summary(summary, body),
            "priority": "medium"}


async def _manual_create_ticket(conv_id: int, subject: str, description: str,
                                priority: str, agent_name: str) -> dict:
    """Agent-initiated ticket creation. Runs the SAME dedup check as the AI
    path: if the contact already has related open tickets, pause for the
    attach-vs-create decision (carrying the agent's edits); otherwise create
    the ticket now via the shared create_ticket + surface pipeline."""
    conv = await chatwoot.get_conversation(conv_id)
    name, sender_email = _conv_sender(conv)
    candidates, _referenced = await _gather_ticket_candidates(
        sender_email, subject, description)
    if candidates:
        # attach_only=False: the agent deliberately clicked "Create ticket", so
        # always offer Create-new (with attach/reject as alternatives) — never
        # force attach-only, even if their text mentions a ticket number.
        await _pause_for_agent_decision(
            conv_id=conv_id, sender_email=sender_email,
            escalation_label="manual", candidates=candidates,
            attach_only=False,
            manual_overrides={"subject": subject, "description": description,
                              "priority": priority},
        )
        print(f"[ticket-manual] conv {conv_id}: {agent_name or 'agent'} started a "
              f"ticket → paused ({len(candidates)} related); decision panel shown")
        return {"paused": True, "candidates": len(candidates)}

    messages, _ = await _ticket_context(conv_id)
    ticket = await zoho.create_ticket(
        {"conversation": conv}, messages=messages, summary=None,
        subject_override=subject, description_override=description,
        priority=priority)
    await _surface_ticket_in_chatwoot(conv_id, ticket, source="manual")
    print(f"[ticket-manual] conv {conv_id}: {agent_name or 'agent'} created "
          f"ticket {ticket.get('id')}")
    return {"created": True, "ticket_id": ticket.get("id")}


# ── Human-in-the-loop email category decision ─────────────────────────────
# When the categoriser's confidence is below CATEGORY_AUTO_CONFIDENCE, the
# bridge does NOT forward. It writes `pending_category_decision` onto the
# conversation + posts a private note. The sidebar Category Decision panel
# reads that attribute and lets an agent confirm the AI's pick (or choose
# another from the dropdown). The choice POSTs to the Rails proxy →
# /chatwoot/resolve-category-decision → _resolve_category_decision, which
# then runs the real forward/route action for the chosen category.

# The ONE label for every human-in-the-loop case (category/sector confirmation
# AND region review). Colour it red in Chatwoot → Settings → Labels. The
# permanent "Needs review" sidebar view filters on it; removed automatically
# once the agent confirms. (Previously each review kind ALSO got its own
# specific label — needs-category-review / needs-region-review — but the double
# chips confused agents, so everything is unified on this single label.)
NEEDS_REVIEW_UMBRELLA_LABEL = "needs-review"


def _first_incoming_content(messages: list) -> str:
    for m in messages or []:
        if m.get("message_type") in (0, "incoming") and (m.get("content") or "").strip():
            return m["content"].strip()
    return ""


async def _post_category_decision(conv_id: int, category_result: dict,
                                  sector_review_only: bool = False,
                                  vertical_review_only: bool = False) -> dict:
    """Write the pending decision + post the agent-facing card. Idempotent.

    sector_review_only: the category is already confident (project_bulk_order)
    but the buyer sector (government/private) is uncertain — the card is shown
    so the agent confirms the sector before it forwards.

    vertical_review_only: the category is confident but a vertical-routed
    category (complaint/franchise/product_enquiry) couldn't determine the
    product line — the card shows a vertical picker."""
    try:
        existing = (await chatwoot.get_conversation(conv_id)).get(
            "custom_attributes", {}).get("pending_category_decision")
    except Exception:
        existing = None
    if existing:
        return {"ignored": True, "reason": "category_decision_already_pending"}

    cat = category_result.get("category")
    # On the fallback band the classifier overwrites its pick with "fallback"
    # but keeps the original guess in raw_category — show that to the agent.
    suggested = category_result.get("raw_category") if cat == "fallback" else cat
    conf   = float(category_result.get("confidence") or 0)
    reason = category_result.get("reason") or ""
    alts = [
        {"category": a["category"],
         "display_name": classifier.category_display_name(a["category"]),
         "confidence": round(float(a.get("confidence") or 0), 2)}
        for a in (category_result.get("alternatives") or [])
        if a.get("category")
    ]

    pending = {
        "suggested":         suggested,
        "suggested_display": classifier.category_display_name(suggested) if suggested else "",
        "confidence":        round(conf, 2),
        "reason":            reason,
        "alternatives":      alts,
        "categories":        classifier.category_choices(),   # full dropdown
        "suggested_at":      _now_iso(),
    }
    # Bulk orders also need the buyer sector (government/private). Surface the
    # AI's sector guess so the same card can show a sector picker; the panel
    # offers the two sector choices itself.
    if suggested == "project_bulk_order" and (category_result.get("rule") or {}).get("sector_routing"):
        pending["needs_sector"]      = True
        pending["sector_suggested"]  = category_result.get("sector")
        pending["sector_confidence"] = round(float(category_result.get("sector_confidence") or 0), 2)
        pending["sector_reason"]     = category_result.get("sector_reason") or ""
        pending["sector_review_only"] = bool(sector_review_only)
    # Vertical-routed categories (complaint / franchise / product_enquiry) whose
    # product line is unclear: surface the AI's vertical guess + a picker so the
    # agent confirms which team it goes to.
    if (category_result.get("rule") or {}).get("vertical_routing"):
        pending["needs_vertical"]       = True
        pending["vertical_suggested"]   = category_result.get("vertical") or ""
        pending["vertical_confidence"]  = round(float(category_result.get("vertical_confidence") or 0), 2)
        pending["vertical_reason"]      = category_result.get("vertical_reason") or ""
        pending["verticals"]            = classifier.vertical_choices(suggested)
        pending["vertical_review_only"] = bool(vertical_review_only)
    try:
        await chatwoot.merge_custom_attributes(
            conv_id, {"pending_category_decision": pending})
    except Exception as e:
        print(f"[category-decision] merge_custom_attributes failed: {e}")

    pct = int(round(conf * 100))
    if vertical_review_only:
        vv    = pending.get("vertical_suggested") or "unknown"
        vvpct = int(round(float(pending.get("vertical_confidence") or 0) * 100))
        lines = [
            "🧩 **Which product line? — confirm the vertical**",
            "",
            f"This is a **{pending['suggested_display']}**, but I couldn't tell "
            f"which product line it concerns (best guess: **{vv}**, {vvpct}% "
            f"confident). They route to different teams, so nothing has been "
            f"forwarded yet.",
        ]
        if pending.get("vertical_reason"):
            lines.append(f"_{pending['vertical_reason']}_")
    elif sector_review_only:
        ssec  = pending.get("sector_suggested") or "unknown"
        sspct = int(round(float(pending.get("sector_confidence") or 0) * 100))
        lines = [
            "🏛️ **Bulk order — confirm the buyer sector**",
            "",
            f"This is clearly a **Project / Bulk Order**, but I'm not sure whether "
            f"the buyer is **government** or **private** (best guess: **{ssec}**, "
            f"{sspct}% confident). They route to different handlers, so nothing "
            f"has been forwarded yet.",
        ]
        if pending.get("sector_reason"):
            lines.append(f"_{pending['sector_reason']}_")
    elif category_result.get("failed") or not suggested:
        # The classifier itself failed (AI down / bad answer): there is no
        # guess to confirm (ISS-796 showed "Best guess: **** (0% confident)").
        lines = [
            "⚠️ **The AI couldn't read this email — choose the category**",
            "",
            "The email classifier did not answer (AI service error), so nothing "
            "has been sent or forwarded yet. Pick the category in the panel and "
            "it will be routed as usual.",
        ]
    else:
        lines = [
            "🤔 **Low-confidence classification — needs your confirmation**",
            "",
            f"Best guess: **{pending['suggested_display']}** ({pct}% confident). "
            f"That's below the auto-forward bar, so nothing has been sent yet.",
        ]
        if reason:
            lines.append(f"_{reason}_")
        if alts:
            lines.append("")
            lines.append("Other possibilities: " + ", ".join(
                f"{a['display_name']} ({int(round(a['confidence'] * 100))}%)" for a in alts))
    lines += [
        "",
        "Confirm in the panel and it'll be forwarded and routed:",
        "",
        "[**Open the Category decision panel →**](#cw-panel/category-decision)",
    ]
    try:
        await chatwoot.post_private_note(conv_id, "\n".join(lines))
    except Exception as e:
        print(f"[category-decision] post_private_note failed: {e}")

    # Visible flag in the conversation list so agents can spot these at a
    # glance. Backs the permanent "Needs review" sidebar view.
    try:
        await chatwoot.add_label(conv_id, NEEDS_REVIEW_UMBRELLA_LABEL)
    except Exception as e:
        print(f"[category-decision] add_label({NEEDS_REVIEW_UMBRELLA_LABEL}) failed: {e}")

    # ALSO surface in the unified "Agent needs" section (Email channel) — the
    # category call is a human decision like any other. `needs-review` above keeps
    # its own dedicated view; this umbrella is what makes it show in the unified
    # All/Email view. Cleared when the agent confirms the category (see
    # _resolve_category_decision, which re-flags only if the pick is a deal vertical).
    await _flag_agent_needed(conv_id, "email")

    print(f"[category-decision] conv {conv_id}: card posted "
          f"(suggested={suggested!r} conf={conf})")
    return {"category_decision": True, "suggested": suggested, "confidence": conf}



async def _post_bulk_region_review(conv_id: int, category_result: dict) -> dict:
    """Bulk order whose state/region is unclear (or a state with no configured
    handler). Don't forward to a guessed regional desk — leave it in-channel
    with a note + label so an agent routes it. Sector-aware: government and
    private bulk orders both have region routing, so the note names the actual
    sector instead of assuming private (which mislabelled govt orders)."""
    region = category_result.get("region") or "unclear"
    rconf  = int(round(float(category_result.get("region_confidence") or 0) * 100))
    reason = category_result.get("region_reason") or ""
    sector = (category_result.get("sector") or "private").lower()
    sector_label = "government" if sector == "government" else "private"
    lines = [
        f"📍 **{sector_label.capitalize()} bulk order — region needs an agent decision**",
        "",
        f"This is a **{sector_label} project / bulk order**, but I couldn't "
        "confidently place the customer's state among the regions we route "
        "automatically. It has **not** been "
        f"forwarded — best guess was **{region}** ({rconf}%).",
    ]
    if reason:
        lines.append(f"_{reason}_")
    lines += ["", "→ Please route this to the right regional team manually."]
    try:
        await chatwoot.post_private_note(conv_id, "\n".join(lines))
    except Exception as e:
        print(f"[bulk-region] post_private_note failed for conv {conv_id}: {e}")
    try:
        await chatwoot.add_label(conv_id, NEEDS_REVIEW_UMBRELLA_LABEL)
    except Exception as e:
        print(f"[bulk-region] add_label({NEEDS_REVIEW_UMBRELLA_LABEL}) failed for conv {conv_id}: {e}")
    print(f"[bulk-region] conv {conv_id}: region unclear "
          f"({region} {rconf}%) — left in-channel for agent")
    return {"classified_email_type": "project_bulk_order", "region_review": True}


async def _resolve_category_decision(conv_id: int, category: str,
                                     sector: Optional[str] = None,
                                     vertical: Optional[str] = None,
                                     agent_name: str = "") -> dict:
    """Agent confirmed a category — run the real forward/route action for it
    and clear the pending flag. Returns a JSON-friendly dict for the endpoint.

    `agent_name` (the agent who confirmed, supplied by the Rails proxy from
    Current.user) is recorded in the audit note and the send is tagged
    `manually-sent` (not `auto-forwarded`) so agent-actioned conversations are
    distinguishable from fully-automatic ones."""
    conv = await chatwoot.get_conversation(conv_id)
    if not (conv.get("custom_attributes") or {}).get("pending_category_decision"):
        return {"resolved": False, "reason": "no_pending_category_decision"}

    rule = (classifier._ROUTING_RULES.get("categories") or {}).get(category)
    if not rule:
        return {"resolved": False, "reason": f"unknown_category:{category}"}

    # Bulk orders: the agent also picked the buyer sector → point the forward at
    # that sector's handler (copy the rule so the shared rules dict is untouched).
    chosen_sector = None
    if category == "project_bulk_order" and sector in ("government", "private"):
        sroute = (rule.get("sector_routing") or {}).get(sector) or {}
        rule = {
            **rule,
            "forward_to": sroute.get("forward_to") or rule.get("forward_to"),
            "cc":         sroute.get("cc") or rule.get("cc") or [],
        }
        chosen_sector = sector

    # Vertical-routed category: the agent picked the product line → point the
    # forward at that vertical's team (copy the rule so the shared dict is safe).
    chosen_vertical = None
    if vertical and (rule.get("vertical_routing") or {}).get(vertical):
        vroute = rule["vertical_routing"][vertical]
        rule = {
            **rule,
            "forward_to": vroute.get("forward_to") or rule.get("forward_to"),
            "cc":         vroute.get("cc") if vroute.get("cc") is not None
                          else (rule.get("cc") or []),
            "bcc":        vroute.get("bcc") if vroute.get("bcc") is not None
                          else (rule.get("bcc") or []),
            "include_customer_in_cc": vroute.get(
                "include_customer_in_cc", rule.get("include_customer_in_cc", False)),
            "share_executive_email": vroute.get("share_executive_email", False),
        }
        chosen_vertical = vertical

    sender       = (conv.get("meta") or {}).get("sender") or {}
    sender_email = sender.get("email") or ""
    sender_name  = sender.get("name") or ""
    messages     = await chatwoot.get_conversation_messages(conv_id)
    content      = _first_incoming_content(messages)
    additional   = conv.get("additional_attributes") or {}
    subject      = (additional.get("mail_subject") or additional.get("subject")
                    or content[:80])

    category_result = {
        "category":   category,
        "action":     rule.get("action", "in_channel"),
        "confidence": 1.0,
        "reason":     "Confirmed by agent.",
        "rule":       rule,
    }
    if chosen_sector:
        category_result["sector"] = chosen_sector
        category_result["sector_confidence"] = 1.0
        category_result["sector_reason"] = "Confirmed by agent."
    if chosen_vertical:
        category_result["vertical"] = chosen_vertical
        category_result["vertical_confidence"] = 1.0
        category_result["vertical_reason"] = "Confirmed by agent."

    # Persist the agent's decision onto email_category_v2 — the CRM panel
    # gates its Create Deal button on the stored category, and the deal-owner
    # resolver trusts an agent-confirmed sector (confidence 1.0) so the agent
    # is never asked to pick government/private twice.
    try:
        existing_v2 = (conv.get("custom_attributes") or {}).get("email_category_v2") or {}
        v2_update = {**existing_v2, "category": category,
                     "display_name": rule.get("display_name") or category,
                     "confidence": 1.0, "reason": "Confirmed by agent."}
        if chosen_sector:
            v2_update.update({"sector": chosen_sector, "sector_confidence": 1.0,
                              "sector_reason": "Confirmed by agent."})
        if chosen_vertical:
            v2_update.update({"vertical": chosen_vertical, "vertical_confidence": 1.0,
                              "vertical_reason": "Confirmed by agent."})
        await chatwoot.merge_custom_attributes(
            conv_id, {"email_category_v2": v2_update})
    except Exception as e:
        print(f"[category-decision] email_category_v2 merge failed: {e}")

    # Carry the spam/intent label (automated / promotional / …) through so the
    # action layer can suppress the customer acknowledgment for automated mail
    # on the agent-confirmed path too — not just the auto path.
    email_category = (conv.get("custom_attributes") or {}).get("email_category") or ""

    # The category decision itself is now handled → drop the agent-needed marker.
    # _phase2_execute_actions below RE-flags it only when the confirmed category
    # is a deal vertical (Create Deal still pending) or a paused ticket, so a
    # plain routed email leaves the section while a deal lead stays in it.
    await _clear_agent_needed(conv_id, conv)

    action_section = []
    try:
        action_section = await _phase2_execute_actions(
            conv_id=conv_id, category_result=category_result, rule=rule,
            sender_name=sender_name, sender_email=sender_email,
            original_content=content, original_subject=subject or "",
            manual=True, email_category=email_category,
        )
    except Exception as e:
        print(f"[category-decision] action layer failed for conv {conv_id}: {e}")
        action_section = [f"⚠️ Action layer error: `{e}`"]

    display = rule.get("display_name") or category
    by = agent_name.strip() if agent_name and agent_name.strip() else "an agent"
    note = [f"✅ **Marked as {display} by {by}**"]
    if action_section:
        note.append("")
        note.extend(action_section)
    try:
        await chatwoot.post_private_note(conv_id, "\n".join(note))
        await chatwoot.add_label(conv_id, category.replace("_", "-"))
        # Agent-actioned → goes in the "Manually sent" sidebar view (not
        # auto-forwarded). Applied here too so in-channel categories (which
        # don't forward) still land in the view.
        await chatwoot.add_label(conv_id, "manually-sent")
        await chatwoot.remove_label(conv_id, NEEDS_REVIEW_UMBRELLA_LABEL)  # resolved
        team_id = rule.get("team_id")
        if team_id:
            await chatwoot.assign_team(conv_id, int(team_id))
    except Exception as e:
        print(f"[category-decision] post-confirm surfacing failed: {e}")

    try:
        await chatwoot.merge_custom_attributes(
            conv_id, {"pending_category_decision": None})
    except Exception as e:
        print(f"[category-decision] failed to clear pending flag: {e}")

    print(f"[category-decision] conv {conv_id}: confirmed → {category}")
    return {"resolved": True, "category": category}


_ESCALATION_LABEL_PRETTY = {
    "legal_or_compliance": "Legal / compliance",
    "hr_sensitive":        "HR-sensitive",
    "financial_dispute":   "Financial dispute",
    "brand_or_contract":   "Brand / contract",
    "team_legal":          "Legal / compliance",
    "team_hr":             "HR-sensitive",
    "team_marketing":      "Brand / contract",
    "team_support":        "Support",
    "manual_handoff":      "Manual handoff",
}


def _format_attach_comment(conv_id: int,
                           escalation_label: str,
                           summary: Optional[dict],
                           messages: Optional[list]) -> str:
    """Render the Zoho comment body for the 'attach to existing ticket' path.

    Visual style mirrors the AI-generated summary that already appears as the
    ticket's first thread — bulleted sections with bold field labels — so an
    agent reading the ticket sees a consistent layout."""
    conv_url = (
        f"{config.CHATWOOT_PUBLIC_URL.rstrip('/')}"
        f"/app/accounts/{config.CHATWOOT_ACCOUNT_ID}/conversations/{conv_id}"
    )
    label_pretty = _ESCALATION_LABEL_PRETTY.get(
        escalation_label, escalation_label.replace("_", " ").title()
    )

    parts = [
        "<p><b>📨 Another conversation attached from Chatwoot</b></p>",
        "<ul>",
        f"<li><b>Source:</b> "
        f"<a href='{html.escape(conv_url)}'>Open conversation #{conv_id} in Chatwoot ↗</a></li>",
        f"<li><b>Escalation type:</b> {html.escape(label_pretty)}</li>",
        "</ul>",
    ]

    if summary and (summary.get("summary") or summary.get("customer_goal") or summary.get("next_step")):
        parts.append("<p><b>📋 Summary (AI-generated)</b></p><ul>")
        if summary.get("summary"):
            parts.append(f"<li><b>What happened:</b> {html.escape(summary['summary'])}</li>")
        if summary.get("customer_goal"):
            parts.append(f"<li><b>Customer wants:</b> {html.escape(summary['customer_goal'])}</li>")
        if summary.get("next_step"):
            parts.append(f"<li><b>Suggested next step:</b> {html.escape(summary['next_step'])}</li>")
        parts.append("</ul>")

    if messages:
        recent = messages[-6:]
        parts.append("<p><b>💬 Recent messages</b></p>")
        for m in recent:
            role = "Customer" if m.get("message_type") in (0, "incoming") else "Agent"
            body = _format_message_body((m.get("content") or "").strip())
            if not body:
                continue
            # Each message as its own block: bold role on the first line,
            # then the body (with newlines preserved as <br/>) on the next.
            # Lighter visual frame via blockquote — Zoho's editor renders it
            # with a subtle left indent which separates the messages nicely.
            parts.append(
                f"<blockquote><b>{role}:</b><br/>{body}</blockquote>"
            )

    return "\n".join(parts)


def _format_message_body(content: str, max_len: int = 1000) -> str:
    """Render a single message body for the Zoho comment.

    - Strips a leading 'Subject: ...' line that Chatwoot prefixes onto
      outgoing email replies — that's email metadata, not body content,
      and embedding it in the comment text reads as noise.
    - Preserves paragraph breaks (\\n) as <br/> — HTML collapses raw
      newlines to spaces otherwise, which is what made the original
      formatting wall-of-text-y.
    - Truncates at a word boundary near max_len with an ellipsis so we
      don't cut mid-word.
    Returns '' for content that is empty after stripping."""
    s = content.strip()
    if not s:
        return ""
    # Strip a leading "Subject: …\n" line if present.
    if s.lower().startswith("subject:"):
        nl = s.find("\n")
        if nl == -1:
            # whole content is just a subject — nothing useful for the body
            return ""
        s = s[nl + 1:].lstrip()
    # Truncate cleanly at the nearest space before max_len.
    if len(s) > max_len:
        cut = s.rfind(" ", 0, max_len)
        s = s[:cut if cut > 0 else max_len].rstrip() + "…"
    return html.escape(s).replace("\n", "<br/>")


# ── Phase 2A: dry-run preview of the auto-acknowledge / auto-forward flow ─
# Phase 2A is the "say what we'd do, don't actually do it" step between the
# Phase 1 categorizer (observe-only) and the Phase 2B action layer (which
# actually sends emails). It renders:
#
#   - The acknowledgment template that would go to the customer, with
#     the contact's real name substituted (defeats the [Customer's Name]
#     placeholder bug we already fixed on the Copilot side).
#   - For `forward` categories: the routing destination (TO + CC + BCC)
#     and whether the customer would be CC'd, all from the YAML rule.
#
# The result is appended to the categorizer's existing private note so
# agents can sanity-check the plan on real-world emails before we flip
# PHASE_2_DRY_RUN=false and the bridge starts sending.

# Phase 2 behavioural switch.
#   true  (default) — dry-run: render a private-note preview of what
#                     would be sent, nothing actually goes out.
#   false           — Phase 2B: bridge actually sends the customer
#                     acknowledgment + (for forward categories) the
#                     forwarded email to the department address. The
#                     private note shifts to a short "action taken"
#                     audit summary instead of the dry-run preview.
_PHASE_2_DRY_RUN = os.environ.get("PHASE_2_DRY_RUN", "true").lower() != "false"

# Customer-acknowledgment gate (independent of the dry-run flag above).
#   true            — bridge sends the templated acknowledgment to the
#                     customer (the existing behaviour from the spec).
#   false (default) — bridge SKIPS the acknowledgment entirely. Forwards
#                     to departments still run when in non-dry-run mode.
# Set as a separate flag so the prod test phase can run forwards without
# emailing real customers, then flip ack on later without a redeploy.
_EMAIL_CUSTOMER_ACK_ENABLED = (
    os.environ.get("EMAIL_CUSTOMER_ACK_ENABLED", "false").lower() == "true"
)

# LOCAL TESTING ONLY: when set to an address, EVERY team forward (any category,
# vertical, sector, region, or location route) is redirected to this one inbox,
# so a local run never emails a real department. Team Cc/Bcc are dropped; the
# customer Cc (a real test sender) is kept. UNSET in production — leave the env
# var out and forwards go to the real configured recipients.
_LOCAL_FORWARD_OVERRIDE = os.environ.get("LOCAL_FORWARD_OVERRIDE", "").strip()

# Sender local-parts that mark machine-generated / transactional mail (OTPs,
# shipping/security notifications, third-party system emails). There's no human
# on the other end, so we must NEVER send a customer acknowledgment back to
# them (it's pointless and can bounce or loop). Used as a deterministic backstop
# alongside the classifier's "automated" label — it catches no-reply senders the
# LLM occasionally mislabels as legitimate.
_NO_REPLY_SENDER_TAGS = (
    "no-reply", "noreply", "no_reply", "donotreply", "do-not-reply", "do_not_reply",
    "mailer-daemon", "mailerdaemon", "postmaster", "bounce", "notification",
    "notifications", "alerts", "no.reply", "automated", "auto-confirm", "otp",
)


def _is_no_reply_sender(email: str) -> bool:
    """True when the sender address looks like an automated / no-reply mailbox."""
    local = (email or "").split("@", 1)[0].lower()
    return any(tag in local for tag in _NO_REPLY_SENDER_TAGS)


# Categories we never send a customer acknowledgment for. general_information
# is a pure FYI — the customer isn't waiting on a routed reply, so a "we've
# received your message" ack adds noise without value.
_NO_ACK_CATEGORIES = {"general_information"}


def _resolve_customer_name(sender_name: str, sender_email: str) -> str:
    """Return a name suitable for substituting into '{customer_name}' in an
    acknowledgment template. Falls back through name → email-local-part →
    'there', so we NEVER produce 'Dear [Customer Name],' literally."""
    name = (sender_name or "").strip()
    if name:
        return name
    if sender_email and "@" in sender_email:
        local = sender_email.split("@", 1)[0]
        # Light tidy: a-bc.de → "A-bc De"; keeps it human-ish for greetings.
        cleaned = local.replace(".", " ").replace("_", " ").strip()
        if cleaned:
            return cleaned.title()
    return "there"


def _resolve_acknowledgment_template(category: str) -> Optional[dict]:
    """Look up which template applies to this category via the YAML's
    acknowledgment_template_for map. Returns the {subject, body} dict
    (or None if no template / templates section missing)."""
    rules     = classifier._ROUTING_RULES or {}
    templates = rules.get("templates") or {}
    mapping   = rules.get("acknowledgment_template_for") or {}
    key       = mapping.get(category) or mapping.get("fallback")
    if not key:
        return None
    return templates.get(key)


def _append_executive_email(ack_body: str, forward_to: str) -> str:
    """Append a 'connect with the team directly' line naming the handling team's
    email address — used for categories/verticals flagged share_executive_email
    (the client's Email-Keywords "share internal team info = YES" rows). The team
    address is the rule's forward target; the first address is used when several."""
    addr = (forward_to or "").split(",")[0].strip()
    if not addr:
        return ack_body
    return (ack_body.rstrip() +
            f"\n\nFor quicker resolution, you may also connect with our team "
            f"directly at {addr}.")


def _build_forward_ack(customer_name: str, rule: dict) -> str:
    """The customer acknowledgment for a FORWARDED email, built dynamically from
    the resolved routing rule — department = its `display_name`, direct contact =
    the team we forward to (`forward_to`, its To address). Because `rule` comes
    from the live rules (YAML ⊕ the UI override), this covers any category the
    client adds via the Routing Config screen with NO per-category template.
    Whenever an ack is sent we always share that To email; suppressing the ack
    for a category is a separate decision handled by its `acknowledge_customer`
    toggle (which stops this from running at all)."""
    dept = (rule.get("display_name") or "concerned").strip()
    email = ((rule.get("forward_to") or "").split(",")[0]).strip()
    if email:
        shared = (f"Your request has been shared with our {dept} Team. For "
                  f"quicker resolution, kindly connect with them directly at "
                  f"{email}, and they will assist you further.")
    else:
        shared = (f"Your request has been shared with our {dept} Team. A "
                  "representative will reach out to you shortly to assist you "
                  "further.")
    return (f"Dear {customer_name},\n\n"
            "Thank you for reaching out to us.\n\n"
            f"{shared}\n\n"
            "We appreciate your patience and look forward to assisting you.\n\n"
            "Best regards,\nTeam Durian")


def _append_ticket_reference(ack_body: str, ticket_number: str) -> str:
    """Append the Zoho ticket number as a footer on the customer complaint
    acknowledgment so they have a reference for any future correspondence.

    Plain-text footer after the signature — standard support-desk style, and
    robust to template wording changes (no fragile signature surgery). Only
    used on the complaint path, and only when a ticket was actually created."""
    return (ack_body.rstrip() +
            f"\n\nYour complaint reference number is #{ticket_number}. "
            f"Please quote this number in any future correspondence about "
            f"this complaint.")


async def _send_complaint_reference_ack(conv_id: int, sender_email: str,
                                        customer_name: str,
                                        ticket_number: Optional[str]) -> None:
    """Send the customer a short follow-up carrying their Zoho ticket number.

    Used when a PAUSED complaint is resolved via the agent decision panel
    (create-new or attach): the customer already got the "forwarded to our
    team" ack at pause time — before any ticket existed — so the number is
    delivered here, once it's known. (The auto-create path embeds the number
    in the first ack instead, so this only covers the dedup-pause case.)

    Gated on EMAIL_CUSTOMER_ACK_ENABLED — the same flag as the primary ack —
    and scoped by the caller to the complaint label only. Best-effort: a send
    failure logs but never breaks the agent's decision."""
    if not _EMAIL_CUSTOMER_ACK_ENABLED or not sender_email or not ticket_number:
        return
    body = (
        f"Dear {customer_name},\n\n"
        f"Thank you for the details. Your complaint has been forwarded to our "
        f"support team and is being tracked under reference number "
        f"#{ticket_number}. Please quote this number in any future "
        f"correspondence about this complaint.\n\n"
        f"Regards,\nTeam Durian"
    )
    try:
        await chatwoot.send_outgoing_message(conv_id, body, to_emails=sender_email)
        print(f"[zoho-dedup] conv {conv_id}: reference #{ticket_number} ack "
              f"sent to {sender_email}")
    except Exception as e:
        print(f"[zoho-dedup] reference ack send failed for conv {conv_id}: {e}")


async def _send_forwarder_confirmation(conv_id: int, forwarder_email: str,
                                       forwarder_name: str, customer_name: str,
                                       category_display: str,
                                       rule: Optional[dict]) -> None:
    """Email a whitelisted staff forwarder (FORWARD_CONFIRM_SENDERS) to confirm
    their forwarded customer mail was logged + routed. Plain text (email has no
    markdown). Best-effort — a failure never affects the customer-facing flow.
    The conversation contact is still the forwarder, but we address it explicitly
    via to_emails so it can't accidentally go to the substituted customer."""
    team = (rule or {}).get("display_name") or category_display or "the concerned"
    fwd_addr = (((rule or {}).get("forward_to") or "").split(",")[0]).strip()
    at_team = f" ({fwd_addr})" if fwd_addr else ""
    greeting = forwarder_name.split()[0] if forwarder_name.strip() else "there"
    for_customer = f" from {customer_name}" if customer_name else ""
    body = (
        f"Hi {greeting},\n\n"
        f"Thanks for forwarding this. We've logged the customer's email{for_customer}, "
        f"categorised it as \"{category_display}\", and routed it to our {team} team{at_team}, "
        f"who will follow up with the customer. An acknowledgement has also been sent "
        f"to the customer.\n\n"
        f"No further action is needed from you.\n\n"
        f"Regards,\nTeam Durian (ORM)"
    )
    try:
        await chatwoot.send_outgoing_message(conv_id, body, to_emails=forwarder_email)
        print(f"[fwd] conv {conv_id}: confirmation sent to forwarder {forwarder_email}")
    except Exception as e:
        print(f"[fwd] conv {conv_id}: forwarder confirmation failed: {e}")


async def _create_or_pause_zoho_ticket(conv_id: int,
                                       data: dict,
                                       sender_email: str,
                                       escalation_label: str) -> tuple[Optional[str], Optional[dict]]:
    """Dedup-aware Zoho ticket creation. If the contact already has open
    tickets, pause for an agent decision (the ticket-dedup feature); else
    create a fresh ticket and surface it in Chatwoot. Returns
    (zoho_ticket_id, pending_decision). Best-effort — never raises.

    Factored out of handle_message_created so the new 13-category flow can
    request a ticket for complaint / legal_complaint categories without
    duplicating the dedup logic."""
    zoho_ticket = None
    pending_decision = None
    open_tickets = []
    if sender_email:
        try:
            open_tickets = await zoho.search_open_tickets_by_email(sender_email, limit=5)
        except Exception as e:
            print(f"[zoho-dedup] open-ticket lookup failed for {sender_email!r}: {e}")

    if open_tickets or config.ZOHO_TICKET_REQUIRE_APPROVAL:
        why = "approval required" if config.ZOHO_TICKET_REQUIRE_APPROVAL \
            else f"{len(open_tickets)} open ticket(s) for {sender_email!r}"
        print(f"[zoho] conv {conv_id}: pausing auto-create ({why})")
        await _pause_for_agent_decision(
            conv_id=conv_id, sender_email=sender_email,
            escalation_label=escalation_label, candidates=open_tickets,
        )
        pending_decision = {"candidates": [t["id"] for t in open_tickets],
                            "source": escalation_label}
    else:
        try:
            messages, summary = await _ticket_context(conv_id)
            ticket = await zoho.create_ticket(
                data, messages=messages, summary=summary,
                priority=_priority_from_label(escalation_label),
            )
            zoho_ticket = ticket.get("id")
            print(f"[zoho] ticket created for conv {conv_id}: {zoho_ticket}")
            await _surface_ticket_in_chatwoot(conv_id, ticket, source=f"auto_{escalation_label}")
        except Exception as e:
            print(f"[zoho] ERROR creating ticket for conv {conv_id} "
                  f"(reason={escalation_label}): {e}")
    return zoho_ticket, pending_decision


# ── Zoho CRM Contact + Note ──────────────────────────────────────────────
def _crm_note_body(sender_name: str, sender_email: str,
                   subject: str, message_body: str,
                   category_display: str, conv_id: int,
                   ack_sent: bool) -> tuple[str, str]:
    """Build (title, body) for the Note attached to the CRM Contact.

    Sales reads notes in a compact side-panel; keep it human-readable, cite
    the source (Chatwoot), and always link back to the conversation so a
    salesperson can open the full thread with one click."""
    title = f"Enquiry: {(subject or '(no subject)').strip()[:120]}"
    link  = (f"{config.CHATWOOT_PUBLIC_URL.rstrip('/')}"
             f"/app/accounts/{config.CHATWOOT_ACCOUNT_ID}/conversations/{conv_id}")
    lines = [
        f"Source:   Chatwoot ({category_display or 'Uncategorised'})",
        f"From:     {sender_name or sender_email or 'Unknown'} <{sender_email}>",
        f"Subject:  {subject or '(no subject)'}",
        f"Link:     {link}",
        "",
        "--- Customer message ---",
        (message_body or "").strip() or "(empty body)",
    ]
    if ack_sent:
        lines += ["", "--- Auto-acknowledgment sent ---",
                  "The customer has already received our standard "
                  "acknowledgment email."]
    return title, "\n".join(lines)


async def _resolve_crm_owner(message_body: str, subject: str,
                             sender_email: str) -> dict:
    """Auto Contact+Note owner for product / general / existing-order enquiries.

    Phase 1: the retail location matrix is PARKED, so these non-bulk, non-FHC,
    non-doors enquiries are assigned to the central hello@ inbox (the matrix's
    'Product Enquiry — nothing specified' fallback). Kept as a thin wrapper so
    _push_contact_and_note's call site is unchanged; when retail routing is
    turned on for Phase 2 this is where the location matrix comes back."""
    return _fallback_owner()


async def _push_contact_and_note(conv_id: int, sender_name: str,
                                 sender_email: str, subject: str,
                                 message_body: str, category_key: str,
                                 category_display: str,
                                 ack_sent: bool) -> str:
    """Best-effort: find/create the CRM Contact and attach a Note with the
    enquiry summary. Returns an audit line describing what happened.

    Location-gated (client rule): when crm_owner_routing is configured and the
    enquiry's location can't be determined, we do NOT tag CRM at all. When it
    resolves, the Contact is created under that location's owner.

    Idempotent via Chatwoot custom_attributes. Failures NEVER raise — CRM is
    downstream of the ack + forward path and must not block them."""
    if not config.ZOHO_CRM_ENABLED:
        return ""
    if not sender_email:
        return "ℹ️ CRM push skipped — no sender email to key a Contact on."

    # Location → owner. Client rule: no location = no CRM tag at all.
    # Franchise enquiries skip the location matrix — they always belong to
    # the dedicated franchise desk (crm_owner_routing_franchise).
    franchise = (classifier._ROUTING_RULES or {}).get("crm_owner_routing_franchise") or {}
    if category_key == "franchise_dealership" and franchise.get("owner_id"):
        owner = {"configured": True, "location": "franchise",
                 "owner_id":    str(franchise.get("owner_id")),
                 "owner_email": franchise.get("owner_email") or ""}
    else:
        owner = await _resolve_crm_owner(message_body, subject, sender_email)
    if owner.get("configured") and owner.get("location") is None:
        return ("ℹ️ CRM push skipped — location could not be determined "
                "(no CRM owner to route to).")
    owner_id    = owner.get("owner_id", "")
    owner_email = owner.get("owner_email", "")
    location    = owner.get("location") or ""
    owner_line  = (f"\n👤 CRM owner: {location} → {owner_email}"
                   if location else "")

    if config.ZOHO_CRM_DRY_RUN:
        return (f"🔍 CRM dry-run: would upsert Contact for {sender_email} + "
                f"attach a Note.{owner_line}")

    try:
        conv = await chatwoot.get_conversation(conv_id)
    except Exception as e:
        return f"⚠️ CRM push skipped — could not read conversation: {e}"

    custom_attrs = conv.get("custom_attributes") or {}
    existing_id  = custom_attrs.get("crm_contact_id") or ""

    # Contact — reuse existing if we've already pushed this conversation.
    contact_id = existing_id
    created    = False
    if not contact_id:
        try:
            contact_id, created = await zoho_crm.find_or_create_contact(
                sender_email, sender_name, owner_id=owner_id)
        except Exception as e:
            print(f"[crm] find_or_create_contact failed for {sender_email}: {e}")
            return f"⚠️ CRM Contact push failed: {e}"
        if not contact_id:
            return "⚠️ CRM Contact push skipped — no contact id returned."

    # Note — always attach a fresh one so the salesperson sees the LATEST
    # enquiry summary alongside any previous notes.
    title, body = _crm_note_body(sender_name, sender_email, subject,
                                 message_body, category_display, conv_id,
                                 ack_sent)
    try:
        await zoho_crm.create_note("Contacts", contact_id, title, body)
    except Exception as e:
        print(f"[crm] create_note failed for contact {contact_id}: {e}")
        if str(existing_id or "") != str(contact_id):
            await _remember_crm_contact_id(conv_id, contact_id)
        return f"⚠️ CRM Note attach failed (contact {contact_id} created): {e}"

    if str(existing_id or "") != str(contact_id):
        await _remember_crm_contact_id(conv_id, contact_id)
    link = zoho_crm.contact_url(contact_id)
    action = "created" if created else "reused"
    return (f"✅ CRM Contact {action} + note attached — "
            f"[View in Zoho CRM]({link}).{owner_line}")


async def _remember_crm_contact_id(conv_id: int, contact_id: str):
    """Stash crm_contact_id (+ the server-derived deep link) on the
    conversation so re-runs reuse it and the sidebar panel links to the right
    CRM data center — the panel must not guess the UI domain client-side
    (Desk is on .in, Durian's CRM on .com)."""
    try:
        await chatwoot.merge_custom_attributes(
            conv_id, {"crm_contact_id": contact_id,
                      "crm_contact_url": zoho_crm.contact_url(contact_id)})
    except Exception as e:
        print(f"[crm] merge crm_contact_id failed for conv {conv_id}: {e}")


# Ticket references customers quote in their emails: "ticket 253",
# "complaint no. 253", "ref #253", "case id: 253", or a bare "#253".
# Keyword-anchored so order/invoice numbers don't false-positive; the bare-#
# form is filtered against money-ish prefixes below. Every extracted number
# is validated by an actual Zoho lookup, so a stray match costs one API call
# and resolves to nothing — precision here only needs to be "good enough".
_TICKET_REF_KEYWORD_RE = re.compile(
    r"\b(?:ticket|complaint|case|tkt|ref(?:erence)?)\s*"
    r"(?:no\.?|number|id)?\s*[#:]?\s*(?:is|was)?\s*(\d{2,10})\b", re.I)
_TICKET_REF_HASH_RE = re.compile(r"(?<![\w&])#\s?(\d{2,10})\b")
_NOT_TICKET_PREFIXES = re.compile(
    r"\b(?:order|invoice|payment|txn|transaction|awb|tracking|model|item)"
    r"[\s:]*$", re.I)


def _extract_ticket_refs(text: str, cap: int = 3) -> list[str]:
    """Pull candidate Zoho ticket numbers a customer quoted in their message.
    Order-preserving, deduped, capped — the caller validates each against
    Zoho, so this only has to avoid drowning it in obvious non-tickets."""
    refs: list[str] = []
    text = text or ""
    for m in _TICKET_REF_KEYWORD_RE.finditer(text):
        refs.append(m.group(1))
    for m in _TICKET_REF_HASH_RE.finditer(text):
        # A bare "#102215" right after "Order" is an order number, not a
        # ticket — check the few words before the hash.
        if not _NOT_TICKET_PREFIXES.search(text[max(0, m.start() - 16):m.start()]):
            refs.append(m.group(1))
    seen: set[str] = set()
    out = [r for r in refs if not (r in seen or seen.add(r))]
    return out[:cap]


async def _gather_ticket_candidates(sender_email: str, subject: str,
                                    body: str) -> tuple[list[dict], bool]:
    """Collect existing tickets that make auto-creating a new one a duplicate
    risk, from three independent signals:

      1. referenced    — ticket numbers quoted in the message ("#253"),
                         any status: quoting a closed ticket usually means
                         "my issue came back", which the agent must see.
                         Checked FIRST so it wins the label and ordering — a
                         customer who names a ticket is talking about THAT
                         ticket, so it must not hide behind a "same contact"
                         tag or fall off the end of the cap.
      2. same contact  — open tickets under the sender's email
      3. similar content — open tickets whose description matches the
                         message keywords (catches the same complaint
                         re-sent from a DIFFERENT email address)

    Each candidate carries a `match` reason so the agent panel / private note
    can say WHY it surfaced. Deduped by id, referenced-first, capped at 5.

    Returns (candidates, referenced_present). `referenced_present=True` means
    the customer named a real existing ticket → the caller offers attach-only
    (creating a brand-new duplicate is never right when they've pointed at an
    existing ticket)."""
    candidates: list[dict] = []
    seen: set[str] = set()

    def _add(tickets: list[dict], reason: str) -> None:
        for t in tickets or []:
            tid = str(t.get("id"))
            if tid in seen:
                continue
            seen.add(tid)
            candidates.append({**t, "match": reason})

    referenced_present = False
    for ref in _extract_ticket_refs(f"{subject}\n{body}"):
        try:
            t = await zoho.get_ticket_by_number(ref)
        except Exception as e:
            print(f"[zoho-dedup] ref #{ref} lookup failed: {e}")
            continue
        if t:
            referenced_present = True
            _add([t], f"#{ref} referenced in message")
        else:
            print(f"[zoho-dedup] message mentions #{ref} but no such ticket — ignoring")

    if sender_email:
        try:
            _add(await zoho.search_open_tickets_by_email(sender_email, limit=5),
                 "same contact")
        except Exception as e:
            print(f"[zoho-dedup] open-ticket lookup failed for {sender_email!r}: {e}")

    try:
        _add(await zoho.search_tickets_by_content(subject, body, limit=3),
             "similar content")
    except Exception as e:
        print(f"[zoho-dedup] content search failed: {e}")

    return candidates[:5], referenced_present


async def _maybe_create_complaint_ticket(conv_id: int, sender_name: str,
                                         sender_email: str,
                                         subject: str = "",
                                         body: str = "", *,
                                         sender_phone: str = "",
                                         contact_id=None,
                                         details: Optional[dict] = None
                                         ) -> tuple[list[str], bool, Optional[dict]]:
    """For product `complaint` emails: auto-create a Zoho Desk ticket assigned
    to the client's customersupport agent — in ADDITION to the email forward.

    Fully automatic: bypasses ZOHO_TICKET_REQUIRE_APPROVAL (this is a
    dedicated, client-requested auto path, not the escalation flow). Assigned to
    COMPLAINT_TICKET_OWNER_DESK_ID (empty → unassigned). Best-effort — any
    failure logs and returns an audit line; it never blocks the forward.

    Dedup: pause for the agent decision instead of auto-creating whenever
    _gather_ticket_candidates finds a duplicate risk — the sender's own open
    tickets, a ticket number quoted in the message (even from a different
    email address), or an open ticket with matching content (same complaint
    re-sent from another address). The approval-gate bypass above only
    applies when there is nothing to duplicate.

    Returns (audit_lines, paused, ticket): `paused=True` means a decision is
    pending and the caller must NOT auto-resolve the conversation — a resolved
    conv drops out of the open queue, and the pending decision would sit unseen
    until the customer complains a third time. `ticket` is the created Zoho
    ticket dict when one was auto-created (None on the paused / failed / disabled
    paths) so the caller can put its number in the customer acknowledgment."""
    if not config.COMPLAINT_AUTO_TICKET_ENABLED:
        return [], False, None
    candidates, referenced = await _gather_ticket_candidates(
        sender_email, subject, body)
    if candidates:
        reasons = ", ".join(sorted({c.get("match") or "?" for c in candidates}))
        print(f"[zoho] conv {conv_id}: pausing complaint auto-create "
              f"({len(candidates)} candidate(s): {reasons}"
              f"{'; attach-only' if referenced else ''})")
        await _pause_for_agent_decision(
            conv_id=conv_id, sender_email=sender_email,
            escalation_label="complaint", candidates=candidates,
            attach_only=referenced,
        )
        # When the customer named an existing ticket, this is a follow-up on
        # THAT ticket — attach, don't create a duplicate. Otherwise it's a
        # possible-duplicate judgement call (attach vs create new).
        line = ("⏸️ Complaint references an existing Zoho ticket — attach this "
                "conversation to it (no new ticket needed); agent decision needed."
                if referenced else
                "⏸️ Complaint ticket paused — possibly duplicate of existing "
                "Zoho ticket(s); agent decision needed (attach vs create new).")
        return [line], True, None
    try:
        assignee_id = config.COMPLAINT_TICKET_OWNER_DESK_ID or None
        messages, summary = await _ticket_context(conv_id)
        # Structured slots gathered by the complaint-details gate (order id /
        # phone / reason) → surfaced at the top of the ticket for support.
        complaint_details = None
        try:
            conv_now = await chatwoot.get_conversation(conv_id)
            complaint_details = (conv_now.get("custom_attributes") or {}).get("complaint_details") or None
        except Exception:
            pass
        if details:      # chat complaints: what the agent gathered (phone / issue)
            complaint_details = {**(complaint_details or {}),
                                 **{k: v for k, v in details.items() if v}}
        # Chat customers usually have no email: the phone and the Chatwoot
        # contact id keep each one its own Desk contact (without the id every
        # one became "chatwoot-unknown@noreply.local").
        sender = {"name": sender_name, "email": sender_email}
        if sender_phone:
            sender["phone_number"] = sender_phone
        if contact_id:
            sender["id"] = contact_id
        payload = {"conversation": {"id": conv_id, "meta": {"sender": sender}}}
        ticket = await zoho.create_ticket(
            payload, messages=messages, summary=summary,
            assignee_id=assignee_id, complaint_details=complaint_details)
        ticket_id = ticket.get("id")
        print(f"[zoho] complaint ticket created for conv {conv_id}: "
              f"{ticket_id} assignee={assignee_id or '(none)'}")
        await _surface_ticket_in_chatwoot(conv_id, ticket, source="auto_complaint")
        who = f" → assigned to agent {assignee_id}" if assignee_id \
            else " (unassigned — no owner configured)"
        return [f"🎫 Zoho Desk complaint ticket created{who}."], False, ticket
    except Exception as e:
        print(f"[zoho] complaint ticket failed for conv {conv_id}: {e}")
        return [f"⚠️ Complaint ticket could not be created: {e}"], False, None


async def _agent_complaint_ticket(conv_id: int, conv: dict, details: str = "",
                                  phone: str = "") -> dict:
    """Zoho Desk ticket for a complaint / service request the AI agent hands
    over on WhatsApp, Instagram / Facebook DMs or the website — the same
    automatic, support-assigned ticket an email complaint gets (conv 12622: a
    damaged chair delivery on WhatsApp never got a ticket). Registered as
    social_agent.complaint_ticket_hook. One ticket per complaint: a ticket
    already raised in this chat within COMPLAINT_REFORWARD_DAYS is reused.
    Returns {"ticket": dict|None, "number": str, "paused": bool, "reused": bool}.
    Best-effort: never raises."""
    out = {"ticket": None, "number": "", "paused": False, "reused": False}
    if not (config.SOCIAL_COMPLAINT_TICKET_ENABLED and config.COMPLAINT_AUTO_TICKET_ENABLED):
        return out
    try:
        existing = ((conv.get("custom_attributes") or {}).get("zoho_tickets") or [])
        head = existing[0] if existing else {}
        if head.get("id") and partnership_forward._recent(
                head.get("created_at"), config.COMPLAINT_REFORWARD_DAYS):
            return {**out, "number": str(head.get("number") or ""), "reused": True}
        sender = (conv.get("meta") or {}).get("sender") or {}
        phone = phone or sender.get("phone_number") or ""
        # The product behind any item code the customer sent (ISS-647).
        product = ""
        try:
            said = "\n".join(str(m.get("content") or "")
                             for m in await chatwoot.get_conversation_messages(conv_id)
                             if m.get("message_type") in (0, "incoming"))
            product = "; ".join(item_codes.describe(h) for h in item_codes.find(f"{said}\n{details}"))
        except Exception:
            pass
        _lines, paused, ticket = await _maybe_create_complaint_ticket(
            conv_id, sender.get("name") or "", sender.get("email") or "",
            subject="", body=details or "", sender_phone=phone,
            contact_id=sender.get("id"),
            details={"phone": phone, "reason": (details or "")[:500],
                     **({"product": product} if product else {})})
    except Exception as e:  # noqa: BLE001
        print(f"[zoho] agent complaint ticket failed for conv {conv_id}: {e}")
        return out
    number = str((ticket or {}).get("ticketNumber") or (ticket or {}).get("ticket_number") or "")
    return {**out, "ticket": ticket, "number": number, "paused": paused}


social_agent.complaint_ticket_hook = _agent_complaint_ticket


async def _add_files_to_complaint(ticket: dict, conv_id: int, docs: list,
                                  attachments: list) -> bool:
    """A file the customer sent in the chat after their complaint ticket was
    raised goes onto that Zoho Desk ticket: the file itself, plus a comment
    with what was read from it and a link to the chat (ISS-858). Registered as
    social_agent.complaint_files_hook. True when the comment was added."""
    ticket_id = str(ticket.get("id") or "")
    if not ticket_id:
        return False
    uploaded = []
    for att in attachments[:5]:
        try:
            data, mime = await document_extractor._download(att.get("data_url") or "")
            if not data or len(data) > document_extractor.MAX_ATTACHMENT_BYTES:
                continue
            name = (att.get("file_name") or att.get("data_url") or "file").split("/")[-1]
            name = name.split("?")[0] or "file"
            await zoho.upload_ticket_attachment(ticket_id, name, data, mime or
                                                "application/octet-stream")
            uploaded.append(name)
        except Exception as e:  # noqa: BLE001
            print(f"[zoho] file upload to ticket {ticket_id} failed for conv {conv_id}: {e}")
    read = "".join(f"<li>{html.escape(chat_invoice.facts(d))}</li>" for d in docs)
    link = (f"{config.CHATWOOT_PUBLIC_URL.rstrip('/')}/app/accounts/"
            f"{config.CHATWOOT_ACCOUNT_ID}/conversations/{conv_id}")
    body = ("<p>The customer shared " + (f"{len(attachments)} file(s)" if attachments
                                         else "a file") + " in the chat.</p>"
            + (f"<ul>{read}</ul>" if read else "")
            + (f"<p>Attached here: {html.escape(', '.join(uploaded))}</p>" if uploaded
               else "<p>Open the chat to see the file.</p>")
            + f'<p><a href="{link}">Open the conversation in ORM</a></p>')
    try:
        await zoho.add_comment_to_ticket(ticket_id, body)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[zoho] complaint file comment failed for conv {conv_id}: {e}")
        return bool(uploaded)


social_agent.complaint_files_hook = _add_files_to_complaint


# ── BMS order lookup (existing_order_enquiry flow) ─────────────────────────
# When a customer emails about an existing order, the bridge tries to fetch
# their order(s) from BMS and DRAFTS everything for the agent — the order
# snapshot + a suggested customer reply land in a private note, and a label
# marks the conversation ready. NOTHING is auto-sent (testing phase; also,
# BMS returns orders for whatever phone you query — see bms.py — so a human
# must always verify the match before replying).
#
# Identifier priority (client's flow): order id in the email → lookup by id;
# else phone (email text, then the Chatwoot contact) → lookup by phone; else
# draft a "please share your order no. / phone / purchase location" ask and
# set `pending_order_lookup` so the customer's reply re-enters this flow
# (handle_message_created checks the attribute BEFORE the already-classified
# guard). Capped at ORDER_LOOKUP_MAX_ASKS so it can never nag forever.

ORDER_REPLY_READY_LABEL   = "order-reply-ready"
ORDER_DETAILS_NEEDED_LABEL = "order-details-needed"

# Order ids are 4-8 digits, quoted as "D#75833", "#75833" or keyword-anchored
# ("order no. 75833"). The 8-digit cap plus the phone pattern below keeps a
# 10-digit mobile number from being read as an order id and vice versa.
_ORDER_ID_KEYWORD_RE = re.compile(
    r"\b(?:order|ord)\s*(?:id|no\.?|number)?\s*[#:]?\s*(?:is|was)?\s*"
    r"D?#?\s*(\d{4,8})\b", re.I)
_ORDER_ID_DHASH_RE = re.compile(r"\bD#\s*(\d{4,8})\b", re.I)
# Indian mobile: optional +91/91/0 prefix, 10 digits starting 6-9, separators
# tolerated between digits ("70630 65631", "70630-65631").
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?([6-9](?:[\s-]?\d){9})(?!\d)")


def _extract_order_ids(text: str, cap: int = 3) -> list[str]:
    refs: list[str] = []
    for rx in (_ORDER_ID_DHASH_RE, _ORDER_ID_KEYWORD_RE):
        refs += [m.group(1) for m in rx.finditer(text or "")]
    seen: set[str] = set()
    return [r for r in refs if not (r in seen or seen.add(r))][:cap]


def _extract_phones(text: str, cap: int = 3) -> list[str]:
    phones: list[str] = []
    for m in _PHONE_RE.finditer(text or ""):
        digits = re.sub(r"\D", "", m.group(1))
        if len(digits) == 10:
            phones.append(digits)
    seen: set[str] = set()
    return [p for p in phones if not (p in seen or seen.add(p))][:cap]


def _format_order_snapshot(orders: list[dict]) -> str:
    """Markdown block for the private note: what BMS knows, agent-readable."""
    lines = []
    for o in orders:
        head = f"**{o.get('order_number') or o.get('order_id')}** — {o.get('status') or '?'}"
        if o.get("created_date"):
            head += f" · placed {o['created_date']}"
        if o.get("payment_method"):
            head += f" · {o['payment_method']}"
        lines.append(f"- {head}")
        for it in o.get("items") or []:
            qty = f" × {it['quantity']}" if it.get("quantity") else ""
            lines.append(f"  - {it.get('name') or '?'} ({it.get('sku')}){qty}")
        place = ", ".join(x for x in (o.get("delivery_city"), o.get("delivery_state")) if x)
        money = f"₹{o['gross_amount']}" if o.get("gross_amount") else ""
        if o.get("paid_amount"):
            money += f" (paid ₹{o['paid_amount']})"
        tail = " · ".join(x for x in (f"deliver to {place}" if place else "",
                                      money,
                                      f"delivery {o['delivery_date']}" if o.get("delivery_date") else "",
                                      f"under {o['customer_name']}" if o.get("customer_name") else ""
                                      ) if x)
        if tail:
            lines.append(f"  - {tail}")
    return "\n".join(lines)


# Single "ask for details" email — used whenever we do NOT yet have a verified
# order id + phone (one/both missing, or the two didn't match an order). It
# carries NO order data, so it is safe to auto-send. {needed} lists exactly
# what's still required (client rule: BOTH the order number AND the registered
# phone are mandatory before any order detail is shared — a safety measure).
_ASK_DETAILS_TEMPLATE = """Dear {customer_name},

Thank you for reaching out to Durian.

For your security, we can look up your order only once we have BOTH of the following:
{needed}

Kindly reply with these details and we'll share your order status right away.

Regards,
Team Durian"""

# Shorter, DM-friendly variant for Instagram / Facebook order enquiries (the
# agent sends this from the card). Same {needed} slot as the email template.
_ASK_DETAILS_TEMPLATE_SOCIAL = """Hi {customer_name}, thanks for reaching out to Durian! 🙏

To check your order status, could you please share:
{needed}

Just reply here with these and we'll pull up your order right away."""

# Used when the customer DID give an order number AND phone but they couldn't be
# verified (order not found, or phone doesn't match that order). We deliberately
# reveal NOTHING about which one is wrong / whether the order exists (client
# safety rule) — just ask them to double-check both, so it doesn't read like the
# earlier "please share" ask they already answered.
_ASK_VERIFY_FAILED_TEMPLATE = """Dear {customer_name},

Thank you for those details. We're sorry, but we couldn't verify them against our records.

Could you please double-check your order number and the phone number registered with that order, and reply again? Both need to match for us to pull up your order.

Regards,
Team Durian"""

_ASK_VERIFY_FAILED_TEMPLATE_SOCIAL = """Hi {customer_name}, thanks for those details! 🙏

We couldn't verify them against our records, though. Could you please double-check your order number and the phone number registered with that order, and reply again? Both need to match for us to pull up your order."""

_ORDER_NO_LINE = "Your order number (it looks like D#12345)"
_PHONE_LINE    = "The phone number used at the time of purchase"


def _needed_details(have_id: bool, have_phone: bool) -> str:
    """Bulleted list of the still-required identifiers for the ask email. When
    both were supplied but couldn't be verified, we ask them to re-check both."""
    items = []
    if not have_id:
        items.append(_ORDER_NO_LINE)
    if not have_phone:
        items.append(_PHONE_LINE)
    if not items:                      # both given but unverified → re-check both
        items = [_ORDER_NO_LINE, _PHONE_LINE]
    return "\n".join(f"{i}. {x}" for i, x in enumerate(items, 1))


def _phones_match(provided: str, order_phone: str) -> bool:
    """True when two phone numbers match on their last 10 digits (ignoring
    +91 / spaces / dashes). Empty on either side → False."""
    a = re.sub(r"\D", "", provided or "")[-10:]
    b = re.sub(r"\D", "", order_phone or "")[-10:]
    return len(a) == 10 and a == b


async def _draft_order_reply(customer_name: str, question: str,
                             orders: list[dict], matched_by: str) -> str:
    """LLM-drafted customer reply, hard-grounded on the BMS data. Falls back
    to a deterministic snapshot reply if the LLM call fails — the agent must
    always end up with SOMETHING sendable in the note."""
    from llm_client import client
    schema = {
        "name": "order_reply_draft",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["reply"],
            "properties": {"reply": {"type": "string"}},
        },
    }
    system = (
        "You draft warm, professional customer-support email replies for "
        "Durian, an Indian furniture brand. Ground EVERY fact strictly in the "
        "ORDER DATA JSON — never invent statuses, dates, amounts or products.\n"
        "\n"
        "Structure the reply:\n"
        "1. Open by directly answering the customer's specific question using "
        "the order facts (e.g. if they ask about delivery, lead with the "
        "delivery status/date).\n"
        "2. Then give a clear, complete summary of the order so they have the "
        "full picture, including EVERY field that is present in the data: the "
        "order number, current status, the product(s) ordered (name and "
        "quantity), the order/purchase date, the payment method, the amount, "
        "the expected delivery date, and the delivery city/address. Present "
        "this as a tidy labelled list (e.g. 'Order Number: …', 'Status: …') so "
        "it's easy to read.\n"
        "3. Omit any field that is empty/missing — never write 'N/A' or a blank "
        "value, and never guess. If a field the customer asked about is "
        "missing, say the team will confirm it shortly.\n"
        "4. Format money with a ₹ sign and dates in a readable form.\n"
        "\n"
        f"Address the customer as '{customer_name}'. Plain text (no markdown "
        "symbols like * or #), sign off exactly:\nRegards,\nTeam Durian"
    )
    user = (
        f"CUSTOMER'S MESSAGE:\n{question[:2000]}\n\n"
        f"ORDER DATA (matched by {matched_by}):\n"
        f"{json.dumps(orders, ensure_ascii=False)}"
    )
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": schema},
        )
        reply = (json.loads(resp.choices[0].message.content) or {}).get("reply", "")
        if reply.strip():
            return reply.strip()
    except Exception as e:
        print(f"[order-lookup] reply drafting failed: {e}")
    # Deterministic fallback: greeting + facts, no LLM required.
    facts = _format_order_snapshot(orders).replace("**", "")
    return (f"Dear {customer_name},\n\nThank you for reaching out. Here are "
            f"the details of your order(s):\n\n{facts}\n\nPlease let us know "
            f"if we can help with anything else.\n\nRegards,\nTeam Durian")


async def _label_conversation(conv_id: int, label: str) -> None:
    """ensure + add a label, best-effort (a labelling failure must never
    break the lookup flow — the private note is the real deliverable)."""
    try:
        await chatwoot.ensure_label(label)
        await chatwoot.add_label(conv_id, label)
    except Exception as e:
        print(f"[order-lookup] labelling {conv_id} '{label}' failed: {e}")


# Umbrella marker for the unified "Agent needs" sidebar section: applied at
# EVERY point where a human must decide/act — a gate hit its ask cap with details
# still missing, a review or social DM was handed off, an email needs a category
# decision, a Zoho ticket is paused for approval, or a deal-vertical lead is
# waiting on Create Deal. The per-channel variant (agent-needed-email / -instagram
# / …) backs the in-view channel dropdown. Category emails ALSO keep `needs-review`
# (their own dedicated view) — this umbrella is what makes them show in the
# unified section too. Cleared once the human acts (deal/ticket created, category
# resolved) or the conversation resolves — see _clear_agent_needed.
AGENT_NEEDED_LABEL = "agent-needed"
# Kept in one place so the flaggers and the cleanup can't drift.
_AGENT_NEEDED_ALL = [AGENT_NEEDED_LABEL] + [
    f"{AGENT_NEEDED_LABEL}-{c}"
    for c in ("email", "instagram", "facebook", "whatsapp", "website", "reviews")]


async def _flag_agent_needed(conv_id: int, channel: str) -> None:
    """Mark a conversation as awaiting a human: the shared agent-needed umbrella
    plus a per-channel label (agent-needed-email / -instagram / …). Best-effort."""
    for lbl in (AGENT_NEEDED_LABEL, f"{AGENT_NEEDED_LABEL}-{channel}"):
        await _label_conversation(conv_id, lbl)


async def _clear_agent_needed(conv_id: int, conv: Optional[dict] = None) -> list[str]:
    """Remove the agent-needed umbrella + per-channel labels once a human has
    acted (deal/ticket created, category resolved) or the conversation resolved.
    When `conv` actually carries a `labels` list we only touch labels present, so
    the frequent auto-resolves stay cheap. When it's absent (None) — e.g. a fetch
    that doesn't include labels — we try every marker (remove_label no-ops on the
    ones not set, so this is safe, just a few extra GETs). Best-effort."""
    labels = conv.get("labels") if conv is not None else None
    targets = ([l for l in labels if l in _AGENT_NEEDED_ALL]
               if labels is not None else _AGENT_NEEDED_ALL)
    removed: list[str] = []
    for lbl in targets:
        try:
            await chatwoot.remove_label(conv_id, lbl)
            removed.append(lbl)
        except Exception:
            pass
    return removed


async def _post_order_reply_card(conv_id: int, draft: str, context: str = "") -> None:
    """Post the drafted customer reply as an interactive 'Send to customer'
    card (content_attributes.type == 'ai_order_reply'), NOT a plain private
    note. The agent reviews/edits and sends it in one click — nothing is sent
    automatically. `context` is an agent-only snapshot (order details / match
    reason) rendered read-only on the card; it is never sent to the customer.
    Best-effort — falls back to a private note if card creation fails."""
    ca = {"type": "ai_order_reply", "suggestion": draft}
    if context:
        ca["context"] = context
    try:
        await chatwoot.create_message(conv_id, draft, message_type="outgoing",
                                      private=True, content_attributes=ca)
    except Exception as e:
        print(f"[order-lookup] card post failed for conv {conv_id}: {e}")
        note = (context + "\n\n" if context else "") + \
            f"✉️ Drafted reply (card unavailable):\n\n{draft}"
        await chatwoot.post_private_note(conv_id, note)


async def _run_order_lookup(conv_id: int, sender_name: str, sender_email: str,
                            subject: str, body: str, *, attempt: int,
                            auto_send: Optional[bool] = None, channel: str = "email",
                            ask_template: Optional[str] = None,
                            verify_failed_template: Optional[str] = None) -> list[str]:
    """One pass of the order-lookup flow. Client's safety rule: reveal order
    details ONLY when the customer supplied BOTH an order number AND the phone,
    and the phone matches that order's registered number. Otherwise ask for the
    still-missing/unverified detail(s). `attempt` = asks already sent (0 on first
    pass; from pending_order_lookup on re-entry). `auto_send`: None → the email
    default (config.ORDER_LOOKUP_AUTO_SEND); False forces card-only (social DMs).
    `channel` tags the agent-needed section; `ask_template` overrides the ask
    wording (social gets a shorter DM version)."""
    _auto = config.ORDER_LOOKUP_AUTO_SEND if auto_send is None else auto_send
    _tmpl = ask_template or _ASK_DETAILS_TEMPLATE
    _vtmpl = verify_failed_template or _ASK_VERIFY_FAILED_TEMPLATE
    text = f"{subject}\n{body}"
    order_ids = _extract_order_ids(text)
    phones    = _extract_phones(text)

    # Order id may also come from an attached invoice/screenshot (still the
    # customer's own document). The PHONE must be typed by the customer — for
    # the safety gate we deliberately DON'T auto-fill it from the stored contact.
    conv_data = await chatwoot.get_conversation(conv_id)
    attrs = conv_data.get("custom_attributes") or {}
    if not order_ids:
        for d in attrs.get("extracted_documents") or []:
            oid = str((d or {}).get("order_id") or "").strip().lstrip("D#")
            if oid.isdigit() and 4 <= len(oid) <= 8:
                order_ids.append(oid)
                break

    name = _resolve_customer_name(sender_name, sender_email)
    have_id, have_phone = bool(order_ids), bool(phones)

    # ── Helper: ask for the missing/unverified details ────────────────────
    # Carries NO order data → safe to auto-send. Order DETAILS (PII) are always
    # an agent card; only this ask is auto-sent (when ORDER_LOOKUP_AUTO_SEND).
    async def _ask_for_details(reason: str, verify_failed: bool = False) -> list[str]:
        if attempt >= config.ORDER_LOOKUP_MAX_ASKS:
            await chatwoot.merge_custom_attributes(conv_id, {"pending_order_lookup": None})
            await _flag_agent_needed(conv_id, channel)
            print(f"[order-lookup] conv {conv_id}: ask cap reached ({attempt}) — leaving to agent")
            return [f"📦 Order lookup: {reason}; ask cap ({attempt}) reached — left to the team."]
        # Both were supplied but didn't verify → a "couldn't verify, double-check
        # both" message; otherwise the "please share the missing bit(s)" ask.
        draft = (_vtmpl.format(customer_name=name) if verify_failed
                 else _tmpl.format(customer_name=name,
                                   needed=_needed_details(have_id, have_phone)))
        ctx = f"📦 Order lookup: {reason} — requesting the required details from the customer."
        await chatwoot.merge_custom_attributes(conv_id, {
            "pending_order_lookup": {"attempts": attempt + 1, "asked_at": _now_iso(),
                                     "category": "existing_order_enquiry"}})
        if _auto:
            await chatwoot.send_outgoing_message(
                conv_id, draft, content_attributes={"ai_trace": _gate_trace([
                    {"type": "policy", "source": "system", "visibility": "internal",
                     "label": "Flow", "detail": f"Order-status enquiry on {channel}"},
                    {"type": "policy", "source": "system", "visibility": "internal",
                     "label": "Safety gate",
                     "detail": "Order details are revealed only with a matching order "
                               "number AND phone — nothing is shared before that."},
                    {"type": "decision", "source": "rule", "visibility": "internal",
                     "label": "Verification failed" if verify_failed else "Missing details",
                     "detail": (f"{reason} — asked the customer to re-check both."
                                if verify_failed else
                                f"{reason} — requested the still-missing detail(s).")}],
                    detail="Auto-sent the request for order details.")})
            await chatwoot.post_private_note(conv_id, f"📦 **Auto-sent** request for order details. {ctx}")
            await _label_conversation(conv_id, ORDER_DETAILS_NEEDED_LABEL)
            print(f"[order-lookup] conv {conv_id}: auto-sent details ask ({reason})")
            return [f"📦 Order lookup: {reason}; auto-sent request for the required details."]
        await _post_order_reply_card(conv_id, draft, context=ctx)
        await _label_conversation(conv_id, ORDER_DETAILS_NEEDED_LABEL)
        print(f"[order-lookup] conv {conv_id}: details ask drafted ({reason})")
        return [f"📦 Order lookup: {reason}; request-for-details reply drafted for agent review."]

    # ── Both are mandatory. Missing one/both → ask, no lookup. ────────────
    if not (have_id and have_phone):
        missing = ("no order number or phone" if not (have_id or have_phone)
                   else "phone missing" if have_id else "order number missing")
        return await _ask_for_details(missing)

    # ── Both supplied → look up by order id, then VERIFY the phone belongs
    # to that order (safety: both, AND they must match the same order). ────
    order, matched_id = None, None
    for oid in order_ids:
        o = await bms.get_order_by_id(oid)
        if o:
            order, matched_id = o, oid
            break

    if not order or not any(_phones_match(ph, order.get("customer_phone")) for ph in phones):
        # Not found OR the phone doesn't match. Reveal NOTHING (don't even
        # confirm the order exists) — just ask them to re-check both.
        return await _ask_for_details("order number + phone could not be verified",
                                      verify_failed=True)

    # ── Verified → draft the order details as an agent card (never auto-sent).
    await chatwoot.merge_custom_attributes(conv_id, {"pending_order_lookup": None})
    try:
        await chatwoot.remove_label(conv_id, ORDER_DETAILS_NEEDED_LABEL)
    except Exception:
        pass
    draft = await _draft_order_reply(name, body, [order], f"order {matched_id} + phone verified")
    context = (f"📦 BMS order lookup — order {matched_id}, phone verified.\n\n"
               f"{_format_order_snapshot([order])}")
    await _post_order_reply_card(conv_id, draft, context)
    await _label_conversation(conv_id, ORDER_REPLY_READY_LABEL)
    print(f"[order-lookup] conv {conv_id}: verified order {matched_id}; details card drafted")
    return [f"📦 BMS lookup: order {matched_id} verified by phone; "
            f"details drafted as a send card for agent review."]


async def _handle_order_lookup_reply(conv_id: int, data: dict,
                                     conv: dict, pending: dict) -> dict:
    """Customer replied on a conversation awaiting order details. Runs the
    lookup pass over the NEW message (plus the usual extra sources) and
    returns the webhook response. Called before the already-classified guard
    in handle_message_created."""
    content = data.get("content") or ""
    subject = ((data.get("content_attributes") or {}).get("email") or {}).get("subject") or ""
    sender  = (conv.get("meta") or {}).get("sender") or {}
    audit = await _run_order_lookup(
        conv_id,
        sender.get("name") or "",
        sender.get("email") or "",
        subject, content,
        attempt=int(pending.get("attempts") or 1),
    )
    print(f"[order-lookup] conv {conv_id}: reply re-entry → {audit}")
    return {"handled": "order_lookup_reply", "audit": audit}


async def _run_social_order_lookup(conv_id: int, contact_name: str, channel: str,
                                   *, attempt: int = 0) -> dict:
    """Instagram / Facebook order-status enquiry → the BMS order-lookup flow in
    CARD-ONLY mode: the order-details reply (verified) AND the request-for-details
    ask are both agent send-cards, never auto-sent. Body is built from the
    customer's incoming DMs so an order id / phone split across messages is seen."""
    all_msgs = await chatwoot.get_conversation_messages_raw(conv_id)
    body = "\n".join((m.get("content") or "") for m in all_msgs
                     if m.get("message_type") in (0, "incoming")
                     and (m.get("content") or "").strip())
    audit = await _run_order_lookup(
        conv_id, contact_name, "", "", body, attempt=attempt,
        auto_send=False, channel=channel, ask_template=_ASK_DETAILS_TEMPLATE_SOCIAL,
        verify_failed_template=_ASK_VERIFY_FAILED_TEMPLATE_SOCIAL)
    print(f"[order-lookup] conv {conv_id}: social ({channel}) pass → {audit}")
    return {"handled": "social_order_lookup", "channel": channel, "audit": audit}


# ── Deal-details gate (bulk order / FHC / door) ────────────────────────────
# Sales categories that create a CRM deal and therefore require the customer's
# phone + city up front (client rule). Franchise is intentionally excluded —
# it routes to the dedicated franchise desk, not a location-owner deal.
_DEAL_DETAILS_CATEGORIES = {
    "project_bulk_order", "full_home_customization", "doors_veneer_plywood",
}
DEAL_DETAILS_NEEDED_LABEL = "deal-details-needed"
DEAL_READY_LABEL          = "deal-ready"
# Applied when a CRM Deal is actually created, so agents can filter every
# conversation that produced a deal — plus a per-vertical tag for what kind.
DEAL_CREATED_LABEL        = "deal-created"
# Applied when a Zoho Desk ticket is raised, so every ticket-raising
# conversation is filterable (the ORM Overview "Tickets raised" tile drills here).
ZOHO_TICKET_LABEL         = "zoho-ticket"
_DEAL_VERTICAL_LABEL = {
    "project_bulk_order":      "deal-bulk",
    "full_home_customization": "deal-fhc",
    "doors_veneer_plywood":    "deal-doors",
    "product_enquiry":         "deal-product",
    "franchise_dealership":    "deal-franchise",
}


def _deal_vertical_label(custom: dict) -> str | None:
    """Per-vertical deal label for a conversation's custom_attributes. The
    email flow writes email_category_v2; the social/agent flow writes the
    plain phase2_category string — without the fallback, agent-mode deals got
    the bare deal-created tag and never appeared in per-vertical views."""
    cat_key = ((custom or {}).get("email_category_v2") or {}).get("category") \
        or (custom or {}).get("phase2_category") or ""
    return _DEAL_VERTICAL_LABEL.get(cat_key)

# Fallback ask when the LLM draft is unavailable (keeps the flow moving).
_DEAL_DETAILS_FALLBACK_ASK = """Dear {customer_name},

Thank you for your interest in Durian.

To register your enquiry and connect you with the right team, could you please share:
1. The phone number we can reach you on
2. Your city

We'll take it forward as soon as we receive these.

Regards,
Team Durian"""

# One detail missing: ask for that one only. (ISS-799: the fallback always asked
# for both, so a customer whose phone was in his signature was asked for it.)
_DEAL_DETAILS_FALLBACK_ASK_ONE = """Dear {customer_name},

Thank you for your interest in Durian.

To register your enquiry and connect you with the right team, could you please share {detail}?

We'll take it forward as soon as we receive it.

Regards,
Team Durian"""


def _deal_details_fallback_ask(name: str, have_phone: bool, have_city: bool) -> str:
    if have_phone and not have_city:
        return _DEAL_DETAILS_FALLBACK_ASK_ONE.format(
            customer_name=name, detail="the city you are in")
    if have_city and not have_phone:
        return _DEAL_DETAILS_FALLBACK_ASK_ONE.format(
            customer_name=name, detail="a phone number we can reach you on")
    return _DEAL_DETAILS_FALLBACK_ASK.format(customer_name=name)

# Sent (auto) once BOTH phone + city are in hand — the enquiry is registered and
# the agent can create the deal. Kept simple/fixed (the "not template" rule was
# for the ASK; this confirmation isn't asking for anything).
_DEAL_DETAILS_ACK = """Dear {customer_name},

Thank you — we've registered your enquiry and shared it with our team. Our representative will get in touch with you shortly to take it forward.

Regards,
Team Durian"""

def _retail_store_map_url(retail_owner: dict) -> str:
    """Google-Map URL for a RETAIL showroom (a `retail_deal_owner` dict from
    retail_showrooms.yaml), or "" when disabled / no single store's map resolves.
    Retail owners only: every other owner type's `location` is an internal
    routing key (doors-other, central, Kolkata#0…), never a showroom name."""
    if not config.DEAL_ACK_STORE_LINE_ENABLED:
        return ""
    loc = (retail_owner or {}).get("location") or ""
    if not loc:
        return ""
    if " - " in loc:
        city, locality = [s.strip() for s in loc.split(" - ", 1)]
    else:
        city, locality = (retail_owner.get("city") or loc), ""
    return social_store_templates.map_link("furniture", city, locality)


def _retail_store_line(retail_owner: dict) -> str:
    """Standalone "registered with <showroom> + <map>" message, for the manual
    Create-Deal button (it has no ack to fold a map into). "" when none resolves."""
    murl = _retail_store_map_url(retail_owner)
    if not murl:
        return ""
    return (f"📍 Your enquiry has been registered with our "
            f"{retail_owner['location']} showroom.\n🗺️ Location: {murl}")


def _retail_store_map_suffix(retail_owner: dict) -> str:
    """Map suffix folded INTO an ack that already names the showroom (the retail
    confirm, the social-agent reply). "" when none resolves."""
    murl = _retail_store_map_url(retail_owner)
    if not murl:
        return ""
    return f"\n\n🗺️ {retail_owner['location']} showroom location: {murl}"


async def _deal_details_gate_llm(customer_name: str, text: str,
                                 have_phone: bool) -> dict:
    """One LLM call: extract the city the customer EXPLICITLY stated (empty if
    none), and — when phone and/or city is still missing — draft a warm reply
    asking for the missing detail(s) plus their requirement. Returns
    {"city": str, "ask_reply": str}; ask_reply is "" when nothing is missing.
    Best-effort — returns empties on any failure so the flow never breaks, with
    "failed": True so the gate knows the AI did not read the message."""
    from llm_client import client
    schema = {
        "name": "deal_details_gate", "strict": True,
        "schema": {"type": "object", "additionalProperties": False,
                   "required": ["city", "ask_reply"],
                   "properties": {"city": {"type": "string"},
                                  "ask_reply": {"type": "string"}}},
    }
    system = (
        "You are a warm, professional customer-support agent for Durian, an "
        "Indian furniture brand, handling a bulk-order / full-home-customisation "
        "/ door enquiry.\n"
        "Return two fields:\n"
        "1. city — the city or town the customer EXPLICITLY mentions as theirs "
        "(delivery/location/where they are). A city in their email signature "
        "or postal address counts (\"MG Road, Gurgaon, Haryana\" → Gurgaon). "
        "Empty string if they did not clearly state a city. Never guess from "
        "area codes or names.\n"
        "2. ask_reply — to register the enquiry we REQUIRE the customer's phone "
        "number AND city. 'Already have phone' below tells you if the phone is "
        "present. If the phone is missing OR the city is empty, write a short, "
        "warm reply that: thanks them, says we'd love to help with their "
        "requirement, and asks ONLY for what's still missing (phone and/or "
        "city). Do not ask for quantity, timeline or budget. "
        f"Address them as '{customer_name}', plain text, sign off exactly:\n"
        "Regards,\nTeam Durian\n"
        "If BOTH phone and city are already present, return ask_reply as an "
        "empty string."
    )
    user = f"Already have phone: {have_phone}\n\nCUSTOMER ENQUIRY:\n{text[:2000]}"
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": schema},
        )
        parsed = json.loads(resp.choices[0].message.content) or {}
        return {"city": (parsed.get("city") or "").strip(),
                "ask_reply": (parsed.get("ask_reply") or "").strip()}
    except Exception as e:
        print(f"[deal-gate] LLM gate failed: {e}")
        return {"city": "", "ask_reply": "", "failed": True}


async def _run_deal_details_gate(conv_id: int, sender_name: str, sender_email: str,
                                 subject: str, body: str, category: str,
                                 *, attempt: int, channel: str = "email",
                                 prior: dict | None = None) -> list[str]:
    """One pass of the deal-details gate. Captures phone + city; when both are
    present it registers the enquiry (auto-acknowledges, marks deal-ready) and
    when either is missing it auto-sends ONE AI-drafted ask (replacing the
    generic acknowledgment). `attempt` = asks already sent. `prior` = details
    already gathered on earlier passes (pending_deal_details), so a detail the
    customer gave before — the phone in the first email's signature, the city in
    an earlier reply — is REMEMBERED and never re-asked."""
    prior = prior or {}
    text = f"{subject}\n{body}"
    phones = _extract_phones(text)
    # Accumulate across the thread: this message's detail, else the one already
    # gathered. (Without this the gate re-read only the latest message and kept
    # re-asking for a field the customer had already given in another message.)
    phone = phones[0] if phones else (prior.get("phone") or "")
    have_phone = bool(phone)
    name = _resolve_customer_name(sender_name, sender_email)

    gate = await _deal_details_gate_llm(name, text, have_phone)
    city = gate.get("city") or ""
    # Customers often answer "which city?" with their PINCODE. The gate LLM is
    # told never to infer a city from an area code, so a pincode used to be
    # rejected and the gate looped to the ask cap. Resolve it here instead — a
    # known pincode IS a valid location answer.
    pincode = prior.get("pincode") or ""
    if not city:
        pin = pincode_resolver.extract_pincode(text)
        if pin and pincode_resolver.is_known_pincode(pin):
            pincode = pin
            # The customer's own city/region from the pincode tags (Varanasi for
            # 221105), not the nearest store — the deal records where the
            # CUSTOMER is; owner-routing handles which store services it.
            resolved = pincode_resolver.resolve(pin, "furniture")
            city = (resolved or {}).get("store") or f"Pincode {pin}"
    # A plain lookup of our store cities (signature/address included), so the
    # city is still found when the AI is down (ISS-799: "Gurgaon, Haryana" in
    # the signature, asked for the city twice during the 4 Dec OpenAI outage).
    city = city or store_locator.find_city(text) or prior.get("city") or ""
    have_city = bool(city)

    if have_phone and have_city:
        # Both in hand → capture for the deal, acknowledge, mark ready.
        await chatwoot.merge_custom_attributes(conv_id, {
            "deal_customer_details": {"phone": phone, "city": city,
                                      "pincode": pincode or None,
                                      "captured_at": _now_iso()},
            "pending_deal_details": None})
        try:
            await chatwoot.remove_label(conv_id, DEAL_DETAILS_NEEDED_LABEL)
        except Exception:
            pass
        # _EMAIL_CUSTOMER_ACK_ENABLED is an email-channel kill switch; it must not
        # mute the social ack, where the confirmation IS the conversation.
        if channel != "email" or (_EMAIL_CUSTOMER_ACK_ENABLED and sender_email):
            await _retail_send(conv_id, channel, sender_email,
                               _DEAL_DETAILS_ACK.format(customer_name=name))
        await _label_conversation(conv_id, DEAL_READY_LABEL)
        print(f"[deal-gate] conv {conv_id}: captured phone + city ({city}) — deal-ready")
        # Email channel: create the deal now (no Create-Deal click needed).
        await _maybe_auto_create_deal(conv_id, channel)
        return [f"📝 Deal details captured (phone + {city}); enquiry acknowledged "
                f"— ready for the agent to create the deal."]

    # Missing phone and/or city → auto-send the AI ask (no PII), capped.
    missing = ", ".join(x for x in ("phone" if not have_phone else "",
                                    "city" if not have_city else "") if x)
    if attempt >= config.DEAL_DETAILS_MAX_ASKS:
        await chatwoot.merge_custom_attributes(conv_id, {"pending_deal_details": None})
        await _flag_agent_needed(conv_id, channel)
        print(f"[deal-gate] conv {conv_id}: ask cap ({attempt}) — leaving to agent")
        return [f"📝 Deal details ({missing}) still missing after {attempt} ask(s) — left to the team."]
    if gate.get("failed") and attempt >= 1:
        # The AI could not read the customer's reply, so the fixed ask would
        # just repeat the one already sent (ISS-799). Hand the chat to the team;
        # pending_deal_details stays so a later reply still goes through the gate.
        await chatwoot.merge_custom_attributes(conv_id, {
            "pending_deal_details": {"attempts": attempt, "asked_at": prior.get("asked_at"),
                                     "category": category, "channel": channel,
                                     "phone": phone or None, "city": city or None,
                                     "pincode": pincode or None}})
        await _flag_agent_needed(conv_id, channel)
        print(f"[deal-gate] conv {conv_id}: AI unavailable — not repeating the ask for {missing}")
        return [f"📝 Deal details ({missing}) still missing and the AI could not read the "
                f"reply — the ask was NOT sent again; left to the team."]
    ask = gate.get("ask_reply") or _deal_details_fallback_ask(name, have_phone, have_city)
    # `channel` rides in pending_deal_details so the reply resumes on the same
    # channel (the reply webhook only knows the conversation, not how we reached
    # them). phone/city carry the detail(s) already gathered so the next reply
    # only needs to supply what is still missing — no re-asking.
    await chatwoot.merge_custom_attributes(conv_id, {
        "pending_deal_details": {"attempts": attempt + 1, "asked_at": _now_iso(),
                                 "category": category, "channel": channel,
                                 "phone": phone or None, "city": city or None,
                                 "pincode": pincode or None}})
    await _retail_send(conv_id, channel, sender_email, ask)
    await _label_conversation(conv_id, DEAL_DETAILS_NEEDED_LABEL)
    print(f"[deal-gate] conv {conv_id}: auto-sent AI ask for {missing} (attempt {attempt + 1})")
    return [f"📝 Deal details ({missing}) missing — auto-sent request for the required details."]


async def _handle_deal_details_reply(conv_id: int, data: dict,
                                     conv: dict, pending: dict) -> dict:
    """Customer replied on a conversation awaiting deal details. Re-runs the
    gate over the NEW message. Called before the already-classified guard."""
    content = data.get("content") or ""
    subject = ((data.get("content_attributes") or {}).get("email") or {}).get("subject") or ""
    sender  = (conv.get("meta") or {}).get("sender") or {}
    audit = await _run_deal_details_gate(
        conv_id, sender.get("name") or "", sender.get("email") or "",
        subject, content, str(pending.get("category") or ""),
        attempt=int(pending.get("attempts") or 1),
        channel=str(pending.get("channel") or "email"),
        prior=pending)
    print(f"[deal-gate] conv {conv_id}: reply re-entry → {audit}")
    return {"handled": "deal_details_reply", "audit": audit}


# ── Retail routing gate (product enquiry → city → showroom → owner) ─────────
# Retail furniture purchase enquiries (a few pieces, not bulk) route to a
# showroom's CRM owner. The gate: ask the city if missing → if the city has one
# showroom, capture its owner; if several, list them and ask which is nearest →
# on the pick, capture that showroom's owner for the agent's Create Deal. City
# not in the directory → customer support.
RETAIL_NEEDED_LABEL = "retail-details-needed"

# Appended to a retail ask when the customer hasn't shared a phone number
# anywhere in the email yet. Their reply lands in the thread, and Create Deal
# extracts the number from there into the deal's Mobile field.
_RETAIL_PHONE_REQUEST = ("\n\nAlso, could you please share the best contact number "
                         "for you, so our showroom team can reach out and assist you?")

_RETAIL_CITY_FALLBACK_ASK = """Dear {customer_name},

Thank you for your interest in Durian furniture!

To point you to the nearest showroom and assist you better, could you please let us know which city you're in?

Regards,
Team Durian"""


def _invalid_pincode_ask(customer_name: str, pincode: str) -> str:
    shown = str(pincode or "").strip()
    detail = f" '{shown}'" if shown else ""
    return (f"Dear {customer_name},\n\nThe pincode{detail} doesn't appear to be "
            "valid. Please check and send the correct 6-digit pincode, or tell "
            "us your city/locality so we can find the nearest Durian showroom."
            "\n\nRegards,\nTeam Durian")


def _retail_showroom_ask(name: str, city_data: dict) -> str:
    # Pincode-first: a pincode resolves the ONE nearest showroom automatically
    # (the showroom-stage pincode fast-path), so lead with that ask instead of
    # making the customer study the full list. The list stays as the fallback.
    return (f"Dear {name},\n\nThank you for enquiring about our products! "
            "Could you share your pincode so we can connect you to your "
            "nearest Durian showroom?\n\nAlternatively, here are our "
            f"showrooms in {city_data.get('display', 'your city')}:\n\n"
            f"{retail.list_showrooms_text(city_data)}\n\n"
            "Just reply with your pincode, or the location that works best "
            "for you.\n\nRegards,\nTeam Durian")


async def _retail_gate_llm(customer_name: str, text: str, *, stage: str,
                           showroom_list: str = "") -> dict:
    """One LLM call. stage='city' → extract the customer's city + draft an ask
    if missing. stage='showroom' → pick which listed showroom they chose (1-based
    `choice`, 0 if unclear) + draft a re-ask. Returns {city, choice, ask_reply}."""
    from llm_client import client
    schema = {"name": "retail_gate", "strict": True,
              "schema": {"type": "object", "additionalProperties": False,
                         "required": ["city", "choice", "ask_reply"],
                         "properties": {"city": {"type": "string"},
                                        "choice": {"type": "integer"},
                                        "ask_reply": {"type": "string"}}}}
    if stage == "showroom":
        system = (
            "You are a warm Durian furniture support agent. The customer is "
            "choosing which showroom to visit from this numbered list:\n"
            f"{showroom_list}\n\n"
            "Set choice = the 1-based number they picked — match by number, "
            "locality, or name (e.g. 'JP Nagar', 'Marathahalli', 'the second "
            "one'). Set choice=0 ONLY if you truly cannot tell which one. Leave "
            "city empty. If choice=0, write a short warm ask_reply re-listing the "
            "options and asking them to pick the nearest; otherwise ask_reply "
            f"empty. Address them as '{customer_name}', sign off exactly:\n"
            "Regards,\nTeam Durian")
        user = f"CUSTOMER REPLY:\n{text[:1500]}"
    else:
        system = (
            "You are a warm Durian furniture support agent handling a RETAIL "
            "product purchase enquiry (a few pieces of furniture). Set city = the "
            "Indian city the customer is in / wants to buy in / wants the nearest "
            "showroom for, if they mention one; else empty. Always set choice=0. "
            "If city is empty, write a short warm ask_reply thanking them for "
            "their interest and asking which city they are in so we can share the "
            f"nearest Durian showroom. Address them as '{customer_name}', sign off "
            "exactly:\nRegards,\nTeam Durian\nIf city is present, ask_reply empty.")
        user = f"ENQUIRY:\n{text[:1500]}"
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": schema})
        parsed = json.loads(resp.choices[0].message.content) or {}
        return {"city": (parsed.get("city") or "").strip(),
                "choice": int(parsed.get("choice") or 0),
                "ask_reply": (parsed.get("ask_reply") or "").strip()}
    except Exception as e:
        print(f"[retail-gate] LLM gate failed: {e}")
        return {"city": "", "choice": 0, "ask_reply": ""}


def _gate_trace(steps: list, *, sent: bool = True, detail: str = "") -> list:
    """Build an AiTrace.vue chain-of-thought for a GATE auto-reply (EMI, retail,
    …), so the reasoning shows on the reply exactly like the drafter's does.
    `steps` are the gate's decision steps ({type, source, visibility, label,
    detail[, rule, input]}); this appends the final outcome + renumbers.
    Attach the result as content_attributes.ai_trace on the sent message."""
    return review_reply.add_outcome_step(
        list(steps or []), sent=sent,
        detail=detail or "Sent automatically by the assistant.")


async def _retail_send(conv_id: int, channel: str, sender_email: str,
                       text: str, *, trace_steps: list = None) -> bool:
    """Send a retail-gate message on whichever channel the conversation is on.
    Email needs an explicit recipient (the inbox fans out to whoever the header
    says); Instagram / Facebook / WhatsApp reply in-thread, so the recipient is
    implicit. Returns whether the message actually went out.

    Carries a chain-of-thought (content_attributes.ai_trace) so every
    pincode/showroom reply shows its reasoning; callers pass trace_steps for the
    specific decision (asked for a city, matched a showroom, …)."""
    ca = {"ai_trace": _gate_trace(
        [{"type": "policy", "source": "system", "visibility": "internal",
          "label": "Flow",
          "detail": f"Retail purchase enquiry on {channel} — routing to the nearest showroom"}]
        + list(trace_steps or []),
        detail=f"Sent automatically on {channel} by the retail assistant.")}
    try:
        if channel == "email":
            if not sender_email:
                return False
            await chatwoot.send_outgoing_message(conv_id, text, to_emails=sender_email,
                                                 content_attributes=ca)
        else:
            await chatwoot.send_outgoing_message(conv_id, text, content_attributes=ca)
        return True
    except Exception as e:
        print(f"[retail-gate] send failed for conv {conv_id} ({channel}): {e}")
        return False


async def _retail_ask(conv_id: int, sender_email: str, ask: str,
                      pending_extra: dict, attempt: int, what: str,
                      need_phone: bool = False,
                      channel: str = "email") -> list[str]:
    # Keep the retail gate open until the customer supplies enough information.
    # Customers commonly split their city, pincode, showroom choice, and phone
    # across several messages (sometimes hours or days apart); a retry cap turns
    # those normal partial replies into a false human handoff.
    # No phone anywhere in the thread yet → ask for it too (its reply is captured
    # into the deal's Mobile field at Create Deal, from the thread).
    if need_phone:
        ask = ask.rstrip() + _RETAIL_PHONE_REQUEST
    # `channel` rides along in pending_retail so the customer's reply resumes on
    # the same channel — the reply webhook only knows the conversation, not how
    # the gate first reached them.
    pending = {"attempts": attempt + 1, "asked_at": _now_iso(),
               "channel": channel, **pending_extra}
    await chatwoot.merge_custom_attributes(conv_id, {"pending_retail": pending})
    await _retail_send(conv_id, channel, sender_email, ask, trace_steps=[
        {"type": "decision", "source": "model", "visibility": "internal",
         "label": "Awaiting details",
         "detail": f"Need {what} to route this enquiry — asked the customer"
                   f"{' (and their phone)' if need_phone else ''}."}])
    await _label_conversation(conv_id, RETAIL_NEEDED_LABEL)
    return [f"🛍️ Retail: auto-asked customer for {what} (attempt {attempt + 1})."]


async def _retail_capture_owner(conv_id: int, sender_email: str, name: str,
                                city_key: str, city_data: dict,
                                showroom: dict, need_phone: bool = False,
                                channel: str = "email") -> list[str]:
    """A showroom is settled → stash its CRM owner for the agent's Create Deal,
    confirm to the customer, and post the agent note. When need_phone, the
    confirmation also requests a contact number (the customer never gave one) —
    their reply is picked up for the deal's Mobile field at Create Deal."""
    owner = {"owner_id": str(showroom.get("owner_id") or ""),
             "owner_name": showroom.get("owner_name") or "",
             "crm_email": showroom.get("crm_email") or "",
             "location": showroom.get("location") or "",
             "city": city_data.get("display", city_key)}
    await chatwoot.merge_custom_attributes(
        conv_id, {"retail_deal_owner": owner, "pending_retail": None})
    try:
        await chatwoot.remove_label(conv_id, RETAIL_NEEDED_LABEL)
    except Exception:
        pass
    await _label_conversation(conv_id, "retail-routed")
    # _EMAIL_CUSTOMER_ACK_ENABLED is an email-channel kill switch (it silences
    # the acknowledgment on hello@durian.in); it must not mute social replies,
    # where the confirmation IS the conversation.
    if channel != "email" or _EMAIL_CUSTOMER_ACK_ENABLED:
        confirm = (f"Dear {name},\n\nThank you! Our {owner['location']} showroom team "
                   "will assist you with your purchase and reach out to you shortly.")
        if need_phone:
            confirm += _RETAIL_PHONE_REQUEST
        # Fold the showroom's address (Google Map) into THIS single ack.
        map_suffix = _retail_store_map_suffix(owner)
        confirm += map_suffix + "\n\nRegards,\nTeam Durian"
        sent = await _retail_send(conv_id, channel, sender_email, confirm, trace_steps=[
            {"type": "decision", "source": "rule", "visibility": "internal",
             "label": "Showroom settled", "input": owner["location"],
             "detail": f"Matched the nearest showroom → owner "
                       f"{owner['owner_name'] or owner['crm_email']} (id {owner['owner_id']}). "
                       "Captured for the agent's Create Deal."}])
        if sent and map_suffix:
            # The customer has the address now — the Create-Deal button and the
            # social agent must not send it again. Best-effort: never block the
            # auto deal-create below.
            try:
                await chatwoot.merge_custom_attributes(
                    conv_id, {"deal_store_line_sent": True})
            except Exception as e:
                print(f"[retail-gate] store-line flag failed for conv {conv_id}: {e}")
    try:
        await chatwoot.post_private_note(
            conv_id,
            f"🛍️ **Retail showroom selected — {owner['location']}**\n\n"
            f"CRM owner: {owner['owner_name'] or owner['crm_email']} "
            f"(id {owner['owner_id']}).\n\n"
            "→ Click **Create Deal** to log this enquiry to that showroom owner.")
    except Exception as e:
        print(f"[retail-gate] note failed for conv {conv_id}: {e}")
    # Email channel: create the deal now (no Create-Deal click needed).
    await _maybe_auto_create_deal(conv_id, channel)
    return [f"🛍️ Retail routed to {owner['location']} (owner {owner['owner_id']}) — Create Deal ready."]


async def _retail_route_to_support(conv_id: int, city_name: str,
                                   channel: str = "email") -> list[str]:
    """City not in the showroom directory → hand to customer support. No deal is
    created for these: with no showroom there is no owner to tag, and an unowned
    deal in Zoho is worse than none (client rule)."""
    await chatwoot.merge_custom_attributes(conv_id, {"pending_retail": None})
    await _label_conversation(conv_id, "retail-support")
    await _flag_agent_needed(conv_id, channel)
    try:
        await chatwoot.post_private_note(
            conv_id,
            f"🛍️ **Retail enquiry — no Durian showroom for '{city_name}'**\n\n"
            f"The customer's city isn't in our showroom directory → please route "
            f"to customer support ({config.RETAIL_SUPPORT_EMAIL}) to handle.")
    except Exception:
        pass
    if config.REVIEWS_TEAM_ID:
        try:
            await chatwoot.assign_team(conv_id, config.REVIEWS_TEAM_ID)
        except Exception:
            pass
    return [f"🛍️ Retail: city '{city_name}' not in directory — routed to customer support."]


async def _run_retail_gate(conv_id: int, sender_name: str, sender_email: str,
                           subject: str, body: str, *, attempt: int,
                           city_key: str = "", phone_on_file: bool = False,
                           channel: str = "email") -> list[str]:
    """One pass of the retail gate. Without city_key it resolves the city (and
    lists showrooms / captures a single-showroom owner / routes to support).
    With city_key set (re-entry after listing) it matches the chosen showroom."""
    text = f"{subject}\n{body}"
    name = _resolve_customer_name(sender_name, sender_email)

    # Capture a phone the customer typed anywhere in this message (incl. their
    # signature footer) so we (a) stop asking for it and (b) have it for the
    # deal's Mobile field. `phone_on_file` means an earlier pass already found
    # one; either way, need_phone decides whether the ask requests a number.
    _found = _extract_phones(text)
    if _found:
        await chatwoot.merge_custom_attributes(conv_id, {"retail_customer_phone": _found[0]})
    need_phone = not (phone_on_file or _found)

    # A correction is not an additional sales question and must not consume the
    # retail ask budget. Preserve the current stage so the customer's next reply
    # resumes normally, without handing the conversation to an agent.
    pin = pincode_resolver.extract_pincode(text)
    if pin and not pincode_resolver.is_known_pincode(pin):
        pending = {"attempts": attempt, "asked_at": _now_iso(),
                   "channel": channel, "stage": "showroom" if city_key else "city"}
        if city_key:
            pending["city_key"] = city_key
        await chatwoot.merge_custom_attributes(conv_id, {"pending_retail": pending})
        await _retail_send(
            conv_id, channel, sender_email, _invalid_pincode_ask(name, pin))
        await _label_conversation(conv_id, RETAIL_NEEDED_LABEL)
        return [f"🛍️ Retail: invalid pincode '{pin}' — asked customer to correct it."]

    if city_key:
        # Re-entry: the customer is picking a showroom from the listed options.
        city_data = retail.CITIES.get(city_key) or {}
        rooms = retail.showrooms(city_data)

        # A pincode is a more precise showroom choice than a list number or
        # locality name. Resolve it before the LLM picker, then translate the
        # pincode sheet's canonical store tag to the retail directory's CRM
        # owner. Trust the pincode's resolved city even when it differs from the
        # city supplied earlier by the customer.
        pin = pincode_resolver.extract_pincode(text)
        if pin:
            pin_store = social_store_templates.resolve_store_reply(
                "furniture", pincode=pin)
            if pin_store:
                pin_city = retail.lookup_city(pin_store.get("city") or "")
                if pin_city:
                    resolved_city_key, resolved_city_data = pin_city
                    store_hint = " ".join(
                        x for x in (pin_store.get("location"), pin_store.get("store"))
                        if x)
                    chosen = retail.match_showroom(resolved_city_data, store_hint)
                    if chosen:
                        print(f"[retail-gate] conv {conv_id}: pincode {pin} → "
                              f"{chosen.get('location')} ({pin_store.get('how')})")
                        return await _retail_capture_owner(
                            conv_id, sender_email, name,
                            resolved_city_key, resolved_city_data, chosen,
                            need_phone=need_phone, channel=channel)

        gate = await _retail_gate_llm(name, text, stage="showroom",
                                      showroom_list=retail.list_showrooms_text(city_data))
        idx = gate.get("choice") or 0
        chosen = rooms[idx - 1] if 1 <= idx <= len(rooms) \
            else retail.match_showroom(city_data, text)
        if not chosen:
            return await _retail_ask(
                conv_id, sender_email,
                gate.get("ask_reply") or _retail_showroom_ask(name, city_data),
                {"stage": "showroom", "city_key": city_key}, attempt, "a showroom choice",
                need_phone=need_phone, channel=channel)
        return await _retail_capture_owner(conv_id, sender_email, name,
                                           city_key, city_data, chosen,
                                           need_phone=need_phone, channel=channel)

    # First pass: resolve the city.
    gate = await _retail_gate_llm(name, text, stage="city")
    city_name = gate.get("city") or ""
    if not city_name:
        return await _retail_ask(
            conv_id, sender_email,
            gate.get("ask_reply") or _RETAIL_CITY_FALLBACK_ASK.format(customer_name=name),
            {"stage": "city"}, attempt, "their city", need_phone=need_phone,
            channel=channel)
    found = retail.lookup_city(city_name)
    if not found:
        return await _retail_route_to_support(conv_id, city_name, channel)
    ckey, city_data = found
    rooms = retail.showrooms(city_data)
    if len(rooms) <= 1:
        if not rooms:
            return await _retail_route_to_support(conv_id, city_name, channel)
        return await _retail_capture_owner(conv_id, sender_email, name,
                                           ckey, city_data, rooms[0],
                                           need_phone=need_phone, channel=channel)
    # Multiple showrooms → list them and ask which is nearest. The customer picks
    # BEFORE any deal exists, so Create Deal always has a settled owner. This is
    # the FIRST showroom ask (the city just resolved) — a new question, so it gets
    # a fresh ask budget (attempt=1) rather than inheriting the city-ask count.
    # Without this, a DM that answered "which city?" then gets "which showroom?"
    # would trip the ask cap and route to an agent instead of listing showrooms.
    return await _retail_ask(conv_id, sender_email,
                             _retail_showroom_ask(name, city_data),
                             {"stage": "showroom", "city_key": ckey}, 1, "a showroom choice",
                             need_phone=need_phone, channel=channel)


async def _handle_retail_reply(conv_id: int, data: dict, conv: dict,
                               pending: dict) -> dict:
    """Customer replied on a retail enquiry awaiting a city / showroom choice."""
    content = data.get("content") or ""
    subject = ((data.get("content_attributes") or {}).get("email") or {}).get("subject") or ""
    sender  = (conv.get("meta") or {}).get("sender") or {}
    phone_on_file = bool((conv.get("custom_attributes") or {}).get("retail_customer_phone"))
    # Conversations that entered the gate before it became channel-aware have no
    # stored channel — they can only be email, so that stays the default.
    audit = await _run_retail_gate(
        conv_id, sender.get("name") or "", sender.get("email") or "",
        subject, content, attempt=int(pending.get("attempts") or 1),
        city_key=str(pending.get("city_key") or ""), phone_on_file=phone_on_file,
        channel=str(pending.get("channel") or "email"))
    return {"handled": "retail_reply", "audit": audit}


# ── Complaint-details gate ─────────────────────────────────────────────────
# A complaint is forwarded + ticketed only once the customer has given all
# three: order id + registered phone + reason. Missing any → auto-send ONE
# empathetic ask and hold. After the cap, forward + ticket anyway (never lose
# a complaint). The captured slots populate the Zoho ticket.
COMPLAINT_DETAILS_NEEDED_LABEL = "complaint-details-needed"

_COMPLAINT_DETAILS_FALLBACK_ASK = """Dear {customer_name},

Thank you for registering your complaint, and we're truly sorry for the trouble.

So we can escalate this to the right team quickly, could you please share:
1. Your order ID (online orders) or invoice/bill number (store purchases)
2. The phone number the order was registered with
3. A brief description of the issue

As soon as we have these, we'll raise it with our support team right away.

Regards,
Team Durian"""


_COMPLAINT_ASK_ITEMS = {
    "order id": "Your order ID (online orders) or invoice/bill number (store purchases)",
    "phone": "The phone number the order was registered with",
    "reason": "A brief description of the issue",
}


def _complaint_fallback_ask(name: str, missing: list) -> str:
    """The fixed ask (used when the AI is down), listing ONLY what is missing.
    (ISS-796: it always asked for all three, including the description the
    customer had already written.)"""
    if len(missing) == len(_COMPLAINT_ASK_ITEMS):
        return _COMPLAINT_DETAILS_FALLBACK_ASK.format(customer_name=name)
    items = "\n".join(f"{i}. {_COMPLAINT_ASK_ITEMS[m]}" for i, m in enumerate(missing, 1))
    return (f"Dear {name},\n\nThank you for registering your complaint, and we're truly "
            "sorry for the trouble.\n\nSo we can escalate this to the right team quickly, "
            f"could you please share:\n{items}\n\nAs soon as we have "
            f"{'these' if len(missing) > 1 else 'this'}, we'll raise it with our support "
            "team right away.\n\nRegards,\nTeam Durian")


_ASK_ORDER_RE = re.compile(r"\b(order\s*(id|number|no)|invoice|bill\s*(number|no)?)\b", re.I)
_ASK_PHONE_RE = re.compile(r"\b(?:phone|mobile)\b|\bcontact\s*(?:number|no)\b", re.I)


def _ask_repeats_known(ask: str, have_order: bool, have_phone: bool) -> bool:
    """The AI's ask requests something we already have (ISS-263: only the phone
    was missing, yet it asked for the order ID) — use the fixed ask instead."""
    return bool((have_order and _ASK_ORDER_RE.search(ask or ""))
                or (have_phone and _ASK_PHONE_RE.search(ask or "")))


def _complaint_text_reason(text: str) -> str:
    """When the AI is down: the customer's own words as the complaint reason,
    if they wrote more than a line ("mirror found broken in a sealed pack").
    A bare greeting or "very bad service" stays empty and is asked for."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat[:140] if len(re.findall(r"[A-Za-z]{2,}", flat)) >= 12 else ""


async def _end_complaint_wait(conv_id: int, why: str) -> None:
    """The team raised the ticket or forwarded the complaint themselves: stop
    waiting for complaint details, so a later customer reply does not forward
    it again and raise a SECOND ticket (ISS-796, conv 17375)."""
    try:
        attrs = (await chatwoot.get_conversation(conv_id)).get("custom_attributes") or {}
        if not attrs.get("pending_complaint_details"):
            return
        await chatwoot.merge_custom_attributes(conv_id, {"pending_complaint_details": None})
        await chatwoot.remove_label(conv_id, COMPLAINT_DETAILS_NEEDED_LABEL)
        print(f"[complaint-gate] conv {conv_id}: wait ended ({why})")
    except Exception as e:
        print(f"[complaint-gate] conv {conv_id}: could not end the wait ({why}): {e}")


async def _complaint_gate_llm(customer_name: str, text: str,
                              have_phone: bool) -> dict:
    """One LLM call for the complaint gate: judge whether the message states a
    clear REASON for the complaint (what went wrong / which product), and —
    when order id / phone / reason is still missing — draft a warm, empathetic
    reply asking ONLY for what's missing. Returns {"reason": str, "ask_reply":
    str}; reason is a short summary (empty if none stated), ask_reply is "" when
    nothing is missing. Best-effort — empties on failure so the flow never breaks."""
    from llm_client import client
    schema = {
        "name": "complaint_gate", "strict": True,
        "schema": {"type": "object", "additionalProperties": False,
                   "required": ["reason", "order_ref", "ask_reply"],
                   "properties": {"reason": {"type": "string"},
                                  "order_ref": {"type": "string"},
                                  "ask_reply": {"type": "string"}}},
    }
    system = (
        "You are a warm, empathetic customer-support agent for Durian, an Indian "
        "furniture brand, handling a customer COMPLAINT.\n"
        "Return three fields:\n"
        "1. reason — a short (<=140 char) summary of the specific complaint if "
        "the customer states one (the product + what's wrong, e.g. 'recliner "
        "leather peeling within warranty'). Empty string if the message is only "
        "a vague grievance with no actionable specifics ('worst brand', 'very "
        "bad service') and no product/issue named.\n"
        "2. order_ref — the customer's ORDER ID or INVOICE / BILL number if the "
        "message provides one, copied verbatim. ACCEPT a bare value with no "
        "keyword (e.g. '83452 HG', 'D#12345', 'Invoice 948', 'Bill 7788') — this "
        "is how the customer identifies their purchase: an order id for online "
        "orders OR an invoice/bill number for offline store purchases. Empty "
        "string if none is provided. Do NOT treat a GST number, a quantity "
        "(e.g. '8342 hg'), a price/amount, a pincode, a 10-digit phone number, "
        "or a Durian PRODUCT ITEM CODE (letters/number/letters, e.g. "
        "'RICH/37826/HB', 'ADILON/CT' — it names the product, not the order) "
        "as an order_ref.\n"
        "3. ask_reply — to escalate we REQUIRE (a) an order id OR invoice/bill "
        "number, (b) the registered phone, and (c) a clear reason. The reference "
        "is PRESENT if and only if you set order_ref above; the phone is present "
        "per 'Already have phone' below; the reason is present if you set a "
        "non-empty reason. If ANY of the three is still missing, write a short, "
        "warm reply that thanks them for registering the complaint, says we're "
        "sorry to hear it, and asks ONLY for what's still missing — when asking "
        "for the reference, ask for 'your order ID or invoice/bill number'. Never "
        "ask for something already provided. "
        f"Address them as '{customer_name}', plain text, sign off exactly:\n"
        "Regards,\nTeam Durian\n"
        "If all three are already present, return ask_reply as an empty string."
    )
    user = (f"Already have phone: {have_phone}\n\n"
            f"COMPLAINT MESSAGE:\n{text[:2000]}")
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": schema},
        )
        parsed = json.loads(resp.choices[0].message.content) or {}
        return {"reason": (parsed.get("reason") or "").strip(),
                "order_ref": (parsed.get("order_ref") or "").strip(),
                "ask_reply": (parsed.get("ask_reply") or "").strip()}
    except Exception as e:
        print(f"[complaint-gate] LLM gate failed: {e}")
        return {"reason": "", "order_ref": "", "ask_reply": "", "failed": True}


async def _run_complaint_details_gate(conv_id: int, sender_name: str,
                                      sender_email: str, subject: str, body: str,
                                      *, attempt: int) -> tuple[list[str], bool]:
    """One pass of the complaint gate. Returns (audit, proceed).
    proceed=True  → all three slots present, OR the ask cap was reached
                    (forward + ticket anyway); the caller runs its normal
                    forward/ticket, and the captured slots are on
                    complaint_details for the ticket.
    proceed=False → a detail was missing and we auto-sent the ask; the caller
                    MUST skip the forward, ticket, and acknowledgment this pass."""
    text = f"{subject}\n{body}"
    order_ids = _extract_order_ids(text)
    phones    = _extract_phones(text)
    # What the customer's attachment shows counts too (ISS-263, conv 19897: the
    # invoice PDF carried the order numbers and contact number, and the gate
    # still asked for the order ID).
    doc_ref, doc_phones = _document_refs(await _extracted_documents(conv_id))
    phones = list(dict.fromkeys(phones + doc_phones))
    have_phone = bool(phones)
    name = _resolve_customer_name(sender_name, sender_email)

    gate = await _complaint_gate_llm(name, text, have_phone)
    ai_failed = bool(gate.get("failed"))
    # AI down: the customer's own description is the reason (ISS-796 — a clear
    # "mirror cracked in a sealed pack" email was treated as having none).
    reason = gate.get("reason") or (_complaint_text_reason(body) if ai_failed else "")
    have_reason = bool(reason)
    # Order reference: prefer the keyword/D#-matched regex value; otherwise
    # accept the bare order id / invoice-bill number the LLM pulled from the
    # message — so a customer who just replies "83452 HG" (no keyword) is
    # recognised, and an offline invoice/bill number counts too.
    order_ref = order_ids[0] if order_ids else ((gate.get("order_ref") or "").strip() or doc_ref)
    # A product item code is not an order / invoice number (ISS-647: the agent
    # asked whether "RICH/37827/HB" was an order reference).
    if order_ref and item_codes.resolve(order_ref):
        order_ref = ""
    have_order = bool(order_ref)
    product = "; ".join(item_codes.describe(h) for h in item_codes.find(text))

    def _capture(partial: bool) -> dict:
        return {"order_id": order_ref,
                "phone": phones[0] if phones else "",
                "reason": reason, "captured_at": _now_iso(),
                **({"product": product} if product else {}),
                **({"partial": True} if partial else {})}

    if have_order and have_phone and have_reason:
        await chatwoot.merge_custom_attributes(conv_id, {
            "complaint_details": _capture(False), "pending_complaint_details": None})
        try:
            await chatwoot.remove_label(conv_id, COMPLAINT_DETAILS_NEEDED_LABEL)
        except Exception:
            pass
        return ["🎫 Complaint details complete (order id + phone + reason) — "
                "forwarding + ticketing."], True

    missing_list = [x for x in ("order id" if not have_order else "",
                                "phone" if not have_phone else "",
                                "reason" if not have_reason else "") if x]
    missing = ", ".join(missing_list)
    if attempt >= config.COMPLAINT_DETAILS_MAX_ASKS:
        # Never lose a complaint: proceed with whatever we have, flagged partial.
        await chatwoot.merge_custom_attributes(conv_id, {
            "complaint_details": _capture(True), "pending_complaint_details": None})
        await _flag_agent_needed(conv_id, "email")
        return [f"🎫 Complaint details ({missing}) still missing after {attempt} "
                f"ask(s) — forwarding + ticketing anyway."], True

    if ai_failed:
        # A person must look whenever the AI could not read the complaint.
        await _flag_agent_needed(conv_id, "email")
        if attempt >= 1:
            # Repeating the fixed ask would only send the same email again;
            # stay waiting (a later reply still goes through the gate).
            print(f"[complaint-gate] conv {conv_id}: AI unavailable — not repeating the ask for {missing}")
            return [f"🎫 Complaint details ({missing}) still missing and the AI could not read "
                    f"the reply — the ask was NOT sent again; flagged for the team."], False
    ask = gate.get("ask_reply")
    if not ask or _ask_repeats_known(ask, have_order, have_phone):
        ask = _complaint_fallback_ask(name, missing_list)
    await chatwoot.merge_custom_attributes(conv_id, {
        "pending_complaint_details": {"attempts": attempt + 1, "asked_at": _now_iso()}})
    if sender_email:
        try:
            await chatwoot.send_outgoing_message(conv_id, ask, to_emails=sender_email)
        except Exception as e:
            print(f"[complaint-gate] ask send failed for conv {conv_id}: {e}")
    await _label_conversation(conv_id, COMPLAINT_DETAILS_NEEDED_LABEL)
    print(f"[complaint-gate] conv {conv_id}: auto-sent ask for {missing} (attempt {attempt + 1})")
    return [f"🎫 Complaint details ({missing}) missing — auto-sent request; "
            f"holding forward + ticket."], False


_IST = timezone(timedelta(hours=5, minutes=30))
_HTML_BREAKS = re.compile(r"<\s*(br|/p|/div|/tr|/li|/h[1-6])\b[^>]*>", re.I)
_HTML_DROP = re.compile(r"<(style|script|head)\b.*?</\1>", re.I | re.S)


_HTML_LINK = re.compile(r'<a\b[^>]*?\bhref\s*=\s*"([^"]*)"[^>]*>(.*?)</a>', re.I | re.S)


def _html_link(found) -> str:
    """A link in an HTML email, kept as a link: "Click here" on its own tells
    the reader of a forward nothing (ISS-982). Links to a web page only, and
    not when the words already are the address."""
    url, inner = found.group(1).strip(), found.group(2)
    label = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", inner)).strip()
    if not url.lower().startswith(("http://", "https://")) or not label \
            or html.unescape(url).rstrip("/") in html.unescape(label):
        return inner
    if re.search(r"[\[\]<>()\s]", url) or re.search(r"[\[\]]", label):
        return f"{inner} ({url})"
    return f"[{label}]({url})"


def _html_image(found) -> str:
    """A stored photo keeps its place as the "[image: name]" marker that
    _place_inline_images fills in; any other picture is dropped."""
    tag = found.group(0)
    if "/rails/active_storage/" not in _img_attr(tag, "src"):
        return ""
    return f"[image: {_img_attr(tag, 'alt') or 'photo'}]"


def _html_to_text(markup: str) -> str:
    """Plain text from an HTML email body — keeps line breaks, links and where
    the stored photos were; drops every other tag."""
    if not markup:
        return ""
    text = _HTML_LINK.sub(_html_link, _IMG_TAG.sub(_html_image, _HTML_DROP.sub("", markup)))
    text = _HTML_BREAKS.sub("\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(l.rstrip() for l in text.splitlines())).strip()


def _email_body(m: dict, full: bool) -> str:
    """One message's text for a forward. full=True keeps the quoted history the
    email carried (Chatwoot's `content` drops it for HTML-only mail); otherwise
    just what's new in that email (Chatwoot's trimmed reply — its `quoted`
    field, despite the name)."""
    email = msg_attrs(m).get("email") or {}
    text, markup = email.get("text_content") or {}, email.get("html_content") or {}
    if full:
        body = text.get("full") or _html_to_text(markup.get("full"))
    else:
        body = text.get("quoted") or markup.get("quoted")
    return (body or m.get("content") or "").strip()


_IMG_TAG = re.compile(r"<img\b[^>]*>", re.I)
_IMG_PLACEHOLDER = re.compile(r"\[(?:image: [^\]\n]+|cid:[^\]\s]+)\]")


def _img_attr(tag: str, name: str) -> str:
    found = re.search(rf'\b{name}\s*=\s*"([^"]*)"', tag, re.I)
    return html.unescape(found.group(1)).strip() if found else ""


def _inline_images(m: dict) -> list:
    """(name, link) of each photo pasted INTO an email's body rather than
    attached to it. Chatwoot stores those and points the email's HTML at the
    stored copy, so they are not in the message's attachments (ISS-979)."""
    email = msg_attrs(m).get("email") or {}
    markup = ((email.get("html_content") or {}).get("full")
              or (email.get("text_content") or {}).get("full") or "")
    out = []
    for tag in _IMG_TAG.findall(markup):
        src = _img_attr(tag, "src")
        if "/rails/active_storage/" in src and src not in [u for _, u in out]:
            out.append((_img_attr(tag, "alt") or "photo", src))
    return out


def _show_image(name: str, url: str) -> str:
    """A photo in a forward: shown in the email, with its link underneath for
    mail apps that block pictures."""
    label = name.replace("[", "").replace("]", "")
    return f"![{label}](<{url}>)\n{url}"


def _place_inline_images(body: str, images: list, keep_rest: bool) -> str:
    """Put each pasted photo where the email's text says it was (Gmail writes
    `[image: name]`, Outlook `[cid:…]`). keep_rest adds the ones with no such
    marker at the end — only for an email shown in full, since a later email's
    unmarked photos are usually the quoted history's."""
    left = list(images)

    def stored(found):
        url = _img_attr(found.group(0), "src")
        hit = next((i for i in left if i[1] == url), None)
        if not hit:
            return found.group(0)
        left.remove(hit)
        return _show_image(*hit)

    def marked(found):
        if not left:
            return found.group(0)
        named = found.group(0)[1:-1].removeprefix("image: ")
        hit = next((i for i in left if i[0] == named), left[0])
        left.remove(hit)
        return _show_image(*hit)

    body = _IMG_PLACEHOLDER.sub(marked, _IMG_TAG.sub(stored, body))
    if keep_rest and left:
        body = "\n\n".join([body] + [_show_image(*i) for i in left]).strip()
    return body


def _is_team_forward(m: dict, customer_email: str) -> bool:
    """An email WE sent to someone other than the customer (a team forward, a
    forwarder confirmation) — not part of the customer's trail."""
    to = msg_attrs(m).get("to_emails")
    if m.get("message_type") not in (1, "outgoing") or not to:
        return False
    to = to if isinstance(to, list) else str(to).split(",")
    return (customer_email or "").strip().lower() not in {t.strip().lower() for t in to}


def _trail_items(messages: list, customer_name: str, customer_email: str):
    """Each email of the trail: (message, incoming, is the first customer email,
    "who — when", text, attachment links). Shared by the text and HTML trails."""
    first_incoming = True
    for m in messages or []:
        mtype = m.get("message_type")
        if m.get("private") or mtype not in (0, 1, "incoming", "outgoing") \
                or _is_team_forward(m, customer_email):
            continue
        incoming = mtype in (0, "incoming")
        first = first_incoming and incoming
        body = _email_body(m, full=first) if incoming else (m.get("content") or "").strip()
        if incoming:
            body = _place_inline_images(body, _inline_images(m), keep_rest=first)
        first_incoming = first_incoming and not incoming
        links = [a.get("data_url") for a in (m.get("attachments") or []) if a.get("data_url")]
        if not body and not links:
            continue
        who = (customer_name or customer_email or "Customer") if incoming else "Team Durian"
        when = datetime.fromtimestamp(int(m.get("created_at") or 0), _IST).strftime("%d %b %Y, %I:%M %p")
        yield m, incoming, first, f"{who} — {when}", body, links


def _email_thread(messages: list, customer_name: str, customer_email: str,
                  max_chars: int = 50000) -> str:
    """The whole email trail for a team forward, oldest first: every customer
    email and every reply we sent the customer (our own team forwards are left
    out), each with who/when, any attachment links and the photos the customer
    pasted into the email itself. The FIRST customer
    email keeps its full text, quoted history included (it may carry an older
    thread); later ones show only what's new, since each reply already quotes
    the previous one. Private notes / activity rows never appear."""
    blocks = []
    for _m, _incoming, _first, heading, body, links in _trail_items(
            messages, customer_name, customer_email):
        block = f"{heading}:\n{body}"
        if links:
            block += "\nAttachments:\n" + "\n".join(links)
        blocks.append(block)
    thread = "\n\n----\n\n".join(blocks)
    if len(thread) > max_chars:
        thread = thread[:max_chars] + "\n\n[…trail shortened — see the full conversation in ORM]"
    return thread


def _forward_html(body: str, trail: str, messages: list, customer_name: str,
                  customer_email: str) -> str:
    """The forward `body` (which contains `trail`) with every email looking as
    the customer sent it: tables, buttons, colours (ISS-988: a consumer-helpline
    grievance reached escalation@ without its table and its button). "" when no
    email in it has HTML, or on any problem — the text version is sent then."""
    try:
        blocks, found = [], False
        for m, incoming, first, heading, text, links in _trail_items(
                messages, customer_name, customer_email):
            markup = (((msg_attrs(m).get("email") or {}).get("html_content")) or {}).get("full") or ""
            shown = email_html.fragment(markup, new_only=not first, expected=text) if incoming else ""
            found = found or bool(shown)
            blocks.append(email_html.block(heading, shown or email_html.text(text), links))
        return email_html.wrap(body, trail, "".join(blocks)) if found else ""
    except Exception as e:  # noqa: BLE001 — never lose a forward over its looks
        print(f"[forward] original format skipped ({type(e).__name__}: {e}) — sending text")
        return ""


async def _handle_complaint_details_reply(conv_id: int, data: dict,
                                          conv: dict, pending: dict) -> dict:
    """Customer replied on a complaint awaiting details. Re-runs the gate; if it
    now has everything (or hits the cap) it runs the full complaint action layer
    (forward + ticket) via _phase2_execute_actions."""
    reply   = data.get("content") or ""
    sender  = (conv.get("meta") or {}).get("sender") or {}
    name, email = sender.get("name") or "", sender.get("email") or ""
    # The ORIGINAL complaint (first incoming) is what we forward to the team —
    # not the customer's reply (which quotes our ask email). It also gives the
    # gate full context: the reason usually lives in the original complaint,
    # while the order id / phone come in the reply.
    try:
        messages = await chatwoot.get_conversation_messages(conv_id)
    except Exception:
        messages = []
    orig_subject, orig_content = _conv_first_incoming_body(messages)
    orig_subject = orig_subject or \
        ((data.get("content_attributes") or {}).get("email") or {}).get("subject") or ""
    combined = "\n\n".join(t for t in (orig_content, reply) if t).strip() or reply
    audit, proceed = await _run_complaint_details_gate(
        conv_id, name, email, orig_subject, combined,
        attempt=int(pending.get("attempts") or 1))
    if not proceed:
        print(f"[complaint-gate] conv {conv_id}: reply re-entry → still missing")
        return {"handled": "complaint_details_reply", "audit": audit}
    # Details complete (or cap) → run the complaint action layer, forwarding the
    # ENTIRE thread (complaint → our ask → their reply) rather than one message.
    custom = conv.get("custom_attributes") or {}
    category_result = custom.get("email_category_v2") or {"category": "complaint",
                                                          "action": "forward"}
    rule = (classifier._ROUTING_RULES.get("categories") or {}).get("complaint")
    thread = _email_thread(messages, name, email) or (orig_content or reply)
    extra = await _phase2_execute_actions(
        conv_id, category_result, rule, name, email,
        thread, orig_subject,
        email_category="legitimate", complaint_gate_done=True)
    print(f"[complaint-gate] conv {conv_id}: details complete → ran action layer")
    return {"handled": "complaint_details_reply", "audit": audit + (extra or [])}


async def _phase2_execute_actions(conv_id: int,
                                  category_result: dict,
                                  rule: Optional[dict],
                                  sender_name: str,
                                  sender_email: str,
                                  original_content: str,
                                  original_subject: str,
                                  email_category: str = "",
                                  manual: bool = False,
                                  complaint_gate_done: bool = False) -> list[str]:
    """Phase 2B action layer: when PHASE_2_DRY_RUN is off, ACTUALLY send the
    acknowledgment + (for forward categories) the forwarded email via
    Chatwoot's outbound channel. Both use the conversation's existing
    SMTP — no new email credentials anywhere.

    Returns a list of markdown lines to append to the audit private note
    so the agent sees a short "📤 Sent acknowledgment / 📤 Forwarded to X"
    summary inline with the categorizer's decision."""
    cat_key = category_result.get("category") or "fallback"
    action  = category_result.get("action")   or "in_channel"
    name    = _resolve_customer_name(sender_name, sender_email)
    template = _resolve_acknowledgment_template(cat_key)
    audit: list[str] = []

    # Deal-vertical lead → an agent still has to click Create Deal. Surface it in
    # the unified "Agent needs" section (Email channel) now; _clear_agent_needed
    # fires when the deal is created (create-deal endpoint) or the conv resolves.
    if cat_key in _DEAL_VERTICAL_LABEL:
        await _flag_agent_needed(conv_id, "email")

    # ── Complaint-details gate ──────────────────────────────────────────
    # Before forwarding a complaint to support AND creating its Zoho ticket,
    # require order id + registered phone + reason. Missing any → auto-send one
    # empathetic ask and STOP this pass (no ack, no forward, no ticket); the
    # customer's reply re-enters via _handle_complaint_details_reply. Skipped
    # when the re-entry already ran the gate (complaint_gate_done).
    if (cat_key == "complaint" and config.COMPLAINT_DETAILS_GATE_ENABLED
            and not complaint_gate_done):
        gate_audit, proceed = await _run_complaint_details_gate(
            conv_id, sender_name, sender_email,
            original_subject, original_content, attempt=0)
        if not proceed:
            return gate_audit

    # ── Customer acknowledgment ─────────────────────────────────────────
    # Sent only when EMAIL_CUSTOMER_ACK_ENABLED=true. During the prod test
    # phase the flag is off — forwards still run, but no customer email
    # goes out. Flip the env var on the VM when the client is ready.
    #
    # Pass the customer email as an EXPLICIT to_emails. Without it,
    # Chatwoot's defaulting-to-contact behaviour proved unreliable
    # (the conv 192 incident) — and Chatwoot's mailer reads to_emails
    # from the latest outgoing message rather than the in-flight one, so
    # the explicit recipient is what makes the upstream-patched mailer
    # do the right thing.
    # Complaint acks are held back and sent AFTER the Zoho ticket is created
    # (below), so the customer's reference number can ride along in the same
    # email. Stashed as (recipient, base_body) when that path applies.
    deferred_complaint_ack: Optional[tuple[str, str]] = None
    if not _EMAIL_CUSTOMER_ACK_ENABLED:
        audit.append("ℹ️ Customer acknowledgment is disabled (flag off).")
    elif (rule and rule.get("acknowledge_customer") is False) or (
            (not rule or rule.get("acknowledge_customer") is None) and cat_key in _NO_ACK_CATEGORIES):
        # General-information (and similar FYI categories) don't warrant an
        # acknowledgment by default. The UI config can override this explicitly.
        audit.append(
            f"ℹ️ Acknowledgment skipped — '{cat_key}' is a no-acknowledgment "
            f"category or disabled by configuration."
        )
    elif email_category == "automated" or _is_no_reply_sender(sender_email):
        # Automated / OTP / third-party no-reply mail has no human recipient —
        # never acknowledge it (the forward, if any, still runs below).
        audit.append(
            f"ℹ️ Acknowledgment skipped — automated / no-reply sender "
            f"({sender_email})."
        )
    elif cat_key == "existing_order_enquiry" and config.ORDER_LOOKUP_ENABLED:
        # The BMS order-lookup flow (below) owns the customer-facing reply for
        # existing-order enquiries — it thanks the customer AND either shares
        # the order details or asks for the required order id + phone in ONE
        # email. Sending the generic acknowledgment too would be a duplicate.
        audit.append(
            "ℹ️ Acknowledgment skipped — order-lookup owns the customer reply."
        )
    elif cat_key in _DEAL_DETAILS_CATEGORIES and config.DEAL_DETAILS_GATE_ENABLED:
        # The deal-details gate (below) owns the reply for bulk order / FHC /
        # door: it either asks for the required phone + city or acknowledges the
        # registered enquiry — one email either way, so skip the generic ack.
        audit.append(
            "ℹ️ Acknowledgment skipped — deal-details gate owns the customer reply."
        )
    elif (cat_key == "product_enquiry" and action != "forward"
            and config.RETAIL_ROUTING_ENABLED):
        # The retail routing gate (below) owns the reply for product enquiries —
        # EXCEPT a laminate enquiry, which the vertical router turned into a
        # forward (action == "forward") to Cedar India; that gets the normal
        # forward + acknowledgment instead of the retail gate.
        # it asks for the city or lists the city's showrooms in ONE email, so the
        # generic acknowledgment would be a duplicate.
        audit.append(
            "ℹ️ Acknowledgment skipped — retail routing gate owns the customer reply."
        )
    elif sender_email and (
            (action == "forward" and rule and (rule.get("forward_to") or rule.get("display_name")))
            or template):
        # FORWARD categories get a DYNAMIC acknowledgment built from the resolved
        # rule (department = display_name, direct contact = forward_to). This
        # covers any category the client adds via the Routing Config UI with no
        # per-category template. Non-forward (in-channel) categories keep their
        # static template.
        if action == "forward" and rule and (rule.get("forward_to") or rule.get("display_name")):
            ack_body = _build_forward_ack(name, rule)
        else:
            ack_body = (template.get("body") or "").format(
                customer_name    = name,
                original_subject = original_subject or "",
            )
            # Share the handling team's direct email when the rule/vertical is
            # flagged share_executive_email (client col G).
            if rule and rule.get("share_executive_email") and rule.get("forward_to"):
                ack_body = _append_executive_email(ack_body, rule["forward_to"])
        if cat_key == "complaint":
            # Defer: the ticket doesn't exist yet. Sent after ticket creation
            # so we can append the reference number for the customer.
            deferred_complaint_ack = (sender_email, ack_body)
        else:
            try:
                await chatwoot.send_outgoing_message(
                    conv_id, ack_body, to_emails=sender_email
                )
                audit.append(f"✅ Acknowledgment sent to the customer ({sender_email}).")
            except Exception as e:
                print(f"[phase2b] acknowledgment send failed for conv {conv_id}: {e}")
                audit.append(f"⚠️ Acknowledgment could not be sent: {e}")

    # ── Forward to the concerned department (forward categories only) ──
    # Uses Chatwoot's `to_emails` override so the email goes to the
    # department address (NOT the customer). cc/bcc applied per the YAML
    # rule; customer optionally Cc'd when the rule says so.
    forwarded_ok = False
    if action == "forward" and rule:
        forward_to = (rule.get("forward_to") or "").strip()
        cc_list    = list(rule.get("cc") or [])
        if rule.get("include_customer_in_cc") and sender_email:
            cc_list.append(sender_email)
        bcc_list   = list(rule.get("bcc") or [])
        # LOCAL TESTING: redirect the whole team forward to one inbox (env-gated,
        # off in prod). Keeps only the customer Cc; drops team Cc/Bcc.
        if _LOCAL_FORWARD_OVERRIDE:
            keep_customer = bool(rule.get("include_customer_in_cc") and sender_email)
            forward_to = _LOCAL_FORWARD_OVERRIDE
            cc_list    = [sender_email] if keep_customer else []
            bcc_list   = []
            audit.append(f"🧪 Local test: team forward redirected to {forward_to}.")

        if not forward_to:
            audit.append("⚠️ Forward skipped: no `forward_to` in routing rule")
        else:
            # Compose the forwarded body. Customer-safe wording: the
            # customer is Cc'd on this email for complaint/legal/doors, so
            # it must NOT expose internal routing jargon ("auto-forwarded by
            # routing bridge", category enum, etc.). Reads like a normal
            # professional internal forward of the customer's message.
            # The complete email trail, not just the message that triggered the
            # forward — later customer emails and our replies included.
            trail_messages = await chatwoot.get_conversation_messages(conv_id)
            forward_trail = _email_thread(trail_messages, sender_name, sender_email) \
                or original_content.strip()
            if cat_key == "complaint":
                fwd_lines = [f"Forwarding this complaint from {sender_name or sender_email} "
                             "for your review and necessary action.", ""]
                # Structured slots gathered by the complaint-details gate, so the
                # team has the key facts up front.
                try:
                    _cd = ((await chatwoot.get_conversation(conv_id)).get(
                        "custom_attributes") or {}).get("complaint_details") or {}
                except Exception:
                    _cd = {}
                det = [f"Reason: {_cd['reason']}" if _cd.get("reason") else "",
                       f"Order ID: {_cd['order_id']}" if _cd.get("order_id") else "",
                       f"Registered phone: {_cd['phone']}" if _cd.get("phone") else ""]
                det = [d for d in det if d]
                if det:
                    fwd_lines += det + [""]
            else:
                fwd_lines = [f"Forwarding the message below from "
                             f"{sender_name or sender_email} for your review and "
                             "necessary action.", ""]
            fwd_lines += [
                f"From: {sender_name or '(unknown)'} <{sender_email}>",
                f"Subject: {original_subject or '(no subject)'}",
                "",
                "----------------------------------------",
                "",
                forward_trail,
                "",
                "----------------------------------------",
                "Regards,",
                "Team Durian",
            ]
            forward_body = "\n".join(fwd_lines)
            # suppress_forward: keep the full sector/region classification (it
            # drives CRM deal creation) but DON'T email any team — the client
            # wants bulk orders qualified in-channel, not forwarded. The
            # sector/region audit + labels below still run for agent context.
            suppress = bool(rule.get("suppress_forward"))
            try:
                if suppress:
                    audit.append("📭 Not forwarded to any team (client policy) — "
                                 "the lead is qualified in-channel; create the deal "
                                 "to resolve.")
                else:
                    await chatwoot.send_outgoing_message(
                        conv_id,
                        forward_body,
                        to_emails  = forward_to,
                        cc_emails  = ", ".join(cc_list)  if cc_list  else None,
                        bcc_emails = ", ".join(bcc_list) if bcc_list else None,
                        email_html = _forward_html(forward_body, forward_trail, trail_messages,
                                                   sender_name, sender_email) or None,
                    )
                    forwarded_ok = True
                    audit.append(f"📨 Forwarded to {forward_to}.")
                # For bulk orders, show which sector (government/private) drove
                # the destination so the agent sees the routing decision.
                if category_result.get("sector"):
                    _sec = category_result["sector"]
                    _sc  = int(round(float(category_result.get("sector_confidence") or 0) * 100))
                    audit.append(
                        f"🏛️ Buyer sector: **{_sec}** ({_sc}% confident)"
                        + (f" — {category_result['sector_reason']}"
                           if category_result.get("sector_reason") else ""))
                # For private bulk orders, show the region that drove routing.
                if category_result.get("region"):
                    _rg = category_result["region"]
                    _rc = int(round(float(category_result.get("region_confidence") or 0) * 100))
                    audit.append(
                        f"🗺️ Region: **{_rg}** ({_rc}% confident)"
                        + (f" — {category_result['region_reason']}"
                           if category_result.get("region_reason") else ""))
                # For doors, show which location bucket drove the destination.
                if category_result.get("doors_location"):
                    _loc = category_result["doors_location"]
                    _lc  = int(round(float(category_result.get("doors_location_confidence") or 0) * 100))
                    audit.append(
                        f"📍 Doors location: **{_loc}** ({_lc}% confident)"
                        + (f" — {category_result['doors_location_reason']}"
                           if category_result.get("doors_location_reason") else ""))
                if cc_list:
                    audit.append(f"Cc: {', '.join(cc_list)}")

                # Tag the conversation so agents can find these emails in one
                # place via the sidebar's Email-handling views. An agent-confirmed
                # send (manual=True) is tagged `manually-sent`; a fully automatic
                # forward is tagged `auto-forwarded`. Best-effort — must not undo
                # the forward.
                # Skip the forwarded/manually-sent tag when nothing was actually
                # sent (suppress_forward) — those labels drive the "Auto-forwarded"
                # sidebar view, which must not list un-forwarded conversations.
                if not suppress:
                    fwd_label = "manually-sent" if manual else "auto-forwarded"
                    try:
                        await chatwoot.add_label(conv_id, fwd_label)
                        audit.append(f"🏷️ Tagged {fwd_label}.")
                    except Exception as e:
                        print(f"[phase2b] add_label failed for conv {conv_id}: {e}")

                # Bulk orders also get a sector label (bulk-government /
                # bulk-private) so agents can see + filter the buyer sector at a
                # glance, not just read it in the note.
                if category_result.get("sector"):
                    sec_label = f"bulk-{category_result['sector']}"
                    try:
                        await chatwoot.add_label(conv_id, sec_label)
                        audit.append(f"🏷️ Tagged {sec_label}.")
                    except Exception as e:
                        print(f"[phase2b] sector add_label failed for conv {conv_id}: {e}")

                # Private bulk orders also get a region label (region-karnataka …).
                if category_result.get("region") and category_result.get("region") != "other":
                    rg_label = f"region-{category_result['region']}"
                    try:
                        await chatwoot.add_label(conv_id, rg_label)
                        audit.append(f"🏷️ Tagged {rg_label}.")
                    except Exception as e:
                        print(f"[phase2b] region add_label failed for conv {conv_id}: {e}")

                # Doors get a location label (doors-bangalore / doors-other).
                if category_result.get("doors_location"):
                    loc_label = f"doors-{category_result['doors_location']}"
                    try:
                        await chatwoot.add_label(conv_id, loc_label)
                        audit.append(f"🏷️ Tagged {loc_label}.")
                    except Exception as e:
                        print(f"[phase2b] doors add_label failed for conv {conv_id}: {e}")
            except Exception as e:
                print(f"[phase2b] forward send failed for conv {conv_id}: {e}")
                audit.append(f"⚠️ Forward could not be sent: {e}")
    elif action == "in_channel":
        # In-channel categories aren't forwarded — the conversation stays
        # open for an agent to handle. Say so plainly in the note.
        audit.append("This conversation stays here for the team to assist.")

    # ── BMS order lookup (existing-order enquiries only) ────────────────
    # Fetch the customer's order(s) and draft everything for the agent —
    # or draft a "please share your order no. / phone" ask when the email
    # carries no identifiers. Best-effort: a lookup failure produces an
    # audit line, never blocks the ack/CRM steps around it.
    if cat_key == "existing_order_enquiry" and config.ORDER_LOOKUP_ENABLED:
        try:
            audit += await _run_order_lookup(
                conv_id, sender_name, sender_email,
                original_subject, original_content, attempt=0)
        except Exception as e:
            print(f"[order-lookup] unexpected error for conv {conv_id}: {e}")
            audit.append(f"⚠️ BMS order lookup errored: {e}")

    # ── Deal-details gate (bulk order / FHC / door) ─────────────────────
    # Require the customer's phone + city before a deal can be created. When
    # missing, auto-send an AI-drafted request (replacing the generic ack);
    # when present, capture them + acknowledge and mark the enquiry deal-ready.
    if cat_key in _DEAL_DETAILS_CATEGORIES and config.DEAL_DETAILS_GATE_ENABLED:
        try:
            audit += await _run_deal_details_gate(
                conv_id, sender_name, sender_email,
                original_subject, original_content, cat_key, attempt=0)
        except Exception as e:
            print(f"[deal-gate] unexpected error for conv {conv_id}: {e}")
            audit.append(f"⚠️ Deal-details gate errored: {e}")

    # ── Retail routing gate (product enquiry → city → showroom → owner) ──
    # Retail furniture purchase enquiries route to a showroom's CRM owner: ask
    # the city, list the city's showrooms, capture the chosen owner for Create
    # Deal. Owns the customer reply (generic ack suppressed above). A laminate
    # enquiry is a forward (action == "forward") to Cedar India — it skips the
    # retail gate and is handled by the forward block above.
    if (cat_key == "product_enquiry" and action != "forward"
            and config.RETAIL_ROUTING_ENABLED):
        try:
            audit += await _run_retail_gate(
                conv_id, sender_name, sender_email,
                original_subject, original_content, attempt=0)
        except Exception as e:
            print(f"[retail-gate] unexpected error for conv {conv_id}: {e}")
            audit.append(f"⚠️ Retail gate errored: {e}")

    # ── Zoho CRM Contact + Note (qualifying categories only) ────────────
    # Fires for product enquiries / general info / existing-order — the
    # sales-shaped categories. Manual "Push to CRM as Lead/Deal" buttons
    # (PR B) reuse the crm_contact_id we stash here. Best-effort: any CRM
    # failure produces an audit line but doesn't affect ack/forward above.
    if cat_key in config.ZOHO_CRM_AUTO_CATEGORIES:
        ack_sent = any(line.startswith("✅ Acknowledgment sent") for line in audit)
        category_display = (rule or {}).get("display_name") or cat_key
        try:
            crm_line = await _push_contact_and_note(
                conv_id           = conv_id,
                sender_name       = sender_name,
                sender_email      = sender_email,
                subject           = original_subject,
                message_body      = original_content,
                category_key      = cat_key,
                category_display  = category_display,
                ack_sent          = ack_sent,
            )
            if crm_line:
                audit.append(crm_line)
        except Exception as e:
            # find_or_create_contact / create_note already handle their own
            # errors; this catch is for anything unexpected higher up.
            print(f"[crm] unexpected error for conv {conv_id}: {e}")
            audit.append(f"⚠️ CRM push errored unexpectedly: {e}")

    # Product complaints ALSO spin up an assigned Zoho Desk ticket (on top of
    # the email forward + ack above). Only after a successful forward, so a
    # failed handoff doesn't leave a ticket with no email trail.
    ticket_decision_pending = False
    complaint_ticket: Optional[dict] = None
    if forwarded_ok and cat_key == "complaint":
        ticket_lines, ticket_decision_pending, complaint_ticket = \
            await _maybe_create_complaint_ticket(
                conv_id, sender_name, sender_email,
                subject=original_subject, body=original_content)
        audit += ticket_lines
    elif cat_key != "complaint":
        # Non-complaint messages can still quote a ticket number ("what is
        # the status of ticket #253?" often classifies as an order enquiry).
        # No dedup stakes here — nothing is being created — but the agent
        # shouldn't have to hand-search Zoho for a number the customer
        # already gave us. Lookup + link it in the audit note.
        refs = _extract_ticket_refs(f"{original_subject}\n{original_content}")
        for ref in refs:
            try:
                t = await zoho.get_ticket_by_number(ref)
            except Exception as e:
                print(f"[zoho] ref #{ref} lookup failed: {e}")
                continue
            if t:
                link = f"[#{t['number']}]({t['url']})" if t.get("url") else f"#{t['number']}"
                audit.append(
                    f"🔎 Message references Zoho ticket {link} — "
                    f"{t.get('status')}: {(t.get('subject') or '')[:80]}")

    # ── Send the deferred complaint acknowledgment ──────────────────────
    # Sent with the reference number once the ticket is CREATED. When the dedup
    # paused for an agent decision (no ticket yet), HOLD the ack — it goes out
    # from the decision panel the moment the agent creates/attaches the ticket
    # (_send_complaint_reference_ack), so the customer gets ONE email with the
    # reference, not a number-less one now and another later.
    if deferred_complaint_ack and ticket_decision_pending:
        audit.append("⏸️ Complaint ack held — ticket decision pending; it goes "
                     "out with the reference once the ticket is created.")
    elif deferred_complaint_ack:
        recipient, ack_body = deferred_complaint_ack
        ref_num = complaint_ticket.get("ticketNumber") if complaint_ticket else None
        if ref_num:
            ack_body = _append_ticket_reference(ack_body, ref_num)
        try:
            await chatwoot.send_outgoing_message(
                conv_id, ack_body, to_emails=recipient
            )
            suffix = f" with reference #{ref_num}" if ref_num else ""
            audit.append(
                f"✅ Acknowledgment sent to the customer ({recipient}){suffix}.")
        except Exception as e:
            print(f"[phase2b] complaint acknowledgment send failed for "
                  f"conv {conv_id}: {e}")
            audit.append(f"⚠️ Acknowledgment could not be sent: {e}")

    # Mark the conversation as Phase-2-handled so subsequent webhook fires
    # on this conv (e.g. department replies landing as new incoming
    # messages) don't re-trigger the whole classify-and-forward dance —
    # those need human handling, not another auto-forward loop.
    try:
        await chatwoot.merge_custom_attributes(conv_id, {
            "phase2_handled_at": _now_iso(),
            "phase2_action":     action,
            "phase2_category":   cat_key,
        })
    except Exception as e:
        print(f"[phase2b] failed to mark phase2_handled_at: {e}")

    # ── Auto-resolve once forwarded ──────────────────────────────────────
    # A forwarded conversation is DONE from the inbox's point of view — the
    # internal team owns it now. Resolving keeps the open queue equal to
    # "work still needing a human" (clean reports). Applies to BOTH auto
    # forwards and agent-confirmed sends (both run through this function).
    # Only after a SUCCESSFUL forward — a failed/skipped forward stays open.
    # A customer reply auto-reopens the conversation in Chatwoot, so nothing
    # gets lost. In-channel categories never reach here (forwarded_ok=False).
    # EXCEPT when the complaint dedup paused for an agent decision: resolving
    # would bury the pending attach-vs-create choice in the resolved queue,
    # and nothing would ever surface it again.
    if ticket_decision_pending:
        audit.append("ℹ️ Left open — a Zoho ticket decision is pending above.")
    elif forwarded_ok and config.RESOLVE_AFTER_FORWARD:
        try:
            await chatwoot.toggle_status(conv_id, "resolved")
            audit.append("✅ Conversation resolved (handed to the team).")
        except Exception as e:
            print(f"[phase2b] auto-resolve failed for conv {conv_id}: {e}")
            audit.append(f"⚠️ Auto-resolve failed: {e}")

    return audit


def _render_phase2_dry_run_preview(category_result: dict,
                                   rule: Optional[dict],
                                   sender_name: str,
                                   sender_email: str,
                                   original_subject: str) -> list[str]:
    """Render the dry-run preview as a list of markdown lines, ready to be
    appended to the categorizer's private note. Returns an empty list when
    Phase 2A is disabled or when there's nothing to preview."""
    if not _PHASE_2_DRY_RUN:
        return []

    cat_key = category_result.get("category") or "fallback"
    action  = category_result.get("action")   or "in_channel"
    name    = _resolve_customer_name(sender_name, sender_email)
    template = _resolve_acknowledgment_template(cat_key)

    # Review-mode banner — plain language, no "Phase 2A / dry-run" jargon.
    lines = ["_⏳ Automated handling is in review mode — nothing has been "
             "sent yet. This is a preview of what would happen:_"]

    if action == "forward" and rule:
        forward_to = rule.get("forward_to") or "(not configured)"
        cc_list    = rule.get("cc") or []
        bcc_list   = rule.get("bcc") or []
        include_customer = bool(rule.get("include_customer_in_cc"))
        cc_effective = list(cc_list) + ([sender_email] if include_customer and sender_email else [])

        lines.append("")
        lines.append(f"📨 Would forward to **{forward_to}**.")
        if cc_effective:
            lines.append(f"Cc: {', '.join(cc_effective)}")
        if bcc_list:
            lines.append(f"Bcc: {', '.join(bcc_list)}")

    if template:
        if (rule and rule.get("acknowledge_customer") is False) or (
                (not rule or rule.get("acknowledge_customer") is None) and cat_key in _NO_ACK_CATEGORIES):
            lines.append("")
            lines.append("🚫 Acknowledgment skipped — disabled by configuration.")
        else:
            body = (template.get("body") or "").format(
                customer_name    = name,
                original_subject = original_subject or "",
            )
            lines.append("")
            lines.append("✅ Would acknowledge the customer with:")
            for body_line in body.rstrip().splitlines():
                lines.append(f"> {body_line}" if body_line else ">")
    elif action == "in_channel":
        lines.append("")
        lines.append("This conversation would stay here for the team to assist.")

    return lines


# ── Document extraction: bills / receipts / order screenshots ─────────────
# Fire-and-forget task scheduled by handle_message_created for every
# incoming non-comment message. Gating (attachment types, bill-ish text
# regex), idempotency (per-attachment / per-message source keys) and all
# LLM plumbing live in document_extractor; this wrapper owns persistence
# and the agent-facing private note. Never raises.
MAX_TRACKED_DOCUMENTS = 20

# Strong references to in-flight extraction tasks. asyncio's event loop
# only holds WEAK references to tasks — a bare create_task() with the
# return value dropped can be garbage-collected MID-FLIGHT (documented
# CPython behaviour), silently killing the extraction. Tasks remove
# themselves on completion via the done-callback.
_EXTRACTION_TASKS: set = set()

# Serialises the read-merge-write on extracted_documents. Without it, two
# messages arriving in quick succession run concurrent tasks that both
# read the array before either writes — the slower write silently drops
# the faster one's documents (merge_custom_attributes is read-modify-
# write, not atomic). Single-process bridge → an asyncio.Lock suffices.
_EXTRACTION_WRITE_LOCK = asyncio.Lock()


# conv id → its newest extraction task, so the complaint gate can wait for the
# attachment to be read before deciding what's missing (ISS-263).
_EXTRACTION_BY_CONV: dict = {}


def _schedule_document_extraction(data: dict) -> None:
    task = asyncio.create_task(_maybe_extract_documents(data))
    _EXTRACTION_TASKS.add(task)
    task.add_done_callback(_EXTRACTION_TASKS.discard)
    conv_id = (data.get("conversation") or {}).get("id")
    if conv_id:
        _EXTRACTION_BY_CONV[conv_id] = task
        task.add_done_callback(lambda t, c=conv_id: _EXTRACTION_BY_CONV.get(c) is t
                               and _EXTRACTION_BY_CONV.pop(c, None))


async def _extracted_documents(conv_id: int, wait: float = 20.0) -> list:
    """The bills / invoices read from this chat's attachments — after waiting
    (up to `wait` s) for a read still running on the newest message."""
    task = _EXTRACTION_BY_CONV.get(conv_id)
    if task and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), wait)
        except Exception:  # noqa: BLE001 — slow or failed read: go with what's stored
            pass
    try:
        return ((await chatwoot.get_conversation(conv_id)).get("custom_attributes") or {}) \
            .get("extracted_documents") or []
    except Exception:
        return []


def _document_refs(docs: list) -> tuple[str, list[str]]:
    """(order / invoice number, phones) printed on the customer's attachments."""
    ref, phones = "", []
    for d in docs or []:
        ref = ref or str(d.get("order_id") or d.get("invoice_number") or "").split(",")[0].strip()
        details = " ".join(f"{x.get('label')}: {x.get('value')}"
                           for x in d.get("other_details") or [] if isinstance(x, dict))
        phones += _extract_phones(details)
    return ref, list(dict.fromkeys(phones))


def _format_document_note(doc: dict) -> str:
    type_label = (doc.get("document_type") or "document").replace("_", " ").title()
    bits = [f"📄 **{type_label} detected**"]
    if doc.get("order_id"):
        bits.append(f"Order `{doc['order_id']}`")
    if doc.get("invoice_number"):
        bits.append(f"Invoice `{doc['invoice_number']}`")
    if doc.get("amount"):
        bits.append(f"{doc.get('currency') or ''} {doc['amount']}".strip())
    if doc.get("document_date"):
        bits.append(doc["document_date"])
    if doc.get("merchant"):
        bits.append(doc["merchant"])
    note = " — ".join([bits[0], " · ".join(bits[1:])]) if len(bits) > 1 else bits[0]
    if doc.get("issue_hint"):
        note += f"\n\n_Issue:_ {doc['issue_hint']}"
    extras = doc.get("other_details") or []
    if extras:
        lines = "\n".join(f"• {d.get('label')}: {d.get('value')}"
                          for d in extras[:8] if d.get("label"))
        note += f"\n\n_Details:_\n{lines}"
    return note


async def _maybe_extract_documents(data: dict) -> None:
    try:
        conv = data.get("conversation") or {}
        conv_id = conv.get("id")
        if not conv_id:
            return

        attachments = data.get("attachments") or []
        content = data.get("content") or ""
        message_id = data.get("id")

        # Cheap pre-gate before any network/LLM work.
        has_media = any(a.get("file_type") in ("image", "file") for a in attachments)
        if not has_media and not document_extractor.text_looks_billish(content):
            return

        await extract_and_store(conv_id, message_id, content, attachments)
    except Exception as e:  # noqa: BLE001 — fire-and-forget task, never raise
        print(f"[docs] extraction task failed: {type(e).__name__}: {e}")


async def extract_and_store(conv_id: int, message_id, content: str,
                            attachments: list) -> list[dict]:
    """Read the bills / invoices in one message, store them on the
    conversation (extracted_documents) with a private note, and return every
    document read from that message — new or already stored. Also the chat
    agent's document_reader_hook (ISS-858): the email path used to be the only
    caller."""
    # Idempotency: source keys of everything already extracted on this
    # conversation. Webhook payload may be stale, so refetch.
    try:
        conv_data = await chatwoot.get_conversation(conv_id)
        existing_docs = (conv_data.get("custom_attributes") or {}) \
            .get("extracted_documents") or []
    except Exception:
        existing_docs = []
    seen_keys = {d.get("source_key") for d in existing_docs}

    # Runs in a detached task, so nest via explicit ids (not OTel context).
    _lf = tracing.message_parent(conv_id, message_id, name="document-extraction")
    results = await document_extractor.extract_for_message(
        content, attachments, message_id, seen_keys, lf_parent=_lf
    )
    earlier = [d for d in existing_docs if str(d.get("message_id")) == str(message_id)]
    if not results:
        return earlier

    for doc in results:
        doc["extracted_at"] = _now_iso()
        doc["message_id"] = message_id

    # Persist under the lock: re-read the authoritative array, drop any
    # result another concurrent task already stored (webhook retries),
    # then merge newest-first, deduped by source_key, capped — same
    # shape discipline as zoho_tickets. The slow LLM work above stays
    # OUTSIDE the lock; only the read-merge-write is serialised.
    async with _EXTRACTION_WRITE_LOCK:
        try:
            conv_data = await chatwoot.get_conversation(conv_id)
            existing_docs = (conv_data.get("custom_attributes") or {}) \
                .get("extracted_documents") or []
        except Exception:
            pass  # keep the pre-extraction snapshot from above
        stored_keys = {d.get("source_key") for d in existing_docs}
        results = [r for r in results if r.get("source_key") not in stored_keys]
        if not results:
            return earlier
        merged = (results + existing_docs)[:MAX_TRACKED_DOCUMENTS]
        await chatwoot.merge_custom_attributes(conv_id, {
            "extracted_documents": merged,
        })

    for doc in results:
        try:
            await chatwoot.post_private_note(conv_id, _format_document_note(doc))
        except Exception as e:
            print(f"[docs] private note failed for conv {conv_id}: {e}")

    print(f"[docs] conv {conv_id}: extracted {len(results)} document(s) "
          f"({', '.join(d.get('document_type') or '?' for d in results)})")
    return results + earlier


social_agent.document_reader_hook = extract_and_store


# ── Handler: first incoming message → spam pipeline + classify + assign ───
def _is_silent_inbox(inbox: dict) -> bool:
    """True when this inbox is in SILENT_EMAIL_INBOXES — connected for observation
    only, so the bridge runs none of the email pipeline on it. Matched by inbox
    NAME (case-insensitive) so it can be set BEFORE the inbox is connected (no
    first-email race), or by numeric inbox id."""
    return _inbox_listed(inbox, config.SILENT_EMAIL_INBOXES)


def _inbox_listed(inbox: dict, entries) -> bool:
    """True when the inbox's NAME (case-insensitive) or numeric id is in
    `entries` (a set of lowercased names / ids from a *_INBOXES env)."""
    if not entries:
        return False
    name = (inbox.get("name") or "").strip().lower()
    inbox_id = inbox.get("id")
    return (bool(name) and name in entries) or (inbox_id is not None and str(inbox_id) in entries)


def _is_info_routing_inbox(inbox: dict) -> bool:
    """info@durian.in routing is on and this is its inbox (INFO_ROUTING_INBOXES)."""
    return bool(config.INFO_ROUTING_ENABLED) and _inbox_listed(inbox, config.INFO_ROUTING_INBOXES)


# ── info@durian.in routing ────────────────────────────────────────────────
# The general mailbox gets its own categories + owners (info_routing.py /
# info_routing_rules.yaml): forward to the owner when one is set and the AI is
# sure, otherwise label + note and leave it in the inbox. No acknowledgement to
# the sender, no CRM contact/deal, no Zoho ticket — the hello@ pipeline never
# runs here.
_INFO_LABELS_ENSURED: set = set()


async def _info_label(conv_id: int, label: str) -> None:
    """Best-effort label (created once per process, kept off the sidebar)."""
    try:
        if label not in _INFO_LABELS_ENSURED:
            await chatwoot.ensure_label(label, show_on_sidebar=False)
            _INFO_LABELS_ENSURED.add(label)
        await chatwoot.add_label(conv_id, label)
    except Exception as e:
        print(f"[info] label '{label}' failed for conv {conv_id}: {e}")


def _message_from(m: dict) -> str:
    """Sender address of one email message: the email's From, else the
    message sender's contact email."""
    frm = (msg_attrs(m).get("email") or {}).get("from")
    if isinstance(frm, list):
        frm = frm[0] if frm else ""
    return (str(frm or "") or ((m.get("sender") or {}).get("email") or "")).strip().lower()


# Routing-rule fields that name the people we send enquiries to.
_OUR_CONTACT_FIELDS = {"forward_to", "cc", "bcc", "owner_email"}


def _our_contacts(rules) -> set:
    """Every address in the routing rules' recipient fields, lowercased: the
    departments, the store owners and outside contacts such as the laminate team."""
    found = set()
    if isinstance(rules, dict):
        for key, value in rules.items():
            if key in _OUR_CONTACT_FIELDS:
                found |= info_routing.email_addresses(value)
            else:
                found |= _our_contacts(value)
    elif isinstance(rules, list):
        for item in rules:
            found |= _our_contacts(item)
    return found


async def _is_our_contact_replying(conv_id, data: dict, sender_email: str) -> bool:
    """One of our own people or forwarding contacts answering an email our team
    started (ISS-1085, conv 27888: the laminate contact wrote "Acknowledged" and
    got a customer acknowledgment plus their own email forwarded back; conv 7036
    even became a CRM deal). That is a reply to the team, not an enquiry."""
    frm = _message_from(data) or (sender_email or "").strip().lower()
    if not conv_id or not frm:
        return False
    if not info_routing.is_internal(frm, config.INTERNAL_EMAIL_DOMAINS) \
            and frm not in _our_contacts(classifier._effective_rules()):
        return False
    messages = await chatwoot.get_conversation_messages(conv_id)
    return bool(messages) and messages[0].get("message_type") in (1, "outgoing")


def _info_trail_messages(messages: list) -> list:
    """The thread minus incoming mail from our own people and machines (an
    owner replying to a forward, a bounce) — the forward is about the outside
    sender's emails."""
    keep = []
    for m in messages or []:
        if m.get("message_type") in (0, "incoming"):
            frm = _message_from(m)
            if info_routing.is_internal(frm, config.INTERNAL_EMAIL_DOMAINS) \
                    or info_routing.is_automated(frm):
                continue
        keep.append(m)
    return keep


async def _info_send(conv_id: int, body: str, to: list, cc: list, bcc: Optional[list] = None,
                     email_html: str = "") -> None:
    await chatwoot.send_outgoing_message(
        conv_id, body, to_emails=", ".join(to), cc_emails=", ".join(cc) if cc else None,
        bcc_emails=", ".join(bcc) if bcc else None, email_html=email_html or None)


def _info_dest(to: list, cc: list, bcc: list) -> str:
    """"a@x (Cc b@x, Bcc c@x)" for the private note."""
    extra = [f"{k} {', '.join(v)}" for k, v in (("Cc", cc), ("Bcc", bcc)) if v]
    return ", ".join(to) + (f" ({', '.join(extra)})" if extra else "")


async def _handle_info_inbox(data: dict) -> dict:
    """An incoming email on the info@ inbox: route a new thread, or pass a
    follow-up in a forwarded thread on to the same owners."""
    conv = data.get("conversation") or {}
    conv_id = conv.get("id")
    if not conv_id:
        return {"ignored": True, "reason": "no_conversation_id"}
    try:
        full = await chatwoot.get_conversation(conv_id)
    except Exception as e:
        print(f"[info] conv {conv_id}: get_conversation failed: {e}")
        full = conv
    state = (full.get("custom_attributes") or {}).get("info_routing") or {}
    if state:
        return await _info_followup(conv_id, full, state, data)

    additional = full.get("additional_attributes") or conv.get("additional_attributes") or {}
    subject = additional.get("mail_subject") or additional.get("subject") or ""
    sender = (full.get("meta") or conv.get("meta") or {}).get("sender") or {}
    sender_email = (sender.get("email") or _message_from(data)).strip().lower()
    sender_name = sender.get("name") or ""
    content = data.get("content") or _email_body(data, full=True)
    try:
        d = await info_routing.decide(content, sender_email, subject)
    except Exception as e:  # rules file missing/broken → leave the email as it is
        print(f"[info] conv {conv_id}: routing skipped ({type(e).__name__}: {e})")
        return {"ignored": True, "reason": "info_routing_error"}

    lines = info_routing.note_header(d)
    to, cc = list(d.get("forward_to") or []), list(d.get("cc") or [])
    bcc = list(d.get("bcc") or [])
    forwarded = False
    mail = msg_attrs(data).get("email") or {}
    team_has_it = info_routing.already_addressed(
        d, info_routing.load_rules(),
        info_routing.email_addresses(mail.get("to"), mail.get("cc")))
    if team_has_it:
        # ISS-959: the sender already wrote to the right team (a complaint To
        # customersupport@ with info@ in copy) — forwarding it again adds nothing.
        lines.append(f"✉️ Already sent to {', '.join(team_has_it)} by the sender — "
                     "nothing to forward.")
        d = {**d, "route": "already_addressed"}
    elif d["route"] == "forward":
        if _LOCAL_FORWARD_OVERRIDE:
            to, cc, bcc = [_LOCAL_FORWARD_OVERRIDE], [], []
            lines.append(f"🧪 Local test: forward redirected to {_LOCAL_FORWARD_OVERRIDE}.")
        dest = _info_dest(to, cc, bcc)
        if config.INFO_ROUTING_DRY_RUN:
            lines.append(f"🧪 Trial run — would forward to {dest}. Nothing was sent.")
        else:
            try:
                messages = _info_trail_messages(await chatwoot.get_conversation_messages(conv_id))
                trail = _email_thread(messages, sender_name, sender_email) or content.strip()
                fwd = info_routing.forward_body(sender_name, sender_email, subject, trail)
                await _info_send(conv_id, fwd, to, cc, bcc, email_html=_forward_html(
                    fwd, trail, messages, sender_name, sender_email))
                forwarded = True
                lines.append(f"📨 Forwarded to {dest}.")
            except Exception as e:
                print(f"[info] conv {conv_id}: forward failed: {e}")
                lines.append(f"⚠️ The forward to {dest} failed ({e}) — left open.")
    elif d["route"] == "hold":
        lines.append("⏸️ No owner is set for this category yet, so it was left "
                     "here — not forwarded.")
    elif d["route"] == "resolve":
        lines.append("📥 Nothing to action for this kind of mail — not forwarded.")
    else:
        lines.append("⏸️ Left here for a person to check — nothing was sent. To "
                     "send it on, use ⋮ → Forward email.")

    # A "not sure" email gets only the not-sure label — never its guessed
    # category's label, so category labels stay trustworthy for later clean-ups.
    await _info_label(conv_id, info_routing.NOT_SURE_LABEL if d["route"] == "review"
                      else info_routing.label_for(d["category"]))
    if forwarded:
        try:
            await chatwoot.add_label(conv_id, "auto-forwarded")
        except Exception as e:
            print(f"[info] conv {conv_id}: auto-forwarded label failed: {e}")

    state = {"category": d["category"], "route": d["route"],
             "confidence": d.get("confidence"), "source": d.get("source"),
             "forward_to": to if d["route"] == "forward" else [],
             "cc": cc if d["route"] == "forward" else [],
             "bcc": bcc if d["route"] == "forward" else [],
             "forwarded": forwarded,
             "dry_run": bool(d["route"] == "forward" and config.INFO_ROUTING_DRY_RUN),
             "handled_at": _now_iso(), "first_message_id": data.get("id")}
    try:
        await chatwoot.merge_custom_attributes(conv_id, {"info_routing": state})
    except Exception as e:
        print(f"[info] conv {conv_id}: saving routing state failed: {e}")
    if d["route"] == "resolve":
        # ERP copies, newsletters, staff notices and the like: kept for the
        # record, never left in the open or unassigned lists.
        try:
            await chatwoot.toggle_status(conv_id, "resolved")
            lines.append("✅ Resolved automatically.")
        except Exception as e:
            print(f"[info] conv {conv_id}: resolve failed: {e}")
            lines.append(f"⚠️ Could not resolve it automatically ({e}) — left open.")
    elif (forwarded or team_has_it) and config.RESOLVE_AFTER_FORWARD:
        if team_has_it and config.INFO_ROUTING_DRY_RUN:
            lines.append("🧪 Trial run — would resolve it. Left open.")
        else:
            try:
                await chatwoot.toggle_status(conv_id, "resolved")
                lines.append("✅ Resolved — the owner has it now." if forwarded else
                             "✅ Resolved — the team already has it.")
            except Exception as e:
                print(f"[info] conv {conv_id}: resolve failed: {e}")
    try:
        await chatwoot.post_private_note(conv_id, "\n".join(lines))
    except Exception as e:
        print(f"[info] conv {conv_id}: note failed: {e}")
    print(f"[info] conv {conv_id}: {d['category']} → {d['route']}"
          f"{' (forwarded)' if forwarded else ''}")
    return {"info_routing": d["route"], "category": d["category"], "forwarded": forwarded}


async def _info_followup(conv_id: int, full: dict, state: dict, data: dict) -> dict:
    """A new email in a thread we already routed. Only a thread we FORWARDED
    passes it on — to the same owners — and only mail from the outside sender
    (see info_routing.followup_check). Everything else stays as it is."""
    if state.get("route") == "resolve":
        # More automatic mail in an auto-resolved thread: keep it resolved.
        try:
            await chatwoot.toggle_status(conv_id, "resolved")
        except Exception as e:
            print(f"[info] conv {conv_id}: resolve failed: {e}")
        return {"ignored": True, "reason": "info_followup_auto_resolved"}
    if not config.INFO_ROUTING_FOLLOWUPS_ENABLED:
        return {"ignored": True, "reason": "info_followups_off"}
    frm = _message_from(data)
    now = datetime.now(timezone.utc)
    ok, why = info_routing.followup_check(
        state, frm, data.get("id"), now,
        max_per_day=config.INFO_ROUTING_FOLLOWUP_MAX_PER_DAY,
        internal_domains=config.INTERNAL_EMAIL_DOMAINS)
    if not ok:
        print(f"[info] conv {conv_id}: follow-up not forwarded ({why})")
        note = None
        if why == "daily_cap":
            note = ("⏸️ Another email arrived in this thread but was not forwarded — "
                    f"the limit of {config.INFO_ROUTING_FOLLOWUP_MAX_PER_DAY} follow-ups "
                    "per thread in 24 hours was reached.")
        elif why == "internal_sender":
            # One of our own people answered (usually the owner replying to the
            # forward, which comes back to info@). The owner has the thread — keep
            # it resolved instead of letting the reply reopen it.
            note = f"↩️ {frm} replied in this thread — kept resolved; the owner has it."
            if config.RESOLVE_AFTER_FORWARD:
                try:
                    await chatwoot.toggle_status(conv_id, "resolved")
                except Exception as e:
                    print(f"[info] conv {conv_id}: resolve failed: {e}")
        elif why == "automated_sender":
            # Typically a delivery failure for our forward — left open for a person.
            note = (f"⚠️ An automatic message arrived in this thread ({frm}). If it "
                    "is a delivery failure, the forward may not have reached "
                    "everyone — please check.")
        if note:
            try:
                await chatwoot.post_private_note(conv_id, note)
            except Exception:
                pass
        return {"ignored": True, "reason": f"info_followup_{why}"}

    to, cc = list(state.get("forward_to") or []), list(state.get("cc") or [])
    bcc = list(state.get("bcc") or [])
    if _LOCAL_FORWARD_OVERRIDE:
        to, cc, bcc = [_LOCAL_FORWARD_OVERRIDE], [], []
    sender = (full.get("meta") or {}).get("sender") or {}
    contact_name, contact_email = sender.get("name") or "", (sender.get("email") or "").lower()
    subject = (full.get("additional_attributes") or {}).get("mail_subject") or ""
    who = (data.get("sender") or {}).get("name") or contact_name
    try:
        messages = _info_trail_messages(await chatwoot.get_conversation_messages(conv_id))
        trail = _email_thread(messages, contact_name, contact_email) \
            or (data.get("content") or "").strip()
        fwd = info_routing.forward_body(who, frm, subject, trail, followup=True)
        await _info_send(conv_id, fwd, to, cc, bcc, email_html=_forward_html(
            fwd, trail, messages, contact_name, contact_email))
    except Exception as e:
        print(f"[info] conv {conv_id}: follow-up forward failed: {e}")
        try:
            await chatwoot.post_private_note(
                conv_id, f"⚠️ A new email arrived in this thread but forwarding it to "
                         f"{', '.join(to)} failed ({e}).")
        except Exception:
            pass
        return {"ignored": True, "reason": "info_followup_send_failed"}

    try:
        await chatwoot.merge_custom_attributes(
            conv_id, {"info_routing": info_routing.record_followup(state, data.get("id"), now)})
    except Exception as e:
        print(f"[info] conv {conv_id}: saving follow-up state failed: {e}")
    note = f"📨 Follow-up email forwarded to {', '.join(to)}."
    if config.RESOLVE_AFTER_FORWARD:
        try:
            await chatwoot.toggle_status(conv_id, "resolved")
            note += "\n✅ Resolved again — the owner has it."
        except Exception as e:
            print(f"[info] conv {conv_id}: resolve failed: {e}")
    try:
        await chatwoot.post_private_note(conv_id, note)
    except Exception:
        pass
    print(f"[info] conv {conv_id}: follow-up {data.get('id')} forwarded to {to}")
    return {"info_routing": "followup_forwarded", "forwarded": True}


async def handle_message_created(data: dict) -> dict:
    msg_type = data.get("message_type")
    print(f"[msg] message_type={msg_type!r}")

    # Outgoing on the reviews inbox = agent's public reply → post to Google.
    # If it isn't the Google reviews inbox, try the website reviews inbox.
    if msg_type in (1, "outgoing"):
        result = await handle_review_reply(data)
        if result.get("ignored") and result.get("reason") == "not_reviews_inbox":
            return await handle_website_review_reply(data)
        return result

    if msg_type not in (0, "incoming"):
        print(f"[msg] ignoring — not incoming")
        return {"ignored": True, "reason": "not_incoming"}

    # Google Reviews inbox is handled end-to-end by the reviews poller
    # (it ingests the review and drafts the suggestion card). The email
    # pipeline below — categorization card, customer acknowledgment,
    # auto-forwarding, Zoho escalation — must NOT run on reviews.
    inbox      = data.get("inbox") or {}
    inbox_id   = inbox.get("id")
    inbox_type = inbox.get("channel_type") or ""
    if config.REVIEWS_INBOX_ID and inbox_id == config.REVIEWS_INBOX_ID:
        print(f"[msg] ignoring — reviews inbox (handled by reviews poller)")
        return {"ignored": True, "reason": "reviews_inbox"}
    if config.WEBSITE_REVIEWS_INBOX_ID and inbox_id == config.WEBSITE_REVIEWS_INBOX_ID:
        print(f"[msg] ignoring — website reviews inbox (handled by website reviews poller)")
        return {"ignored": True, "reason": "website_reviews_inbox"}

    # info@durian.in routing (INFO_ROUTING_ENABLED): its own categories + owners,
    # instead of the hello@ pipeline. Checked BEFORE the silent-inbox gate so,
    # with the flag off, "Durian Info" stays observation-only exactly as before.
    if _is_info_routing_inbox(inbox):
        return await _handle_info_inbox(data)

    # Operator-silenced inbox (SILENT_EMAIL_INBOXES): connected for OBSERVATION
    # only — mail is visible in Chatwoot but the bridge runs none of the email
    # pipeline (no card, ack, forward or ticket).
    if _is_silent_inbox(inbox):
        print(f"[msg] ignoring — silent inbox '{inbox.get('name')}' (observation only)")
        return {"ignored": True, "reason": "silent_inbox"}

    # A Google-review escalation thread: internal — left to the team.
    if _is_review_escalation_thread(data):
        print(f"[msg] ignoring — internal escalation / forward thread (left to the team)")
        return {"ignored": True, "reason": "review_escalation_thread"}

    # WhatsApp / Instagram / Facebook DMs. We still let the categorizer LABEL
    # the intent (the "Auto-classified as …" note + team), but the email action
    # layer — customer acknowledgment + auto-forwarding — must NOT run on
    # social: those are email-only features. `is_social` gates the action layer
    # further down.
    conv    = data.get("conversation") or {}
    conv_id = conv.get("id")
    # A website-chat inbox the agent runs on (SOCIAL_AGENT_WEBSITE_INBOXES) is a
    # social DM channel too ("website"); other web-widget inboxes are not.
    social_channel = _social_channel_for(inbox_type, conv)
    is_social = bool(social_channel)
    print(f"[msg] conv_id={conv_id}")

    # Meta click-to-WhatsApp ad leads: tag the opening prefill so campaign leads
    # are trackable (label → Chatwoot Label report + lead_source → CRM deal), on
    # ALL WhatsApp inboxes. Runs before the FHC/agent dispatch so it tags no
    # matter which flow then handles the message. Best-effort, idempotent.
    if (social_channel == "whatsapp" and conv_id
            and data.get("message_type") in (0, "incoming")):
        await _maybe_label_customer_message(conv_id)
        campaign_deal = None
        if await _maybe_tag_whatsapp_campaign(conv, conv_id, data.get("content") or "",
                                              data.get("content_attributes")):
            campaign_deal = await _capture_whatsapp_campaign_lead(
                conv, conv_id, data.get("content") or "")
        # Agent-only note showing the ad a click-to-WhatsApp lead came from.
        await _maybe_post_ad_note(conv, conv_id, data)
        if campaign_deal and config.WHATSAPP_CAMPAIGN_ACK_AND_RESOLVE:
            try:
                await _campaign_ack_and_resolve(conv_id, campaign_deal.get("city") or "")
                return {"handled": "campaign_deal_ack", "deal_id": campaign_deal["deal_id"]}
            except Exception as e:
                print(f"[campaign] conv {conv_id}: ack failed ({e}) — the agent replies instead")
        # A campaign template's quick-reply button with a reply Durian wrote
        # (ISS-816: "I'll Visit the Expo"): send it, tag the chat, no AI, no deal.
        button = campaign_buttons.match(data.get("content") or "")
        if button:
            return await _send_campaign_button_reply(conv_id, button)

    # WhatsApp Full Home Customisation flow: a deterministic button-menu bot on
    # the FHC WhatsApp inbox (greet → menu → collect details → deal / store card
    # / handoff). It owns the conversation while the flow runs, unless a human
    # has taken it over. Dark-launched behind WHATSAPP_FHC_FLOW_ENABLED; when
    # off, whatsapp_fhc.handle returns None and we fall through as before.
    # …unless the LLM agent owns this WhatsApp inbox (SOCIAL_AGENT_WHATSAPP_INBOXES,
    # e.g. the FHC number): then the agent REPLACES the menu bot and we fall
    # through to the agent dispatch below. Other WhatsApp inboxes keep the bot.
    if (social_channel == "whatsapp" and config.WHATSAPP_FHC_FLOW_ENABLED and conv_id
            and not social_agent.eligible(conv, "whatsapp")):
        full_conv = await chatwoot.get_conversation(conv_id)
        assignee = (full_conv.get("meta") or {}).get("assignee") or {}
        if not assignee or social_agent.is_bot_agent(assignee):
            handled = await whatsapp_fhc.handle(
                full_conv, conv_id, data.get("content") or "", data.get("id"),
                sync_contact_name=False)
            if handled is not None:
                return handled

    # The SAME FHC flow on the website widget (FHC section of durian.in). The
    # Chatwoot web-widget renders the same input_select buttons, so it reuses
    # whatsapp_fhc.handle as-is (state in the same wa_fhc attribute). Website
    # inbox only (Channel::WebWidget), only when no human owns the conversation.
    # Dark-launched behind WEBSITE_FHC_FLOW_ENABLED.
    if (inbox_type == "Channel::WebWidget" and config.WEBSITE_FHC_FLOW_ENABLED and conv_id
            and social_channel != "website"):
        full_conv = await chatwoot.get_conversation(conv_id)
        assignee = (full_conv.get("meta") or {}).get("assignee") or {}
        if not assignee or social_agent.is_bot_agent(assignee):
            handled = await whatsapp_fhc.handle(
                full_conv, conv_id, data.get("content") or "", data.get("id"),
                sync_contact_name=True)
            if handled is not None:
                return handled

    # Comment conversations: when the comment auto-reply bot is ON it owns
    # them (comment-specific prompt in Chatwoot's DmBot). When it's OFF —
    # the prod-test default — agents used to get NOTHING on comments; now
    # they get a template-suggestion card drawn from the PUBLIC comment
    # templates (short, brand-safe, prices redirected to DM). Either way the
    # spam/team pipeline and Zoho escalation never run on comments.
    if is_social and _is_comment_conversation(conv):
        comment_bot_on = os.environ.get(
            "DM_BOT_COMMENT_AUTO_REPLY_ENABLED", "false").lower() == "true"
        if comment_bot_on:
            print(f"[msg] conv {conv_id} is a comment — DM bot replies, skipping pipeline")
            return {"ignored": True, "reason": "comment_bot_handles"}
        full_conv = await chatwoot.get_conversation(conv_id) if conv_id else conv
        # Agent mode (flagged + allowlisted) owns eligible comments too —
        # public-surface rules enforced inside (no prices/contacts, short).
        handled = await social_agent.maybe_handle(
            full_conv, social_channel, surface="comment",
            latest_message=data.get("content") or "",
            latest_msg_id=data.get("id"))
        if handled is not None:
            return handled
        return await handle_template_suggest(full_conv, social_channel,
                                             surface="comment",
                                             latest_message=data.get("content") or "",
                                             latest_msg_id=data.get("id"))

    # Prod-test phase: the DM bot is OFF (so no customer ever sees a bot
    # message), but the team still wants the Durian template-suggestion card on
    # every incoming social DM so they can review and send the reply manually.
    # When DM_BOT_AUTO_REPLY_ENABLED=true (bot back on), the card waits for
    # handoff as before.
    bot_off = os.environ.get("DM_BOT_AUTO_REPLY_ENABLED", "false").lower() != "true"
    if is_social and bot_off:
        # A bare shared post arrives as its OWN message: Chatwoot overwrites its
        # text to a "Shared post" placeholder and stores the post caption on it.
        # Don't auto-reply to the share itself — otherwise the drafter fires a
        # generic "thanks for sharing", and the customer's actual question
        # ("EMI?", "is this available?") that follows gets swallowed by the
        # already-replied guard. Wait for that question; it's then answered WITH
        # the post's caption context (see the shared-post caption injection).
        # Agent mode (flagged + allowlisted): the skills loop owns the whole
        # DM — including replies the legacy pending_* state machines below
        # would otherwise claim (the agent reads that state from history), and
        # including bare shared posts (it answers them product-specifically
        # from the caption, so the legacy wait-for-question rule is skipped).
        # Eligibility pre-check on the webhook's own conversation snapshot
        # (carries meta.sender) so non-allowlisted customers never cost the
        # extra full-conversation fetch.
        if social_channel == "website" and conv_id:
            menu = await _maybe_send_website_menu(conv, conv_id, data.get("content") or "")
            if menu is not None:
                return menu
        if conv_id and social_agent.eligible(conv, social_channel):
            # Debounced: a burst of quick DMs settles into ONE turn. The entry
            # re-fetches the full conversation itself (both when it defers and
            # when the window is 0), so no pre-fetch here.
            handled = await social_agent.maybe_handle_debounced(
                conv, social_channel,
                latest_message=data.get("content") or "",
                latest_msg_id=data.get("id"))
            if handled is not None:
                return handled
        if social_channel == "website":
            # The website chat has no template drafter / legacy DM flows — the
            # agent is the only bot there (a human owns it once assigned).
            return {"ignored": True, "reason": "website_agent_not_handling"}
        if (data.get("content_attributes") or {}).get("image_type") == "ig_post":
            print(f"[msg] conv {conv_id}: shared post received — awaiting the customer's question")
            return {"ignored": True, "reason": "shared_post_awaiting_question"}
        # Order-lookup re-entry: a DM already awaiting order details routes the
        # customer's reply back into the order flow (card), NOT the general
        # auto-reply — otherwise the auto-reply would answer the detail message.
        pending_ol = (conv.get("custom_attributes") or {}).get("pending_order_lookup")
        if pending_ol and config.ORDER_LOOKUP_ENABLED:
            contact_name = ((conv.get("meta") or {}).get("sender") or {}).get("name") or "Customer"
            return await _run_social_order_lookup(
                conv_id, contact_name, social_channel,
                attempt=int(pending_ol.get("attempts") or 1))
        # EMI re-entry: a DM awaiting an EMI product / variant pick routes the
        # reply back into the EMI flow (resolve → auto-send plans), NOT the
        # drafter — so "the 3 seater one" resumes the enquiry it answers. Same
        # channel only, like the retail / deal re-entries below.
        pending_emi = (conv.get("custom_attributes") or {}).get("pending_emi")
        if (pending_emi and config.EMI_ENABLED
                and str(pending_emi.get("channel") or "") == social_channel):
            return await _handle_emi_reply(conv_id, data, conv, pending_emi, social_channel)
        # Retail-gate re-entry: a DM mid purchase gate (awaiting city / showroom /
        # phone) routes the customer's reply back into the gate on the same
        # channel, not the drafter. Mirrors the order-lookup re-entry above.
        pending_retail = (conv.get("custom_attributes") or {}).get("pending_retail")
        if (pending_retail and config.SOCIAL_RETAIL_DEAL_ENABLED
                and str(pending_retail.get("channel") or "") == social_channel):
            return await _handle_retail_reply(conv_id, data, conv, pending_retail)
        # Deal-details re-entry (doors/FHC): a DM awaiting phone + city routes the
        # reply back into the deal-details gate on the same channel.
        pending_deal = (conv.get("custom_attributes") or {}).get("pending_deal_details")
        if (pending_deal and config.SOCIAL_RETAIL_DEAL_ENABLED
                and str(pending_deal.get("channel") or "") == social_channel):
            return await _handle_deal_details_reply(conv_id, data, conv, pending_deal)
        full_conv = await chatwoot.get_conversation(conv_id) if conv_id else conv
        # Pass THIS webhook's own message down: the message-list fetch inside can
        # lag the webhook, so the handler must not re-derive the latest message
        # from a stale fetch (that caused replies to answer the previous message
        # and to double-send). id gates against retried/duplicate webhooks.
        return await handle_template_suggest(
            full_conv, social_channel,
            latest_message=data.get("content") or "",
            latest_msg_id=data.get("id"))

    # Our own contact answering an email the team started: no acknowledgment,
    # forward, ticket or deal — it stays open for the team.
    if inbox_type == "Channel::Email" and await _is_our_contact_replying(
            conv_id, data, ((conv.get("meta") or {}).get("sender") or {}).get("email") or ""):
        print(f"[msg] ignoring — our own contact replied to an email the team started (conv {conv_id})")
        return {"ignored": True, "reason": "our_contact_replied"}

    # Document extraction (bills / receipts / order screenshots). MUST be
    # scheduled BEFORE the early returns below: the spam/team pipeline only
    # runs on a conversation's FIRST message, but bills arrive at ANY point
    # in a conversation. Fire-and-forget so a slow vision call never delays
    # the webhook response; gating + idempotency live inside the helper.
    if config.DOC_EXTRACTION_ENABLED:
        _schedule_document_extraction(data)

    # Order-lookup re-entry: a conversation waiting on order details gets
    # its customer replies routed back into the lookup flow — this MUST run
    # before the already-classified guard below, which would otherwise
    # swallow the reply ("email_category already set").
    existing_attrs   = conv.get("custom_attributes") or {}
    pending_order = existing_attrs.get("pending_order_lookup")
    if (pending_order and config.ORDER_LOOKUP_ENABLED
            and data.get("message_type") in (0, "incoming")):
        return await _handle_order_lookup_reply(conv_id, data, conv, pending_order)

    # Deal-details re-entry: a bulk/FHC/door enquiry waiting on phone + city
    # gets the customer's reply routed back into the gate (before the
    # already-classified guard, same as order-lookup above).
    pending_deal = existing_attrs.get("pending_deal_details")
    if (pending_deal and config.DEAL_DETAILS_GATE_ENABLED
            and data.get("message_type") in (0, "incoming")):
        return await _handle_deal_details_reply(conv_id, data, conv, pending_deal)

    # Complaint-details re-entry: a complaint waiting on order id + phone +
    # reason gets the customer's reply routed back into the gate.
    pending_complaint = existing_attrs.get("pending_complaint_details")
    if (pending_complaint and config.COMPLAINT_DETAILS_GATE_ENABLED
            and data.get("message_type") in (0, "incoming")):
        return await _handle_complaint_details_reply(conv_id, data, conv, pending_complaint)

    pending_retail = existing_attrs.get("pending_retail")
    if (pending_retail and config.RETAIL_ROUTING_ENABLED
            and data.get("message_type") in (0, "incoming")):
        return await _handle_retail_reply(conv_id, data, conv, pending_retail)

    # Idempotency: already-classified conversations skip both classifiers.
    existing_category = existing_attrs.get("email_category")
    if existing_category:
        print(f"[msg] ignoring — email_category already set: {existing_category}")
        return {"ignored": True, "reason": "already_classified"}

    # Idempotency: team already set means we already handled this conversation.
    team_meta = (conv.get("meta") or {}).get("team")
    if team_meta:
        print(f"[msg] ignoring — team already set: {team_meta}")
        return {"ignored": True, "reason": "team_already_set"}

    content      = data.get("content") or ""
    inbox        = data.get("inbox") or {}
    inbox_name   = inbox.get("name", "")
    sender       = (conv.get("meta") or {}).get("sender") or {}
    sender_email = sender.get("email") or ""
    contact_id   = sender.get("id")
    if not conv_id:
        return {"ignored": True, "reason": "no_conversation_id"}

    # Real email Subject (when this is an email-channel conversation) lives
    # on conversation.additional_attributes.mail_subject. For chat/IG/FB
    # channels there is no subject so we fall back to a snippet of the
    # message body — never the inbox name (review: the inbox name as
    # "subject" pollutes the prompt with constant noise per inbox).
    additional = conv.get("additional_attributes") or {}
    real_subject = (
        additional.get("mail_subject")
        or additional.get("subject")
        or content[:80]
    )

    # ── Staff-forwarded customer email ────────────────────────────────────
    # When a colleague forwards a customer's mail into hello@durian.in, Chatwoot
    # makes the COLLEAGUE the contact — so the acknowledgement, the Zoho ticket
    # and the CRM deal all attach to the employee while the customer never hears
    # back (conv #3737: Shilpi forwarded Nitin Banga's warranty escalation).
    #
    # Recover the original sender and substitute them here, at the single point
    # where the email pipeline decides who the customer is, so everything
    # downstream — the complaint gate's acknowledgement, the ticket and the deal
    # — uses the customer's own details. The forwarder keeps no role beyond a
    # private note. The conversation contact is deliberately left alone; the
    # acknowledgement is addressed explicitly via to_emails.
    # Captured before the substitution below so we can (optionally) confirm back
    # to a whitelisted staff forwarder once the mail is classified + routed.
    forwarded_by_email = ""
    forwarded_by_name = ""
    if additional.get("mail_subject") and \
            forwarded_email.looks_forwarded(real_subject, content):
        original = forwarded_email.extract_original_sender(
            real_subject, content,
            internal_domains=config.INTERNAL_EMAIL_DOMAINS,
            exclude_emails=(sender_email,))
        if original:
            forwarded_by = sender_email or "a colleague"
            forwarded_by_email = (sender_email or "").lower()
            forwarded_by_name = sender.get("name") or ""
            sender = {**sender, "email": original["email"],
                      "name": original["name"] or sender.get("name") or ""}
            sender_email = original["email"]
            phone_bit = f" · {original['phone']}" if original["phone"] else ""
            try:
                await chatwoot.post_private_note(
                    conv_id,
                    f"📨 **Forwarded email** — {forwarded_by} forwarded this on behalf of "
                    f"**{original['name'] or original['email']}** "
                    f"({original['email']}{phone_bit}).\n\n"
                    f"The acknowledgement, Zoho ticket and CRM deal use the customer's "
                    f"details, not the forwarder's.")
            except Exception:
                pass
            print(f"[fwd] conv {conv_id}: forwarded by {forwarded_by} → "
                  f"real customer {sender_email}")
        else:
            # Looks forwarded but we can't say who the customer is. Never guess a
            # recipient — that is the bug we're fixing. Hold it for a human.
            await _flag_agent_needed(conv_id, "email")
            try:
                await chatwoot.post_private_note(
                    conv_id,
                    "📨 **Forwarded email** — this looks like a forwarded customer "
                    "email, but the original sender could not be identified, so "
                    "nothing was auto-sent. Please reply to the customer directly "
                    "and raise the ticket against their details.")
            except Exception:
                pass
            print(f"[fwd] conv {conv_id}: forwarded but customer unidentified — held")
            return {"ignored": True, "reason": "forwarded_customer_unidentified"}

    # ── Automated system / transactional / internal emails ────────────────
    # Two deterministic short-circuits that file mail as General Information,
    # AUTO-RESOLVE it, and STOP — no forward, no CRM Contact, no acknowledgment,
    # no needs-review card, no team routing. Auto-resolve keeps this noise out
    # of the open Conversations list (a customer reply re-opens the thread):
    #   1. Subject matches a system-notification phrase (order/OTP/shipping/
    #      stock alerts) — routing_rules.yaml:system_notification_subjects.
    #   2. An internal auto-file address (e.g. customersupport@durian.in) SENT
    #      the mail (From only). These are the client's own support threads that
    #      CC hello@durian.in. A customer who emails hello@durian.in and merely
    #      CCs customersupport is a real enquiry — preserved and classified.
    # Social DMs have no email subject/headers, so this only applies to email.
    auto_file_reason: Optional[str] = None
    if not is_social:
        if classifier.is_system_notification(real_subject):
            auto_file_reason = "subject-matched system/transactional email"
        else:
            # Match ONLY the From address — the internal address must have SENT
            # the mail to auto-file it. A customer who emails hello@durian.in and
            # merely CCs customersupport is a REAL enquiry that must be preserved
            # and classified normally, so To/Cc are deliberately NOT matched.
            _email_hdr = (data.get("content_attributes") or {}).get("email") or {}
            _from = {sender_email.lower()} if sender_email else set()
            for _a in (_email_hdr.get("from") or []):
                _val = _a.get("email") if isinstance(_a, dict) else _a
                if isinstance(_val, str):
                    _from.add(_val.lower())
            _from.discard("")
            if any(classifier.is_auto_file_sender(a) for a in _from):
                auto_file_reason = "internal auto-file sender (customersupport)"

    if auto_file_reason:
        print(f"[auto-file] conv {conv_id}: {auto_file_reason} — "
              f"General Information + auto-resolve, skipping forward/CRM/ack/review")
        gi_rule = (classifier._ROUTING_RULES.get("categories") or {}).get(
            "general_information") or {}
        try:
            await chatwoot.add_label(conv_id, "general-information")
        except Exception as e:
            print(f"[auto-file] add_label failed: {e}")
        try:
            await chatwoot.merge_custom_attributes(conv_id, {
                "email_category_v2": {
                    "category":     "general_information",
                    "confidence":   1.0,
                    "reason":       f"Auto-filed: {auto_file_reason}.",
                    "action":       "in_channel",
                    "display_name": gi_rule.get("display_name")
                                    or "General Information",
                    "classified_at": _now_iso(),
                },
                # Mark handled so a later reply on the thread doesn't re-run the
                # classify pipeline, and record the intent label for the digest.
                "email_category":    "automated",
                "phase2_handled_at": _now_iso(),
                "phase2_category":   "general_information",
                "system_notification": True,
            })
        except Exception as e:
            print(f"[auto-file] merge_custom_attributes failed: {e}")
        try:
            await chatwoot.toggle_status(conv_id, "resolved")
        except Exception as e:
            print(f"[auto-file] auto-resolve failed: {e}")
        return {"classified_email_type": "auto_filed",
                "category": "general_information",
                "reason": auto_file_reason, "auto_handled": True, "resolved": True}

    # ── Email-type classification pipeline ────────────────────────────────
    # Layers (earliest-exit wins on inbox bypass; otherwise classifier runs):
    #   * NEVER_SPAM_INBOXES — operator-controlled per-inbox bypass
    #   * Classifier runs ALWAYS otherwise (no free pass for known senders).
    #     Classifier output is now a dict containing label, confidence,
    #     escalation_signal and escalation_reason — see classifier.py.
    #   * Sender history acts as TIEBREAKER for low-confidence spam:
    #       contact has prior non-spam convo + classifier says spam@conf<8
    #       → downgrade to 'promotional' instead of leaving as spam
    #   * Spam: auto-SNOOZED (not resolved) so it lives in its own tab and
    #     doesn't pollute Resolved-tab reports. Customer reply auto-reopens.

    email_category: str = "legitimate"
    classifier_conf: int = 0
    escalation_signal: str = "none"
    escalation_reason_text: str = ""
    bypass_reason: Optional[str] = None
    sender_history_count: int = 0

    if inbox_name and inbox_name.lower() in config.NEVER_SPAM_INBOXES:
        bypass_reason = f"never_spam_inbox({inbox_name!r})"
        print(f"[spam] bypass: {bypass_reason} — treating as legitimate")

    # Sender history lookup (used as tiebreaker even when classifier runs).
    if bypass_reason is None and contact_id:
        try:
            prior = await chatwoot.get_contact_conversations(contact_id)
            for c in prior:
                if c.get("id") == conv_id:
                    continue
                labels = {(l or "").lower() for l in (c.get("labels") or [])}
                if "spam" not in labels:
                    sender_history_count += 1
        except Exception as e:
            print(f"[spam] sender-history lookup failed for contact {contact_id}: {e}")

    # One Langfuse span for THIS message; every classifier call below nests
    # under it, and the span nests under the conversation trace (conv_id).
    # `_lf` is a {trace_id, parent_observation_id} dict splatted into each call
    # (empty dict = untraced, so a tracing hiccup never blocks classification).
    _lf = tracing.message_parent(conv_id, data.get("id"), event="message_created")

    if bypass_reason is None:
        result = await classifier.classify_email_type(
            content, sender_email=sender_email, subject=real_subject, lf_parent=_lf
        )
        email_category         = result["label"]
        classifier_conf        = result["confidence"]
        escalation_signal      = result["escalation_signal"]
        escalation_reason_text = result["escalation_reason"]
        print(f"[spam] classifier verdict for conv {conv_id}: "
              f"category={email_category!r} confidence={classifier_conf} "
              f"signal={escalation_signal!r} "
              f"(sender_prior_non_spam={sender_history_count})")

        # Tiebreaker: low-confidence spam from a known sender → promotional.
        if (
            email_category == "spam"
            and classifier_conf < config.SPAM_CONFIDENCE_THRESHOLD
            and sender_history_count >= config.WHITELIST_MIN_PRIOR_CONVERSATIONS
        ):
            print(f"[spam] downgrading low-confidence spam → promotional "
                  f"(known sender with {sender_history_count} prior non-spam)")
            email_category = "promotional"

    # Apply category label ONLY for non-legitimate categories. "legitimate"
    # is the common case and labelling every real customer conversation
    # would pollute the sidebar's Labels group (the sidebar filters
    # CLASSIFIER_MANAGED_LABELS = ['spam','promotional','automated'] OUT of
    # the generic group — 'legitimate' is intentionally not in that list).
    if email_category != "legitimate":
        try:
            await chatwoot.add_label(conv_id, email_category)
        except Exception as e:
            print(f"[spam] add_label({email_category}) failed: {e}")

    # Persist full classification context (audit trail / digest / overrides)
    try:
        await chatwoot.merge_custom_attributes(conv_id, {
            "email_category": email_category,
            "email_classifier": {
                "confidence":           classifier_conf,
                "bypass_reason":        bypass_reason,
                "sender_history_count": sender_history_count,
                "escalation_signal":    escalation_signal,
                "escalation_reason":    escalation_reason_text,
                "classified_at":        _now_iso(),
            },
        })
    except Exception as e:
        print(f"[spam] merge_custom_attributes failed: {e}")

    # ── 13-category classifier (runs ALWAYS, before the spam early-exit) ──
    # Run the Durian routing classifier up-front so a confident business
    # category can OVERRIDE a spam/promotional/automated mislabel from the
    # generic spam classifier ("category wins"). Example: a brand-collab
    # email reads as "promotional" to the spam filter but is really a
    # collaboration_request that must be acknowledged + forwarded.
    category_result = None
    rule = None
    try:
        category_result = await classifier.classify_email_category(
            content, sender_email=sender_email, subject=real_subject, lf_parent=_lf
        )
        rule = category_result.pop("rule", None)
        print(f"[category-v2] conv {conv_id}: category={category_result['category']!r} "
              f"confidence={category_result['confidence']} "
              f"action={category_result['action']!r}")
    except Exception as e:
        print(f"[category-v2] classify ERROR ({type(e).__name__}): {e}")

    category_confident = bool(category_result) and \
        category_result.get("category") != "fallback"

    # Persist the classification NOW — before any gate can return early.
    # Region-gated bulk orders, sector-review cards, and low-confidence
    # decisions all used to exit without storing email_category_v2, which
    # left the CRM sidebar panel blind (no category → no Create Deal button)
    # and the deal-owner resolver without a sector to read.
    if category_result is not None:
        try:
            await chatwoot.merge_custom_attributes(conv_id, {
                "email_category_v2": {
                    **category_result,
                    "classified_at": _now_iso(),
                    "display_name": (rule or {}).get("display_name"),
                },
            })
        except Exception as e:
            print(f"[category-v2] early merge_custom_attributes failed: {e}")

    # AUTO bar: the categoriser only forwards/acts on its own when confidence
    # is at/above CATEGORY_AUTO_CONFIDENCE (default 0.9). Below it — including
    # the fallback band — a human confirms the category first (decision card).
    _conf = (category_result or {}).get("confidence", 0) or 0
    category_auto = (category_confident
                     and _conf >= config.CATEGORY_AUTO_CONFIDENCE)

    # ── Decision A: spam/promotional only stops the flow when the
    # categorizer is ALSO uncertain. A confident business category wins. ──
    if email_category == "spam" and not category_confident:
        auto_snoozed = classifier_conf >= config.SPAM_CONFIDENCE_THRESHOLD
        if auto_snoozed:
            try:
                # Snooze (not resolve) so it lands in the Snoozed tab, not
                # Resolved. snoozed_until=None → reopens on customer reply.
                await chatwoot.toggle_status(conv_id, "snoozed", snoozed_until=None)
                print(f"[spam] conv {conv_id} auto-snoozed (confidence "
                      f"{classifier_conf} ≥ {config.SPAM_CONFIDENCE_THRESHOLD})")
            except Exception as e:
                print(f"[spam] auto-snooze failed: {e}")
        else:
            print(f"[spam] conv {conv_id} labelled 'spam' but kept OPEN "
                  f"(confidence {classifier_conf} < "
                  f"{config.SPAM_CONFIDENCE_THRESHOLD}) — needs human review")
        tracing.event(conv_id, "spam-decision", parent=_lf, output={
            "action": "auto_snoozed" if auto_snoozed else "kept_open_for_review",
            "confidence": classifier_conf,
        })
        return {
            "classified_email_type": "spam",
            "confidence":            classifier_conf,
            "auto_snoozed":          auto_snoozed,
        }

    if email_category == "automated" and not category_confident:
        # Automated / transactional mail with no confident business category —
        # file as General Information and auto-resolve so it stays out of the
        # open queue (a customer reply re-opens the thread).
        print(f"[spam] conv {conv_id} labelled 'automated' → General Information + auto-resolve")
        try:
            await chatwoot.add_label(conv_id, "general-information")
            await chatwoot.toggle_status(conv_id, "resolved")
        except Exception as e:
            print(f"[spam] automated auto-file/resolve failed: {e}")
        tracing.event(conv_id, "email-type-decision", parent=_lf, output={
            "label": "automated", "action": "auto_filed_resolved",
        })
        return {"classified_email_type": "automated", "auto_handled": True, "resolved": True}

    if email_category == "promotional" and not category_confident:
        print(f"[spam] conv {conv_id} labelled 'promotional', keeping in open queue")
        tracing.event(conv_id, "email-type-decision", parent=_lf, output={
            "label": "promotional", "action": "labelled_kept_in_queue",
        })
        return {"classified_email_type": "promotional", "auto_handled": True}

    if email_category in ("spam", "promotional", "automated") and category_confident:
        print(f"[category-v2] '{email_category}' label overridden — confident "
              f"category {category_result['category']!r} wins; proceeding with "
              f"acknowledge/forward")
        tracing.event(conv_id, "category-override", parent=_lf, output={
            "spam_label": email_category,
            "winning_category": category_result["category"],
            "action": "category_wins_proceeding",
        })

    # ── Human-in-the-loop gate ───────────────────────────────────────────
    # Classifier ran but isn't confident enough to auto-act → DON'T forward.
    # Post a Category decision card (AI's best guess + alternatives + a
    # dropdown of all categories) and wait for an agent to confirm. Dry-run
    # keeps its preview behaviour; social DMs are handled elsewhere.
    if (category_result is not None and not category_auto
            and not _PHASE_2_DRY_RUN and not is_social):
        tracing.event(conv_id, "category-decision-card", parent=_lf, output={
            "action": "posted_for_agent_confirmation",
            "suggested": category_result.get("category"),
            "confidence": category_result.get("confidence"),
            "reason": "confidence below auto bar",
        })
        return await _post_category_decision(conv_id, category_result)

    # ── Bulk-order sector gate ───────────────────────────────────────────
    # The category is confident, but bulk orders ALSO need the buyer sector
    # (government vs private) to pick the handler. If the sector is uncertain,
    # don't auto-forward to a guessed handler — flag it for an agent to confirm.
    if (category_result is not None and category_auto
            and category_result.get("category") == "project_bulk_order"
            and (category_result.get("rule") or {}).get("sector_routing")
            and not _PHASE_2_DRY_RUN and not is_social):
        if float(category_result.get("sector_confidence") or 0) < config.BULK_SECTOR_AUTO_CONFIDENCE:
            tracing.event(conv_id, "bulk-sector-review-card", parent=_lf, output={
                "action": "posted_for_agent_confirmation",
                "sector": category_result.get("sector"),
                "sector_confidence": category_result.get("sector_confidence"),
            })
            return await _post_category_decision(conv_id, category_result,
                                                 sector_review_only=True)

    # ── Product-vertical gate ────────────────────────────────────────────
    # The category is confident, but a vertical-routed category (complaint /
    # franchise / product_enquiry) couldn't determine the product line. Don't
    # guess the team — post a vertical decision card so an agent picks it
    # (client rule: ambiguous vertical → agent decides). Nothing is forwarded.
    if (category_result is not None and category_auto
            and category_result.get("vertical_uncertain")
            and not _PHASE_2_DRY_RUN and not is_social):
        tracing.event(conv_id, "vertical-review-card", parent=_lf, output={
            "action": "posted_for_agent_confirmation",
            "category": category_result.get("category"),
            "vertical_confidence": category_result.get("vertical_confidence"),
        })
        return await _post_category_decision(conv_id, category_result,
                                             vertical_review_only=True)

    # ── Bulk-order region ────────────────────────────────────────────────
    # NO "region needs an agent decision" card. Bulk orders no longer forward
    # (suppress_forward), and the deal OWNER is resolved at Create Deal time by
    # _resolve_deal_owner, whose fallback chain ALWAYS routes: private state →
    # govt city/state (round-robin) → Saharsh catch-all ("balance states"). So an
    # "uncertain" region is never actually unroutable — carding it wrongly held
    # resolvable enquiries (Kolkata / West Bengal private, Amethi / UP govt) and
    # even skipped the deal-details capture. Let a region-uncertain bulk order
    # flow through phase 2 exactly like a matched one (deal-details gate captures
    # phone + city → deal-ready); the agent creates the deal and the owner is
    # tagged automatically. (_post_bulk_region_review is kept but now unused.)

    # ── Categorizer ACTION (acknowledge + forward) + agent note ──────────
    # Phase 2A (PHASE_2_DRY_RUN=true): render a preview note, send nothing.
    # Phase 2B (PHASE_2_DRY_RUN=false): actually acknowledge + forward.
    if category_result is not None:
      try:
        # (email_category_v2 is persisted earlier, right after classification,
        # so gate-exited conversations keep their category too.)

        # Loop guard: if this conv has already been Phase-2-handled, do
        # NOT execute actions again. Reply lands as a new incoming
        # message → webhook fires → we'd otherwise re-forward / re-ack
        # the customer in a tight loop. The phase2_handled_at flag is
        # the canonical "bot is done with this conv, hand back to human"
        # marker. (Categorizer still ran so the audit row stays useful;
        # only the action layer is suppressed.)
        existing_phase2 = (
            (await chatwoot.get_conversation(conv_id)).get("custom_attributes") or {}
        ).get("phase2_handled_at") if not _PHASE_2_DRY_RUN else None

        # Phase 2A (dry-run) preview OR Phase 2B (real send) actions —
        # mutually exclusive based on the PHASE_2_DRY_RUN env flag.
        action_section: list[str] = []
        if is_social:
            # Social DM: classify + label + team only. No customer
            # acknowledgment, no auto-forwarding (email-only features).
            print(f"[category-v2] conv {conv_id} is social — classify + label "
                  f"only (no acknowledgment / forward)")
        elif _PHASE_2_DRY_RUN:
            try:
                action_section = _render_phase2_dry_run_preview(
                    category_result   = category_result,
                    rule              = rule,
                    sender_name       = sender.get("name") or "",
                    sender_email      = sender_email,
                    original_subject  = real_subject or "",
                )
            except Exception as e:
                print(f"[category-v2] dry-run render failed: {e}")
        elif existing_phase2:
            print(f"[phase2b] conv {conv_id} already handled at "
                  f"{existing_phase2} — skipping action layer (loop guard)")
            action_section = [
                "🔁 _Phase 2 actions already executed for this conversation; "
                "skipping re-send (loop guard)._"
            ]
        else:
            try:
                action_section = await _phase2_execute_actions(
                    conv_id           = conv_id,
                    category_result   = category_result,
                    rule              = rule,
                    sender_name       = sender.get("name") or "",
                    sender_email      = sender_email,
                    original_content  = content,
                    original_subject  = real_subject or "",
                    email_category    = email_category,
                )
            except Exception as e:
                print(f"[phase2b] action layer failed: {e}")
                action_section = [f"⚠️ Phase 2 action layer error: `{e}`"]

        # Compose the agent-facing note. Professional, jargon-free: the
        # category, a one-line reason, and what was done. Internal terms
        # (confidence score, "observe-only", "Phase 2") are kept out — a
        # low-confidence classification is flagged in plain language
        # instead, since that's the only case an agent needs to act on.
        display = (rule or {}).get("display_name") or category_result["category"]
        note_lines = [f"🗂️ **Auto-classified as: {display}**"]
        # Show the resolved product line (subcategory) so the routing is
        # traceable — the redirected forward address alone doesn't reveal it.
        _vert = category_result.get("vertical")
        if _vert:
            note_lines.append(
                f"↳ Product line: **{classifier.vertical_display_name(category_result['category'], _vert)}**"
            )
        if category_result.get("category") == "fallback":
            note_lines.append(
                "_The category wasn't clear — please review and route manually._"
            )
        if category_result.get("reason"):
            note_lines.append(category_result["reason"])
        if action_section:
            note_lines.append("")
            note_lines.extend(action_section)

        try:
            await chatwoot.post_private_note(conv_id, "\n".join(note_lines))
        except Exception as e:
            print(f"[category-v2] post_private_note failed: {e}")

        # ── Confirm back to a whitelisted staff forwarder ────────────
        # Only for FORWARD_CONFIRM_SENDERS (e.g. somesh/shilpi/saharsh); any other
        # forwarder just gets the normal handling. Real-send path only (not
        # dry-run, not the loop-guard re-entry), and only once the mail was
        # actually classified + routed above.
        if (not is_social and not _PHASE_2_DRY_RUN and not existing_phase2
                and forwarded_by_email
                and forwarded_by_email in config.FORWARD_CONFIRM_SENDERS):
            await _send_forwarder_confirmation(
                conv_id, forwarded_by_email, forwarded_by_name,
                sender.get("name") or "", display, rule)

        # ── Category label ──────────────────────────────────────────
        cat_label = category_result["category"].replace("_", "-")
        try:
            await chatwoot.add_label(conv_id, cat_label)
        except Exception as e:
            print(f"[category-v2] add_label({cat_label}) failed for conv {conv_id}: {e}")

        # ── Team assignment (categorizer-driven) ─────────────────────
        # When the YAML rule carries a team_id, assign the conversation
        # to that team. Replaces the legacy four-team escalation_signal
        # routing for emails the new categorizer handles — every
        # category has its own dedicated team on the post-reorg prod
        # Chatwoot. Dry-run is exempt (we don't mutate prod state in
        # observe-mode) and so is fallback (no rule to read team_id
        # from; falls through to the legacy routing below).
        rule_team_id = (rule or {}).get("team_id") if rule else None
        if (rule_team_id and not _PHASE_2_DRY_RUN
            and category_result.get("category") != "fallback"):
            try:
                await chatwoot.assign_team(conv_id, int(rule_team_id))
                print(f"[category-v2] conv {conv_id} assigned to team "
                      f"{rule_team_id} ({category_result['category']})")
            except Exception as e:
                print(f"[category-v2] assign_team({rule_team_id}) failed "
                      f"for conv {conv_id}: {e}")
      except Exception as e:
        # Never let the categorizer break the rest of the flow.
        print(f"[category-v2] ERROR ({type(e).__name__}): {e} — continuing")

    # ── Decision B: handling for confident categories ────────────────────
    # The categorizer block above already did the right thing for a
    # confident category:
    #   • forward category   → acknowledged + forwarded + team-assigned
    #   • in-channel category → team-assigned (conversation stays in
    #                          hello@ for the matched team to handle)
    # Per ops guidance no Zoho ticket is ever created for an auto-handled
    # email. So a confident category short-circuits here — skip both the
    # legacy four-team escalation_signal routing AND the Zoho escalation
    # path below. Only the fallback (uncertain) branch falls through to
    # the legacy logic as a safety net.
    if category_confident:
        return {
            "classified":  category_result["category"],
            "action":      category_result["action"],
            "handled_by":  "categorizer",
        }

    # ── Fall through for any uncertain (fallback) email. ──────────────
    # The new categorizer already posted a "fallback" note telling the
    # agent to route manually. Skip the legacy 4-team classifier so we
    # don't assign a stale team (the old IDs no longer match the
    # post-reorg 13-team setup). Zoho escalation still fires below if
    # priority/signal warrants it.
    if category_result and category_result.get("category") == "fallback":
        print(f"[classify] conv {conv_id} is fallback — skipping legacy "
              f"team assignment (agent will triage manually)")
        return {"classified": "fallback", "assigned": False,
                "handled_by": "categorizer_fallback"}

    # Social DMs never run the legacy email team-routing / Zoho escalation —
    # the DM bot owns them. This only matters if the categorizer errored
    # (category_result is None) and we'd otherwise fall through here.
    if is_social:
        print(f"[classify] conv {conv_id} is social — skipping legacy "
              f"email routing / Zoho (handled by DM bot)")
        return {"ignored": True, "reason": "social_no_legacy_routing"}

    # Team routing.
    #
    # We ran TWO LLM calls historically: classify_email_type() (which returns
    # label/confidence/escalation_signal/reason) AND classify() (single-word
    # team). They were independent, and they could disagree — a legal notice
    # was correctly flagged as escalation_signal=legal_or_compliance (Zoho
    # ticket labeled Legal) but the standalone team classifier looked at the
    # body's mention of "professional models" and "personality rights" and
    # misrouted the conversation to HR. The Chatwoot UI then showed "Assigned
    # to HR" alongside a "Zoho ticket created (auto-routed: Legal)" private
    # note for the same message. Confusing and incorrect.
    #
    # Fix: when the email-type classifier returned a STRONG signal
    # (anything other than "none"), let that signal pick the team via
    # classifier.ESCALATION_SIGNAL_TEAM. Skip the generic classifier
    # entirely. Routing and ticket labeling now share one decision and
    # can never drift apart. Bonus: one fewer LLM call per signal-bearing
    # message.
    #
    # Only fall back to classify() when signal == "none" — i.e. an
    # ordinary message with no specific domain bucket. That's the case
    # the generic classifier is designed for.
    signal_team = classifier.ESCALATION_SIGNAL_TEAM.get(escalation_signal)
    if signal_team:
        team_key = signal_team
        team_routing_source = f"signal_{escalation_signal}"
        print(f"[classify] conv {conv_id} routed by escalation signal "
              f"{escalation_signal!r} → team={team_key} "
              f"(skipping generic classifier — keeps routing in sync with "
              f"Zoho ticket team)")
    else:
        print(f"[classify] classifying conv={conv_id} inbox={inbox_name!r} "
              f"content={content[:60]!r} (no escalation signal — using "
              f"generic team classifier)")
        team_key = await classifier.classify(content, inbox_name, lf_parent=_lf)
        team_routing_source = "generic_classifier"
    team_id  = config.TEAM_IDS.get(team_key)
    print(f"[classify] → team={team_key} id={team_id} source={team_routing_source}")

    if not team_id:
        print(f"[classify] no TEAM_ID configured for '{team_key}' — skipping assignment")
        return {"classified": team_key, "assigned": False}

    try:
        result = await chatwoot.assign_team(conv_id, team_id)
        print(f"[classify] assigned OK: {result}")
    except Exception as e:
        print(f"[classify] ERROR assigning team {team_key} ({team_id}) "
              f"to conv {conv_id}: {e}")
        return {"classified": team_key, "assigned": False, "error": str(e)}

    # Option-D Zoho-escalation decision. Inputs are now ALL data-driven:
    # team-routing result, agent-set priority, and the classifier's
    # structured escalation_signal/reason — no keyword regex in sight.
    priority = conv.get("priority")
    should_escalate, escalation_label = _should_create_zoho_ticket(
        team_key, priority,
        escalation_signal=escalation_signal,
        escalation_reason=escalation_reason_text,
    )
    print(f"[zoho] escalation check for conv {conv_id}: "
          f"escalate={should_escalate} reason={escalation_label}")

    zoho_ticket = None
    pending_decision = None
    if should_escalate:
        # Dedup-aware ticket creation (pause if the contact already has
        # open tickets, else create). Same helper the categorizer path
        # uses for complaint/legal.
        zoho_ticket, pending_decision = await _create_or_pause_zoho_ticket(
            conv_id, data, sender_email, escalation_label=escalation_label
        )

    return {
        "classified":            team_key,
        "assigned_team_id":      team_id,
        "team_routing_source":   team_routing_source,
        "zoho_ticket_id":        zoho_ticket,
        "escalation_reason":     escalation_label if should_escalate else None,
        "pending_ticket_choice": pending_decision,
    }


# ── Social DM handoff → template-suggestion card ──────────────────────────
# Chatwoot inbox channel_type → our template-channel prefix. Instagram and
# Facebook share Durian's `social_*` templates (the sheet is "FB & IG DM").
# Reviews aren't here — they're handled by the reviews poller.
def _social_channel_for(inbox_type: str, conv: dict):
    """The agent/template channel for an inbox type: instagram / facebook /
    whatsapp, or "website" for a web-widget inbox the agent runs on
    (SOCIAL_AGENT_WEBSITE_INBOXES). None → not a social DM channel."""
    channel = TEMPLATE_CHANNEL_FOR_INBOX_TYPE.get(inbox_type or "")
    if channel:
        return channel
    if (inbox_type == "Channel::WebWidget"
            and social_agent.website_agent_vertical(conv or {}) is not None):
        return "website"
    return None


# The website chat's opening menu — the buttons the durian.in chatbot shows.
# A tap comes back as the visitor's own message carrying the title, which the
# agent then acts on (WEBSITE CHAT rule in its prompt).
WEBSITE_MENU_TEXT = ("Welcome to Durian! What can we help you with today?\n\n"
                     "Please choose from the options below 👇")
WEBSITE_MENU = [
    {"title": "Explore Offers", "value": "offers"},
    {"title": "Find the Stores near you", "value": "stores"},
    {"title": "Talk to Durian Expert", "value": "expert"},
    {"title": "Shop In-Store", "value": "shop_in_store"},
    {"title": "Track your Order", "value": "track_order"},
    {"title": "SALE LIVE NOW", "value": "sale"},
]
# Opening menu per website section (SOCIAL_AGENT_WEBSITE_INBOXES vertical). The
# FHC section keeps the greeting and buttons its menu bot used to show.
WEBSITE_MENUS = {
    "furniture": (WEBSITE_MENU_TEXT, WEBSITE_MENU),
    "fhc": (whatsapp_fhc._GREETING, whatsapp_fhc._MENU),
}
_WEBSITE_GREETING_RE = re.compile(
    r"^\s*(hi+|hel+o+|hey+|hlo+|hai+|hy+|hiya|hola|namaste|namaskar|"
    r"good (morning|afternoon|evening)|start|help)"
    r"[\s!.?,]*(there|durian)?[\s!.?]*$", re.I)


async def _maybe_send_website_menu(conv: dict, conv_id: int, text: str):
    """Show the website chat menu when the visitor opens with a greeting (or
    types "menu"); anything else goes straight to the agent. Only while no human
    owns the conversation."""
    if not social_agent.eligible(conv, "website"):
        return None
    assignee = (conv.get("meta") or {}).get("assignee") or {}
    if assignee and not social_agent.is_bot_agent(assignee):
        return None
    t = re.sub(r"\s+", " ", (text or "").strip())
    sent = (conv.get("custom_attributes") or {}).get("website_menu_sent")
    if not (t.lower() == "menu" or (not sent and (not t or _WEBSITE_GREETING_RE.match(t)))):
        return None
    menu_text, menu = WEBSITE_MENUS.get(social_agent.website_agent_vertical(conv),
                                        WEBSITE_MENUS["furniture"])
    try:
        await chatwoot.send_interactive_buttons(conv_id, menu_text, menu)
        await chatwoot.merge_custom_attributes(conv_id, {"website_menu_sent": _now_iso()})
    except Exception as e:
        print(f"[website] conv {conv_id}: menu send failed ({e}) — agent replies instead")
        return None
    return {"handled": "website_menu"}


TEMPLATE_CHANNEL_FOR_INBOX_TYPE = {
    # Each platform is its own template channel so the AI's candidate pool is
    # platform-specific (instagram_* / facebook_*), then split DM vs comment by
    # surface inside review_reply.draft.
    "Channel::Instagram":    "instagram",
    "Channel::FacebookPage": "facebook",
    "Channel::Whatsapp":     "whatsapp",
}


def _latest_incoming(messages: list) -> str:
    """The customer's most recent text message — the context that triggered
    the handoff (e.g. the complaint the DM bot couldn't resolve)."""
    for m in reversed(messages or []):
        if m.get("message_type") in (0, "incoming") and (m.get("content") or "").strip():
            return m["content"].strip()
    return ""


def _recent_incoming(messages: list, n: int = 3) -> str:
    """The customer's last `n` text messages, oldest first — the drafter
    replies to the LAST one but needs the earlier ones as context (customers
    split one thought across messages: "Can we connect on call?" … "And may
    I have your catalogue")."""
    texts = [m["content"].strip() for m in messages or []
             if m.get("message_type") in (0, "incoming")
             and (m.get("content") or "").strip()]
    return "\n".join(texts[-n:])


def _conversation_transcript(messages: list, limit: int = 14) -> str:
    """The recent conversation as a two-sided transcript (oldest first), for the
    drafter's full context — so a template is chosen for the whole exchange, not
    a message in isolation. Private notes / suggestion cards are internal, so
    they're excluded (only real customer + sent-to-customer messages)."""
    lines = []
    for m in messages or []:
        content = (m.get("content") or "").strip()
        if not content or m.get("private"):
            continue
        who = "Customer" if m.get("message_type") in (0, "incoming") else "Durian"
        lines.append(f"{who}: {content}")
    return "\n".join(lines[-limit:])


def _build_context_blob(conv: dict, all_messages: list) -> dict:
    """Durable facts about the customer, distilled from the WHOLE conversation
    (the drafter transcript is windowed to the last 14 messages and loses early
    context) plus the custom_attributes the gates already wrote. Feeds the EMI
    gate (so "emi on this" resolves the product the customer already named) and
    the drafter (so it stops re-asking for details already given). Per
    conversation — the "context blob" for this person's thread."""
    ca = conv.get("custom_attributes") or {}
    sender = (conv.get("meta") or {}).get("sender") or {}
    labels = conv.get("labels") or []
    incoming = [(m.get("content") or "").strip()
                for m in (all_messages or [])
                if m.get("message_type") in (0, "incoming") and (m.get("content") or "").strip()]
    joined = "\n".join(incoming)

    # Phone: what the retail gate captured, else the first Indian mobile seen.
    phone = ca.get("retail_customer_phone")
    if not phone:
        pm = re.search(r"(?:\+?91[\s-]?)?[6-9]\d{9}", joined)
        phone = pm.group(0) if pm else None
    # Pincode: a standalone 6-digit number.
    pinm = re.search(r"\b[1-9]\d{5}\b", joined)
    # Product: the most-recent catalogue match across the customer's messages.
    product = None
    for text in reversed(incoming):
        hit = product_catalog.resolve(text)
        if not hit:
            found = product_catalog.search(text, limit=1)
            hit = found[0] if found else None
        if hit:
            product = hit.get("name") or hit.get("sku")
            break
    owner = ca.get("retail_deal_owner") or {}
    name = sender.get("name")
    return {
        "name": name if name not in (None, "", "..") else None,
        "phone": phone,
        "email": sender.get("email"),
        "pincode": pinm.group(0) if pinm else None,
        "city": owner.get("city"),
        "product": product,
        "showroom": owner.get("location") or owner.get("owner_name"),
        "category": ca.get("phase2_category") or ca.get("email_category"),
        "routed": "retail-routed" in labels,
        "deal_id": ca.get("crm_deal_id"),
    }


def _context_blob_text(blob: dict) -> str:
    """The context blob as a compact directive block for the drafter — only the
    facts we actually have, with an instruction never to re-ask for them."""
    rows = [
        ("Name", blob.get("name")),
        ("Contact number", blob.get("phone")),
        ("Email", blob.get("email")),
        ("City", blob.get("city")),
        ("Pincode", blob.get("pincode")),
        ("Product of interest", blob.get("product")),
        ("Showroom already routed to", blob.get("showroom")),
        ("Enquiry category", blob.get("category")),
    ]
    lines = [f"- {label}: {val}" for label, val in rows if val]
    if blob.get("routed"):
        lines.append("- This enquiry has ALREADY been routed to the showroom team.")
    if blob.get("deal_id"):
        lines.append("- A CRM deal already exists for this customer.")
    if blob.get("returning"):
        lines.append("- This is a RETURNING customer who has contacted us before "
                     "(the facts above may come from an earlier conversation).")
    return "\n".join(lines)


def _offer_not_expired(offer: dict) -> bool:
    exp = offer.get("expires_at")
    if not exp:
        return True
    try:
        return datetime.fromisoformat(str(exp).replace("Z", "+00:00")) > datetime.now(timezone.utc)
    except (ValueError, TypeError):
        return True


def _offer_tags(offer: dict) -> list:
    return [str(t).strip().lower() for t in (offer.get("tags") or []) if str(t).strip()]


async def _pick_offer_llm(interest: str, offers: list) -> dict | None:
    """Let the model pick the offer whose caption best fits the customer's
    interest — the AI half of the hybrid match. Returns None (→ top priority)
    when nothing clearly fits or the call fails."""
    from llm_client import client
    listing = "\n".join(f"{i + 1}. {(o.get('caption') or '')[:160]}"
                        for i, o in enumerate(offers))
    schema = {"name": "offer_pick", "strict": True,
              "schema": {"type": "object", "additionalProperties": False,
                         "required": ["choice"],
                         "properties": {"choice": {"type": "integer"}}}}
    system = ("Pick the single Durian offer that best fits what the customer is "
              "interested in. Return choice = the offer number, or 0 if none "
              "clearly fits. STRICT JSON.")
    user = f"Customer interest: {interest}\n\nOffers:\n{listing}"
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": schema})
        choice = int((json.loads(resp.choices[0].message.content) or {}).get("choice") or 0)
        if 1 <= choice <= len(offers):
            return offers[choice - 1]
    except Exception as e:
        print(f"[offer] AI pick failed: {e}")
    return None


async def _pick_offer(offers: list, context_blob: dict) -> dict:
    """Choose the offer that best fits the customer (hybrid). New customer / no
    interest → the top-priority offer. Known interest → an offer whose TAG matches
    it (deterministic, client-controlled); else an AI relevance pick from the
    captions; else the top-priority offer."""
    by_priority = sorted(
        offers, key=lambda o: (o.get("priority") if o.get("priority") is not None else 9999))
    interest = " ".join(str(context_blob.get(k) or "")
                        for k in ("product", "category")).strip().lower()
    if not interest:
        return by_priority[0]
    tagged = [o for o in by_priority if any(t in interest for t in _offer_tags(o))]
    if tagged:
        return tagged[0]
    return (await _pick_offer_llm(interest, by_priority)) or by_priority[0]


async def _maybe_send_offer(conv: dict, conv_id: int, channel: str,
                            context_blob: dict) -> None:
    """After greeting a customer, share the client's current offer (image +
    caption) — managed from the ORM Offers tab. New customers get the top-priority
    offer; known customers get the one matching their interest (tag, then AI).
    Once per conversation. Best-effort — never breaks the greeting."""
    if not config.OFFERS_ENABLED:
        return
    if (conv.get("custom_attributes") or {}).get("offer_greeted"):
        return
    try:
        live = [o for o in (await chatwoot.get_offers())
                if o.get("active") and o.get("image_url") and _offer_not_expired(o)]
        if not live:
            return
        offer = await _pick_offer(live, context_blob)
        # Let the greeting (sent just before) land first — the offer is a separate
        # message on the same channel, so a brief pause keeps the order on screen.
        if config.OFFER_GREETING_DELAY_SECONDS > 0:
            await asyncio.sleep(config.OFFER_GREETING_DELAY_SECONDS)
        sent = await chatwoot.send_offer_message(
            conv_id, offer.get("caption") or "", offer["image_url"],
            link=offer.get("link") or "")
        if sent:
            await chatwoot.merge_custom_attributes(conv_id, {"offer_greeted": True})
            print(f"[offer] shared offer {offer.get('id')} on conv {conv_id}")
    except Exception as e:
        print(f"[offer] send failed for conv {conv_id}: {e}")


async def _build_contact_context_blob(conv: dict, all_messages: list,
                                      contact_id) -> dict:
    """Contact-level context: the per-conversation blob, enriched with durable
    facts from the SAME contact's OTHER conversations. Instagram spawns a fresh
    conversation per session, so a returning customer's product / phone / city /
    deal live in earlier threads — this carries them forward. Best-effort: any
    lookup failure just returns the per-conversation blob."""
    blob = _build_context_blob(conv, all_messages)
    # If the current thread already knows who + what, no need for extra fetches.
    if not contact_id or (blob.get("product") and blob.get("phone") and blob.get("name")):
        return blob

    fill_keys = ("name", "phone", "email", "city", "pincode",
                 "product", "showroom", "category", "deal_id")
    prior_seen = False
    try:
        others = await chatwoot.get_contact_conversations(int(contact_id))
    except Exception as e:
        print(f"[context] contact-conversations lookup failed: {e}")
        return blob

    for c in (others or [])[:5]:
        cid = c.get("id")
        if not cid or cid == conv.get("id"):
            continue
        prior_seen = True
        if all(blob.get(k) for k in fill_keys):
            break                          # everything filled — stop fetching
        try:
            msgs = await chatwoot.get_conversation_messages_raw(cid)
        except Exception:
            continue
        prior = _build_context_blob(c, msgs)
        for k in fill_keys:                # current thread wins; earlier fills gaps
            if not blob.get(k) and prior.get(k):
                blob[k] = prior[k]

    blob["returning"] = prior_seen
    return blob


def _reply_is_repeat(candidate: str, previous: str, thresh: float = 0.85) -> bool:
    """True when the candidate reply is essentially what we already sent (a
    repeated webhook, or the customer split their details across messages — both
    draft the same ack). Fuzzy so a name/placeholder difference still counts."""
    a = (candidate or "").strip().lower()
    b = (previous or "").strip().lower()
    if not a or not b:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= thresh


# Bare greetings / filler the client does NOT engage with on public post
# comments. Praise ("beautiful sofa", "love it") is deliberately NOT here — it
# still gets the AI's warm reply. Roman + a few Devanagari forms.
_LOW_VALUE_COMMENT_PHRASES = {
    "good morning", "good afternoon", "good evening", "good night", "good day",
    "gm", "gn", "gud mrng", "hi", "hii", "hiii", "hello", "helo", "hey", "yo",
    "hola", "namaste", "namaskar", "namastey", "jai shri krishna",
    "jai shree krishna", "jai shri krishn", "jsk", "radhe radhe", "ram ram",
    "jai mata di", "jai hind", "jai shri ram", "jai shree ram", "ya fir",
    "ok", "okay", "k", "hmm", "hmmm", "done", "thanks", "thank you", "thankyou",
    "welcome", "jsr", "jai jinendra",
    # Devanagari
    "जय श्री कृष्ण", "राधे राधे", "नमस्ते", "नमस्कार", "सुप्रभात", "शुभ प्रभात",
    "जय हिंद", "राम राम", "जय श्री राम",
}
# Emoji / pictographs / symbols / regional-indicator (flag) / variation selectors.
_EMOJI_SYMBOL_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF"
    "\U0001F1E6-\U0001F1FF\U0000FE00-\U0000FE0F\U00002190-\U000021FF"
    "\U00002460-\U000024FF‍♀♂❤]")


def _is_low_value_comment(text: str) -> bool:
    """Cheap, no-AI guardrail: True when a public comment isn't worth a reply —
    emoji/symbol-only, empty, or a bare greeting/filler phrase. Anything with a
    real word, question, or praise returns False (falls through to the AI)."""
    raw = (text or "").strip()
    if not raw:
        return True
    if social_agent.is_blessing_only(raw, plain=True):   # "जय श्री कृष्ण", "Happy Diwali"
        return True
    if social_agent.is_meaningless_comment(raw):          # "D. F d d d d. .cb.hk", "5"
        return True
    # Meaningful tokens after stripping emojis/symbols: latin or devanagari.
    words = re.findall(r"[0-9a-zA-Zऀ-ॿ]+", _EMOJI_SYMBOL_RE.sub("", raw))
    if not words:
        return True  # emoji / symbol only
    norm = " ".join(w.lower() for w in words)
    if norm in _LOW_VALUE_COMMENT_PHRASES:
        return True
    # Short (<=3 tokens) and EVERY token is a greeting/filler word.
    filler = {w for p in _LOW_VALUE_COMMENT_PHRASES for w in p.lower().split()}
    if len(words) <= 3 and all(w.lower() in filler for w in words):
        return True
    return False


# One in-flight social draft per conversation.
#
# The dedup guards below read the conversation's messages and THEN spend a couple
# of seconds inside the LLM draft. Without serialising, a customer who sends their
# details across several quick messages ("Siddharth Singh", "Varanasi", "221005",
# "89575…") spawns one handler per message; every one of them reads the thread
# BEFORE any reply exists, so every one of them passes the "already replied" and
# "duplicate reply" checks and sends. That is how the same acknowledgement went
# out twice with different confidence scores — two independent drafts racing.
#
# Holding a per-conversation lock across fetch → guards → draft → send means the
# second handler only starts reading once the first has finished replying, so it
# sees that reply and the existing guards do their job. Comparing text was never
# the weak point; reading stale state was.
#
# An in-process lock is sufficient because the bridge runs as a single uvicorn
# process (no --workers). If it is ever scaled to multiple workers this must move
# to a shared lock (e.g. a row in config_store.db).
_conv_draft_locks: dict[int, asyncio.Lock] = {}
_conv_draft_locks_guard = asyncio.Lock()

# id of the last incoming message an auto-send gate (EMI / store / deal) actually
# answered, per conversation. Chatwoot re-fires message_created (retries, and its
# message-list API lags a beat behind the webhook), so without this a single
# customer message can be auto-answered twice. Keyed by conv_id; bounded by the
# handful of live social conversations, cleared naturally as ids advance.
_last_autosend_msgid: dict[int, int] = {}


async def _conversation_draft_lock(conv_id: int) -> asyncio.Lock:
    async with _conv_draft_locks_guard:
        lock = _conv_draft_locks.get(conv_id)
        if lock is None:
            lock = _conv_draft_locks[conv_id] = asyncio.Lock()
        return lock


@asynccontextmanager
async def _managed_conversation_draft_lock(conv_id: int):
    """Acquire the shared conversation lock and remove its registry entry once
    all current users have finished."""
    lock = await _conversation_draft_lock(conv_id)
    try:
        async with lock:
            yield
    finally:
        async with _conv_draft_locks_guard:
            if not lock.locked() and _conv_draft_locks.get(conv_id) is lock:
                del _conv_draft_locks[conv_id]


# ── Social store-address enquiry ("do you have a store near me?") ──────────
# On IG/FB DMs, when a customer asks where a Durian showroom is near a city or
# pincode, send THAT nearest store's address template (pincode_resolver +
# social_store_templates) rather than the generic drafter reply. Dark-launched
# behind SOCIAL_STORE_TEMPLATES_ENABLED; anything it can't confidently resolve
# falls through to the existing drafter, so nothing regresses.
_SOCIAL_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d ()-]{8,}\d)(?!\d)")


def _social_phone(value: str) -> str:
    """Return an Indian phone number in the international form social apps and
    mobile operating systems are most likely to recognise as tap-to-call."""
    digits = re.sub(r"\D", "", value)
    if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        return f"+91 {digits[1:]}"
    if len(digits) == 10:
        return f"+91 {digits[:5]} {digits[5:]}"
    return value.strip()


def _make_social_actions_clickable(text: str) -> str:
    """Use link formats recognised by Instagram/Facebook's plain-text renderer.

    Meta receives these replies as text, not HTML, so markdown links and custom
    anchors do not survive delivery. Full HTTPS URLs and E.164 phone numbers do.
    Explicit WhatsApp contacts use wa.me, which is an HTTPS link and therefore
    remains tappable even when the client does not auto-link phone numbers.
    """
    # A bare www.* address is displayed as text by some Instagram clients.
    text = re.sub(r"(?<![\w@/])www\.", "https://www.", text, flags=re.I)

    lines: list[str] = []
    for line in text.splitlines():
        # Map links are easiest to tap when the raw HTTPS URL has its own line.
        line = re.sub(
            r"(?i)((?:🗺️\s*)?(?:google\s*)?maps?\s*:)\s*(https?://\S+)",
            r"\1\n\2",
            line,
        )

        if re.search(r"\b(?:contact|call|phone|mobile|whatsapp)\b", line, re.I):
            is_whatsapp = bool(re.search(r"\bwhatsapp\b", line, re.I))

            def replace_phone(match: re.Match) -> str:
                formatted = _social_phone(match.group(0))
                digits = re.sub(r"\D", "", formatted)
                if is_whatsapp and len(digits) == 12 and digits.startswith("91"):
                    return f"https://wa.me/{digits}"
                return formatted

            line = _SOCIAL_PHONE_RE.sub(replace_phone, line)
        lines.append(line)
    return "\n".join(lines)


def _tidy_social_reply(text: str) -> str:
    """Light cleanup for customer-facing Instagram/Facebook replies."""
    if not text:
        return text
    text = _make_social_actions_clickable(text)
    # Space after a comma glued to a letter/emoji: "Contact Number 📞,City" → ", City".
    text = re.sub(r",(?=[^\s\d,])", ", ", text)
    # A sign-off should start its own paragraph, not hug the previous line.
    text = re.sub(r"(?<=\S)\n(Regards\b|Best regards\b|Warm regards\b|Thank you,)",
                  r"\n\n\1", text)
    # Trim trailing spaces per line; collapse 3+ blank lines to one.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_STORE_HINT = re.compile(
    r"\b(stores?|showrooms?|outlets?|branch|address|located|location|visit|"
    r"near(?:est|by)?|pin\s?code|pincode)\b", re.I)
# An availability question about a product is a purchase LEAD (client rule: we
# never quote stock — we route it to the nearest store as an enquiry). These
# terms let such a DM reach the store/enquiry gate below.
_AVAIL_HINT = re.compile(
    r"\b(available|availab(?:le|ility)|in\s*stock|out\s*of\s*stock|stock|"
    r"do you have|got any|any\s+left|can i get|kya milega|milega)\b", re.I)

_STORE_DELIVERY_SOURCE = "durian_social_store_reply"
_STORE_DELIVERY_FAILED_LABEL = "store-enquiry-delivery-failed"
_STORE_DELIVERY_RECEIPT_ATTR = "last_social_store_delivery"


async def _social_store_gate_llm(customer_name: str, text: str) -> dict:
    """One LLM call: is this a store-location enquiry and/or a retail purchase
    intent, and what place/vertical? Returns {is_store_enquiry, wants_to_buy,
    vertical, pincode, city, location}."""
    from llm_client import client
    schema = {"name": "store_enquiry", "strict": True,
              "schema": {"type": "object", "additionalProperties": False,
                         "required": ["is_store_enquiry", "wants_to_buy", "vertical",
                                      "pincode", "city", "location"],
                         "properties": {
                             "is_store_enquiry": {"type": "boolean"},
                             "wants_to_buy": {"type": "boolean"},
                             "vertical": {"type": "string",
                                          "enum": ["furniture", "doors", "fhc", ""]},
                             "pincode": {"type": "string"},
                             "city": {"type": "string"},
                             "location": {"type": "string"}}}}
    system = (
        "You triage a Durian customer's Instagram/Facebook DM. Set:\n"
        "- is_store_enquiry = true if they ask WHERE a Durian showroom is (store / "
        "branch / address, 'do you have a store near <place/pincode>?').\n"
        "- wants_to_buy = true if they express intent to PURCHASE furniture / doors "
        "/ a modular kitchen or wardrobe (want to buy, pricing to buy, book a "
        "visit to purchase, need a sofa/bed/wardrobe), OR if they ask whether a "
        "SPECIFIC PRODUCT is available / in stock / can they get it — an "
        "availability question about a product IS a purchase lead (we connect them "
        "to their nearest store, we NEVER quote stock). A pure 'where is your "
        "store' with no product/buying intent is false; an existing-order "
        "question is false.\n"
        "Also extract: vertical (furniture / doors / fhc [= full home customisation, "
        "modular kitchen or wardrobe] / '' if unclear), pincode (6-digit if given, "
        "else ''), city, location (locality/area if named, else ''). STRICT JSON.")
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": f"DM from {customer_name}:\n{text[:1200]}"}],
            response_format={"type": "json_schema", "json_schema": schema})
        p = json.loads(resp.choices[0].message.content) or {}
        return {"is_store_enquiry": bool(p.get("is_store_enquiry")),
                "wants_to_buy": bool(p.get("wants_to_buy")),
                "vertical": (p.get("vertical") or "").strip(),
                "pincode": (p.get("pincode") or "").strip(),
                "city": (p.get("city") or "").strip(),
                "location": (p.get("location") or "").strip()}
    except Exception as e:
        print(f"[social-store] gate LLM failed: {e}")
        return {"is_store_enquiry": False, "wants_to_buy": False}


_BUY_HINT = re.compile(
    r"\b(buy|buying|purchase|purchasing|order(?:ing)?|price|quote|book|"
    r"looking for|want|need|interested)\b", re.I)


# ── Social EMI enquiry ("can I get EMI on this?") ──────────────────────────
# On IG/FB DMs, an EMI question gets auto-answered with Snapmint's product-wise
# plans. Product name → product_catalog (SKU + sale price) → snapmint.get_emi →
# formatted reply. Dark-launched behind EMI_ENABLED; anything not confidently an
# EMI enquiry falls through to the drafter.
_EMI_HINT = re.compile(r"\b(emi|emis|instal?lments?|no[\s-]?cost|monthly\s*payment|"
                       r"finance|financing|installment\s*plan)\b", re.I)


async def _social_emi_gate_llm(customer_name: str, text: str) -> dict:
    """One LLM call: is this an EMI enquiry, and which product / price?
    Returns {is_emi_enquiry, product, price}."""
    from llm_client import client
    schema = {"name": "emi_enquiry", "strict": True,
              "schema": {"type": "object", "additionalProperties": False,
                         "required": ["is_emi_enquiry", "product", "price"],
                         "properties": {
                             "is_emi_enquiry": {"type": "boolean"},
                             "product": {"type": "string"},
                             "price": {"type": "number"}}}}
    system = (
        "You triage a Durian furniture customer's Instagram/Facebook DM. "
        "is_emi_enquiry = true ONLY if they ask about EMI / instalments / monthly "
        "payments / no-cost EMI / financing for a purchase. Extract: product = the "
        "product name they mention (e.g. 'Rihanna sofa', 'Meagan recliner'), '' if "
        "none; price = a rupee amount they state (e.g. 40000), 0 if none. STRICT JSON.")
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": f"DM from {customer_name}:\n{text[:1000]}"}],
            response_format={"type": "json_schema", "json_schema": schema})
        p = json.loads(resp.choices[0].message.content) or {}
        return {"is_emi_enquiry": bool(p.get("is_emi_enquiry")),
                "product": (p.get("product") or "").strip(),
                "price": p.get("price") or 0}
    except Exception as e:
        print(f"[social-emi] gate LLM failed: {e}")
        return {"is_emi_enquiry": False}


def _format_emi_reply(product: dict | None, emi: dict, price, contact_name: str) -> str:
    """Build the customer-facing EMI DM from a resolved product (optional) + the
    normalised snapmint result. Returns '' when no plans are usable."""
    if not emi or not emi.get("emi_available") or not emi.get("plans"):
        return ""
    base = (product or {}).get("sale_price") or price
    all_zero = all(p["zero_cost"] for p in emi["plans"])
    lines = [f"Hi {contact_name}! 👋",
             "Yes — No-Cost EMI is available 🎉" if all_zero else "Yes — EMI is available 💳"]
    if product:
        lines.append(f"\nOn the {product['family'].title()} "
                     f"({(product.get('name') or '').title()}) — ₹{int(base):,}:")
    else:
        lines.append(f"\nFor ₹{int(base):,}:")
    for p in emi["plans"]:
        if p.get("emi") is None or p.get("months") is None:
            continue
        tag = (" · No-Cost EMI" if p["zero_cost"]
               else (f" · +₹{int(p['interest']):,} interest" if p["interest"] else ""))
        lines.append(f"• ₹{int(p['emi']):,}/month × {p['months']} months{tag}")
    if emi.get("down_payment"):
        lines.append(f"\nDown payment: ₹{int(emi['down_payment']):,}")
    if emi.get("processing_fee"):
        lines.append(f"Processing fee: ₹{int(emi['processing_fee']):,}")
    lines += ["\nRegards,", "Team Durian"]
    return "\n".join(lines)


# ── EMI follow-up resolution (split questions / variant disambiguation) ─────
# When an EMI enquiry arrives without a product ("do you offer no-cost EMI?") or
# names an ambiguous family ("EMI on the Rihanna sofa" → 2str vs 3str), we ask
# and remember the pending state in `pending_emi`, so the customer's NEXT DM
# resumes the flow instead of being read as a fresh (contextless) message — the
# same re-entry pattern as order-lookup / retail. Ask at most _EMI_ASK_CAP times,
# then hand off to an agent.
_EMI_ASK_CAP = 2
_EMI_ORD = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2,
            "fourth": 3, "4th": 3, "last": -1}
_EMI_CHEAP = re.compile(
    r"\b(cheap|cheapest|lower|lowest|less|budget|affordable|smaller)\b", re.I)
_EMI_COSTLY = re.compile(
    r"\b(expensive|costly|costlier|higher|highest|premium|bigger|biggest|larger)\b", re.I)


def _emi_norm(s) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(s or "").lower()).strip()


def _extract_emi_price(text) -> int:
    """A rupee amount stated in free text ('around 80,000', '50k', '1.5 lakh'),
    or 0. Threshold 1000 so a seater count ('3 seater') is never read as a price."""
    t = re.sub(r"[₹]|rs\.?|inr", "", str(text or "").lower().replace(",", ""))
    m = re.search(r"(\d+(?:\.\d+)?)\s*(k|lakh|lac|lakhs)?", t)
    if not m:
        return 0
    v = float(m.group(1))
    if m.group(2) == "k":
        v *= 1000
    elif m.group(2) in ("lakh", "lac", "lakhs"):
        v *= 100000
    return int(v) if v >= 1000 else 0


def _match_emi_variant(reply: str, candidates: list) -> dict | None:
    """The one variant a follow-up reply refers to, from the (≤8) candidates we
    listed — or None to ask again. Handles seater ('3 seater', '3str'), price
    cues ('cheapest'), ordinals ('second', '2nd') and description overlap."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    r = _emi_norm(reply)
    rtoks = set(r.split())
    if _EMI_CHEAP.search(r):
        return min(candidates, key=lambda c: c.get("sale_price") or 0)
    if _EMI_COSTLY.search(r):
        return max(candidates, key=lambda c: c.get("sale_price") or 0)
    mo = re.search(r"\b(\d+)(st|nd|rd|th)\b", r)   # "2nd"/"3rd" = ordinal, not a seater
    if mo:
        i = int(mo.group(1)) - 1
        return candidates[i] if 0 <= i < len(candidates) else None
    rdig = set(re.findall(r"\d+", r))
    best = runner = None
    bs = rs = -1
    for c in candidates:
        text = _emi_norm(f"{c.get('family')} {c.get('name')} {c.get('sku')}")
        score = (len(rtoks & set(text.split()))
                 + (3 if rdig & set(re.findall(r"\d+", text)) else 0))
        if score > bs:
            rs, runner, bs, best = bs, best, score, c
        elif score > rs:
            rs, runner = score, c
    if best and bs >= 1 and bs > rs:       # a clear, positive winner
        return best
    if not rdig:                           # word ordinals — only when no digit was given
        for w, idx in _EMI_ORD.items():
            if re.search(rf"\b{w}\b", r):
                return candidates[idx] if -len(candidates) <= idx < len(candidates) else None
    return None


async def _emi_send_resolved(conv_id: int, contact_name: str, product: dict | None,
                             skuid: str, price) -> dict | None:
    """Snapmint lookup for a resolved (product / skuid, price) → auto-send the
    plans. Returns a handled-dict, or None when the lookup failed (leaves an
    agent note so a human can step in)."""
    emi = await snapmint.get_emi(price, skuid)
    reply = _format_emi_reply(product, emi, price, contact_name) if emi else ""
    if emi and not reply:                 # API answered but EMI not available
        reply = (f"Hi {contact_name}, EMI isn't available on this one, but our team "
                 "can help with other payment options.\n\nRegards,\nTeam Durian")
    if not reply:                         # API failed → surface for an agent
        try:
            await chatwoot.post_private_note(
                conv_id, "💳 EMI enquiry — Snapmint lookup failed, please assist.")
        except Exception:
            pass
        return None
    _emi_label = ((product or {}).get("family") or "").title() or "the product"
    emi_trace = _gate_trace([
        {"type": "policy", "source": "system", "visibility": "internal",
         "label": "Flow", "detail": "EMI enquiry on a social DM"},
        {"type": "decision", "source": "rule", "visibility": "internal",
         "label": "Product resolved", "rule": skuid, "input": _emi_label,
         "detail": f"Priced at ₹{int(price):,}"},
        {"type": "tool", "source": "tool", "visibility": "internal",
         "label": "Snapmint EMI", "detail": f"{len(emi.get('plans') or [])} plan(s) fetched"}],
        detail="Auto-sent the EMI plans.")
    await chatwoot.send_outgoing_message(conv_id, _tidy_social_reply(reply),
                                         content_attributes={"ai_trace": emi_trace})
    await _label_conversation(conv_id, "emi-enquiry")
    try:
        await chatwoot.post_private_note(
            conv_id, f"💳 EMI enquiry — auto-sent plans for ₹{int(price):,} "
                     f"(SKU {skuid}).")
    except Exception:
        pass
    print(f"[social-emi] conv {conv_id}: auto-sent EMI plans (SKU {skuid}, ₹{int(price):,})")
    return {"handled": "social_emi", "skuid": skuid}


async def _emi_ask_variant(conv_id: int, contact_name: str, channel: str,
                           cands: list, price_hint, attempts: int) -> dict:
    """List the variants and remember them (pending_emi), so the customer's next
    reply resolves the pick instead of starting over."""
    opts = "\n".join(f"• {c['family'].title()} {(c.get('name') or '')}"
                     f" — ₹{int(c['sale_price']):,}" for c in cands)
    await chatwoot.send_outgoing_message(
        conv_id, f"Hi {contact_name}! We have a few options — which one did you "
        f"mean?\n{opts}\n\nRegards,\nTeam Durian",
        content_attributes={"ai_trace": _gate_trace([
            {"type": "policy", "source": "system", "visibility": "internal",
             "label": "Flow", "detail": "EMI enquiry on a social DM"},
            {"type": "decision", "source": "rule", "visibility": "internal",
             "label": "Product ambiguous", "input": cands[0].get("family"),
             "detail": f"{len(cands)} variants match — asked the customer which one."}],
            detail="Asked which variant before quoting EMI.")})
    await _label_conversation(conv_id, "emi-enquiry")
    await chatwoot.merge_custom_attributes(conv_id, {"pending_emi": {
        "stage": "variant", "channel": channel, "price_hint": price_hint or 0,
        "candidates": [{"sku": c["sku"], "family": c.get("family"),
                        "name": c.get("name"), "sale_price": c.get("sale_price")}
                       for c in cands],
        "attempts": attempts, "asked_at": _now_iso()}})
    return {"handled": "social_emi_ask_variant"}


async def _emi_ask_product(conv_id: int, contact_name: str, channel: str,
                           price_hint, attempts: int) -> dict:
    """Ask which product, and remember we're waiting (pending_emi) so the reply
    re-enters the EMI flow."""
    await chatwoot.send_outgoing_message(
        conv_id, f"Hi {contact_name}! Sure — could you tell us which product "
        "(or its price) you'd like EMI options for?\n\nRegards,\nTeam Durian",
        content_attributes={"ai_trace": _gate_trace([
            {"type": "policy", "source": "system", "visibility": "internal",
             "label": "Flow", "detail": "EMI enquiry on a social DM"},
            {"type": "decision", "source": "model", "visibility": "internal",
             "label": "Product not named",
             "detail": "Couldn't identify a product — asked the customer which one."}],
            detail="Asked which product before quoting EMI.")})
    await _label_conversation(conv_id, "emi-enquiry")
    await chatwoot.merge_custom_attributes(conv_id, {"pending_emi": {
        "stage": "product", "channel": channel, "price_hint": price_hint or 0,
        "attempts": attempts, "asked_at": _now_iso()}})
    return {"handled": "social_emi_ask_product"}


async def _maybe_social_emi(conv_id: int, channel: str, message: str,
                            contact_name: str, context_product: str = None) -> dict | None:
    """EMI enquiry on a DM → resolve the product → auto-send Snapmint plans.
    Missing/ambiguous product → ask and remember (pending_emi) so the customer's
    next message resumes. Returns a handled-dict, or None to fall through.

    context_product: the product the customer already named earlier in the
    conversation (from the context blob) — used when THIS message has no product
    of its own, e.g. "any emi on this?" after they said "want to buy Ophelia"."""
    if not _EMI_HINT.search(message or ""):
        return None                       # cheap gate — skip the LLM for non-EMI DMs
    g = await _social_emi_gate_llm(contact_name, message)
    if not g.get("is_emi_enquiry"):
        return None

    price = g.get("price") or 0
    # This message's product, else the one already established in the thread.
    prod_name = g.get("product") or context_product
    if prod_name:
        product = product_catalog.resolve(prod_name)
        if product:
            return await _emi_send_resolved(
                conv_id, contact_name, product, product["sku"], product["sale_price"])
        cands = product_catalog.search(prod_name, limit=4)
        if cands:                         # ambiguous family → ask which variant
            return await _emi_ask_variant(
                conv_id, contact_name, channel, cands, price, attempts=1)

    # No product resolved. Price + a configured default SKU → quote on the amount.
    if price and config.SNAPMINT_DEFAULT_SKUID:
        return await _emi_send_resolved(
            conv_id, contact_name, None, config.SNAPMINT_DEFAULT_SKUID, price)
    # Otherwise ask which product (and remember, so the reply resumes).
    return await _emi_ask_product(conv_id, contact_name, channel, price, attempts=1)


async def _resume_social_emi(conv_id: int, contact_name: str, channel: str,
                             reply: str, pending: dict) -> dict:
    """A DM already awaiting an EMI product / variant pick — resolve it from the
    reply and auto-send, or ask once more (up to _EMI_ASK_CAP) then hand to an
    agent. Mirrors the order-lookup / retail re-entries."""
    attempts = int(pending.get("attempts") or 1)
    price_hint = _extract_emi_price(reply) or int(pending.get("price_hint") or 0)
    stage = str(pending.get("stage") or "product")
    cands = pending.get("candidates") or []

    product = None
    if stage == "variant":
        chosen = _match_emi_variant(reply, cands)
        if chosen:
            product = product_catalog.get(chosen["sku"]) or chosen
    else:                                  # product stage — the reply names the product
        product = product_catalog.resolve(reply)
        if not product:
            found = product_catalog.search(reply, limit=4)
            if found:                      # narrowed to a family with variants → disambiguate
                return await _emi_ask_variant(
                    conv_id, contact_name, channel, found, price_hint, attempts=attempts + 1)

    if product:
        await chatwoot.merge_custom_attributes(conv_id, {"pending_emi": None})
        return (await _emi_send_resolved(conv_id, contact_name, product,
                                         product["sku"], product["sale_price"])
                or {"handled": "social_emi_lookup_failed"})

    if price_hint and config.SNAPMINT_DEFAULT_SKUID:
        await chatwoot.merge_custom_attributes(conv_id, {"pending_emi": None})
        return (await _emi_send_resolved(conv_id, contact_name, None,
                                         config.SNAPMINT_DEFAULT_SKUID, price_hint)
                or {"handled": "social_emi_lookup_failed"})

    # Couldn't resolve — ask once more (same stage) or give up.
    if attempts >= _EMI_ASK_CAP:
        await chatwoot.merge_custom_attributes(conv_id, {"pending_emi": None})
        try:
            await chatwoot.post_private_note(
                conv_id, "💳 EMI enquiry — couldn't match a product after 2 asks; "
                "please assist.")
        except Exception:
            pass
        return {"handled": "social_emi_gaveup"}
    if stage == "variant" and cands:
        return await _emi_ask_variant(conv_id, contact_name, channel, cands,
                                      price_hint, attempts=attempts + 1)
    return await _emi_ask_product(conv_id, contact_name, channel, price_hint,
                                  attempts=attempts + 1)


async def _handle_emi_reply(conv_id: int, data: dict, conv: dict,
                            pending: dict, channel: str) -> dict:
    """Webhook entry for a DM that's mid EMI flow (pending_emi set). Idempotent
    per message id so a retried/duplicate webhook doesn't resolve+send twice."""
    mid = data.get("id")
    if mid is not None and _last_autosend_msgid.get(conv_id) == mid:
        print(f"[social-emi] conv {conv_id} — reply msg {mid} already handled, skipping")
        return {"ignored": True, "reason": "emi_reply_already_handled"}
    reply = data.get("content") or ""
    contact_name = ((conv.get("meta") or {}).get("sender") or {}).get("name") or "Customer"
    res = await _resume_social_emi(conv_id, contact_name, channel, reply, pending)
    if mid is not None:
        _last_autosend_msgid[conv_id] = mid
    return res


# ── Comment product-reply (COMMENT_PRODUCT_REPLY_ENABLED) ──────────────────
# A comment on a product post already names the product — it's in the post
# caption (Chatwoot stores it on additional_attributes.caption). So a comment
# ("is this available?", "price?") gets one brand-safe public reply that names
# the product and invites a DM, where the enquiry flow captures contact +
# location. PUBLIC-SAFE: never posts price or stock — comments are public.


def _post_caption(conv: dict) -> str:
    return ((conv.get("additional_attributes") or {}).get("caption") or "").strip()


async def _comment_product_gate_llm(customer_name: str, caption: str,
                                    comment: str) -> dict:
    """One LLM call: given the post caption + the comment, is the comment a
    product enquiry, and which product (from the caption)?
    Returns {is_product_question, product}."""
    from llm_client import client
    schema = {"name": "comment_product", "strict": True,
              "schema": {"type": "object", "additionalProperties": False,
                         "required": ["is_product_question", "product"],
                         "properties": {
                             "is_product_question": {"type": "boolean"},
                             "product": {"type": "string"}}}}
    system = (
        "A customer commented on a Durian furniture Instagram/Facebook POST. You "
        "get the POST CAPTION and the COMMENT. is_product_question = true only if "
        "the comment asks about the product — price, availability/stock, EMI, or "
        "how to buy/order. Praise/emoji/unrelated = false. product = the product "
        "the POST is about, taken from the caption (e.g. 'Rihanna sofa', 'Adilon "
        "coffee table'), '' if the caption names none. STRICT JSON.")
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system},
                      {"role": "user",
                       "content": f"POST CAPTION:\n{caption[:800]}\n\n"
                                  f"COMMENT from {customer_name}:\n{comment[:400]}"}],
            response_format={"type": "json_schema", "json_schema": schema})
        p = json.loads(resp.choices[0].message.content) or {}
        return {"is_product_question": bool(p.get("is_product_question")),
                "product": (p.get("product") or "").strip()}
    except Exception as e:
        print(f"[comment-reply] gate LLM failed: {e}")
        return {"is_product_question": False}


async def _maybe_comment_product_reply(conv_id: int, channel: str, comment: str,
                                       contact_name: str, caption: str) -> dict | None:
    """A product-post comment → name the product (from the caption) and invite a
    DM, where the enquiry flow takes over. None to fall through to the generic
    comment drafter (no caption / not a product question)."""
    if not caption:
        return None                       # no post context → can't identify the product
    g = await _comment_product_gate_llm(contact_name, caption, comment)
    if not g.get("is_product_question"):
        return None
    product = product_catalog.resolve(g.get("product") or "") if g.get("product") else None
    label = ((product["family"].title() if product else (g.get("product") or "").title())
             or "this piece")
    # PUBLIC-SAFE: no price / no stock — comments are public. Move it to DM, where
    # the enquiry flow captures contact + location and routes to the nearest store.
    reply = (f"Hi {contact_name}! The {label} is a lovely choice 😍 Please DM us and "
             "our team will help you with the details and connect you to your nearest "
             "store.\n\n💬 Drop us a DM anytime.\n\n— Team Durian")
    await chatwoot.send_outgoing_message(
        conv_id, _tidy_social_reply(reply),
        content_attributes={"ai_trace": _gate_trace([
            {"type": "policy", "source": "system", "visibility": "internal",
             "label": "Flow", "detail": "Comment on a product post"},
            {"type": "decision", "source": "model", "visibility": "internal",
             "label": "Product from caption", "input": label,
             "detail": "Identified the product from the post caption — replied publicly and "
                       "moved the specifics to DM (public-safe: no price/stock)."}],
            detail="Auto-replied on the comment, invited to DM.")})
    await _label_conversation(conv_id, "comment-product-reply")
    try:
        await chatwoot.post_private_note(
            conv_id, f"💬 Comment auto-reply — {label} · invited to DM (enquiry flow).")
    except Exception:
        pass
    print(f"[comment-reply] conv {conv_id}: replied on {label}, invited to DM")
    return {"handled": "comment_product_reply", "product": label}


async def _maybe_social_store_or_deal(conv_id: int, channel: str, message: str,
                                      contact_name: str, custom: dict) -> dict | None:
    """IG/FB DM triage for the two store journeys. Returns a handled-dict, or
    None to fall through to the drafter.
      purchase intent  → run the (channel-aware) retail gate → agent Create Deal
      store-address enquiry → auto-send the nearest store's template
    Purchase takes precedence (the gate confirms the showroom itself)."""
    # Already retail-routed (owner captured / details ready): the gate is DONE and
    # cleared pending_retail, so a follow-up would otherwise re-trigger it and
    # re-list showrooms. Capture the phone the customer just sent (for Create Deal)
    # and acknowledge — don't re-run the gate. Everything else falls to the drafter.
    if custom.get("retail_deal_owner") or custom.get("deal_customer_details"):
        phones = _extract_phones(message)
        if phones and not custom.get("retail_customer_phone"):
            await chatwoot.merge_custom_attributes(
                conv_id, {"retail_customer_phone": phones[0]})
            await _retail_send(
                conv_id, channel, "",
                f"Thank you, {contact_name}! We've noted your contact number — our "
                "showroom team will reach out to you shortly.\n\nRegards,\nTeam Durian")
            print(f"[social-store] conv {conv_id}: captured follow-up phone (already routed)")
            return {"handled": "social_deal_phone_captured"}
        return None

    pending_store_pin = custom.get("pending_store_pincode") or {}
    pin = pincode_resolver.extract_pincode(message)
    if not (pin or _STORE_HINT.search(message or "") or _BUY_HINT.search(message or "")
            or _AVAIL_HINT.search(message or "") or pending_store_pin):
        return None                      # cheap gate — skip the LLM for unrelated DMs
    g = await _social_store_gate_llm(contact_name, message)
    if pending_store_pin:
        # A pincode/city-only correction still belongs to the store enquiry that
        # prompted it, even if the LLM cannot infer intent from that short reply.
        g["is_store_enquiry"] = True
        if not g.get("vertical"):
            g["vertical"] = pending_store_pin.get("vertical") or "furniture"

    # Journey #2 — retail purchase intent. Set the deal category (this is what
    # shows the agent's Create Deal button on a social conversation and routes the
    # deal owner — email_category_v2 is email-only). Furniture then runs the
    # channel-aware retail gate to capture the showroom owner in-thread; doors /
    # FHC route to their vertical desk owner (no showroom pick), surfaced for the
    # agent to Create Deal.
    if g.get("wants_to_buy") and config.SOCIAL_RETAIL_DEAL_ENABLED:
        vert = g.get("vertical") or "furniture"
        cat = {"furniture": "product_enquiry", "doors": "doors_veneer_plywood",
               "fhc": "full_home_customization"}.get(vert, "product_enquiry")
        await chatwoot.merge_custom_attributes(conv_id, {"phase2_category": cat})
        if vert == "furniture":
            audit = await _run_retail_gate(conv_id, contact_name, "", "", message,
                                           attempt=1, channel=channel)
            print(f"[social-store] conv {conv_id}: furniture purchase → retail gate")
            return {"handled": "social_retail_gate", "audit": audit}
        # doors / FHC route to the vertical desk owner (no showroom pick). Collect
        # phone + city in-thread via the channel-aware deal-details gate so the
        # deal is complete; the agent then clicks Create Deal.
        audit = await _run_deal_details_gate(conv_id, contact_name, "", "", message,
                                             cat, attempt=1, channel=channel)
        print(f"[social-store] conv {conv_id}: {vert} purchase → deal-details gate")
        return {"handled": "social_deal_details", "vertical": vert, "audit": audit}

    # Journey #1 — store-address enquiry → send the nearest store's template.
    if g.get("is_store_enquiry") and config.SOCIAL_STORE_TEMPLATES_ENABLED:
        raw_pin = g.get("pincode") or pin
        if raw_pin and not pincode_resolver.is_known_pincode(raw_pin):
            await chatwoot.merge_custom_attributes(conv_id, {
                "pending_store_pincode": {
                    "vertical": g.get("vertical") or "furniture",
                    "channel": channel,
                    "asked_at": _now_iso(),
                }
            })
            await chatwoot.send_outgoing_message(
                conv_id, _invalid_pincode_ask(contact_name, raw_pin),
                content_attributes={"ai_trace": _gate_trace([
                    {"type": "policy", "source": "system", "visibility": "internal",
                     "label": "Flow", "detail": f"Store-address enquiry on {channel}"},
                    {"type": "decision", "source": "rule", "visibility": "internal",
                     "label": "Pincode not served", "input": raw_pin,
                     "detail": "No Durian showroom maps to this pincode — asked for a valid one."}],
                    detail="Asked for a serviceable pincode.")})
            await _label_conversation(conv_id, RETAIL_NEEDED_LABEL)
            print(f"[social-store] conv {conv_id}: rejected invalid pincode {raw_pin}")
            return {"handled": "invalid_store_pincode", "pincode": raw_pin}
        reply = social_store_templates.resolve_store_reply(
            g.get("vertical") or "furniture", pincode=raw_pin,
            city=g.get("city"), location=g.get("location"))
        if not reply:
            if pending_store_pin:
                await chatwoot.send_outgoing_message(
                    conv_id, _invalid_pincode_ask(contact_name, ""))
                return {"handled": "store_location_still_needed"}
            return None                  # couldn't resolve → let the drafter answer
        try:
            sent = await chatwoot.send_outgoing_message(
                conv_id, social_store_templates.plain(reply["text"]),
                content_attributes={
                    "source": _STORE_DELIVERY_SOURCE,
                    "channel": channel,
                    "store": reply["store"],
                    "how": reply["how"],
                    "ai_trace": _gate_trace([
                        {"type": "policy", "source": "system", "visibility": "internal",
                         "label": "Flow", "detail": f"Store-address enquiry on {channel}"},
                        {"type": "decision", "source": "rule", "visibility": "internal",
                         "label": "Nearest store", "input": reply["store"],
                         "detail": f"Resolved by {reply['how']} → sent that showroom's address."}],
                        detail=f"Auto-sent the {reply['store']} store details."),
                })
            if pending_store_pin:
                await chatwoot.merge_custom_attributes(
                    conv_id, {"pending_store_pincode": None})
                try:
                    await chatwoot.remove_label(conv_id, RETAIL_NEEDED_LABEL)
                except Exception:
                    pass
        except Exception as e:
            await _flag_agent_needed(conv_id, channel)
            try:
                await chatwoot.post_private_note(
                    conv_id, f"⚠️ Store-address reply could not be queued for "
                             f"{reply['store']}: {e}")
            except Exception:
                pass
            print(f"[social-store] queue failed for conv {conv_id}: {e}")
            return {"handled": "social_store_queue_failed", "error": str(e)}
        # The Chatwoot API only creates the local outgoing row; its background
        # job delivers to Meta afterward. message_updated finalizes the label and
        # private note once a Meta source_id or a failed status arrives.
        print(f"[social-store] conv {conv_id}: queued {reply['store']!r} "
              f"({reply['how']}, message {sent.get('id')})")
        return {"handled": "social_store_reply_queued", "store": reply["store"],
                "how": reply["how"], "message_id": sent.get("id")}
    return None


async def handle_template_suggest(conv: dict, channel: str,
                                  surface: str = "",
                                  latest_message: str = "",
                                  latest_msg_id=None) -> dict:
    """Serialise social drafting per conversation, then run the real handler.
    See the comment above for why this lock exists.

    latest_message / latest_msg_id are the content + id of the message that
    triggered THIS webhook. They are authoritative: the message-list fetch below
    can lag the webhook, so we trust the webhook's own message as the latest
    rather than re-deriving it from a possibly-stale fetch."""
    conv_id = conv.get("id")
    if not conv_id:
        return {"ignored": True, "reason": "no_conversation_id"}
    # Agent-mode conversations are owned end-to-end by the skills agent. The
    # message path already prefers the agent, but this handler ALSO fires
    # from side entries — reopen handoffs (handle_status_changed) most
    # importantly — which used to auto-send legacy templates ("thank you for
    # sharing your details") into conversations the agent was mid-flow on.
    if social_agent.eligible(conv, channel):
        return {"ignored": True, "reason": "agent_mode_owns_conversation"}
    lock = await _conversation_draft_lock(conv_id)
    try:
        async with lock:
            return await _template_suggest_locked(
                conv, channel, surface, latest_message, latest_msg_id)
    finally:
        # Drop the lock once nobody holds or awaits it, so the registry doesn't
        # grow for the process lifetime. A waiter will have taken it already.
        async with _conv_draft_locks_guard:
            if not lock.locked() and _conv_draft_locks.get(conv_id) is lock:
                del _conv_draft_locks[conv_id]


async def _replied_to_post_caption(conv: dict, all_messages: list) -> str:
    """Caption of the post a customer REPLIED to (Instagram/Facebook reply-to).

    When a customer replies to a shared Durian post that's already in the chat,
    Chatwoot stores the replied-to message's external id on the incoming message
    as content_attributes.in_reply_to_external_id, and the post message itself
    carries content_attributes.shared_post_caption (source_id == that external
    id). We resolve the caption so the gates/drafter answer product-specifically
    instead of greeting.

    Crucially this also covers the OLD-conversation case: because IG/FB inboxes
    default to a NEW conversation once the last one is resolved, the post the
    customer is replying to often lives in an earlier (resolved) conversation.
    So if the referenced message isn't in this conversation, we scan the
    contact's other recent conversations for it. '' when there's no reply or the
    replied-to message isn't a shared post."""
    latest = next(
        (m for m in reversed(all_messages)
         if m.get("message_type") in (0, "incoming")), None)
    ref_id = ((latest or {}).get("content_attributes") or {}).get("in_reply_to_external_id")
    if not ref_id:
        return ""

    def _caption_for_ref(msgs: list) -> str:
        m = next((x for x in msgs
                  if str(x.get("source_id") or "") == str(ref_id)), None)
        return ((m or {}).get("content_attributes") or {}).get("shared_post_caption") or ""

    # This conversation first (the common in-thread reply).
    cap = _caption_for_ref(all_messages)
    if cap:
        return cap

    # Cross-conversation: the post lives in an earlier (likely resolved) chat.
    contact_id = ((conv.get("meta") or {}).get("sender") or {}).get("id")
    if not contact_id:
        return ""
    try:
        others = await chatwoot.get_contact_conversations(int(contact_id))
        for c in others[:6]:
            cid = c.get("id")
            if not cid or cid == conv.get("id"):
                continue
            cap = _caption_for_ref(await chatwoot.get_conversation_messages_raw(cid))
            if cap:
                return cap
    except Exception as e:  # best-effort: never break the webhook over context lookup
        print(f"[caption] cross-conversation reply-to lookup failed: {e}")
    return ""


async def _template_suggest_locked(conv: dict, channel: str,
                                   surface: str = "",
                                   latest_message: str = "",
                                   latest_msg_id=None) -> dict:
    """Post a Durian-template AI reply suggestion as a private note for a
    social DM (or, with surface="comment", a public post comment). The agent
    gets the best-matching Durian template (edit / regenerate / send) instead
    of a blank reply box.

    Always called under the per-conversation lock above, so the message fetch
    below reflects any reply a concurrent trigger just sent.

    Dedup rule: post a fresh card on every customer message that lands AFTER
    the team's last reply (or on the very first message). If a previous card
    is still pending (the team hasn't sent/cancelled it yet), do NOT stack
    another — that handles a customer firing off 2-3 messages in quick
    succession. Once the team sends or cancels, the next customer message
    gets a brand-new card."""
    conv_id = conv.get("id")
    if not conv_id:
        return {"ignored": True, "reason": "no_conversation_id"}
    # The retail gate owns the conversation while it waits for a city or a
    # showroom choice, so the drafter stands down until it clears pending_retail.
    # Without this, a customer answering "which one is nearest to Whitefield?"
    # reads to the drafter as a store-location question and gets answered with
    # the generic durian.in/stores template while the gate is still waiting for
    # a pick. Both paths run under the same per-conversation lock, so this read
    # cannot race with the gate writing that attribute.
    if (conv.get("custom_attributes") or {}).get("pending_retail"):
        return {"ignored": True, "reason": "retail_gate_pending"}
    # Likewise the EMI gate owns the conversation while it waits for the customer
    # to name the product / variant (pending_emi). The webhook routes those
    # replies to _handle_emi_reply directly; this guards the handoff path.
    if (conv.get("custom_attributes") or {}).get("pending_emi"):
        return {"ignored": True, "reason": "emi_gate_pending"}

    contact_name = ((conv.get("meta") or {}).get("sender") or {}).get("name") \
        or "Customer"
    # Fetch ALL messages including private notes — get_conversation_messages
    # strips private ones (cards are private), which would defeat the dedup
    # check below. Inline fetch with no filter.
    all_messages = await chatwoot.get_conversation_messages_raw(conv_id)
    # Last few customer messages, not just the latest: customers split one
    # thought across messages ("Can we connect on call?" … "And may I have
    # your catalogue") and the drafter needs the whole thought.
    message = _recent_incoming(all_messages)
    # The message-list fetch above can lag the webhook by a beat when a customer
    # fires several DMs in quick succession, so it may not yet include the
    # message that triggered THIS webhook. Trust the webhook's own message as the
    # latest — otherwise the drafter/gates answer the PREVIOUS message.
    latest = (latest_message or "").strip()
    if latest and latest not in (message or ""):
        message = f"{message}\n{latest}".strip() if message else latest
    # Auto-send gates (EMI / store / deal) decide on the SINGLE triggering
    # message, never the multi-message window: a follow-up like "do you have this
    # in blue?" must not inherit the previous message's EMI/store intent. Fall
    # back to the window only when the webhook carried no content (e.g. handoff).
    gate_message = latest or _latest_incoming(all_messages) or message
    if not message:
        return {"ignored": True, "reason": "no_customer_message"}

    # Shared-post context: the customer shared a Durian post ("Shared post") and
    # then asked about it ("Available??", "EMI?"). Chatwoot stored the post's
    # caption on that message (content_attributes.shared_post_caption); prepend it
    # so the gates (EMI / store-enquiry / drafter) know WHICH product it's about
    # and route the question product-specifically instead of a generic greeting.
    #
    # Two ways the customer references a post: (a) they share a fresh post in THIS
    # conversation, or REPLY to a post whose caption Chatwoot already copied onto
    # the reply message (see add_replied_post_caption) — both caught by the cheap
    # in-thread scan. (b) A reply to a post from an earlier, now-resolved
    # conversation whose caption wasn't copied at ingestion (e.g. shared before
    # that builder change) — recovered by following the reply reference across the
    # contact's other chats. In-thread first so the common case skips the extra
    # cross-conversation fetch.
    if surface != "comment":
        post_caption = next(
            ((m.get("content_attributes") or {}).get("shared_post_caption")
             for m in reversed(all_messages)
             if (m.get("content_attributes") or {}).get("shared_post_caption")), None) \
            or await _replied_to_post_caption(conv, all_messages)
        if post_caption:
            gate_message = f"[Customer shared this Durian post: {post_caption[:300]}]\n{gate_message}"

    # Guardrail (no AI): skip low-value PUBLIC comments — emoji-only, a bare
    # greeting ('good morning', 'jai shri krishna', 'ya fir'), or filler the
    # client does not engage with. No AI call, no card, no agent-needed. Real
    # questions / praise fall through to the AI as before. DMs are unaffected.
    if surface == "comment" and _is_low_value_comment(message):
        print(f"[template-suggest] conv {conv_id} — low-value comment, no reply (no AI)")
        return {"ignored": True, "reason": "low_value_comment"}

    # Product-post comment → name the product (from the post caption) and invite a
    # DM, where the enquiry flow captures contact + location. Comment surface only,
    # before the generic comment drafter. Idempotent per comment id.
    if surface == "comment" and config.COMMENT_PRODUCT_REPLY_ENABLED:
        if latest_msg_id is not None and _last_autosend_msgid.get(conv_id) == latest_msg_id:
            return {"ignored": True, "reason": "comment_reply_already_sent"}
        handled = await _maybe_comment_product_reply(
            conv_id, channel, gate_message, contact_name, _post_caption(conv))
        if handled:
            if latest_msg_id is not None:
                _last_autosend_msgid[conv_id] = latest_msg_id
            return handled

    # id of that same latest incoming message, for the Langfuse message span.
    msg_id = next((m.get("id") for m in reversed(all_messages)
                   if m.get("message_type") in (0, "incoming")
                   and (m.get("content") or "").strip()), None)

    # If the latest outgoing message is itself a pending suggestion card, skip
    # — the team hasn't actioned it yet. The Send flow deletes the card and
    # creates a public reply, the Cancel flow deletes it outright, so once
    # actioned the next customer message correctly gets a fresh card.
    last_out = next(
        (m for m in reversed(all_messages) if m.get("message_type") in (1, "outgoing")),
        None,
    )
    if last_out and (last_out.get("content_attributes") or {}).get("type") == "ai_review_suggestion":
        print(f"[template-suggest] conv {conv_id} — card already pending, skipping")
        return {"ignored": True, "reason": "card_already_pending"}

    # Idempotency: if the newest PUBLIC message is already our own reply (a
    # repeated/duplicate webhook, with nothing new from the customer since we
    # replied), don't reply again. Private cards are excluded, so a pending card
    # doesn't count as "already replied".
    last_public = next((m for m in reversed(all_messages)
                        if not m.get("private") and (m.get("content") or "").strip()), None)
    if last_public and last_public.get("message_type") in (1, "outgoing"):
        print(f"[template-suggest] conv {conv_id} — already replied, nothing new — skipping")
        return {"ignored": True, "reason": "already_replied"}

    # Store-address enquiry ("do you have a showroom near <city/pincode>?") →
    # auto-send THAT nearest store's address template instead of the generic
    # drafter reply. Comments stay public-safe (no store details). Anything not
    # confidently a resolvable store enquiry falls through to the drafter below.
    # EMI enquiry ("can I get EMI on this?") → auto-send Snapmint plans. Checked
    # BEFORE the store/deal gate so an EMI question isn't mistaken for a purchase
    # intent. Falls through to the drafter when it's not a resolvable EMI enquiry.
    # Idempotency for the AUTO-SEND gates: if we already auto-answered the exact
    # message that triggered this webhook, a retry/re-fire (Chatwoot re-delivers,
    # and its message-list API lags a beat) must be ignored — never a second
    # public reply, and not a fall-through to the drafter card either.
    if (latest_msg_id is not None
            and _last_autosend_msgid.get(conv_id) == latest_msg_id):
        print(f"[template-suggest] conv {conv_id} — msg {latest_msg_id} already "
              f"auto-answered, skipping re-fire")
        return {"ignored": True, "reason": "gate_already_autosent"}

    # Contact-level context blob: durable facts (name, phone, city, pincode,
    # product, showroom, routing) distilled from the WHOLE history + the gates'
    # custom_attributes, AND enriched from the same contact's earlier
    # conversations (Instagram spawns a new conversation per session). Feeds the
    # EMI gate and the drafter so the AI stops re-asking for details already
    # given and can answer "emi on this" about the product the customer named —
    # even if that was in a previous conversation.
    _blob_contact_id = ((conv.get("meta") or {}).get("sender") or {}).get("id")
    context_blob = await _build_contact_context_blob(conv, all_messages, _blob_contact_id)
    known_facts = _context_blob_text(context_blob)

    if surface != "comment" and config.EMI_ENABLED:
        handled = await _maybe_social_emi(conv_id, channel, gate_message, contact_name,
                                          context_product=context_blob.get("product"))
        if handled:
            if latest_msg_id is not None:
                _last_autosend_msgid[conv_id] = latest_msg_id
            return handled

    if surface != "comment" and (config.SOCIAL_STORE_TEMPLATES_ENABLED
                                 or config.SOCIAL_RETAIL_DEAL_ENABLED):
        handled = await _maybe_social_store_or_deal(
            conv_id, channel, gate_message, contact_name,
            conv.get("custom_attributes") or {})
        if handled:
            if latest_msg_id is not None:
                _last_autosend_msgid[conv_id] = latest_msg_id
            return handled

    # Full two-sided conversation so the drafter chooses the template for the whole
    # exchange in context — no re-asking for details already given, follow-ups
    # understood, and a confident hand-off when nothing genuinely fits.
    conversation = _conversation_transcript(all_messages)

    try:
        _lf = tracing.message_parent(conv_id, msg_id, name="template-suggest",
                                     channel=channel)
        drafted = await review_reply.draft(
            channel=channel, message=message, contact_name=contact_name,
            lf_parent=_lf, surface=surface, conversation=conversation,
            known_facts=known_facts,
        )
    except Exception as e:
        print(f"[template-suggest] draft failed for conv {conv_id}: {e}")
        return {"ignored": True, "reason": "draft_failed"}

    reply, action = drafted["reply"], drafted["action"]
    # Tidy formatting before it goes out (or onto the card) — a poorly-formatted
    # canned response shouldn't reach the customer looking cramped.
    reply = _tidy_social_reply(reply)
    confidence = drafted.get("confidence", 0)

    # Existing-order enquiry on a DM ("where is my order?") → hand to the BMS
    # order-lookup flow (card, never auto-sent) instead of the general reply.
    # Comments never do a BMS lookup (order details must not go public) — they
    # fall through to the normal redirect-to-DM reply below.
    if (surface != "comment" and drafted.get("order_status_enquiry")
            and config.ORDER_LOOKUP_ENABLED):
        print(f"[template-suggest] conv {conv_id} — order-status enquiry → order-lookup flow")
        return await _run_social_order_lookup(conv_id, contact_name, channel, attempt=0)

    if not reply:
        return {"ignored": True, "reason": "no_draft"}

    # Auto-send when the client approved it, the drafter is confident enough,
    # AND it's an ordinary reply — anything flagged handoff (abuse / legal /
    # spam / serious complaint) always goes to a human regardless of score.
    # Ordinary complaints (drafter set action=auto, not a serious escalation) are
    # always auto-replied with the apology template — the client wants complaints
    # answered, and the apology is safe regardless of the confidence score.
    auto_send = (config.SOCIAL_AUTO_SEND_ENABLED and action == "auto"
                 and (confidence >= config.SOCIAL_AUTO_SEND_MIN_CONFIDENCE
                      or drafted.get("is_complaint")))

    if auto_send:
        # Don't auto-send the same reply twice — a repeated trigger or details
        # split across messages can both draft the same ack.
        prev_reply = next(((m.get("content") or "") for m in reversed(all_messages)
                           if m.get("message_type") in (1, "outgoing") and not m.get("private")
                           and (m.get("content") or "").strip()), "")
        if _reply_is_repeat(reply, prev_reply):
            print(f"[template-suggest] conv {conv_id} — duplicate of our last reply, not re-sending")
            return {"ignored": True, "reason": "duplicate_reply"}
        # Chain of thought rides ON the sent reply, so an agent can open any
        # auto-reply and see how it was read, why this template, and why it went
        # out without a human. content_attributes are internal — the customer
        # only ever receives `reply`.
        sent_trace = review_reply.add_outcome_step(
            drafted["trace"], sent=True,
            detail=(f"Sent automatically on {channel} — an ordinary complaint is "
                    f"answered with its apology template (confidence {confidence}%)."
                    if drafted.get("is_complaint") and
                    confidence < config.SOCIAL_AUTO_SEND_MIN_CONFIDENCE
                    else f"Sent automatically on {channel} — confidence {confidence}% "
                         f"met the {config.SOCIAL_AUTO_SEND_MIN_CONFIDENCE}% bar."))
        try:
            # Public outgoing message → Chatwoot delivers it to the customer on
            # the inbox's own channel (Instagram / Facebook DM or comment).
            await chatwoot.create_message(
                conv_id, reply, message_type="outgoing",
                content_attributes={"source": "ai_auto_reply", "channel": channel,
                                    "confidence": confidence,
                                    "short_code": drafted.get("short_code") or "",
                                    "ai_trace": sent_trace})
        except Exception as e:
            print(f"[template-suggest] auto-send failed for conv {conv_id}: {e}")
            return {"ignored": True, "reason": "auto_send_failed"}
        try:
            await chatwoot.post_private_note(
                conv_id,
                f"🤖 **Auto-sent** {channel} reply (confidence {confidence}%) — "
                f"template `{drafted.get('short_code') or '—'}`.")
        except Exception:
            pass
        print(f"[template-suggest] {channel} AUTO-SENT on conv {conv_id} "
              f"(confidence {confidence}%)")
        # Just greeted the customer → follow with the client's current offer.
        if surface != "comment" and (drafted.get("short_code") or "").endswith("_dm_greeting"):
            await _maybe_send_offer(conv, conv_id, channel, context_blob)
        return {"auto_sent": True, "channel": channel, "confidence": confidence}

    # Below the confidence bar, a handoff, or auto-send disabled → post the
    # review card for an agent and flag it in the Agent Needed section.
    await _flag_agent_needed(conv_id, channel)
    # Spell out WHY this didn't go out on its own — the three gates are the only
    # ways to land here, so an agent never has to guess.
    if not config.SOCIAL_AUTO_SEND_ENABLED:
        hold_reason = "Auto-send is switched off for social channels."
    elif action != "auto":
        hold_reason = ("The drafter handed this to a human — a serious escalation, "
                       "or no approved template fitted what they asked.")
    else:
        hold_reason = (f"Confidence {confidence}% is below the "
                       f"{config.SOCIAL_AUTO_SEND_MIN_CONFIDENCE}% auto-send bar.")
    held_trace = review_reply.add_outcome_step(drafted["trace"], sent=False,
                                               detail=hold_reason)
    try:
        await chatwoot.create_message(
            conv_id, reply, message_type="outgoing", private=True,
            content_attributes={"type": "ai_review_suggestion",
                                "suggestion": reply, "channel": channel,
                                "surface": surface, "confidence": confidence,
                                "ai_trace": held_trace},
        )
    except Exception as e:
        print(f"[template-suggest] post failed for conv {conv_id}: {e}")
        return {"ignored": True, "reason": "post_failed"}

    print(f"[template-suggest] {channel} card posted on conv {conv_id} "
          f"({action}, confidence {confidence}%)")
    return {"posted": True, "channel": channel, "action": action,
            "confidence": confidence}


# ── Handler: agent reply on a review → post to Google ─────────────────────
async def handle_review_reply(data: dict) -> dict:
    inbox_id = (data.get("inbox") or {}).get("id")
    if not config.REVIEWS_INBOX_ID or inbox_id != config.REVIEWS_INBOX_ID:
        return {"ignored": True, "reason": "not_reviews_inbox"}
    if data.get("private"):
        return {"ignored": True, "reason": "private_note"}
    if (data.get("content_attributes") or {}).get("source") == reviews_poller.AUTO_MARKER["source"]:
        return {"ignored": True, "reason": "auto_reply_already_posted"}

    conv = data.get("conversation") or {}
    conv_id = conv.get("id")
    content = (data.get("content") or "").strip()
    if not conv_id or not content:
        return {"ignored": True, "reason": "no_conv_or_content"}

    reply_path = reviews_state.reply_path_for_conversation(conv_id) \
        or (conv.get("custom_attributes") or {}).get("review_path")
    if not reply_path:
        return {"ignored": True, "reason": "no_review_path"}

    try:
        await gr.post_reply(reply_path, content)
        # Segregate manual replies from auto ones + tag the replying agent
        # (covers direct replies too, not just template-card approvals) so the
        # reviews "replied by <agent>" filter works. Uses a name-slug label
        # (replied-by-aditya) instead of the raw id (replied-by-1) so the
        # chip that shows up on the conversation card is readable.
        manual_labels = [reviews_poller.LBL_REPLIED, reviews_poller.LBL_MANUALLY_REPLIED]
        sender = data.get("sender") or {}
        slug = reviews_poller.agent_name_slug(
            sender.get("available_name") or sender.get("name") or "",
            sender.get("email") or "",
            sender.get("id"),
        )
        if slug:
            manual_labels.append(f"replied-by-{slug}")
        await reviews_poller.tag_reply_status(
            conv_id, *manual_labels, remove=(reviews_poller.LBL_UNREPLIED,))
        print(f"[reviews] posted human reply for conv {conv_id}")
        return {"posted": True, "conversation_id": conv_id}
    except Exception as e:
        print(f"[reviews] ERROR posting human reply for conv {conv_id}: {e}")
        return {"posted": False, "error": str(e)}


# ── Handler: agent reply on a website review → post to durian.in ──────────
async def handle_website_review_reply(data: dict) -> dict:
    inbox_id = (data.get("inbox") or {}).get("id")
    if not config.WEBSITE_REVIEWS_INBOX_ID or inbox_id != config.WEBSITE_REVIEWS_INBOX_ID:
        return {"ignored": True, "reason": "not_website_reviews_inbox"}
    if data.get("private"):
        return {"ignored": True, "reason": "private_note"}
    if (data.get("content_attributes") or {}).get("source") == website_reviews_poller.AUTO_MARKER["source"]:
        return {"ignored": True, "reason": "echo_already_on_site"}

    conv = data.get("conversation") or {}
    conv_id = conv.get("id")
    content = (data.get("content") or "").strip()
    if not conv_id or not content:
        return {"ignored": True, "reason": "no_conv_or_content"}

    review_id = website_reviews_state.review_id_for_conversation(conv_id) \
        or (conv.get("custom_attributes") or {}).get("website_review_id")
    if not review_id:
        return {"ignored": True, "reason": "no_review_id"}

    try:
        await website_reviews.post_reply(review_id, content)
        website_reviews_state.mark_replied(str(review_id))
        await website_reviews_poller._add_label(
            conv_id, website_reviews_poller.LBL_REPLIED)
        print(f"[web-reviews] posted human reply for conv {conv_id} → review {review_id}")
        return {"posted": True, "conversation_id": conv_id}
    except Exception as e:
        print(f"[web-reviews] ERROR posting reply for conv {conv_id}: {e}")
        return {"posted": False, "error": str(e)}


# ── Dispatcher ────────────────────────────────────────────────────────────
async def handle_message_updated(data: dict) -> dict:
    """Finalize a social store reply after Chatwoot's background Meta send.

    Creating the outgoing Chatwoot row is not proof of delivery. The marker on
    the message survives that async boundary; Chatwoot includes status,
    external_error, and source_id in this webhook after the delivery job runs.
    """
    attrs = data.get("content_attributes") or {}

    # Website FHC flow: the web-widget records a button tap as `submitted_values`
    # on the input_select message — a message UPDATE, not a new message — so it
    # never reaches handle_message_created (unlike WhatsApp, where a tap is a real
    # incoming message). Route the selection into the flow here. Guarded to an
    # ACTIVE FHC conversation so unrelated selects (CSAT, etc.) don't trigger it.
    sv = attrs.get("submitted_values") or []
    if (config.WEBSITE_FHC_FLOW_ENABLED and sv
            and (data.get("inbox") or {}).get("channel_type") == "Channel::WebWidget"):
        _conv = data.get("conversation") or {}
        _cid = _conv.get("id")
        if _cid:
            _full = await chatwoot.get_conversation(_cid)
            _st = (_full.get("custom_attributes") or {}).get("wa_fhc") or {}
            _assignee = (_full.get("meta") or {}).get("assignee") or {}
            if (_st.get("step") and _st.get("step") != "done"
                    and (not _assignee or social_agent.is_bot_agent(_assignee))):
                _choice = (sv[0] or {}).get("value") or (sv[0] or {}).get("title") or ""
                handled = await whatsapp_fhc.handle(
                    _full, _cid, latest_message=_choice,
                    latest_msg_id=data.get("id"), sync_contact_name=True)
                if handled is not None:
                    return handled

    if attrs.get("source") != _STORE_DELIVERY_SOURCE:
        return {"ignored": True, "reason": "not_social_store_delivery"}

    conv = data.get("conversation") or {}
    conv_id = conv.get("id")
    message_id = data.get("id")
    if not conv_id or not message_id:
        return {"ignored": True, "reason": "missing_delivery_ids"}

    status = str(data.get("status") or "").lower()
    if status == "failed":
        outcome = "failed"
    elif data.get("source_id"):
        outcome = "sent"
    else:
        return {"ignored": True, "reason": "delivery_still_pending"}

    async with _managed_conversation_draft_lock(int(conv_id)):
        try:
            current = await chatwoot.get_conversation(int(conv_id))
        except Exception:
            current = conv
        custom = current.get("custom_attributes") or {}
        previous = custom.get(_STORE_DELIVERY_RECEIPT_ATTR) or {}
        if (str(previous.get("message_id") or "") == str(message_id)
                and previous.get("status") == outcome):
            return {"ignored": True, "reason": "delivery_already_recorded"}

        store = attrs.get("store") or "the selected showroom"
        how = attrs.get("how") or "store lookup"
        channel = attrs.get("channel") or "instagram"

        if outcome == "failed":
            error = str(data.get("external_error") or "Instagram delivery failed")
            await _label_conversation(int(conv_id), _STORE_DELIVERY_FAILED_LABEL)
            await _flag_agent_needed(int(conv_id), channel)
            await chatwoot.post_private_note(
                int(conv_id),
                f"⚠️ **Store-address reply failed to deliver — {store}**\n\n"
                f"{error[:500]}\n\nPlease retry the message or contact the customer manually.")
            print(f"[social-store] conv {conv_id}: delivery failed for message "
                  f"{message_id}: {error}")
        else:
            try:
                await chatwoot.remove_label(int(conv_id), _STORE_DELIVERY_FAILED_LABEL)
            except Exception:
                pass
            if (str(previous.get("message_id") or "") == str(message_id)
                    and previous.get("status") == "failed"):
                await _clear_agent_needed(int(conv_id), current)
            await _label_conversation(int(conv_id), "store-enquiry")
            await chatwoot.post_private_note(
                int(conv_id),
                f"\U0001F3EC Store-address enquiry — sent {store} ({how}).")
            print(f"[social-store] conv {conv_id}: sent {store!r} "
                  f"({how}, message {message_id})")

        await chatwoot.merge_custom_attributes(int(conv_id), {
            _STORE_DELIVERY_RECEIPT_ATTR: {
                "message_id": message_id,
                "status": outcome,
                "store": store,
                "channel": channel,
                "updated_at": _now_iso(),
            }
        })
        return {"handled": f"social_store_delivery_{outcome}",
                "message_id": message_id, "store": store}


HANDLERS = {
    "conversation_status_changed": handle_status_changed,
    "conversation_updated":        handle_conversation_updated,
    "message_created":             handle_message_created,
    "message_updated":             handle_message_updated,
}


@app.post("/chatwoot/webhook")
async def chatwoot_webhook(
    request: Request,
    x_chatwoot_signature: Optional[str] = Header(None),
    x_chatwoot_timestamp: Optional[str] = Header(None),
):
    raw = await request.body()
    _verify_signature(x_chatwoot_signature, x_chatwoot_timestamp, raw)
    data = await request.json()

    event   = data.get("event")
    handler = HANDLERS.get(event)
    if not handler:
        return {"ignored": True, "reason": f"event={event}"}

    return await handler(data)


@app.get("/health")
async def health():
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────
# Routing-config admin API  —  backs the ORM "Settings → Routing Config" screen.
#
# routing_rules.yaml stays the default floor; these endpoints let an admin view
# and publish an OVERRIDE layer (config_store) that classifier deep-merges on
# top — live, no restart. Every call arrives THROUGH the Chatwoot Rails proxy,
# which has already verified the user is an admin and attaches the shared secret.
# An empty ROUTING_ADMIN_SECRET disables the whole API (503).
# ─────────────────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _require_routing_admin(secret: Optional[str]) -> None:
    expected = (config.ROUTING_ADMIN_SECRET or "").strip()
    if not expected:
        raise HTTPException(status_code=503,
                            detail="routing-config admin API disabled (no ROUTING_ADMIN_SECRET set)")
    if not secret or secret.strip() != expected:
        raise HTTPException(status_code=401, detail="bad or missing admin secret")


def _valid_email(s) -> bool:
    return bool(_EMAIL_RE.match(str(s or "").strip()))


def _walk_owner_dicts(node):
    """Yield every owner-like dict (has owner_email / owner_id) anywhere inside a
    crm_owner_routing_* structure — handles the dict, dict-of-dicts, and
    dict-of-lists shapes uniformly."""
    if isinstance(node, dict):
        if "owner_email" in node or "owner_id" in node:
            yield node
        for v in node.values():
            yield from _walk_owner_dicts(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_owner_dicts(v)


# Categories the bridge's own flows depend on by key (deal gates, complaint
# tickets, bulk sector routing, FHC/doors flows…). They can be edited but not
# disabled — switching one off would silently stop that flow.
CORE_CATEGORIES = (
    "product_enquiry", "general_information", "existing_order_enquiry",
    "complaint", "franchise_dealership", "project_bulk_order",
    "full_home_customization", "doors_veneer_plywood",
)


def _default_subcategories() -> dict:
    """{category: [subcategory keys]} that are the category's DEFAULT flow in the
    shipped YAML (no forward_to — e.g. Product Enquiry → Retail Furniture feeds
    the retail showroom gate). They can be taught (keywords/description) but not
    made to forward or disabled."""
    base = classifier.merge_over_base({}).get("categories") or {}
    return {k: [vk for vk, v in (c.get("vertical_routing") or {}).items()
                if not (v or {}).get("forward_to")]
            for k, c in base.items() if c.get("vertical_routing")}


def _is_str_list(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _validate_ai_fields(where: str, cfg: dict, errors: list) -> None:
    """Shape checks for the AI-facing fields a client can edit."""
    if "disabled" in cfg and not isinstance(cfg["disabled"], bool):
        errors.append(f"{where}: disabled must be true or false.")
    if "description" in cfg and not isinstance(cfg["description"], str):
        errors.append(f"{where}: description must be text.")
    for f in ("keywords", "examples"):
        if f in cfg and not _is_str_list(cfg[f]):
            errors.append(f"{where}: {f} must be a list of text entries.")


def _validate_routing_doc(doc) -> dict:
    """Return {ok, errors, warnings}. Errors block publish; warnings don't.
    Pragmatic integrity checks — the ones that would actually misroute mail or
    break a CRM assignment — not a full schema."""
    errors, warnings = [], []
    if not isinstance(doc, dict):
        return {"ok": False, "errors": ["Config must be a JSON object."], "warnings": []}
    # Cross-checks (new subcategory names, all-disabled…) need the YAML floor too.
    merged_cats = classifier.merge_over_base(doc).get("categories") or {}
    defaults = _default_subcategories()

    if "category_ai_rules" in doc and not _is_str_list(doc["category_ai_rules"]):
        errors.append("category_ai_rules must be a list of text rules.")
    if "ai_examples_per_category" in doc:
        n = doc["ai_examples_per_category"]
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 20:
            errors.append("ai_examples_per_category must be a whole number from 1 to 20.")

    cats = doc.get("categories")
    if cats is not None and not isinstance(cats, dict):
        errors.append("`categories` must be an object.")
    elif isinstance(cats, dict):
        for key, cfg in cats.items():
            if not re.match(r"^[a-z][a-z0-9_]*$", str(key)):
                errors.append(
                    f"Category key '{key}' must use lowercase letters, "
                    "numbers, and underscores."
                )
            if not isinstance(cfg, dict):
                errors.append(f"Category '{key}' must be an object.")
                continue
            _validate_ai_fields(f"Category '{key}'", cfg, errors)
            if cfg.get("disabled") is True and key in CORE_CATEGORIES:
                errors.append(f"Category '{key}' can't be disabled — the bridge's "
                              "own flows depend on it.")
            if "vertical_rules" in cfg and not _is_str_list(cfg["vertical_rules"]):
                errors.append(f"Category '{key}': vertical_rules must be a list of text rules.")
            if cfg.get("vertical_ambiguous") not in (None, "", "card"):
                errors.append(f"Category '{key}': vertical_ambiguous must be 'card' or empty.")
            sr = cfg.get("sector_routing")
            if sr is not None and not isinstance(sr, dict):
                errors.append(f"Category '{key}': sector_routing must be an object.")
            elif isinstance(sr, dict):
                if "ai_rules" in sr and not _is_str_list(sr["ai_rules"]):
                    errors.append(f"Category '{key}': sector ai_rules must be a list of text rules.")
                for sec in ("government", "private"):
                    kws = (sr.get(sec) or {}).get("keywords") if isinstance(sr.get(sec), dict) else None
                    if kws is not None and not _is_str_list(kws):
                        errors.append(f"Category '{key}': {sec} keywords must be a list of text entries.")
            action = cfg.get("action")
            if action is not None and action not in ("in_channel", "forward"):
                errors.append(f"Category '{key}': action must be 'in_channel' or 'forward'.")
            if action == "forward" or "forward_to" in cfg:
                ft = cfg.get("forward_to")
                if not ft:
                    errors.append(f"Category '{key}' is set to forward but has no forward_to address.")
                elif not _valid_email(ft):
                    errors.append(f"Category '{key}': forward_to '{ft}' is not a valid email.")
            for field in ("acknowledge_customer", "include_customer_in_cc"):
                if field in cfg and not isinstance(cfg[field], bool):
                    errors.append(f"Category '{key}': {field} must be true or false.")
            for field in ("cc", "bcc"):
                vals = cfg.get(field)
                if vals and not isinstance(vals, list):
                    errors.append(f"Category '{key}': {field} must be a list of emails.")
                elif isinstance(vals, list):
                    for a in vals:
                        if not _valid_email(a):
                            errors.append(f"Category '{key}': {field} has an invalid email '{a}'.")
            # Vertical routing (subcategories): each vertical's forward_to may be
            # a comma-separated list (e.g. the laminate desk); validate each.
            vr = cfg.get("vertical_routing")
            if vr is not None and not isinstance(vr, dict):
                errors.append(f"Category '{key}': vertical_routing must be an object.")
            elif isinstance(vr, dict):
                merged_vr = (merged_cats.get(key) or {}).get("vertical_routing") or {}
                for vkey, vcfg in vr.items():
                    if not re.match(r"^[a-z][a-z0-9_]*$", str(vkey)) or vkey == "unclear":
                        errors.append(f"Category '{key}': subcategory key '{vkey}' must use "
                                      "lowercase letters, numbers and underscores "
                                      "(and can't be 'unclear').")
                    if not isinstance(vcfg, dict):
                        errors.append(f"Category '{key}' vertical '{vkey}' must be an object.")
                        continue
                    _validate_ai_fields(f"Category '{key}' subcategory '{vkey}'", vcfg, errors)
                    mv = merged_vr.get(vkey) or {}
                    if vkey in defaults.get(key, []):
                        if mv.get("disabled"):
                            errors.append(f"Category '{key}': '{vkey}' is the default "
                                          "subcategory and can't be disabled.")
                        if mv.get("forward_to"):
                            errors.append(f"Category '{key}': '{vkey}' is the default "
                                          "subcategory — it stays in the normal flow "
                                          "and can't forward.")
                    if not str(mv.get("display_name") or "").strip():
                        errors.append(f"Category '{key}': subcategory '{vkey}' needs a name.")
                    if not mv.get("disabled") and not (
                            str(mv.get("description") or "").strip() or mv.get("keywords")):
                        warnings.append(f"Category '{key}': subcategory '{vkey}' has no "
                                        "description or keywords — the AI will rarely pick it.")
                    vft = vcfg.get("forward_to")
                    if vft:
                        for addr in str(vft).split(","):
                            addr = addr.strip()
                            if addr and not _valid_email(addr):
                                errors.append(f"Category '{key}' vertical '{vkey}': "
                                              f"forward_to '{addr}' is not a valid email.")
                    for vf in ("include_customer_in_cc", "share_executive_email"):
                        if vf in vcfg and not isinstance(vcfg[vf], bool):
                            errors.append(f"Category '{key}' vertical '{vkey}': "
                                          f"{vf} must be true or false.")
                    for vf in ("cc", "bcc"):
                        vals = vcfg.get(vf)
                        if vals and not isinstance(vals, list):
                            errors.append(f"Category '{key}' vertical '{vkey}': {vf} must be a list.")
                        elif isinstance(vals, list):
                            for a in vals:
                                if not _valid_email(a):
                                    errors.append(f"Category '{key}' vertical '{vkey}': "
                                                  f"{vf} has an invalid email '{a}'.")
            mcat = merged_cats.get(key) or {}
            mvr = mcat.get("vertical_routing")
            # Malformed entries were already reported above — skip them here
            # so a bad request gets a clean 422, not a crash.
            mvr = ({k: v for k, v in mvr.items() if isinstance(v, dict)}
                   if isinstance(mvr, dict) else {})
            if mvr and (mcat.get("sector_routing") or mcat.get("location_routing")):
                errors.append(f"Category '{key}' already routes by buyer type / location, "
                              "so it can't also have subcategories.")
            if mvr and all((v or {}).get("disabled") for v in mvr.values()):
                warnings.append(f"Category '{key}': every subcategory is disabled — "
                                "it will no longer be split by subcategory.")
            off = [vk for vk, v in mvr.items() if (v or {}).get("disabled")]
            for rule_text in (mcat.get("vertical_rules") or []):
                named = [vk for vk in off if vk in str(rule_text)]
                if named:
                    warnings.append(f"Category '{key}': a subcategory rule mentions "
                                    f"disabled subcategory {', '.join(named)} — update the rule.")
            if not ((merged_cats.get(key) or {}).get("description") or "").strip():
                warnings.append(f"Category '{key}' has no description — the classifier picks it less reliably.")

    if "confidence_threshold" in doc:
        try:
            ctf = float(doc.get("confidence_threshold"))
            if not (0.0 <= ctf <= 1.0):
                errors.append("confidence_threshold must be between 0 and 1.")
        except (TypeError, ValueError):
            errors.append("confidence_threshold must be a number.")

    for k, v in doc.items():
        if not str(k).startswith("crm_owner_routing"):
            continue
        for entry in _walk_owner_dicts(v):
            em, oid = entry.get("owner_email"), entry.get("owner_id")
            if em and not oid:
                errors.append(f"{k}: owner '{em}' has no owner_id (email and ID must be set together).")
            if oid and not em:
                errors.append(f"{k}: owner_id '{oid}' has no owner_email.")
            if em and not _valid_email(em):
                errors.append(f"{k}: '{em}' is not a valid email.")

    return {"ok": not errors, "errors": errors, "warnings": warnings}


def _known_owners(rules: dict) -> list:
    """Unique {owner_email, owner_id} pairs across all crm_owner_routing_* maps —
    seeds the owner picker (email+ID always travel together) until a live Zoho
    user list is wired in."""
    seen, out = set(), []
    for k, v in (rules or {}).items():
        if not str(k).startswith("crm_owner_routing"):
            continue
        for e in _walk_owner_dicts(v):
            em, oid = e.get("owner_email"), e.get("owner_id")
            if em and (em, oid) not in seen:
                seen.add((em, oid))
                out.append({"owner_email": em, "owner_id": oid})
    return sorted(out, key=lambda x: x["owner_email"])


@app.get("/admin/routing-config")
async def admin_routing_config_get(x_routing_admin_secret: Optional[str] = Header(None)):
    """Current state for the UI: the effective (merged) rules, the active
    override (what's been customised), version metadata, and the owner picker."""
    _require_routing_admin(x_routing_admin_secret)
    effective = classifier.get_routing_rules(force=True)
    return {
        "effective":         effective,
        "override":          config_store.get_active_override(),
        "active_version":    config_store.active_version(),
        # Pickers: the owners already in the rules + every active Zoho user.
        "known_owners":      _merge_owner_options(_known_owners(effective),
                                                  owner_sync.active_owner_options()),
        "core_categories":   list(CORE_CATEGORIES),
        "default_subcategories": _default_subcategories(),
        "cache_ttl_seconds": classifier._RULES_CACHE_TTL,
    }


def _merge_owner_options(*groups) -> list:
    seen, out = set(), []
    for group in groups:
        for o in group:
            key = (o.get("owner_email"), str(o.get("owner_id")))
            if o.get("owner_email") and key not in seen:
                seen.add(key)
                out.append({"owner_email": o["owner_email"], "owner_id": str(o.get("owner_id") or "")})
    return sorted(out, key=lambda x: x["owner_email"].lower())


@app.get("/admin/owner-sync")
async def admin_owner_sync(x_routing_admin_secret: Optional[str] = Header(None)):
    """Owner slots (routing config + stores) whose Zoho user is deactivated or
    deleted, with suggested successors — Settings panel + daily alert email."""
    _require_routing_admin(x_routing_admin_secret)
    return {**owner_sync.audit(), "store_sync_problems": website_stores.problems()}


@app.post("/admin/owner-sync/run")
async def admin_owner_sync_run(x_routing_admin_secret: Optional[str] = Header(None)):
    """Re-read Zoho's users now ("Sync with Zoho" button), then audit."""
    _require_routing_admin(x_routing_admin_secret)
    try:
        await owner_sync.refresh()
    except Exception as e:  # noqa: BLE001
        return {**owner_sync.audit(), "error": str(e)[:300]}
    return owner_sync.audit()


@app.post("/admin/routing-config/validate")
async def admin_routing_config_validate(request: Request,
                                        x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    return _validate_routing_doc((body or {}).get("doc"))


@app.post("/admin/routing-config/publish")
async def admin_routing_config_publish(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    """Validate then save `doc` as the new active override; invalidate the cache
    so the change is live immediately. Rejects (422) on validation errors."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    doc = (body or {}).get("doc")
    v = _validate_routing_doc(doc)
    if not v["ok"]:
        raise HTTPException(status_code=422, detail={"message": "validation failed", **v})
    vid = config_store.publish(doc, note=str((body or {}).get("note") or ""),
                               actor=str((body or {}).get("actor") or ""))
    classifier.invalidate_routing_cache()
    return {"ok": True, "version_id": vid, "warnings": v["warnings"]}


@app.get("/admin/routing-config/versions")
async def admin_routing_config_versions(x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    return {"versions": config_store.list_versions(),
            "audit": config_store.list_audit(50, config_store.ROUTING)}


@app.get("/admin/routing-config/versions/{version_id}")
async def admin_routing_config_version(version_id: int,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    row = config_store.get_version(version_id)
    if not row:
        raise HTTPException(status_code=404, detail="version not found")
    try:
        row["doc"] = json.loads(row.get("doc_json") or "{}")
    except Exception:
        row["doc"] = {}
    return row


@app.post("/admin/routing-config/rollback")
async def admin_routing_config_rollback(request: Request,
                                        x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    vid = (body or {}).get("version_id")
    if vid is None or not config_store.rollback(int(vid), actor=str((body or {}).get("actor") or "")):
        raise HTTPException(status_code=404, detail="version not found")
    classifier.invalidate_routing_cache()
    return {"ok": True, "version_id": int(vid)}


@app.post("/admin/routing-config/preview")
async def admin_routing_config_preview(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    """Dry-run: classify a sample email against an UNPUBLISHED candidate override
    and report the category + where it would forward — nothing is persisted."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    doc = (body or {}).get("doc") or {}
    merged = classifier.merge_over_base(doc)
    token = classifier.set_preview_rules(merged)
    try:
        result = await classifier.classify_email_category(
            str((body or {}).get("body") or ""),
            str((body or {}).get("sender_email") or ""),
            str((body or {}).get("subject") or ""),
        )
        cat = result.get("category") or ""
        display = ((merged.get("categories") or {}).get(cat) or {}).get("display_name") \
            or cat.replace("_", " ").title()
    finally:
        classifier.reset_preview_rules(token)
    rule = result.get("rule") or {}
    vertical = result.get("vertical") or ""
    return {
        "category":     cat,
        "display_name": display,
        "confidence":   result.get("confidence"),
        "action":       result.get("action"),
        "forward_to":   rule.get("forward_to"),
        "cc":           rule.get("cc") or [],
        # Resolved product line (subcategory) — so the Preview shows WHICH
        # vertical matched, which the redirected forward address can't reveal.
        "vertical":         vertical,
        "vertical_display": classifier.vertical_display_name(cat, vertical) if vertical else "",
        "vertical_uncertain": bool(result.get("vertical_uncertain")),
        "vertical_reason":    result.get("vertical_reason") or "",
        "reason":       result.get("reason"),
        "alternatives": result.get("alternatives") or [],
    }


# ─────────────────────────────────────────────────────────────────────────
# Stores admin API — backs the ORM "Settings → Stores" screen. Same shape and
# auth as the routing-config API (reuses ROUTING_ADMIN_SECRET). Edits publish to
# the config_store "stores" domain; store_locator reads the override live, so a
# change is live with no restart, and a bad/empty override falls back to the
# registry floor.
# ─────────────────────────────────────────────────────────────────────────

def _validate_new_stores(new_stores) -> tuple[set, list]:
    """Check `new_stores` (stores added in Settings). Returns (their ids, errors)."""
    if new_stores is None:
        return set(), []
    if not isinstance(new_stores, list):
        return set(), ["`new_stores` must be a list of stores."]
    errors, ids = [], set()
    registry = store_locator.registry_ids()
    for i, e in enumerate(new_stores):
        if not isinstance(e, dict):
            errors.append(f"new_stores[{i}]: must be an object.")
            continue
        label = str(e.get("card_name") or e.get("id") or f"#{i + 1}")
        for k in store_locator.NEW_STORE_REQUIRED:
            if not str(e.get(k) or "").strip():
                errors.append(f"New store “{label}”: {k.replace('_', ' ')} is required.")
        sid = str(e.get("id") or "").strip()
        if sid and not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,80}", sid):
            errors.append(f"New store “{label}”: id must be lowercase letters, digits and dashes.")
        elif sid in registry or sid in ids:
            errors.append(f"New store “{label}”: id {sid!r} is already used by another store.")
        ids.add(sid)
        if e.get("vertical") and str(e["vertical"]).strip().lower() not in store_locator.VERTICALS:
            errors.append(f"New store “{label}”: vertical must be one of {store_locator.VERTICALS}.")
        pin = str(e.get("pincode") or "").strip()
        if pin and not re.fullmatch(r"\d{6}", pin):
            errors.append(f"New store “{label}”: pincode must be 6 digits.")
        for field, val in e.items():
            if field in ("id", "vertical") or val is None:
                continue
            if field not in store_locator.EDITABLE_FIELDS:
                errors.append(f"New store “{label}”: '{field}' is not a store field.")
            elif field in ("lat", "lon"):
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    errors.append(f"New store “{label}”: {field} must be a number.")
            elif not isinstance(val, str):
                errors.append(f"New store “{label}”: {field} must be text.")
    return ids - {""}, errors


def _validate_stores_doc(doc) -> dict:
    """Return {ok, errors, warnings} for a stores override document
    {stores: {id: {<field edits>, disabled}}, radius_km: {vertical: km}}.
    Errors block publish; warnings (unknown id/field/vertical → ignored) don't."""
    errors, warnings = [], []
    if not isinstance(doc, dict):
        return {"ok": False, "errors": ["Config must be a JSON object."], "warnings": []}
    new_ids, errors_new = _validate_new_stores(doc.get("new_stores"))
    errors += errors_new
    ids = store_locator.registry_ids() | new_ids
    stores = doc.get("stores")
    if stores is not None:
        if not isinstance(stores, dict):
            errors.append("`stores` must be an object keyed by store id.")
        else:
            for sid, edit in stores.items():
                if not isinstance(edit, dict):
                    errors.append(f"stores.{sid}: must be an object of field edits.")
                    continue
                if sid not in ids:
                    warnings.append(f"stores.{sid}: unknown store id — it will be ignored.")
                for switch in ("disabled", "keep_on"):
                    if switch in edit and not isinstance(edit[switch], bool):
                        errors.append(f"stores.{sid}: {switch} must be true or false.")
                for field, val in edit.items():
                    if field in ("disabled", "keep_on"):
                        continue
                    if field not in store_locator.EDITABLE_FIELDS:
                        warnings.append(f"stores.{sid}: '{field}' is not editable — ignored.")
                    elif field in ("lat", "lon"):
                        if isinstance(val, bool) or not isinstance(val, (int, float)):
                            errors.append(f"stores.{sid}.{field}: must be a number.")
                    elif not isinstance(val, str):
                        errors.append(f"stores.{sid}.{field}: must be text.")
    radius = doc.get("radius_km")
    if radius is not None:
        if not isinstance(radius, dict):
            errors.append("`radius_km` must be an object of vertical → kilometres.")
        else:
            for vert, km in radius.items():
                if vert not in store_locator.VERTICALS:
                    warnings.append(f"radius_km.{vert}: unknown vertical — ignored.")
                elif isinstance(km, bool) or not isinstance(km, (int, float)) or km <= 0:
                    errors.append(f"radius_km.{vert}: must be a positive number of kilometres.")
    upcoming = doc.get("upcoming")
    if upcoming is not None:
        if not isinstance(upcoming, list):
            errors.append("`upcoming` must be a list of {vertical, area, …} entries.")
        else:
            for i, e in enumerate(upcoming):
                if not isinstance(e, dict):
                    errors.append(f"upcoming[{i}]: must be an object.")
                    continue
                if (e.get("vertical") or "") not in store_locator.VERTICALS:
                    errors.append(f"upcoming[{i}]: vertical must be one of {store_locator.VERTICALS}.")
                if not (str(e.get("area") or "").strip() or e.get("pincodes")):
                    errors.append(f"upcoming[{i}]: needs an area name or at least one pincode.")
                if "pincodes" in e and not _is_str_list(e.get("pincodes")):
                    errors.append(f"upcoming[{i}].pincodes: must be a list of pincodes.")
                if "enabled" in e and not isinstance(e["enabled"], bool):
                    errors.append(f"upcoming[{i}].enabled: must be true or false.")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


@app.get("/admin/stores-config")
async def admin_stores_config_get(x_routing_admin_secret: Optional[str] = Header(None)):
    """Current state for the Stores editor: the effective store list (floor +
    override), the active override, version metadata, and the pickers."""
    _require_routing_admin(x_routing_admin_secret)
    return {
        "effective":       store_locator.all_stores(),
        "website_sync":    website_stores.status(),
        "override":        config_store.get_active_override(config_store.STORES),
        "active_version":  config_store.active_version(config_store.STORES),
        "verticals":       list(store_locator.VERTICALS),
        "editable_fields": list(store_locator.EDITABLE_FIELDS),
        "radius_defaults": config.STORE_LOCATOR_RADIUS_KM,
        "enabled":         config.STORE_LOCATOR_ENABLED,
    }


# Active Zoho CRM users for the Stores editor's deal-owner picker. Cached briefly
# so opening Settings doesn't hit Zoho on every load. Never 5xx: on any CRM error
# (most likely the CRM token lacks the ZohoCRM.users.READ scope) it returns an
# empty list + the reason, and the editor falls back to the plain owner-ID field.
_ZOHO_OWNERS_TTL = 600.0
_zoho_owners_cache: dict = {"at": None, "owners": [], "error": None}


@app.get("/admin/stores-config/zoho-owners")
async def admin_stores_config_zoho_owners(x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    now = asyncio.get_running_loop().time()
    at = _zoho_owners_cache["at"]
    if at is None or now - at >= _ZOHO_OWNERS_TTL:   # failures are cached too
        try:
            owners, error = await zoho_crm.list_active_users(), None
        except Exception as e:  # noqa: BLE001
            print(f"[stores-config] zoho owners unavailable: {e}")
            owners, error = [], str(e)[:300]
        _zoho_owners_cache.update(at=now, owners=owners, error=error)
    return {"owners": _zoho_owners_cache["owners"], "error": _zoho_owners_cache["error"]}


@app.post("/admin/stores-config/website-sync")
async def admin_stores_config_website_sync(x_routing_admin_secret: Optional[str] = Header(None)):
    """Re-read the open stores from durian.in now ("Check durian.in now" in
    Settings → Stores). Applied only when it passes the same checks as the
    daily sync; returns the sync status."""
    _require_routing_admin(x_routing_admin_secret)
    return await website_stores.refresh()


@app.post("/admin/stores-config/validate")
async def admin_stores_config_validate(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    return _validate_stores_doc((body or {}).get("doc"))


@app.post("/admin/stores-config/publish")
async def admin_stores_config_publish(request: Request,
                                      x_routing_admin_secret: Optional[str] = Header(None)):
    """Validate then save `doc` as the new active stores override (live
    immediately — store_locator reads it per request). Rejects (422) on errors."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    doc = (body or {}).get("doc")
    v = _validate_stores_doc(doc)
    if not v["ok"]:
        raise HTTPException(status_code=422, detail={"message": "validation failed", **v})
    vid = config_store.publish(doc, note=str((body or {}).get("note") or ""),
                               actor=str((body or {}).get("actor") or ""),
                               domain=config_store.STORES)
    return {"ok": True, "version_id": vid, "warnings": v["warnings"]}


@app.get("/admin/stores-config/versions")
async def admin_stores_config_versions(x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    return {"versions": config_store.list_versions(config_store.STORES),
            "audit": config_store.list_audit(50, config_store.STORES)}


@app.get("/admin/stores-config/versions/{version_id}")
async def admin_stores_config_version(version_id: int,
                                      x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    row = config_store.get_version(version_id)
    if not row or row.get("domain") != config_store.STORES:
        raise HTTPException(status_code=404, detail="version not found")
    try:
        row["doc"] = json.loads(row.get("doc_json") or "{}")
    except Exception:
        row["doc"] = {}
    return row


@app.post("/admin/stores-config/rollback")
async def admin_stores_config_rollback(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    vid = (body or {}).get("version_id")
    row = config_store.get_version(int(vid)) if vid is not None else None
    if not row or row.get("domain") != config_store.STORES \
            or not config_store.rollback(int(vid), actor=str((body or {}).get("actor") or "")):
        raise HTTPException(status_code=404, detail="version not found")
    return {"ok": True, "version_id": int(vid)}


# ─────────────────────────────────────────────────────────────────────────
# Agent-prompts admin API — backs "Settings → Agent Prompts"; mirrors the stores
# API above, on the config_store "agent_prompts" domain.
# ─────────────────────────────────────────────────────────────────────────

def _invisible_control(c: str) -> bool:
    """C0/C1 control chars (incl. DEL, but not newline/tab) and bidi overrides."""
    return (((ord(c) < 32 or 127 <= ord(c) < 160) and c not in "\n\t")
            or "‪" <= c <= "‮" or "⁦" <= c <= "⁩")


def _validate_agent_prompts_doc(doc) -> dict:
    """Return {ok, errors, warnings} for an agent-prompts document
    {vertical: "<free text>"}. Errors block publish; an unknown vertical only warns."""
    errors, warnings = [], []
    if not isinstance(doc, dict):
        return {"ok": False, "errors": ["Config must be a JSON object."], "warnings": []}
    cap = config.SOCIAL_AGENT_VERTICAL_PROMPT_MAX_CHARS
    for vert, text in doc.items():
        if vert not in store_locator.VERTICALS:
            warnings.append(f"{vert}: unknown vertical — it will be ignored.")
        if not isinstance(text, str):
            errors.append(f"{vert}: guidance must be text.")
            continue
        if len(text) > cap:
            errors.append(f"{vert}: guidance is too long ({len(text)}/{cap} characters).")
        if any(_invisible_control(c) for c in text):
            errors.append(f"{vert}: remove control characters.")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


@app.get("/admin/agent-prompts-config")
async def admin_agent_prompts_config_get(x_routing_admin_secret: Optional[str] = Header(None)):
    """Current state for the Agent Prompts editor: the active per-vertical
    guidance, version metadata, the vertical list, and whether the feature is live."""
    _require_routing_admin(x_routing_admin_secret)
    return {
        "override":       config_store.get_active_override(config_store.AGENT_PROMPTS),
        "active_version": config_store.active_version(config_store.AGENT_PROMPTS),
        "verticals":      list(store_locator.VERTICALS),
        "max_chars":      config.SOCIAL_AGENT_VERTICAL_PROMPT_MAX_CHARS,
        "enabled":        config.SOCIAL_AGENT_VERTICAL_PROMPTS_ENABLED,
    }


@app.post("/admin/agent-prompts-config/validate")
async def admin_agent_prompts_config_validate(request: Request,
                                              x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    return _validate_agent_prompts_doc((body or {}).get("doc"))


@app.post("/admin/agent-prompts-config/publish")
async def admin_agent_prompts_config_publish(request: Request,
                                             x_routing_admin_secret: Optional[str] = Header(None)):
    """Validate then save `doc` as the new active agent-prompts override (live
    next turn — social_agent reads it per request). Rejects (422) on errors."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    doc = (body or {}).get("doc")
    v = _validate_agent_prompts_doc(doc)
    if not v["ok"]:
        raise HTTPException(status_code=422, detail={"message": "validation failed", **v})
    vid = config_store.publish(doc, note=str((body or {}).get("note") or ""),
                               actor=str((body or {}).get("actor") or ""),
                               domain=config_store.AGENT_PROMPTS)
    return {"ok": True, "version_id": vid, "warnings": v["warnings"]}


@app.get("/admin/agent-prompts-config/versions")
async def admin_agent_prompts_config_versions(x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    return {"versions": config_store.list_versions(config_store.AGENT_PROMPTS),
            "audit": config_store.list_audit(50, config_store.AGENT_PROMPTS)}


@app.get("/admin/agent-prompts-config/versions/{version_id}")
async def admin_agent_prompts_config_version(version_id: int,
                                             x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    row = config_store.get_version(version_id)
    if not row or row.get("domain") != config_store.AGENT_PROMPTS:
        raise HTTPException(status_code=404, detail="version not found")
    try:
        row["doc"] = json.loads(row.get("doc_json") or "{}")
    except Exception:
        row["doc"] = {}
    return row


@app.post("/admin/agent-prompts-config/rollback")
async def admin_agent_prompts_config_rollback(request: Request,
                                              x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    vid = (body or {}).get("version_id")
    row = config_store.get_version(int(vid)) if vid is not None else None
    if not row or row.get("domain") != config_store.AGENT_PROMPTS \
            or not config_store.rollback(int(vid), actor=str((body or {}).get("actor") or "")):
        raise HTTPException(status_code=404, detail="version not found")
    return {"ok": True, "version_id": int(vid)}


# ─────────────────────────────────────────────────────────────────────────
# Review-categories admin API — backs "Settings → Review Categories": add new
# Google-review reply categories (with a "use when" description for the
# classifier), describe or switch off existing ones. The doc is
# {vertical: {case: {sentiment, description, disabled}}}, merged by
# review_reply.review_categories() onto review_reply_bank.yaml. The replies of a
# category are canned responses review_<vertical>_<case>_NN (Chatwoot side).
# ─────────────────────────────────────────────────────────────────────────

_REVIEW_CASE_KEY_RE = re.compile(r"^(positive|negative)_[a-z][a-z0-9_]{1,48}$")
REVIEW_CATEGORY_DESC_MAX = 300


def _validate_review_categories_doc(doc) -> dict:
    """{ok, errors, warnings} for a review-categories document. Errors block publish."""
    errors, warnings = [], []
    if not isinstance(doc, dict):
        return {"ok": False, "errors": ["Config must be a JSON object."], "warnings": []}
    bank = review_reply._load_review_bank()
    for vert, cases in doc.items():
        builtin = ((bank.get(vert) or {}).get("cases")) or {}
        if not builtin:
            errors.append(f"{vert}: unknown vertical.")
            continue
        if not isinstance(cases, dict):
            errors.append(f"{vert}: categories must be an object.")
            continue
        for key, c in cases.items():
            if not isinstance(c, dict):
                errors.append(f"{vert} · {key}: must be an object.")
                continue
            if key not in builtin:
                if not _REVIEW_CASE_KEY_RE.match(key) or re.search(r"_\d+$", key):
                    errors.append(f"{vert} · {key}: name must be lowercase letters, digits "
                                  "and underscores, start with positive_ or negative_, "
                                  "and not end in a number.")
                elif c.get("sentiment") != key.split("_", 1)[0]:
                    errors.append(f"{vert} · {key}: sentiment must be "
                                  f"'{key.split('_', 1)[0]}'.")
            desc = c.get("description") or ""
            if not isinstance(desc, str):
                errors.append(f"{vert} · {key}: description must be text.")
            elif len(desc) > REVIEW_CATEGORY_DESC_MAX:
                errors.append(f"{vert} · {key}: description is too long "
                              f"({len(desc)}/{REVIEW_CATEGORY_DESC_MAX} characters).")
            elif any(_invisible_control(ch) for ch in desc):
                errors.append(f"{vert} · {key}: remove control characters.")
            elif key not in builtin and not desc.strip():
                errors.append(f"{vert} · {key}: a new category needs a description "
                              "so the AI knows when to use it.")
        on = [k for k in builtin if not (cases.get(k) or {}).get("disabled")] + \
             [k for k, c in cases.items()
              if k not in builtin and isinstance(c, dict) and not c.get("disabled")]
        for sentiment in ("positive", "negative"):
            if not any(k.startswith(sentiment + "_") for k in on):
                errors.append(f"{vert}: keep at least one {sentiment} category switched on.")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


@app.get("/admin/review-categories-config")
async def admin_review_categories_config_get(x_routing_admin_secret: Optional[str] = Header(None)):
    """Current state for the Review Categories editor: the built-in categories
    per vertical (from the YAML), the active override and its version."""
    _require_routing_admin(x_routing_admin_secret)
    bank = review_reply._load_review_bank()
    return {
        "builtin": {vert: {key: {"sentiment": (cfg or {}).get("sentiment") or ""}
                           for key, cfg in ((v or {}).get("cases") or {}).items()}
                    for vert, v in bank.items()},
        "override":       config_store.get_active_override(config_store.REVIEW_CATEGORIES),
        "active_version": config_store.active_version(config_store.REVIEW_CATEGORIES),
        "description_max": REVIEW_CATEGORY_DESC_MAX,
    }


@app.post("/admin/review-categories-config/validate")
async def admin_review_categories_config_validate(request: Request,
                                                  x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    return _validate_review_categories_doc((body or {}).get("doc"))


@app.post("/admin/review-categories-config/publish")
async def admin_review_categories_config_publish(request: Request,
                                                 x_routing_admin_secret: Optional[str] = Header(None)):
    """Validate then save `doc` as the active review-categories override (used
    from the next review — review_reply reads it per draft). 422 on errors."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    doc = (body or {}).get("doc")
    v = _validate_review_categories_doc(doc)
    if not v["ok"]:
        raise HTTPException(status_code=422, detail={"message": "validation failed", **v})
    vid = config_store.publish(doc, note=str((body or {}).get("note") or ""),
                               actor=str((body or {}).get("actor") or ""),
                               domain=config_store.REVIEW_CATEGORIES)
    return {"ok": True, "version_id": vid, "warnings": v["warnings"]}


# ── Product catalog (Settings → Product Catalog) ───────────────────────────
# The price list the agent uses for EMI, product-name recognition and showroom
# prices of products not on durian.in. Published from a link-shared Google Sheet
# or an uploaded file (simple template or the monthly Durian/RT workbook);
# every publish is a version with one-click rollback. Live within a minute.

async def _catalog_parse(body: dict) -> tuple[dict, str, str]:
    """(parsed, source, source_name) from a preview/publish body — a linked
    sheet_url, or an uploaded file as base64. Whole-file problems → 422."""
    body = body or {}
    sheet_url = str(body.get("sheet_url") or "").strip()
    try:
        if sheet_url:
            data = await catalog_import.fetch_sheet(sheet_url)
            return catalog_import.parse_file(data, "sheet.xlsx"), "sheet", sheet_url
        try:
            data = base64.b64decode(str(body.get("file_b64") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise catalog_import.CatalogImportError("The uploaded file couldn't be read.")
        name = str(body.get("filename") or "upload.xlsx")
        return catalog_import.parse_file(data, name), "upload", name
    except catalog_import.CatalogImportError as e:
        raise HTTPException(status_code=422, detail={"message": str(e)})


@app.get("/admin/catalog-config")
async def admin_catalog_config_get(x_routing_admin_secret: Optional[str] = Header(None)):
    """Everything the Product Catalog screen shows: the live list, where it came
    from, and the Google Sheet link / auto-sync state."""
    _require_routing_admin(x_routing_admin_secret)
    rows = [{"sku": sku, "name": p.get("name") or "", "family": p.get("family") or "",
             "category": p.get("category") or "", "mrp": p.get("mrp"),
             "sale_price": p.get("sale_price")}
            for sku, p in sorted(product_catalog.products().items())]
    return {
        "meta": product_catalog.meta(),
        "fresh": product_catalog.is_fresh(config.CATALOG_QUOTE_MAX_AGE_DAYS),
        "quote_max_age_days": config.CATALOG_QUOTE_MAX_AGE_DAYS,
        "products": rows,
        "sync": {**catalog_sync.settings(), "last": catalog_sync.last_status or None,
                 "time": f"{config.CATALOG_SYNC_HOUR:02d}:{config.CATALOG_SYNC_MINUTE:02d}"},
    }


@app.post("/admin/catalog-config/preview")
async def admin_catalog_config_preview(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    """Parse a file or sheet and show what publishing it would change. Saves nothing."""
    _require_routing_admin(x_routing_admin_secret)
    parsed, source, source_name = await _catalog_parse(await request.json())
    return {"ok": True, "format": parsed["format"], "source": source,
            "source_name": source_name, "warnings": parsed["warnings"],
            "summary": catalog_import.diff(product_catalog.products(), parsed["products"])}


@app.post("/admin/catalog-config/publish")
async def admin_catalog_config_publish(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    """Publish a file or sheet as the live price list. Publishing a sheet links
    it (auto-sync on unless switched off); publishing a file pauses auto-sync so
    the next morning's sync can't silently overwrite the upload."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json() or {}
    actor = str(body.get("actor") or "")
    parsed, source, source_name = await _catalog_parse(body)
    doc = catalog_import.build_doc(parsed, source, source_name,
                                   str(body.get("price_period") or ""))
    vid = catalog_sync.publish_catalog(doc, str(body.get("note") or "")
                                       or ("Google Sheet" if source == "sheet"
                                           else f"Upload: {source_name}"), actor)
    paused = False
    if source == "sheet":
        catalog_sync.save_settings(source_name, bool(body.get("auto_sync", True)), actor)
    else:
        cur = catalog_sync.settings()
        if cur["auto_sync"]:
            catalog_sync.save_settings(cur["sheet_url"], False, actor)
            paused = True
    return {"ok": True, "version_id": vid, "warnings": parsed["warnings"],
            "auto_sync_paused": paused}


@app.post("/admin/catalog-config/sync")
async def admin_catalog_config_sync(request: Request,
                                    x_routing_admin_secret: Optional[str] = Header(None)):
    """The UI's Sync now: re-read the linked sheet (publishes only on a change)."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json() or {}
    return await catalog_sync.sync_once(actor=str(body.get("actor") or "admin"))


@app.post("/admin/catalog-config/settings")
async def admin_catalog_config_settings(request: Request,
                                        x_routing_admin_secret: Optional[str] = Header(None)):
    """Switch daily auto-sync on/off, or unlink the sheet ({unlink: true})."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json() or {}
    actor = str(body.get("actor") or "")
    if body.get("unlink"):
        catalog_sync.save_settings("", False, actor)
    else:
        url = catalog_sync.settings()["sheet_url"]
        if not url:
            raise HTTPException(status_code=422,
                                detail={"message": "Link a Google Sheet first."})
        catalog_sync.save_settings(url, bool(body.get("auto_sync")), actor)
    return {"ok": True, "sync": catalog_sync.settings()}


@app.get("/admin/catalog-config/export")
async def admin_catalog_config_export(x_routing_admin_secret: Optional[str] = Header(None)):
    """The live list as a simple-template CSV — to start a Google Sheet from."""
    _require_routing_admin(x_routing_admin_secret)
    return {"filename": f"durian-price-list-{datetime.now(timezone.utc):%Y-%m-%d}.csv",
            "csv": catalog_import.export_csv(product_catalog.products())}


@app.get("/admin/catalog-config/versions")
async def admin_catalog_config_versions(x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    return {"versions": config_store.list_versions(config_store.CATALOG),
            "audit": config_store.list_audit(50, config_store.CATALOG)}


@app.get("/admin/catalog-config/versions/{version_id}")
async def admin_catalog_config_version(version_id: int,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    """One version's details and what restoring it would change (not the full list)."""
    _require_routing_admin(x_routing_admin_secret)
    row = config_store.get_version(version_id)
    if not row or row.get("domain") != config_store.CATALOG:
        raise HTTPException(status_code=404, detail="version not found")
    try:
        doc = json.loads(row.pop("doc_json", None) or "{}")
    except Exception:
        doc = {}
    summary = catalog_import.diff(product_catalog.products(), doc.get("products") or {})
    return {**row, "price_period": doc.get("price_period", ""),
            "source": doc.get("source", ""), "source_name": doc.get("source_name", ""),
            "format": doc.get("format", ""), "count": len(doc.get("products") or {}),
            "restore_changes": {k: v for k, v in summary.items()
                                if not k.endswith("_sample")}}


@app.post("/admin/catalog-config/rollback")
async def admin_catalog_config_rollback(request: Request,
                                        x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json()
    vid = (body or {}).get("version_id")
    row = config_store.get_version(int(vid)) if vid is not None else None
    if not row or row.get("domain") != config_store.CATALOG \
            or not config_store.rollback(int(vid), actor=str((body or {}).get("actor") or "")):
        raise HTTPException(status_code=404, detail="version not found")
    product_catalog.reload()
    return {"ok": True, "version_id": int(vid)}


# ── CRM stage → WhatsApp template automation ───────────────────────────────
# Zoho Workflow webhook → Chatwoot /webhooks/crm_stage (public) → here. The
# secret in the webhook URL must match CRM_AUTOMATION_WEBHOOK_SECRET. Zoho gets
# its 200 at once; the deal is read from Zoho itself (the payload is only a
# pointer) and handled in the background.

_CRM_AUTOMATION_TASKS: set = set()


async def _crm_body(request: Request) -> dict:
    """The webhook's fields, whichever body type the Zoho webhook was set up
    with: raw JSON, x-www-form-urlencoded or form-data (parsed by hand — the
    bridge has no python-multipart)."""
    from urllib.parse import parse_qs
    raw = (await request.body()).decode("utf-8", "replace")
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            return body
    except ValueError:
        pass
    if "content-disposition" in raw.lower():
        return {m.group(1): m.group(2).strip() for m in re.finditer(
            r'name="([^"]+)"\r?\n(?:[^\r\n]+\r?\n)*\r?\n([^\r\n]*)', raw)}
    return {k: v[0] for k, v in parse_qs(raw).items()}


@app.post("/crm/stage-changed")
async def crm_stage_changed(request: Request):
    secret = (config.CRM_AUTOMATION_WEBHOOK_SECRET or "").strip()
    key = (request.query_params.get("key") or request.headers.get("x-orm-key") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="CRM automation webhook not configured")
    if not hmac.compare_digest(key, secret):
        raise HTTPException(status_code=401, detail="bad key")
    body = await _crm_body(request)
    # A Leads "on create" workflow sends lead_id (the lead nurture's messages 1
    # and 2); the Deals stage workflow sends deal_id.
    lead_id = str(next((body.get(k) for k in ("lead_id", "Lead_Id", "leadId")
                        if body.get(k)), "") or request.query_params.get("lead_id") or "").strip()
    if lead_id:
        if not lead_id.isdigit():
            raise HTTPException(status_code=422, detail="lead_id must be the Zoho Lead Id")

        async def _run_lead():
            try:
                res = await crm_automation.handle_lead(lead_id)
                print(f"[crm-automation] lead {lead_id}: {res}")
            except Exception as e:
                print(f"[crm-automation] lead {lead_id} failed: {e}")
        task = asyncio.create_task(_run_lead())
        _CRM_AUTOMATION_TASKS.add(task)
        task.add_done_callback(_CRM_AUTOMATION_TASKS.discard)
        return {"ok": True, "lead_id": lead_id}
    deal_id = str(next((body.get(k) for k in ("deal_id", "id", "Deal_Id", "dealId")
                        if body.get(k)), "") or request.query_params.get("deal_id") or "").strip()
    if not deal_id.isdigit():
        raise HTTPException(status_code=422, detail="deal_id missing")

    async def _run():
        try:
            res = await crm_automation.handle_deal(deal_id)
            print(f"[crm-automation] deal {deal_id}: {res}")
        except Exception as e:
            print(f"[crm-automation] deal {deal_id} failed: {e}")
    task = asyncio.create_task(_run())
    _CRM_AUTOMATION_TASKS.add(task)
    task.add_done_callback(_CRM_AUTOMATION_TASKS.discard)
    return {"ok": True, "deal_id": deal_id}


@app.get("/admin/crm-automation")
async def admin_crm_automation_get(x_routing_admin_secret: Optional[str] = Header(None)):
    """Everything the CRM WhatsApp Automation screen shows."""
    _require_routing_admin(x_routing_admin_secret)
    doc = crm_automation.get_doc()
    try:
        templates = [crm_automation.template_summary(t) for t in
                     await crm_automation.doc_templates(doc)]
    except Exception:
        templates = []
    return {"doc": doc,
            "active_version": config_store.active_version(config_store.CRM_AUTOMATION),
            "templates": templates, "sources": crm_automation.SOURCES, "ops": crm_automation.OPS,
            "triggers": list(crm_automation.TRIGGERS),
            "runs": crm_automation.recent_runs(100),
            "webhook_ready": bool((config.CRM_AUTOMATION_WEBHOOK_SECRET or "").strip())}


@app.post("/admin/crm-automation/validate")
async def admin_crm_automation_validate(request: Request,
                                        x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    return await _crm_automation_check(((await request.json()) or {}).get("doc"))


async def _crm_automation_check(doc) -> dict:
    """validate() plus: a switched-on rule must fill exactly its template's variables."""
    v = crm_automation.validate(doc)
    if v["ok"]:
        doc = crm_automation.with_lines(doc)
        try:
            templates = await crm_automation.doc_templates(doc)
        except Exception:
            templates = []
        v["errors"] += crm_automation.template_mismatches(doc, templates)
        v["ok"] = not v["errors"]
    return v


@app.post("/admin/crm-automation/publish")
async def admin_crm_automation_publish(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json() or {}
    v = await _crm_automation_check(body.get("doc"))
    if not v["ok"]:
        raise HTTPException(status_code=422, detail={"message": "validation failed", **v})
    vid = config_store.publish(body["doc"], note=str(body.get("note") or ""),
                               actor=str(body.get("actor") or ""),
                               domain=config_store.CRM_AUTOMATION)
    return {"ok": True, "version_id": vid, "warnings": v["warnings"]}


@app.get("/admin/crm-automation/versions")
async def admin_crm_automation_versions(x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    return {"versions": config_store.list_versions(config_store.CRM_AUTOMATION),
            "audit": config_store.list_audit(50, config_store.CRM_AUTOMATION)}


@app.get("/admin/crm-automation/versions/{version_id}")
async def admin_crm_automation_version(version_id: int,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    row = config_store.get_version(version_id)
    if not row or row.get("domain") != config_store.CRM_AUTOMATION:
        raise HTTPException(status_code=404, detail="version not found")
    try:
        row["doc"] = json.loads(row.pop("doc_json", None) or "{}")
    except Exception:
        row["doc"] = {}
    return row


@app.post("/admin/crm-automation/rollback")
async def admin_crm_automation_rollback(request: Request,
                                        x_routing_admin_secret: Optional[str] = Header(None)):
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json() or {}
    vid = body.get("version_id")
    row = config_store.get_version(int(vid)) if vid is not None else None
    if not row or row.get("domain") != config_store.CRM_AUTOMATION \
            or not config_store.rollback(int(vid), actor=str(body.get("actor") or "")):
        raise HTTPException(status_code=404, detail="version not found")
    return {"ok": True, "version_id": int(vid)}


@app.post("/admin/crm-automation/preview")
async def admin_crm_automation_preview(request: Request,
                                       x_routing_admin_secret: Optional[str] = Header(None)):
    """What each rule would do for a deal now — nothing is sent."""
    _require_routing_admin(x_routing_admin_secret)
    deal_id = str((await request.json() or {}).get("deal_id") or "").strip()
    if not deal_id.isdigit():
        raise HTTPException(status_code=422, detail={"message": "Enter a Zoho deal ID (digits)."})
    try:
        return await crm_automation.preview(deal_id)
    except Exception as e:
        raise HTTPException(status_code=422, detail={"message": str(e)[:300]})


@app.post("/admin/crm-automation/test-send")
async def admin_crm_automation_test_send(request: Request,
                                         x_routing_admin_secret: Optional[str] = Header(None)):
    """Send one rule's template, filled from a real deal, to a TEST number."""
    _require_routing_admin(x_routing_admin_secret)
    body = await request.json() or {}
    doc = crm_automation.get_doc()
    rule = next((r for r in doc.get("rules") or [] if r.get("id") == body.get("rule_id")), None)
    phone = re.sub(r"\D", "", str(body.get("phone") or ""))
    if not rule or len(phone) < 11 or not str(body.get("deal_id") or "").isdigit():
        raise HTTPException(status_code=422, detail={
            "message": "Pick a rule, a Zoho deal ID and a test number with country code."})
    try:
        deal = await crm_automation._fetch_deal(str(body["deal_id"]))
    except Exception as e:
        raise HTTPException(status_code=422, detail={"message": str(e)[:300]})
    return await crm_automation.send_rule(rule, deal, doc, to_phone=phone, test=True)


@app.post("/reviews/regenerate")
async def reviews_regenerate(request: Request):
    """Called by the Chatwoot Rails proxy when an agent clicks "Regenerate"
    on the AI suggestion card. Re-drafts a fresh Durian template reply and
    returns it (the card swaps in the new text). URL is kept as
    /reviews/regenerate for backward compat with the Rails proxy; works for
    every channel via the `channel` body field.

    Body: { "conversation_id": int, "channel": "review"|"whatsapp"|"instagram"|"facebook" }
    Returns: { "suggestion": str, "action": "auto"|"handoff" }
    """
    body = await request.json()
    conv_id = body.get("conversation_id")
    channel = (body.get("channel") or "review").strip()
    if not conv_id:
        return {"error": "missing conversation_id"}

    try:
        conv = await chatwoot.get_conversation(conv_id)
    except Exception as e:
        return {"error": f"could not load conversation: {e}"}

    contact_name = ((conv.get("meta") or {}).get("sender") or {}).get("name") \
        or "Customer"
    add = conv.get("additional_attributes") or {}
    cust = conv.get("custom_attributes") or {}

    if channel == "review":
        # The poller stashed the raw review payload on additional_attributes
        # so regenerate doesn't need to re-parse the formatted message body.
        # Agent-triggered re-draft (no new inbound message) → conversation-level
        # span, no message_id.
        # If the review was edited (poller stashes review_edited_* on
        # custom_attributes), re-draft from the EDITED text/rating — the
        # original in additional_attributes can't be updated via the API.
        _lf = tracing.message_parent(conv_id, name="review-regenerate")
        drafted = await review_reply.draft(
            channel="review",
            message=cust.get("review_edited_comment") or add.get("review_comment") or "",
            contact_name=add.get("reviewer") or contact_name,
            stars=cust.get("review_edited_stars") or add.get("stars") or 0,
            location=add.get("location") or "",
            lf_parent=_lf,
        )
    else:
        # For social DMs/comments, the customer's recent messages are the
        # context (comment conversations regenerate against the comment pool).
        messages = await chatwoot.get_conversation_messages(conv_id)
        _lf = tracing.message_parent(conv_id, name="template-regenerate",
                                     channel=channel)
        drafted = await review_reply.draft(
            channel=channel,
            message=_recent_incoming(messages),
            contact_name=contact_name,
            lf_parent=_lf,
            surface="comment" if _is_comment_conversation(conv) else "",
        )
    return {"suggestion": drafted["reply"], "action": drafted["action"],
            "ai_trace": drafted["trace"]}


def _escalation_transcript(messages: list) -> str:
    """Readable Customer/Team transcript of a review conversation for the
    'full conversation history' escalation option. Skips private notes."""
    lines = []
    for m in messages or []:
        if m.get("private"):
            continue
        mtype = m.get("message_type")
        who = "Customer" if mtype in (0, "incoming") else (
            "Team" if mtype in (1, "outgoing") else None)
        content = (m.get("content") or "").strip()
        if who and content:
            lines.append(f"{who}: {content}")
    return "\n\n".join(lines)


# An escalation thread is internal: the store and the team talk to each other
# on it. Their replies are not customer email — no AI reply, classification,
# forward or Zoho ticket (ISS-613: a manager's reply-all was answered by the AI,
# forwarded as a complaint and ticketed). The same goes for the threads ORM
# opens to forward a chat to a team (complaint / job / partnership — conv 15142:
# Customer Support's reply got agent-needed). New threads carry an attribute;
# the older ones are known by their placeholder contact.
REVIEW_ESCALATION_ATTR = "review_escalation"
_LEGACY_ESCALATION_CONTACT = ("durian-review-escalation", "review-escalations@durian.in",
                              "durian-orm-partnership-forward", "orm-forwarding@durian.in")


def _is_review_escalation_thread(data: dict) -> bool:
    conv = data.get("conversation") or {}
    attrs = conv.get("custom_attributes") or {}
    if attrs.get(REVIEW_ESCALATION_ATTR) or attrs.get(partnership_forward.FORWARD_THREAD_ATTR):
        return True
    for who in ((conv.get("meta") or {}).get("sender") or {}, data.get("sender") or {}):
        if str(who.get("identifier") or "").lower() in _LEGACY_ESCALATION_CONTACT \
                or str(who.get("email") or "").lower() in _LEGACY_ESCALATION_CONTACT:
            return True
    return False


@app.post("/reviews/escalate")
async def reviews_escalate(request: Request):
    """Send a bad Google review to the team by email (the "Escalate to team"
    button on a review conversation). The reviews inbox is an API channel and
    can't send email, so the escalation is sent through the email inbox
    (REVIEW_ESCALATION_INBOX_ID). An audit note is posted back on the review.

    Body: {conversation_id, to_emails, cc_emails?, subject, body,
           include_history?, agent?}
    """
    body_json    = await request.json()
    conv_id      = body_json.get("conversation_id")
    to_emails    = (body_json.get("to_emails") or "").strip()
    cc_emails    = (body_json.get("cc_emails") or "").strip()
    subject      = (body_json.get("subject") or "Negative Feedback Received on Google").strip()
    email_body   = (body_json.get("body") or "").strip()
    include_hist = bool(body_json.get("include_history"))
    agent        = (body_json.get("agent") or "").strip()

    if not conv_id or not to_emails or not email_body:
        raise HTTPException(400, "conversation_id, to_emails and body are required")
    if not config.REVIEW_ESCALATION_INBOX_ID:
        raise HTTPException(503, "escalation email inbox not configured "
                                 "(REVIEW_ESCALATION_INBOX_ID)")

    # Optionally append the full conversation transcript.
    if include_hist:
        try:
            msgs = await chatwoot.get_conversation_messages_raw(int(conv_id))
            transcript = _escalation_transcript(msgs)
            if transcript:
                email_body += ("\n\n----------------------------------------\n"
                               "Conversation history:\n\n" + transcript)
        except Exception as e:
            print(f"[review-escalate] transcript fetch failed conv {conv_id}: {e}")

    # Send through the email inbox: a fresh conversation whose mail_subject
    # drives the outgoing subject, sent to the agent-entered recipients.
    try:
        # ONE fixed, reusable escalation contact — NOT keyed on the recipient's
        # email. The real recipients ride on to_emails below; the contact is the
        # address the team's replies in this thread go to, so it must be a real
        # mailbox: escalation@durian.in (ISS-613 — the old placeholder
        # review-escalations@durian.in bounced every reply).
        contact_id, source_id = await chatwoot.ensure_email_contact(
            config.REVIEW_ESCALATION_INBOX_ID, config.REVIEW_ESCALATION_CONTACT_EMAIL,
            name="Durian Escalation")
        esc_conv = await chatwoot.create_conversation(
            source_id=source_id or config.REVIEW_ESCALATION_CONTACT_EMAIL,
            inbox_id=config.REVIEW_ESCALATION_INBOX_ID,
            contact_id=contact_id,
            additional_attributes={"mail_subject": subject},
            custom_attributes={REVIEW_ESCALATION_ATTR: True},
        )
        await chatwoot.send_outgoing_message(
            esc_conv, email_body, to_emails=to_emails,
            cc_emails=cc_emails or None,
        )
    except Exception as e:
        print(f"[review-escalate] send failed conv {conv_id}: {e}")
        raise HTTPException(502, f"could not send escalation email: {e}")

    # Audit trail on the original review.
    try:
        who = f" by {agent}" if agent else ""
        cc_note = f" (cc {cc_emails})" if cc_emails else ""
        await chatwoot.post_private_note(
            int(conv_id), f"📧 Review escalated to {to_emails}{cc_note}{who}.")
    except Exception as e:
        print(f"[review-escalate] audit note failed conv {conv_id}: {e}")

    print(f"[review-escalate] conv {conv_id} → {to_emails} (history={include_hist})")
    return {"sent": True, "to": to_emails, "escalation_conversation_id": esc_conv}


@app.post("/chatwoot/ticket/draft")
async def chatwoot_ticket_draft(request: Request):
    """AI autofill for manual ticket creation — called when the agent opens the
    Create-ticket dialog. Body: {conversation_id}. Returns
    {subject, description, priority}; nothing is created."""
    body = await request.json()
    conv_id = body.get("conversation_id")
    if not conv_id:
        raise HTTPException(400, "missing conversation_id")
    try:
        return await _draft_ticket_fields(int(conv_id))
    except Exception as e:
        print(f"[ticket-draft] endpoint failed for conv {conv_id}: {e}")
        raise HTTPException(500, f"draft failed: {e}")


@app.post("/chatwoot/ticket/create")
async def chatwoot_ticket_create(request: Request):
    """Agent-initiated ticket creation — same dedup + create_ticket + surface
    pipeline as the AI path. Body:
      {conversation_id, subject, description, priority?, agent_name?}
    Returns {created, ticket_id} or {paused, candidates} when the dedup check
    fires. Raises on failure so the UI shows a real error (never a false OK)."""
    body = await request.json()
    conv_id     = body.get("conversation_id")
    subject     = (body.get("subject") or "").strip()
    description = (body.get("description") or "").strip()
    priority    = (body.get("priority") or "medium").strip().lower()
    agent_name  = body.get("agent_name") or ""       # injected by the Rails proxy
    if not conv_id or not subject:
        raise HTTPException(400, "missing conversation_id or subject")
    try:
        return await _manual_create_ticket(int(conv_id), subject, description,
                                           priority, agent_name)
    except Exception as e:
        print(f"[ticket-manual] create endpoint failed for conv {conv_id}: {e}")
        raise HTTPException(500, f"ticket create failed: {e}")


@app.post("/chatwoot/resolve-ticket-decision")
async def chatwoot_resolve_ticket_decision(request: Request):
    """Called by the Chatwoot Rails proxy when an agent clicks
    [Approve / Create new], [Attach to #N], or [Reject] in the Pending Ticket
    Decision panel.

    Body: {
      "conversation_id": int,
      "choice":          "use_existing" | "create_new" | "reject",
      "target_ticket_id": str  // required when choice == "use_existing"
    }
    """
    body = await request.json()
    conv_id          = body.get("conversation_id")
    choice           = body.get("choice")
    target_ticket_id = body.get("target_ticket_id")
    if not conv_id or choice not in ("use_existing", "create_new", "reject"):
        raise HTTPException(400, "missing conversation_id or invalid choice")
    if choice == "use_existing" and not target_ticket_id:
        raise HTTPException(400, "target_ticket_id required when choice=use_existing")

    try:
        result = await _resolve_ticket_decision(
            conv_id=int(conv_id),
            choice=choice,
            target_ticket_id=target_ticket_id,
        )
    except Exception as e:
        print(f"[zoho-dedup] resolve endpoint failed for conv {conv_id}: "
              f"{type(e).__name__}: {e}")
        raise HTTPException(500, f"resolve failed: {e}")
    return result


@app.post("/chatwoot/resolve-category-decision")
async def chatwoot_resolve_category_decision(request: Request):
    """Called by the Chatwoot Rails proxy when an agent confirms a category in
    the Category Decision panel. Runs the real forward/route for that category.

    Body: { "conversation_id": int, "category": "<category_key>" }
    """
    body       = await request.json()
    conv_id    = body.get("conversation_id")
    category   = body.get("category")
    sector     = body.get("sector")      # bulk orders only: government | private
    vertical   = body.get("vertical")    # vertical-routed cats: the product line
    agent_name = body.get("agent_name")  # injected by the Rails proxy (Current.user)
    if not conv_id or not category:
        raise HTTPException(400, "missing conversation_id or category")
    try:
        return await _resolve_category_decision(int(conv_id), category, sector,
                                                vertical=vertical,
                                                agent_name=agent_name or "")
    except Exception as e:
        print(f"[category-decision] resolve endpoint failed for conv {conv_id}: "
              f"{type(e).__name__}: {e}")
        raise HTTPException(500, f"resolve failed: {e}")


# ── CRM Lead / Deal creation endpoints ────────────────────────────────────
# Called by the Chatwoot Rails proxy when the agent clicks "Create Lead" or
# "Create Deal" in the CRM sidebar panel. Idempotent — a re-click on an
# already-linked conversation just returns the existing id.

def _conv_sender(conv: dict) -> tuple[str, str]:
    """Pull (name, email) from a Chatwoot conversation dict."""
    sender = (conv.get("meta") or {}).get("sender") or {}
    return (sender.get("name") or ""), (sender.get("email") or "")


def _conv_first_incoming_body(messages: list) -> tuple[str, str]:
    """Return (subject, body) from the first incoming message in the thread."""
    for m in messages:
        if m.get("message_type") in (0, "incoming"):
            content = (m.get("content") or "").strip()
            attrs   = (m.get("content_attributes") or {}).get("email") or {}
            subject = attrs.get("subject") or ""
            return subject, content
    return "", ""


async def _ensure_crm_contact(conv_id: int, conv: dict, owner_id: str = "",
                              phone: str = "") -> tuple[str, bool]:
    """Return (crm_contact_id, created) for this conversation, creating one if
    needed. Reuses the crm_contact_id stashed by the auto path (Phase A) so we
    don't create a duplicate. `phone` (Chatwoot's number or an agent-supplied
    one) lets find_or_create_contact match an existing CRM contact by number
    when the email doesn't hit. owner_id assigns a newly-created Contact."""
    custom = conv.get("custom_attributes") or {}
    if custom.get("crm_contact_id"):
        return str(custom["crm_contact_id"]), False
    name, email = _conv_sender(conv)
    # The name the customer gave or confirmed in chat beats the profile name
    # (which on Instagram is often a handle).
    name = str(custom.get("enquiry_customer_name") or name)
    # Social contacts (IG/FB) carry no email/phone on the Chatwoot record, so fall
    # back to the number the gate captured from the thread (retail_customer_phone
    # for furniture, deal_customer_details.phone for doors/FHC) before giving up.
    phone = (phone
             or ((conv.get("meta") or {}).get("sender") or {}).get("phone_number")
             or custom.get("retail_customer_phone")
             or (custom.get("deal_customer_details") or {}).get("phone")
             or "")
    if not email and not phone:
        raise HTTPException(400, "conversation has no sender email or phone — cannot key a CRM Contact")
    if not email:
        # Social DMs (IG/FB) have no email, and Zoho CRM needs one to CREATE a
        # Contact — so a first-time social customer (phone not yet in CRM) can't
        # be created from phone-only. Synthesise a deterministic placeholder
        # (same idiom as the Desk ticket flow's contact email) so the Contact is
        # created; the real phone still lands in the Mobile field. Deterministic
        # per sender → a returning DM reuses the same Contact, no duplicates.
        sid = ((conv.get("meta") or {}).get("sender") or {}).get("id") or conv_id
        email = f"chatwoot-{sid}@noreply.local"
    contact_id, created = await zoho_crm.find_or_create_contact(
        email, name, phone=phone, owner_id=owner_id)
    if not contact_id:
        raise HTTPException(500, "CRM Contact could not be created")
    if created:
        try:
            await chatwoot.merge_custom_attributes(
                conv_id, {"crm_contact_id": contact_id,
                          "crm_contact_url": zoho_crm.contact_url(contact_id)})
        except Exception as e:
            print(f"[crm] merge crm_contact_id failed for conv {conv_id}: {e}")
    return contact_id, created


# NOTE: there is intentionally NO "create lead" endpoint — the client treats
# Leads and Deals as the same thing, so the only manual CRM action is Deal
# creation (per the deal-qualification flow: Govt → govt owner; otherwise
# location-wise owner; human approval = the agent clicking the button).


def _owner_dict(location: str, entry: dict, vertical: str = "") -> dict:
    return {"configured": True, "location": location,
            "owner_id":    str(entry.get("owner_id") or ""),
            "owner_email": entry.get("owner_email") or "",
            "vertical":    entry.get("business_vertical") or vertical}


def _fallback_owner() -> dict:
    """Central hello@ inbox — used when nothing enquiry-specific resolves.
    The Phase-2 retail matrix is deliberately NOT consulted."""
    fb = (classifier._ROUTING_RULES or {}).get("crm_owner_routing_fallback") or {}
    return {"configured": True, "location": "central",
            "owner_id":    str(fb.get("owner_id") or ""),
            "owner_email": fb.get("owner_email") or "hello@durian.in",
            "vertical":    ""}


def fhc_fallback_owner() -> dict:
    """FHC deal with no studio in range → Pratik Ojha (Goregaon studio login),
    from crm_owner_routing_homestudio_fallback. Central only if that is unset."""
    fb = (classifier._ROUTING_RULES or {}).get("crm_owner_routing_homestudio_fallback") or {}
    if not fb.get("owner_id"):
        return _fallback_owner()
    return {"configured": True, "location": "homestudio:out-of-coverage",
            "owner_id": str(fb["owner_id"]),
            "owner_email": fb.get("owner_email") or "", "vertical": "FHC"}


async def _resolve_fhc_owner(custom: dict, body_text: str, subject: str,
                             sender_email: str) -> dict:
    """FHC deals stay inside the FHC vertical (convs 9920 / 10825 / 11078 went
    to Customer Support - Marketing):
      1. the customer's pincode / city → nearest dedicated FHC studio within the
         client's FHC radius (store_locator, the same studio the card shows);
      2. a location that resolves to NO studio → the FHC fallback owner;
      3. no usable location (or a city matching several studios) → AI match on
         the studio list, and the FHC fallback owner when that finds nothing;
      4. a pincode placed only approximately with several studios around it
         (ISS-739) → the AI match, else the nearest of those studios — the
         customer is within reach of them, so never the fallback owner."""
    details = custom.get("deal_customer_details") or {}
    city = str(details.get("city") or "").strip()
    pincode = (pincode_resolver.normalize_pincode(details.get("pincode"))
               or pincode_resolver.extract_pincode(city)
               or pincode_resolver.extract_pincode(body_text) or "")
    place = re.sub(r"\b\d{6}\b", " ", city).strip(" ,")
    nearest = None
    if config.STORE_LOCATOR_ENABLED and (pincode or place):
        try:
            store = store_locator.resolve("fhc", pincode=pincode, city=place,
                                          primary_only=True)
        except Exception as e:
            print(f"[crm] FHC studio resolve failed: {e}")
            store = {"ambiguous": True}
        if store and not store.get("ambiguous") and store.get("crm_owner_id"):
            return {"configured": True, "location": f"homestudio:{store['name']}",
                    "owner_id": str(store["crm_owner_id"]),
                    "owner_email": store.get("email") or "", "vertical": "FHC"}
        if store is None and (not pincode or pincode_resolver.coords(pincode)):
            return fhc_fallback_owner()     # placed, and no FHC studio in range
        if (store or {}).get("reason") == "approximate_pincode":
            nearest = store_locator.match_store("fhc", store["options"][0])
    owner = await _resolve_named_owner(
        (classifier._ROUTING_RULES or {}).get("crm_owner_routing_homestudio") or {},
        body_text, subject, sender_email, "homestudio", "FHC")
    if owner.get("location") == "central" and (nearest or {}).get("crm_owner_id"):
        return {"configured": True, "location": f"homestudio:{nearest['name']}",
                "owner_id": str(nearest["crm_owner_id"]),
                "owner_email": nearest.get("email") or "", "vertical": "FHC"}
    return fhc_fallback_owner() if owner.get("location") == "central" else owner


def _dead_owner_fallback(owner: dict) -> dict:
    """Who takes a deal whose owner is dead in Zoho and has no same-named
    successor: the central fallback, Customer Support - Marketing Team, for every
    line (ISS-849: the client wants deactivated showrooms' deals there, not with
    a reporting manager or a line catch-all). The owner's vertical is kept so
    the deal stays on the right line."""
    return {**_fallback_owner(), "vertical": (owner or {}).get("vertical") or ""}


async def _resync_owners() -> bool:
    try:
        await owner_sync.refresh()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[owner-sync] re-sync after an Owner.id rejection failed: {e}")
        return False


# Whole words only: "outdoor furniture" / "indoor use" are not doors (ISS-169).
_DOORS_WORDS_RE = re.compile(
    r"\b(?:doors?|door\s*frames?|veneers?|plywoods?|ply\s*boards?|laminates?)\b", re.I)
# A door that is part of a piece of furniture ("2-door wardrobe", "cupboard with
# glass doors", "sliding door wardrobe") is furniture, not a doors order.
_FURNITURE_DOOR_RE = re.compile(
    r"\b(?:\d+\s*-?\s*doors?\s+(?:wardrobes?|almirahs?|cupboards?|cabinets?|storage|lockers?)"
    r"|(?:wardrobes?|almirahs?|cupboards?|cabinets?|lockers?|showcases?|sideboards?|bookcases?"
    r"|book\s*shelf|shelves|racks?|storage)\s+(?:with\s+)?(?:\w+\s+){0,2}doors?"
    r"|(?:glass|sliding|hinged|swing|shutter)\s+doors?(?=\s+(?:wardrobes?|cabinets?|cupboards?"
    r"|almirahs?|showcases?|storage)))\b", re.I)
_FURNITURE_WORDS_RE = re.compile(
    r"\b(?:furniture|chairs?|desks?|tables?|sofas?|beds?|bench(?:es)?|workstations?"
    r"|cabinets?|wardrobes?|almirahs?|cupboards?|recliners?|mattress(?:es)?|stools?"
    r"|lockers?|seating|sofa\s*cum\s*beds?|dining|shelves|bookcases?)\b", re.I)


def _mentions_doors(body_text: str, subject: str) -> bool:
    """A bulk order that is ABOUT doors / veneer / plywood (e.g. '100 flush
    doors') goes to the doors desks, not the furniture bulk owners.

    ISS-169: a bare substring test sent GLA University's "Bulk Furniture
    Procurement" (convs 8429 / 8888 / 16546: "outdoor furniture") and APMT's
    café tables and chairs (conv 10663: "indoor use") to the doors owner with
    vertical Doors. Now: whole words only, a door that belongs to a piece of
    furniture doesn't count, the subject decides when it names either, and
    otherwise doors must be mentioned at least as often as furniture."""
    def count(rx, text: str) -> int:
        return len(rx.findall(text or ""))

    def doors(text: str) -> int:
        return count(_DOORS_WORDS_RE, _FURNITURE_DOOR_RE.sub(" ", text or ""))

    s_doors, s_furn = doors(subject), count(_FURNITURE_WORDS_RE, subject)
    if s_doors or s_furn:
        return s_doors > 0 and s_doors >= s_furn
    b_doors, b_furn = doors(body_text), count(_FURNITURE_WORDS_RE, body_text)
    return b_doors > 0 and b_doors >= b_furn


async def _classify_owner_region(mapping_keys: list, body_text: str,
                                 subject: str, sender_email: str, label: str):
    """AI-match the enquiry to one of `mapping_keys`; returns the key or None."""
    if not mapping_keys:
        return None
    try:
        region = await classifier.classify_region(
            body_text, sender_email, subject, region_keys=mapping_keys)
        loc = region.get("region")
        return loc if loc and loc != "other" and loc in mapping_keys else None
    except Exception as e:
        print(f"[crm] {label} region classify failed: {e}")
        return None


async def _resolve_named_owner(mapping: dict, body_text: str, subject: str,
                               sender_email: str, label: str,
                               vertical: str = "") -> dict:
    """Resolve to a single-owner mapping (location → owner). No match →
    central fallback (never the parked retail matrix)."""
    loc = await _classify_owner_region(list(mapping.keys()), body_text, subject,
                                       sender_email, label)
    if not loc:
        return _fallback_owner()
    return _owner_dict(f"{label}:{loc}", mapping[loc], vertical)


async def _resolve_doors_owner(body_text: str, subject: str,
                               sender_email: str) -> dict:
    """Doors desks: Bangalore → bangalore@durian.in, everywhere else →
    rohit.kanoujia@durian.in."""
    doors = (classifier._ROUTING_RULES or {}).get("crm_owner_routing_doors") or {}
    try:
        loc = await classifier.classify_doors_location(body_text, sender_email, subject)
        key = "bangalore" if loc.get("location") == "bangalore" else "other"
    except Exception as e:
        print(f"[crm] doors location classify failed: {e}")
        key = "other"
    entry = doors.get(key) or {}
    return _owner_dict(f"doors-{key}", entry, "Doors") if entry.get("owner_id") \
        else _fallback_owner()


SAHARSH_TERRITORY_KEY = "Delhi / NCR (except Noida) / Haryana / J&K / balance states"

# Deterministic keyword override for Saharsh's OWN territory: Delhi-NCR
# (except Noida proper), Haryana, J&K, Chandigarh. The AI classifier tends
# to fuzzy-match NCR-adjacent cities to Noida and Chandigarh to Punjab —
# these force Saharsh regardless. (Balance STATES are NOT keyworded here:
# a state either appears in crm_owner_routing_govt_bulk_states — and its
# cities round-robin over that state's owners — or it doesn't, and the
# classifier's no-match naturally falls to Saharsh.)
SAHARSH_TERRITORY_KEYWORDS = (
    # NCR (except Noida proper — Noida has its own dedicated owner)
    "gurgaon", "gurugram", "faridabad", "ghaziabad",
    "greater noida", "noida extension",
    # Haryana
    "haryana", "hisar", "karnal", "panipat", "rohtak", "sonipat", "ambala",
    # J&K + Ladakh
    "jammu", "kashmir", "srinagar", "leh", "ladakh",
    # Chandigarh (UT, no explicit owner → Saharsh per client)
    "chandigarh", "panchkula",
)


def _mentions_saharsh_territory(body_text: str, subject: str) -> bool:
    """True when the enquiry clearly mentions a place in Saharsh's own
    territory (NCR-except-Noida / Haryana / J&K / Chandigarh). Used to
    OVERRIDE the AI classifier when it would fuzzy-match the wrong bucket
    (Gurgaon → Noida, Chandigarh → Punjab)."""
    t = f" {(subject or '')} {(body_text or '')} ".lower()
    return any(f" {kw} " in t or f" {kw}." in t or f" {kw}," in t
               for kw in SAHARSH_TERRITORY_KEYWORDS)


# Common-name aliases for the single-city govt/bulk keys, used for the
# deterministic "is this city literally named?" check.
_GOVT_BULK_CITY_ALIASES = {
    "Bhopal":       ("bhopal",),
    "Indore":       ("indore",),
    "Ahmedabad":    ("ahmedabad", "amdavad"),
    "Chennai":      ("chennai", "madras"),
    "Coimbatore":   ("coimbatore", "kovai"),
    "Kolkata":      ("kolkata", "calcutta"),
    "Mumbai":       ("mumbai", "bombay"),
    "Pune":         ("pune", "poona"),
    "Bhubaneshwar": ("bhubaneshwar", "bhubaneswar"),
    "Patna":        ("patna",),
    "Ranchi":       ("ranchi",),
    "Guwahati":     ("guwahati", "gauhati"),
    "Hyderabad":    ("hyderabad",),
    "Noida":        ("noida",),
}


def _key_literally_mentioned(key: str, body_text: str, subject: str) -> bool:
    """True when a single-city govt/bulk key is literally named in the
    enquiry. Enforces: a listed city's owner gets deals for THAT city."""
    t = f" {(subject or '')} {(body_text or '')} ".lower()
    for a in _GOVT_BULK_CITY_ALIASES.get(key, (key.lower(),)):
        if f" {a} " in t or f" {a}." in t or f" {a}," in t or f" {a}'" in t:
            return True
    return False


def _state_owner_pool(state: str) -> tuple[str, list]:
    """All owners covering `state`, flattened across its mapped govt/bulk
    keys in listed order. Returns (pool_key, owners) — e.g. Madhya Pradesh →
    Bhopal's two owners + Indore's one, round-robined as one pool."""
    R = classifier._ROUTING_RULES or {}
    gb = R.get("crm_owner_routing_govt_bulk") or {}
    state_map = R.get("crm_owner_routing_govt_bulk_states") or {}
    owners = []
    for key in state_map.get(state) or []:
        owners.extend(gb.get(key) or [])
    return f"govt_bulk_state:{state}", owners


async def _resolve_govt_bulk_owner(body_text: str, subject: str,
                                   sender_email: str) -> dict:
    """Govt/bulk furniture routing, per the client's rules:

    1. Saharsh's own territory (NCR-except-Noida / Haryana / J&K /
       Chandigarh) → Saharsh. Deterministic keyword override, so Gurgaon
       never fuzzy-matches to Noida nor Chandigarh to Punjab.
    2. A listed city, literally named in the enquiry → that city's owner(s),
       round-robin within the city (Mumbai ×3, Bhopal ×2, Kolkata ×2).
    3. An UNLISTED city in a COVERED state → round-robin across ALL that
       state's owners (Jabalpur → Bhopal's two + Indore's one; Vellore →
       Chennai + Coimbatore; Nagpur → Mumbai's three + Pune). "Why would
       Saharsh handle it if there's an owner close to that city?" — client.
    4. A state with NO owner (Kerala, Goa, HP, NE...) or no location at
       all → Saharsh (balance / catch-all)."""
    R = classifier._ROUTING_RULES or {}
    gb = R.get("crm_owner_routing_govt_bulk") or {}
    state_map = R.get("crm_owner_routing_govt_bulk_states") or {}

    # 1. Saharsh's own territory — deterministic.
    if _mentions_saharsh_territory(body_text, subject):
        key, owners = SAHARSH_TERRITORY_KEY, gb.get(SAHARSH_TERRITORY_KEY) or []
    else:
        # 2. Listed city literally named — deterministic, no AI needed.
        key = next((k for k in gb
                    if k != SAHARSH_TERRITORY_KEY
                    and _key_literally_mentioned(k, body_text, subject)), None)
        if key:
            owners = gb.get(key) or []
        else:
            # 3. AI maps the enquiry to a covered STATE (or the multi-state
            #    'Uttrakhand and Punjab' / 'Rajasthan' keys, which the state
            #    map also routes through).
            state = await _classify_owner_region(
                list(state_map.keys()), body_text, subject, sender_email,
                "govt-bulk-state")
            if state:
                key, owners = _state_owner_pool(state)
            else:
                # 4. Balance states / unknown → Saharsh.
                key, owners = SAHARSH_TERRITORY_KEY, gb.get(SAHARSH_TERRITORY_KEY) or []

    if not owners:
        owners = gb.get(SAHARSH_TERRITORY_KEY) or []
        key = SAHARSH_TERRITORY_KEY
    if not owners:
        return _fallback_owner()
    idx = crm_state.next_index(key, len(owners))
    return _owner_dict(f"{key}#{idx}", owners[idx], "Furniture")


async def _resolve_bulk_sector(cat_v2: dict, body_text: str, subject: str,
                               sender_email: str, sector_override: str):
    """government | private | None(unclear). Precedence: agent override →
    confident stored classification → fresh classify_bulk_sector."""
    sector = (sector_override or "").lower()
    if sector in ("government", "private"):
        return sector
    if float(cat_v2.get("sector_confidence") or 0) >= config.BULK_SECTOR_AUTO_CONFIDENCE:
        s = (cat_v2.get("sector") or "").lower()
        if s in ("government", "private"):
            return s
    try:
        s = await classifier.classify_bulk_sector(body_text, sender_email, subject)
        if float(s.get("confidence") or 0) >= config.BULK_SECTOR_AUTO_CONFIDENCE:
            return (s.get("sector") or "").lower() or None
    except Exception as e:
        print(f"[crm] deal sector classify failed: {e}")
    return None


async def _resolve_deal_owner(custom: dict, body_text: str, subject: str,
                              sender_email: str,
                              sector_override: str = "") -> dict:
    """Owner resolution for DEALS — Phase-1 matrix, routed by ENQUIRY TYPE
    first, then location (the retail location matrix is PARKED):

      Franchise          → franchise desk
      FHC / Home Studio  → home-studio owner (by location)
      Doors (incl. bulk) → doors desks (Bangalore vs rest)
      Bulk furniture     → govt (city/region, round-robin) vs private (4 cities)
      Anything else      → central hello@ fallback (never a retail owner)
    """
    R = classifier._ROUTING_RULES or {}
    cat_v2 = custom.get("email_category_v2") or {}
    category = (cat_v2.get("category") or custom.get("phase2_category") or "")

    # Retail: the retail gate captured the showroom the customer chose → tag its
    # CRM owner on the deal (un-parks the retail matrix for product enquiries).
    # Never for a doors / FHC deal: a conversation can hold one deal per product
    # line, and a furniture showroom picked earlier must not own those.
    retail_owner = custom.get("retail_deal_owner") or {}
    if retail_owner.get("owner_id") and category != "doors_veneer_plywood" \
            and category not in config.ZOHO_CRM_HOME_STUDIO_CATEGORIES:
        return {"configured": True, "location": retail_owner.get("location") or None,
                "owner_id": str(retail_owner["owner_id"]),
                "owner_email": retail_owner.get("crm_email") or "",
                "vertical": "Furniture"}

    # Franchise/dealership → single dedicated desk.
    franchise = R.get("crm_owner_routing_franchise") or {}
    if category == "franchise_dealership" and franchise.get("owner_id"):
        return _owner_dict("franchise", franchise, "Furniture")

    # FHC / Home Studio → nearest FHC studio, else the FHC fallback owner.
    if category in config.ZOHO_CRM_HOME_STUDIO_CATEGORIES:
        return await _resolve_fhc_owner(custom, body_text, subject, sender_email)

    # Doors — a retail doors enquiry OR a bulk order that's about doors → the
    # doors desks (never the furniture bulk owners).
    if category == "doors_veneer_plywood" or \
       (category == "project_bulk_order" and _mentions_doors(body_text, subject)):
        return await _resolve_doors_owner(body_text, subject, sender_email)

    # Bulk / project furniture → govt vs private.
    if category == "project_bulk_order":
        sector = await _resolve_bulk_sector(cat_v2, body_text, subject,
                                            sender_email, sector_override)
        if sector is None:
            return {"configured": True, "location": None, "sector_unclear": True,
                    "reason": "buyer type unclear — agent must pick "
                              "government or private"}
        if sector == "government":
            return await _resolve_govt_bulk_owner(body_text, subject, sender_email)
        # Private: try the 4 dedicated private-project cities first
        # (Bangalore / Delhi / Hyderabad / Pune). If the enquiry is NOT in one
        # of those, fall through to the govt/bulk city/state list — the client
        # wants private bulk orders to reach the nearest bulk-owner too, not
        # land on hello@ central. Retail matrix stays parked either way.
        private = R.get("crm_owner_routing_private") or {}
        loc = await _classify_owner_region(list(private.keys()), body_text,
                                           subject, sender_email, "private")
        if loc:
            return _owner_dict(f"private:{loc}", private[loc], "Furniture")
        return await _resolve_govt_bulk_owner(body_text, subject, sender_email)

    # Product / general / existing-order enquiry (and anything else) → central
    # hello@ inbox. The retail location matrix is parked for Phase 2.
    return _fallback_owner()


def _deal_transcript(messages: list, max_msgs: int = 12,
                     max_chars: int = 5000) -> str:
    """Human-readable transcript of the public conversation for the Deal
    description — Customer/Agent prefixed, newest-complete, capped so a long
    thread can't blow past Zoho's field limits."""
    lines = []
    for m in messages:
        if m.get("private"):
            continue
        mtype = m.get("message_type")
        if mtype in (0, "incoming"):
            who = "Customer"
        elif mtype in (1, "outgoing"):
            who = "Agent"
        else:
            continue
        content = (m.get("content") or "").strip()
        if not content:
            continue
        lines.append(f"{who}: {content[:600]}")
    text = "\n\n".join(lines[-max_msgs:])
    return text[:max_chars]


async def _deal_description(conv_id: int, conv: dict, messages: list,
                            name: str, email: str, subject: str,
                            category_display: str, owner: dict,
                            layout_name: str = "Standard") -> str:
    """Everything a salesperson needs, in the Deal's Description: who the
    customer is (incl. phone when Chatwoot has it), what they asked for
    (AI summary + transcript), how it was qualified (category/sector/
    location), and a link back to the full Chatwoot conversation."""
    sender = (conv.get("meta") or {}).get("sender") or {}
    custom = conv.get("custom_attributes") or {}
    phone  = sender.get("phone_number") or ""
    sector = "government" if owner.get("location") == "govt" else "private"
    link   = (f"{config.CHATWOOT_PUBLIC_URL.rstrip('/')}"
              f"/app/accounts/{config.CHATWOOT_ACCOUNT_ID}/conversations/{conv_id}")
    parts = [
        f"Category:  {category_display}",
        f"Sector:    {sector}",
        f"Location:  {owner.get('location') or 'n/a'}",
        f"Vertical:  {owner.get('vertical') or 'Furniture'}",
        f"Layout:    {layout_name}",
        f"Store:     {owner.get('owner_email') or 'n/a'}",
        f"From:      {name or email} <{email}>" + (f" · {phone}" if phone else ""),
        f"Subject:   {subject or '(no subject)'}",
        f"Chatwoot:  {link}",
    ]
    if custom.get("fhc_blueprint"):
        parts.insert(5, f"Blueprint: {str(custom['fhc_blueprint']).title()}")
    # The campaign this lead came from: a Meta click-to-WhatsApp ad (captured on
    # the first message) or a reply to one of our own WhatsApp campaigns (stamped
    # on the conversation).
    ad = custom.get("campaign_ad") or {}
    reply_campaign = (conv.get("additional_attributes") or {}).get("reply_campaign") or {}
    if ad:
        headline = " — ".join(b for b in (ad.get("headline"), ad.get("body")) if b)
        parts.insert(1, "Campaign:  " + (headline or "WhatsApp ad")
                     + (f" (page {ad['source_url']})" if ad.get("source_url") else "")
                     + (f" [ad {ad['source_id']}]" if ad.get("source_id") else ""))
    elif reply_campaign.get("title") or reply_campaign.get("message"):
        parts.insert(1, "Campaign:  " + (reply_campaign.get("title") or "WhatsApp campaign")
                     + (f" — {reply_campaign['message'][:120]}" if reply_campaign.get("message") else ""))
    # AI summary — same summarizer the Desk tickets use. Best-effort.
    try:
        summary = await summarizer.summarize_conversation(messages) if messages else {}
    except Exception:
        summary = {}
    if summary.get("summary") or summary.get("customer_goal"):
        parts.append("")
        parts.append("--- Summary ---")
        if summary.get("summary"):
            parts.append(f"What happened: {summary['summary']}")
        if summary.get("customer_goal"):
            parts.append(f"Customer wants: {summary['customer_goal']}")
        if summary.get("next_step"):
            parts.append(f"Suggested next step: {summary['next_step']}")
    transcript = _deal_transcript(messages)
    if transcript:
        parts.append("")
        parts.append("--- Conversation ---")
        parts.append(transcript)
    return "\n".join(parts)


@app.post("/chatwoot/crm/contact-deals")
async def chatwoot_crm_contact_deals(request: Request):
    """Existing CRM deals for THIS conversation's contact — READ-ONLY, creates
    nothing. Lets the CRM panel surface prior deals even when the customer never
    entered the deal flow (so the agent immediately sees 'this person already has
    a deal in CRM')."""
    if not config.ZOHO_CRM_ENABLED:
        return {"deals": []}
    body = await request.json()
    conv_id = body.get("conversation_id")
    if not conv_id:
        raise HTTPException(400, "missing conversation_id")
    try:
        conv = await chatwoot.get_conversation(int(conv_id))
    except Exception as e:
        raise HTTPException(500, f"could not read conversation: {e}")
    custom = conv.get("custom_attributes") or {}

    # Contact id: prefer one already linked on this conversation; else find the
    # CRM contact by email → phone (find-only — never creates).
    contact_id = str(custom.get("crm_contact_id") or "")
    if not contact_id:
        _name, email = _conv_sender(conv)
        phone = (str(custom.get("retail_customer_phone") or "")
                 or str((custom.get("deal_customer_details") or {}).get("phone") or "")
                 or str(((conv.get("meta") or {}).get("sender") or {}).get("phone_number") or ""))
        found = None
        if email and "@noreply.local" not in email:
            found = await zoho_crm.search_contact_by_email(email)
        if not found and phone:
            found = await zoho_crm.search_contact_by_phone(phone)
        contact_id = str((found or {}).get("id") or "")
    if not contact_id:
        return {"deals": []}

    try:
        deals = await zoho_crm.get_contact_deals(contact_id)
    except Exception as e:
        print(f"[crm] contact-deals lookup failed for conv {conv_id}: {e}")
        return {"deals": []}
    return {"contact_id": contact_id, "deals": [{
        "id":    str(d.get("id") or ""),
        "name":  d.get("Deal_Name") or "(unnamed deal)",
        "stage": d.get("Stage") or "",
        "url":   zoho_crm.deal_url(str(d.get("id") or "")),
    } for d in deals]}


@app.post("/chatwoot/crm/create-deal")
async def chatwoot_crm_create_deal(request: Request):
    """Create a CRM Deal linked to the CRM Contact for this conversation.
    Idempotent via crm_deal_id. Body: {conversation_id, agent_name?, sector?}
    — `sector` is the agent's government/private choice when classification
    was ambiguous (the endpoint returns 409 to request it)."""
    body = await request.json()
    conv_id = body.get("conversation_id")
    if not conv_id:
        raise HTTPException(400, "missing conversation_id")
    return await _create_crm_deal(
        conv_id, agent_name=body.get("agent_name") or "an agent",
        sector=(body.get("sector") or ""), phone=str(body.get("phone") or ""),
        send_store_line=True)


@app.post("/chatwoot/forward-recipients")
async def chatwoot_forward_recipients(request: Request):
    """Preset internal addresses the agent can pick in the Forward dialog.
    The agent can also type any address (handled client-side)."""
    return {"recipients": config.FORWARD_PRESET_RECIPIENTS}


@app.post("/chatwoot/forward-email")
async def chatwoot_forward_email(request: Request):
    """Manual Forward: email the conversation's COMPLETE trail to the chosen
    recipient(s). Reuses the same full-trail builder as the auto-forward and
    logs it as an outgoing message on the same conversation (audit + reports).
    Body: {conversation_id, to_emails, cc_emails?, note?, agent_name?}."""
    body = await request.json()
    conv_id = body.get("conversation_id")
    to_emails = (body.get("to_emails") or "").strip()
    if not conv_id:
        raise HTTPException(400, "missing conversation_id")
    if not to_emails:
        raise HTTPException(400, "missing to_emails")
    cc_emails = (body.get("cc_emails") or "").strip()
    note = (body.get("note") or "").strip()
    agent_name = body.get("agent_name") or "an agent"

    try:
        conv = await chatwoot.get_conversation(int(conv_id))
        messages = await chatwoot.get_conversation_messages(int(conv_id))
    except Exception as e:
        raise HTTPException(500, f"could not read conversation: {e}")

    name, email = _conv_sender(conv)
    subject, _ = _conv_first_incoming_body(messages)
    trail = _email_thread(messages, name, email)
    if not trail:
        raise HTTPException(422, "nothing to forward — no email content in this conversation")

    lines = []
    if note:
        lines += [note, ""]
    lines += [
        f"From: {name or '(unknown)'} <{email}>",
        f"Subject: {subject or '(no subject)'}",
        "",
        "----------------------------------------",
        "",
        trail,
        "",
        "----------------------------------------",
        "Regards,",
        "Team Durian",
    ]
    forward_body = "\n".join(lines)

    try:
        await chatwoot.send_outgoing_message(
            int(conv_id), forward_body,
            to_emails=to_emails, cc_emails=(cc_emails or None),
            email_html=_forward_html(forward_body, trail, messages, name, email) or None)
    except Exception as e:
        raise HTTPException(502, f"forward send failed: {e}")

    try:
        await chatwoot.post_private_note(
            int(conv_id),
            f"📨 Email forwarded by {agent_name} to {to_emails}"
            + (f" (cc {cc_emails})" if cc_emails else "")
            + " — full trail included.")
    except Exception:
        pass
    await _end_complaint_wait(int(conv_id), "forwarded by the team")

    return {"ok": True, "to": to_emails, "cc": cc_emails}


def _channel_label(conv) -> str:
    """A clean channel name for the CRM deal title ("WhatsApp", "Instagram", …)
    so deals are bifurcated by channel right in the name. Falls back to "ORM"."""
    raw = str(((conv or {}).get("meta") or {}).get("channel") or "").lower()
    for key, label in (("whatsapp", "WhatsApp"), ("instagram", "Instagram"),
                       ("facebook", "Facebook"), ("email", "Email"),
                       ("widget", "Web Chat"), ("web", "Web Chat")):
        if key in raw:
            return label
    return "ORM"


def _deal_title(conv, name: str, email: str, phone: str = "") -> str:
    """The CRM deal title: just the customer, like the client's other
    integrations' deals. The channel goes into Integration Source instead
    ("DurianORM - WhatsApp") — see _channel_integration_source."""
    return (name or email or phone or "ORM enquiry")[:255]


def _enquiry_source_for(conv) -> str:
    """The client's Enquiry Source option matching the conversation's channel
    (config.ZOHO_CRM_SOURCE_MAP), e.g. WhatsApp -> 'Whats App Or SMS'. Falls back
    to the map's 'default' for anything unrecognised."""
    raw = str(((conv or {}).get("meta") or {}).get("channel") or "").lower()
    for key in ("email", "whatsapp", "instagram", "facebook"):
        if key in raw:
            return config.ZOHO_CRM_SOURCE_MAP.get(key, "")
    return config.ZOHO_CRM_SOURCE_MAP.get("default", "")


async def _create_deal_keeping_campaign_optional(create, extra_fields: dict,
                                                has_campaign_marker: bool, conv_id):
    """Create the deal; the optional fields we add — the Integration Source
    marker (campaign or web chat) and the store's Sales Person — must never cost
    it. If Zoho rejects one of them, create the deal again without it (logged)."""
    optional = [f for f in ((config.ZOHO_CRM_INTEGRATION_SOURCE_FIELD
                             if has_campaign_marker else ""),
                            config.ZOHO_CRM_SALES_PERSON_FIELD)
                if f and f in extra_fields]
    try:
        return await create(extra_fields)
    except Exception as e:
        rejected = [f for f in optional if f in str(e)]
        if not rejected:
            raise HTTPException(500, f"CRM create_deal failed: {e}")
        print(f"[crm] optional field(s) {rejected} rejected for conv {conv_id} "
              f"({e}) — creating the deal without them")
        for f in rejected:
            extra_fields.pop(f, None)
        try:
            return await create(extra_fields)
        except Exception as e2:
            raise HTTPException(500, f"CRM create_deal failed: {e2}")


_SALES_PERSONS_PATH = Path(__file__).parent / "store_sales_persons.yaml"


def _store_sales_person(location: str) -> dict:
    """{id, name} of the Sales Person for this store (store_sales_persons.yaml),
    {} when none is set. The store matches when its location ends with the key
    ("Furniture - Agra - Sikandra" → 'Agra - Sikandra')."""
    def norm(x):
        return re.sub(r"[^a-z0-9]+", " ", str(x or "").lower()).strip()
    loc = norm(location)
    if not loc:
        return {}
    try:
        table = yaml.safe_load(_SALES_PERSONS_PATH.read_text()) or {}
    except Exception as e:
        print(f"[crm] store_sales_persons.yaml unreadable: {e}")
        return {}
    for key, person in table.items():
        k = norm(key)
        if k and (loc == k or loc.endswith(" " + k)) and (person or {}).get("id"):
            return {"id": str(person["id"]), "name": str(person.get("name") or "")}
    return {}


def _whatsapp_campaign(conv) -> dict:
    """{medium, name, content} when the conversation is a WhatsApp campaign lead —
    a Meta click-to-WhatsApp ad (tagged lead_source on its first message) or a
    reply to one of our own WhatsApp campaigns — else {}."""
    conv = conv or {}
    custom = conv.get("custom_attributes") or {}
    if custom.get("lead_source") == "whatsapp_campaign":
        ad = custom.get("campaign_ad") or {}
        return {"medium": "click-to-whatsapp ad", "name": str(ad.get("headline") or ""),
                "content": str(ad.get("body") or "")}
    reply = (conv.get("additional_attributes") or {}).get("reply_campaign") or {}
    if reply.get("title") or reply.get("message"):
        return {"medium": "whatsapp campaign", "name": str(reply.get("title") or ""),
                "content": str(reply.get("message") or "")}
    return {}


def _blueprint_mode(custom: dict, layout_name: str) -> str:
    """The Home Studio Blueprint a new deal is CREATED in: "offline" only when a
    studio visit set it; every other Home Studio deal the ORM creates came in
    through a digital channel, so "digital". (Deals from the agent / Create
    Deal button carried no mode and landed in Offline — D-551238, D-548808.)
    "" for other layouts."""
    mode = str((custom or {}).get("fhc_blueprint") or "").lower()
    if not mode and layout_name and layout_name == config.ZOHO_CRM_HOME_STUDIO_LAYOUT:
        return "digital"
    return mode


def _deal_business_verticals(custom: dict, deal_category: str, layout_name: str,
                             owner: dict) -> list:
    """The Business Verticals a Standard-layout deal is CREATED with, so it
    enters the client's B2C Stages Blueprint (empty → no Blueprint at all).
    Home Studio deals have their own Blueprints and are left alone."""
    if layout_name != "Standard":
        return []
    if deal_category == "franchise_dealership":
        return ["Dealership / Franchise"]
    if (deal_category == "doors_veneer_plywood"
            or (custom or {}).get("enquiry_line") == "doors"
            or (owner or {}).get("vertical") == "Doors"):
        return ["Doors"]
    return ["Furniture"]


def _campaign_integration_source(conv, blueprint_mode: str = "") -> str:
    """The Integration Source a campaign lead's deal is CREATED with ("" = none).
    A confirmed studio visit (Offline Home Studio Blueprint) must keep it empty."""
    if (_whatsapp_campaign(conv) and blueprint_mode != "offline"
            and config.ZOHO_CRM_INTEGRATION_SOURCE_FIELD):
        return config.ZOHO_CRM_CAMPAIGN_INTEGRATION_SOURCE
    return ""


def _channel_integration_source(conv, blueprint_mode: str = "") -> str:
    """The Integration Source a deal is CREATED with for its channel ("" = none):
    "DurianORM - WhatsApp", "DurianORM - Web Chat" … (an unknown channel gives
    plain "DurianORM"). A confirmed studio visit (Offline Home Studio Blueprint)
    must keep the field empty."""
    template = config.ZOHO_CRM_CHANNEL_INTEGRATION_SOURCE
    if blueprint_mode == "offline" or not config.ZOHO_CRM_INTEGRATION_SOURCE_FIELD or not template:
        return ""
    label = _channel_label(conv)
    if label == "ORM":
        return "DurianORM"
    return template.replace("{channel}", label)[:255]


def _deal_integration_source(conv, blueprint_mode: str = "") -> str:
    """The Integration Source written AT CREATE, overriding the env default /
    Blueprint value: a WhatsApp campaign lead's campaign marker, else the
    channel marker, else "" (offline studio visit: leave it empty)."""
    return (_campaign_integration_source(conv, blueprint_mode)
            or _channel_integration_source(conv, blueprint_mode))


def _deal_city(custom: dict, captured: dict) -> str:
    """The customer's city for the Deal's City field: what the customer told us
    (deal-details capture), else the city of the store we routed them to (the
    store locator picks it from their city/pincode), else the city from a
    WhatsApp campaign prefill. "" when none is known."""
    custom = custom or {}
    for value in ((captured or {}).get("city"),
                  (custom.get("retail_deal_owner") or {}).get("city"),
                  custom.get("campaign_city")):
        if str(value or "").strip():
            return str(value).strip()[:120]
    return ""


def _campaign_deal_fields(campaign: dict) -> dict:
    """The campaign columns, the way the client's ad-form integrations fill them
    (Campaign_Source1 = fb / ig there, so "whatsapp" here)."""
    if not campaign:
        return {}
    values = {config.ZOHO_CRM_CAMPAIGN_SOURCE_FIELD: "whatsapp",
              config.ZOHO_CRM_CAMPAIGN_MEDIUM_FIELD: campaign.get("medium"),
              config.ZOHO_CRM_CAMPAIGN_NAME_FIELD: campaign.get("name"),
              config.ZOHO_CRM_CAMPAIGN_CONTENT_FIELD: campaign.get("content")}
    # One line each, like the ad-form values beside them: WhatsApp text carries
    # line breaks that a single-line CRM field may refuse.
    clean = {f: re.sub(r"\s+", " ", str(v or "")).strip() for f, v in values.items()}
    return {f: v[:255] for f, v in clean.items() if f and v}


async def _create_crm_deal(conv_id, *, agent_name="an agent", sector="",
                           phone="", owner_id_override="",
                           owner_label="", send_store_line=False,
                           allow_duplicate=False, resolve=True):
    """Core Create-Deal logic, shared by the manual button endpoint and the
    email-channel auto-create. Raises HTTPException for the cases that need a
    human decision (409 buyer-type unclear, 422 unresolvable location) — the
    auto path catches these and defers to the manual button; the endpoint
    surfaces them to the panel. An existing deal for the contact is NOT a
    blocker: it is surfaced as a note and the new deal is still created.

    By default a conversation that already has a `crm_deal_id` returns that deal
    (idempotency — blocks webhook retries / re-clicks from duplicating). Pass
    `allow_duplicate=True` for a deliberate NEW enquiry in the same conversation
    (e.g. a second completed FHC flow to a different studio): a fresh deal is
    created and `crm_deal_id` is updated to it."""
    if not config.ZOHO_CRM_ENABLED:
        raise HTTPException(503, "CRM not configured")
    try:
        conv     = await chatwoot.get_conversation(int(conv_id))
        messages = await chatwoot.get_conversation_messages(int(conv_id))
    except Exception as e:
        raise HTTPException(500, f"could not read conversation: {e}")

    custom = conv.get("custom_attributes") or {}
    # Idempotent only if the stored deal STILL exists in Zoho and is still open —
    # a deal deleted in CRM, or Closed Won / Lost (conv 6205: a returning
    # customer's new enquiry got their old Closed Lost deal back), must not block
    # a fresh one. deal_exists is fail-safe (treats transient errors as
    # "exists"), so this never duplicates on a check hiccup.
    if (custom.get("crm_deal_id") and not allow_duplicate
            and await zoho_crm.deal_exists(str(custom["crm_deal_id"]))
            and await zoho_crm.get_deal_stage(str(custom["crm_deal_id"]))
            not in config.ZOHO_CRM_DEAL_CLOSED_STAGES):
        return {"deal_id": custom["crm_deal_id"], "created": False,
                "url": zoho_crm.deal_url(str(custom["crm_deal_id"]))}

    name, email = _conv_sender(conv)
    name = str(custom.get("enquiry_customer_name") or name)   # given / confirmed in chat
    subject, body_text = _conv_first_incoming_body(messages)
    category_display = (custom.get("email_category_v2") or {}).get("display_name") \
                       or (custom.get("email_category_v2") or {}).get("category") \
                       or "ORM Deal"

    # Deal-details gate: for bulk order / FHC / door the client requires the
    # customer's phone + city (gathered by the auto-ask flow) before any deal is
    # created. Block until both are captured — the bridge keeps requesting them.
    _gate_cat = (custom.get("email_category_v2") or {}).get("category") \
                or custom.get("phase2_category") or ""
    _captured = custom.get("deal_customer_details") or {}
    if (config.DEAL_DETAILS_GATE_ENABLED and _gate_cat in _DEAL_DETAILS_CATEGORIES
            and not (_captured.get("phone") and _captured.get("city"))):
        # The gate may never have captured phone + city on this conversation —
        # e.g. a bulk order with an uncertain region posts the "route manually"
        # card and returns BEFORE the deal-details gate runs. Rather than block a
        # deal the customer already qualified, extract phone + city from the
        # thread now; only 422 if they genuinely aren't there.
        recover_text = "\n".join(
            [subject, body_text] + [(m.get("content") or "") for m in messages
                                    if m.get("message_type") in (0, "incoming")])
        r_phones = _extract_phones(recover_text)
        r_city = ""
        if r_phones:
            try:
                r_city = (await _deal_details_gate_llm(name, recover_text, True)).get("city") or ""
            except Exception as e:
                print(f"[crm] deal-details recover city failed for conv {conv_id}: {e}")
            r_city = r_city or store_locator.find_city(recover_text)
        if r_phones and r_city:
            _captured = {"phone": r_phones[0], "city": r_city,
                         "captured_at": _now_iso(), "recovered": True}
            try:
                await chatwoot.merge_custom_attributes(
                    int(conv_id), {"deal_customer_details": _captured})
            except Exception as e:
                print(f"[crm] deal-details recover merge failed for conv {conv_id}: {e}")
            print(f"[crm] conv {conv_id}: recovered phone + city ({r_city}) at Create Deal")
        else:
            raise HTTPException(422, {
                "code": "deal_details_missing",
                "message": "Customer phone + city are required before creating this "
                           "deal. The bridge is auto-requesting them — the deal can "
                           "be created once the customer replies with both."})
    # Feed the confirmed city into owner routing so it beats an AI guess.
    if _captured.get("city"):
        body_text = f"City: {_captured['city']}. {body_text}"

    # Deal-qualification flow: Govt buyer → govt owner; otherwise
    # location-wise owner. Ambiguous buyer type → 409 so the panel asks the
    # agent to pick Government/Private. Unresolvable location → 422, do NOT
    # tag CRM (client rule).
    sector_override = (sector or "").lower()
    if owner_id_override:
        # Explicit owner — skip location routing entirely. Used for FHC leads
        # that fall OUTSIDE the studio network (routed to Customer Support), so
        # the "unresolvable location → 422" guard doesn't drop the lead.
        _lbl = owner_label or "Customer Support"
        owner = {"owner_id": owner_id_override, "vertical": "",
                 "display": _lbl, "location": _lbl}
    else:
        owner = await _resolve_deal_owner(custom, body_text, subject, email,
                                          sector_override=sector_override)
        if owner.get("sector_unclear"):
            raise HTTPException(409, owner.get("reason") or "buyer type unclear")
        if owner.get("configured") and owner.get("location") is None:
            raise HTTPException(
                422, owner.get("reason")
                or "location could not be determined — not tagging to CRM")
    # A routing/store owner whose Zoho user was deactivated or deleted fails the
    # whole deal (INVALID_DATA on Owner.id, conv 11191) — swap it for a live one.
    owner, owner_note = owner_sync.live_owner(owner, _dead_owner_fallback(owner))
    owner_id = owner.get("owner_id", "")

    # Contact matching: prefer an agent-supplied phone, else the phone the
    # deal-details gate captured from the customer — so we reuse an existing CRM
    # contact by number without the agent typing it.
    phone_override  = str(phone or "").strip() or str(_captured.get("phone") or "")

    # Remember the agent's sector decision so re-runs / other flows see it.
    if sector_override in ("government", "private"):
        try:
            cat_v2 = custom.get("email_category_v2") or {}
            await chatwoot.merge_custom_attributes(int(conv_id), {
                "email_category_v2": {
                    **cat_v2,
                    "sector": sector_override,
                    "sector_reason": "Chosen by agent at deal creation.",
                }})
        except Exception as e:
            print(f"[crm] merge agent sector failed for conv {conv_id}: {e}")

    if config.ZOHO_CRM_DRY_RUN:
        return {"deal_id": "", "created": False, "dry_run": True,
                "message": f"[dry-run] would create Deal for {email} "
                           f"(owner {owner.get('owner_email') or 'default'})"}

    # Deal needs a linked Contact. If none yet, create/find one first (owned by
    # the same location owner). Matches an existing contact by email → phone.
    try:
        contact_id, contact_created = await _ensure_crm_contact(
            int(conv_id), conv, owner_id=owner_id, phone=phone_override)
    except HTTPException:
        raise
    except Exception as e:
        # Zoho rejects the owner although the last sync saw it live (deactivated
        # since): re-sync once and retry with whoever replaces it.
        if "Owner.id" not in str(e) or not await _resync_owners():
            raise HTTPException(500, f"CRM Contact resolve failed: {e}")
        owner, owner_note = owner_sync.live_owner(owner, _dead_owner_fallback(owner))
        if owner.get("owner_id", "") == owner_id:
            raise HTTPException(500, f"CRM Contact resolve failed: {e}")
        owner_id = owner.get("owner_id", "")
        try:
            contact_id, contact_created = await _ensure_crm_contact(
                int(conv_id), conv, owner_id=owner_id, phone=phone_override)
        except HTTPException:
            raise
        except Exception as e2:
            raise HTTPException(500, f"CRM Contact resolve failed: {e2}")

    # Existing-deal info: when we matched an EXISTING contact (not one we just
    # created) that already has deals, surface them as a note for the team — but
    # still create the new deal automatically (client: no agent confirmation, no
    # "create anyway" step). Best-effort: a note failure must not block creation.
    if contact_id and not contact_created:
        try:
            existing_deals = await zoho_crm.get_contact_deals(contact_id)
            if existing_deals:
                lines = [
                    f"• {d.get('Deal_Name') or '(unnamed deal)'}"
                    + (f" — {d['Stage']}" if d.get('Stage') else '')
                    + (f" (created {d['Created_Time'][:10]})" if d.get('Created_Time') else '')
                    + f"\n  {zoho_crm.deal_url(str(d.get('id') or ''))}"
                    for d in existing_deals[:5]
                ]
                if len(existing_deals) > 5:
                    lines.append(f"…and {len(existing_deals) - 5} more.")
                await chatwoot.post_private_note(
                    int(conv_id),
                    f"ℹ️ This customer already has {len(existing_deals)} existing "
                    f"CRM deal(s) — creating a new deal anyway:\n" + "\n".join(lines))
        except Exception as e:
            print(f"[crm] existing-deals note failed for conv {conv_id}: {e}")

    # Record layout — the flow's product sub-type split: full home
    # customization deals go on the "Home Studio" layout (designers),
    # everything else on "Standard" (sales). Home Studio is applied only when
    # ZOHO_CRM_HOME_STUDIO_LAYOUT is set — the client's Home Studio layout has
    # no pipeline configured yet, and a deal created on it would fail stage
    # validation.
    deal_category = (custom.get("email_category_v2") or {}).get("category") \
                    or custom.get("phase2_category") or ""
    layout_name = "Standard"
    deal_stage  = ""  # empty → create_deal uses ZOHO_CRM_DEAL_DEFAULT_STAGE
    if (deal_category in config.ZOHO_CRM_HOME_STUDIO_CATEGORIES
            and config.ZOHO_CRM_HOME_STUDIO_LAYOUT):
        layout_name = config.ZOHO_CRM_HOME_STUDIO_LAYOUT
        deal_stage  = config.ZOHO_CRM_HOME_STUDIO_STAGE

    # The client's Standard Deals layout has several MANDATORY fields the
    # bridge must fill (creation fails with MANDATORY_NOT_FOUND otherwise).
    # is_project drives the flow's "Scale?" split: bulk orders + government
    # buyers are Projects, everything else is Retail.
    is_project = (owner.get("location") == "govt"
                  or deal_category == "project_bulk_order")
    extra_fields = dict(config.ZOHO_CRM_DEAL_EXTRA_FIELDS)  # static env defaults
    # FHC digital/offline Blueprint routing. Zoho selects a Blueprint from the
    # Deal's field values, so the shared FHC state machine records the intended
    # mode and this one CRM boundary writes the configured selector field.
    # No studio visit => digital; a confirmed physical visit => offline.
    blueprint_mode = _blueprint_mode(custom, layout_name)
    if (config.ZOHO_CRM_BLUEPRINT_SELECTOR_FIELD
            and blueprint_mode in ("digital", "offline")):
        blueprint_value = (
            config.ZOHO_CRM_BLUEPRINT_DIGITAL_VALUE
            if blueprint_mode == "digital"
            else config.ZOHO_CRM_BLUEPRINT_OFFLINE_VALUE
        )
        if blueprint_value:
            extra_fields[config.ZOHO_CRM_BLUEPRINT_SELECTOR_FIELD] = blueprint_value
        else:
            # Durian's Offline Home Studio Blueprint requires Integration
            # Source to be EMPTY. Also remove a generic EXTRA_FIELDS default
            # for this key, if one exists, so offline records cannot
            # accidentally satisfy the Digital Blueprint's non-empty rule.
            extra_fields.pop(config.ZOHO_CRM_BLUEPRINT_SELECTOR_FIELD, None)
    # WhatsApp campaign leads (click-to-WhatsApp ad / reply to our campaign) and
    # website-bot deals are told apart in the CRM by Integration Source — set at
    # CREATE, since Zoho picks the Home Studio Blueprint from it (non-empty =
    # Digital).
    campaign = _whatsapp_campaign(conv)
    integration_source = _deal_integration_source(conv, blueprint_mode)
    if integration_source:
        extra_fields[config.ZOHO_CRM_INTEGRATION_SOURCE_FIELD] = integration_source
    if config.ZOHO_CRM_BUSINESS_TYPE_FIELD:
        # "Business Type" picklist (Retail / Project / Retail A & ID) —
        # "Retail A & ID" is agent-set in CRM afterwards.
        extra_fields[config.ZOHO_CRM_BUSINESS_TYPE_FIELD] = \
            "Project" if is_project else "Retail"
    # Billing type: retail deals bill as non-GST → override the EXTRA_FIELDS
    # default (which is GST) for them. Project/bulk deals keep the EXTRA_FIELDS
    # value untouched.
    if (not is_project and config.ZOHO_CRM_BILLING_TYPE_FIELD
            and config.ZOHO_CRM_BILLING_TYPE_RETAIL):
        extra_fields[config.ZOHO_CRM_BILLING_TYPE_FIELD] = config.ZOHO_CRM_BILLING_TYPE_RETAIL
    # Business Verticals at CREATE — Zoho picks the Blueprint from it.
    verticals = _deal_business_verticals(custom, deal_category, layout_name, owner)
    if config.ZOHO_CRM_BUSINESS_VERTICALS_FIELD and verticals:
        extra_fields.setdefault(config.ZOHO_CRM_BUSINESS_VERTICALS_FIELD, verticals)
    # Pipeline — retail deals go on the Retail pipeline, project/govt deals
    # on the tender pipeline. Empty config = field not sent (Zoho uses the
    # layout's default pipeline; the entry stage exists in both).
    pipeline = (config.ZOHO_CRM_PIPELINE_PROJECT if is_project
                else config.ZOHO_CRM_PIPELINE_RETAIL)
    if pipeline:
        extra_fields.setdefault("Pipeline", pipeline)
    # Amount + Closing_Date are required but unknowable from an enquiry —
    # defaults the agent refines during qualification.
    extra_fields.setdefault("Amount", config.ZOHO_CRM_DEAL_AMOUNT_DEFAULT)
    closing = (datetime.now(timezone.utc)
               + timedelta(days=config.ZOHO_CRM_DEAL_CLOSING_DAYS))
    extra_fields.setdefault("Closing_Date", closing.strftime("%Y-%m-%d"))
    # Structured fields → the Deal record (all env-gated by api_name so a
    # wrong/unset name can't fail the create):
    #   Mobile ← gate-captured phone, else the retail-captured phone, else the
    #            Chatwoot contact's number, else a phone found ANYWHERE in the
    #            email thread (body / signature footer / a later reply). The
    #            last fallback covers product enquiries, which skip the phone+city
    #            gate — the customer often puts the number only in their signature.
    #   City   ← gate-captured city
    #   Email  ← the inbox sender's email address
    deal_phone = (_captured.get("phone")
                  or custom.get("retail_customer_phone")
                  or ((conv.get("meta") or {}).get("sender") or {}).get("phone_number") or "")
    if not deal_phone:
        thread_text = "\n".join(
            [subject, body_text] + [(m.get("content") or "") for m in messages
                                    if m.get("message_type") in (0, "incoming")])
        _tp = _extract_phones(thread_text)
        if _tp:
            deal_phone = _tp[0]
    if config.ZOHO_CRM_MOBILE_FIELD and deal_phone:
        extra_fields.setdefault(config.ZOHO_CRM_MOBILE_FIELD, str(deal_phone))
    # Stores sharing one deal owner (the UP dealer's showrooms): the store's own
    # salesperson goes on the deal (ISS-654).
    sales_person = _store_sales_person(owner.get("location") or "")
    if config.ZOHO_CRM_SALES_PERSON_FIELD and sales_person:
        extra_fields.setdefault(config.ZOHO_CRM_SALES_PERSON_FIELD, {"id": sales_person["id"]})
    deal_city = _deal_city(custom, _captured)
    if config.ZOHO_CRM_CITY_FIELD and deal_city:
        extra_fields.setdefault(config.ZOHO_CRM_CITY_FIELD, deal_city)
    if config.ZOHO_CRM_EMAIL_FIELD and email:
        extra_fields.setdefault(config.ZOHO_CRM_EMAIL_FIELD, str(email))

    description = await _deal_description(
        conv_id=int(conv_id), conv=conv, messages=messages,
        name=name, email=email, subject=subject,
        category_display=category_display, owner=owner,
        layout_name=layout_name)
    deal_name = _deal_title(conv, name, email, str(deal_phone or ""))
    async def _create(fields: dict) -> dict:
        return await zoho_crm.create_deal(
            contact_id=contact_id, deal_name=deal_name,
            description=description, source=config.ZOHO_CRM_LEAD_SOURCE, owner_id=owner_id,
            vertical=owner.get("vertical", ""), layout_name=layout_name,
            stage=deal_stage, extra_fields=fields,
        )
    deal = await _create_deal_keeping_campaign_optional(
        _create, extra_fields, bool(integration_source), conv_id)

    deal_id = str(deal.get("id") or "")
    try:
        deal_attrs = {"crm_deal_id": deal_id, "crm_deal_url": zoho_crm.deal_url(deal_id),
                      # A deal exists — the details gate stops asking (the agent
                      # may create it while the bot is still waiting, ISS-799).
                      "pending_deal_details": None,
                      # The stage the deal was created at, so it's visible on the
                      # conversation immediately; the daily sweep keeps it current.
                      "crm_deal_stage": deal_stage or config.ZOHO_CRM_DEAL_DEFAULT_STAGE}
        # The friendly "D-540071" Deal Number (an auto-number field) for the daily
        # report's Deal Id column — Zoho's create response doesn't include it, so
        # fetch it once here. Best-effort: skip silently if unset/unavailable.
        if config.ZOHO_CRM_DEAL_NUMBER_FIELD:
            deal_no = await zoho_crm.get_deal_number(deal_id, config.ZOHO_CRM_DEAL_NUMBER_FIELD)
            deal_attrs["crm_deal_no"] = deal_no if deal_no else None
        await chatwoot.merge_custom_attributes(int(conv_id), deal_attrs)
    except Exception as e:
        print(f"[crm] merge crm_deal_id failed for conv {conv_id}: {e}")

    # Stamp the client's custom "Enquiry Source" picklist with the option that
    # matches this conversation's channel, so ORM deals are filterable by their
    # existing values (Lead_Source is already set at create). Best-effort and
    # post-create: a missing field/unmapped option never undoes the deal.
    if config.ZOHO_CRM_SOURCE_FIELD and deal_id:
        try:
            source_value = _enquiry_source_for(conv)
            if source_value:
                await zoho_crm.update_deal(
                    deal_id, {config.ZOHO_CRM_SOURCE_FIELD: source_value})
        except Exception as e:
            print(f"[crm] enquiry-source stamp failed for conv {conv_id}: {e}")

    # The campaign columns (Campaign_Source1 / Medium / Name / Content), the way
    # the client's ad-form integrations fill them. Best-effort, post-create.
    if campaign and deal_id:
        await zoho_crm.update_deal(deal_id, _campaign_deal_fields(campaign))

    # Manual Create-Deal button only — the auto flows fold the map into their own
    # single ack. Retail showrooms only: the tagged owner must BE the customer's
    # chosen retail showroom (any other owner's `location` is an internal routing
    # key like doors-other / central / Kolkata#0, never a store to announce).
    retail_owner = custom.get("retail_deal_owner") or {}
    if (send_store_line and not custom.get("deal_store_line_sent")
            and retail_owner.get("owner_id")
            and str(retail_owner["owner_id"]) == str(owner_id)):
        try:
            raw_chan = str((conv.get("meta") or {}).get("channel") or "").lower()
            chan = ("email" if "email" in raw_chan
                    else "whatsapp" if "whatsapp" in raw_chan else "social")
            # Email honours the hello@ ack kill switch; WhatsApp FHC sends its own
            # studio card, so it's skipped here.
            if chan == "social" or (chan == "email" and _EMAIL_CUSTOMER_ACK_ENABLED
                                    and email):
                store_line = _retail_store_line(retail_owner)
                if store_line and await _retail_send(int(conv_id), chan, email,
                                                     store_line):
                    await chatwoot.merge_custom_attributes(
                        int(conv_id), {"deal_store_line_sent": True})
        except Exception as e:
            print(f"[crm] store-line ack failed for conv {conv_id}: {e}")

    # Tag the conversation so agents can see/filter every deal-creating enquiry,
    # plus a per-vertical label for what kind of deal it was. Permanent markers
    # (kept even after the deal auto-resolves the conversation).
    try:
        deal_labels = [DEAL_CREATED_LABEL]
        vlabel = _deal_vertical_label(custom)
        if vlabel:
            deal_labels.append(vlabel)
        for lbl in deal_labels:
            await _label_conversation(int(conv_id), lbl)
    except Exception as e:
        print(f"[crm] deal-created label failed for conv {conv_id}: {e}")

    # Deal is created → the "Create Deal" agent-need is satisfied; drop it from the
    # unified section (the permanent deal-created / deal-<vertical> tags stay).
    await _clear_agent_needed(int(conv_id), conv)

    try:
        await chatwoot.post_private_note(
            int(conv_id),
            f"✅ CRM Deal created by {agent_name} — "
            f"[View Deal in Zoho CRM]({zoho_crm.deal_url(deal_id)})"
            + (f"\n⚠️ {owner_note} Pick a permanent owner in Settings → Routing "
               f"config." if owner_note else ""),
        )
    except Exception as e:
        print(f"[crm] Deal audit note failed for conv {conv_id}: {e}")

    # A created deal means the enquiry is qualified and handled → resolve the
    # conversation so it leaves the open queue (bulk orders in particular no
    # longer forward, so deal creation is their close signal). Customer replies
    # auto-reopen in Chatwoot. Best-effort — never fail the deal response.
    if config.RESOLVE_AFTER_DEAL and resolve:
        try:
            await chatwoot.toggle_status(int(conv_id), "resolved")
        except Exception as e:
            print(f"[crm] resolve-after-deal failed for conv {conv_id}: {e}")

    return {"deal_id": deal_id, "created": True,
            "url": zoho_crm.deal_url(deal_id),
            "contact_id": contact_id, "contact_created": contact_created}


async def _maybe_auto_create_deal(conv_id: int, channel: str) -> None:
    """EMAIL channel only: an enquiry just became fully qualified, so create the
    CRM deal automatically instead of waiting for an agent to click Create Deal
    (the client validated the flow). Other channels keep the manual button. If
    the deal needs a human decision (buyer-type unclear, unresolvable location)
    we leave the manual Create-Deal path in place. An existing deal is no longer
    a blocker — it's noted and the new deal is still created."""
    if channel != "email" or not config.AUTO_DEAL_EMAIL_ENABLED:
        return
    if not config.ZOHO_CRM_ENABLED:
        return
    try:
        result = await _create_crm_deal(int(conv_id), agent_name="the bridge (auto, email)")
        state = "created" if result.get("created") else "already existed"
        print(f"[auto-deal] conv {conv_id}: deal {result.get('deal_id')} {state}")
    except HTTPException as e:
        code = e.detail.get("code") if isinstance(e.detail, dict) else e.detail
        print(f"[auto-deal] conv {conv_id}: needs a human ({e.status_code}: {code}) "
              "— left for the agent's Create Deal button")
    except Exception as e:
        print(f"[auto-deal] conv {conv_id}: failed ({e}) — left for the agent")


# ── Spam-review digest endpoint ───────────────────────────────────────────
# Hit this daily (manually, via Task Scheduler / cron, or a CI cron). Pulls
# every conversation currently SNOOZED + labelled "spam" and either returns
# the list as JSON or posts a human-readable digest into the conversation
# identified by SPAM_DIGEST_INBOX_ID (if configured).
#
# AUTH: requires X-Bridge-Token to match config.BRIDGE_OPS_TOKEN.
# The Chatwoot webhook route is HMAC-verified (per-payload signature) but
# whoever schedules this endpoint doesn't have a webhook payload to sign,
# so a shared-secret header is the right primitive. Fail-CLOSED when no
# token is configured — pre-review this endpoint was silently unauthed
# and `?post=true` could be used to inject a private note into any
# conversation by an unauthenticated caller.
@app.get("/spam-digest")
async def spam_digest(
    post: bool = False,
    limit: int = Query(50, ge=1, le=200),
    x_bridge_token: Optional[str] = Header(None),
):
    if not config.BRIDGE_OPS_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="BRIDGE_OPS_TOKEN not configured — /spam-digest disabled",
        )
    if not x_bridge_token or not hmac.compare_digest(
        x_bridge_token, config.BRIDGE_OPS_TOKEN
    ):
        raise HTTPException(status_code=401, detail="bad or missing X-Bridge-Token")

    try:
        candidates = await chatwoot.search_snoozed_spam_since()
    except Exception as e:
        return {"ok": False, "error": str(e)}

    rows = []
    for c in candidates[:limit]:
        meta = (c.get("meta") or {}).get("sender") or {}
        attrs = c.get("custom_attributes") or {}
        classifier_meta = attrs.get("email_classifier") or {}
        rows.append({
            "id":            c.get("id"),
            "contact_name":  meta.get("name"),
            "contact_email": meta.get("email"),
            "status":        c.get("status"),
            "updated_at":    c.get("updated_at"),
            "confidence":    classifier_meta.get("confidence"),
            "bypass_reason": classifier_meta.get("bypass_reason"),
            "url": (
                f"{config.CHATWOOT_BASE_URL}/app/accounts/"
                f"{config.CHATWOOT_ACCOUNT_ID}/conversations/{c.get('id')}"
            ),
        })

    posted = False
    if post and rows and config.SPAM_DIGEST_INBOX_ID:
        body_lines = [
            f"📋 **Spam-review digest** — {_now_iso()}",
            f"{len(rows)} conversation(s) auto-snoozed as spam.",
            "",
        ]
        for i, r in enumerate(rows, 1):
            line = (
                f"{i}. [#{r['id']}]({r['url']}) — "
                f"{r['contact_name'] or 'Unknown'} "
                f"<{r['contact_email'] or 'no-email'}>"
            )
            if r["confidence"]:
                line += f" — confidence {r['confidence']}/10"
            body_lines.append(line)
        body_lines.append("")
        body_lines.append(
            "_Click any conversation link to review. If it's actually a real "
            "customer, reopen the conversation and remove the 'spam' label — "
            "the bridge will respect your override via the idempotency check._"
        )
        try:
            await chatwoot.post_private_note(
                config.SPAM_DIGEST_INBOX_ID, "\n".join(body_lines)
            )
            posted = True
        except Exception as e:
            print(f"[spam-digest] post failed: {e}")

    return {"ok": True, "count": len(rows), "posted": posted, "rows": rows}


# ── Agent mode wiring ────────────────────────────────────────────────────────
# Inject the Create-Deal core into social_agent (module-level to avoid a
# circular import). The agent's auto-deal checklist calls the SAME code path
# as the panel button; 409/422 ambiguity keeps deferring to the human button.
async def _agent_deal_creator(conv_id, agent_name="Durian agent mode",
                              allow_duplicate=False):
    # allow_duplicate: the conversation already holds a deal for ANOTHER product
    # line (one deal per line) — create this one too instead of returning it.
    return await _create_crm_deal(conv_id, agent_name=agent_name,
                                  allow_duplicate=allow_duplicate)


social_agent.set_deal_creator(_agent_deal_creator)
