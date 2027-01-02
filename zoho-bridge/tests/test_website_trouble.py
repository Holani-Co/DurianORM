# ISS-1116 (conv 28296): "why doesn't your website work" / "I am unable to see
# furniture options" raised a Zoho complaint ticket for a visitor with no contact
# details. Trouble using the website is an enquiry: say sorry, help, ask for their
# details — and label the chat `website-issue`.
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "agent"))

import social_agent as sa  # noqa: E402
import test_units as units  # noqa: E402

COMPLAINT = ("escalate_to_human", {"category": "complaint", "reason": "website issue",
                                   "details": "unable to see furniture options on website"})
REPLY = ("finish", {"action": "send", "confidence": 92, "profile_updates": [],
                    "reply": "Sorry for the trouble. We can help you right here. What furniture "
                             "are you looking for? Please share your name, contact number and city."})


@pytest.fixture
def hooks(monkeypatch):
    calls = {"ticket": 0, "email": 0, "labels_made": []}

    async def ticket(*a, **k):
        calls["ticket"] += 1
        return {"number": "1001", "ticket": {"id": "1"}}

    async def email(*a, **k):
        calls["email"] += 1
        return {"forwarded": True, "recipient": "support@example.com"}

    async def ensure(self, title, color="", show_on_sidebar=True):
        calls["labels_made"].append(title)
    monkeypatch.setattr(sa, "complaint_ticket_hook", ticket)
    monkeypatch.setattr(sa, "complaint_files_hook", None)
    monkeypatch.setattr(sa.partnership_forward, "run", email)
    monkeypatch.setattr(units._TurnChatwoot, "ensure_label", ensure, raising=False)
    return calls


def _turn(monkeypatch, latest, kind, calls=(COMPLAINT, REPLY), **kw):
    understood = {"kind": kind, "language": "english", "meaning": latest} if kind else None
    kw.setdefault("surface", "")
    return units._scripted_turn(monkeypatch, list(calls), latest=latest,
                                understood=understood, **kw)


def _prompt(cw):
    return str(cw.llm_calls[0])


@pytest.mark.parametrize("latest", ["why doesn't your website work",
                                    "I am unable to see furniture options"])
@pytest.mark.parametrize("channel", ["website", "whatsapp", "instagram"])
def test_website_trouble_is_an_enquiry(monkeypatch, hooks, latest, channel):
    _, cw = _turn(monkeypatch, latest, "website_issue", channel=channel)
    assert hooks["ticket"] == hooks["email"] == 0
    assert "complaint" not in cw.labels and "agent-needed" not in cw.labels
    assert cw.labels == ["website-issue"] and hooks["labels_made"] == ["website-issue"]
    assert "after_sales" not in cw.attrs and cw.attrs["website_issue_at"]
    assert [m["content"] for m in cw.public] == [REPLY[1]["reply"]]
    assert "trouble using our website is an ENQUIRY" in _prompt(cw)
    assert "not a sale: no product" not in _prompt(cw)


def test_clear_website_message_read_as_a_complaint_is_still_an_enquiry(monkeypatch, hooks):
    _, cw = _turn(monkeypatch, "Your website is not loading", "order_or_complaint")
    assert hooks["ticket"] == 0 and cw.labels == ["website-issue"]


def test_answer_to_our_question_is_still_not_a_complaint(monkeypatch, hooks):
    began = {"custom_attributes": {"website_issue_at": 1}}
    _, cw = _turn(monkeypatch, "Ravi Kumar, Pune", "durian_enquiry", conv_extra=began)
    assert hooks["ticket"] == hooks["email"] == 0 and len(cw.public) == 1


def test_real_complaint_later_in_the_chat_goes_through(monkeypatch, hooks):
    began = {"custom_attributes": {"website_issue_at": 1}}
    _turn(monkeypatch, "My sofa leg broke, order 4821, 9876543210", "order_or_complaint",
          calls=[COMPLAINT], conv_extra=began)
    assert hooks["ticket"] == 1


@pytest.mark.parametrize("latest", [
    "Money got deducted but your website showed an error, 9876543210",
    "website problem, it made a duplicate order, 9876543210"])
def test_payment_or_order_problem_stays_a_complaint(monkeypatch, hooks, latest):
    _, cw = _turn(monkeypatch, latest, "website_issue", calls=[COMPLAINT])
    assert hooks["ticket"] == 1
    assert "website-issue" not in cw.labels


def test_open_complaint_is_not_turned_into_an_enquiry(monkeypatch, hooks):
    open_one = {"custom_attributes": {"after_sales": {"category": "complaint"}}}
    _, cw = _turn(monkeypatch, "your website is also not working", "website_issue",
                  calls=[REPLY], conv_extra=open_one)
    assert "website-issue" not in cw.labels


def test_comment_gets_a_dm_invite(monkeypatch, hooks):
    dm = ("finish", {"action": "send", "confidence": 95, "profile_updates": [],
                     "reply": "Sorry for the trouble. Please DM us and our team will help you."})
    _, cw = _turn(monkeypatch, "your website is not working", "website_issue",
                  calls=[COMPLAINT, dm], surface="comment")
    assert hooks["ticket"] == hooks["email"] == 0 and "website-issue" in cw.labels
    assert [m["content"] for m in cw.public] == [dm[1]["reply"]]


@pytest.mark.parametrize("text", [
    "why doesn't your website work", "Your website is not loading", "site nahi khul rahi",
    "Your website navigation is not working properly", "unable to see sofas on the website",
    "the website is down", "can't open the link", "I can't place my order, the site shows an error"])
def test_spotted_without_the_understand_step(text):
    assert sa.is_website_trouble(text), text


@pytest.mark.parametrize("text", [
    "my recliner is not working", "I saw this sofa on your website", "share the website link",
    "payment failed on the website", "website not showing my order status",
    "I ordered online and it is not delivered", "Is the Dune table available online?",
    "The sofa on your website is not available in Pune?"])
def test_not_website_trouble(text):
    assert not sa.is_website_trouble(text), text
