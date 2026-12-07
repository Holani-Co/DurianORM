# OpenAI-backed team classifier. One LLM call → one team name.
# Falls back to 'support' on any error so a model hiccup never blocks routing.

import json

import config
from llm_client import client

VALID_TEAMS = {"legal", "marketing", "hr", "support"}

# Map an email-type classifier escalation_signal → team_key.
# When the email-type classifier (classify_email_type) returns a non-"none"
# escalation_signal, this mapping is the SOURCE OF TRUTH for routing — the
# general `classify()` LLM call is skipped entirely. Rationale documented at
# the use-site in main.handle_message_created; short version: keeps the
# routing team and the Zoho-ticket team consistent (incident: a copyright
# legal notice was correctly flagged as legal_or_compliance for ticket
# escalation but the standalone team classifier misrouted it to HR because
# the body mentioned "professional models" and "personality rights").
#
# Keep keys in lockstep with classifier.ESCALATION_SIGNALS_VALID. If a new
# signal is ever added there without an entry here, signal-based routing
# silently falls back to the general classifier for that signal — not
# wrong, but loses the consistency benefit.
ESCALATION_SIGNAL_TEAM = {
    "legal_or_compliance": "legal",
    "hr_sensitive":        "hr",
    # Financial disputes (chargebacks, refund battles) are handled by
    # support today — there's no dedicated finance team. Re-map here when
    # one is added without touching main.py.
    "financial_dispute":   "support",
    "brand_or_contract":   "marketing",
}

# Tightened team-routing prompt. Used ONLY as fallback when the email-type
# classifier returned escalation_signal="none" (i.e. the message has no
# strong domain signal). The previous shorter prompt occasionally tripped
# on legal notices that mentioned "models" / "staff" / "complaints" and
# misrouted them to HR — fixed by:
#   1. Explicitly listing the strong legal markers (Act/Section citations,
#      "demand for compensation", advocate/law-firm sender).
#   2. Disambiguating that HR only covers OUR staff/employees — a legal
#      notice that mentions third-party models in copyright context is
#      NOT HR.
#   3. Adding 2 worked examples (one legal, one HR) so the model sees the
#      distinction concretely.
SYSTEM_PROMPT = """\
You are a routing classifier for IComics / kisnemanga (a manga & comics store).
Read the customer's first message and assign it to EXACTLY ONE team.

Teams:
- legal     → ANY communication from a lawyer / attorney / advocate / law firm.
              Legal notices, demand letters, cease-and-desist, copyright /
              DMCA / IP infringement claims, lawsuits, GDPR / privacy /
              data-protection complaints, regulator contact, takedowns,
              contract disputes. KEY MARKERS: citations of legal Acts or
              Sections, "demand for compensation/damages", "without prejudice",
              advocate signature, law-firm letterhead, threats of legal action.
              ⚠️  If a legal notice mentions models, employees, contributors
              or "personality rights" in the context of copyright or
              infringement, it is STILL legal, not HR.
- marketing → Genuine business outreach: paid collaborations, sponsorships,
              influencer / PR inquiries, brand partnerships, press queries.
- hr        → JOB APPLICATIONS to work at our company, recruitment, internship
              requests, complaints SPECIFICALLY about OUR staff / employees /
              agents. ⚠️  This is for employment-style matters only — NOT
              for any message that happens to mention people, models, or
              "complaints" in a non-employment context.
- support   → DEFAULT. Orders, products, returns, shipping, refunds, general
              questions, anything else that isn't clearly one of the above.

Examples:
- "We act on behalf of ImagesBazaar... Section 51 of the Copyright Act 1957
  was violated... demand payment of ₹6,36,000 within 7 days." → legal
- "Hi, I'd like to apply for the SEO Manager role advertised on your site." → hr

Respond with EXACTLY ONE word, lowercase: legal | marketing | hr | support
No explanation. No punctuation. Just the word.
"""


async def classify(message_content: str, inbox_name: str = "",
                    lf_parent: dict = None) -> str:
    """Return one of: legal, marketing, hr, support. Always returns a valid value."""
    if not message_content or not message_content.strip():
        return "support"

    user_msg = f"[Inbox: {inbox_name}]\n{message_content}" if inbox_name else message_content

    try:
        r = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=0,
            max_tokens=5,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user",   "content": user_msg},
            ],
            name="team-classification",
            metadata={
                "inbox": inbox_name or "unknown",
                "langfuse_tags": ["classifier"],
            },
            **(lf_parent or {}),
        )
        raw = r.choices[0].message.content.strip().lower()
        # Strip trailing punctuation just in case
        raw = raw.rstrip(".!?,;:")
        return raw if raw in VALID_TEAMS else "support"
    except Exception as e:
        print(f"[classifier] ERROR ({type(e).__name__}): {e} — falling back to 'support'")
        return "support"


# ── Email-type classifier ────────────────────────────────────────────────
#
# Single LLM call that returns FOUR things at once:
#   1. label             — gmail-style intent (legitimate/promotional/automated/spam)
#   2. confidence        — 1-10 self-rated certainty for the label
#   3. escalation_signal — domain-bucketed risk flag (or "none")
#   4. escalation_reason — short human-readable explanation for the signal
#
# Folding escalation into THIS call (instead of hand-maintaining keyword
# lists or making a second LLM call) is the answer to the "manual regex
# matching, can we use AI?" question. The model already sees the full
# message + sender context; one extra JSON field per response is free.
# Compared to a keyword list it:
#   * catches paraphrases ("I'm thinking of leaving" vs. "resignation")
#   * speaks every language the underlying model speaks
#   * survives typos and emoji
#   * leaves an auditable `escalation_reason` (vs. "matched 'salary'")
# Text normalization (zoho._clean_search_query) stays regex — deterministic,
# free, and AI there would only add latency.

EMAIL_TYPE_VALID = {"legitimate", "promotional", "automated", "spam"}

# Valid escalation buckets — keep this in sync with main._should_create_zoho_ticket.
# 'none' means "ordinary message, no escalation"; anything else triggers a
# Zoho Desk ticket regardless of which team the conversation is routed to.
ESCALATION_SIGNALS_VALID = {
    "none",
    "legal_or_compliance",   # legal notices, GDPR, DMCA, lawsuits, regulator contact
    "hr_sensitive",          # resignation intent, harassment, discrimination, exit
    "financial_dispute",     # refund disputes, chargebacks, fraud, unauthorized charges
    "brand_or_contract",     # paid collabs, sponsorships, partnership/licensing deals
}

