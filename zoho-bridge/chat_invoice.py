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
import unicodedata
from urllib.parse import unquote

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


def photo_mime(data: bytes) -> str | None:
    """The real type of these photo bytes, or None when OpenAI can't open it."""
    return document_extractor.sniff_image_mime(data)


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


# Words that say the photo is a payment proof or a letter / notice, not a product.
_ABOUT_A_PAPER_RE = re.compile(
    r"\b(paid|payment|g\s*pay|google\s*pay|phone\s*pe|paytm|upi|neft|rtgs|imps|"
    r"legal|notice|advocate|lawyer|consumer\s+(?:court|forum)|complaint)\b", re.I)


def to_read(messages: list, ca: dict) -> list:
    """[(message, attachment)] worth reading: every document; a photo only in a
    complaint or when their words are about a bill (a product photo stays with
    the photo check)."""
    new = new_customer_messages(messages)
    said = " ".join(str(m.get("content") or "") for m in new)
    photos_too = complaint_context(ca) or document_extractor.text_looks_billish(said) \
        or bool(_ABOUT_A_PAPER_RE.search(said))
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


# ── What the file is, and what it calls for (ISS-1003) ─────────────────────
# The same outcome as email: a legal notice goes to the escalation team, a
# complaint letter to customer support; proof of a payment needs no action.
_LETTERS = {"legal_notice": "legal", "complaint_letter": "complaint"}


def letter(docs: list) -> tuple[str, dict]:
    """(hand-over category, the document) when they sent a legal notice or a
    complaint letter — a legal notice wins — else ("", {})."""
    for kind, category in _LETTERS.items():
        for d in docs or []:
            if d.get("document_type") == kind:
                return category, d
    return "", {}


def letter_details(doc: dict) -> str:
    """The letter in one line, for the email to the team."""
    ticket = next((str(x.get("value")) for x in doc.get("other_details") or []
                   if isinstance(x, dict) and "ticket" in str(x.get("label")).lower()), "")
    bits = [doc.get("summary") or doc.get("issue_hint") or "",
            f"invoice no {doc['invoice_number']}" if doc.get("invoice_number") else "",
            f"order no {doc['order_id']}" if doc.get("order_id") else "",
            f"earlier ticket {ticket}" if ticket else ""]
    return " \u00b7 ".join(b for b in bits if b) or "See the attached file."


def only_payment_proof(messages: list, docs: list) -> bool:
    """Every file they just sent is proof of a payment that went through."""
    files = [a for m in new_customer_messages(messages) for a in (m.get("attachments") or [])]
    return bool(files) and len(docs or []) >= len(files) and all(
        d.get("document_type") == "payment_screenshot"
        and d.get("payment_status") not in ("failed", "pending") for d in docs)


# Anything beyond "I have paid": a request, a problem, something they wait for.
_PAYMENT_ASK_RE = re.compile(
    r"\?|\b(when|where|what|why|how|not|no|fail\w*|pending|deduct\w*|twice|double|refund\w*|"
    r"cancel\w*|confirm\w*|check|status|update|send|share|need|want|help|deliver\w*|"
    r"dispatch\w*|receipt|invoice|bill|problem|issue|kab|kya|kaha\w*|nahi|nhi|chahiye)\b", re.I)


def just_paid(messages: list) -> bool:
    """At most a few words with the payment proof, and nothing asked."""
    said = " ".join(str(m.get("content") or "") for m in new_customer_messages(messages))
    return len(re.findall(r"[^\W\d_]+", said)) <= 12 and not _PAYMENT_ASK_RE.search(said)


# "Please forward this statement to your finance manager, open it on a computer"
# with a .zip / .img: a known way to get a virus into a company. The text hides
# invisible characters between letters to get past filters.
_PROGRAM_EXT = r"img|iso|exe|scr|bat|cmd|js|jse|vbs|msi|apk|lnk|hta|jar|ps1|dll"
_ARCHIVE_EXT = r"zip|rar|7z|gz|tar|cab"
_FILE_EXT_RE = re.compile(rf"\.(?:({_PROGRAM_EXT})|({_ARCHIVE_EXT}))(?=$|[;?&%]|-filename)", re.I)
_SCAM_WORDS_RE = re.compile(
    r"financ\w*\s*(?:manager|head|director|controller|team|department|in-?charge)|"
    r"accounts?\s*(?:manager|head|department|team)|statement\s+of\s+account|\bsoa\b|"
    r"remittance|reconcil\w*|open\s+it\s+on\s+a\s+computer|review\s+it\s+on\s+a\s+computer", re.I)


def dangerous_file(messages: list) -> str:
    """The name of a file nobody should open, or ""."""
    new = new_customer_messages(messages)
    said = "".join(c for c in " ".join(str(m.get("content") or "") for m in new)
                   if unicodedata.category(c) != "Cf")
    for m in new:
        for a in m.get("attachments") or []:
            name = unquote(str(a.get("file_name") or a.get("data_url") or "")).split("/")[-1]
            found = _FILE_EXT_RE.search(name)
            if found and (found.group(1) or _SCAM_WORDS_RE.search(
                    f"{said} {re.sub(r'[_.-]+', ' ', name)}")):
                return name.split(";")[0]
    return ""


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
    if doc.get("payment_status"):
        bits.append(f"payment {doc['payment_status']}")
    if doc.get("summary"):
        bits.append(str(doc["summary"])[:400])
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
