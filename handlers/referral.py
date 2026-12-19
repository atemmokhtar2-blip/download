"""🎁 «اكسب نسختك من البوت» — one step: ask for the bot token.

Dec 19, 2026 (owner's instruction): the referral dashboard was removed from
this entry completely — no progress states, no invite link, no plans card, no
FAQ/rules/activity/guide pages. Tapping the settings button lands straight on
a single message asking for the bot token.

The referral ENGINE is untouched and still runs in the background
(services/referral.py: links, qualification, rewards, milestones); it comes
back as a product surface later. Activation paths the owner panel still
relies on (redemption codes, 24h trials, support tickets) keep their
callback routes below.

Token capture security:
  * tokens are only accepted in PRIVATE chat while the user is in the
    awaiting-token state,
  * the user's message is DELETED immediately (before any processing),
  * the value never touches logs; it is verified via getMe, stored encrypted
    (Fernet) with a sha256 uniqueness hash, then used to spawn the clone.
"""

from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from config.settings import CLONE_REFERRAL_GATE
from services import referral
from services import redemption
from services.instance_manager import spawn_instance

logger = logging.getLogger(__name__)


_MAX_TOKEN_ATTEMPTS = 5
# Wrong-code attempts before the capture closes (typos are recoverable —
# definitive rejections like expired/revoked close it immediately instead).
_MAX_CODE_ATTEMPTS = 5


async def _send_ref(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str,
                    rows: list[list[InlineKeyboardButton]] | None = None,
                    edit: bool = False) -> None:
    """Render a referral-screen message: edit in place when we came from a
    button, otherwise reply in the chat."""
    markup = InlineKeyboardMarkup(rows) if rows else None
    q = update.callback_query
    if edit and q is not None:
        await _edit_ref(q, text, markup)
        return
    try:
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=markup,
            disable_web_page_preview=True,
        )
    except Exception:
        logger.exception("could not send the referral screen")


async def referral_page(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = False) -> None:
    """🎁 «اكسب نسختك من البوت» — ONE step: ask for the bot token.

    No progress, no eligibility states, no plans: the user taps the button and
    the bot asks for a token. The referral engine keeps running underneath
    (it comes back later) — this entry just stops consulting it, which is what
    ``CLONE_REFERRAL_GATE`` in config/settings.py controls.
    """
    uid = update.effective_user.id
    inst = referral.get_instance_by_owner(uid) or {}
    back = [InlineKeyboardButton("🔙 رجوع", callback_data="settings:home")]

    if inst.get("status") == "active" and inst.get("bot_username"):
        username = inst["bot_username"]
        await _send_ref(
            update, context,
            "🤖 <b>نسختك شغالة بالفعل</b>\n\n"
            f"بوتك: <a href=\"https://t.me/{username}\">@{username}</a>",
            [[InlineKeyboardButton("🤖 افتح نسختك", url=f"https://t.me/{username}")], back],
            edit=edit,
        )
        return

    if inst.get("status") == "expired":
        await _send_ref(
            update, context,
            "⌛ <b>انتهت مدة نسختك.</b>\n\n"
            "التجديد بقرار المالك — تواصل مع المطوّر @K_xv6.",
            [back], edit=edit,
        )
        return

    chat = update.effective_chat
    if chat is not None and chat.type != "private":
        if update.callback_query is not None:
            await update.callback_query.answer(
                "⚠️ ربط التوكن يتم في المحادثة الخاصة فقط.", show_alert=True)
        return

    ok, status = referral.claim_reward(uid, require_eligibility=CLONE_REFERRAL_GATE)
    # "claimed" with no instance row means the owner erased the clone for good
    # (delete_instance_hard keeps the reward consumed and drops the pointer):
    # arming a capture there would only dead-end on "not_claimed".
    if not ok or (status == "claimed" and not inst):
        await _send_ref(
            update, context,
            "⚠️ <b>ربط النسخة مش متاح للحساب ده دلوقتي.</b>\n"
            "تواصل مع المطوّر @K_xv6.",
            [back], edit=edit,
        )
        return

    context.user_data["awaiting_token"] = True
    context.user_data["token_attempts"] = 0
    await _send_ref(
        update, context,
        "🔑 <b>ابعت توكن البوت</b>\n\n"
        "اعمل بوت جديد من @BotFather بالأمر <code>/newbot</code>، "
        "وبعدها ابعت التوكن هنا في المحادثة الخاصة.\n\n"
        "• رسالتك هتتمسح فورًا بعد الاستلام.\n"
        "• التوكن بيتخزن مشفّر ومش بيظهر في أي سجلات.\n"
        "• متبعتش التوكن في جروب ولا لأي حد تاني.",
        [[InlineKeyboardButton("🤖 افتح BotFather", url="https://t.me/BotFather")], back],
        edit=edit,
    )


