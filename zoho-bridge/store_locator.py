# The one store/showroom resolver. Everything store-address goes through here —
# the IG/FB agent and the WhatsApp flows both call resolve(), so there is a
# single, vertical-scoped source of truth instead of per-channel/per-vertical
# logic that leaked furniture into doors/FHC.
#
# Two layers:
#   FLOOR    = data/store_registry.json (built from the client's export by
#              build_store_registry.py).
#   OVERRIDE = config_store domain "stores" — what the client edits in Settings;
#              per-store field edits + a `disabled` flag + optional radius_km,
#              plus `new_stores`: stores the client added in Settings (an
#              upcoming store that has opened). They join the floor, so they
#              resolve, route deals and can be edited/disabled like any other.
# A missing/broken override falls back to the floor, so a bad edit can't break
# the store path.
#
# resolve(vertical, pincode|city) considers ONLY stores of that vertical (a
# store's `verticals` = its own vertical + any it "Services"), returns the
# nearest one within the per-vertical radius, else None → caller tells the
# customer there's no store nearby and captures the lead. Never cross-vertical,
# never a far store presented as theirs.

import json
import re
from pathlib import Path

import config
import config_store
import pincode_resolver
import store_maps
import website_stores

_REGISTRY = Path(__file__).parent / "data" / "store_registry.json"
_floor_cache: list | None = None

# Place matching. Customers name a LOCALITY ("Goregaon", "Kirti Nagar", "JP
# Nagar") as often as a city, so a place term is matched against a store's
# name + location + city, not the city field alone. Matching is exact on whole
# words (every word of the place must appear in the store's words) — never fuzzy,
# so "Goregaon" can't drift to "Gurgaon". Old/alternate city names are folded to
# the registry's spelling on both sides.
_PLACE_ALIASES = {
    "bangalore": "bengaluru", "gurgaon": "gurugram", "bombay": "mumbai",
    "calcutta": "kolkata", "madras": "chennai", "allahabad": "prayagraj",
    "poona": "pune", "baroda": "vadodara", "mysore": "mysuru",
    "trivandrum": "thiruvananthapuram", "vizag": "visakhapatnam",
    "cochin": "kochi", "pondicherry": "puducherry", "benares": "varanasi",
    "banaras": "varanasi", "bhubaneshwar": "bhubaneswar", "bhubaneshwer": "bhubaneswar",
}
# Words that describe the brand/store, not the place.
_PLACE_STOPWORDS = {
    "durian", "furniture", "door", "doors", "fhc", "full", "home", "customisation",
    "customization", "showroom", "showrooms", "store", "stores", "studio", "outlet",
    "experience", "centre", "center", "any", "a", "an", "the", "in", "near", "at",
    "of", "and", "new", "city",
    # Directions customers add to a locality ("Thane West", "Andheri East").
    "east", "west", "north", "south",
}


def _tokens(text) -> list:
    """Lower-case word tokens, with runs of single letters joined: customers
    write "J P Nagar" for the JP Nagar store (ISS-784, conv 18723)."""
    out, letters = [], ""
    for w in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if len(w) == 1 and w.isalpha():
            letters += w
            continue
        if letters:
            out.append(letters)
            letters = ""
        out.append(w)
    if letters:
        out.append(letters)
    return out


def _place_words(text) -> set:
    words = set()
    for w in _tokens(text):
        w = _PLACE_ALIASES.get(w, w)
        if w not in _PLACE_STOPWORDS:
            words.add(w)
    return words


# The brand and the line, never part of a place's name.
_BRAND_WORDS = {"durian", "door", "doors", "furniture", "fhc", "store", "stores",
                "showroom", "showrooms", "studio", "outlet"}


def _joined(words: list) -> set:
    """Adjacent pairs written as one word: "kirti nagar" → "kirtinagar". Never
    a pair with a brand word: "Durian Doors store in Indore" became the place
    "duriandoors" and got the Gurgaon card (ISS-1079)."""
    return {a + b for a, b in zip(words, words[1:])
            if a not in _BRAND_WORDS and b not in _BRAND_WORDS}


def _store_words(s: dict) -> set:
    text = " ".join(str(s.get(k) or "") for k in ("name", "card_name", "location", "city"))
    words = [_PLACE_ALIASES.get(w, w) for w in _tokens(text)]
    return _place_words(text) | _joined(words)


def _close(a: str, b: str) -> bool:
    """One slip in a longer place word ("marathali" / "marathahalli" is two;
    "banjra" / "banjara" is one). Short words must match exactly."""
    if a == b:
        return True
    if min(len(a), len(b)) < 6 or abs(len(a) - len(b)) > 2 or a[0] != b[0]:
        return False
    limit = 2 if min(len(a), len(b)) >= 9 else 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= limit


