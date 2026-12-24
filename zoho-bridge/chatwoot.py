# Chatwoot Application API client. Add more methods here as needed.
# Docs: https://www.chatwoot.com/developers/api/

import re
import time
from typing import Optional

import httpx

import config


def _headers() -> dict:
    return {
        "api_access_token": config.CHATWOOT_API_TOKEN,
        "Content-Type":     "application/json",
    }


def _conv_url(conversation_id: int, suffix: str = "") -> str:
    return (
        f"{config.CHATWOOT_BASE_URL}/api/v1/accounts/{config.CHATWOOT_ACCOUNT_ID}"
        f"/conversations/{conversation_id}{suffix}"
    )


async def assign_team(conversation_id: int, team_id: int) -> dict:
    """Assign a team to a conversation. Idempotent — Chatwoot overwrites."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            _conv_url(conversation_id, "/assignments"),
            headers=_headers(),
            json={"team_id": team_id},
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot assign_team failed [{r.status_code}]: {r.text}")
        return r.json()


_teams_cache: dict[str, int] | None = None


async def find_team_id(name: str) -> int | None:
    """Resolve a Chatwoot team NAME → its id (case/space-insensitive), so a
    category can route to its own team without hard-coding numeric ids. The
    team list is small and stable, so it is cached for the process lifetime.
    Returns None when no team matches."""
    global _teams_cache
    if _teams_cache is None:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(_acct_url("/teams"), headers=_headers())
                teams = r.json() if r.status_code < 300 else []
            _teams_cache = {_norm_team(t.get("name")): int(t["id"])
                            for t in (teams or []) if t.get("id")}
        except Exception as e:
            print(f"[chatwoot] find_team_id list failed: {e}")
            return None
    return _teams_cache.get(_norm_team(name))


def _norm_team(name) -> str:
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


async def assign_agent(conversation_id: int, assignee_id: int) -> dict:
    """Assign a user to a conversation (agent mode takes ownership with the
    DurianAI login after an auto-send). Idempotent — Chatwoot overwrites."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            _conv_url(conversation_id, "/assignments"),
            headers=_headers(),
            json={"assignee_id": assignee_id},
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot assign_agent failed [{r.status_code}]: {r.text}")
        return r.json()


_profile_cache: dict | None = None


async def get_profile() -> dict:
    """The API token's own Chatwoot user (the DurianAI bot login) — cached
    for the process lifetime; {} on failure."""
    global _profile_cache
    if _profile_cache is None:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"{config.CHATWOOT_BASE_URL}/api/v1/profile",
                                     headers=_headers())
                _profile_cache = r.json() if r.status_code < 300 else {}
        except Exception:
            return {}
    return _profile_cache


