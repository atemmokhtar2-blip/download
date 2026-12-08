"""The one capability gated by a per-instance switch (`second_button`).

A copy whose owner turned the switch on gets an extra button on /start; every
other copy is untouched, and the switch is re-checked here before the button
does anything, so a stale or forwarded button cannot reach another copy.
"""
from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from services import instance_switches, plan_policy

logger = logging.getLogger(__name__)

SWITCH_NAME = "second_button"

_TEXT = (
    "🎁 الميزة الإضافية مفعّلة في نسختك.\n"
    "الميزة دي مربوطة بمفتاح النسخة: بتظهر للنسخة اللي مفتاحها مفعّل بس، "
    "وباقي النسخ مش بتتأثر بأي حاجة."
)


async def _enabled(context: ContextTypes.DEFAULT_TYPE) -> bool:
    try:
        instance = plan_policy.plan_context(context.bot).get("instance")
        if not instance:
            return False
        return await instance_switches.switch_enabled_for_instance(SWITCH_NAME, instance)
    except Exception:
        logger.debug("extra feature switch check failed", exc_info=True)
        return False


async def extra_feature_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not await _enabled(context):
        await query.answer("هذه الميزة غير مفعّلة في نسختك.", show_alert=True)
        return
    await query.answer()
    if query.message is not None:
        await query.message.reply_text(_TEXT)
