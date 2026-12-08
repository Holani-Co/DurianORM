# Durian item codes (ISS-647). Customers quote the code printed on their
# product or invoice ("RICH/37827/HB", "ADILON/CT") — conv 13665: the agent
# asked whether "RlCH/37827 /HB" was an order or invoice number; it is a
# Workspaces office chair (RICH = revolving leatherette chair, HB = high back).
#
# The list comes from durian.in's own product search API (the one its pages
# use): the Workspaces range (is_private = y, durian.in/workspaces) and the main
# range (Furniture, B2B catalogue, Full Home Customisation, Doors), refreshed at
# boot and daily, kept in item_codes.json. A code is only ever recognised when
# it is on that list (exact, a listed parent code, or a listed family), so dates,
# "and/or" or invoice numbers never match.

import asyncio
import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx

_API = "https://www.durian.in/backend/api/search_elastic/"
_PATH = os.environ.get("ITEM_CODES_PATH",
                       os.path.join(os.path.dirname(__file__), "item_codes.json"))
_FIELDS = ["name", "sku", "slug", "product_category_name", "category",
           "custom_fields.field_name", "custom_fields.value", "verticle"]
# Product facts worth repeating to a customer (the API carries tender text too).
_KEEP_FIELDS = {"Back Type": "back", "Variation": "variation", "Primary Material": "material",
                "Primary Colour": "colour", "Dimension": "size", "Warranty": "warranty"}
_BACK = {"HB": "High Back", "MB": "Medium Back", "LB": "Low Back"}
_IST = timezone(timedelta(hours=5, minutes=30))

_index: dict = {}          # normalised code → product
_families: dict = {}       # family (first part) → [codes]
last_status: dict = {}


def _norm(code: str) -> str:
    return re.sub(r"\s*/\s*", "/", str(code or "").strip().upper()).strip(" ./-")


def _family(code: str) -> str:
    return _norm(code).split("/")[0]


def _row(src: dict, workspaces: bool) -> dict:
    facts = {}
    for f in src.get("custom_fields") or []:
        key = _KEEP_FIELDS.get(f.get("field_name"))
        val = (f.get("value") or [""])[0] if isinstance(f.get("value"), list) else f.get("value")
        if key and val:
            facts[key] = str(val)
    slug = src.get("slug") or ""
    return {"code": src.get("sku") or src.get("name") or "",
            "name": src.get("name") or "",
            "category": src.get("product_category_name") or "",
            "range": "Workspaces (office)" if workspaces else (src.get("verticle") or ""),
            "url": f"https://www.durian.in/product/{slug}" if slug else "",
            **facts}


def _load(doc: dict) -> None:
    global _index, _families
    idx, fam = {}, {}
    for p in doc.get("products") or []:
        idx.setdefault(_norm(p.get("code")), p)
        name = _norm(p.get("name"))
        if "/" in name:                 # "RICH/37826" — a parent code, not a title
            idx.setdefault(name, p)
        fam.setdefault(_family(p.get("code")), []).append(p)
    _index, _families = idx, fam


def _read() -> None:
    try:
        with open(_PATH, encoding="utf-8") as f:
            _load(json.load(f))
    except (OSError, ValueError):
        pass


async def _query(private: str) -> list[dict]:
    body = {"table_name": "EngageboostProducts", "website_id": 1, "data": {
        "query": {"bool": {"must": [{"match": {"is_private": private}},
                                    {"match": {"visible_in_listing": "Y"}},
                                    {"match": {"isdeleted": "n"}},
                                    {"match": {"isblocked": "n"}}]}},
        "from": 0, "size": 10000, "_source": _FIELDS}}
    async with httpx.AsyncClient(timeout=60, headers={"User-Agent": "Mozilla/5.0"}) as c:
        r = await c.post(_API, json=body)
        r.raise_for_status()
        return [h.get("_source") or {} for h in (r.json().get("hits") or {}).get("hits") or []]


async def refresh() -> dict:
    """Re-read both ranges from durian.in and save them. The previous list stays
    in use if the site fails."""
    global last_status
    rows = [_row(s, True) for s in await _query("y")] + \
           [_row(s, False) for s in await _query("n")]
    rows = [r for r in rows if r["code"]]
    if not rows:
        raise RuntimeError("durian.in returned no products")
    doc = {"refreshed_at": datetime.now(_IST).isoformat(), "products": rows}
    tmp = _PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, _PATH)
    _load(doc)
    last_status = {"at": doc["refreshed_at"], "products": len(rows)}
    print(f"[item-codes] {len(rows)} products ({len(_index)} codes)")
    return last_status