def _match_place(candidates: list, place: str, vert: str) -> list:
    """Stores (of this vertical) whose name/location/city contain every word of
    `place`. A store whose PRIMARY vertical matches is preferred over one that
    only services it."""
    q = _place_words(place)
    if not q:
        return []
    hits = [s for s in candidates if q <= _store_words(s)]
    if not hits:
        # An extra word no store carries ("Thane West Mumbai": no store is named
        # "West") must not hide the store the other words name. Fall back to the
        # most specific word that does name stores: "thane" (one store) beats
        # "mumbai" (two). Several stores left → the caller asks which one.
        per_word = [h for h in ([s for s in candidates if w in _store_words(s)] for w in q) if h]
        hits = min(per_word, key=len) if per_word else []
    return [s for s in hits if s.get("primary_vertical") == vert] or hits


# Regions customers name that span several cities (ISS-784, conv 17182:
# "Kindly share your any location in NCR" could not be placed, so the agent
# asked for a city again instead of naming the Delhi and Gurugram doors stores).
# Each region → the city words its stores carry (after _PLACE_ALIASES), main
# city first — results are listed in this order (Delhi before Gurugram).
_REGIONS = (
    (re.compile(r"\b(?:delhi[\s-]*ncr|ncr|national\s+capital\s+region)\b", re.I),
     ("delhi", "gurugram", "noida", "ghaziabad", "faridabad")),
)


def _region_words(place) -> tuple:
    for pat, words in _REGIONS:
        if pat.search(str(place or "")):
            return words
    return ()


def _match_region(candidates: list, place: str, vert: str) -> list:
    """Stores of this vertical in every city of the region `place` names
    (dedicated-vertical stores preferred, main city first), [] when it names no
    region."""
    order = _region_words(place)
    if not order:
        return []

    def rank(s):
        words = _place_words(s.get("city"))
        return min((i for i, w in enumerate(order) if w in words), default=len(order))
    hits = sorted((s for s in candidates if _place_words(s.get("city")) & set(order)), key=rank)
    return [s for s in hits if s.get("primary_vertical") == vert] or hits


def knows_place(place: str) -> bool:
    """The place names at least one Durian store's city or area, of ANY line —
    so "no store of this line there" is a real answer. False for a locality we
    cannot place at all ("Kandivali West")."""
    return bool(_region_words(place)) or bool(_match_place(_stores(), place, ""))


# Store cities that are also everyday words or first names — a signature
# "Anand Kumar" must not read as Anand (Gujarat). Ghitorni is a Delhi locality.
_CITY_NOT_FROM_TEXT = {"anand", "ghitorni"}


def _city_keys() -> dict:
    """{(word, ...): display} for every store city, words after _PLACE_ALIASES
    (Gurgaon and Gurugram are one city, shown as Gurugram)."""
    out = {}
    for s in _stores():
        words = tuple(_PLACE_ALIASES.get(w, w)
                      for w in re.findall(r"[a-z]+", str(s.get("city") or "").lower()))
        if words and " ".join(words) not in _CITY_NOT_FROM_TEXT:
            out[words] = " ".join(w.capitalize() for w in words)
    return out


def find_city(text: str) -> str:
    """The first Durian store city named anywhere in `text` (a signature or
    postal address included), "" when none. A plain lookup, no AI — so the
    deal-details gate still has the customer's city when the AI is down
    (ISS-799, conv 17335: a Gurgaon office address in the signature and
    the customer was asked for their city twice)."""
    words = [_PLACE_ALIASES.get(w, w) for w in re.findall(r"[a-z]+", str(text or "").lower())]
    keys = _city_keys()
    longest = max((len(k) for k in keys), default=0)
    for i in range(len(words)):
        for n in range(longest, 0, -1):
            hit = keys.get(tuple(words[i:i + n]))
            if hit:
                return hit
    return ""


# Words in a store's locality that name no particular place on their own.
_GENERIC_PLACE = {
    "nagar", "road", "rd", "sector", "sec", "main", "marg", "colony", "phase", "market",
    "mall", "complex", "bazar", "bazaar", "chowk", "block", "plaza", "tower", "near",
    "opp", "area", "layout", "extension", "cross", "circle", "bypass", "highway", "nh",
    "durian", "doors", "door", "furniture", "studio", "showroom", "store",
} | _PLACE_STOPWORDS


