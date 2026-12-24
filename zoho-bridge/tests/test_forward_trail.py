# Team forwards carry the COMPLETE email trail (client issue: a manual forward
# only sent part of the conversation). No network — Chatwoot is faked.
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chatwoot  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402

CUSTOMER = "Riya Sharma"
EMAIL = "riya@example.com"
T0 = 1790316000  # 25 Sep 2026


def _msg(mid, mtype, content, offset=0, private=False, attrs=None, attachments=None):
    return {"id": mid, "message_type": mtype, "content": content, "private": private,
            "created_at": T0 + offset, "content_attributes": attrs or {},
            "attachments": attachments or []}


def _thread():
    first_email = {"email": {"text_content": {
        "full": "My sofa arrived broken.\n\nOn Mon, store wrote:\n> Your order ships today.",
        "quoted": "My sofa arrived broken."}}}
    later_email = {"email": {"text_content": {
        "full": "Order is 1234.\n\n> earlier stuff quoted again",
        "quoted": "Order is 1234."}}}
    return [
        _msg(1, 0, "My sofa arrived broken.\n\nOn Mon, store wrote:\n> Your order ships today.",
             attrs=first_email,
             attachments=[{"data_url": "https://orm.example/blob/photo.jpg"}]),
        _msg(2, 2, "Assigned to DurianAI", 5),                           # activity row
        _msg(3, 1, "internal routing note", 6, private=True),            # private note
        _msg(4, 1, "Sorry! Could you share your order number?", 60,
             attrs={"to_emails": [EMAIL]}),                              # our reply to customer
        _msg(5, 0, "Order is 1234.\n\n> earlier stuff quoted again", 120,
             attrs=json.dumps(later_email)),                             # double-encoded attrs
        _msg(6, 1, "Forwarding the message below…", 180,
             attrs={"to_emails": ["complaints@durian.in"]}),             # earlier team forward
    ]


def test_trail_has_every_email_and_reply_once():
    t = main._email_thread(_thread(), CUSTOMER, EMAIL)
    # first customer email in FULL (its quoted history kept) + attachment link
    assert "My sofa arrived broken." in t and "> Your order ships today." in t
    assert "https://orm.example/blob/photo.jpg" in t
    # our reply to the customer, and the customer's later email (new text only)
    assert "Could you share your order number?" in t
    assert "Order is 1234." in t and "earlier stuff quoted again" not in t
    # noise and our own team forward excluded
    assert "Assigned to DurianAI" not in t and "internal routing note" not in t
    assert "Forwarding the message below" not in t
    # oldest first, labelled with who / when (India time)
    assert t.index("My sofa") < t.index("order number") < t.index("Order is 1234")
    assert f"{CUSTOMER} — 25 Sep 2026" in t and "Team Durian — 25 Sep 2026" in t


def test_html_only_first_email_keeps_quoted_history():
    html_email = {"email": {"html_content": {
        "full": "<div>Please help</div><blockquote>Original order mail<br>Order #99</blockquote>",
        "quoted": "Please help"}}}
    t = main._email_thread([_msg(1, 0, "Please help\n>", attrs=html_email)], CUSTOMER, EMAIL)
    assert "Please help" in t and "Original order mail" in t and "Order #99" in t
    assert "<" not in t.split(":\n", 1)[1]            # tags stripped


def _photo(name, n):
    return (f'<img src="https://orm.example/rails/active_storage/blobs/redirect/k{n}/{name}" '
            f'alt="{name}" width="560">')


def test_photo_pasted_into_the_email_is_in_the_trail():
    # ISS-979: a photo pasted into the email body is not an attachment — the
    # forward showed only "[image: image.png]".
    first = {"email": {"text_content": {"full": "Door not delivered."},
                       "html_content": {"full": "<div>Door not delivered.</div>"}}}
    later = {"email": {
        "text_content": {"full": "Payment proof below.\n[image: image.png]\n\n> [image: old.png]",
                         "quoted": "Payment proof below.\n[image: image.png]"},
        "html_content": {"full": "<div>Payment proof below.</div>" + _photo("image.png", 1)
                                 + "<blockquote>" + _photo("old.png", 2) + "</blockquote>"}}}
    t = main._email_thread([_msg(1, 0, "Door not delivered.", attrs=first),
                            _msg(2, 0, "Payment proof below.", 60, attrs=later)], CUSTOMER, EMAIL)
    link = "https://orm.example/rails/active_storage/blobs/redirect/k1/image.png"
    assert f"![image.png](<{link}>)\n{link}" in t
    assert "[image: image.png]" not in t
    assert "old.png" not in t            # the quoted history's photo is not repeated