async def run_forever():
    """Refresh at boot, then daily at 05:00 IST. Boot-safe."""
    _read()
    while True:
        try:
            await refresh()
        except Exception as e:  # noqa: BLE001
            print(f"[item-codes] refresh failed: {e}")
        now = datetime.now(_IST)
        nxt = now.replace(hour=5, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())


# "RlCH/37827 /HB..", "ADILON / CT", "70008/HB/STANDARD": a word or number,
# then one or more "/part" (spaces around the slash allowed).
_CANDIDATE_RE = re.compile(r"(?<![\w/])([A-Za-z0-9][A-Za-z0-9\-]{1,15}(?:\s*/\s*[A-Za-z0-9][A-Za-z0-9\-]{0,15}){1,4})")
_LOOKALIKE = str.maketrans({"L": "I", "I": "L", "0": "O", "O": "0", "1": "I"})


def _spellings(code: str) -> list[str]:
    """The code as typed, then with one look-alike letter swapped in its first
    part ("RLCH" → "RICH": a small L typed for a capital I)."""
    head, _, tail = code.partition("/")
    out = [code]
    for i, ch in enumerate(head):
        swap = ch.translate(_LOOKALIKE)
        if swap != ch:
            out.append(head[:i] + swap + head[i + 1:] + ("/" + tail if tail else ""))
    return out


def resolve(raw: str) -> dict | None:
    """What a typed code is, or None when it is not a Durian code.
    match = exact | variants (a listed parent code) | family (same model family,
    this number not listed — an older or unlisted variant)."""
    if not _index:
        _read()
    for code in _spellings(_norm(raw)):
        if code in _index:
            return {"typed": raw, "code": code, "match": "exact", "product": _index[code]}
        kids = [p for k, p in _index.items() if k.startswith(code + "/")]
        if kids:
            return {"typed": raw, "code": code, "match": "variants",
                    "product": kids[0], "variants": sorted({p["code"] for p in kids})[:6]}
        fam = _families.get(code.split("/")[0])
        # A family needs a numbered or suffixed code ("RICH/37827/HB"), never a
        # bare word, so "and/or" can't land on a family called AND.
        if fam and "/" in code:
            cats = Counter(p["category"] for p in fam if p["category"]).most_common(1)
            back = next((_BACK[s] for s in code.split("/")[1:] if s in _BACK), "")
            same_back = [p for p in fam if back and p.get("back") == back] or fam
            return {"typed": raw, "code": code, "match": "family",
                    "family": code.split("/")[0], "category": cats[0][0] if cats else "",
                    "range": fam[0].get("range", ""), "back": back,
                    "closest": same_back[0]}
    return None


def find(text: str) -> list[dict]:
    """Every Durian item code in a message, resolved (at most 3)."""
    out, seen = [], set()
    for m in _CANDIDATE_RE.finditer(text or ""):
        hit = resolve(m.group(1))
        if hit and hit["code"] not in seen:
            seen.add(hit["code"])
            out.append(hit)
        if len(out) >= 3:
            break
    return out


def describe(hit: dict) -> str:
    """One line naming the product behind a code (for the agent and the team)."""
    if hit["match"] in ("exact", "variants"):
        p = hit["product"]
        bits = [p.get("category"), p.get("back") or p.get("variation"), p.get("material"),
                p.get("colour"), p.get("size"), p.get("warranty") and f"{p['warranty']} warranty"]
        what = ", ".join(b for b in bits if b)
        extra = f" (variants: {', '.join(hit['variants'])})" if hit["match"] == "variants" else ""
        return (f"{hit['code']} = {what or p.get('name')} — {p.get('range')} range{extra}"
                + (f", {p['url']}" if p.get("url") else ""))
    c = hit["closest"]
    back = f", {hit['back']}" if hit["back"] else ""
    return (f"{hit['code']} = {hit['family']} model, {hit['category'] or 'product'}{back} — "
            f"{hit['range']} range (this exact number isn't listed now — likely an "
            f"older variant; closest listed: {c['code']}"
            + (f", {c['url']}" if c.get("url") else "") + ")")


_read()
