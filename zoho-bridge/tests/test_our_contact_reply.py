# ISS-1085 (conv 27888): the laminate contact answered "Acknowledged" to an email
# the team had written, and got a customer acknowledgment and their own email
# forwarded back. A reply from our own contact stays with the team.
import asyncio

import pytest

import main

RULES = {"categories": {
    "product_enquiry": {"forward_to": "orders@example.com",
                        "subcategories": {"laminate": {
                            "forward_to": "partner@example.org, laminates@example.com",
                            "cc": ["lead@example.com"]}}},
    "general": {"description": "write to someone@example.net"}},
    "stores": [{"owner_email": "Store@Example.com"}]}
TEAM_FIRST = [{"id": 1, "message_type": 1, "content": "Please connect with the customer"},
              {"id": 2, "message_type": 0, "content": "Acknowledged"}]
THEIRS_FIRST = [{"id": 1, "message_type": 0, "content": "Need laminates"}]


def _event(frm, contact=None, channel="Channel::Email"):
    return {"id": 2, "message_type": "incoming", "content": "Acknowledged",
            "content_attributes": {"email": {"from": [frm]}} if frm else {},
            "inbox": {"id": 9, "name": "Hello", "channel_type": channel},
            "conversation": {"id": 7, "custom_attributes": {},
                             "meta": {"sender": {"email": contact or frm}}}}


@pytest.fixture
def thread(monkeypatch):
    box = {"messages": TEAM_FIRST}

    async def messages(_conv_id):
        return box["messages"]
    monkeypatch.setattr(main.chatwoot, "get_conversation_messages", messages)
    monkeypatch.setattr(main.classifier, "_effective_rules", lambda: RULES)
    monkeypatch.setattr(main.config, "INTERNAL_EMAIL_DOMAINS", ("durian.example",))
    return box


def _ours(event):
    contact = event["conversation"]["meta"]["sender"]["email"]
    return asyncio.run(main._is_our_contact_replying(7, event, contact))


def test_our_contacts_are_the_recipient_fields_only():
    assert main._our_contacts(RULES) == {
        "orders@example.com", "partner@example.org", "laminates@example.com",
        "lead@example.com", "store@example.com"}


@pytest.mark.parametrize("frm", ["partner@example.org", "Partner@Example.org",
                                 "store@example.com", "asha@durian.example"])
def test_our_contact_answering_the_team(thread, frm):
    assert _ours(_event(frm))


def test_contact_email_is_used_when_the_mail_has_no_from(thread):
    assert _ours(_event("", contact="partner@example.org"))


def test_customer_answering_the_team_is_still_an_enquiry(thread):
    assert not _ours(_event("ravi@example.net"))


def test_customer_on_a_thread_with_our_contact_is_still_an_enquiry(thread):
    assert not _ours(_event("ravi@example.net", contact="partner@example.org"))


def test_our_contact_writing_first_is_handled_as_before(thread):
    thread["messages"] = THEIRS_FIRST
    assert not _ours(_event("partner@example.org"))
    thread["messages"] = []          # the thread could not be read
    assert not _ours(_event("partner@example.org"))


def test_nothing_is_sent_for_our_contacts_reply(thread, monkeypatch):
    async def never(*a, **k):
        raise AssertionError("the pipeline must not run")
    for name in ("send_outgoing_message", "add_label", "merge_custom_attributes"):
        monkeypatch.setattr(main.chatwoot, name, never)
    monkeypatch.setattr(main.classifier, "classify_email_type", never)
    monkeypatch.setattr(main, "_schedule_document_extraction", lambda d: None)
    assert asyncio.run(main.handle_message_created(_event("partner@example.org"))) == \
        {"ignored": True, "reason": "our_contact_replied"}