def _locality_words(s: dict) -> set:
    """What names THIS store's place: its locality ("JP Nagar" → jp, jpnagar;
    "Sector 49" → sector49), never a generic word or a bare number."""
    toks = [_PLACE_ALIASES.get(w, w) for w in _tokens(s.get("location") or "")]
    return {w for w in set(toks) | _joined(toks)
            if w not in _GENERIC_PLACE and not w.isdigit() and len(w) >= 2}


# Words between a locality and its city: "MG Road area in Bengaluru".
_PLACE_FILLERS = {"in", "at", "near", "area", "side", "road", "rd", "nagar", "main"}
SAME_AREA_KM = 60       # Gurugram / Delhi, Thane / Mumbai


def _in_another_city(s: dict, toks: list) -> bool:
    """The customer's locality has a different city right after it: "MG Road,
    Bengaluru" is not the MG Road store in Gurugram. Only the city that follows
    the locality counts — "I'm from Surat, where is the Worli store" is Worli."""
    here = _locality_words(s)
    keys = _city_keys()
    for i in range(len(toks)):
        if toks[i] not in here and "".join(toks[i:i + 2]) not in here:
            continue
        rest = toks[i + 1:]
        while rest and (rest[0] in _PLACE_FILLERS or rest[0] in here):
            rest = rest[1:]
        said = next((k for k in keys if k and tuple(rest[:len(k)]) == k), None)
        if not said or set(said) & _place_words(s.get("city")):
            continue
        near = [x for x in _stores() if set(said) <= _place_words(x.get("city"))
                and x.get("lat") and s.get("lat")]
        return not any(pincode_resolver._haversine(s["lat"], s["lon"], x["lat"], x["lon"])
                       <= SAME_AREA_KM for x in near)
    return False


def named_store(vertical: str, text: str) -> dict | None:
    """The one store of `vertical` a free-text message names by its locality —
    "I want to visit the J P Nagar showroom", "kirtinagar store address",
    "Marathali showroom" — or None. A city alone is not a store (see
    city_stores). Used to answer a store question before the AI runs."""
    vert = (vertical or "").strip().lower()
    candidates = [s for s in _stores() if vert in (s.get("verticals") or [])]
    toks = [_PLACE_ALIASES.get(w, w) for w in _tokens(text)]
    words = {w for w in set(toks) | _joined(toks) if w not in _PLACE_STOPWORDS}

    def names(s) -> bool:
        return any(w in words or any(len(x) >= 6 and _close(w, x) for x in words)
                   for w in _locality_words(s))
    hits = [s for s in candidates if names(s) and not _in_another_city(s, toks)]
    if len(hits) > 1:
        city = _place_words(find_city(text))
        same_city = [s for s in hits if city and city <= _place_words(s.get("city"))]
        hits = same_city or hits
    if len(hits) > 1:
        primary = [s for s in hits if s.get("primary_vertical") == vert]
        hits = primary if len(primary) == 1 else hits
    if len(hits) == 1 and hits[0].get("primary_vertical") != vert and \
            any(s.get("primary_vertical") == vert for s in city_stores_raw(vert, text)):
        return None     # "Gurgaon 67a" for furniture: not the Doors store there (ISS-932)
    return _result(hits[0], None) if len(hits) == 1 else None


def city_stores(vertical: str, text: str) -> list:
    """Every store of `vertical` in the city or region the message names
    ("Mumbai" → Thane, Worli, Goregaon; "NCR" doors → Delhi, Gurugram), dedicated
    stores first; [] when it names none."""
    return [_result(s, None) for s in city_stores_raw((vertical or "").strip().lower(), text)]


def city_stores_raw(vert: str, text: str) -> list:
    """city_stores as registry records."""
    candidates = [s for s in _stores() if vert in (s.get("verticals") or [])]
    if _region_words(text):
        return _match_region(candidates, text, vert)
    city = _place_words(find_city(text))
    hits = [s for s in candidates if city and city <= _place_words(s.get("city"))]
    return [s for s in hits if s.get("primary_vertical") == vert] or hits


# A product line with this few stores of its own is answered with its whole
# network when the customer gives no usable location (ISS-784: Durian Doors has
# 8 stores — "where is your location?" deserves the list, not a pincode ask).
SMALL_NETWORK_MAX = 10


def network(vertical: str) -> list:
    """The line's own stores (primary vertical), as results, when it is a small
    network (≤ SMALL_NETWORK_MAX); [] for a large one."""
    vert = (vertical or "").strip().lower()
    own = [s for s in _stores() if s.get("primary_vertical") == vert]
    if not own or len(own) > SMALL_NETWORK_MAX:
        return []
    return [_result(s, None) for s in sorted(own, key=lambda s: (s.get("city") or "", s["name"]))]


