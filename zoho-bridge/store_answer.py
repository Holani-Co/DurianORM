# Store questions answered in code, before the AI runs (ISS-784, recurring:
# convs 13591, 18723, 17182). A customer who asks for a store — where it is, its
# number, its address — or names the area they want gets the store card at once:
#   "I want to visit the J P Nagar showroom, can you share the contact?"
#   → "Thank you for reaching out to us! Here are the store details you asked
#      for:" + the JP Nagar card.
# No name / phone / "what are you looking for" first: nothing is being
# asked for. A customer whose number we already hold is also registered as a deal
# with that store (ISS-932, social_agent._store_ask_deal). The AI handles whatever
# comes next (a visit booking, a product question) with the card already in the chat.
#
# How the store is found, in order:
#   1. a store the message names by its locality ("J P Nagar", "Kirti Nagar");
#   2. an area with no store of its own ("Lower Parel") → its pincode (a small
#      AI lookup, checked against the city they named) → the nearest store;
#   3. a city or region with up to MAX_CARDS stores ("Mumbai", "NCR" doors) →
#      all of their cards.
# Anything else (no place, a city with many stores) is left to the AI, which
# asks for the area — one question, nothing more.

import json
import re

import config
import pincode_resolver
import store_locator

MAX_CARDS = 3
_STORE_WORDS = (r"show\s*-?\s*room|store|outlet|studio|branch|experience\s+cent(?:er|re)|"
                r"shop\b|dukaan|dukan")
_ASK_WORDS = (r"where|address|location|located|locate|direction|map|contact|number|"
              r"phone|whats\s*app|call|visit|nearest|near|nearby|share|details?|timings?|"
              r"open|kahan|kaha|kidhar|pata")
_STORE_ASK_RE = re.compile(
    rf"(?:(?:{_STORE_WORDS}).{{0,60}}(?:{_ASK_WORDS})|(?:{_ASK_WORDS}).{{0,60}}(?:{_STORE_WORDS})"
    r"|where\s+(?:are|is)\s+(?:you|your|durian)\b|your\s+(?:\w+\s+)?(?:location|address)"
    rf"|(?:{_STORE_WORDS})\s+(?:in|at|near|around)\s+[a-z]"
    r"|(?:share|send|give|tell)\s+(?:\w+\s+){0,3}(?:location|address))", re.I | re.S)
# A message that also asks about products, prices or orders is the AI's to
# answer in full — the fast path is for store questions only.
_OTHER_ASK_RE = re.compile(
    r"\b(price|cost|rate|emi|offer|discount|sale|stock|available|availability|sofa|bed|"
    r"table|chair|wardrobe|mattress|recliner|dining|kitchen|order|delivery|refund|"
    r"complain\w*|warranty|repair|broken|damage\w*|catalog\w*|quotation|quote|"
    r"leather|fabric|material|colou?rs?|sizes?|dimensions?)\b", re.I)
# "in Lower Parel", "near Andheri West", "at Baner" — the area they named.
_AREA_RE = re.compile(
    r"\b(?:in|near|at|around|nearby|close\s+to|from)\s+([a-z][a-z .'-]{2,40}?)"
    r"(?=[,.?!]|\s+(?:area|side|location|mumbai|delhi|please|pls|plz|i\b|we\b|and\b|"
    r"can\b|for\b|to\b)|$)", re.I)
_LINE_WORDS = (("doors", re.compile(r"\b(doors?|veneer|plywood|frames?)\b", re.I)),
               ("fhc", re.compile(r"\b(modular|kitchen|wardrobe|interiors?|full\s+home|"
                                  r"home\s+studio|design\s+studio)\b", re.I)))

GREETING = {
    "english": "Thank you for reaching out to us! Here are the store details you asked for:",
    "hinglish": "Humse sampark karne ke liye dhanyavaad! Yeh rahe aapke maange gaye store details:",
    "hindi": "हमसे संपर्क करने के लिए धन्यवाद! ये रहे आपके माँगे गए स्टोर के विवरण:",
}
GREETING_MANY = {
    "english": "Thank you for reaching out to us! Here are our stores there:",
    "hinglish": "Humse sampark karne ke liye dhanyavaad! Yeh rahe wahan ke hamare stores:",
    "hindi": "हमसे संपर्क करने के लिए धन्यवाद! ये रहे वहाँ के हमारे स्टोर:",
}
# Their enquiry has just been registered with this store (ISS-932).
REGISTERED = {
    "english": "Thank you! Your enquiry is registered and our team will call you shortly. "
               "Here are the store details:",
    "hinglish": "Dhanyavaad! Aapki enquiry register ho gayi hai, hamari team aapko jald hi "
                "call karegi. Yeh rahe store details:",
    "hindi": "धन्यवाद! आपकी इन्क्वायरी दर्ज हो गई है, हमारी टीम आपको जल्द ही कॉल करेगी। "
             "ये रहे स्टोर के विवरण:",
}
# Several stores and we hold their number: the one they pick gets their enquiry.
WHICH_STORE = {
    "english": "Which of these is nearest to you? We'll ask our team there to call you.",
    "hinglish": "Inmein se aapke sabse paas kaunsa store hai? Wahan ki hamari team aapko call karegi.",
    "hindi": "इनमें से आपके सबसे पास कौन सा स्टोर है? वहाँ की हमारी टीम आपको कॉल करेगी।",
}
VISIT_OFFER = {
    "english": "Would you like me to book a store visit for you?",
    "hinglish": "Kya aap chahenge ki hum aapke liye store visit book kar dein?",
    "hindi": "क्या आप चाहेंगे कि हम आपके लिए स्टोर विज़िट बुक कर दें?",
}


