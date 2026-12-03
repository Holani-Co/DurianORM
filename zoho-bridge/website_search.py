# Live durian.in product search via Unbxd — the storefront's own search
# service, so the agent sees exactly what a customer browsing the site sees:
# current, sellable products with live prices, real listing links and the
# site's own taxonomy ("l shaped sofa" → Sectional Sofas, never a corner
# table). This replaced price-sheet search as the customer-facing product
# source: the monthly sheet also carries items the site no longer sells,
# which used to surface dead families with no link and wrong-category rows.
# The keys are the site's PUBLIC client-side search credentials (shipped to
# every browser inside durian.in's frontend JS); env-overridable in case the
# site rotates them. The price sheet remains the source for EMI/SKU internals.

import re
from urllib.parse import urlsplit

import httpx

import config

# Trim the payload to what we serve — the full feed is ~60 fields/row.
_FIELDS = ",".join((
    "title", "category", "mrp", "sellingPrice", "productURL", "imageURL",
    "availability", "onlineStock", "exclusive", "discontinuedProducts",
    "productId", "_root_", "vertical", "categorySlug"))

# A category's own listing page on durian.in, built from the feed's
# categorySlug — the site's real slug, odd ones included ("sofa-cum-bed",
# "ottoman-stools", "tvunit22"; all checked live, 3 Dec 2026). Lets the agent
# send "all our Lounge Chairs" as one link (ISS-768: the team sent
# /buy-furniture/lounge-chairs by hand).
_CATEGORY_PAGE = "https://www.durian.in/buy-furniture/"
_SLUG_OK = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def category_page(slug) -> str:
    slug = str(_first(slug) or "").strip().lower()
    return _CATEGORY_PAGE + slug if _SLUG_OK.fullmatch(slug) else ""

# The same feed also carries rows that are NOT on the public storefront: the
# B2B catalogue, private-label items and Full Home Customisation modules. Their
# productURL is a bare slug glued onto the domain ("https://www.durian.in" +
# "presley21" → "https://www.durian.inpresley21"), there is no page behind it
# (404 even with the "/" restored) and most carry no price. A customer's
# "6 seater dining table" matched only two such private rows (conv 12721); the
# send-guardrail then held every reply quoting them, so the customer got
# nothing. Only rows with a real durian.in page are products we can offer, and
# B2B/private rows stay out even if the site ever gives them a URL.
_NON_RETAIL_VERTICALS = {"b2b catalogue", "private"}


def _first(v):
    return v[0] if isinstance(v, (list, tuple)) and v else v


def _true(v) -> bool:
    return str(v).strip().lower() in ("true", "1", "y", "yes")


def storefront_link(url: str) -> bool:
    """A real durian.in page: http(s), a durian.in host, and a path."""
    try:
        u = urlsplit(url or "")
        host = (u.hostname or "").rstrip(".")
    except ValueError:
        return False
    return (u.scheme in ("https", "http")
            and (host == "durian.in" or host.endswith(".durian.in"))
            and bool(u.path.strip("/")))


def normalize(body: dict, rows: int) -> list[dict]:
    """Unbxd response → one entry per product (variant rows share a _root_ —
    first wins, storefront relevance order), live storefront items only."""
    out, seen = [], set()
    for p in (body.get("response") or {}).get("products") or []:
        root = str(p.get("_root_") or p.get("productId") or p.get("title"))
        if root in seen:
            continue
        seen.add(root)
        if _true(p.get("discontinuedProducts")) or not _true(p.get("availability")):
            continue
        if str(p.get("vertical") or "").strip().lower() in _NON_RETAIL_VERTICALS:
            continue
        title = (p.get("title") or "").strip()
        url = (p.get("productURL") or "").strip()
        if not title or not storefront_link(url):
            continue
        out.append({
            "title": title,
            "category": str(_first(p.get("category")) or "").strip(),
            "mrp": p.get("mrp"),
            "selling_price": p.get("sellingPrice") or p.get("mrp"),
            "url": url,
            "image": (p.get("imageURL") or "").strip(),
            "in_store_exclusive": (p.get("exclusive") or "") == "In-store Exclusive",
            "category_url": category_page(p.get("categorySlug")),
        })
        if len(out) >= rows:
            break
    return out