EMAIL_TYPE_SYSTEM_PROMPT = """\
You are classifying inbound customer-support messages.

For each message, return FOUR fields:
  1. label             — message intent (one of: legitimate, promotional, automated, spam)
  2. confidence        — integer 1-10, self-rated certainty for `label`
  3. escalation_signal — risk bucket requiring a formal ticket (one of the
                         escalation values listed below; "none" if not applicable)
  4. escalation_reason — short (≤100 chars) plain-English explanation of the
                         escalation_signal (or empty string when "none")

── LABEL definitions ────────────────────────────────────────────────────
- legitimate   → DEFAULT. A real human asking a question, raising an issue,
                 making a request, or having a conversation. Examples: order
                 questions, refund requests, complaints, feedback, collab
                 inquiries from a real person, legal notices, job applications.
- promotional  → Marketing / sales emails. Newsletters, offers, "limited-time
                 discount", "Black Friday sale", template influencer pitches,
                 unsolicited sales outreach, bulk PR blasts.
- automated    → Machine-generated notifications: shipping confirmations,
                 receipts / invoices, OTP codes, "Your order has shipped",
                 security alerts, calendar invites, system bounces, no-reply
                 system mail.
- spam         → Phishing, scams, "Nigerian prince" / inheritance, crypto
                 pumps, obvious bulk junk, fake "act now or lose access"
                 pressure. If in doubt between promotional and spam, choose
                 promotional — only label spam with HIGH CONFIDENCE (≥8).

── CONFIDENCE rubric (be honest, not generous) ──────────────────────────
- 10  = textbook example, would bet money on this
-  8-9 = clear signal, only edge cases would flip the label
-  6-7 = leaning this way but the message has some ambiguity
-  4-5 = could plausibly be 1-2 other labels
-  1-3 = genuinely unclear, defaulting

Default `label` to 'legitimate' when uncertain — false-positives cost real customers.

── ESCALATION_SIGNAL options (pick exactly one) ─────────────────────────
- none                 → DEFAULT. Routine message, no formal ticket needed.
- legal_or_compliance  → Legal notices, regulatory complaints (GDPR / CCPA),
                         copyright / DMCA, lawsuits, attorney contact,
                         government / consumer-protection inquiries, BBB.
- hr_sensitive         → Resignation intent ("I'm leaving", "my last day"),
                         harassment / discrimination claims, exit interviews,
                         complaints about staff conduct, contract disputes
                         relating to employment, severance, non-compete.
- financial_dispute    → Chargebacks, refund disputes with legal threat,
                         "unauthorized charge", fraud claims, stolen-card
                         reports, dispute filed with bank / card issuer.
- brand_or_contract    → Paid sponsorship / collab agreements, brand deals,
                         partnership / licensing contracts, endorsement
                         contracts, large media buys with contract terms.

Set escalation_signal even if label is not "legitimate" (a spam-looking
message can still carry a real legal-threat phrase that warrants attention).
When in doubt, prefer "none" — the keyword equivalent of a false positive
is paging the legal team for a normal refund request.

── OUTPUT ────────────────────────────────────────────────────────────────
Respond as STRICT JSON only, no prose, no markdown, no code fences:
{"label": "...", "confidence": <1-10>, "escalation_signal": "...", "escalation_reason": "..."}
"""


# Fail-safe default that matches the success-shape exactly. Used by every
# error branch so callers never have to None-check fields.
_SAFE_DEFAULT = {
    "label": "legitimate",
    "confidence": 0,
    "escalation_signal": "none",
    "escalation_reason": "",
}


# ── Structured-output schema (OpenAI strict json_schema mode) ─────────────
#
# Previously this function used `response_format={"type": "json_object"}`,
# which guarantees the response is valid JSON but does NOT constrain its
# shape — so we hand-validated every field downstream (lowercase the label,
# enum-check it, int-coerce + clamp the confidence, enum-check the signal,
# etc.). About 20 lines of defensive code.
#
# Strict json_schema mode (gpt-4o / gpt-4o-mini 2024-08-06+) enforces the
# schema at generation time: the model literally cannot return a response
# that violates the schema — OpenAI re-samples internally until it matches.
# That lets us delete all the field-by-field validation.
#
# Strict-mode caveats (worth knowing if extending the schema):
#   * Every property in `properties` MUST appear in `required` — no optional
#     fields. (Workaround: include the field but allow it to be empty.)
#   * `additionalProperties: false` is REQUIRED at every object level.
#   * Numeric `minimum`/`maximum` and string `minLength`/`maxLength`/`pattern`
#     are NOT supported. For bounded integers we use `enum: [1..10]`; for
#     string length we truncate after the call (see escalation_reason below).
#   * `enum`, `type`, `items`, `$ref`, `anyOf` ARE supported.
EMAIL_TYPE_RESPONSE_SCHEMA = {
    "name": "email_classification",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "label", "confidence", "escalation_signal", "escalation_reason",
        ],
        "properties": {
            "label": {
                "type": "string",
                "enum": ["legitimate", "promotional", "automated", "spam"],
            },
            "confidence": {
                # Strict mode doesn't support minimum/maximum, so enumerate.
                "type": "integer",
                "enum": list(range(1, 11)),
            },
            "escalation_signal": {
                "type": "string",
                "enum": [
                    "none",
                    "legal_or_compliance",
                    "hr_sensitive",
                    "financial_dispute",
                    "brand_or_contract",
                ],
            },
            "escalation_reason": {
                # Cannot constrain maxLength in strict mode; truncated after
                # the call. Always required (empty string when signal=none).
                "type": "string",
            },
        },
    },
}


