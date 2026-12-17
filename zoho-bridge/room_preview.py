# When a customer's photo is THEIR ROOM, not a product (ISS-655, chat 9920): asked
# about the Fairmont sofa, the customer sent a photo of the room with "I want to
# see how it will look here". The AI took the office chair standing in the photo
# for the product, found a similar chair and previewed that.
#
# Pure logic, no network: which photo is a room, which products the chat is
# about, and the line sent while the preview is worked out.
import re

import customer_profile as profile_mod
import product_images

ACK_CODE = "room_photo_ack"

_NOT_A_REPLY = (2, "activity", 3, "template")
_ROOM_WORDS = (r"(?:bed\s*room|living\s*room|drawing\s*room|dining\s*room|room|space|home|house|"
               r"hall|flat|apartment|office|place|wall|corner|balcony|ghar|kamr[ae])")
# "how will it look", "kaisa lagega" — a wish to SEE it, never "looking for".
_LOOK = (r"(?:look(?!ing\s+(?:for|to|at))s?|looking|suit|fit|visuali[sz]\w*|preview|imagine|"
         r"mock\s*-?\s*up|(?:create|make)\s+(?:an?\s+|the\s+)?(?:image|photo|picture)|dikh\w*|lag(?:eg[ai]|enge|ta|ti)|jach\w*|दिखे|दिखा|लगे|जंचे)")
_WISH = (r"(?:\bhow\b|\bsee\b|\bshow\b|\bwill\b|\bwould\b|\bcan\b|\bcould\b|\bpreview|\bvisuali[sz]|"
         r"\bimagine|\bmock|\bcreate|\bmake|\bkais[aei]|\bdikha|\bdekh|कैस|दिखा|देख)")
_HERE = (r"(?:\bhere\b|\bthis\s+(?:\w+\s+)?" + _ROOM_WORDS + r"\b|\bthis\s+(?:area|spot)\b|"
         r"\byah?aa?n?\b|\bidhar\b|\bis\s+(?:jagah|kamre|room|space)\b|"
         r"यहाँ|यहां|इधर|इस\s+(?:जगह|कमरे|रूम))")
_MINE = (r"(?:\b(?:my|our|mere|meri|hamare|humare|apne)\s+(?:\w+\s+){0,2}?" + _ROOM_WORDS + r"\b|"
         r"(?:मेरे|हमारे|अपने)\s+(?:घर|कमरे|रूम|हॉल))")
_GAP = r"[^.?!\n]{0,80}?"
_WISH_RE = re.compile(_WISH, re.I)
_HERE_RE = re.compile(rf"{_LOOK}{_GAP}{_HERE}|{_HERE}{_GAP}{_LOOK}", re.I)
_SHOW = rf"(?:{_LOOK}|\bshow\b|\bplace\b|\bput\b|\bsee\b)"
_MINE_RE = re.compile(rf"{_SHOW}{_GAP}{_MINE}|{_MINE}{_GAP}{_SHOW}", re.I)
# Our own "please share a photo of your space".
_INVITE_RE = re.compile(
    r"\b(?:photo|picture|image|pic)s?\s+of\s+(?:your|the)\s+(?:\w+\s+){0,2}?" + _ROOM_WORDS + r"\b|"
    r"\b(?:" + _ROOM_WORDS + r"|jagah)\s+k[iae]\s+(?:\w+\s+)?(?:photo|picture|image|pic|tasveer)|"
    r"(?:कमरे|जगह|घर|रूम|स्पेस)\s+की\s+(?:फोटो|फ़ोटो|तस्वीर)", re.I)
_LINK_RE = re.compile(r"durian\.in/product/([a-z0-9&-]+)", re.I)


def is_holding(m: dict) -> bool:
    """Our "got your photo" line: not an answer to anything."""
    return profile_mod.msg_attrs(m).get("short_code") == ACK_CODE


def asks_here(text: str) -> bool:
    """ "I want to see how it will look here": the photo with it is the room."""
    return bool(_WISH_RE.search(text or "") and _HERE_RE.search(text or ""))


