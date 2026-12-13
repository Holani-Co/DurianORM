"""ISS-907: Walkin furniture deals → Google review request with the store's own review link."""
import crm_automation as ca
import store_locator
import store_maps

_LISTINGS = [
    {"title": "Durian Furniture - Pune - Baner", "vertical": "furniture", "pincode": "411045",
     "words": ["baner", "pune"], "link": "https://maps.example/baner",
     "review": "https://g.page/r/baner/review"},
    {"title": "Experience Centre for Doors - Pune", "vertical": "doors", "pincode": "411045",
     "words": ["pune"], "link": "https://maps.example/doors", "review": "https://g.page/r/doors/review"},
]
_STORE = {"id": "furniture-store-in-pune-baner", "name": "Pune Baner", "card_name": "Furniture - Pune - Baner",
          "city": "Pune", "pincode": "411045", "primary_vertical": "furniture", "crm_owner_id": "77"}


def test_walkin_rule_is_in_the_defaults_and_old_docs_switched_off():
    rule = next(r for r in ca.DEFAULT_DOC["rules"] if r["id"] == "furniture_walkin_review")
    assert not rule["enabled"] and rule["stage"] == "Walkin" and rule["line"] == "furniture"
    assert rule["template"] == "durian_store_review" and rule["once_per_phone_days"] == 30
    assert rule["variables"] == [{"source": "store_review_link", "fallback": ""}]
    old = {"enabled": True, "team": [], "lines": [dict(ln) for ln in ca.DEFAULT_LINES], "rules": []}
    doc = ca.with_lines(old)
    assert any(r["id"] == "furniture_walkin_review" and not r["enabled"] for r in doc["rules"])
    assert ca.with_lines(doc) == doc
    assert "store_review_link" in ca.SOURCES


def test_review_link_is_the_owner_stores_own_listing(monkeypatch):
    monkeypatch.setattr(store_maps, "_listings", [dict(x) for x in _LISTINGS])
    assert store_maps.review_link_for(_STORE) == "https://g.page/r/baner/review"
    monkeypatch.setattr(store_locator, "store_for_owner",
                        lambda oid, name="": dict(_STORE) if str(oid) == "77" else None)
    deal = {"Owner": {"id": "77", "name": "Pune Showroom"}, "Stage": "Walkin"}
    assert ca.resolve_variable({"source": "store_review_link"}, deal, []) == "https://g.page/r/baner/review"
    assert ca.resolve_variable({"source": "store_review_link"},
                               {"Owner": {"id": "5", "name": "Ravi Kumar"}}, []) == ""


def test_no_review_link_when_the_listing_is_ambiguous(monkeypatch):
    two = [dict(_LISTINGS[0]), {**_LISTINGS[0], "review": "https://g.page/r/other/review"}]
    monkeypatch.setattr(store_maps, "_listings", two)
    assert store_maps.review_link_for(_STORE) == ""