def test_html_only_email_keeps_its_photo_in_place_and_its_links():
    # HTML-only mail (ISS-982: a consumer-helpline grievance whose only way to
    # respond is a "Click here" link).
    page = "https://portal.example/remark.php?g=1&amp;k=2"
    first = {"email": {"html_content": {"full": (
        "<p>See the damage.</p>" + _photo("chair.jpg", 3) + "<p>After the photo.</p>"
        f'<p><a href="{page}" target="_blank"><b>Click here</b> to take action</a></p>'
        '<p><a href="https://durian.example/">https://durian.example</a> '
        '<a href="mailto:care@example.com">care@example.com</a></p>'
        '<img src="https://tracker.example/open.gif">')}}}
    t = main._email_thread([_msg(1, 0, "See the damage.", attrs=first)], CUSTOMER, EMAIL)
    link = "https://orm.example/rails/active_storage/blobs/redirect/k3/chair.jpg"
    assert t.index("See the damage.") < t.index(f"![chair.jpg](<{link}>)") < t.index("After the photo.")
    assert "[Click here to take action](https://portal.example/remark.php?g=1&k=2)" in t
    assert "https://durian.example " in t and "(https://durian.example" not in t
    assert "care@example.com" in t and "mailto:" not in t
    assert "<img" not in t and "tracker.example" not in t


def test_plain_text_email_with_a_stored_photo_tag():
    # Plain-text mail: Chatwoot writes the stored photo's tag into the text itself.
    first = {"email": {"text_content": {"full": "Bill attached here:\n" + _photo("bill.png", 4)}}}
    t = main._email_thread([_msg(1, 0, "Bill attached here:", attrs=first)], CUSTOMER, EMAIL)
    link = "https://orm.example/rails/active_storage/blobs/redirect/k4/bill.png"
    assert f"![bill.png](<{link}>)\n{link}" in t and "<img" not in t


def test_trail_is_capped_with_a_note():
    msgs = [_msg(i, 0, "x" * 5000, i) for i in range(20)]
    t = main._email_thread(msgs, CUSTOMER, EMAIL, max_chars=10000)
    assert len(t) < 10100 and t.endswith("see the full conversation in ORM]")


def test_message_fetch_walks_all_pages_and_drops_noise(monkeypatch):
    rows = [_msg(i, [0, 1, 2][i % 3], f"m{i}", i, private=(i == 4)) for i in range(45)]

    async def raw(conv_id, max_pages=10):
        return rows
    monkeypatch.setattr(chatwoot, "get_conversation_messages_raw", raw)
    got = asyncio.run(chatwoot.get_conversation_messages(1))
    assert got[0]["id"] == 0                               # the ORIGINAL email is kept
    assert all(m["message_type"] in (0, 1) and not m["private"] for m in got)
    assert len(got) == 45 - 15 - 1                         # 15 activity rows, 1 private


class _FakeChatwoot:
    """Records outgoing emails; every other Chatwoot call is a harmless no-op."""

    def __init__(self, messages):
        self.messages, self.sent = messages, []

    async def get_conversation_messages(self, conv_id):
        return self.messages

    async def get_conversation(self, conv_id):
        return {"id": conv_id, "custom_attributes": {}, "meta": {"sender": {"email": EMAIL}}}

    async def send_outgoing_message(self, conv_id, content, **kwargs):
        self.sent.append({"content": content, **kwargs})
        return {"id": 99}

    def __getattr__(self, name):
        async def noop(*a, **k):
            return {}
        return noop


def _run_forward(monkeypatch, category):
    fake = _FakeChatwoot(_thread())
    monkeypatch.setattr(main, "chatwoot", fake)
    monkeypatch.setattr(config, "PHASE_2_DRY_RUN", False, raising=False)
    monkeypatch.setattr(main, "_LOCAL_FORWARD_OVERRIDE", "", raising=False)
    rule = {"action": "forward", "forward_to": "team@durian.in", "acknowledge_customer": False,
            "display_name": category}
    asyncio.run(main._phase2_execute_actions(
        1, {"category": category, "action": "forward"}, rule, CUSTOMER, EMAIL,
        "My sofa arrived broken.", "Broken sofa", email_category="legitimate",
        manual=True, complaint_gate_done=True))
    return [m for m in fake.sent if m.get("to_emails") == "team@durian.in"]


def test_manual_forward_sends_the_whole_trail(monkeypatch):
    sent = _run_forward(monkeypatch, "marketing_advertising")
    assert len(sent) == 1
    body = sent[0]["content"]
    assert "My sofa arrived broken." in body and "Order is 1234." in body
    assert "Could you share your order number?" in body