def match_store(vertical: str, text: str) -> dict | None:
    """The one store of `vertical` the customer picked by name — an option we
    listed ("Full Home Customisation - Thane - Subhash Nagar") or just its area
    ("Thane"). None when it names no store or still several."""
    vert = (vertical or "").strip().lower()
    candidates = [s for s in _stores() if vert in (s.get("verticals") or [])]
    want = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
    exact = [s for s in candidates
             if want and want in ((s.get("card_name") or "").casefold(), s["name"].casefold())]
    hits = exact or (_match_place(candidates, text, vert) if want else [])
    if len(hits) > 1:
        # "creaticity" names the furniture store AND the office-furniture one in
        # the same mall: an office store only when they said office.
        office = "office" in want
        pick = [s for s in hits if ("office" in (s.get("card_name") or s["name"]).casefold()) == office]
        hits = pick if len(pick) == 1 else hits
    return _result(hits[0], None) if len(hits) == 1 else None

# The client's pincode sheet ("Pincode Final for CRM", built into
# data/pincode_tags.json) names the furniture showroom each pincode's leads go
# to. Its labels → registry store ids. A label naming a whole city maps to every
# store there (the customer then picks one). "Ghitorni - SR" / "Faridabad - SR"
# are left out until the client says which store "SR" is — those pincodes fall
# back to asking the customer. Keys are compared via _tag_key().
_TAG_STORES = {
    "agra": ["furniture-store-in-agra"],
    "ahmedabad": ["furniture-store-in-ahmedabad", "durian-furniture-ahmedabad-sp-ring-road"],
    "aizawl": ["furniture-store-in-aizawl"],
    "ajmer": ["furniture-store-in-ajmer"],
    "aurangabad": ["furniture-store-in-aurangabad"],
    "bangalore-banaswadi": ["durian-furniture-bengaluru-banaswadi"],
    "bangalore-jp": ["furniture-store-in-bengaluru-jp-nagar"],
    "bangalore-marathalli": ["furniture-store-in-bengaluru-marathahalli"],
    "bangalore-sn": ["furniture-store-in-bengaluru"],
    "bhubaneshwar-samantarapur": ["furniture-store-in-bhubaneshwar"],
    "bikaner": ["durian-furniture-bikaner-rani-bazar"],
    "chandigarh": ["furniture-store-in-chandigarh"],
    "chennai-knk": ["furniture-store-in-chennai"],
    "chennai-omr": ["furniture-store-in-chennai-omr"],
    "coimbatore": ["furniture-store-in-coimbatore"],
    "delhi-ghitorni": ["furniture-store-in-new-delhi-ghitorni"],
    "delhi-gurgaon": ["furniture-store-in-gurgaon"],
    "delhi-kirtinagar": ["furniture-store-in-new-delhi-kirti-nagar"],
    "delhi-noida sec10": ["durian-furniture-new-delhi-noida"],
    "delhi-noida sec49": ["furniture-store-in-noida-sector-49"],
    "dhanbad": ["furniture-store-in-dhanbad"],
    "goregaon": ["furniture-store-in-mumbai-goregaon"],
    "gorakhpur": ["furniture-store-in-gorakhpur-hanuman-mandir-road"],
    "guwahati": ["furniture-store-in-guwahati-lachitnagar"],
    "hyderabad-banjara hills": ["furniture-store-in-telangana"],
    "hyderabad-kompally": ["furniture-store-in-hyderabad-kompally"],
    "hyderabad-sarath city": ["furniture-store-in-hyderabad-sarath-city"],
    "indore": ["furniture-store-in-indore"],
    "jaipur": ["furniture-store-in-jaipur-vaishali", "furniture-store-in-jaipur-shanti-nagar",
               "furniture-store-in-jaipur"],
    "jammu": ["furniture-store-in-jammu"],
    "jamshedpur": ["furniture-store-in-jamshedpur"],
    "kanpur": ["furniture-store-in-kanpur"],
    "kolkata": ["furniture-store-in-kolkata-topsia"],
    "lucknow-arjunganj": ["furniture-store-in-lucknow-arjunganj"],
    "lucknow-indiranagar": ["furniture-store-in-lucknow-indira-nagar"],
    "ludhiana": ["furniture-store-in-ludhiana"],
    "mohali": ["furniture-store-in-mohali"],
    "patna": ["furniture-store-in-patna"],
    "prayagraj": ["furniture-store-in-allahabad", "durian-furniture-prayagraj-phaphamau"],
    "pune-baner": ["furniture-store-in-pune-baner"],
    "pune-creaticity": ["furniture-store-in-pune-creaticity"],
    "raipur": ["durian-furniture-in-raipur-great-eastern-road", "furniture-store-in-raipur"],
    "ranchi": ["furniture-store-in-ranchi"],
    "shillong": ["furniture-store-in-demseiniong-shillong"],
    "siliguri": ["furniture-store-in-siliguri"],
    "surat": ["furniture-store-in-surat"],
    "vadodara": ["furniture-store-in-vadodara"],
    "varanasi": ["furniture-store-in-varanasi"],
    "vishakhapatnam": ["furniture-store-in-visakhapatnam"],
    "worli": ["furniture-store-in-mumbai-worli"],
}


