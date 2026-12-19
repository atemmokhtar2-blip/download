"""«🎁 اكسب نسختك من البوت» is a ONE-step entry — owner's instruction, Dec 19 2026.

Tapping the settings button must land on a single token request: no progress
states, no invite link, no plans card, no FAQ/rules/guide pages. These tests
drive the real handler with a fake Telegram update, so they cover what the
user actually sees and which state the capture starts in.

The referral engine stays intact underneath; the strict referral rule is one
config flag away (CLONE_REFERRAL_GATE in config/settings.py).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest


def _run(coro):
    return asyncio.run(coro)


class _Query:
    def __init__(self, data: str = ""):
        self.data = data
        self.from_user = SimpleNamespace(id=555)
        self.message = SimpleNamespace(chat_id=1, message_id=2)
        self.edits: list[dict] = []
        self.alerts: list[str] = []

    async def answer(self, text=None, show_alert=False):
        if text:
            self.alerts.append(text)

    async def edit_message_text(self, text, **kwargs):
        self.edits.append({"text": text, **kwargs})


def _update(q: _Query | None = None, chat_type: str = "private"):
    q = q if q is not None else _Query()
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        effective_chat=SimpleNamespace(id=555, type=chat_type),
        effective_message=SimpleNamespace(
            reply_text=_async_noop, chat=SimpleNamespace(type=chat_type)),
        callback_query=q,
    )


async def _async_noop(*a, **k):
    return None


def _context():
    return SimpleNamespace(user_data={})


def test_entry_asks_only_for_the_token(monkeypatch):
    import handlers.referral as H

    calls = {}

    def fake_claim(uid, **kwargs):
        calls["uid"] = uid
        calls["kwargs"] = kwargs
        return True, "awaiting_token"

    monkeypatch.setattr(H.referral, "get_instance_by_owner", lambda uid: None)
    monkeypatch.setattr(H.referral, "claim_reward", fake_claim)

    q = _Query()
    update, context = _update(q), _context()
    _run(H.referral_page(update, context, edit=True))

    assert len(q.edits) == 1
    text = q.edits[0]["text"]
    assert "ابعت توكن البوت" in text
    assert "BotFather" in text
    # the capture is armed for the very next message
    assert context.user_data["awaiting_token"] is True
    assert context.user_data["token_attempts"] == 0
    # no referral eligibility is consulted while the gate is off
    assert calls == {"uid": 555, "kwargs": {"require_eligibility": H.CLONE_REFERRAL_GATE}}
    assert H.CLONE_REFERRAL_GATE is False

    # nothing from the removed dashboard survives on the screen
    for gone in ("الإحالات", "رابط دعوتك", "الخطط", "المؤهلون", "نسبة الإنجاز"):
        assert gone not in text
    labels = [b.text for row in q.edits[0]["reply_markup"].inline_keyboard for b in row]
    assert any("BotFather" in label for label in labels)
    assert not any("خطط" in label or "إحالات" in label for label in labels)


def test_active_clone_is_reported_not_relinked(monkeypatch):
    import handlers.referral as H

    monkeypatch.setattr(
        H.referral, "get_instance_by_owner",
        lambda uid: {"id": 9, "bot_username": "my_clone_bot", "status": "active"})
    monkeypatch.setattr(
        H.referral, "claim_reward",
        lambda *a, **k: pytest.fail("an active clone must not claim again"))

    q = _Query()
    context = _context()
    _run(H.referral_page(_update(q), context, edit=True))

    assert "نسختك شغالة" in q.edits[0]["text"]
    assert "@my_clone_bot" in q.edits[0]["text"]
    assert context.user_data.get("awaiting_token") is None


def test_expired_clone_is_not_renewed_by_a_token(monkeypatch):
    import handlers.referral as H

    monkeypatch.setattr(
        H.referral, "get_instance_by_owner",
        lambda uid: {"id": 9, "bot_username": "old_clone", "status": "expired"})
    monkeypatch.setattr(
        H.referral, "claim_reward",
        lambda *a, **k: pytest.fail("an expired clone must not reopen the flow"))

    q = _Query()
    context = _context()
    _run(H.referral_page(_update(q), context, edit=True))

    assert "انتهت مدة نسختك" in q.edits[0]["text"]
    assert context.user_data.get("awaiting_token") is None


def test_group_chat_never_starts_the_capture(monkeypatch):
    import handlers.referral as H

    monkeypatch.setattr(H.referral, "get_instance_by_owner", lambda uid: None)
    monkeypatch.setattr(
        H.referral, "claim_reward",
        lambda *a, **k: pytest.fail("no claim outside private chat"))

    q = _Query()
    context = _context()
    _run(H.referral_page(_update(q, chat_type="group"), context, edit=True))

    assert context.user_data.get("awaiting_token") is None
    assert q.alerts and "المحادثة الخاصة" in q.alerts[0]


def test_every_old_dashboard_route_lands_on_the_token_step(monkeypatch):
    import handlers.referral as H

    seen = []

    async def fake_page(update, context, edit=False):
        seen.append(edit)

    monkeypatch.setattr(H, "referral_page", fake_page)
    for data in ("ref:home", "ref:claim", "ref:stats", "ref:copy", "ref:plans",
                 "ref:rules", "ref:faq", "ref:faq:1", "ref:activity",
                 "ref:guide", "ref:guide:2", "ref:private", "ref:refresh_status",
                 "ref:verify_activation", "ref:unknown"):
        _run(H.referral_callback(_update(_Query(data)), _context()))
    assert seen == [True] * 15


def test_consumed_reward_without_an_instance_is_refused(monkeypatch):
    """Owner hard-deleted the clone: the reward stays consumed with no
    instance pointer, so the entry must not arm a capture that dead-ends."""
    import handlers.referral as H

    monkeypatch.setattr(H.referral, "get_instance_by_owner", lambda uid: None)
    monkeypatch.setattr(H.referral, "claim_reward", lambda uid, **k: (True, "claimed"))

    q = _Query()
    context = _context()
    _run(H.referral_page(_update(q), context, edit=True))

    assert "مش متاح" in q.edits[0]["text"]
    assert context.user_data.get("awaiting_token") is None