async def ensure_label(title: str, color: str = "#1f93ff",
                       show_on_sidebar: bool = True) -> None:
    """Create a Label record for `title` if one doesn't exist yet.

    Conversation labels added via add_label are stored as taggings; they only
    show up in Settings → Labels and the conversation-filter pickers once a
    Label record also exists. The reviews poller calls this for its store /
    star labels so they're filterable. Idempotent: a 'title already taken'
    (422) response is treated as success.

    `show_on_sidebar=False` keeps the label out of the sidebar Labels list
    while still making it exist for the dropdown/filter pickers — used for the
    per-store labels, which we seed for every location (100+) and don't want
    cluttering the sidebar."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            f"{config.CHATWOOT_BASE_URL}/api/v1/accounts/"
            f"{config.CHATWOOT_ACCOUNT_ID}/labels",
            headers=_headers(),
            json={"title": title, "color": color, "show_on_sidebar": show_on_sidebar},
        )
        if r.status_code not in (200, 422):
            raise RuntimeError(f"Chatwoot ensure_label failed [{r.status_code}]: {r.text}")


async def add_label(conversation_id: int, label: str) -> dict:
    """Append a label to a conversation without removing existing ones."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            _conv_url(conversation_id, "/labels"),
            headers=_headers(),
        )
        existing = r.json().get("payload", []) if r.status_code < 300 else []
        if label in existing:
            return {"labels": existing}
        merged = existing + [label]
        r = await client.post(
            _conv_url(conversation_id, "/labels"),
            headers=_headers(),
            json={"labels": merged},
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot add_label failed [{r.status_code}]: {r.text}")
        return r.json()


async def remove_label(conversation_id: int, label: str) -> dict:
    """Remove a single label from a conversation, leaving the rest intact.
    No-op if the label isn't present."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            _conv_url(conversation_id, "/labels"),
            headers=_headers(),
        )
        existing = r.json().get("payload", []) if r.status_code < 300 else []
        if label not in existing:
            return {"labels": existing}
        kept = [l for l in existing if l != label]
        r = await client.post(
            _conv_url(conversation_id, "/labels"),
            headers=_headers(),
            json={"labels": kept},
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot remove_label failed [{r.status_code}]: {r.text}")
        return r.json()


# ── API-channel helpers (used by the Google Reviews ingest) ────────────────
# An API-channel inbox lets us push arbitrary external messages (reviews) in as
# conversations. Flow: create/find contact → create conversation → add message.

def _acct_url(suffix: str) -> str:
    return f"{config.CHATWOOT_BASE_URL}/api/v1/accounts/{config.CHATWOOT_ACCOUNT_ID}{suffix}"


async def list_canned_responses() -> list[dict]:
    """Return all canned responses as [{short_code, content}, ...].

    The Durian reply templates live here (seeded by setup_review_templates.py).
    The team edits them from the Chatwoot UI; the AI suggester reads them live
    at reply time, so a UI edit changes the AI's drafts with no code change.
    Returns [] on any failure (best-effort — the suggester falls back to a
    generic draft)."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(_acct_url("/canned_responses"), headers=_headers())
        if r.status_code >= 300:
            print(f"[chatwoot] list_canned_responses non-200 "
                  f"[{r.status_code}]: {r.text[:200]}")
            return []
        body = r.json()
        return body if isinstance(body, list) else body.get("payload", [])


async def upsert_review_store_stat(store_label: str, title: str, average_rating,
                                   total_review_count: int, location_id: str = "",
                                   vertical: str = "", store_type: str = "",
                                   store_name: str = "", store_id: str = "") -> None:
    """Push a showroom's official Google aggregates (average rating + total
    review count) to Chatwoot so the showroom report can render them. The
    endpoint upserts on (account, store_label). Best-effort: a stats push must
    never break polling, so non-2xx / errors are logged and swallowed."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                _acct_url("/google_review_store_stats"),
                headers=_headers(),
                json={"store_label": store_label, "title": title,
                      "average_rating": average_rating,
                      "total_review_count": total_review_count,
                      # The listing's Google id (stable across renames) and what
                      # it is in the Master store list — for the showroom report.
                      "location_id": location_id, "vertical": vertical,
                      "store_type": store_type, "store_name": store_name},
            )
            if r.status_code >= 300:
                print(f"[chatwoot] upsert_review_store_stat non-2xx "
                      f"[{r.status_code}]: {r.text[:200]}")
    except Exception as e:
        print(f"[chatwoot] upsert_review_store_stat error for {store_label}: {e}")


async def create_contact(name: str, identifier: str, inbox_id: int,
                         custom_attributes: dict | None = None,
                         email: str | None = None) -> tuple[int, str]:
    """Create (or return existing) a contact on an inbox. Returns (contact_id, source_id).
    `identifier` should be stable per reviewer so re-ingests don't duplicate.
    `email` is set for email-inbox contacts (needed so Chatwoot can actually
    send outbound mail from the resulting conversation)."""
    payload = {
        "inbox_id": inbox_id,
        "name": name or "Google user",
        "identifier": identifier,
        "custom_attributes": custom_attributes or {},
    }
    if email:
        payload["email"] = email
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(_acct_url("/contacts"), headers=_headers(), json=payload)
        # Chatwoot returns 422 if identifier already exists → look it up instead.
        if r.status_code == 422:
            s = await client.get(
                _acct_url("/contacts/search"), headers=_headers(),
                params={"q": identifier},
            )
            s.raise_for_status()
            hits = s.json().get("payload", [])
            if not hits:
                raise RuntimeError(f"Chatwoot contact 422 and no search hit for {identifier}")
            contact = hits[0]
            ci = (contact.get("contact_inboxes") or [{}])[0]
            return contact["id"], ci.get("source_id", "")
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot create_contact failed [{r.status_code}]: {r.text}")
        contact = r.json().get("payload", {}).get("contact", {})
        ci = (contact.get("contact_inboxes") or [{}])[0]
        return contact["id"], ci.get("source_id", "")


async def ensure_email_contact(inbox_id: int, email: str, name: str = "") -> tuple[int, str]:
    """(contact_id, source_id) of the contact with exactly this email address on
    this email inbox — the existing contact when there is one (Chatwoot allows
    one contact per email), created only when missing."""
    email = (email or "").strip().lower()
    async with httpx.AsyncClient(timeout=15) as client:
        contact = None
        s = await client.get(_acct_url("/contacts/search"), headers=_headers(),
                             params={"q": email})
        if s.status_code < 300:
            payload = (s.json() or {}).get("payload")
            if isinstance(payload, dict):
                payload = payload.get("contacts")
            contact = next((c for c in payload or [] if isinstance(c, dict)
                            and (c.get("email") or "").strip().lower() == email), None)
        if contact is None:
            r = await client.post(_acct_url("/contacts"), headers=_headers(), json={
                "inbox_id": inbox_id, "name": name or email, "email": email})
            if r.status_code >= 300:
                raise RuntimeError(f"Chatwoot create contact failed [{r.status_code}]: {r.text[:300]}")
            contact = (r.json().get("payload") or {}).get("contact") or {}
        for ci in contact.get("contact_inboxes") or []:
            if str((ci.get("inbox") or {}).get("id") or ci.get("inbox_id")) == str(inbox_id):
                return contact["id"], ci.get("source_id") or ""
        r = await client.post(_acct_url(f"/contacts/{contact['id']}/contact_inboxes"),
                              headers=_headers(), json={"inbox_id": inbox_id, "source_id": email})
        if r.status_code >= 300 and r.status_code != 422:
            raise RuntimeError(f"Chatwoot contact_inbox failed [{r.status_code}]: {r.text[:300]}")
        source_id = ((r.json() or {}).get("source_id") if r.status_code < 300 else "") or email
        return contact["id"], source_id


async def create_conversation(source_id: str, inbox_id: int, contact_id: int,
                              additional_attributes: dict | None = None,
                              custom_attributes: dict | None = None) -> int:
    payload = {
        "source_id": source_id,
        "inbox_id": inbox_id,
        "contact_id": contact_id,
        "additional_attributes": additional_attributes or {},
        "custom_attributes": custom_attributes or {},
    }
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(_acct_url("/conversations"), headers=_headers(), json=payload)
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot create_conversation failed [{r.status_code}]: {r.text}")
        return r.json()["id"]


async def create_message(conversation_id: int, content: str,
                         message_type: str = "incoming", private: bool = False,
                         content_attributes: dict | None = None) -> dict:
    payload = {
        "content": content,
        "message_type": message_type,
        "private": private,
    }
    if content_attributes:
        payload["content_attributes"] = content_attributes
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            _conv_url(conversation_id, "/messages"), headers=_headers(), json=payload
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot create_message failed [{r.status_code}]: {r.text}")
        return r.json()


async def create_message_with_files(conversation_id: int, content: str,
                                    files: list[tuple[str, bytes, str]],
                                    message_type: str = "incoming",
                                    private: bool = False) -> dict:
    """create_message with attachments — one bubble carrying every file. Each
    file is (filename, bytes, content_type). Multipart: token header ONLY +
    string flags (see send_image_bytes)."""
    data = {"content": content, "message_type": message_type,
            "private": "true" if private else "false"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            _conv_url(conversation_id, "/messages"),
            headers={"api_access_token": config.CHATWOOT_API_TOKEN},
            data=data, files=[("attachments[]", f) for f in files])
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot create_message_with_files failed [{r.status_code}]: {r.text[:300]}")
        return r.json()


async def send_interactive_buttons(conversation_id: int, content: str,
                                   buttons: list[dict]) -> dict:
    """Send a WhatsApp interactive message — reply buttons (≤3 items) or a list
    (>3). Chatwoot's whatsapp_cloud service renders content_type 'input_select'
    as native WhatsApp buttons/list, and the customer's tap comes back as an
    incoming message carrying the chosen item's value/title.
    buttons = [{"title": <shown, ≤20 chars>, "value": <id we match on>}, ...].
    """
    payload = {
        "content": content,
        "message_type": "outgoing",
        "content_type": "input_select",
        "content_attributes": {"items": buttons},
    }
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            _conv_url(conversation_id, "/messages"), headers=_headers(), json=payload)
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot interactive send failed [{r.status_code}]: {r.text}")
        return r.json()


async def get_offers() -> list[dict]:
    """All promotional offers (the admin manages them; the bot filters to the
    live ones). Best-effort — [] on any failure so a greeting never breaks."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(_acct_url("/offers"), headers=_headers())
            if r.status_code >= 300:
                return []
            body = r.json()
            offers = body if isinstance(body, list) else (body.get("payload") or [])
            # The offers serializer builds image_url with url_for, which
            # yields a PATH (/rails/active_storage/…) — absolutize against
            # the internal base so the image download works.
            for o in offers:
                u = (o.get("image_url") or "").strip()
                if u.startswith("/"):
                    o["image_url"] = config.CHATWOOT_BASE_URL.rstrip("/") + u
            return offers
    except Exception as e:
        print(f"[chatwoot] get_offers failed: {e}")
        return []


async def send_offer_message(conversation_id: int, caption: str,
                             image_url: str, link: str = "") -> dict | None:
    """Send an offer as TWO outgoing messages — the image, then the caption — so
    it delivers cleanly on Instagram/Facebook. A single message carrying both an
    attachment and text is delivered by Meta as two sends (two message ids), but
    Chatwoot stores only one source_id, so the attachment's echo isn't deduped
    and shows as a phantom duplicate image in the agent view. Splitting keeps
    each message to a single id. `link`, when set, is appended to the caption so
    the customer can tap through to the offer page. Best-effort; None on failure."""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            img = await client.get(image_url, headers=_headers())
            if img.status_code >= 300:
                print(f"[chatwoot] offer image fetch failed [{img.status_code}]")
                return None
            ctype = img.headers.get("content-type", "image/jpeg")
            files = {"attachments[]": ("offer", img.content, ctype)}
            data = {"message_type": "outgoing", "private": "false"}
            # Token header ONLY: _headers() forces Content-Type
            # application/json, which overrides httpx's multipart boundary —
            # Rails then JSON-parses the multipart body and 400s empty.
            r = await client.post(_conv_url(conversation_id, "/messages"),
                                  headers={"api_access_token":
                                           config.CHATWOOT_API_TOKEN},
                                  data=data, files=files)
            if r.status_code >= 300:
                print(f"[chatwoot] send_offer_message (image) failed [{r.status_code}]: {r.text[:200]}")
                return None
            text = "\n".join(t for t in ((caption or "").strip(), (link or "").strip()) if t)
            if text:
                await client.post(
                    _conv_url(conversation_id, "/messages"), headers=_headers(),
                    json={"content": text, "message_type": "outgoing", "private": False})
            return r.json()
    except Exception as e:
        print(f"[chatwoot] send_offer_message error: {e}")
        return None


async def send_image_bytes(conversation_id: int, caption: str,
                           content: bytes,
                           ctype: str = "image/png") -> dict | None:
    """Send an in-memory image (e.g. a generated room preview) + caption as
    two messages — same split as send_offer_message, same phantom-echo
    reason. Best-effort; None on failure."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            files = {"attachments[]": ("preview.png", content, ctype)}
            data = {"message_type": "outgoing", "private": "false"}
            # Token header ONLY — see send_offer_message: a JSON Content-Type
            # on a multipart POST makes Rails 400 empty.
            r = await client.post(_conv_url(conversation_id, "/messages"),
                                  headers={"api_access_token":
                                           config.CHATWOOT_API_TOKEN},
                                  data=data, files=files)
            if r.status_code >= 300:
                print(f"[chatwoot] send_image_bytes failed "
                      f"[{r.status_code}]: {r.text[:200]}")
                return None
            if (caption or "").strip():
                await client.post(
                    _conv_url(conversation_id, "/messages"), headers=_headers(),
                    json={"content": caption.strip(),
                          "message_type": "outgoing", "private": False})
            return r.json()
    except Exception as e:
        print(f"[chatwoot] send_image_bytes error: {e}")
        return None


async def toggle_status(conversation_id: int, status: str,
                        snoozed_until: str | None = None) -> dict:
    """status ∈ {open, resolved, pending, snoozed}.

    When status='snoozed', Chatwoot moves the conversation to the Snoozed
    tab (separate from Resolved — so spam doesn't pollute Resolved-tab
    reports). `snoozed_until` controls auto-reopen:
      None  → snooze until the customer next replies (best for spam)
      ISO ts → snooze until that timestamp
    """
    payload: dict = {"status": status}
    if status == "snoozed":
        payload["snoozed_until"] = snoozed_until
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            _conv_url(conversation_id, "/toggle_status"),
            headers=_headers(), json=payload,
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot toggle_status failed [{r.status_code}]: {r.text}")
        return r.json()


async def get_contact_conversations(contact_id: int) -> list[dict]:
    """Return the list of conversations belonging to a contact. Used by the
    spam classifier as a tiebreaker for low-confidence verdicts — a contact
    with prior non-spam conversations is more likely to be a real customer.

    Returns empty list on any failure (best-effort: better to over-classify
    than to crash the webhook)."""
    if not contact_id:
        return []
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            _acct_url(f"/contacts/{contact_id}/conversations"),
            headers=_headers(),
        )
        if r.status_code >= 300:
            print(
                f"[chatwoot] get_contact_conversations({contact_id}) non-200 "
                f"[{r.status_code}]: {r.text[:200]}"
            )
            return []
        body = r.json()
        if isinstance(body, list):
            return body
        return body.get("payload") or body.get("data") or []


async def search_snoozed_spam_since(since_iso: str = "") -> list[dict]:
    """Return SNOOZED conversations carrying a 'spam' label, used by the
    /spam-digest endpoint to build the daily review summary.

    `since_iso` is applied as a CLIENT-SIDE filter on each conversation's
    `last_activity_at`. Chatwoot's GET /conversations does not document a
    server-side `updated_within` filter, and earlier review feedback flagged
    that passing it as a query param was a silent no-op. We post-filter
    here so the digest stays bounded by time even on long-lived accounts.
    """
    since_ts: float = 0.0
    if since_iso:
        try:
            # Accept both `2026-06-03T07:00:00Z` and `+00:00` shapes.
            from datetime import datetime as _dt
            since_ts = _dt.fromisoformat(
                since_iso.replace("Z", "+00:00")
            ).timestamp()
        except (ValueError, TypeError):
            since_ts = 0.0

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(
            _acct_url("/conversations"),
            headers=_headers(),
            params={"status": "snoozed", "labels": "spam"},
        )
        if r.status_code >= 300:
            print(
                f"[chatwoot] search_snoozed_spam non-200 [{r.status_code}]: "
                f"{r.text[:200]}"
            )
            return []
        body = r.json()
        payload = body.get("data") or body
        if isinstance(payload, dict):
            payload = payload.get("payload") or []

        out = []
        for c in payload:
            labels = {(l or "").lower() for l in (c.get("labels") or [])}
            if "spam" not in labels:
                continue
            if since_ts:
                # last_activity_at is a unix epoch number in Chatwoot
                last_ts = c.get("last_activity_at") or 0
                try:
                    last_ts = float(last_ts)
                except (TypeError, ValueError):
                    last_ts = 0
                if last_ts < since_ts:
                    continue
            out.append(c)
        return out


async def list_deal_conversations(max_age_days: int = 90, max_pages: int = 40) -> list[dict]:
    """Conversations tagged `deal-created` that carry a `crm_deal_id`, active within
    max_age_days (0 = no cap). Pages across all statuses. Used by the daily deal-
    stage sweep. Deduped by conversation id."""
    cutoff = time.time() - max_age_days * 86400 if max_age_days else 0
    out: list[dict] = []
    seen: set = set()
    async with httpx.AsyncClient(timeout=20) as client:
        for status in ("open", "resolved", "pending", "snoozed"):
            for page in range(1, max_pages + 1):
                r = await client.get(
                    _acct_url("/conversations"), headers=_headers(),
                    params={"status": status, "labels": "deal-created", "page": page},
                )
                if r.status_code >= 300:
                    print(f"[chatwoot] list_deal_conversations non-200 [{r.status_code}]: {r.text[:200]}")
                    break
                payload = r.json().get("data") or {}
                payload = payload.get("payload") if isinstance(payload, dict) else []
                if not payload:
                    break
                for c in payload:
                    cid = c.get("id")
                    attrs = c.get("custom_attributes") or {}
                    if cid in seen or not attrs.get("crm_deal_id"):
                        continue
                    if cutoff and float(c.get("last_activity_at") or 0) < cutoff:
                        continue
                    seen.add(cid)
                    out.append(c)
    return out


# ── Zoho-ticket surfacing helpers (used by the bridge to make Zoho Desk
#    tickets visible in the Chatwoot dashboard after creation) ────────────
async def post_private_note(conversation_id: int, content: str) -> dict:
    """Add a private (agent-only) note to the conversation.
    Used to surface Zoho ticket creation as a visible bubble in the chat thread."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            _conv_url(conversation_id, "/messages"),
            headers=_headers(),
            json={"content": content, "message_type": "outgoing", "private": True},
        )
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot post_private_note failed [{r.status_code}]: {r.text}"
            )
        return r.json()