def _tag_key(label) -> str:
    """'Lucknow -Indiranagar' / 'bangalore-SN' → 'lucknow-indiranagar' / 'bangalore-sn'."""
    return re.sub(r"\s+", " ", re.sub(r"\s*-\s*", "-", str(label or ""))).strip().casefold()


def _tagged_store_ids(pincode) -> set:
    """Store ids the client's pincode sheet assigns this pincode to (furniture)."""
    return set(_TAG_STORES.get(_tag_key(pincode_resolver.furniture_tag(pincode)), []))


# Stores the sheet knew when it was made. One opened since (Thane, Patia,
# Alambagh, Bhilai, Sohna Road …) was never a choice the sheet could make, so
# when such a store is nearer than the tagged one the tag may be out of date
# (Thane city's own pincodes are still tagged "Goregaon"). The office-furniture
# showroom shares the Creaticity building and never takes a retail territory.
_SHEET_STORES = {i for ids in _TAG_STORES.values() for i in ids} | {
    "office-furniture-store-in-pune-creaticity"}


# Most stores listed when an approximate pincode leaves several in range.
_MAX_OPTIONS = 4

# Verticals the locator knows, and the store fields the Settings editor may
# override (everything the customer can receive, plus coords/owner for routing).
VERTICALS = ("furniture", "doors", "fhc")
EDITABLE_FIELDS = ("card_name", "address", "city", "pincode", "manager", "phone",
                   "email", "timing", "map_url", "crm_owner_id", "lat", "lon",
                   # Master ORM list extras: not printed on the card; the agent
                   # mentions one when the customer asks or client guidance says to.
                   "holiday", "parking", "store_type", "area", "floors",
                   "escalator")


def _floor() -> list:
    global _floor_cache
    if _floor_cache is None:
        try:
            _floor_cache = json.loads(_REGISTRY.read_text())
        except Exception as e:  # noqa: BLE001
            print(f"[store-locator] registry load failed: {e}")
            _floor_cache = []
    return _floor_cache


def reload() -> None:
    """Drop the floor cache (call after regenerating the registry)."""
    global _floor_cache
    _floor_cache = None


def registry_ids() -> set:
    """Store ids in the registry file alone (not the ones added in Settings)."""
    return {s["id"] for s in _floor()}


def floor_ids() -> set:
    """Every store id an edit can target: the registry, stores added in Settings
    and stores that come only from durian.in."""
    return registry_ids() | {s["id"] for s in _added_stores()} | \
        {s["id"] for s in _merged() if s.get("from_website")}


# A store added in Settings carries the editable fields plus its id and vertical.
NEW_STORE_REQUIRED = ("id", "vertical", "card_name", "address", "city", "pincode")


def _added_stores(doc: dict | None = None) -> list:
    """The override's `new_stores` in the registry's own shape. With no
    coordinates given, a store sits at its pincode's centre — close enough for
    "nearest store", and its exact pincode and name match it anyway."""
    out = []
    raw = (doc if doc is not None else _override_doc()).get("new_stores") or []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or not all(str(e.get(k) or "").strip()
                                               for k in NEW_STORE_REQUIRED):
            continue
        vert = str(e["vertical"]).strip().lower()
        s = {k: e[k] for k in EDITABLE_FIELDS if e.get(k) not in (None, "")}
        s.update(id=str(e["id"]).strip(), name=str(e["card_name"]).strip(),
                 verticals=[vert], primary_vertical=vert, added_in_settings=True)
        if s.get("lat") is None or s.get("lon") is None:
            loc = pincode_resolver.coords(s.get("pincode"))
            if loc:
                s["lat"], s["lon"] = loc
        out.append(s)
    return out


def all_stores() -> list:
    """Every store the Settings editor shows — the ones switched off too (they
    used to vanish from the list once saved, so they couldn't be switched back
    on), each marked live / off and why, and whether durian.in lists it."""
    return _merged()