def asks_in_my_room(text: str) -> bool:
    """ "How will this look in my room?": the photo may be the room OR a product."""
    return bool(_WISH_RE.search(text or "") and _MINE_RE.search(text or ""))


def _incoming(m: dict) -> bool:
    return m.get("message_type") in (0, "incoming")


def _bursts(messages, is_photo) -> list[dict]:
    """The chat as the customer's bursts: {photos, texts, said (our words just
    before it), upto (index after its last message)}."""
    out, said, open_burst = [], [], None
    for i, m in enumerate(messages or []):
        if m.get("private") or m.get("message_type") in _NOT_A_REPLY or is_holding(m):
            continue
        text = " ".join(str(m.get("content") or "").split())
        if not _incoming(m):
            if open_burst:
                open_burst, said = None, []
            said.append(text)
            continue
        if open_burst is None:
            open_burst = {"photos": [], "texts": [], "said": " ".join(said), "upto": i}
            out.append(open_burst)
        open_burst["upto"] = i + 1
        if is_photo(m):
            open_burst["photos"].append(m)
        if text:
            open_burst["texts"].append(text)
    return out


async def find(messages, is_photo, look, meaning: str = "") -> dict | None:
    """The customer's newest photo of their own space, or None:
    {"ids", "url", "products", "new"} — `products` are the ones being discussed,
    `new` says it belongs to the messages being answered now.

    "Here" / "this room" settles it. "In my room", or a photo sent after we
    asked for one, may still be a product screenshot: `look(url)` (the vision
    check) decides; when that fails, only a photo sent without a word after we
    asked, or a product already being discussed, makes it the room."""
    bursts = _bursts(messages, is_photo)
    if bursts and meaning:
        bursts[-1]["texts"].append(meaning)
    later: list[str] = []
    for n in range(len(bursts) - 1, -1, -1):
        b = bursts[n]
        if not b["photos"]:
            later += b["texts"]
            continue
        text = "\n".join(b["texts"])
        after = "\n".join(later)
        newest = b["photos"][-1]
        url = ((newest.get("attachments") or [{}])[0] or {}).get("data_url")
        products = in_play((messages or [])[:b["upto"]])
        room = asks_here(text) or asks_here(after)
        invited = bool(_INVITE_RE.search(b["said"]))
        mine = asks_in_my_room(text) or asks_in_my_room(after)
        if not room and (mine or invited):
            seen = (await look(url) or {}).get("is_room")
            room = seen is True or (seen is None and (
                (mine and bool(products)) or (invited and not text)))
        if room and url:
            latest = in_play(messages) if later else products
            return {"ids": {m.get("id") for m in b["photos"]}, "url": url,
                    "products": latest or products,
                    "new": n == len(bursts) - 1 or asks_here("\n".join(bursts[-1]["texts"]))}
        later = []
    return None


def _first_word(name: str) -> str:
    """The word that names a model: "BENJAMIN CORNER-I" → "benjamin"."""
    return next((w for w in re.findall(r"[a-z]+", (name or "").lower()) if len(w) > 2), "")


_COMMON = {"classic", "slim", "carbon", "pole", "legacy", "berry", "orchard", "meadow"}
_PRODUCT_NOUN_RE = re.compile(
    r"\b(?:sofas?|beds?|chairs?|recliners?|tables?|dining|seaters?|mattress\w*|wardrobes?|"
    r"cabinets?|units?|sectional|lounger|furniture|models?|designs?)\b", re.I)


def _families() -> dict:
    return {w: w.title() for w in (_first_word(k) for k in product_images.families()) if len(w) > 2}


def _named_by_customer(text: str, known: dict, linked: set) -> list[str]:
    """Models the customer typed. Many models are people's names too (Nina,
    Jessica), so a name counts only if we linked that model in this chat, or
    the message itself is about a product."""
    about = bool(_PRODUCT_NOUN_RE.search(text) or asks_here(text) or asks_in_my_room(text))
    return [known[w] for w in re.findall(r"[a-z]+", text.lower())
            if w in known and (w in linked or (about and w not in _COMMON))]