async def post_private_note_media(conversation_id: int, content: str,
                                  media: bytes, filename: str,
                                  ctype: str) -> dict | None:
    """Add a private (agent-only) note with one attachment — caption + file in a
    single note bubble. Used to show an incoming lead's WhatsApp-ad creative to
    the agent. Best-effort; None on failure (caller falls back to a text note)."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            files = {"attachments[]": (filename, media, ctype)}
            # Multipart: token header ONLY + string 'true' (see send_image_bytes).
            data = {"content": content, "message_type": "outgoing", "private": "true"}
            r = await client.post(
                _conv_url(conversation_id, "/messages"),
                headers={"api_access_token": config.CHATWOOT_API_TOKEN},
                data=data, files=files)
            if r.status_code >= 300:
                print(f"[chatwoot] post_private_note_media failed "
                      f"[{r.status_code}]: {r.text[:200]}")
                return None
            return r.json()
    except Exception as e:
        print(f"[chatwoot] post_private_note_media error: {e}")
        return None


async def send_outgoing_message(conversation_id: int,
                                content: str,
                                to_emails:  Optional[str] = None,
                                cc_emails:  Optional[str] = None,
                                bcc_emails: Optional[str] = None,
                                content_attributes: Optional[dict] = None,
                                email_html: Optional[str] = None) -> dict:
    """Send a real customer-facing outgoing message on the conversation.
    Uses Chatwoot's existing outbound email channel — no new SMTP creds
    needed.

    All three address fields are COMMA-SEPARATED STRINGS (not arrays);
    Chatwoot's MessageBuilder rejects arrays with a cryptic
    `undefined method 'gsub' for an instance of Array` 422. Pass None
    (or empty) to omit a field.

    `to_emails` is the key field for forwarding: when set, the email
    goes there instead of the conversation's contact. The conversation
    stays linked to the original contact for audit but the actual
    recipient is overridden. This is how the action layer routes a
    forward-category email to a department address without spinning up
    a new conversation."""
    payload: dict = {
        "content":      content,
        "message_type": "outgoing",
        "private":      False,
    }
    if to_emails:  payload["to_emails"]  = to_emails
    if cc_emails:  payload["cc_emails"]  = cc_emails
    if bcc_emails: payload["bcc_emails"] = bcc_emails
    # The email's HTML body; `content` stays its text version (and what ORM's
    # reports read). Without it Chatwoot renders `content` itself.
    if email_html: payload["email_html_content"] = email_html
    if content_attributes:
        payload["content_attributes"] = content_attributes

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            _conv_url(conversation_id, "/messages"),
            headers=_headers(),
            json=payload,
        )
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot send_outgoing_message failed [{r.status_code}]: {r.text}"
            )
        return r.json()


async def send_email_with_attachment(conversation_id: int, content: str,
                                     to_emails: str, filename: str,
                                     data: bytes, ctype: str,
                                     cc_emails: Optional[str] = None) -> dict:
    """Send an outbound email (through an email-channel conversation) with ONE
    file attached — e.g. a conversation transcript PDF forwarded to a team. Like
    send_outgoing_message it overrides the recipient via `to_emails`, but the
    attachment forces a multipart POST (string flags, token-only header — a JSON
    Content-Type on multipart makes Rails 400; see send_image_bytes). The email
    subject rides on the conversation's `mail_subject` (set at create_conversation)."""
    return await send_email_with_attachments(
        conversation_id, content, to_emails, [(filename, data, ctype)],
        cc_emails=cc_emails)


