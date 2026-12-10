# Replies to Durian's own WhatsApp campaigns from leads already in Zoho.
#
# The client sends these campaigns to their EXISTING interested leads (the WOFX
# franchise expo invite, the 28 Nov franchise follow-up). A reply — a button tap
# or a typed answer — is that lead answering, not a new enquiry, so no new deal
# is created for someone who already has a deal in Zoho. Their reply is written
# on their latest deal as a note instead (once per chat), so the owner sees it.
# Someone the campaign reached who is NOT in Zoho yet is a new lead and goes
# through the normal flow.

from datetime import datetime, timedelta, timezone

import chatwoot
import zoho_crm

_IST = timezone(timedelta(hours=5, minutes=30))


def campaign_of(conv: dict) -> dict:
    """{title, message} of our campaign this chat answers, {} when none."""
    return dict(((conv or {}).get("additional_attributes") or {}).get("reply_campaign") or {})


async def existing_deal(phone: str) -> dict | None:
    """The newest Zoho deal of the contact with this phone, or None."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())[-10:]
    if len(digits) != 10:
        return None
    contact = await zoho_crm.search_contact_by_phone(digits)
    if not contact or not contact.get("id"):
        return None
    deals = await zoho_crm.get_contact_deals(str(contact["id"]), limit=1)
    return deals[0] if deals else None


async def existing_lead_reply(conv_id: int, conv: dict | None = None, text: str = "") -> dict | None:
    """When this chat answers one of our campaigns and the customer already has a
    Zoho deal: note their reply on that deal (once) and return the deal — the
    caller then creates NO new deal. None otherwise (or on any error)."""
    try:
        full = await chatwoot.get_conversation(int(conv_id))   # reply_campaign lands after the webhook
    except Exception:
        full = conv or {}
    campaign = campaign_of(full) or campaign_of(conv or {})
    ca = (full.get("custom_attributes") or {})
    if not campaign and not ca.get("campaign_button"):
        return None
    if ca.get("campaign_existing_deal"):
        return {"id": ca["campaign_existing_deal"]}
    phone = (((full.get("meta") or {}).get("sender") or {}).get("phone_number")
             or (((conv or {}).get("meta") or {}).get("sender") or {}).get("phone_number") or "")
    try:
        deal = await existing_deal(phone)
    except Exception as e:  # noqa: BLE001
        print(f"[campaign] conv {conv_id}: existing-deal check failed ({e})")
        return None
    if not deal:
        return None
    title = campaign.get("title") or "a Durian WhatsApp campaign"
    said = (ca.get("campaign_button") and f"tapped “{ca['campaign_button']}”") \
        or (f"replied: “{' '.join(str(text).split())[:300]}”" if text else "replied")
    when = datetime.now(_IST).strftime("%d %b %Y, %I:%M %p")
    try:
        await zoho_crm.create_note(
            "Deals", str(deal["id"]), "Replied to a WhatsApp campaign",
            f"On {when} the customer {said} on the WhatsApp campaign “{title}” "
            f"(ORM chat #{conv_id}). No new deal was created — this is an existing lead.")
    except Exception as e:  # noqa: BLE001
        print(f"[campaign] conv {conv_id}: note on deal {deal.get('id')} failed ({e})")
    try:
        await chatwoot.merge_custom_attributes(int(conv_id), {"campaign_existing_deal": str(deal["id"])})
        await chatwoot.post_private_note(
            int(conv_id), f"📣 Reply to our campaign “{title}” from an existing lead — no new "
                          f"deal created; their reply was noted on their Zoho deal "
                          f"“{deal.get('Deal_Name') or deal['id']}” ({deal.get('Stage') or 'open'}).")
    except Exception:
        pass
    print(f"[campaign] conv {conv_id}: existing lead (deal {deal['id']}) — reply noted, no new deal")
    return deal
