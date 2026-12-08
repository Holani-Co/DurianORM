# ISS-646 (convs 13683, 13604): DE#23456 not recognised as an order number; an
# SMS OTP ("4821") taken as one; no order was ever looked up in chat.
import asyncio

import pytest

import order_status as os_
import social_agent as sa

ORDER = {"order_id": "12345", "order_number": "D#12345", "channel_order": "DE#23456",
         "status": "Dispatched", "created_date": "2026-11-09 00:46:16",
         "delivery_date": "2026-11-24 00:00:00", "payment_method": "Razorpay",
         "gross_amount": "12000", "customer_name": "Ravi Kumar",
         "customer_phone": "+91 98765 43210", "delivery_address": "MG Road, Pune",
         "items": [{"name": "Cove Office Chair", "quantity": 1}]}
STRANGER = {**ORDER, "order_id": "4000", "order_number": "D#4821", "channel_order": "",
            "customer_phone": "9123456780"}


@pytest.fixture
def bms(monkeypatch):
    calls = {"id": [], "phone": []}

    async def by_id(oid):
        calls["id"].append(oid)
        return {"12345": ORDER, "4821": STRANGER}.get(str(oid))

    async def by_phone(phone, limit=5):
        calls["phone"].append(phone)
        return [ORDER] if phone == "9876543210" else []
    monkeypatch.setattr(os_.bms, "get_order_by_id", by_id)
    monkeypatch.setattr(os_.bms, "get_orders_by_phone", by_phone)
    return calls


def run(texts, wa=""):
    return asyncio.run(os_.check(texts, wa))


def test_refs():
    assert os_.refs(["DE#23456"]) == [("master", "DE#23456")]
    assert os_.refs(["Order number DE #23456"]) == [("master", "DE#23456")]
    assert os_.refs(["my order is D#12345"]) == [("order", "12345")]
    assert os_.refs(["order id 12345"]) == [("order", "12345")]
    assert os_.refs(["4821"]) == []                               # bare number
    assert os_.refs(["4821 is your OTP for Durian"]) == []        # OTP message
    assert os_.refs(["9876543210"]) == []


def test_whatsapp_master_id_found_without_asking_phone(bms):
    res = run(["DE#23456"], wa="9876543210")
    assert res["status"] == "found" and res["orders"][0]["order_number"] == "D#12345"
    o = res["orders"][0]
    assert o["delivery_date"] == "24 Nov 2026" and o["status"] == "Dispatched"
    assert not {"delivery_address", "gross_amount", "payment_method", "customer_name"} & set(o)


def test_whatsapp_no_id_uses_their_number(bms):
    res = run(["where is my order?"], wa="9876543210")
    assert res["status"] == "found" and bms["phone"] == ["9876543210"]


def test_whatsapp_no_orders_asks_for_id_and_flags_bare_number(bms):
    res = run(["Track your Order", "4821"], wa="9000000000")
    assert res == {"status": "need_order_id", "bare_number": True}
    assert bms["id"] == []                                        # 4821 never looked up


def test_otp_message(bms):
    assert run(["Your OTP is 4821. Do not share"], wa="9000000000")["status"] == "otp"


def test_instagram_needs_phone_then_verifies(bms):
    assert run(["where is my order D#12345"]) == {"status": "need_phone", "have_order_id": True}
    assert run(["D#12345", "9876543210"])["status"] == "found"


def test_other_customers_order_never_shared(bms):
    res = run(["order D#4821", "9876543210"])
    assert res["status"] == "not_verified" and "orders" not in res


def test_skill_notes(bms, monkeypatch):
    ctx = {"channel": "whatsapp", "incoming_all": ["Track your Order", "4821"],
           "conv": {"meta": {"sender": {"phone_number": "+919000000000"}}}}
    res = asyncio.run(sa._sk_check_order(ctx))
    assert res["status"] == "need_order_id" and "OTP" in res["note"] and "phone" in res["note"]
    ig = {"channel": "instagram", "incoming_all": ["DE#23456"], "conv": {}}
    res = asyncio.run(sa._sk_check_order(ig))
    assert res["status"] == "need_phone" and "order ID" not in res["note"]


def test_order_id_alone_is_not_gibberish():
    assert sa._could_be_real("DE#23456")