async def send_email_with_attachments(conversation_id: int, content: str,
                                      to_emails: str,
                                      files: list[tuple[str, bytes, str]],
                                      cc_emails: Optional[str] = None,
                                      bcc_emails: Optional[str] = None) -> dict:
    """send_email_with_attachment for several files — each (filename, bytes,
    content_type), all on the one email."""
    form: dict = {"content": content, "message_type": "outgoing",
                  "private": "false", "to_emails": to_emails}
    if cc_emails:
        form["cc_emails"] = cc_emails
    if bcc_emails:
        form["bcc_emails"] = bcc_emails
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            _conv_url(conversation_id, "/messages"),
            headers={"api_access_token": config.CHATWOOT_API_TOKEN},
            data=form, files=[("attachments[]", f) for f in files])
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot send_email_with_attachment failed [{r.status_code}]: {r.text[:300]}")
        return r.json()


async def get_conversation(conversation_id: int) -> dict:
    """Fetch the full conversation JSON. Caller usually only needs
    `custom_attributes`, but returning the whole payload keeps the helper
    reusable. Raises on non-2xx — callers should wrap if they want
    best-effort semantics."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(_conv_url(conversation_id), headers=_headers())
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot get conversation failed [{r.status_code}]: {r.text}"
            )
        return r.json() or {}


_INBOX_NAMES: dict[int, str] = {}


async def get_inbox_name(inbox_id) -> str:
    """The inbox's display name for an inbox id (cached account-wide). Needed
    because a conversation payload carries only the channel TYPE ('Instagram'),
    not the inbox NAME — so without this, IG sub-accounts (doors / furniture /
    FHC) are indistinguishable. '' on failure (caller falls back)."""
    try:
        iid = int(inbox_id)
    except (TypeError, ValueError):
        return ""
    if iid in _INBOX_NAMES:
        return _INBOX_NAMES[iid]
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{config.CHATWOOT_BASE_URL}/api/v1/accounts/"
                f"{config.CHATWOOT_ACCOUNT_ID}/inboxes", headers=_headers())
            if r.status_code < 300:
                for ib in (r.json() or {}).get("payload") or []:
                    if ib.get("id") is not None:
                        _INBOX_NAMES[int(ib["id"])] = ib.get("name") or ""
    except Exception as e:  # noqa: BLE001
        print(f"[chatwoot] get_inbox_name({inbox_id}) failed: {e}")
    return _INBOX_NAMES.get(iid, "")


async def get_conversation_messages_raw(conversation_id: int,
                                        max_pages: int = 10) -> list[dict]:
    """Like get_conversation_messages but RETAINS private notes — needed by
    the template-suggestion dedup check (the card is a private note, so the
    filtered helper hides it from the dedup logic). Oldest-first. Returns []
    on any failure.

    Chatwoot pages this endpoint at 20 messages (newest page first) — the
    old single fetch silently dropped everything older than the last 20, so
    a phone given early in a long conversation was invisible to the agent.
    Walks back with `?before=<oldest id>` until the conversation start (or
    max_pages, a runaway guard: 200 messages)."""
    try:
        out: list[dict] = []
        before = None
        async with httpx.AsyncClient(timeout=15) as client:
            for _ in range(max_pages):
                params = {"before": before} if before else None
                r = await client.get(_conv_url(conversation_id, "/messages"),
                                     headers=_headers(), params=params)
                if r.status_code >= 300:
                    break
                body = r.json() or {}
                payload = body.get("payload")
                if payload is None:
                    payload = (body.get("data") or {}).get("payload") or []
                page = payload or []
                if not page:
                    break
                out = page + out
                if len(page) < 20:
                    break
                oldest = min(int(m.get("id") or 0) for m in page)
                if not oldest or oldest == before:
                    break
                before = oldest
        seen, dedup = set(), []
        for m in out:                       # pages can overlap on the boundary
            if m.get("id") in seen:
                continue
            seen.add(m.get("id"))
            dedup.append(m)
        return sorted(dedup, key=lambda m: int(m.get("id") or 0))
    except Exception as e:  # noqa: BLE001
        print(f"[chatwoot] get messages (raw) error for conv {conversation_id}: {e}")
        return []


async def get_conversation_messages(conversation_id: int) -> list[dict]:
    """The conversation's real customer/agent messages, oldest-first — the
    WHOLE thread, not just the latest page.

    Webhook payloads carry only a sparse `messages` array, so callers pull the
    transcript here. Chatwoot pages the endpoint at 20 rows (private notes and
    activity rows included), so a single fetch silently dropped everything
    older than the last 20 — in a busy ORM thread even the customer's original
    email — and forwards / ticket / deal context went out partial. This walks
    every page (get_conversation_messages_raw) and then drops the noise:
    private notes (the bridge's own cards / "🎫 ticket created" notes) and
    activity rows (message_type 2), keeping incoming 0 / outgoing 1.

    Returns [] on any failure (best-effort — callers fall back to whatever
    the payload had)."""
    return [
        m for m in await get_conversation_messages_raw(conversation_id)
        if not m.get("private")
        and m.get("message_type") in (0, 1, "incoming", "outgoing")
    ]


async def merge_custom_attributes(conversation_id: int, attrs: dict) -> dict:
    """Merge keys into the conversation's `custom_attributes` JSONB column.

    The fork's custom_attributes endpoint MERGES server-side (a key set to
    null is deleted), so this is a single atomic POST — no read-modify-write,
    no race with concurrent writers. (The old GET-merge-POST here, combined
    with the endpoint's original replace semantics, is what let partial
    frontend writes wipe bridge-written attributes.)"""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            _conv_url(conversation_id, "/custom_attributes"),
            headers=_headers(),
            json={"custom_attributes": attrs},
        )
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot post custom_attributes failed [{r.status_code}]: {r.text}"
            )
        return r.json()


# ── Contacts (agent-mode customer profile storage) ──────────────────────────

async def get_contact(contact_id: int) -> dict:
    """The full contact record — custom_attributes carries `durian_profile`."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(_acct_url(f"/contacts/{contact_id}"), headers=_headers())
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot get contact failed [{r.status_code}]: {r.text[:200]}")
        return (r.json() or {}).get("payload") or {}