async def classify_email_type(content: str, sender_email: str = "",
                              subject: str = "", lf_parent: dict = None) -> dict:
    """Classify an inbound message and return a dict with keys:
      - label              (str)  — one of EMAIL_TYPE_VALID
      - confidence         (int)  — 1-10 (0 when classifier failed)
      - escalation_signal  (str)  — one of ESCALATION_SIGNALS_VALID
      - escalation_reason  (str)  — short explanation, '' for 'none'

    Fail-safe: returns _SAFE_DEFAULT on any failure so a classifier outage
    never silently auto-snoozes a real customer or skips escalation.
    """
    if not content or not content.strip():
        return dict(_SAFE_DEFAULT)

    ctx_parts = []
    if subject:
        ctx_parts.append(f"Subject: {subject}")
    if sender_email:
        ctx_parts.append(f"From: {sender_email}")
    ctx_parts.append(f"Body:\n{content}")
    user_msg = "\n".join(ctx_parts)

    try:
        r = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=0,
            max_tokens=200,                  # room for reason field; was 40
            response_format={
                "type": "json_schema",
                "json_schema": EMAIL_TYPE_RESPONSE_SCHEMA,
            },
            messages=[
                {"role": "system", "content": EMAIL_TYPE_SYSTEM_PROMPT},
                {"role": "user",   "content": user_msg},
            ],
            name="email-type-classification",
            metadata={
                # Track real subject, not inbox name (review feedback).
                "subject_preview": (subject or "")[:80],
                "langfuse_tags": ["classifier", "spam-filter"],
            },
            **(lf_parent or {}),
        )
        raw = r.choices[0].message.content
    except Exception as e:
        print(f"[classifier:email_type] ERROR ({type(e).__name__}): {e} — "
              f"falling back to safe defaults")
        return dict(_SAFE_DEFAULT)

    # Strict json_schema mode guarantees the shape — every field is present,
    # types are correct, and string fields hit their enum. The previous
    # ~20 lines of defensive validation (lowercase, enum-check, int-clamp)
    # are no longer needed: OpenAI re-samples internally until the model
    # produces a response that matches EMAIL_TYPE_RESPONSE_SCHEMA.
    #
    # We still json.loads inside try/except because strict mode CAN return
    # an empty `content` field in rare failure modes — model refusal,
    # content filtering, max_tokens cut-off mid-generation. In those cases
    # we fall through to the safe default rather than crashing on a
    # malformed/empty payload.
    try:
        parsed = json.loads(raw or "")
    except Exception as e:
        print(f"[classifier:email_type] strict-schema response unparseable "
              f"({type(e).__name__}: {e}) — content was {raw!r}; "
              f"falling back to safe defaults")
        return dict(_SAFE_DEFAULT)

    # `maxLength` isn't supported in strict mode, so truncate the reason
    # here for storage sanity (200 chars matches what classify_email_type's
    # docstring & downstream consumers expect).
    reason = (parsed.get("escalation_reason") or "")[:200]

    # When the model picked signal=none, drop any stray reason text so the
    # audit row stays clean. (Schema requires the field to exist; this just
    # normalises its content for the no-escalation case.)
    if parsed["escalation_signal"] == "none":
        reason = ""

    return {
        "label":             parsed["label"],
        "confidence":        parsed["confidence"],
        "escalation_signal": parsed["escalation_signal"],
        "escalation_reason": reason,
    }


# ─── 12-category email classifier (Durian: hello@durian.in) ───────────────
#
# Companion to classify_email_type. Where classify_email_type answers
# "is this spam / does it need escalation?", classify_email_category answers
# the next product question: "which of the 12 routing categories does it
# fall into?". Categories + routing rules + few-shot examples are stored
# in routing_rules.yaml so non-engineers can tune them without a code
# change; classifier.py reads the YAML at import time.
#
# Phase 1 (this PR): the function is wired into main.handle_message_created
# AFTER existing routing happens. It records its decision in conversation
# custom_attributes (email_category_v2) and a private note, but does NOT
# act on it — no forwarding, no acknowledgments. The intent is to observe
# classification accuracy on real traffic for a week before flipping any
# behavioural switches.

import contextvars
import os
import threading
import time
from pathlib import Path

try:
    import yaml as _yaml
except ImportError:                                 # pragma: no cover
    _yaml = None