def is_store_ask(text: str) -> bool:
    t = text or ""
    return bool(_STORE_ASK_RE.search(t)) and not _OTHER_ASK_RE.search(t)


def asks_something_else(text: str) -> bool:
    """The customer's own words are about a product, price or order: the AI
    answers, even when the reading of their message mentions a store (ISS-932:
    "can I know the type of animal leather" got a store card)."""
    return bool(_OTHER_ASK_RE.search(text or ""))


def line_of(text: str, default: str) -> str:
    """The product line the store question is about: doors / fhc words win,
    else the account's own line."""
    for line, rx in _LINE_WORDS:
        if rx.search(text or ""):
            return line
    return default


def area_of(text: str) -> str:
    m = _AREA_RE.search(text or "")
    if not m:
        return ""
    area = re.sub(r"\s+", " ", m.group(1)).strip(" .'-")
    words = store_locator._place_words(area)
    # "in your store", "near me" name no place.
    if not words or words <= {"your", "me", "you", "my", "the", "us", "store", "showroom"}:
        return ""
    return area


async def _area_pincode_llm(area: str, city: str) -> dict:
    from llm_client import client
    schema = {"name": "area_pincode", "strict": True, "schema": {
        "type": "object", "additionalProperties": False,
        "required": ["area", "pincode", "city"],
        "properties": {"area": {"type": "string"}, "pincode": {"type": "string"},
                       "city": {"type": "string"}}}}
    system = ("You map an Indian locality, as a customer typed it, to its 6-digit postal "
              "PIN code. First work out which real locality they mean — customers misspell "
              "and run words together ('andheriwst' → Andheri West, 'koramangla' → "
              "Koramangala) — using the city they named, or, when they named none, the "
              "one city a well-known locality is in. Return that locality's correct "
              "name as `area`, the PIN code of its main post office, and its city. If you "
              "are not sure which real place it is, return empty strings — never guess.")
    user = f"Locality: {area}\nCity (if the customer said it): {city or 'not given'}"
    try:
        resp = await client.chat.completions.create(
            model=config.OPENAI_MODEL,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": schema})
        return json.loads(resp.choices[0].message.content) or {}
    except Exception as e:  # noqa: BLE001
        print(f"[store-answer] area lookup failed for {area!r}: {e}")
        return {}


async def area_store(vertical: str, area: str, city_hint: str = "", lookup=None) -> list:
    """The nearest store(s) to an area that has no store of its own ("Lower
    Parel" → Worli): its PIN code from a small AI lookup, accepted only when we
    can place it and it is in the city they named; [] otherwise."""
    if not area:
        return []
    got = await (lookup or _area_pincode_llm)(area, city_hint)
    pin = pincode_resolver.normalize_pincode(str(got.get("pincode") or ""))
    if not pin or not pincode_resolver.coords(pin):
        return []
    said = store_locator._place_words(store_locator.find_city(city_hint)) if city_hint else set()
    if said and not said <= store_locator._place_words(store_locator.find_city(str(got.get("city") or ""))):
        return []                     # the lookup put it in another city — don't trust it
    r = store_locator.resolve(vertical, pincode=pin)
    if not r:
        return []
    if r.get("ambiguous"):
        picks = [store_locator.match_store(vertical, o) for o in r.get("options") or []]
        picks = [p for p in picks if p]
        return picks if len(picks) <= MAX_CARDS else []
    return [r]


async def find(vertical: str, latest: str, earlier: list | None = None, lookup=None) -> dict | None:
    """{stores: [...], how: named | area | city} for a store question, or None
    when the store can't be settled without asking (left to the AI)."""
    hit = store_locator.named_store(vertical, latest)
    if hit:
        return {"stores": [hit], "how": "named"}
    context = " ".join([latest] + list(earlier or [])[-3:])
    area = area_of(latest)
    if area and not store_locator.find_city(area) and not store_locator._region_words(area):
        near = await area_store(vertical, area, store_locator.find_city(context), lookup)
        if near:
            return {"stores": near, "how": "area"}
    many = store_locator.city_stores(vertical, latest) or \
        (store_locator.city_stores(vertical, context) if not area else [])
    if 0 < len(many) <= MAX_CARDS:
        return {"stores": many, "how": "city"}
    return None


def reply(found: dict, lang: str = "english", visit_offer: bool = True,
          registered: bool = False, which: bool = False) -> str:
    """`registered`: their enquiry was just registered with this store.
    `which`: ask which of the listed stores is nearest, to register it there."""
    lang = lang if lang in GREETING else "english"
    stores = found.get("stores") or []
    head = (REGISTERED if registered else GREETING if len(stores) == 1 else GREETING_MANY)[lang]
    cards = "\n\n".join(store_locator.format_card(s) for s in stores)
    tail = f"\n\n{WHICH_STORE[lang]}" if which else \
        f"\n\n{VISIT_OFFER[lang]}" if visit_offer else ""
    return f"{head}\n\n{cards}{tail}"
