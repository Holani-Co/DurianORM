# Guardrail + profile unit tests — pure functions, zero LLM cost.
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import customer_profile as cp
import social_agent as sa



def _sync(handler):
    """Skill handlers may be async (find_showrooms is): run one to completion."""
    import asyncio
    import inspect

    def run(*a, **k):
        out = handler(*a, **k)
        return asyncio.run(out) if inspect.iscoroutine(out) else out
    return run


def test_mask_stored_phone():
    r = sa.mask_stored_phone("Your number is +91 95601 50835.", "9560150835", False)
    assert "50835" not in r.replace("ending 0835", "") and "ending 0835" in r
    assert sa.mask_stored_phone("call 9560150835", "9560150835", True) == "call 9560150835"
    assert sa.mask_stored_phone("₹204,880 price", "9560150835", False) == "₹204,880 price"


def test_reask_detector():
    prof = {"identity": {"phone": {"value": "9"}},
            "location": {"city": {"value": "Delhi"}}}
    assert sa.reasks_known_details("please share your Full Name and Zip Code", prof)
    assert sa.reasks_known_details("could you let us know which city you are in", prof)
    assert not sa.reasks_known_details("our team will reach out shortly", prof)
    assert not sa.reasks_known_details("please share your Full Name", {"identity": {}, "location": {}})
    # A name is never held in the profile, so asking for it is not a re-ask
    # (conv 9725: "share your full name and what you are planning" was held).
    assert not sa.reasks_known_details(
        "Could you please share your full name and what you are planning?", prof)
    assert sa.reasks_known_details("please share your contact number", prof)
    # The store lookup itself asked for a pincode → a location ask is fine,
    # and the name riding along with it must not trip the detector either.
    assert not sa.reasks_known_details(
        "Please share your full name and area pincode", prof, location_ask_ok=True)
    assert sa.reasks_known_details("please share your phone number and pincode", prof,
                                   location_ask_ok=True)
    # We answering is not us asking: "share" here is ours, the pincode is in hand.
    assert not sa.reasks_known_details(
        "We'll then share the nearest showroom for pincode 201304.", prof)
    assert not sa.reasks_known_details("Our team will send the details to your phone.", prof)


# ISS-254 came back (conv 15875, website Furniture Bot): "Find the Stores near
# you" → "please share your pincode" and "Please share thane showroom details" →
# the Thane store card + "please also share your full name and contact number"
# were BOTH held for an agent (agent-needed, nothing sent): the profile held a
# name and phone, and a city from a different chat.
_P15875 = {"identity": {"name": {"value": "Test Person", "conv": 15351},
                        "phone": {"value": "9000012345", "conv": 15351}},
           "location": {"city": {"value": "Mumbai", "conv": 15351}}}
_THANE_REPLY = ("Furniture - Thane - Subhash Nagar\n"
                " Talwar Compound, Pokharan Rd No. 2, Subhash Nagar, Thane West 400601\n"
                " 11:00 am to 08:30pm\n Mr. Store Manager\n📞 9000000001\n"
                "️ https://maps.google.com/maps?cid=10613318947519234831\n\n"
                "What furniture are you looking for? To help you better, please also "
                "share your full name and contact number.")


def test_location_from_another_chat_may_be_asked_again():
    ask = "Please share your pincode so we can show you the nearest Durian furniture showroom."
    assert not sa.reasks_known_details(ask, _P15875, conv_id=15875)
    # learned in THIS chat → still a re-ask
    assert sa.reasks_known_details(ask, _P15875, conv_id=15351)
    # no conversation given → the old, profile-wide rule
    assert sa.reasks_known_details(ask, _P15875)
    # a profile entry without a conversation counts as another chat
    old = {"identity": {"phone": {"value": "9000012345"}}, "location": {"city": {"value": "Pune"}}}
    assert not sa.reasks_known_details(ask, old, conv_id=15875)
    # phone and name are still never re-asked, wherever they came from
    assert sa.reasks_known_details("Please share your contact number.", _P15875, conv_id=15875)
    assert sa.reasks_known_details("Could you share your full name?", _P15875, conv_id=15875)


def test_reask_is_dropped_and_the_store_card_still_goes(monkeypatch):
    monkeypatch.setattr(sa.config, "SOCIAL_AUTO_SEND_ENABLED", True)
    monkeypatch.setattr(sa.config, "SOCIAL_AUTO_SEND_MIN_CONFIDENCE", 80)
    trimmed = sa.drop_reasks(_THANE_REPLY, _P15875, conv_id=15875)
    assert "share your full name" not in trimmed and "To help you better" not in trimmed
    assert trimmed.endswith("What furniture are you looking for?")
    assert "Talwar Compound, Pokharan Rd No. 2, Subhash Nagar" in trimmed
    assert "maps.google.com/maps?cid=10613318947519234831" in trimmed
    assert sa.says_something(trimmed)
    sources = _THANE_REPLY
    assert sa.hold_reason(_THANE_REPLY, surface="", prof=_P15875, sources=sources,
                          conv_id=15875)[0] == "reply re-asks for details we already hold"
    assert sa.hold_reason(trimmed, surface="", prof=_P15875, sources=sources,
                          conv_id=15875) == ("", 92)
    # a reply that is ONLY the re-ask leaves nothing worth sending → still held
    only = "Hello! Please share your full name and contact number.\n\nRegards,\nTeam Durian"
    assert not sa.says_something(sa.drop_reasks(only, _P15875, conv_id=15875))
    # nothing to drop → unchanged
    assert sa.drop_reasks("Our Thane store is open 11 to 8.", _P15875, conv_id=15875) == \
        "Our Thane store is open 11 to 8."


def test_ungrounded_facts():
    """The send/hold test: only a price, number or link found nowhere in what
    the turn could quote is a reason to hold."""
    src = ('{"price": "₹59,800", "link": "https://www.durian.in/product/elentra-high-back"} '
           '📞 8657960901/ 18002093242 🗺️ https://maps.app.goo.gl/viuUEuHPAETCHTiq6 '
           'customer: my number is 9560150835, pincode 110021. template: call 1800 209 3242. '
           'price ₹1,09,520')
    for clean in (
            "Could you tell us what you are planning — a modular kitchen or a wardrobe?",
            "Please share your full name, contact number and city so we can register this.",
            "Elentra — ₹59,800 each\nhttps://www.durian.in/product/elentra-high-back",
            "Kirti Nagar studio, 11.00 AM - 8.00 PM\n📞 8657960901/ 18002093242\n"
            "https://maps.app.goo.gl/viuUEuHPAETCHTiq6",
            "Reach us on 1800 209 3242. More at https://www.durian.in/",
            "Noted: pincode 110021, number 9560150835. Lewis is ₹1,09,520 (Rs 109520)."):
        assert sa.ungrounded_facts(clean, src) == [], clean
    assert sa.ungrounded_facts("Elentra is ₹49,800 today.", src) == ["price ₹49,800"]
    assert sa.ungrounded_facts("Call our manager on 98765 43210.", src) == ["number 98765 43210"]
    assert sa.ungrounded_facts("See https://www.durian.in/product/made-up-sofa", src) == \
        ["link https://www.durian.in/product/made-up-sofa"]
    assert len(sa.ungrounded_facts("₹49,800, or EMI from Rs. 3,499; call 98765 43210", src)) == 3
    # Checked arithmetic on quoted prices is grounded; wrong arithmetic is not.
    assert sa.ungrounded_facts("Elentra ₹59,800 vs Lewis ₹1,09,520 — ₹49,720 more.", src) == []
    assert sa.ungrounded_facts("10 Elentra chairs at ₹59,800 each: ₹5,98,000.", src) == []
    assert sa.ungrounded_facts("10 Elentra chairs at ₹59,800 each: ₹5,50,000.", src) == \
        ["price ₹5,50,000"]


def test_hold_reason_needs_a_checkable_problem(monkeypatch):
    """Send vs hold is code's call. The model's opinion of its own reply is not
    even an input — asking for missing details or a clarifying question always
    goes out (convs 9868, 9928 were held for exactly that)."""
    monkeypatch.setattr(sa.config, "SOCIAL_AUTO_SEND_ENABLED", True)
    monkeypatch.setattr(sa.config, "SOCIAL_AUTO_SEND_MIN_CONFIDENCE", 80)
    src = '{"price": "₹59,800", "link": "https://www.durian.in/product/elentra"} 📞 8657960901'
    empty = {"identity": {}, "location": {}}
    held = {"identity": {"phone": {"value": "9560150835"}},
            "location": {"city": {"value": "Delhi"}}}

    def why(reply, prof=empty, **kw):
        return sa.hold_reason(reply, surface=kw.pop("surface", ""), prof=prof, sources=src, **kw)

    # asks and clarifying questions: sent, confidence 92
    assert why("To register your enquiry, please share your contact number.") == ("", 92)
    assert why("Could you tell us what you are planning — a kitchen or a wardrobe?") == ("", 92)
    assert why("Elentra — ₹59,800\nhttps://www.durian.in/product/elentra\n"
               "Please share your full name, contact number and city.") == ("", 92)
    # one invented fact → 72 → held, and the reason names it
    reason, conf = why("Elentra is ₹49,800 today.")
    assert conf == 72 and "price ₹49,800" in reason
    reason, conf = why("₹49,800 — call 98765 43210")
    assert conf == 52 and "number 98765 43210" in reason
    # a write this turn is always confirmed to the customer
    assert why("Your enquiry is registered. Call 98765 43210.", wrote_this_turn=True)[0] == ""
    # the hard holds are unchanged, and outrank a write
    assert why("please share your phone number", prof=held)[0] == \
        "reply re-asks for details we already hold"
    assert why("Could you share your full name?", prof=held) == ("", 92)
    assert "non-allowlisted link" in why("see https://evil.example.com/x", wrote_this_turn=True)[0]
    assert why("It is ₹59,800", surface="comment")[0] == "price in a public comment"
    assert why("Thank you!", over_budget=True)[0].startswith("turn budget exhausted")
    assert "finish step" in why("Hello there", no_finish=True)[0]
    monkeypatch.setattr(sa.config, "SOCIAL_AUTO_SEND_ENABLED", False)
    assert why("Thank you!")[0] == "auto-send is switched off"


def test_link_allowlist():
    assert not sa.link_violation("see https://durian.in/stores and https://maps.app.goo.gl/xyz")
    assert sa.link_violation("visit https://evil.example.com/promo")


def test_scrub():
    out = sa.scrub("**Hello** 🛋️ world 👋\n\n\n📞 Contact: 79820", "")
    assert "**" not in out and "🛋" not in out and "👋" not in out
    assert "📞" in out and "\n\n\n" not in out


def test_comment_rules():
    assert sa.comment_violation("The price is ₹1,20,480")
    assert sa.comment_violation("call me on 9560150835")
    assert not sa.comment_violation("Thank you so much. Please DM us.")
    assert sa.is_low_value_comment("🙏") and sa.is_low_value_comment("gm")
    assert not sa.is_low_value_comment("price please")


def test_is_bot_agent():
    assert sa.is_bot_agent({"name": "DurianAI"})
    assert sa.is_bot_agent({"name": "durian ai"})
    assert sa.is_bot_agent({"available_name": "Durian-AI"})
    assert not sa.is_bot_agent({"name": "Aditya"})
    assert not sa.is_bot_agent({"name": ""})
    assert not sa.is_bot_agent({})


def test_last_unanswered_incoming():
    inc1 = {"id": 1, "message_type": 0, "content": "hi"}
    out1 = {"id": 2, "message_type": 1, "content": "hello"}
    inc2 = {"id": 3, "message_type": 0, "content": "price?"}
    note = {"id": 4, "message_type": 1, "private": True, "content": "card"}
    assert sa.last_unanswered_incoming([inc1, out1, inc2])["id"] == 3
    assert sa.last_unanswered_incoming([inc1, out1, inc2, note])["id"] == 3
    assert sa.last_unanswered_incoming([inc1, out1]) is None
    assert sa.last_unanswered_incoming([]) is None


def test_fold_decline_ordering():
    p = cp.empty_profile()
    cp.merge_events(p, [
        {"t": "2026-08-01T10:00:00+05:30", "msg": 1, "conv": 1, "inbox": "ig",
         "kind": "interest", "what": "EMI on Esmeralda"},
        {"t": "2026-08-05T10:00:00+05:30", "msg": 2, "conv": 1, "inbox": "ig",
         "kind": "declined", "what": "EMI", "quote": "no emi"}])
    f = cp.fold(p)
    assert not any("emi" in str(e.get("what", "")).lower() for e in f["interests"])
    assert f["declined"]
    cp.merge_events(p, [
        {"t": "2026-08-10T10:00:00+05:30", "msg": 3, "conv": 1, "inbox": "ig",
         "kind": "interest", "what": "EMI options again"}])
    assert any("emi" in str(e.get("what", "")).lower()
               for e in cp.fold(p)["interests"])   # re-opened by the customer


def test_merge_idempotent():
    p = cp.empty_profile()
    ev = [{"t": "2026-08-01T10:00:00+05:30", "msg": 1, "conv": 1, "inbox": "ig",
           "kind": "phone", "what": "9560150835"}]
    assert cp.merge_events(p, ev) == 1
    assert cp.merge_events(p, ev) == 0
    assert len(p["events"]) == 1


def test_consolidation_due():
    p = cp.empty_profile()
    p["events_since_consolidation"] = cp.CONSOLIDATE_AFTER_EVENTS
    assert cp.consolidation_due(p)


# ── product image selection (front-view rule + variant hints) ───────────────
import product_images as pi


def test_share_set_front_view_default():
    ph, link = pi.share_set("MEAGAN")
    vs = pi.variants("MEAGAN", limit=8)
    assert len(ph) == 3
    # each photo is that variant's FIRST image — the site's front view
    fronts = {v["variant"]: v["images"][0] for v in vs}
    assert all(fronts[cap] == url for cap, url in ph)
    # site (merchandising) order preserved when no preference stated
    assert [c for c, _ in ph] == [v["variant"] for v in vs[:3]]
    assert link == vs[0]["url"]


def test_share_set_single_variant_two_photos():
    ph, _ = pi.share_set("LIRA")
    vs = pi.variants("LIRA", limit=8)
    assert len(vs) == 1 and len(ph) == 2
    assert [u for _, u in ph] == vs[0]["images"][:2]


def test_share_set_variant_hint_leads():
    ph, link = pi.share_set("MEAGAN", prefer="camel brown")
    vs = pi.variants("MEAGAN", limit=8)
    cam = next(v for v in vs if "Camel" in v["variant"])
    assert ph[0][0] == cam["variant"]
    assert ph[0][1] == cam["images"][0]      # still the front view
    assert link == cam["url"]                # link follows the asked variant


def test_share_set_seater_words_match_digits():
    assert "Two Seater" in pi.share_set("VIVIAN", prefer="2 seater")[0][0][0]
    assert "3 Seater" in pi.share_set("MEAGAN", prefer="three seater")[0][0][0]


def test_share_set_compare_is_one_front_view():
    ph, _ = pi.share_set("MEAGAN", compare=True)
    vs = pi.variants("MEAGAN", limit=8)
    assert ph == [(vs[0]["variant"], vs[0]["images"][0])]


def test_share_set_topup_never_repeats():
    first = [u for _, u in pi.share_set("MEAGAN")[0]]
    ph, _ = pi.share_set("MEAGAN", prefer="camel", exclude=first)
    assert ph and all(u not in first for _, u in ph)
    assert all("Camel" in c for c, _ in ph)


def test_share_set_no_photos_family():
    assert pi.share_set("AMANDA") == ([], None)


def test_share_set_junk_variant_caption_falls_back():
    ph, _ = pi.share_set("ESMERALDA")
    assert ph and all(c == "Esmeralda" for c, _ in ph)


def test_website_search_normalize():
    import website_search as ws
    body = {"response": {"products": [
        {"_root_": "1", "title": "Prescott", "category": ["Sectional Sofas"],
         "mrp": 894600, "sellingPrice": 447300, "availability": "true",
         "discontinuedProducts": "false", "exclusive": "In-store Exclusive",
         "productURL": "https://www.durian.in/product/prescott-corner",
         "imageURL": "https://img/p.jpg"},
        {"_root_": "1", "title": "Prescott", "category": ["Sectional Sofas"],
         "mrp": 894600, "sellingPrice": 447300, "availability": "true",
         "discontinuedProducts": "false",
         "productURL": "https://www.durian.in/product/prescott-corner"},
        {"_root_": "2", "title": "Dead", "availability": "true",
         "discontinuedProducts": "true", "mrp": 100, "sellingPrice": 50,
         "productURL": "https://www.durian.in/product/dead"},
        {"_root_": "3", "title": "Ghost", "availability": "false",
         "mrp": 100, "sellingPrice": 50,
         "productURL": "https://www.durian.in/product/ghost"},
        {"_root_": "4", "title": "NoUrl", "availability": "true", "mrp": 5},
        {"_root_": "5", "title": "Lewis", "category": "Sofas",
         "mrp": 294400, "availability": "true",
         "productURL": "https://www.durian.in/product/lewis"},
    ]}}
    out = ws.normalize(body, rows=4)
    assert [p["title"] for p in out] == ["Prescott", "Lewis"]
    p = out[0]
    assert p["category"] == "Sectional Sofas" and p["in_store_exclusive"]
    assert p["selling_price"] == 447300 and p["mrp"] == 894600
    assert out[1]["selling_price"] == 294400          # falls back to mrp
    assert ws.normalize({}, 4) == []


def test_website_search_drops_non_storefront_rows():
    """conv 12721: the feed's B2B / private / FHC rows carry a slug glued onto
    the domain ('https://www.durian.inpresley21' — no page behind it) and the
    link guardrail held every reply that quoted one. Only rows with a real
    durian.in page are products the agent may offer."""
    import website_search as ws

    def row(root, title, url, vertical="Furniture"):
        return {"_root_": root, "title": title, "category": ["Dining Table"],
                "availability": "true", "discontinuedProducts": "false",
                "vertical": vertical, "productURL": url}
    body = {"response": {"products": [
        row("11936", "PRESLEY", "https://www.durian.inpresley21", "Private"),
        row("11935", "HOPPER", "https://www.durian.inhopper10", "Private"),
        row("7", "Flint Sliding Wardrobe",
            "https://www.durian.inflint-sliding-wardrobe", "Full Home Customisation"),
        row("8", "Dylan", "https://www.durian.indylan3", None),
        row("9", "KROMMA", "https://www.durian.in/product/kromma12", "B2B Catalogue"),
        row("10", "Elsewhere", "https://example.com/product/x"),
        row("11", "Home", "https://www.durian.in/"),
        row("12", "Havelock", "https://www.durian.in/product/havelock-6-seater-dining-set"),
        row("13", "Sable", "https://www.durian.in/doors/doors/craftsman-series/sable2",
            "Door"),
    ]}}
    assert [p["title"] for p in ws.normalize(body, rows=8)] == ["Havelock", "Sable"]
    assert ws.storefront_link("https://durian.in/product/x")
    assert not ws.storefront_link("https://www.durian.inpresley21")
    assert not ws.storefront_link("")
    assert "vertical" in ws._FIELDS.split(",")


def test_website_search_retries_dining_table_as_set(monkeypatch):
    """durian.in sells dining only as sets, so 'dining table' finds nothing
    sellable; an empty result is retried once in the storefront's words."""
    import asyncio
    import website_search as ws
    junk = {"response": {"products": [
        {"_root_": "11936", "title": "PRESLEY", "availability": "true",
         "vertical": "Private", "productURL": "https://www.durian.inpresley21"}]}}
    sets = {"response": {"products": [
        {"_root_": "1", "title": "Havelock", "category": ["6 Seater Dining Sets"],
         "sellingPrice": 44640, "mrp": 89280, "availability": "true",
         "vertical": "Furniture",
         "productURL": "https://www.durian.in/product/havelock-6-seater-dining-set"}]}}
    asked = []

    class _Resp:
        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self._body

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            asked.append(params["q"])
            return _Resp(sets if "dining set" in params["q"] else junk)

    monkeypatch.setattr(ws.httpx, "AsyncClient", _Client)
    out = asyncio.run(ws.search("6 seater dining table", rows=6))
    assert asked == ["6 seater dining table", "6 seater dining set"]
    assert [p["title"] for p in out] == ["Havelock"]
    asked.clear()                       # found on the customer's words → one call
    asyncio.run(ws.search("6 seater dining set", rows=6))
    assert asked == ["6 seater dining set"]
    asked.clear()                       # no storefront synonym → no retry
    assert asyncio.run(ws.search("bookshelf", rows=6)) == []
    assert asked == ["bookshelf"]
    assert ws.storefront_query("Dining-Tables for 4") == "dining set for 4"


def test_split_for_channel():
    # The reply Instagram actually refused (error 100, >1000 chars).
    reply = """Here are the current L-shaped and sectional sofa options:

• Stevens — ₹58,720 (MRP ₹1,46,800), dark blue velvet fabric, right-hand L-shaped sofa
https://www.durian.in/product/stevens-dark-blue-velvet-fabric-right-hand-l-shaped-sofa

• Meraki — ₹1,17,920 (MRP ₹2,94,800), mushroom brown premium leatherette, 6-seater sectional sofa
https://www.durian.in/product/meraki-mushroom-brown-premium-leatherette-6-seater-sectional-sofa

• Lewis — ₹1,47,200 (MRP ₹2,94,400), dark oak brown fabric, 7-seater sectional sofa
https://www.durian.in/product/lewis-dark-oak-brown-fabric-7-seater-sectional-sofa

• Prescott — ₹4,47,300 (MRP ₹8,94,600), sea salt grey fabric, 5-seater sectional sofa
https://www.durian.in/product/prescott-sea-salt-grey-fabric-5-seater-corner-sofa
Note: Prescott is an in-store exclusive and can be viewed at a showroom.

EMI options are available. The Monsoon sale is currently available.

Would you prefer fabric or leatherette, and do you need a left-hand or right-hand configuration?

Regards,
Team Durian"""
    assert len(reply) > 1000
    parts = sa.split_for_channel(reply, "instagram")
    assert len(parts) >= 2
    assert all(len(p) <= 950 for p in parts)
    # nothing lost, and every bullet stays in the same part as its link
    rejoined = "\n\n".join(parts)
    for name, slug in (("Stevens", "stevens-dark-blue"),
                       ("Meraki", "meraki-mushroom"),
                       ("Lewis", "lewis-dark-oak"),
                       ("Prescott", "prescott-sea-salt")):
        assert slug in rejoined
        holder = [p for p in parts if "• " + name in p]
        assert len(holder) == 1 and slug in holder[0]
    # passthrough + degenerate cases
    assert sa.split_for_channel("short reply", "instagram") == ["short reply"]
    assert sa.split_for_channel("", "instagram") == []
    monster = ("word " * 400).strip()          # one paragraph, no newlines
    mparts = sa.split_for_channel(monster, "instagram")
    assert len(mparts) >= 2 and all(len(p) <= 950 for p in mparts)
    assert " ".join(mparts).split() == monster.split()


def test_viz_allowlist():
    import config as cfg
    conv = {"meta": {"sender": {"id": 1589, "name": "projectvaibhav"}}}
    old = cfg.VISUALIZER_CONTACT_ALLOWLIST
    try:
        cfg.VISUALIZER_CONTACT_ALLOWLIST = []
        assert sa._viz_allowed(conv)
        cfg.VISUALIZER_CONTACT_ALLOWLIST = ["1589"]
        assert sa._viz_allowed(conv)
        cfg.VISUALIZER_CONTACT_ALLOWLIST = ["ProjectVaibhav"]
        assert sa._viz_allowed(conv)
        cfg.VISUALIZER_CONTACT_ALLOWLIST = ["2353"]
        assert not sa._viz_allowed(conv)
    finally:
        cfg.VISUALIZER_CONTACT_ALLOWLIST = old


def test_skill_registry_handlers():
    # A helper def slipped between @_skill(...) and its function once and
    # got registered as the handler (prod TypeError on visualize_in_room).
    # Every handler must be a _sk_* function.
    for name, s in sa.SKILLS.items():
        assert s["handler"].__name__.startswith("_sk_"), \
            f"{name} registered to {s['handler'].__name__}"


class _DealFakeChatwoot:
    """Just the three calls _maybe_auto_deal's deferral path makes."""

    def __init__(self):
        self.labels, self.notes, self.merged = [], [], []

    async def merge_custom_attributes(self, conv_id, attrs):
        self.merged.append(attrs)

    async def add_label(self, conv_id, label):
        self.labels.append(label)

    async def post_private_note(self, conv_id, content):
        self.notes.append(content)


def _deal_ctx():
    return {"conv_id": 1,
            "conv": {"custom_attributes": {
                "retail_deal_owner": {"owner_id": "9", "location": "Kanpur"}}},
            "profile": {"identity": {"phone": {"value": "9560150835"}}}}


def test_auto_deal_success_stamps_local(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa, "chatwoot", _DealFakeChatwoot())

    async def creator(conv_id, agent_name=""):
        return {"deal_id": "777", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    ctx = _deal_ctx()
    assert asyncio.run(sa._maybe_auto_deal(ctx)) is True
    # local view stays truthful for later same-turn checks
    assert ctx["conv"]["custom_attributes"]["crm_deal_id"] == "777"


def test_auto_deal_deferral_surfaces_once(monkeypatch):
    # 409/422 used to be a print-and-vanish: no label, no note — the enquiry
    # never appeared in the "Deal Decision Needed" sidebar view (deal-ready).
    import asyncio
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)

    class Ambiguous(Exception):
        status_code = 409
        detail = {"code": "buyer_type_unclear",
                  "message": "Government or private buyer? Pick in the panel."}

    async def creator(conv_id, agent_name=""):
        raise Ambiguous()
    monkeypatch.setattr(sa, "_deal_creator", creator)

    ctx = _deal_ctx()
    assert asyncio.run(sa._maybe_auto_deal(ctx)) is False
    assert fake.labels == ["deal-ready"]
    assert len(fake.notes) == 1
    assert "NOT auto-created" in fake.notes[0]
    assert "Government or private buyer" in fake.notes[0]
    assert ctx["conv"]["custom_attributes"]["auto_deal_deferred"]
    assert any("auto_deal_deferred" in m for m in fake.merged)
    # second failure: the attr is the once-guard — no duplicate label/note
    assert asyncio.run(sa._maybe_auto_deal(ctx)) is False
    assert fake.labels == ["deal-ready"] and len(fake.notes) == 1


def test_auto_deal_needs_phone_and_owner(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa, "chatwoot", _DealFakeChatwoot())
    called = []

    async def creator(conv_id, agent_name=""):
        called.append(conv_id)
        return {"deal_id": "1"}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    ctx = _deal_ctx()
    ctx["profile"] = {}                       # no phone
    assert asyncio.run(sa._maybe_auto_deal(ctx)) is False
    ctx = _deal_ctx()
    ctx["conv"]["custom_attributes"] = {}     # not routed
    assert asyncio.run(sa._maybe_auto_deal(ctx)) is False
    ctx = _deal_ctx()
    ctx["conv"]["custom_attributes"]["crm_deal_id"] = "5"   # already done
    assert asyncio.run(sa._maybe_auto_deal(ctx)) is False
    assert not called


def test_deal_vertical_label_fallback():
    # email flow writes email_category_v2; agent/social writes phase2_category.
    import main
    assert main._deal_vertical_label(
        {"email_category_v2": {"category": "project_bulk_order"}}) == "deal-bulk"
    assert main._deal_vertical_label(
        {"phase2_category": "product_enquiry"}) == "deal-product"
    assert main._deal_vertical_label(
        {"email_category_v2": {"category": "doors_veneer_plywood"},
         "phase2_category": "product_enquiry"}) == "deal-doors"
    assert main._deal_vertical_label({"phase2_category": "unknown"}) is None
    assert main._deal_vertical_label({}) is None


def test_website_search_params():
    import website_search as ws
    # neutral: no sort, no filter
    p = ws._params("centre table", 6)
    assert p["q"] == "centre table" and "sort" not in p and "filter" not in p
    assert p["rows"] >= 16
    # price axis
    assert ws._params("centre table", 6, "price_desc")["sort"] == "sellingPrice desc"
    assert ws._params("centre table", 6, "price_asc")["sort"] == "sellingPrice asc"
    assert "sort" not in ws._params("centre table", 6, "premium")   # bad value
    assert ws._params("t", 4, "", 30000, 50000)["filter"] == \
        "sellingPrice:[30000 TO 50000]"
    assert ws._params("t", 4, "", None, 45000)["filter"] == \
        "sellingPrice:[* TO 45000]"
    assert ws._params("t", 4, "", 30000, None)["filter"] == \
        "sellingPrice:[30000 TO *]"
    # 0 = unset (schema-filling models send min_price=0/max_price=0 always;
    # a real ₹0 cap would filter out the whole catalog)
    assert "filter" not in ws._params("t", 4, "", 0, 0)


def test_search_products_passes_price_axis(monkeypatch):
    import asyncio
    import website_search as ws
    calls = []

    async def fake(query, rows=4, sort="", min_price=None, max_price=None):
        calls.append({"query": query, "rows": rows, "sort": sort,
                      "min_price": min_price, "max_price": max_price})
        return [{"title": "Marissa", "category": "Coffee & Center Tables",
                 "selling_price": 65430, "mrp": 145400,
                 "url": "https://www.durian.in/product/marissa"}]
    monkeypatch.setattr(ws, "search", fake)
    handler = sa.SKILLS["search_products"]["handler"]
    out = asyncio.run(handler({}, query="centre table", sort="price_desc",
                              min_price=30000, max_price=50000))
    assert calls[0]["sort"] == "price_desc"
    assert calls[0]["min_price"] == 30000 and calls[0]["max_price"] == 50000
    assert out["products"][0]["price"] == "₹65,430"
    assert out["products"][0]["mrp"] == "₹1,45,400"
    # invalid sort value never reaches the search layer
    asyncio.run(handler({}, query="centre table", sort="cheapest"))
    assert calls[1]["sort"] == ""


# ── Profile-updates contract: the evidence gate ─────────────────────────────
# Red until customer_profile.verify_updates lands (agent-decided profile).

def _upd(kind=None, field=None, what="", value="", quote="", note=""):
    d = {"quote": quote, "note": note}
    if kind:
        d.update(op="learn", kind=kind, what=what)
    else:
        d.update(op="set", field=field, value=value)
    return d


def test_verify_updates_quote_gate():
    msgs = ["I want the lewis sofa, my pincode is 110054"]
    tools = []
    ok = cp.verify_updates([
        _upd(field="location.pincode", value="110054", quote="my pincode is 110054"),
        _upd(kind="interest", what="Lewis corner sofa", quote="I want the lewis sofa"),
    ], msgs, tools, conv_id=1, inbox="ig")
    assert {u["op"] for u in ok} == {"set", "learn"}
    # fabricated: quote not in the turn's messages → rejected
    bad = cp.verify_updates([
        _upd(field="identity.phone", value="9560150835", quote="my number is 9560150835"),
    ], msgs, tools, conv_id=1, inbox="ig")
    assert bad == []


def test_verify_updates_tool_evidence():
    # A routed learning is verifiable against this turn's tool results even
    # though the customer never typed the showroom name.
    tools = [{"name": "route_to_showroom",
              "result": {"routed": True, "showroom": "Delhi - Kirti Nagar"}}]
    ok = cp.verify_updates([
        _upd(kind="routed", what="Delhi - Kirti Nagar", quote="Delhi - Kirti Nagar"),
        _upd(field="commercial.showroom", value="Delhi - Kirti Nagar",
             quote="Delhi - Kirti Nagar"),
    ], ["pincode 110054 please"], tools, conv_id=1, inbox="ig")
    assert len(ok) == 2
    # no such tool result → the same items are invention
    assert cp.verify_updates([
        _upd(kind="routed", what="Delhi - Kirti Nagar", quote="Delhi - Kirti Nagar"),
    ], ["pincode 110054 please"], [], conv_id=1, inbox="ig") == []
    # The agent often re-types the result as COMPACT json; spacing must not
    # decide whether a real quote is accepted.
    assert len(cp.verify_updates([
        _upd(kind="routed", what="Delhi - Kirti Nagar",
             quote='{"routed":true,"showroom":"Delhi - Kirti Nagar"}'),
    ], ["pincode 110054 please"], tools, conv_id=1, inbox="ig")) == 1
    assert cp.verify_updates([
        _upd(kind="routed", what="Mumbai - Worli",
             quote='{"routed":true,"showroom":"Mumbai - Worli"}'),
    ], ["pincode 110054 please"], tools, conv_id=1, inbox="ig") == []
    # ...and it abridges: the leading key/value pair exact, the rest paraphrased.
    full = [{"name": "route_to_showroom",
             "result": {"routed": True, "showroom": "Delhi - Kirti Nagar", "city": "Delhi",
                        "deal_created": True}}]
    assert len(cp.verify_updates([
        _upd(field="commercial.showroom", value="Delhi - Kirti Nagar",
             quote='"showroom": "Delhi - Kirti Nagar", "deal_created": true'),
    ], ["pincode 110054 please"], full, conv_id=1, inbox="ig")) == 1
    assert cp.verify_updates([
        _upd(field="commercial.showroom", value="Mumbai - Worli",
             quote='"showroom": "Mumbai - Worli", "deal_created": true'),
    ], ["pincode 110054 please"], full, conv_id=1, inbox="ig") == []


def test_verify_updates_closed_lists():
    msgs = ["set my colour to green, my pincode is 110054"]
    out = cp.verify_updates([
        _upd(field="identity.email", value="x@y.z", quote="my pincode is 110054"),   # not a settable field
        _upd(kind="favourite_colour", what="green", quote="my colour to green"),     # not a learn kind
        _upd(field="location.pincode", value="110054", quote="my pincode is 110054"),
    ], msgs, [], conv_id=1, inbox="ig")
    assert [u["op"] for u in out] == ["set"]


def test_apply_updates_sets_and_learns():
    p = cp.empty_profile()
    cp.apply_updates(p, [
        {"op": "set", "field": "identity.phone", "value": "9560150835",
         "quote": "my number is 9560150835", "note": "gave it as their own",
         "t": "2026-08-12T10:00:00+05:30", "conv": 1, "inbox": "ig"},
        {"op": "learn", "kind": "interest", "what": "Lewis corner sofa",
         "quote": "the lewis sofa", "note": "", "t": "2026-08-12T10:00:00+05:30",
         "conv": 1, "inbox": "ig"},
    ])
    assert p["identity"]["phone"]["value"] == "9560150835"
    assert p["identity"]["phone"]["note"] == "gave it as their own"
    assert [e["kind"] for e in p["events"]] == ["interest"]
    # a later set supersedes; the profile keeps the current value only
    cp.apply_updates(p, [
        {"op": "set", "field": "identity.phone", "value": "9811111111",
         "quote": "use 9811111111", "note": "old number closed",
         "t": "2026-08-13T10:00:00+05:30", "conv": 2, "inbox": "ig"}])
    assert p["identity"]["phone"]["value"] == "9811111111"
    # idempotent: the same update twice (webhook re-fire) learns once
    cp.apply_updates(p, [
        {"op": "learn", "kind": "interest", "what": "Lewis corner sofa",
         "quote": "the lewis sofa", "note": "", "t": "2026-08-12T10:00:00+05:30",
         "conv": 1, "inbox": "ig"}])
    assert sum(1 for e in p["events"] if e["kind"] == "interest") == 1


def test_no_deterministic_profile_writers():
    # The code lane is gone: no message scanner, no state copier.
    assert not hasattr(cp, "events_from_conversation")
    prof = cp.empty_profile()
    assert prof.get("identity") == {} and prof.get("location") == {}


# ── Location change after routing (conv 8405: Bikaner → Kolkata) ─────────────
# A different location must never silently re-route or be claimed as routed:
# before a deal we ask the customer to pick ONE (no deal until they do); after
# a deal we leave CRM alone and flag a human.

_BIKANER = {"owner_id": "3608871000560226015", "location": "Bikaner - Rani Baraz",
            "city": "Bikaner"}


def _routed_ctx(**attrs):
    ca = {"retail_deal_owner": dict(_BIKANER), "retail_customer_phone": "9820649178"}
    ca.update(attrs)
    return {"conv_id": 1, "conv": {"custom_attributes": ca},
            "profile": {"identity": {"phone": {"value": "9820649178"}}}}


class _RouteFakeChatwoot(_DealFakeChatwoot):
    """Adds remove_label — the normal routing path also drops a label."""

    async def remove_label(self, conv_id, label):
        pass


def _route_setup(monkeypatch):
    fake = _RouteFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    created = []

    async def creator(conv_id, agent_name=""):
        created.append(conv_id)
        return {"deal_id": "D1", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    return fake, created


def test_route_same_city_unchanged(monkeypatch):
    import asyncio
    fake, created = _route_setup(monkeypatch)
    ctx = _routed_ctx()
    r = asyncio.run(sa._sk_route_to_showroom(ctx, city="Bikaner"))
    assert r["routed"] and "already routed" in r["note"]
    assert not created and "pending_showroom_choice" not in ctx["conv"]["custom_attributes"]


def test_route_new_city_asks_to_confirm(monkeypatch):
    import asyncio
    fake, created = _route_setup(monkeypatch)
    ctx = _routed_ctx()
    r = asyncio.run(sa._sk_route_to_showroom(ctx, city="Kolkata"))
    ca = ctx["conv"]["custom_attributes"]
    assert r["routed"] is False and r["needs_confirmation"]
    assert r["new_showroom"] == "Kolkata - Topsia"
    assert "Do NOT say" in r["note"]
    assert ca["retail_deal_owner"]["location"] == "Bikaner - Rani Baraz"   # not re-routed
    assert ca["pending_showroom_choice"] == {"current": "Bikaner - Rani Baraz",
                                             "new": "Kolkata - Topsia"}
    assert not created


def test_route_confirm_without_asking_still_asks(monkeypatch):
    import asyncio
    fake, created = _route_setup(monkeypatch)
    ctx = _routed_ctx()
    r = asyncio.run(sa._sk_route_to_showroom(ctx, city="Kolkata", confirm=True))
    assert r.get("needs_confirmation") and not created


def test_route_confirmed_switch_reroutes_and_creates(monkeypatch):
    import asyncio
    fake, created = _route_setup(monkeypatch)
    ctx = _routed_ctx(pending_showroom_choice={"current": "Bikaner - Rani Baraz",
                                               "new": "Kolkata - Topsia"})
    r = asyncio.run(sa._sk_route_to_showroom(ctx, city="Kolkata", confirm=True))
    ca = ctx["conv"]["custom_attributes"]
    assert r["routed"] and r["showroom"] == "Kolkata - Topsia" and r["deal_created"]
    assert ca["retail_deal_owner"]["location"] == "Kolkata - Topsia"
    assert not ca.get("pending_showroom_choice")
    assert created == [1]


def test_route_confirmed_current_keeps_and_creates(monkeypatch):
    import asyncio
    fake, created = _route_setup(monkeypatch)
    ctx = _routed_ctx(pending_showroom_choice={"current": "Bikaner - Rani Baraz",
                                               "new": "Kolkata - Topsia"})
    r = asyncio.run(sa._sk_route_to_showroom(ctx, city="Bikaner", confirm=True))
    ca = ctx["conv"]["custom_attributes"]
    assert r["routed"] and r["showroom"] == "Bikaner - Rani Baraz" and r["deal_created"]
    assert ca["retail_deal_owner"]["location"] == "Bikaner - Rani Baraz"
    assert not ca.get("pending_showroom_choice") and created == [1]


def test_route_change_after_deal_flags_human(monkeypatch):
    import asyncio
    fake, created = _route_setup(monkeypatch)
    ctx = _routed_ctx(crm_deal_id="D0")
    r = asyncio.run(sa._sk_route_to_showroom(ctx, city="Kolkata"))
    ca = ctx["conv"]["custom_attributes"]
    assert r["deal_created"] and "do NOT say it has been moved" in r["note"]
    assert ca["retail_deal_owner"]["location"] == "Bikaner - Rani Baraz"
    assert "deal-ready" in fake.labels and fake.notes and not created


def test_auto_deal_waits_for_location_choice(monkeypatch):
    import asyncio
    fake, created = _route_setup(monkeypatch)
    ctx = _routed_ctx(pending_showroom_choice={"current": "a", "new": "b"})
    assert asyncio.run(sa._maybe_auto_deal(ctx)) is False and not created


# ── Non-product photo / shared post with no text → stay silent (conv 8457) ───

def _photo(url="https://cdn/x.jpg", content="Shared post", **attrs):
    return {"message_type": 0, "content": content,
            "attachments": [{"data_url": url, "file_type": "image"}],
            "content_attributes": attrs}


def test_silent_photo_burst_detection():
    reply = {"message_type": 1, "content": "Hi!"}
    activity = {"message_type": 2, "content": "DurianAI added agent-needed"}
    assert sa._silent_photo_burst([_photo()]) == ["https://cdn/x.jpg"]
    # activity lines after the photo are skipped; our earlier reply ends the burst
    assert sa._silent_photo_burst([_photo("a"), reply, _photo("b"), activity]) == ["b"]
    # any real text, a Durian post caption, or a reel → not the silent case
    assert sa._silent_photo_burst([_photo(content="price of this?")]) is None
    assert sa._silent_photo_burst([_photo(shared_post_caption="Benjamin sofa")]) is None
    reel = {"message_type": 0, "content": "",
            "attachments": [{"data_url": "u", "file_type": "ig_reel"}]}
    assert sa._silent_photo_burst([reel]) is None
    assert sa._silent_photo_burst([{"message_type": 0, "content": "hello"}]) is None
    assert sa._silent_photo_burst([_photo(str(i)) for i in range(4)]) is None


class _SilentFakeChatwoot:
    def __init__(self, msgs):
        self.msgs, self.notes = msgs, []

    async def get_conversation_messages_raw(self, conv_id):
        return self.msgs

    async def post_private_note(self, conv_id, content):
        self.notes.append(content)

    async def toggle_status(self, conv_id, status):
        self.status = status


class _ReachedAgent(Exception):
    pass


def _run_locked(monkeypatch, msgs, verdict, latest="Shared post", msg_id=1,
                conv_extra=None):
    import asyncio
    fake = _SilentFakeChatwoot(msgs)
    monkeypatch.setattr(sa, "chatwoot", fake)
    monkeypatch.setattr(sa.config, "PRODUCT_VISION_ENABLED", True)
    monkeypatch.setattr(sa.config, "GEMINI_API_KEY", "k")

    async def fake_verdict(url):
        return verdict
    monkeypatch.setattr(sa, "_vision_verdict", fake_verdict)

    async def reached(*a, **k):
        raise _ReachedAgent()
    monkeypatch.setattr(sa.profile_mod, "load", reached)   # first step after the guard
    sa._last_handled_msgid.pop(99, None)
    conv = {"id": 99, "meta": {"sender": {"id": 5, "name": "S"}}, "custom_attributes": {}}
    conv.update(conv_extra or {})
    try:
        res = asyncio.run(sa._handle_locked(conv, 99, "instagram", "", latest, msg_id))
    except _ReachedAgent:
        res = "agent"
    return res, fake


def test_non_product_photo_stays_silent(monkeypatch):
    res, fake = _run_locked(monkeypatch, [_photo()], {"is_product": False})
    assert res == {"handled": "non_product_photo_silent"}
    assert len(fake.notes) == 1 and "no reply sent" in fake.notes[0]
    assert sa._last_handled_msgid.get(99) == 1


def test_product_photo_still_reaches_agent(monkeypatch):
    res, fake = _run_locked(monkeypatch, [_photo()], {"is_product": True})
    assert res == "agent" and not fake.notes


def test_unchecked_photo_only_waits_quietly(monkeypatch):
    # conv 12610: the check timed out on a festival card → "unable to view,
    # please resend" + agent-needed. Now: no reply, no label, just a note.
    res, fake = _run_locked(monkeypatch, [_photo()], None)       # vision failed
    assert res == {"handled": "photo_unchecked_silent"}
    assert len(fake.notes) == 1 and "couldn't check it" in fake.notes[0]
    assert not hasattr(fake, "status") and sa._last_handled_msgid.get(99) == 1


def test_unchecked_photo_with_text_still_reaches_agent(monkeypatch):
    res, _ = _run_locked(monkeypatch, [_photo(content="price of this sofa?")], None,
                         latest="price of this sofa?")
    assert res == "agent"


def test_look_at_photo_failure_is_not_a_handover(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "PRODUCT_VISION_ENABLED", True)
    monkeypatch.setattr(sa.config, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(sa, "_latest_photo_url", lambda ctx: "https://cdn/p.jpg")

    async def failed(url):
        return None
    monkeypatch.setattr(sa, "_vision_verdict", failed)
    out = asyncio.run(sa.SKILLS["look_at_photo"]["handler"]({}))
    assert out["looked"] is False and "escalate" not in out
    assert "do not ask them to resend" in out["note"]
    # never an echo-able "couldn't check it / won't guess" (ISS-858)
    assert "never that it could not be checked" in out["note"] and "guess" not in out["note"]
    # vision switched off entirely still hands over, as before
    monkeypatch.setattr(sa.config, "PRODUCT_VISION_ENABLED", False)
    assert asyncio.run(sa.SKILLS["look_at_photo"]["handler"]({}))["escalate"] is True


def test_gemini_retries_a_timeout(monkeypatch):
    import asyncio
    import httpx
    calls = []

    class _Resp:
        status_code, text = 200, "{}"

        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise httpx.ReadTimeout("slow")
            return _Resp()

    async def no_sleep(s):
        pass
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(sa.asyncio, "sleep", no_sleep)
    assert asyncio.run(sa._gemini_generate("m", [])) == {"ok": True} and len(calls) == 2


def test_photo_with_text_reaches_agent(monkeypatch):
    res, _ = _run_locked(monkeypatch, [_photo(content="is this available?")],
                         {"is_product": False}, latest="is this available?")
    assert res == "agent"


# ── Forwarded greeting / festival images → resolved (ISS-390, conv 8072) ────

_FORWARD = {"is_product": False, "is_forward": True}
_RESOLVED = {"message_type": 2, "content": "Conversation was marked resolved by Neha Singh"}
_NEHA = {"meta": {"sender": {"id": 5, "name": "S"}, "assignee": {"name": "Neha Singh"}}}


def test_reopened_by_burst():
    assert sa._reopened_by_burst([_RESOLVED, _photo()])
    assigned = {"message_type": 2, "content": "Assigned to Neha Singh by Default Policy"}
    assert sa._reopened_by_burst([_RESOLVED, assigned, _photo()])
    assert not sa._reopened_by_burst([{"message_type": 1, "content": "Hi"}, _photo()])
    assert not sa._reopened_by_burst([_RESOLVED, {"message_type": 0, "content": "x"},
                                      {"message_type": 1, "content": "Hi"}, _photo()])
    assert not sa._reopened_by_burst([_photo()])


def test_forwarded_greeting_photo_resolved_when_agent_owned(monkeypatch):
    res, fake = _run_locked(monkeypatch, [_photo()], _FORWARD)
    assert res == {"handled": "spam_photo_resolved", "owner": "agent"}
    assert fake.status == "resolved" and "greeting" in fake.notes[0]


def test_non_forward_photo_still_only_noted(monkeypatch):
    # a customer's room photo / selfie: no reply, but the chat is not closed
    res, fake = _run_locked(monkeypatch, [_photo()], {"is_product": False,
                                                      "is_forward": False})
    assert res == {"handled": "non_product_photo_silent"}
    assert not hasattr(fake, "status")


def test_forward_reopening_human_chat_is_resolved_again(monkeypatch):
    # conv 8072: resolved by Neha, then a Diwali wishes image reopened it
    res, fake = _run_locked(monkeypatch, [_RESOLVED, _photo()], _FORWARD, conv_extra=_NEHA)
    assert res == {"handled": "spam_photo_resolved", "owner": "human"}
    assert fake.status == "resolved" and "Still assigned to Neha Singh" in fake.notes[0]


def test_forward_in_active_human_chat_left_alone(monkeypatch):
    # the person is mid-conversation → never closed under them
    msgs = [{"message_type": 1, "content": "Sharing the quote now"}, _photo()]
    res, fake = _run_locked(monkeypatch, msgs, _FORWARD, conv_extra=_NEHA)
    assert res == {"ignored": True, "reason": "assigned_to_human"}
    assert not fake.notes and not hasattr(fake, "status")


def test_forward_not_resolved_while_agent_needed(monkeypatch):
    res, fake = _run_locked(monkeypatch, [_RESOLVED, _photo()], _FORWARD,
                            conv_extra={**_NEHA, "labels": ["agent-needed"]})
    assert res == {"ignored": True, "reason": "assigned_to_human"}
    assert not hasattr(fake, "status")


def test_spam_photo_resolve_switch_off(monkeypatch):
    monkeypatch.setattr(sa.config, "SPAM_PHOTO_RESOLVE_ENABLED", False)
    res, fake = _run_locked(monkeypatch, [_photo()], _FORWARD)
    assert res == {"handled": "non_product_photo_silent"}
    assert not hasattr(fake, "status")


# ── Off-category search rows + catalogue photo match (conv 12162) ──────────

_BENTO = {"title": "Bento", "category": "Lounge Chairs", "selling_price": 47200,
          "mrp": 94400, "url": "https://www.durian.in/product/bento",
          "image": "https://img/bento.jpg"}
_AVERY = {"title": "Avery", "category": "Reclining Sofas", "selling_price": 50200,
          "mrp": 100400, "url": "https://www.durian.in/product/avery",
          "image": "https://img/avery.jpg"}


def test_query_kind_most_specific_first():
    assert sa._query_kind("fabric recliner chair")[1] == ("recl",)
    assert sa._query_kind("sofa cum bed")[1] == ("bed",)
    assert sa._query_kind("bedside table")[1] == ("side", "end")
    assert sa._query_kind("Quinn")is None and sa._query_kind("door") is None
    assert sa._in_kind(_AVERY, ("recl",)) and not sa._in_kind(_BENTO, ("recl",))


def test_search_products_drops_off_category_and_retries_noun(monkeypatch):
    import asyncio
    import website_search as ws
    calls = []

    async def fake(query, rows=4, sort="", min_price=None, max_price=None):
        calls.append(query)
        return [_BENTO] if query == "fabric recliner chair" else [_AVERY, _BENTO]
    monkeypatch.setattr(ws, "search", fake)
    out = asyncio.run(sa.SKILLS["search_products"]["handler"](
        {}, query="fabric recliner chair"))
    assert calls == ["fabric recliner chair", "recliner"]
    assert [p["title"] for p in out["products"]] == ["Avery"]


def _match_setup(monkeypatch, reply, results=None):
    import website_search as ws
    asked = []

    async def fake_search(query, rows=4, **k):
        asked.append(query)
        return list(results if results is not None else [_BENTO, _AVERY])

    async def fake_part(url):
        return {"inline_data": {"mime_type": "image/jpeg", "data": url}}

    async def fake_gen(model, parts, timeout=60):
        fake_gen.parts = parts
        return {"candidates": [{"content": {"parts": [{"text": reply}]}}]}
    monkeypatch.setattr(ws, "search", fake_search)
    monkeypatch.setattr(sa, "_fetch_image_part", fake_part)
    monkeypatch.setattr(sa, "_gemini_generate", fake_gen)
    sa._MATCH_CACHE.clear()
    return asked, fake_gen


def test_catalog_match_high_confidence_only(monkeypatch):
    import asyncio
    verdict = {"is_product": True, "category": "recliner",
               "suggested_query": "fabric recliner chair"}
    asked, gen = _match_setup(monkeypatch, '{"match": 2, "confidence": "high"}')
    hit = asyncio.run(sa._catalog_match("https://cdn/photo.jpg", verdict))
    assert hit["title"] == "Avery" and asked == ["recliner", "fabric recliner chair"]
    texts = [p.get("text") for p in gen.parts if "text" in p]
    assert "CANDIDATE 2: Avery (Reclining Sofas)" in texts
    for reply in ('{"match": 2, "confidence": "low"}', '{"match": 0, "confidence": "high"}',
                  '{"match": 9, "confidence": "high"}', "not json"):
        _match_setup(monkeypatch, reply)
        assert asyncio.run(sa._catalog_match("https://cdn/p.jpg", verdict)) is None
    _match_setup(monkeypatch, '{"match": 1, "confidence": "high"}', results=[])
    assert asyncio.run(sa._catalog_match("https://cdn/p.jpg", verdict)) is None


def test_look_at_photo_names_matched_product(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "PRODUCT_VISION_ENABLED", True)
    monkeypatch.setattr(sa.config, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(sa, "_latest_photo_url", lambda ctx: "https://cdn/photo.jpg")

    async def verdict(url):
        return {"is_product": True, "category": "recliner",
                "description": "grey fabric recliner with phone holder",
                "suggested_query": "fabric recliner chair"}
    monkeypatch.setattr(sa, "_vision_verdict", verdict)

    async def match(url, v):
        return _AVERY
    monkeypatch.setattr(sa, "_catalog_match", match)
    out = asyncio.run(sa.SKILLS["look_at_photo"]["handler"]({}))
    assert out["matched_product"]["title"] == "Avery"
    assert out["matched_product"]["link"] == "https://www.durian.in/product/avery"
    assert "IS Durian's Avery" in out["note"] and "service request" in out["note"]
    monkeypatch.setattr(sa.config, "PHOTO_CATALOG_MATCH_ENABLED", False)
    out = asyncio.run(sa.SKILLS["look_at_photo"]["handler"]({}))
    assert "matched_product" not in out and "COMPARABLE" in out["note"]


def test_vision_verdict_cached_one_call(monkeypatch):
    import asyncio
    calls = []

    async def fake_fetch(url):
        return {"inline": url}

    async def fake_gen(model, parts, timeout=60, attempts=4):
        calls.append(parts)
        return {}
    monkeypatch.setattr(sa, "_fetch_image_part", fake_fetch)
    monkeypatch.setattr(sa, "_gemini_generate", fake_gen)
    monkeypatch.setattr(sa, "_gemini_text", lambda b: '{"is_product": false}')
    sa._VISION_CACHE.clear()
    assert asyncio.run(sa._vision_verdict("u1")) == {"is_product": False}
    assert asyncio.run(sa._vision_verdict("u1")) == {"is_product": False}
    assert len(calls) == 1
    assert "while asking about a product" not in calls[0][1]["text"]


# ── Per-vertical client guidance (Settings → Agent Prompts) ──────────────────

def _guidance_store(monkeypatch, doc):
    import tempfile
    import config_store
    monkeypatch.setattr(config_store, "_DB_PATH", tempfile.mkdtemp() + "/cs.db")
    config_store.init()
    config_store.publish(doc, domain=config_store.AGENT_PROMPTS)


def _dm_prompt(vertical, guidance):
    from datetime import datetime
    return sa._system_prompt("dm", "inbox", vertical, datetime(2026, 1, 1),
                             "PROFILE", "TPL", 1, "", guidance)


def test_agent_guidance_flag_off_is_noop(monkeypatch):
    _guidance_store(monkeypatch, {"furniture": "Lead with the map link."})
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_VERTICAL_PROMPTS_ENABLED", False)
    assert sa._client_guidance("furniture") == ""
    assert _dm_prompt("furniture", sa._client_guidance("furniture")) == _dm_prompt("furniture", "")


def test_agent_guidance_own_vertical_only(monkeypatch):
    _guidance_store(monkeypatch, {"furniture": "F-NOTE", "fhc": "H-NOTE"})
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_VERTICAL_PROMPTS_ENABLED", True)
    dm = _dm_prompt("furniture", sa._client_guidance("furniture"))
    assert "F-NOTE" in dm and "H-NOTE" not in dm
    assert dm.index("CLIENT GUIDANCE") < dm.index("APPROVED TEMPLATES")   # below the rules
    from datetime import datetime
    cm = sa._system_prompt("comment", "inbox", "fhc", datetime(2026, 1, 1), "P", "T", 0,
                           "", sa._client_guidance("fhc"))
    assert "H-NOTE" in cm and "F-NOTE" not in cm
    assert sa._client_guidance("doors") == ""                       # nothing published
    assert "CLIENT GUIDANCE" not in _dm_prompt("doors", "")


def test_agent_prompts_validator():
    import main
    v = main._validate_agent_prompts_doc
    # Ordinary furniture-business wording must pass cleanly (no false alarms).
    ok = v({"furniture": "Mention inventory availability and always send the map link.",
            "fhc": "Our wardrobes are made up of BWP ply."})
    assert ok["ok"] and not ok["warnings"]
    assert not v({"fhc": "x" * (sa.config.SOCIAL_AGENT_VERTICAL_PROMPT_MAX_CHARS + 1)})["ok"]
    assert not v({"doors": 42})["ok"]
    assert not v({"doors": "hidden\x7ftext"})["ok"]                  # DEL
    assert not v({"doors": "hidden‮text"})["ok"]                # bidi override
    assert v({"doors": "line one\nline two\ttabbed"})["ok"]          # newline/tab fine
    unknown = v({"garden": "hi"})
    assert unknown["ok"] and unknown["warnings"]                     # warns, doesn't block


# ── Doors/FHC lead capture where there's no store (conv 9492, Varanasi) ──────

def test_fhc_prompt_registers_enquiry_not_route():
    from datetime import datetime
    p = sa._system_prompt("dm", "durian_fullhomecustomisation", "fhc", datetime(2026, 1, 1),
                          "PROFILE", "TPL", 1, "", "")
    assert "register_enquiry" in p and "route_to_showroom" not in p   # one enquiry skill
    assert "the account does not decide the line" in p


def _varanasi_upcoming(monkeypatch):
    """No real store anywhere; an FHC (and furniture) store opening in Varanasi."""
    monkeypatch.setattr(sa.config, "STORE_LOCATOR_ENABLED", True)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: None)
    monkeypatch.setattr(sa.store_locator, "upcoming",
                        lambda vert, pincode=None, city=None:
                        {"area": "Varanasi"} if vert in ("fhc", "furniture") and city == "Varanasi" else None)


def test_no_store_notes_point_to_the_right_next_step(monkeypatch):
    _varanasi_upcoming(monkeypatch)
    find = _sync(sa.SKILLS["find_showrooms"]["handler"])
    for vert in ("fhc", "furniture"):                      # opening soon → a note, no deal
        soon = find({}, line=vert, city="Varanasi")
        assert soon["upcoming"] and "note_upcoming_store_lead (city: Varanasi)" in soon["note"]
        assert "register_enquiry" not in soon["note"] and "not a yes/no question" in soon["note"]
    none = find({}, line="doors", city="Patna")           # no store at all → register
    assert none["serviceable"] is False and "register_enquiry (line 'doors'" in none["note"]
    assert "register_enquiry" not in find({}, line="furniture", city="Patna")["note"]
    # no line named → THIS account's line answers a store question (ISS-665);
    # only with no account line either does the agent ask first
    assert "Durian Doors" in find({"vertical": "doors"}, city="Patna")["note"]
    assert find({}, city="Patna")["need_line"] is True


def test_upcoming_store_lead_is_a_note_not_a_deal(monkeypatch):
    import asyncio
    _varanasi_upcoming(monkeypatch)
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)
    note = sa.SKILLS["note_upcoming_store_lead"]["handler"]
    ctx = {"vertical": "fhc", "conv_id": 1, "conv": {"custom_attributes": {}}, "profile": {},
           "incoming_all": ["Sid, 9876543210"]}
    assert asyncio.run(note(ctx, city="Patna", phone="9876543210"))["noted"] is False
    assert asyncio.run(note(dict(ctx, incoming_all=["Yes sure"]), city="Varanasi",
                            phone="9876543210"))["need_phone"]       # not typed → not trusted
    assert not fake.notes
    r = asyncio.run(note(ctx, city="Varanasi", phone="9876543210", name="Sid"))
    assert r["noted"] and len(fake.notes) == 1 and fake.labels == ["upcoming-store-lead"]
    assert "Varanasi" in fake.notes[0] and "9876543210" in fake.notes[0] and "Sid" in fake.notes[0]
    assert all("phase2_category" not in m and "deal_customer_details" not in m for m in fake.merged)
    reg = asyncio.run(sa._sk_register_enquiry(
        ctx, category="fhc", city="Varanasi", phone="9876543210"))
    assert reg["registered"] is False and reg["upcoming"] and len(fake.notes) == 1
    # The store opens (added as a real store — even if the upcoming entry lingers):
    # the normal enquiry/deal flow takes over.
    monkeypatch.setattr(sa.store_locator, "resolve", lambda vert, pincode=None, city=None:
                        {"card_name": "FHC - Varanasi"} if city == "Varanasi" else None)
    assert asyncio.run(note(ctx, city="Varanasi", phone="9876543210"))["noted"] is False
    # Varanasi wasn't typed this chat, so registering needs the agent to confirm it.
    assert asyncio.run(sa._sk_register_enquiry(
        ctx, category="fhc", city="Varanasi", phone="9876543210", confirm=True))["registered"]
    assert "deal-ready" in fake.labels


def test_register_enquiry_without_phone_asks_for_it(monkeypatch):
    import asyncio
    writes = []

    async def merge(*a, **k):
        writes.append(a)
    monkeypatch.setattr(sa.chatwoot, "merge_custom_attributes", merge)
    ctx = {"conv_id": 1, "conv": {"custom_attributes": {}}, "profile": {}, "incoming_all": ["Yes sure"]}
    r = asyncio.run(sa._sk_register_enquiry(ctx, category="fhc", city="Varanasi"))
    assert r["registered"] is False and r["need_phone"] and not writes


# ── FHC WhatsApp → agent (PR: feat/whatsapp-fhc-agent) ───────────────────────

def _wa_conv(inbox_id=25, name="Durian FHC WhatsApp", phone="+919876543210"):
    return {"inbox_id": inbox_id, "inbox": {"name": name},
            "meta": {"sender": {"id": "s1", "name": "Asha", "phone_number": phone}},
            "custom_attributes": {}}


def test_eligible_whatsapp_only_on_designated_inbox(monkeypatch):
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_ENABLED", True)
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_CONTACT_ALLOWLIST", [])
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_WHATSAPP_INBOXES", {"25": "fhc"})
    assert sa.eligible(_wa_conv(25), "whatsapp") is True
    assert sa.eligible(_wa_conv(99), "whatsapp") is False          # other WhatsApp inbox
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_WHATSAPP_INBOXES", {})
    assert sa.eligible(_wa_conv(25), "whatsapp") is False          # map empty → off
    # Instagram path is unchanged by the WhatsApp gate
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_CHANNELS", ("instagram",))
    assert sa.eligible({"meta": {"sender": {}}}, "instagram") is True


def test_whatsapp_agent_vertical_by_id_and_name(monkeypatch):
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_WHATSAPP_INBOXES", {"25": "fhc"})
    assert sa._whatsapp_agent_vertical(_wa_conv(25)) == "fhc"
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_WHATSAPP_INBOXES", {"durian fhc whatsapp": "fhc"})
    assert sa._whatsapp_agent_vertical(_wa_conv(99, name="Durian FHC WhatsApp")) == "fhc"
    assert sa._whatsapp_agent_vertical(_wa_conv(99, name="Other")) is None


def test_seed_whatsapp_phone():
    prof = {"identity": {}}
    sa._seed_whatsapp_phone(prof, {"phone_number": "+91 98765 43210"})
    assert prof["identity"]["phone"]["value"] == "9876543210"
    # does not overwrite an existing profile phone
    prof2 = {"identity": {"phone": {"value": "9000000000"}}}
    sa._seed_whatsapp_phone(prof2, {"phone_number": "+919876543210"})
    assert prof2["identity"]["phone"]["value"] == "9000000000"
    # junk number → nothing seeded
    prof3 = {"identity": {}}
    sa._seed_whatsapp_phone(prof3, {"phone_number": "12345"})
    assert not prof3["identity"].get("phone")


def _register_ctx():
    # The customer gave a pincode THIS chat → location is confirmed-in-chat, so
    # register_enquiry may auto-create without a separate confirm step.
    return {"conv_id": 1, "channel": "whatsapp", "vertical": "fhc",
            "conv": {"custom_attributes": {}},
            "profile": {"identity": {"phone": {"value": "9876543210"}}},
            "incoming_all": ["9876543210"],
            "all_messages": [{"message_type": 0, "content": "my pincode is 560001"}]}


def test_register_enquiry_fhc_auto_creates_deal(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    monkeypatch.setattr(sa.store_locator, "upcoming", lambda *a, **k: None)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: {"card_name": "Studio"})
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)
    calls = []

    async def creator(conv_id, agent_name=""):
        calls.append(conv_id)
        return {"deal_id": "D9", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)

    r = asyncio.run(sa._sk_register_enquiry(
        _register_ctx(), category="fhc", city="Mumbai"))
    assert r["registered"] is True and r.get("deal_created") is True and calls == [1]
    assert "deal-ready" in fake.labels


def test_register_enquiry_doors_auto_creates_with_store_card(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    monkeypatch.setattr(sa.store_locator, "upcoming", lambda *a, **k: None)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda vert, **k: {
        "card_name": "Durian Doors — Bengaluru", "address": "MG Road, Bengaluru",
        "map_url": "https://maps.app.goo.gl/d"} if vert == "doors" else None)
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)
    called = []

    async def creator(conv_id, agent_name=""):
        called.append(conv_id)
        return {"deal_id": "D9", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)

    r = asyncio.run(sa._sk_register_enquiry(
        dict(_register_ctx(), vertical="doors"), category="doors", city="Bengaluru"))
    assert r["registered"] is True and r.get("deal_created") is True and called == [1]
    assert "Durian Doors" in r["store_card"] and "maps.app.goo.gl" in r["store_card"]


def test_system_prompt_is_channel_aware():
    from datetime import datetime
    wa = sa._system_prompt("dm", "Durian FHC WhatsApp", "fhc", datetime(2026, 1, 1),
                           "P", "T", 1, channel="whatsapp")
    assert "agent on WhatsApp" in wa and "NEVER ask for a phone" in wa and "4096 characters" in wa
    ig = sa._system_prompt("dm", "durian_furniture", "furniture", datetime(2026, 1, 1),
                           "P", "T", 1, channel="instagram")
    assert "agent on Instagram" in ig and "1000 characters" in ig and "NEVER ask for a phone" not in ig


# ── book_store_visit (store-visit appointment, all verticals) ────────────────

class _VisitFakeChatwoot:
    def __init__(self, conv_after):
        self.labels, self.notes, self.merged = [], [], []
        self._conv_after = conv_after

    async def merge_custom_attributes(self, conv_id, attrs):
        self.merged.append(attrs)

    async def add_label(self, conv_id, label):
        self.labels.append(label)

    async def post_private_note(self, conv_id, content):
        self.notes.append(content)

    async def get_conversation(self, conv_id):
        return self._conv_after


def _visit_env(monkeypatch, *, enabled=True, store=None, deal_in_ca=True,
               contact_id="C7", creator_deal="D9"):
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_STORE_VISIT_ENABLED", enabled)
    resolved = store if store is not None else {
        "card_name": "Furniture - Bengaluru - Indiranagar", "crm_owner_id": "OWN1", "city": "Bengaluru"}
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: resolved)
    ca_now = {"crm_deal_id": "D1", "crm_contact_id": contact_id} if deal_in_ca \
        else {"crm_contact_id": contact_id}
    fake = _VisitFakeChatwoot({"custom_attributes": ca_now})
    monkeypatch.setattr(sa, "chatwoot", fake)

    events = []

    async def create_event(title, start, end, **kw):
        events.append({"title": title, "start": start, "end": end, **kw})
        return {"id": "E1"}
    monkeypatch.setattr(sa.zoho_crm, "create_event", create_event)
    monkeypatch.setattr(sa.zoho_crm, "event_url", lambda eid: f"https://crm/ev/{eid}")

    async def creator(conv_id, agent_name=""):
        return {"deal_id": creator_deal, "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    return fake, events


def _visit_ctx(ca=None):
    return {"conv_id": 1, "channel": "instagram", "vertical": "furniture",
            "conv": {"custom_attributes": ca if ca is not None else {"crm_deal_id": "D1"},
                     "meta": {"sender": {"name": "Asha"}}},
            "profile": {"identity": {"phone": {"value": "9876543210"},
                                     "name": {"value": "Asha"}}},
            "incoming_all": ["yes book it"]}


def test_book_store_visit_happy_path(monkeypatch):
    import asyncio
    fake, events = _visit_env(monkeypatch)
    r = asyncio.run(sa.SKILLS["book_store_visit"]["handler"](
        _visit_ctx(), date="2099-10-17", slot="morning", people="2", pincode="560038"))
    assert r["booked"] is True and r["store"] == "Furniture - Bengaluru - Indiranagar"
    assert len(events) == 1
    ev = events[0]
    assert ev["owner_id"] == "OWN1" and ev["host_id"] == "OWN1"       # the store owns the meeting
    assert ev["what_id"] == "D1" and ev["who_id"] == "C7"             # linked to deal + contact
    assert ev["start"].startswith("2099-10-17T11:00")                # morning = 11:00 IST
    assert "store-visit-booked" in fake.labels
    assert any("store_visit" in m for m in fake.merged)
    assert fake.notes and "Store visit booked" in fake.notes[0] and "9876543210" in fake.notes[0]


def test_book_store_visit_disabled_is_inert(monkeypatch):
    import asyncio
    fake, events = _visit_env(monkeypatch, enabled=False)
    r = asyncio.run(sa.SKILLS["book_store_visit"]["handler"](_visit_ctx(), date="2099-10-17"))
    assert r["booked"] is False and "not enabled" in r["note"] and not events and not fake.notes


def test_book_store_visit_needs_a_valid_future_date(monkeypatch):
    import asyncio
    _, events = _visit_env(monkeypatch)
    assert asyncio.run(sa.SKILLS["book_store_visit"]["handler"](_visit_ctx(), date=""))["need_date"]
    assert asyncio.run(sa.SKILLS["book_store_visit"]["handler"](
        _visit_ctx(), date="2000-01-01"))["booked"] is False          # past
    assert not events


def test_book_store_visit_no_owner_cannot_calendar(monkeypatch):
    import asyncio
    _, events = _visit_env(monkeypatch, store={"card_name": "X", "crm_owner_id": ""})
    r = asyncio.run(sa.SKILLS["book_store_visit"]["handler"](_visit_ctx(), date="2099-10-17"))
    assert r["booked"] is False and "owner" in r["note"] and not events


def test_book_store_visit_creates_deal_when_missing(monkeypatch):
    import asyncio
    # No crm_deal_id in ca → the skill calls the deal creator; the refreshed
    # conversation then carries the new id for the event link.
    fake, events = _visit_env(monkeypatch, deal_in_ca=False)
    fake._conv_after = {"custom_attributes": {"crm_deal_id": "D9", "crm_contact_id": "C7"}}
    r = asyncio.run(sa.SKILLS["book_store_visit"]["handler"](
        _visit_ctx(ca={}), date="2099-10-17"))
    assert r["booked"] is True and events[0]["what_id"] == "D9"


def test_book_store_visit_no_deal_possible_defers(monkeypatch):
    import asyncio
    fake, events = _visit_env(monkeypatch, deal_in_ca=False, creator_deal="")
    fake._conv_after = {"custom_attributes": {}}
    r = asyncio.run(sa.SKILLS["book_store_visit"]["handler"](
        _visit_ctx(ca={}), date="2099-10-17"))
    assert r["booked"] is False and "register the enquiry first" in r["note"] and not events


# ── Turn-budget handoff is opt-in (default off) ──────────────────────────────

def test_handoff_budget_disabled_by_default(monkeypatch):
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_HANDOFF_AFTER", 0)
    assert sa._handoff_over_budget(1) is False
    assert sa._handoff_over_budget(500) is False          # long/returning convo keeps engaging
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_HANDOFF_AFTER", -5)
    assert sa._handoff_over_budget(500) is False


def test_handoff_budget_enabled_when_positive(monkeypatch):
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_HANDOFF_AFTER", 25)
    assert sa._handoff_over_budget(25) is False
    assert sa._handoff_over_budget(26) is True


# ── Engagement-scoped message count (converge + optional handoff) ────────────

def _inc(text="hi"):
    return {"message_type": 0, "content": text}


def _resolved_activity():
    return {"message_type": 2, "content": "Conversation was marked resolved by Aditya"}


def test_engagement_count_resets_after_resolve():
    # 6 old messages, resolved, then 1 new "Hii" → the current engagement is 1,
    # not 7, so converge/handoff see a fresh conversation.
    msgs = [_inc() for _ in range(6)] + [_resolved_activity()] + [_inc("Hii")]
    assert sa._engagement_incoming_count(msgs) == 1


def test_engagement_count_whole_history_when_never_resolved():
    msgs = [_inc() for _ in range(4)]
    assert sa._engagement_incoming_count(msgs) == 4


def test_engagement_count_counts_after_the_LAST_resolve():
    msgs = ([_inc()] + [_resolved_activity()] + [_inc(), _inc()]
            + [_resolved_activity()] + [_inc("latest")])
    assert sa._engagement_incoming_count(msgs) == 1


def test_engagement_count_never_zero():
    assert sa._engagement_incoming_count([_resolved_activity()]) == 1
    assert sa._engagement_incoming_count([]) == 1


# ── Engage-first + confirm-city + never-silent-after-write (PR #263) ─────────

def _conv_msgs(*texts, resolved_before=False):
    msgs = []
    if resolved_before:
        msgs += [{"message_type": 0, "content": "old enquiry"},
                 {"message_type": 2, "content": "Conversation was marked resolved by X"}]
    msgs += [{"message_type": 0, "content": t} for t in texts]
    return msgs


def test_location_given_this_chat():
    ctx = lambda msgs: {"all_messages": msgs}
    assert sa._location_given_this_chat(ctx(_conv_msgs("I'm in 560001")), "Bengaluru") is True
    assert sa._location_given_this_chat(ctx(_conv_msgs("I'm in New Delhi")), "New Delhi") is True
    # city only from records (never typed this chat) → must be confirmed
    assert sa._location_given_this_chat(ctx(_conv_msgs("Hello", "modular kitchen")), "New Delhi") is False
    # a pincode given BEFORE a resolve doesn't count for the new engagement
    assert sa._location_given_this_chat(
        {"all_messages": _conv_msgs("hi", resolved_before=True) + []}, "Delhi") is False


def test_register_enquiry_confirms_a_records_only_city(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    monkeypatch.setattr(sa.store_locator, "upcoming", lambda *a, **k: None)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: {"card_name": "Studio"})
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)
    created = []

    async def creator(conv_id, agent_name=""):
        created.append(conv_id)
        return {"deal_id": "D9", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    # City only from records (customer said just "Hello" + opener this chat)
    ctx = {"conv_id": 1, "channel": "whatsapp", "vertical": "fhc",
           "conv": {"custom_attributes": {}},
           "profile": {"identity": {"phone": {"value": "9876543210"}}},
           "incoming_all": ["Hello", "modular kitchen"],
           "all_messages": _conv_msgs("Hello", "I want to ask about modular kitchen")}
    r = asyncio.run(sa._sk_register_enquiry(ctx, category="fhc", city="New Delhi"))
    assert r["registered"] is False and r["confirm_location"] is True
    assert not created and "deal-ready" not in fake.labels          # nothing written yet
    # after the customer confirms → confirm=true proceeds and creates
    r2 = asyncio.run(sa._sk_register_enquiry(ctx, category="fhc", city="New Delhi", confirm=True))
    assert r2["registered"] is True and r2.get("deal_created") is True and created == [1]


def test_wrote_this_turn_forces_a_send():
    reg = [{"name": "register_enquiry", "result": {"registered": True, "deal_created": True}}]
    assert sa._wrote_this_turn("Your enquiry is registered.", reg) is True
    assert sa._wrote_this_turn("", reg) is False                    # no reply → can't send
    assert sa._wrote_this_turn("hi", [{"name": "find_showrooms", "result": {"resolved": True}}]) is False
    assert sa._wrote_this_turn("booked", [{"name": "book_store_visit", "result": {"booked": True}}]) is True


# ── FHC deal confirmation sends the studio address (PR: feat/fhc-deal-store-ack) ──

def _fhc_reg_ctx():
    return {"conv_id": 1, "channel": "whatsapp", "vertical": "fhc",
            "conv": {"custom_attributes": {}},
            "profile": {"identity": {"phone": {"value": "9876543210"}}},
            "incoming_all": ["my pincode is 110015"],
            "all_messages": [{"message_type": 0, "content": "my pincode is 110015"}]}


def test_fhc_deal_confirmation_includes_studio_card(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    monkeypatch.setattr(sa.store_locator, "upcoming", lambda *a, **k: None)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: {
        "card_name": "Durian FHC — Delhi - Kirti Nagar", "address": "A-1 Kirti Nagar, New Delhi",
        "timing": "10am-8pm", "map_url": "https://maps.app.goo.gl/xyz"})
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)

    async def creator(conv_id, agent_name=""):
        return {"deal_id": "D9", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)

    r = asyncio.run(sa._sk_register_enquiry(
        _fhc_reg_ctx(), category="fhc", city="New Delhi"))
    assert r["deal_created"] is True
    assert "Kirti Nagar" in r["store_card"] and "maps.app.goo.gl" in r["store_card"]
    assert "share the store/studio" in r["next"]


def test_fhc_deal_no_studio_in_range_stays_plain(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    monkeypatch.setattr(sa.store_locator, "upcoming", lambda *a, **k: None)
    # no FHC studio for this city (out of coverage → Customer Support)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: None)
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)

    async def creator(conv_id, agent_name=""):
        return {"deal_id": "D9", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)

    # city given this chat (confirm gate) but resolve→None means no studio card
    ctx = dict(_fhc_reg_ctx(), all_messages=[{"message_type": 0, "content": "Imphal"}],
               incoming_all=["Imphal"])
    r = asyncio.run(sa._sk_register_enquiry(ctx, category="fhc", city="Imphal"))
    assert r["deal_created"] is True and "store_card" not in r
    assert "our team will reach out" in r["next"]


# ── FHC guidance follows the VERTICAL, not the inbox name (conv #9916) ───────

def test_fhc_rule_present_on_whatsapp_fhc_inbox_despite_name():
    from datetime import datetime
    # WhatsApp FHC inbox is named "Whatsapp FHC" (not matching _is_fhc_account),
    # but its vertical is fhc → the FHC rule MUST still be injected.
    assert sa._is_fhc_account("Whatsapp FHC") is False
    p = sa._system_prompt("dm", "Whatsapp FHC", "fhc", datetime(2026, 1, 1),
                          "P", "T", 1, channel="whatsapp")
    assert "FULL HOME CUSTOMISATION ACCOUNT" in p
    assert "route_to_showroom" not in p
    assert "ALREADY HAVE it in full" in p                 # phone clarity
    # a furniture inbox gets neither
    f = sa._system_prompt("dm", "Durian Furniture", "furniture", datetime(2026, 1, 1),
                          "P", "T", 1, channel="instagram")
    assert "FULL HOME CUSTOMISATION ACCOUNT" not in f


# ── Part 2: one enquiry skill, the product line comes from the conversation ──

def test_norm_line():
    assert [sa._norm_line(x) for x in ("FHC", "full home", "Full_Home_Customization", "interiors")] \
        == ["fhc"] * 4
    assert [sa._norm_line(x) for x in ("doors", "Door", "veneer")] == ["doors"] * 3
    assert [sa._norm_line(x) for x in ("furniture", "product_enquiry")] == ["furniture"] * 2
    assert sa._norm_line("") == "" and sa._norm_line("something") == "" and sa._norm_line(None) == ""


def test_person_name_vs_handle():
    for real in ("Rajeshri Patil", "Ms. Rajeshri", "Shilpa", "Aman singh"):
        assert sa._looks_like_person_name(real), real
    for not_name in ("house_of_holani", "rv_1990", "Test Customer", "Durian Furniture",
                     "n.m.singh_rajput", "", "x" * 50, "S.Kumar99"):
        assert not sa._looks_like_person_name(not_name), not_name


def _front_ctx(incoming, contact="Test Customer", profile=None, ca=None, msg_id=10):
    return {"conv_id": 1, "channel": "instagram", "vertical": "furniture",
            "conv": {"custom_attributes": dict(ca or {}),
                     "meta": {"sender": {"id": 5, "name": contact}}},
            "profile": profile or {"identity": {}, "location": {}},
            "incoming_all": list(incoming),
            "all_messages": [{"message_type": 0, "content": t} for t in incoming],
            "latest_msg_id": msg_id}


def _front_setup(monkeypatch):
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_DEAL_NOTES", True)
    monkeypatch.setattr(sa.config, "STORE_LOCATOR_ENABLED", True)
    monkeypatch.setattr(sa.store_locator, "upcoming", lambda *a, **k: None)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda vert, pincode=None, city=None: {
        "card_name": f"{vert} store", "city": "Delhi", "crm_owner_id": "77",
        "address": "A-1 Kirti Nagar", "email": "s@d.in"})
    fake = _RouteFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)
    deals, notes = [], []

    async def creator(conv_id, agent_name="", allow_duplicate=False):
        deals.append(allow_duplicate)
        return {"deal_id": f"D{len(deals)}", "created": True}

    async def note(module, record_id, title, body):
        notes.append((record_id, body))
    monkeypatch.setattr(sa, "_deal_creator", creator)
    monkeypatch.setattr(sa.zoho_crm, "create_note", note)
    return fake, deals, notes


def test_register_says_exactly_what_is_missing(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    # nothing known: all four pieces come back in one list, nothing is written
    r = asyncio.run(reg(_front_ctx(["I want to buy a sofa"])))
    assert r["registered"] is False and r["need_phone"] and len(r["missing"]) == 4
    assert "ONE message" in r["note"] and not deals and not fake.merged
    # line + phone + name typed: only the location is asked for
    ctx = _front_ctx(["I need 5 veneer doors. I am Rahul Verma, my number is 9560150835"])
    r = asyncio.run(reg(ctx, line="doors", name="Rahul Verma", phone="9560150835"))
    assert r["missing"] == ["their city or pincode"] and "need_phone" not in r and not deals


def test_register_creates_for_every_line_with_one_message(monkeypatch):
    import asyncio
    reg = sa.SKILLS["register_enquiry"]["handler"]
    for line, cat in (("furniture", "product_enquiry"), ("doors", "doors_veneer_plywood"),
                      ("fhc", "full_home_customization")):
        fake, deals, _ = _front_setup(monkeypatch)
        ctx = _front_ctx(["I am Rahul Verma, 9560150835, pincode 110054"])
        r = asyncio.run(reg(ctx, line=line, name="Rahul Verma", phone="9560150835",
                            pincode="110054"))
        ca = ctx["conv"]["custom_attributes"]
        assert r["registered"] is True and r["deal_created"] is True and deals == [False], line
        assert ca["phase2_category"] == cat and ca["crm_deals"] == {line: "D1"}
        assert ca["enquiry_customer_name"] == "Rahul Verma" and ca["enquiry_line"] == line
        # furniture tags the showroom owner; doors / FHC never do
        assert bool(ca.get("retail_deal_owner")) == (line == "furniture")


def test_profile_name_is_confirmed_in_a_later_message(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = _front_ctx(["buy the lewis sofa. 9560150835, pincode 110054"], contact="Rajeshri Patil")
    args = dict(line="furniture", phone="9560150835", pincode="110054")
    r = asyncio.run(reg(ctx, **args))
    assert r["registered"] is False and r["confirm_name"] == "Rajeshri Patil" and not r["missing"]
    assert "Shall we register this under the name Rajeshri Patil?" in r["note"] and not deals
    # the agent cannot confirm it for itself in the same turn
    r = asyncio.run(reg(ctx, name="Rajeshri Patil", name_confirmed=True, **args))
    assert r["registered"] is False and r["confirm_name"] and not deals
    # the customer's next message is the yes → the deal goes ahead under that name
    ctx["latest_msg_id"] = 11
    ctx["incoming_all"].append("Yes")
    r = asyncio.run(reg(ctx, name="Rajeshri Patil", name_confirmed=True, **args))
    assert r["deal_created"] is True and deals == [False]
    assert ctx["conv"]["custom_attributes"]["enquiry_customer_name"] == "Rajeshri Patil"


def test_name_typed_handle_or_corrected(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    args = dict(line="furniture", phone="9560150835", pincode="110054")
    # a handle is not a name → ask, never confirm, never use it
    r = asyncio.run(reg(_front_ctx(["sofa 9560150835 110054"], contact="house_of_holani"), **args))
    assert r["missing"] == ["their full name"] and "confirm_name" not in r and not deals
    # an invented name (not typed, not the profile's) is not accepted either
    r = asyncio.run(reg(_front_ctx(["sofa 9560150835 110054"], contact="house_of_holani"),
                        name="Rahul Verma", **args))
    assert r["missing"] == ["their full name"] and not deals
    # typed by the customer → no question, even when the profile shows another name
    ctx = _front_ctx(["No, register it under Anita Patil. 9560150835, 110054"],
                     contact="Rajeshri Patil")
    r = asyncio.run(reg(ctx, name="Anita Patil", **args))
    assert r["deal_created"] is True and deals == [False]
    assert ctx["conv"]["custom_attributes"]["enquiry_customer_name"] == "Anita Patil"


def test_one_deal_per_line(monkeypatch):
    import asyncio
    fake, deals, notes = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = _front_ctx(["I am Rahul Verma, 9560150835, pincode 110054"])
    who = dict(name="Rahul Verma", phone="9560150835", pincode="110054")
    assert asyncio.run(reg(ctx, line="furniture", **who))["deal_created"] is True
    ca = ctx["conv"]["custom_attributes"]
    # same line again (a chair after the sofa): no second deal; the detail is noted on it
    r = asyncio.run(reg(ctx, line="furniture", requirement="also 4 dining chairs", **who))
    assert deals == [False] and notes == [("D1", "also 4 dining chairs")]
    # a different line is a new enquiry: a second deal, asked for explicitly
    r = asyncio.run(reg(ctx, line="doors", requirement="5 veneer doors", **who))
    assert r["deal_created"] is True and deals == [False, True]
    assert ca["crm_deals"] == {"furniture": "D1", "doors": "D2"} and ca["crm_deal_id"] == "D2"
    assert ca["phase2_category"] == "doors_veneer_plywood"
    # doors again: already registered, nothing new created, the detail goes onto D2
    r = asyncio.run(reg(ctx, line="doors", requirement="make it 6 doors", **who))
    assert r["already_registered"] and deals == [False, True] and notes[-1] == ("D2", "make it 6 doors")
    # and a third line still gets its own
    assert asyncio.run(reg(ctx, line="fhc", **who))["deal_created"] is True
    assert deals == [False, True, True] and set(ca["crm_deals"]) == {"furniture", "doors", "fhc"}


def test_old_conversation_deal_line_is_read_from_its_category():
    assert sa._deal_lines({"crm_deal_id": "X", "phase2_category": "doors_veneer_plywood"}) == \
        {"doors": "X"}
    assert sa._deal_lines({"crm_deal_id": "X"}) == {"furniture": "X"}
    assert sa._deal_lines({"crm_deal_id": "X", "crm_deals": {"fhc": "Y"}}) == {"fhc": "Y"}
    assert sa._deal_lines({}) == {}


def test_later_details_become_a_note_on_the_deal(monkeypatch):
    import asyncio
    fake, deals, notes = _front_setup(monkeypatch)
    learn = [{"op": "learn", "kind": "interest", "what": "modular kitchen", "quote": "a kitchen"},
             {"op": "learn", "kind": "budget", "what": "around 6 lakh", "quote": "6 lakh"},
             {"op": "learn", "kind": "routed", "what": "Delhi"},          # not a customer detail
             {"op": "set", "field": "location.city", "value": "Delhi"}]
    ctx = _front_ctx(["..."], ca={"crm_deal_id": "D7"})
    asyncio.run(sa._note_deal_updates(ctx, learn, []))
    assert len(notes) == 1 and notes[0][0] == "D7"
    assert "modular kitchen" in notes[0][1] and "6 lakh" in notes[0][1] and "routed" not in notes[0][1]
    asyncio.run(sa._note_deal_updates(ctx, learn, []))                    # one note per turn
    assert len(notes) == 1
    # not on the turn the deal is created, not without a deal, not for nothing
    created = [{"name": "register_enquiry", "result": {"deal_created": True}}]
    asyncio.run(sa._note_deal_updates(_front_ctx(["."], ca={"crm_deal_id": "D7"}), learn, created))
    asyncio.run(sa._note_deal_updates(_front_ctx(["."]), learn, []))
    asyncio.run(sa._note_deal_updates(_front_ctx(["."], ca={"crm_deal_id": "D7"}), [], []))
    assert len(notes) == 1
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_DEAL_NOTES", False)      # kill switch
    asyncio.run(sa._note_deal_updates(_front_ctx(["."], ca={"crm_deal_id": "D7"}), learn, []))
    assert len(notes) == 1


def test_reask_detector_counts_a_name_only_when_held():
    prof = {"identity": {"phone": {"value": "9"}, "name": {"value": "Rahul Verma"}},
            "location": {"city": {"value": "Delhi"}}}
    assert sa.reasks_known_details("Could you share your full name?", prof)
    del prof["identity"]["name"]
    assert not sa.reasks_known_details("Could you share your full name?", prof)


def test_retail_owner_never_owns_a_doors_or_fhc_deal(monkeypatch):
    """One conversation can hold a deal per product line, so a furniture
    showroom picked earlier must not become the owner of the doors / FHC deal."""
    import asyncio
    import main

    async def doors(*a, **k):
        return {"configured": True, "owner_id": "D", "location": "doors-other", "vertical": "Doors"}

    async def named(*a, **k):
        return {"configured": True, "owner_id": "H", "location": "homestudio:Delhi", "vertical": "FHC"}
    monkeypatch.setattr(main, "_resolve_doors_owner", doors)
    monkeypatch.setattr(main, "_resolve_named_owner", named)
    showroom = {"owner_id": "9", "location": "Delhi - Kirti Nagar"}

    def owner(category):
        return asyncio.run(main._resolve_deal_owner(
            {"retail_deal_owner": showroom, "phase2_category": category}, "", "", ""))["owner_id"]
    assert owner("product_enquiry") == "9"
    assert owner("doors_veneer_plywood") == "D"
    assert owner("full_home_customization") == "H"


def test_fhc_deal_owner_is_nearest_fhc_studio_else_pratik(monkeypatch):
    """FHC deals stay in the FHC vertical: pincode/city → nearest dedicated FHC
    studio; no studio in range → Pratik Ojha (Goregaon login), never Customer
    Support - Marketing (convs 9920 / 10825 / 11078)."""
    import asyncio
    import main
    monkeypatch.setattr(main.config, "STORE_LOCATOR_ENABLED", True)
    monkeypatch.setattr(main.store_locator, "_override_doc", lambda: {})

    async def central(*a, **k):
        return main._fallback_owner()
    monkeypatch.setattr(main, "_resolve_named_owner", central)

    def owner(details, body=""):
        return asyncio.run(main._resolve_deal_owner(
            {"phase2_category": "full_home_customization",
             "deal_customer_details": details}, body, "", ""))

    pratik = "3608871000315511062"
    assert main.fhc_fallback_owner()["owner_id"] == pratik
    assert owner({"city": "110054"})["owner_id"] == "3608871000410312080"        # Delhi → Kirti Nagar FHC
    assert owner({"city": "Ghaziabad", "pincode": "201010"})["owner_id"] == "3608871000484244133"  # → Noida FHC
    assert owner({"city": "Shillong", "pincode": "793001"})["owner_id"] == pratik  # no studio in range
    assert owner({})["owner_id"] == pratik                                        # AI found nothing
    # only dedicated FHC studios own FHC deals — never a furniture/doors store
    hit = main.store_locator.resolve("fhc", pincode="110015", primary_only=True)
    assert hit["crm_owner_id"] == "3608871000410312080"


def test_product_is_asked_once_when_only_the_line_is_known():
    for vague in ("", "doors", "Furniture", "full home customisation"):
        assert sa._vague_requirement(vague), vague
    for clear in ("5 veneer doors", "modular kitchen", "Lewis corner sofa"):
        assert not sa._vague_requirement(clear), clear
    made = {"registered": True, "deal_created": True, "next": "tell them it is registered."}
    assert "ONE question" in sa._ask_product_once(dict(made), "doors")["next"]
    assert "ONE question" not in sa._ask_product_once(dict(made), "5 veneer doors")["next"]
    # nothing is asked when no deal was created (the missing-details ask comes first)
    assert "next" not in sa._ask_product_once({"registered": False}, "")


def test_enquiry_checklist_lists_everything_still_missing():
    """The agent sees, every turn, what an enquiry still needs — so it can ask
    for all of it in one message before register_enquiry has ever been called."""
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "house_of_holani"}}}
    block = sa._enquiry_checklist({"identity": {}, "location": {}}, conv)
    assert "Still missing: their contact number; their city or pincode; their full name." in block
    assert "EVERYTHING still missing in that one message" in block and "nothing yet" in block
    # WhatsApp: the number is on the profile; a real-looking profile name is to be confirmed
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "Rajeshri Patil"}}}
    block = sa._enquiry_checklist({"identity": {"phone": {"value": "9560150835"}}, "location": {}}, conv)
    assert "We hold: their contact number." in block and "their contact number;" not in block
    assert "Shall we register this under the name Rajeshri Patil?" in block
    # everything in hand, one line already registered
    conv = {"custom_attributes": {"enquiry_customer_name": "Rahul Verma", "crm_deal_id": "D1",
                                  "phase2_category": "doors_veneer_plywood"},
            "meta": {"sender": {"name": "rv_1990"}}}
    block = sa._enquiry_checklist({"identity": {"phone": {"value": "9"}},
                                   "location": {"pincode": {"value": "110054"}}}, conv)
    assert "Nothing is missing" in block and "Still missing" not in block
    assert "Already registered in this conversation: doors" in block and "Rahul Verma" in block


# ── Click-to-WhatsApp ad referral: context to the agent + onto the deal ──────

def _msg_with_referral(ref):
    return {"message_type": 0, "content": "Hello! Can I get more information on this?",
            "content_attributes": {"referral": ref}}


def test_campaign_referral_and_block():
    ref = {"headline": "Grand Festive Offer", "body": "Flat 50% off select furniture",
           "source_url": "https://www.durian.in/furniture", "source_id": "120x"}
    msgs = [{"message_type": 2, "content": "activity"}, _msg_with_referral(ref),
            {"message_type": 0, "content": "yes"}]
    assert sa._campaign_referral(msgs) == ref
    assert sa._campaign_referral([{"message_type": 0, "content": "hi"}]) == {}
    block = sa._campaign_block(ref)
    assert "CAMPAIGN CONTEXT" in block and "Grand Festive Offer" in block
    assert "durian.in/furniture" in block and "do NOT ask them to send a screenshot" in block
    assert sa._campaign_block({}) == ""


def test_system_prompt_injects_campaign_only_when_passed():
    from datetime import datetime
    base = dict(surface="dm", inbox="Whatsapp FHC", vertical="fhc",
                now=datetime(2026, 1, 1), profile_block="P", templates="T",
                n_customer_msgs=1, channel="whatsapp")
    assert "CAMPAIGN CONTEXT" not in sa._system_prompt(**base)
    assert "CAMPAIGN CONTEXT" in sa._system_prompt(**base, campaign=sa._campaign_block(
        {"headline": "Grand Festive Offer", "source_url": "https://www.durian.in/furniture"}))


def test_main_campaign_referral_parses_dict_and_json():
    import json as _json
    import main
    ref = {"headline": "Grand Festive Offer", "source_url": "https://www.durian.in/x"}
    assert main._campaign_referral({"referral": ref}) == ref
    assert main._campaign_referral(_json.dumps({"referral": ref})) == ref   # legacy string form
    assert main._campaign_referral({"foo": 1}) == {}
    assert main._campaign_referral(None) == {}
    assert main._campaign_referral("not json") == {}


def test_outbound_campaign_block_and_injection():
    from datetime import datetime
    conv = {"additional_attributes": {"reply_campaign": {
        "title": "Grand Festive Offer", "message": "Flat 50% off select furniture"}}}
    block = sa._outbound_campaign_block(conv)
    assert "CAMPAIGN CONTEXT" in block and "Grand Festive Offer" in block
    assert "Flat 50% off" in block and "do NOT ask what 'this' is" in block
    assert sa._outbound_campaign_block({"additional_attributes": {}}) == ""
    # it reaches the prompt via the campaign arg
    base = dict(surface="dm", inbox="Whatsapp FHC", vertical="fhc",
                now=datetime(2026, 1, 1), profile_block="P", templates="T",
                n_customer_msgs=1, channel="whatsapp")
    assert "Grand Festive Offer" in sa._system_prompt(**base, campaign=block)


# --- Deal-details gate: accumulate prior details (no re-asking) ---------------

def test_deal_gate_remembers_prior_phone(monkeypatch):
    import asyncio
    import main
    merges = []

    class _CW:
        async def merge_custom_attributes(self, cid, attrs):
            merges.append(attrs)

        async def remove_label(self, cid, label):
            pass

    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main, "_extract_phones", lambda text, cap=3: [])   # reply has no phone

    async def _llm(name, text, have_phone):
        return {"city": "Chhatarpur", "ask_reply": "" if have_phone else "please share your phone"}
    monkeypatch.setattr(main, "_deal_details_gate_llm", _llm)

    async def _noop(*a, **k):
        pass
    monkeypatch.setattr(main, "_retail_send", _noop)
    monkeypatch.setattr(main, "_label_conversation", _noop)
    monkeypatch.setattr(main, "_maybe_auto_create_deal", _noop)
    monkeypatch.setattr(main, "_EMAIL_CUSTOMER_ACK_ENABLED", True)

    # Phone was given earlier (first email's signature) → carried in `prior`;
    # this reply only gives the city. The gate must capture BOTH, not re-ask phone.
    audit = asyncio.run(main._run_deal_details_gate(
        1, "Abhinav", "a@x.com", "Re: enquiry", "We are based in Chhatarpur.",
        "project_bulk_order", attempt=1, channel="email",
        prior={"phone": "7898632017", "city": None}))
    captured = next((m["deal_customer_details"] for m in merges if m.get("deal_customer_details")), None)
    assert captured and captured["phone"] == "7898632017" and captured["city"] == "Chhatarpur"
    assert any("deal-ready" in line.lower() or "acknowledged" in line.lower() for line in audit)


def test_deal_gate_asks_when_city_still_missing_and_stores_phone(monkeypatch):
    import asyncio
    import main
    merges = []

    class _CW:
        async def merge_custom_attributes(self, cid, attrs):
            merges.append(attrs)

        async def remove_label(self, cid, label):
            pass

    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main, "_extract_phones", lambda text, cap=3: ["7898632017"])   # phone in signature

    async def _llm(name, text, have_phone):
        return {"city": "", "ask_reply": "please share your city"}
    monkeypatch.setattr(main, "_deal_details_gate_llm", _llm)

    async def _noop(*a, **k):
        pass
    monkeypatch.setattr(main, "_retail_send", _noop)
    monkeypatch.setattr(main, "_label_conversation", _noop)
    monkeypatch.setattr(main, "_maybe_auto_create_deal", _noop)
    monkeypatch.setattr(main.config, "DEAL_DETAILS_MAX_ASKS", 3)

    # First email: phone present, city missing → asks city, and REMEMBERS the phone
    # in pending_deal_details so the next reply doesn't re-ask it.
    asyncio.run(main._run_deal_details_gate(
        1, "Abhinav", "a@x.com", "Enquiry", "...CONTACT NO 7898632017",
        "project_bulk_order", attempt=0, channel="email"))
    pending = next((m["pending_deal_details"] for m in merges
                    if m.get("pending_deal_details")), None)
    assert pending and pending["phone"] == "7898632017" and not pending["city"]
    assert not any(m.get("deal_customer_details") for m in merges)   # not captured yet


# --- ISS-799: city from the signature, no repeat ask when the AI is down -----

def _gate_env(monkeypatch, llm_result, phones):
    import main
    calls = {"merges": [], "sent": [], "flagged": 0}

    class _CW:
        async def merge_custom_attributes(self, cid, attrs):
            calls["merges"].append(attrs)

        async def remove_label(self, cid, label):
            pass

    async def _llm(name, text, have_phone):
        return dict(llm_result)

    async def _send(cid, channel, email, text):
        calls["sent"].append(text)

    async def _flag(cid, channel):
        calls["flagged"] += 1

    async def _noop(*a, **k):
        pass
    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main, "_extract_phones", lambda text, cap=3: list(phones))
    monkeypatch.setattr(main, "_deal_details_gate_llm", _llm)
    monkeypatch.setattr(main, "_retail_send", _send)
    monkeypatch.setattr(main, "_flag_agent_needed", _flag)
    monkeypatch.setattr(main, "_label_conversation", _noop)
    monkeypatch.setattr(main, "_maybe_auto_create_deal", _noop)
    monkeypatch.setattr(main, "_EMAIL_CUSTOMER_ACK_ENABLED", True)
    monkeypatch.setattr(main.config, "DEAL_DETAILS_MAX_ASKS", 5)
    return calls


_SIGNATURE = ("We need office furniture for a full building.\nRegards,\nRavi Kumar\n"
              "Office 12, Tower B, MG Road, Gurgaon, Haryana\nMobile: +91 98765 43210")


def test_find_city_reads_signature_address():
    import store_locator
    assert store_locator.find_city(_SIGNATURE) == "Gurugram"
    assert store_locator.find_city("Based in Chhatrapati Sambhajinagar") == "Chhatrapati Sambhajinagar"
    assert store_locator.find_city("Regards, Anand Sharma") == ""   # a name, not Anand (Gujarat)
    assert store_locator.find_city("we need 40 chairs") == ""


def test_deal_gate_finds_signature_city_when_ai_down(monkeypatch):
    import asyncio
    import main
    calls = _gate_env(monkeypatch, {"city": "", "ask_reply": "", "failed": True}, ["9876543210"])
    asyncio.run(main._run_deal_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Office furniture", _SIGNATURE,
        "project_bulk_order", attempt=0, channel="email"))
    captured = next((m["deal_customer_details"] for m in calls["merges"]
                     if m.get("deal_customer_details")), None)
    assert captured == {**captured, "phone": "9876543210", "city": "Gurugram"}
    assert not any("could you please share" in t for t in calls["sent"])   # no ask, only the ack


def test_deal_gate_fallback_asks_only_the_missing_detail(monkeypatch):
    import asyncio
    import main
    calls = _gate_env(monkeypatch, {"city": "", "ask_reply": "", "failed": True}, ["9876543210"])
    asyncio.run(main._run_deal_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Office furniture", "Please call me.",
        "project_bulk_order", attempt=0, channel="email"))
    assert len(calls["sent"]) == 1
    assert "city" in calls["sent"][0] and "phone number" not in calls["sent"][0]


def test_deal_gate_does_not_repeat_ask_when_ai_down(monkeypatch):
    import asyncio
    import main
    calls = _gate_env(monkeypatch, {"city": "", "ask_reply": "", "failed": True}, [])
    audit = asyncio.run(main._run_deal_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Re: Office furniture", "Call me at the earliest.",
        "project_bulk_order", attempt=1, channel="email",
        prior={"phone": "9876543210", "city": None, "asked_at": "2026-12-04T07:03:12+00:00"}))
    assert calls["sent"] == [] and calls["flagged"] == 1
    pending = next(m["pending_deal_details"] for m in calls["merges"] if "pending_deal_details" in m)
    assert pending["attempts"] == 1 and pending["phone"] == "9876543210"   # still waiting, not re-counted
    assert any("not sent again" in line.lower() for line in audit)


def test_deal_gate_still_reasks_when_ai_works(monkeypatch):
    import asyncio
    import main
    calls = _gate_env(monkeypatch, {"city": "", "ask_reply": "Which city are you in?"}, [])
    asyncio.run(main._run_deal_details_gate(
        1, "Ravi Kumar", "ravi@example.com", "Re: Office furniture", "Thanks.",
        "project_bulk_order", attempt=1, channel="email", prior={"phone": "9876543210"}))
    assert calls["sent"] == ["Which city are you in?"] and calls["flagged"] == 0


# --- Ticket-decision card only for ticket-worthy categories -------------------

def test_ticket_card_only_for_ticket_worthy_category(monkeypatch):
    import asyncio
    import main
    category = {"v": "project_bulk_order"}

    class _CW:
        async def get_conversation(self, cid):
            return {"custom_attributes": {"email_category_v2": {"category": category["v"]}},
                    "meta": {"sender": {"email": "a@x.com"}}, "inbox_id": 777}

    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main.config, "REVIEWS_INBOX_ID", 0)
    monkeypatch.setattr(main.config, "TICKET_DECISION_CATEGORIES", {"complaint", "legal_complaint"})
    monkeypatch.setattr(main.config, "ZOHO_TICKET_REQUIRE_APPROVAL", True)
    monkeypatch.setattr(main, "_is_comment_conversation", lambda c: False)
    paused = []

    async def _pause(cid, email, label):
        paused.append(label)
        return {"awaiting_approval": True}
    monkeypatch.setattr(main, "_pause_ticket_for_approval", _pause)

    data = {"conversation": {"id": 1, "status": "open"}}
    # Deal/bulk category → no ticket card
    res = asyncio.run(main.handle_status_changed(data))
    assert res.get("reason") == "category_not_ticket_worthy" and not paused

    # Complaint → the card is surfaced
    category["v"] = "complaint"
    asyncio.run(main.handle_status_changed(data))
    assert paused == ["manual_handoff"]


# --- Agent-only campaign context note (PR follow-up) ---------------------------

class _NoteFakeChatwoot:
    def __init__(self):
        self.notes = []          # (conv_id, content) text notes
        self.media = []          # (conv_id, content, filename, ctype) media notes
        self.merged = []         # custom-attr merges

    async def post_private_note(self, conv_id, content):
        self.notes.append((conv_id, content))
        return {"id": 1}

    async def post_private_note_media(self, conv_id, content, media, filename, ctype):
        self.media.append((conv_id, content, filename, ctype, media))
        return {"id": 2}

    async def merge_custom_attributes(self, conv_id, attrs):
        self.merged.append(attrs)


def test_ad_note_body_format():
    import main
    ad = main._ad_note_body({"headline": "Grand Festive Offer", "body": "Up to 50% off",
                             "source_url": "https://durian.in/x"})
    assert "WhatsApp Ad lead" in ad and "Grand Festive Offer — Up to 50% off" in ad
    assert "durian.in/x" in ad


def _ad_data(**ref):
    return {"content_attributes": {"referral": ref}}


def test_ad_note_embeds_creative(monkeypatch):
    import asyncio
    import main
    fake = _NoteFakeChatwoot()
    monkeypatch.setattr(main, "chatwoot", fake)

    async def fake_fetch(url):
        return b"\xff\xd8\xff", "image/jpeg"
    monkeypatch.setattr(main, "_fetch_ad_creative", fake_fetch)

    conv = {"custom_attributes": {}}
    data = _ad_data(headline="Grand Festive Offer", media_type="image",
                    image_url="https://cdn.meta/x.jpg", source_url="https://durian.in/x")
    asyncio.run(main._maybe_post_ad_note(conv, 55, data))
    assert len(fake.media) == 1 and fake.media[0][2] == "ad-creative.jpg"
    assert "Grand Festive Offer" in fake.media[0][1] and not fake.notes
    assert fake.merged == [{"campaign_note_posted": True}]


def test_ad_note_falls_back_to_link_when_fetch_fails(monkeypatch):
    import asyncio
    import main
    fake = _NoteFakeChatwoot()
    monkeypatch.setattr(main, "chatwoot", fake)

    async def fake_fetch(url):
        return None, ""
    monkeypatch.setattr(main, "_fetch_ad_creative", fake_fetch)

    conv = {"custom_attributes": {}}
    asyncio.run(main._maybe_post_ad_note(conv, 7, _ad_data(headline="X",
                                                           image_url="https://cdn.meta/x.jpg")))
    assert not fake.media and len(fake.notes) == 1
    assert "Creative: https://cdn.meta/x.jpg" in fake.notes[0][1]


def test_ad_note_idempotent_and_skips_without_referral(monkeypatch):
    import asyncio
    import main
    fake = _NoteFakeChatwoot()
    monkeypatch.setattr(main, "chatwoot", fake)

    async def fake_fetch(url):
        return None, ""
    monkeypatch.setattr(main, "_fetch_ad_creative", fake_fetch)

    # already-posted conv → nothing
    asyncio.run(main._maybe_post_ad_note(
        {"custom_attributes": {"campaign_note_posted": True}}, 9,
        _ad_data(headline="X")))
    assert not fake.notes and not fake.media
    # no referral on the message → nothing (outbound-campaign case lives in Chatwoot)
    asyncio.run(main._maybe_post_ad_note({"custom_attributes": {}}, 9, {}))
    asyncio.run(main._maybe_post_ad_note(
        {"custom_attributes": {},
         "additional_attributes": {"reply_campaign": {"title": "Diwali Sale"}}}, 9, {}))
    assert not fake.notes and not fake.media


def test_ad_note_respects_disable_flag(monkeypatch):
    import asyncio
    import main
    fake = _NoteFakeChatwoot()
    monkeypatch.setattr(main, "chatwoot", fake)
    monkeypatch.setattr(main.config, "WHATSAPP_CAMPAIGN_NOTE_ENABLED", False)
    asyncio.run(main._maybe_post_ad_note({"custom_attributes": {}}, 9,
                                         _ad_data(headline="X", image_url="https://cdn.meta/x.jpg")))
    assert not fake.notes and not fake.media and not fake.merged



# --- Social partnership / pitch forwarding ------------------------------------

class _PFFakeChatwoot:
    def __init__(self):
        self.emails = []      # (to, filename, cc, has_pdf)
        self.teams = []       # assigned team ids
        self.merged = []
        self.notes = []
        self.convs = []       # created forwarding conversations

    async def get_conversation_messages(self, conv_id):
        return [{"message_type": 0, "content": "Hi, we'd love to collaborate with Durian",
                 "created_at": 1_700_000_000},
                {"message_type": 1, "content": "Could you share a bit more?",
                 "created_at": 1_700_000_100}]

    async def ensure_email_contact(self, inbox_id, email, name=""):
        self.contacts = getattr(self, "contacts", []) + [email]
        return 11, "src-1"

    async def create_conversation(self, source_id, inbox_id, contact_id, **kw):
        self.convs.append((inbox_id, source_id))
        self.conv_attrs = kw.get("custom_attributes")
        return 999

    async def send_email_with_attachment(self, conv_id, content, to_emails, filename,
                                         data, ctype, cc_emails=None):
        self.emails.append((to_emails, filename, cc_emails, data[:4] == b"%PDF", content))
        return {"id": 1}

    async def find_team_id(self, name):
        return {"Marketing /Advertising": 3, "Collaboration Request": 10}.get(name)

    async def assign_team(self, conv_id, team_id):
        self.teams.append(team_id)

    async def merge_custom_attributes(self, conv_id, attrs):
        self.merged.append(attrs)

    async def post_private_note(self, conv_id, content):
        self.notes.append(content)


_PF_RULES = {"categories": {
    "marketing_advertising": {"display_name": "Marketing / Advertising Enquiry",
                              "forward_to": "shilpa@durian.in", "cc": ["mkt@durian.in"],
                              "team": "Marketing /Advertising"},
    "collaboration_request": {"display_name": "Collaboration Request",
                              "forward_to": "snehal@durian.in", "cc": [],
                              "team": "Collaboration Request"},
    "career_job_enquiry": {"display_name": "Career / Job Enquiry",
                           "forward_to": "hrcoordinator@durian.in", "cc": ["hr@durian.in"]},
    "complaint": {"display_name": "Complaint", "forward_to": "customersupport@durian.in",
                  "cc": ["Jeevan.jyoti@durian.in"]},
}}


class _PFFakeClassifier:
    @staticmethod
    def get_routing_rules(force=False):
        return _PF_RULES


def _pf_setup(monkeypatch, enabled=True):
    import os
    import partnership_forward as pf
    os.environ.pop("LOCAL_FORWARD_OVERRIDE", None)   # .env sets it locally; prod unset
    fake = _PFFakeChatwoot()
    monkeypatch.setattr(pf, "chatwoot", fake)
    monkeypatch.setattr(pf, "classifier", _PFFakeClassifier())
    monkeypatch.setattr(pf.config, "PARTNERSHIP_FORWARD_ENABLED", enabled)
    monkeypatch.setattr(pf.config, "PARTNERSHIP_FORWARD_INBOX_ID", 7)
    monkeypatch.setattr(pf.config, "CHATWOOT_PUBLIC_URL", "https://orm.durianos.in")
    monkeypatch.setattr(pf.config, "CHATWOOT_ACCOUNT_ID", 1)
    return pf, fake


def test_partnership_build_pdf_is_pdf():
    import partnership_forward as pf
    conv = {"meta": {"sender": {"name": "Riya Sharma"}}}
    data = pf.build_pdf(conv, "instagram", "Collaboration Request",
                        [{"message_type": 0, "content": "collab?", "created_at": 1_700_000_000}])
    assert isinstance(data, (bytes, bytearray)) and data[:4] == b"%PDF"


def test_partnership_run_forwards_and_assigns_team(monkeypatch):
    import asyncio
    pf, fake = _pf_setup(monkeypatch)
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "Riya"}}}
    res = asyncio.run(pf.run(55, conv, "collaboration_request", "instagram"))
    assert res["forwarded"] and res["team"] == "Collaboration Request"
    # emailed the category recipient with a PDF; cc empty here
    assert fake.emails and fake.emails[0][0] == "snehal@durian.in"
    assert fake.emails[0][1].endswith(".pdf") and fake.emails[0][3] is True
    # the ORM link is in the body
    assert "orm.durianos.in/app/accounts/1/conversations/55" in fake.emails[0][4]
    assert fake.teams == [10]                       # Collaboration Request team id
    # the thread's contact is the team it went to, never the old placeholder;
    # the thread is marked internal (staff replies stay with the team)
    assert fake.contacts == ["snehal@durian.in"]
    assert fake.conv_attrs == {"orm_forward_thread": "collaboration_request"}
    assert fake.merged and fake.merged[0]["partnership_forwarded"] == "collaboration_request"
    assert fake.notes


def test_partnership_run_marketing_cc_and_team(monkeypatch):
    import asyncio
    pf, fake = _pf_setup(monkeypatch)
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "Agency X"}}}
    res = asyncio.run(pf.run(60, conv, "marketing_advertising", "facebook"))
    assert res["forwarded"] and fake.emails[0][0] == "shilpa@durian.in"
    assert fake.emails[0][2] == "mkt@durian.in"     # cc joined
    assert fake.teams == [3]


def test_legal_forward_uses_the_email_rule_with_bcc_and_files(monkeypatch):
    import asyncio
    pf, fake = _pf_setup(monkeypatch)
    rules = {"categories": {**_PF_RULES["categories"], "legal_complaint": {
        "display_name": "Legal Complaint", "forward_to": "escalation@example.com",
        "cc": ["support@example.com"], "bcc": ["head@example.com"]}}}
    monkeypatch.setattr(pf.classifier, "get_routing_rules", lambda force=False: rules)
    got = {}

    async def send(conv_id, content, to_emails, files, cc_emails=None, bcc_emails=None):
        got.update(to=to_emails, cc=cc_emails, bcc=bcc_emails, body=content,
                   names=[f[0] for f in files])

    async def download(url):
        return b"%PDF-1.4", "application/pdf"
    monkeypatch.setattr(fake, "send_email_with_attachments", send, raising=False)
    monkeypatch.setattr(pf.document_extractor, "_download", download)
    # an earlier complaint from this chat doesn't hold the legal notice back
    conv = {"custom_attributes": {"partnership_forwarded": "complaint",
                                  "partnership_forwarded_at": pf._now_iso()},
            "meta": {"sender": {"name": "Ravi Kumar"}}}
    res = asyncio.run(pf.run(5, conv, pf.LEGAL_CATEGORY, "whatsapp", details="repair in 15 days",
                             attachments=[{"data_url": "https://x.example/r/Legal%20Notice.pdf"}]))
    assert res["forwarded"] and (got["to"], got["cc"], got["bcc"]) == (
        "escalation@example.com", "support@example.com", "head@example.com")
    assert got["names"] == ["durian-conversation-5.pdf", "Legal Notice.pdf"]
    assert "treat it as urgent" in got["body"] and "1 attached" in got["body"]
    assert fake.convs[0][1] == "legalfwd_5" and "bcc head@example.com" in fake.notes[0]
    conv["custom_attributes"]["partnership_forwarded"] = pf.LEGAL_CATEGORY
    assert asyncio.run(pf.run(5, conv, pf.LEGAL_CATEGORY, "whatsapp"))["reason"] == \
        "already_forwarded"


def test_partnership_run_idempotent_disabled_and_bad_category(monkeypatch):
    import asyncio
    pf, fake = _pf_setup(monkeypatch)
    # already forwarded → nothing
    assert asyncio.run(pf.run(1, {"custom_attributes": {"partnership_forwarded": "x"}},
                              "collaboration_request", "instagram"))["reason"] == "already_forwarded"
    assert not fake.emails
    # forwarded moments ago by another turn of the same chat: the copy this
    # turn holds has no flag yet, the live conversation does (ISS-983)
    async def live(conv_id):
        return {"custom_attributes": {"partnership_forwarded": "marketing_advertising"}}
    monkeypatch.setattr(fake, "get_conversation", live, raising=False)
    assert asyncio.run(pf.run(1, {"custom_attributes": {}}, "marketing_advertising",
                              "whatsapp"))["reason"] == "already_forwarded"
    assert not fake.emails
    monkeypatch.delattr(fake, "get_conversation")
    # not a partnership category
    assert asyncio.run(pf.run(1, {"custom_attributes": {}}, "product_enquiry",
                              "instagram"))["reason"] == "category_not_forwardable"
    # disabled flag
    pf2, fake2 = _pf_setup(monkeypatch, enabled=False)
    assert asyncio.run(pf2.run(1, {"custom_attributes": {}}, "collaboration_request",
                               "instagram"))["reason"] == "disabled"
    assert not fake2.emails


def test_job_enquiry_is_emailed_to_hr_with_details(monkeypatch):
    """IG/FB/WhatsApp job seekers reach HR by email (convs 9847 / 10941 were
    only assigned an ORM team), and the candidate is told where to send a CV."""
    import asyncio
    import social_agent as sa
    pf, fake = _pf_setup(monkeypatch, enabled=False)        # partnership flag off …
    monkeypatch.setattr(pf.config, "JOB_HR_FORWARD_ENABLED", True)   # … job forward on
    conv = {"custom_attributes": {"partnership_forwarded": "collaboration_request"},
            "meta": {"sender": {"name": "Nidhi"}}}
    res = asyncio.run(pf.run(77, conv, pf.JOB_CATEGORY, "whatsapp",
                             details="showroom sales, 3 yrs, Pune · 9876543210"))
    assert res["forwarded"] and res["recipient"] == "hrcoordinator@durian.in"
    to, _fname, cc, _pdf, body = fake.emails[0][:5]
    assert to == "hrcoordinator@durian.in" and cc == "hr@durian.in"
    assert "Details shared: showroom sales, 3 yrs, Pune · 9876543210" in body
    # once per job enquiry
    conv["custom_attributes"]["partnership_forwarded"] = pf.JOB_CATEGORY
    assert asyncio.run(pf.run(77, conv, pf.JOB_CATEGORY, "whatsapp"))["reason"] == "already_forwarded"
    monkeypatch.setattr(pf.config, "JOB_HR_FORWARD_ENABLED", False)
    assert asyncio.run(pf.run(78, {"custom_attributes": {}}, pf.JOB_CATEGORY,
                              "instagram"))["reason"] == "disabled"
    line = sa._job_hr_line("hrcoordinator@durian.in")
    assert "HR team" in line and "hrcoordinator@durian.in" in line


def test_complaint_is_emailed_to_customer_support(monkeypatch):
    """ISS-391 / conv 11680: 'please arrange repair' only reached an ORM team —
    a complaint / service request is now emailed to customer support too."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    pf, fake = _pf_setup(monkeypatch, enabled=False)       # partnership flag off
    monkeypatch.setattr(pf.config, "COMPLAINT_SUPPORT_FORWARD_ENABLED", True)
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "Ravi"}}}
    res = asyncio.run(pf.run(11680, conv, pf.COMPLAINT_CATEGORY, "whatsapp",
                             details="door not closing properly, repair needed · 9876543210"))
    assert res["forwarded"] and res["recipient"] == "customersupport@durian.in"
    to, _fname, cc, _pdf, body = fake.emails[0][:5]
    assert to == "customersupport@durian.in" and cc == "Jeevan.jyoti@durian.in"
    assert body.startswith("Dear Customer Support Team,")
    assert "complaint / service request on WhatsApp" in body
    assert "door not closing properly" in body and "arrange the service" in body
    # same complaint again within the window → not re-emailed …
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    conv["custom_attributes"] = {"partnership_forwarded": "complaint",
                                 "partnership_forwarded_at": recent}
    assert asyncio.run(pf.run(11680, conv, pf.COMPLAINT_CATEGORY,
                              "whatsapp"))["reason"] == "already_forwarded"
    # … a new complaint weeks later is
    conv["custom_attributes"]["partnership_forwarded_at"] = \
        (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    assert asyncio.run(pf.run(11680, conv, pf.COMPLAINT_CATEGORY, "whatsapp"))["forwarded"]
    # an earlier pitch forward doesn't block a complaint
    conv["custom_attributes"] = {"partnership_forwarded": "collaboration_request",
                                 "partnership_forwarded_at": recent}
    assert asyncio.run(pf.run(11680, conv, pf.COMPLAINT_CATEGORY, "whatsapp"))["forwarded"]
    monkeypatch.setattr(pf.config, "COMPLAINT_SUPPORT_FORWARD_ENABLED", False)
    assert asyncio.run(pf.run(1, {"custom_attributes": {}}, pf.COMPLAINT_CATEGORY,
                              "whatsapp"))["reason"] == "disabled"


def test_partnership_skill_refuses_complaints(monkeypatch):
    import asyncio
    called = []

    async def fake_run(*a, **k):
        called.append(a)
        return {"forwarded": True}
    monkeypatch.setattr(sa.partnership_forward, "run", fake_run)
    handler = sa.SKILLS["forward_partnership_enquiry"]["handler"]
    ctx = {"conv_id": 1, "conv": {}, "channel": "instagram"}
    res = asyncio.run(handler(ctx, category="complaint"))
    assert res["forwarded"] is False and not called


def test_partnership_skill_sets_escalate_and_keep_team(monkeypatch):
    import asyncio
    async def fake_run(conv_id, conv, category, channel):
        return {"forwarded": True, "team": "Marketing /Advertising",
                "display": "Marketing / Advertising Enquiry", "recipient": "shilpa@durian.in"}
    monkeypatch.setattr(sa.partnership_forward, "run", fake_run)
    ctx = {"conv_id": 5, "conv": {}, "channel": "instagram"}
    res = asyncio.run(sa._sk_forward_partnership(ctx, category="marketing_advertising",
                                                 customer_message="Shared with our team!"))
    assert res["forwarded"] and ctx["keep_team"] is True
    assert ctx["escalate"]["customer_message"] == "Shared with our team!"
    assert "Marketing /Advertising" in ctx["escalate"]["reason"]


def test_partnership_skill_hidden_until_enabled(monkeypatch):
    monkeypatch.setattr(sa.config, "PARTNERSHIP_FORWARD_ENABLED", False)
    names_off = {t["name"] for t in sa.tools_for_responses("dm")}
    assert "forward_partnership_enquiry" not in names_off
    monkeypatch.setattr(sa.config, "PARTNERSHIP_FORWARD_ENABLED", True)
    names_on = {t["name"] for t in sa.tools_for_responses("dm")}
    assert "forward_partnership_enquiry" in names_on


def test_norm_team_matches_whitespace_and_case():
    import chatwoot
    assert chatwoot._norm_team("Marketing /Advertising") == chatwoot._norm_team("marketing  /advertising ")



# --- Offers scoped by vertical -------------------------------------------------

def _offer(caption, verticals, tags=None):
    return {"active": True, "image_url": "http://x/img.png", "caption": caption,
            "verticals": verticals, "tags": tags or [], "link": ""}


def test_offer_in_vertical():
    assert sa._offer_in_vertical(_offer("x", []), "fhc")             # empty = universal
    assert sa._offer_in_vertical(_offer("x", ["fhc"]), "fhc")
    assert not sa._offer_in_vertical(_offer("x", ["furniture"]), "fhc")
    assert sa._offer_in_vertical(_offer("x", ["Furniture"]), "furniture")   # case-insensitive
    assert sa._offer_in_vertical(_offer("x", ["", "fhc"]), "fhc")    # blank entries ignored


class _OfferFakeChatwoot:
    def __init__(self, offers):
        self._offers = offers
        self.sent = []

    async def get_offers(self):
        return self._offers

    async def send_offer_message(self, conv_id, caption, image_url, link=""):
        self.sent.append(caption)
        return {"id": 1}

    async def merge_custom_attributes(self, conv_id, attrs):
        pass


def test_share_offer_scopes_to_vertical(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa.config, "OFFERS_ENABLED", True)
    offers = [_offer("Furniture sale", ["furniture"]),
              _offer("FHC studio offer", ["fhc"]),
              _offer("Universal offer", [])]

    # FHC chat → never the furniture-only offer (gets the fhc or universal one)
    fake = _OfferFakeChatwoot(offers)
    monkeypatch.setattr(sa, "chatwoot", fake)
    ctx = {"conv": {"custom_attributes": {}}, "conv_id": 1, "vertical": "fhc", "profile": {}}
    res = asyncio.run(sa._sk_share_offer(ctx))
    assert res["sent"] and "Furniture sale" not in fake.sent[0]

    # Furniture chat → the furniture offer is eligible again
    fake2 = _OfferFakeChatwoot(offers)
    monkeypatch.setattr(sa, "chatwoot", fake2)
    ctx2 = {"conv": {"custom_attributes": {}}, "conv_id": 2, "vertical": "furniture", "profile": {}}
    asyncio.run(sa._sk_share_offer(ctx2))
    assert fake2.sent and fake2.sent[0] == "Furniture sale"

    # A vertical with no matching/universal offer → nothing sent
    fake3 = _OfferFakeChatwoot([_offer("Furniture sale", ["furniture"])])
    monkeypatch.setattr(sa, "chatwoot", fake3)
    ctx3 = {"conv": {"custom_attributes": {}}, "conv_id": 3, "vertical": "fhc", "profile": {}}
    res3 = asyncio.run(sa._sk_share_offer(ctx3))
    assert not res3["sent"] and not fake3.sent


# --- search_products: a NAMED product is searched by name (conv 10241) ---------
# The agent searched "recliner" for "glass table and Quinn recliner", Quinn was
# not in that top 6, and it told the customer Quinn didn't exist.

_QUINN_MSG = ("I had sent a text on insta for a glass table and Quinn recliner... "
              "can I know the price")
_QUINN = {"title": "Quinn", "category": "Reclining Sofas", "selling_price": 51840,
          "mrp": 115200, "url": "https://www.durian.in/product/quinn"}
_VIVIAN = {"title": "Vivian", "category": "Reclining Sofas", "selling_price": 108000,
           "mrp": 216000, "url": "https://www.durian.in/product/vivian"}
_JESSICA = {"title": "Jessica", "category": "Coffee & Center Tables",
            "selling_price": 15120, "mrp": 43200,
            "url": "https://www.durian.in/product/jessica"}


def _named_search(monkeypatch, results):
    import website_search as ws
    calls = []

    async def fake(query, rows=4, sort="", min_price=None, max_price=None):
        calls.append(query)
        return list(results.get(query.lower(), []))
    monkeypatch.setattr(ws, "search", fake)
    return calls


class _LabelChatwoot:
    def __init__(self):
        self.labels = []

    async def add_label(self, cid, label):
        self.labels.append((cid, label))


def test_family_matches_by_kind():
    import product_catalog as pc
    assert pc.family_matches("QUINN", "recliner")
    assert pc.family_matches("QUINN", "recliners")
    assert pc.family_matches("QUINN", "sofa")
    assert not pc.family_matches("QUINN", "glass table")


def test_search_products_adds_dropped_name(monkeypatch):
    import asyncio
    calls = _named_search(monkeypatch, {"recliner": [_VIVIAN], "quinn": [_QUINN]})
    handler = sa.SKILLS["search_products"]["handler"]
    ctx = {"incoming_all": ["Hey", _QUINN_MSG]}
    out = asyncio.run(handler(ctx, query="recliner"))
    assert calls == ["recliner", "Quinn"]
    assert [p["title"] for p in out["products"]] == ["Quinn", "Vivian"]
    assert out["products"][0]["price"] == "₹51,840"
    assert "note" not in out
    # looked up once per turn, not on every later search
    asyncio.run(handler(ctx, query="recliner"))
    assert calls.count("Quinn") == 1


def test_search_products_reminds_when_query_is_other_kind(monkeypatch):
    import asyncio
    calls = _named_search(monkeypatch, {"glass table": [_JESSICA]})
    handler = sa.SKILLS["search_products"]["handler"]
    out = asyncio.run(handler({"incoming_all": [_QUINN_MSG]}, query="glass table"))
    assert calls == ["glass table"]
    assert [p["title"] for p in out["products"]] == ["Jessica"]
    assert "also named Quinn" in out["note"]


def test_search_products_named_not_listed_captures_lead(monkeypatch):
    import asyncio
    _named_search(monkeypatch, {"recliner": [_VIVIAN]})
    cw = _LabelChatwoot()
    monkeypatch.setattr(sa, "chatwoot", cw)
    handler = sa.SKILLS["search_products"]["handler"]
    out = asyncio.run(handler({"incoming_all": [_QUINN_MSG], "conv_id": 7},
                              query="recliner"))
    assert [p["title"] for p in out["products"]] == ["Vivian"]
    assert "not listed online" in out["note"]
    assert "do NOT say we don't have it" in out["note"]
    assert cw.labels == [(7, "product-check")]


def test_search_products_name_in_query_but_unlisted(monkeypatch):
    import asyncio
    calls = _named_search(monkeypatch, {})
    cw = _LabelChatwoot()
    monkeypatch.setattr(sa, "chatwoot", cw)
    handler = sa.SKILLS["search_products"]["handler"]
    out = asyncio.run(handler({"incoming_all": [_QUINN_MSG], "conv_id": 7},
                              query="Quinn recliner"))
    assert calls == ["Quinn recliner", "Quinn"]
    assert out["products"] == [] and "not listed online" in out["note"]
    assert "try different words" not in out["note"]


def test_search_products_generic_ask_unchanged(monkeypatch):
    import asyncio
    calls = _named_search(monkeypatch, {"sofa": [_VIVIAN]})
    handler = sa.SKILLS["search_products"]["handler"]
    out = asyncio.run(handler({"incoming_all": ["hi do you have a 3 seater sofa in grey"]},
                              query="sofa"))
    assert calls == ["sofa"]
    assert [p["title"] for p in out["products"]] == ["Vivian"] and "note" not in out


# --- Comment + B2B handoff fixes (convs 9978, 9979, 9996, 10009, 10011, 10110) ---

def test_comment_toolset_uses_narrow_escalate_description():
    comment = {t["name"]: t for t in sa.tools_for_responses("comment")}
    assert set(comment) == {"escalate_to_human", "finish"}
    desc = comment["escalate_to_human"]["description"]
    assert "NEVER for a price or product" in desc and "store / location" in desc
    assert "written for you" in desc and "ignore" in desc
    assert "price negotiation" not in desc             # the DM trigger list is gone
    dm = {t["name"]: t for t in sa.tools_for_responses("")}
    assert "price negotiation" in dm["escalate_to_human"]["description"]


def test_comment_prompt_covers_location_objection_offtopic():
    from datetime import datetime
    p = sa._comment_prompt("durianfurniture_official", "furniture", datetime(2026, 10, 19),
                           "P", "T", post_caption="Franceska dining table")
    for case in ("STORE / LOCATION ask", "PRICE / VALUE OBJECTION", "OFF-TOPIC, UNRELATED or MEANINGLESS"):
        assert case in p
    assert "never says a request was escalated, forwarded, reviewed" in p
    assert "NEVER for a price, location, product" in p


def test_dm_prompt_captures_business_leads_before_handoff():
    from datetime import datetime
    p = sa._system_prompt(surface="dm", inbox="durianforhome", vertical="furniture",
                          now=datetime(2026, 10, 19), profile_block="P", templates="T",
                          n_customer_msgs=1)
    assert "BUSINESS LEADS" in p and "CAPTURE it before any handoff" in p
    assert "line=furniture" in p
    assert "dealer / \\\nfranchise; bulk / B2B / projects" not in p
    esc = sa.SKILLS["escalate_to_human"]["description"]
    assert "ONLY after register_enquiry" in esc and "category" in esc


def test_comment_violation_blocks_escalation_and_refund_talk():
    bad = ["We've escalated your refund request to our team.",
           "We will process your refund soon.", "You'll get your money back."]
    for reply in bad:
        assert "escalation / refund" in sa.comment_violation(reply), reply
    for ok in (sa._COMMENT_HANDOFF_LINE,
               "We'd love to help — please DM us to know more about our stores near you.",
               "We hear you! Please DM us so we can suggest options that suit your budget."):
        assert sa.comment_violation(ok) == "", ok


def test_handoff_pending_needs_label_and_stamp():
    stamp = {sa._HANDOFF_SENT_ATTR: "2026-10-15T12:40:00+05:30"}
    assert sa._handoff_pending({"labels": ["agent-needed"], "custom_attributes": stamp})
    assert not sa._handoff_pending({"labels": [], "custom_attributes": stamp})   # resolved
    assert not sa._handoff_pending({"labels": ["agent-needed"], "custom_attributes": {}})
    routed = {**stamp, sa._HANDOFF_ROUTED_ATTR: True}       # routed: no label needed
    assert sa._handoff_pending({"labels": [], "custom_attributes": routed})
    assert not sa._handoff_pending({"labels": [], "custom_attributes":
                                    {sa._HANDOFF_ROUTED_ATTR: True}})


# Full agent turns with a scripted model (no live LLM).

class _TurnChatwoot:
    def __init__(self, msgs=None, inbox_name="durianfurniture_official", teams=None):
        self.msgs = msgs or []
        self.public, self.private, self.labels, self.attrs = [], [], [], {}
        self.inbox_name, self.teams, self.team = inbox_name, teams or {}, None

    async def get_inbox_name(self, inbox_id):
        return self.inbox_name

    async def find_team_id(self, name):
        return self.teams.get(name)

    async def get_conversation_messages_raw(self, conv_id):
        return self.msgs

    async def merge_custom_attributes(self, conv_id, attrs):
        self.attrs.update(attrs)

    async def add_label(self, conv_id, label):
        self.labels.append(label)

    async def create_message(self, conv_id, content, message_type="outgoing",
                             private=False, content_attributes=None):
        (self.private if private else self.public).append(
            {"content": content, "attrs": content_attributes or {}})
        return {"id": 1}

    async def post_private_note(self, conv_id, content):
        self.private.append({"content": content, "attrs": {}})

    async def assign_team(self, conv_id, team_id):
        self.team = team_id


def _scripted_turn(monkeypatch, calls, *, surface="comment", latest="Price",
                   conv_extra=None, channel="instagram",
                   inbox_name="durianfurniture_official", teams=None,
                   understood=None, during=None):
    """Run one real _handle_locked turn where the model makes `calls`
    ([(tool_name, args), ...]) in its first response."""
    import asyncio
    import json as _json
    from types import SimpleNamespace as NS
    cw = _TurnChatwoot([{"id": 7, "message_type": 0, "content": latest, "created_at": 0}],
                       inbox_name=inbox_name, teams=teams)
    monkeypatch.setattr(sa, "chatwoot", cw)
    monkeypatch.setattr(sa.config, "SOCIAL_AUTO_SEND_ENABLED", True)
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_HANDOFF_TEAM_ID", 0)

    async def _none(*a, **k):
        return None

    async def _empty(*a, **k):
        return ""
    for name in ("load", "soft_link", "crm_lookup", "save"):
        monkeypatch.setattr(sa.profile_mod, name, _none)
    monkeypatch.setattr(sa.profile_mod, "prior_transcript", _empty)
    monkeypatch.setattr(sa, "_templates_block", _empty)
    responses = [NS(output=[NS(type="function_call", name=n, arguments=_json.dumps(a),
                               call_id=f"c{i}") for i, (n, a) in enumerate(calls)],
                    output_text="")]

    cw.llm_calls = []

    async def fake_llm(**kw):
        cw.llm_calls.append(kw)
        if during and len(cw.llm_calls) == 1:
            during(cw)                  # e.g. the customer writes mid-turn
        return responses.pop(0) if responses else NS(output=[], output_text="")
    monkeypatch.setattr(sa, "_responses_with_retry", fake_llm)
    if understood is not None:
        monkeypatch.setattr(sa.config, "SOCIAL_SCOPE_GATE_ENABLED", True)

        async def fake_understand(new_texts, earlier):
            return understood
        monkeypatch.setattr(sa, "_understand", fake_understand)
    sa._last_handled_msgid.pop(77, None)
    conv = {"id": 77, "inbox_id": 16, "labels": [],
            "meta": {"sender": {"id": 5, "name": "Fatima"}, "channel": "Instagram"},
            "custom_attributes": {}, "additional_attributes": {}}
    conv.update(conv_extra or {})
    res = asyncio.run(sa._handle_locked(conv, 77, channel, surface, latest, 7))
    return res, cw


def test_comment_silent_escalation_now_sends_dm_invite(monkeypatch):
    # convs 10009 / 10011: "Price" handed over with no customer_message → silence
    res, cw = _scripted_turn(monkeypatch, [("escalate_to_human", {"reason": "price ask"})])
    assert res["handled"] == "agent_escalated"
    assert [m["content"] for m in cw.public] == [sa._COMMENT_HANDOFF_LINE]
    assert "agent-needed" in cw.labels                    # still flagged for a look
    assert not any("without replying" in m["content"] for m in cw.private)


def test_comment_refund_promise_replaced_by_dm_invite(monkeypatch):
    # conv 9979: "We've escalated your refund request" must never go public
    res, cw = _scripted_turn(monkeypatch, [("escalate_to_human", {
        "reason": "refund", "customer_message":
            "We've escalated your refund request to our team."})],
        latest="RETURN ALL MY MONEY")
    assert [m["content"] for m in cw.public] == [sa._COMMENT_HANDOFF_LINE]


def test_comment_no_reply_still_gets_dm_invite(monkeypatch):
    res, cw = _scripted_turn(monkeypatch, [])       # model says nothing at all
    assert res["handled"] == "agent_no_reply_dm_invite"
    assert [m["content"] for m in cw.public] == [sa._COMMENT_HANDOFF_LINE]


def test_dm_handoff_line_sent_once_then_not_repeated(monkeypatch):
    # conv 10110: "we're forwarding your enquiry" went out on five turns
    esc = [("escalate_to_human", {"reason": "B2B lead: Kanpur showroom supply",
                                  "customer_message": "Thank you — our team will be in touch."})]
    _, first = _scripted_turn(monkeypatch, esc, surface="", latest="yes")
    assert [m["content"] for m in first.public] == ["Thank you — our team will be in touch."]
    assert sa._HANDOFF_SENT_ATTR in first.attrs
    _, again = _scripted_turn(monkeypatch, esc, surface="", latest="ok please do",
                              conv_extra={"labels": ["agent-needed"],
                                          "custom_attributes": dict(first.attrs)})
    assert again.public == []                              # not re-announced
    note = [m for m in again.private if "without replying" in m["content"]]
    assert note and note[0]["attrs"]["ai_trace"]           # reason recorded, not lost
    assert any(s.get("label") == "Handoff already pending"
               for s in note[0]["attrs"]["ai_trace"])


def test_dm_silent_no_reply_leaves_reasoning_note(monkeypatch):
    res, cw = _scripted_turn(monkeypatch, [], surface="", latest="hmm")
    assert res["handled"] == "agent_no_reply" and cw.public == []
    assert any("without replying" in m["content"] and m["attrs"].get("ai_trace")
               for m in cw.private)


# --- Honest, routed hand-overs (convs 10472, 10460, 10507, 10505) -------------

_TEAMS = {"complaint": 4, "career/job enquiry": 1, "legal complaint": 2,
          "full home customization  (enquiry & complaints)": 13,
          "project/bulk order": 12, "existing order enquiry": 8}


class _AttrChatwoot:
    def __init__(self):
        self.attrs = {}

    async def merge_custom_attributes(self, cid, attrs):
        self.attrs.update(attrs)


def _esc_ctx(surface="", incoming=None, phone=None, ca=None):
    prof = {"identity": {"phone": {"value": phone}}} if phone else {}
    return {"conv": {"custom_attributes": dict(ca or {})}, "conv_id": 3,
            "surface": surface, "profile": prof, "incoming_all": incoming or [],
            "escalate": None}


def test_complaint_handoff_asks_for_details_once(monkeypatch):
    import asyncio
    cw = _AttrChatwoot()
    monkeypatch.setattr(sa, "chatwoot", cw)
    h = sa.SKILLS["escalate_to_human"]["handler"]
    ctx = _esc_ctx(incoming=["One of the worst post purchase service"])
    r = asyncio.run(h(ctx, category="complaint", reason="post-purchase service"))
    assert r["escalated"] is False and ctx["escalate"] is None
    assert "their contact number" in r["missing"] and len(r["missing"]) == 2
    assert "Do NOT say anything was shared" in r["note"]
    assert cw.attrs[sa._DETAILS_ASKED_ATTR] == "complaint"
    # their next message (a new turn): asked once already → a customer who
    # won't share still gets handed over
    nxt = _esc_ctx(incoming=["just call me back"], ca=ctx["conv"]["custom_attributes"])
    r2 = asyncio.run(h(nxt, category="complaint", reason="post-purchase service"))
    assert r2["escalated"] is True and nxt["escalate"]["category"] == "complaint"


def test_complaint_handoff_passes_with_phone_and_details(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa, "chatwoot", _AttrChatwoot())
    h = sa.SKILLS["escalate_to_human"]["handler"]
    ctx = _esc_ctx(incoming=["sofa leg broke, order 45812 from Pune. 9876543210"])
    r = asyncio.run(h(ctx, category="complaint", reason="broken sofa",
                      details="Benjamin sofa leg broke, order 45812, Pune"))
    assert r["escalated"] is True


def test_whatsapp_job_handoff_uses_known_number(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa, "chatwoot", _AttrChatwoot())
    h = sa.SKILLS["escalate_to_human"]["handler"]
    ctx = _esc_ctx(phone="9999923147")
    r = asyncio.run(h(ctx, category="job", reason="job seeker",
                      details="site supervisor, 6 years, Bhopal"))
    assert r["escalated"] is True


def test_business_lead_handoff_needs_registration(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa, "chatwoot", _AttrChatwoot())
    h = sa.SKILLS["escalate_to_human"]["handler"]
    r = asyncio.run(h(_esc_ctx(), category="bulk", reason="wholesale"))
    assert r["escalated"] is False and "register_enquiry" in r["note"]
    r2 = asyncio.run(h(_esc_ctx(ca={"crm_deal_id": "D1"}), category="bulk", reason="wholesale"))
    assert r2["escalated"] is True


def test_comment_handoff_is_never_gated(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa, "chatwoot", _AttrChatwoot())
    h = sa.SKILLS["escalate_to_human"]["handler"]
    r = asyncio.run(h(_esc_ctx(surface="comment"), category="complaint", reason="x"))
    assert r["escalated"] is True


def test_unbacked_claims_are_caught():
    for claim in ["We've shared your complaint with our customer support team.",
                  "A teammate will review this conversation and assist further.",
                  "Our team will review this and get back to you shortly.",
                  "We've shared your request with the concerned team, who will get back to you here.",
                  "We're forwarding your wholesale enquiry to our team for assistance."]:
        assert sa.unbacked_claim(claim), claim
        assert sa.comment_violation(claim), claim
    for fine in ["Please share your contact number and city.",
                 sa._COMMENT_HANDOFF_LINE, sa._COMMENT_COMPLAINT_LINE,
                 "We'd love to help — please DM us to know more about our stores near you."]:
        assert not sa.unbacked_claim(fine), fine


def test_dm_reply_with_claim_is_held_unless_routed():
    claim = "We've shared your complaint with our customer support team."
    hold, _ = sa.hold_reason(claim, surface="", prof={}, sources=claim)
    assert "nothing was routed" in hold
    for kw in ({"routed": True}, {"wrote_this_turn": True}):
        hold, _ = sa.hold_reason(claim, surface="", prof={}, sources=claim, **kw)
        assert "nothing was routed" not in hold


def test_other_handoff_line_drops_model_claims():
    assert sa._handoff_line("other", "", False, "We've shared your request with the team.") \
        == sa._DM_OTHER_LINE
    assert sa._handoff_line("other", "", False, "Thank you, one moment.") == "Thank you, one moment."
    assert sa._handoff_line("job", "", True).startswith("Thank you for your interest in working")


def _esc_call(category, **extra):
    return ("escalate_to_human", {"category": category, "reason": category, **extra})


def test_turn_dm_complaint_routes_to_support_team(monkeypatch):
    # conv 10472 done right: details in hand → routed to the complaint team, and
    # only THEN told it was passed on
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("complaint", details="dining table top cracked, invoice 7781, Noida",
                                phone="9876543210")],
        surface="", latest="invoice 7781, table top cracked, 9876543210",
        inbox_name="durianforhome", teams=_TEAMS)
    assert res["team"] == "complaint" and cw.team == 4
    assert [m["content"] for m in cw.public] == [sa._DM_HANDOFF_LINES["complaint"][1]]


def test_turn_whatsapp_job_goes_to_career_team(monkeypatch):
    # conv 10505: "Carpenter or site supervisor required ?"
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("job", details="site supervisor, 5 years, Indore")],
        surface="", latest="Carpenter or site supervisor required ?", channel="whatsapp",
        inbox_name="Whatsapp FHC", teams=_TEAMS,
        conv_extra={"meta": {"sender": {"id": 5, "name": "Aslam",
                                        "phone_number": "+919999923147"},
                             "channel": "Whatsapp"}})
    assert res["team"] == "career/job enquiry" and cw.team == 1
    sent = cw.public[0]["content"]
    assert "working with Durian" in sent and "shared your request" not in sent


def test_routed_dm_handoff_is_not_flagged_agent_needed(monkeypatch):
    # ISS-379 / conv 12912: the job seeker was answered and the conversation sat
    # with the career team, yet agent-needed was still added.
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("job", details="product design intern, Hyderabad",
                                phone="9876543210")],
        surface="", latest="I'm in Hyderabad", channel="website",
        inbox_name="Furniture Bot", teams=_TEAMS)
    assert res["team"] == "career/job enquiry" and cw.public
    assert not [l for l in cw.labels if l.startswith("agent-needed")]
    assert cw.attrs.get(sa._HANDOFF_ROUTED_ATTR) is True
    # the next "ok" does not re-announce the hand-over, even with no label on
    _, again = _scripted_turn(
        monkeypatch, [_esc_call("job", details="product design intern, Hyderabad",
                                phone="9876543210")],
        surface="", latest="ok", channel="website", inbox_name="Furniture Bot",
        teams=_TEAMS, conv_extra={"custom_attributes": dict(cw.attrs)})
    assert again.public == []


def test_unrouted_or_comment_handoff_still_flagged(monkeypatch):
    # no team found → a person must pick it up
    _, cw = _scripted_turn(
        monkeypatch, [_esc_call("complaint", details="sofa fabric torn, order 551",
                                phone="9876543210")],
        surface="", latest="sofa fabric torn 9876543210", inbox_name="durianforhome",
        teams={})
    assert "agent-needed" in cw.labels and not cw.attrs.get(sa._HANDOFF_ROUTED_ATTR)
    # a public comment was only invited to DM → still flagged even when routed
    _, cw = _scripted_turn(monkeypatch, [_esc_call("complaint")],
                           latest="Poor quality and worst in service", teams=_TEAMS)
    assert "agent-needed" in cw.labels


def test_resolve_clears_routed_handoff_marker(monkeypatch):
    import asyncio
    import main

    class _CW:
        def __init__(self):
            self.attrs, self.removed = {}, []

        async def remove_label(self, cid, lbl):
            self.removed.append(lbl)

        async def merge_custom_attributes(self, cid, attrs):
            self.attrs.update(attrs)
    cw = _CW()
    monkeypatch.setattr(main, "chatwoot", cw)
    conv = {"id": 9, "status": "resolved", "labels": ["agent-needed-website"],
            "custom_attributes": {sa._HANDOFF_SENT_ATTR: "x", sa._HANDOFF_ROUTED_ATTR: True}}
    res = asyncio.run(main.handle_status_changed({"conversation": conv}))
    assert res["handled"] == "agent_needed_cleared"
    assert cw.removed == ["agent-needed-website"]          # website label now cleared too
    assert cw.attrs == {sa._HANDOFF_ROUTED_ATTR: None, sa._HANDOFF_SENT_ATTR: None}


def test_turn_whatsapp_repair_request_emails_customer_support(monkeypatch):
    # ISS-391 / conv 11680: "Door not closing properly… please arrange repair"
    sent = []

    async def fake_run(conv_id, conv, category, channel, details="", attachments=None):
        sent.append((category, channel, details))
        return {"forwarded": True, "recipient": "customersupport@durian.in"}
    monkeypatch.setattr(sa.partnership_forward, "run", fake_run)
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("complaint", details="door not closing properly, repair",
                                phone="9876543210")],
        surface="", latest="Please arrange repair", channel="whatsapp",
        inbox_name="Whatsapp Furniture", teams={})          # even with no ORM team
    assert sent and sent[0][0] == "complaint" and sent[0][1] == "whatsapp"
    assert "door not closing properly" in sent[0][2]
    # emailed = routed → the "we've passed this to customer support" line
    assert [m["content"] for m in cw.public] == [sa._DM_HANDOFF_LINES["complaint"][1]]


def test_after_sales_request_is_flagged_to_the_agent(monkeypatch):
    # conv 12162: "Recliner / Assembly / Video … how to fix mobile holder"
    import json as _json
    _, cw = _scripted_turn(
        monkeypatch, [], surface="", latest="How To Fixed Mobile Holder",
        channel="website", inbox_name="Furniture Bot",
        understood={"language": "english", "kind": "order_or_complaint",
                    "meaning": "Asking how to fit the mobile holder on their recliner."})
    sent = _json.dumps(cw.llm_calls, default=str)
    assert "the latest message(s) are about an existing order" in sent
    # an ordinary enquiry gets no such hint
    _, cw = _scripted_turn(
        monkeypatch, [], surface="", latest="recliner price?", channel="website",
        inbox_name="Furniture Bot",
        understood={"language": "english", "kind": "durian_enquiry",
                    "meaning": "Asking a recliner's price."})
    assert "the latest message(s) are about an existing order" not in _json.dumps(cw.llm_calls, default=str)


def test_dm_prompt_treats_assembly_help_as_service():
    from datetime import datetime
    p = sa._system_prompt(surface="dm", inbox="Furniture Bot", vertical="furniture",
                          now=datetime(2026, 11, 16), profile_block="P", templates="T",
                          n_customer_msgs=1)
    assert "SERVICE / AFTER-SALES help" in p and "never ask to register it" in p
    assert "assembly" in sa.SKILLS["escalate_to_human"]["description"]


def test_turn_whatsapp_complaint_raises_ticket_and_quotes_number(monkeypatch):
    # conv 12622: chairs delivered with missing / defective legs on WhatsApp
    calls = []

    async def fake_ticket(conv_id, conv, details, phone):
        calls.append((conv_id, details, phone))
        return {"ticket": {"id": "1"}, "number": "4521", "paused": False, "reused": False}

    async def no_forward(*a, **k):
        return {}
    monkeypatch.setattr(sa, "complaint_ticket_hook", fake_ticket)
    monkeypatch.setattr(sa.partnership_forward, "run", no_forward)
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("complaint", details="2 chair legs missing, 1 defective",
                                phone="9876543210")],
        surface="", latest="legs of two chairs missing", channel="whatsapp",
        inbox_name="Whatsapp Furniture", teams=_TEAMS)
    assert calls and calls[0][1] == "2 chair legs missing, 1 defective"
    assert cw.public[0]["content"].endswith("Your complaint reference number is #4521.")
    # a public comment never raises a ticket
    calls.clear()
    _scripted_turn(monkeypatch, [_esc_call("complaint")],
                   latest="Poor quality and worst in service", teams=_TEAMS)
    assert calls == []


def test_agent_complaint_ticket_reuse_and_contact(monkeypatch):
    import asyncio
    import main
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr(main.config, "COMPLAINT_AUTO_TICKET_ENABLED", True)
    monkeypatch.setattr(main.config, "SOCIAL_COMPLAINT_TICKET_ENABLED", True)
    seen = {}

    async def fake_create(conv_id, name, email, subject="", body="", **kw):
        seen.update(kw, name=name, email=email, body=body)
        return [], False, {"id": "77", "ticketNumber": "4521"}
    monkeypatch.setattr(main, "_maybe_create_complaint_ticket", fake_create)
    conv = {"meta": {"sender": {"id": 501, "name": "Ravi", "phone_number": "+919876543210"}},
            "custom_attributes": {}}
    out = asyncio.run(main._agent_complaint_ticket(12626, conv, "chair legs missing"))
    assert out["number"] == "4521" and not out["reused"]
    assert seen["sender_phone"] == "+919876543210" and seen["contact_id"] == 501
    assert seen["details"]["reason"] == "chair legs missing" and seen["email"] == ""
    # a ticket already raised in this chat this week is reused, not duplicated
    seen.clear()
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    conv["custom_attributes"] = {"zoho_tickets": [{"id": "77", "number": "4521",
                                                   "created_at": recent}]}
    out = asyncio.run(main._agent_complaint_ticket(12626, conv, "again"))
    assert out == {"ticket": None, "number": "4521", "paused": False, "reused": True}
    assert not seen
    # switched off → nothing
    monkeypatch.setattr(main.config, "SOCIAL_COMPLAINT_TICKET_ENABLED", False)
    conv["custom_attributes"] = {}
    assert asyncio.run(main._agent_complaint_ticket(1, conv, "x"))["number"] == ""
    assert not seen
    assert sa.complaint_ticket_hook is main._agent_complaint_ticket


def test_complaint_ticket_payload_carries_chat_contact(monkeypatch):
    import asyncio
    import main
    monkeypatch.setattr(main.config, "COMPLAINT_AUTO_TICKET_ENABLED", True)
    monkeypatch.setattr(main.config, "COMPLAINT_TICKET_OWNER_DESK_ID", "352")
    got = {}

    async def no_candidates(*a):
        return [], False

    async def ctx(conv_id):
        return [], {}

    class _CW:
        async def get_conversation(self, cid):
            return {"custom_attributes": {}}

    async def fake_create_ticket(payload, **kw):
        got["payload"], got["kw"] = payload, kw
        return {"id": "9", "ticketNumber": "4522"}

    async def surface(*a, **k):
        pass
    monkeypatch.setattr(main, "_gather_ticket_candidates", no_candidates)
    monkeypatch.setattr(main, "_ticket_context", ctx)
    monkeypatch.setattr(main, "chatwoot", _CW())
    monkeypatch.setattr(main.zoho, "create_ticket", fake_create_ticket)
    monkeypatch.setattr(main, "_surface_ticket_in_chatwoot", surface)
    _lines, paused, ticket = asyncio.run(main._maybe_create_complaint_ticket(
        12626, "Ravi", "", body="legs missing", sender_phone="+919876543210",
        contact_id=501, details={"phone": "+919876543210", "reason": "legs missing"}))
    sender = got["payload"]["conversation"]["meta"]["sender"]
    assert sender == {"name": "Ravi", "email": "", "phone_number": "+919876543210", "id": 501}
    assert got["kw"]["complaint_details"] == {"phone": "+919876543210", "reason": "legs missing"}
    assert got["kw"]["assignee_id"] == "352" and ticket["ticketNumber"] == "4522"


def test_asks_care_number():
    for t in ("Please provide customer care number", "toll free number?", "helpline no",
              "customer care", "support number pls", "contact number of durian"):
        assert sa.asks_care_number(t), t
    for t in ("my contact number is 9876543210", "price of sofa", "we have purchased sofa"):
        assert not sa.asks_care_number(t), t
    assert "1800 209 3242" in sa.care_line()


def test_care_number_sent_even_when_handoff_pending(monkeypatch):
    # conv 13266: "Please provide customer care number" after the hand-over → silence
    pending = {"labels": ["agent-needed"],
               "custom_attributes": {sa._HANDOFF_SENT_ATTR: "x"}}
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("complaint", details="recliner sofa support",
                                phone="9876543210")],
        surface="", latest="Please provide customer care number", channel="whatsapp",
        inbox_name="Whatsapp Furniture", teams=_TEAMS, conv_extra=pending)
    assert [m["content"] for m in cw.public] == [sa.care_line()]


def _file_turn(monkeypatch, doc, *, text="", extra=None, name="notice.pdf", fwd=None):
    """The customer sends one file that the reader understood as `doc`."""
    sent, notes_status = [], []

    async def run(conv_id, conv, category, channel, details="", attachments=None):
        sent.append((category, details, len(attachments or [])))
        return fwd or {"forwarded": True, "recipient": "team@example.com"}

    async def read(conv_id, mid, content, atts):
        return [doc] if doc else []

    async def toggle(self, conv_id, status):
        notes_status.append(status)
    monkeypatch.setattr(sa.partnership_forward, "run", run)
    monkeypatch.setattr(sa, "document_reader_hook", read)
    monkeypatch.setattr(_TurnChatwoot, "toggle_status", toggle, raising=False)
    original = _TurnChatwoot.__init__

    def init(self, messages, **kw):
        messages[0]["attachments"] = [
            {"id": 1, "file_type": "file", "data_url": f"https://orm.example.com/rails/x/{name}"}]
        original(self, messages, **kw)
    monkeypatch.setattr(_TurnChatwoot, "__init__", init)
    res, cw = _scripted_turn(monkeypatch, [_send_call("How can we help?")], surface="",
                             latest=text, channel="whatsapp", inbox_name="Whatsapp Furniture",
                             teams=_TEAMS, conv_extra=extra)
    return res, cw, sent, notes_status


_NOTICE = {"document_type": "legal_notice", "invoice_number": "INV-1001",
           "summary": "A lawyer demands a free sofa repair within 15 days.",
           "other_details": [{"label": "Ticket No", "value": "12345"}]}


def test_legal_notice_file_goes_to_the_escalation_team(monkeypatch):
    # ISS-1003, chat 12957: answered "Thank you for sharing the purchase details"
    res, cw, sent, _ = _file_turn(monkeypatch, _NOTICE)
    category, details, files = sent[0]
    assert category == "legal_complaint" and files == 1
    assert "free sofa repair" in details and "INV-1001" in details and "12345" in details
    assert cw.llm_calls == []                                  # decided in code
    assert [m["content"] for m in cw.public] == [sa._DM_HANDOFF_LINES["legal"][1]]
    assert "legal-complaint" in cw.labels and "agent-needed" not in cw.labels


def test_legal_notice_is_forwarded_and_answered_inside_an_open_complaint(monkeypatch):
    pending = {"labels": ["complaint"], "custom_attributes": {
        sa._HANDOFF_SENT_ATTR: "x", sa._HANDOFF_ROUTED_ATTR: True,
        "partnership_forwarded": "complaint",
        "zoho_tickets": [{"id": "9", "number": "12345", "created_at": "bad"}]}}
    added = []

    async def add(ticket, conv_id, docs, files):
        added.append(ticket["number"])
        return True
    monkeypatch.setattr(sa, "complaint_files_hook", add)
    res, cw, sent, _ = _file_turn(monkeypatch, _NOTICE, extra=pending)
    assert added == ["12345"] and sent[0][0] == "legal_complaint"
    assert len(cw.public) == 1


def test_complaint_letter_file_becomes_a_complaint(monkeypatch):
    doc = {"document_type": "complaint_letter", "summary": "The recliner motor stopped working."}
    res, cw, sent, _ = _file_turn(monkeypatch, doc)
    assert sent[0][0] == "complaint" and "recliner motor" in sent[0][1] and cw.llm_calls == []


def test_payment_proof_gets_no_reply_and_is_resolved(monkeypatch):
    paid = {"document_type": "payment_screenshot", "payment_status": "paid", "amount": "800"}
    for text in ("", "Hey, I paid 800.00 to Durian using paytm.", "Payment done"):
        res, cw, sent, status = _file_turn(monkeypatch, paid, text=text, name="pay.pdf")
        assert res == {"handled": "payment_proof_silent"}, text
        assert cw.public == [] and sent == [] and status == ["resolved"]
        assert "payment confirmation" in cw.private[-1]["content"]
    # a request, a failed payment or a real bill still reaches the agent
    for doc, text in ((paid, "Payment done, when will you deliver?"),
                      ({**paid, "payment_status": "failed"}, ""),
                      ({"document_type": "invoice", "invoice_number": "INV-1001"}, "")):
        res, cw, sent, status = _file_turn(monkeypatch, doc, text=text, name="pay.pdf")
        assert cw.public and status == [], (doc, text)


def test_text_only_payment_message_is_left_alone(monkeypatch):
    u = {"kind": "payment_info", "language": "english", "meaning": "They paid 800 rupees."}

    async def toggle(self, conv_id, status):
        self.status = status
    monkeypatch.setattr(_TurnChatwoot, "toggle_status", toggle, raising=False)
    res, cw = _scripted_turn(monkeypatch, [_send_call("Thanks!")], surface="",
                             latest="I have transferred the amount today", channel="whatsapp",
                             inbox_name="Whatsapp Furniture", understood=dict(u))
    assert res["kind"] == "payment_info" and cw.public == [] and cw.status == "resolved"
    # inside an open complaint it is part of the complaint
    res, cw = _scripted_turn(monkeypatch, [_send_call("Thanks!")], surface="",
                             latest="I have transferred the amount today", channel="whatsapp",
                             inbox_name="Whatsapp Furniture", understood=dict(u),
                             conv_extra={"custom_attributes": {"after_sales": {"category": "x"}}})
    assert cw.public
    assert "payment_info" in sa._UNDERSTAND_KINDS and "- payment_info:" in sa._UNDERSTAND_PROMPT


def test_scam_file_is_never_answered(monkeypatch):
    res, cw, sent, status = _file_turn(
        monkeypatch, None, name="SOA_3.zip",
        text="Please forward this to your fina\u200cnce manager. Open it on a comput\u2060er.")
    assert res == {"handled": "dangerous_file_silent"} and status == ["resolved"]
    assert cw.public == [] and "Do not open" in cw.private[-1]["content"]


def test_photo_check_uses_the_second_model_when_gemini_is_down(monkeypatch):
    import asyncio
    import base64
    from types import SimpleNamespace as NS
    asked = []

    async def fetch(url):
        return {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(
            b"\xff\xd8\xff photo" if url == "u-ok" else b"heic").decode()}}

    async def down(*a, **k):
        raise RuntimeError("429")

    async def create(**kw):
        asked.append(kw["model"])
        return NS(choices=[NS(message=NS(content='{"is_product": true}'))])
    monkeypatch.setattr(sa, "_fetch_image_part", fetch)
    monkeypatch.setattr(sa, "_gemini_generate", down)
    monkeypatch.setattr(sa.chat_invoice.document_extractor, "client",
                        NS(chat=NS(completions=NS(create=create))))
    sa._VISION_CACHE.clear()
    assert asyncio.run(sa._vision_verdict("u-ok")) == {"is_product": True}
    assert asked == [sa.config.DOC_EXTRACTION_IMAGE_MODEL]
    assert asyncio.run(sa._vision_verdict("u-heic")) is None and len(asked) == 1
    sa._VISION_CACHE.clear()


def _followup_turn(monkeypatch, forward):
    """"When will they call?" on a Qualified deal while an earlier complaint
    hand-over is still open (ISS-1020)."""
    async def fields(did, names):
        return {"Stage": "Qualified Deal", "Owner": {"email": "pune.store@example.com"}}

    async def fwd(*a, **k):
        return forward

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(sa.zoho_crm, "get_deal_fields", fields)
    monkeypatch.setattr(sa.zoho_crm, "create_note", noop)
    monkeypatch.setattr(sa.partnership_forward, "forward_followup", fwd)
    monkeypatch.setattr(_TurnChatwoot, "ensure_label", noop, raising=False)
    pending = {"labels": ["complaint"], "custom_attributes": {
        sa._HANDOFF_SENT_ATTR: "x", sa._HANDOFF_ROUTED_ATTR: True,
        "crm_deals": {"furniture": "555"}, "crm_deal_id": "555"}}
    return _scripted_turn(
        monkeypatch, [_esc_call("other", details="waiting for a call")],
        surface="", latest="When will they call?", channel="whatsapp",
        inbox_name="Whatsapp Furniture", teams=_TEAMS, conv_extra=pending)


def test_followup_ask_is_answered_even_when_an_old_handoff_is_pending(monkeypatch):
    res, cw = _followup_turn(monkeypatch, {"forwarded": True, "cc": "",
                                           "recipient": "pune.store@example.com"})
    assert [m["content"] for m in cw.public] == [sa._FOLLOWUP_LINE]
    assert "follow-up-call" in cw.labels and "agent-needed" not in cw.labels


def test_followup_ask_repeated_the_same_day_is_not_answered_again(monkeypatch):
    res, cw = _followup_turn(monkeypatch, {"forwarded": True, "already": True, "recipient": ""})
    assert cw.public == [] and "follow-up-call" in cw.labels


def test_care_number_added_to_a_reply_that_left_it_out(monkeypatch):
    res, cw = _scripted_turn(monkeypatch, [_send_call("Happy to help with your recliner.")],
                             surface="", latest="customer care number please",
                             channel="whatsapp", inbox_name="Whatsapp Furniture")
    assert cw.public and cw.public[-1]["content"].endswith(sa.care_line())
    from datetime import datetime
    p = sa._system_prompt(surface="dm", inbox="Whatsapp Furniture", vertical="furniture",
                          now=datetime(2026, 11, 17), profile_block="P", templates="T",
                          n_customer_msgs=1)
    assert "1800 209 3242" in p and "CUSTOMER CARE NUMBER" in p


def test_bought_something_is_not_yet_a_complaint(monkeypatch):
    import asyncio
    cw = _AttrChatwoot()
    monkeypatch.setattr(sa, "chatwoot", cw)
    h = sa.SKILLS["escalate_to_human"]["handler"]
    ctx = _esc_ctx(incoming=["Hi", "We have purchased recliner sofa"], phone="9876543210")
    r = asyncio.run(h(ctx, category="complaint", reason="x",
                      details="customer purchased a recliner sofa"))
    assert r["escalated"] is False and "what help they need" in r["missing"][0]
    # a stated problem goes straight through
    ctx = _esc_ctx(incoming=["We have purchased recliner sofa", "the footrest is broken"],
                   phone="9876543210")
    r = asyncio.run(h(ctx, category="complaint", reason="x",
                      details="recliner footrest broken"))
    assert r["escalated"] is True


def test_turn_fhc_complaint_routes_to_fhc_team(monkeypatch):
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("complaint", details="kitchen shutter misaligned, Gurgaon",
                                phone="9876543210")],
        surface="", latest="kitchen shutter misaligned 9876543210",
        inbox_name="durian_fullhomecustomisation", teams=_TEAMS)
    assert cw.team == 13


def test_turn_unrouted_complaint_makes_no_forward_claim(monkeypatch):
    res, cw = _scripted_turn(
        monkeypatch, [_esc_call("complaint", details="sofa fabric torn, order 551",
                                phone="9876543210")],
        surface="", latest="sofa fabric torn 9876543210", inbox_name="durianforhome",
        teams={})                                          # team missing in Chatwoot
    assert res["team"] == "" and cw.team is None
    assert [m["content"] for m in cw.public] == [sa._DM_HANDOFF_LINES["complaint"][0]]
    assert not sa.unbacked_claim(cw.public[0]["content"])


def test_turn_comment_complaint_invites_dm(monkeypatch):
    # conv 10507: "Poor quality and worst in service"
    res, cw = _scripted_turn(monkeypatch, [_esc_call("complaint")],
                             latest="Poor quality and worst in service", teams=_TEAMS)
    assert [m["content"] for m in cw.public] == [sa._COMMENT_COMPLAINT_LINE]
    assert cw.team == 4 and "agent-needed" in cw.labels


def _ignore_call():
    return ("finish", {"action": "ignore", "reply": "", "confidence": 92,
                       "reasoning": "pure abuse, nothing about Durian",
                       "profile_updates": []})


def test_turn_pure_abuse_is_ignored(monkeypatch):
    # conv 10460: no reply, no hand-over, but an audit note with the reasoning
    res, cw = _scripted_turn(monkeypatch, [_ignore_call()],
                             latest="Tum apni bahan chudwa rahe ho")
    assert res == {"handled": "agent_ignored"}
    assert cw.public == [] and "agent-needed" not in cw.labels
    assert any("ignored on purpose" in m["content"] and m["attrs"].get("ai_trace")
               for m in cw.private)


def test_turn_ignore_refused_when_message_has_an_issue(monkeypatch):
    res, cw = _scripted_turn(monkeypatch, [_ignore_call()],
                             latest="you idiots, my sofa delivery is 3 weeks late")
    assert res == {"handled": "agent_ignore_refused"}
    assert cw.public == [] and "agent-needed" in cw.labels


_RANT_11545 = ("Gai ya beef ye to BJP sarkar 2nd largest beef exports karte hai aur "
               "modi bolrai bhagwan hai to hamhindu ko kesa biswas karu")
_REDIRECT_11545 = ("We're happy to help with anything related to Durian's furniture, "
                   "doors, and modular interiors.")


def _send_call(reply):
    return ("finish", {"action": "send", "reply": reply, "confidence": 92,
                       "reasoning": "unrelated political discussion",
                       "profile_updates": []})


def test_turn_sends_the_store_answer_without_the_reask(monkeypatch):
    # ISS-254 conv 15875: the store answer sat as a draft with agent-needed
    # because it ended by asking for a name and number the profile held.
    import copy
    monkeypatch.setattr(sa.profile_mod, "empty_profile", lambda: copy.deepcopy(_P15875))
    answer = ("Our Thane showroom is at Talwar Compound, Subhash Nagar, Thane West, "
              "open 11 am to 8:30 pm. What furniture are you looking for?")
    res, cw = _scripted_turn(monkeypatch, [_send_call(
        answer + " To help you better, please also share your full name and contact number.")],
        surface="", latest="Please share thane showroom details")
    assert [m["content"] for m in cw.public] == [answer]
    assert "agent-needed" not in cw.labels
    trace = [t for m in cw.public + cw.private for t in (m["attrs"].get("ai_trace") or [])]
    assert any(t.get("label") == "Re-ask removed" for t in trace), [m["attrs"] for m in cw.public]
    # nothing but the re-ask → still held for a person, as before
    res, cw = _scripted_turn(monkeypatch, [_send_call(
        "Please share your full name and contact number.")],
        surface="", latest="hi")
    assert cw.public == [] and res.get("hold") == "reply re-asks for details we already hold"


def test_comment_prompt_ignores_hostile_rants_but_not_abuse_about_durian():
    from datetime import datetime
    p = sa._comment_prompt("durianfurniture_official", "furniture", datetime(2026, 10, 31),
                           "P", "T", post_caption="Franceska dining table")
    assert "FIRST check the tone" in p and "political, religious, caste or communal" in p
    assert "no reply, no redirect, no hand-over" in p
    assert "About Durian -> set the language aside" in p
    assert "OFF-TOPIC, UNRELATED or MEANINGLESS" in p   # ISS-638: no reply now


def test_replies_mirror_customer_language(monkeypatch):
    """ISS-413 / conv 13244: "3 pcs chahiye haridwar me" got an English reply;
    the client now wants the customer's own language (switchable)."""
    from datetime import datetime
    now = datetime(2026, 11, 16)
    monkeypatch.setattr(sa.config, "REPLY_IN_CUSTOMER_LANGUAGE", True)
    dm = sa._system_prompt(surface="dm", inbox="durianforhome", vertical="furniture",
                           now=now, profile_block="P", templates="T", n_customer_msgs=1)
    cm = sa._comment_prompt("duriandoor", "doors", now, "P", "T")
    for p in (dm, cm):
        assert "SAME language and script" in p and "Hinglish" in p
        assert "Reply in ENGLISH ONLY" not in p and "ALWAYS reply in ENGLISH" not in p
    assert sa._lang_hint({"language": "hinglish"}).strip().startswith("[for you only")
    assert "Devanagari" in sa._lang_hint({"language": "hindi"})
    assert sa._lang_hint({"language": "english"}) == "" and sa._lang_hint(None) == ""
    monkeypatch.setattr(sa.config, "REPLY_IN_CUSTOMER_LANGUAGE", False)
    dm = sa._system_prompt(surface="dm", inbox="durianforhome", vertical="furniture",
                           now=now, profile_block="P", templates="T", n_customer_msgs=1)
    cm = sa._comment_prompt("duriandoor", "doors", now, "P", "T")
    assert "Reply in ENGLISH ONLY" in dm and "ALWAYS reply in ENGLISH" in cm
    assert sa._lang_hint({"language": "hinglish"}) == ""


_BLESSINGS = ["जय श्री कृष्ण", "जय श्री कृष्णा 🙏", "Jai Shri Ram", "jai shree krishna ji 🙏🙏",
              "Radhe Radhe", "Happy Diwali to all", "Happy Diwali Durian family",
              "Shubh Deepawali", "diwali ki hardik shubhkamnaye",
              "दीपावली की हार्दिक शुभकामनाएं", "जय माता दी", "Har Har Mahadev", "ram ram ji",
              "Eid Mubarak", "merry christmas everyone", "शुभ प्रभात", "राधे राधे"]
_NOT_BLESSINGS = ["जय श्री राम, सोफा कितने का है?", "jai shri ram, sofa ka price kya hai",
                  "Happy Diwali! Is the diwali sale on?", "radhe radhe, store kaha hai",
                  "hi", "good morning", "3 pcs chahiye haridwar me", "ram mandir model price",
                  "Krishna wardrobe price", "diwali offer?", "namaste, recliner chahiye"]


def test_blessing_only_detection():
    for t in _BLESSINGS:
        assert sa.is_blessing_only(t), t
    for t in _NOT_BLESSINGS:
        assert not sa.is_blessing_only(t), t
    # plain greetings count only for public comments
    for t in ("hi", "Hello!", "good morning 🙏", "namaste ji", "नमस्ते", "hi durian"):
        assert sa.is_blessing_only(t, plain=True), t
    for t in ("good morning 🙏", "namaste ji", "नमस्ते"):
        assert sa.is_low_value_comment(t), t
    assert not sa.is_blessing_only("hello is this available", plain=True)
    assert sa.is_low_value_comment("जय श्री कृष्ण 🙏")


def test_hi_comment_is_not_silenced_and_gets_the_dm_invite():
    # Durian, 22 Dec 2026: "Hi" under a post is someone trying to start a chat —
    # it gets a greeting and a DM invite, not silence.
    for t in ("hi", "Hi", "Hii", "hiii 👋", "Hello!", "hey", "Hlo", "hi sir", "Hello Durian",
              "hi hello"):
        assert sa.is_greeting_comment(t), t
        assert not sa.is_low_value_comment(t) and not sa.is_meaningless_comment(t), t
    for t in ("hi price?", "hello is this available", "good morning", "namaste", "ok",
              "🙏", "hi i want a sofa for my home", "", "sir"):
        assert not sa.is_greeting_comment(t), t
    for t in ("good morning", "namaste", "ok", "🙏", "gm"):
        assert sa.is_low_value_comment(t), t                    # still no reply
    # the model ignored it, or replied without a DM invite → the fixed line
    assert sa.greeting_comment_line("Hi", "") == sa._COMMENT_GREETING_LINE
    assert sa.greeting_comment_line("Hi", "Hello! How can we help?") == sa._COMMENT_GREETING_LINE
    assert sa._DM_INVITE_RE.search(sa._COMMENT_GREETING_LINE)
    # a reply that already invites a DM is kept; other comments are untouched
    assert sa.greeting_comment_line("Hi", "Hello! Please DM us and we'll help.") == ""
    assert sa.greeting_comment_line("sofa price?", "") == ""
    # a greeting the model could not read is still a greeting, never gibberish
    assert sa._could_be_real("hii")
    from datetime import datetime
    assert "ONLY A GREETING" in sa._comment_prompt("durianfurniture_official", "furniture",
                                                   datetime(2026, 12, 22), "P", "T")


def test_comment_blessing_gets_no_reply(monkeypatch):
    import asyncio
    import main
    res = asyncio.run(sa._handle_locked({"id": 5}, 5, "facebook", "comment",
                                        "जय श्री कृष्ण 🙏", 1))
    assert res == {"ignored": True, "reason": "low_value_comment"}
    assert main._is_low_value_comment("Happy Diwali to all 🪔")
    assert not main._is_low_value_comment("Happy Diwali! sofa price?")
    for lang in (True, False):
        monkeypatch.setattr(sa.config, "REPLY_IN_CUSTOMER_LANGUAGE", lang)
        assert 'finish(action="ignore"' in sa._comment_lang_rule()


def test_dm_blessing_left_unanswered_and_resolved(monkeypatch):
    res, fake, seen = _run_gate(monkeypatch, {"language": "hindi", "kind": "durian_enquiry"},
                                msgs=[{"message_type": 0, "content": "जय श्री कृष्ण 🙏"}])
    assert res == {"handled": "blessing_silent"} and "blessing" in fake.notes[0]
    assert fake.status == "resolved" and "new" not in seen      # no LLM call at all
    # a plain opening "Hi" still goes on (understand → agent)
    res, fake, _ = _run_gate(monkeypatch, {"language": "english", "kind": "greeting_only"},
                             msgs=[{"message_type": 0, "content": "Hi"}])
    assert res == "agent" and not fake.notes


def test_turn_hinglish_message_gets_language_hint(monkeypatch):
    import json as _json
    monkeypatch.setattr(sa.config, "REPLY_IN_CUSTOMER_LANGUAGE", True)
    _, cw = _scripted_turn(
        monkeypatch, [], surface="", latest="3 pcs chahiye haridwar me",
        inbox_name="duriandoor",
        understood={"language": "hinglish", "kind": "durian_enquiry",
                    "meaning": "Wants 3 pieces delivered in Haridwar."})
    assert "reply in simple Hinglish" in _json.dumps(cw.llm_calls, default=str)


def test_dm_prompt_ignores_hostile_rants():
    from datetime import datetime
    p = sa._system_prompt(surface="dm", inbox="durianforhome", vertical="furniture",
                          now=datetime(2026, 10, 31), profile_block="P", templates="T",
                          n_customer_msgs=1)
    assert "political, religious, caste or communal rant" in p


def test_inflammatory_redirect_only_catches_the_generic_line():
    assert sa.is_inflammatory_redirect(_RANT_11545, _REDIRECT_11545)
    # no politics, or a real answer, or a real issue: left alone
    assert not sa.is_inflammatory_redirect("what's the weather today", _REDIRECT_11545)
    assert not sa.is_inflammatory_redirect(
        "modi ji ke ghar jaisa palang dikhao",
        "Thank you! Please DM us and we'll help you with this bed.")
    assert not sa.is_inflammatory_redirect("bjp ke raj me mera sofa kharab nikla",
                                           _REDIRECT_11545)
    assert not sa.is_inflammatory_redirect("Is the pooja mandir unit in stock?",
                                           _REDIRECT_11545)


def test_turn_political_rant_comment_sends_nothing(monkeypatch):
    # conv 11545: the model sent the redirect; nothing may go out under the post
    res, cw = _scripted_turn(monkeypatch, [_send_call(_REDIRECT_11545)],
                             latest=_RANT_11545)
    assert res == {"handled": "agent_ignored"}
    assert cw.public == [] and "agent-needed" not in cw.labels
    assert any("ignored on purpose" in m["content"] and m["attrs"].get("ai_trace")
               for m in cw.private)


def test_turn_harmless_offtopic_comment_still_gets_the_redirect(monkeypatch):
    # conv 9979 stays a polite redirect: off-topic, but not hostile
    res, cw = _scripted_turn(monkeypatch, [_send_call(_REDIRECT_11545)],
                             latest="I don't want a house with a man who married twice")
    assert res["handled"] == "agent_sent"
    assert [m["content"] for m in cw.public] == [_REDIRECT_11545]


def test_turn_rude_price_comment_gets_a_professional_reply(monkeypatch):
    # abusive but about Durian: the reply stands
    line = "We understand. Please DM us and we'll suggest options that suit your budget."
    res, cw = _scripted_turn(monkeypatch, [_send_call(line)],
                             latest="chor ho tum log, itna mehenga sofa bech rahe ho")
    assert res["handled"] == "agent_sent"
    assert [m["content"] for m in cw.public] == [line]


def test_details_gate_holds_for_a_same_turn_retry(monkeypatch):
    import asyncio
    monkeypatch.setattr(sa, "chatwoot", _AttrChatwoot())
    h = sa.SKILLS["escalate_to_human"]["handler"]
    ctx = _esc_ctx(incoming=["worst service ever"])
    assert asyncio.run(h(ctx, category="complaint", reason="x"))["escalated"] is False
    # the model calls again in the SAME turn instead of asking → still refused
    assert asyncio.run(h(ctx, category="complaint", reason="x"))["escalated"] is False
    # next turn (fresh ctx, attr persisted) → the customer was asked → goes through
    nxt = _esc_ctx(incoming=["worst service ever"], ca=ctx["conv"]["custom_attributes"])
    assert asyncio.run(h(nxt, category="complaint", reason="x"))["escalated"] is True


# --- Settings → Product Catalog: import, live list, sync, showroom prices -------

def _xlsx(sheets: dict) -> bytes:
    """{tab: [rows]} → .xlsx bytes."""
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _temp_catalog_store(monkeypatch):
    import os
    import tempfile
    import config_store
    import product_catalog
    monkeypatch.setattr(config_store, "_DB_PATH",
                        os.path.join(tempfile.mkdtemp(), "config_store.db"))
    config_store.init()
    product_catalog.reload()


_TEMPLATE_CSV = ("SKU,Name,MRP,Sale Price,Category\n"
                 "QUINN/1,1STR LEATHER MOTORIZED RECLINER,\"1,15,200\",\"₹69,120\",RECLINING SOFAS\n"
                 "QUINN/2,2STR LEATHER MOTORIZED RECLINER,193000,115800,RECLINING SOFAS\n"
                 ",missing sku,100,90,X\n"
                 "QUINN/2,2STR LEATHER MOTORIZED RECLINER,193000,99000,RECLINING SOFAS\n")


def test_catalog_import_simple_csv():
    import catalog_import as ci
    res = ci.parse_file(_TEMPLATE_CSV.encode(), "prices.csv")
    assert res["format"] == "template"
    p = res["products"]
    assert p["QUINN/1"] == {"name": "1STR LEATHER MOTORIZED RECLINER", "family": "QUINN",
                            "mrp": 115200.0, "sale_price": 69120,
                            "category": "RECLINING SOFAS", "source": "sheet"}
    assert p["QUINN/2"]["sale_price"] == 99000          # duplicate: last row wins
    joined = " ".join(res["warnings"])
    assert "1 rows skipped" in joined and "duplicate" in joined


def test_catalog_import_template_xlsx_header_not_first_row():
    import catalog_import as ci
    data = _xlsx({"Prices": [("Durian price list Oct",),
                             ("Code", "Product Name", "MRP", "Selling Price", "Category"),
                             ("MATILDA/1", "1STR RECLINER", 76400, 38200, "RECLINING SOFAS")]})
    res = ci.parse_file(data, "prices.xlsx")
    assert res["products"]["MATILDA/1"]["sale_price"] == 38200


def test_catalog_import_monthly_workbook():
    import catalog_import as ci
    durian = [("title",), ("SKU ID", "MRP", "BP", "Offer", None, None, None, None, "CATEGORY"),
              ("RIHANNA/A/2", 100000, 0, 52000, None, None, None, None, "SOFA"),
              ("NOPRICE/1", 5000, 0, None, None, None, None, None, "X")]
    rt = [("title",), ("No.", "Description", None, "MRP", None, None, None, "BP", None, "Category"),
          ("RIHANNA/A/2", "2STR SOFA", None, 100000, None, None, None, 52000, None, "SOFA"),
          ("ONLYRT/1", "SIDE TABLE", None, 9000, None, None, None, 4500, None, "TABLES")]
    res = ci.parse_file(_xlsx({"Durian": durian, "RT": rt}), "REVISED SALE PRICE.xlsx")
    assert res["format"] == "workbook"
    p = res["products"]
    assert p["RIHANNA/A/2"]["sale_price"] == 52000 and p["RIHANNA/A/2"]["name"] == "2STR SOFA"
    assert p["ONLYRT/1"]["source"] == "rt" and p["ONLYRT/1"]["sale_price"] == 4500
    assert "NOPRICE/1" not in p and "1 SKUs skipped" in " ".join(res["warnings"])


def test_catalog_import_rejects_wrong_files():
    import catalog_import as ci
    for data, name, msg in [(b"", "x.csv", "empty"),
                            (b"Item,Qty\nA,1\n", "x.csv", "header row"),
                            (b"not a workbook", "x.xlsx", "Couldn't read"),
                            (("SKU,Sale price\n" + "A,\n" * 5 + "B,10\n").encode(),
                             "x.csv", "rows are missing")]:
        try:
            ci.parse_file(data, name)
            raise AssertionError(f"accepted {name}")
        except ci.CatalogImportError as e:
            assert msg in str(e), str(e)


def test_catalog_sheet_link_only_google():
    import asyncio
    import catalog_import as ci
    good = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit#gid=0"
    assert ci.sheet_id(good) == "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    for bad in ("http://169.254.169.254/latest", "https://evil.com/spreadsheets/d/x",
                "https://docs.google.com.evil.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWx"):
        assert ci.sheet_id(bad) is None
        try:
            asyncio.run(ci.fetch_sheet(bad))
            raise AssertionError("fetched a non-Google URL")
        except ci.CatalogImportError as e:
            assert "Google Sheets link" in str(e)


def test_catalog_diff_and_export_roundtrip():
    import catalog_import as ci
    old = ci.parse_file(_TEMPLATE_CSV.encode(), "a.csv")["products"]
    new = {**old, "QUINN/1": {**old["QUINN/1"], "sale_price": 65000},
           "QUINN/2": {**old["QUINN/2"], "category": "RECLINERS"},
           "NEW/1": {"name": "NEW", "family": "NEW", "mrp": None, "sale_price": 10,
                     "category": "", "source": "sheet"}}
    d = ci.diff(old, new)
    assert (d["added"], d["removed"], d["price_changed"], d["details_changed"]) == (1, 0, 1, 1)
    assert d["changed_sample"][0] == {"sku": "QUINN/1", "name": "1STR LEATHER MOTORIZED RECLINER",
                                      "old": 69120, "new": 65000}
    back = ci.parse_file(ci.export_csv(new).encode(), "export.csv")["products"]
    assert {k: v["sale_price"] for k, v in back.items()} == {k: v["sale_price"] for k, v in new.items()}
    assert back["QUINN/2"]["category"] == "RECLINERS" and back["NEW/1"]["family"] == "NEW"


def test_product_catalog_serves_published_list(monkeypatch):
    import catalog_import as ci
    import catalog_sync
    import config_store
    import product_catalog as pc
    _temp_catalog_store(monkeypatch)
    try:
        floor_count = pc.meta()["count"]
        assert pc.meta()["managed"] is False and floor_count > 1000
        assert not pc.is_fresh(45)
        doc = ci.build_doc(ci.parse_file(_TEMPLATE_CSV.encode(), "oct.csv"),
                           "upload", "oct.csv", "1–31 Oct 2026")
        vid = catalog_sync.publish_catalog(doc, "Upload: oct.csv", "admin@durian.in")
        m = pc.meta()
        assert m["managed"] and m["version_id"] == vid and m["count"] == 2
        assert m["price_period"] == "1–31 Oct 2026" and m["published_by"] == "admin@durian.in"
        assert pc.is_fresh(45)
        assert [h["sku"] for h in pc.search("quinn")] == ["QUINN/1", "QUINN/2"]
        # a broken published doc never takes the agent down — the floor serves
        config_store.publish({"products": {}}, domain=config_store.CATALOG)
        pc.reload()
        assert pc.meta()["managed"] is False and pc.meta()["count"] == floor_count
    finally:
        pc.reload()


def test_catalog_sync_publishes_only_on_change(monkeypatch):
    import asyncio
    import catalog_import as ci
    import catalog_sync
    import config_store
    import product_catalog as pc
    _temp_catalog_store(monkeypatch)
    url = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit"
    sheet = {"rows": [("SKU", "Name", "MRP", "Sale price", "Category"),
                      ("QUINN/1", "1STR RECLINER", 115200, 69120, "RECLINING SOFAS")]}

    async def fake_fetch(u):
        assert u == url
        return _xlsx({"Sheet1": sheet["rows"]})
    monkeypatch.setattr(ci, "fetch_sheet", fake_fetch)
    try:
        assert asyncio.run(catalog_sync.sync_once())["error"] == "No Google Sheet is linked."
        catalog_sync.save_settings(url, True, "admin")
        assert catalog_sync.settings() == {"sheet_url": url, "auto_sync": True}
        first = asyncio.run(catalog_sync.sync_once())
        assert first["ok"] and first["changed"] and pc.meta()["source"] == "sheet"
        again = asyncio.run(catalog_sync.sync_once())
        assert again["ok"] and not again["changed"] and "version_id" not in again
        assert len(config_store.list_versions(config_store.CATALOG)) == 1
        sheet["rows"][1] = ("QUINN/1", "1STR RECLINER", 115200, 64999, "RECLINING SOFAS")
        third = asyncio.run(catalog_sync.sync_once())
        assert third["changed"] and third["summary"]["price_changed"] == 1
        assert pc.get("QUINN/1")["sale_price"] == 64999
        assert catalog_sync.last_status["ok"] and catalog_sync.last_status["changed"]
    finally:
        pc.reload()


def test_catalog_admin_api_preview_publish_rollback(monkeypatch):
    import base64
    from fastapi.testclient import TestClient
    import catalog_sync
    import main
    import product_catalog as pc
    _temp_catalog_store(monkeypatch)
    monkeypatch.setattr(main.config, "ROUTING_ADMIN_SECRET", "s3cret")
    client = TestClient(main.app)
    h = {"X-Routing-Admin-Secret": "s3cret"}
    try:
        assert client.get("/admin/catalog-config").status_code == 401
        got = client.get("/admin/catalog-config", headers=h).json()
        assert got["meta"]["managed"] is False and got["sync"]["sheet_url"] == ""
        body = {"file_b64": base64.b64encode(_TEMPLATE_CSV.encode()).decode(),
                "filename": "oct.csv"}
        prev = client.post("/admin/catalog-config/preview", json=body, headers=h).json()
        assert prev["format"] == "template" and prev["summary"]["count"] == 2
        assert pc.meta()["managed"] is False            # preview saves nothing
        bad = client.post("/admin/catalog-config/preview", headers=h,
                          json={"file_b64": "%%%", "filename": "x.csv"})
        assert bad.status_code == 422
        # an upload pauses a linked sheet's auto-sync
        catalog_sync.save_settings("https://docs.google.com/spreadsheets/d/"
                                   "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", True, "a")
        pub = client.post("/admin/catalog-config/publish", headers=h,
                          json={**body, "price_period": "Oct 2026", "actor": "a@x"}).json()
        assert pub["ok"] and pub["auto_sync_paused"] is True
        assert catalog_sync.settings()["auto_sync"] is False
        got = client.get("/admin/catalog-config", headers=h).json()
        assert got["meta"]["count"] == 2 and got["fresh"] is True
        assert [r["sku"] for r in got["products"]] == ["QUINN/1", "QUINN/2"]
        ver = client.get(f"/admin/catalog-config/versions/{pub['version_id']}",
                         headers=h).json()
        assert ver["count"] == 2 and ver["price_period"] == "Oct 2026"
        exp = client.get("/admin/catalog-config/export", headers=h).json()
        assert exp["csv"].startswith("SKU,Name,MRP,Sale price,Category,Family")
        # publish a second list, then roll back to the first
        two = _TEMPLATE_CSV.replace("69,120", "60,000").encode()
        client.post("/admin/catalog-config/publish", headers=h,
                    json={"file_b64": base64.b64encode(two).decode(), "filename": "v2.csv"})
        assert pc.get("QUINN/1")["sale_price"] == 60000
        rb = client.post("/admin/catalog-config/rollback", headers=h,
                         json={"version_id": pub["version_id"]})
        assert rb.status_code == 200 and pc.get("QUINN/1")["sale_price"] == 69120
    finally:
        pc.reload()


def test_named_product_quotes_fresh_showroom_price(monkeypatch):
    import asyncio
    import catalog_import as ci
    import catalog_sync
    import config_store
    import product_catalog as pc
    _named_search(monkeypatch, {"recliner": [_VIVIAN]})       # Quinn not online
    monkeypatch.setattr(sa, "chatwoot", _LabelChatwoot())
    _temp_catalog_store(monkeypatch)
    handler = sa.SKILLS["search_products"]["handler"]
    try:
        doc = ci.build_doc(ci.parse_file(_TEMPLATE_CSV.encode(), "oct.csv"), "upload", "oct.csv")
        catalog_sync.publish_catalog(doc, "", "admin")
        out = asyncio.run(handler({"incoming_all": [_QUINN_MSG], "conv_id": 9},
                                  query="recliner"))
        note = out["note"]
        assert "showroom price list" in note
        assert "1-Seater Leather Motorized Recliner — ₹69,120 (MRP ₹1,15,200)" in note
        # a list published long ago is not current enough to quote
        old = {"at": "2026-01-01T00:00:00+00:00"}
        monkeypatch.setattr(config_store, "active_version",
                            lambda domain: {"id": 999, "note": "", "created_by": "",
                                            "created_at": old["at"]})
        monkeypatch.setattr(config_store, "get_active_override",
                            lambda domain: doc if domain == config_store.CATALOG else {})
        pc.reload()
        stale = asyncio.run(handler({"incoming_all": [_QUINN_MSG], "conv_id": 9},
                                    query="recliner"))
        assert "do not quote a price" in stale["note"] and "₹69,120" not in stale["note"]
    finally:
        pc.reload()


# --- WhatsApp campaign leads are told apart in the CRM -------------------------

_AD_CONV = {"custom_attributes": {"lead_source": "whatsapp_campaign", "campaign_ad": {
    "headline": "Trusted By 3.2 Million Customers.",
    "body": "Customised for your home. Delivered by Durian."}},
    "meta": {"channel": "Channel::Whatsapp"}}
_REPLY_CONV = {"custom_attributes": {}, "meta": {"channel": "Channel::Whatsapp"},
               "additional_attributes": {"reply_campaign": {
                   "title": "Grand Festive Offer", "message": "Flat 50% off select furniture"}}}
_PLAIN_CONV = {"custom_attributes": {}, "meta": {"channel": "Channel::Instagram"}}


def test_whatsapp_campaign_detection():
    import main
    ad = main._whatsapp_campaign(_AD_CONV)
    assert ad == {"medium": "click-to-whatsapp ad", "name": "Trusted By 3.2 Million Customers.",
                  "content": "Customised for your home. Delivered by Durian."}
    bare_ad = main._whatsapp_campaign({"custom_attributes": {"lead_source": "whatsapp_campaign"}})
    assert bare_ad["medium"] == "click-to-whatsapp ad" and bare_ad["name"] == ""
    assert main._whatsapp_campaign(_REPLY_CONV)["name"] == "Grand Festive Offer"
    assert main._whatsapp_campaign(_PLAIN_CONV) == {} and main._whatsapp_campaign(None) == {}


def test_deal_business_verticals():
    import main
    f = main._deal_business_verticals
    furniture_owner = {"vertical": "Furniture"}
    assert f({"enquiry_line": "furniture"}, "product_enquiry", "Standard", furniture_owner) == ["Furniture"]
    # a store with no CRM owner falls back to central (vertical "") — still Furniture
    assert f({}, "product_enquiry", "Standard", {"vertical": ""}) == ["Furniture"]
    assert f({"enquiry_line": "doors"}, "product_enquiry", "Standard", {}) == ["Doors"]
    assert f({}, "doors_veneer_plywood", "Standard", {}) == ["Doors"]
    assert f({}, "general", "Standard", {"vertical": "Doors"}) == ["Doors"]
    assert f({}, "franchise_dealership", "Standard", furniture_owner) == ["Dealership / Franchise"]
    # Home Studio has its own Digital/Offline Blueprints
    assert f({}, "full_home_customization", "Home Studio", {"vertical": "FHC"}) == []


_DELHI_AD = "Hi, saw your ad on Meta and want to know more about modular interiors in Delhi."
_NOIDA_AD = ("Hi, I saw your ad and would like to know more about your modular home "
             "interior and customisation services in Noida.")


def test_campaign_prefill_city_ads():
    import main
    assert main._is_campaign_prefill(_DELHI_AD) and main._is_campaign_prefill(_NOIDA_AD)
    assert main._is_campaign_prefill("Hello! Can I get more information on this?")
    assert not main._is_campaign_prefill("Hi, I want a modular kitchen in Delhi")
    assert main._campaign_prefill_city(_DELHI_AD) == "Delhi"
    assert main._campaign_prefill_city(_NOIDA_AD) == "Noida"
    assert main._campaign_prefill_city(
        "Hi, I saw your ad and would like to know more about your modular home interior "
        "and customisation services in delhi") == "Delhi"
    assert main._campaign_prefill_city("Hello! Can I get more information on this?") == ""


def test_campaign_city_routes_to_its_fhc_studio():
    import store_locator
    delhi = store_locator.resolve("fhc", city="Delhi", primary_only=True)
    noida = store_locator.resolve("fhc", city="Noida", primary_only=True)
    assert "Kirti Nagar" in delhi["card_name"] and delhi["crm_owner_id"]
    assert "Noida" in noida["card_name"] and noida["crm_owner_id"]
    assert delhi["crm_owner_id"] != noida["crm_owner_id"]


class _CampaignFakeChatwoot:
    def __init__(self, ca=None):
        self.ca = dict(ca or {})
        self.merges = []

    async def get_conversation(self, conv_id):
        return {"id": conv_id, "inbox_id": 25, "custom_attributes": dict(self.ca),
                "meta": {"sender": {"name": "Asha", "phone_number": "+919811122233"}}}

    async def merge_custom_attributes(self, conv_id, attrs):
        self.merges.append(attrs)
        self.ca.update(attrs)


def test_campaign_lead_gets_deal_on_first_message(monkeypatch):
    import asyncio, main
    fake = _CampaignFakeChatwoot({"lead_source": "whatsapp_campaign"})
    calls = []

    async def create(conv_id, **kw):
        calls.append(kw)
        return {"deal_id": "D1", "created": True}
    monkeypatch.setattr(main, "chatwoot", fake)
    monkeypatch.setattr(main, "_create_crm_deal", create)
    monkeypatch.setattr(main.config, "WHATSAPP_CAMPAIGN_AUTO_DEAL", True)
    monkeypatch.setattr(main.config, "ZOHO_CRM_ENABLED", True)
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_WHATSAPP_INBOXES", {"25": "fhc", "29": "furniture"})
    assert asyncio.run(main._capture_whatsapp_campaign_lead({"inbox_id": 25}, 7, _NOIDA_AD)) \
        == {"deal_id": "D1", "city": "Noida"}
    assert calls == [{"agent_name": "the bridge (WhatsApp campaign)", "resolve": False}]
    seeded = fake.merges[0]
    assert seeded["deal_customer_details"]["city"] == "Noida"
    assert seeded["deal_customer_details"]["phone"] == "+919811122233"
    assert seeded["phase2_category"] == "full_home_customization" and seeded["campaign_city"] == "Noida"
    assert fake.ca["crm_deals"] == {"fhc": "D1"}
    # already has a deal → nothing new
    assert asyncio.run(main._capture_whatsapp_campaign_lead({"inbox_id": 25}, 7, _NOIDA_AD)) is None
    assert len(calls) == 1
    # furniture inbox / flag off → no deal
    fresh = _CampaignFakeChatwoot({"lead_source": "whatsapp_campaign"})
    monkeypatch.setattr(main, "chatwoot", fresh)
    asyncio.run(main._capture_whatsapp_campaign_lead({"inbox_id": 29}, 8, _DELHI_AD))
    monkeypatch.setattr(main.config, "WHATSAPP_CAMPAIGN_AUTO_DEAL", False)
    asyncio.run(main._capture_whatsapp_campaign_lead({"inbox_id": 25}, 8, _DELHI_AD))
    assert len(calls) == 1 and fresh.merges == []


def test_website_chat_channel(monkeypatch):
    import main, social_agent as sa
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_WEBSITE_INBOXES", {"32": "furniture"})
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_ENABLED", True)
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_CONTACT_ALLOWLIST", [])
    furniture_site = {"inbox_id": 32}
    fhc_site = {"inbox_id": 26}
    assert main._social_channel_for("Channel::WebWidget", furniture_site) == "website"
    assert main._social_channel_for("Channel::WebWidget", fhc_site) is None
    assert main._social_channel_for("Channel::Instagram", fhc_site) == "instagram"
    assert sa.eligible(furniture_site, "website") and not sa.eligible(fhc_site, "website")
    from datetime import datetime
    prompt = sa._system_prompt("", "Website Furniture", "furniture", datetime.now(), "", "", 1,
                               "", "", channel="website")
    assert "WEBSITE CHAT" in prompt and "Track your Order" in prompt
    assert "WEBSITE CHAT" not in sa._system_prompt("", "x", "furniture", datetime.now(), "", "",
                                                   1, "", "", channel="instagram")


def test_website_menu_on_greeting_only(monkeypatch):
    import asyncio, main
    sent, merged = [], []

    async def send(conv_id, text, items):
        sent.append(items)

    async def merge(conv_id, attrs):
        merged.append(attrs)
    monkeypatch.setattr(main.chatwoot, "send_interactive_buttons", send)
    monkeypatch.setattr(main.chatwoot, "merge_custom_attributes", merge)
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_WEBSITE_INBOXES", {"32": "furniture"})
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_ENABLED", True)
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_CONTACT_ALLOWLIST", [])
    conv = {"inbox_id": 32, "custom_attributes": {}, "meta": {}}
    assert asyncio.run(main._maybe_send_website_menu(conv, 1, "Hi")) == {"handled": "website_menu"}
    assert [i["title"] for i in sent[0]] == ["Explore Offers", "Find the Stores near you",
                                             "Talk to Durian Expert", "Shop In-Store",
                                             "Track your Order", "SALE LIVE NOW"]
    assert "website_menu_sent" in merged[0]
    # a real question goes to the agent, a repeat greeting doesn't re-send, "menu" does
    assert asyncio.run(main._maybe_send_website_menu(conv, 1, "price of a 3 seater sofa?")) is None
    shown = {**conv, "custom_attributes": {"website_menu_sent": "x"}}
    assert asyncio.run(main._maybe_send_website_menu(shown, 1, "hello")) is None
    assert asyncio.run(main._maybe_send_website_menu(shown, 1, "Menu")) == {"handled": "website_menu"}
    # a human owns it → no bot menu
    owned = {**conv, "meta": {"assignee": {"id": 5, "name": "Riya", "type": "user"}}}
    assert asyncio.run(main._maybe_send_website_menu(owned, 1, "hi")) is None


def test_campaign_integration_source(monkeypatch):
    import main
    monkeypatch.setattr(main.config, "ZOHO_CRM_CAMPAIGN_INTEGRATION_SOURCE",
                        "Durian ORM - WhatsApp Campaign")
    monkeypatch.setattr(main.config, "ZOHO_CRM_INTEGRATION_SOURCE_FIELD", "Integration_Source")
    assert main._campaign_integration_source(_AD_CONV) == "Durian ORM - WhatsApp Campaign"
    assert main._campaign_integration_source(_REPLY_CONV, "digital") == "Durian ORM - WhatsApp Campaign"
    # a confirmed studio visit keeps the Offline Home Studio Blueprint (field empty)
    assert main._campaign_integration_source(_AD_CONV, "offline") == ""
    assert main._campaign_integration_source(_PLAIN_CONV) == ""
    monkeypatch.setattr(main.config, "ZOHO_CRM_INTEGRATION_SOURCE_FIELD", "")
    assert main._campaign_integration_source(_AD_CONV) == ""


_WEB_CONV = {"custom_attributes": {}, "meta": {"channel": "Channel::WebWidget"}}


def test_deal_title_is_just_the_customer():
    """Every ORM deal is titled with the customer only; the channel moved to
    Integration Source."""
    import main
    assert main._deal_title(_WEB_CONV, "Varsha Patil", "v@x.com", "98") == "Varsha Patil"
    assert main._deal_title(_AD_CONV, "Ravi", "") == "Ravi"
    assert main._deal_title(_PLAIN_CONV, "", "a@x.com") == "a@x.com"
    assert main._deal_title(_PLAIN_CONV, "", "", "9876543210") == "9876543210"
    assert main._deal_title(_PLAIN_CONV, "", "") == "ORM enquiry"
    assert len(main._deal_title(_WEB_CONV, "x" * 400, "")) == 255


def test_channel_integration_source(monkeypatch):
    import main
    monkeypatch.setattr(main.config, "ZOHO_CRM_INTEGRATION_SOURCE_FIELD", "Integration_Source")
    monkeypatch.setattr(main.config, "ZOHO_CRM_CHANNEL_INTEGRATION_SOURCE", "DurianORM - {channel}")
    monkeypatch.setattr(main.config, "ZOHO_CRM_CAMPAIGN_INTEGRATION_SOURCE",
                        "Durian ORM - WhatsApp Campaign")
    wa = {"custom_attributes": {}, "meta": {"channel": "Channel::Whatsapp"}}
    mail = {"custom_attributes": {}, "meta": {"channel": "Channel::Email"}}
    fb = {"custom_attributes": {}, "meta": {"channel": "Channel::FacebookPage"}}
    assert main._deal_integration_source(_WEB_CONV) == "DurianORM - Web Chat"
    assert main._deal_integration_source(wa) == "DurianORM - WhatsApp"
    assert main._deal_integration_source(_PLAIN_CONV) == "DurianORM - Instagram"
    assert main._deal_integration_source(mail) == "DurianORM - Email"
    assert main._deal_integration_source(fb) == "DurianORM - Facebook"
    assert main._deal_integration_source({"meta": {}}) == "DurianORM"
    # FHC: non-empty keeps the Digital Blueprint; a studio visit keeps it empty
    assert main._deal_integration_source(wa, "digital") == "DurianORM - WhatsApp"
    assert main._deal_integration_source(wa, "offline") == ""
    # campaign leads keep their campaign marker
    assert main._deal_integration_source(_AD_CONV) == "Durian ORM - WhatsApp Campaign"
    monkeypatch.setattr(main.config, "ZOHO_CRM_INTEGRATION_SOURCE_FIELD", "")
    assert main._deal_integration_source(wa) == ""


def test_deal_city_fallbacks():
    import main
    owner = {"retail_deal_owner": {"city": "Mumbai", "location": "Furniture - Mumbai - Worli"}}
    assert main._deal_city(owner, {"city": "Thane"}) == "Thane"          # customer said it
    assert main._deal_city(owner, {}) == "Mumbai"                        # routed store's city
    assert main._deal_city({"campaign_city": "Noida"}, {}) == "Noida"    # FHC ad prefill
    assert main._deal_city({"retail_deal_owner": {"city": " "}}, None) == ""
    assert main._deal_city(None, None) == ""


def test_campaign_deal_fields_follow_client_convention(monkeypatch):
    import main
    for k, v in {"ZOHO_CRM_CAMPAIGN_SOURCE_FIELD": "Campaign_Source1",
                 "ZOHO_CRM_CAMPAIGN_MEDIUM_FIELD": "Campaign_Medium",
                 "ZOHO_CRM_CAMPAIGN_NAME_FIELD": "Campaign_Name",
                 "ZOHO_CRM_CAMPAIGN_CONTENT_FIELD": "Campaign_Content"}.items():
        monkeypatch.setattr(main.config, k, v)
    f = main._campaign_deal_fields(main._whatsapp_campaign(_AD_CONV))
    assert f == {"Campaign_Source1": "whatsapp", "Campaign_Medium": "click-to-whatsapp ad",
                 "Campaign_Name": "Trusted By 3.2 Million Customers.",
                 "Campaign_Content": "Customised for your home. Delivered by Durian."}
    # empty values and switched-off fields are left out; long values capped
    f2 = main._campaign_deal_fields({"medium": "whatsapp campaign", "name": "x" * 400, "content": ""})
    assert len(f2["Campaign_Name"]) == 255 and "Campaign_Content" not in f2
    monkeypatch.setattr(main.config, "ZOHO_CRM_CAMPAIGN_NAME_FIELD", "")
    assert "Campaign_Name" not in main._campaign_deal_fields({"medium": "m", "name": "n"})
    assert main._campaign_deal_fields({}) == {}


def test_campaign_marker_never_costs_the_deal(monkeypatch):
    import asyncio
    import main
    monkeypatch.setattr(main.config, "ZOHO_CRM_INTEGRATION_SOURCE_FIELD", "Integration_Source")
    calls = []

    async def create(fields):
        calls.append(dict(fields))
        if "Integration_Source" in fields:
            raise RuntimeError('INVALID_DATA {"api_name":"Integration_Source"}')
        return {"id": "D9"}
    fields = {"Business_Type": "Retail", "Integration_Source": "Durian ORM - WhatsApp Campaign"}
    deal = asyncio.run(main._create_deal_keeping_campaign_optional(create, fields, True, 7))
    assert deal == {"id": "D9"} and len(calls) == 2
    assert "Integration_Source" not in calls[1] and calls[1]["Business_Type"] == "Retail"

    async def broken(fields):
        raise RuntimeError("MANDATORY_NOT_FOUND Owner")
    try:   # any other failure is still a real failure
        asyncio.run(main._create_deal_keeping_campaign_optional(broken, {}, True, 7))
        raise AssertionError("expected HTTPException")
    except main.HTTPException as e:
        assert "MANDATORY_NOT_FOUND" in str(e.detail)


def test_backfill_marks_campaign_deals_only(monkeypatch):
    import asyncio
    import backfill_campaign_deals as bf
    import main
    monkeypatch.setattr(main.config, "ZOHO_CRM_SOURCE_FIELD", "Lead_Source")
    monkeypatch.setattr(main.config, "ZOHO_CRM_INTEGRATION_SOURCE_FIELD", "Integration_Source")
    monkeypatch.setattr(main.config, "ZOHO_CRM_CAMPAIGN_INTEGRATION_SOURCE",
                        "Durian ORM - WhatsApp Campaign")
    convs = [dict(_AD_CONV, id=1, custom_attributes=dict(_AD_CONV["custom_attributes"], crm_deal_id="D1")),
             dict(_REPLY_CONV, id=2, custom_attributes={"crm_deal_id": "D2"}),
             dict(_PLAIN_CONV, id=3, custom_attributes={"crm_deal_id": "D3"}),
             dict(_AD_CONV, id=4, custom_attributes=dict(_AD_CONV["custom_attributes"], crm_deal_id="D4"))]

    async def list_deals(max_age_days=90):
        return convs
    monkeypatch.setattr(bf.chatwoot, "list_deal_conversations", list_deals)
    existing = {"D1": None, "D2": "#MV_Some_Other_Form",      # D2: another integration's value
                "D4": "DurianORM"}                            # D4: our own FHC digital value
    monkeypatch.setattr(main.config, "ZOHO_CRM_BLUEPRINT_DIGITAL_VALUE", "DurianORM")

    async def crm(method, path, params=None, json_body=None):
        return {"data": [{"Integration_Source": existing[path.rsplit("/", 1)[-1]]}]}
    monkeypatch.setattr(bf.zoho_crm, "_crm_request", crm)
    writes = {}

    async def update(deal_id, fields):
        writes.setdefault(deal_id, {}).update(fields)
        return True
    monkeypatch.setattr(bf.zoho_crm, "update_deal", update)
    asyncio.run(bf.run(apply=False))
    assert writes == {}                                     # list-only by default
    asyncio.run(bf.run(apply=True))
    assert set(writes) == {"D1", "D2", "D4"}                # the plain deal is untouched
    assert writes["D1"]["Integration_Source"] == "Durian ORM - WhatsApp Campaign"
    assert writes["D1"]["Lead_Source"] == "Whats App Or SMS"
    assert writes["D1"]["Campaign_Source1"] == "whatsapp"
    assert "Integration_Source" not in writes["D2"]         # never overwrites another value
    assert writes["D2"]["Campaign_Name"] == "Grand Festive Offer"
    # our own "DurianORM" is replaced, as a new campaign deal would get
    assert writes["D4"]["Integration_Source"] == "Durian ORM - WhatsApp Campaign"


def test_campaign_fields_are_single_line(monkeypatch):
    import main
    monkeypatch.setattr(main.config, "ZOHO_CRM_CAMPAIGN_CONTENT_FIELD", "Campaign_Content")
    f = main._campaign_deal_fields({"medium": "whatsapp campaign",
                                    "content": "*FLAT 50%* OFF\n\nGive Your Home  A New Look 🪔"})
    assert f["Campaign_Content"] == "*FLAT 50%* OFF Give Your Home A New Look 🪔"


# --- CRM stage → WhatsApp template automation (crm_automation.py) -------------

_WS_TPL = {"name": "durian_ws_qualified", "language": "en_US", "status": "APPROVED",
           "category": "UTILITY", "components": [{"type": "BODY", "text":
           "Hello {{1}}, our workspace expert, {{2}}, will reach out to you shortly."}]}
_WS_FU1 = {"name": "durian_ws_followup_1", "language": "en_US", "status": "APPROVED",
           "category": "MARKETING", "components": [{"type": "BODY", "text":
           "Hello {{1}}, your expert {{2}} is on {{3}}."}]}


def _ws_deal(stage="Qualified Deal (Please Select This )", **extra):
    d = {"id": "555", "Stage": stage, "Deal_Name": "Ravi — DurianORM · WhatsApp",
         "Contact_Name": {"name": "Ravi Kumar", "id": "9"}, "Mobile": "98765 43210",
         "Owner": {"name": "Neha Singh", "email": "neha@durian.in"}, "Deal_No": "D-1",
         "Integration_Source": "Workspaces Office Form", "Layout": {"name": "Home Studio"}}
    d.update(extra)
    return d


class _AutoCW:
    def __init__(self, templates=None, consent="", can_reply=False):
        self.templates = templates if templates is not None else [_WS_TPL, _WS_FU1]
        self.consent, self.sent, self.notes = consent, [], []
        self.can_reply, self.chats = can_reply, []

    async def get_conversation(self, conv_id):
        return {"id": conv_id, "can_reply": self.can_reply}

    async def send_outgoing_message(self, conv_id, content, **_):
        self.chats.append((conv_id, content))
        return {"id": 2}

    async def list_whatsapp_templates(self, inbox_id):
        return self.templates

    async def ensure_whatsapp_conversation(self, inbox_id, phone, name=""):
        return 70, 700

    async def latest_whatsapp_consent(self, contact_id, inbox_id):
        return self.consent

    async def send_template_message(self, conv_id, content, template_params):
        self.sent.append((conv_id, content, template_params))
        return {"id": 1}

    async def post_private_note(self, conv_id, content):
        self.notes.append(content)


def _auto_setup(monkeypatch, rules, deal=None, cw=None, enabled=True, team=None):
    import os
    import tempfile
    import config_store
    import crm_automation as ca
    d = tempfile.mkdtemp()
    monkeypatch.setattr(config_store, "_DB_PATH", os.path.join(d, "cs.db"))
    monkeypatch.setattr(ca, "_DB_PATH", os.path.join(d, "auto.db"))
    config_store.init()
    ca.init()
    config_store.publish({"enabled": enabled, "inbox_id": 25, "team": team or [], "rules": rules},
                         domain=config_store.CRM_AUTOMATION)
    cw = cw or _AutoCW()
    monkeypatch.setattr(ca, "chatwoot", cw)
    state = {"deal": deal or _ws_deal()}

    async def fetch(deal_id):
        return state["deal"]
    monkeypatch.setattr(ca, "_fetch_deal", fetch)
    return ca, cw, state


def _rule(rid="ws_qualified", stage="Qualified Deal (Please Select This )",
          template="durian_ws_qualified", delay=0, variables=None, **extra):
    r = {"id": rid, "name": rid, "enabled": True, "stage": stage,
         "match": [{"field": "Integration_Source", "op": "contains", "value": "workspaces"}],
         "template": template, "language": "", "delay_hours": delay,
         "only_if_still_in_stage": True, "header_media_url": "",
         "variables": variables if variables is not None else
         [{"source": "contact_name", "fallback": "there"},
          {"source": "owner_name", "fallback": "our workspace expert"}]}
    r.update(extra)
    return r


def test_auto_matching_and_variables():
    import crm_automation as ca
    deal = _ws_deal()
    assert ca.stage_matches({"stage": "qualified deal  (please select THIS )"}, deal)
    assert not ca.stage_matches({"stage": "Follow Up"}, deal)
    assert ca.filters_match({"match": [{"field": "Integration_Source", "op": "contains",
                                        "value": "WORKSPACES"}]}, deal)[0]
    ok, why = ca.filters_match({"match": [{"field": "Owner", "op": "equals", "value": "Someone"}]}, deal)
    assert not ok and "Neha Singh" in why                       # object fields compare by name
    assert ca.filters_match({"match": [{"field": "", "op": "equals", "value": ""}]}, deal)[0]
    assert ca.filters_match({"match": [{"field": "Mobile", "op": "not_empty"}]}, deal)[0]
    team = [{"owner": "neha singh", "phone": "+91 99999 11111"}]
    rv = lambda src, fb="": ca.resolve_variable({"source": src, "fallback": fb}, deal, team)
    assert rv("contact_name") == "Ravi Kumar" and rv("first_name") == "Ravi"
    assert rv("owner_name") == "Neha Singh" and rv("owner_phone") == "+91 99999 11111"
    assert rv("field:Integration_Source") == "Workspaces Office Form" and rv("text:hi") == "hi"
    assert ca.resolve_variable({"source": "owner_phone", "fallback": "this number"}, deal, []) \
        == "this number"
    for raw, want in [("98765 43210", "919876543210"), ("+91-98765-43210", "919876543210"),
                      ("098765 43210", "919876543210"), ("12345", "")]:
        assert ca.customer_phone({"Mobile": raw}) == want, raw


def test_auto_sends_once_into_the_conversation(monkeypatch):
    import asyncio
    ca, cw, _ = _auto_setup(monkeypatch, [_rule()])
    out = asyncio.run(ca.handle_deal("555"))
    assert out[0]["status"] == "sent" and len(cw.sent) == 1
    conv, content, params = cw.sent[0]
    assert conv == 700 and params["name"] == "durian_ws_qualified"
    assert params["processed_params"] == {"body": {"1": "Ravi Kumar", "2": "Neha Singh"}}
    assert content.startswith("Hello Ravi Kumar, our workspace expert, Neha Singh")
    assert "CRM automation" in cw.notes[0]
    # Zoho retries / the stage is saved again → never a second message
    assert asyncio.run(ca.handle_deal("555"))[0]["status"] == "already handled"
    assert len(cw.sent) == 1


def test_auto_respects_switch_filter_and_stop(monkeypatch):
    import asyncio
    ca, cw, state = _auto_setup(monkeypatch, [_rule()], enabled=False)
    assert asyncio.run(ca.handle_deal("555"))[0]["detail"] == "automation is switched off"
    ca, cw, state = _auto_setup(monkeypatch, [_rule()], deal=_ws_deal(Integration_Source="FB form"))
    assert asyncio.run(ca.handle_deal("555")) == [] and cw.sent == []   # not a Workspaces deal
    ca, cw, state = _auto_setup(monkeypatch, [_rule()], cw=_AutoCW(consent="OPTED_OUT"))
    res = asyncio.run(ca.handle_deal("555"))[0]
    assert res["status"] == "skipped" and "STOP" in res["detail"] and cw.sent == []


def test_auto_followups_scheduled_and_cancelled_when_deal_moves(monkeypatch):
    import asyncio
    phone_vars = [{"source": "contact_name", "fallback": "there"},
                  {"source": "owner_name", "fallback": "our expert"},
                  {"source": "owner_phone", "fallback": "this number"}]
    rules = [_rule("fu1", "Follow Up", "durian_ws_followup_1", 0, phone_vars),
             _rule("fu2", "Follow Up", "durian_ws_followup_1", 48, phone_vars)]
    ca, cw, state = _auto_setup(monkeypatch, rules, deal=_ws_deal("Follow Up"),
                                team=[{"owner": "Neha Singh", "phone": "+91 99999 11111"}])
    out = {r["rule"]: r["status"] for r in asyncio.run(ca.handle_deal("555"))}
    assert out == {"fu1": "sent", "fu2": "scheduled"} and len(cw.sent) == 1
    assert cw.sent[0][2]["processed_params"]["body"]["3"] == "+91 99999 11111"
    assert asyncio.run(ca.run_due()) == 0                      # not due yet
    with ca._conn() as c:                                      # fast-forward the clock
        c.execute("UPDATE runs SET due_at = '2000-01-01T00:00:00+00:00' WHERE rule_id = 'fu2'")
    state["deal"] = _ws_deal("Interested")                     # lead moved on
    assert asyncio.run(ca.run_due()) == 1 and len(cw.sent) == 1
    fu2 = next(r for r in ca.recent_runs() if r["rule_id"] == "fu2")
    assert fu2["status"] == "cancelled" and "Interested" in fu2["detail"]


def test_auto_due_followup_sends_when_still_in_stage(monkeypatch):
    import asyncio
    ca, cw, state = _auto_setup(monkeypatch, [_rule("fu2", "Follow Up", delay=48)],
                                deal=_ws_deal("Follow Up"))
    asyncio.run(ca.handle_deal("555"))
    with ca._conn() as c:
        c.execute("UPDATE runs SET due_at = '2000-01-01T00:00:00+00:00'")
    asyncio.run(ca.run_due())
    assert len(cw.sent) == 1 and ca.recent_runs()[0]["status"] == "sent"


def test_auto_refuses_mismatched_or_unready_templates(monkeypatch):
    import asyncio
    ca, cw, _ = _auto_setup(monkeypatch, [_rule(variables=[{"source": "contact_name"}])])
    assert asyncio.run(ca.handle_deal("555"))[0]["status"] == "failed"         # 1 var vs 2
    img = dict(_WS_TPL, components=[{"type": "HEADER", "format": "IMAGE"}] + _WS_TPL["components"])
    ca, cw, _ = _auto_setup(monkeypatch, [_rule()], cw=_AutoCW(templates=[img]))
    res = asyncio.run(ca.handle_deal("555"))[0]
    assert res["status"] == "skipped" and "media URL" in res["detail"]
    ca, cw, _ = _auto_setup(monkeypatch, [_rule()], cw=_AutoCW(templates=[]))
    assert "not approved" in asyncio.run(ca.handle_deal("555"))[0]["detail"]
    ca, cw, _ = _auto_setup(monkeypatch, [_rule()], deal=_ws_deal(Mobile=""))
    assert "no valid mobile" in asyncio.run(ca.handle_deal("555"))[0]["detail"]


def test_auto_validate_and_defaults():
    import crm_automation as ca
    v = ca.validate(ca.DEFAULT_DOC)
    assert v["ok"] and len(ca.DEFAULT_DOC["rules"]) == 23
    assert not any(r["enabled"] for r in ca.DEFAULT_DOC["rules"])   # off until filters are set
    bad = {"inbox_id": 25, "rules": [_rule(stage=""), _rule(delay=9999)],
           "team": [{"owner": "X", "phone": "12"}]}
    errs = " ".join(ca.validate(bad)["errors"])
    assert "unique id" in errs and "stage" in errs and "0–720" in errs and "invalid phone" in errs
    open_line = {"lines": [{"id": "fhc", "inbox_id": 25, "match": []}], "rules": []}
    assert "needs a filter" in ca.validate(open_line)["errors"][0]
    orphan = {"lines": ca.DEFAULT_LINES, "rules": [_rule(line="nowhere")]}
    assert "choose a product line" in ca.validate(orphan)["errors"][0]
    qualified = next(r for r in ca.DEFAULT_DOC["rules"] if r["id"] == "ws_qualified")
    assert [v["source"] for v in qualified["variables"]] == \
        ["contact_name", "owner_name", "owner_phone"]           # matches the approved template


def test_auto_studio_owner_shows_team_name_and_variables_fit(monkeypatch):
    # 29 Oct test send: the approved durian_ws_qualified has {{1}} {{2}} {{3}} but the
    # rule filled 2 ("Not sent: template has 3 variables, rule fills 2"), and {{2}} read
    # "our store manager, Durian Full Home Customisation Goregaon" (a studio login).
    import asyncio
    import main
    import crm_automation as ca
    deal = _ws_deal(Owner={"name": "Durian Full Home Customisation Goregaon",
                           "email": "goregaon.homestudio@durian.in"})
    team = [{"owner": "goregaon.homestudio@durian.in", "name": "Rahul Mehta",
             "phone": "+91 98200 00000"}]
    rv = lambda src: ca.resolve_variable({"source": src, "fallback": ""}, deal, team)
    assert rv("owner_name") == "Rahul Mehta" and rv("owner_phone") == "+91 98200 00000"
    assert ca.resolve_variable({"source": "owner_name"}, deal, []) == \
        "Durian Full Home Customisation Goregaon"            # no team row → Zoho owner
    two = [{"source": "contact_name", "fallback": "there"}, {"source": "text:x"}]
    assert ca.fit_variables(two, 3) == two + [{"source": "owner_phone", "fallback": "this number"}]
    assert ca.fit_variables(two, 1) == two[:1]
    # publish refuses a switched-on rule that no longer fits its template
    tpl3 = dict(_WS_FU1, name="durian_ws_qualified")
    doc = {"inbox_id": 25, "team": team, "rules": [_rule()]}
    monkeypatch.setattr(ca, "chatwoot", _AutoCW(templates=[tpl3]))
    v = asyncio.run(main._crm_automation_check(doc))
    assert not v["ok"] and "has 3 variables but the rule fills 2" in v["errors"][0]
    doc["rules"][0]["variables"] = ca.fit_variables(doc["rules"][0]["variables"], 3)
    assert asyncio.run(main._crm_automation_check(doc))["ok"]
    # and the fitted rule sends name + manager + phone
    ca2, cw, _ = _auto_setup(monkeypatch, doc["rules"], deal=deal, team=team,
                             cw=_AutoCW(templates=[tpl3]))
    assert asyncio.run(ca2.handle_deal("555"))[0]["status"] == "sent"
    assert cw.sent[0][2]["processed_params"]["body"] == \
        {"1": "Ravi Kumar", "2": "Rahul Mehta", "3": "+91 98200 00000"}


def _line_doc(rules, furniture_on=True):
    import crm_automation as ca
    lines = [dict(ln) for ln in ca.DEFAULT_LINES]
    lines[1]["enabled"] = furniture_on
    return {"enabled": True, "team": [], "lines": lines, "rules": rules}


_FUR = dict(Layout={"name": "Standard"}, Business_Verticals=["Furniture"],
            Business_Type_New="Retail")


def test_auto_lines_keep_each_deal_with_its_own_product():
    import crm_automation as ca
    doc = _line_doc([])
    fhc, fur = {"line": "fhc"}, {"line": "furniture"}
    home = _ws_deal()
    furniture = _ws_deal(**_FUR)
    assert ca.rule_applies(doc, fhc, home)[0] and not ca.rule_applies(doc, fhc, furniture)[0]
    assert ca.rule_applies(doc, fur, furniture)[0] and not ca.rule_applies(doc, fur, home)[0]
    # Facebook lead forms leave the vertical blank: still a furniture deal
    assert ca.rule_applies(doc, fur, _ws_deal(Layout={"name": "Standard"}))[0]
    for other in ({"Business_Verticals": ["Doors"]}, {"Business_Verticals": ["Franchise"]},
                  {"Business_Verticals": ["Laminates"]}, {"Business_Type_New": "Project"}):
        assert not ca.rule_applies(doc, fur, _ws_deal(**{**_FUR, **other}))[0]
    assert not ca.rule_applies(doc, {"line": "doors"}, furniture)[0]
    off = _line_doc([], furniture_on=False)
    ok, why = ca.rule_applies(off, fur, furniture)
    assert not ok and "switched off" in why


def test_auto_old_document_becomes_fhc_with_the_home_studio_filter(monkeypatch):
    import asyncio
    ca, cw, state = _auto_setup(monkeypatch, [_rule(match=[])], deal=_ws_deal(**_FUR))
    doc = ca.get_doc()
    assert doc["rules"][0]["line"] == "fhc" and doc["lines"][0]["inbox_id"] == 25
    assert not doc["lines"][1]["enabled"]
    assert not any(r["enabled"] for r in doc["rules"] if r["line"] == "furniture")
    assert asyncio.run(ca.handle_deal("555")) == [] and not cw.sent     # furniture deal
    state["deal"] = _ws_deal()
    assert asyncio.run(ca.handle_deal("555"))[0]["status"] == "sent"


class _PerInboxCW(_AutoCW):
    def __init__(self, by_inbox):
        super().__init__()
        self.by_inbox, self.inboxes = by_inbox, []

    async def list_whatsapp_templates(self, inbox_id):
        return self.by_inbox.get(inbox_id, [])

    async def ensure_whatsapp_conversation(self, inbox_id, phone, name=""):
        self.inboxes.append(inbox_id)
        return 70, 700


def test_auto_each_line_sends_its_own_template_from_its_own_number(monkeypatch):
    import asyncio
    import config_store
    fur_tpl = dict(_WS_TPL, name="fur_crm_qualified")
    cw = _PerInboxCW({25: [_WS_TPL], 29: [fur_tpl]})
    rules = [_rule(match=[], line="fhc"),
             _rule("fur_qualified", template="fur_crm_qualified", match=[], line="furniture")]
    ca, cw, state = _auto_setup(monkeypatch, rules, cw=cw)
    config_store.publish(_line_doc(rules), domain=config_store.CRM_AUTOMATION)
    state["deal"] = _ws_deal(**_FUR)
    assert [r["rule"] for r in asyncio.run(ca.handle_deal("1"))] == ["fur_qualified"]
    assert cw.inboxes == [29] and cw.sent[0][2]["name"] == "fur_crm_qualified"


def test_auto_a_template_on_the_other_number_is_never_used(monkeypatch):
    import asyncio
    import config_store
    cw = _PerInboxCW({25: [_WS_TPL], 29: []})
    rules = [_rule("fur_qualified", match=[], line="furniture")]     # FHC's template
    ca, cw, state = _auto_setup(monkeypatch, rules, cw=cw)
    config_store.publish(_line_doc(rules), domain=config_store.CRM_AUTOMATION)
    state["deal"] = _ws_deal(**_FUR)
    res = asyncio.run(ca.handle_deal("1"))
    assert res[0]["status"] == "skipped" and "not approved" in res[0]["detail"] and not cw.sent


def test_auto_due_follow_up_cancelled_when_the_line_is_switched_off(monkeypatch):
    import asyncio
    import config_store
    rules = [_rule("fur_followup_2", stage="Follow Up", template="durian_ws_followup_1",
                   delay=48, match=[], line="furniture")]
    ca, cw, state = _auto_setup(monkeypatch, rules, deal=_ws_deal("Follow Up", **_FUR))
    config_store.publish(_line_doc(rules), domain=config_store.CRM_AUTOMATION)
    assert asyncio.run(ca.handle_deal("1"))[0]["status"] == "scheduled"
    config_store.publish(_line_doc(rules, furniture_on=False), domain=config_store.CRM_AUTOMATION)
    with ca._conn() as c:
        c.execute("UPDATE runs SET due_at = '2000-01-01T00:00:00+00:00'")
    asyncio.run(ca.run_due())
    assert not cw.sent
    with ca._conn() as c:
        row = c.execute("SELECT status, detail FROM runs").fetchone()
    assert row["status"] == "cancelled" and "switched off" in row["detail"]


def test_auto_manager_name_and_phone_found_without_a_sales_team_row(monkeypatch):
    # The Sales team list should be an override, not a list to keep up: a studio
    # login's manager + phone come from Settings → Stores, else from Zoho.
    import crm_automation as ca
    import owner_sync
    import store_locator
    stores = [
        {"id": "f1", "name": "Durian Furniture - Hyderabad - Kompally", "crm_owner_id": "HYD",
         "manager": "Furniture Mgr", "phone": "040 1111 1111"},
        {"id": "h1", "name": "Durian Full Home Customisation - Hyderabad - Kompally",
         "crm_owner_id": "HYD", "manager": "Studio Mgr", "phone": "040 2222 2222"},
        {"id": "g1", "name": "Durian Full Home Customisation - Mumbai - Goregaon",
         "crm_owner_id": "GOR", "manager": "Rahul Mehta", "phone": ""},
    ]
    monkeypatch.setattr(store_locator, "_stores", lambda: stores)
    snap = {"active": {"GOR": {"manager_name": "Zoho Mgr", "manager_phone": "+91 98200 00000"},
                       "SP": {"phone": "+91 90000 00009"}}}
    monkeypatch.setattr(owner_sync, "_load", lambda: snap)
    deal = lambda oid, name: _ws_deal(Owner={"id": oid, "name": name})
    # one login owns two stores → the store named like the owner wins
    hyd = ca.exec_contact(deal("HYD", "Durian Full Home Customisation Hyderabad"), [])
    assert hyd == {"name": "Studio Mgr", "phone": "040 2222 2222"}
    # store has the manager but no phone → Zoho's Manager Phone fills the gap
    gor = ca.exec_contact(deal("GOR", "Durian Full Home Customisation Goregaon"), [])
    assert gor == {"name": "Rahul Mehta", "phone": "+91 98200 00000"}
    # a salesperson with no store → their own name and Zoho number
    assert ca.exec_contact(deal("SP", "Neha Singh"), []) == \
        {"name": "Neha Singh", "phone": "+91 90000 00009"}
    # a Sales team row still overrides, value by value
    row = [{"owner": "Durian Full Home Customisation Goregaon", "name": "", "phone": "+91 1"}]
    assert ca.exec_contact(deal("GOR", "Durian Full Home Customisation Goregaon"), row) == \
        {"name": "Rahul Mehta", "phone": "+91 1"}
    assert ca.resolve_variable({"source": "owner_phone"},
                               deal("HYD", "Durian Full Home Customisation Hyderabad"), []) \
        == "040 2222 2222"
    # nothing known anywhere → the rule's fallback
    assert ca.resolve_variable({"source": "owner_phone", "fallback": "this number"},
                               deal("NONE", "Somebody"), []) == "this number"


def test_auto_webhook_security_and_dispatch(monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient
    import main
    client = TestClient(main.app)
    monkeypatch.setattr(main.config, "CRM_AUTOMATION_WEBHOOK_SECRET", "")
    assert client.post("/crm/stage-changed?key=x", json={"deal_id": "1"}).status_code == 503
    monkeypatch.setattr(main.config, "CRM_AUTOMATION_WEBHOOK_SECRET", "s3")
    assert client.post("/crm/stage-changed?key=no", json={"deal_id": "1"}).status_code == 401
    assert client.post("/crm/stage-changed?key=s3", json={}).status_code == 422
    seen = []

    async def handle(deal_id):
        seen.append(deal_id)
        return []
    monkeypatch.setattr(main.crm_automation, "handle_deal", handle)
    r = client.post("/crm/stage-changed?key=s3", data={"id": "3608871000639735034"})  # Zoho form post
    assert r.status_code == 200 and r.json()["deal_id"] == "3608871000639735034"
    assert seen == ["3608871000639735034"]
    # the other ways a Zoho webhook can carry the deal id
    client.post("/crm/stage-changed?key=s3", json={"deal_id": "111"})
    client.post("/crm/stage-changed?key=s3&deal_id=222")
    client.post("/crm/stage-changed?key=s3", files={"deal_id": (None, "333")})   # form-data
    assert seen[1:] == ["111", "222", "333"]
    # a Leads "on create" workflow sends lead_id to the same URL
    leads = []

    async def handle_lead(lead_id):
        leads.append(lead_id)
        return []
    monkeypatch.setattr(main.crm_automation, "handle_lead", handle_lead)
    r = client.post("/crm/stage-changed?key=s3", json={"lead_id": "3608871000650000001"})
    assert r.status_code == 200 and r.json()["lead_id"] == "3608871000650000001"
    assert leads == ["3608871000650000001"] and seen[1:] == ["111", "222", "333"]
    assert client.post("/crm/stage-changed?key=s3", json={"lead_id": "abc"}).status_code == 422


def test_price_shorthand_comment_gets_dm_invite():
    # convs 9477 / 10284: "Pp" got "Welcome to Durian Furniture. How may we assist you today?"
    for pp in ("Pp", "pp", "PP?", "P.P", "p p", "Pp pls", "price plz", "Price?", "rate?",
               "Pp 🙏", "pp please"):
        assert sa.is_price_shorthand(pp), pp
    for other in ("Hi", "pretty", "Happy", "price of this sofa in Delhi?", "Pappu", "app",
                  "nice price", ""):
        assert not sa.is_price_shorthand(other), other
    greet = "Hello! Welcome to Durian Furniture. How may we assist you today? – Team Durian"
    assert sa.price_comment_line("Pp", greet) == sa._COMMENT_PRICE_LINE
    assert sa.comment_violation(sa._COMMENT_PRICE_LINE) == ""
    # a reply that already invites a DM, or a comment that isn't shorthand, is kept
    assert sa.price_comment_line("Pp", "Thank you! Please DM us for the Quinn recliner's price.") == ""
    assert sa.price_comment_line("Love this!", greet) == ""
    assert sa.is_low_value_comment("Pp") is False


def test_off_scope_advice_is_replaced():
    # FHC WhatsApp, 24 Oct: "what to do if I am feeling tired"
    tired = ("Please take a break, drink some water, and rest in a comfortable place. "
             "If the tiredness comes with chest pain, please seek medical help promptly.")
    assert sa.off_scope_line(tired) == sa._OFF_SCOPE_LINE
    assert sa.off_scope_line("You should consult a lawyer for that.") == sa._OFF_SCOPE_LINE
    # in-scope replies, small talk and kitchen fittings pass untouched
    for ok in ("Sorry to hear that, Vaibhav. Please take some rest — we can continue "
               "with your kitchen redesign whenever you feel ready.",
               "We can add a tall unit with a medicine drawer next to the fridge.",
               "Our Kirti Nagar showroom is open 11 AM to 9 PM, all days.",
               "EMI options available"):
        assert sa.off_scope_line(ok) == ""
    # the fixed lines themselves pass the other guardrails
    line = sa._OFF_SCOPE_LINE
    assert not sa.comment_violation(line) and not sa.link_violation(line)
    assert sa.off_scope_line(line) == ""


def test_home_studio_deals_are_created_digital(monkeypatch):
    # Agent / Create-Deal FHC deals carried no fhc_blueprint, so Integration
    # Source stayed empty and Zoho put them in the Offline Blueprint.
    import main
    monkeypatch.setattr(main.config, "ZOHO_CRM_HOME_STUDIO_LAYOUT", "Home Studio")
    assert main._blueprint_mode({}, "Home Studio") == "digital"
    assert main._blueprint_mode({"fhc_blueprint": "Digital"}, "Home Studio") == "digital"
    assert main._blueprint_mode({"fhc_blueprint": "offline"}, "Home Studio") == "offline"  # studio visit
    assert main._blueprint_mode({}, "Standard") == ""                                       # not FHC
    monkeypatch.setattr(main.config, "ZOHO_CRM_HOME_STUDIO_LAYOUT", "")
    assert main._blueprint_mode({}, "Standard") == ""


def test_furniture_account_defaults_to_furniture():
    now = sa.datetime(2026, 10, 26, 12, 0, tzinfo=sa.timezone.utc)
    furn = sa._system_prompt("dm", "Whatsapp Furniture", "furniture", now, "", "", 1,
                             channel="whatsapp")
    assert "THIS IS THE FURNITURE ACCOUNT" in furn and "NEVER offer doors" in furn
    fhc = sa._system_prompt("dm", "Whatsapp FHC", "fhc", now, "", "", 1, channel="whatsapp")
    assert "THIS IS THE FURNITURE ACCOUNT" not in fhc
    assert "FULL HOME CUSTOMISATION ACCOUNT" in fhc


def test_owner_sync_swaps_dead_owners_and_audits(monkeypatch):
    """A deactivated/deleted Zoho owner never fails a deal (conv 11191): a
    same-named successor, else the fallback (Customer Support - Marketing Team,
    ISS-849 — never the reporting manager)."""
    import owner_sync
    monkeypatch.setattr(owner_sync, "_state", {
        "at": "2026-10-28T08:45:00+05:30",
        "active": {"602": {"id": "602", "name": "Delhi Private Project", "email": "bhanu@x.in", "reports_to": ""},
                   "900": {"id": "900", "name": "Franchise Team", "email": "fr@x.in", "reports_to": ""},
                   "1":   {"id": "1", "name": "Saharsh", "email": "s@x.in", "reports_to": ""}},
        "inactive": {"333": {"id": "333", "name": "Darbhanga Dealer", "email": "d@x.in", "reports_to": "900"}},
        "names": {"355": "Delhi Private Project_", "278": "RAJ KUMAR SINGH"}})
    fallback = {"owner_id": "1", "owner_email": "s@x.in"}
    assert owner_sync.status("602") == "active" and owner_sync.status("333") == "deactivated"
    assert owner_sync.status("355") == "deleted"
    # live owner kept untouched
    keep = {"owner_id": "602", "owner_email": "bhanu@x.in", "location": "private:Delhi"}
    assert owner_sync.live_owner(keep, fallback) == (keep, "")
    # deleted, renamed role → same-name successor (keeps location/vertical)
    new, note = owner_sync.live_owner({"owner_id": "355", "location": "private:Delhi"}, fallback)
    assert new["owner_id"] == "602" and new["location"] == "private:Delhi"
    assert "same Zoho user name" in note
    # deactivated → the fallback, not their reporting manager (ISS-849)
    new, note = owner_sync.live_owner({"owner_id": "333"}, fallback)
    assert new == fallback and "Saharsh" in note and "fallback" in note
    # deleted, no successor → fallback
    new, note = owner_sync.live_owner({"owner_id": "278"}, fallback)
    assert new == fallback and "fallback" in note
    # no snapshot yet → never swap
    monkeypatch.setattr(owner_sync, "_state", {"at": None, "active": {}})
    assert owner_sync.status("355") == "unknown"
    assert owner_sync.live_owner({"owner_id": "355"}, fallback)[0]["owner_id"] == "355"


def test_owner_sync_audit_lists_routing_and_store_slots(monkeypatch):
    import owner_sync
    monkeypatch.setattr(owner_sync, "_state", {
        "at": "x", "active": {"602": {"id": "602", "name": "Delhi Private Project", "email": "b@x.in", "reports_to": ""}},
        "inactive": {}, "names": {"355": "Delhi Private Project_"}})
    monkeypatch.setattr(owner_sync.classifier, "get_routing_rules", lambda *a, **k: {
        "crm_owner_routing_private": {"Delhi": {"owner_email": "a@x.in", "owner_id": "355"}},
        "crm_owner_routing_govt_bulk": {"Kolkata": [{"owner_email": "b@x.in", "owner_id": "602"},
                                                    {"owner_email": "v@x.in", "owner_id": "777"}]},
        "crm_owner_routing": {"Parked": {"owner_email": "p@x.in", "owner_id": "888"}}})
    monkeypatch.setattr(owner_sync.store_locator, "_stores", lambda: [
        {"id": "s1", "name": "Ludhiana Store", "crm_owner_id": "246"}, {"id": "s2", "name": "No owner"}])
    rep = owner_sync.audit()
    rows = {(p["kind"], p["label"]): p for p in rep["problems"]}
    assert set(rows) == {("routing", "Delhi"), ("routing", "Kolkata · #2"), ("store", "Ludhiana Store")}
    assert rows[("routing", "Delhi")]["successor"]["id"] == "602"
    assert rows[("store", "Ludhiana Store")]["status"] == "deleted"
    assert "888" not in {p["owner_id"] for p in rep["problems"]}   # parked retail matrix ignored


def test_dead_owner_falls_back_to_customer_support_marketing(monkeypatch):
    """ISS-849: every deactivated owner's deal goes to the central fallback
    (Customer Support - Marketing Team), keeping the line's vertical."""
    import main
    rules = {"crm_owner_routing_govt_bulk": {
        "Uttrakhand and Punjab": [{"owner_email": "raj@x.in", "owner_id": "278"}],
        main.SAHARSH_TERRITORY_KEY: [{"owner_email": "saharsh@x.in", "owner_id": "1"}]},
        "crm_owner_routing_fallback": {"owner_email": "hello@x.in", "owner_id": "9"}}
    monkeypatch.setattr(main.classifier, "_ROUTING_RULES", rules)
    assert main._dead_owner_fallback({"owner_id": "278"})["owner_id"] == "9"
    fb = main._dead_owner_fallback({"owner_id": "555", "vertical": "FHC"})
    assert fb["owner_id"] == "9" and fb["vertical"] == "FHC"


def test_store_map_link_is_the_stores_own_google_listing(monkeypatch):
    """FHC Kirti Nagar's card opened the Durian Furniture store in the same
    building — each store now gets its own GBP listing's link (same vertical)."""
    import store_maps
    import store_locator
    L = lambda title, pin, link, locality="": store_maps._listing({    # noqa: E731
        "title": title, "metadata": {"mapsUri": link},
        "storefrontAddress": {"postalCode": pin, "locality": locality}})
    listings = [L("Durian Furniture - Delhi - Kirti Nagar", "110015", "cid-furn-kn"),
                L("Durian Full Home Customisation", "110015", "cid-fhc-kn", "Delhi"),
                L("Durian Experience Centre for Doors - Kirti Nagar", "110015", "cid-doors-kn"),
                L("Durian Furniture - Noida - Sector 10", "201301", "cid-furn-n10"),
                L("Durian Furniture - Noida - Sector 49", "201303", "cid-furn-n49"),
                L("Durian Project Office- Bhopal", "462001", "cid-office")]
    assert listings[-1] is None                       # project offices aren't stores
    monkeypatch.setattr(store_maps, "_listings", [x for x in listings if x])
    monkeypatch.setattr(store_maps.config, "STORE_MAPS_FROM_GBP", True)
    fhc = {"id": "f", "primary_vertical": "fhc", "name": "Durian Full Home Customisation - Delhi - Kirti Nagar",
           "pincode": "110015", "map_url": "short-link-of-the-furniture-store"}
    assert store_maps.link_for(fhc) == "cid-fhc-kn"
    assert store_maps.link_for({**fhc, "primary_vertical": "doors", "name": "Durian Doors - Kirti Nagar"}) == "cid-doors-kn"
    # a wrong pincode in the sheet never pulls another place's listing
    noida10 = {"primary_vertical": "furniture", "name": "Durian Furniture - Noida - Sector 10", "pincode": "110015"}
    assert store_maps.link_for(noida10) == "cid-furn-n10"
    assert store_maps.link_for({"primary_vertical": "furniture", "name": "Durian Furniture - Gurgaon JMD",
                                "pincode": "110015"}) == ""
    # the card uses it; a map_url set in Settings still wins; kill switch
    monkeypatch.setattr(store_locator, "_floor", lambda: [fhc])
    monkeypatch.setattr(store_locator, "_override_doc", lambda: {})
    assert store_locator._stores()[0]["map_url"] == "cid-fhc-kn"
    monkeypatch.setattr(store_locator, "_override_doc", lambda: {"stores": {"f": {"map_url": "set-in-settings"}}})
    assert store_locator._stores()[0]["map_url"] == "set-in-settings"
    monkeypatch.setattr(store_maps.config, "STORE_MAPS_FROM_GBP", False)
    assert store_maps.link_for(fhc) == ""


def test_idle_followup_then_resolve_timeline(monkeypatch):
    """WhatsApp chats the AI owns: one follow-up ~20h after the customer's last
    message (inside the 24h window, never at night), resolved 24h after it."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import idle_followup as idle
    monkeypatch.setattr(idle.config, "IDLE_FOLLOWUP_AFTER_HOURS", 20.0)
    monkeypatch.setattr(idle.config, "IDLE_RESOLVE_AFTER_HOURS", 24.0)
    monkeypatch.setattr(idle.config, "IDLE_SWEEP_MINUTES", 15)
    ist = lambda d, h, m=0: datetime(2026, 10, d, h, m, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp()  # noqa: E731
    H = 3600
    t_in = ist(10, 14)                                   # customer wrote 2 PM
    msgs = [{"id": 1, "message_type": 0, "created_at": t_in, "content": "kitchen price?"},
            {"id": 2, "message_type": 1, "created_at": t_in + 60, "content": "Sure — your city?"},
            {"id": 3, "message_type": 2, "private": True, "created_at": t_in + 70, "content": "note"}]
    conv = {"custom_attributes": {}, "meta": {}, "labels": []}
    assert idle.decide(conv, msgs, t_in + 10 * H) == ""              # too early
    assert idle.decide(conv, msgs, t_in + 20 * H) == "follow_up"    # 10 AM next day
    # followed up → resolve only 24h after the follow-up
    conv["custom_attributes"] = {"idle_followup_for": "1", "idle_followup_at": t_in + 20 * H}
    assert idle.decide(conv, msgs, t_in + 30 * H) == ""
    assert idle.decide(conv, msgs, t_in + 44 * H) == "resolve"
    # the customer replied → waiting on us, never touched
    assert idle.decide(conv, msgs + [{"id": 4, "message_type": 0, "created_at": t_in + 21 * H}],
                       t_in + 50 * H) == ""
    # backlog: window long closed, no follow-up possible → resolve
    assert idle.decide({"custom_attributes": {}, "meta": {}}, msgs, t_in + 5 * 24 * H) == "resolve"
    # never a human's chat, a chat waiting on a team, or a stood-down chat
    human = {"custom_attributes": {}, "meta": {"assignee": {"name": "Neha Singh"}}}
    assert idle.decide(human, msgs, t_in + 20 * H) == ""
    assert idle.decide({"custom_attributes": {}, "meta": {}, "labels": ["agent-needed"]},
                       msgs, t_in + 5 * 24 * H) == ""
    # ISS-1020: waiting for a call from our team — never nudged or resolved
    assert idle.decide({"custom_attributes": {}, "meta": {}, "labels": ["follow-up-call"]},
                       msgs, t_in + 5 * 24 * H) == ""
    assert idle.decide({"custom_attributes": {"agent_mode_standdown": True}, "meta": {}},
                       msgs, t_in + 20 * H) == ""
    # outbound-only thread (campaign the customer never answered) → left alone
    assert idle.decide({"custom_attributes": {}, "meta": {}}, msgs[1:], t_in + 5 * 24 * H) == ""
    # night: customer wrote 1 AM → 20h lands at 9 PM (quiet) and the window closes
    # 12:30 AM → follow up at the last daytime sweep before 9 PM instead
    t_night = ist(11, 1)
    assert not idle.follow_up_due(ist(11, 20, 30), t_night)          # 19.5h, still daytime ahead
    assert idle.follow_up_due(ist(11, 20, 50), t_night)              # last sweep before 9 PM
    assert not idle.follow_up_due(ist(11, 22), t_night)              # never at night


def test_idle_followup_draft_falls_back_on_unsafe_text(monkeypatch):
    import asyncio
    import idle_followup as idle

    class _R:
        def __init__(self, text):
            self.choices = [type("C", (), {"message": type("M", (), {"content": text})()})()]

    def client(text):
        async def create(**_):
            return _R(text)
        return type("X", (), {"chat": type("Y", (), {"completions": type("Z", (), {"create": staticmethod(create)})()})()})()
    conv = {"id": 9, "meta": {"sender": {"name": "Disha Shah"}}}
    msgs = [{"message_type": 0, "content": "modular kitchen"}, {"message_type": 1, "content": "Your city?"}]
    monkeypatch.setattr(idle.sa, "_client", client("Hi Disha, shall we share our Kirti Nagar studio details?"))
    assert asyncio.run(idle._draft(conv, msgs, "fhc")).startswith("Hi Disha, shall we")
    monkeypatch.setattr(idle.sa, "_client", client("Hi Disha, our kitchens start at ₹1,20,000!"))
    assert asyncio.run(idle._draft(conv, msgs, "fhc")) == idle._FALLBACK["fhc"].format(name=" Disha")


def test_closed_deal_frees_its_line_for_a_new_enquiry(monkeypatch):
    """conv 6205: a returning FHC customer (old deal Closed Lost) asked for a
    call from the Delhi studio — "already registered" on the dead deal, no new
    deal, and the call request vanished. A closed deal no longer holds its line."""
    import asyncio
    ca = {"crm_deal_id": "OLD", "phase2_category": "full_home_customization",
          "crm_deal_stage": "Closed Lost"}
    assert sa._deal_lines(ca) == {}
    assert sa._deal_lines(ca, include_closed=True) == {"fhc": "OLD"}
    assert sa._line_closed(ca, "fhc") and not sa._line_closed(ca, "doors")
    assert sa._deal_lines({**ca, "crm_deal_stage": "Qualification"}) == {"fhc": "OLD"}

    # register_enquiry: a live check finds the line's deal closed → a NEW deal
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    monkeypatch.setattr(sa.store_locator, "upcoming", lambda *a, **k: None)
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: {"card_name": "Studio"})
    monkeypatch.setattr(sa, "chatwoot", _DealFakeChatwoot())
    calls = []

    async def creator(conv_id, agent_name="", allow_duplicate=False):
        calls.append(allow_duplicate)
        return {"deal_id": "NEW", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)

    async def stage(deal_id):
        return "Closed Lost"
    monkeypatch.setattr(sa.zoho_crm, "get_deal_stage", stage)
    ctx = _register_ctx()
    ctx["conv"]["custom_attributes"] = {"crm_deal_id": "OLD", "phase2_category": "full_home_customization",
                                        "enquiry_customer_name": "Rajeshri"}
    r = asyncio.run(sa._sk_register(ctx, line="fhc", city="Delhi", name="Rajeshri",
                                    name_confirmed=True))
    assert r.get("deal_created") is True and not r.get("already_registered")
    assert calls == [True]                              # a fresh deal, not the old one back
    assert ctx["conv"]["custom_attributes"]["crm_closed_deals"] == ["OLD"]

    # an OPEN deal on the line is still "already registered"
    async def open_stage(deal_id):
        return "Qualification"
    monkeypatch.setattr(sa.zoho_crm, "get_deal_stage", open_stage)
    ctx2 = _register_ctx()
    ctx2["conv"]["custom_attributes"] = {"crm_deal_id": "OPEN", "phase2_category": "full_home_customization",
                                         "enquiry_customer_name": "Rajeshri"}
    r2 = asyncio.run(sa._sk_register(ctx2, line="fhc", city="Delhi", name="Rajeshri",
                                     name_confirmed=True))
    assert r2.get("already_registered") is True


def test_pending_handoff_keeps_agent_needed(monkeypatch):
    """The agent's next reply must not clear a hand-over still waiting on us."""
    import asyncio
    removed = []

    class _CW:
        async def get_profile(self):
            return {"id": 1}

        async def assign_agent(self, *a):
            pass

        async def remove_label(self, conv_id, lbl):
            removed.append(lbl)
    monkeypatch.setattr(sa, "chatwoot", _CW())
    pending = {"labels": ["agent-needed"], "custom_attributes": {sa._HANDOFF_SENT_ATTR: "x"},
               "meta": {"assignee": {"name": "DurianAI"}}}
    asyncio.run(sa._mark_agent_owned(pending, 1, "whatsapp"))
    assert removed == []
    asyncio.run(sa._mark_agent_owned({"labels": ["agent-needed"], "custom_attributes": {},
                                      "meta": {"assignee": {"name": "DurianAI"}}}, 1, "whatsapp"))
    assert removed == ["agent-needed", "agent-needed-whatsapp"]


def test_review_photos_full_size_links():
    # conv 12052: Google sends only thumbnail links; =s0 serves the original.
    import google_reviews as gr
    base = "https://lh3.googleusercontent.com/grass-cs/AABkm"
    rv = {"reviewMediaItems": [
        {"thumbnailUrl": base + "1=k-no"},
        {"googleUrl": base + "2"},
        {"thumbnailUrl": "http://insecure.example/x=k"},
    ]}
    assert gr.review_photo_urls(rv) == [base + "1=s0", base + "2=s0"]
    assert gr.review_photo_urls({}) == []
    many = {"reviewMediaItems": [{"thumbnailUrl": f"{base}{i}=k-no"} for i in range(15)]}
    assert len(gr.review_photo_urls(many)) == gr.MAX_REVIEW_PHOTOS


def test_review_message_falls_back_to_text_when_attach_fails(monkeypatch):
    import asyncio
    import chatwoot
    import reviews_poller as rp
    calls = []

    async def files_fail(*a, **k):
        raise RuntimeError("413")

    async def text(conv_id, body, message_type="incoming"):
        calls.append(body)
        return {"id": 7}

    monkeypatch.setattr(chatwoot, "create_message_with_files", files_fail)
    monkeypatch.setattr(chatwoot, "create_message", text)
    photo = ("review-photo-1.jpg", b"x", "image/jpeg")
    assert asyncio.run(rp._post_review_message(1, "review", [photo])) == {"id": 7}
    assert calls == ["review"]
    rv = {"photos": ["a", "b"]}
    assert "2 photos from the customer" in rp._photos_line(rv, [photo, photo])
    assert "open the review on Google" in rp._photos_line(rv, [])
    assert rp._photos_line({"photos": []}, []) == ""


def test_low_star_forward_attaches_review_photos(monkeypatch):
    import asyncio
    import chatwoot
    import config
    import reviews_poller as rp
    sent = {}

    async def contact(**k): return (1, "src")
    async def conv(**k): return 99
    async def note(*a, **k): return {}

    async def with_files(conv_id, body, to, files, cc_emails=None):
        sent.update(body=body, files=files, to=to)
        return {}

    async def plain(*a, **k):
        raise AssertionError("photos must go on the email")

    monkeypatch.setattr(config, "REVIEW_ESCALATION_INBOX_ID", 5)
    monkeypatch.setattr(rp, "_match_store_forward",
                        lambda t: {"email": "store@example.com", "cc": [], "store": "JP Nagar"})
    monkeypatch.setattr(chatwoot, "create_contact", contact)
    monkeypatch.setattr(chatwoot, "create_conversation", conv)
    monkeypatch.setattr(chatwoot, "post_private_note", note)
    monkeypatch.setattr(chatwoot, "send_email_with_attachments", with_files)
    monkeypatch.setattr(chatwoot, "send_outgoing_message", plain)
    rv = {"review_id": "r1", "stars": 1, "comment": "poor stitching", "reviewer": "A",
          "create_time": "", "photos": ["u1", "u2"]}
    photos = [("review-photo-1.jpg", b"1", "image/jpeg"),
              ("review-photo-2.jpg", b"2", "image/jpeg")]
    asyncio.run(rp._forward_low_star_review(rv, "JP Nagar", 12, case="", photos=photos))
    assert sent["files"] == photos and sent["to"] == "store@example.com"
    assert "• Photos: 2 shared by the customer (attached)" in sent["body"]


def test_website_fhc_runs_on_agent(monkeypatch):
    # The FHC website section moves off the menu bot onto the agent: its own
    # greeting + buttons, and the prompt explains those buttons, not furniture's.
    import asyncio, main, social_agent as sa
    from datetime import datetime
    sent = []

    async def send(conv_id, text, items):
        sent.append((text, [i["title"] for i in items]))

    async def merge(conv_id, attrs):
        pass
    monkeypatch.setattr(main.chatwoot, "send_interactive_buttons", send)
    monkeypatch.setattr(main.chatwoot, "merge_custom_attributes", merge)
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_WEBSITE_INBOXES",
                        {"32": "furniture", "26": "fhc"})
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_ENABLED", True)
    monkeypatch.setattr(main.config, "SOCIAL_AGENT_CONTACT_ALLOWLIST", [])
    fhc_site = {"inbox_id": 26, "custom_attributes": {}, "meta": {}}
    assert main._social_channel_for("Channel::WebWidget", fhc_site) == "website"
    assert sa.eligible(fhc_site, "website")
    assert asyncio.run(main._maybe_send_website_menu(fhc_site, 1, "hi")) == {"handled": "website_menu"}
    text, titles = sent[0]
    assert "Full Home" in text and titles == ["Product enquiry", "Store address", "Other help"]
    fhc = sa._system_prompt("", "Website FHC Bot", "fhc", datetime.now(), "", "", 1,
                            "", "", channel="website")
    assert "Product enquiry" in fhc and "Track your Order" not in fhc
    furniture = sa._system_prompt("", "Furniture Bot", "furniture", datetime.now(), "", "", 1,
                                  "", "", channel="website")
    assert "Track your Order" in furniture and "Product enquiry" not in furniture


def _review_categories_store(monkeypatch, doc=None):
    import os, tempfile, config_store
    monkeypatch.setattr(config_store, "_DB_PATH",
                        os.path.join(tempfile.mkdtemp(), "config_store.db"))
    config_store.init()
    if doc is not None:
        config_store.publish(doc, domain=config_store.REVIEW_CATEGORIES)


def test_review_categories_merge_ui_added_and_disabled(monkeypatch):
    # Settings → Review Categories adds a category (with a "use when" line) and
    # switches a built-in one off; the YAML cases stay the floor.
    import review_reply as rr
    _review_categories_store(monkeypatch, {"furniture": {
        "positive_warranty": {"sentiment": "positive", "description": "praises the warranty"},
        "positive_price": {"disabled": True},
        "positive_staff": {"description": "names a salesperson"},
    }})
    cases = rr.review_categories("furniture")
    assert cases["positive_warranty"]["options"] == [] and not cases["positive_warranty"]["builtin"]
    assert "positive_price" not in cases
    assert cases["positive_staff"]["description"] == "names a salesperson"
    assert len(cases["positive_staff"]["options"]) == 10
    assert "positive_warranty" not in rr.review_categories("doors")
    prompt = rr._review_case_prompt("furniture", cases, 5)
    assert "positive_warranty  (positive) — use when: praises the warranty" in prompt


def test_review_new_category_offered_only_with_replies(monkeypatch):
    # A new category is offered to the classifier only once it has a reply
    # (its canned responses); then its reply is what goes out.
    import asyncio, json, types, review_reply as rr, reviews_state
    _review_categories_store(monkeypatch, {"furniture": {
        "positive_warranty": {"sentiment": "positive", "description": "praises the warranty"}}})
    seen = {}

    async def create(**kw):
        enum = kw["response_format"]["json_schema"]["schema"]["properties"]["case"]["enum"]
        seen["enum"] = enum
        pick = "positive_warranty" if "positive_warranty" in enum else "positive_generic"
        content = json.dumps({"case": pick, "needs_human": False, "staff_member": "",
                              "product": "", "reasoning": "r"})
        return types.SimpleNamespace(choices=[types.SimpleNamespace(
            message=types.SimpleNamespace(content=content))])
    monkeypatch.setattr(rr.client.chat.completions, "create", create)
    monkeypatch.setattr(reviews_state, "next_reply_index", lambda key, n: 0)

    async def live(): return {}
    monkeypatch.setattr(rr, "_review_bank_live", live)
    asyncio.run(rr.draft_review("great warranty", "Asha", 5, "Durian Furniture - Pune - X"))
    assert "positive_warranty" not in seen["enum"]

    async def live2(): return {"furniture": {"positive_warranty": ["Thanks [Name], 5 years of cover!"]}}
    monkeypatch.setattr(rr, "_review_bank_live", live2)
    out = asyncio.run(rr.draft_review("great warranty", "Asha", 5, "Durian Furniture - Pune - X"))
    assert "positive_warranty" in seen["enum"]
    assert out["reply"] == "Thanks Asha, 5 years of cover!" and out["action"] == "auto"


def test_review_categories_validation():
    import main
    ok = main._validate_review_categories_doc({"fhc": {
        "negative_site_cleanup": {"sentiment": "negative", "description": "mess left after install"},
        "positive_staff": {"disabled": True}}})
    assert ok["ok"], ok
    bad = main._validate_review_categories_doc({
        "furniture": {"positive_Bad Name": {"sentiment": "positive", "description": "x"},
                      "negative_late_2": {"sentiment": "negative", "description": "x"},
                      "positive_quiet": {"sentiment": "negative", "description": "x"},
                      "positive_no_desc": {"sentiment": "positive", "description": " "}},
        "sofas": {}})
    text = " | ".join(bad["errors"])
    assert not bad["ok"]
    for frag in ("positive_Bad Name: name must", "negative_late_2: name must",
                 "positive_quiet: sentiment must be 'positive'", "positive_no_desc: a new category",
                 "sofas: unknown vertical"):
        assert frag in text, frag
    all_neg_off = {k: {"disabled": True} for k in
                   ("negative_product_quality", "negative_delivery", "negative_after_sales",
                    "negative_rating_only")}
    r = main._validate_review_categories_doc({"doors": all_neg_off})
    assert "doors: keep at least one negative category switched on." in r["errors"]


def test_review_bank_prune_spares_ui_added_codes():
    import sync_review_bank as srb
    current = {"review_furniture_positive_staff_01"}
    assert not srb._is_prunable("review_furniture_positive_staff_11", current)
    assert not srb._is_prunable("review_fhc_negative_site_cleanup_01", current)
    assert srb._is_prunable("review_positive_5star", current)
    assert srb._is_prunable("reviewbank_furniture_x_01", current)
    assert not srb._is_prunable("social_greeting", current)


def test_social_forward_email_uses_review_action_format(monkeypatch):
    # Instagram / Facebook / WhatsApp forwards follow the Google-review store
    # forward: greeting, bulleted details, numbered action steps, sign-off.
    import asyncio
    pf, fake = _pf_setup(monkeypatch)

    async def msgs(conv_id):
        return [{"message_type": 0, "content": "Hi, we are a home decor   page",
                 "created_at": 1_762_853_700},
                {"message_type": 1, "content": "Hello!", "created_at": 1_762_853_760},
                {"message_type": 0, "content": "Can we collaborate on a reel?",
                 "created_at": 1_762_853_820}]

    async def inbox_name(inbox_id):
        return "durianfurniture_official"
    fake.get_conversation_messages = msgs
    fake.get_inbox_name = inbox_name
    conv = {"custom_attributes": {}, "inbox_id": 16, "meta": {"sender": {"name": "Riya"}}}
    assert asyncio.run(pf.run(55, conv, "collaboration_request", "instagram"))["forwarded"]
    body = fake.emails[0][4]
    assert body.startswith("Dear Team,\n\nWe have received the following collaboration request on Instagram.")
    for line in ("• Channel: Instagram — durianfurniture_official", "• From: Riya",
                 "• Date: 11 Nov 2025, 3:07 PM IST", "• Category: Collaboration Request",
                 '• Message: "Hi, we are a home decor page / Can we collaborate on a reel?"',
                 "• Conversation in ORM: https://orm.durianos.in/app/accounts/1/conversations/55",
                 "Action required:\n1. Review the proposal",
                 "2. Reply to the sender within 3 working days",
                 "Regards,\nCustomer Support Team"):
        assert line in body, line
    assert "Details shared" not in body          # empty fields are left out

    subject, job = pf.build_email(pf.JOB_CATEGORY, "Career / Job Enquiry", "whatsapp", "",
                                  "Nidhi", "", "", "showroom sales, Pune · 9876543210", "L")
    assert subject == "Action Required: Career / Job Enquiry from WhatsApp — Nidhi"
    assert job.startswith("Dear HR Team,") and "• Channel: WhatsApp\n" in job
    assert "2. If the profile is suitable, contact the candidate within 3 working days." in job


# ── Understand-then-decide gate (Hindi / Hinglish / any language) ───────────

def _gate_msgs():
    return [{"message_type": 0, "content": "Hi"},
            {"message_type": 1, "content": "Hello! What are you looking for?"},
            {"message_type": 1, "private": True, "content": "🤖 note"},
            {"message_type": 0, "content": "Pop fall ceiling ka kam hai"},
            {"message_type": 0, "content": "to bolo"}]


def _greet_msgs(hours_ago):
    import time
    t = int(time.time() - hours_ago * 3600)
    return [{"message_type": 0, "content": "400057", "created_at": t - 20},
            {"message_type": 1, "content": "Nearest showroom is Worli. Do you mean "
             "another area or pincode?", "created_at": t},
            {"message_type": 1, "private": True, "content": "🤖 note", "created_at": t},
            {"message_type": 0, "content": "Hi", "created_at": t + 60}]


def test_returning_greeting_gets_a_reply_after_a_gap(monkeypatch):
    # conv 12547: "Hi" three days after our last reply was silenced + resolved
    greeting = {"language": "english", "kind": "greeting_only",
                "meaning": "The customer is greeting Durian."}
    res, fake, _ = _run_gate(monkeypatch, greeting, msgs=_greet_msgs(72))
    assert res == "agent" and not fake.notes and fake.status is None
    # within the window it is still mid-chat small talk
    res, fake, _ = _run_gate(monkeypatch, greeting, msgs=_greet_msgs(1))
    assert res["handled"] == "out_of_scope_silent" and fake.status == "resolved"
    monkeypatch.setattr(sa.config, "GREETING_SILENT_WINDOW_HOURS", 100)
    res, _, _ = _run_gate(monkeypatch, greeting, msgs=_greet_msgs(72))
    assert res["handled"] == "out_of_scope_silent"


def test_widget_prompts_are_not_a_durian_reply():
    # conv 13122: new website visitor's "Helo" + Chatwoot's own email prompts
    msgs = [{"message_type": 0, "content": "Helo"},
            {"message_type": 3, "content": "Give the team a way to reach you."},
            {"message_type": 3, "content": "Get notified by email"}]
    new, earlier, replied = sa._gate_split(msgs)
    assert new == ["Helo"] and earlier == [] and replied is False
    assert sa._out_of_scope_reason({"kind": "greeting_only"}, "Helo", replied) == ""


def test_website_greeting_spellings_get_the_menu():
    import main
    for t in ("Helo", "hii", "Hlo", "hai", "Hy", "hello!", "Namaskar", "hi durian"):
        assert main._WEBSITE_GREETING_RE.match(t), t
    for t in ("help me with a sofa", "hi, sofa price?", "hyderabad store"):
        assert not main._WEBSITE_GREETING_RE.match(t), t


def test_hours_since_last_reply():
    h = sa._hours_since_last_reply(_greet_msgs(10))
    assert 9.9 < h < 10.1                                 # private note ignored
    assert sa._hours_since_last_reply([{"message_type": 0, "content": "Hi"}]) is None
    iso = [{"message_type": 1, "content": "x", "created_at": "2020-01-01T00:00:00Z"}]
    assert sa._hours_since_last_reply(iso) > 1000
    assert sa._replied_recently([{"message_type": 1, "content": "x"}], True)  # no time
    assert not sa._replied_recently(_greet_msgs(1), False)


def test_gate_split_new_burst_and_context():
    new, earlier, replied = sa._gate_split(_gate_msgs())
    assert new == ["Pop fall ceiling ka kam hai", "to bolo"]
    assert earlier == ["Customer: Hi", "Durian: Hello! What are you looking for?"]
    assert replied is True
    new, earlier, replied = sa._gate_split([{"message_type": 0, "content": "Rate kya hai"}])
    assert new == ["Rate kya hai"] and earlier == [] and replied is False


def test_gate_out_of_scope_decisions():
    why = sa._out_of_scope_reason
    assert "contractor" in why({"kind": "vendor_offer"}, "POP ceiling ka kaam ho to bolo", True)
    assert "scam" in why({"kind": "spam_or_scam"}, "₹2,000 mil gaye", False)
    assert why({"kind": "durian_enquiry"}, "Dabble bad ka price kitna hoga", False) == ""
    assert why({"kind": "job"}, "kaam chahiye", True) == ""
    assert why({"kind": "unclear"}, "Kirti nagar wala maal", True) == ""
    # a bare greeting opens a new chat (reply) but is left alone mid-chat
    assert why({"kind": "greeting_only"}, "Jai Shri Ram", False) == ""
    assert why({"kind": "greeting_only"}, "Ji bhaiya", True) != ""
    # abuse / politics that still mention a real issue go to the agent
    assert why({"kind": "abuse", "meaning": "Insults, says the sofa delivery is late"}, "x", True) == ""
    assert why({"kind": "political_or_religious", "meaning": "A rant about beef exports"}, "y", True) != ""


class _GateFakeChatwoot(_SilentFakeChatwoot):
    def __init__(self, msgs):
        super().__init__(msgs)
        self.status = None
        self.attrs = []

    async def toggle_status(self, conv_id, status, snoozed_until=None):
        self.status = status

    async def merge_custom_attributes(self, conv_id, attrs):
        self.attrs.append(attrs)
        return {}


def _run_gate(monkeypatch, understood, labels=None, msgs=None, ca=None, surface="",
              latest="to bolo"):
    import asyncio
    fake = _GateFakeChatwoot(msgs or _gate_msgs())
    monkeypatch.setattr(sa, "chatwoot", fake)
    monkeypatch.setattr(sa.config, "SOCIAL_SCOPE_GATE_ENABLED", True)
    monkeypatch.setattr(sa.config, "PRODUCT_VISION_ENABLED", False)
    seen = {}

    async def fake_understand(new_texts, earlier):
        seen["new"], seen["earlier"] = new_texts, earlier
        return understood
    monkeypatch.setattr(sa, "_understand", fake_understand)

    async def reached(*a, **k):
        raise _ReachedAgent()
    monkeypatch.setattr(sa.profile_mod, "load", reached)
    sa._last_handled_msgid.pop(99, None)
    conv = {"id": 99, "meta": {"sender": {"id": 5, "name": "S"}},
            "custom_attributes": dict(ca or {}), "labels": labels or []}
    try:
        res = asyncio.run(sa._handle_locked(conv, 99, "whatsapp", surface, latest, 7))
    except _ReachedAgent:
        res = "agent"
    return res, fake, seen


def test_gate_leaves_vendor_offer_unanswered(monkeypatch):
    res, fake, seen = _run_gate(monkeypatch, {
        "language": "hinglish", "kind": "vendor_offer",
        "meaning": "A contractor offering to do POP false ceiling work.", "reason": "offer"})
    assert res == {"handled": "out_of_scope_silent", "kind": "vendor_offer"}
    assert seen["new"] == ["Pop fall ceiling ka kam hai", "to bolo"]
    assert "contractor" in fake.notes[0] and "POP false ceiling" in fake.notes[0]
    assert fake.status == "resolved" and sa._last_handled_msgid.get(99) == 7


def test_gate_keeps_chat_open_when_a_person_is_needed(monkeypatch):
    res, fake, _ = _run_gate(monkeypatch, {"language": "hindi", "kind": "spam_or_scam",
                                           "meaning": "A cash-prize forward."},
                             labels=["agent-needed", "agent-needed-whatsapp"])
    assert res["handled"] == "out_of_scope_silent" and fake.notes and fake.status is None


def test_gate_passes_in_scope_hinglish_to_agent(monkeypatch):
    res, fake, _ = _run_gate(monkeypatch, {"language": "hinglish", "kind": "durian_enquiry",
                                           "meaning": "Asking the price of a double bed."})
    assert res == "agent" and not fake.notes and fake.status is None


def test_gate_off_or_failing_never_blocks(monkeypatch):
    res, fake, _ = _run_gate(monkeypatch, None)             # understand call failed
    assert res == "agent" and not fake.notes
    monkeypatch.setattr(sa.config, "SOCIAL_SCOPE_GATE_ENABLED", False)

    async def boom(*a):
        raise AssertionError("gate must not run when switched off")
    monkeypatch.setattr(sa, "_understand", boom)
    import asyncio
    sa._last_handled_msgid.pop(99, None)
    conv = {"id": 99, "meta": {"sender": {"id": 5, "name": "S"}}, "custom_attributes": {}}
    try:
        asyncio.run(sa._handle_locked(conv, 99, "whatsapp", "", "to bolo", 8))
    except _ReachedAgent:
        pass


# ── Store-locator link follow-up (store_link_followup.py) ──────────────────
import store_link_followup as slf


def test_store_link_should_arm():
    find_amb = [{"name": "find_showrooms",
                 "result": {"resolved": True, "options": ["A", "B"]}}]
    find_hit = [{"name": "find_showrooms",
                 "result": {"resolved": True, "address_message": "*Durian X*\n📍 Road"}}]
    # Conv 9578: "हनुमानगढ़ में अवेलेबल है क्या" → we asked for the pincode.
    assert slf.should_arm("हनुमानगढ़ में अवेलेबल है क्या", "",
                          "Could you share your pincode so we can find the nearest store?",
                          [], [])
    assert slf.should_arm("where is your showroom in jaipur", "",
                          "We have two there! Please share your pincode.", find_amb, [])
    assert slf.should_arm("Noida me store kahan hai", "", "Which area are you in?", [], [])
    # The English meaning from the understand step counts too.
    assert slf.should_arm("ghar ke paas", "Asking where the nearest store is.",
                          "Could you share your pincode?", [], [])
    # This turn found the store / an address went out earlier → nothing to nudge.
    assert not slf.should_arm("where is your store", "",
                              "Here it is! Want to visit?", find_hit, [])
    assert not slf.should_arm("store address?", "", "Anything else we can help with?", [],
                              ["*Durian X*\n📍 MG Road\n🗺️ https://maps.app.goo.gl/x"])
    # We didn't ask anything back.
    assert not slf.should_arm("where is your store", "",
                              "Our team will reach out shortly.", [], [])
    # Not a store question: product colour, an order problem.
    assert not slf.should_arm("is it available in blue", "",
                              "Yes! Would you like the link?", [], [])
    assert not slf.should_arm("change my delivery address", "",
                              "Could you share your order number?", [], [])
    assert not slf.should_arm("mera order kahan hai", "", "Could you share the order id?",
                              [], [])


def test_store_link_per_vertical_links(monkeypatch):
    monkeypatch.setattr(slf.config, "STORE_LINK_FOLLOWUP_LINKS",
                        "furniture:https://www.durian.in/stores,fhc:https://www.durian.in/stores")
    assert "https://www.durian.in/stores" in slf.message_for("furniture")
    assert "https://www.durian.in/stores" in slf.message_for("fhc")
    assert slf.message_for("doors") == ""             # no Doors link → no follow-up
    assert not sa.link_violation(slf.message_for("furniture"))


def _slf_msgs(extra=None):
    return [{"id": 1, "message_type": 0, "content": "Hanumangarh me store hai kya",
             "created_at": 100},
            {"id": 2, "message_type": 1, "content": "Could you share your pincode?",
             "created_at": 110}] + (extra or [])


def test_store_link_still_due():
    conv = {"status": "open", "meta": {}, "custom_attributes": {}, "labels": []}
    assert slf.still_due(conv, _slf_msgs(), "1") == ""
    assert slf.still_due(conv, _slf_msgs([{"id": 3, "message_type": 0,
                                           "content": "302001", "created_at": 120}]),
                         "1") == "customer wrote last"
    assert slf.still_due(conv, _slf_msgs([
        {"id": 3, "message_type": 0, "content": "302001", "created_at": 120},
        {"id": 4, "message_type": 1, "content": "Thanks!", "created_at": 130}]),
        "1") == "customer replied since"
    assert slf.still_due(conv, _slf_msgs([
        {"id": 3, "message_type": 1, "content": "📍 MG Road", "created_at": 120}]),
        "1") == "an address went out since"
    assert slf.still_due({**conv, "status": "resolved"}, _slf_msgs(), "1")
    assert slf.still_due({**conv, "custom_attributes": {"store_link_sent": True}},
                         _slf_msgs(), "1") == "link already sent"
    assert slf.still_due({**conv, "labels": ["agent-needed"]}, _slf_msgs(), "1")
    assert slf.still_due({**conv, "meta": {"assignee": {"id": 11, "name": "Neha Singh"}}},
                         _slf_msgs(), "1") == "a person owns the chat"


class _SlfFakeChatwoot:
    def __init__(self, conv, msgs):
        self.conv, self.msgs, self.sent, self.attrs, self.notes = conv, msgs, [], {}, []

    async def get_conversation(self, cid):
        return self.conv

    async def get_conversation_messages_raw(self, cid, max_pages=10):
        return self.msgs

    async def create_message(self, cid, content, message_type="incoming", private=False,
                             content_attributes=None):
        self.sent.append((cid, content, content_attributes))
        return {}

    async def merge_custom_attributes(self, cid, attrs):
        self.attrs.update(attrs)

    async def post_private_note(self, cid, text):
        self.notes.append(text)


def test_store_link_timer_fires_once(monkeypatch):
    import asyncio
    import os
    import tempfile
    db = os.path.join(tempfile.mkdtemp(), "slf.db")
    monkeypatch.setattr(slf, "_DB_PATH", db)
    monkeypatch.setattr(slf.config, "STORE_LINK_FOLLOWUP_MINUTES", 20)
    monkeypatch.setattr(slf.config, "STORE_LINK_FOLLOWUP_LINKS",
                        "furniture:https://www.durian.in/stores")
    fake = _SlfFakeChatwoot({"status": "open", "meta": {}, "custom_attributes": {},
                             "labels": []}, _slf_msgs())
    monkeypatch.setattr(slf, "chatwoot", fake)
    due = slf.arm(42, 1, "furniture", now=1000)
    assert due == 1000 + 20 * 60
    assert asyncio.run(slf.sweep_once(now=due - 1)) == {"sent": 0, "skipped": 0, "errors": 0}
    assert asyncio.run(slf.sweep_once(now=due + 1))["sent"] == 1
    cid, text, attrs = fake.sent[0]
    assert cid == 42 and "https://www.durian.in/stores" in text
    assert attrs["via"] == "store_link_followup" and fake.attrs == {"store_link_sent": True}
    # The row is gone — a later sweep sends nothing more.
    assert asyncio.run(slf.sweep_once(now=due + 600))["sent"] == 0 and len(fake.sent) == 1
    # A Doors timer (no link) is dropped without sending.
    slf.arm(43, 1, "doors", now=1000)
    assert asyncio.run(slf.sweep_once(now=due + 1)) == {"sent": 0, "skipped": 1, "errors": 0}


def test_store_link_armed_after_agent_reply(monkeypatch):
    import os
    import tempfile
    monkeypatch.setattr(slf, "_DB_PATH", os.path.join(tempfile.mkdtemp(), "slf.db"))
    monkeypatch.setattr(sa.config, "STORE_LINK_FOLLOWUP_ENABLED", True)
    monkeypatch.setattr(sa.config, "STORE_LINK_FOLLOWUP_LINKS",
                        "furniture:https://www.durian.in/stores")
    msgs = _slf_msgs()[:1]
    conv = {"custom_attributes": {}}
    reply = "Could you share your pincode so we can find the nearest store?"
    sa._arm_store_link(conv, 7, "instagram", "", "furniture", msgs, None, reply, [])
    assert [r["conv_id"] for r in slf._due(10 ** 12)] == [7]
    # Never on a public comment, the website chat, Doors, or after the link went out.
    for args in (("instagram", "comment", "furniture", conv),
                 ("website", "", "furniture", conv),
                 ("instagram", "", "doors", conv),
                 ("instagram", "", "furniture", {"custom_attributes": {"store_link_sent": True}})):
        ch, surface, vert, c = args
        sa._arm_store_link(c, 8, ch, surface, vert, msgs, None, reply, [])
    assert [r["conv_id"] for r in slf._due(10 ** 12)] == [7]


def test_praise_comment_never_names_unmentioned_products():
    # Conv 8839: praise under a kitchen & wardrobe post got "the mirror for your
    # chest of drawers" → replaced with the plain thank-you.
    bad = ("So glad you liked it, Bapi! 😊 If you're exploring options for the mirror "
           "for your chest of drawers, we have many more designs you might love 💫")
    assert sa.praise_comment_line("Thanks for onestly!!!!!", bad) == sa._COMMENT_PRAISE_LINE
    assert sa.praise_comment_line("Beautiful kitchen 😍",
                                  "Thank you! Our wardrobes are lovely too.") \
        == sa._COMMENT_PRAISE_LINE
    # A clean thank-you, or the product the customer named themselves, stays.
    assert sa.praise_comment_line("Thanks for onestly!!!!!",
                                  "Thank you so much! We're delighted you liked it.") == ""
    assert sa.praise_comment_line("Beautiful kitchen 😍",
                                  "Thank you! So glad you love the kitchen.") == ""
    assert sa.praise_comment_line("बहुत सुंदर", "धन्यवाद! Glad you liked it.") == ""
    # Not praise → left to the other rules (questions, prices, complaints).
    for c in ("nice, what's the price?", "Beautiful, kitna hai", "good sofa where is store",
              "not good quality, order damaged"):
        assert not sa.is_praise_comment(c)
        assert sa.praise_comment_line(c, "Please DM us about the sofa.") == ""


# --- Furniture-number lead nurture (client sheet "Durian :: CURLs", tab 1) -------

_MSG1 = {"name": "message_1_new", "language": "en", "status": "APPROVED",
         "category": "MARKETING", "components": [{"type": "BODY", "text":
         "Hi {{1}} ,\n\nThank you for your interest in {{2}} ."}]}
_MSG2 = {"name": "message__2", "language": "en", "status": "APPROVED",
         "category": "MARKETING", "components": [{"type": "BODY", "text":
         "Hi {{1}},\n\nWe're {{2}} that are made to cherish since 1985.\n\n {{3}}."}]}
_MSG3 = {"name": "message_3_updated", "language": "en", "status": "APPROVED",
         "category": "MARKETING", "components": [
             {"type": "HEADER", "format": "DOCUMENT"},
             {"type": "BODY", "text": "Hi {{1}},\n\nAt Durian, we make {{2}}."}]}


def _lead(**extra):
    d = {"id": "77", "Full_Name": "Asha Rao", "Mobile": "9876543210", "Lead_Status": None,
         "Business_Verticals": ["Furniture"], "Layout": {"name": "Standard"},
         "Lead_Source": "Website", "_module": "Leads"}
    d.update(extra)
    return d


def _nurture_setup(monkeypatch, rule_ids, lead=None, deal=None, templates=None):
    import crm_automation as ca
    import config_store
    ca_, cw, state = _auto_setup(monkeypatch, [], deal=deal,
                                 cw=_AutoCW(templates=templates or [_MSG1, _MSG2, _MSG3]))
    doc = ca.get_doc()
    for ln in doc["lines"]:
        ln["enabled"] = True
    for r in doc["rules"]:
        r["enabled"] = r["id"] in rule_ids
        if r["id"].endswith("_msg3"):
            r["header_media_url"] = "https://example.com/profile.pdf"
    doc["enabled"] = True
    config_store.publish(doc, domain=config_store.CRM_AUTOMATION)
    state["lead"] = lead or _lead()

    async def fetch_lead(lead_id):
        if state.get("lead_gone"):
            raise RuntimeError("lead not found")
        return state["lead"]
    monkeypatch.setattr(ca, "_fetch_lead", fetch_lead)
    return ca, cw, state


def _make_due(ca):
    with ca._conn() as c:
        c.execute("UPDATE runs SET due_at = '2000-01-01T00:00:00+00:00' WHERE status = 'scheduled'")


def test_nurture_defaults_follow_the_sheet():
    import crm_automation as ca
    rules = {r["id"]: r for r in ca.DEFAULT_DOC["rules"]}
    q = "Qualified Deal (Please Select This )"
    for line in ("furniture", "doors"):
        m = [rules[f"{line}_msg{i}"] for i in range(1, 5)]
        assert all(r["trigger"] == "deal_stage" and r["stage"] == q for r in m)
        assert [(r["delay_hours"], r["delay_minutes"]) for r in m] == [(0, 0), (0, 30), (48, 0), (72, 0)]
        assert [r["template"] for r in m] == ["message_1_new", "message__2",
                                              "message_3_updated", "message4"]
        assert all(r["match"] == [{"field": "Stage", "op": "not_contains", "value": "Closed"}]
                   and not r["only_if_still_in_stage"] and r["max_age_days"] == 3
                   and r["once_per_phone_days"] == 7 for r in m)
        assert m[2]["header_media_url"].endswith(".pdf")       # the Company Profile
    assert "franchise_msg1" in rules and "franchise_msg2" not in rules
    assert not any(r["enabled"] for r in ca.DEFAULT_DOC["rules"])
    assert {ln["id"] for ln in ca.DEFAULT_DOC["lines"]} >= {"furniture", "doors", "franchise"}
    assert ca.validate(ca.DEFAULT_DOC)["ok"]


def test_live_doc_gains_nurture_and_drops_unused_fur_rules():
    import crm_automation as ca
    live = {"enabled": True, "lines": [dict(ca.DEFAULT_LINES[0]), dict(ca.DEFAULT_LINES[1])],
            "rules": [{"id": "ws_qualified", "line": "fhc", "enabled": True},
                      {"id": "fur_qualified", "line": "furniture", "enabled": False},
                      {"id": "fur_followup_1", "line": "furniture", "enabled": True}]}
    out = ca.with_lines(live)
    ids = [r["id"] for r in out["rules"]]
    assert "fur_qualified" not in ids and "fur_followup_1" in ids     # a used rule is kept
    assert "furniture_msg1" in ids and "franchise_msg1" in ids
    assert {ln["id"] for ln in out["lines"]} == {"fhc", "furniture", "doors", "franchise",
                                                 "new_enquiry_furniture", "new_enquiry_fhc",
                                                 "fb_campaign_furniture"}
    assert ca.with_lines(out) == out                                    # idempotent


def _as_lead_rules(ca, ids):
    """The default msg1/msg2 rules switched to the lead trigger (still supported)."""
    import config_store
    doc = ca.get_doc()
    for r in doc["rules"]:
        if r["id"] in ids:
            r.update(trigger="lead_created", stage="",
                     match=[{"field": "Lead_Status", "op": "blank_or_contains",
                             "value": "Initiation"}])
    config_store.publish(doc, domain=config_store.CRM_AUTOMATION)


def test_lead_created_sends_msg1_and_msg2_after_30_min(monkeypatch):
    import asyncio
    ids = {"furniture_msg1", "furniture_msg2"}
    ca, cw, state = _nurture_setup(monkeypatch, ids)
    _as_lead_rules(ca, ids)
    out = {o["rule"]: o for o in asyncio.run(ca.handle_lead("77"))}
    assert out["furniture_msg1"]["status"] == "sent"
    assert out["furniture_msg2"]["status"] == "scheduled"
    _, content, params = cw.sent[0]
    assert params["name"] == "message_1_new"
    assert params["processed_params"]["body"] == {"1": "Asha Rao", "2": "Furniture"}
    assert "new lead 77 (Website)" in cw.notes[0]
    # the lead converts to a deal before message 2 is due → sent from the snapshot
    state["lead_gone"] = True
    _make_due(ca)
    asyncio.run(ca.run_due())
    assert [s[2]["name"] for s in cw.sent] == ["message_1_new", "message__2"]
    assert "youtube.com/watch?v=yLOaDbgoZLA" in cw.sent[1][1]
    state["lead_gone"] = False
    assert all(o["status"] == "already handled" for o in asyncio.run(ca.handle_lead("77")))
    assert len(cw.sent) == 2


def test_lead_rules_respect_status_and_vertical(monkeypatch):
    import asyncio
    ids = {"furniture_msg1", "doors_msg1"}
    ca, cw, _ = _nurture_setup(monkeypatch, ids, lead=_lead(Lead_Status="Junk Lead"))
    _as_lead_rules(ca, ids)
    assert asyncio.run(ca.handle_lead("77")) == [] and not cw.sent
    ca, cw, _ = _nurture_setup(monkeypatch, ids,
                               lead=_lead(Business_Verticals=["Doors"], Lead_Status="Initiation"))
    _as_lead_rules(ca, ids)
    out = asyncio.run(ca.handle_lead("77"))
    assert [o["rule"] for o in out] == ["doors_msg1"]
    assert cw.sent[0][2]["processed_params"]["body"]["2"] == "Doors"


def test_qualified_follow_ups_send_unless_closed(monkeypatch):
    import asyncio
    deal = _ws_deal(Layout={"name": "Standard"}, Business_Verticals=["Furniture"])
    ca, cw, state = _nurture_setup(monkeypatch, {"furniture_msg3"}, deal=deal)
    out = asyncio.run(ca.handle_deal("555"))
    assert [o["rule"] for o in out] == ["furniture_msg3"] and out[0]["status"] == "scheduled"
    state["deal"] = dict(deal, Stage="Follow Up")          # moved on, still open → sends
    _make_due(ca)
    asyncio.run(ca.run_due())
    assert cw.sent and cw.sent[0][2]["processed_params"]["header"]["media_url"] \
        == "https://example.com/profile.pdf"
    ca, cw, state = _nurture_setup(monkeypatch, {"furniture_msg3"}, deal=deal)
    asyncio.run(ca.handle_deal("555"))
    state["deal"] = dict(deal, Stage="Closed Lost")
    _make_due(ca)
    asyncio.run(ca.run_due())
    assert not cw.sent
    assert ca.recent_runs()[0]["status"] == "cancelled"


def test_validate_lead_rules_and_minutes():
    import crm_automation as ca
    ok = {"rules": [dict(ca.DEFAULT_DOC["rules"][7], enabled=True)]}
    ok["lines"] = ca.DEFAULT_LINES
    assert ca.validate(ok)["ok"]                                   # a lead rule needs no stage
    bad = {"lines": ca.DEFAULT_LINES, "rules": [
        _rule(rid="a", stage="", line="furniture"),
        _rule(rid="b", line="furniture", trigger="lead_created", delay_minutes=75),
        _rule(rid="c", line="furniture", trigger="whenever")]}
    errs = " ".join(ca.validate(bad)["errors"])
    assert "set the CRM stage" in errs and "0–59" in errs and "unknown trigger" in errs


def test_new_deal_runs_the_whole_sequence_with_guards(monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    deal = _ws_deal(Layout={"name": "Standard"}, Business_Verticals=[],
                    Created_Time=now.isoformat())
    ids = {f"furniture_msg{i}" for i in range(1, 5)}
    ca, cw, state = _nurture_setup(monkeypatch, ids, deal=deal,
                                   templates=[_MSG1, _MSG2, _MSG3])
    out = {o["rule"]: o["status"] for o in asyncio.run(ca.handle_deal("555"))}
    assert out == {"furniture_msg1": "sent", "furniture_msg2": "scheduled",
                   "furniture_msg3": "scheduled", "furniture_msg4": "scheduled"}
    assert cw.sent[0][2]["processed_params"]["body"] == {"1": "Ravi Kumar", "2": "Furniture"}
    # the same person's second Facebook deal: message 1 is not sent again
    state["deal"] = dict(deal, id="556")
    out = {o["rule"]: o for o in asyncio.run(ca.handle_deal("556"))}
    assert out["furniture_msg1"]["status"] == "skipped"
    assert "already got this message" in out["furniture_msg1"]["detail"]
    assert len(cw.sent) == 1
    # an old deal edited into Qualified Deal gets nothing
    state["deal"] = dict(deal, id="557", Created_Time=(now - timedelta(days=40)).isoformat())
    out = asyncio.run(ca.handle_deal("557"))
    assert out and all(o["status"] == "skipped" and "more than 3 days" in o["detail"] for o in out)


def test_new_deal_without_stage_is_read_again(monkeypatch):
    import asyncio
    import crm_automation as ca
    calls = []
    deal = _ws_deal(Layout={"name": "Standard"}, Business_Verticals=["Furniture"])
    ca_, cw, state = _nurture_setup(monkeypatch, {"furniture_msg1"}, deal=deal)

    async def fetch(deal_id):
        calls.append(deal_id)
        return dict(deal, Stage="") if len(calls) == 1 else deal

    async def no_wait(s):
        pass
    monkeypatch.setattr(ca, "_fetch_deal", fetch)
    monkeypatch.setattr(ca.asyncio, "sleep", no_wait)
    out = asyncio.run(ca.handle_deal("555"))
    assert len(calls) == 2 and out[0]["status"] == "sent"


# --- Nurture delivery: a follow-up inside the customer's 24-hour window goes as
# a plain chat message (Meta's marketing limit, error 131049, can't hold it back).

_MSG2_BTN = dict(_MSG2, components=_MSG2["components"] + [{"type": "BUTTONS", "buttons": [
    {"type": "PHONE_NUMBER", "text": "Call Us", "phone_number": "+919920116000"},
    {"type": "URL", "text": "Company Profile", "url": "https://www.durian.in/catalog/x"},
    {"type": "URL", "text": "Track", "url": "https://www.durian.in/t/{{1}}"}]}])


def test_follow_up_goes_as_chat_message_when_customer_wrote_today(monkeypatch):
    import asyncio
    deal = _ws_deal(Layout={"name": "Standard"}, Business_Verticals=["Furniture"],
                    Created_Time="2099-01-01T00:00:00+05:30")
    ca, cw, _ = _nurture_setup(monkeypatch, {"furniture_msg1", "furniture_msg2", "furniture_msg3"},
                               deal=deal, templates=[_MSG1, _MSG2_BTN, _MSG3])
    out = asyncio.run(ca.handle_deal("555"))
    assert out[0]["status"] == "sent" and len(cw.sent) == 1 and not cw.chats   # window shut → template
    cw.can_reply = True                                  # the customer replied to message 1
    _make_due(ca)
    asyncio.run(ca.run_due())
    assert len(cw.sent) == 1 and len(cw.chats) == 2       # msg2 + msg3 as chat, no template
    msg2 = cw.chats[0][1]
    assert msg2.startswith("Hi Ravi Kumar,") and "Call Us: +919920116000" in msg2
    assert "Company Profile: https://www.durian.in/catalog/x" in msg2 and "{{" not in msg2
    assert "https://example.com/profile.pdf" in cw.chats[1][1]          # msg3's PDF as a link
    assert any("normal chat message" in n for n in cw.notes)
    runs = {r["rule_id"]: r for r in ca.recent_runs()}
    assert runs["furniture_msg2"]["status"] == "sent" and "chat message" in runs["furniture_msg2"]["detail"]


def test_chat_window_never_used_for_tests_or_unknown(monkeypatch):
    import asyncio
    ca, cw, _ = _auto_setup(monkeypatch, [_rule()], cw=_AutoCW(can_reply=True))
    rule = ca.get_doc()["rules"][0]
    res = asyncio.run(ca.send_rule(rule, _ws_deal(), ca.get_doc(), to_phone="919999999999", test=True))
    assert res["status"] == "sent" and len(cw.sent) == 1 and not cw.chats     # a test shows the template

    class _Broken(_AutoCW):
        async def get_conversation(self, conv_id):
            raise RuntimeError("chatwoot down")
    ca, cw, _ = _auto_setup(monkeypatch, [_rule()], cw=_Broken(can_reply=True))
    assert asyncio.run(ca.handle_deal("555"))[0]["status"] == "sent"
    assert len(cw.sent) == 1 and not cw.chats                                  # unknown → template


# --- Upcoming store goes live: a store added in Settings (stores override `new_stores`)

_NEW_STORE = {"id": "fhc-bikaner", "vertical": "fhc", "card_name": "FHC - Bikaner",
            "address": "12 Station Road, Bikaner, Rajasthan 334001", "city": "Bikaner",
            "pincode": "334001", "manager": "Mr. Rao", "phone": "9876500000",
            "timing": "11 am to 8 pm", "map_url": "https://maps.app.goo.gl/bikaner"}


def test_store_added_in_settings_resolves_and_is_editable(monkeypatch):
    import store_locator
    registry = [{"id": "furniture-store-x", "name": "Durian Furniture - X", "verticals": ["furniture"],
                 "primary_vertical": "furniture", "city": "X", "pincode": "110001"}]
    doc = {"new_stores": [_NEW_STORE], "upcoming": [{"vertical": "fhc", "area": "Bikaner",
                                                   "pincodes": ["334001"], "enabled": True}]}
    monkeypatch.setattr(store_locator, "_floor", lambda: registry)
    monkeypatch.setattr(store_locator, "_override_doc", lambda: doc)
    monkeypatch.setattr(store_locator.store_maps, "link_for", lambda s: "gbp-link")
    monkeypatch.setattr(store_locator.pincode_resolver, "coords", lambda p: (28.02, 73.31) if p == "334001" else None)
    added = [s for s in store_locator.all_stores() if s["id"] == "fhc-bikaner"][0]
    assert added["verticals"] == ["fhc"] and added["primary_vertical"] == "fhc"
    assert added["name"] == "FHC - Bikaner" and (added["lat"], added["lon"]) == (28.02, 73.31)
    assert added["map_url"] == "gbp-link"     # its Google listing, like every store (ISS-634)
    r = store_locator.resolve("fhc", pincode="334001")
    assert r["id"] == "fhc-bikaner" and r["phone"] == "9876500000"
    assert store_locator.resolve("furniture", pincode="334001") is None  # never cross-vertical
    assert "fhc-bikaner" in store_locator.floor_ids() and "fhc-bikaner" not in store_locator.registry_ids()
    # edited / disabled later like any registry store
    doc["stores"] = {"fhc-bikaner": {"phone": "9000000000"}}
    assert store_locator.resolve("fhc", pincode="334001")["phone"] == "9000000000"
    doc["stores"] = {"fhc-bikaner": {"disabled": True}}
    assert store_locator.resolve("fhc", pincode="334001") is None
    # an incomplete entry is ignored, never half a store
    doc.update(stores={}, new_stores=[{**_NEW_STORE, "address": ""}])
    assert not [s for s in store_locator.all_stores() if s["id"] == "fhc-bikaner"]


def test_validate_new_stores(monkeypatch):
    import main
    monkeypatch.setattr(main.store_locator, "_floor", lambda: [{"id": "furniture-store-x"}])
    ok = main._validate_stores_doc({"new_stores": [_NEW_STORE],
                                    "stores": {"fhc-bikaner": {"phone": "9000000000"}}})
    assert ok["ok"] and not ok["warnings"]              # editing a store added in the same save
    bad = main._validate_stores_doc({"new_stores": [
        {**_NEW_STORE, "pincode": "33400"},
        {**_NEW_STORE, "id": "furniture-store-x", "card_name": "Dup"},
        {**_NEW_STORE, "id": "Bad Id", "card_name": "Spaces"},
        {**_NEW_STORE, "id": "fhc-two", "card_name": "Two", "address": "", "vertical": "sofas"},
        {**_NEW_STORE, "id": "fhc-three", "card_name": "Three", "lat": "28.0", "colour": "red"}]})
    text = " | ".join(bad["errors"])
    assert not bad["ok"]
    assert "pincode must be 6 digits" in text and "already used" in text
    assert "lowercase letters" in text and "address is required" in text and "vertical must be" in text
    assert "lat must be a number" in text and "'colour' is not a store field" in text
    assert main._validate_stores_doc({"new_stores": {}})["errors"] == ["`new_stores` must be a list of stores."]


# --- Conv 9360: "Mumbai" booked to Goregaon off an old pincode; "Thane West" found no studio

_MUMBAI_FHC = [
    {"id": "fhc-thane", "name": "Durian Full Home Customisation - Thane - Subhash Nagar",
     "card_name": "Full Home Customisation - Thane - Subhash Nagar", "verticals": ["fhc"],
     "primary_vertical": "fhc", "city": "Mumbai", "location": "Subhash Nagar",
     "pincode": "400601", "lat": 19.19, "lon": 72.99, "address": "Subhash Nagar, Thane West",
     "crm_owner_id": "T1"},
    {"id": "fhc-goregaon", "name": "Durian Full Home Customisation - Mumbai - Goregaon",
     "card_name": "Full Home Customisation - Mumbai - Goregaon", "verticals": ["fhc"],
     "primary_vertical": "fhc", "city": "Mumbai", "location": "Goregaon",
     "pincode": "400063", "lat": 19.17, "lon": 72.86, "address": "Goregaon East",
     "crm_owner_id": "G1"}]


def _mumbai_fhc(monkeypatch):
    import store_locator
    monkeypatch.setattr(store_locator, "_floor", lambda: [dict(s) for s in _MUMBAI_FHC])
    monkeypatch.setattr(store_locator, "_override_doc", lambda: {})
    monkeypatch.setattr(store_locator.store_maps, "link_for", lambda s: "")
    pins = {"400601": (19.19, 72.99), "400063": (19.17, 72.86), "400101": (19.20, 72.85)}
    monkeypatch.setattr(store_locator.pincode_resolver, "coords", lambda p: pins.get(str(p)))
    return store_locator


def test_place_with_extra_words_still_finds_the_studio(monkeypatch):
    sl = _mumbai_fhc(monkeypatch)
    name = lambda r: r and not r.get("ambiguous") and r["card_name"]   # noqa: E731
    assert "Thane" in name(sl.resolve("fhc", city="Thane West Mumbai"))
    assert "Thane" in name(sl.resolve("fhc", city="Thane West"))
    assert "Goregaon" in name(sl.resolve("fhc", city="Goregaon East"))
    assert sl.resolve("fhc", city="Mumbai")["ambiguous"]
    assert sl.resolve("fhc", city="Andheri West Mumbai")["ambiguous"]   # no studio named Andheri → ask
    assert sl.resolve("fhc", city="Gurgaon") is None                     # never drifts to Goregaon
    assert sl.match_store("fhc", "Full Home Customisation - Thane - Subhash Nagar")["id"] == "fhc-thane"
    assert sl.match_store("fhc", "thane")["id"] == "fhc-thane"
    assert sl.match_store("fhc", "Mumbai") is None and sl.match_store("fhc", "Pune") is None


def _ctx_9360(fake):
    old_chat = [{"message_type": 0, "content": "400063"},
                {"message_type": 2, "content": "Conversation was marked resolved by Neha"}]
    return {"conv_id": 1, "channel": "whatsapp", "vertical": "fhc",
            "conv": {"custom_attributes": {}},
            "profile": {"identity": {"phone": {"value": "7208916569"}},
                        "location": {"pincode": {"value": "400063"}}},
            "incoming_all": ["I want to make wordrobe", "Yes, my location is mumbai"],
            "all_messages": old_chat + [{"message_type": 0, "content": "I want to make wordrobe"},
                                        {"message_type": 0, "content": "Yes, my location is mumbai"}]}


def _deal_setup_9360(monkeypatch):
    _mumbai_fhc(monkeypatch)
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)
    created = []

    async def creator(conv_id, agent_name=""):
        created.append(conv_id)
        return {"deal_id": "D1", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    return fake, created


def _deal_pincode(fake):
    return [m["deal_customer_details"] for m in fake.merged
            if "deal_customer_details" in m][-1]["pincode"]


def test_profile_pincode_is_proposed_before_booking(monkeypatch):
    """Conv 9360: the profile remembers 400063 (Goregaon) from a month-old chat.
    It is proposed back — with the other Mumbai studio — never booked silently."""
    import asyncio
    fake, created = _deal_setup_9360(monkeypatch)
    r = asyncio.run(sa._sk_register_enquiry(_ctx_9360(fake), category="fhc", city="Mumbai",
                                            pincode="400063"))
    assert r["registered"] is False and r["confirm_location"] and not created
    assert r["known_pincode"] == "400063" and "Goregaon" in r["known_studio"]
    assert r["options"][0] == r["known_studio"] and any("Thane" in o for o in r["options"])
    assert "Last time you shared 400063" in r["note"] and "Thane" in r["note"]
    # she says yes → the profile's studio is booked
    r = asyncio.run(sa._sk_register_enquiry(_ctx_9360(fake), category="fhc", city="Mumbai",
                                            pincode="400063", confirm=True))
    assert r["deal_created"] and "Goregaon" in r["store_card"] and _deal_pincode(fake) == "400063"


def test_customer_picks_another_studio_and_it_is_booked(monkeypatch):
    import asyncio
    fake, created = _deal_setup_9360(monkeypatch)
    r = asyncio.run(sa._sk_register_enquiry(
        _ctx_9360(fake), category="fhc", city="Mumbai", pincode="400063", confirm=True,
        showroom="Full Home Customisation - Thane - Subhash Nagar"))
    assert r["deal_created"] and created == [1] and "Thane" in r["store_card"]
    assert _deal_pincode(fake) == "400601"


def test_city_with_several_studios_and_no_pincode_lists_them(monkeypatch):
    import asyncio
    fake, created = _deal_setup_9360(monkeypatch)
    r = asyncio.run(sa._sk_register_enquiry(_ctx_9360(fake), category="fhc", city="Mumbai",
                                            confirm=True))
    assert r["registered"] is False and r["choose_showroom"] and not created
    assert len(r["options"]) == 2 and "nearest" in r["note"]


def test_fhc_pincode_typed_this_chat_books_without_asking(monkeypatch):
    import asyncio
    _mumbai_fhc(monkeypatch)
    monkeypatch.setattr(sa.config, "SOCIAL_AGENT_AUTO_DEAL", True)
    fake = _DealFakeChatwoot()
    monkeypatch.setattr(sa, "chatwoot", fake)

    async def creator(conv_id, agent_name=""):
        return {"deal_id": "D1", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    ctx = {"conv_id": 1, "channel": "whatsapp", "vertical": "fhc",
           "conv": {"custom_attributes": {}},
           "profile": {"identity": {"phone": {"value": "7208916569"}}},
           "incoming_all": ["Mumbai 400063"],
           "all_messages": [{"message_type": 0, "content": "Mumbai 400063"}]}
    r = asyncio.run(sa._sk_register_enquiry(ctx, category="fhc", city="Mumbai",
                                            pincode="400063", confirm=True))
    assert r["deal_created"] and "Goregaon" in r["store_card"]


# --- ISS-613: review escalation threads use escalation@durian.in and stay with the team

def test_review_escalation_uses_the_real_escalation_address(monkeypatch):
    import asyncio
    import main
    calls = {}

    class _FakeCW:
        async def ensure_email_contact(self, inbox_id, email, name=""):
            calls["contact"] = (inbox_id, email)
            return 139, "escalation@durian.in"

        async def create_conversation(self, source_id, inbox_id, contact_id,
                                      additional_attributes=None, custom_attributes=None):
            calls["conv"] = (source_id, contact_id, custom_attributes)
            return 555

        async def send_outgoing_message(self, conv_id, body, to_emails=None, cc_emails=None, **_):
            calls["send"] = (conv_id, to_emails, cc_emails)

        async def post_private_note(self, conv_id, text):
            calls["note"] = text

    class _Req:
        async def json(self):
            return {"conversation_id": 14740, "to_emails": "marathahallistore.bangalore@durian.in",
                    "cc_emails": "escalation@durian.in", "subject": "Negative Feedback",
                    "body": "Dear Team, ..."}
    monkeypatch.setattr(main, "chatwoot", _FakeCW())
    monkeypatch.setattr(main.config, "REVIEW_ESCALATION_INBOX_ID", 9)
    out = asyncio.run(main.reviews_escalate(_Req()))
    assert out["sent"] and out["escalation_conversation_id"] == 555
    assert calls["contact"] == (9, "escalation@durian.in")
    assert calls["conv"] == ("escalation@durian.in", 139, {"review_escalation": True})
    assert calls["send"][1] == "marathahallistore.bangalore@durian.in"
    assert "review-escalations" not in repr(calls)


def test_staff_reply_on_an_escalation_thread_is_left_to_the_team(monkeypatch):
    import asyncio
    import main
    is_esc = main._is_review_escalation_thread
    reply = {"message_type": 0, "inbox": {"id": 9, "name": "Hello Durian", "channel_type": "Channel::Email"},
             "sender": {"email": "nagender.rao@durian.in"}}
    new_thread = dict(reply, conversation={"id": 1, "custom_attributes": {"review_escalation": True}})
    old_thread = dict(reply, conversation={"id": 2, "custom_attributes": {}, "meta": {"sender": {
        "email": "review-escalations@durian.in", "identifier": "durian-review-escalation"}}})
    customer = dict(reply, sender={"email": "asha@gmail.com"},
                    conversation={"id": 3, "custom_attributes": {}, "meta": {"sender": {"email": "asha@gmail.com"}}})
    assert is_esc(new_thread) and is_esc(old_thread) and not is_esc(customer)
    monkeypatch.setattr(main, "_is_info_routing_inbox", lambda inbox: False)
    monkeypatch.setattr(main, "_is_silent_inbox", lambda inbox: False)
    fwd_thread = dict(reply, conversation={"id": 4, "custom_attributes": {"orm_forward_thread": "complaint"}})
    old_fwd = dict(reply, conversation={"id": 5, "custom_attributes": {}, "meta": {"sender": {
        "email": "orm-forwarding@durian.in", "identifier": "durian-orm-partnership-forward"}}})
    assert is_esc(fwd_thread) and is_esc(old_fwd)
    for data in (new_thread, old_thread, fwd_thread, old_fwd):
        assert asyncio.run(main.handle_message_created(data)) == \
            {"ignored": True, "reason": "review_escalation_thread"}


# --- ISS-610: the toll-free number always comes with its timings

def test_care_number_always_comes_with_its_timings(monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(sa.config, "CUSTOMER_CARE_HOURS", "10:15 AM to 6:30 PM")
    assert "1800 209 3242 (toll-free, 10:15 AM to 6:30 PM)" in sa.care_line()
    bare = "Please call our customer care on 1800 209 3242."
    assert sa.with_care_hours(bare).endswith("Customer care timings: 10:15 AM to 6:30 PM.")
    for already in ("Call 1800 209 3242 (10:15 am – 6:30 pm).", "Call 1800-209-3242, 10.15 to 6.30."):
        assert sa.with_care_hours(already) == already           # never said twice
    assert sa.with_care_hours("Our team will call you shortly.") == \
        "Our team will call you shortly."                       # no number → untouched
    assert sa.with_care_hours(sa.care_line()) == sa.care_line()
    prompt = sa._system_prompt("dm", "durian_furniture", "furniture", datetime(2026, 1, 1),
                               "P", "T", 1, channel="instagram")
    assert "answered 10:15 AM to 6:30 PM" in prompt and "ALWAYS give these timings" in prompt
    # timings switched off → the number alone, as before
    monkeypatch.setattr(sa.config, "CUSTOMER_CARE_HOURS", "")
    assert "(toll-free)" in sa.care_line() and sa.with_care_hours(bare) == bare


# --- ISS-604: the Bikaner store card was held for "a non-allowlisted link" and
# plain English got a Hinglish reply.

def test_store_card_link_from_our_own_data_is_not_held():
    card = ("*FHC - Bikaner*\n📍 NH 15, Jaisalmer Road\n🗺️ https://share.google/XvyoVadNwk0hw9zHA")
    reply = f"Here are the details:\n{card}\n\nWhat are you planning for your home?"
    assert not sa.link_violation(reply)                                   # share.google allowed
    odd = "Map: https://maps.example.org/store-42."
    assert sa.link_violation(odd)                                          # made-up link → held
    assert not sa.link_violation(odd, sources="... https://maps.example.org/store-42 ...")
    why, _ = sa.hold_reason(reply, surface="dm", prof={}, sources=card)
    assert why != "reply contains a non-allowlisted link"


def test_reply_language_comes_from_the_customers_words():
    lang = sa._text_language
    for english in ("Hi share me bikaner store details, urgent need I want to visit this Saturday",
                    "Yes, my location is mumbai", "I stay in Thane West Mumbai",
                    "what is the rate of this sofa", "Thank you ji", "Hello"):
        assert lang(english) == "english", english
    for hinglish in ("rate kya hai", "3 pcs chahiye haridwar me", "shop kaha pr hai",
                     "double bed ka price kitna hoga", "price batao", "kitne ka hai"):
        assert lang(hinglish) == "hinglish", hinglish
    assert lang("मुझे सोफा चाहिए") == "hindi"
    assert lang("Width 3-4 feet ka rakhiyega...wall mounted") == "hinglish"
    assert lang("Maine mention Kiya hai Baner (बैनर) phir bhi aap details share ni kar rhe") == "hinglish"
    assert lang("??") == "" and lang("ok") == "" and lang("10*9ft") == ""
    # a word-less message keeps the language of their last real message
    assert sa._reply_language(["??"], ["Customer: Please share me bikaner store details",
                                       "Durian: *FHC - Bikaner* ..."]) == "english"
    assert sa._reply_language(["ok"], ["Customer: price kitna hai"]) == "hinglish"
    assert sa._reply_language([], []) == "english"


# --- ISS-638: no public reply to gibberish / off-topic comments

def test_meaningless_comments_get_no_reply():
    for junk in ("D.  F d d d d. .cb.hk", "5", "12", "a b c", "...", "x y z 9"):
        assert sa.is_meaningless_comment(junk), junk
        assert sa.is_low_value_comment(junk), junk
    for real in ("Pp", "Rs?", "DM", "price?", "?", "??", "Wow", "Nice sofa", "2bhk kitchen",
                 "6 seater", "Kitne ka hai", "बहुत सुंदर", "MRP", "emi?",
                 "সেই", "சூப்பர்  வாழ்த்துக்கள்", "ముఖవార్చస్సు బాగుంది",      # other scripts
                 "7*8", "8x3.5", "10p 7.6 ×4", "6 by 4",                       # sizes
                 "9451988188"):                                                # their phone
        assert not sa.is_meaningless_comment(real), real
    import main
    assert main._is_low_value_comment("D.  F d d d d. .cb.hk") and main._is_low_value_comment("5")
    assert not main._is_low_value_comment("Price of this sofa?")


def test_unclear_comment_is_left_unanswered_but_a_dm_is_not():
    unclear = {"kind": "unclear", "meaning": "A lone number."}
    assert sa._out_of_scope_reason(unclear, "5", False, "comment")
    assert sa._out_of_scope_reason(unclear, "5", False, "dm") == ""
    assert sa._out_of_scope_reason({"kind": "unrelated"}, "x", False, "comment")
    prompt = sa._comment_prompt("durianfurniture_official", "furniture", __import__("datetime").datetime(2026, 1, 1), "P", "T")
    assert 'OFF-TOPIC, UNRELATED or MEANINGLESS' in prompt and 'finish(action="ignore"' in prompt
    assert "happy to help with anything about Durian's furniture" not in prompt


def test_store_added_in_settings_keeps_its_own_link_without_a_listing(monkeypatch):
    import store_locator
    monkeypatch.setattr(store_locator, "_floor", lambda: [])
    monkeypatch.setattr(store_locator, "_override_doc", lambda: {"new_stores": [_NEW_STORE]})
    monkeypatch.setattr(store_locator.pincode_resolver, "coords", lambda p: None)
    monkeypatch.setattr(store_locator.store_maps, "link_for", lambda s: "")
    assert store_locator.all_stores()[0]["map_url"] == "https://maps.app.goo.gl/bikaner"



# --- ISS-633: a campaign lead's deal → one confirmation + resolve, no agent re-ask

class _AckFakeChatwoot:
    def __init__(self):
        self.sent, self.notes, self.status = [], [], []

    async def send_outgoing_message(self, conv_id, content, **_):
        self.sent.append(content)

    async def post_private_note(self, conv_id, content):
        self.notes.append(content)

    async def toggle_status(self, conv_id, status, **_):
        self.status.append(status)


def test_campaign_deal_is_confirmed_and_resolved(monkeypatch):
    import asyncio, main
    fake = _AckFakeChatwoot()
    monkeypatch.setattr(main, "chatwoot", fake)
    asyncio.run(main._campaign_ack_and_resolve(7, "Delhi"))
    assert fake.sent[0].startswith(main._CAMPAIGN_ACK) and "Kirti Nagar" in fake.sent[0]
    assert fake.status == ["resolved"] and "chat resolved" in fake.notes[0]
    fake2 = _AckFakeChatwoot()
    monkeypatch.setattr(main, "chatwoot", fake2)
    asyncio.run(main._campaign_ack_and_resolve(8, ""))            # no city in the ad
    assert fake2.sent == [main._CAMPAIGN_ACK] and fake2.status == ["resolved"]


def test_campaign_deal_message_never_reaches_the_agent(monkeypatch):
    import asyncio, main
    acks = []

    async def tag(*a, **k):
        return True

    async def capture(conv, conv_id, text):
        return {"deal_id": "D9", "city": "Delhi"}

    async def nothing(*a, **k):
        return None

    async def ack(conv_id, city):
        acks.append((conv_id, city))
    monkeypatch.setattr(main, "_maybe_tag_whatsapp_campaign", tag)
    monkeypatch.setattr(main, "_capture_whatsapp_campaign_lead", capture)
    monkeypatch.setattr(main, "_maybe_post_ad_note", nothing)
    monkeypatch.setattr(main, "_campaign_ack_and_resolve", ack)
    monkeypatch.setattr(main, "_social_channel_for", lambda *a: "whatsapp")
    monkeypatch.setattr(main, "_is_info_routing_inbox", lambda inbox: False)
    monkeypatch.setattr(main, "_is_silent_inbox", lambda inbox: False)
    data = {"message_type": 0, "content": "Hi, saw your ad on Meta ... in Delhi.",
            "inbox": {"id": 25, "channel_type": "Channel::Whatsapp"},
            "conversation": {"id": 13609, "inbox_id": 25, "custom_attributes": {}}}
    out = asyncio.run(main.handle_message_created(data))
    assert out == {"handled": "campaign_deal_ack", "deal_id": "D9"} and acks == [(13609, "Delhi")]
    monkeypatch.setattr(main.config, "WHATSAPP_CAMPAIGN_ACK_AND_RESOLVE", False)
    acks.clear()
    monkeypatch.setattr(main.config, "WHATSAPP_FHC_FLOW_ENABLED", False)
    monkeypatch.setattr(main.social_agent, "eligible", lambda *a, **k: False)
    try:
        asyncio.run(main.handle_message_created(data))
    except Exception:
        pass                                   # falls through to the normal flow
    assert acks == []



# --- ISS-665 (chat 15522): store details first, account line, unknown localities,
# a declined profile name is never proposed again

def test_store_question_uses_the_account_line_and_unknown_area_is_not_no_store(monkeypatch):
    import store_locator
    _mumbai_fhc(monkeypatch)
    monkeypatch.setattr(sa.config, "STORE_LOCATOR_ENABLED", True)
    monkeypatch.setattr(store_locator, "upcoming", lambda *a, **k: None)
    find = _sync(sa.SKILLS["find_showrooms"]["handler"])

    async def _no_pin(area, city):          # the area lookup finds nothing here
        return {}
    monkeypatch.setattr(sa.store_answer, "_area_pincode_llm", _no_pin)
    fhc_ctx = {"vertical": "fhc"}
    r = find(fhc_ctx, city="Mumbai")                         # no line → the FHC account's
    # a city with up to 3 studios → all their cards now, not "which one?" (ISS-784)
    assert r["resolved"] and "options" not in r and r["address_message"].count("📍") == 2
    assert "Do NOT ask for their name" in r["next"]
    r = find(fhc_ctx, city="Kandivali West")                  # can't place it ≠ no store
    assert r["unknown_place"] and "Kandivali West, Mumbai" in r["note"]
    assert "Never tell them there is no store" in r["note"]
    r = find(fhc_ctx, city="Kandivali West, Mumbai")          # with its city → both studios
    assert r["address_message"].count("📍") == 2
    assert store_locator.knows_place("Goregaon") and not store_locator.knows_place("Kandivali West")


def test_declined_profile_name_is_never_proposed_again():
    import asyncio
    msgs = [{"message_type": 0, "content": "We wud like to visit th store first"},
            {"message_type": 1, "content": "Shall we register this under the name Vandana Jolly?"},
            {"message_type": 0, "content": "No not on this name"},
            {"message_type": 0, "content": "Its fr my sister"}]
    assert sa._declined_profile_name(msgs)
    assert sa._declined_profile_name([{"message_type": 0, "content": "it's for my mother"}])
    assert not sa._declined_profile_name([{"message_type": 0, "content": "No, I need a sofa"}])
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "Vandana Jolly"}}}
    block = sa._enquiry_checklist({"identity": {}, "location": {}}, conv, name_declined=True)
    assert "Shall we register" not in block and "never propose that name again" in block
    ctx = {"conv": conv, "conv_id": 1, "profile": {}, "all_messages": msgs, "incoming_all": []}
    assert asyncio.run(sa._enquiry_name(ctx, "", False)) == ("ask", "")


def test_dm_prompt_puts_the_store_first():
    from datetime import datetime
    p = sa._system_prompt(surface="dm", inbox="durian_fullhomecustomisation", vertical="fhc",
                          now=datetime(2026, 11, 28), profile_block="P", templates="T",
                          n_customer_msgs=1)
    assert "STORE FIRST" in p and "NEVER held back" in p
    assert "list ALL of them and ask which one is nearest" in p
    assert "name at most 2 options" not in p


# --- ISS-604 follow-up: code-written lines in the customer's language; Hinglish
# with English nouns is still Hinglish

def test_hinglish_with_english_nouns_is_hinglish():
    for t in ("Vacancy khali h kya sar ji.. Delivery boy keliy",
              "Kitne rupaya squrefoot hai door deelarship lay to batye",
              "Aapke yahan job mil jaega", "Happy happy anniversary hamesha khush raho"):
        assert sa._text_language(t) == "hinglish", t
    for t in ("Hi share me bikaner store details, urgent need I want to visit this Saturday",
              "Please share the price of this sofa", "Thank you ji", "I want a 6 seater dining set"):
        assert sa._text_language(t) == "english", t


def test_code_written_lines_follow_the_customer_language(monkeypatch):
    monkeypatch.setattr(sa.config, "REPLY_IN_CUSTOMER_LANGUAGE", True)
    assert sa.reply_language({"language": "hinglish"}) == "hinglish"
    assert sa.reply_language({"language": "english"}) == "english"
    assert sa.reply_language(None) == "english"
    job = sa._handoff_line("job", "dm", True)
    assert sa.localize_line(job, "hinglish").startswith("Durian ke saath kaam karne")
    assert sa.localize_line(job, "hindi").startswith("ड्यूरियन")
    assert sa.localize_line(job, "english") == job
    assert sa.localize_line("Some model line", "hinglish") == "Some model line"
    for cat in ("complaint", "order_status", "legal", "job", "bulk"):
        for routed in (False, True):
            assert sa._handoff_line(cat, "dm", routed) in sa._LINE_TRANSLATIONS, (cat, routed)
    assert "HR team ke saath share" in sa._job_hr_line("hr@durian.in", "hinglish")
    assert "hr@durian.in" in sa._job_hr_line("hr@durian.in", "hindi")
    assert sa._complaint_ref(42, "hinglish") == " Aapka complaint reference number #42 hai."
    hl = sa.care_line("hinglish")
    assert "1800 209 3242" in hl and "sampark kar sakte hain" in hl and not sa.with_care_hours(hl) != hl
    monkeypatch.setattr(sa.config, "REPLY_IN_CUSTOMER_LANGUAGE", False)
    assert sa.reply_language({"language": "hinglish"}) == "english"


# --- ISS-688 (conv 16022): a door dealership asked for the profile name three
# times while the customer sent city, pincode, phone and line — no deal. -------

_C16022 = [
    {"message_type": 0, "content": "Hi"},
    {"message_type": 0, "content": "I need dealer ship"},
    {"message_type": 1, "content": "Hello! ... Full name: Shall we register this under the name "
                                   "Er Narendra Singh Rajput? Contact number: City or pincode:"},
    {"message_type": 0, "content": "Indore"},
    {"message_type": 0, "content": "452010"},
]


def test_name_asked_once_and_passed_is_a_yes():
    import asyncio
    assert sa._name_proposed_and_passed(_C16022, "Er Narendra Singh Rajput")
    # not yet answered anything since the question → still waiting
    assert not sa._name_proposed_and_passed(_C16022[:3], "Er Narendra Singh Rajput")
    # a different name was proposed → no
    assert not sa._name_proposed_and_passed(_C16022, "Rahul Verma")
    # a private note mentioning it is not a question to the customer
    note = [{"message_type": 1, "private": True, "content": "under the name Er Narendra Singh Rajput"},
            {"message_type": 0, "content": "ok"}]
    assert not sa._name_proposed_and_passed(note, "Er Narendra Singh Rajput")
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "Er Narendra Singh Rajput"}}}
    ctx = {"conv": conv, "conv_id": 1, "profile": {}, "all_messages": _C16022, "incoming_all": [],
           "latest_msg_id": 5}
    assert asyncio.run(sa._enquiry_name(ctx, "", False)) == ("ok", "Er Narendra Singh Rajput")
    block = sa._enquiry_checklist({"identity": {}, "location": {}}, conv, name_passed=True)
    assert "never ask about the name again" in block and "Shall we register" not in block
    # a decline still wins over silence
    declined = _C16022 + [{"message_type": 0, "content": "No not on this name"}]
    ctx["all_messages"] = declined
    assert asyncio.run(sa._enquiry_name(ctx, "", False)) == ("ask", "")


def test_door_dealership_goes_to_the_door_team():
    assert sa._handoff_team_name("dealer", "doors") == "doors / veneer / plywood (enquiry & complaints)"
    assert sa._handoff_team_name("dealer", "furniture") == "franchise/dealership"


# --- ISS-676 (conv 13276): the customer picked "Furniture - Pune - Creaticity"
# from our list, gave name + phone, and was still asked for a Pune pincode. ---

def test_picked_showroom_registers_without_a_pincode(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    # Pune has three furniture showrooms: a city alone is still ambiguous
    monkeypatch.setattr(sa.store_locator, "resolve", lambda vert, pincode=None, city=None: {
        "ambiguous": True, "options": ["Furniture - Pune - Creaticity",
                                       "Office Furniture - Pune-Creaticity Mall",
                                       "Furniture - Pune - Baner"]})
    monkeypatch.setattr(sa, "_retail_matrix_owner", lambda store: "3608871000257149336")
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = _front_ctx(["Where can I see this product in Pune?", "creaticity",
                      "Shola Carletti 9860834659"], contact="Delicate-Surf-718")
    r = asyncio.run(reg(ctx, line="furniture", name="Shola Carletti", phone="9860834659",
                        city="Pune", showroom="Furniture - Pune - Creaticity"))
    owner = ctx["conv"]["custom_attributes"]["retail_deal_owner"]
    assert r["deal_created"] is True and deals == [False]
    assert owner["location"] == "Furniture - Pune - Creaticity"
    assert owner["owner_id"] == "3608871000257149336"


def test_bare_place_prefers_the_home_furniture_store():
    hit = sa.store_locator.match_store("furniture", "creaticity")
    assert hit and hit["card_name"] == "Furniture - Pune - Creaticity"
    office = sa.store_locator.match_store("furniture", "office furniture creaticity")
    assert office and office["card_name"].startswith("Office Furniture")


def test_store_without_owner_takes_the_routing_matrix_owner():
    store = {"card_name": "Furniture - Pune - Creaticity"}
    assert sa._retail_matrix_owner(store) == "3608871000257149336"
    assert sa._retail_matrix_owner({"card_name": "Furniture - Amritsar"}) == ""


def test_doors_account_never_asks_which_line():
    now = sa.datetime(2026, 12, 1, 12, 0, tzinfo=sa.timezone.utc)
    doors = sa._system_prompt("dm", "duriandoor", "doors", now, "", "", 1, channel="instagram")
    assert "THIS IS THE DOORS ACCOUNT" in doors and "NEVER ask whether they want doors" in doors
    assert "line=doors" in doors and "THIS IS THE FURNITURE ACCOUNT" not in doors
    furn = sa._system_prompt("dm", "Whatsapp Furniture", "furniture", now, "", "", 1,
                             channel="whatsapp")
    assert "THIS IS THE DOORS ACCOUNT" not in furn and "line=furniture" in furn
    conv = {"custom_attributes": {}, "meta": {"sender": {"name": "x_1"}}}
    block = sa._enquiry_checklist({"identity": {}, "location": {}}, conv, vertical="doors")
    assert "Product line: doors — this account's line" in block and "never ask which" in block
    assert "Unknown until they say" not in block


# --- "Your enquiry is registered" for every new CRM enquiry: ORM finds new deals
# and leads in Zoho itself; FHC / modular go from the FHC number, the rest from
# the furniture number.

_REGISTERED = {"name": "durian_enquiry_registered", "language": "en", "status": "APPROVED",
               "category": "UTILITY", "components": [{"type": "BODY", "text":
               "Hi {{1}},\n\nYour {{2}} enquiry with Durian has been registered. "
               "Your reference number is {{3}}."}]}


def _registered_setup(monkeypatch, deal=None, lead=None, rule_ids=None):
    import crm_automation as ca
    import config_store
    _, cw, state = _auto_setup(monkeypatch, [], deal=deal, cw=_AutoCW(templates=[_REGISTERED]))
    doc = ca.get_doc()
    ids = rule_ids or {r["id"] for r in ca.ENQUIRY_RULES}
    for r in doc["rules"]:
        r["enabled"] = r["id"] in ids
    doc["enabled"] = True
    config_store.publish(doc, domain=config_store.CRM_AUTOMATION)
    state["lead"] = lead or _lead()

    async def fetch_lead(lead_id):
        return state["lead"]
    monkeypatch.setattr(ca, "_fetch_lead", fetch_lead)
    inboxes = []

    async def ensure(inbox_id, phone, name=""):
        inboxes.append(inbox_id)
        return 70, 700
    monkeypatch.setattr(cw, "ensure_whatsapp_conversation", ensure)
    return ca, cw, state, inboxes


def _fb_deal(**extra):
    from datetime import datetime, timezone
    fields = dict(Layout={"name": "Standard"}, Business_Verticals=["Doors"],
                  Lead_Source="FB Campaign Form", Deal_No="D-540071",
                  Created_Time=datetime.now(timezone.utc).isoformat())
    fields.update(extra)
    stage = fields.pop("Stage", "Qualified Deal (Please Select This )")
    return _ws_deal(stage=stage, **fields)


def test_enquiry_registered_defaults():
    import crm_automation as ca
    rules = {r["id"]: r for r in ca.DEFAULT_DOC["rules"]}
    lines = {ln["id"]: ln for ln in ca.DEFAULT_DOC["lines"]}
    assert lines["new_enquiry_furniture"]["inbox_id"] == 29
    assert lines["new_enquiry_fhc"]["inbox_id"] == 25
    reg = [r for r in ca.DEFAULT_DOC["rules"] if r["id"].startswith("registered_")]
    assert {(r["line"], r["trigger"]) for r in reg} == {
        ("new_enquiry_furniture", "deal_created"), ("new_enquiry_furniture", "lead_created"),
        ("new_enquiry_fhc", "deal_created"), ("new_enquiry_fhc", "lead_created")}
    assert all(r["template"] == "durian_enquiry_registered" and not r["enabled"]
               and r["phone_group"] == "enquiry_registered" for r in reg)
    assert rules["registered_fhc_deal"]["variables"][1] == {"source": "product_or_line",
                                                            "fallback": "home interiors"}
    assert ca.validate(ca.DEFAULT_DOC)["ok"]


def test_enquiry_number_and_product_line():
    import crm_automation as ca
    std = {"Layout": {"name": "Standard"}}
    assert ca.whatsapp_number_of({"Layout": {"name": "Home Studio"}}) == "fhc"
    assert ca.whatsapp_number_of(dict(std, Business_Verticals=["Wardrobe"])) == "fhc"
    for v in (["Doors"], ["Furniture"], [], ["Veneer"], ["Dealership / Franchise"]):
        assert ca.whatsapp_number_of(dict(std, Business_Verticals=v)) == "furniture"
    assert ca.product_line(dict(std, Business_Verticals=["Door"])) == "doors"
    assert ca.product_line(dict(std, Business_Verticals=["Dealership / Franchise"])) == "franchise"
    assert ca.product_line({"Layout": {"name": "Home Studio"}}) == "home interiors"
    assert ca.product_line(dict(std, Business_Verticals=["Other Verticals"])) == ""
    assert ca.filters_match({"match": [{"field": "Lead_Source", "op": "not_one_of",
                                        "value": "Showroom, Old Client"}]},
                            {"Lead_Source": "old client"})[0] is False


def test_new_furniture_number_deal_is_told_its_enquiry_is_registered(monkeypatch):
    import asyncio
    ca, cw, state, inboxes = _registered_setup(monkeypatch, deal=_fb_deal())
    out = asyncio.run(ca.handle_new_deal("555"))
    assert [(o["rule"], o["status"]) for o in out] == [("registered_furniture_deal", "sent")]
    assert inboxes == [29]
    _, _, params = cw.sent[0]
    assert params["name"] == "durian_enquiry_registered" and params["category"] == "UTILITY"
    assert params["processed_params"]["body"] == {"1": "Ravi Kumar", "2": "doors", "3": "D-540071"}
    assert "new deal D-540071 (FB Campaign Form)" in cw.notes[0]
    assert asyncio.run(ca.handle_new_deal("555"))[0]["status"] == "already handled"


def test_fhc_deal_goes_from_the_fhc_number(monkeypatch):
    import asyncio
    deal = _fb_deal(Layout={"name": "Home Studio"}, Business_Verticals=[], Lead_Source="Website")
    ca, cw, _, inboxes = _registered_setup(monkeypatch, deal=deal)
    out = asyncio.run(ca.handle_new_deal("555"))
    assert [o["rule"] for o in out] == ["registered_fhc_deal"] and inboxes == [25]
    assert cw.sent[0][2]["processed_params"]["body"]["2"] == "home interiors"


def test_showroom_closed_and_orm_deals_get_nothing(monkeypatch):
    import asyncio
    for extra in ({"Lead_Source": "Showroom"}, {"Lead_Source": "Old Client"},
                  {"Stage": "Closed Won"},
                  {"Description": "Category:  enquiry\nChatwoot:  https://orm/app/accounts/1/conversations/5"}):
        ca, cw, _, _ = _registered_setup(monkeypatch, deal=_fb_deal(**extra))
        assert asyncio.run(ca.handle_new_deal("555")) == [] and not cw.sent, extra


def test_lead_then_its_deal_hear_it_once(monkeypatch):
    import asyncio
    lead = _lead(Mobile="9876543210")
    ca, cw, state, _ = _registered_setup(monkeypatch, deal=_fb_deal(Mobile="98765 43210",
                                                                    Business_Verticals=["Furniture"]),
                                         lead=lead)
    out = asyncio.run(ca.handle_lead("77"))
    assert out[0]["rule"] == "registered_furniture_lead" and out[0]["status"] == "sent"
    assert cw.sent[0][2]["processed_params"]["body"] == {"1": "Asha Rao", "2": "furniture",
                                                         "3": "9876543210"}
    out = asyncio.run(ca.handle_new_deal("555"))      # the lead converted to a deal
    assert out[0]["status"] == "skipped" and "already got this message" in out[0]["detail"]
    assert len(cw.sent) == 1


def test_poll_starts_from_now_then_runs_new_records(monkeypatch):
    import asyncio
    from datetime import timedelta
    ca, cw, state, _ = _registered_setup(monkeypatch, deal=_fb_deal())
    now = ca._now()
    listed, handled = {"Deals": [], "Leads": []}, []

    async def req(method, path, params=None, json_body=None):
        return {"data": sorted(listed[path.strip("/")], key=lambda r: r["Created_Time"],
                               reverse=True), "info": {"more_records": False}}
    monkeypatch.setattr(ca.zoho_crm, "_crm_request", req)

    async def new_deal(i):
        handled.append(("deal", i))
        return []

    async def new_lead(i):
        handled.append(("lead", i))
        return []
    monkeypatch.setattr(ca, "handle_new_deal", new_deal)
    monkeypatch.setattr(ca, "handle_lead", new_lead)
    listed["Deals"] = [{"id": "old", "Created_Time": (now - timedelta(minutes=10)).isoformat()}]
    assert asyncio.run(ca.poll_new_records()) == 0 and handled == []     # first look: start point only
    ts = lambda s: (ca._now() - timedelta(seconds=s)).isoformat()
    listed["Deals"] += [{"id": "d1", "Created_Time": ts(100)}, {"id": "fresh", "Created_Time": ts(5)}]
    listed["Leads"] = [{"id": "l1", "Created_Time": ts(95)}]
    # make the stored start point a little older so d1 / l1 fall after it
    for m in ("Deals", "Leads"):
        ca._set_cursor(m, ca._now() - timedelta(seconds=120))
    assert asyncio.run(ca.poll_new_records()) == 2
    assert handled == [("deal", "d1"), ("lead", "l1")]                    # "fresh" waits to settle
    handled.clear()
    assert asyncio.run(ca.poll_new_records()) == 0                        # nothing twice


def test_poll_does_nothing_while_the_rules_are_off(monkeypatch):
    import asyncio
    ca, cw, _, _ = _registered_setup(monkeypatch, rule_ids={"furniture_msg1"})
    calls = []

    async def req(*a, **k):
        calls.append(a)
        return {"data": []}
    monkeypatch.setattr(ca.zoho_crm, "_crm_request", req)
    asyncio.run(ca.poll_new_records())
    asyncio.run(ca.poll_new_records())
    assert calls == [] and ca._cursor("Deals") is not None


def test_enquiry_names_the_product_when_the_form_has_one(monkeypatch):
    import asyncio
    import crm_automation as ca
    cat = {"JACKLIN/A/KB": {"family": "JACKLIN", "name": "KING BED", "category": "BEDS"},
           "VIVIAN/3": {"family": "VIVIAN", "name": "3 SEATER", "category": "RECLINING SOFAS"}}
    monkeypatch.setattr(ca.product_catalog, "get",
                        lambda sku: dict(cat[sku], sku=sku) if sku in cat else None)
    assert ca.enquired_product({"SKU_Name": ["JACKLIN/A/KB"]}) == "Jacklin King Bed"
    assert ca.enquired_product({"SKU_Name": ["VIVIAN/3"]}) == "Vivian 3 Seater Recliner"
    assert ca.enquired_product({"SKU_Name": ["MALIBU/CT"]}) == "Malibu"       # not in the catalog
    assert ca.enquired_product({"SKU_Name": ["DWS/34723/A"]}) == ""
    assert ca.enquired_product({"Requirements": ["Kitchen", "Wardrobe"]}) == "kitchen and wardrobe"
    assert ca.enquired_product({"what_are_you_looking_for": "sliding_wardrobe"}) == "sliding wardrobe"
    assert ca.enquired_product({"what_are_you_looking_for": "need_expert_recommendation"}) == ""
    assert ca.enquired_product({"Product_Category": ["Living"]}) == ""
    deal = _fb_deal(Lead_Source="Website", Integration_Source="Website - Sold Out",
                    SKU_Name=["JACKLIN/A/KB"], Business_Verticals=["Furniture"])
    ca_, cw, _, _ = _registered_setup(monkeypatch, deal=deal)
    asyncio.run(ca_.handle_new_deal("555"))
    assert cw.sent[0][2]["processed_params"]["body"]["2"] == "Jacklin King Bed"


def test_placeholder_names_are_never_used_in_a_greeting():
    import crm_automation as ca
    assert ca.person_name("Not Mentioned") == ""
    assert ca.person_name("NA") == "" and ca.person_name(".") == "" and ca.person_name("") == ""
    assert ca.person_name("9876543210") == ""
    assert ca.person_name("Mohit .") == "Mohit"
    assert ca.person_name("Hiral Shah Shah") == "Hiral Shah"
    assert ca.person_name("rakesh vaghela") == "Rakesh Vaghela"
    assert ca.person_name("Evangelyne syiem Syiem") == "Evangelyne syiem"
    assert ca.person_name("McDonald D'Souza") == "McDonald D'Souza"
    var = {"source": "contact_name", "fallback": "there"}
    deal = {"Contact_Name": {"name": "Not Mentioned"}, "Deal_Name": "Not Mentioned"}
    assert ca.resolve_variable(var, deal, []) == "there"
    deal = {"Contact_Name": {"name": "Not Mentioned"}, "Deal_Name": "Priya Nair — GMB"}
    assert ca.resolve_variable(var, deal, []) == "Priya Nair"


# --- ISS-705 (conv 9359): a customer who wants to buy ONLINE gets the
# e-commerce owner's deal (a showroom deal already made is moved), the chat is
# assigned to the e-commerce person, labelled online-order, no agent-needed.

def _ecom_setup(monkeypatch):
    fake, deals, notes = _front_setup(monkeypatch)
    fake.assigned, fake.removed = [], []

    async def assign_agent(conv_id, agent_id):
        fake.assigned.append(agent_id)

    async def remove_label(conv_id, label):
        fake.removed.append(label)
    fake.assign_agent, fake.remove_label = assign_agent, remove_label
    updates = []

    async def update_deal(deal_id, fields):
        updates.append((deal_id, fields))
        return True

    async def stage(deal_id):
        return "Qualified Deal (Please Select This )"
    monkeypatch.setattr(sa.zoho_crm, "update_deal", update_deal)
    monkeypatch.setattr(sa.zoho_crm, "get_deal_stage", stage)
    monkeypatch.setattr(sa.config, "ECOM_CRM_OWNER_ID", "3608871000223842094")
    monkeypatch.setattr(sa.config, "ECOM_ASSIGNEE_ID", 7)
    return fake, deals, notes, updates


def test_online_buyer_gets_an_ecommerce_deal_and_sushil(monkeypatch):
    import asyncio
    fake, deals, notes, updates = _ecom_setup(monkeypatch)
    order = sa.SKILLS["register_online_order"]["handler"]
    ctx = _front_ctx(["I want to buy the Juda bed online", "Neha Singh 7208916569"])
    r = asyncio.run(order(ctx, name="Neha Singh", phone="7208916569",
                          product="Juda Queen Size Bed"))
    ca = ctx["conv"]["custom_attributes"]
    assert r["registered"] and r["deal_created"] and not r["moved"] and deals == [False]
    assert ca["retail_deal_owner"]["owner_id"] == "3608871000223842094"
    assert ca["retail_deal_owner"]["owner_name"] == "E-COMMERCE" and ca["online_order"]
    assert fake.assigned == [7] and "online-order" in fake.labels
    assert {"agent-needed", "agent-needed-instagram"} <= set(fake.removed)
    assert notes and "Juda Queen Size Bed" in notes[0][1]
    assert "showroom" in r["next"] and "Do NOT mention a showroom" in r["next"]
    assert not updates
    # the same chat again: no second deal, no second hand-over
    again = asyncio.run(order(ctx, name="Neha Singh", phone="7208916569"))
    assert again.get("already_registered") and deals == [False] and fake.assigned == [7]


def test_showroom_deal_is_moved_when_they_want_to_buy_online(monkeypatch):
    import asyncio
    fake, deals, notes, updates = _ecom_setup(monkeypatch)
    order = sa.SKILLS["register_online_order"]["handler"]
    ctx = _front_ctx(["i want to purchase by online", "kindly transfer my deal to online team"],
                     contact="Neha", profile={"identity": {"phone": {"value": "7208916569"},
                                                            "name": {"value": "Neha"}},
                                              "location": {}},
                     ca={"crm_deals": {"furniture": "3608871000655884039"},
                         "crm_deal_id": "3608871000655884039",
                         "enquiry_customer_name": "Neha",
                         "retail_deal_owner": {"owner_id": "3608871000104057837",
                                               "location": "Furniture - Thane - Subhash Nagar"}})
    r = asyncio.run(order(ctx))
    assert r["registered"] and r["moved"] and not r["deal_created"] and deals == []
    assert updates == [("3608871000655884039", {"Owner": {"id": "3608871000223842094"}})]
    assert "moved from Furniture - Thane - Subhash Nagar" in notes[0][1]
    assert fake.assigned == [7]
    assert "E-COMMERCE" in fake.notes[-1] and "moved the showroom deal" in fake.notes[-1]


def test_online_order_asks_only_for_name_and_number(monkeypatch):
    import asyncio
    fake, deals, _, _ = _ecom_setup(monkeypatch)
    order = sa.SKILLS["register_online_order"]["handler"]
    r = asyncio.run(order(_front_ctx(["I want to order online"], contact="")))
    assert r["registered"] is False and len(r["missing"]) == 2
    assert not any("city" in m or "pincode" in m for m in r["missing"])
    assert not deals and not fake.assigned


def test_no_generic_handover_after_an_online_order():
    import asyncio
    ctx = {"conv": {"custom_attributes": {}}, "conv_id": 1, "online_order_done": True,
           "surface": "dm"}
    r = asyncio.run(sa._sk_escalate(ctx, reason="wants online team", category="other"))
    assert r["escalated"] is False and not ctx.get("escalate")


def test_prompt_sends_online_buyers_to_the_online_team():
    now = sa.datetime(2026, 12, 2, 12, 0, tzinfo=sa.timezone.utc)
    p = sa._system_prompt("dm", "Whatsapp Furniture", "furniture", now, "", "", 1,
                          channel="whatsapp")
    assert "ONLINE PURCHASE" in p and "register_online_order" in p
    tools = [t["name"] for t in sa.tools_for_responses("dm")]
    assert "register_online_order" in tools
    assert "register_online_order" not in [t["name"] for t in sa.tools_for_responses("comment")]


# --- ISS-383 (conv 12188): "Does this unit require assembly?" about the Juda
# chest of drawers was answered "the catalogue does not specify". The product
# page's details come from the storefront feed (assemblyType Knock Down …).

_JUDA_ROW = {"_root_": "9", "title": "Juda", "availability": "true", "vertical": "Furniture",
             "productURL": "https://www.durian.in/product/juda-white-engineered-wood-chest-of-drawer",
             "category": ["Chest of Drawers"], "assemblyType": ["Knock Down"],
             "dimension": ["(W)760mm X (D)400mm X (H)750mm"], "warranty": ["3 Years"],
             "primaryMaterial": ["Engineered Wood"], "noOfDrawers": ["4"],
             "careMaintenance": ["&bull; Clean your storage pieces regularly.\n&bull; Use a "
                                 "soft microfibre cloth.\n&bull; Never use an abrasive "
                                 "sponge.\n&bull; Wipe spills."]}


def _feed_client(monkeypatch, rows, asked):
    import website_search as ws

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": {"products": rows}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            asked.append(params)
            return _Resp()
    monkeypatch.setattr(ws.httpx, "AsyncClient", _Client)
    return ws


def test_product_details_read_the_product_page_data(monkeypatch):
    import asyncio
    asked = []
    other = dict(_JUDA_ROW, title="Juda Bed", productURL="https://www.durian.in/product/juda-bed",
                 assemblyType=["Assembly Not Required"])
    ws = _feed_client(monkeypatch, [other, _JUDA_ROW], asked)
    d = asyncio.run(ws.product_details(_JUDA_ROW["productURL"]))
    assert d["title"] == "Juda" and d["assembly"] == "Knock Down"      # the linked page, not row 1
    assert "assembled at your home" in d["assembly_means"] and "free" in d["assembly_means"]
    assert d["dimensions"].startswith("(W)760mm") and d["warranty"] == "3 Years"
    assert d["material"] == "Engineered Wood" and d["drawers"] == "4"
    assert d["care"] == ["Clean your storage pieces regularly.", "Use a soft microfibre cloth.",
                         "Never use an abrasive sponge."]
    assert asked[0]["q"] == "juda white engineered wood chest of drawer"
    assert "assemblyType" in asked[0]["fields"]
    # by name: the best storefront match
    assert asyncio.run(ws.product_details("Juda Bed"))["assembly_means"].startswith("Comes ready")


def test_assembly_question_is_answered_from_the_details(monkeypatch):
    import asyncio
    asked = []
    _feed_client(monkeypatch, [_JUDA_ROW], asked)
    skill = sa.SKILLS["get_product_details"]["handler"]
    r = asyncio.run(skill({}, product="Juda chest of drawers"))
    assert r["found"] and r["details"]["assembly"] == "Knock Down" and "note" not in r
    _feed_client(monkeypatch, [dict(_JUDA_ROW, assemblyType=[])], asked)
    r = asyncio.run(skill({}, product="Juda chest of drawers"))
    assert "assembly" not in r["details"] and "do not guess" in r["note"]
    _feed_client(monkeypatch, [], asked)
    assert asyncio.run(skill({}, product="Nothing"))["found"] is False


def test_buying_questions_about_assembly_are_not_after_sales():
    now = sa.datetime(2026, 12, 2, 12, 0, tzinfo=sa.timezone.utc)
    p = sa._system_prompt("dm", "Furniture Bot", "furniture", now, "", "", 1, channel="website")
    assert "get_product_details" in p and "BUYING question" in p
    assert "get_product_details" in [t["name"] for t in sa.tools_for_responses("dm")]
    import inspect
    assert "is a durian_enquiry" in inspect.getsource(sa)


# --- ISS-169: furniture bulk orders were routed to the doors owner because the
# check matched "door" inside "outdoor" / "indoor" (convs 8429, 8888, 10663, 16546).

def test_bulk_furniture_with_outdoor_or_indoor_is_not_doors():
    import main
    gla_subject = ("Invitation for Furniture Catalogue Submission & Meeting – Bulk Furniture "
                   "Procurement | GLA University, Mathura")
    gla_body = ("We are exploring established furniture companies for the bulk procurement of "
                "furniture … - hostel furniture - outdoor furniture - customized furniture. "
                "Student desks and benches, writing-pad chairs.")
    assert main._mentions_doors(gla_body, gla_subject) is False
    apmt_subject = ("APMT RFQ: PR 4696045_SITC of Café table, Chair and coffee station for "
                    "admin_Urgent Need")
    apmt_body = "Supply of upholstered chairs, suitable for indoor use as per SOW."
    assert main._mentions_doors(apmt_body, apmt_subject) is False
    # a door that is part of the furniture is still furniture
    assert main._mentions_doors("We need 40 two-door wardrobes and 3-door almirahs, "
                                "cupboards with glass doors for the hostel.",
                                "Hostel furniture requirement") is False
    assert main._mentions_doors("Quote for 3 door wardrobe x 50 and study tables", "") is False


def test_real_doors_bulk_orders_still_go_to_the_doors_desk():
    import main
    assert main._mentions_doors("We need 250 flush doors with door frames for our project.",
                                "Requirement of flush doors for a residential project")
    assert main._mentions_doors("Please quote plywood 18mm and teak veneer sheets, 500 nos.", "")
    assert main._mentions_doors("Bulk order: 120 doors for our hotel rooms, laminate finish.",
                                "RFQ")
    assert main._mentions_doors("", "Door frames and doors – bulk enquiry")


# --- ISS-688 came back (conv 4136): a door dealership for Surat registered its
# deal on the door desk (Rohit K), but the reply said it "will be handled by
# Doors - Indore" and pasted that store's address and manager. --------------

_C4136 = ["Hi I am Priya, I want Durian door dealership for Surat 395009. "
          "Kindly assist me & connect with team", "You can 9000012345"]


def _deal_city(fake):
    return [m["deal_customer_details"] for m in fake.merged
            if "deal_customer_details" in m][-1]["city"]


def _lead_ctx(texts):
    return {"all_messages": [{"message_type": 0, "content": t} for t in texts],
            "incoming_all": list(texts)}


def test_business_lead_is_read_from_the_customers_ask():
    assert sa._business_lead(_lead_ctx(_C4136)) == "dealer"
    assert sa._business_lead(_lead_ctx(["I want to take franchise of Durian in Kanpur"])) == "dealer"
    assert sa._business_lead(_lead_ctx(["mujhe distributor banna hai"])) == "dealer"
    assert sa._business_lead(_lead_ctx(["how to become a door dealer?"])) == "dealer"
    assert sa._business_lead(_lead_ctx(["need wholesale supply of doors"])) == "bulk"
    # a buyer looking for a store is not a business lead
    assert sa._business_lead(_lead_ctx(["who is your dealer in Surat?", "dealer near me"])) == ""
    assert sa._business_lead(_lead_ctx(["I want a main door for my flat"])) == ""
    # the agent's own reading counts; "customer" leaves it to the ask
    assert sa._business_lead(_lead_ctx(["hello"]), "dealer") == "dealer"
    assert sa._business_lead(_lead_ctx(_C4136), "customer") == "dealer"
    # a dealership asked in an EARLIER (resolved) engagement doesn't carry over
    old = {"all_messages": [
        {"message_type": 0, "content": "I want a dealership"},
        {"message_type": 2, "content": "Conversation was marked resolved by Neha Singh"},
        {"message_type": 0, "content": "price of the Ace door?"}]}
    assert sa._business_lead(old) == ""


def test_door_dealership_deal_names_no_store(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = dict(_front_ctx(_C4136, contact="Priya Sharma"), vertical="doors")
    r = asyncio.run(reg(ctx, line="doors", name="Priya", phone="9000012345",
                        city="Surat", pincode="395009"))
    assert r["deal_created"] is True and len(deals) == 1
    assert r["business_lead"] == "dealer" and "store_card" not in r
    assert "escalate_to_human with category dealer" in r["next"]
    assert "doors store" not in str(r) and "Kirti Nagar" not in str(r)
    # the deal keeps the customer's own city, not a store's
    assert _deal_city(fake) == "Surat"


def test_door_dealership_with_only_a_pincode_keeps_the_customers_place(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = dict(_front_ctx(_C4136, contact="Priya Sharma"), vertical="doors")
    r = asyncio.run(reg(ctx, line="doors", name="Priya", phone="9000012345",
                        pincode="395009", lead="dealer"))
    assert r["deal_created"] is True and "store_card" not in r
    assert _deal_city(fake) == "Pincode 395009"


def test_retail_door_enquiry_still_gets_its_store_card(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = dict(_front_ctx(["I want a main door for my flat in Delhi 110015", "Rahul Verma 9000012345"],
                          contact="Rahul Verma"), vertical="doors")
    r = asyncio.run(reg(ctx, line="doors", name="Rahul Verma", name_confirmed=True,
                        phone="9000012345", city="Delhi", pincode="110015"))
    assert r["deal_created"] is True and "doors store" in r["store_card"]
    assert "business_lead" not in r


def test_furniture_franchise_is_not_announced_as_a_showroom(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = _front_ctx(["I want to take a Durian furniture franchise in Delhi", "Amit Shah 9876543210"],
                     contact="Amit Shah")
    r = asyncio.run(reg(ctx, line="furniture", name="Amit Shah", name_confirmed=True,
                        phone="9876543210", city="Delhi", pincode="110015"))
    assert r["deal_created"] is True and r["business_lead"] == "dealer"
    assert "showroom" not in r and "furniture store" not in r["next"]


def test_business_leads_prompt_and_skill_say_no_store():
    now = sa.datetime(2026, 12, 2, 12, 0, tzinfo=sa.timezone.utc)
    p = sa._system_prompt("dm", "duriandoor", "doors", now, "", "", 1, channel="instagram")
    assert "lead=dealer" in p and "never name or" in p
    spec = sa.SKILLS["register_enquiry"]
    assert spec["params"]["lead"]["enum"] == ["customer", "dealer", "bulk"]


# --- ISS-739: Borivali 400092 routed to Worli. The geocoder puts 55 Mumbai
# pincodes on ONE point near Mumbai Central, so "nearest store" from it is a
# guess; the client's pincode sheet decides, else the customer is asked.

_WIDE_STORES = [
    {"id": "near-known", "name": "Durian Furniture - Near", "card_name": "Furniture - Near",
     "verticals": ["furniture"], "primary_vertical": "furniture", "city": "Metro",
     "pincode": "400001", "lat": 19.00, "lon": 72.84},
    {"id": "far-tagged", "name": "Durian Furniture - Far", "card_name": "Furniture - Far",
     "verticals": ["furniture"], "primary_vertical": "furniture", "city": "Metro",
     "pincode": "400002", "lat": 19.17, "lon": 72.85},
    {"id": "newer", "name": "Durian Furniture - Newer", "card_name": "Furniture - Newer",
     "verticals": ["furniture"], "primary_vertical": "furniture", "city": "Metro",
     "pincode": "400003", "lat": 19.05, "lon": 72.84},
    {"id": "studio-a", "name": "FHC A", "card_name": "FHC A", "verticals": ["fhc"],
     "primary_vertical": "fhc", "city": "Metro", "pincode": "400004", "lat": 19.00, "lon": 72.84},
    {"id": "studio-b", "name": "FHC B", "card_name": "FHC B", "verticals": ["fhc"],
     "primary_vertical": "fhc", "city": "Metro", "pincode": "400005", "lat": 19.17, "lon": 72.85}]


def _wide(monkeypatch, stores, approximate=True, tag="Far"):
    import store_locator as sl
    monkeypatch.setattr(sl, "_floor", lambda: [dict(s) for s in stores])
    monkeypatch.setattr(sl, "_override_doc", lambda: {})
    monkeypatch.setattr(sl.store_maps, "link_for", lambda s: "")
    monkeypatch.setattr(sl, "_TAG_STORES", {"far": ["far-tagged"], "near": ["near-known"],
                                            "metro": ["near-known", "far-tagged"]})
    monkeypatch.setattr(sl, "_SHEET_STORES", {"near-known", "far-tagged"})
    monkeypatch.setattr(sl.pincode_resolver, "coords", lambda p: (18.98, 72.83))
    monkeypatch.setattr(sl.pincode_resolver, "is_approximate", lambda p: approximate)
    monkeypatch.setattr(sl.pincode_resolver, "furniture_tag", lambda p: tag)
    return sl


def test_wide_pincode_follows_the_client_sheet(monkeypatch):
    two = [s for s in _WIDE_STORES if s["id"] in ("near-known", "far-tagged")]
    sl = _wide(monkeypatch, two)
    assert sl.resolve("furniture", pincode="400092")["id"] == "far-tagged"   # not the nearer guess
    # a precisely placed pincode keeps "nearest store"; the sheet is not consulted
    sl = _wide(monkeypatch, two, approximate=False)
    assert sl.resolve("furniture", pincode="400092")["id"] == "near-known"
    # only ONE store in range → no doubt, no question
    sl = _wide(monkeypatch, two[:1])
    assert sl.resolve("furniture", pincode="400092")["id"] == "near-known"


def test_wide_pincode_asks_when_the_sheet_cannot_settle_it(monkeypatch):
    two = [s for s in _WIDE_STORES if s["id"] in ("near-known", "far-tagged")]
    for tag in (None, "Somewhere Else"):             # untagged / a label we can't map
        r = _wide(monkeypatch, two, tag=tag).resolve("furniture", pincode="400092")
        assert r["ambiguous"] and r["reason"] == "approximate_pincode"
        assert r["options"] == ["Furniture - Near", "Furniture - Far"] and r["city"] == "Metro"
    # a city-wide label → ask among ITS stores only
    r = _wide(monkeypatch, _WIDE_STORES[:3], tag="Metro").resolve("furniture", pincode="400092")
    assert r["ambiguous"] and r["options"] == ["Furniture - Near", "Furniture - Far"]
    # a store opened after the sheet is nearer than the tagged one (Thane city is
    # still tagged "Goregaon") → the tag may be stale → ask, newer store included
    r = _wide(monkeypatch, _WIDE_STORES[:3]).resolve("furniture", pincode="400092")
    assert r["ambiguous"] and r["options"] == ["Furniture - Near", "Furniture - Newer",
                                               "Furniture - Far"]
    # the sheet only covers furniture: several studios around a wide pincode → ask
    r = _wide(monkeypatch, _WIDE_STORES[3:]).resolve("fhc", pincode="400092")
    assert r["ambiguous"] and r["options"] == ["FHC A", "FHC B"]
    # a place the customer names still wins over the pincode
    assert _wide(monkeypatch, _WIDE_STORES[:3]).resolve(
        "furniture", pincode="400092", city="Newer")["id"] == "newer"


def test_iss739_borivali_goes_to_goregaon_on_real_data(monkeypatch):
    import pincode_resolver as pr
    import store_locator as sl
    monkeypatch.setattr(sl, "_override_doc", lambda: {})
    assert pr.is_approximate("400092") and pr.furniture_tag("400092") == "Goregaon"
    assert not pr.is_approximate("400018")
    for pin in ("400092", "400067", "400068"):          # Borivali, Kandivali, Dahisar
        assert sl.resolve("furniture", pincode=pin)["id"] == "furniture-store-in-mumbai-goregaon"
    thane = sl.resolve("furniture", pincode="400601")     # tagged Goregaon, Thane opened since
    assert thane["ambiguous"] and "Thane" in thane["options"][0]


def test_every_sheet_label_maps_to_a_real_store():
    import json
    import store_locator as sl
    data = Path(sl.__file__).parent / "data"
    ids = {s["id"] for s in json.loads((data / "store_registry.json").read_text())}
    labels = json.loads((data / "pincode_tags.json").read_text())["tags"]
    unmapped = {lb for lb in labels if sl._tag_key(lb) not in sl._TAG_STORES}
    assert unmapped == {"Ghitorni - SR", "Faridabad - SR"}   # waiting on the client
    assert {i for v in sl._TAG_STORES.values() for i in v} <= ids
    assert sl._tag_key("Lucknow -Indiranagar") == "lucknow-indiranagar"
    assert sl._tag_key(" bangalore-SN ") == "bangalore-sn"


def test_wide_pincode_never_asks_for_the_pincode_again(monkeypatch):
    import asyncio
    wide = {"ambiguous": True, "vertical": "fhc", "reason": "approximate_pincode",
            "city": "Mumbai", "options": ["FHC A", "FHC B"]}
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: dict(wide))
    r = asyncio.run(sa._find_showrooms_locator("fhc", "400092", ""))
    assert r["options"] == ["FHC A", "FHC B"]
    assert "do NOT ask for their pincode again" in r["note"] and "area pincode" not in r["note"]
    city = {**wide, "reason": "city"}
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: dict(city))
    assert "area pincode" in asyncio.run(sa._find_showrooms_locator("fhc", "", "Mumbai"))["note"]
    # FHC enquiry with a wide pincode typed in this chat → the customer picks the studio
    monkeypatch.setattr(sa.store_locator, "resolve", lambda *a, **k: dict(wide))
    monkeypatch.setattr(sa.store_locator, "match_store", lambda *a, **k: None)
    ctx = {"conv_id": 1, "channel": "whatsapp", "vertical": "fhc",
           "conv": {"custom_attributes": {}}, "profile": {},
           "incoming_all": ["400092"], "all_messages": [{"message_type": 0, "content": "400092"}]}
    r = asyncio.run(sa._sk_register_enquiry(ctx, category="fhc", city="Mumbai",
                                            pincode="400092", confirm=True))
    assert r["registered"] is False and r["choose_showroom"] and r["options"] == ["FHC A", "FHC B"]
    assert "do NOT ask for their pincode" in r["note"]


# --- ISS-762: no reply to keyboard mash; an unclear chat message is asked about once

_MASH = ["Mll5 llllpl..l Ml L m. Ll", "Kml8", ". Lk", "LLasa", ".k M L", ".mm.",
         "L..l Lloo", "Popl", "RRADDCFGHRYzyUI EASDCFHGERTYU", "ASDCFGERTYUIO", "Ghfj"]


def test_gibberish_gets_no_reply_on_any_channel():
    for junk in _MASH:
        assert not sa._could_be_real(junk), junk
        for surface in ("", "dm", "comment"):
            assert sa._out_of_scope_reason({"kind": "gibberish"}, junk, False, surface), junk
    assert "gibberish" in sa._UNDERSTAND_KINDS and "Mll5 llllpl..l" in sa._UNDERSTAND_PROMPT


def test_anything_possibly_real_is_never_treated_as_gibberish():
    for real in ("400092", "98765 43210", "a.b@gmail.com", "www.durian.in", "6x4", "7*8",
                 "pp", "Rs?", "emi", "ok", "hii", "हाँ जी", "सोफा", "Ok 👍"):
        assert sa._could_be_real(real), real


def _mash_msgs(minutes_ago=2, media=False):
    import time
    t = int(time.time() - minutes_ago * 60)
    last = {"message_type": 0, "content": "Popl", "created_at": t + 30}
    if media:
        last["attachments"] = [{"data_url": "https://x/photo.jpg", "file_type": "image"}]
    return [{"message_type": 0, "content": "Kml8", "created_at": t - 30},
            {"message_type": 1, "content": "Please tell us what you're looking for.",
             "created_at": t},
            last]


def test_gibberish_burst_is_left_unanswered(monkeypatch):
    res, fake, _ = _run_gate(monkeypatch, {"language": "english", "kind": "gibberish",
                                           "meaning": "Random letters."}, msgs=_mash_msgs())
    assert res == {"handled": "out_of_scope_silent", "kind": "gibberish"}
    assert "random letters" in fake.notes[0] and fake.status == "resolved"


def test_gibberish_with_a_photo_or_a_pincode_still_reaches_the_agent(monkeypatch):
    mash = {"language": "english", "kind": "gibberish", "meaning": "Random letters."}
    res, fake, _ = _run_gate(monkeypatch, dict(mash), msgs=_mash_msgs(media=True))
    assert res == "agent" and not fake.notes
    msgs = _mash_msgs()
    msgs[-1]["content"] = "kml 400092"
    res, fake, _ = _run_gate(monkeypatch, dict(mash), msgs=msgs)
    assert res == "agent" and not fake.notes


def test_unclear_chat_message_is_asked_about_once(monkeypatch):
    import time
    unclear = {"language": "english", "kind": "unclear", "meaning": "Not clear."}
    # first unclear message: the agent asks, and the ask is remembered
    res, fake, _ = _run_gate(monkeypatch, dict(unclear), msgs=_mash_msgs())
    assert res == "agent" and not fake.notes and fake.attrs[0]["unclear_ask_at"] > 0
    # another unclear one right after that ask: no reply
    asked = {"unclear_ask_at": int(time.time()) - 60}
    res, fake, _ = _run_gate(monkeypatch, dict(unclear), msgs=_mash_msgs(), ca=asked)
    assert res == {"handled": "out_of_scope_silent", "kind": "unclear"}
    assert "asked what they need" in fake.notes[0]
    # a clear message in between resets it
    res, fake, _ = _run_gate(monkeypatch, {"language": "english", "kind": "durian_enquiry",
                                           "meaning": "Sofa price."}, msgs=_mash_msgs(), ca=asked)
    assert res == "agent" and fake.attrs == [{"unclear_ask_at": None}]
    # an old ask (outside the window) or a photo gets the agent again
    old = {"unclear_ask_at": int(time.time()) - 3 * 24 * 3600}
    res, _, _ = _run_gate(monkeypatch, dict(unclear), msgs=_mash_msgs(), ca=old)
    assert res == "agent"
    res, _, _ = _run_gate(monkeypatch, dict(unclear), msgs=_mash_msgs(media=True), ca=asked)
    assert res == "agent"


def test_unclear_ask_pending_rules():
    now = 1_800_000_000
    pending = sa._unclear_ask_pending
    assert pending({"unclear_ask_at": now - 60}, True, now)
    assert not pending({"unclear_ask_at": now - 60}, False, now)      # we never replied
    assert not pending({"unclear_ask_at": now - 7 * 3600}, True, now)  # outside 6h window
    assert not pending({}, True, now) and not pending({"unclear_ask_at": "x"}, True, now)
    assert sa._out_of_scope_reason({"kind": "unclear"}, "Popl", True, "dm", True) == sa._UNCLEAR_AGAIN
    assert sa._out_of_scope_reason({"kind": "unclear"}, "Popl", True, "dm", False) == ""


# --- ISS-768: grandfather chair → Lounge Chairs (with the category page);
#     a product Durian doesn't make (diwan) → say so + offer the nearest range

def test_customer_chair_words_search_as_lounge_chairs():
    import website_search as ws
    for asked in ("grandfather chair", "Grand father chair", "grand-father armchair",
                  "wing chair", "accent chairs", "arm chair", "armchair", "easy chair",
                  "living room chair", "leather grandfather chair"):
        assert "lounge chair" in ws.customer_query(asked), asked
    assert ws.customer_query("settee") == "sofa"
    for kept in ("wingback chair", "wing back chair", "office arm chair",
                 "dining arm chair", "study chair", "lounge chair", "recliner chair"):
        assert ws.customer_query(kept) == kept, kept


def test_category_page_from_the_feed_slug():
    import website_search as ws
    assert ws.category_page("lounge-chairs") == "https://www.durian.in/buy-furniture/lounge-chairs"
    assert ws.category_page(["sofa-cum-bed"]) == "https://www.durian.in/buy-furniture/sofa-cum-bed"
    assert ws.category_page("tvunit22").endswith("/tvunit22")
    for bad in ("", None, "../x", "lounge chairs", "a/b"):
        assert ws.category_page(bad) == "", bad
    assert "categorySlug" in ws._FIELDS.split(",")
    body = {"response": {"products": [
        {"_root_": "1", "title": "Nayla", "category": ["Lounge Chairs"],
         "categorySlug": "lounge-chairs", "sellingPrice": 24990, "availability": "true",
         "vertical": "Furniture", "productURL": "https://www.durian.in/product/nayla"}]}}
    assert ws.normalize(body, 4)[0]["category_url"] == \
        "https://www.durian.in/buy-furniture/lounge-chairs"


def test_storefront_search_sends_grandfather_chair_as_lounge_chair(monkeypatch):
    import asyncio
    import website_search as ws
    asked = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": {"products": []}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            asked.append(params["q"])
            return _Resp()

    monkeypatch.setattr(ws.httpx, "AsyncClient", _Client)
    asyncio.run(ws.search("grandfather chair", rows=6))
    assert asked == ["lounge chair"]


_LOUNGE = [{"title": "Beverly", "category": "Lounge Chairs", "selling_price": 31990,
            "url": "https://www.durian.in/product/beverly",
            "category_url": "https://www.durian.in/buy-furniture/lounge-chairs"},
           {"title": "Nayla", "category": "Lounge Chairs", "selling_price": 24990,
            "url": "https://www.durian.in/product/nayla",
            "category_url": "https://www.durian.in/buy-furniture/lounge-chairs"}]
_SOFA_BEDS = [{"title": "Griffon", "category": "Sofa Cum Beds", "selling_price": 45990,
               "url": "https://www.durian.in/product/griffon",
               "category_url": "https://www.durian.in/buy-furniture/sofa-cum-bed"}]


def _fake_storefront(monkeypatch, by_query):
    import website_search as ws
    calls = []

    async def fake(query, rows=4, sort="", min_price=None, max_price=None):
        calls.append(query)
        return list(by_query.get(ws.customer_query(query), []))
    monkeypatch.setattr(ws, "search", fake)
    return calls


def test_search_products_offers_lounge_chairs_page_for_grandfather_chair(monkeypatch):
    import asyncio
    _fake_storefront(monkeypatch, {"lounge chair": _LOUNGE})
    out = asyncio.run(sa.SKILLS["search_products"]["handler"]({}, query="grandfather chair"))
    assert [p["title"] for p in out["products"]] == ["Beverly", "Nayla"]
    assert out["category_pages"] == [{"category": "Lounge Chairs",
                                      "link": "https://www.durian.in/buy-furniture/lounge-chairs"}]
    assert "lounge chairs" in out["note"] and "not 'no exact match'" in out["note"]
    assert "not_sold" not in out
    # the page link is grounded for the send check (it is in the skill result)
    reply = "Our Lounge Chairs: https://www.durian.in/buy-furniture/lounge-chairs"
    assert sa.ungrounded_facts(reply, __import__("json").dumps(out)) == []


def test_search_products_declines_diwan_and_offers_sofa_cum_beds(monkeypatch):
    import asyncio
    calls = _fake_storefront(monkeypatch, {"sofa cum bed": _SOFA_BEDS})
    handler = sa.SKILLS["search_products"]["handler"]
    out = asyncio.run(handler({}, query="diwan set"))
    assert calls == ["sofa cum bed"]
    assert out["not_sold"] == "diwan" and [p["title"] for p in out["products"]] == ["Griffon"]
    assert out["category_pages"][0]["link"].endswith("/sofa-cum-bed")
    assert "doesn't make diwans" in out["note"] and "Sofa Cum Beds" in out["note"]
    assert "never that the team can source" in out["note"] and "page link" in out["note"]
    for asked in ("divan", "Deewan", "दीवान"):
        assert asyncio.run(handler({}, query=asked))["not_sold"] == "diwan", asked
    # a public comment gets the range by name and a DM invite, no link
    out = asyncio.run(handler({"surface": "comment"}, query="diwan"))
    assert "no links" in out["note"] and "page link" not in out["note"]


def test_not_sold_hint_and_narrowed_named_product_rule():
    hint = sa._not_sold_hint(["We have 20 x20fit hall we want to replace old sofa with "
                              "grand father chair and one diwan set thank you"])
    assert "doesn't make diwans" in hint and "Sofa Cum Beds" in hint
    assert hint.startswith("\n[for you only")
    assert sa._not_sold_hint(["sofa cum bed price?"]) == ""
    assert sa._not_sold_hint([]) == ""
    desc = sa.SKILLS["search_products"]["description"]
    assert "A Durian product NAME the customer used" in desc
    assert "product TYPE Durian doesn't make" in desc and "category_pages" in desc


# --- ISS-766: a reply never goes out blind to messages sent while it was being
#     written (all channels); ready-made furniture isn't customised

def _write_mid_turn(*texts, start=8):
    def add(cw):
        cw.msgs = cw.msgs + [{"id": start + i, "message_type": 0, "content": t,
                              "created_at": 1} for i, t in enumerate(texts)]
    return add


def test_turn_reruns_when_the_customer_wrote_meanwhile(monkeypatch):
    for channel, surface in (("website", ""), ("whatsapp", ""), ("instagram", ""),
                             ("facebook", ""), ("instagram", "comment")):
        res, cw = _scripted_turn(
            monkeypatch, [_send_call("Please share your contact number and city.")],
            surface=surface, channel=channel, latest="Ravi Kumar",
            during=_write_mid_turn("98765 43210", "Pune 411001"))
        assert res == {"rerun": True, "latest_message": "Pune 411001",
                       "latest_msg_id": 9}, (channel, surface)
        assert cw.public == [], (channel, surface)        # the stale draft never went out
        assert sa._last_handled_msgid.get(77) != 9


def test_second_run_replies_and_leaves_the_rest_to_a_follow_up(monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    res, cw = _scripted_turn(
        monkeypatch, [_send_call("Thanks Ravi, noted.")], surface="",
        channel="website", latest="Ravi Kumar", during=_write_mid_turn("ok"))
    assert res.get("rerun")
    # the re-run itself (rerun_ok=False) sends even if more arrived meanwhile
    sa._last_handled_msgid.pop(77, None)
    sa._seen_upto.pop(77, None)
    cw.msgs = [{"id": 7, "message_type": 0, "content": "Ravi Kumar"}]
    cw.public.clear()
    responses = [NS(output=[NS(type="function_call", name="finish", call_id="c0",
                               arguments=__import__("json").dumps(_send_call("Thanks Ravi, noted.")[1]))],
                    output_text="")]

    async def llm(**kw):
        cw.msgs = cw.msgs + [{"id": 8, "message_type": 0, "content": "one more"}]
        return responses.pop(0) if responses else NS(output=[], output_text="")
    monkeypatch.setattr(sa, "_responses_with_retry", llm)
    conv = {"id": 77, "inbox_id": 16, "labels": [], "custom_attributes": {},
            "meta": {"sender": {"id": 5, "name": "S"}}, "additional_attributes": {}}
    res = asyncio.run(sa._handle_locked(conv, 77, "website", "", "Ravi Kumar", 7,
                                        rerun_ok=False))
    assert not (isinstance(res, dict) and res.get("rerun"))
    assert sa._seen_upto[77] == 7                   # "one more" is still unread
    reply = {"id": 9, "message_type": 1, "content": "Thanks Ravi, noted.",
             "content_attributes": {"source": "ai_auto_reply"}}
    assert sa.unread_incoming(77, cw.msgs + [reply])["content"] == "one more"


def test_turn_with_a_mid_turn_post_does_not_rerun(monkeypatch):
    def photo_and_message(cw):
        cw.msgs = cw.msgs + [
            {"id": 8, "message_type": 1, "content": "", "sender": {"name": "DurianAI"}},
            {"id": 9, "message_type": 0, "content": "9876543210"}]
    res, cw = _scripted_turn(monkeypatch, [_send_call("Here are our recliners.")],
                             surface="", channel="website", latest="recliner photos",
                             during=photo_and_message)
    assert not res.get("rerun")              # re-running would send the photos twice
    assert sa._seen_upto[77] == 7            # the follow-up turn picks up "9876543210"


def test_late_message_check(monkeypatch):
    import asyncio

    class _CW:
        def __init__(self, msgs):
            self.msgs = msgs

        async def get_conversation_messages_raw(self, conv_id):
            if self.msgs is None:
                raise RuntimeError("down")
            return self.msgs
    late = sa._late_messages
    base = [{"id": 7, "message_type": 0, "content": "hi"}]
    monkeypatch.setattr(sa, "chatwoot", _CW(base))
    assert asyncio.run(late(1, 7, 7)) == {"newer": [], "posted": False, "msgs": base}
    monkeypatch.setattr(sa, "chatwoot", _CW(base + [
        {"id": 8, "message_type": 1, "content": "photo"},
        {"id": 9, "message_type": 1, "private": True, "content": "note"},
        {"id": 10, "message_type": 3, "content": "Get notified by email"},
        {"id": 11, "message_type": 0, "content": "9876543210"}]))
    out = asyncio.run(late(1, 7, 7))
    assert [m["id"] for m in out["newer"]] == [11] and out["posted"] is True
    assert asyncio.run(late(1, 0, 0)) == {"newer": [], "posted": False}   # no ids known
    monkeypatch.setattr(sa, "chatwoot", _CW(None))
    assert asyncio.run(late(1, 7, 7)) == {"newer": [], "posted": False}   # fetch failed


def test_unread_message_is_answered_unless_a_person_replied():
    sa._seen_upto[55] = 7
    msgs = [{"id": 7, "message_type": 0, "content": "Ravi"},
            {"id": 8, "message_type": 0, "content": "98765 43210"},
            {"id": 9, "message_type": 0, "content": "Pune 411001"},
            {"id": 10, "message_type": 1, "content": "Please share your number",
             "content_attributes": {"source": "ai_auto_reply"}},
            {"id": 11, "message_type": 1, "private": True, "content": "🤖 note"}]
    assert sa.unread_incoming(55, msgs)["id"] == 9
    human = msgs + [{"id": 12, "message_type": 1, "content": "Hi Ravi, calling you",
                     "sender": {"name": "Neha Singh"}}]
    assert sa.unread_incoming(55, human) is None
    sa._seen_upto[55] = 9
    assert sa.unread_incoming(55, msgs) is None              # it was read
    sa._seen_upto.pop(55)
    assert sa.unread_incoming(55, msgs) is None              # nothing recorded → old rule


def test_debounced_run_picks_up_the_unread_message(monkeypatch):
    import asyncio
    msgs = [{"id": 7, "message_type": 0, "content": "Ravi"},
            {"id": 8, "message_type": 0, "content": "Pune 411001"},
            {"id": 9, "message_type": 1, "content": "Please share your city",
             "sender": {"name": "DurianAI"}}]

    class _CW:
        async def get_conversation(self, conv_id):
            return {"id": conv_id, "meta": {"sender": {"id": 5}}}

        async def get_conversation_messages_raw(self, conv_id):
            return msgs
    monkeypatch.setattr(sa, "chatwoot", _CW())
    monkeypatch.setattr(sa, "eligible", lambda conv, channel: True)
    monkeypatch.setattr(sa.config, "SOCIAL_DEBOUNCE_SECONDS", 0.001)
    seen = []

    async def fake_handle(conv, channel, surface="", latest_message="", latest_msg_id=None):
        seen.append((latest_message, latest_msg_id))
    monkeypatch.setattr(sa, "maybe_handle", fake_handle)
    sa._seen_upto[66] = 7
    sa._debounce_gen[66] = 1
    asyncio.run(sa._debounced_run(66, "website", "", 1))
    assert seen == [("Pune 411001", 8)]
    sa._seen_upto.pop(66, None)


def test_maybe_handle_reruns_with_the_newest_message(monkeypatch):
    import asyncio
    calls = []

    async def fake_locked(conv, conv_id, channel, surface, latest_message, latest_msg_id,
                          rerun_ok=True):
        calls.append((latest_message, latest_msg_id, rerun_ok))
        if len(calls) == 1:
            return {"rerun": True, "latest_message": "Pune 411001", "latest_msg_id": 9}
        return {"handled": "agent_sent"}

    class _CW:
        async def get_conversation(self, conv_id):
            return {"id": conv_id, "fresh": True}
    monkeypatch.setattr(sa, "_handle_locked", fake_locked)
    monkeypatch.setattr(sa, "chatwoot", _CW())
    monkeypatch.setattr(sa, "eligible", lambda conv, channel: True)
    res = asyncio.run(sa.maybe_handle({"id": 88}, "whatsapp", "", "Ravi", 7))
    assert res == {"handled": "agent_sent"}
    # still allowed to re-run again if they keep writing (ISS-883)
    assert calls == [("Ravi", 7, True), ("Pune 411001", 9, True)]


def _waiting_turn(monkeypatch, msgs, seen_upto=None):
    """Run maybe_handle for chat 91 while another turn holds its lock."""
    import asyncio
    calls = []

    async def fake_locked(conv, conv_id, channel, surface, latest_message, latest_msg_id,
                          rerun_ok=True):
        calls.append((conv.get("fresh"), latest_message, latest_msg_id))
        return {"handled": "agent_sent"}

    class _CW:
        async def get_conversation(self, conv_id):
            return {"id": conv_id, "fresh": True}

        async def get_conversation_messages_raw(self, conv_id):
            return msgs
    monkeypatch.setattr(sa, "_handle_locked", fake_locked)
    monkeypatch.setattr(sa, "chatwoot", _CW())
    monkeypatch.setattr(sa, "eligible", lambda conv, channel: True)
    sa._locks.pop(91, None)
    sa._seen_upto.pop(91, None)
    if seen_upto is not None:
        sa._seen_upto[91] = seen_upto

    async def run():
        lock = sa._locks.setdefault(91, asyncio.Lock())
        await lock.acquire()                       # the turn already running
        waiting = asyncio.create_task(sa.maybe_handle({"id": 91}, "whatsapp", "", "", 3))
        await asyncio.sleep(0)
        lock.release()
        return await waiting
    res = asyncio.run(run())
    sa._locks.pop(91, None)
    sa._seen_upto.pop(91, None)
    return res, calls


def test_turn_that_waited_stops_when_the_chat_was_answered_meanwhile(monkeypatch):
    # ISS-983: a burst of photos started several turns; the first one forwarded
    # the pitch and replied, then every waiting turn did the same again.
    msgs = [{"id": 1, "message_type": 0, "content": "I am from an ad agency"},
            {"id": 3, "message_type": 0, "content": ""},
            {"id": 5, "message_type": 1, "content": "Thank you, shared with our team.",
             "sender": {"name": "DurianAI"}}]
    res, calls = _waiting_turn(monkeypatch, msgs, seen_upto=3)
    assert res == {"ignored": True, "reason": "answered_while_waiting"} and calls == []


def test_turn_that_waited_answers_what_came_after_the_last_reply(monkeypatch):
    msgs = [{"id": 1, "message_type": 0, "content": "Hi"},
            {"id": 5, "message_type": 1, "content": "Hello!", "sender": {"name": "DurianAI"}},
            {"id": 6, "message_type": 0, "content": "Sofa price?"}]
    res, calls = _waiting_turn(monkeypatch, msgs)
    assert res == {"handled": "agent_sent"}
    assert calls == [(True, "Sofa price?", 6)]     # fresh chat, newest message


def test_turn_that_did_not_wait_runs_as_before(monkeypatch):
    import asyncio
    calls = []

    async def fake_locked(conv, conv_id, channel, surface, latest_message, latest_msg_id,
                          rerun_ok=True):
        calls.append((latest_message, latest_msg_id))
        return {"handled": "agent_sent"}
    monkeypatch.setattr(sa, "_handle_locked", fake_locked)
    monkeypatch.setattr(sa, "eligible", lambda conv, channel: True)
    sa._locks.pop(92, None)
    asyncio.run(sa.maybe_handle({"id": 92}, "whatsapp", "", "Hi", 4))
    assert calls == [("Hi", 4)]
    sa._locks.pop(92, None)


def test_ready_made_rule_on_every_channel_and_account():
    from datetime import datetime
    now = datetime(2026, 12, 3)
    for channel in ("instagram", "facebook", "whatsapp", "website"):
        for vertical in ("furniture", "fhc", "doors"):
            p = sa._system_prompt(surface="", inbox="x", vertical=vertical, now=now,
                                  profile_block="P", templates="T", n_customer_msgs=1,
                                  channel=channel)
            assert sa._READY_MADE_RULE in p, (channel, vertical)
    c = sa._comment_prompt("durianfurniture_official", "furniture", now, "P", "T")
    assert sa._READY_MADE_RULE in c and "invite them to DM" in c
    rule = sa._READY_MADE_RULE
    assert "SIZE and FABRIC" in rule and "cannot be changed" in rule
    assert "only selected products come in other colours" in rule
    assert "Full Home Customisation" in rule


# --- ISS-784 (chat 17182): Durian Doors has few stores — a store ask with no
#     usable location gets the list, and "NCR" names Delhi + Gurugram

def _door(id_, city, area, pincode, lat, lon, primary="doors", verticals=("doors",)):
    return {"id": id_, "name": f"Durian Doors - {city} - {area}",
            "card_name": f"Doors - {city} - {area}", "verticals": list(verticals),
            "primary_vertical": primary, "city": city, "location": area,
            "pincode": pincode, "lat": lat, "lon": lon, "address": f"{area}, {city}",
            "phone": "+91 98765 43210", "timing": "11 AM - 8 PM", "manager": "Store Manager"}


_DOOR_STORES = [
    _door("door-kirti", "Delhi", "Kirti Nagar", "110015", 28.64, 77.13),
    _door("door-ggn", "Gurugram", "MG Road", "122002", 28.48, 77.10),
    _door("door-gor", "Mumbai", "Goregaon", "400063", 19.17, 72.85),
    _door("door-lko", "Lucknow", "Vibhuti Khand", "226010", 26.84, 81.01),
    # a furniture showroom in Delhi that also services doors — never the doors answer
    _door("furn-kirti", "Delhi", "Furniture Kirti Nagar", "110015", 28.64, 77.13,
          primary="furniture", verticals=("furniture", "doors")),
    _door("furn-jpr", "Jaipur", "Furniture Malviya Nagar", "302017", 26.85, 75.80,
          primary="furniture", verticals=("furniture",)),
]


def _doors(monkeypatch):
    sl = _wide(monkeypatch, _DOOR_STORES)
    monkeypatch.setattr(sl, "upcoming", lambda *a, **k: None)
    monkeypatch.setattr(sa.config, "STORE_LOCATOR_ENABLED", True)
    return sl, _sync(sa.SKILLS["find_showrooms"]["handler"])


def test_ncr_names_the_delhi_and_gurugram_doors_stores(monkeypatch):
    sl, find = _doors(monkeypatch)
    for asked in ("NCR", "any location in NCR", "Delhi NCR", "delhi-ncr"):
        r = find({"vertical": "doors"}, line="doors", city=asked)
        assert r["resolved"] and "options" not in r, asked
        assert "Doors - Delhi - Kirti Nagar" in r["address_message"], asked
        assert "Doors - Gurugram - MG Road" in r["address_message"], asked
        assert "Furniture Kirti Nagar" not in r["address_message"]
        assert "paste each card" in r["next"] and "Do NOT ask for their name" in r["next"]
    assert sl.knows_place("NCR")
    res = sl.resolve("doors", city="NCR")
    assert res["ambiguous"] and res["reason"] == "region"
    assert res["options"] == ["Doors - Delhi - Kirti Nagar", "Doors - Gurugram - MG Road"]


def test_doors_store_ask_without_a_location_lists_the_network(monkeypatch):
    sl, find = _doors(monkeypatch)
    r = find({"vertical": "doors"}, line="doors")
    assert r["resolved"] and len(r["network"]) == 4
    assert "Doors - Delhi - Kirti Nagar (Delhi)" in r["network"]
    assert "Do NOT ask for their pincode first" in r["note"]
    assert "No Durian Doors showroom" not in r["note"]
    # a city with no doors store: say so, and give the network too
    r = find({"vertical": "doors"}, line="doors", city="Jaipur")
    assert r["serviceable"] is False and len(r["network"]) == 4
    # a place we cannot put on the map: retry with its city, else the network
    r = find({"vertical": "doors"}, line="doors", city="Some Colony")
    assert r["unknown_place"] and len(r["network"]) == 4 and "don't ask again" in r["note"]
    # a large network (furniture here has 1 own store → small; make it large)
    monkeypatch.setattr(sl, "SMALL_NETWORK_MAX", 0)
    r = find({"vertical": "doors"}, line="doors")
    assert r == {"resolved": False, "need_location": True, "note": r["note"]}
    assert "Never say there is no store" in r["note"]


def test_one_doors_store_in_a_city_is_still_shared_directly(monkeypatch):
    sl, find = _doors(monkeypatch)
    r = find({"vertical": "doors"}, line="doors", city="Kirti Nagar")
    assert r["resolved"] and r["showroom"] == "Doors - Delhi - Kirti Nagar"
    assert "📍" in r["address_message"]


def test_indore_doors_store_is_placed_in_indore():
    import json
    from pathlib import Path
    reg = json.loads((Path(sa.__file__).parent / "data" / "store_registry.json").read_text())
    items = reg if isinstance(reg, list) else reg["stores"]
    ind = next(s for s in items if s["id"] == "indore")
    assert 22 < ind["lat"] < 23.5 and 75 < ind["lon"] < 76.5   # was a copy of Goregaon's


# --- ISS-776 (chat 17084): "PP" on a post was read as "unclear" and silenced by
#     the ISS-638 comment rule; short asks are asks, junk stays silent

def test_short_asks_are_recognised_and_junk_is_not():
    for ask in ("PP", "Pp??", "pp pls", "Prij", "price?", "Rate", "Address", "location?",
                "Mumbai", "Kitne ka hai", "DM", "details pls", "store kaha hai"):
        assert sa.is_short_ask(ask), ask
    for junk in ("5", "Hjvbk", "Uber", "D.  F d d d d. .cb.hk", "Mll5 llllpl..l", "",
                 "Chandansav77.5000k"):
        assert not sa.is_short_ask(junk), junk
    assert "\"PP\"" in sa._UNDERSTAND_PROMPT and "\"address\"" in sa._UNDERSTAND_PROMPT


def test_pp_comment_reaches_the_agent_and_junk_stays_silent(monkeypatch):
    unclear = {"language": "english", "kind": "unclear", "meaning": "No clear request."}
    for ask in ("PP", "Pp??", "Address", "Mumbai"):
        msgs = [{"message_type": 0, "content": ask}]
        res, fake, _ = _run_gate(monkeypatch, dict(unclear), msgs=msgs,
                                 surface="comment", latest=ask)
        assert res == "agent" and not fake.notes and fake.status is None, ask
    for junk in ("5", "Hjvbk"):
        msgs = [{"message_type": 0, "content": junk}]
        res, fake, _ = _run_gate(monkeypatch, dict(unclear), msgs=msgs,
                                 surface="comment", latest=junk)
        silent = res.get("handled") == "out_of_scope_silent" or \
            res.get("reason") == "low_value_comment"          # "5" never reaches the gate
        assert silent and res != "agent", junk


# --- ISS-172 came back (chat 17092, D-566421): a retailer opening a showroom
#     asked for wholesale supply → read as bulk, deal on the nearest showroom.
#     Dealerships (furniture / FHC) belong to the franchise desk (Ram Sai Doli).

_SHOWROOM_SUPPLY = ["Hello, I have a 5000 sq ft space in the main furniture market and I am "
                    "planning to start a furniture showroom. Do you deal in wholesale furniture "
                    "and supply products to retailer showrooms in Pune?", "Ravi Kumar 9876543210"]


def test_a_retailer_asking_for_supply_is_a_dealership():
    assert sa._business_lead(_lead_ctx(_SHOWROOM_SUPPLY)) == "dealer"
    assert sa._business_lead(_lead_ctx(_SHOWROOM_SUPPLY), "bulk") == "dealer"   # model said bulk
    assert sa._business_lead(_lead_ctx(["we want to stock your sofas in our shop"])) == "dealer"
    # buying in bulk for their own project stays bulk
    assert sa._business_lead(_lead_ctx(["need 200 chairs wholesale for our hotel project"])) == "bulk"
    assert sa._business_lead(_lead_ctx(["need wholesale supply of doors"])) == "bulk"
    # a buyer furnishing their own shop is not a business lead
    assert sa._business_lead(_lead_ctx(["I need a sofa for my shop"])) == ""


def _franchise_deal_attrs(fake):
    merged = {}
    for m in fake.merged:
        merged.update(m)
    return merged


def test_furniture_dealership_deal_goes_to_the_franchise_desk(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = _front_ctx(_SHOWROOM_SUPPLY, contact="Ravi Kumar")
    r = asyncio.run(reg(ctx, line="furniture", name="Ravi Kumar", name_confirmed=True,
                        phone="9876543210", city="Pune", lead="bulk"))
    assert r["deal_created"] is True and r["business_lead"] == "dealer"
    assert r["category"] == "franchise_dealership" and len(deals) == 1
    attrs = _franchise_deal_attrs(fake)
    assert attrs["phase2_category"] == "franchise_dealership"
    assert attrs.get("retail_deal_owner") is None          # never a showroom owner
    assert attrs["deal_customer_details"]["city"] == "Pune"
    assert "showroom" not in r and "store_card" not in r


def test_fhc_dealership_goes_to_the_franchise_desk_but_doors_stay_with_the_door_team(monkeypatch):
    import asyncio
    fake, deals, _ = _front_setup(monkeypatch)
    reg = sa.SKILLS["register_enquiry"]["handler"]
    ctx = dict(_front_ctx(["I want a Durian interiors franchise in Pune", "Ravi Kumar 9876543210"],
                          contact="Ravi Kumar"), vertical="fhc")
    r = asyncio.run(reg(ctx, line="fhc", name="Ravi Kumar", name_confirmed=True,
                        phone="9876543210", city="Pune"))
    assert r["category"] == "franchise_dealership" and r["deal_created"] is True
    fake, deals, _ = _front_setup(monkeypatch)
    ctx = dict(_front_ctx(_C4136, contact="Priya Sharma"), vertical="doors")
    r = asyncio.run(reg(ctx, line="doors", name="Priya", phone="9000012345",
                        city="Surat", pincode="395009"))
    assert _franchise_deal_attrs(fake)["phase2_category"] == "doors_veneer_plywood"


def test_franchise_desk_is_ram_sai_and_the_reply_names_its_email():
    import yaml
    from pathlib import Path
    rules = yaml.safe_load((Path(sa.__file__).parent / "routing_rules.yaml").read_text())
    desk = rules["crm_owner_routing_franchise"]
    assert desk["owner_email"] == "ram.sai@durian.in" and desk["owner_id"] == "3608871000604984039"
    line = sa._franchise_line("ram.sai@durian.in")
    assert "franchise team" in line and "ram.sai@durian.in" in line
    assert "ram.sai@durian.in" in sa._franchise_line("ram.sai@durian.in", "hinglish")
    assert "ram.sai@durian.in" in sa._franchise_line("ram.sai@durian.in", "hindi")


def test_dealership_handover_line_names_the_franchise_email(monkeypatch):
    monkeypatch.setattr(sa, "_franchise_desk", lambda: {"owner_email": "franchise.desk@example.com"})
    res, cw = _scripted_turn(
        monkeypatch, [("escalate_to_human", {"category": "dealer", "reason": "franchise"})],
        surface="", latest="I want a Durian furniture franchise",
        conv_extra={"custom_attributes": {"crm_deal_id": "D1", "enquiry_line": "furniture"}})
    assert any("franchise.desk@example.com" in m["content"] and "franchise team" in m["content"]
               for m in cw.public), cw.public
    # a door dealership keeps the door team's generic line
    res, cw = _scripted_turn(
        monkeypatch, [("escalate_to_human", {"category": "dealer", "reason": "door dealer"})],
        surface="", latest="I want a door dealership", inbox_name="duriandoor",
        conv_extra={"custom_attributes": {"crm_deal_id": "D1", "enquiry_line": "doors"}})
    assert not any("franchise.desk@example.com" in m["content"] for m in cw.public)


# --- ISS-816: the WOFX franchise expo invite's "I'll Visit the Expo" button gets
#     Durian's own reply — no AI answer, and no automatic deal for that chat.

def test_expo_button_is_matched_by_its_label():
    import campaign_buttons as cb
    for tap in ("I'll Visit the Expo", "I’ll visit the expo", "  i'll  visit the expo. "):
        spec = cb.match(tap)
        assert spec and spec["reply"].startswith("Great! We look forward to meeting you at WOFX."), tap
        assert spec["reply"].endswith("See you there!") and spec["label"] == "franchise-expo-visit"
    for other in ("I'll visit the store", "expo", "", None, "Connect with Durian"):
        assert cb.match(other) is None, other


def test_extra_buttons_come_from_the_environment(monkeypatch):
    import campaign_buttons as cb
    monkeypatch.setenv("CAMPAIGN_BUTTON_REPLIES",
                       '{"Not exploring this anymore": {"reply": "Thank you for letting us know."}}')
    assert cb.match("Not exploring this anymore")["reply"] == "Thank you for letting us know."
    assert cb.match("I'll Visit the Expo")                         # defaults kept
    monkeypatch.setenv("CAMPAIGN_BUTTON_REPLIES", "not json")
    assert cb.match("I'll Visit the Expo") and cb.match("Not exploring this anymore") is None


def test_answered_button_blocks_automatic_deals_for_a_while():
    from datetime import date
    import campaign_buttons as cb
    until = cb.no_deal_until({"no_deal_days": 30}, date(2026, 12, 7))
    assert until == "2027-01-06"
    assert cb.deals_blocked({"no_new_deal_until": until}, date(2026, 12, 20))
    assert not cb.deals_blocked({"no_new_deal_until": until}, date(2027, 1, 7))
    assert not cb.deals_blocked({}, date(2026, 12, 20))


def test_agent_never_opens_a_deal_for_a_campaign_button_chat(monkeypatch):
    import asyncio
    called = []

    async def creator(*a, **k):
        called.append(1)
        return {"deal_id": "D1", "created": True}
    monkeypatch.setattr(sa, "_deal_creator", creator)
    ctx = {"conv_id": 5, "conv": {"custom_attributes": {"no_new_deal_until": "2999-01-01"}}}
    assert asyncio.run(sa._create_deal_or_defer(ctx, "fhc")) is False and called == []


def test_expo_button_tap_gets_the_fixed_reply_not_the_agent(monkeypatch):
    import asyncio
    import main

    class _CW:
        def __init__(self):
            self.sent, self.attrs, self.labels, self.notes = [], [], [], []

        async def send_outgoing_message(self, conv_id, content, **kw):
            self.sent.append(content)
            return {"id": 1}

        async def merge_custom_attributes(self, conv_id, attrs):
            self.attrs.append(attrs)

        async def add_label(self, conv_id, label):
            self.labels.append(label)

        async def post_private_note(self, conv_id, content):
            self.notes.append(content)

    fake = _CW()
    monkeypatch.setattr(main, "chatwoot", fake)

    async def no(*a, **k):
        return None

    async def agent(*a, **k):
        raise AssertionError("the AI must not answer a configured button")
    monkeypatch.setattr(main, "_maybe_tag_whatsapp_campaign", no)
    monkeypatch.setattr(main, "_maybe_post_ad_note", no)
    monkeypatch.setattr(main, "_social_channel_for", lambda *a: "whatsapp")
    monkeypatch.setattr(main, "_is_info_routing_inbox", lambda inbox: False)
    monkeypatch.setattr(main, "_is_silent_inbox", lambda inbox: False)
    monkeypatch.setattr(main.social_agent, "maybe_handle_debounced", agent)
    data = {"event": "message_created", "message_type": "incoming", "id": 9,
            "content": "I'll Visit the Expo", "sender": {"type": "contact"},
            "inbox": {"id": 29, "channel_type": "Channel::Whatsapp"},
            "conversation": {"id": 8425, "inbox_id": 29, "custom_attributes": {}}}
    out = asyncio.run(main.handle_message_created(data))
    assert out == {"handled": "campaign_button_reply", "button": "I'll Visit the Expo"}
    assert fake.sent[0].startswith("Great! We look forward to meeting you at WOFX.")
    assert fake.labels == ["franchise-expo-visit"] and fake.attrs[0]["no_new_deal_until"]


# --- ISS-974 (chat 24122): a "Nice" comment on a post got no reply — "nice" was
#     on the silent low-value list. Praise gets its thank-you; bare filler doesn't.

def test_praise_comment_is_not_low_value():
    import main
    for praise in ("Nice", "nice", "Very nice", "Beautiful", "Superb 👍", "Wow"):
        assert not sa.is_low_value_comment(praise), praise
        assert not main._is_low_value_comment(praise), praise
        assert sa.is_praise_comment(praise), praise
    for filler in ("ok", "Okay", "gm", "🙏", "👍"):
        assert sa.is_low_value_comment(filler), filler


def test_praise_comment_read_as_unclear_still_reaches_the_agent(monkeypatch):
    unclear = {"language": "english", "kind": "unclear", "meaning": "Nice."}
    for praise in ("Nice", "Beautiful"):
        msgs = [{"message_type": 0, "content": praise}]
        res, fake, _ = _run_gate(monkeypatch, dict(unclear), msgs=msgs,
                                 surface="comment", latest=praise)
        assert res == "agent" and not fake.notes and fake.status is None, praise
