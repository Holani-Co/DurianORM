# Fixed replies to WhatsApp template quick-reply buttons (ISS-816).
#
# A campaign template's quick-reply button arrives as an ordinary incoming
# message whose text is the button's label ("I'll Visit the Expo"). Durian
# writes the reply for such a tap themselves: the bridge sends that text, tags
# the chat, and keeps the AI agent — and every automatic deal — out of it. These
# are existing franchise leads; a tap is not a new enquiry. (The WOFX franchise
# expo invite: the AI answered "I'll Visit the Expo" with "Shall we set this up
# for our Delhi area?" and would have opened an FHC deal.)
#
# A test send never stores the template in the chat and the tap carries no link
# back to it, so a button is recognised by its label, which is specific enough.
# Add or change buttons with CAMPAIGN_BUTTON_REPLIES (JSON: {"<button label>":
# {"reply": "...", "label": "...", "no_deal_days": 30}}), merged over these.

import json
import os
import re
from datetime import date, timedelta

DEFAULTS = {
    "I'll Visit the Expo": {
        "reply": ("Great! We look forward to meeting you at WOFX. Our team would be happy "
                  "to take you through the Durian franchise opportunity and answer any "
                  "questions you may have.\n\nSee you there!"),
        "label": "franchise-expo-visit",
        "note": "WOFX franchise expo invite — they will visit the expo",
        "no_deal_days": 30,
    },
    # The FB campaign form message (crm_automation FB_CAMPAIGN_RULES): the
    # customer already has a deal. Their next message (pincode, area or store
    # name) is answered with that store's address card (store_visit_reply).
    "Visit the store": {
        "reply": ("Sure! Please share your pincode, your area, or the name of the Durian "
                  "store you'd like to visit, and we'll send you the store address."),
        "label": "fb-campaign-store-visit",
        "note": "FB campaign form message — they want to visit a store; asked where",
        "no_deal_days": 30,
        "store_visit": True,
    },
}

STORE_VISIT_HOURS = 48


def store_visit_pending(custom_attributes: dict, now: float) -> bool:
    """The customer tapped "Visit the store" and was asked where, in the last
    STORE_VISIT_HOURS, and that has not been answered yet."""
    try:
        at = float((custom_attributes or {}).get("store_visit_ask_at") or 0)
    except (TypeError, ValueError):
        return False
    return bool(at) and 0 <= now - at <= STORE_VISIT_HOURS * 3600


def _norm(text: str) -> str:
    t = (text or "").replace("’", "'").replace("‘", "'").lower()
    return re.sub(r"\s+", " ", t).strip(" .!")


def _buttons() -> dict:
    out = dict(DEFAULTS)
    try:
        extra = json.loads(os.environ.get("CAMPAIGN_BUTTON_REPLIES") or "{}")
        if isinstance(extra, dict):
            out.update({k: v for k, v in extra.items() if isinstance(v, dict) and v.get("reply")})
    except ValueError:
        pass
    return {_norm(k): {**v, "button": k} for k, v in out.items()}


def match(text: str) -> dict | None:
    """The configured reply for this button tap, or None."""
    return _buttons().get(_norm(text)) if text else None


def no_deal_until(spec: dict, today: date | None = None) -> str:
    days = int(spec.get("no_deal_days") or 30)
    return ((today or date.today()) + timedelta(days=days)).isoformat()


def deals_blocked(custom_attributes: dict, today: date | None = None) -> bool:
    """A chat that answered a campaign button gets no automatic deal until the
    stamp's date (the lead is already in Zoho). The Create Deal button still works."""
    until = str((custom_attributes or {}).get("no_new_deal_until") or "")
    return bool(until) and (today or date.today()).isoformat() <= until
