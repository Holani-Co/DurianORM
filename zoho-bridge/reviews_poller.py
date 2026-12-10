# Google Reviews poller.
#
# On a timer: pull recent reviews for every GBP location, and for each NEW one:
#   1. create a Chatwoot conversation in the Google Reviews inbox
#      (contact = reviewer, incoming message = the review text + rating + city)
#   2. draft an AI reply in Durian voice (rating-aware)
#   3. if "auto"  → post the reply to Google AND record it in Chatwoot
#                   (marked so the webhook doesn't re-post), then resolve.
#      if "handoff" → leave the AI suggestion as a PRIVATE note and leave it
#                     open in the reviews inbox for an agent (no team assign).
#
# Locations are discovered once and cached for the process lifetime.

import asyncio
import re
import time
from datetime import datetime, timedelta, timezone

import config
import chatwoot
import google_reviews as gr
import review_listings
import review_reply
import reviews_state as state
import tracing

# India Standard Time — Durian's locations are all in India, so reviews always
# render in the showroom's local time, not UTC.
_IST = timezone(timedelta(hours=5, minutes=30))

# content_attributes marker so the Chatwoot webhook can tell an auto-reply
# (already posted to Google) apart from a human reply (needs posting).
AUTO_MARKER = {"source": "google_auto_reply"}

# Cap on the review photos attached to a 1★/2★ store forward email, so it stays
# well under mail-server size limits.
_FORWARD_PHOTO_BYTES = 15 * 1024 * 1024

_locations_cache: list[dict] = []


def _stars_bar(stars: int) -> str:
    return "★" * stars + "☆" * (5 - stars) if stars else "(rating unknown)"


# Chatwoot's jsonb_attributes_length_validator rejects any additional_attributes
# value longer than 1500 chars (create_conversation → 422). A long review would
# fail to ingest EVERY sweep (never marked seen → retried forever). We clip the
# stashed review_comment; the full text still lives in the conversation's
# message body (no such limit), so nothing is lost for the agent — only the
# Regenerate button's context is trimmed for very long reviews.
_REVIEW_COMMENT_MAX = 1500


def _clip_comment(text: str) -> str:
    t = text or ""
    return t if len(t) <= _REVIEW_COMMENT_MAX else t[:_REVIEW_COMMENT_MAX - 1] + "…"


def _store_label(title: str) -> str:
    """Filterable label for the showroom a review came from, e.g.
    'Durian - Koramangala' → 'store-durian-koramangala'. Slugified so it's a
    clean, stable Chatwoot label agents can filter the conversation list by."""
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return f"store-{slug}" if slug else "store-unknown"


# ── 1★/2★ store forward (review_store_forward.yaml) ────────────────────────
# For a 1- or 2-star review, forward it to the store's concerned person + CC per
# the client's "Store - Email Forward" matrix, IN ADDITION to posting the public
# reply. The reviews inbox is an API channel and can't send email, so the
# forward rides the same email inbox the escalate button uses
# (REVIEW_ESCALATION_INBOX_ID).
import os as _os
try:
    import yaml as _yaml
except Exception:
    _yaml = None

_STORE_FWD_PATH = _os.path.join(_os.path.dirname(__file__), "review_store_forward.yaml")
_store_fwd_cache = None


