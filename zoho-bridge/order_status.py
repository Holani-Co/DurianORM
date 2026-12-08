# Order status in chat (ISS-646). Customers on WhatsApp / Instagram / Facebook /
# the website ask "where is my order"; the agent used to hand every one to the
# orders team without looking anything up, took a 4-digit SMS OTP for an order
# number (conv 13604), and did not recognise a Master Order ID ("DE#23456",
# conv 13683).
#
# Durian order numbers (BMS, Durian's order system):
#   D#12345   Order ID — BMS custom_order_id, looked up by id directly.
#   DE#23456  Master Order ID — on each of its orders as channel_order_id; BMS
#             has no lookup by it, so it is matched among the orders on the
#             customer's phone.
#
# Safety (same rule as the email order lookup): an order's details are shared
# only when its registered phone matches the customer's — their WhatsApp number
# (verified by WhatsApp) or a number they typed in this chat. A bare number is
# never an order number: OTPs are 4–6 digits, and a short number can match a
# stranger's old order in BMS. What the customer is told: order number, status, order and
# delivery dates, product names — never address, amount or payment details.

import re

import bms

_MASTER_RE = re.compile(r"\bDE\s*[#\-]?\s*(\d{4,8})\b", re.I)
_ORDER_RE = re.compile(r"(?<![A-Za-z])D\s*#\s*(\d{4,8})\b", re.I)
# "order id 12345", "order no: 12345" — an explicit order keyword before a number.
_KEYWORD_RE = re.compile(r"\border\s*(?:id|no\.?|number|#)\s*[:#\-]?\s*(\d{4,8})\b", re.I)
_OTP_RE = re.compile(r"\b(otp|one[\s-]*time[\s-]*password|verification\s+code|"
                     r"do not share|don'?t share)\b", re.I)
_BARE_SHORT_NUMBER_RE = re.compile(r"^\s*\d{4,6}\s*$")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?([6-9](?:[\s-]?\d){9})(?!\d)")


def is_otp(text: str) -> bool:
    """The message is (or quotes) an SMS one-time password."""
    return bool(_OTP_RE.search(text or ""))


def refs(texts: list[str]) -> list[tuple[str, str]]:
    """Order numbers the customer gave, newest message first:
    [("master", "DE#23456"), ("order", "12345")]. Never a bare number, never
    a number in an OTP message."""
    out = []
    for t in reversed(texts or []):
        if not t or is_otp(t):
            continue
        for m in _MASTER_RE.finditer(t):
            out.append(("master", f"DE#{m.group(1)}"))
        for m in _ORDER_RE.finditer(t):
            out.append(("order", m.group(1)))
        for m in _KEYWORD_RE.finditer(t):
            out.append(("order", m.group(1)))
    seen = set()
    return [r for r in out if not (r in seen or seen.add(r))][:3]


def typed_phones(texts: list[str]) -> list[str]:
    out = []
    for t in reversed(texts or []):
        for m in _PHONE_RE.finditer(t or ""):
            d = re.sub(r"\D", "", m.group(1))
            if len(d) == 10 and d not in out:
                out.append(d)
    return out[:3]


def sent_bare_number(texts: list[str]) -> bool:
    """Their latest message is just a short number — likely an OTP or a partial
    id, never looked up."""
    return bool(texts) and bool(_BARE_SHORT_NUMBER_RE.match(texts[-1] or ""))


def _last10(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-10:]


def _owned(order: dict, phones: list[str]) -> bool:
    mine = _last10(order.get("customer_phone"))
    return len(mine) == 10 and mine in {_last10(p) for p in phones}


def _day(value: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(value or ""))
    if not m:
        return ""
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{int(m.group(3))} {months[int(m.group(2)) - 1]} {m.group(1)}"


def customer_view(o: dict) -> dict:
    """What may be told to the customer — no address, amount or payment."""
    return {k: v for k, v in {
        "order_number": o.get("order_number"),
        "master_order": o.get("channel_order"),
        "status": o.get("status"),
        "ordered_on": _day(o.get("created_date")),
        "delivery_date": _day(o.get("delivery_date")),
        "items": [f"{i.get('name')}" + (f" × {i['quantity']}" if i.get("quantity") else "")
                  for i in o.get("items") or [] if i.get("name")],
    }.items() if v}


async def check(texts: list[str], verified_phone: str = "") -> dict:
    """Look up the order(s) the customer means. `texts` = their messages in this
    chat (oldest first); `verified_phone` = their WhatsApp number (empty on other
    channels, where only a number they typed counts).

    status: found | need_order_id | need_phone | not_verified | otp | lookup_failed
    """
    phones = ([verified_phone] if verified_phone else []) + typed_phones(texts)
    phones = [p for i, p in enumerate(phones) if _last10(p) and
              _last10(p) not in {_last10(x) for x in phones[:i]}]
    wanted = refs(texts)
    latest = (texts or [""])[-1]
    if not wanted and is_otp(latest):
        return {"status": "otp"}
    if not phones:
        return {"status": "need_phone", "have_order_id": bool(wanted)}

    found, unverified = [], False
    try:
        for kind, value in wanted:
            if kind == "order":
                o = await bms.get_order_by_id(value)
                if o and _owned(o, phones):
                    found.append(o)
                elif o:
                    unverified = True
            else:
                for p in phones:
                    mine = [o for o in await bms.get_orders_by_phone(_last10(p), limit=20)
                            if str(o.get("channel_order") or "").upper().replace(" ", "") == value]
                    found += mine
                    if mine:
                        break
        if not wanted and verified_phone:
            # WhatsApp with no order number: their own number's latest orders.
            found = await bms.get_orders_by_phone(_last10(verified_phone), limit=3)
    except Exception as e:  # noqa: BLE001
        print(f"[order-status] BMS lookup failed: {e}")
        return {"status": "lookup_failed"}

    seen, orders = set(), []
    for o in found:
        if o.get("order_number") not in seen:
            seen.add(o.get("order_number"))
            orders.append(customer_view(o))
    if orders:
        return {"status": "found", "orders": orders[:5]}
    if not wanted:
        return {"status": "need_order_id", "bare_number": sent_bare_number(texts)}
    return {"status": "not_verified", "phone_typed": bool(typed_phones(texts))}