def in_play(messages) -> list[str]:
    """The products of the newest message that names any: what the customer
    typed, or the listings we linked."""
    known = _families()
    linked = {_first_word(s) for m in messages or [] if not _incoming(m)
              for s in _LINK_RE.findall(str(m.get("content") or ""))}
    for m in reversed(messages or []):
        if m.get("private") or m.get("message_type") in _NOT_A_REPLY:
            continue
        text = str(m.get("content") or "")
        if _incoming(m):
            text += " " + str(profile_mod.msg_attrs(m).get("shared_post_caption") or "")
            names = _named_by_customer(text, {**{w: w.title() for w in linked if w}, **known}, linked)
        else:
            names = [_first_word(s).title() for s in _LINK_RE.findall(text)]
        names = list(dict.fromkeys(n for n in names if n))
        if len(names) > 1 and not _incoming(m):
            # We listed several; the one they asked for by name is the one.
            asked = " ".join(str(c.get("content") or "") for c in messages if _incoming(c)).lower()
            theirs = [n for n in names if re.search(rf"\b{re.escape(n.lower())}\b", asked)]
            names = theirs or names
        if names:
            return names[:4]
    return []


def was_discussed(family: str, messages, extra: str = "") -> bool:
    """The product was named in this chat, by the customer or by us, before this
    turn (or in `extra`: earlier interests, the listing their photo matched)."""
    word = _first_word(family)
    if not word:
        return False
    said = " ".join(str(m.get("content") or "") + " "
                    + str(profile_mod.msg_attrs(m).get("shared_post_caption") or "")
                    for m in messages or []
                    if not m.get("private") and m.get("message_type") not in _NOT_A_REPLY)
    return bool(re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", f"{said} {extra}".lower()))


def marker(room: dict) -> str:
    """What the AI reads in place of "customer sent a photo"."""
    names = room.get("products") or []
    if len(names) == 1:
        which = (f"The product they want to see there is the one being discussed: {names[0]} — "
                 "call visualize_in_room with it")
    elif names:
        which = (f"Products discussed: {', '.join(names)} — if it is not clear which one they "
                 "mean, ask that one question; then call visualize_in_room with it")
    else:
        which = "Ask which Durian product they would like to see there"
    return ("[customer sent a photo of THEIR OWN SPACE to see a product in it. Furniture "
            "already in the photo is theirs, not what they are asking about: do not call "
            f"look_at_photo for it or search for anything seen in it. {which}]")


_ACK = {
    "english": ("Got your photo, thank you. We’re checking how the {p} would look in your "
                "space. Please give us a moment.",
                "Got the photo of your space, thank you. Please give us a moment."),
    "hinglish": ("Aapki photo mil gayi, dhanyavaad. Hum dekh rahe hain ki {p} aapke space mein "
                 "kaisa lagega. Kripya thoda intezaar karein.",
                 "Aapke space ki photo mil gayi, dhanyavaad. Kripya thoda intezaar karein."),
    "hindi": ("आपकी फोटो मिल गई, धन्यवाद। हम देख रहे हैं कि {p} आपके स्पेस में कैसा लगेगा। "
              "कृपया थोड़ा इंतज़ार करें।",
              "आपके स्पेस की फोटो मिल गई, धन्यवाद। कृपया थोड़ा इंतज़ार करें।"),
}


def ack(room: dict, lang: str) -> str:
    one, plain = _ACK.get(lang, _ACK["english"])
    names = room.get("products") or []
    return one.format(p=names[0]) if len(names) == 1 else plain


def acked(room: dict, messages) -> bool:
    """The line already went out for this photo (a re-run of the same turn)."""
    newest = max((i for i in room["ids"] if isinstance(i, int)), default=0)
    return any(is_holding(m) and (m.get("id") or 0) > newest for m in messages or [])