def _norm_store(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _store_tail(s: str) -> str:
    """City + area — the last two ' - ' segments, which stay stable across the
    'Durian Furniture -' / 'Durian Full Home Customisation -' / 'FHC -' naming
    variations between Google's location name and the client sheet."""
    parts = [p for p in (s or "").split(" - ") if p.strip()]
    return _norm_store(" - ".join(parts[-2:])) if len(parts) >= 2 else _norm_store(s)


def _load_store_forward() -> list:
    global _store_fwd_cache
    if _store_fwd_cache is None:
        rows = []
        try:
            if _yaml:
                with open(_STORE_FWD_PATH, encoding="utf-8") as f:
                    rows = (_yaml.safe_load(f) or {}).get("stores") or []
        except Exception as e:
            print(f"[reviews] could not load {_STORE_FWD_PATH}: {e}")
        _store_fwd_cache = [{**r, "_n": _norm_store(r.get("store", "")),
                             "_tail": _store_tail(r.get("store", ""))} for r in rows]
    return _store_fwd_cache


def _match_store_forward(location: str) -> dict | None:
    """Match a review's showroom to a store-forward row. Exact normalised match,
    then containment, then a VERTICAL + city/area (tail) match — the last one
    handles Google's shorter name vs the sheet's full name, and the vertical
    disambiguates a Furniture vs FHC store at the same city/area. Returns the
    row or None (→ no auto-forward, logged for manual routing)."""
    loc = _norm_store(location)
    if not loc:
        return None
    rows = _load_store_forward()
    for r in rows:
        if r["_n"] and r["_n"] == loc:
            return r
    for r in rows:
        if r["_n"] and (r["_n"] in loc or loc in r["_n"]):
            return r
    vert = review_reply.review_vertical_for(location)
    tail = _store_tail(location)
    if tail:
        cands = [r for r in rows if r.get("vertical") == vert and r["_tail"] == tail]
        if len(cands) == 1:
            return cands[0]
    return None


# review-bank negative case → the concern-category line in the store escalation.
# Unmapped negative cases fall back to "Other"; a review with no text leaves the
# line blank (nothing to categorise).
_CONCERN_CATEGORY = {
    "negative_product_quality":  "Product quality",
    "negative_workmanship":      "Product quality",
    "negative_after_sales":      "After-sales",
    "negative_delivery":         "Delivery delay",
    "negative_staff_behaviour":  "Staff behaviour",
    "negative_staff_experience": "Staff behaviour",
    "negative_pricing":          "Other",
    "negative_mis_tap":          "Other",
}


async def _forward_low_star_review(rv: dict, title: str, conv_id: int,
                                   case: str = "", photos: list | None = None) -> None:
    """Email a 1★/2★ review to the store's concerned person + CC. `case` is the
    review-bank case (from classification) used to name the concern category.
    `photos` (filename, bytes, type) — the customer's review photos — ride on
    the email as attachments, up to _FORWARD_PHOTO_BYTES in all.
    Best-effort: a forward failure never blocks ingestion or the public reply."""
    row = _match_store_forward(title)
    if not row or not row.get("email"):
        print(f"[reviews] no store-forward match for {title!r} ({rv['stars']}★) — not forwarded")
        try:
            await chatwoot.post_private_note(
                conv_id, f"⚠️ {rv['stars']}★ review — no store-forward mapping for "
                         f"'{title}', so it was not auto-forwarded. Route manually.")
        except Exception:
            pass
        return
    if not config.REVIEW_ESCALATION_INBOX_ID:
        print("[reviews] REVIEW_ESCALATION_INBOX_ID not set — cannot forward low-star review")
        return
    to_emails = row["email"]
    cc_emails = ", ".join(row.get("cc") or [])
    # LOCAL TESTING: redirect every review forward to one inbox so a local run
    # never emails a real store. Env-gated (unset in prod → real recipients).
    _override = _os.environ.get("LOCAL_FORWARD_OVERRIDE", "").strip()
    if _override:
        to_emails, cc_emails = _override, ""
    # Client-approved store-owner escalation format. Salutation is intentionally
    # generic ("Store Manager") for consistency across all stores and to avoid
    # mis-addressing. Concern category is auto-filled from the AI's negative-case
    # classification, and left blank when the review has no text to categorise.
    store_name = row.get("store") or title
    reviewer = rv.get("reviewer") or "Anonymous"
    review_date = _format_review_time(rv.get("create_time") or "") or "Not available"
    has_text = bool((rv.get("comment") or "").strip())
    review_text = rv.get("comment") if has_text else "(no text — rating only)"
    concern = _CONCERN_CATEGORY.get(case, "Other") if has_text else ""
    attach, size = [], 0
    for p in photos or []:
        if size + len(p[1]) > _FORWARD_PHOTO_BYTES:
            break
        attach.append(p)
        size += len(p[1])
    total_photos = len(rv.get("photos") or [])
    photos_line = ""
    if attach:
        photos_line = f"• Photos: {len(attach)} shared by the customer (attached)\n"
    elif total_photos:
        photos_line = (f"• Photos: the customer added {total_photos} on Google — "
                       "see the review there\n")
    subject = f"Action Required: Negative Google Review ({rv['stars']}★) — {store_name}"
    body = (
        "Dear Store Manager,\n\n"
        "We have received the following negative review on Google for your "
        "showroom. Please look into this on priority.\n\n"
        "Review Details:\n"
        f"• Store: {store_name}\n"
        f"• Reviewer: {reviewer}\n"
        f"• Rating: {rv['stars']} star\n"
        f"• Date: {review_date}\n"
        f'• Review: "{review_text}"\n'
        f"• Concern category: {concern}\n"
        f"{photos_line}\n"
        "Action required:\n"
        "1. Identify the customer from your records (enquiry/invoice) and contact "
        "them within 24–48 hours.\n"
        "2. Listen to their concern patiently, understand the full issue, and work "
        "out a resolution. Keep escalation@durian.in in the loop if any support is "
        "needed from HO.\n"
        "3. Once the issue is genuinely resolved and the customer is satisfied, "
        "politely request them to update/edit their Google review to reflect their "
        "revised experience. Do not ask for the edit before the issue is resolved.\n"
        "4. Reply to this email with the resolution status and customer feedback "
        "within 3 working days.\n\n"
        "Please treat every review as an opportunity to win the customer back. A "
        "resolved complaint often becomes our strongest advocate.\n\n"
        "Regards,\nCustomer Support Team"
    )
    try:
        contact_id, source_id = await chatwoot.create_contact(
            name="Durian Review Escalations",
            identifier="durian-review-escalation",
            inbox_id=config.REVIEW_ESCALATION_INBOX_ID,
            email="review-escalations@durian.in",
        )
        fwd_conv = await chatwoot.create_conversation(
            source_id=source_id or f"revfwd_{rv['review_id']}",
            inbox_id=config.REVIEW_ESCALATION_INBOX_ID,
            contact_id=contact_id,
            additional_attributes={"mail_subject": subject},
        )
        sent = False
        if attach:
            try:
                await chatwoot.send_email_with_attachments(
                    fwd_conv, body, to_emails, attach, cc_emails=cc_emails or None)
                sent = True
            except Exception as e:
                print(f"[reviews] forward with photos failed for conv {conv_id}, "
                      f"sending without: {e}")
        if not sent:
            await chatwoot.send_outgoing_message(
                fwd_conv, body, to_emails=to_emails, cc_emails=cc_emails or None)
    except Exception as e:
        print(f"[reviews] low-star forward failed for conv {conv_id}: {e}")
        return
    cc_note = f" (cc {cc_emails})" if cc_emails else ""
    try:
        await chatwoot.post_private_note(
            conv_id, f"\U0001F4E7 {rv['stars']}★ review auto-forwarded to "
                     f"{to_emails}{cc_note} (store: {row.get('store')}).")
    except Exception:
        pass
    print(f"[reviews] {rv['stars']}★ forwarded → {to_emails}{cc_note} @ {title}")


def agent_name_slug(name: str, email: str = "", agent_id=None) -> str:
    """Slug used in the `replied-by-<slug>` label. Falls back through name →
    email-local-part → id so we NEVER produce an empty slug (the label would
    otherwise be `replied-by-` and match no conversations). Kept alongside
    _store_label so all bridge-managed slug labels share one rule."""
    raw = (name or "").strip()
    if not raw and email:
        raw = email.split("@", 1)[0]
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    if slug:
        return slug
    return str(agent_id) if agent_id else ""


# Rating labels get a traffic-light colour so the Settings → Labels list and
# the sidebar chips read at a glance; stores share a neutral blue.
_LABEL_COLORS = {
    "review-1star": "#d7263d", "review-2star": "#f46036",
    "review-3star": "#f5a623", "review-4star": "#7cb342",
    "review-5star": "#2e7d32", "review-unrated": "#8a8a8a",
}

# Labels added to a conversation are taggings; they only become filterable
# (dropdowns / Settings → Labels) once a Label record exists. Ensure that once
# per process per label.
_ensured_labels: set = set()


async def _ensure_label_once(title: str, show_on_sidebar: bool = True) -> None:
    if title in _ensured_labels:
        return
    try:
        await chatwoot.ensure_label(title, _LABEL_COLORS.get(title, "#1f93ff"),
                                    show_on_sidebar=show_on_sidebar)
    except Exception as e:
        print(f"[reviews] ensure_label({title}) failed: {e}")
    _ensured_labels.add(title)


# Reply-status / reply-type labels backing the reviews inbox filter dropdown.
# Hidden from the sidebar (they're dropdown filters, not sidebar chips).
#   review-unreplied         — handed off, no reply posted yet
#   review-replied           — a reply has been posted (auto OR manual)
#   review-auto-replied      — the system auto-replied (positive high-star)
#   review-manually-replied  — an agent approved a template and replied
LBL_UNREPLIED        = "review-unreplied"
LBL_REPLIED          = "review-replied"
LBL_AUTO_REPLIED     = "review-auto-replied"
LBL_MANUALLY_REPLIED = "review-manually-replied"


async def tag_reply_status(conv_id: int, *add: str, remove: tuple = ()) -> None:
    """Add/remove reply-status labels on a review conversation (best-effort)."""
    for lbl in add:
        await _ensure_label_once(lbl, show_on_sidebar=False)
        try:
            await chatwoot.add_label(conv_id, lbl)
        except Exception as e:
            print(f"[reviews] add_label({lbl}) failed for conv {conv_id}: {e}")
    for lbl in remove:
        try:
            await chatwoot.remove_label(conv_id, lbl)
        except Exception as e:
            print(f"[reviews] remove_label({lbl}) failed for conv {conv_id}: {e}")


def _format_review_time(iso: str) -> str:
    """Google returns the review timestamp as ISO 8601 UTC (e.g.
    `2022-06-08T12:47:48.747377Z`) — readable to a machine but ugly in the
    Chatwoot card. Render as IST in a friendly form, e.g. "8 Jun 2022, 6:17 PM".
    Falls back to the raw value if parsing fails (don't break the card)."""
    if not iso:
        return ""
    try:
        # Python's fromisoformat handles "...+00:00" but not the "Z" suffix
        # until 3.11 — normalise manually for portability.
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(_IST)
        # %d / %I pad with leading zeros on every platform; strip both manually
        # for a cleaner "8 Jun 2022, 6:17 PM IST" instead of "08 ... 06:17 PM".
        return (f"{dt.day} {dt.strftime('%b %Y')}, "
                f"{dt.hour % 12 or 12}:{dt.strftime('%M %p')} IST")
    except Exception:
        return iso


_LOCATIONS_TTL = 6 * 3600
_locations_at = 0.0
_listing_info: dict = {}      # location_id → {vertical, store_type, store_name, store_id}


async def _discover_locations() -> list[dict]:
    """List every (account_id, location_id, title, pincode, locality), re-read
    every 6 hours so a new or renamed Google listing reaches the report without a
    restart (ISS-830: Hyderabad Kondapur appeared on 25 Nov)."""
    global _locations_cache, _locations_at, _listing_info
    if _locations_cache and time.time() - _locations_at < _LOCATIONS_TTL:
        return _locations_cache
    found = []
    account_ids = [config.GBP_ACCOUNT_ID] if config.GBP_ACCOUNT_ID else await gr.list_account_ids()
    for acct in account_ids:
        acct_num = acct.split("/")[-1]
        for loc in await gr.list_locations(acct if acct.startswith("accounts/") else f"accounts/{acct_num}"):
            found.append({"account_id": acct_num, "location_id": loc["id"], "title": loc["title"],
                          "pincode": loc.get("pincode") or "", "locality": loc.get("locality") or ""})
    if not found and _locations_cache:
        return _locations_cache                  # a Google hiccup never empties the list
    _locations_cache, _locations_at = found, time.time()
    try:
        _listing_info = review_listings.assign(found)
    except Exception as e:  # noqa: BLE001
        print(f"[reviews] listing → store match failed: {e}")
    print(f"[reviews] discovered {len(found)} locations")
    return found


def _photos_line(rv: dict, photos: list) -> str:
    """Body line telling the agent about the customer's review photos — or
    that Google has some we could not attach, so they look there instead."""
    total = len(rv.get("photos") or [])
    if not total:
        return ""
    if photos:
        return f"📷 {len(photos)} photo{'s' if len(photos) > 1 else ''} from the customer (attached)\n"
    return (f"📷 The customer added {total} photo{'s' if total > 1 else ''} on Google "
            f"— they could not be attached here, open the review on Google to see them.\n")


async def _post_review_message(conv_id: int, body: str, photos: list) -> dict:
    """The review as the conversation's incoming message, with the customer's
    photos attached. A failed attach never loses the review — text only."""
    if photos:
        try:
            return await chatwoot.create_message_with_files(conv_id, body, photos)
        except Exception as e:
            print(f"[reviews] photo attach failed for conv {conv_id}, text only: {e}")
    return await chatwoot.create_message(conv_id, body, message_type="incoming")


async def _ingest_review(loc: dict, rv: dict):
    """Bring one new review into Chatwoot + reply or hand off."""
    title = loc["title"]
    photos = await gr.download_review_photos(rv.get("photos") or [])
    body = (
        f"⭐ {_stars_bar(rv['stars'])}  ({rv['stars'] or '?'}/5)\n"
        f"📍 {title}\n"
        f"🗓 {_format_review_time(rv['create_time'])}\n"
        f"{_photos_line(rv, photos)}\n"
        f"{rv['comment'] or '(no text — rating only)'}"
    )

    # 1. Contact + conversation in the reviews inbox
    contact_id, source_id = await chatwoot.create_contact(
        name=rv["reviewer"],
        identifier=f"greview:{rv['reviewer']}".lower().replace(" ", "_"),
        inbox_id=config.REVIEWS_INBOX_ID,
        custom_attributes={"google_location": title},
    )
    conv_id = await chatwoot.create_conversation(
        source_id=source_id or f"gr_{rv['review_id']}",
        inbox_id=config.REVIEWS_INBOX_ID,
        contact_id=contact_id,
        # review_comment + reviewer are stashed here so the "Regenerate"
        # button can re-draft from the original review without re-parsing the
        # formatted message body.
        # review_created_at = the review's ACTUAL date on Google (not the
        # ingestion time). Stored so the reviews inbox can sort/display by real
        # review date instead of when we happened to pull it in.
        additional_attributes={"type": "google_review", "location": title,
                               "stars": rv["stars"],
                               "review_comment": _clip_comment(rv["comment"]),
                               "reviewer": rv["reviewer"] or "",
                               "review_created_at": rv["create_time"] or ""},
        # review_photos marks the photos as handled, so
        # backfill_review_photos.py never attaches them a second time.
        custom_attributes={"review_path": rv["reply_path"],
                           "review_photos": len(photos)},
    )
    review_msg = await _post_review_message(conv_id, body, photos)
    review_msg_id = review_msg.get("id")

    # Star-rating label so agents can filter by ★ in Chatwoot's sidebar
    # (Labels → review-5star, review-1star, …). Labels auto-create on first
    # use server-side. Best-effort: a failure here doesn't block ingestion.
    # Star + store labels so agents can filter reviews by rating and showroom
    # (the Google Reviews inbox dropdowns / Settings → Labels). ensure_label
    # creates the Label record so it's selectable; add_label merges, so the
    # two labels coexist on the conversation.
    star_label = f"review-{rv['stars']}star" if rv['stars'] else "review-unrated"
    store_label = _store_label(title)
    # Store labels are hidden from the sidebar (100+ of them) — they exist only
    # to back the inbox store dropdown. Star labels stay sidebar-visible (~7).
    for lbl, on_sidebar in ((star_label, True), (store_label, False)):
        await _ensure_label_once(lbl, show_on_sidebar=on_sidebar)
        try:
            await chatwoot.add_label(conv_id, lbl)
        except Exception as e:
            print(f"[reviews] add_label({lbl}) failed for conv {conv_id}: {e}")

    # 2. AI draft — ALWAYS produce a card so the agent has a template ready,
    # even when Google already has a reply on this review. The has_reply flag
    # below only gates auto-posting (we won't re-post to Google), not the card.
    _lf = tracing.message_parent(conv_id, review_msg_id, name="review-reply",
                                 stars=rv["stars"], location=title)
    # Reply bank: classify (vertical × case) + rotate through the case's 10
    # variants so replies vary, and personalise the [brackets]. Replaces the old
    # 8 flat canned templates for reviews.
    drafted = await review_reply.draft_review(
        message=rv["comment"] or "",
        contact_name=rv["reviewer"] or "Customer",
        stars=rv["stars"] or 0,
        location=title,
        lf_parent=_lf,
    )
    reply, action = drafted["reply"], drafted["action"]

    # 1★/2★ → forward to the store's concerned person + CC (client matrix), IN
    # ADDITION to the public reply below. Runs AFTER classification so the email
    # names the concern category from the AI's negative case. Best-effort.
    if rv["stars"] in (1, 2):
        _case = (drafted.get("short_code") or "").split(":")[-1]
        await _forward_low_star_review(rv, title, conv_id, case=_case, photos=photos)

    # Client policy (zero-touch): auto vs handoff is decided uniformly for ALL
    # ratings by the severity gate inside review_reply.draft() — a review
    # auto-replies + resolves UNLESS its content is "really bad" (legal / fraud /
    # abuse / safety), which hands off to the agent card. No star-based override
    # here: an ordinary 1★ complaint auto-replies, while a 5★ carrying a legal
    # threat is held for a human.

    # Flag genuinely-bad reviews for the "Escalate to team" button: the AI
    # hands off (action == "handoff") for any complaint/criticism or low
    # rating, so review_negative marks reviews the team may want to escalate.
    try:
        await chatwoot.merge_custom_attributes(
            conv_id, {"review_negative": action == "handoff"})
    except Exception as e:
        print(f"[reviews] review_negative flag failed for conv {conv_id}: {e}")

    if action == "auto" and config.REVIEWS_AUTO_REPLY and reply and not rv["has_reply"]:
        # 3a. Post to Google, then mirror into Chatwoot (marked) + resolve.
        try:
            await gr.post_reply(rv["reply_path"], reply)
            await chatwoot.create_message(
                conv_id, reply, message_type="outgoing",
                content_attributes={
                    **AUTO_MARKER,
                    "ai_trace": review_reply.add_outcome_step(
                        drafted["trace"], sent=True,
                        detail=(f"Posted to Google and resolved — {rv['stars'] or '?'}★ "
                                f"review with no escalation signals.")),
                })
            await chatwoot.toggle_status(conv_id, "resolved")
            await tag_reply_status(conv_id, LBL_REPLIED, LBL_AUTO_REPLIED)
            state.mark_seen(rv["review_id"], conv_id, rv["reply_path"], rv["stars"],
                            replied=True, update_time=rv["update_time"])
            print(f"[reviews] auto-replied {rv['stars']}★ @ {title}")
            return
        except Exception as e:
            print(f"[reviews] auto-reply failed, handing off: {e}")

    # 3b. Handoff: post the AI draft as an interactive suggestion card. The
    # content_attributes marker makes the Chatwoot frontend render it as the
    # "AI suggested reply" card (edit / regenerate / send / cancel). `content`
    # holds the plain text too, so it still reads fine if the card doesn't
    # render (e.g. older frontend).
    note = reply or "(AI flagged this review for human handling — no draft.)"
    if not config.REVIEWS_AUTO_REPLY:
        hold_reason = "Review auto-reply is switched off."
    elif rv["has_reply"]:
        hold_reason = "This review already has a reply on Google — not posting over it."
    elif action != "auto":
        hold_reason = ("Held for a human — the review carries an escalation signal "
                       "(legal / abuse / fraud / safety), or no template fitted.")
    else:
        hold_reason = "The auto-reply attempt failed — see the bridge log."
    await chatwoot.create_message(
        conv_id, note, message_type="outgoing", private=True,
        content_attributes={"type": "ai_review_suggestion",
                            "suggestion": reply, "channel": "review",
                            "ai_trace": review_reply.add_outcome_step(
                                drafted["trace"], sent=False, detail=hold_reason)},
    )
    # No team assignment for reviews — teams exist for email routing and a team
    # box on every review is just noise. The conversation stays in the reviews
    # inbox (unassigned, open) for an agent to pick up directly.
    await tag_reply_status(conv_id, LBL_UNREPLIED)
    # Also surface in the cross-channel handoff section (Labels sidebar). Unlike
    # the reply-status labels (dropdown-only), these are sidebar-visible so the
    # reviews handoffs sit alongside email/social ones under agent-needed*.
    for lbl in ("agent-needed", "agent-needed-reviews"):
        try:
            await chatwoot.ensure_label(lbl, show_on_sidebar=True)
            await chatwoot.add_label(conv_id, lbl)
        except Exception as e:
            print(f"[reviews] agent-needed label failed for conv {conv_id}: {e}")
    state.mark_seen(rv["review_id"], conv_id, rv["reply_path"], rv["stars"],
                    replied=False, update_time=rv["update_time"])
    print(f"[reviews] handoff {rv['stars']}★ @ {title} → human")


LBL_EDITED = "review-edited"


async def _ingest_edit(loc: dict, rv: dict, rec: dict):
    """A previously-seen review was EDITED on Google (same reviewId, newer
    updateTime). Re-surface it in the EXISTING conversation — new text as an
    incoming message — then reply to the EDITED text (the client's case: a
    customer turns a complaint into praise and now wants a warm response).

    An edit is answered on the same terms as a new review: the severity gate in
    review_reply.draft() picks auto vs handoff, so an ordinary edit auto-replies
    and resolves, while one that turns nasty (legal / fraud / abuse) still lands
    on the agent card, reopened and back to unreplied."""
    conv_id = rec.get("conversation_id")
    if not conv_id:
        # Seeded/link-less record — no conversation to update; ingest fresh.
        await _ingest_review(loc, rv)
        return

    title = loc["title"]
    old_stars = rec.get("stars") or 0
    star_changed = (rv["stars"] or 0) != old_stars
    header = "✏️ *Review edited on Google*"
    if star_changed:
        header += f" — rating changed {old_stars or '?'}★ → {rv['stars'] or '?'}★"
    # Show BOTH dates: when it was originally posted (create_time — unchanged
    # by an edit) and when it was edited (update_time — the new timestamp).
    date_line = f"🗓 Posted {_format_review_time(rv['create_time'])}"
    if rv["update_time"]:
        date_line += f"  ·  ✏️ Edited {_format_review_time(rv['update_time'])}"
    # The edited review as it now stands — its current photos come with it.
    photos = await gr.download_review_photos(rv.get("photos") or [])
    body = (
        f"{header}\n\n"
        f"⭐ {_stars_bar(rv['stars'])}  ({rv['stars'] or '?'}/5)\n"
        f"📍 {title}\n"
        f"{date_line}\n"
        f"{_photos_line(rv, photos)}\n"
        f"{rv['comment'] or '(no text — rating only)'}"
    )
    review_msg = await _post_review_message(conv_id, body, photos)
    review_msg_id = review_msg.get("id")

    # Stash the edited text/rating so the "Regenerate" button re-drafts from
    # the NEW review, not the original (the original lives in
    # additional_attributes, which the API can't update — the review regenerate
    # handler prefers these custom_attributes when present).
    try:
        await chatwoot.merge_custom_attributes(conv_id, {
            "review_edited_comment": rv["comment"] or "",
            "review_edited_stars": rv["stars"] or 0,
            "review_photos": len(photos),
        })
    except Exception as e:
        print(f"[reviews] edit: merge_custom_attributes failed conv {conv_id}: {e}")

    # Swap the star label if the rating changed (e.g. review-2star → review-4star).
    if star_changed:
        old_lbl = f"review-{old_stars}star" if old_stars else "review-unrated"
        new_lbl = f"review-{rv['stars']}star" if rv['stars'] else "review-unrated"
        await _ensure_label_once(new_lbl, show_on_sidebar=True)
        try:
            await chatwoot.remove_label(conv_id, old_lbl)
            await chatwoot.add_label(conv_id, new_lbl)
        except Exception as e:
            print(f"[reviews] edit: star relabel failed conv {conv_id}: {e}")

    # `review-edited` marker so the team can spot/filter re-surfaced reviews.
    await _ensure_label_once(LBL_EDITED, show_on_sidebar=True)
    try:
        await chatwoot.add_label(conv_id, LBL_EDITED)
    except Exception as e:
        print(f"[reviews] edit: add {LBL_EDITED} failed conv {conv_id}: {e}")

    # Fresh AI draft from the NEW text, posted as the suggestion card. Uses the
    # reply bank (same path as first ingest) so an edited review re-drafts from
    # the vertical×case variants with brackets filled — not the retired 8 flat
    # templates.
    _lf = tracing.message_parent(conv_id, review_msg_id, name="review-edit",
                                 stars=rv["stars"], location=title)
    drafted = await review_reply.draft_review(
        message=rv["comment"] or "",
        contact_name=rv["reviewer"] or "Customer",
        stars=rv["stars"] or 0, location=title, lf_parent=_lf,
    )
    reply, action = drafted["reply"], drafted["action"]
    # Re-evaluate the escalate flag — an edit can flip a complaint to praise.
    try:
        await chatwoot.merge_custom_attributes(
            conv_id, {"review_negative": action == "handoff"})
    except Exception as e:
        print(f"[reviews] edit: review_negative flag failed for conv {conv_id}: {e}")

    # Auto-reply to the edited text, same gate as a new review. Note we do NOT
    # skip on rv["has_reply"] the way _ingest_review does: an edited review
    # normally still carries OUR earlier reply, and Google's reply endpoint is a
    # PUT (upsert) — so posting again REPLACES the now-stale reply with one
    # written for the edited review, which is exactly what we want.
    if action == "auto" and config.REVIEWS_AUTO_REPLY and reply:
        try:
            await gr.post_reply(rv["reply_path"], reply)
            await chatwoot.create_message(
                conv_id, reply, message_type="outgoing",
                content_attributes={
                    **AUTO_MARKER,
                    "ai_trace": review_reply.add_outcome_step(
                        drafted["trace"], sent=True,
                        detail=(f"Review was EDITED on Google — replied to the edited "
                                f"text ({rv['stars'] or '?'}★) and resolved. This "
                                f"replaced our earlier reply.")),
                })
            await chatwoot.toggle_status(conv_id, "resolved")
            await tag_reply_status(conv_id, LBL_REPLIED, LBL_AUTO_REPLIED,
                                   remove=(LBL_UNREPLIED, LBL_MANUALLY_REPLIED))
            state.mark_seen(rv["review_id"], conv_id, rv["reply_path"], rv["stars"],
                            replied=True, update_time=rv["update_time"])
            print(f"[reviews] EDIT auto-replied {rv['stars']}★ @ {title} (conv {conv_id})")
            return
        except Exception as e:
            print(f"[reviews] edit auto-reply failed, handing off: {e}")

    note = reply or "(AI flagged this edited review for human handling — no draft.)"
    if not config.REVIEWS_AUTO_REPLY:
        hold_reason = "Review auto-reply is switched off."
    elif action != "auto":
        hold_reason = ("The edited review still carries an escalation signal "
                       "(legal / abuse / fraud / safety) — held for a human.")
    else:
        hold_reason = "The auto-reply attempt failed — see the bridge log."
    await chatwoot.create_message(
        conv_id, note, message_type="outgoing", private=True,
        content_attributes={"type": "ai_review_suggestion",
                            "suggestion": reply, "channel": "review",
                            "ai_trace": review_reply.add_outcome_step(
                                drafted["trace"], sent=False, detail=hold_reason)},
    )

    # Reopen + reset to unreplied so it re-enters the team's queue for a new reply.
    try:
        await chatwoot.toggle_status(conv_id, "open")
    except Exception as e:
        print(f"[reviews] edit: reopen failed conv {conv_id}: {e}")
    await tag_reply_status(conv_id, LBL_UNREPLIED,
                           remove=(LBL_REPLIED, LBL_AUTO_REPLIED, LBL_MANUALLY_REPLIED))
    state.mark_seen(rv["review_id"], conv_id, rv["reply_path"], rv["stars"],
                    replied=False, update_time=rv["update_time"])
    print(f"[reviews] EDIT re-surfaced {rv['stars']}★ @ {title} (conv {conv_id})")


async def poll_once():
    """One sweep across all locations. Bounded by REVIEWS_MAX_PER_SWEEP so the
    first run after enabling the poller doesn't flood the inbox with the
    location's entire historical backlog — the rest gets picked up on
    subsequent sweeps, paced by REVIEWS_POLL_INTERVAL_SECONDS."""
    locations = await _discover_locations()
    cap = config.REVIEWS_MAX_PER_SWEEP
    new_count = 0
    edit_count = 0
    skipped_for_cap = 0
    for loc in locations:
        summary: dict = {}
        try:
            reviews = await gr.list_reviews(loc["account_id"], loc["location_id"],
                                            summary_out=summary)
        except Exception as e:
            print(f"[reviews] list failed for {loc['title']}: {e}")
            continue
        # Refresh this store's official aggregates every cycle, even when it had
        # no new reviews, so the showroom report's rating/total stay current.
        title = loc["title"]
        try:
            await chatwoot.upsert_review_store_stat(
                _store_label(title), title, summary.get("average_rating"),
                summary.get("total_review_count") or 0,
                location_id=loc["location_id"], **_listing_info.get(loc["location_id"], {}))
        except Exception as e:
            print(f"[reviews] store-stat upsert failed for {title}: {e}")
        for rv in reviews:
            rec = state.seen_record(rv["review_id"])
            if rec is not None:
                # Already seen — but was it EDITED? Compare Google's updateTime
                # to what we stored.
                stored = rec.get("update_time") or ""
                if not stored:
                    # Baseline unknown (seeded, or ingested before we tracked
                    # updateTime) → record the current one WITHOUT re-surfacing,
                    # so we don't fire a spurious edit for every old review.
                    state.mark_seen(rv["review_id"], rec.get("conversation_id") or 0,
                                    rv["reply_path"], rec.get("stars") or 0,
                                    replied=bool(rec.get("replied")),
                                    update_time=rv["update_time"])
                    continue
                if rv["update_time"] and rv["update_time"] != stored:
                    try:
                        await _ingest_edit(loc, rv, rec)
                        edit_count += 1
                    except Exception as e:
                        print(f"[reviews] edit re-surface failed ({rv['review_id']}): {e}")
                continue
            if cap and new_count >= cap:
                skipped_for_cap += 1
                continue
            try:
                await _ingest_review(loc, rv)
                new_count += 1
            except Exception as e:
                print(f"[reviews] ingest failed ({rv['review_id']}): {e}")
    if new_count or edit_count:
        msg = f"[reviews] ingested {new_count} new review(s), {edit_count} edited"
        if skipped_for_cap:
            msg += (f"; {skipped_for_cap} held back by "
                    f"REVIEWS_MAX_PER_SWEEP={cap} (next sweep)")
        print(msg)


async def run_forever():
    """Background loop. Boot-safe: logs and exits quietly if not configured."""
    if not config.GOOGLE_REVIEWS_ENABLED:
        print("[reviews] disabled (GOOGLE_REVIEWS_ENABLED not true) — poller not started")
        return
    if not (config.GOOGLE_CLIENT_ID and config.GOOGLE_REFRESH_TOKEN and config.REVIEWS_INBOX_ID):
        print("[reviews] missing Google creds or REVIEWS_INBOX_ID — poller not started")
        return
    state.init()
    print(f"[reviews] poller started · every {config.REVIEWS_POLL_INTERVAL_SECONDS}s")
    while True:
        try:
            await poll_once()
        except Exception as e:
            print(f"[reviews] poll sweep error: {e}")
        await asyncio.sleep(config.REVIEWS_POLL_INTERVAL_SECONDS)