async def _edit_ref(q, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Edit a referral callback message; falls back to a fresh reply."""
    try:
        kwargs = {"text": text, "parse_mode": "HTML"}
        if markup is not None:
            kwargs["reply_markup"] = markup
        await q.edit_message_text(**kwargs)
    except Exception:
        try:
            kwargs = {"text": text, "parse_mode": "HTML"}
            if markup is not None:
                kwargs["reply_markup"] = markup
            await q.message.reply_text(**kwargs)
        except Exception:
            pass


def _back_home_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton("🔙 رجوع", callback_data="ref:home")]


async def _show_support_home(q) -> None:
    """Send user-facing help requests directly to the developer."""
    await _edit_ref(
        q,
        "🧑‍💻 <b>التواصل مع المطوّر</b>\n\n"
        "لو قابلتك مشكلة، ابعت للمطوّر @K_xv6 وصف المشكلة ورسالة الخطأ أو صورة منها.\n\n"
        "🔐 ما تبعتش توكن البوت أو أي بيانات سرية.",
        InlineKeyboardMarkup([
            [InlineKeyboardButton("💬 مراسلة المطوّر @K_xv6", url="https://t.me/K_xv6")],
            _back_home_row(),
        ]),
    )


async def _show_support_new(q) -> None:
    await _show_support_home(q)


async def _open_support_ticket(q, category: str) -> None:
    await _show_support_home(q)


async def _render_support_ticket(q, ticket_id: int, just_opened: bool = False) -> None:
    await _show_support_home(q)


async def referral_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback router for «🎁 اكسب نسختك من البوت».

    Every route that used to open a dashboard page (home, stats, copy, plans,
    rules, FAQ, guide, activity, status screens, private hub, claim) now lands
    on the ONE-step token page. Only the activation routes the owner panel
    still uses keep their own handlers.
    """
    q = update.callback_query
    data = q.data or ""
    uid = q.from_user.id
    await q.answer()

    if data == "ref:support":
        await _show_support_home(q)
        return
    if data == "ref:support:new":
        await _show_support_new(q)
        return
    if data.startswith("ref:support:open:"):
        await _open_support_ticket(q, data.rsplit(":", 1)[-1])
        return
    if data.startswith("ref:support:view:"):
        try:
            tid = int(data.rsplit(":", 1)[-1])
        except ValueError:
            tid = 0
        await _render_support_ticket(q, tid)
        return

    if data == "ref:cancel_token":
        cr = context.user_data.pop("code_redeem", None)
        if cr:
            # A cancelled activation must NEVER consume a code use or a trial.
            try:
                if cr.get("kind") == "trial":
                    redemption.release_trial(uid, "user_cancelled")
                else:
                    redemption.release_reservation(uid, int(cr["code_id"]), "user_cancelled")
            except Exception:
                logger.exception("code reservation release failed")
        context.user_data.pop("awaiting_token", None)
        context.user_data.pop("token_attempts", None)
        kept = ""
        if cr:
            kept = (" تجربتك محفوظة ولم تُستهلك — تقدر تبدأها في أي وقت."
                    if cr.get("kind") == "trial" else
                    " الكود محفوظ ولم يُستهلك — تقدر ترجع تبدأ التفعيل في أي وقت.")
        await q.edit_message_text(
            "❌ تم إلغاء ربط التوكن." + kept,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="ref:home")]]),
        )
        return

    if data == "ref:trial":
        if q.message.chat.type != "private":
            await q.answer("⚠️ التجربة المجانية تتم في المحادثة الخاصة فقط.", show_alert=True)
            return
        ok, reason = redemption.trial_eligible(uid)
        if not ok:
            text = ("⚠️ <b>لقد استخدمت تجربتك المجانية من قبل.</b>\n"
                    "التجربة مرة واحدة فقط لكل حساب — للحصول على نسخة دائمة "
                    "استخدم 🔑 كود تفعيل أو 🏆 مكافأة الإحالات."
                    if reason == "trial_used" else
                    "🤖 <b>لديك نسخة في النظام بالفعل.</b>\n"
                    "التجربة مخصصة لمن لم يملك نسخة من قبل.")
            await q.edit_message_text(
                text, parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([_back_home_row()]),
            )
            return
        await q.edit_message_text(
            _TRIAL_TERMS_TEXT,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🆓 تجربة Basic (24 ساعة)", callback_data="ref:trial:basic"),
                 InlineKeyboardButton("👑 تجربة Pro (24 ساعة)", callback_data="ref:trial:pro")],
                [InlineKeyboardButton("🔙 رجوع", callback_data="ref:private")],
            ]),
        )
        return

    if data in ("ref:trial:basic", "ref:trial:pro"):
        if q.message.chat.type != "private":
            await q.answer("⚠️ التجربة المجانية تتم في المحادثة الخاصة فقط.", show_alert=True)
            return
        plan = "pro" if data.endswith("pro") else "basic"
        res = redemption.start_trial(uid, plan)
        if not res.get("ok"):
            reason = res.get("reason", "")
            text = ("⚠️ <b>لقد استخدمت تجربتك المجانية من قبل.</b>"
                    if reason == "trial_used" else
                    "🤖 <b>لديك نسخة في النظام بالفعل.</b>")
            await q.edit_message_text(
                text, parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([_back_home_row()]),
            )
            return
        plan_badge = "👑 Pro" if plan == "pro" else "🆓 Basic"
        # The trial rides the SAME secure token flow as codes/rewards.
        context.user_data["code_redeem"] = {
            "kind": "trial",
            "instance_id": res["instance_id"],
            "plan": plan,
            "runtime_days": 1,  # 24 hours
        }
        context.user_data["awaiting_token"] = True
        context.user_data["token_attempts"] = 0
        await q.edit_message_text(
            "✅ <b>تم فتح تجربتك المجانية!</b>\n\n"
            f"📦 نسختك: <b>{plan_badge}</b> — <b>24 ساعة</b> من لحظة ربط التوكن.\n\n"
            "🔑 <b>الخطوة الأخيرة: ربط توكن بوتك الجديد.</b>\n"
            "1️⃣ افتح @BotFather وأنشئ بوتًا بـ <code>/newbot</code>\n"
            "2️⃣ أرسل التوكن هنا مباشرة — رسالتك هتتمسح فورًا والتوكن بيتخزن مشفرًا.\n\n"
            "⏳ مدة التجربة (24 ساعة) تبدأ <b>بعد نجاح ربط التوكن</b> — "
            "ولو ألغيت الآن تجربتك تفضل محفوظة.",
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ إلغاء التجربة", callback_data="ref:cancel_token")],
            ]),
        )
        return

    if data == "ref:code":
        stats = referral.get_stats(uid)
        inst = stats.get("instance")
        if inst and inst.get("status") == "active" and inst.get("bot_username"):
            await q.edit_message_text(
                "🤖 <b>لديك نسخة نشطة بالفعل!</b>\n\n"
                f"بوتك: <a href=\"https://t.me/{inst['bot_username']}\">@{inst['bot_username']}</a>\n"
                "الكود مخصص لمن لا يملك نسخة عاملة — لو نسختك منتهية المدة، "
                "التجديد يتم بقرار المالك بعد التواصل مع المطوّر.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[_back_home_row()[0]]]),
            )
            return
        if q.message.chat.type != "private":
            await q.answer("⚠️ تفعيل الأكواد يتم في المحادثة الخاصة فقط.", show_alert=True)
            return
        context.user_data["awaiting_code"] = True
        await q.edit_message_text(
            "🔑 <b>تفعيل كود</b>\n\n"
            "أرسل الآن <b>كود التفعيل</b> الذي استلمته من المالك مباشرة هنا "
            "في هذه المحادثة الخاصة.\n\n"
            "• الكود يُستخدم مرة واحدة فقط لكل مستخدم.\n"
            "• بعد التحقق من الكود ستُطلب منك ربط توكن بوتك الجديد.\n"
            "• <b>لا يُستهلك الكود إلا بعد نجاح إنشاء نسختك وتفعيلها كاملًا.</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ إلغاء", callback_data="ref:code:cancel")],
            ]),
        )
        return

    if data == "ref:code:cancel":
        context.user_data.pop("awaiting_code", None)
        context.user_data.pop("code_attempts", None)
        await q.edit_message_text(
            "❌ تم إلغاء تفعيل الكود.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[_back_home_row()[0]]]),
        )
        return

    # Everything else — the old dashboard routes and any stale button still
    # sitting in a chat — opens the single token step.
    await referral_page(update, context, edit=True)

