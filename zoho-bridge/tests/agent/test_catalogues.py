"""ISS-933: "Send catalogue and location" got three sofas, a category page
called "our catalogue", and an ask for name, number and city. Dummy data only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

import catalogues as cat  # noqa: E402
import social_agent as sa  # noqa: E402
import test_units as tu  # noqa: E402

FURNITURE, DOORS = cat.CATALOGUES["furniture"][1], cat.CATALOGUES["doors"][1]


@pytest.mark.parametrize("text", [
    "Send catalogue and location", "Catalog & address plzz !!!!", "Pl share catalog",
    "Can u share me catlogue", "Door Skin Catloge", "provide catelouge in pdf file for selection",
    "Send me catalouge", "do u have the calalouge?", "Pl share us the broucher with price",
    "Kindly share brochure if any", "I want ur catlogue and pricelist", "we want catlogur",
    "Catalogue send karna ji", "please share cataloge", "Pls give your brochure & contact details",
    "कैटलॉग भेजिए"])
def test_customers_asking(text):
    assert cat.asks(text, "durian_enquiry")


@pytest.mark.parametrize("text", [
    "we manufacture office chairs, do you need our catalog and price?",
    "Let me know if you'd like to see our catalog", "We can provide catalog and price list",
    "Kindly check the catalog attached below", "I saw this sofa in your catalogue, price?",
    "I want a sofa", "Where is your showroom?", "https://www.durian.in/catalog"])
def test_not_an_ask(text):
    assert not cat.asks(text, "durian_enquiry")


def test_a_supplier_is_never_asking():
    assert not cat.asks("Furniture catalogue designing services", "vendor_offer")


@pytest.mark.parametrize("text,earlier,line,key", [
    ("Send catalogue", [], "furniture", "furniture"),
    ("Pl share catalog", ["I need flush doors for my flat", "ok"], "furniture", "doors"),
    ("catalogue for solid veneer doors", [], "furniture", "doors"),
    ("Office furniture catalog please", [], "furniture", "office"),
    ("Sofa catalogue pdf required", [], "fhc", "furniture"),
    ("please send catlogue", [], "fhc", "all"),
    ("wardrobe catalogue", [], "furniture", "all"),
    ("Pls share your catalogue", [], "doors", "doors"),
    ("catalogue please", [], "", "all")])
def test_which_catalogue(text, earlier, line, key):
    assert cat.pick(text, earlier, line) == key


def test_the_link_is_added_kept_or_brought_up_to_date():
    assert cat.ensure("Here are some sofas.", "furniture").startswith(
        f"You can browse our furniture catalogue here:\n{FURNITURE}\n\nHere are")
    has = f"Our furniture catalogue: {FURNITURE}\nAnything else?"
    assert cat.ensure(has, "furniture") == has
    old = "Doors catalogue: http://duriandoors.in/catalog/durian-doors-2020"
    assert cat.ensure(old, "doors") == f"Doors catalogue: {DOORS}"
    both = f"Furniture: {FURNITURE}\nDoors: {DOORS}"
    assert cat.ensure(both, "furniture") == both


def _turn(monkeypatch, reply, text="Send catalogue and location", kind="durian_enquiry", **kw):
    return tu._scripted_turn(
        monkeypatch, [("finish", {"reply": reply, "confidence": 95, "action": "send"})],
        surface=kw.pop("surface", ""), channel="website", latest=text,
        understood={"kind": kind, "language": "english"}, **kw)


def test_iss_933_replay(monkeypatch):
    res, cw = _turn(monkeypatch, "Please share your city or pincode so we can send you the "
                                 "nearest showroom.")
    sent = cw.public[0]["content"]
    assert FURNITURE in sent and "city or pincode" in sent
    prompt = cw.llm_calls[0]["input"][1]["content"]
    assert FURNITURE in prompt and "ask ONLY for their city or pincode" in prompt


def test_the_ai_sending_it_itself_is_not_held(monkeypatch):
    res, cw = _turn(monkeypatch, f"Here is our furniture catalogue: {FURNITURE}", "Send catalogue")
    assert [m["content"] for m in cw.public] == [f"Here is our furniture catalogue: {FURNITURE}"]


def test_other_messages_are_untouched(monkeypatch):
    res, cw = _turn(monkeypatch, "Our team will help you with the sofa range.", "I want a sofa")
    assert "/catalog" not in cw.public[0]["content"]
    assert "/catalog" not in cw.llm_calls[0]["input"][1]["content"]