def test_complaint_forward_also_sends_the_whole_trail(monkeypatch):
    sent = _run_forward(monkeypatch, "complaint")
    assert len(sent) == 1 and "Order is 1234." in sent[0]["content"]


# ── ISS-988: the forward looks like the email the customer sent ──────────────

GRIEVANCE = """<html><head><title>Grievance</title><style>p{color:red}</style></head>
<body bgcolor="#eee"><script>alert(1)</script>
<table border="1" cellpadding="7"><tr><th>Name</th><td onclick="x()">Ravi Kumar<td>Pune</tr></table>
<a href="
https://portal.example/remark.php?g=1&amp;k=2"><img src="
https://portal.example/click.gif" width="250" alt="Click here"></a>
<img src="cid:none"><a href="javascript:alert(1)">bad</a> Fish &amp; chips"""


def _html_msg(mid, markup, text, offset=0, quoted=None):
    return _msg(mid, 0, text, offset, attrs={"email": {
        "html_content": {"full": markup}, "text_content": {"full": text, "quoted": quoted or text}}})


def _fwd(messages):
    trail = main._email_thread(messages, CUSTOMER, EMAIL)
    body = f"Please review.\n\nFrom: {CUSTOMER} <{EMAIL}>\n\n{'-' * 40}\n\n{trail}\n\n{'-' * 40}\nRegards,\nTeam Durian"
    return body, main._forward_html(body, trail, messages, CUSTOMER, EMAIL)


def test_forward_keeps_the_original_table_button_and_links():
    reply = _msg(2, 1, "Dear Riya,\nNoted. See https://durian.example/a_b.", 60)
    body, out = _fwd([_html_msg(1, GRIEVANCE, "Name Ravi Kumar"), reply])
    assert '<table border="1" cellpadding="7">' in out and "<th>Name</th>" in out
    assert '<a href="https://portal.example/remark.php?g=1&amp;k=2">' in out
    assert '<img src="https://portal.example/click.gif" width="250" alt="Click here">' in out
    for gone in ("<script", "alert(", "onclick", "<style", "<title", "cid:", "javascript:", "<html", "<body"):
        assert gone not in out, gone
    assert "Fish &amp; chips" in out
    assert out.count("<div") == out.count("</div>") and out.count("<td") == out.count("</td>")
    # the words around it: intro, a clickable sender, our reply, the sign-off
    assert out.index("Please review.") < out.index("<table") < out.index("Dear Riya,<br>")
    assert f'<a href="mailto:{EMAIL}">{EMAIL}</a>' in out and "Team Durian" in out
    assert '<a href="https://durian.example/a_b">https://durian.example/a_b</a>.' in out
    assert "-----" not in out and "&lt;" in out
    assert "https://portal.example" not in body.split("Regards")[-1]    # text version unchanged


def test_forward_later_email_shows_only_what_is_new():
    old = "<p>" + "older words here " * 40 + "</p>"
    gmail = f'<div>My <b>new</b> note</div><div class="gmail_quote">On Mon wrote:{old}</div>'
    outlook = f'<p>My <b>new</b> note</p><div id="divRplyFwdMsg">From: x</div>{old}'
    unmarked = f"<p>My <b>new</b> note</p>{old}"
    for markup, is_html in ((gmail, True), (outlook, True), (unmarked, False)):
        _, out = _fwd([_html_msg(1, GRIEVANCE, "Name"), _html_msg(2, markup, "x", 60, "My new note")])
        assert "older words" not in out
        assert ("My <b>new</b> note" in out) is is_html and "note" in out


def test_forward_without_html_or_with_a_problem_stays_text(monkeypatch):
    assert _fwd([_msg(1, 0, "Plain text only")])[1] == ""
    assert _fwd([_html_msg(1, "<p>" + "x " * 300_000 + "</p>", "x")])[1] == ""      # too big
    monkeypatch.setattr(main.email_html, "fragment", lambda *a, **k: 1 / 0)
    assert _fwd([_html_msg(1, GRIEVANCE, "Name")])[1] == ""


def test_html_text_keeps_photos_links_and_escapes():
    t = main.email_html.text("a < b\n![p.png](<https://orm.example/p.png>)\nhttps://orm.example/p.png\n"
                             "[Open it](https://x.example/1) or ask ravi@example.com.")
    assert "a &lt; b<br>" in t and '<img src="https://orm.example/p.png"' in t
    assert t.count("https://orm.example/p.png") == 1
    assert '<a href="https://x.example/1">Open it</a>' in t
    assert '<a href="mailto:ravi@example.com">ravi@example.com</a>.' in t