_CODE_REASON_AR = {
    "shape": "🔤 ده مش شكل كود تفعيل صحيح.\nالكود شكله: <code>BASIC-7K9M-X4PQ</code> أو <code>PRO-7K9M-X4PQ</code> — انسخه كاملًا كما أرسله لك المالك.",
    "not_found": "❌ الكود غير صحيح أو غير موجود.\nتأكد من نسخه كاملًا بدون مسافات زائدة، ولو المشكلة مستمرة تواصل مع المالك.",
    "revoked": "⛔ هذا الكود <b>ملغى</b> بقرار المالك ولا يمكن استخدامه.",
    "expired": "⌛ <b>انتهت صلاحية هذا الكود</b> ولم يعد قابلًا للتفعيل.",
    "exhausted": "🈳 <b>تم استنفاد عدد استخدامات هذا الكود.</b>",
    "limit_reached": "🈳 عذرًا، تم استخدام آخر إتاحة من هذا الكود أثناء محاولتك.\nتواصل مع المالك للحصول على كود جديد.",
    "already_used": "⚠️ <b>لقد استخدمت هذا الكود من قبل.</b> كل كود يُستخدم مرة واحدة فقط لكل مستخدم.",
    "not_for_you": "👤 هذا الكود <b>مخصص لمستخدم آخر</b> ولا يمكن لحسابك استخدامه.",
    "has_active_instance": "🤖 لديك نسخة نشطة بالفعل — الكود مخصص لمن لا يملك نسخة عاملة.",
    "pending_flow": "⏳ لديك محاولة تفعيل أخرى قيد الانتظار — أكملها أو ألغها أولًا"
                    " (من «🤖 النسخ الخاصة») ثم فعّل هذا الكود.",
}