_SORTS = {"price_desc": "sellingPrice desc", "price_asc": "sellingPrice asc"}


def _params(query: str, rows: int, sort: str = "",
            min_price=None, max_price=None) -> dict:
    """Unbxd request params. The price axis exists because keyword relevance
    ranks cheap/popular first: 'premium centre table' returns the same budget
    rows plus off-category noise, while `sort=sellingPrice desc` on the plain
    noun query surfaces the ₹50k+ tier the customer actually asked for
    (conv 5569). Sort and range filter are Unbxd-native, verified live."""
    p = {"q": query, "rows": max(rows * 4, 16), "fields": _FIELDS}
    if sort in _SORTS:
        p["sort"] = _SORTS[sort]
    # 0 means UNSET, not "free": schema-filling models send min_price=0,
    # max_price=0 for every call, and a real ₹0 cap would filter out the
    # whole catalog.
    lo = min_price if min_price else None
    hi = max_price if max_price else None
    if lo is not None or hi is not None:
        p["filter"] = (f"sellingPrice:[{int(lo) if lo is not None else '*'} "
                       f"TO {int(hi) if hi is not None else '*'}]")
    return p


# Customer words the storefront files differently. durian.in sells dining only
# as SETS ("4/6/8 Seater Dining Sets"): no sellable row is a "dining table", and
# the site's own search redirects "dining table" to /buy-furniture/
# dining-room-sets. So "6 seater dining table" found nothing sellable while
# "6 seater dining set" finds them all (conv 12721). Used only as a retry when
# the customer's words find nothing, so a future standalone-table range still
# wins on its own name.
_STOREFRONT_WORDS = ((re.compile(r"\bdining[\s-]+tables?\b", re.I), "dining set"),)


def storefront_query(query: str) -> str:
    q = query or ""
    for pat, repl in _STOREFRONT_WORDS:
        q = pat.sub(repl, q)
    return q


# Customer names for a chair durian.in sells as a Lounge Chair (Living > Living
# Chairs > Lounge Chairs). The site's search knows none of them: "grandfather
# chair" just matches "chair" and returns an office chair, a dining chair and
# ottomans; "wing chair", "accent chair" and "arm chair" find nothing or the
# same noise (ISS-768, conv 15067). They are swapped BEFORE the search (not as
# an empty-result retry) because the noise is not empty. "wingback chair" is
# left alone — the site finds Beverly for it. Office / dining / study chairs
# keep their own words.
_CUSTOMER_WORDS = (
    (re.compile(r"\b(?:grand\s*-?\s*father|wing(?!\s*-?\s*back)|accent|easy|arm|"
                r"living\s*room)\s*-?\s*(?:arm\s*-?\s*)?chairs?\b", re.I),
     "lounge chair"),
    (re.compile(r"\bsettees?\b", re.I), "sofa"),
)
_KEEP_CHAIR_WORDS = re.compile(
    r"\b(?:office|dining|study|gaming|ergonomic|computer|desk|bar|kids?)\b", re.I)


def customer_query(query: str) -> str:
    """The customer's words in the storefront's vocabulary (see above)."""
    q = query or ""
    if _KEEP_CHAIR_WORDS.search(q):
        return q
    for pat, repl in _CUSTOMER_WORDS:
        q = pat.sub(repl, q)
    return q


async def search(query: str, rows: int = 4, sort: str = "",
                 min_price=None, max_price=None) -> list[dict]:
    """Top live products for a customer query. Raises on network/API failure —
    the skill layer turns that into an honest 'search unavailable'."""
    url = (f"{config.UNBXD_SEARCH_URL}/{config.UNBXD_API_KEY}/"
           f"{config.UNBXD_SITE_KEY}/search")
    async with httpx.AsyncClient(timeout=8) as client:
        async def run(q: str) -> list[dict]:
            r = await client.get(url, params=_params(q, rows, sort,
                                                     min_price, max_price))
            r.raise_for_status()
            return normalize(r.json(), rows)

        query = customer_query(query)
        found = await run(query)
        retry = storefront_query(query)
        if not found and retry != query:
            found = await run(retry)
        return found


