# Which stores are OPEN — read from durian.in's own store locator (ISS-889, ISS-255).
#
# The bot's store list was the client's March 2026 store-locator export: stores
# closed since then (Lucknow Alambagh, Jaipur Adarsh Nagar, Bharuch, Amritsar …)
# stayed live and were sent to customers and used for deal routing, and stores
# opened since (Meerut, Srinagar, FHC Prayagraj) were missing. The website's
# store page reads https://www.durian.in/backend/api/front/v1/store-locator/,
# which lists only open stores (isblocked / isdeleted = "n").
#
# Order of authority for a store (store_locator._stores):
#   1. Settings → Stores: switched off (disabled) or kept on (keep_on) — the
#      client's own call always wins; stores added there are always live.
#   2. durian.in: a registry store is live only while the website lists it; a
#      website store we don't have is added from the website's details.
#   3. No website list has ever loaded → the registry as it is (old behaviour).
#
# Safety: the last good list is kept on disk. A failed fetch, an empty list, or
# one much smaller than the last good one (WEBSITE_STORES_MIN_RATIO) is NOT
# applied — the last good list stays, and the problem shows in Settings → Stores
# and the daily owner-sync alert email.
import asyncio
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone

import httpx

import config

IST = timezone(timedelta(hours=5, minutes=30))
_PATH = os.environ.get("WEBSITE_STORES_PATH",
                       os.path.join(os.path.dirname(__file__), "data", "website_stores.json"))

_snapshot: dict | None = None          # {"fetched_at", "stores": [...]}
_loaded = False
_status = {"checked_at": None, "error": None}

_VERT = {"furniture": "furniture", "door": "doors", "doors": "doors",
         "full home customisation": "fhc", "fhc": "fhc"}
# Words that name the brand / line, not the place.
_BRAND = {"durian", "furniture", "doors", "door", "full", "home", "customisation",
          "customization", "store", "showroom", "studio", "experience", "centre",
          "center", "office", "in"}