async def update_contact_attributes(contact_id: int, custom_attributes: dict) -> dict:
    """Write contact custom_attributes keys (Chatwoot merges top-level keys on
    PUT contacts/:id when only custom_attributes is sent)."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.put(_acct_url(f"/contacts/{contact_id}"),
                             headers=_headers(),
                             json={"custom_attributes": custom_attributes})
        if r.status_code >= 300:
            raise RuntimeError(f"Chatwoot update contact failed [{r.status_code}]: {r.text[:200]}")
        return r.json() or {}


async def update_contact_name(contact_id: int, name: str) -> dict:
    """Replace a generated web-widget contact name with the name the customer
    supplied in the FHC flow. Kept separate from custom-attribute writes so a
    failed profile rename can never lose the flow state."""
    clean_name = (name or "").strip()[:80]
    if not clean_name:
        return {}
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.put(
            _acct_url(f"/contacts/{contact_id}"),
            headers=_headers(),
            json={"name": clean_name},
        )
        if r.status_code >= 300:
            raise RuntimeError(
                f"Chatwoot update contact name failed [{r.status_code}]: "
                f"{r.text[:200]}"
            )
        return r.json() or {}


async def search_contacts(query: str) -> list[dict]:
    """Contact search (name / email / phone / identifier) — used by profile
    soft-linking to find other identities carrying the same phone/email."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(_acct_url("/contacts/search"),
                             headers=_headers(), params={"q": query})
        if r.status_code >= 300:
            print(f"[chatwoot] contact search failed [{r.status_code}]")
            return []
        payload = (r.json() or {}).get("payload")
        # The fork's search is an omnisearch: payload is a dict of result
        # groups; plain contact-search forks return the list directly.
        if isinstance(payload, dict):
            payload = payload.get("contacts")
        return [c for c in (payload or []) if isinstance(c, dict)]