# ── One product's own "Product Details" (ISS-383) ─────────────────────────────
# The storefront's product page shows a Product Details table (assembly,
# dimensions, material, warranty, care …) that the page loads from this same
# feed. "Does the Juda chest of drawers need assembly?" was answered "the
# catalogue does not specify" (conv 12188) while the feed said Knock Down.
_DETAIL_FIELDS = ",".join((
    "title", "productURL", "availability", "discontinuedProducts", "vertical", "_root_",
    "productId", "category", "assemblyType", "dimension", "widthMm", "depthMm", "heightMm",
    "warranty", "primaryMaterial", "materialType", "frameMaterial", "finish",
    "primaryColour", "noOfDrawers", "storageType", "size", "madeToOrder",
    "careMaintenance"))

# What each assembly value means for the customer. Durian's product pages list
# "Free Installation and Assembly — product assembly with no extra charges, by
# trained professionals", so a knock-down piece is assembled at home for free.
ASSEMBLY_MEANING = {
    "knock down": "Delivered in parts (knock-down) and assembled at your home by "
                  "Durian's trained team — assembly is free, no extra charge.",
    "assembly not required": "Comes ready to use — no assembly needed.",
    "pre assembled": "Delivered pre-assembled — ready to use.",
}


def _slug(text: str) -> str:
    path = urlsplit(text).path if "://" in (text or "") else ""
    m = re.search(r"/product/([^/?#]+)", path or "")
    return m.group(1).lower() if m else ""


def _join(v) -> str:
    vals = v if isinstance(v, (list, tuple)) else [v]
    return ", ".join(str(x).strip() for x in vals if str(x or "").strip())


def _care(v) -> list[str]:
    raw = _join(v).replace("&bull;", "\n").replace("•", "\n")
    lines = [re.sub(r"\s+", " ", x).strip(" .") for x in raw.split("\n")]
    return [x + "." for x in lines if len(x) > 3][:3]


def product_details_row(p: dict) -> dict:
    """The customer-facing facts of one feed row — only what the feed holds."""
    assembly = _join(p.get("assemblyType"))
    out = {"title": (p.get("title") or "").strip(), "link": (p.get("productURL") or "").strip(),
           "category": _join(p.get("category")),
           "assembly": assembly,
           "assembly_means": ASSEMBLY_MEANING.get(assembly.lower(), ""),
           "dimensions": _join(p.get("dimension")),
           "warranty": _join(p.get("warranty")),
           "material": _join(p.get("primaryMaterial") or p.get("materialType")
                             or p.get("frameMaterial")),
           "finish": _join(p.get("finish")), "colour": _join(p.get("primaryColour")),
           "drawers": _join(p.get("noOfDrawers")), "storage": _join(p.get("storageType")),
           "size": _join(p.get("size")),
           "made_to_order": _true(_first(p.get("madeToOrder"))),
           "care": _care(p.get("careMaintenance"))}
    return {k: v for k, v in out.items() if v not in ("", [], None, False)}


async def product_details(product: str) -> dict | None:
    """The Product Details of the product the customer means — its durian.in
    link (exact page) or its name (best storefront match). None if not found.
    Raises on network/API failure."""
    product = (product or "").strip()
    slug = _slug(product)
    query = re.sub(r"[-_]+", " ", slug) if slug else product
    if not query:
        return None
    url = (f"{config.UNBXD_SEARCH_URL}/{config.UNBXD_API_KEY}/"
           f"{config.UNBXD_SITE_KEY}/search")
    async with httpx.AsyncClient(timeout=8) as client:
        r = await client.get(url, params={"q": query, "rows": 24, "fields": _DETAIL_FIELDS})
        r.raise_for_status()
        rows = (r.json().get("response") or {}).get("products") or []
    live = [p for p in rows
            if not _true(p.get("discontinuedProducts"))
            and str(p.get("vertical") or "").strip().lower() not in _NON_RETAIL_VERTICALS
            and storefront_link(p.get("productURL") or "")]
    if slug:      # the exact page the customer linked, else the closest match
        live = [p for p in live if _slug(p.get("productURL") or "") == slug] or live
    return product_details_row(live[0]) if live else None