def store_for_owner(owner_id, owner_name: str = "") -> dict | None:
    """The store whose CRM owner is this Zoho user, or None. When one login owns
    several stores (FHC Hyderabad also owns the Kompally furniture showroom),
    the store whose name shares the most words with the owner's name wins."""
    oid = str(owner_id or "")
    mine = [s for s in _stores() if oid and str(s.get("crm_owner_id") or "") == oid]
    if not mine:
        return None
    words = set(re.findall(r"[a-z]+", (owner_name or "").lower()))
    return max(mine, key=lambda s: (len(words & set(re.findall(r"[a-z]+", (s.get("name") or "").lower()))),
                                    bool(s.get("phone"))))


_NOT_COCO_WORDS = {"dealer", "dealers", "franchise", "franchisee", "fofo"}


def owner_store_type(owner_id, owner_name: str = "") -> str:
    """The kind of store a Zoho deal owner is — "coco", "fofo", "dealer",
    "store" — or "" when it can't be told. In order: the store whose CRM owner
    this is (Settings → Stores); an owner named "… Dealer Showroom" /
    "… Franchise" is not company-owned; an owner named after a city ("Kolkata
    Showroom") takes that city's furniture stores' type when they all agree."""
    store = store_for_owner(owner_id, owner_name)
    if store and store.get("store_type"):
        return str(store["store_type"]).strip().lower()
    words = set(re.findall(r"[a-z]+", (owner_name or "").lower()))
    if not words:
        return ""
    if words & _NOT_COCO_WORDS:
        return "fofo"
    types = set()
    for st in _stores():
        verts = [str(v).lower() for v in (st.get("verticals") or [st.get("primary_vertical") or ""])]
        city = set(re.findall(r"[a-z]+", (st.get("city") or "").lower()))
        if "furniture" in verts and city and city <= words:
            types.add(str(st.get("store_type") or "").strip().lower())
    return types.pop() if len(types) == 1 else ""


# COCO stores this close to the nearest one are on the same site (Goregaon:
# furniture, Doors and FHC, 0–0.1 km apart) and are sent together.
COCO_TOGETHER_KM = 1


def coco_stores() -> list:
    """Open company-owned (COCO) stores, any vertical."""
    return [st for st in _stores() if str(st.get("store_type") or "").strip().lower() == "coco"]


def is_coco(result: dict) -> bool:
    return any(st["id"] == (result or {}).get("id") for st in coco_stores())


def location_of(result: dict):
    """(lat, lon) of a store result, or None."""
    st = next((x for x in _stores() if x["id"] == (result or {}).get("id")), None)
    return (st["lat"], st["lon"]) if st and st.get("lat") is not None and st.get("lon") is not None \
        else None


def coco_near(loc, limit: int = 3) -> list:
    """The nearest COCO store to `loc` (lat, lon), however far, any vertical —
    with the other COCO stores on the same site (within COCO_TOGETHER_KM of it)."""
    near = _in_range(coco_stores(), loc, float("inf")) if loc else []
    if not near:
        return []
    first = near[0][0]
    same_site = [sd for sd in near if pincode_resolver.haversine_km(
        first["lat"], first["lon"], sd[0]["lat"], sd[0]["lon"]) <= COCO_TOGETHER_KM]
    same_site.sort(key=lambda sd: (sd[0].get("primary_vertical") != "furniture", sd[1]))
    return [_result(*sd) for sd in same_site[:limit]]


def upcoming(vertical: str, pincode=None, city: str = None) -> dict | None:
    """An enabled 'upcoming store' entry matching the customer's location for this
    vertical, or None. Client-managed in the stores override under `upcoming`:
    [{vertical, area, pincodes?, note?, enabled}]. Matched by area name
    (case-insensitive, either direction) or an exact pincode in the entry's list.
    Lets the bot answer 'a store is opening soon there' instead of 'none nearby'."""
    vert = (vertical or "").strip().lower()
    pin = pincode_resolver.normalize_pincode(pincode) if pincode else None
    c = (city or "").strip().lower()
    for e in _override_doc().get("upcoming") or []:
        if not isinstance(e, dict) or not e.get("enabled", True):
            continue
        if (e.get("vertical") or "").strip().lower() != vert:
            continue
        area = (e.get("area") or "").strip().lower()
        matched = (c and area and (area in c or c in area)) or (
            pin and pin in [pincode_resolver.normalize_pincode(p)
                            for p in (e.get("pincodes") or [])])
        if matched:
            return {"area": e.get("area") or "", "note": e.get("note") or "",
                    "vertical": vert}
    return None