# ── WhatsApp template sends for CRM automation (crm_automation.py) ────────────

def _digits(phone) -> str:
    return re.sub(r"\D", "", str(phone or ""))


async def ensure_whatsapp_conversation(inbox_id: int, phone_digits: str,
                                       name: str = "") -> tuple[int, int]:
    """(contact_id, conversation_id) for this WhatsApp number in this inbox —
    reusing the customer's existing contact and their latest conversation there
    (so the history stays in one thread), creating only what's missing.
    `phone_digits` is the full number with country code, no '+'."""
    async with httpx.AsyncClient(timeout=15) as client:
        contact = None
        s = await client.get(_acct_url("/contacts/search"), headers=_headers(),
                             params={"q": phone_digits})
        if s.status_code < 300:
            payload = (s.json() or {}).get("payload")
            if isinstance(payload, dict):
                payload = payload.get("contacts")
            for c in payload or []:
                if isinstance(c, dict) and _digits(c.get("phone_number")) == phone_digits:
                    contact = c
                    break
        if contact is None:
            r = await client.post(_acct_url("/contacts"), headers=_headers(), json={
                "inbox_id": inbox_id, "name": name or f"+{phone_digits}",
                "phone_number": f"+{phone_digits}"})
            if r.status_code >= 300:
                raise RuntimeError(f"Chatwoot create contact failed [{r.status_code}]: {r.text[:300]}")
            contact = (r.json().get("payload") or {}).get("contact") or {}
        contact_id = contact["id"]
        source_id = ""
        for ci in contact.get("contact_inboxes") or []:
            if str((ci.get("inbox") or {}).get("id") or ci.get("inbox_id")) == str(inbox_id):
                source_id = ci.get("source_id") or ""
        if not source_id:
            r = await client.post(_acct_url(f"/contacts/{contact_id}/contact_inboxes"),
                                  headers=_headers(),
                                  json={"inbox_id": inbox_id, "source_id": phone_digits})
            if r.status_code >= 300 and r.status_code != 422:
                raise RuntimeError(f"Chatwoot contact_inbox failed [{r.status_code}]: {r.text[:300]}")
            source_id = phone_digits
    convs = [c for c in await get_contact_conversations(contact_id)
             if str(c.get("inbox_id")) == str(inbox_id)]
    if convs:
        convs.sort(key=lambda c: (c.get("status") in ("open", "pending"),
                                  c.get("last_activity_at") or c.get("timestamp") or 0),
                   reverse=True)
        return contact_id, int(convs[0]["id"])
    return contact_id, await create_conversation(source_id, inbox_id, contact_id)


