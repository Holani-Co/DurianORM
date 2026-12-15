# Invoices, bills and other files a customer sends in a CHAT (website, WhatsApp,
# Instagram, Facebook) — ISS-858, chat 18990.
#
# Before: every attachment was treated as a product photo. A PDF invoice went to
# the photo check, which cannot open a PDF, and the agent told the customer "we're
# unable to check the attached invoice right now, so we won't guess its details"
# — after their complaint had already been raised. The invoice reader
# (document_extractor) only ever ran for email.
#
# Now, decided in code before the AI:
#   * a document (PDF / file), or a photo sent in a complaint / about a bill, is
#     read by the same invoice reader email uses;
#   * a complaint already raised in this chat → the file and what was read go on
#     that Zoho Desk ticket, and the customer gets one fixed line;
#   * otherwise the agent sees what was read ("invoice no X, dated Y …"), or —
#     when nothing could be read — is told never to say so and to ask them to
#     type the number if it needs it;
#   * no reply may say we cannot read / open / check a file (drop_cant_read).

import re

import document_extractor

# Chatwoot attachment file_type values.
_DOC_TYPES = {"file"}
_IMAGE_TYPES = {"image"}
_DOC_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".txt")

# A reply that says we can't read / open / check what they sent.
CANT_READ_RE = re.compile(
    r"(?:\b(?:unable|not able|can ?not|can't|cannot|couldn't|could not|won't be able|"
    r"aren't able|are not able)\b[^.?!\n]{0,40}?\b(?:read|open|check|view|see|access|"
    r"verify|process|download|load)\b[^.?!\n]{0,60}?\b(?:attach\w*|invoice|bill|receipt|"
    r"file|document|pdf|photo|image|picture|screenshot)s?\b"
    r"|\bwon'?t guess\b|\bwill not guess\b|\bnot (?:guess|assume) (?:its|the) details\b)",
    re.I)


def is_document(att: dict) -> bool:
    if str(att.get("file_type") or "").lower() in _DOC_TYPES:
        return True
    name = str(att.get("file_name") or att.get("data_url") or "").lower().split("?")[0]
    return name.endswith(_DOC_EXT)


def is_image(att: dict) -> bool:
    return str(att.get("file_type") or "").lower() in _IMAGE_TYPES and not is_document(att)


def new_customer_messages(messages: list) -> list:
    """The customer's messages since our last public reply, oldest first."""
    out = []
    for m in reversed(messages or []):
        mt = m.get("message_type")
        if m.get("private") or mt in (2, "activity", 3, "template"):
            continue
        if mt not in (0, "incoming"):
            break
        out.append(m)
    return list(reversed(out))


def details_asked(ca: dict) -> str:
    """"complaint" / "order_status" when we asked for their order details and are
    waiting for the answer — the next photo is very likely the bill."""
    asked = (ca or {}).get("handoff_details_asked") or ""
    return asked if asked in ("complaint", "order_status") else ""


def complaint_context(ca: dict) -> bool:
    """A complaint / after-sales matter is open in this chat — raised already, or
    we just asked for its details (ISS-930, ISS-263: the bill sent in answer went
    to the product-photo check and got "doesn't show a product", no reply)."""
    ca = ca or {}
    return bool(ca.get("zoho_tickets") or ca.get("after_sales") or details_asked(ca)
                or ca.get("pending_complaint_details")
                or ca.get("partnership_forwarded") == "complaint")


def to_read(messages: list, ca: dict) -> list:
    """[(message, attachment)] worth reading: every document; a photo only in a
    complaint or when their words are about a bill (a product photo stays with
    the photo check)."""
    new = new_customer_messages(messages)
    said = " ".join(str(m.get("content") or "") for m in new)
    photos_too = complaint_context(ca) or document_extractor.text_looks_billish(said)
    return [(m, a) for m in new for a in (m.get("attachments") or [])
            if a.get("data_url") and (is_document(a) or (photos_too and is_image(a)))]


_ASK_OPEN_DAYS = 7      # later than this, a photo is not the answer to our ask


def answers_our_ask(messages: list, ca: dict) -> bool:
    """We asked for complaint / order details and they answered with a file or
    photo, within a week of our last message."""
    new = new_customer_messages(messages)
    if not details_asked(ca) or not any(is_document(a) or is_image(a) for m in new
                                        for a in (m.get("attachments") or [])):
        return False
    first = new[0]
    before = [m for m in messages[:messages.index(first)] if not m.get("private")
              and m.get("message_type") in (1, "outgoing")]
    asked, got = _epoch(before[-1]) if before else 0, _epoch(first)
    return not (asked and got) or got - asked <= _ASK_OPEN_DAYS * 86400


def completes_complaint(messages: list, ca: dict) -> bool:
    """…and it was the complaint's details, sent with at most a short caption:
    the hand-over happens now, in code."""
    return (details_asked(ca) == "complaint" and only_about_the_file(messages)
            and answers_our_ask(messages, ca))


_GREETING_ONLY = 4      # a text shorter than this many words says no problem


