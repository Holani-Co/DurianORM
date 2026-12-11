"""ISS-889 / ISS-255: closed stores (Lucknow Alambagh, Jaipur Adarsh Nagar) were
sent to customers because the store list came from a March export. durian.in's
own store locator now decides which stores are open; Settings → Stores still
wins. Made-up stores only."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import store_locator as sl  # noqa: E402
import website_stores as ws  # noqa: E402


def _web(slug, name, vert="Furniture", lat=26.85, lon=80.95, **kw):
    return {"slug": slug, "name": name, "verticle": vert, "isblocked": "n", "isdeleted": "n",
            "latitude": str(lat), "longitude": str(lon), "city": "Lucknow",
            "zipcode": "226010", **kw}


_OURS = [
    {"id": "store-a", "name": "Durian Furniture - Lucknow - Arjunganj", "card_name":
     "Furniture - Lucknow - Arjunganj", "verticals": ["furniture"], "primary_vertical":
     "furniture", "lat": 26.80, "lon": 80.99, "crm_owner_id": "111"},
    {"id": "store-b", "name": "Durian Furniture - Lucknow - Alambagh", "card_name":
     "Furniture - Lucknow - Alambagh", "verticals": ["furniture"], "primary_vertical":
     "furniture", "lat": 26.81, "lon": 80.90, "crm_owner_id": "222"},
    {"id": "store-c", "name": "Pune Showroom- Some Dealer", "card_name": "Furniture - Pune",
     "verticals": ["furniture"], "primary_vertical": "furniture", "crm_owner_id": "333"},
    {"id": "store-d", "name": "Durian Furniture - Pune - Baner", "card_name":
     "Furniture - Pune - Baner", "verticals": ["furniture"], "primary_vertical": "furniture",
     "lat": 18.5590, "lon": 73.7868, "crm_owner_id": "444"},
]
_SITE = [_web("store-a", "Durian Furniture - Lucknow - Arjunganj"),
         _web("pune-x", "Durian Furniture - Pune"),
         _web("baner-new-slug", "Durian Furniture - Baner Road", lat=18.5600, lon=73.7870),
         _web("meerut", "Durian Furniture - Meerut", phone="9000000001"),
         _web("closed", "Durian Furniture - Old Store", isblocked="y")]


def _setup(monkeypatch, override=None, site=_SITE, ours=_OURS):
    web = ws.parse({"storelocator_data": site}) if site is not None else None
    monkeypatch.setattr(ws, "_snapshot", {"fetched_at": "t", "stores": web} if web else None)
    monkeypatch.setattr(ws, "_loaded", True)
    monkeypatch.setattr(ws.config, "WEBSITE_STORES_SYNC_ENABLED", True)
    monkeypatch.setattr(sl, "_floor", lambda: [dict(s) for s in ours])
    monkeypatch.setattr(sl, "_override_doc", lambda: override or {})
    monkeypatch.setattr(sl.store_maps, "link_for", lambda s: "")
    return {s["id"]: s for s in sl._merged()}


def test_only_open_stores_are_read():
    web = ws.parse({"storelocator_data": _SITE})
    assert [w["slug"] for w in web] == ["store-a", "pune-x", "baner-new-slug", "meerut"]
    assert web[0]["vertical"] == "furniture" and web[0]["card_name"].startswith("Furniture")


def test_match_by_slug_name_then_place(monkeypatch):
    web = ws.parse({"storelocator_data": _SITE})
    m = ws.match(_OURS, web)
    assert m == {"store-a": "store-a", "store-c": "pune-x", "store-d": "baner-new-slug"}


def test_closed_store_is_hidden_and_new_store_added(monkeypatch):
    stores = _setup(monkeypatch)
    assert stores["store-a"]["live"] and stores["store-a"]["on_website"] is True
    assert not stores["store-b"]["live"] and stores["store-b"]["off_reason"] == "website"
    new = stores["web-meerut"]
    assert new["live"] and new["from_website"] and new["needs_owner"]
    assert new["phone"] == "9000000001"
    live_ids = {s["id"] for s in sl._stores()}
    assert "store-b" not in live_ids and "web-meerut" in live_ids
    assert "web-meerut" in sl.floor_ids()        # editable in Settings


def test_settings_decides_first(monkeypatch):
    stores = _setup(monkeypatch, {
        "stores": {"store-a": {"disabled": True}, "store-b": {"keep_on": True},
                   "web-meerut": {"crm_owner_id": "555"}},
        "new_stores": [{"id": "added-1", "vertical": "furniture", "card_name":
                        "Furniture - Kanpur", "address": "x", "city": "Kanpur",
                        "pincode": "208001"}]})
    assert not stores["store-a"]["live"] and stores["store-a"]["off_reason"] == "settings"
    assert stores["store-b"]["live"] and stores["store-b"]["keep_on"]
    assert stores["added-1"]["live"]                         # added here → always shown
    assert stores["web-meerut"]["crm_owner_id"] == "555" and not stores["web-meerut"]["needs_owner"]


def test_no_website_list_keeps_the_registry(monkeypatch):
    stores = _setup(monkeypatch, site=None)
    assert all(s["live"] and s["on_website"] is None for s in stores.values())


def test_a_bad_fetch_never_replaces_the_good_list(monkeypatch):
    monkeypatch.setattr(ws.config, "WEBSITE_STORES_MIN_COUNT", 3)
    monkeypatch.setattr(ws.config, "WEBSITE_STORES_MIN_RATIO", 0.8)
    good = {"stores": [{}] * 10}
    assert ws.accept([{}] * 2, good).startswith("durian.in returned only 2")
    assert "against 10 last time" in ws.accept([{}] * 7, good)
    assert ws.accept([{}] * 9, good) == ""


def test_refresh_keeps_last_good_on_error(monkeypatch, tmp_path):
    monkeypatch.setattr(ws, "_PATH", str(tmp_path / "w.json"))
    monkeypatch.setattr(ws, "_loaded", True)
    monkeypatch.setattr(ws.config, "WEBSITE_STORES_SYNC_ENABLED", True)
    monkeypatch.setattr(ws.config, "WEBSITE_STORES_MIN_COUNT", 2)
    good = {"fetched_at": "earlier", "stores": [{"slug": "a"}, {"slug": "b"}]}
    monkeypatch.setattr(ws, "_snapshot", good)

    class _Boom:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url): raise RuntimeError("down")
    monkeypatch.setattr(ws.httpx, "AsyncClient", _Boom)
    st = asyncio.run(ws.refresh())
    assert st["fetched_at"] == "earlier" and st["count"] == 2 and "could not be read" in st["error"]
    assert ws.problems()[0]["using"].startswith("last good list from earlier")

    class _Ok(_Boom):
        async def get(self, url):
            class R:
                def raise_for_status(self): pass
                def json(self): return {"storelocator_data": _SITE}
            return R()
    monkeypatch.setattr(ws.httpx, "AsyncClient", _Ok)
    st = asyncio.run(ws.refresh())
    assert st["count"] == 4 and st["error"] is None and ws.problems() == []
    assert (tmp_path / "w.json").exists()
