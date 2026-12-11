# Which Durian store each Google Business listing is (ISS-830).
#
# The Google Reviews report lists EVERY listing the Google API returns — the
# reviews come from there — and takes each listing's type (COCO / FOFO / Dealer /
# Store) and line (furniture / FHC / doors) from the Master ORM Store List
# (Settings → Stores). Listing titles rarely match the store list exactly
# ("Bhilai - Radhika Nagar" vs "Bhilai - Supela", "Alambagh (DIDI hotel),
# Lucknow" vs "Lucknow - Alambagh") and Google renames them (Shillong), so a
# listing is matched to a store by its place words (typo-tolerant, aliases such
# as Gurgaon = Gurugram) and pincode, one listing per store: a second listing of
# the same store stays visible as "not in the store list" instead of being
# counted twice. A listing that matches no store keeps its line and is typed
# "Not in store list" so Durian can see it and add the store.
#
# review_listing_overrides.yaml settles a listing by hand: key = the listing's
# Google location id (or its exact title), value = a store id from the store
# list, or {type: ..., name: ...}.

import os
import re

import yaml

import store_locator
import store_maps

_OVERRIDES = os.path.join(os.path.dirname(__file__), "review_listing_overrides.yaml")
TYPES = {"coco": "COCO", "fofo": "FOFO", "dealer": "Dealer", "store": "Store"}
NOT_IN_LIST = "Not in store list"
_PREFIX = re.compile(r"^\s*(?:permanently\s+closed\s*-\s*)?durian\s+(?:furniture|full\s+home\s+"
                     r"customi[sz]ation|experience\s+cent(?:re|er)\s+for\s+doors|doors|office\s+furniture)"
                     r"\s*-?\s*", re.I)


def short_name(title: str) -> str:
    """'Durian Furniture - Bengaluru - Banaswadi' → 'Bengaluru - Banaswadi'."""
    rest = _PREFIX.sub("", title or "").strip(" -,")
    return rest or (title or "").strip()


def _words(text: str) -> set:
    return {store_locator._PLACE_ALIASES.get(w, w) for w in store_maps._words(text)}


def _overlap(listing_words: set, store_words: set) -> int:
    return sum(1 for w in listing_words
               if w in store_words or any(store_locator._close(w, s) for s in store_words if len(s) >= 6))


def _store_words(s: dict) -> set:
    return _words(" ".join(str(s.get(k) or "") for k in ("name", "card_name", "location", "city", "address")))


def _overrides() -> dict:
    try:
        with open(_OVERRIDES, encoding="utf-8") as f:
            return {str(k): v for k, v in (yaml.safe_load(f) or {}).items()}
    except (OSError, yaml.YAMLError):
        return {}


def _info(store: dict | None, vertical: str, title: str) -> dict:
    if not store:
        return {"vertical": vertical, "store_type": NOT_IN_LIST, "store_name": short_name(title),
                "store_id": ""}
    kind = TYPES.get(str(store.get("store_type") or "").strip().lower(), "Unclassified")
    return {"vertical": store.get("primary_vertical") or vertical, "store_type": kind,
            "store_name": short_name(title), "store_id": store.get("id") or ""}


def assign(listings: list[dict], stores: list[dict] | None = None) -> dict:
    """{location_id: {vertical, store_type, store_name, store_id}} for every
    listing ({location_id, title, pincode?, locality?})."""
    stores = stores if stores is not None else store_locator.all_stores()
    by_id = {s.get("id"): s for s in stores}
    manual = _overrides()
    out, taken, pairs = {}, set(), []
    for lst in listings:
        lid, title = str(lst.get("location_id") or ""), lst.get("title") or ""
        vertical = store_maps.vertical_of(title) or "other"
        hand = manual.get(lid) or manual.get(title)
        if isinstance(hand, str) and hand in by_id:
            out[lid] = _info(by_id[hand], vertical, title)
            taken.add(hand)
            continue
        if isinstance(hand, dict):
            out[lid] = {"vertical": hand.get("vertical") or vertical,
                        "store_type": hand.get("type") or NOT_IN_LIST,
                        "store_name": hand.get("name") or short_name(title), "store_id": ""}
            continue
        lw = _words(f"{title} {lst.get('locality') or ''}")
        pin = str(lst.get("pincode") or "").strip()
        for s in stores:
            if s.get("primary_vertical") != vertical:
                continue
            hit = _overlap(lw, _store_words(s))
            if not hit:
                continue
            same_pin = bool(pin) and pin == str(s.get("pincode") or "").strip()
            pairs.append((hit * 2 + (3 if same_pin else 0), hit, lid, s.get("id")))
        out[lid] = _info(None, vertical, title)
    # Best pairs first; each listing and each store used once.
    matched = set()
    for _score, _hit, lid, sid in sorted(pairs, key=lambda p: (-p[0], -p[1])):
        if lid in matched or sid in taken:
            continue
        title = next(x.get("title") for x in listings if str(x.get("location_id")) == lid)
        out[lid] = _info(by_id.get(sid), out[lid]["vertical"], title)
        matched.add(lid)
        taken.add(sid)
    return out