async def latest_whatsapp_consent(contact_id: int, inbox_id: int) -> str:
    """The contact's latest marketing consent status in this inbox
    ("OPTED_IN" / "OPTED_OUT"), or "" when none is recorded. A STOP reply is
    recorded as OPTED_OUT by Chatwoot's consent capture."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(_acct_url("/whatsapp_consents"), headers=_headers(),
                             params={"inbox_id": inbox_id, "contact_id": contact_id})
    if r.status_code >= 300:
        raise RuntimeError(f"Chatwoot consents read failed [{r.status_code}]")
    rows = r.json() if isinstance(r.json(), list) else (r.json() or {}).get("payload") or []
    return str((rows[0] or {}).get("status") or "") if rows else ""


async def list_whatsapp_templates(inbox_id: int) -> list[dict]:
    """The WhatsApp templates synced into the ORM for this inbox."""
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(_acct_url("/whatsapp_templates"), headers=_headers(),
                             params={"inbox_id": inbox_id})
    if r.status_code >= 300:
        raise RuntimeError(f"Chatwoot templates read failed [{r.status_code}]")
    body = r.json()
    return body if isinstance(body, list) else (body or {}).get("payload") or []


async def send_template_message(conversation_id: int, content: str,
                                template_params: dict) -> dict:
    """An outgoing WhatsApp TEMPLATE message in the conversation — Chatwoot's own
    template sender fills it (works outside the 24-hour window)."""
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(_conv_url(conversation_id, "/messages"), headers=_headers(),
                              json={"content": content, "message_type": "outgoing",
                                    "private": False, "template_params": template_params})
    if r.status_code >= 300:
        raise RuntimeError(f"Chatwoot template send failed [{r.status_code}]: {r.text[:300]}")
    return r.json()