def _override_doc() -> dict:
    return config_store.get_active_override(config_store.STORES) or {}


def _radius_km(vertical: str) -> float:
    doc = _override_doc().get("radius_km") or {}
    try:
        return float(doc[vertical])
    except (KeyError, TypeError, ValueError):
        return float(config.STORE_LOCATOR_RADIUS_KM.get(vertical, 150.0))


# Override keys that are switches, not store fields.
_SWITCHES = ("disabled", "keep_on")
# Fields a store on durian.in fills when ours is empty.
_WEB_FILL = ("address", "pincode", "phone", "manager", "timing", "lat", "lon")


def _stores() -> list:
    """The stores customers are told about and deals are routed to."""
    return [s for s in _merged() if s["live"]]


def _merged() -> list:
    """Every store, marked live or off (ISS-889). Settings → Stores decides
    first (switched off; kept on; added there), then durian.in (a store it no
    longer lists is off; one we don't have is added), then — with no website
    list ever loaded — the registry as it is."""
    edits = _override_doc().get("stores") or {}
    edits = edits if isinstance(edits, dict) else {}
    snap = website_stores.snapshot()
    web = (snap or {}).get("stores")
    ours = _floor() + _added_stores()
    matched = website_stores.match(ours, web) if web else {}
    by_slug = {w["slug"]: w for w in web or []}
    used = set(matched.values())
    out = []
    for s in ours + [website_stores.as_store(w) for w in web or [] if w["slug"] not in used]:
        o = edits.get(s["id"])
        o = o if isinstance(o, dict) else {}
        site = by_slug.get(matched.get(s["id"])) if not s.get("from_website") else None
        on_site = None if web is None else bool(site or s.get("from_website"))
        if site:
            s = {**s, **{k: site[k] for k in _WEB_FILL if site.get(k) and not s.get(k)}}
        # The store's own Google listing link beats the sheet's (which reused one
        # link per building); a map_url set in Settings still wins over both.
        # A store added in Settings too (ISS-634: FHC Bikaner was given a
        # share.google link, which Instagram shows as plain text, not a map
        # preview); the link typed in its form is the fallback.
        gbp = store_maps.link_for(s)
        if gbp:
            s = {**s, "map_url": gbp}
        s = {**s, **{k: v for k, v in o.items() if k not in _SWITCHES}}
        if o.get("disabled"):
            live, off = False, "settings"
        elif o.get("keep_on") or s.get("added_in_settings") or on_site is not False:
            live, off = True, ""
        else:
            live, off = False, "website"
        out.append({**s, "live": live, "off_reason": off, "on_website": on_site,
                    "keep_on": bool(o.get("keep_on")),
                    "needs_owner": live and not str(s.get("crm_owner_id") or "").strip()})
    return out


def _result(store: dict, distance_km) -> dict:
    return {
        "id": store["id"],
        "name": store["name"],
        "card_name": store.get("card_name") or store["name"],
        "city": store.get("city"),
        "distance_km": distance_km,
        "address": store.get("address") or "",
        "pincode": store.get("pincode") or "",
        "manager": store.get("manager") or "",
        "phone": store.get("phone") or "",
        "email": store.get("email") or "",
        "timing": store.get("timing") or "",
        "map_url": store.get("map_url") or "",
        "crm_owner_id": store.get("crm_owner_id") or "",
        # Extras (see EDITABLE_FIELDS) — format_card never prints them.
        "holiday": store.get("holiday") or "",
        "parking": store.get("parking") or "",
        "store_type": store.get("store_type") or "",
        "area": store.get("area") or "",
        "floors": store.get("floors") or "",
        "escalator": store.get("escalator") or "",
    }


def _in_range(stores: list, loc, radius: float) -> list:
    """[(store, distance_km)] of the stores with coords within `radius`, nearest
    first. A store without real coordinates is skipped here (it still matches its
    exact pincode and its name) — never placed at a pincode centroid, which for a
    metro is one point shared by most of its pincodes."""
    out = []
    for s in stores:
        if s.get("lat") is None or s.get("lon") is None:
            continue
        d = pincode_resolver.haversine_km(loc[0], loc[1], s["lat"], s["lon"])
        if d <= radius:
            out.append((s, round(d, 1)))
    return sorted(out, key=lambda sd: sd[1])


