# WhatsApp chats the customer started are labelled customer-message, so the team
# can tell them from the chats our automations opened (auto-* labels).
import asyncio

import pytest

import main

HI = {"id": 1, "message_type": 0, "content": "Hi, I need a sofa"}
TEMPLATE = {"id": 1, "message_type": 1, "content": "Your enquiry has been registered."}


@pytest.fixture
def chat(monkeypatch):
    state = {"messages": [], "labels": [], "reads": 0, "fail": False}

    async def messages(conv_id):
        state["reads"] += 1
        return state["messages"]

    async def ensure(title, color="", show_on_sidebar=True):
        pass

    async def add(conv_id, label):
        if state["fail"]:
            raise RuntimeError("down")
        state["labels"].append((conv_id, label))
    monkeypatch.setattr(main.chatwoot, "get_conversation_messages", messages)
    monkeypatch.setattr(main.chatwoot, "ensure_label", ensure)
    monkeypatch.setattr(main.chatwoot, "add_label", add)
    monkeypatch.setattr(main, "_CUSTOMER_START_CHECKED", set())
    return state


def test_chat_started_by_the_customer_is_labelled_once(chat):
    chat["messages"] = [HI]

    async def burst():
        await asyncio.gather(*[main._maybe_label_customer_message(7) for _ in range(4)])
    asyncio.run(burst())
    assert chat["labels"] == [(7, "customer-message")] and chat["reads"] == 1


def test_reply_to_our_automation_is_not_a_customer_message(chat):
    chat["messages"] = [TEMPLATE, {**HI, "id": 2}]
    asyncio.run(main._maybe_label_customer_message(8))
    assert chat["labels"] == []


def test_a_failure_never_raises_and_is_tried_again(chat):
    asyncio.run(main._maybe_label_customer_message(9))          # history unreadable
    chat["messages"], chat["fail"] = [HI], True
    asyncio.run(main._maybe_label_customer_message(9))
    assert chat["labels"] == []
    chat["fail"] = False
    asyncio.run(main._maybe_label_customer_message(9))
    assert chat["labels"] == [(9, "customer-message")]