def complaint_details(messages: list, docs: list) -> str:
    """What the customer wrote about the problem, plus what their bill says."""
    said = []
    for m in messages or []:
        text = " ".join(str(m.get("content") or "").split())
        if m.get("message_type") in (0, "incoming") and not m.get("private") \
                and len(text.split()) >= _GREETING_ONLY and text not in said:
            said.append(text)
    parts = [t[:700] for t in said[-3:]] + [facts(d) for d in docs or []]
    return " · ".join(parts) or "The customer sent a photo / file — see the chat."


def customer_phone(docs: list) -> str:
    """The buyer's own number printed on a bill they sent ("" when none)."""
    return next((str(d["customer_phone"]) for d in docs or [] if d.get("customer_phone")), "")


def ticket_files(messages: list) -> tuple[list, set]:
    """(the photos and files of the customer's last few messages, the ids of
    those messages) — the damage photos and bill that belong on a complaint
    ticket raised now. Newest 5 files, from the three days before the latest
    message (chats live for months)."""
    mine = [m for m in messages or [] if m.get("message_type") in (0, "incoming")
            and not m.get("private")][-10:]
    newest = max((_epoch(m) for m in mine), default=0)
    found = [(m.get("id"), a) for m in mine if newest - _epoch(m) <= 3 * 86400
             for a in (m.get("attachments") or [])
             if a.get("data_url") and (is_document(a) or is_image(a))][-5:]
    return [a for _id, a in found], {str(i) for i, _a in found}


def _epoch(m: dict) -> float:
    try:
        return float(m.get("created_at") or 0)
    except (TypeError, ValueError):
        return 0


def facts(doc: dict) -> str:
    """One line of what was read: 'invoice no X, dated Y, ₹Z, items'."""
    kind = (doc.get("document_type") or "document").replace("_", " ")
    bits = []
    for key, label in (("invoice_number", "invoice no"), ("order_id", "order no")):
        if doc.get(key):
            bits.append(f"{label} {doc[key]}")
    if doc.get("document_date"):
        bits.append(f"dated {doc['document_date']}")
    if doc.get("amount"):
        bits.append(f"{doc.get('currency') or ''} {doc['amount']}".strip())
    if doc.get("merchant"):
        bits.append(f"from {doc['merchant']}")
    if doc.get("items"):
        bits.append(f"items: {str(doc['items'])[:200]}")
    if doc.get("customer_phone"):
        bits.append(f"customer's phone on it {doc['customer_phone']}")
    extra = [f"{d.get('label')}: {d.get('value')}" for d in (doc.get("other_details") or [])[:3]
             if isinstance(d, dict) and d.get("label") and d.get("value")]
    if extra:
        bits.append("; ".join(extra)[:200])
    return f"{kind}: " + ", ".join(bits) if bits else kind


def only_about_the_file(messages: list) -> bool:
    """Their new messages are the file(s) plus at most a short caption — no
    question or new matter for the agent to answer."""
    words = []
    for m in new_customer_messages(messages):
        text = str(m.get("content") or "").strip()
        if "?" in text:
            return False
        words += re.findall(r"\w+", text)
    return len(words) <= 12


def open_ticket(ca: dict, recent) -> dict | None:
    """The complaint ticket raised in this chat, if it is recent enough to add
    to (same window as reusing it — COMPLAINT_REFORWARD_DAYS)."""
    head = ((ca or {}).get("zoho_tickets") or [{}])[0] or {}
    if head.get("id") and recent(head.get("created_at")):
        return head
    return None


_ADDED = {
    "english": ("Thank you for sharing this. We've added it to your complaint (reference "
                "#{n}), and our customer support team will get in touch with you shortly."),
    "hinglish": ("Share karne ke liye dhanyavaad. Humne ise aapke complaint (reference #{n}) "
                 "mein jod diya hai, aur hamari customer support team jaldi aapse sampark karegi."),
    "hindi": ("साझा करने के लिए धन्यवाद। हमने इसे आपकी शिकायत (संदर्भ #{n}) में जोड़ दिया है, "
              "और हमारी ग्राहक सहायता टीम जल्द ही आपसे संपर्क करेगी।"),
}


def added_line(number: str, lang: str = "english") -> str:
    return _ADDED.get(lang, _ADDED["english"]).format(n=number or "")


def agent_marker(read: list) -> str:
    """What the agent is told about a file the customer sent."""
    if read:
        return ("[customer sent " + "; ".join(facts(d) for d in read) + " — use these "
                "details; do not ask for them again. If they have not said what they "
                "need, thank them and ask how you can help with this purchase]")
    return ("[customer sent a file (invoice / bill / document). NEVER say you cannot "
            "read, open or check it. If a complaint is already raised, say it is with "
            "the complaint team. If you need its invoice or order number, ask them to "
            "type the number here]")


def drop_cant_read(reply: str) -> str:
    """The reply without any sentence saying we can't read / open / check what
    they sent (ISS-858)."""
    out = []
    for line in (reply or "").split("\n"):
        parts = re.split(r"(?<=[.?!])\s+", line)
        kept = [s for s in parts if not CANT_READ_RE.search(s)]
        new = " ".join(kept).strip()
        if new or not line.strip():
            out.append(new)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
