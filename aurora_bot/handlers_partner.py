"""Partner RevShare offer, 5-step application wizard, partner dashboard, and channel binding."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import re

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, MessageOriginChannel

from .admin_ui import PAGE_SIZE, pager
from .analytics import (
    acquisition_summary,
    partner_balance,
    partner_balance_con,
    partner_channels_list,
    partner_dashboard_stats,
    partner_product_sales,
    product_sales,
)
from .config import Config
from .db import DEFAULT_SETTINGS, PAID_CHANNEL_SQL, Database, now, partner_settings, partners_visible
from .greetings import WELCOME_CHAT_TYPES
from .ui import cb, display_date, esc, fmt_money, fmt_rub, is_menu_navigation_text, kb, link, rich_paragraphs, rich_table, send_section

log = logging.getLogger(__name__)
router = Router(name='partner')
router.message.filter(F.chat.type == 'private')
router.callback_query.filter(F.message.chat.type == 'private')

VOLUME_TIERS = {
    'up15': ('До 15 000 заявок/нед', 70),
    '15_50': ('15 000 – 50 000/нед', 80),
    '50_70': ('50 000 – 70 000/нед', 85),
    '70plus': ('От 70 000 заявок/нед', 90),
    'test': ('Только запускаюсь / тест', 70),
}
TRAFFIC_SOURCES = {
    'tiktok': 'TikTok',
    'reels': 'Reels / Shorts',
    'seeding': 'Посевы Telegram',
    'mix': 'Микс источников',
}
PARTNER_PERIODS = {'1': '24ч', '7': '7д', '30': '30д', 'all': 'Всё'}
PARTNER_PERIOD_TITLES = {'1': '24 часа', '7': '7 дней', '30': '30 дней', 'all': 'Всё время'}

_APPLY_STEP_CALLBACKS = (
    'prt:apply', 'prt:use_un', 'prt:skip_comment', 'prt:submit', 'prt:payout:send',
)
_APPLY_STEP_PREFIXES = ('prt:vol:', 'prt:src:', 'prt:step:')


class PartnerState(StatesGroup):
    apply_volume = State()
    apply_source = State()
    apply_stability = State()
    apply_project = State()
    apply_contact = State()
    apply_comment = State()
    apply_confirm = State()
    add_channel = State()
    payout_note = State()
    manager_message = State()


@router.message.outer_middleware()
@router.callback_query.outer_middleware()
async def clear_partner_form(handler, event, data):
    state = data.get('state')
    current = (await state.get_state()) if state else None
    if current and current.startswith('UserInput:') and isinstance(event, CallbackQuery):
        if (event.data or '').startswith('prt:'):
            await state.clear()
            data['raw_state'] = None
    elif current and current.startswith('PartnerState:'):
        should_clear = False
        if isinstance(event, CallbackQuery):
            cb_data = event.data or ''
            if cb_data not in _APPLY_STEP_CALLBACKS and not cb_data.startswith(_APPLY_STEP_PREFIXES):
                should_clear = True
        elif isinstance(event, Message) and is_menu_navigation_text(event.text):
            should_clear = True
        if should_clear and state:
            await state.clear()
            data['raw_state'] = None
    return await handler(event, data)


async def _partner_record(db: Database, user_id: int) -> dict | None:
    return await db.read('SELECT * FROM partners WHERE user_id=?', (user_id,))


def _period_days(period: str) -> int | None:
    return None if period == 'all' else int(period)


def _conversion(part: int, total: int) -> str:
    return f'{part / total:.1%}'.replace('.', ',') if total else '—'


def _stars_usd_text(stars: int, star_usd: float) -> str:
    usd = stars * star_usd
    sign = '-' if usd < 0 else ''
    return f'~{sign}${abs(usd):,.2f}'.replace(',', ' ')


def _usd_from_str(cfg: dict[str, str], key: str, default: float) -> float:
    try:
        return float(cfg.get(key) or default)
    except (TypeError, ValueError):
        return default


async def _send_partner_screen(target: Message | CallbackQuery, content: str, rich_html: str, markup,
                               *, rich_markup=None, edit_rich: bool = True):
    msg = target.message if isinstance(target, CallbackQuery) else target
    await send_section(
        msg,
        {'value': content, 'rich_html': rich_html, 'edit_rich': edit_rich and isinstance(target, CallbackQuery)},
        markup=markup,
        rich_markup=rich_markup,
    )


async def _notify_admins_rich_or_plain(bot: Bot, config: Config, html_text: str, rich_html: str, markup):
    from .ui import build_rich_post
    rich = build_rich_post(rich_html, markup)
    for admin_id in config.admin_ids:
        delivered = False
        if rich is not None:
            try:
                await bot.send_rich_message(admin_id, rich_message=rich, request_timeout=5)
                delivered = True
            except (TelegramAPIError, TimeoutError):
                pass
        if not delivered:
            try:
                await bot.send_message(admin_id, html_text, reply_markup=markup, request_timeout=5)
            except (TelegramAPIError, TimeoutError):
                log.warning('Failed to notify admin %s about partner event', admin_id)


# --- Public Offer & Entry ---


@router.callback_query(F.data == 'prt:offer')
async def partner_offer(call: CallbackQuery, db: Database, state: FSMContext | None = None, *, answer: bool = True):
    if state:
        await state.clear()
    uid = call.from_user.id
    partner = await _partner_record(db, uid)
    if partner:
        if partner['status'] == 'active':
            if answer:
                await call.answer()
            return await render_partner_home(call, db, '7')
        if answer:
            await call.answer('Ваш партнёрский кабинет приостановлен. Напишите менеджеру при необходимости.', show_alert=True)
        return
    if not await partners_visible(db):
        if answer:
            await call.answer('Раздел сотрудничества временно недоступен.', show_alert=True)
        return

    pending = await db.read(
        "SELECT id, project_name, created_at FROM partner_applications WHERE user_id=? AND status='new' ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    if pending:
        if answer:
            await call.answer()
        text = (
            f"⏳ <b>Заявка №{pending['id']} на рассмотрении</b>\n\n"
            f"Проект · <b>{esc(pending['project_name'])}</b>\n"
            "Мы изучаем данные и свяжемся с вами по оставленному в анкете контакту."
        )
        rich = (
            f"<h2>Заявка №{pending['id']} на рассмотрении</h2>"
            + rich_table([('Проект', pending['project_name']), ('Статус', 'На проверке')])
            + '<footer>После одобрения в боте автоматически откроется кабинет партнёра.</footer>'
        )
        rows = ((cb('‹ В профиль', 'profile'),),)
        return await _send_partner_screen(call, text, rich, kb(*rows), rich_markup=kb(*rows, (cb('‹ Главная', 'home'),)))

    project = await db.project_name()
    if answer:
        await call.answer()
    offer_tiers = [
        ('До 15 000 заявок / нед', '70% вам · 30% сервису'),
        ('15 000 – 50 000 / нед', '80% вам · 20% сервису'),
        ('50 000 – 70 000 / нед', '85% вам · 15% сервису'),
        ('От 70 000 заявок / нед', '90% вам · 10% сервису'),
    ]
    intro = (
        "Подключайте свои каналы к готовой монетизации: бот сам обрабатывает заявки и оплаты 24/7, "
        "а статистика и начисления доступны прямо в кабинете."
    )
    footer_note = "Итоговый процент и детали выплат согласуются лично после рассмотрения анкеты."
    text = (
        f"🤝 <b>Сотрудничество · {esc(project)}</b>\n\n"
        f"{intro}\n\n"
        "<b>Условия сотрудничества</b>\n"
        + "\n".join(f"• {tier} — <b>{split}</b>" for tier, split in offer_tiers)
        + f"\n\n<i>{footer_note}</i>"
    )
    rich = (
        f"<h2>🤝 Сотрудничество · {esc(project)}</h2>"
        f"<p>{intro}</p>"
        "<h3>Условия сотрудничества</h3>"
        + rich_table(offer_tiers)
        + f"<footer>{footer_note}</footer>"
    )
    rows = ((cb('🚀 Заполнить анкету', 'prt:apply', style='success'),), (cb('‹ Назад', 'profile'),))
    await _send_partner_screen(call, text, rich, kb(*rows), rich_markup=kb(*rows))


# --- 5-Step Partner Application Wizard ---


async def _render_apply_step1(target: Message | CallbackQuery):
    text = (
        "📋 <b>Анкета партнёра · Шаг 1 из 5</b>\n\n"
        "Выберите реальный объём заявок в ваших каналах за неделю "
        "(рядом указана ориентировочная сетка доли):"
    )
    rich = (
        "<h2>Анкета партнёра · Шаг 1/5</h2>"
        "<p>Выберите реальный объём заявок за неделю и желаемую сетку. Итоговая ставка утверждается при одобрении.</p>"
    )
    rows = [
        (cb(f"{label} ({pct}/{100 - pct})", f'prt:vol:{key}'),)
        for key, (label, pct) in VOLUME_TIERS.items()
    ]
    rows.append((cb('✖️ Отмена', 'prt:offer'),))
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows))


async def _render_apply_step2(target: Message | CallbackQuery):
    text = (
        "📋 <b>Анкета партнёра · Шаг 2 из 5</b>\n\n"
        "Откуда идёт основной трафик в ваши каналы?"
    )
    rich = "<h2>Анкета партнёра · Шаг 2/5</h2><p>Выберите основной источник трафика.</p>"
    rows = [
        (cb(label, f'prt:src:{key}'),) for key, label in TRAFFIC_SOURCES.items()
    ]
    rows.append((cb('◀️ Шаг назад', 'prt:step:1'), cb('✖️ Отмена', 'prt:offer')))
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows))


async def _render_apply_stability(target: Message | CallbackQuery, source_label: str):
    text = (
        f"📋 <b>Анкета партнёра · Шаг 2 из 5</b>\n"
        f"Источник: <b>{esc(source_label)}</b>\n\n"
        "Опишите в 1–2 предложениях реальную стабильность потока (сколько заявок в день сейчас и планы по росту):"
    )
    rich = (
        "<h2>Анкета партнёра · Шаг 2/5 · Стабильность</h2>"
        f"<p>Источник: <b>{esc(source_label)}</b></p>"
        "<p>Напишите кратко: сколько заявок в день идёт сейчас, насколько стабилен поток и какие перспективы роста.</p>"
    )
    rows = ((cb('◀️ Изменить источник', 'prt:step:2'), cb('✖️ Отмена', 'prt:offer')),)
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows))


async def _render_apply_step3(target: Message | CallbackQuery):
    text = (
        "📋 <b>Анкета партнёра · Шаг 3 из 5</b>\n\n"
        "Введите <b>название проекта или команды</b> (до 60 символов, например: <code>Traffic Lab</code>):"
    )
    rich = (
        "<h2>Анкета партнёра · Шаг 3/5</h2>"
        "<p>Введите название проекта или команды (до 60 символов).</p>"
    )
    rows = ((cb('◀️ Шаг назад', 'prt:step:stability'), cb('✖️ Отмена', 'prt:offer')),)
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows), edit_rich=False)


async def _render_apply_step4(target: Message | CallbackQuery, username: str | None):
    hint = f"\nМожно нажать кнопку ниже, чтобы подставить <code>@{esc(username)}</code>, или написать другой <code>@username</code>." if username else "\nПришлите ваш Telegram <code>@username</code> для связи по заявке и выплатам."
    text = f"📋 <b>Анкета партнёра · Шаг 4 из 5</b>\n{hint}"
    rich = f"<h2>Анкета партнёра · Шаг 4/5 · Контакт</h2>{rich_paragraphs(hint.strip())}"
    rows = []
    if username:
        rows.append((cb(f'✅ Использовать @{username}', 'prt:use_un', style='primary'),))
    rows.append((cb('◀️ Шаг назад', 'prt:step:3'), cb('✖️ Отмена', 'prt:offer')))
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows), edit_rich=False)


async def _render_apply_step5(target: Message | CallbackQuery):
    text = (
        "📋 <b>Анкета партнёра · Шаг 5 из 5</b>\n\n"
        "Добавьте дополнительный комментарий (необязательно: ссылки на примеры каналов, пожелания) "
        "или нажмите «Пропустить»:"
    )
    rich = (
        "<h2>Анкета партнёра · Шаг 5/5 · Комментарий</h2>"
        "<p>Напишите дополнительный комментарий (до 400 символов) или нажмите «Пропустить».</p>"
    )
    rows = (
        (cb('Пропустить →', 'prt:skip_comment', style='primary'),),
        (cb('◀️ Шаг назад', 'prt:step:4'), cb('✖️ Отмена', 'prt:offer')),
    )
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows), edit_rich=False)


async def _render_apply_preview(target: Message | CallbackQuery, data: dict):
    vol_label, pct = VOLUME_TIERS[data['volume_key']]
    summary = [
        ('Проект', data['project_name']),
        ('Объём и ориентир', f'{vol_label} ({pct}/{100 - pct})'),
        ('Источник', data['traffic_source']),
        ('Стабильность / планы', data['stability_note']),
        ('Контакт', data['contact']),
        ('Комментарий', data.get('comment') or '—'),
    ]
    text = "📋 <b>Проверьте заявку перед отправкой</b>\n\n" + "\n".join(
        f"{k} · <b>{esc(v)}</b>" for k, v in summary
    )
    rich = "<h2>Проверьте заявку перед отправкой</h2>" + rich_table(summary)
    rows = (
        (cb('✅ Отправить заявку', 'prt:submit', style='success'),),
        (cb('✏️ Заполнить заново', 'prt:apply'), cb('✖️ Отмена', 'prt:offer')),
    )
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows), edit_rich=False)


@router.callback_query(F.data == 'prt:apply')
async def partner_apply_start(call: CallbackQuery, db: Database, state: FSMContext):
    uid = call.from_user.id
    if await _partner_record(db, uid):
        await call.answer()
        return await partner_offer(call, db, state)
    if not await partners_visible(db):
        return await call.answer('Раздел сотрудничества временно недоступен.', show_alert=True)
    if await db.read("SELECT 1 FROM partner_applications WHERE user_id=? AND status='new' LIMIT 1", (uid,)):
        await call.answer('У вас уже есть заявка на рассмотрении.', show_alert=True)
        return await partner_offer(call, db, state, answer=False)
    await db.register(uid, call.from_user.username or '', call.from_user.full_name)
    await state.clear()
    await state.set_state(PartnerState.apply_volume)
    await call.answer()
    await _render_apply_step1(call)


@router.callback_query(F.data.regexp(r'^prt:step:(1|2|stability|3|4)$'))
async def partner_apply_back(call: CallbackQuery, state: FSMContext):
    step = call.data.rsplit(':', 1)[1]
    data = await state.get_data()
    await call.answer()
    if step == '1':
        await state.set_state(PartnerState.apply_volume)
        return await _render_apply_step1(call)
    if step == '2':
        await state.set_state(PartnerState.apply_source)
        return await _render_apply_step2(call)
    if step == 'stability':
        await state.set_state(PartnerState.apply_stability)
        return await _render_apply_stability(call, data.get('traffic_source', 'Трафик'))
    if step == '3':
        await state.set_state(PartnerState.apply_project)
        return await _render_apply_step3(call)
    await state.set_state(PartnerState.apply_contact)
    return await _render_apply_step4(call, call.from_user.username)


@router.callback_query(PartnerState.apply_volume, F.data.regexp(r'^prt:vol:(up15|15_50|50_70|70plus|test)$'))
async def partner_apply_volume(call: CallbackQuery, state: FSMContext):
    key = call.data.rsplit(':', 1)[1]
    await state.update_data(volume_key=key)
    await state.set_state(PartnerState.apply_source)
    await call.answer()
    await _render_apply_step2(call)


@router.message(PartnerState.apply_volume, ~F.text.startswith('/'))
async def partner_apply_volume_hint(message: Message):
    await message.answer('Выберите реальный объём заявок кнопкой в сообщении выше (или /cancel для отмены).')


@router.callback_query(PartnerState.apply_source, F.data.regexp(r'^prt:src:(tiktok|reels|seeding|mix)$'))
async def partner_apply_source(call: CallbackQuery, state: FSMContext):
    key = call.data.rsplit(':', 1)[1]
    label = TRAFFIC_SOURCES[key]
    await state.update_data(traffic_source=label)
    await state.set_state(PartnerState.apply_stability)
    await call.answer()
    await _render_apply_stability(call, label)


@router.message(PartnerState.apply_source, ~F.text.startswith('/'))
async def partner_apply_source_hint(message: Message):
    await message.answer('Выберите основной источник трафика кнопкой в сообщении выше (или /cancel для отмены).')


@router.message(PartnerState.apply_stability, ~F.text.startswith('/'))
async def partner_apply_stability_save(message: Message, state: FSMContext):
    raw = ' '.join((message.text or '').split()).strip()
    if not raw or not 3 <= len(raw) <= 240:
        return await message.answer('Опишите стабильность и планы текстом от 3 до 240 символов.')
    await state.update_data(stability_note=raw)
    await state.set_state(PartnerState.apply_project)
    await _render_apply_step3(message)


@router.message(PartnerState.apply_project, ~F.text.startswith('/'))
async def partner_apply_project_save(message: Message, state: FSMContext):
    raw = ' '.join((message.text or '').split()).strip()
    if not raw or not 2 <= len(raw) <= 60:
        return await message.answer('Введите название проекта одной строкой от 2 до 60 символов.')
    await state.update_data(project_name=raw)
    await state.set_state(PartnerState.apply_contact)
    await _render_apply_step4(message, message.from_user.username)


@router.callback_query(PartnerState.apply_contact, F.data == 'prt:use_un')
async def partner_apply_use_username(call: CallbackQuery, state: FSMContext):
    username = (call.from_user.username or '').strip()
    if not username:
        return await call.answer('У вашего аккаунта не задан @username. Введите контакт текстом.', show_alert=True)
    await state.update_data(contact=f'@{username}')
    await state.set_state(PartnerState.apply_comment)
    await call.answer()
    await _render_apply_step5(call)


@router.message(PartnerState.apply_contact, ~F.text.startswith('/'))
async def partner_apply_contact_save(message: Message, state: FSMContext):
    raw = (message.text or '').strip()
    link_match = re.fullmatch(r'(?:https?://)?(?:t|telegram)\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?', raw, re.I)
    if link_match:
        raw = '@' + link_match[1]
    if not raw:
        return await message.answer('Пришлите Telegram @username, например @team_lead.')
    if not raw.startswith('@') and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', raw):
        raw = '@' + raw
    if not re.fullmatch(r'@[A-Za-z][A-Za-z0-9_]{3,31}', raw):
        return await message.answer('Нужен корректный Telegram @username (от 5 символов, латиница/цифры/_).')
    await state.update_data(contact=raw)
    await state.set_state(PartnerState.apply_comment)
    await _render_apply_step5(message)


@router.callback_query(PartnerState.apply_comment, F.data == 'prt:skip_comment')
async def partner_apply_skip_comment(call: CallbackQuery, state: FSMContext):
    await state.update_data(comment='')
    await state.set_state(PartnerState.apply_confirm)
    await call.answer()
    await _render_apply_preview(call, await state.get_data())


@router.message(PartnerState.apply_comment, ~F.text.startswith('/'))
async def partner_apply_comment_save(message: Message, state: FSMContext):
    raw = ' '.join((message.text or '').split()).strip()
    if not raw:
        return await message.answer('Напишите комментарий текстом или нажмите «Пропустить →».')
    if len(raw) > 400:
        return await message.answer('Комментарий должен быть не длиннее 400 символов.')
    await state.update_data(comment='' if raw == '-' else raw)
    await state.set_state(PartnerState.apply_confirm)
    await _render_apply_preview(message, await state.get_data())


@router.message(PartnerState.apply_confirm, ~F.text.startswith('/'))
async def partner_apply_confirm_hint(message: Message):
    await message.answer('Нажмите «✅ Отправить заявку» или «✖️ Отмена» под анкетой выше.')


@router.callback_query(PartnerState.apply_confirm, F.data == 'prt:submit')
async def partner_apply_submit(call: CallbackQuery, db: Database, bot: Bot, config: Config, state: FSMContext):
    uid = call.from_user.id
    data = await state.get_data()
    required = ('volume_key', 'traffic_source', 'stability_note', 'project_name', 'contact')
    if any(k not in data for k in required):
        await state.clear()
        return await call.answer('Анкета устарела. Откройте раздел заново.', show_alert=True)
    vol_label, req_pct = VOLUME_TIERS[data['volume_key']]
    timestamp = now()

    def submit(con):
        if con.execute('SELECT 1 FROM partners WHERE user_id=?', (uid,)).fetchone():
            return 'already_partner'
        if con.execute("SELECT 1 FROM partner_applications WHERE user_id=? AND status='new'", (uid,)).fetchone():
            return 'already_pending'
        return con.execute("""INSERT INTO partner_applications
            (user_id,contact,project_name,volume_tier,requested_pct,traffic_source,stability_note,comment,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,'new',?)""",
            (uid, data['contact'], data['project_name'], vol_label, req_pct,
             data['traffic_source'], data['stability_note'], data.get('comment', ''), timestamp)).lastrowid

    res = await db.atomic(submit)
    await state.clear()
    if res == 'already_partner':
        await call.answer()
        return await render_partner_home(call, db, '7')
    if res == 'already_pending':
        await call.answer('Заявка уже на рассмотрении.', show_alert=True)
        return await partner_offer(call, db, state)

    app_id = res
    await call.answer('Заявка отправлена!')
    text = (
        f"✅ <b>Заявка №{app_id} отправлена</b>\n\n"
        f"Проект · <b>{esc(data['project_name'])}</b>\n"
        f"Контакт · <code>{esc(data['contact'])}</code>\n\n"
        "Как только администратор рассмотрит анкету, бот пришлёт уведомление, и откроется личный кабинет."
    )
    rich = (
        f"<h2>Заявка №{app_id} отправлена</h2>"
        + rich_table([('Проект', data['project_name']), ('Контакт', data['contact']), ('Статус', 'На рассмотрении')])
        + '<footer>Мы свяжемся с вами по указанному контакту после проверки анкеты.</footer>'
    )
    await _send_partner_screen(call, text, rich, kb((cb('‹ В профиль', 'profile'),)),
                               rich_markup=kb((cb('‹ В профиль', 'profile'),), (cb('‹ Главная', 'home'),)))

    user_name = (call.from_user.full_name or '').strip() or str(uid)
    admin_facts = [
        ('Пользователь', f'{user_name} ({uid})'),
        ('Контакт', data['contact']),
        ('Проект', data['project_name']),
        ('Заявленный объём', f'{vol_label} (ориентир {req_pct}%)'),
        ('Источник', data['traffic_source']),
        ('Стабильность / планы', data['stability_note']),
        ('Комментарий', data.get('comment') or '—'),
    ]
    admin_text = f"🤝 <b>Новая заявка на партнёрство #{app_id}</b>\n\n" + "\n".join(
        f"{k} · <b>{esc(v)}</b>" for k, v in admin_facts
    )
    admin_rich = f"<h2>🤝 Новая заявка на партнёрство #{app_id}</h2>" + rich_table(admin_facts)
    admin_rows = partner_approve_rows(app_id)
    if data['contact'].startswith('@'):
        admin_rows.append((link(f"💬 Написать {data['contact']}", f"https://t.me/{data['contact'][1:]}"),))
    admin_rows.append((cb('📋 Заявки', 'adm:prt:apps:0'),))
    await _notify_admins_rich_or_plain(bot, config, admin_text, admin_rich, kb(*admin_rows))


def partner_approve_rows(app_id: int) -> list[tuple]:
    """Return shared 70/80/85/90/custom/reject inline rows for partner applications."""
    return [
        (cb('✅ Одобрить · 70%', f'adm:prt:appok:{app_id}:70', style='success'),
         cb('✅ Одобрить · 80%', f'adm:prt:appok:{app_id}:80', style='success')),
        (cb('✅ Одобрить · 85%', f'adm:prt:appok:{app_id}:85', style='success'),
         cb('✅ Одобрить · 90%', f'adm:prt:appok:{app_id}:90', style='success')),
        (cb('✏️ Свой %', f'adm:prt:apppct:{app_id}', style='primary'),
         cb('❌ Отклонить', f'adm:prt:apprej:{app_id}', style='danger')),
    ]


# --- Partner Cabinet Dashboard ---


async def _require_active_partner(target: Message | CallbackQuery, db: Database, state: FSMContext | None = None):
    uid = target.from_user.id
    partner = await _partner_record(db, uid)
    if partner and partner['status'] == 'active':
        return partner
    if state:
        await state.clear()
    if partner:
        msg_text = 'Ваш партнёрский кабинет приостановлен. Для уточнения деталей свяжитесь с менеджером.'
        if isinstance(target, CallbackQuery):
            await target.answer(msg_text, show_alert=True)
        else:
            await target.answer(msg_text)
        return None
    if isinstance(target, CallbackQuery):
        await partner_offer(target, db, state)
    else:
        await target.answer(
            'У вас пока нет активного партнёрского кабинета. Откройте «👤 Профиль» → «🤝 Сотрудничество», чтобы подать заявку.',
            reply_markup=kb((cb('🤝 Сотрудничество', 'prt:offer', style='primary'),)),
        )
    return None


@router.message(Command('partner'))
async def partner_command(message: Message, db: Database, state: FSMContext):
    await state.clear()
    partner = await _partner_record(db, message.from_user.id)
    if partner and partner['status'] == 'active':
        return await render_partner_home(message, db, '7')
    if partner:
        return await message.answer('Ваш партнёрский кабинет приостановлен.')
    if not await partners_visible(db):
        return await message.answer('Раздел сотрудничества временно недоступен.')
    await message.answer(
        '🤝 <b>Партнёрская программа</b>\n\nНажмите кнопку ниже, чтобы посмотреть условия и подать заявку:',
        reply_markup=kb((cb('🤝 Сотрудничество', 'prt:offer', style='primary'),)),
    )


def _period_buttons(route_prefix: str, active_period: str, suffix: str = '') -> tuple:
    return tuple(
        cb(label, f'{route_prefix}:{key}{suffix}', style='primary' if key == active_period else None)
        for key, label in PARTNER_PERIODS.items()
    )


async def render_partner_home(target: Message | CallbackQuery, db: Database, period: str = '7'):
    uid = target.from_user.id
    partner = await _partner_record(db, uid)
    if not partner or partner['status'] != 'active':
        return
    cfg = await partner_settings(db)
    star_usd = _usd_from_str(cfg, 'partner_star_usd', float(DEFAULT_SETTINGS['partner_star_usd']))
    usd_rub = _usd_from_str(cfg, 'partner_usd_rub', float(DEFAULT_SETTINGS['partner_usd_rub']))
    hold_days = cfg['partner_stars_hold_days']
    days = _period_days(period)
    stats = await partner_dashboard_stats(db, uid, days)
    bal = await partner_balance(db, uid)
    channels = await partner_channels_list(db, uid)

    applicants = stats['applicants']
    period_eq_rub = stats['partner_rub'] + stats['partner_stars'] * star_usd * usd_rub
    epc = f"{fmt_money(period_eq_rub / applicants)} ₽" if applicants else '—'
    share = partner['share_pct']
    cohort_buyers = stats['cohort_buyers']
    orders_detail = f"{fmt_rub(stats['orders'])} ({fmt_rub(stats['buyers'])} пок.)"
    if stats['repeat_orders']:
        orders_detail += f" · +{fmt_rub(stats['repeat_orders'])} повт."

    funnel_rows = [
        ('Заявки (уникальные)', f"{fmt_rub(applicants)}"),
        ('Отправлено приветок', f"{fmt_rub(stats['delivered'])} · {_conversion(stats['delivered'], applicants)}"),
        ('Запустили бота (/start)', f"{fmt_rub(stats['started'])} · {_conversion(stats['started'], applicants)}"),
        ('Купили из заявок', f"{fmt_rub(cohort_buyers)} · {_conversion(cohort_buyers, applicants)}"),
        ('Оплачено заказов', orders_detail),
        ('Доход с 1 заявки (ваш)', epc),
    ]
    fin_rows = [
        ('СБП / Крипта (Net)', f"{fmt_money(stats['rub_net'])} ₽"),
        (f'Ваша доля ₽ ({share}%)', f"{fmt_money(stats['partner_rub'])} ₽"),
        ('Stars (Gross)', f"{fmt_rub(stats['stars_gross'])} ⭐"),
        (f'Ваша доля ⭐ ({share}%)', f"{fmt_rub(stats['partner_stars'])} ⭐ ({_stars_usd_text(stats['partner_stars'], star_usd)})"),
    ]
    if stats['avg_check_rub'] is not None:
        fin_rows.append(('Средний чек заказа', f"~{fmt_money(stats['avg_check_rub'])} ₽"))
    if stats['refunded_orders']:
        fin_rows.append((
            'Возвраты за период',
            f"{fmt_rub(stats['refunded_orders'])} шт. · −{fmt_money(stats['refunded_rub'])} ₽ · −{fmt_rub(stats['refunded_stars'])} ⭐",
        ))
    bal_rows = [
        ('Доступно ₽', f"{fmt_money(bal['available_rub'])} ₽"),
        ('Доступно ⭐', f"{fmt_rub(bal['available_stars'])} ⭐ ({_stars_usd_text(bal['available_stars'], star_usd)})"),
        (f'Stars в холде ({hold_days} д.)', f"{fmt_rub(bal['hold_stars'])} ⭐ ({_stars_usd_text(bal['hold_stars'], star_usd)})"),
        ('Выплачено всего', f"{fmt_money(bal['paid_rub'])} ₽ · {fmt_rub(bal['paid_stars'])} ⭐"),
    ]
    if bal['hold_rub']:
        bal_rows.insert(1, ('Рубли в холде', f"{fmt_money(bal['hold_rub'])} ₽"))
    if bal.get('next_unlock_at'):
        bal_rows.insert(-1, ('Ближайшая разблокировка', display_date(bal['next_unlock_at'])))
    if bal['open_request']:
        bal_rows.append(('Статус запроса', '⏳ Открыт запрос на выплату'))

    title = esc(partner['project_name'])
    p_title = PARTNER_PERIOD_TITLES[period]
    text = (
        f"📊 <b>Кабинет партнёра · {title}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Ставка: <b>{share}%</b> · Каналов: <b>{len(channels)}</b> · Период: <b>{p_title}</b>\n\n"
        "<b>Воронка по вашим каналам</b>\n" + "\n".join(f"{k} · <b>{v}</b>" for k, v in funnel_rows) + "\n\n"
        "<b>Финансы за период (Net)</b>\n" + "\n".join(f"{k} · <b>{v}</b>" for k, v in fin_rows) + "\n\n"
        "<b>Баланс к выплате (всё время)</b>\n" + "\n".join(f"{k} · <b>{v}</b>" for k, v in bal_rows) + "\n\n"
        "<i>Оплаты считаются по дате платежа, заявки — по дате вступления. Возвраты исключены.</i>"
    )
    rich = (
        f"<h2>📊 Кабинет партнёра · {title}</h2>"
        f"<p>Ставка: <b>{share}%</b> · Подключено каналов: <b>{len(channels)}</b> · Период: <b>{p_title}</b></p>"
        "<h3>Воронка по вашим каналам</h3>" + rich_table(funnel_rows)
        + "<h3>Финансы за период (Net)</h3>" + rich_table(fin_rows)
        + "<h3>Баланс к выплате (всё время)</h3>" + rich_table(bal_rows)
        + "<footer>Оплаты считаются по дате платежа, заявки — по дате вступления. Возвраты вычитаются автоматически.</footer>"
    )
    rows = [
        _period_buttons('prt:home', period),
        (cb(f'📢 Мои каналы ({len(channels)})', 'prt:channels'),
         cb('📦 Продажи товаров', f'prt:products:{period}:0')),
        (cb('➕ Подключить канал', 'prt:addch', style='success'),),
        (cb('💸 Запросить выплату', 'prt:payout'), cb('💬 Написать менеджеру', 'prt:msg')),
    ]
    await _send_partner_screen(
        target, text, rich,
        markup=kb(*rows, (cb('‹ В профиль', 'profile'),)),
        rich_markup=kb(*rows, (cb('‹ Главное меню', 'home'),)),
    )


@router.callback_query(F.data.regexp(r'^prt:home(?::(1|7|30|all))?$'))
async def partner_home_cb(call: CallbackQuery, db: Database, state: FSMContext):
    await state.clear()
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    await call.answer()
    period = call.data.split(':')[2] if call.data.count(':') == 2 else '7'
    await render_partner_home(call, db, period)


@router.callback_query(F.data.regexp(r'^prt:products:(1|7|30|all):[0-9]{1,6}$'))
async def partner_products_cb(call: CallbackQuery, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    _, _, period, raw_page = call.data.split(':')
    page = int(raw_page)
    items = await partner_product_sales(db, partner['user_id'], _period_days(period), PAGE_SIZE + 1, page * PAGE_SIZE)
    facts = [
        (item['title'][:70],
         f"{item['sales']} шт. · {fmt_money(item['partner_rub'])} ₽ · {fmt_rub(item['partner_stars'])} ⭐")
        for item in items[:PAGE_SIZE]
    ]
    p_title = PARTNER_PERIOD_TITLES[period]
    heading = f"📦 Продажи товаров · {p_title}"
    empty = 'За этот период продаж ещё не было.'
    text = f"<b>{heading}</b>\n\n" + ("\n".join(f"{esc(k)} · <b>{v}</b>" for k, v in facts) or empty)
    rich = (
        f"<h2>{heading}</h2>"
        + (rich_table(facts) if facts else f"<p>{empty}</p>")
        + f"<footer>Показана ваша доля ({partner['share_pct']}% от Net и Stars). Возвраты исключены.</footer>"
    )
    rows = [
        _period_buttons('prt:products', period, ':0'),
        pager(f'prt:products:{period}', page, len(items) > PAGE_SIZE),
        (cb('◀️ В кабинет', f'prt:home:{period}'),),
    ]
    await call.answer()
    await _send_partner_screen(call, text, rich, kb(*rows), rich_markup=kb(*rows))


# --- Partner Channel Binding & Channel Card ---


_CH_PAGE_SIZE = 6


async def _render_partner_channels(target: Message | CallbackQuery, db: Database, partner_id: int, page: int = 0):
    channels = await partner_channels_list(db, partner_id)
    total_pages = max(1, (len(channels) + _CH_PAGE_SIZE - 1) // _CH_PAGE_SIZE)
    page = min(page, total_pages - 1)
    page_channels = channels[page * _CH_PAGE_SIZE:(page + 1) * _CH_PAGE_SIZE]
    rows = []
    facts = []
    for ch in page_channels:
        status_icon = '🟢' if ch['enabled'] and ch['is_admin'] and ch['can_invite'] else '⚠️' if not ch['is_admin'] or not ch['can_invite'] else '⏸'
        title = ch['title'] or str(ch['chat_id'])
        rows.append((cb(f"{status_icon} {title[:36]}", f"prt:ch:{ch['chat_id']}"),))
        facts.append((
            title[:36],
            f"{fmt_rub(ch['applicants'])} заяв. · {fmt_rub(ch['started'])} /start · {fmt_rub(ch['paid_orders'])} опл. · "
            f"{fmt_money(ch['partner_rub'])} ₽ · {fmt_rub(ch['partner_stars'])} ⭐",
        ))
    nav_pager = pager('prt:channels', page, (page + 1) * _CH_PAGE_SIZE < len(channels))
    if nav_pager:
        rows.append(tuple(nav_pager))
    rows.append((cb('➕ Подключить канал', 'prt:addch', style='success'),))
    rows.append((cb('◀️ В кабинет', 'prt:home'),))
    empty = 'У вас пока нет подключённых каналов. Добавьте бота администратором в ваш канал и нажмите «Подключить канал».'
    subtitle = f"Каналов: {len(channels)} · Страница {page + 1} из {total_pages}" if total_pages > 1 else ''
    text = (
        "📢 <b>Мои каналы</b>"
        + (f"\n{subtitle}" if subtitle else '')
        + "\n\n"
        + ("\n".join(f"{esc(k)} · <b>{v}</b>" for k, v in facts) or empty)
    )
    if facts:
        text += "\n\n<i>Нажмите на канал ниже, чтобы открыть воронку и настройки приветствия.</i>"
    rich = (
        "<h2>📢 Мои каналы</h2>"
        + (f"<p>Каналов: <b>{len(channels)}</b> · Страница {page + 1} из {total_pages}</p>" if subtitle else '')
        + (rich_table(facts) if facts else f"<p>{empty}</p>")
        + ("<footer>Нажмите на канал ниже, чтобы открыть воронку и настройки приветствия.</footer>" if facts else '')
    )
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows))


async def _render_partner_channel_card(target: Message | CallbackQuery, db: Database, partner: dict, channel: dict):
    chat_id = channel['chat_id']
    pid = partner['user_id']
    available = bool(channel['is_admin'] and channel['can_invite'])
    enabled = bool(channel['enabled'])
    auto = bool(channel['auto_approve'])
    global_row = await db.setting('greeting_enabled')
    global_on = (global_row or {}).get('value') == '1'

    funnel = await acquisition_summary(db, None, chat_id, partner_id=pid)
    products = await product_sales(db, None, PAGE_SIZE, 0, chat_id=chat_id, partner_id=pid)
    sold_only = [item for item in products if item['sales'] > 0]
    status_text = '🟢 Работает' if (enabled and available and global_on) else '⚠️ Нужны права приглашения' if not available else '⏸ На паузе'
    facts = [
        ('ID канала', f'{chat_id}'),
        ('Статус бота', status_text),
        ('Приветствие', 'Включено' if enabled else 'Выключено'),
        ('Автоодобрение', 'Включено' if auto else 'Выключено'),
        ('Заявки (уникальные)', fmt_rub(funnel['applicants'])),
        ('Приветок доставлено', f"{fmt_rub(funnel['delivered'])} · {_conversion(funnel['delivered'], funnel['applicants'])}"),
        ('Запустили бота', f"{fmt_rub(funnel['started'])} · {_conversion(funnel['started'], funnel['applicants'])}"),
        ('Оплат (покупателей)', fmt_rub(funnel['buyers'])),
    ]
    prod_facts = [(item['title'][:55], f"{fmt_rub(item['sales'])} оплачено") for item in sold_only]
    title = esc(channel['title'] or f'Канал {chat_id}')
    text = (
        f"📢 <b>{title}</b>\n\n"
        + "\n".join(f"{k} · <b>{esc(str(v))}</b>" for k, v in facts)
        + "\n\n<b>Продажи товаров из канала · Всё время</b>\n"
        + ("\n".join(f"{esc(k)} · <b>{v}</b>" for k, v in prod_facts) or 'По этому каналу пока нет оплат.')
    )
    if not global_on:
        text += '\n\n⚠️ <i>Общий режим приветствия временно выключен администратором.</i>'
    rich = (
        f"<h2>📢 {title}</h2>" + rich_table(facts)
        + "<h3>Продажи по товарам · Всё время</h3>"
        + (rich_table(prod_facts) if prod_facts else '<p>По этому каналу пока нет оплат.</p>')
        + ("<footer>⚠️ Общий режим приветствия временно выключен администратором.</footer>" if not global_on else '')
    )
    rows = [
        (cb('⏸ Пауза приветки' if enabled else '▶️ Включить приветку',
            f'prt:chset:{chat_id}:enabled:{int(not enabled)}',
            style='danger' if enabled else 'success'),),
        (cb('Автоодобрение: Вкл' if auto else 'Автоодобрение: Выкл',
            f'prt:chset:{chat_id}:auto_approve:{int(not auto)}'),),
        (cb('🔄 Проверить права', f'prt:chcheck:{chat_id}'), cb('◀️ Мои каналы', 'prt:channels')),
    ]
    await _send_partner_screen(target, text, rich, kb(*rows), rich_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^prt:channels(?::([0-9]{1,5}))?$'))
async def partner_channels_cb(call: CallbackQuery, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    await call.answer()
    page = int(call.data.rsplit(':', 1)[1]) if call.data.count(':') == 2 else 0
    await _render_partner_channels(call, db, partner['user_id'], page=page)


@router.callback_query(F.data.regexp(r'^prt:ch:-[0-9]{1,16}$'))
async def partner_channel_cb(call: CallbackQuery, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    chat_id = int(call.data.rsplit(':', 1)[1])
    ch = await db.read("SELECT * FROM welcome_channels WHERE chat_id=? AND partner_id=? AND owner_type='partner'",
                       (chat_id, partner['user_id']))
    if not ch:
        return await call.answer('Канал не найден в вашем списке.', show_alert=True)
    await call.answer()
    await _render_partner_channel_card(call, db, partner, ch)


@router.callback_query(F.data.regexp(r'^prt:chset:-[0-9]{1,16}:(enabled|auto_approve):[01]$'))
async def partner_channel_toggle(call: CallbackQuery, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    _, _, raw_id, field, raw_val = call.data.split(':')
    chat_id, val = int(raw_id), int(raw_val)
    ch = await db.read("SELECT * FROM welcome_channels WHERE chat_id=? AND partner_id=? AND owner_type='partner'",
                       (chat_id, partner['user_id']))
    if not ch:
        return await call.answer('Канал не найден в вашем списке.', show_alert=True)
    if val == 1 and (not ch['is_admin'] or not ch['can_invite'] or await db.paid_channel(chat_id)):
        return await call.answer('Проверьте права бота в канале (нужно право приглашать пользователей).', show_alert=True)
    await db.execute(f"UPDATE welcome_channels SET {field}=? WHERE chat_id=? AND partner_id=? AND owner_type='partner'",
                     (val, chat_id, partner['user_id']))
    await db.audit(partner['user_id'], 'partner_channel_toggle', f'{chat_id}:{field}={val}')
    await call.answer('Настройка сохранена.')
    await _render_partner_channel_card(call, db, partner, {**ch, field: val})


@router.callback_query(F.data.regexp(r'^prt:chcheck:-[0-9]{1,16}$'))
async def partner_channel_check(call: CallbackQuery, bot: Bot, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    chat_id = int(call.data.rsplit(':', 1)[1])
    ch = await db.read("SELECT * FROM welcome_channels WHERE chat_id=? AND partner_id=? AND owner_type='partner'",
                       (chat_id, partner['user_id']))
    if not ch:
        return await call.answer('Канал не найден в вашем списке.', show_alert=True)
    try:
        chat = await bot.get_chat(chat_id, request_timeout=5)
        bot_member = await bot.get_chat_member(chat_id, bot.id, request_timeout=5)
    except (TelegramAPIError, TimeoutError):
        return await call.answer('Telegram не подтвердил доступ к каналу. Проверьте права бота.', show_alert=True)
    is_admin = bot_member.status == 'administrator'
    can_invite = bool(getattr(bot_member, 'can_invite_users', False))
    await db.execute(
        "UPDATE welcome_channels SET title=?,is_admin=?,can_invite=?,rights_at=? WHERE chat_id=? AND partner_id=?",
        (chat.title or ch['title'], int(is_admin), int(can_invite), int(datetime.now(timezone.utc).timestamp()),
         chat_id, partner['user_id']),
    )
    updated = await db.read('SELECT * FROM welcome_channels WHERE chat_id=?', (chat_id,))
    await call.answer('Права обновлены.' if is_admin and can_invite else 'Боту нужны права приглашать пользователей.',
                      show_alert=not (is_admin and can_invite))
    await _render_partner_channel_card(call, db, partner, updated)


@router.callback_query(F.data == 'prt:addch')
async def partner_add_channel_start(call: CallbackQuery, bot: Bot, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    bot_info = await bot.get_me()
    uname = f'@{bot_info.username}' if bot_info.username else 'бота'
    await state.set_state(PartnerState.add_channel)
    await call.answer()
    text = (
        "➕ <b>Подключение канала</b>\n\n"
        f"1. Добавьте {esc(uname)} в ваш канал как администратора с правом «Приглашать пользователей».\n"
        "2. Включите в канале вход по заявкам.\n"
        "3. Перешлите любой пост из этого канала сюда (или отправьте числовой ID, например <code>-1001234567890</code>).\n\n"
        "Для отмены: /cancel"
    )
    rich = (
        "<h2>➕ Подключение канала</h2>"
        + rich_paragraphs(
            f"1. Добавьте {esc(uname)} администратором с правом <b>«Приглашать пользователей»</b>.\n"
            "2. Включите в канале приём по заявкам.\n"
            "3. Перешлите сюда любой пост из этого канала или отправьте его числовой ID."
        )
        + "<footer>Бот проверит права администратора и начнёт учёт заявок и оплат на ваш кабинет.</footer>"
    )
    await _send_partner_screen(call, text, rich, kb((cb('‹ В кабинет', 'prt:home'),)),
                               rich_markup=kb((cb('‹ В кабинет', 'prt:home'),)), edit_rich=False)


async def bind_partner_channel(bot: Bot, db: Database, partner_id: int, chat_id: int) -> dict:
    """Validate all 4 anti-hijack ownership & permission checks and bind channel to partner."""
    if await db.paid_channel(chat_id):
        raise ValueError('Этот канал используется сервисом для платного доступа.')
    existing = await db.read('SELECT owner_type, partner_id FROM welcome_channels WHERE chat_id=?', (chat_id,))
    if existing:
        if existing['owner_type'] == 'owner':
            raise ValueError('Этот канал уже закреплён за сервисом и недоступен для подключения.')
        if existing['partner_id'] not in (None, partner_id):
            raise ValueError('Этот канал уже подключён к другому партнёру.')
    try:
        chat = await bot.get_chat(chat_id, request_timeout=5)
        bot_member = await bot.get_chat_member(chat_id, bot.id, request_timeout=5)
        user_member = await bot.get_chat_member(chat_id, partner_id, request_timeout=5)
    except (TelegramAPIError, TimeoutError):
        raise ValueError('Не удалось проверить канал в Telegram. Убедитесь, что бот добавлен в канал и попробуйте снова.')
    if chat.type not in WELCOME_CHAT_TYPES:
        raise ValueError('Подключить можно только Telegram-канал или супергруппу.')
    if bot_member.status != 'administrator' or not getattr(bot_member, 'can_invite_users', False):
        raise ValueError('Боту нужны права администратора с разрешением «Приглашать пользователей».')
    if user_member.status not in ('creator', 'administrator'):
        raise ValueError('Подключать канал может только его владелец или администратор.')

    timestamp_unix = int(datetime.now(timezone.utc).timestamp())
    title = (chat.title or '').strip()

    def bind(con):
        if con.execute(PAID_CHANNEL_SQL, (chat_id, chat_id, chat_id, f'%,{chat_id},%', chat_id)).fetchone():
            raise ValueError('Этот канал используется сервисом для платного доступа.')
        if not con.execute("SELECT 1 FROM partners WHERE user_id=? AND status='active'", (partner_id,)).fetchone():
            raise ValueError('Кабинет партнёра приостановлен.')
        cur = con.execute('SELECT owner_type, partner_id FROM welcome_channels WHERE chat_id=?', (chat_id,)).fetchone()
        if cur:
            if cur['owner_type'] == 'owner' or cur['partner_id'] not in (None, partner_id):
                return None
            return con.execute(
                """UPDATE welcome_channels SET title=?,is_admin=1,can_invite=1,enabled=1,
                   owner_type='partner',partner_id=?,rights_at=? WHERE chat_id=? RETURNING *""",
                (title, partner_id, timestamp_unix, chat_id),
            ).fetchone()
        return con.execute(
            """INSERT INTO welcome_channels
               (chat_id,title,is_admin,can_invite,enabled,auto_approve,rights_at,owner_type,partner_id)
               VALUES(?,?,1,1,1,0,?,'partner',?) RETURNING *""",
            (chat_id, title, timestamp_unix, partner_id),
        ).fetchone()

    row = await db.atomic(bind)
    if not row:
        raise ValueError('Канал уже закреплён за сервисом или другим партнёром.')
    await db.audit(partner_id, 'partner_add_channel', str(chat_id))
    return dict(row)


@router.message(PartnerState.add_channel, ~F.text.startswith('/'))
@router.message(PartnerState.add_channel, F.forward_origin)
async def partner_add_channel_save(message: Message, state: FSMContext, bot: Bot, db: Database):
    partner = await _require_active_partner(message, db, state)
    if not partner:
        return
    origin = getattr(message, 'forward_origin', None)
    try:
        chat_id = origin.chat.id if isinstance(origin, MessageOriginChannel) else int((message.text or '').strip())
        if not -(2 ** 52) < chat_id < 0:
            raise ValueError
    except ValueError:
        return await message.answer('Перешлите исходный пост из канала или укажите отрицательный числовой ID (-100...).')
    try:
        channel = await bind_partner_channel(bot, db, partner['user_id'], chat_id)
    except ValueError as exc:
        return await message.answer(esc(exc), reply_markup=kb((cb('‹ Отмена', 'prt:home'),)))
    await state.clear()
    await _render_partner_channel_card(message, db, partner, channel)


# --- Payout Request & Anonymous Manager Messaging ---


def _payout_request_error(bal: dict, cfg: dict) -> str:
    if bal['open_request']:
        return 'У вас уже есть открытый запрос на выплату. Менеджер свяжется с вами.'
    star_usd = _usd_from_str(cfg, 'partner_star_usd', float(DEFAULT_SETTINGS['partner_star_usd']))
    usd_rub = _usd_from_str(cfg, 'partner_usd_rub', float(DEFAULT_SETTINGS['partner_usd_rub']))
    min_rub = float(cfg.get('partner_min_payout_rub') or DEFAULT_SETTINGS['partner_min_payout_rub'])
    avail_eq_rub = bal['available_rub'] + bal['available_stars'] * star_usd * usd_rub
    if avail_eq_rub <= 0 or avail_eq_rub + 1e-6 < min_rub:
        note = (f"Доступно к выплате: {fmt_money(bal['available_rub'])} ₽ и {fmt_rub(bal['available_stars'])} ⭐. "
                f"Минимальный порог запроса: {fmt_rub(min_rub)} ₽.")
        if bal.get('hold_rub'):
            note += f" В холде · {fmt_money(bal['hold_rub'])} ₽."
        return note
    return ''


@router.callback_query(F.data == 'prt:payout')
async def partner_payout_start(call: CallbackQuery, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    bal = await partner_balance(db, partner['user_id'])
    cfg = await partner_settings(db)
    if error := _payout_request_error(bal, cfg):
        return await call.answer(error, show_alert=True)
    star_usd = _usd_from_str(cfg, 'partner_star_usd', 0.013)
    await state.set_state(PartnerState.payout_note)
    await call.answer()
    text = (
        "💸 <b>Запрос на выплату</b>\n\n"
        f"Доступно: <b>{fmt_money(bal['available_rub'])} ₽</b> и <b>{fmt_rub(bal['available_stars'])} ⭐</b> "
        f"({_stars_usd_text(bal['available_stars'], star_usd)})\n\n"
        "Пришлите реквизиты или комментарий для выплаты (например, адрес USDT TRC20 / TON или карту) "
        "либо нажмите кнопку ниже, чтобы отправить запрос без комментария:"
    )
    rich = (
        "<h2>💸 Запрос на выплату</h2>"
        + rich_table([
            ('Доступно ₽', f"{fmt_money(bal['available_rub'])} ₽"),
            ('Доступно ⭐', f"{fmt_rub(bal['available_stars'])} ⭐ ({_stars_usd_text(bal['available_stars'], star_usd)})"),
        ])
        + "<p>Пришлите реквизиты (USDT TRC20 / TON / карту) или нажмите кнопку ниже, чтобы отправить запрос без комментария.</p>"
    )
    rows = ((cb('Отправить запрос без комментария', 'prt:payout:send', style='success'),),
            (cb('‹ В кабинет', 'prt:home'),))
    await _send_partner_screen(call, text, rich, kb(*rows), rich_markup=kb(*rows), edit_rich=False)


async def _submit_payout_request(target: Message | CallbackQuery, bot: Bot, db: Database, config: Config,
                                 partner: dict, wallet_note: str):
    uid = partner['user_id']
    timestamp = now()

    def create(con):
        if not con.execute("SELECT 1 FROM partners WHERE user_id=? AND status='active'", (uid,)).fetchone():
            raise ValueError('Кабинет партнёра приостановлен.')
        bal = partner_balance_con(con, uid, timestamp)
        cfg = {row['key']: row['value'] for row in con.execute("SELECT key,value FROM settings WHERE key GLOB 'partner_*'")}
        if error := _payout_request_error(bal, cfg):
            raise ValueError(error)
        req_id = con.execute("""INSERT INTO partner_payout_requests
            (partner_id,requested_rub,requested_stars,wallet_note,status,created_at) VALUES(?,?,?,?,'open',?)""",
            (uid, max(0, bal['available_rub']), max(0, bal['available_stars']), wallet_note, timestamp)).lastrowid
        return req_id, bal, cfg

    req_id, bal, cfg = await db.atomic(create)
    star_usd = _usd_from_str(cfg, 'partner_star_usd', 0.013)
    facts = [
        ('Партнёр', f"{partner['project_name']} ({partner['contact'] or uid})"),
        ('Доступно ₽', f"{fmt_money(bal['available_rub'])} ₽"),
        ('Доступно ⭐', f"{fmt_rub(bal['available_stars'])} ⭐ ({_stars_usd_text(bal['available_stars'], star_usd)})"),
        ('Комментарий', wallet_note or '—'),
    ]
    admin_text = f"💸 <b>Запрос выплаты #{req_id}</b>\n\n" + "\n".join(f"{k} · <b>{esc(v)}</b>" for k, v in facts)
    admin_rich = f"<h2>💸 Запрос выплаты #{req_id}</h2>" + rich_table(facts)
    rows = [
        (cb('✅ Отметить выплату', f'adm:prt:pay:{uid}:{req_id}', style='success'),
         cb('👤 Карточка партнёра', f'adm:prt:card:{uid}:7')),
    ]
    if (partner.get('contact') or '').startswith('@'):
        rows.append((link(f"💬 Написать {partner['contact']}", f"https://t.me/{partner['contact'][1:]}"),))
    await _notify_admins_rich_or_plain(bot, config, admin_text, admin_rich, kb(*rows))
    return req_id


@router.callback_query(PartnerState.payout_note, F.data == 'prt:payout:send')
async def partner_payout_send_plain(call: CallbackQuery, bot: Bot, db: Database, config: Config, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    await state.clear()
    try:
        await _submit_payout_request(call, bot, db, config, partner, '')
    except ValueError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    await call.answer('Запрос отправлен!')
    await render_partner_home(call, db, '7')


@router.message(PartnerState.payout_note, ~F.text.startswith('/'))
async def partner_payout_send_note(message: Message, bot: Bot, db: Database, config: Config, state: FSMContext):
    partner = await _require_active_partner(message, db, state)
    if not partner:
        return
    note = ' '.join((message.text or '').split()).strip()
    if not note or len(note) > 200:
        return await message.answer('Пришлите реквизиты или комментарий текстом до 200 символов.')
    await state.clear()
    try:
        req_id = await _submit_payout_request(message, bot, db, config, partner, note)
    except ValueError as exc:
        return await message.answer(esc(exc), reply_markup=kb((cb('◀️ В кабинет', 'prt:home'),)))
    await message.answer(
        f"✅ Запрос на выплату №{req_id} отправлен менеджеру.",
        reply_markup=kb((cb('◀️ В кабинет', 'prt:home'),)),
    )


@router.callback_query(F.data == 'prt:msg')
async def partner_msg_start(call: CallbackQuery, db: Database, state: FSMContext):
    partner = await _require_active_partner(call, db, state)
    if not partner:
        return
    await state.set_state(PartnerState.manager_message)
    await call.answer()
    text = (
        "💬 <b>Сообщение менеджеру</b>\n\n"
        "Напишите ваш вопрос или обращение одним сообщением (до 1500 символов). "
        "Ответ придёт прямо сюда в бота. Отмена: /cancel"
    )
    await _send_partner_screen(call, text, f"<h2>💬 Сообщение менеджеру</h2>{rich_paragraphs('Напишите вопрос одним сообщением (до 1500 символов). Ответ придёт в этот чат.')}",
                               kb((cb('‹ В кабинет', 'prt:home'),)),
                               rich_markup=kb((cb('‹ В кабинет', 'prt:home'),)), edit_rich=False)


@router.message(PartnerState.manager_message, ~F.text.startswith('/'))
async def partner_msg_send(message: Message, bot: Bot, db: Database, config: Config, state: FSMContext):
    partner = await _require_active_partner(message, db, state)
    if not partner:
        return
    body = (message.text or '').strip()
    if not body or len(body) > 1500:
        return await message.answer('Напишите сообщение текстом до 1500 символов.')
    ticket_id = await db.atomic(
        lambda con: con.execute(
            'INSERT INTO partner_tickets(partner_id,body,created_at) VALUES(?,?,?)',
            (partner['user_id'], body, now()),
        ).lastrowid
    )
    await state.clear()
    facts = [
        ('Партнёр', f"{partner['project_name']} ({partner['contact'] or partner['user_id']})"),
        ('Сообщение', body[:1500]),
    ]
    admin_text = f"💬 <b>Сообщение от партнёра #{ticket_id}</b>\n\n" + "\n".join(f"{k}: {esc(v)}" for k, v in facts)
    admin_rich = f"<h2>💬 Сообщение от партнёра #{ticket_id}</h2>" + rich_table(facts)
    await _notify_admins_rich_or_plain(
        bot, config, admin_text, admin_rich,
        kb((cb('💬 Ответить через бота', f"adm:prt:reply:{ticket_id}", style='primary'),
            cb('👤 Карточка партнёра', f"adm:prt:card:{partner['user_id']}:7"))),
    )
    await message.answer(
        f"✅ Сообщение №{ticket_id} передано менеджеру. Ответ придёт в этот чат.",
        reply_markup=kb((cb('◀️ В кабинет', 'prt:home'),)),
    )