_TRIAL_TERMS_TEXT = (
    "🎁 <b>التجربة المجانية — 24 ساعة</b>\n\n"
    "جرّب نسخة خاصة كاملة القوة لمدة <b>24 ساعة</b> قبل أن تقرر.\n\n"
    "📌 <b>شروط التجربة:</b>\n"
    "• التجربة <b>مرة واحدة فقط</b> لكل حساب تيليجرام — نهائيًا.\n"
    "• تحتاج بوتًا جديدًا من @BotFather وربط توكنه هنا (مشفَّر ومحذوف من المحادثة).\n"
    "• بعد 24 ساعة تتوقف النسخة تلقائيًا بدون أي إجراء منك.\n"
    "• بعدها يمكنك الحصول على نسخة دائمة عبر 🔑 كود تفعيل أو 🏆 مكافأة الإحالات.\n\n"
    "اختر نوع النسخة التي تريد تجربتها:"
)


async def try_handle_code_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Secure redemption-code capture (mirrors the token capture pattern).

    Returns True when the message was consumed. The message is deleted
    first; the code text never appears in any log row. A successful check
    atomically RESERVES one use — it is only confirmed as consumed after
    the clone is fully activated (see try_handle_token_message).
    """
    if not context.user_data.get("awaiting_code"):
        return False
    msg = update.message
    if not msg or not msg.text:
        return False
    if msg.chat.type != "private":
        return False

    try:
        await msg.delete()
    except Exception:
        pass

    uid = msg.from_user.id
    code_text = msg.text.strip()

    await msg.reply_text("⏳ جارٍ التحقق من الكود…")
    result = redemption.redeem_code(uid, code_text)
    if not result.get("ok"):
        reason = result.get("reason", "")
        text = _CODE_REASON_AR.get(reason, "❌ تعذر تفعيل هذا الكود. تواصل مع المالك للتأكد من صلاحيته.")
        # Typos happen — RECOVERABLE reasons keep the capture open (up to
        # 5 attempts, same policy as the token flow). Definitive reasons
        # (expired / revoked / targeted / duplicate flow…) close it: only
        # the owner or the user's own state can resolve those.
        attempts = int(context.user_data.get("code_attempts", 0)) + 1
        context.user_data["code_attempts"] = attempts
        if reason in ("shape", "not_found") and attempts < _MAX_CODE_ATTEMPTS:
            context.user_data["awaiting_code"] = True  # re-arm the capture
            text += f"\n\n🔁 أرسل الكود الصحيح الآن — المحاولة {attempts} من {_MAX_CODE_ATTEMPTS}."
        else:
            context.user_data.pop("awaiting_code", None)
            context.user_data.pop("code_attempts", None)
            if reason in ("shape", "not_found"):
                text += ("\n\n⛔ تم إيقاف المحاولات بعد 5 مرات — "
                         "تقدر تبدأ التفعيل مجددًا من «🤖 النسخ الخاصة».")
        await msg.reply_text(text, parse_mode="HTML")
        return True

    context.user_data.pop("awaiting_code", None)
    context.user_data.pop("code_attempts", None)

    # Slot reserved + pending instance created → straight into the SAME
    # secure token-linking flow used by referral rewards.
    plan = result.get("plan") or "basic"
    plan_badge = "👑 Pro" if plan == "pro" else "🆓 Basic"
    context.user_data["code_redeem"] = {
        "code_id": result["code_id"],
        "plan": plan,
        "runtime_days": int(result.get("runtime_days") or 30),
        "instance_id": result["instance_id"],
    }
    context.user_data["awaiting_token"] = True
    context.user_data["token_attempts"] = 0
    await msg.reply_text(
        "✅ <b>الكود صحيح وتم قبوله!</b>\n\n"
        f"📦 خطتك: <b>{plan_badge}</b> — مدة التشغيل <b>{int(result.get('runtime_days') or 30)} يومًا</b> من لحظة التفعيل.\n\n"
        "🔑 <b>الخطوة الأخيرة: ربط توكن بوتك الجديد.</b>\n"
        "1️⃣ افتح @BotFather وأنشئ بوتًا بـ <code>/newbot</code>\n"
        "2️⃣ أرسل التوكن هنا مباشرة — رسالتك هتتمسح فورًا والتوكن بيتخزن مشفرًا.\n\n"
        "⚠️ <b>لا يُستهلك الكود إلا بعد نجاح إنشاء نسختك وتفعيلها كاملًا.</b>",
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء التفعيل", callback_data="ref:cancel_token")],
        ]),
    )
    return True


async def try_handle_token_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Secure token capture. Returns True when the message was consumed.

    The user's message is deleted FIRST — before parsing, verifying or
    storing anything — so the plaintext token's lifetime in the chat is as
    short as Telegram allows. (Deletion alone isn't a secrecy guarantee, so
    storage is encrypted and the value is never logged.)
    """
    if not context.user_data.get("awaiting_token"):
        return False
    msg = update.message
    if not msg or not msg.text:
        return False
    if msg.chat.type != "private":
        return False

    try:
        await msg.delete()
    except Exception:
        pass

    uid = msg.from_user.id
    attempts = int(context.user_data.get("token_attempts", 0)) + 1
    context.user_data["token_attempts"] = attempts

    token_text = msg.text.strip()
    if not referral.looks_like_token(token_text):
        if attempts >= _MAX_TOKEN_ATTEMPTS:
            context.user_data.pop("awaiting_token", None)
            context.user_data.pop("token_attempts", None)
            await msg.reply_text(
                "⛔ تم إيقاف محاولة الربط بعد 5 محاولات غير صحيحة.\n"
                "مكافأتك محفوظة — افتح 🎁 اكسب نسختك من البوت واضغط «ربط توكن البوت» للمحاولة لاحقًا.",
            )
            return True
        await msg.reply_text(
            "🔤 ده مش شكل توكن بوت صحيح.\n"
            "التوكن شكله: <code>123456789:AAH4x... طويلة من الحروف والأرقام</code>\n"
            "أرسل التوكن الذي أعطاه لك @BotFather مباشرة هنا.",
            parse_mode="HTML",
        )
        return True

    await msg.reply_text("⏳ جارٍ التحقق من التوكن وهوية البوت…")
    cr = context.user_data.get("code_redeem")
    if cr:
        # Code activation: pre-created instance + the code's plan/window.
        result = referral.verify_and_link_token(
            uid, token_text,
            instance_id=int(cr["instance_id"]),
            plan=cr.get("plan"),
            days=int(cr.get("runtime_days") or 0) or None,
        )
    else:
        result = referral.verify_and_link_token(uid, token_text)
    if not result.get("ok"):
        reason = result.get("reason", "")
        if reason == "already_linked":
            text = "⚠️ التوكن ده مربوط بالفعل بنسخة أخرى، أو البوت مستخدم قبل كده.\nأنشئ بوتًا جديدًا من @BotFather وأرسل توكنه."
        elif reason == "main_bot_token":
            text = "⚠️ ده توكن البوت الأساسي نفسه! المطلوب توكن بوت <b>جديد</b> أنشأته من @BotFather."
        elif reason == "network_error":
            text = "🌐 مشكلة اتصال مؤقتة أثناء التحقق من تيليجرام. جرّب إرسال التوكن مرة أخرى بعد دقيقة."
        elif reason == "not_claimed":
            text = "⚠️ لا يوجد طلب تفعيل نشط لحسابك. افتح 🎁 اكسب نسختك من البوت أولًا."
        else:
            text = "❌ التوكن غير صحيح أو مرفوض من تيليجرام. تأكد من نسخه كاملًا من @BotFather وأرسله مرة أخرى."
        if reason == "has_other_instance":
            # Another of this user's instances is active/mid-activation —
            # retrying can't help. Close this flow and RETURN the reserved
            # code use / trial chance instead of burning 5 pointless tries.
            failed_cr = context.user_data.pop("code_redeem", None)
            context.user_data.pop("awaiting_token", None)
            context.user_data.pop("token_attempts", None)
            if failed_cr:
                try:
                    if failed_cr.get("kind") == "trial":
                        redemption.release_trial(uid, "blocked_other_instance")
                    else:
                        redemption.release_reservation(uid, int(failed_cr["code_id"]),
                                                       "blocked_other_instance")
                except Exception:
                    logger.exception("code/trial release failed")
            text = ("⚠️ <b>لديك نسخة أخرى نشطة أو قيد التفعيل</b> — لا يمكن ربط نسختين "
                    "لنفس الحساب.\nأنهِ أو ألغِ المحاولة الأخرى أولًا، أو تواصل مع المطوّر @K_xv6."
                    + ("\n\n✅ الكود محفوظ ولم يُستهلك." if failed_cr else ""))
        elif attempts >= _MAX_TOKEN_ATTEMPTS:
            context.user_data.pop("awaiting_token", None)
            context.user_data.pop("token_attempts", None)
            failed_cr = context.user_data.pop("code_redeem", None)
            if failed_cr:
                # A FAILED activation must never consume the code's use —
                # and never burns the user's one-ever trial either.
                try:
                    if failed_cr.get("kind") == "trial":
                        redemption.release_trial(uid, "token_attempts_exhausted")
                    else:
                        redemption.release_reservation(uid, int(failed_cr["code_id"]),
                                                       "token_attempts_exhausted")
                except Exception:
                    logger.exception("code/trial release failed")
            text += "\n\n⛔ تم إيقاف المحاولات بعد 5 مرات — تقدر تبدأ الربط مجددًا من صفحة 🎁."
        await msg.reply_text(text, parse_mode="HTML")
        return True

    # Verified + stored. Spawn the clone instance live inside this process.
    bot_username = result.get("bot_username", "")
    cr = context.user_data.pop("code_redeem", None)
    context.user_data.pop("awaiting_token", None)
    context.user_data.pop("token_attempts", None)
    if cr:
        if cr.get("kind") == "trial":
            # The registry row already marks the trial consumed forever;
            # record the activation moment. The 24h window starts NOW.
            try:
                redemption.confirm_trial(uid, int(result["instance_id"]), bot_username)
            except Exception:
                logger.exception("trial confirm failed")
        else:
            # NOW — and only now — the code's use is confirmed as consumed.
            try:
                redemption.confirm_use(uid, int(cr["code_id"]), int(result["instance_id"]), bot_username)
            except Exception:
                logger.exception("code confirm_use failed")

    from database import pg
    inst = pg.fetchone("SELECT * FROM bot_instances WHERE id = ?", (result["instance_id"],))
    started = False
    if inst:
        try:
            started = await spawn_instance(inst)
        except Exception:
            logger.exception("Live spawn failed instance=%s", inst.get("id"))

    status_line = (
        "🟢 <b>النسخة شغالة الآن!</b>" if started
        else "🟡 <b>تم الربط بنجاح.</b> النسخة ستعمل تلقائيًا خلال دقائق (أو مع أول إعادة تشغيل للنظام)."
    )
    plan_line = ""
    closing = f"شكرًا إنك كبرت المجتمع — {referral.get_stats(uid)['qualified']} مستخدمًا مؤهلًا بفضلك! 💪"
    # Plan features — rendered FROM the enforced limits table itself, so what
    # the owner reads is EXACTLY what the server applies inside their clone
    # ("ياخد مميزات الخطة بالملي"): Basic = 70/3/720p/7 أيام بلا لوحة،
    # Pro = 150/10/أعلى جودة/90 يومًا + لوحة إدارة معزولة + تعيين تلقائي.
    from services import plan_policy as _pp
    _plan = str(result.get("plan") or "basic")
    lim = _pp.limits(_plan)
    plan_badge = "👑 Pro" if _plan == "pro" else "🆓 Basic"
    q_line = "أعلى جودة متاحة" if not lim["max_video_height"] else f"{lim['max_video_height']}p كحد أقصى"
    a_line = "320kbps كامل" if not lim["audio_cap_kbps"] else f"{lim['audio_cap_kbps']}kbps كحد أقصى"
    panel_line = (
        "• المدير الأساسي: ✅ <b>تم تعيينك تلقائيًا بصلاحيات كاملة داخل نسختك</b>\\n"
        "• لوحة التحكم المتقدمة: ✅ متاحة على خطة Pro\\n"
        if _plan == "pro" else
        "• المدير الأساسي: ✅ <b>تم تعيينك تلقائيًا بصلاحيات كاملة داخل نسختك</b>\\n"
        "• لوحة التحكم المتقدمة: ❌ غير متاحة في Basic (تتوفر مع Pro)\\n"
    )
    feats = (
        f"📋 <b>مميزات خطة {plan_badge} — مطبقة تلقائيًا بالكامل داخل نسختك:</b>\n"
        f"• تحميلات يومية لكل مستخدم: <b>{lim['daily_downloads']}</b>\n"
        f"• روابط في الدفعة الواحدة: <b>{lim['batch_urls']}</b>\n"
        f"• جودة الفيديو: <b>{q_line}</b>\n"
        f"• نقاء الصوت MP3: <b>{a_line}</b>\n"
        f"• سجل التحميلات: <b>{lim['history_days']} يومًا</b>\n"
        f"{panel_line}\n"
    )
    if cr:
        exp = str(result.get("expires_at") or "")[:16]
        if cr.get("kind") == "trial":
            plan_line = (
                f"📦 تجربتك: <b>{plan_badge}</b> — مدة <b>24 ساعة</b> بدأت الآن"
                + (f" وتنتهي في <b>{exp}</b>.\n" if exp else ".\n")
            )
            closing = ("⏳ بعد 24 ساعة ستتوقف النسخة تلقائيًا.\n"
                       "حابب نسخة دائمة؟ 🔑 فعّل كود من المالك أو 🏆 أكمل هدف الإحالات.")
        else:
            plan_line = (
                f"📦 خطتك: <b>{plan_badge}</b> — مدة التشغيل تبدأ الآن"
                + (f" وتنتهي في <b>{exp}</b>.\n" if exp else ".\n")
            )
            closing = "✅ تم احتساب استخدام واحد من الكود بعد نجاح إنشاء نسختك وتفعيلها كاملًا. 🚀"
    else:
        plan_line = f"📦 خطتك: <b>{plan_badge}</b>\n"
    await msg.reply_text(
        f"🎉 <b>مبروك! نسختك الخاصة اتفعلت.</b>\n\n"
        f"{status_line}\n"
        f"🤖 بوتك: <a href=\"https://t.me/{bot_username}\">@{bot_username}</a>\n\n"
        f"{plan_line}"
        f"{feats}"
        f"✅ تم التحقق من ملكية البوت وصحة التوكن.\n"
        f"🔐 التوكن مخزن مشفرًا ومحذوف من المحادثة.\n"
        f"👥 نسختك فيها زر «العودة إلى البوت الأساسي»، وكل مستخدم جديد بيبدأ منها يتسجل في شبكة الإحالات.\n\n"
        f"{closing}",
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🤖 افتح نسختك", url=f"https://t.me/{bot_username}")],
            [InlineKeyboardButton("🔙 العودة لصفحة المكافأة", callback_data="ref:home")],
        ]),
    )
    return True