def _now() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def _vertical(raw) -> str:
    return _VERT.get(str(raw or "").strip().lower(), "")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _text(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def normalize(raw: dict) -> dict | None:
    """One website store in the registry's shape; None when it is not open."""
    if str(raw.get("isblocked") or "n").lower() == "y" or \
            str(raw.get("isdeleted") or "n").lower() == "y":
        return None
    vert = _vertical(raw.get("verticle"))
    name = _text(raw.get("name"))
    if not (vert and name):
        return None
    slug = re.sub(r"\s+", "", str(raw.get("slug") or "")).strip("-").lower()
    return {
        "slug": slug or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"),
        "name": name,
        "card_name": name.replace("Durian ", "", 1),
        "vertical": vert,
        "city": _text(raw.get("city")),
        "location": _text(raw.get("location")),
        "address": _text(raw.get("address")),
        "pincode": re.sub(r"\D", "", str(raw.get("zipcode") or "")),
        "phone": _text(raw.get("phone")),
        "manager": _text(raw.get("manager_name")),
        "email": _text(raw.get("store_email")),
        "timing": _text(raw.get("store_timing")),
        "map_url": _text(raw.get("google_map_link")) or _text(raw.get("street_view")),
        "store_type": _text(raw.get("store_type")).lower(),
        "lat": _num(raw.get("latitude")),
        "lon": _num(raw.get("longitude")),
    }


def parse(payload: dict) -> list[dict]:
    return [s for s in (normalize(r) for r in (payload or {}).get("storelocator_data") or []
                        if isinstance(r, dict)) if s]


def _load() -> None:
    global _snapshot, _loaded
    _loaded = True
    try:
        with open(_PATH) as f:
            doc = json.load(f)
        if isinstance(doc, dict) and doc.get("stores"):
            _snapshot = doc
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        print(f"[website-stores] snapshot unreadable: {e}")


def snapshot() -> dict | None:
    """The last good website list, or None when none has ever loaded."""
    if not _loaded:
        _load()
    return _snapshot if config.WEBSITE_STORES_SYNC_ENABLED else None


def accept(stores: list[dict], previous: dict | None) -> str:
    """'' when this fetched list may replace the last good one, else why not."""
    if len(stores) < config.WEBSITE_STORES_MIN_COUNT:
        return (f"durian.in returned only {len(stores)} open stores "
                f"(fewer than {config.WEBSITE_STORES_MIN_COUNT})")
    before = len((previous or {}).get("stores") or [])
    if before and len(stores) < before * config.WEBSITE_STORES_MIN_RATIO:
        return (f"durian.in returned {len(stores)} open stores against {before} "
                f"last time — kept the last good list until someone checks")
    return ""


async def refresh() -> dict:
    """Fetch the website list; apply it only when it passes accept()."""
    global _snapshot
    if not _loaded:
        _load()
    _status["checked_at"] = _now()
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0"}) as http:
            r = await http.get(config.WEBSITE_STORES_URL)
            r.raise_for_status()
            stores = parse(r.json())
    except Exception as e:  # noqa: BLE001
        _status["error"] = f"durian.in store list could not be read: {type(e).__name__}: {e}"[:300]
        print(f"[website-stores] {_status['error']}")
        return status()
    why = accept(stores, _snapshot)
    if why:
        _status["error"] = why
        print(f"[website-stores] NOT applied — {why}")
        return status()
    _snapshot = {"fetched_at": _now(), "stores": stores}
    _status["error"] = None
    try:
        os.makedirs(os.path.dirname(_PATH), exist_ok=True)
        tmp = f"{_PATH}.tmp"
        with open(tmp, "w") as f:
            json.dump(_snapshot, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _PATH)
    except Exception as e:  # noqa: BLE001
        print(f"[website-stores] snapshot write failed: {e}")
    print(f"[website-stores] {len(stores)} open stores on durian.in")
    return status()


def status() -> dict:
    snap = snapshot()
    return {"enabled": config.WEBSITE_STORES_SYNC_ENABLED,
            "fetched_at": (snap or {}).get("fetched_at"),
            "count": len((snap or {}).get("stores") or []),
            "checked_at": _status["checked_at"], "error": _status["error"]}


def problems() -> list[dict]:
    """For the daily alert email: the sync is failing or being refused."""
    s = status()
    if not s["enabled"] or not s["error"]:
        return []
    return [{"what": "Store list sync with durian.in", "detail": s["error"],
             "using": (f"last good list from {s['fetched_at']} ({s['count']} stores)"
                       if s["fetched_at"] else "the built-in store list")}]


# ── Matching the website's stores to ours ─────────────────────────────────────

def _place_words(name: str) -> frozenset:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return frozenset(w for w in words if w not in _BRAND and len(w) > 1)


def _km(a, b) -> float | None:
    if None in (a.get("lat"), a.get("lon"), b.get("lat"), b.get("lon")):
        return None
    la1, lo1, la2, lo2 = map(math.radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(h))


def _same_line(ours: dict, web: dict) -> bool:
    return web["vertical"] in (ours.get("verticals") or [ours.get("primary_vertical")])


def match(ours: list[dict], web: list[dict]) -> dict:
    """{our id: website slug}, one to one. By slug, then the same place name in
    the same line, then the same line within WEBSITE_STORES_MATCH_KM. A store
    that matches nothing is simply not on the website."""
    out, taken = {}, set()
    by_slug = {w["slug"]: w for w in web}
    for s in ours:
        w = by_slug.get(re.sub(r"\s+", "", s["id"]).lower())
        if w and _same_line(s, w) and w["slug"] not in taken:
            out[s["id"]] = w["slug"]
            taken.add(w["slug"])
    for s in ours:
        if s["id"] in out:
            continue
        mine = {_place_words(s.get(k)) for k in ("name", "card_name") if s.get(k)} - {frozenset()}
        hits = [w for w in web if w["slug"] not in taken and _same_line(s, w)
                and _place_words(w["name"]) in mine]
        if len(hits) == 1:
            out[s["id"]] = hits[0]["slug"]
            taken.add(hits[0]["slug"])
    for s in ours:
        if s["id"] in out:
            continue
        near = sorted(((d, w) for w in web if w["slug"] not in taken and _same_line(s, w)
                       for d in [_km(s, w)] if d is not None
                       and d <= config.WEBSITE_STORES_MATCH_KM), key=lambda x: x[0])
        if near:
            out[s["id"]] = near[0][1]["slug"]
            taken.add(near[0][1]["slug"])
    return out


def as_store(web: dict) -> dict:
    """A website store we don't have, in the registry's shape (no CRM owner)."""
    return {"id": f"web-{web['slug']}", "name": web["name"], "card_name": web["card_name"],
            "verticals": [web["vertical"]], "primary_vertical": web["vertical"],
            **{k: web[k] for k in ("city", "address", "pincode", "phone", "manager", "email",
                                   "timing", "map_url", "store_type", "lat", "lon") if web.get(k)},
            "crm_owner_id": "", "from_website": True}


# ── Daily loop ────────────────────────────────────────────────────────────────

def _seconds_until_next_run() -> float:
    now = datetime.now(IST)
    target = now.replace(hour=config.WEBSITE_STORES_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def run_forever():
    """At boot, then daily (before the 9:15 IST alert email)."""
    if not config.WEBSITE_STORES_SYNC_ENABLED:
        return
    while True:
        try:
            await refresh()
        except Exception as e:  # noqa: BLE001
            print(f"[website-stores] refresh failed: {e}")
        await asyncio.sleep(_seconds_until_next_run())