def _approximate_pick(pin: str, vert: str, near: list) -> dict:
    """Several stores are in range of a pincode the geocoder only places
    approximately, so "nearest" can't be trusted (ISS-739: Borivali 400092 sits
    on a point near Mumbai Central → Worli, not Goregaon). The client's own
    pincode sheet decides when it names ONE of those stores and no store opened
    since the sheet is nearer; otherwise ask the customer which store is
    nearest — never guess."""
    tagged = _tagged_store_ids(pin) if vert == "furniture" else set()
    hits = [(s, d) for s, d in near if s["id"] in tagged]
    if hits and any(d < hits[0][1] and s["id"] not in _SHEET_STORES for s, d in near):
        hits = []          # a newer store is nearer → the tag may be stale → ask
    if len(hits) == 1:
        return _result(*hits[0])
    opts = [s for s, _ in (hits or near)][:_MAX_OPTIONS]
    cities = {s.get("city") for s in opts}
    return {"ambiguous": True, "vertical": vert, "reason": "approximate_pincode",
            "city": cities.pop() if len(cities) == 1 else "",
            "options": [s.get("card_name") or s["name"] for s in opts]}


def resolve(vertical: str, pincode=None, city: str = None,
            primary_only: bool = False) -> dict | None:
    """Nearest serviceable store of `vertical` for the customer's pincode (or
    city). Returns a result dict, None (nothing in range → capture the lead), or
    {"ambiguous": True, "options": [...]} when we must ask which store: a city
    alone matches several (reason "city" → ask for a pincode), or the pincode is
    only placed approximately with several stores in range and the client's
    pincode sheet doesn't settle it (reason "approximate_pincode" → ask which
    store is nearest, never for the pincode again).

    A store whose PRIMARY vertical matches is preferred over one that only
    "Services" the vertical (a dedicated FHC studio beats a doors store that also
    does FHC); the services-it stores are the fallback when no dedicated one is
    in range. `primary_only` drops them entirely — deal OWNERSHIP stays inside
    the vertical (a furniture/doors store that also services FHC never owns an
    FHC deal)."""
    # The model sometimes passes a dict/number for pincode or city — coerce to a
    # safe string so a malformed tool arg degrades to "not given", never crashes.
    vertical = vertical if isinstance(vertical, str) else ""
    pincode = pincode if isinstance(pincode, str) else ""
    city = city if isinstance(city, str) else ""
    vert = vertical.strip().lower()
    candidates = [s for s in _stores() if vert in (s.get("verticals") or [])]
    if primary_only:
        candidates = [s for s in candidates if s.get("primary_vertical") == vert]
    if not candidates:
        return None
    primary = [s for s in candidates if s.get("primary_vertical") == vert]
    service = [s for s in candidates if s.get("primary_vertical") != vert]

    # A place the customer NAMED — a locality ("Goregaon") or a city. When it pins
    # exactly ONE store it is their explicit ask this turn, so it wins even over a
    # pincode (which may be a stale one carried in their profile).
    region = bool(_region_words(city))
    place_hits = ((_match_region(candidates, city, vert) if region
                   else _match_place(candidates, city, vert)) if city.strip() else [])
    if len(place_hits) == 1:
        return _result(place_hits[0], None)

    pin = pincode_resolver.normalize_pincode(pincode) if pincode else None
    if pin:
        # Exact-pincode match first — the customer is literally at a store's
        # pincode, which also covers pincodes the generic geocoder doesn't carry.
        exact = sorted((s for s in candidates if s.get("pincode") == pin),
                       key=lambda s: 0 if s.get("primary_vertical") == vert else 1)
        if exact:
            return _result(exact[0], 0.0)
        loc = pincode_resolver.coords(pin)
        if loc:
            radius = _radius_km(vert)
            for tier in (primary, service):   # dedicated-vertical stores win
                near = _in_range(tier, loc, radius)
                if len(near) > 1 and pincode_resolver.is_approximate(pin):
                    return _approximate_pick(pin, vert, near)
                if near:
                    return _result(*near[0])
        # The pincode found nothing in range (or can't be placed) → fall through
        # to the place they named, so a stale pincode never masks it.

    if len(place_hits) > 1:                   # e.g. "Mumbai" → ask for a pincode
        return {"ambiguous": True, "vertical": vert,
                "reason": "region" if region else "city",
                "options": [m.get("card_name") or m["name"] for m in place_hits]}
    return None


def format_card(result: dict) -> str:
    """Customer-facing address card (facts only). The agent reframes it in its
    own voice; the deterministic WhatsApp flow sends it as-is."""
    r = result
    lines = [f"*{r['card_name']}*"]
    for icon, key in (("📍", "address"), ("🕒", "timing"),
                      ("👤", "manager"), ("📞", "phone"), ("🗺️", "map_url")):
        if r.get(key):
            lines.append(f"{icon} {r[key]}")
    return "\n".join(lines)