_ROUTING_PATH = Path(os.getenv(
    "DURIAN_ROUTING_RULES_PATH",
    str(Path(__file__).parent / "routing_rules.yaml"),
))


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge override into a copy of base. Override values win;
    nested dicts are merged key-by-key (not replaced wholesale). Lists are
    replaced wholesale — partial-list merging is too ambiguous to be safe."""
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _load_routing_rules() -> dict:
    """Read routing_rules.yaml + optional routing_rules.local.yaml. The base
    file is the committed source of truth. The .local file is gitignored
    and used to redirect forward destinations during local testing without
    editing the prod config; it's merged on top of the base.

    Returns {} on a missing/broken BASE file so the categorizer silently
    no-ops rather than crashing the webhook path. A missing or broken
    .local file is reported but never fatal — the base still wins."""
    if _yaml is None:
        print("[classifier:category] PyYAML not installed — categorizer disabled")
        return {}
    try:
        with open(_ROUTING_PATH, "r", encoding="utf-8") as f:
            base = _yaml.safe_load(f) or {}
    except FileNotFoundError:
        print(f"[classifier:category] routing rules not found at "
              f"{_ROUTING_PATH} — categorizer disabled")
        return {}
    except Exception as e:
        print(f"[classifier:category] failed to parse routing rules: "
              f"{type(e).__name__}: {e} — categorizer disabled")
        return {}

    # Two override layers, applied in order on top of the base:
    #   1. routing_rules.local.yaml — gitignored, for local dev (matches
    #      the .env / .env.local convention).
    #   2. Whatever file the DURIAN_ROUTING_OVERRIDE_PATH env var points
    #      to (e.g. routing_rules.prod-test.yaml on the VM during the
    #      client's prod testing phase). Committed, so the override
    #      ships with the bridge and is activated by a one-line env
    #      change on the VM.
    # Either layer can be absent — base wins by default. Both are
    # non-fatal on parse errors; we keep going with what we have.
    merged = base
    for label, path in (
        ("local",        _ROUTING_PATH.with_name("routing_rules.local.yaml")),
        ("env-override", Path(os.getenv("DURIAN_ROUTING_OVERRIDE_PATH", "") or "/__nonexistent__")),
    ):
        try:
            with open(path, "r", encoding="utf-8") as f:
                layer = _yaml.safe_load(f) or {}
        except FileNotFoundError:
            continue
        except Exception as e:
            print(f"[classifier:category] failed to parse {path.name} ({label}): "
                  f"{type(e).__name__}: {e} — skipping this layer")
            continue
        merged = _deep_merge(merged, layer)
        print(f"[classifier:category] merged routing override from "
              f"{path.name} ({label})")
    return merged


# ── Live routing-config accessor ──────────────────────────────────────────
# The committed routing_rules.yaml (+ .local / env-override layers, loaded by
# _load_routing_rules above) is the DEFAULT FLOOR. On top of it we deep-merge an
# optional OVERRIDE document that the client edits from the ORM UI (persisted in
# config_store; served by the /admin/config API in main.py). The merged result
# is cached for a few seconds so we don't re-read on every email; publishing an
# edit invalidates the cache, so a change goes live in seconds with NO restart.
# An absent, empty, or broken override => the YAML wins (routing never breaks).
try:
    import config_store as _config_store
except Exception:                                   # pragma: no cover
    _config_store = None

_RULES_CACHE_TTL = float(os.getenv("DURIAN_ROUTING_CACHE_TTL", "30"))
_rules_cache = {"data": None, "ts": 0.0}
_rules_lock = threading.Lock()


def _effective_rules() -> dict:
    """YAML (+ file layers) deep-merged with the active UI override, if any."""
    base = _load_routing_rules()
    if _config_store is None:
        return base
    try:
        override = _config_store.get_active_override() or {}
    except Exception as e:
        print(f"[classifier:category] config_store read failed "
              f"({type(e).__name__}: {e}) — using YAML defaults")
        return base
    return _deep_merge(base, override) if override else base


# Preview override: when the UI dry-runs an UNPUBLISHED edit, the /admin preview
# handler stashes the already-merged candidate rules here for the duration of one
# classify call (a contextvar → visible to this async task and its sub-classifier
# awaits, invisible to concurrent real traffic). Nothing is persisted.
_preview_rules = contextvars.ContextVar("routing_preview_rules", default=None)


def set_preview_rules(rules: dict):
    """Stash candidate rules for a preview classify; returns a reset token."""
    return _preview_rules.set(rules)


def reset_preview_rules(token) -> None:
    _preview_rules.reset(token)


def get_routing_rules(force: bool = False) -> dict:
    """The effective routing rules (YAML ⊕ UI override), TTL-cached. EVERY
    consumer — the classifier here and the forwarder/CRM router in main.py —
    reads through this, so UI edits reflect live across the whole pipeline."""
    preview = _preview_rules.get()
    if preview is not None:
        return preview
    now = time.monotonic()
    with _rules_lock:
        if (not force and _rules_cache["data"] is not None
                and (now - _rules_cache["ts"]) < _RULES_CACHE_TTL):
            return _rules_cache["data"]
        data = _effective_rules()
        _rules_cache["data"] = data
        _rules_cache["ts"] = now
        return data


def invalidate_routing_cache() -> None:
    """Drop the cached rules so the next read rebuilds from YAML + override.
    Called right after the UI publishes/rolls back → the change is live now."""
    with _rules_lock:
        _rules_cache["data"] = None
        _rules_cache["ts"] = 0.0


def merge_over_base(doc: dict) -> dict:
    """YAML (+ file layers) deep-merged with an arbitrary override `doc`, WITHOUT
    consulting the store. Used by the admin preview endpoint to dry-run an
    unpublished candidate override."""
    return _deep_merge(_load_routing_rules(), doc or {})


# Back-compat shim: main.py reads `classifier._ROUTING_RULES` in ~20 places and
# it must stay LIVE. PEP 562 module __getattr__ resolves that attribute (and the
# two derived ones) through the cache above, so those call sites need no change.
# NOTE: only EXTERNAL `classifier.<attr>` access reaches here; inside THIS module
# always call get_routing_rules() directly — bare-name lookups skip __getattr__.
def __getattr__(name: str):
    if name == "_ROUTING_RULES":
        return get_routing_rules()
    if name == "_CATEGORY_KEYS":
        return list((get_routing_rules().get("categories") or {}).keys())
    if name == "_CONFIDENCE_THRESHOLD":
        return float(get_routing_rules().get("confidence_threshold", 0.6))
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def is_system_notification(subject: str) -> bool:
    """True when the email Subject matches a configured system-notification
    phrase (order confirmations, OTP, newsletter, stock alerts). Case-
    insensitive substring match; empty list / subject → False."""
    s = (subject or "").lower()
    subjects = (get_routing_rules().get("system_notification_subjects") or [])
    return any(str(pat).lower() in s for pat in subjects)


# Internal / no-reply addresses whose mail is auto-filed as General Information
# and resolved — never classified, forwarded, or CRM-pushed. Full addresses
# ("customersupport@durian.in") match exactly; a bare "@domain" entry matches
# any address on that domain.
def is_auto_file_sender(email: str) -> bool:
    """True when `email` is a configured internal auto-file address. Matches a
    full address exactly, or a bare "@domain" entry by suffix. Empty → False."""
    s = (email or "").lower().strip()
    if not s:
        return False
    senders = [
        str(x).lower().strip()
        for x in (get_routing_rules().get("auto_file_senders") or [])
        if str(x).strip()
    ]
    for pat in senders:
        if pat.startswith("@"):
            if s.endswith(pat):
                return True
        elif s == pat:
            return True
    return False


def _active(items: dict) -> dict:
    """Categories / subcategories not switched off in ORM Settings
    (`disabled: true`). Disabled ones are hidden from the AI and the agent
    pickers, but keep their display names for conversations already tagged."""
    return {k: v for k, v in (items or {}).items() if not (v or {}).get("disabled")}


def _examples_cap(rules: dict) -> int:
    """Example messages per category/subcategory shown to the AI (ORM Settings)."""
    try:
        return max(1, min(20, int(rules.get("ai_examples_per_category", 4))))
    except (TypeError, ValueError):
        return 4


def category_choices() -> list[dict]:
    """[{category, display_name}] for every active routing category — used to
    build the dropdown on the human-in-the-loop Category decision card."""
    cats = _active(get_routing_rules().get("categories"))
    return [
        {"category": key,
         "display_name": (cfg or {}).get("display_name") or key.replace("_", " ").title()}
        for key, cfg in cats.items()
    ]


def category_display_name(category: str) -> str:
    """Human label for a category key (falls back to a title-cased key)."""
    cfg = (get_routing_rules().get("categories") or {}).get(category) or {}
    return cfg.get("display_name") or (category or "").replace("_", " ").title()


def _build_category_system_prompt(rules: dict) -> str:
    """Compose the LLM system prompt from the YAML. The category descriptions
    + few-shot examples live in the YAML so non-engineers can edit them; we
    just lay them out into the prompt at startup."""
    cats = _active(rules.get("categories"))
    cap = _examples_cap(rules)
    lines = [
        "You are an email-routing classifier for Durian Industries — a "
        "furniture brand whose customer-support inbox (hello@durian.in) "
        "receives a mix of customer questions, complaints, business "
        "enquiries, and outreach. Read the email's subject and body and "
        "assign it to EXACTLY ONE of the categories below.",
        "",
        "Categories:",
        "",
    ]
    for key, cfg in cats.items():
        desc = (cfg.get("description") or "").strip()
        lines.append(f"- {key} ({cfg.get('display_name', key)})")
        for descline in desc.splitlines():
            lines.append(f"    {descline.strip()}")
        examples = cfg.get("examples") or []
        if examples:
            lines.append("  Example messages:")
            for ex in examples[:cap]:
                lines.append(f'    • "{ex}"')
        # Subject-line keyword anchors from the client's Email-Keywords
        # sheet — short topic phrases that strongly indicate the category,
        # surfaced to the model as an extra signal on top of the prose
        # description + example messages. The cap (CATEGORY_KEYWORDS_IN_PROMPT,
        # default 200) is high enough to include the full client list so the
        # model weighs all of them when scoring confidence.
        keywords = cfg.get("keywords") or []
        if keywords:
            shown = ", ".join(str(k) for k in keywords[:config.CATEGORY_KEYWORDS_IN_PROMPT])
            lines.append(f"  Common subject keywords: {shown}")
        lines.append("")

    # Decision rules come from the config (category_ai_rules — editable in ORM
    # Settings). The output-format bullets below stay locked in code so an
    # edit can't break the machine-readable response.
    lines.append("Rules:")
    lines.extend(f"  • {r}" for r in (rules.get("category_ai_rules") or [])
                 if str(r).strip())
    lines.extend([
        "  • Output a confidence score 0.0-1.0 reflecting how cleanly the "
        "message matches your chosen category. Use < 0.6 when uncertain.",
        "  • Brief reason: one sentence, what signal led you to the "
        "category.",
        "  • alternatives: the 2 NEXT most likely categories (after your top "
        "pick), each with its own 0.0-1.0 confidence, most-likely first. These "
        "help a human pick the right one when your top confidence is low. "
        "Omit categories that clearly don't apply — fewer is fine.",
    ])
    return "\n".join(lines)


def _category_response_schema(category_keys: list) -> dict:
    """Build the JSON-schema response spec for the current category set. Built
    per call (not baked at import) so categories added via the UI appear in the
    enum without a restart."""
    keys = category_keys or ["fallback"]
    return {
        "name":   "email_category_classification",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "category": {
                    "type": "string",
                    "enum": keys,
                    "description": "Which routing category this email belongs to.",
                },
                "confidence": {
                    "type":        "number",
                    "description": "0.0–1.0 confidence. Below the threshold → treated as uncategorised.",
                },
                "reason": {
                    "type":        "string",
                    "description": "One short sentence: which signal in the email drove the choice.",
                },
                "alternatives": {
                    "type": "array",
                    "description": "Up to 2 next-most-likely categories, most likely first.",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "category":   {"type": "string", "enum": keys},
                            "confidence": {"type": "number"},
                        },
                        "required": ["category", "confidence"],
                    },
                },
            },
            "required": ["category", "confidence", "reason", "alternatives"],
        },
    }


_SAFE_CATEGORY_DEFAULT = {
    "category":    "fallback",
    "confidence":  0.0,
    "reason":      "",
    "action":      "in_channel",
    "rule":        None,
}


async def classify_email_category(content: str, sender_email: str = "",
                                  subject: str = "", lf_parent: dict = None) -> dict:
    """Classify an inbound email into one of the 12 Durian routing
    categories. Returns a dict with:
      category    – one of the keys in routing_rules.yaml (or 'fallback')
      confidence  – 0.0–1.0
      reason      – short LLM-produced explanation
      action      – 'in_channel' or 'forward' (looked up from the YAML)
      rule        – the full routing-rule dict for the chosen category
                    (or None for 'fallback'); main.py uses this in Phase 2
                    to know where to forward, who to CC, etc.

    Fail-safe: returns _SAFE_CATEGORY_DEFAULT on any failure — empty
    input, missing config, LLM error, unparseable response. The categorizer
    can ALWAYS no-op without affecting other routing logic.
    """
    # One snapshot of the effective rules (YAML ⊕ UI override) for this call —
    # so a mid-flight publish can't change the category set half-way through.
    rules         = get_routing_rules()
    category_keys = list(_active(rules.get("categories")).keys())
    if not content or not content.strip() or not category_keys:
        return dict(_SAFE_CATEGORY_DEFAULT)

    ctx_parts = []
    if subject:
        ctx_parts.append(f"Subject: {subject}")
    if sender_email:
        ctx_parts.append(f"From: {sender_email}")
    ctx_parts.append(f"Body:\n{content}")
    user_msg = "\n".join(ctx_parts)

    try:
        r = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=0,
            max_tokens=200,
            response_format={
                "type":        "json_schema",
                "json_schema": _category_response_schema(category_keys),
            },
            messages=[
                {"role": "system", "content": _build_category_system_prompt(rules)},
                {"role": "user",   "content": user_msg},
            ],
            name="email-12-category-classification",
            metadata={
                "subject_preview": (subject or "")[:80],
                "langfuse_tags":   ["classifier", "category-v2"],
            },
            **(lf_parent or {}),
        )
        raw = r.choices[0].message.content
    except Exception as e:
        print(f"[classifier:category] ERROR ({type(e).__name__}): {e} — "
              f"falling back to fallback category")
        # `failed` lets the review card say the AI couldn't read the email,
        # instead of "Best guess: **** (0% confident)" (ISS-796).
        return {**_SAFE_CATEGORY_DEFAULT, "failed": True}

    try:
        parsed = json.loads(raw or "")
    except Exception as e:
        print(f"[classifier:category] unparseable response "
              f"({type(e).__name__}: {e}); content was {raw!r}")
        return {**_SAFE_CATEGORY_DEFAULT, "failed": True}

    cat        = parsed.get("category") or "fallback"
    confidence = float(parsed.get("confidence") or 0)
    reason     = (parsed.get("reason") or "")[:200]
    # Top alternatives the LLM ranked below its pick — kept valid + deduped so
    # the human-in-the-loop card can show "other likely categories".
    alternatives = [
        {"category": a.get("category"), "confidence": float(a.get("confidence") or 0)}
        for a in (parsed.get("alternatives") or [])
        if a.get("category") in category_keys and a.get("category") != cat
    ][:3]

    # Below threshold → treat as fallback. Phase 1 logs both the
    # original LLM pick AND the resolved category so we can later
    # tune the threshold from observed accuracy.
    threshold = float(rules.get("confidence_threshold", 0.6))
    if confidence < threshold or cat not in category_keys:
        rule_key = "fallback"
    else:
        rule_key = cat

    if rule_key == "fallback":
        fallback_cfg = rules.get("fallback") or {}
        return {
            "category":   "fallback",
            "confidence": confidence,
            "reason":     reason,
            "action":     fallback_cfg.get("action", "in_channel"),
            "rule":       None,
            # Keep the raw LLM pick for auditing — useful for tuning the
            # threshold later without re-running the LLM on archived
            # messages.
            "raw_category": cat,
            "alternatives": alternatives,
        }

    rule = dict((rules.get("categories") or {}).get(rule_key) or {})
    # Only ACTIVE subcategories travel downstream (AI choice, decision-card
    # picker, forwarding). All switched off → the category isn't sub-routed.
    if rule.get("vertical_routing"):
        active_v = _active(rule["vertical_routing"])
        if active_v:
            rule["vertical_routing"] = active_v
        else:
            rule.pop("vertical_routing")
    result = {
        "category":   rule_key,
        "confidence": confidence,
        "reason":     reason,
        "action":     rule.get("action", "in_channel"),
        "rule":       rule,
        "alternatives": alternatives,
    }
    # Bulk orders split into government vs private buyers → resolve the sector
    # and point the forward at that sector's handler. main.py decides whether
    # to auto-forward or ask an agent (sector decision card) based on
    # sector_confidence. The rule is COPIED before overriding forward_to/cc so
    # the shared _ROUTING_RULES dict is never mutated.
    if rule_key == "project_bulk_order" and rule.get("sector_routing"):
        sec = await classify_bulk_sector(content, sender_email, subject,
                                         lf_parent=lf_parent)
        sroute = rule["sector_routing"].get(sec["sector"]) or {}
        result["sector"]            = sec["sector"]
        result["sector_confidence"] = sec["confidence"]
        result["sector_reason"]     = sec["reason"]
        # Default: route to the sector handler.
        result["rule"] = {
            **rule,
            "forward_to": sroute.get("forward_to") or rule.get("forward_to"),
            "cc":         sroute.get("cc") or rule.get("cc") or [],
        }
        # Whichever sector (private or government) defines region_routing, route
        # further by the customer's location — but only once the sector itself
        # is confident (else the sector card handles it first).
        region_routing = (
            sroute.get("region_routing")
            if sec["confidence"] >= config.BULK_SECTOR_AUTO_CONFIDENCE
            else None
        )
        if region_routing:
            reg = await classify_region(content, sender_email, subject,
                                        list(region_routing.keys()),
                                        lf_parent=lf_parent)
            result["region"]            = reg["region"]
            result["region_confidence"] = reg["confidence"]
            result["region_reason"]     = reg["reason"]
            rr = region_routing.get(reg["region"])
            if rr and reg["confidence"] >= config.BULK_REGION_AUTO_CONFIDENCE:
                result["rule"] = {
                    **rule,
                    "forward_to": rr.get("forward_to") or sroute.get("forward_to"),
                    "cc":         rr.get("cc") or [],
                }
            else:
                # Region unclear, or a location we have no handler for → don't
                # guess. main.py leaves it in-channel for an agent to route.
                result["region_uncertain"] = True

    # Doors split by customer location → Bangalore desk vs Rohit+Anshu. Same
    # rule-copy approach; 'other' is the safe default bucket, so this never
    # withholds a forward — it just picks the right handler.
    if rule_key == "doors_veneer_plywood" and rule.get("location_routing"):
        loc = await classify_doors_location(content, sender_email, subject,
                                            lf_parent=lf_parent)
        lroute = (rule["location_routing"].get(loc["location"])
                  or rule["location_routing"].get("other") or {})
        result["doors_location"]            = loc["location"]
        result["doors_location_confidence"] = loc["confidence"]
        result["doors_location_reason"]     = loc["reason"]
        result["rule"] = {
            **rule,
            "forward_to": lroute.get("forward_to") or rule.get("forward_to"),
            "cc":         lroute.get("cc") if lroute.get("cc") is not None
                          else (rule.get("cc") or []),
            "include_customer_in_cc": lroute.get(
                "include_customer_in_cc", rule.get("include_customer_in_cc", False)),
        }

    # Product-vertical routing (product_enquiry / complaint / franchise) →
    # forward to the vertical's team. Same rule-copy approach as sector/location.
    if rule.get("vertical_routing"):
        vroute_map = rule["vertical_routing"]
        vres = await classify_vertical(content, vroute_map, sender_email,
                                       subject, lf_parent=lf_parent,
                                       ai_rules=rule.get("vertical_rules"),
                                       examples_cap=_examples_cap(rules))
        result["vertical"]            = vres["vertical"]
        result["vertical_confidence"] = vres["confidence"]
        result["vertical_reason"]     = vres["reason"]
        vroute = vroute_map.get(vres["vertical"]) or {}
        if vres["vertical"] and vres["confidence"] >= threshold:
            new_rule = {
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
            # A vertical with its OWN forward target forwards, even when the
            # parent category is in_channel — e.g. product_enquiry → laminate →
            # Cedar India forwards, while product_enquiry → furniture stays
            # in_channel for the retail gate.
            if vroute.get("forward_to"):
                new_rule["action"] = "forward"
                result["action"]   = "forward"
            result["rule"] = new_rule
        elif rule.get("vertical_ambiguous") == "card":
            # Categories that opt in (complaint / franchise): an unclear vertical
            # is NOT guessed — main.py posts the vertical decision card. Others
            # (product_enquiry) fall through to their default flow (retail gate).
            result["vertical_uncertain"] = True
    return result


# ── Bulk-order sector sub-classifier (government vs private buyer) ─────────
_BULK_SECTOR_SCHEMA = {
    "name":   "bulk_order_sector",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "sector":     {"type": "string", "enum": ["government", "private"]},
            "confidence": {"type": "number"},
            "reason":     {"type": "string"},
        },
        "required": ["sector", "confidence", "reason"],
    },
}


def _build_bulk_sector_prompt(sector_routing: dict) -> str:
    gov_kw = ", ".join(str(k) for k in (sector_routing.get("government", {}).get("keywords") or []))
    pri_kw = ", ".join(str(k) for k in (sector_routing.get("private", {}).get("keywords") or []))
    # Decision rules come from sector_routing.ai_rules (editable in ORM
    # Settings). The ambiguity calibration + output format below stay locked:
    # they're tied to BULK_SECTOR_AUTO_CONFIDENCE (auto-route vs ask an agent).
    ai_rules = [str(r).strip() for r in (sector_routing.get("ai_rules") or [])
                if str(r).strip()]
    return "\n\n".join([
        "A bulk / project furniture order has come in. Decide whether the BUYER "
        "is a GOVERNMENT / public-sector body or a PRIVATE company, so it routes "
        "to the right handler.",
        *ai_rules,
        f"Government / public-sector name signals: {gov_kw}",
        f"Private-sector name signals: {pri_kw}",
    ]) + "\n\n" + (
        "Ambiguous (judge from the specific name): Trust/Foundation/Society/NGO, "
        "Co-operative/Sahakari, University/College (.ac.in can be public or "
        "private), Bank (public vs private like HDFC/ICICI/Axis), and a bare "
        "'Corporation'/'Limited'. A private company CAN run a formal tender, so "
        "the org name tells you WHO they are; the process (tender/GeM/EMD) does "
        "not.\n\n"
        "Output: sector (government|private), a 0.0-1.0 confidence, and a "
        "one-sentence reason naming the signal. Be conservative: use < 0.9 "
        "whenever the org name is ambiguous (Foundation/Trust/Society/NGO/Co-"
        "operative/University-without-clear-public-or-private-prefix/plain "
        "Corporation/Bank) or you're inferring from weak signals (free mailbox "
        "domain + thin org name). It's better to ask an agent than to guess."
    )


async def classify_bulk_sector(content: str, sender_email: str = "",
                               subject: str = "", lf_parent: dict = None) -> dict:
    """For a project_bulk_order email, decide government vs private buyer.
    Returns {sector, confidence, reason}. A government email domain is a hard
    signal (0.99). Fail-safe: returns a 0-confidence 'private' default on any
    error so routing never blocks."""
    default = {"sector": "private", "confidence": 0.0, "reason": ""}

    # Hard signal: a government email domain wins outright.
    domain = (sender_email.rsplit("@", 1)[-1] if "@" in sender_email else "").lower()
    if domain.endswith(".gov.in") or domain.endswith(".nic.in"):
        return {"sector": "government", "confidence": 0.99,
                "reason": f"Sender domain {domain} is a government domain."}

    # Built from live rules (UI-editable government/private keyword signals).
    sector_routing = (
        (get_routing_rules().get("categories") or {}).get("project_bulk_order") or {}
    ).get("sector_routing") or {}
    bulk_sector_prompt = _build_bulk_sector_prompt(sector_routing)

    ctx = []
    if subject:
        ctx.append(f"Subject: {subject}")
    if sender_email:
        ctx.append(f"From: {sender_email}")
    ctx.append(f"Body:\n{content}")
    try:
        r = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=0,
            max_tokens=120,
            response_format={"type": "json_schema", "json_schema": _BULK_SECTOR_SCHEMA},
            messages=[
                {"role": "system", "content": bulk_sector_prompt},
                {"role": "user",   "content": "\n".join(ctx)},
            ],
            name="bulk-order-sector-classification",
            metadata={"langfuse_tags": ["classifier", "bulk-sector"]},
            **(lf_parent or {}),
        )
        parsed = json.loads(r.choices[0].message.content or "")
    except Exception as e:
        print(f"[classifier:bulk-sector] ERROR ({type(e).__name__}): {e}")
        return default

    sector = parsed.get("sector")
    if sector not in ("government", "private"):
        return default
    return {"sector":     sector,
            "confidence": float(parsed.get("confidence") or 0),
            "reason":     (parsed.get("reason") or "")[:200]}


# ── Product-vertical sub-classifier (which Durian product line) ────────────
# A third instance of the sector/location sub-routing pattern. Categories that
# carry a `vertical_routing:` map (product_enquiry / complaint / franchise) are
# routed a second level by the product line the email is about:
#   retail_furniture (DEFAULT) · full_home_customization · ecom ·
#   doors_veneer_plywood · laminate.
# Data-driven: the candidate verticals + their keyword signals come from the
# YAML, so the client can extend them with a config edit only. 'unclear' →
# empty vertical, which main.py turns into an agent decision card.
def _vertical_response_schema(vertical_keys: list) -> dict:
    keys = list(vertical_keys) + ["unclear"]
    return {
        "name":   "product_vertical",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "vertical":   {"type": "string", "enum": keys},
                "confidence": {"type": "number"},
                "reason":     {"type": "string"},
            },
            "required": ["vertical", "confidence", "reason"],
        },
    }


def _build_vertical_prompt(vertical_routing: dict, ai_rules=None,
                           examples_cap: int = 4) -> str:
    lines = [
        "A Durian email has been classified into a category that routes by "
        "PRODUCT VERTICAL. Decide which product line the email concerns so it "
        "reaches the right team.",
        "",
        "Verticals:",
    ]
    for key, cfg in _active(vertical_routing).items():
        cfg = cfg or {}
        disp = cfg.get("display_name") or key.replace("_", " ").title()
        lines.append(f"- {key} ({disp})")
        for descline in str(cfg.get("description") or "").strip().splitlines():
            lines.append(f"    {descline.strip()}")
        kws = cfg.get("keywords") or []
        if kws:
            lines.append("    signals: " + ", ".join(
                str(k) for k in kws[:config.CATEGORY_KEYWORDS_IN_PROMPT]))
        examples = [e for e in (cfg.get("examples") or []) if str(e).strip()]
        if examples:
            lines.append("    Example messages:")
            lines.extend(f'      • "{ex}"' for ex in examples[:examples_cap])
    # Decision rules come from the category's vertical_rules (editable in ORM
    # Settings); the output-format bullet stays locked in code.
    lines.extend(["", "Rules:"])
    lines.extend(f"  • {r}" for r in (ai_rules or []) if str(r).strip())
    lines.extend([
        "  • Output a 0.0–1.0 confidence and a one-sentence reason. Use "
        "'unclear' with a low confidence when you genuinely cannot tell which "
        "vertical — a human will pick it.",
    ])
    return "\n".join(lines)


async def classify_vertical(content: str, vertical_routing: dict,
                            sender_email: str = "", subject: str = "",
                            lf_parent: dict = None, ai_rules=None,
                            examples_cap: int = 4) -> dict:
    """Decide the product vertical for a vertical-routed category. Returns
    {vertical, confidence, reason}; vertical is '' when unclear. Fail-safe:
    an empty vertical on any error, so routing falls back to the category
    default / the agent decision card rather than a wrong team."""
    default = {"vertical": "", "confidence": 0.0, "reason": ""}
    keys = list(_active(vertical_routing).keys())
    if not content or not content.strip() or not keys:
        return default
    ctx = []
    if subject:
        ctx.append(f"Subject: {subject}")
    if sender_email:
        ctx.append(f"From: {sender_email}")
    ctx.append(f"Body:\n{content}")
    try:
        r = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=0,
            max_tokens=120,
            response_format={"type": "json_schema",
                             "json_schema": _vertical_response_schema(keys)},
            messages=[
                {"role": "system", "content": _build_vertical_prompt(
                    vertical_routing, ai_rules, examples_cap)},
                {"role": "user",   "content": "\n".join(ctx)},
            ],
            name="product-vertical-classification",
            metadata={"langfuse_tags": ["classifier", "vertical"]},
            **(lf_parent or {}),
        )
        parsed = json.loads(r.choices[0].message.content or "")
    except Exception as e:
        print(f"[classifier:vertical] ERROR ({type(e).__name__}): {e}")
        return default
    v = parsed.get("vertical")
    conf = float(parsed.get("confidence") or 0)
    reason = (parsed.get("reason") or "")[:200]
    if v == "unclear" or v not in keys:
        return {"vertical": "", "confidence": conf, "reason": reason}
    return {"vertical": v, "confidence": conf, "reason": reason}


def vertical_choices(category: str) -> list[dict]:
    """[{vertical, display_name}] for a category's vertical_routing — powers the
    vertical picker on the decision card. Empty list if the category isn't
    vertical-routed."""
    vr = ((get_routing_rules().get("categories") or {}).get(category) or {}
          ).get("vertical_routing") or {}
    return [{"vertical": k,
             "display_name": (v or {}).get("display_name") or k.replace("_", " ").title()}
            for k, v in _active(vr).items()]


def vertical_display_name(category: str, vertical: str) -> str:
    vr = ((get_routing_rules().get("categories") or {}).get(category) or {}
          ).get("vertical_routing") or {}
    cfg = vr.get(vertical) or {}
    return cfg.get("display_name") or (vertical or "").replace("_", " ").title()


# ── Bulk-order region sub-classifier (location → regional handler) ─────────
# Generic + data-driven: the candidate regions come from the YAML's
# region_routing keys, so private (states) and government (cities) share one
# engine and the client can extend the sheet with a YAML edit only. 'other'
# always means "not one of the configured regions / unclear" → in-channel.
async def classify_region(content: str, sender_email: str = "",
                          subject: str = "", region_keys: "list[str]" = None,
                          lf_parent: dict = None) -> dict:
    """Map the customer's location to ONE of region_keys (city/state names) or
    'other'. Defaults to 'other' on any error / empty keys so an unclear region
    is never auto-routed to the wrong handler."""
    region_keys = list(region_keys or [])
    default = {"region": "other", "confidence": 0.0, "reason": ""}
    if not region_keys:
        return default

    options = region_keys + ["other"]
    schema = {
        "name":   "bulk_order_region",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "region":     {"type": "string", "enum": options},
                "confidence": {"type": "number"},
                "reason":     {"type": "string"},
            },
            "required": ["region", "confidence", "reason"],
        },
    }
    pretty = ", ".join(k.replace("_", " ").title() for k in region_keys)
    prompt = (
        "A bulk / project furniture order has come in. Identify the customer's "
        "location (city or state) from the email and map it to the SINGLE "
        f"best-matching region from this list: {pretty}. A city maps to a "
        "region that names its state or that city itself (e.g. a Maharashtra "
        "city → a 'Maharashtra'/'Mumbai'/'Pune' option if present). Use 'other' "
        "for any location NOT clearly in the list, or when none is given — it's "
        "better to leave it for an agent than to guess. Output: region (one of "
        "the options), a 0.0-1.0 confidence, and a one-sentence reason."
    )
    ctx = []
    if subject:
        ctx.append(f"Subject: {subject}")
    if sender_email:
        ctx.append(f"From: {sender_email}")
    ctx.append(f"Body:\n{content}")
    try:
        r = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=0,
            max_tokens=120,
            response_format={"type": "json_schema", "json_schema": schema},
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user",   "content": "\n".join(ctx)},
            ],
            name="bulk-order-region-classification",
            metadata={"langfuse_tags": ["classifier", "bulk-region"]},
            **(lf_parent or {}),
        )
        parsed = json.loads(r.choices[0].message.content or "")
    except Exception as e:
        print(f"[classifier:bulk-region] ERROR ({type(e).__name__}): {e}")
        return default

    region = parsed.get("region")
    if region not in options:
        region = "other"
    return {"region":     region,
            "confidence": float(parsed.get("confidence") or 0),
            "reason":     (parsed.get("reason") or "")[:200]}


# ── Doors location sub-classifier (Bangalore vs everywhere else) ───────────
# A few obvious Bangalore signals get a cheap keyword fast-path; anything else
# (localities, "based in Bengaluru", an address line) falls to the LLM. 'other'
# is the safe default, so a missing/unclear location still routes correctly.
_BLR_KEYWORDS = ("bangalore", "bengaluru", "bangaluru")

_DOORS_LOCATION_SCHEMA = {
    "name":   "doors_location",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "location":   {"type": "string", "enum": ["bangalore", "other"]},
            "confidence": {"type": "number"},
            "reason":     {"type": "string"},
        },
        "required": ["location", "confidence", "reason"],
    },
}

_DOORS_LOCATION_PROMPT = (
    "A doors / veneer / plywood enquiry has come in. Decide whether the "
    "customer is in / from BANGALORE (Bengaluru, Karnataka) or somewhere ELSE, "
    "so it routes to the right desk.\n\n"
    "Say 'bangalore' if the email names Bangalore/Bengaluru, a Bangalore "
    "locality (Whitefield, Koramangala, Indiranagar, Jayanagar, HSR, "
    "Electronic City, Marathahalli, Hebbal, Yelahanka, etc.), or a clearly "
    "Bangalore address/pincode (560xxx).\n"
    "Say 'other' for any other city/state, or when no location is given at all "
    "(the general desk is the default).\n\n"
    "Output: location (bangalore|other), a 0.0-1.0 confidence, and a "
    "one-sentence reason naming the signal."
)


async def classify_doors_location(content: str, sender_email: str = "",
                                  subject: str = "", lf_parent: dict = None) -> dict:
    """For a doors_veneer_plywood email, decide bangalore vs other. Returns
    {location, confidence, reason}. Defaults to 'other' (the catch-all desk)
    on any error — never blocks the forward."""
    text = f"{subject}\n{content}".lower()
    if any(kw in text for kw in _BLR_KEYWORDS):
        return {"location": "bangalore", "confidence": 0.97,
                "reason": "Email mentions Bangalore / Bengaluru."}

    ctx = []
    if subject:
        ctx.append(f"Subject: {subject}")
    if sender_email:
        ctx.append(f"From: {sender_email}")
    ctx.append(f"Body:\n{content}")
    try:
        r = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            temperature=0,
            max_tokens=120,
            response_format={"type": "json_schema", "json_schema": _DOORS_LOCATION_SCHEMA},
            messages=[
                {"role": "system", "content": _DOORS_LOCATION_PROMPT},
                {"role": "user",   "content": "\n".join(ctx)},
            ],
            name="doors-location-classification",
            metadata={"langfuse_tags": ["classifier", "doors-location"]},
            **(lf_parent or {}),
        )
        parsed = json.loads(r.choices[0].message.content or "")
    except Exception as e:
        print(f"[classifier:doors-location] ERROR ({type(e).__name__}): {e}")
        return {"location": "other", "confidence": 0.0, "reason": ""}

    location = parsed.get("location")
    if location not in ("bangalore", "other"):
        location = "other"
    return {"location":   location,
            "confidence": float(parsed.get("confidence") or 0),
            "reason":     (parsed.get("reason") or "")[:200]}
