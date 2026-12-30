# ISS-784 (recurring — convs 13591, 18723, 17182): a customer who asks for a
# store gets the store card at once, with a greeting and nothing asked; and the
# store lookup understands "J P Nagar", "kirtinagar", areas with no store of
# their own ("Lower Parel" → Worli) and regions ("NCR").
import asyncio

import pytest

import store_answer
import store_locator
import social_agent as sa


def _cards(found):
    return [s["card_name"] for s in (found or {}).get("stores") or []]


@pytest.mark.parametrize("text,store", [
    ("I want to visit the J P Nagar showroom. Can you share the contact?", "Furniture - Bengaluru - JP Nagar"),
    ("please share whatsapp number so I can connect with the showroom sales rep. "
     "in J P Nagar, Bangalore.", "Furniture - Bengaluru - JP Nagar"),
    ("showroom ka number do JP Nagar wala", "Furniture - Bengaluru - JP Nagar"),
    ("kirtinagar store address", "Furniture - Delhi - Kirti Nagar"),
    ("noida sector 49 store", "Furniture - Noida - Sector 49"),
    ("store in Goregaon east", "Furniture - Mumbai - Goregaon"),
])
def test_named_store(text, store):
    assert store_locator.named_store("furniture", text)["card_name"] == store


@pytest.mark.parametrize("text", ["which road is your store on", "hi", "where is your store"])
def test_no_store_named(text):
    assert store_locator.named_store("furniture", text) is None


@pytest.mark.parametrize("text,ask", [
    ("I want to visit the J P Nagar showroom. Can you share the contact?", True),
    ("Where are you located in Mumbai", True),
    ("Are your showroom in loralparell", True),
    ("Kindly share your any location in NCR", True),
    ("where is your store", True),
    ("do you have the campbell sofa in stock", False),
    ("what is the price of sofa in jp nagar store", False),
    ("my sofa from your store is broken", False),
    ("hi", False),
])
def test_is_store_ask(text, ask):
    assert store_answer.is_store_ask(text) is ask


def test_area_without_a_store_gets_the_nearest():
    async def lookup(area, city):
        return {"pincode": "400013", "city": "Mumbai"}
    found = asyncio.run(store_answer.find("furniture", "I want nearest showroom in lower parel",
                                          ["Where in Mumbai"], lookup))
    assert found["how"] == "area" and _cards(found) == ["Furniture - Mumbai - Worli"]


def test_area_lookup_in_another_city_is_not_trusted():
    async def lookup(area, city):
        return {"pincode": "411001", "city": "Pune"}
    assert asyncio.run(store_answer.area_store("furniture", "lower parel", "Mumbai", lookup)) == []


def test_city_and_region_share_all_cards():
    mumbai = asyncio.run(store_answer.find("furniture", "Where are you located in Mumbai"))
    assert mumbai["how"] == "city" and "Furniture - Mumbai - Worli" in _cards(mumbai)
    ncr = asyncio.run(store_answer.find("doors", "Kindly share your any location in NCR"))
    assert _cards(ncr) == ["Doors - Delhi - Kirti Nagar", "Doors - Gurgaon - MG Road"]
    # a city with more stores than we list → the AI asks for the area
    assert asyncio.run(store_answer.find("furniture", "where is your store in Bangalore")) is None


def test_reply_greets_and_offers_a_visit():
    found = {"stores": [store_locator.named_store("furniture", "JP Nagar showroom")], "how": "named"}
    msg = store_answer.reply(found)
    assert msg.startswith("Thank you for reaching out to us! Here are the store details you asked for:")
    assert "JP Nagar" in msg and "📍" in msg and "book a store visit" in msg
    assert "name" not in msg.lower().replace("card_name", "")


def _fast(monkeypatch, texts, vertical="furniture"):
    sent = []

    async def send(conv_id, channel, text, conf, trace, note=""):
        sent.append(text)
    monkeypatch.setattr(sa, "_send", send)
    msgs = [{"message_type": 0, "content": t, "private": False} for t in texts]
    res = asyncio.run(sa._store_fast_path(1, "whatsapp", vertical, msgs, {"meaning": "", "language": "english"}))
    return res, sent


def test_fast_path_sends_the_card_and_asks_nothing(monkeypatch):
    res, sent = _fast(monkeypatch, ["hi", "I want to visit the J P Nagar showroom. Can you share the contact?"])
    assert res["handled"] == "store_fast_path" and len(sent) == 1
    assert "Furniture - Bengaluru - JP Nagar" in sent[0]
    for asked in ("contact number", "pincode", "what are you looking for", "full name"):
        assert asked not in sent[0].lower()


def test_fast_path_leaves_other_questions_to_the_ai(monkeypatch):
    res, sent = _fast(monkeypatch, ["do you have the campbell sofa in stock"])
    assert res is None and sent == []
    res, sent = _fast(monkeypatch, ["where is your store"])          # no place → AI asks the area
    assert res is None and sent == []


def test_store_answers_never_ask_for_details():
    assert "Do NOT ask for their name" in sa._STORE_NEXT
    prompt = sa._system_prompt("", "Whatsapp Furniture", "furniture", sa.profile_mod.now(),
                               "", "", 1, "", "", channel="whatsapp")
    assert "STORE QUESTIONS ARE ANSWERED, NOTHING ASKED" in prompt
    assert "USE WHAT WE HOLD BEFORE ASKING" in prompt


# --- ISS-1079 (chats 26361, 25849): the words "Durian Doors" were read as the
#     Gurgaon store's locality, so every city got the Gurgaon card

@pytest.mark.parametrize("place,store", [
    ("Indore", "Doors - Indore"),
    ("Lucknow", "Doors - Lucknow - Vibhuti Khand"),
    ("Hyderabad", "Doors - Hyderabad - Kukatpally"),
    ("Coimbatore", "Doors - Coimbatore-RS Puram"),
    ("Goregaon", "Doors - Mumbai - Goregaon"),
    ("Gurgaon", "Doors - Gurgaon - MG Road"),
    ("MG Road", "Doors - Gurgaon - MG Road"),
    ("JP Nagar", "Doors - Bengaluru - JP Nagar"),
    ("MG Road, Bengaluru", "Doors - Bengaluru - JP Nagar"),
])
def test_doors_store_is_the_place_the_customer_named(place, store):
    for text in (place, f"{place} The customer wants the address of the Durian Doors store in {place}."):
        found = asyncio.run(store_answer.find("doors", text, ["Your address"]))
        assert _cards(found) == [store], text


@pytest.mark.parametrize("place", ["Jaipur", "Barmer", "Pune"])
def test_doors_city_without_a_store_names_none(place):
    assert store_locator.named_store("doors", f"Durian Doors store in {place}") is None


def test_no_store_locality_holds_a_brand_word():
    for s in store_locator._stores():
        assert not any(b in w for w in store_locator._locality_words(s)
                       for b in ("durian", "door", "furniture", "showroom")), s["name"]


def test_locality_followed_by_another_city_is_not_that_store():
    named = store_locator.named_store
    assert named("furniture", "Vijay Nagar, Bangalore store address") is None
    assert named("furniture", "I am from Surat, share the Worli store address")["card_name"] == \
        "Furniture - Mumbai - Worli"
