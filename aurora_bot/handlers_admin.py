"""Owner-only in-chat admin console; every mutating route is authorization-gated."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from functools import partial, wraps
import json
import logging
import re
import sqlite3
from time import monotonic
from types import SimpleNamespace

from aiogram import Router, Bot, F
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.filters import Command, Filter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import CallbackQuery, InputRichMessage, Message, MessageOriginChannel
from aiohttp import ClientError

from .admin_ui import GRANT_STATUS, ORDER_STATUS, PAGE_SIZE, PROVIDERS, form_nav, order_amount, pager, screen, short_date
from .alerts import dispatch_whale_alerts, safe_send
from .pushes import (
    AUDIENCE_LABELS, PROMO_PUSH_ELIGIBLE_SQL, build_review_push, int_setting, parse_push_discount, prepare_promo_push,
    push_settings, resolve_shared_promo, safe_send_media, safe_send_push_text,
    send_promo_push_to_user, send_review_push_to_user,
)
from .analytics import (
    CAMPAIGNS, CAMPAIGN_WINDOW_DAYS, TOUCH_WINDOW_DAYS, acquisition_summary, audience_health_summary,
    behavior_insights_report, campaign_summary, checkout_summary, cohort_behavior_summary, hot_abandoners_sql, is_blocked_sql,
    is_permanent_delivery_error, mark_permanent_delivery_block, net_revenue_sql, owner_pnl_summary,
    payment_breakdown, payment_methods_funnel, product_sales, report_cutoff, request_cutoff, revenue_rates,
    screen_views_summary, storefront_conversion_summary, tariff_deep_dive, tariff_preview_views_report,
    tariff_views_report, users_origin_summary, via_greeting_sql,
)
from .stars_analytics import cohort_unit_economics
from .stars_receivers import StarsReceiverError, StarsReceivers, admin_receiver_label
from .config import Config
from .db import (
    DEFAULT_PROJECT_NAME, DEFAULT_SETTINGS, Database, commercial_order_sql,
    contacts_visible, help_visible, non_test_user_sql, now, partner_settings, reviews_visible,
)
from .experiments import EXPERIMENT_DAYS, VARIANTS, change_experiment
from .fx import fx_source_label, sync_cbr_usd_rub
from .media_export import SCREEN_TITLES, export_project_media
from .micro_offers import MICRO_FIELDS, micro_offer_text, micro_settings
from .owner_reports import (
    ISSUE_LABELS, REQUEST_RATE_RUB, TRAFFIC_DAYS, experiment_results, order_issue_counts, order_issues,
    owner_sales_funnel, traffic_revenue,
)
from .payments import GatewayError, Payments
from .service import (
    MAX_DURATION_DAYS, Shop, ShopError, bind_order_channels, channel_link_conflicts, channels_of,
    ensure_non_partner_channels, parse_date, promo_discount_label, promo_has_discount, tariff_delivery,
    tariff_tier_kind, telegram_links, until, upgrade_config,
)
from .access import AccessManager, delivery_card, validate_sale_channels
from .greetings import inspect_channel
from .storefront import INLINE_LAYOUT, LAYOUT_LABELS, LAYOUT_SETTING, selected_layout
from .ui import (
    MEDIA_TYPES, button_tariff_name, cb, kb, esc, link, duration, fmt_money, fmt_rub, has_product_photo, is_https_url,
    is_menu_navigation_text, product_text, rendered_section, rich_paragraphs, rich_table, send_section, send_text,
    tariff_section, tariff_view_media, validate_section_html,
)
from .handlers_admin_analytics import analytics_extra_router
from .handlers_admin_partners import partner_admin_router
from .handlers_admin_stars import stars_admin_router
from .handlers_admin_journey import journey_admin_router
from .product_analytics import record_tariff_version, sync_catalog_version_positions
from .handlers_user import (
    _send_checkout_screen, _send_profile, refunded_stars, render_help_message, render_home, render_info, render_stats,
    send_review_gallery, show_catalog, successful_stars,
)

log = logging.getLogger(__name__)
router = Router(name='administration')

LUXURY_HUB_PROMO_TEXT = (
    "📢 🎁 <b>Дарим скидку! 💜</b>\n\n"
    "<code>{code}</code> - забирай промокод и наслаждайся 💜🎉😊\n"
    "Промокод активен только сегодня ⏳{ttl_note}\n"
    "Нажимай на кнопочку ниже 🔽"
)


class IsAdmin(Filter):
    async def __call__(self, event, config: Config) -> bool:
        return bool(event.from_user and event.from_user.id in config.admin_ids)


router.message.filter(F.chat.type == 'private', IsAdmin())
router.callback_query.filter(F.message.chat.type == 'private', IsAdmin())
router.include_router(partner_admin_router)
router.include_router(stars_admin_router)
router.include_router(journey_admin_router)
router.include_router(analytics_extra_router)


@router.message.outer_middleware()
@router.callback_query.outer_middleware()
async def clear_admin_form(handler, event, data):
    config = data.get('config')
    user = getattr(event, 'from_user', None)
    if config and user and user.id in config.admin_ids:
        state = data.get('state')
        current_state = (await state.get_state()) if state else None
        in_admin_state = bool(current_state and current_state.startswith(('AdminState:', 'AdminPartnerState:', 'AdminStarsState:')))
        should_clear = False
        if isinstance(event, CallbackQuery):
            cb_data = event.data or ''
            if (cb_data not in ('adm:sendbroadcast', 'adm:rpush:done')
                    and not cb_data.startswith(('adm:newt:back:', 'adm:prt:paybtn:', 'adm:givedays:'))):
                if cb_data.startswith('adm:') or in_admin_state:
                    should_clear = True
        elif isinstance(event, Message):
            if in_admin_state and is_menu_navigation_text(event.text):
                should_clear = True
        if should_clear and state:
            _clear_broadcast_albums(user.id)
            await state.clear()
            data['raw_state'] = None
    return await handler(event, data)


class AdminState(StatesGroup):
    cactus_credit = State()
    delivery_replace = State()
    traffic_invite = State()
    payment_support_reply = State()
    correct_access_link = State()
    tariff_field = State()
    tariff_new = State()
    tariff_media = State()
    section_field = State()
    promo_new = State()
    settings_field = State()
    grant = State()
    extension = State()
    revoke = State()
    lookup_user = State()
    lookup_order = State()
    broadcast = State()
    broadcast_confirm = State()
    greeting_channel = State()
    purchase_links = State()
    crypto_token = State()
    promo_push_field = State()
    micro_offer_field = State()
    review_add = State()
    review_uploaded = State()
    review_caption = State()
    review_push_field = State()


SECTION_NAMES = ['welcome', 'welcome_back', 'join_welcome', 'catalog', 'profile', 'payment', 'help', 'info', 'stats']
MEDIA_ONLY = {'profile', 'payment', 'stats'}
SECTION_TITLES = {
    'welcome': '💜 Приветствие (новый пользователь)',
    'welcome_back': '💜 Приветствие (с возвращением)',
    'join_welcome': '👋 Приветка по заявке в канал',
    'catalog': '🔐 Каталог (описание)',
    'profile': '👤 Профиль / Промокод (баннер)',
    'payment': '💳 Оформление покупки (баннер)',
    'help': '❓ Помощь и FAQ',
    'info': 'ℹ️ Информация о проекте',
    'stats': '📊 Баннер статистики',
}
SECTION_HINTS = {
    'welcome': 'Первое сообщение, когда новый пользователь впервые жмёт /start.',
    'welcome_back': 'Приветствие при повторном /start от уже знакомого пользователя.',
    'join_welcome': 'Сообщение в ЛС сразу после подачи заявки в открытый канал («Приветка»).',
    'catalog': 'Шапка над кнопками тарифов в разделе «🔞 Каталог фуллов».',
    'help': 'Экран «💬 Помощь».',
    'info': 'Экран «💎 О клубе» в главном меню.',
    'profile': 'Только медиа-баннер над личным кабинетом (текст профиля собирается автоматически).',
    'payment': 'Только медиа-баннер на шаге оплаты (сумма и тариф подставляются автоматически).',
    'stats': 'Только медиа-баннер для экрана «🔥 Live-покупки».',
}
_RICH_ENTITY_TYPES = frozenset({
    'bold', 'italic', 'underline', 'strikethrough', 'spoiler',
    'code', 'pre', 'text_link', 'blockquote', 'expandable_blockquote', 'custom_emoji',
})
_RAW_HTML_TAG_RE = re.compile(
    r'</?(?:b|strong|i|em|u|ins|s|strike|del|a|code|pre|blockquote|tg-spoiler|tg-emoji)\b',
    re.IGNORECASE,
)


def _utf16_len(text: str) -> int:
    return len((text or '').encode('utf-16-le')) // 2


def _section_has_media(row: dict | None) -> bool:
    return bool(row and row.get('media_id') and row.get('media_type') in MEDIA_TYPES)


def _extract_media_upload(message: Message) -> tuple[str, str] | None:
    """Extract (file_id, media_type) from photo/video/animation or ('', '') on 'удалить'."""
    if message.photo:
        return message.photo[-1].file_id, 'photo'
    if getattr(message, 'video', None):
        return message.video.file_id, 'video'
    if getattr(message, 'animation', None):
        return message.animation.file_id, 'animation'
    if (message.text or '').strip().lower() == 'удалить':
        return '', ''
    return None


def _tariff_caption_warning(tariff: dict) -> str:
    """Warn admin if product card or preview text exceeds Telegram's 950 UTF-16 caption budget."""
    warnings = []
    if has_product_photo(tariff):
        card_len = _utf16_len(product_text(tariff, tariff['stars']))
        if card_len > 950:
            warnings.append(f'Карточка: {card_len}/950')
    prev_id, prev_type = tariff_view_media(tariff, details=True)
    if prev_id and prev_type in MEDIA_TYPES:
        prev_len = _utf16_len(product_text(tariff, tariff['stars'], details=True))
        if prev_len > 950:
            warnings.append(f'Что внутри: {prev_len}/950')
    if not warnings:
        return ''
    return f"⚠️ Превышен лимит подписи с медиа ({', '.join(warnings)}) — текст уйдёт 2-м сообщением."


def _section_variables_hint(section: str) -> str:
    items = [
        ('<code>{name}</code>', 'имя пользователя'),
        ('<code>{project_name}</code>', 'название проекта'),
    ]
    if section == 'join_welcome':
        items.append(('<code>{channel}</code>', 'название канала заявки'))
    elif section == 'help':
        items.append(('<code>{bot_username}</code>', 'юзернейм бота (для ссылок)'))
    return '\n'.join(f'• {tag} — {desc}' for tag, desc in items)


def _section_length_line(text: str, has_media: bool) -> str:
    length = _utf16_len(text)
    if length > 950:
        status = ('В обычном режиме баннер будет отдельным сообщением'
                  if has_media else 'При добавлении баннера обычный режим покажет его отдельно')
    elif has_media:
        status = '✅ уместится в один пост с баннером (лимит 950)'
    else:
        status = '✅ до 950 (подойдёт и для поста с баннером)'
    return f'📏 Длина: <b>{length} / 950</b> для обычного режима · {status}'


def _extract_section_html(message: Message) -> str:
    """Convert rich Telegram entities to HTML unless the admin explicitly pasted raw HTML tags."""
    text = message.text or ''
    entities = getattr(message, 'entities', None) or []
    if any(getattr(e, 'type', None) in _RICH_ENTITY_TYPES for e in entities) and not _RAW_HTML_TAG_RE.search(text):
        return getattr(message, 'html_text', None) or text
    return text


def _extract_caption_html(message: Message) -> str:
    """Convert rich caption entities to HTML unless raw HTML tags were pasted."""
    text = message.caption or ''
    entities = getattr(message, 'caption_entities', None) or []
    if any(getattr(e, 'type', None) in _RICH_ENTITY_TYPES for e in entities) and not _RAW_HTML_TAG_RE.search(text):
        return getattr(message, 'html_text', None) or text
    return text

FIELD_NAMES = {'title': 'Название', 'description': 'Описание', 'rub': 'Цена в рублях',
               'stars': 'Цена в Stars', 'duration_days': 'Срок (0=бессрочно)',
               'channel_ids': 'Каналы', 'preview_description': 'Что внутри?'}


def home_kb(partner_alerts: int = 0, issues: int = 0):
    prt_label = f'🤝 Партнёры · {partner_alerts}' if partner_alerts else '🤝 Партнёры'
    return kb(
        (cb('📊 Воронка продаж', 'adm:salesflow:1', style='primary'),
         cb(f'⚠️ Что проверить · {issues}', 'adm:issues', style='danger' if issues else None)),
        (cb('📊 Аналитика', 'adm:stats', style='primary'), cb('📈 Воронка заявок', 'adm:funnel:7:0')),
        (cb('💳 Заказы', 'adm:orders'), cb('🔑 Доступы', 'adm:grants')),
        (cb('📦 Товары', 'adm:tariffs'), cb('👥 Пользователи', 'adm:users')),
        (cb('🖼 Загрузить медиа', 'adm:media', style='primary'), cb('📝 Тексты', 'adm:sections')),
        (cb('🎫 Промокоды', 'adm:promos'), cb('📢 Рассылка', 'adm:broadcast')),
        (cb('⭐ Отзывы', 'adm:rpush'), cb('🎁 Автопуши', 'adm:ppush')),
        (cb('⭐ Скрытый микрооффер', 'adm:micro'), cb('🎨 Оформление', 'adm:layout')),
        (cb('💰 Платежи', 'adm:payments'), cb('📋 Журнал', 'adm:audit')),
        (cb('👋 Приветка', 'adm:greetings'), cb(prt_label, 'adm:prt', style='primary' if partner_alerts else None)),
        (cb('🩺 Готовность', 'adm:health'), cb('⚙️ Настройки', 'adm:settings')),
        (cb('📦 Выгрузка базы', 'adm:dbexport'),),
        (cb('🔄 Обновить', 'adm:home'), cb('Закрыть', 'adm:close')),
    )


DELIVERY_CONDITION = """o.status='paid' AND o.refund_requested_at IS NULL AND o.notice_sent=0 AND EXISTS (
    SELECT 1 FROM purchases p WHERE p.order_id=o.id AND (p.expires_at IS NULL OR p.expires_at>?)
)"""


async def sales_summary(db: Database, days: int | None, *, source: str = 'all'):
    cutoff = report_cutoff(days)
    source_filter = (
        'AND partner_id IS NULL' if source == 'owner'
        else 'AND partner_id IS NOT NULL' if source == 'partner'
        else ''
    )
    user_filter = (
        "AND source_kind!='partner'" if source == 'owner'
        else "AND source_kind='partner'" if source == 'partner'
        else ''
    )
    return await db.read(f"""SELECT COUNT(*) AS paid,
        COUNT(DISTINCT user_id) AS buyers,
        COALESCE(SUM(CASE WHEN provider='stars' THEN amount_stars ELSE 0 END),0) AS stars,
        COALESCE(SUM(CASE WHEN provider!='stars' THEN amount_rub ELSE 0 END),0) AS rub,
        (SELECT COUNT(*) FROM users u WHERE u.created_at>=? AND {non_test_user_sql('u')} {user_filter}) AS new_users
        FROM orders o WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL AND o.paid_at>=? {source_filter}""",
        (cutoff, cutoff))


async def admin_home(target: Message | CallbackQuery, db: Database):
    sales = await sales_summary(db, 1)
    requests = await db.owner_acquisition_requests(request_cutoff(1))
    issues = await order_issue_counts(db)
    issue_total = sum(issues.values())
    queue = await db.read(f"""SELECT
        (SELECT COUNT(*) FROM orders WHERE status='review') AS review,
        (SELECT COUNT(*) FROM orders o WHERE {DELIVERY_CONDITION}) AS delivery,
        (SELECT COUNT(*) FROM partner_applications WHERE status='new')
         + (SELECT COUNT(*) FROM partner_payout_requests WHERE status='open')
         + (SELECT COUNT(*) FROM partner_tickets WHERE replied_at IS NULL) AS partner_alerts,
        (SELECT COUNT(*) FROM users) AS users,
        (SELECT value='1' FROM settings WHERE key='greeting_enabled') AS greeting,
        (SELECT value FROM settings WHERE key='support_url') AS support,
        (SELECT value FROM settings WHERE key='contacts_visible') AS contacts_visible,
        (SELECT value FROM settings WHERE key='help_visible') AS help_visible,
        (SELECT value FROM settings WHERE key='project_name') AS name""", (now(),))
    support_status = 'настроена' if is_https_url(queue['support'] or '') else 'не указана'
    if queue['contacts_visible'] == '0':
        support_status = 'скрыта'
    text = (
        f"<b>🛡 {esc(queue['name'] or DEFAULT_PROJECT_NAME)} · Панель управления</b>\n\n"
        f"<b>За последние 24 часа</b>\n"
        f"Продажи · <b>{sales['paid']}</b> · {sales['stars']} ⭐ · {sales['rub']} ₽\n"
        f"Мои заявки · <b>{fmt_rub(requests)}</b>\n"
        f"Добавлены в базу · <b>{sales['new_users']}</b> (всего {queue['users']})\n\n"
        f"<b>Требует внимания</b>\n"
        f"На проверке · <b>{queue['review']}</b> · в очереди выдачи · <b>{queue['delivery']}</b>\n"
        + (f"Ошибки создания счёта · <b>{issues['invoice']}</b>\n" if issues['invoice'] else '')
        + (f"🤝 Заявки / выплаты партнёров · <b>{queue['partner_alerts']}</b>\n" if queue['partner_alerts'] else '')
        + "\n"
        f"👋 Приветка · <b>{'включена' if queue['greeting'] else 'выключена'}</b>\n"
        f"💬 Поддержка · <b>{support_status}</b>\n"
        f"❓ Помощь · <b>{'скрыта' if queue['help_visible'] == '0' else 'открыта'}</b>"
    )
    rich = (f'<h2>{esc(queue["name"] or DEFAULT_PROJECT_NAME)} · Управление</h2>'
            '<h3>За 24 часа</h3>' + rich_table([
                ('Оплачено заказов', sales['paid']),
                ('Выручка', f'{sales["stars"]} ⭐ · {fmt_rub(sales["rub"])} ₽'),
                ('Мои заявки', fmt_rub(requests)),
                ('Добавлены в базу', sales['new_users']),
                ('Всего пользователей', queue['users']),
            ]) + '<h3>Требует внимания</h3>' + rich_table([
                ('На проверке', queue['review']),
                ('В очереди выдачи', queue['delivery']),
                ('Ошибки создания счёта', issues['invoice']),
                ('Партнёрка (заявки/выплаты)', queue['partner_alerts']),
            ]) + (f'<footer>Поддержка {support_status} · Приветка {"вкл." if queue["greeting"] else "выкл."}'
                  f' · Помощь {"скрыта" if queue["help_visible"] == "0" else "открыта"}</footer>'))
    await screen(target, text, reply_markup=home_kb(queue['partner_alerts'], issue_total),
                 rich_html=rich)


@router.message(Command('admin'))
@router.message(F.text.in_({'🛡 Панель управления', '🛡 Админ-панель', 'Панель управления', 'Админ-панель'}))
async def admin_command(message: Message, state: FSMContext, db: Database):
    _clear_broadcast_albums(message.from_user.id)
    await state.clear()
    await admin_home(message, db)


@router.callback_query(F.data.regexp(r'^adm:paysupport:[0-9]{1,18}$'))
async def start_support_reply(call: CallbackQuery, state: FSMContext, db: Database):
    ticket_id = int(call.data.rpartition(':')[2])
    ticket = await db.read('SELECT replied_at FROM payment_support_tickets WHERE id=?', (ticket_id,))
    if not ticket or ticket['replied_at']:
        return await call.answer('Обращение уже обработано или не найдено.', show_alert=True)
    await state.set_state(AdminState.payment_support_reply)
    await state.update_data(ticket_id=ticket_id)
    await call.answer()
    await call.message.answer(f'Напишите ответ на обращение №{ticket_id}.',
                              reply_markup=form_nav('Отменить', 'adm:home'))


@router.message(AdminState.payment_support_reply, ~F.text.startswith('/'))
async def send_support_reply(message: Message, state: FSMContext, db: Database, bot: Bot,
                             stars_receivers: StarsReceivers | None = None):
    body = (message.text or '').strip()
    if not body or _utf16_len(body) > 3000:
        return await message.answer('Напишите ответ текстом до 3000 символов.')
    ticket_id = (await state.get_data())['ticket_id']
    stamp = now()

    def claim(con):
        return con.execute("""UPDATE payment_support_tickets SET replied_at=?
            WHERE id=? AND replied_at IS NULL RETURNING user_id, source_bot_id""", (stamp, ticket_id)).fetchone()

    ticket = await db.atomic(claim)
    if not ticket:
        await state.clear()
        return await message.answer('На обращение уже ответили.')
    delivery_bot = bot
    fallback_bot = None
    source_bot_id = int(ticket['source_bot_id'] or 0) if 'source_bot_id' in ticket.keys() else 0
    if source_bot_id > 0 and stars_receivers is not None:
        try:
            delivery_bot = await stars_receivers.get_bot(source_bot_id)
            fallback_bot = bot
        except StarsReceiverError:
            delivery_bot = bot
    try:
        try:
            await delivery_bot.send_message(ticket['user_id'], f'🛟 Ответ на обращение №{ticket_id}\n\n{body}',
                                            parse_mode=None, request_timeout=5)
        except (TelegramAPIError, TimeoutError):
            if fallback_bot is None:
                raise
            await fallback_bot.send_message(ticket['user_id'], f'🛟 Ответ на обращение №{ticket_id}\n\n{body}',
                                            parse_mode=None, request_timeout=5)
    except (TelegramAPIError, TimeoutError):
        await db.execute('UPDATE payment_support_tickets SET replied_at=NULL WHERE id=? AND replied_at=?',
                         (ticket_id, stamp))
        return await message.answer('Ответ не подтверждён Telegram. Повторите отправку или отмените.')
    await state.clear()
    await message.answer('Ответ отправлен покупателю.')


@router.callback_query(F.data.regexp(r'^adm:fixlink:[0-9]{1,18}$'))
async def start_link_correction(call: CallbackQuery, db: Database, state: FSMContext):
    report_id = int(call.data.rpartition(':')[2])
    report = await db.read("""SELECT p.title,g.chat_id FROM access_link_reports r JOIN grants g ON g.id=r.grant_id
        JOIN purchases p ON p.id=g.purchase_id
        WHERE r.id=? AND r.corrected_at IS NULL AND g.superseded_at IS NULL""", (report_id,))
    if not report:
        return await call.answer('Обращение закрыто или не найдено.', show_alert=True)
    await state.set_state(AdminState.correct_access_link)
    await state.update_data(report_id=report_id)
    await call.answer()
    await call.message.answer(
        f"Пришлите ссылку с заявкой для «{esc(report['title'])}» (<code>{report['chat_id']}</code>). "
        'Она будет выдана только этому покупателю.', reply_markup=form_nav('Отменить', 'adm:home'))


@router.message(AdminState.correct_access_link, ~F.text.startswith('/'))
async def save_link_correction(message: Message, state: FSMContext, db: Database, shop: Shop, bot: Bot):
    try:
        url = private_join_link((message.text or '').strip())
    except ValueError as exc:
        return await message.answer(esc(exc))
    report_id = (await state.get_data())['report_id']

    def save(con):
        report = con.execute("""SELECT g.id AS grant_id,g.user_id,p.title,g.chat_id
            FROM access_link_reports r JOIN grants g ON g.id=r.grant_id JOIN purchases p ON p.id=g.purchase_id
            JOIN orders o ON o.id=p.order_id
            WHERE r.id=? AND r.corrected_at IS NULL AND p.revoked_by_admin=0
              AND o.status='paid' AND o.refund_requested_at IS NULL
              AND g.superseded_at IS NULL AND g.state NOT IN ('expired','revoked')
              AND (p.expires_at IS NULL OR p.expires_at>?)""",
            (report_id, now())).fetchone()
        if report:
            if channel_link_conflicts(con, report['chat_id'], url):
                raise ShopError('Эта ссылка сохранена для другого канала. Проверьте правильную ссылку.')
            con.execute("""INSERT INTO corrected_access_links(grant_id,url) VALUES(?,?)
                ON CONFLICT(grant_id) DO UPDATE SET url=excluded.url""", (report['grant_id'], url))
        return report

    async with shop.delivery_lock:
        try:
            async with shop.entitlement_lock:
                report = await db.atomic(save)
        except ShopError as exc:
            return await message.answer(esc(exc))
        if not report:
            await state.clear()
            return await message.answer('Обращение закрыто или доступ уже закончился.')
        try:
            await bot.send_message(
                report['user_id'], f"Извини, предыдущая ссылка для «{esc(report['title'])}» была неверной. "
                'Администратор прислал правильную ссылку для твоего доступа.',
                reply_markup=kb((link('🔗 Войти в канал', url, style='success'),)),
                request_timeout=5,
            )
        except (TelegramAPIError, TimeoutError):
            return await message.answer('Ссылка обновлена в «Моих доступах». Отправка не подтверждена, можно повторить.')
        await db.execute('UPDATE access_link_reports SET corrected_at=? WHERE id=?', (now(), report_id))
    await db.audit(message.from_user.id, 'correct_access_link', str(report['grant_id']))
    await state.clear()
    await message.answer('Исправленная ссылка отправлена покупателю.')


@router.message(F.successful_payment)
async def admin_stars_receipt(message: Message, shop: Shop, config: Config | None = None,
                              access: AccessManager | None = None):
    # Must run before stateful admin message handlers; an admin may also buy a tariff.
    await successful_stars(message, shop, config, access)


@router.message(F.refunded_payment)
async def admin_stars_refund(message: Message, shop: Shop):
    await refunded_stars(message, shop)


@router.callback_query(F.data == 'adm:home')
async def home_callback(call: CallbackQuery, db: Database):
    await call.answer()
    await admin_home(call, db)


@router.callback_query(F.data == 'adm:close')
async def close_callback(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    try:
        await call.message.delete()
    except TelegramAPIError:
        if call.message.rich_message:
            await call.message.edit_text(rich_message=InputRichMessage(html='<p>Панель управления закрыта.</p>'),
                                         parse_mode=None)
        else:
            await call.message.edit_reply_markup(reply_markup=None)


def _fmt_rub_opt(val: float | None) -> str:
    return f'{fmt_money(val)} ₽' if val is not None else '—'


def _fmt_pct_opt(val: float | None) -> str:
    return f'{val:.2f}%'.replace('.', ',') if val is not None else '—'


def _biggest_dropoff(steps: list[tuple[str, int]]) -> tuple[str, int, float] | None:
    """Return (label, lost_users, loss_pct) for the steepest step-to-step funnel drop."""
    worst: tuple[str, int, float] | None = None
    for (prev_name, prev_cnt), (cur_name, cur_cnt) in zip(steps, steps[1:]):
        if prev_cnt <= 0:
            continue
        lost = max(0, prev_cnt - cur_cnt)
        pct = lost / prev_cnt * 100
        if worst is None or pct > worst[2] or (pct == worst[2] and lost > worst[1]):
            worst = (f'{prev_name} → {cur_name}', lost, pct)
    return worst if worst and worst[1] > 0 else None


@router.callback_query(F.data == 'adm:stats')
@router.callback_query(F.data.regexp(r'^adm:stats:(1|7|30|all)(?::(all|owner|partner))?$'))
async def stats(call: CallbackQuery, db: Database, shop: Shop):
    await call.answer()
    parts = call.data.split(':')
    period = parts[2] if len(parts) >= 3 else '7'
    source = parts[3] if len(parts) >= 4 else 'all'
    days = period_days(period)

    async def _fetch_requests():
        if source in ('all', 'owner'):
            return await db.owner_acquisition_requests(request_cutoff(days))
        return 0

    sales, totals, checkout, payments_rows, pnl, unit, requests, health = await asyncio.gather(
        sales_summary(db, days, source=source),
        shop.statistics(),
        checkout_summary(db, days, source=source),
        payment_breakdown(db, days, source=source),
        owner_pnl_summary(db, days),
        cohort_unit_economics(db, days, source=source),
        _fetch_requests(),
        audience_health_summary(db, None, source=source),
    )
    payments = {row['stage']: row for row in payments_rows}
    first = payments.get('first', {}).get('payments', 0)
    repeat = payments.get('repeat', {}).get('payments', 0)
    repeat_buyers = payments.get('repeat', {}).get('buyers', 0)
    source_tag = {'all': '', 'owner': ' · Мой трафик', 'partner': ' · Партнёры'}[source]
    heading = f'📊 Аналитика{source_tag} · {REPORT_PERIODS[period]}'
    note = (f'ARPU/ARPPU и воронка считаются строго по когорте пользователей, впервые запустивших бота за период '
            f'(оплата в том же окне). Доход расчётный (1 ⭐ ≈ {fmt_money(pnl["star_usd"] * pnl["usd_rub"])} ₽) — '
            f'до расходов на инфраструктуру, рекламу, привлечение и вывод.')

    star_rub_rate = pnl['star_usd'] * pnl['usd_rub']
    period_owner_rub = (
        pnl['own_net_rub'] + pnl['own_stars'] * star_rub_rate if source == 'owner'
        else pnl['owner_from_partners_rub'] + pnl['owner_from_partners_stars'] * star_rub_rate if source == 'partner'
        else pnl['owner_total_rub'] + pnl['owner_total_stars'] * star_rub_rate
    )
    avg_check_cohort = _fmt_rub_opt(unit['avg_check_rub'])
    drop = _biggest_dropoff([
        ('Старт', checkout['started']),
        ('Товары', checkout['viewed']),
        ('Счёт', checkout['checkout']),
        ('Покупка', checkout['bought']),
    ])
    drop_line = (
        f"🔻 Главная потеря · <b>{drop[0]}</b> (−{drop[2]:.0f}%, −{fmt_rub(drop[1])})"
        if drop else ''
    )

    health_rows = [
        ('Всего пользователей', fmt_rub(totals['users'])),
        ('Доступы (вход / ссылка)', fmt_rub(totals['grants'])),
        ('🟢 Доступны', f"{fmt_rub(health['reachable'])} ({conversion(health['reachable'], health['total'])})"),
        ('🚫 Заблокировали бота', f"{fmt_rub(health['blocked'])} ({conversion(health['blocked'], health['total'])})"),
    ]
    if health['abandoners_reachable']:
        health_rows.append((
            '🔥 Бросили оплату (живы)',
            f"{fmt_rub(health['abandoners_reachable'])} (~{fmt_rub(health['abandoners_rub'])} ₽)",
        ))

    text = (f"<b>{heading}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"💰 Доход (по дате оплаты) · <b>~{fmt_rub(round(period_owner_rub))} ₽</b>\n"
            f"👤 ARPU · <b>{_fmt_rub_opt(unit['arpu'])}</b> · ARPPU · <b>{_fmt_rub_opt(unit['arppu'])}</b>\n"
            f"👥 Новых (старт в период) · <b>{fmt_rub(unit['users'])}</b> · CR <b>{_fmt_pct_opt(unit['conversion'])}</b>\n\n"
            f"<b>Продажи (Gross)</b>\n"
            f"Оплат · <b>{fmt_rub(sales['paid'])}</b> (перв. {fmt_rub(first)} · повт. {fmt_rub(repeat)} / {fmt_rub(repeat_buyers)})\n"
            f"Покупателей · <b>{fmt_rub(sales['buyers'])}</b> · Ср. чек · <b>{avg_check_cohort}</b>\n"
            f"Выручка · <b>{fmt_rub(sales['stars'])} ⭐</b> · <b>{fmt_rub(sales['rub'])} ₽</b>\n"
            f"Добавлены в базу · <b>{fmt_rub(sales['new_users'])}</b>\n\n"
            f"<b>Воронка когорты</b>\n"
            f"Запустили бота · <b>{fmt_rub(checkout['started'])}</b>\n"
            f"Открыли товары · <b>{fmt_rub(checkout['viewed'])}</b> ({conversion(checkout['viewed'], checkout['started'])})\n"
            f"Получили счёт · <b>{fmt_rub(checkout['checkout'])}</b> ({conversion(checkout['checkout'], checkout['started'])})\n"
            f"Купили · <b>{fmt_rub(checkout['bought'])}</b> ({conversion(checkout['bought'], checkout['checkout'])} от счёта)\n"
            + (f"{drop_line}\n\n" if drop_line else '\n')
            + "<b>База проекта (всего)</b>\n"
            + '\n'.join(f'{k} · <b>{v}</b>' for k, v in health_rows)
            + '\n\n')

    rich = f'<h2>{heading}</h2><h3>Когортная экономика</h3>' + rich_table([
        ('Расчётный доход (когорта)', _fmt_rub_opt(unit['net_income_rub'])),
        ('ARPU (с пользователя)', _fmt_rub_opt(unit['arpu'])),
        ('ARPPU (с покупателя)', _fmt_rub_opt(unit['arppu'])),
        ('Новых пользователей', fmt_rub(unit['users'])),
        ('Конверсия в покупку', _fmt_pct_opt(unit['conversion'])),
        ('Средний чек когорты', avg_check_cohort),
    ]) + '<h3>Продажи (Gross)</h3>' + rich_table([
        ('Заказы', fmt_rub(sales['paid'])),
        ('Покупатели', fmt_rub(sales['buyers'])),
        ('Первые оплаты', fmt_rub(first)),
        ('Повторные оплаты', f'{fmt_rub(repeat)} ({fmt_rub(repeat_buyers)} пок.)'),
        ('Stars', f'{fmt_rub(sales["stars"])} ⭐'),
        ('Рубли', f'{fmt_rub(sales["rub"])} ₽'),
    ])
    if source in ('all', 'partner'):
        cactus_pending = pnl['partner_cactus_pending']
        if source == 'all':
            cactus_pending += pnl['own_cactus_pending']
            owner_eq = pnl['owner_total_rub'] + pnl['owner_total_stars'] * star_rub_rate
            pnl_heading = 'Расчётный доход (P&L)'
            pnl_rows = [
                ('💎 Твой трафик (100% Net)', f"{fmt_money(pnl['own_net_rub'])} ₽ · {fmt_rub(pnl['own_stars'])} ⭐"),
                ('🤝 Твоя доля с партнёров', f"{fmt_money(pnl['owner_from_partners_rub'])} ₽ · {fmt_rub(pnl['owner_from_partners_stars'])} ⭐"),
                ('💰 Твой итог до вывода', f"{fmt_money(pnl['owner_total_rub'])} ₽ · {fmt_rub(pnl['owner_total_stars'])} ⭐"),
                ('≈ Эквивалент с учётом ⭐', f"~{fmt_rub(round(owner_eq))} ₽"),
                ('🏦 Вся касса Net', f"{fmt_money(pnl['cash_net_rub'])} ₽ · {fmt_rub(pnl['cash_stars'])} ⭐"),
                ('🧾 Долг партнёрам (всего)', f"{fmt_money(pnl['all_debt_rub'])} ₽ · {fmt_rub(pnl['all_debt_stars'])} ⭐"),
            ]
        else:
            owner_partner_eq = pnl['owner_from_partners_rub'] + pnl['owner_from_partners_stars'] * star_rub_rate
            pnl_heading = 'Партнёрский расчёт (Net / P&L)'
            pnl_rows = [
                ('🤝 Оборот партнёров (Net)', f"{fmt_money(pnl['partners_net_rub'])} ₽ · {fmt_rub(pnl['partners_stars'])} ⭐"),
                ('📤 Доля партнёров', f"{fmt_money(pnl['partner_share_rub'])} ₽ · {fmt_rub(pnl['partner_share_stars'])} ⭐"),
                ('💰 Твой итог до вывода', f"{fmt_money(pnl['owner_from_partners_rub'])} ₽ · {fmt_rub(pnl['owner_from_partners_stars'])} ⭐"),
                ('≈ Эквивалент с учётом ⭐', f"~{fmt_rub(round(owner_partner_eq))} ₽"),
                ('🧾 Долг к выплате (всего)', f"{fmt_money(pnl['all_due_rub'])} ₽ · {fmt_rub(pnl['all_due_stars'])} ⭐"),
            ]
        if pnl['all_hold_stars']:
            pnl_rows.append(('⏳ Stars в холде (всего)', f"{fmt_rub(pnl['all_hold_stars'])} ⭐"))
        if pnl['all_hold_rub']:
            pnl_rows.append(('⏳ Рубли в холде Merchant001', f"{fmt_money(pnl['all_hold_rub'])} ₽"))
        if cactus_pending:
            pnl_rows.append(('CactusPay без сверки', f'{fmt_rub(cactus_pending)} оплат'))
        pnl_note = 'Доход показан до расходов на инфраструктуру, рекламу и вывод.'
        text += (f'<b>{pnl_heading}</b>\n' + '\n'.join(f'{k} · <b>{v}</b>' for k, v in pnl_rows)
                 + f'\n<i>{pnl_note}</i>\n\n')
        rich += f'<h3>{pnl_heading}</h3>' + rich_table(pnl_rows) + f'<p>{pnl_note}</p>'
    if source in ('all', 'owner'):
        rate = REQUEST_RATE_RUB
        lead_income = requests * rate
        bot_income = round(pnl['own_net_rub'] + pnl['own_stars'] * star_rub_rate, 2)
        difference = round(bot_income - lead_income, 2)
        sign = '+' if difference > 0 else '−' if difference < 0 else ''
        comparison_heading = 'Бот или Юра · мой трафик'
        comparison_rows = [
            ('Мои заявки', f'{fmt_rub(requests)} × {rate} ₽'),
            ('У Юры за заявки', f'{fmt_rub(lead_income)} ₽'),
            ('Расчётный доход в боте', f'≈ {fmt_money(bot_income)} ₽'),
            ('Разница (бот − Юра)', f'{sign}{fmt_money(abs(difference))} ₽'),
        ]
        comparison_note = ('Заявки (уникальные пользователи) и оплаты учитываются по их датам за выбранный период. '
                           'Повторные заявки одного человека не дублируются. Stars пересчитаны по курсу из настроек.')
        if pnl['own_cactus_pending']:
            comparison_note += f" CactusPay по расчётной комиссии · {fmt_rub(pnl['own_cactus_pending'])} оплат."
        text += (f'<b>{comparison_heading}</b>\n'
                 + '\n'.join(f'{label} · <b>{value}</b>' for label, value in comparison_rows)
                 + f'\n<i>{comparison_note}</i>\n\n')
        rich += f'<h3>{comparison_heading}</h3>' + rich_table(comparison_rows) + f'<p>{comparison_note}</p>'
    text += f'<i>{note}</i>'
    rich_funnel = [
        ('Запустили бота', fmt_rub(checkout['started'])),
        ('Открывали товар или оплату', f'{fmt_rub(checkout["viewed"])} · {conversion(checkout["viewed"], checkout["started"])}'),
        ('Получили счёт', f'{fmt_rub(checkout["checkout"])} · {conversion(checkout["checkout"], checkout["started"])}'),
        ('Купили', f'{fmt_rub(checkout["bought"])} · {conversion(checkout["bought"], checkout["checkout"])} от счёта'),
    ]
    if drop:
        rich_funnel.append(('🔻 Главная потеря', f'{drop[0]} (−{drop[2]:.0f}%)'))
    rich += '<h3>Воронка новых пользователей</h3>' + rich_table(rich_funnel) + '<h3>База проекта (всего)</h3>' + rich_table(health_rows) + f'<footer>{note}</footer>'
    source_tabs = (
        cb('🌍 Общая', f'adm:stats:{period}:all', style='primary' if source == 'all' else None),
        cb('💎 Мой трафик', f'adm:stats:{period}:owner', style='primary' if source == 'owner' else None),
        cb('🤝 Партнёры', f'adm:stats:{period}:partner', style='primary' if source == 'partner' else None),
    )
    products_cb = f'adm:products:{period}:0' if source == 'all' else f'adm:products:{period}:src:{source}:0'
    stats_rows = (
        report_period_buttons('stats', period, '' if source == 'all' else f':{source}'),
        source_tabs,
        (cb('💰 Финансы', f'adm:statsfin:{period}:{source}'), cb('📈 Воронка', f'adm:statsfunnel:{period}:{source}')),
        (cb('📦 Товары', products_cb), cb('⭐ Кассы Stars', 'adm:stars')),
        (cb('👁 Просмотры', f'adm:views:{period}:{source}:0'), cb('📣 Кампании', f'adm:campaigns:{period}')),
        (cb('🩺 База и блокировки', f'adm:audience:{period}:{source}'),
         cb('🧭 Поведение когорт', f'adm:behavior:{period}:{source}')),
        (cb('🧭 Путь покупателей', f'adm:journey:{period}:{source}:all:0'),
         cb('📐 Позиции каталога', f'adm:catpos:{period}:{source}')),
        (cb('📈 Когорты (сроки)', f'adm:cohorts:{period if period != "1" else "7"}:{source}:all'),
         cb('🕘 Версии и цены', 'adm:tver:list')),
        (cb('💳 Воронка оплат', f'adm:views:pay:{period}:{source}'),
         cb('🚫 Заблокировали', 'adm:users:blocked:0')),
    )
    await screen(
        call,
        text,
        reply_markup=kb(*stats_rows, (cb('🔄 Обновить', f'adm:stats:{period}:{source}'),)),
        rich_html=rich,
        rich_markup=kb(*stats_rows, (cb('🔄 Обновить', f'adm:stats:{period}:{source}'), cb('‹ Назад', 'adm:home'))),
    )


@router.callback_query(F.data.regexp(r'^adm:audience:(1|7|30|all):(all|owner|partner)$'))
async def audience_health_screen(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source = call.data.split(':')
    health = await audience_health_summary(db, period_days(period), source=source)
    source_tag = {'all': '', 'owner': ' · Мой трафик', 'partner': ' · Партнёры'}[source]
    heading = f'🩺 База и блокировки{source_tag} · {REPORT_PERIODS[period]}'
    total = health['total']

    summary_rows = [
        ('Всего в выборке', fmt_rub(total)),
        ('🟢 Доступны (живы)', f"{fmt_rub(health['reachable'])} ({conversion(health['reachable'], total)})"),
        ('🚫 Заблокировали бота', f"{fmt_rub(health['blocked'])} ({conversion(health['blocked'], total)})"),
        ('🔄 Разблокировали', fmt_rub(health['unblocked_count'])),
        ('🔕 Отписались от рассылок', fmt_rub(health['opt_out'])),
        ('🛒 Покупатели (забл.)', f"{fmt_rub(health['buyers'])} ({fmt_rub(health['buyers_blocked'])} забл.)"),
        ('🔥 Бросили оплату (живы)', f"{fmt_rub(health['abandoners_reachable'])} (~{fmt_rub(health['abandoners_rub'])} ₽)"),
    ]
    source_rows = [
        ('Событие Telegram', fmt_rub(health['blocked_telegram'])),
        ('Ошибка автопушей', fmt_rub(health['blocked_push'])),
        ('Ошибка рассылки', fmt_rub(health['blocked_broadcast'])),
    ]
    origin_rows = [
        ('👋 С приветствий', f"{fmt_rub(health['greeting_blocked'])}/{fmt_rub(health['greeting_total'])} ({conversion(health['greeting_blocked'], health['greeting_total'])})"),
        ('🚀 Прямой запуск', f"{fmt_rub(health['direct_blocked'])}/{fmt_rub(health['direct_total'])} ({conversion(health['direct_blocked'], health['direct_total'])})"),
        ('⭐ Telegram Premium', f"{fmt_rub(health['premium_blocked'])}/{fmt_rub(health['premium'])} ({conversion(health['premium_blocked'], health['premium'])})"),
    ]
    depth_labels = (
        ('no_screens', 'Без экранов'),
        ('catalog', 'Только каталог'),
        ('tariff', 'Смотрели товар'),
        ('preview', 'Открывали «Что внутри?»'),
        ('checkout', 'Дошли до оплаты'),
        ('buyer', 'Покупатели'),
    )
    depth_rows = [
        (label, f"{fmt_rub(health['depth'][key]['blocked'])}/{fmt_rub(health['depth'][key]['total'])} ({conversion(health['depth'][key]['blocked'], health['depth'][key]['total'])})")
        for key, label in depth_labels
    ]
    note = ('Блокировки фиксируются мгновенно по событию Telegram (my_chat_member) и при ошибках доставки пушей/рассылок. '
            'Сумма «Бросили оплату» считается по максимальному неоплаченному заказу каждого доступного пользователя '
            '(с учётом курса ⭐ и комиссий платёжек).')

    def _blk(title: str, rows_data: list[tuple[str, str]]) -> str:
        return f'<b>{esc(title)}</b>\n' + '\n'.join(f'{esc(k)} · <b>{esc(v)}</b>' for k, v in rows_data)

    text = (
        f'<b>{heading}</b>\n'
        '━━━━━━━━━━━━━━━━━━\n'
        + _blk('Доступность базы', summary_rows)
        + '\n\n' + _blk('Как обнаружены блокировки', source_rows)
        + '\n\n' + _blk('Доля заблокировавших по сегментам', origin_rows)
        + '\n\n' + _blk('Глубина воронки (забл. / всего)', depth_rows)
        + f'\n\n<i>{note}</i>'
    )
    rich = (
        f'<h2>{heading}</h2>'
        '<h3>Доступность базы</h3>' + rich_table(summary_rows)
        + '<h3>Как обнаружены блокировки</h3>' + rich_table(source_rows)
        + '<h3>По сегментам (забл. / всего)</h3>' + rich_table(origin_rows)
        + '<h3>Глубина воронки (забл. / всего)</h3>' + rich_table(depth_rows)
        + f'<footer>{note}</footer>'
    )
    rows = (
        _views_source_tabs('audience', period, source),
        report_period_buttons('audience', period, f':{source}'),
        (cb('🔥 Бросили оплату', 'adm:users:abandoners:0'), cb('🚫 Заблокировали', 'adm:users:blocked:0')),
        (cb('🧭 Поведение когорт', f'adm:behavior:{period}:{source}'), cb('🟢 Доступны', 'adm:users:alive:0')),
        (cb('‹ Аналитика', _stats_back_cb(period, source)),),
    )
    await screen(call, text, reply_markup=kb(*rows), rich_html=rich)


_SCREEN_KEY_LABELS = {
    'catalog': 'Каталог',
    'tariff': 'Карточка товара',
    'preview': '«Что внутри?»',
    'checkout': 'Экран оплаты',
    'reviews': 'Отзывы',
    'info': 'О проекте / правила',
    'help': 'Помощь',
    'stats': 'Статистика',
    'none': 'Сразу после /start',
}
_BUCKET_LABELS = {
    '<1m': 'до 1 мин.',
    '1-5m': '1–5 мин.',
    '5-30m': '5–30 мин.',
    '30m-24h': '30 мин.–24 ч.',
    '>24h': 'более 24 ч.',
}


@router.callback_query(F.data.regexp(r'^adm:behavior:(1|7|30|all):(all|owner|partner)$'))
async def cohort_behavior_screen(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source = call.data.split(':')
    data = await cohort_behavior_summary(db, period_days(period), source=source)
    source_tag = {'all': '', 'owner': ' · Мой трафик', 'partner': ' · Партнёры'}[source]
    heading = f'🧭 Поведение когорт{source_tag} · {REPORT_PERIODS[period]}'
    total = data['total']
    q = data['traffic_quality']

    quality_rows = [
        ('Оценка трафика', q['label']),
        ('Прямой вход (без приветок)', f"{fmt_rub(q['direct_users'])} ({conversion(q['direct_users'], total)})"),
        ('Telegram Premium', f"{fmt_rub(q['prem_users'])} ({conversion(q['prem_users'], total)})"),
        ('Дошли до оплаты', f"{fmt_rub(q['checkout_users'])} ({conversion(q['checkout_users'], total)})"),
        ('Купили (CR)', f"{fmt_rub(q['buyers'])} ({conversion(q['buyers'], total)})"),
    ]

    seg_meta = (
        ('buyer', '💰 Покупатели'),
        ('abandoner_alive', '🔥 Бросили оплату'),
        ('stayer_alive', '💤 Остались без покупки'),
        ('blocked', '🚫 Заблокировали'),
    )
    seg_rows = []
    click_rows = []
    for key, label in seg_meta:
        s = data['segments'][key]
        u = s['users']
        seg_rows.append((
            label,
            f"{fmt_rub(u)} ({conversion(u, total)}) · клик. {s['avg_clicks']:.1f} · тов. {s['avg_tariffs']:.1f} · ⭐ {conversion(s['prem'], u)}",
        ))
        if u:
            click_rows.append((
                label,
                f"превью {conversion(s['saw_preview'], u)} · отзывы {conversion(s['saw_reviews'], u)} · оплата {conversion(s['saw_checkout'], u)}",
            ))

    def _top_last(seg_key: str) -> list[tuple[str, str]]:
        seg_total = data['segments'][seg_key]['users']
        items = data['last_screen'].get(seg_key, [])[:5]
        return [
            (_SCREEN_KEY_LABELS.get(sk, sk), f"{fmt_rub(cnt)} ({conversion(cnt, seg_total)})")
            for sk, cnt in items
        ]

    blocked_last = _top_last('blocked')
    stayer_last = _top_last('stayer_alive')

    def _fmt_buckets(bucket_map: dict[str, int], denom: int) -> list[tuple[str, str]]:
        return [
            (_BUCKET_LABELS[k], f"{fmt_rub(bucket_map[k])} ({conversion(bucket_map[k], denom)})")
            for k in ('<1m', '1-5m', '5-30m', '30m-24h', '>24h')
        ]

    buyer_total = sum(data['buyer_time'].values())
    blocked_total = data['segments']['blocked']['users']
    stayer_total = data['segments']['stayer_alive']['users']
    timing_rows = [
        (
            _BUCKET_LABELS[k],
            f"куп. {data['buyer_time'][k]} ({conversion(data['buyer_time'][k], buyer_total)}) · "
            f"блок {data['blocked_active'][k]} ({conversion(data['blocked_active'][k], blocked_total)}) · "
            f"ост. {data['stayer_active'][k]} ({conversion(data['stayer_active'][k], stayer_total)})",
        )
        for k in ('<1m', '1-5m', '5-30m', '30m-24h', '>24h')
    ]
    exact_rows = _fmt_buckets(data['blocked_exact'], data['blocked_exact_total']) if data['blocked_exact_total'] else []

    sw = data['provider_switching']
    sw_rows = [
        ('Пробовали 1 способ оплаты', f"{fmt_rub(sw['single_buyers'])}/{fmt_rub(sw['single_users'])} ({conversion(sw['single_buyers'], sw['single_users'])})"),
        ('Переключались (2+ способа)', f"{fmt_rub(sw['multi_buyers'])}/{fmt_rub(sw['multi_users'])} ({conversion(sw['multi_buyers'], sw['multi_users'])})"),
    ]

    note = (
        'Когорта — по дате первого /start. «Последняя активность» у заблокировавших показывает, когда они перестали кликать; '
        'точный момент блокировки фиксируется по событию Telegram (my_chat_member). '
        'Используй оценку качества для отбора рекламы и скорости дожимов, а не для прыгающей цены витрины.'
    )

    def _blk(title: str, rows_data: list[tuple[str, str]]) -> str:
        return f'<b>{esc(title)}</b>\n' + '\n'.join(f'{esc(k)} · <b>{esc(v)}</b>' for k, v in rows_data)

    text_parts = [
        f'<b>{heading}</b>\n━━━━━━━━━━━━━━━━━━',
        _blk('Качество трафика (сигнал)', quality_rows),
        _blk('Сегменты (чел. · доля · ср. кликов · товаров · Premium)', seg_rows),
    ]
    rich_parts = [
        f'<h2>{heading}</h2>',
        '<h3>Качество трафика</h3>' + rich_table(quality_rows),
        '<h3>Сегменты когорты</h3>' + rich_table(seg_rows),
    ]
    if click_rows:
        text_parts.append(_blk('Что открывали сегменты', click_rows))
        rich_parts.append('<h3>Что открывали сегменты</h3>' + rich_table(click_rows))
    if blocked_last:
        text_parts.append(_blk('Последний экран перед блокировкой', blocked_last))
        rich_parts.append('<h3>Последний экран · заблокировали</h3>' + rich_table(blocked_last))
    if stayer_last:
        text_parts.append(_blk('Последний экран · остались без покупки', stayer_last))
        rich_parts.append('<h3>Последний экран · остались (живы)</h3>' + rich_table(stayer_last))
    text_parts.append(_blk('Через сколько покупают / уходят', timing_rows))
    rich_parts.append('<h3>Тайминги активности (куп. / блок / ост.)</h3>' + rich_table(timing_rows))
    if exact_rows:
        text_parts.append(_blk(f"Точный момент блокировки (Telegram, {data['blocked_exact_total']} чел.)", exact_rows))
        rich_parts.append('<h3>Точный момент блокировки</h3>' + rich_table(exact_rows))
    text_parts.append(_blk('Смена способа оплаты (купили / всего)', sw_rows))
    rich_parts.append('<h3>Смена способа оплаты</h3>' + rich_table(sw_rows))
    text_parts.append(f'<i>{note}</i>')
    rich_parts.append(f'<footer>{note}</footer>')

    rows = (
        _views_source_tabs('behavior', period, source),
        report_period_buttons('behavior', period, f':{source}'),
        (cb('💳 Воронка оплат', f'adm:views:pay:{period}:{source}'), cb('🩺 База и блокировки', f'adm:audience:{period}:{source}')),
        (cb('🔥 Бросили оплату', 'adm:users:abandoners:0'), cb('🚫 Заблокировали', 'adm:users:blocked:0')),
        (cb('‹ Аналитика', _stats_back_cb(period, source)),),
    )
    await screen(call, '\n\n'.join(text_parts), reply_markup=kb(*rows), rich_html=''.join(rich_parts))


async def _render_stats_finance(call: CallbackQuery, db: Database, period: str, source: str, *, notice: str = ''):
    days = period_days(period)
    pnl, unit, p_cfg = await asyncio.gather(
        owner_pnl_summary(db, days),
        cohort_unit_economics(db, days, source=source),
        partner_settings(db),
    )
    star_rub = pnl['star_usd'] * pnl['usd_rub']
    cash_eq = pnl['cash_net_rub'] + pnl['cash_stars'] * star_rub
    fx_src = fx_source_label(p_cfg['partner_usd_rub_mode'], p_cfg['partner_usd_rub_source'])
    fx_updated = f" · {short_date(p_cfg['partner_usd_rub_updated_at'])}" if p_cfg['partner_usd_rub_updated_at'] else ''
    pay_report_cb = f'adm:payreport:{period}' if source == 'all' else f'adm:payreport:{period}:{source}'
    rows_data = [
        ('Когорта (старт в период)', fmt_rub(unit['users'])),
        ('Покупатели когорты', fmt_rub(unit['buyers'])),
        ('Доход когорты (расчётный)', _fmt_rub_opt(unit['net_income_rub'])),
        ('ARPU / ARPPU', f"{_fmt_rub_opt(unit['arpu'])} / {_fmt_rub_opt(unit['arppu'])}"),
        ('Курс Stars', f"${pnl['star_usd']:g} × {pnl['usd_rub']:g} ₽ = {fmt_money(star_rub)} ₽/⭐"),
        ('Источник курса ₽/$', f"{fx_src}{fx_updated}"),
        ('Вся касса Net (период)', f"{fmt_money(pnl['cash_net_rub'])} ₽ · {fmt_rub(pnl['cash_stars'])} ⭐ (≈ {fmt_rub(round(cash_eq))} ₽)"),
        ('Долг партнёрам (всего)', f"{fmt_money(pnl['all_debt_rub'])} ₽ · {fmt_rub(pnl['all_debt_stars'])} ⭐"),
    ]
    note = ('Выплата Stars на Fragment — $0,013/⭐ в TON после 21 дн. холда (без учёта спреда/комиссии при выводе TON→₽). '
            'Доход показан до расходов на инфраструктуру, рекламу и вывод.')
    head = f'<b>💰 Финансы · {REPORT_PERIODS[period]}</b>'
    if notice:
        head += f'\n\n{notice}'
    text = (f'{head}\n\n'
            + '\n'.join(f'{k} · <b>{esc(str(v))}</b>' for k, v in rows_data)
            + f'\n\n<i>{note}</i>')
    buttons = [
        (cb('🔄 Обновить курс ЦБ', f'adm:fxsync:{period}:{source}'),
         cb('✏️ Курс ₽/$', 'adm:prt:cfg:partner_usd_rub')),
        (cb('💳 Первые и повторные оплаты', pay_report_cb),),
        (cb('🤝 Сверка партнёров', f'adm:prt:report:{period}'), cb('⭐ Аналитика Stars', f'adm:stars:an:{period}')),
    ]
    if source in ('all', 'owner'):
        buttons.append((cb('💎 Доход по источникам', f'adm:traffic:{period}:0:-:0'),))
    buttons.append((cb('‹ Аналитика', f'adm:stats:{period}:{source}'),))
    rich_head = f'<h2>💰 Финансы · {REPORT_PERIODS[period]}</h2>' + (f'<p>{notice}</p>' if notice else '')
    await screen(call, text, reply_markup=kb(*buttons),
                 rich_html=rich_head + rich_table(rows_data) + f'<footer>{note}</footer>')


@router.callback_query(F.data.regexp(r'^adm:statsfin:(1|7|30|all):(all|owner|partner)$'))
async def stats_finance_menu(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source = call.data.split(':')
    await _render_stats_finance(call, db, period, source)


@router.callback_query(F.data.regexp(r'^adm:fxsync:(1|7|30|all):(all|owner|partner)$'))
async def stats_finance_fx_sync(call: CallbackQuery, db: Database):
    _, _, period, source = call.data.split(':')
    ok, rate, reason = await sync_cbr_usd_rub(db, force=True)
    if ok and rate is not None:
        rates = await revenue_rates(db)
        await call.answer(f'Курс обновлён по ЦБ РФ: {rate:.2f} ₽/$')
        notice = f'✅ Курс обновлён по ЦБ РФ: <b>{fmt_money(rate)} ₽/$</b> (1 ⭐ ≈ {fmt_money(rate * rates["star_usd"])} ₽).'
    else:
        await call.answer('ЦБ РФ временно недоступен, оставлен текущий курс.', show_alert=True)
        notice = f'⚠️ Не удалось получить курс ЦБ РФ ({esc(reason)}), сохранён текущий.'
    await _render_stats_finance(call, db, period, source, notice=notice)


@router.callback_query(F.data.regexp(r'^adm:statsfunnel:(1|7|30|all):(all|owner|partner)$'))
async def stats_funnel_menu(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source = call.data.split(':')
    checkout = await checkout_summary(db, period_days(period), source=source)
    funnel_cb = f'adm:funnel:{period}:0' if source == 'all' else f'adm:funnelsrc:{period}:{source}'
    rows_data = [
        ('Запустили бота', fmt_rub(checkout['started'])),
        ('Открыли товары / оплату', f"{fmt_rub(checkout['viewed'])} · {conversion(checkout['viewed'], checkout['started'])}"),
        ('Получили счёт', f"{fmt_rub(checkout['checkout'])} · {conversion(checkout['checkout'], checkout['started'])}"),
        ('Оплатили', f"{fmt_rub(checkout['bought'])} · {conversion(checkout['bought'], checkout['started'])}"),
        ('Из счёта в оплату', conversion(checkout['bought'], checkout['checkout'])),
    ]
    text = f'<b>📈 Воронки · {REPORT_PERIODS[period]}</b>\n\n' + '\n'.join(
        f'{k} · <b>{v}</b>' for k, v in rows_data
    )
    buttons = [
        (cb('👋 Воронка по заявкам', funnel_cb),),
        (cb('🎨 Конверсии по оформлению', f'adm:layoutstats:{period}:{source}'),),
    ]
    if source in ('all', 'owner'):
        buttons.append((cb('📊 Воронка продаж', f'adm:salesflow:{period}'),))
    buttons.append((cb('‹ Аналитика', f'adm:stats:{period}:{source}'),))
    await screen(call, text, reply_markup=kb(*buttons),
                 rich_html=f'<h2>📈 Воронки · {REPORT_PERIODS[period]}</h2>' + rich_table(rows_data))


REPORT_PERIODS = {'1': '24 часа', '7': '7 дней', '30': '30 дней', 'all': 'Всё время'}


def period_days(period: str) -> int | None:
    return None if period == 'all' else int(period)


def report_period_buttons(screen_name: str, period: str, suffix: str = '') -> tuple:
    return tuple(cb(label, f'adm:{screen_name}:{key}{suffix}', style='primary' if key == period else None)
                 for key, label in REPORT_PERIODS.items())


def conversion(part: int, total: int) -> str:
    return f'{part / total:.1%}'.replace('.', ',') if total else '—'


@router.callback_query(F.data == 'adm:layout')
@router.callback_query(F.data.regexp(r'^adm:layout:(post|inline)$'))
async def storefront_settings(call: CallbackQuery, db: Database):
    _, _, requested = call.data.partition('adm:layout:')
    if requested:
        def txn(con):
            changed = con.execute('UPDATE settings SET value=? WHERE key=? AND value!=?',
                                  (requested, LAYOUT_SETTING, requested)).rowcount
            if changed:
                con.execute('INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                            (call.from_user.id, 'storefront_layout', requested, now()))
        await db.atomic(txn)
    active = await selected_layout(db)
    await call.answer('Оформление витрины обновлено' if requested == active else None)
    heading = '🎨 Оформление витрины'
    note = 'Выбранный вариант применяется к обычной витрине. Участники активного A/B-теста видят свою версию.'
    text = f'<b>{heading}</b>\n\nАктивно · <b>{LAYOUT_LABELS[active]}</b>\n\n{note}'
    options = tuple((cb(f"{'✓ ' if key == active else ''}{label}", f'adm:layout:{key}',
                        style='success' if key == active else None),) for key, label in LAYOUT_LABELS.items())
    markup = kb(*options, (cb('📊 Конверсии', 'adm:layoutstats:7:all'), cb('🧪 A/B-тест', 'adm:experiment:layout')),
                (cb('‹ Панель управления', 'adm:home'),))
    await screen(call, text, reply_markup=markup,
                 rich_html=f'<h2>{heading}</h2><p>Активно · <b>{LAYOUT_LABELS[active]}</b></p><p>{note}</p>')


@router.callback_query(F.data.regexp(r'^adm:layoutstats:(1|7|30|all):(all|owner|partner)$'))
async def storefront_conversion_report(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source = call.data.split(':')
    summary = await storefront_conversion_summary(db, period_days(period), source=source)
    audience = {'all': ('Весь', 'Весь трафик'), 'owner': ('Мой', 'Мой трафик'), 'partner': ('Партнёры', 'Партнёры')}
    source_label = audience[source][1]
    heading = f'🎨 Конверсии по оформлению · {REPORT_PERIODS[period]}'
    text = f'<b>{heading}</b>\n{source_label}'
    rich = f'<h2>{heading}</h2><p>{source_label}</p>'
    for layout, row in summary.items():
        label = LAYOUT_LABELS[layout]
        if layout != INLINE_LAYOUT:
            label += ' · включает историю'
        facts = [
            ('Посетители витрины', fmt_rub(row['visitors'])),
            ('Открыли экран оплаты', fmt_rub(row['checkout_users'])),
            ('Покупатели', fmt_rub(row['buyers'])),
            ('Оплаченные заказы', fmt_rub(row['paid_orders'])),
            ('Посещение → покупка', f"{conversion(row['visitor_buyers'], row['visitors'])} · "
                                    f"{fmt_rub(row['visitor_buyers'])} из {fmt_rub(row['visitors'])}"),
            ('Экран оплаты → покупка', f"{conversion(row['checkout_buyers'], row['checkout_users'])} · "
                                       f"{fmt_rub(row['checkout_buyers'])} из {fmt_rub(row['checkout_users'])}"),
        ]
        text += f'\n\n<b>{label}</b>\n' + '\n'.join(f'{name} · <b>{value}</b>' for name, value in facts)
        rich += f'<h3>{label}</h3>' + rich_table(facts)
    note = ('Витрина включает каталог, карточки и оплату. Проценты рассчитаны по уникальным посетителям за период. '
            'Покупка относится к оформлению при создании заказа. История включает зафиксированные просмотры.')
    tabs = tuple(cb(label, f'adm:layoutstats:{period}:{key}', style='primary' if key == source else None)
                 for key, (label, _) in audience.items())
    periods = report_period_buttons('layoutstats', period, f':{source}')
    markup = kb(tabs, periods[:2], periods[2:],
                (cb('‹ Аналитика', f'adm:stats:{period}:{source}'), cb('🎨 Оформление', 'adm:layout')))
    await screen(call, f'{text}\n\n<i>{note}</i>', reply_markup=markup, rich_html=rich + f'<footer>{note}</footer>')


@router.callback_query(F.data.regexp(r'^adm:payreport:(1|7|30|all)(?::(all|owner|partner))?$'))
async def payment_report(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    period = parts[2]
    source = parts[3] if len(parts) >= 4 else 'all'
    by_stage = {row['stage']: row for row in await payment_breakdown(db, period_days(period), source=source)}
    source_tag = {'all': '', 'owner': ' · Мой трафик', 'partner': ' · Партнёры'}[source]
    title = f'Оплаты{source_tag} · {REPORT_PERIODS[period]}'
    note = ('Первая подтверждённая оплата определяется за всю историю. Возвращённые платежи '
            'и ручные выдачи исключены из показателей.')
    text = f'<b>💳 {title}</b>'
    rich = f'<h2>💳 {title}</h2>'
    for stage, label in (('first', 'Первые оплаты'), ('repeat', 'Повторные оплаты')):
        row = by_stage.get(stage, {})
        facts = [('Платежи', fmt_rub(row.get('payments', 0))),
                 ('Покупатели', fmt_rub(row.get('buyers', 0))),
                 ('Stars', f'{fmt_rub(row.get("stars", 0))} ⭐'),
                 ('Рубли', f'{fmt_rub(row.get("rub", 0))} ₽')]
        text += f'\n\n<b>{label}</b>\n' + '\n'.join(f'{key} · <b>{value}</b>' for key, value in facts)
        rich += f'<h3>{label}</h3>' + rich_table(facts)
    suffix = '' if source == 'all' else f':{source}'
    rows = (
        (cb('🌍 Все', f'adm:payreport:{period}:all', style='primary' if source == 'all' else None),
         cb('💎 Мои', f'adm:payreport:{period}:owner', style='primary' if source == 'owner' else None),
         cb('🤝 Партнёры', f'adm:payreport:{period}:partner', style='primary' if source == 'partner' else None)),
        report_period_buttons('payreport', period, suffix),
        (cb('◀️ Аналитика', f'adm:stats:{period}{suffix}'),),
    )
    await screen(call, f'{text}\n\n<i>{note}</i>', reply_markup=kb(*rows), rich_html=rich + f'<footer>{note}</footer>')


@router.callback_query(F.data.regexp(r'^adm:campaigns:(1|7|30|all)$'))
async def campaign_report(call: CallbackQuery, db: Database):
    await call.answer()
    period = call.data.rsplit(':', 1)[1]
    metrics, rates = await asyncio.gather(
        campaign_summary(db, period_days(period)),
        revenue_rates(db),
    )
    star_rub = rates['star_usd'] * rates['usd_rub']
    metrics.sort(key=lambda row: (-row['orders'], -row['clicked'], -row['sent'], row['campaign']))
    title = f'📣 Конверсия дожимов · {REPORT_PERIODS[period]}'
    text = f'<b>{title}</b>\n━━━━━━━━━━━━━━━━━━'
    rich = f'<h2>{title}</h2>'
    if metrics:
        tot_sent = sum(int(r['sent'] or 0) for r in metrics)
        tot_clicked = sum(int(r['clicked'] or 0) for r in metrics)
        tot_buyers = sum(int(r['buyers'] or 0) for r in metrics)
        tot_orders = sum(int(r['orders'] or 0) for r in metrics)
        tot_stars = sum(int(r['stars'] or 0) for r in metrics)
        tot_rub = sum(float(r['rub'] or 0) for r in metrics)
        tot_rub_net = sum(float(r.get('rub_net') if r.get('rub_net') is not None else r['rub'] or 0) for r in metrics)
        tot_eq = tot_rub_net + tot_stars * star_rub
        tot_rows = [
            ('Получатели (сумма)', fmt_rub(tot_sent)),
            ('Нажали (CTR)', f'{fmt_rub(tot_clicked)} · {conversion(tot_clicked, tot_sent)}'),
            ('Купили / заказов', f'{fmt_rub(tot_buyers)} / {fmt_rub(tot_orders)}'),
            ('Выручка (Gross)', f'{fmt_rub(tot_stars)} ⭐ · {fmt_rub(tot_rub)} ₽'),
        ]
        if tot_sent:
            tot_rows.append(('Доход / 100 отправок', f'~{fmt_money(tot_eq * 100 / tot_sent)} ₽'))
        text += '\n\n<b>Итого</b>\n' + '\n'.join(f'{k} · <b>{v}</b>' for k, v in tot_rows)
        rich += '<h3>Итого</h3>' + rich_table(tot_rows)
    for row in metrics:
        label = esc(CAMPAIGNS.get(row['campaign'], row['campaign']))
        click_rate = conversion(row['clicked'], row['sent'])
        buyer_rate = conversion(row['buyers'], row['clicked'])
        send_cr = conversion(row['buyers'], row['sent'])
        row_rub_net = float(row.get('rub_net') if row.get('rub_net') is not None else row['rub'] or 0)
        eq_rub = row_rub_net + int(row['stars'] or 0) * star_rub
        per_100 = f'~{fmt_money(eq_rub * 100 / row["sent"])} ₽' if row['sent'] else '—'
        revenue = f"{fmt_rub(row['stars'])} ⭐ · {fmt_rub(row['rub'])} ₽"
        text += (f"\n\n<b>{label}</b>\n"
                 f"Получили {fmt_rub(row['sent'])} · нажали {fmt_rub(row['clicked'])} ({click_rate})\n"
                 f"Купили {fmt_rub(row['buyers'])} ({buyer_rate} от клика · {send_cr} от отпр.)\n"
                 f"Выручка <b>{revenue}</b> · /100 отпр.: <b>{per_100}</b>")
        rich += f'<h3>{label}</h3>' + rich_table([
            ('Получили / нажали', f"{fmt_rub(row['sent'])} / {fmt_rub(row['clicked'])} ({click_rate})"),
            ('Купили (CR)', f"{fmt_rub(row['buyers'])} ({buyer_rate} клик · {send_cr} отпр.)"),
            ('Заказов / выручка', f"{fmt_rub(row['orders'])} · {revenue}"),
            ('Доход / 100 отпр.', per_100),
        ])
    if not metrics:
        empty = 'За этот период нет зафиксированных отправок.'
        text += f'\n\n{empty}'
        rich += f'<p>{empty}</p>'
    note = ('Период по дате отправки. Прочтения Telegram не сообщает. '
            f'Заказ относится к последнему переходу по кнопке до выставления счёта. '
            f'Оплата учитывается в течение {CAMPAIGN_WINDOW_DAYS} дней с отправки.')
    await screen(call, f'{text}\n\n<i>{note}</i>', rich_html=rich + f'<footer>{note}</footer>', reply_markup=kb(
        report_period_buttons('campaigns', period),
        (cb('🧪 Тест автопромо', 'adm:experiment:promo'),),
        (cb('◀️ Аналитика', f'adm:stats:{period}'),),
    ))


async def _owner_report(target, heading: str, facts, markup, *, note: str = ''):
    text = f'<b>{esc(heading)}</b>\n\n' + '\n'.join(f'{esc(key)} · <b>{esc(value)}</b>' for key, value in facts)
    rich = f'<h2>{esc(heading)}</h2>' + (rich_table(facts) if facts else '')
    if note:
        text += f'\n\n<i>{esc(note)}</i>'
        rich += f'<footer>{esc(note)}</footer>'
    await screen(target, text, reply_markup=markup, rich_html=rich)


def _signed_rubles(value: float) -> str:
    value = round(value, 2)
    sign = '+' if value > 0 else '−' if value < 0 else ''
    return f'{sign}{fmt_money(abs(value))} ₽'


@router.callback_query(F.data.regexp(r'^adm:salesflow:(1|7|30|all)$'))
async def exact_sales_funnel(call: CallbackQuery, db: Database):
    await call.answer()
    period = call.data.rsplit(':', 1)[1]
    report = await owner_sales_funnel(db, period_days(period))
    stages = (('Уникальные заявители', 'applicants'), ('Запустили бота', 'started'),
              ('Открыли карточку', 'cards'), ('Получили счёт', 'invoices'),
              ('Оплатили', 'paid'), ('Получили доступ', 'delivered'))
    facts = [('Всего заявок', fmt_rub(report['requests']))]
    previous = None
    for label, key in stages:
        count = report[key]
        value = fmt_rub(count) if previous is None else f'{fmt_rub(count)} · {conversion(count, previous)}'
        facts.append((label, value))
        previous = count
    periods = report_period_buttons('salesflow', period)
    markup = kb(periods[:2], periods[2:],
                (cb('💎 Доход по источникам', f'adm:traffic:{period}:0:-:0'),),
                (cb('⚠️ Что проверить', 'adm:issues'), cb('‹ Аналитика', f'adm:stats:{period}:owner')))
    note = (f'Мой трафик · {TRAFFIC_DAYS} дней с заявки. Проценты от предыдущего шага. '
            'Карточка, счёт, оплата и выдача связаны по заявке, товару и заказу. '
            'Старые покупки с пропущенным этапом остаются в отчёте дохода.')
    await _owner_report(call, f'📊 Воронка продаж · {REPORT_PERIODS[period]}', facts, markup, note=note)


@router.callback_query(F.data.regexp(r'^adm:traffic:(1|7|30|all):(0|-[0-9]{1,16}):(-|unknown|[a-f0-9]{24}):[0-9]{1,4}$'))
async def owner_traffic_screen(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, raw_chat, raw_invite, raw_page = call.data.split(':')
    chat_id = int(raw_chat) or None
    invite = None if raw_invite == '-' else raw_invite
    page = int(raw_page)
    days = period_days(period)
    (totals,) = await traffic_revenue(db, days, chat_id=chat_id, invite_source=invite)
    channel = await db.read('SELECT title,owner_type,partner_id,is_admin,can_invite FROM welcome_channels WHERE chat_id=?',
                            (chat_id,)) if chat_id else None
    label = (channel or {}).get('title') or (str(chat_id) if chat_id else 'Все мои каналы')
    if invite:
        label += ' · ' + (await db.read('''SELECT COALESCE(MAX(NULLIF(invite_label,'')),'Без метки') AS label
            FROM greeting_events WHERE chat_id=? AND invite_source=? AND partner_id IS NULL''',
            (chat_id, invite)))['label']
    external = totals['applicants'] * REQUEST_RATE_RUB
    net = totals['bot_rub']
    facts = [("Источник", label[:75]),
             ('Заявки (уникальные / событий)', f"{fmt_rub(totals['applicants'])} / {fmt_rub(totals['requests'])}"),
             ('Покупатели / заказы', f"{fmt_rub(totals['buyers'])} / {fmt_rub(totals['orders'])}"),
             ('Бот после комиссий', f'≈ {fmt_money(net)} ₽'),
             ('Доход бота на заявку', f"≈ {fmt_money(net / totals['applicants'])} ₽" if totals['applicants'] else '—'),
             ('Юра · за уникальных', f'{fmt_rub(external)} ₽'),
             ('Бот − Юра', _signed_rubles(net - external))]
    if totals['open_window']:
        facts.append(('Уникальных с открытым окном', fmt_rub(totals['open_window'])))
    rows = []
    if invite is None:
        items = await traffic_revenue(db, days, chat_id=chat_id, groups=True, limit=5, offset=page * 4)
        for item in items[:4]:
            route = (f"adm:traffic:{period}:{chat_id}:{item['source']}:0" if chat_id
                     else f"adm:traffic:{period}:{item['source']}:-:0")
            rows.append((cb(f"{item['title'][:28]} · {fmt_rub(item['applicants'])}", route),))
            per_request = fmt_money(item['bot_rub'] / item['applicants']) if item['applicants'] else '0'
            gap = _signed_rubles(item['bot_rub'] - item['applicants'] * REQUEST_RATE_RUB)
            facts.append((item['title'][:32], f'≈ {per_request} ₽/заявка · {gap} к Юре'))
        rows.append(pager(f'adm:traffic:{period}:{raw_chat}:-', page, len(items) > 4))
    periods = report_period_buttons('traffic', period, f':{raw_chat}:{raw_invite}:0')
    rows.extend((periods[:2], periods[2:]))
    if channel and invite is None and channel['owner_type'] == 'owner' and channel['partner_id'] is None:
        if channel['is_admin'] and channel['can_invite'] and not await db.paid_channel(chat_id):
            rows.append((cb('➕ Именная ссылка', f'adm:trafficinvite:{period}:{chat_id}'),))
    if chat_id:
        back = f'adm:traffic:{period}:{chat_id if invite else 0}:-:0'
    else:
        back = f'adm:stats:{period}:owner'
    rows.append((cb('‹ Назад', back),))
    note = (f'Отбор по дате заявки (уникальные пользователи; повторные нажатия не дублируются). '
            f'Учитываются связанные оплаты в течение {TRAFFIC_DAYS} дней с заявки. '
            f'Юра — {REQUEST_RATE_RUB} ₽. Stars по курсу настроек. Старые и нераспознанные ссылки идут в «Без метки».')
    await _owner_report(call, f'💎 Бот или Юра · {REPORT_PERIODS[period]}', facts, kb(*rows), note=note)


@router.callback_query(F.data.regexp(r'^adm:trafficinvite:(1|7|30|all):-[0-9]{1,16}$'))
async def traffic_invite_start(call: CallbackQuery, state: FSMContext):
    await call.answer()
    _, _, period, chat_id = call.data.split(':')
    await state.update_data(traffic_chat=int(chat_id), traffic_period=period)
    await state.set_state(AdminState.traffic_invite)
    await screen(call, 'Введи название ссылки для отчёта. До 32 символов.',
                 reply_markup=form_nav('Отмена', f'adm:traffic:{period}:{chat_id}:-:0'))


@router.message(AdminState.traffic_invite, F.text)
async def traffic_invite_create(message: Message, state: FSMContext, db: Database, bot: Bot):
    data = await state.get_data()
    chat_id, period = data['traffic_chat'], data['traffic_period']
    label = ' '.join(message.text.split())
    if not 1 <= len(label.encode('utf-16-le')) // 2 <= 32:
        return await message.answer('Нужно от 1 до 32 символов.')
    channel = await db.read("""SELECT 1 FROM welcome_channels WHERE chat_id=? AND owner_type='owner'
        AND partner_id IS NULL AND is_admin=1 AND can_invite=1""", (chat_id,))
    back = form_nav('‹ К отчёту канала', f'adm:traffic:{period}:{chat_id}:-:0')
    if not channel or await db.paid_channel(chat_id):
        await state.clear()
        return await message.answer('Ссылка доступна для своего канала привлечения с правом приглашать.', reply_markup=back)
    try:
        invite = await bot.create_chat_invite_link(chat_id, name=label, creates_join_request=True)
    except TelegramAPIError:
        await state.clear()
        return await message.answer('Telegram не смог создать ссылку. Проверь права бота в канале.', reply_markup=back)
    await state.clear()
    await db.audit(message.from_user.id, 'traffic_invite_created', f'{chat_id}:{label}')
    await message.answer(f'<b>{esc(label)}</b>\n\n<code>{esc(invite.invite_link)}</code>', reply_markup=back)


_ISSUE_REASONS = {'rejected': 'Создание отклонено', 'uncertain': 'Нет ответа кассы', 'refund': 'Возврат на сверке',
                  'manual': 'Ручная проверка', 'check': 'Ошибка сверки платежа',
                  'access': 'Выдача в очереди', 'retry': 'Повтор выдачи запланирован'}


@router.callback_query(F.data == 'adm:issues')
@router.callback_query(F.data.regexp(r'^adm:issues:(invoice|reconcile|delivery):[0-9]{1,4}$'))
async def owner_order_issues(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    if len(parts) == 2:
        counts = await order_issue_counts(db)
        facts = [(label, fmt_rub(counts[key])) for key, label in ISSUE_LABELS.items()]
        rows = [(cb(f'{label} · {counts[key]}', f'adm:issues:{key}:0',
                    style='danger' if counts[key] else None),) for key, label in ISSUE_LABELS.items()]
        rows.append((cb('‹ Панель управления', 'adm:home'),))
        return await _owner_report(call, '⚠️ Что проверить', facts, kb(*rows),
                                   note='Сбои создания за 24 часа, открытая сверка и задержки выдачи.')
    kind, page = parts[2], int(parts[3])
    issues = await order_issues(db, kind, 6, page * 5)
    facts, rows = [], []
    for item in issues[:5]:
        facts.append((item['title'][:34], f"{_ISSUE_REASONS.get(item['reason'], 'Проверка')} · {short_date(item['since'])}"))
        rows.append((cb(f"{item['id'][:8]} · {item['title'][:22]}", f"adm:order:{item['id']}"),))
    rows.extend((pager(f'adm:issues:{kind}', page, len(issues) > 5), (cb('‹ Что проверить', 'adm:issues'),)))
    await _owner_report(call, ISSUE_LABELS[kind], facts, kb(*rows), note='' if issues else 'Очередь пуста.')


@router.callback_query(F.data.regexp(r'^adm:experiment:(layout|promo)(?::(?:start|[0-9]{1,16}|stop:[0-9]{1,16}))?$'))
async def owner_experiment_screen(call: CallbackQuery, db: Database):
    parts = call.data.split(':')
    kind = parts[2]
    action = parts[3] if len(parts) > 3 else ''
    if action == 'start':
        changed = await change_experiment(db, call.from_user.id, kind)
        await call.answer('Тест запущен' if changed else 'Тест уже идёт')
    elif action == 'stop':
        await change_experiment(db, call.from_user.id, kind, stop_id=int(parts[4]))
        await call.answer()
    else:
        await call.answer()
    runs = await db.read('SELECT * FROM sales_experiments WHERE kind=? ORDER BY id DESC LIMIT 4', (kind,), many=True)
    selected = (await db.read('SELECT * FROM sales_experiments WHERE id=? AND kind=?', (int(action), kind))
                if action.isdigit() else runs[0] if runs else None)
    heading = '🧪 A/B-тест витрины' if kind == 'layout' else '🧪 Тест автопромо'
    facts = []
    if kind == 'promo':
        promo_enabled = (await db.setting('promo_push_enabled') or {}).get('value') == '1'
        facts.append(('Автопуш', 'Включён' if promo_enabled else 'Выключен в настройках'))
    if selected:
        facts.append((f"Запуск №{selected['id']}", 'Идёт' if selected['ended_at'] is None else 'Завершён'))
        results = {row['variant']: row for row in await experiment_results(db, selected)}
        labels = LAYOUT_LABELS if kind == 'layout' else {'sent': 'С промопушем', 'holdout': 'Контрольная группа'}
        variants = VARIANTS[kind]
        reach_label = 'увидели' if kind == 'layout' else 'получили пуш'
        for variant in variants:
            row = results.get(variant, {})
            measured, buyers = row.get('measured', 0), row.get('buyers', 0)
            earned = f"≈ {fmt_money(row['net'] / measured)} ₽/чел." if measured else '—'
            facts.extend(((labels[variant], f"{row.get('assigned', 0)} в группе · {row.get('exposed', 0)} {reach_label}"),
                          ('Данные за полное окно', f'{measured} чел. · {buyers} купили ({conversion(buyers, measured)}) · {earned}')))
        if all(results.get(variant, {}).get('measured') for variant in variants):
            a, b = (results[variant] for variant in variants)
            points = 100 * (a['buyers'] / a['measured'] - b['buyers'] / b['measured'])
            revenue = a['net'] / a['measured'] - b['net'] / b['measured']
            comparison = 'Инлайн − пост' if kind == 'layout' else 'Пуш − контроль'
            facts.append((comparison, f"{points:+.1f}".replace('.', ',') + f' п. п. · {_signed_rubles(revenue)}/чел.'))
    rows = []
    if not any(run['ended_at'] is None for run in runs):
        rows.append((cb('▶ Запустить', f'adm:experiment:{kind}:start', style='success'),))
    elif selected and selected['ended_at'] is None:
        rows.append((cb('⏹ Завершить', f"adm:experiment:{kind}:stop:{selected['id']}"),))
    rows.extend((cb(f"Запуск №{run['id']} · {short_date(run['started_at'])[:10]}", f"adm:experiment:{kind}:{run['id']}"),)
                for run in runs if not selected or run['id'] != selected['id'])
    rows.append((cb('🔄 Обновить', f'adm:experiment:{kind}'),
                 cb('‹ Назад', 'adm:layout' if kind == 'layout' else 'adm:campaigns:7')))
    note = (f'Две группы новых пользователей своего трафика. Оплаты за {EXPERIMENT_DAYS} дней с первого показа.'
            if kind == 'layout' else f'Свой трафик, подходящий для автоматического промопуша. '
            f'Оплаты за {EXPERIMENT_DAYS} дней с распределения. Контрольная группа этот автопуш пропускает.')
    await _owner_report(call, heading, facts, kb(*rows), note=note)


async def _render_greeting_funnel(call: CallbackQuery, db: Database, period: str, chat_id: int, *, source: str = 'all'):
    days = period_days(period)
    funnel = await acquisition_summary(db, days, chat_id or None, source=source)
    channel = await db.read('SELECT title FROM welcome_channels WHERE chat_id=?', (chat_id,)) if chat_id else None
    source_tag = {'all': '', 'owner': ' (Мои каналы)', 'partner': ' (Партнёрские)'}[source]
    title = (channel['title'] if channel else '') or (str(chat_id) if chat_id else f'Все каналы{source_tag}')
    applicants, delivered, started, issued, buyers = (funnel[key] for key in (
        'applicants', 'delivered', 'started', 'issued', 'buyers',
    ))
    facts = [
        ('Записей о заявках', funnel['requests']),
        ('Уникальные заявители', applicants),
        ('Получили приветствие', f'{delivered} · {conversion(delivered, applicants)} от заявителей'),
        ('Нажали /start', f'{started} · {conversion(started, applicants)} от заявителей'),
        ('Получили счёт', f'{issued} · {conversion(issued, started)} от запустивших'),
        ('Оплатили', f'{buyers} · {conversion(buyers, issued)} от получивших счёт'),
        ('Первые оплаты', funnel['first_buyers']),
        ('Повторные оплаты', f'{funnel["repeat_payments"]} от {funnel["repeat_buyers"]} покупателей'),
    ]
    heading = f'👋 Воронка по заявкам · {REPORT_PERIODS[period]}'
    note = ('Период по дате заявки. Повторы одного события объединяются. '
            'Несколько приветствий одному человеку считаются как одно. '
            f'/start без метки относится к последней заявке за {TOUCH_WINDOW_DAYS} дней. '
            'Возвраты и ручные выдачи исключены.')
    body = '\n'.join(f'{label} · <b>{value}</b>' for label, value in facts)
    text = f'<b>{heading}</b>\n{esc(title[:100])}\n\n{body}\n\n<i>{note}</i>'
    rich = f'<h2>{heading}</h2><p>{esc(title[:100])}</p>' + rich_table(facts) + f'<footer>{note}</footer>'
    rows = []
    if not chat_id:
        rows.append((
            cb('🌍 Все', f'adm:funnelsrc:{period}:all', style='primary' if source == 'all' else None),
            cb('💎 Мои', f'adm:funnelsrc:{period}:owner', style='primary' if source == 'owner' else None),
            cb('🤝 Партнёрские', f'adm:funnelsrc:{period}:partner', style='primary' if source == 'partner' else None),
        ))
        rows.append(report_period_buttons('funnelsrc', period, f':{source}') if source != 'all'
                    else report_period_buttons('funnel', period, ':0'))
        src_sql = ('AND e.partner_id IS NULL' if source == 'owner'
                   else 'AND e.partner_id IS NOT NULL' if source == 'partner' else '')
        channels = await db.read(f"""SELECT e.chat_id,c.title,COUNT(DISTINCT e.user_id) AS n
            FROM greeting_events e LEFT JOIN welcome_channels c ON c.chat_id=e.chat_id
            WHERE e.requested_at>=? {src_sql} GROUP BY e.chat_id ORDER BY n DESC,e.chat_id LIMIT 6""",
            (request_cutoff(days),), many=True)
        rows.extend((cb(f"📢 {(c['title'] or ('Канал ' + str(c['chat_id'])))[:30]} · {fmt_rub(c['n'])}",
                        f"adm:funnel:{period}:{c['chat_id']}"),) for c in channels)
    else:
        rows.append(report_period_buttons('funnel', period, f':{chat_id}'))
        rows.append((cb('◀️ Все каналы', f'adm:funnel:{period}:0'),))
    product_suffix = f':{chat_id}:0' if chat_id else (f':src:{source}:0' if source != 'all' else ':0')
    stats_suffix = '' if chat_id or source == 'all' else f':{source}'
    rows.append((cb('📦 Продажи товаров', f'adm:products:{period}{product_suffix}'),
                 cb('◀️ Аналитика', f'adm:stats:{period}{stats_suffix}')))
    await screen(call, text, reply_markup=kb(*rows), rich_html=rich)


@router.callback_query(F.data.regexp(r'^adm:funnel:(1|7|30|all):(?:0|-[0-9]{1,16})$'))
async def greeting_funnel(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, channel_id = call.data.split(':')
    await _render_greeting_funnel(call, db, period, int(channel_id), source='all')


@router.callback_query(F.data.regexp(r'^adm:funnelsrc:(1|7|30|all):(all|owner|partner)$'))
async def greeting_funnel_source(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source = call.data.split(':')
    await _render_greeting_funnel(call, db, period, 0, source=source)


@router.callback_query(F.data.regexp(r'^adm:products:(1|7|30|all):(?:(?:src:(all|owner|partner):)|(?:-[0-9]{1,16}:))?[0-9]{1,6}$'))
async def products_report(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    period = parts[2]
    chat_id, source = None, 'all'
    if len(parts) == 6 and parts[3] == 'src':
        source, page = parts[4], int(parts[5])
    elif len(parts) == 5:
        chat_id, page = int(parts[3]), int(parts[4])
    else:
        page = int(parts[3])
    items = await product_sales(db, period_days(period), PAGE_SIZE + 1, page * PAGE_SIZE,
                                chat_id=chat_id, source=source)
    facts = [
        (item['title'][:75],
         f"Заказов {fmt_rub(item['sales'])} · покупателей {fmt_rub(item['buyers'])} · "
         f"{fmt_rub(item['stars'])} ⭐ · {fmt_rub(item['rub'])} ₽")
        for item in items[:PAGE_SIZE]
    ]
    source_tag = {'all': '', 'owner': ' (Мои)', 'partner': ' (Партнёрские)'}[source]
    heading = f'📦 Продажи товаров{source_tag} · {REPORT_PERIODS[period]}'
    context = f'Страница {page + 1}'
    if chat_id:
        channel = await db.read('SELECT title FROM welcome_channels WHERE chat_id=?', (chat_id,))
        channel_title = (channel or {}).get('title') or str(chat_id)
        context = f'{channel_title[:100]} · {context}'
    context = esc(context)
    empty = 'За этот период продаж нет.'
    body = '\n\n'.join(f'<b>{esc(title)}</b>\n{summary}' for title, summary in facts) or empty
    note = (('Покупки отнесены к каналу по источнику заказа. Показаны и активные товары с нулём продаж. '
             if chat_id else '')
            + 'Период по дате оплаты. Возвраты и ручные выдачи исключены.')
    suffix = f':{chat_id}' if chat_id else (f':src:{source}' if source != 'all' else '')
    source_row = () if chat_id else ((
        cb('🌍 Все', f'adm:products:{period}:0', style='primary' if source == 'all' else None),
        cb('💎 Мои', f'adm:products:{period}:src:owner:0', style='primary' if source == 'owner' else None),
        cb('🤝 Партнёры', f'adm:products:{period}:src:partner:0', style='primary' if source == 'partner' else None),
    ),)
    funnel_route = f'adm:funnel:{period}:{chat_id or 0}' if (chat_id or source == 'all') else f'adm:funnelsrc:{period}:{source}'
    stats_route = f'adm:stats:{period}' if (chat_id or source == 'all') else f'adm:stats:{period}:{source}'
    await screen(call, f'<b>{heading}</b>\n{context}\n\n{body}\n\n<i>{note}</i>', reply_markup=kb(
        *source_row,
        report_period_buttons('products', period, f'{suffix}:0'),
        pager(f'adm:products:{period}{suffix}', page, len(items) > PAGE_SIZE),
        (cb('👋 Воронка', funnel_route), cb('◀️ Аналитика', stats_route)),
    ), rich_html=f'<h2>{heading}</h2><p>{context}</p>' + (rich_table(facts) if facts else f'<p>{empty}</p>')
        + f'<footer>{note}</footer>')


VIEWS_PAGE_SIZE = 5
_VIEW_SOURCE_TAGS = {'all': '', 'owner': ' · Мой трафик', 'partner': ' · Партнёры'}
_CR_LIFT_LABELS = (
    ('reviews', '⭐ Отзывы'),
    ('stats', '📊 Статистика'),
    ('info', '💎 О клубе'),
    ('help', '💬 Помощь'),
)


def _paginate_view_items(items: list[dict], page: int) -> tuple[int, int, list[dict], bool]:
    total_pages = max(1, (len(items) + VIEWS_PAGE_SIZE - 1) // VIEWS_PAGE_SIZE)
    clamped = min(page, total_pages - 1)
    start = clamped * VIEWS_PAGE_SIZE
    end = start + VIEWS_PAGE_SIZE
    return clamped, total_pages, items[start:end], end < len(items)


def _view_tariff_display_title(item: dict) -> str:
    tag = ' [микрооффер]' if item['micro_offer'] else (' [скрыт]' if not item['active'] else '')
    return item['title'][:60] + tag


def _fmt_duration_short(seconds: int | None) -> str:
    if seconds is None:
        return '—'
    if seconds < 60:
        return f'{seconds} сек'
    if seconds < 3600:
        return f'{max(1, round(seconds / 60))} мин'
    if seconds < 86400:
        hours, rem = divmod(round(seconds / 60), 60)
        return f'{hours} ч {rem} м' if rem else f'{hours} ч'
    days, rem_h = divmod(round(seconds / 3600), 24)
    return f'{days} д {rem_h} ч' if rem_h else f'{days} д'


def _views_source_tabs(route_prefix: str, period: str, source: str, suffix: str = '') -> tuple:
    return (
        cb('🌍 Все', f'adm:{route_prefix}:{period}:all{suffix}', style='primary' if source == 'all' else None),
        cb('💎 Мои', f'adm:{route_prefix}:{period}:owner{suffix}', style='primary' if source == 'owner' else None),
        cb('🤝 Партнёры', f'adm:{route_prefix}:{period}:partner{suffix}', style='primary' if source == 'partner' else None),
    )


def _stats_back_cb(period: str, source: str) -> str:
    return f'adm:stats:{period}' if source == 'all' else f'adm:stats:{period}:{source}'


@router.callback_query(F.data.regexp(r'^adm:views:(1|7|30|all):(all|owner|partner)(?::([0-9]{1,4}))?$'))
async def views_report(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    period = parts[2]
    source = parts[3]
    page = int(parts[4]) if len(parts) >= 5 else 0
    days = period_days(period)
    summary = await screen_views_summary(db, days, source=source)
    all_tariffs = await tariff_views_report(db, days, source=source)
    page, total_pages, page_items, has_more = _paginate_view_items(all_tariffs, page)

    base = summary['base_users']
    mf = summary['micro_funnel']
    scr = summary['screens']
    source_tag = _VIEW_SOURCE_TAGS[source]
    heading = f'👁 Просмотры экранов{source_tag} · {REPORT_PERIODS[period]}'
    drop = _biggest_dropoff([
        ('Каталог', mf['catalog']),
        ('Товар', mf['any_tariff']),
        ('Оплата', mf['any_checkout']),
        ('Покупка', mf['buyers']),
    ])
    funnel_lines = [
        f"Аудитория · <b>{fmt_rub(base)}</b> чел.",
        f"Каталог · <b>{fmt_rub(mf['catalog'])}</b> ({conversion(mf['catalog'], base)})",
        f"Товар · <b>{fmt_rub(mf['any_tariff'])}</b> ({conversion(mf['any_tariff'], mf['catalog'])} от кат.)",
        f"«Что внутри?» · <b>{fmt_rub(mf['any_preview'])}</b> ({conversion(mf['any_preview'], mf['any_tariff'])} от тов.)",
        f"Оплата · <b>{fmt_rub(mf['any_checkout'])}</b> ({conversion(mf['any_checkout'], mf['any_tariff'])} от тов.)",
        f"Купили · <b>{fmt_rub(mf['buyers'])}</b> ({conversion(mf['buyers'], mf['any_checkout'])} от опл.)",
    ]
    if drop:
        funnel_lines.append(f"🔻 Главная потеря · <b>{drop[0]}</b> (−{drop[2]:.0f}%, −{fmt_rub(drop[1])})")
    screen_rows = []
    for key, label in (('catalog', '📱 Каталог'), ('stats', '📊 Статистика'), ('reviews', '⭐ Отзывы'),
                       ('help', '💬 Помощь'), ('info', '💎 О клубе')):
        viewers, views = scr[key]['users'], scr[key]['views']
        screen_rows.append((label, f'{fmt_rub(viewers)} чел. ({conversion(viewers, base)}) · {fmt_rub(views)} откр.'))
    text_lines = [
        f'<b>{heading}</b>',
        '━━━━━━━━━━━━━━━━━━',
        '<b>Воронка витрины</b>',
        *funnel_lines,
        '',
        '<b>Общие экраны</b>',
        *[f'{label} · <b>{value}</b>' for label, value in screen_rows],
        '',
        f'<b>Товары (стр. {page + 1} из {total_pages})</b>',
    ]
    tariff_rich_sections: list[str] = []
    for idx, item in enumerate(page_items):
        display_title = _view_tariff_display_title(item)
        pct_base = conversion(item['viewers'], base)
        pct_prev = conversion(item['preview_users'], item['preview_base'])
        pct_prev_aud = conversion(item['preview_users'], base)
        has_prev = item['has_preview_section'] or item['preview_users']
        pct_chk = conversion(item['checkout_users'], item['checkout_base'])
        cohort_cr = conversion(item['viewed_buyers'], item['viewers'])
        med = _fmt_duration_short(item['median_buy_sec'])
        avg = _fmt_duration_short(item['avg_buy_sec'])
        rpv_text = (
            f"{fmt_money(item['rpv_rub'])} ₽ / {fmt_money(item['rpv_stars'])} ⭐"
            if item['viewers'] > 0 else '—'
        )
        prev_text = (
            f"<b>{fmt_rub(item['preview_users'])}</b> ({pct_prev} · ауд. {pct_prev_aud})"
            if has_prev else 'не настроен'
        )
        prev_rich = (
            f"{fmt_rub(item['preview_users'])} ({pct_prev} · ауд. {pct_prev_aud})"
            if has_prev else 'не настроен'
        )
        if idx:
            text_lines.append('')
        text_lines.extend([
            f'<b>{esc(display_title)}</b>',
            f"Открыли · <b>{fmt_rub(item['viewers'])}</b> ({pct_base}) · «Внутри»: {prev_text}",
            f"Оплата · <b>{fmt_rub(item['checkout_users'])}</b> ({pct_chk}) · Купили · <b>{fmt_rub(item['buyers'])}</b> (CR {cohort_cr})",
            f'Время · мед. <b>{med}</b> / ср. <b>{avg}</b> · RPV <b>{rpv_text}</b>',
        ])
        tariff_rich_sections.append(
            f'<h3>{esc(display_title)}</h3>' + rich_table([
                ('Открыли / «Внутри»', f"{fmt_rub(item['viewers'])} ({pct_base}) · {prev_rich}"),
                ('Оплата / Купили', f"{fmt_rub(item['checkout_users'])} ({pct_chk}) · {fmt_rub(item['buyers'])} (CR {cohort_cr})"),
                ('Время / RPV', f'мед. {med} · ср. {avg} · {rpv_text}'),
            ])
        )
    if not page_items:
        text_lines.append('Товаров и просмотров за период пока нет.')

    note = ('Уникальные зрители считаются по человеку. CR — доля купивших среди смотревших товар за период; '
            'время до покупки — от 1-го открытия карточки до 1-й оплаты.')
    text_lines.extend(['', f'<i>{note}</i>'])

    rich_funnel_rows = [
        ('Аудитория периода', f'{fmt_rub(base)} чел.'),
        ('Каталог', f"{fmt_rub(mf['catalog'])} ({conversion(mf['catalog'], base)})"),
        ('Карточка товара', f"{fmt_rub(mf['any_tariff'])} ({conversion(mf['any_tariff'], mf['catalog'])} от кат.)"),
        ('«Что внутри?»', f"{fmt_rub(mf['any_preview'])} ({conversion(mf['any_preview'], mf['any_tariff'])} от тов.)"),
        ('Экран оплаты', f"{fmt_rub(mf['any_checkout'])} ({conversion(mf['any_checkout'], mf['any_tariff'])} от тов.)"),
        ('Купили', f"{fmt_rub(mf['buyers'])} ({conversion(mf['buyers'], mf['any_checkout'])} от опл.)"),
    ]
    if drop:
        rich_funnel_rows.append(('🔻 Главная потеря', f'{drop[0]} (−{drop[2]:.0f}%)'))
    rich_html = (
        f'<h2>{heading}</h2>'
        f'<h3>Воронка витрины</h3>' + rich_table(rich_funnel_rows)
        + '<h3>Общие экраны</h3>' + rich_table(screen_rows)
        + (''.join(tariff_rich_sections) if tariff_rich_sections else '<h3>Товары</h3><p>Товаров и просмотров за период пока нет.</p>')
        + f'<footer>{note}</footer>'
    )
    rows = [
        _views_source_tabs('views', period, source, ':0'),
        report_period_buttons('views', period, f':{source}:0'),
        *[(cb(f'🔍 {button_tariff_name(item["title"], max_len=28)}',
              f'adm:views:t:{item["tariff_id"]}:{period}:{source}'),)
          for item in page_items],
    ]
    if len(all_tariffs) > VIEWS_PAGE_SIZE:
        rows.append(pager(f'adm:views:{period}:{source}', page, has_more))
    rows.append((
        cb('📖 Что внутри?', f'adm:views:preview:{period}:{source}:0'),
        cb('🔀 Перетоки', f'adm:views:flow:{period}:{source}'),
        cb('💳 Оплаты', f'adm:views:pay:{period}:{source}'),
    ))
    rows.append((cb('◀️ Аналитика', _stats_back_cb(period, source)),))
    await screen(call, '\n'.join(text_lines), reply_markup=kb(*rows), rich_html=rich_html)


@router.callback_query(F.data.regexp(r'^adm:views:preview:(1|7|30|all):(all|owner|partner)(?::([0-9]{1,4}))?$'))
async def views_preview_report(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    period = parts[3]
    source = parts[4]
    page = int(parts[5]) if len(parts) >= 6 else 0
    days = period_days(period)
    summary = await screen_views_summary(db, days, source=source)
    all_tariffs = await tariff_preview_views_report(db, days, source=source)
    page, total_pages, page_items, has_more = _paginate_view_items(all_tariffs, page)

    base = summary['base_users']
    source_tag = _VIEW_SOURCE_TAGS[source]
    heading = f'📖 «Что внутри?» по товарам{source_tag} · {REPORT_PERIODS[period]}'
    text_lines = [
        f'<b>{heading}</b>',
        '',
        f'Аудитория периода · <b>{fmt_rub(base)}</b> чел.',
        f'<b>Товары (стр. {page + 1} из {total_pages})</b>',
    ]
    rich_sections: list[str] = []
    for idx, item in enumerate(page_items):
        display_title = _view_tariff_display_title(item)
        pv = item['preview_users']
        pct_aud = conversion(pv, base)
        pct_card = conversion(pv, item['preview_base'])
        pv_views = item['preview_total_views']
        pv_repeat = item['preview_repeat_users']
        avg_pv = fmt_money(item['preview_avg_views'])
        pv_chk = item['preview_checkout_users']
        pct_chk = conversion(pv_chk, pv)
        pv_buy = item['preview_buyers']
        cr_pv = conversion(pv_buy, pv)
        lift = item['preview_lift']
        cr_with = conversion(lift['with_buyers'], lift['with_users'])
        cr_without = conversion(lift['without_buyers'], lift['without_users'])
        has_prev = item['has_preview_section'] or pv > 0
        if idx:
            text_lines.append('')
        text_lines.append(f'<b>{esc(display_title)}</b>')
        if not has_prev:
            text_lines.append('Раздел «Что внутри?» не настроен · 0 просмотров')
            rich_sections.append(f'<h3>{esc(display_title)}</h3><p>Раздел «Что внутри?» не настроен · 0 просмотров</p>')
            continue
        text_lines.extend([
            f'Открыли · <b>{fmt_rub(pv)}</b> ({pct_aud} от ауд. · {pct_card} от карточки)',
            f'Повторы · <b>{fmt_rub(pv_views)}</b> откр. (2+: <b>{fmt_rub(pv_repeat)}</b>, ср. {avg_pv})',
            f'Оплата · <b>{fmt_rub(pv_chk)}</b> ({pct_chk}) · Купили · <b>{fmt_rub(pv_buy)}</b> (CR {cr_pv})',
            f'Эффект · с ним <b>{cr_with}</b> ({fmt_rub(lift["with_buyers"])}/{fmt_rub(lift["with_users"])}) vs '
            f'без <b>{cr_without}</b> ({fmt_rub(lift["without_buyers"])}/{fmt_rub(lift["without_users"])})',
        ])
        rich_sections.append(
            f'<h3>{esc(display_title)}</h3>' + rich_table([
                ('Открыли', f'{fmt_rub(pv)} ({pct_aud} ауд. · {pct_card} карт.)'),
                ('Повторы', f'{fmt_rub(pv_views)} откр. · 2+: {fmt_rub(pv_repeat)} · ср. {avg_pv}'),
                ('Оплата / Купили', f'{fmt_rub(pv_chk)} ({pct_chk}) · {fmt_rub(pv_buy)} (CR {cr_pv})'),
                ('С «Внутри» vs без', f'{cr_with} vs {cr_without}'),
            ])
        )
    if not page_items:
        text_lines.append('Товаров и просмотров за период пока нет.')

    note = ('Показано отдельно по каждому товару: 1 человек = 1 уникальный просмотр «Что внутри?» этого товара. '
            'CR — покупки этого товара среди смотревших его раздел «Что внутри?» за период.')
    text_lines.extend(['', f'<i>{note}</i>'])

    rich_html = (
        f'<h2>{heading}</h2>'
        f'<p>Аудитория периода: <b>{fmt_rub(base)}</b> чел. · стр. {page + 1} из {total_pages}</p>'
        + (''.join(rich_sections) if rich_sections else '<p>Товаров и просмотров за период пока нет.</p>')
        + f'<footer>{note}</footer>'
    )
    rows = [
        _views_source_tabs('views:preview', period, source, ':0'),
        report_period_buttons('views:preview', period, f':{source}:0'),
        *[(cb(f'🔍 {button_tariff_name(item["title"], max_len=28)}',
              f'adm:views:t:{item["tariff_id"]}:{period}:{source}'),)
          for item in page_items],
    ]
    if len(all_tariffs) > VIEWS_PAGE_SIZE:
        rows.append(pager(f'adm:views:preview:{period}:{source}', page, has_more))
    rows.append((
        cb('◀️ К просмотрам', f'adm:views:{period}:{source}:0'),
        cb('◀️ Аналитика', _stats_back_cb(period, source)),
    ))
    await screen(call, '\n'.join(text_lines), reply_markup=kb(*rows), rich_html=rich_html)


@router.callback_query(F.data.regexp(r'^adm:views:t:([0-9]{1,16}):(1|7|30|all):(all|owner|partner)$'))
async def tariff_views_detail(call: CallbackQuery, db: Database):
    _, _, _, raw_tid, period, source = call.data.split(':')
    tariff_id = int(raw_tid)
    item = await tariff_deep_dive(db, tariff_id, period_days(period), source=source)
    if item is None:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()

    source_tag = _VIEW_SOURCE_TAGS[source]
    title_short = item['title'][:65]
    heading = f'🔍 {esc(title_short)} · {REPORT_PERIODS[period]}{source_tag}'
    base = item['base_users']
    viewers = item['viewers']
    avg_views = fmt_money(item['avg_views_per_user'])
    pct_base = conversion(viewers, base)
    pct_repeat = conversion(item['repeat_viewers'], viewers)
    pct_prev = conversion(item['preview_users'], item['preview_base'])
    pct_chk = conversion(item['checkout_users'], item['checkout_base'])
    cohort_cr = conversion(item['viewed_buyers'], viewers)
    chk_cr = conversion(item['checkout_buyers'], item['checkout_users'])
    rpv_rub = fmt_money(item['rpv_rub']) if viewers > 0 else '—'
    rpv_stars = fmt_money(item['rpv_stars']) if viewers > 0 else '—'
    lift = item['preview_lift']
    cr_with = conversion(lift['with_buyers'], lift['with_users'])
    cr_without = conversion(lift['without_buyers'], lift['without_users'])
    med = _fmt_duration_short(item['median_buy_sec'])
    avg = _fmt_duration_short(item['avg_buy_sec'])
    start_med = _fmt_duration_short(item['start_median_sec'])
    start_avg = _fmt_duration_short(item['start_avg_sec'])

    preview_stat = (
        f"{fmt_rub(item['preview_users'])} ({pct_prev} от карточки · {conversion(item['preview_users'], base)} от ауд. · "
        f"2+: {fmt_rub(item['preview_repeat_users'])})"
        if item['has_preview_section'] or item['preview_users']
        else 'Раздел «Что внутри?» не настроен'
    )
    funnel_rows = [
        ('Уникальные просмотры', f'{fmt_rub(viewers)} ({pct_base})'),
        ('Возвращались 2+ раза', f"{fmt_rub(item['repeat_viewers'])} ({pct_repeat}) · в ср. {avg_views} откр./чел."),
        ('Открыли «Что внутри?»', preview_stat),
        ('Перешли к оплате', f"{fmt_rub(item['checkout_users'])} ({pct_chk})"),
        ('Купили всего (заказов)', f"{fmt_rub(item['buyers'])} ({fmt_rub(item['sales'])}) · CR от просмотра {cohort_cr} · от оплаты {chk_cr}"),
        ('Выручка и RPV', f"{fmt_rub(item['rub'])} ₽ · {fmt_rub(item['stars'])} ⭐ · RPV {rpv_rub} ₽ / {rpv_stars} ⭐"),
    ]
    lift_rows = [
        ('Смотрели «Что внутри?»', f"{cr_with} ({fmt_rub(lift['with_buyers'])}/{fmt_rub(lift['with_users'])})"),
        ('Не смотрели', f"{cr_without} ({fmt_rub(lift['without_buyers'])}/{fmt_rub(lift['without_users'])})"),
    ]
    speed_rows_rich = [
        (f"От карточки товара (n={fmt_rub(item['time_samples'])})", f'медиана {med} · среднее {avg}'),
        ('Корзины скорости', f"≤15 мин: {fmt_rub(item['fast_15m'])} · 15м–3ч: {fmt_rub(item['mid_3h'])} · >3ч: {fmt_rub(item['slow_3h'])}"),
        (f"От /start (n={fmt_rub(item['start_time_samples'])})", f'медиана {start_med} · среднее {start_avg}'),
    ]
    also_rows = [(row['title'][:60], f"{fmt_rub(row['buyers'])} чел.") for row in item['also_bought']]

    text_lines = [
        f'<b>{heading}</b>',
        '',
        '<b>Воронка и интерес</b>',
        *[f'{label} · <b>{value}</b>' for label, value in funnel_rows],
        '',
        '<b>Влияние «Что внутри?» на покупку этого товара</b>',
        *[f'{label} · <b>{value}</b>' for label, value in lift_rows],
        '',
        '<b>Скорость покупки (1-я покупка товара)</b>',
        f"От карточки товара (n={fmt_rub(item['time_samples'])}) · медиана <b>{med}</b> · среднее <b>{avg}</b>",
        f"Корзины скорости · <b>≤15 мин: {fmt_rub(item['fast_15m'])} · 15м–3ч: {fmt_rub(item['mid_3h'])} · &gt;3ч: {fmt_rub(item['slow_3h'])}</b>",
        f"От /start (n={fmt_rub(item['start_time_samples'])}) · медиана <b>{start_med}</b> · среднее <b>{start_avg}</b>",
        '',
        '<b>Что ещё покупали смотревшие этот товар</b>',
    ]
    if item['also_bought']:
        text_lines.extend(
            f"• {esc(row['title'][:55])} — <b>{fmt_rub(row['buyers'])}</b> чел."
            for row in item['also_bought']
        )
    else:
        text_lines.append('Перетоков в другие товары пока нет.')

    rich_html = (
        f'<h2>{heading}</h2>'
        '<h3>Воронка и интерес</h3>' + rich_table(funnel_rows)
        + '<h3>Влияние «Что внутри?» на покупку этого товара</h3>' + rich_table(lift_rows)
        + '<h3>Скорость покупки (1-я покупка товара)</h3>' + rich_table(speed_rows_rich)
        + '<h3>Что ещё покупали смотревшие этот товар</h3>'
        + (rich_table(also_rows) if also_rows else '<p>Перетоков в другие товары пока нет.</p>')
    )
    rows = (
        _views_source_tabs(f'views:t:{tariff_id}', period, source),
        report_period_buttons(f'views:t:{tariff_id}', period, f':{source}'),
        (cb('◀️ К просмотрам', f'adm:views:{period}:{source}:0'),),
    )
    await screen(call, '\n'.join(text_lines), reply_markup=kb(*rows), rich_html=rich_html)


@router.callback_query(F.data.regexp(r'^adm:views:flow:(1|7|30|all):(all|owner|partner)$'))
async def views_behavior_report(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, _, period, source = call.data.split(':')
    report = await behavior_insights_report(db, period_days(period), source=source)
    source_tag = _VIEW_SOURCE_TAGS[source]
    heading = f'🔀 Перетоки и влияние экранов{source_tag} · {REPORT_PERIODS[period]}'

    tr_rich: list[tuple[str, str]] = []
    tr_text: list[str] = []
    for tr in report['transitions']:
        icon = '🔀' if tr['is_cross'] else '✅'
        share = conversion(tr['buyers'], tr['from_total'])
        tr_text.append(
            f"{icon} {esc(tr['from_title'][:32])} → {esc(tr['to_title'][:32])}: "
            f"<b>{fmt_rub(tr['buyers'])} чел.</b> ({share})"
        )
        tr_rich.append((
            f"{icon} {tr['from_title'][:28]} → {tr['to_title'][:28]}",
            f"{fmt_rub(tr['buyers'])} чел. ({share})",
        ))

    up_rich: list[tuple[str, str]] = []
    up_text: list[str] = []
    for up in report['upgrade_paths']:
        up_text.append(
            f"{esc(up['first_title'][:32])} → {esc(up['next_title'][:32])}: "
            f"<b>{fmt_rub(up['buyers'])} чел.</b>"
        )
        up_rich.append((
            f"{up['first_title'][:30]} → {up['next_title'][:30]}",
            f"{fmt_rub(up['buyers'])} чел.",
        ))

    lift_rich: list[tuple[str, str]] = []
    lift_text: list[str] = []
    for key, label in _CR_LIFT_LABELS:
        item = report['screen_cr_lift'][key]
        vu, vb = item['viewed_users'], item['viewed_buyers']
        nvu, nvb = item['not_viewed_users'], item['not_viewed_buyers']
        cr_v = conversion(vb, vu)
        cr_nv = conversion(nvb, nvu)
        lift_text.append(
            f'{label}: Смотрели: <b>{cr_v}</b> ({fmt_rub(vb)}/{fmt_rub(vu)}) · '
            f'Нет: <b>{cr_nv}</b> ({fmt_rub(nvb)}/{fmt_rub(nvu)})'
        )
        lift_rich.append((
            label,
            f'Смотрели: {cr_v} ({fmt_rub(vb)}/{fmt_rub(vu)}) · Нет: {cr_nv} ({fmt_rub(nvb)}/{fmt_rub(nvu)})',
        ))

    prem_rich: list[tuple[str, str]] = []
    prem_text: list[str] = []
    for seg_key, seg_label in (('premium', '⭐ Telegram Premium'), ('regular', '👤 Обычные')):
        seg = report['premium_split'][seg_key]
        view_pct = conversion(seg['tariff_viewers'], seg['users'])
        buy_cr = conversion(seg['buyers'], seg['users'])
        blk_pct = conversion(seg.get('blocked', 0), seg['users'])
        top_text = (
            f"{seg['top_tariff_title'][:28]} ({fmt_rub(seg['top_tariff_viewers'])})"
            if seg['top_tariff_title'] else '—'
        )
        prem_text.append(
            f"{seg_label}\n"
            f"Чел. <b>{fmt_rub(seg['users'])}</b> · забл. <b>{blk_pct}</b> · "
            f"товары <b>{fmt_rub(seg['tariff_viewers'])}</b> ({view_pct})\n"
            f"Купили <b>{fmt_rub(seg['buyers'])}</b> (CR {buy_cr}) · топ: {esc(top_text)}"
        )
        prem_rich.append((
            seg_label,
            f"{fmt_rub(seg['users'])} чел. · забл. {blk_pct} · CR {buy_cr} · топ: {top_text}",
        ))

    text_lines = [
        f'<b>{heading}</b>',
        '',
        '<b>🔀 Перетоки (Первый открытый товар → Первая покупка)</b>',
        *(tr_text or ['Пока недостаточно данных о переходах.']),
        '',
        '<b>⬆️ От какого товара докупают (апгрейды и 2-е покупки)</b>',
        *(up_text or ['Повторных покупок за период пока нет.']),
        '',
        '<b>📊 Влияние общих экранов на покупку (среди смотревших товары)</b>',
        *lift_text,
        '',
        '<b>⭐ Telegram Premium vs Обычные</b>',
        *prem_text,
    ]
    rich_html = (
        f'<h2>{heading}</h2>'
        '<h3>🔀 Перетоки (Первый открытый товар → Первая покупка)</h3>'
        + (rich_table(tr_rich) if tr_rich else '<p>Пока недостаточно данных о переходах.</p>')
        + '<h3>⬆️ От какого товара докупают (апгрейды и 2-е покупки)</h3>'
        + (rich_table(up_rich) if up_rich else '<p>Повторных покупок за период пока нет.</p>')
        + '<h3>📊 Влияние общих экранов на покупку (среди смотревших товары)</h3>' + rich_table(lift_rich)
        + '<h3>⭐ Telegram Premium vs Обычные</h3>' + rich_table(prem_rich)
    )
    rows = (
        _views_source_tabs('views:flow', period, source),
        report_period_buttons('views:flow', period, f':{source}'),
        (cb('📖 «Что внутри?» по товарам', f'adm:views:preview:{period}:{source}:0'),),
        (cb('◀️ К просмотрам', f'adm:views:{period}:{source}:0'),
         cb('◀️ Аналитика', _stats_back_cb(period, source))),
    )
    await screen(call, '\n'.join(text_lines), reply_markup=kb(*rows), rich_html=rich_html)


@router.callback_query(F.data.regexp(r'^adm:views:pay:(1|7|30|all):(all|owner|partner)$'))
async def views_payments_report(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, _, period, source = call.data.split(':')
    funnel = await payment_methods_funnel(db, period_days(period), source=source)
    source_tag = _VIEW_SOURCE_TAGS[source]
    heading = f'💳 Воронка способов оплаты{source_tag} · {REPORT_PERIODS[period]}'

    opened = funnel['checkout_opened_users']
    paid_users = funnel['paid_total_users']
    paid_orders = funnel['paid_total_orders']
    stars = funnel['stars']
    stars_share = conversion(stars['paid_orders'], paid_orders)

    summary_rows = [
        ('Открыли экран оплаты', fmt_rub(opened)),
        ('Оплатили', f'{fmt_rub(paid_users)} ({conversion(paid_users, opened)})'),
        ('Оплачено заказов', fmt_rub(paid_orders)),
    ]
    stars_rows = [
        ('Экран оплаты (с Stars)', fmt_rub(stars['checkout_users'])),
        ('Показано окно Stars', fmt_rub(stars.get('invoice_shown_users', 0))),
        ('Подтвердили pre-checkout', fmt_rub(stars['precheckout_users'])),
        ('Оплатили', f"{fmt_rub(stars['paid_users'])} ({fmt_rub(stars['paid_orders'])} зак., доля {stars_share})"),
        ('Сумма', f"{fmt_rub(stars['stars_sum'])} ⭐"),
    ]
    if stars.get('abandoned_orders'):
        stars_rows.append((
            'Не оплатили / истекли',
            f"{fmt_rub(stars['abandoned_users'])} чел. · {fmt_rub(stars['abandoned_orders'])} зак. · "
            f"{fmt_rub(stars['abandoned_stars'])} ⭐",
        ))
    text_lines = [
        f'<b>{heading}</b>',
        '━━━━━━━━━━━━━━━━━━',
        f'Открыли оплату · <b>{fmt_rub(opened)}</b> · Оплатили · <b>{fmt_rub(paid_users)}</b> ({conversion(paid_users, opened)})',
        f'Оплачено заказов · <b>{fmt_rub(paid_orders)}</b>',
        '',
        '<b>Telegram Stars</b>',
        *[f'{k} · <b>{v}</b>' for k, v in stars_rows],
    ]
    rich_parts = [
        f'<h2>{heading}</h2>',
        '<h3>Сводка</h3>',
        rich_table(summary_rows),
        '<h3>Telegram Stars</h3>',
        rich_table(stars_rows),
    ]
    if funnel['external']:
        text_lines.extend(['', '<b>Внешние кассы</b>'])
        for ext_idx, ext in enumerate(funnel['external']):
            prov_label = PROVIDERS.get(ext['provider'], ext['provider'])
            share_ext = conversion(ext['paid_orders'], paid_orders)
            cr_issued = conversion(ext['paid_users'], ext['issued_users'])
            ext_rows = [
                ('Нажали способ', fmt_rub(ext['clicked_users'])),
                ('Получили счёт', fmt_rub(ext['issued_users'])),
            ]
            if ext['failed_creation_users'] > 0:
                ext_rows.append(('Ошибок создания', fmt_rub(ext['failed_creation_users'])))
            ext_rows.extend([
                ('Оплатили', f"{fmt_rub(ext['paid_users'])} (CR от счёта {cr_issued})"),
                ('Заказов и доля', f"{fmt_rub(ext['paid_orders'])} зак. (доля {share_ext})"),
                ('Сумма', f"{fmt_rub(ext['rub_sum'])} ₽"),
            ])
            if ext.get('abandoned_orders'):
                ext_rows.append((
                    'Не оплатили / истекли',
                    f"{fmt_rub(ext['abandoned_users'])} чел. · {fmt_rub(ext['abandoned_orders'])} зак. · "
                    f"{fmt_rub(ext['abandoned_rub'])} ₽",
                ))
            if ext_idx:
                text_lines.append('')
            text_lines.append(f'<b>{esc(prov_label)}</b>')
            text_lines.extend(f'{k} · <b>{v}</b>' for k, v in ext_rows)
            rich_parts.extend([f'<h3>{esc(prov_label)}</h3>', rich_table(ext_rows)])
    else:
        text_lines.extend(['', 'Платежей через внешние кассы за период не было.'])
        rich_parts.extend(['<h3>Внешние кассы</h3>', '<p>Платежей через внешние кассы за период не было.</p>'])

    note = ('Период считается по дате создания счёта. Stars-кнопка всегда показывается на общем экране оплаты '
            'рядом с СБП и CryptoBot, поэтому конверсию Stars оценивайте по шагу '
            '«Подтвердили окно Stars → Оплатили».')
    text_lines.extend(['', f'<i>{note}</i>'])
    rich_parts.append(f'<footer>{note}</footer>')

    rows = (
        _views_source_tabs('views:pay', period, source),
        report_period_buttons('views:pay', period, f':{source}'),
        (cb('◀️ К просмотрам', f'adm:views:{period}:{source}:0'),
         cb('◀️ Аналитика', _stats_back_cb(period, source))),
    )
    await screen(call, '\n'.join(text_lines), reply_markup=kb(*rows), rich_html=''.join(rich_parts))


AUDIT_ACTIONS = {
    'user_test_flag': 'Пометка тестового аккаунта',
    'order_test_flag': 'Пометка тестового заказа',
    'tariff_delivery_replaced': 'Замена канала или ссылки в товаре',
    'cactus_credit_recorded': 'Сверено зачисление CactusPay',
    'traffic_invite_created': 'Создана именная ссылка',
    'sales_experiment_start': 'Запущен эксперимент',
    'sales_experiment_stop': 'Завершён эксперимент',
    'tariff_new': 'Создание товара', 'tariff_edit': 'Изменение товара',
    'tariff_media': 'Обложка товара', 'tariff_preview_media': 'Медиа «Что внутри?»',
    'section_edit': 'Изменение раздела', 'setting_edit': 'Настройки', 'promo_upsert': 'Сохранение промокода',
    'promo_toggle': 'Статус промокода', 'greeting_setting': 'Режим приветки',
    'greeting_channel': 'Настройки канала', 'greeting_add_channel': 'Подключение канала',
    'manual_payment_approved': 'Ручной платёж подтверждён', 'manual_payment_rejected': 'Ручной платёж отклонён',
    'stars_refund_requested': 'Запрошен возврат Stars', 'stars_refunded': 'Возвращены Stars',
    'grant_access': 'Ручная выдача', 'extend': 'Продление', 'revoke': 'Отзыв доступа',
    'retry_access': 'Повтор выдачи', 'replace_purchase_links': 'Замена ссылок в покупке', 'broadcast': 'Рассылка',
    'broadcast_stopped': 'Остановка рассылки', 'tariff_tier': 'Класс тарифа',
    'retry_revocation': 'Повтор отзыва доступа',
    'promo_push_setting': 'Настройка пушей промокода',
    'promo_push_blast': 'Рассылка пушей промокода',
    'review_add': 'Добавление скрина отзыва',
    'review_edit': 'Изменение отзыва',
    'review_delete': 'Удаление отзыва',
    'review_push_setting': 'Настройка пушей отзывов',
    'review_push_blast': 'Рассылка отзывов',
    'micro_offer_create': 'Создание скрытого микрооффера',
    'micro_offer_enabled': 'Переключение скрытого микрооффера',
    'micro_offer_edit': 'Настройка скрытого микрооффера',
    'partner_approve': 'Одобрение партнёра',
    'partner_reject': 'Отклонение заявки партнёра',
    'partner_rate': 'Изменение ставки партнёра',
    'partner_status': 'Статус партнёра',
    'partner_detach_channel': 'Отвязка канала партнёра',
    'partner_add_channel': 'Подключение канала партнёром',
    'partner_channel_toggle': 'Настройка канала партнёром',
    'partner_payout': 'Фиксация выплаты партнёру',
    'partner_setting': 'Настройка партнёрской программы',
    'partner_reply': 'Ответ партнёру',
    'stars_receiver_added': 'Подключена касса Stars',
    'stars_receiver_pending_webhook': 'Ожидание подтверждения webhook кассы',
    'stars_receiver_config_error': 'Ошибка настройки кассы Stars',
    'stars_receiver_webhook_updated': 'Обновлён webhook кассы Stars',
    'stars_receiver_token_replaced': 'Заменён токен кассы Stars',
    'stars_receiver_status': 'Изменён статус кассы Stars',
    'stars_routing_updated': 'Настройки приёма Stars',
    'stars_receiver_cap': 'Лимит счетов кассы Stars',
    'stars_receiver_renamed': 'Переименована касса Stars',
    'stars_receiver_rr': 'Обновлён round-robin кассы Stars',
}


@router.callback_query(F.data == 'adm:audit')
@router.callback_query(F.data.regexp(r'^adm:audit:[0-9]{1,6}$'))
async def audit_log(call: CallbackQuery, db: Database):
    await call.answer()
    page = int(call.data.split(':')[-1]) if call.data.count(':') == 2 else 0
    entries = await db.read('SELECT * FROM audit ORDER BY id DESC LIMIT ? OFFSET ?',
                            (PAGE_SIZE + 1, page * PAGE_SIZE), many=True)
    lines = [f"• <b>{esc(AUDIT_ACTIONS.get(entry['action'], entry['action']))}</b>\n"
             f"  {short_date(entry['created_at'])} · <code>{entry['actor']}</code>\n"
             f"  <code>{esc(entry['subject'][:100])}</code>" for entry in entries[:PAGE_SIZE]]
    navigation = pager('adm:audit', page, len(entries) > PAGE_SIZE)
    rich_rows = [navigation, (cb('‹ Назад', 'adm:home'),)] if navigation else [(cb('‹ Назад', 'adm:home'),)]
    await screen(call, f"<b>📋 Журнал · стр. {page + 1}</b>\n\n" + ('\n\n'.join(lines) or 'Записей нет.'),
                 reply_markup=kb(navigation) if navigation else None,
                 rich_markup=kb(*rich_rows))


@router.callback_query(F.data == 'adm:health')
async def readiness(call: CallbackQuery, shop: Shop, db: Database, bot: Bot):
    await call.answer()
    lines = []
    greeting = (await db.setting('greeting_enabled'))['value'] == '1'
    lines.append('👋 Приветка включена. Каналы проверяются в разделе «Приветка».' if greeting
                 else '⚪ Приветка выключена')
    for tariff in await shop.catalogs():
        label = f"#{tariff['id']} {tariff['title'][:45]}"
        try:
            channels, urls = tariff_delivery(tariff)
            if not has_product_photo(tariff):
                raise ShopError('Загрузите фото или видео товара.')
            if not 0 <= tariff['duration_days'] <= MAX_DURATION_DAYS:
                raise ShopError('Некорректный срок доступа.')
            if channels:
                await validate_sale_channels(bot, channels, force=True)
        except ValueError as exc:
            lines.append(f"❌ {label} · {exc}")
        else:
            if urls:
                mode = f'готовых ссылок: {len(urls)}'
            elif channels:
                mode = f'каналов с проверенными правами: {len(channels)}'
            else:
                mode = 'продажа без канала'
            lines.append(f"✅ {label} · {mode}")
    body = esc('\n'.join(lines)[:2900])
    health_row = (cb('📦 Товары', 'adm:tariffs'), cb('⚙️ Настройки', 'adm:settings'))
    await screen(call, f"<b>🩺 Готовность магазина</b>\n\n{body}", reply_markup=kb(health_row),
                 rich_markup=kb(health_row, (cb('‹ Назад', 'adm:home'),)))


async def payment_settings_screen(target: Message | CallbackQuery, db: Database, payments: Payments,
                                  *, notice: str = ''):
    crypto = payments.crypto
    crypto_status = (
        '🟢 оплата включена (кнопка CryptoBot видна пользователям)'
        if payments.crypto_enabled else
        '⚪ оплата выключена (кнопка CryptoBot скрыта)'
        if crypto.token else
        '⚪ выключен (требуется API-токен, кнопка скрыта)'
    )
    bank_labels = {'cactuspay': 'CactusPay', 'merchant001': 'Merchant001'}
    bank_lines = []
    bank_tables = []
    bank_buttons = []
    settings = await partner_settings(db)
    for provider, label in bank_labels.items():
        adapter = payments.bank_adapters.get(provider)
        if adapter is None:
            status = f'⚪ нужен {provider.upper()}_TOKEN в .env'
        elif not payments.config.public_https_configured:
            status = '⚪ нужен HTTPS PUBLIC_BASE_URL в .env'
        elif not adapter.checkout_enabled:
            status = '⚪ приём выключен (ENABLE_EXTERNAL_PAYMENTS=0)'
        elif payments.bank_checkout_provider == provider:
            status = '🟢 оплата включена для новых счетов'
        else:
            status = '⚪ в резерве'
            bank_buttons.append(cb(f'Выбрать {label}', f'adm:bank:select:{provider}', style='primary'))
        webhook_path = f'/webhooks/payments/{provider}'
        bank_details = []
        if adapter is not None and provider == 'merchant001':
            config = payments.config
            limits = f'{fmt_rub(config.merchant001_min_rub)}–{fmt_rub(config.merchant001_max_rub)} ₽'
            commission = f"{settings['partner_merchant001_fee_pct']}%"
            hold = f"{settings['partner_merchant001_hold_days']} дн. после подтверждения"
            bank_details.extend((('Сумма счёта', limits), ('Комиссия в учёте', commission), ('Холд партнёра', hold)))
        elif adapter is not None:
            bank_details.append(('Комиссия в учёте', f"{settings['partner_sbp_fee_pct']}%"))
        bank_lines.append(f'<b>{label}</b> · {status}\n' + ''.join(f'{key} · {esc(value)}\n' for key, value in bank_details)
                          + f'<code>{webhook_path}</code>')
        bank_tables.append(f'<h3>{label}</h3>' + rich_table([('Состояние', status), *bank_details, ('Вебхук', webhook_path)]))
    bank_block = '\n\n'.join(bank_lines)
    text = (
        '<b>💰 Платежи</b>\n\n'
        '<b>Telegram Stars</b> · оплата цифрового доступа\n\n'
        f"<b>Карта РФ / СБП</b>\n{bank_block}\n\n"
        f"<b>CryptoBot (Crypto Pay)</b> · {crypto_status}\n"
        f"Сеть · {'тестовая' if crypto.testnet else 'рабочая'}\n"
        '<code>/webhooks/cryptopay</code> · путь для HTTPS-вебхука'
    )
    if notice:
        text += '\n\n' + notice
    rows = [
        (cb('⭐ Telegram Stars / Кассы', 'adm:stars', style='primary'),),
        (cb('⭐ Проверить Stars API', 'adm:payments:stars'), cb('🩺 Готовность магазина', 'adm:health')),
        (cb('📦 Товары', 'adm:tariffs'),),
        (cb('🔑 Рабочий токен Crypto Pay', 'adm:crypto:token:0'),),
        (cb('🧪 Тестовый токен Crypto Pay', 'adm:crypto:token:1'),),
    ]
    if bank_buttons:
        rows.insert(0, tuple(bank_buttons))
    rows.insert(2, (cb('⚙️ Комиссии и холды', 'adm:prt:settings'),))
    if crypto.token:
        rows.append((
            cb('🧪 Проверить Crypto Pay', 'adm:crypto:check'),
            cb('🔴 Выключить CryptoBot', 'adm:crypto:enable:0', style='danger')
            if payments.crypto_enabled else
            cb('🟢 Включить CryptoBot', 'adm:crypto:enable:1', style='success'),
        ))
    rich = (
        '<h2>💰 Платежи</h2><p>Карта РФ / СБП</p>' + ''.join(bank_tables)
        + '<h3>Другие способы</h3>'
        + rich_table([('Telegram Stars', 'Оплата цифрового доступа'), ('CryptoBot', crypto_status),
                      ('Сеть CryptoBot', 'Тестовая' if crypto.testnet else 'Рабочая'),
                      ('Вебхук CryptoBot', '/webhooks/cryptopay')])
    )
    if notice:
        rich += rich_paragraphs(notice)
    rows.append((cb('‹ Назад', 'adm:home'),))
    await screen(target, text, reply_markup=kb(*rows), rich_html=rich)


@router.callback_query(F.data == 'adm:payments')
async def payment_settings(call: CallbackQuery, db: Database, payments: Payments):
    await call.answer()
    await payment_settings_screen(call, db, payments)


@router.callback_query(F.data.regexp(r'^adm:bank:select:(cactuspay|merchant001)$'))
async def select_bank_checkout(call: CallbackQuery, db: Database, payments: Payments):
    provider = call.data.rsplit(':', 1)[1]
    try:
        await payments.configure_bank(provider)
    except GatewayError as exc:
        return await call.answer(str(exc), show_alert=True)
    await call.answer('Касса для новых счетов изменена.')
    await db.audit(call.from_user.id, 'bank_checkout_selected', provider)
    await payment_settings_screen(call, db, payments)


@router.callback_query(F.data == 'adm:payments:stars')
async def check_stars_api(call: CallbackQuery, bot: Bot, db: Database, payments: Payments):
    await call.answer()
    try:
        await bot.get_star_transactions(limit=1, request_timeout=5)
    except (TelegramAPIError, OSError, TimeoutError):
        notice = '❌ Telegram не подтвердил доступ к журналу Stars.'
    else:
        notice = '✅ Журнал Stars доступен. Проверить товары можно в разделе «Готовность магазина».'
    await payment_settings_screen(call, db, payments, notice=notice)


@router.callback_query(F.data.regexp(r'^adm:crypto:token:[01]$'))
async def crypto_token_start(call: CallbackQuery, state: FSMContext):
    testnet = call.data.endswith(':1')
    await state.set_state(AdminState.crypto_token)
    await state.update_data(crypto_testnet=testnet)
    await call.answer()
    await screen(call, 'Пришли API-токен приложения из @CryptoTestnetBot.' if testnet else
                 'Пришли API-токен приложения из @CryptoBot → Crypto Pay.',
                 reply_markup=form_nav('◀️ Отменить', 'adm:payments'))


@router.message(AdminState.crypto_token, ~F.text.startswith('/'))
async def crypto_token_save(message: Message, bot: Bot, state: FSMContext, db: Database, payments: Payments):
    if not message.text or not message.text.strip():
        return await message.answer('Пришли API-токен одним текстовым сообщением.')
    try:
        deleted = await bot.delete_message(message.chat.id, message.message_id, request_timeout=5)
    except (TelegramAPIError, OSError, TimeoutError):
        deleted = False
    if not deleted:
        return await message.answer('Telegram не удалил сообщение с токеном. Удали его и повтори ввод.')
    testnet = (await state.get_data())['crypto_testnet']
    try:
        await payments.configure_crypto(token=message.text.strip(), testnet=testnet)
    except (GatewayError, ClientError, OSError, TimeoutError):
        return await message.answer('Не удалось проверить или сохранить токен. Проверь сеть и токен, затем повтори.')
    await state.clear()
    await db.audit(message.from_user.id, 'crypto_pay_token_updated', 'testnet' if testnet else 'mainnet')
    await payment_settings_screen(message, db, payments, notice='✅ Crypto Pay подтвердил токен. Настройки сохранены.')


@router.callback_query(F.data == 'adm:crypto:check')
@router.callback_query(F.data.regexp(r'^adm:crypto:enable:[01]$'))
async def crypto_action(call: CallbackQuery, db: Database, payments: Payments):
    await call.answer()
    try:
        if call.data == 'adm:crypto:check':
            await payments.crypto.check_connection()
            notice = '✅ Crypto Pay ответил на запрос.'
        else:
            enabled = call.data.endswith(':1')
            await payments.configure_crypto(enabled=enabled)
            await db.audit(call.from_user.id, 'crypto_pay_reconciliation', str(int(enabled)))
            notice = ('✅ Оплата CryptoBot включена (кнопка появилась у покупателей).' if enabled
                      else '⚪ Оплата CryptoBot выключена (кнопка скрыта у покупателей).')
    except (GatewayError, ClientError, OSError, TimeoutError):
        notice = '❌ Не удалось выполнить операцию. Проверь токен и доступность Crypto Pay.'
    await payment_settings_screen(call, db, payments, notice=notice)


async def greetings_panel(target: Message | CallbackQuery, db: Database, page: int = 0):
    switches = await db.read("SELECT key,value FROM settings WHERE key IN ('greeting_enabled','greeting_auto_new')",
                             many=True)
    values = {row['key']: row['value'] == '1' for row in switches}
    enabled, automatic = values['greeting_enabled'], values['greeting_auto_new']
    page_size = 8
    channels = await db.greeting_panel_channels(page_size + 1, page * page_size)
    rows = [
        (cb('⏸ Выключить приветствие' if enabled else '▶️ Включить приветствие',
            f'adm:greetswitch:main:{int(not enabled)}', style='danger' if enabled else 'success'),),
        (cb('⚡ Новые каналы: авто' if automatic else '⚪ Новые каналы: вручную',
            f'adm:greetswitch:auto:{int(not automatic)}'),),
    ]
    for channel in channels[:page_size]:
        if not channel['is_admin'] or not channel['can_invite']:
            status = '⚠️'
        else:
            status = '🟢' if enabled and channel['enabled'] else '⚪'
        rows.append((cb(f"{status} {channel['title'][:42] or channel['chat_id']}",
                        f"adm:greet:{channel['chat_id']}"),))
    navigation = []
    if page:
        navigation.append(cb('◀️', f'adm:greetings:{page - 1}'))
    if len(channels) > page_size:
        navigation.append(cb('▶️', f'adm:greetings:{page + 1}'))
    rows.extend((navigation, (cb('➕ Добавить канал', 'adm:greetadd'),
                             cb('🖼 Текст и баннер', 'adm:section:join_welcome'))))
    await screen(target,
        '<b>👋 Приветка по заявкам</b>\n\n'
        f"Общий режим · <b>{'включён' if enabled else 'выключен'}</b>\n"
        f"Новые каналы · <b>{'автовключение' if automatic else 'ручное включение'}</b>\n\n"
        'Добавьте бота в канал как администратора с правом приглашать пользователей. '
        'Канал появится здесь после обновления прав или первой заявки. Уже известные каналы сохраняют свой режим.',
        reply_markup=kb(*rows),
        rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)),
    )


@router.callback_query(F.data == 'adm:greetings')
@router.callback_query(F.data.regexp(r'^adm:greetings:[0-9]{1,6}$'))
async def greetings_menu(call: CallbackQuery, db: Database, state: FSMContext):
    await state.clear()
    await call.answer()
    await greetings_panel(call, db, int(call.data.split(':')[-1]) if call.data.count(':') == 2 else 0)


@router.callback_query(F.data.regexp(r'^adm:greetswitch:(main|auto):[01]$'))
async def greeting_switch(call: CallbackQuery, db: Database):
    _, _, mode, value = call.data.split(':')
    key = 'greeting_enabled' if mode == 'main' else 'greeting_auto_new'
    await db.set_setting(key, value)
    await db.audit(call.from_user.id, 'greeting_setting', f'{key}={value}')
    await call.answer('Настройка сохранена.')
    await greetings_panel(call, db)


async def greeting_channel_card(target: Message | CallbackQuery, db: Database, channel: dict):
    chat_id = channel['chat_id']
    paid = await db.paid_channel(chat_id)
    available = channel['is_admin'] and channel['can_invite']
    global_enabled = (await db.setting('greeting_enabled'))['value'] == '1'
    enabled = channel['enabled']
    auto = channel['auto_approve']
    text = (f"<b>{esc(channel['title'] or 'Канал')}</b>\nID <code>{chat_id}</code>\n\n"
            f"Права · {'есть' if available else 'нужны права администратора на приглашения'}\n")
    if paid:
        text += (f"Приветствие для заявителей без доступа · {'включено' if global_enabled else 'выключено'}\n"
                 '🔒 Бот одобряет заявки пользователей с активным доступом.')
    else:
        text += (f"Приветствие в канале · {'включено' if enabled else 'выключено'}\n"
                 f"Автоодобрение заявок · {'включено' if auto else 'выключено'}")
        if not global_enabled:
            text += '\n\nОбщий режим выключен. Бот начнёт писать после его включения.'
    funnel = await acquisition_summary(db, None, chat_id)
    products = await product_sales(db, None, PAGE_SIZE + 1, 0, chat_id=chat_id)
    summary = [
        ('Записей о заявках', funnel['requests']),
        ('Уникальные заявители', funnel['applicants']),
        ('Получили приветствие', funnel['delivered']),
    ]
    product_facts = [(item['title'][:75], item['sales']) for item in products[:PAGE_SIZE]]
    subtitle = 'Продажи товаров из канала · Всё время'
    empty = 'По этому каналу пока нет учтённых продаж.'
    rich = rich_paragraphs(text) + '<h3>Заявки · Всё время</h3>' + rich_table(summary)
    text += '\n\n<b>Заявки · Всё время</b>\n' + '\n'.join(f'{label} · <b>{value}</b>' for label, value in summary)
    text += f'\n\n<b>{subtitle}</b>\n'
    rich += f'<h3>{subtitle}</h3>'
    if product_facts:
        text += '\n'.join(f'{esc(title)} · <b>{quantity}</b> оплачено' for title, quantity in product_facts)
        rich += rich_table([(title, f'{quantity} оплачено') for title, quantity in product_facts])
    else:
        text += empty
        rich += f'<p>{empty}</p>'
    rows = []
    if not paid and (enabled or available):
        rows.append((cb('⏸ Выключить в канале' if enabled else '▶️ Включить в канале',
                        f'adm:greetset:{chat_id}:enabled:{int(not enabled)}',
                        style='danger' if enabled else 'success'),))
    if not paid and (auto or (enabled and available)):
        rows.append((cb('Выключить автоодобрение' if auto else 'Включить автоодобрение',
                        f'adm:greetset:{chat_id}:auto_approve:{int(not auto)}'),))
    if channel.get('partner_id'):
        text += f"\n\n🤝 <b>Канал партнёра</b> (ID <code>{channel['partner_id']}</code>)"
        rows.append((cb('🤝 Карточка партнёра', f"adm:prt:card:{channel['partner_id']}:7"),))
    elif not paid and channel.get('owner_type') == 'owner':
        actions = [cb('💎 Доход канала', f'adm:traffic:7:{chat_id}:-:0')]
        if available:
            actions.append(cb('➕ Именная ссылка', f'adm:trafficinvite:7:{chat_id}'))
        rows.append(actions)
    rows.extend(((cb('📊 Воронка канала', f'adm:funnel:7:{chat_id}'),
                  cb('📦 Продажи канала', f'adm:products:all:{chat_id}:0')),
                 (cb('🔄 Проверить права', f'adm:greetcheck:{chat_id}'),),
                 (cb('◀️ Каналы', 'adm:greetings'),)))
    await screen(target, text, reply_markup=kb(*rows), rich_html=rich)


@router.callback_query(F.data.regexp(r'^adm:greet:-[0-9]{1,16}$'))
async def greeting_channel(call: CallbackQuery, db: Database):
    chat_id = int(call.data.split(':')[2])
    channel = await db.read('SELECT * FROM welcome_channels WHERE chat_id=?', (chat_id,))
    if not channel:
        return await call.answer('Канал не найден.', show_alert=True)
    await call.answer()
    await greeting_channel_card(call, db, channel)


@router.callback_query(F.data.regexp(r'^adm:greetset:-[0-9]{1,16}:(enabled|auto_approve):[01]$'))
async def set_greeting_channel(call: CallbackQuery, db: Database):
    _, _, value_id, field, value = call.data.split(':')
    chat_id = int(value_id)
    channel = await db.read('SELECT * FROM welcome_channels WHERE chat_id=?', (chat_id,))
    if not channel:
        return await call.answer('Канал не найден.', show_alert=True)
    if channel.get('partner_id'):
        return await call.answer('Это канал партнёра. Управляйте им в разделе «🤝 Партнёры».', show_alert=True)
    if value == '1' and (not channel['can_invite'] or not channel['is_admin'] or await db.paid_channel(chat_id)):
        return await call.answer('Проверьте права бота и назначение канала.', show_alert=True)
    if value == '1' and field == 'auto_approve' and not channel['enabled']:
        return await call.answer('Сначала включите приветствие для канала.', show_alert=True)
    await db.execute(f"UPDATE welcome_channels SET {field}=?, owner_type='owner' WHERE chat_id=?", (int(value), chat_id))
    await db.audit(call.from_user.id, 'greeting_channel', f'{chat_id}:{field}={value}')
    await call.answer('Настройка сохранена.')
    await greeting_channel_card(call, db, {**channel, field: int(value)})


@router.callback_query(F.data.regexp(r'^adm:greetcheck:-[0-9]{1,16}$'))
async def check_greeting_channel(call: CallbackQuery, bot: Bot, db: Database):
    await call.answer()
    chat_id = int(call.data.split(':')[2])
    try:
        channel = await inspect_channel(db, bot, chat_id)
    except TelegramAPIError:
        return await call.message.answer('Telegram не подтвердил доступ. Проверьте права бота в канале.')
    if channel:
        await greeting_channel_card(call, db, channel)
    else:
        await call.message.answer('Добавьте бота в администраторы канала и повторите проверку.')


@router.callback_query(F.data == 'adm:greetadd')
async def greeting_add_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminState.greeting_channel)
    await call.answer()
    await call.message.answer('Перешлите любой пост из канала или пришлите его ID, например <code>-1001234567890</code>. '
                              'Боту нужны права администратора на приглашения. Для отмены используйте /cancel.',
                              reply_markup=form_nav('◀️ Отменить', 'adm:greetings'))


@router.message(AdminState.greeting_channel, ~F.text.startswith('/'))
@router.message(AdminState.greeting_channel, F.forward_origin)
async def greeting_add_save(message: Message, state: FSMContext, bot: Bot, db: Database):
    origin = getattr(message, 'forward_origin', None)
    try:
        chat_id = origin.chat.id if isinstance(origin, MessageOriginChannel) else int(message.text or '')
        if not -(2 ** 52) < chat_id < 0:
            raise ValueError
    except ValueError:
        return await message.answer('Перешлите исходный пост из канала или укажите отрицательный числовой ID.')
    try:
        channel = await inspect_channel(db, bot, chat_id)
    except TelegramAPIError:
        return await message.answer('Канал недоступен. Проверьте ID и права бота.')
    if not channel or not channel['is_admin']:
        return await message.answer('Добавьте бота в администраторы канала и попробуйте ещё раз.')
    if channel.get('partner_id'):
        return await message.answer('Этот канал уже закреплён за партнёром.')
    await db.execute("UPDATE welcome_channels SET owner_type='owner' WHERE chat_id=? AND partner_id IS NULL", (chat_id,))
    await db.audit(message.from_user.id, 'greeting_add_channel', str(chat_id))
    await state.clear()
    await greeting_channel_card(message, db, channel)


async def tariff_list(target: Message | CallbackQuery, db: Database, page: int = 0):
    items = await db.read('SELECT * FROM tariffs ORDER BY active DESC,id LIMIT ? OFFSET ?',
                          (PAGE_SIZE + 1, page * PAGE_SIZE), many=True)
    rows = [(cb(f"{'🟢' if t['active'] else '⚪'} #{t['id']} · {t['title'][:28]} · {fmt_rub(t['rub'])} ₽ / {fmt_rub(t['stars'])} ⭐",
                f"adm:t:{t['id']}"),) for t in items[:PAGE_SIZE]]
    rows.extend((pager('adm:tariffs', page, len(items) > PAGE_SIZE),
                 (cb('➕ Создать товар', 'adm:newt', style='success'),)))
    await screen(target, f"<b>📦 Товары</b>\nСтраница {page + 1}"
                 + ('' if items else '\n\nВ этом разделе пока пусто.'),
                 reply_markup=kb(*rows),
                 rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)))


@router.callback_query(F.data == 'adm:tariffs')
@router.callback_query(F.data.regexp(r'^adm:tariffs:[0-9]{1,6}$'))
async def tariffs(call: CallbackQuery, db: Database):
    await call.answer()
    page = int(call.data.split(':')[-1]) if call.data.count(':') == 2 else 0
    await tariff_list(call, db, page)


async def tariff_screen(target: Message | CallbackQuery, tariff: dict, *, notice: str = ''):
    tid = tariff['id']
    urls = json.loads(tariff['delivery_urls'])
    if tariff['channel_ids']:
        delivery = f"Доступ по заявке\n<code>{esc(tariff['channel_ids'])}</code>"
        if urls:
            delivery += f' · готовых ссылок {len(urls)}'
    elif urls:
        delivery = f'Готовые ссылки · {len(urls)}'
    else:
        delivery = 'Продажа без канала' if tariff.get('allow_no_channel') else 'Требует настройки'
    is_micro = bool(tariff.get('micro_offer'))
    status = 'Микрооффер' if is_micro else 'Опубликован' if tariff['active'] else 'Черновик'
    media_labels = {'photo': 'Фото загружено', 'video': 'Видео загружено', 'animation': 'GIF загружен'}
    cover = media_labels.get(tariff.get('media_type', '')) if has_product_photo(tariff) else 'Не загружено'
    details = 'Отдельное описание' if tariff['preview_description'] else 'Текст из карточки'
    prev_labels = {'photo': 'Фото ✅', 'video': 'Видео ✅', 'animation': 'GIF ✅'}
    prev_kind = prev_labels.get(tariff.get('preview_media_type', ''))
    prev_media = prev_kind if (tariff.get('preview_media_id') or '').strip() and prev_kind else 'Как в карточке'
    tier = tariff_tier_kind(tariff['title'], tariff.get('tier', ''))
    tier_label = {'ultra': 'ULTRA VIP (флагман)', 'diamond': 'DIAMOND CLUB (элит)'}.get(tier, 'Обычный')
    tier_short = {'ultra': 'ULTRA', 'diamond': 'DIAMOND'}.get(tier, 'Обычный')
    text = (f"<b>📦 Товар #{tid} · {status}</b>\n{esc(tariff['title'][:100])}\n\n"
            f"{esc(tariff['description'][:240]) or 'Описание пока пустое.'}\n\n"
            f"Цена в Stars · <b>{fmt_rub(tariff['stars'])} ⭐</b>\n"
            f"Цена в рублях · <b>{fmt_rub(tariff['rub'])} ₽</b>\n"
            f"Срок <b>{duration(tariff['duration_days'])}</b> · класс <b>{tier_label}</b>\n"
            f"Выдача · {delivery}\n"
            f"Обложка карточки · {cover}\n"
            f"Что внутри? · {details} · медиа: {prev_media}")
    if urls:
        text += '\nГотовую ссылку получатель может переслать. Бот не управляет вступлением по ней.'
    if tariff['active'] and not urls and not tariff['channel_ids'] and not tariff.get('allow_no_channel'):
        text += '\n\n⚠️ <b>Товар опубликован без привязанного канала или ссылки — при покупке появится ошибка «Товар пока недоступен».</b>'
    caption_warn = _tariff_caption_warning(tariff)
    if caption_warn:
        text += '\n\n' + esc(caption_warn)
    if notice:
        text += '\n\n' + esc(notice)
    rows = [
        (cb('✏️ Название', f'adm:tf:{tid}:title'), cb('📝 Описание', f'adm:tf:{tid}:description')),
        (cb('⭐ Цена в Stars', f'adm:tf:{tid}:stars'), cb('₽ Цена в рублях', f'adm:tf:{tid}:rub')),
        (cb('🕓 Срок', f'adm:tf:{tid}:duration_days'), cb('🕘 Версии и цены', f'adm:tver:{tid}:0')),
        (cb('🔄 Привязать новый канал', f'adm:dreplace:{tid}', style='primary'),
         cb('🔗 Ссылка покупателю', f'adm:tf:{tid}:buyer_link')),
        (cb('👁 Что получит покупатель', f'adm:dpreview:{tid}'), cb('🔑 Настроить выдачу', f'adm:tf:{tid}:delivery')),
        (cb('🖼 Медиа карточки', f'adm:tm:{tid}'), cb('👀 Что внутри?', f'adm:tinside:{tid}')),
        (cb('🎬 Медиа «Что внутри?»', f'adm:tpm:{tid}'), cb('🛍 Как выглядит на витрине', f'adm:tpreview:{tid}')),
        (cb(f'👑 Класс: {tier_short}', f'adm:ttier:{tid}'),) if not is_micro else (),
        (cb('Скрыть с витрины' if tariff['active'] else '🚀 Опубликовать',
            f"adm:tset:{tid}:{int(not tariff['active'])}",
            style='danger' if tariff['active'] else 'success'),) if not is_micro else (),
        (cb('◀️ К микроофферу', 'adm:micro') if is_micro else cb('◀️ Товары', 'adm:tariffs'),),
    ]
    await screen(target, text, reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:t:[0-9]{1,16}$'))
async def tariff_details(call: CallbackQuery, shop: Shop):
    tariff = await shop.get_tariff(int(call.data.split(':')[2]))
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()
    await tariff_screen(call, tariff)


@router.callback_query(F.data.regexp(r'^adm:dpreview:[0-9]{1,16}$'))
async def tariff_delivery_preview(call: CallbackQuery, shop: Shop, db: Database):
    tid = int(call.data.rsplit(':', 1)[1])
    tariff = await shop.get_tariff(tid)
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    try:
        channels, urls = tariff_delivery(tariff)
    except ShopError as exc:
        return await call.answer(str(exc)[:180], show_alert=True)
    entries = await db.read("""SELECT COALESCE(t.url,l.url) AS invite_url, COALESCE(w.title,'') AS channel_title
        FROM json_each(?) j
        LEFT JOIN tariff_channel_links t ON t.tariff_id=? AND t.chat_id=j.value
        LEFT JOIN product_channel_links l ON l.chat_id=j.value
        LEFT JOIN welcome_channels w ON w.chat_id=j.value
        ORDER BY j.key""", (json.dumps(channels), tid), many=True)
    text, rows = delivery_card({
        'title': tariff['title'], 'provider': 'stars', 'channels': json.dumps(channels),
        'delivery_urls': json.dumps(urls), 'access_expires_at': until(tariff['duration_days']),
    }, entries, preview=True)
    await call.answer()
    await screen(call, f'<i>Предпросмотр сообщения после покупки</i>\n\n{text}',
                 reply_markup=kb(*rows, (cb('‹ К товару', f'adm:t:{tid}'),)))


@router.callback_query(F.data == 'adm:deliverypreviewinfo')
async def tariff_delivery_preview_info(call: CallbackQuery):
    await call.answer('У покупателя эта кнопка открывает раздел его личного кабинета.', show_alert=True)


async def tariff_inside_screen(target: Message | CallbackQuery, tariff: dict, *, notice: str = ''):
    tid = tariff['id']
    media_type = tariff['preview_media_type'] if tariff['preview_media_id'].strip() else ''
    media_label = {'photo': 'Фото', 'video': 'Видео', 'animation': 'GIF'}.get(media_type)
    media_status = media_label or ('Обложка товара' if has_product_photo(tariff) else 'Не загружено')
    text = (f"<b>👀 Что внутри?</b>\n{esc(tariff['title'])}\n\n"
            f"Медиа · <b>{media_status}</b>\n\n"
            f"{esc(tariff['preview_description']) or 'Используется описание из карточки товара.'}")
    if notice:
        text += f'\n\n{esc(notice)}'
    await screen(target, text, reply_markup=kb(
        (cb('➕ Добавить медиа' if not media_label else '🎬 Заменить медиа', f'adm:tpm:{tid}', style='primary'),),
        (cb('✏️ Изменить описание', f'adm:tf:{tid}:preview_description'),
         cb('👁 Предпросмотр', f'adm:tpreview:{tid}:details')),
        (cb('◀️ К товару', f'adm:t:{tid}'),),
    ))


@router.callback_query(F.data.regexp(r'^adm:tinside:[0-9]{1,16}$'))
async def tariff_inside(call: CallbackQuery, shop: Shop):
    tariff = await shop.get_tariff(int(call.data.rsplit(':', 1)[1]))
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()
    await tariff_inside_screen(call, tariff)


@router.callback_query(F.data.regexp(r'^adm:ttier:[0-9]{1,16}$'))
async def tariff_cycle_tier(call: CallbackQuery, shop: Shop, db: Database):
    tid = int(call.data.split(':')[2])
    tariff = await shop.get_tariff(tid)
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    if tariff.get('micro_offer'):
        return await call.answer('Для микрооффера класс не настраивается.', show_alert=True)
    current = tariff_tier_kind(tariff['title'], tariff.get('tier', ''))
    cycle = {'': 'ultra', 'ultra': 'diamond', 'diamond': 'regular'}
    next_tier = cycle.get(current, 'regular')
    await db.execute('UPDATE tariffs SET tier=? WHERE id=?', (next_tier, tid))
    await record_tariff_version(db, tid, changed_by=call.from_user.id)
    await sync_catalog_version_positions(db, changed_by=call.from_user.id)
    await db.audit(call.from_user.id, 'tariff_tier', f'{tid}:{next_tier}')
    await call.answer()
    await tariff_screen(call, await shop.get_tariff(tid), notice='Класс тарифа обновлён.')


@router.callback_query(F.data.regexp(r'^adm:tset:[0-9]{1,16}:[01]$'))
async def tariff_publish(call: CallbackQuery, shop: Shop, db: Database, bot: Bot):
    _, _, tid, active = call.data.split(':')
    tariff = await shop.get_tariff(int(tid))
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()
    if active == '1':
        if tariff.get('micro_offer'):
            return await tariff_screen(call, tariff, notice='Микрооффер отправляется только персонально.')
        if not tariff['active'] and not has_product_photo(tariff):
            return await tariff_screen(call, tariff, notice='Загрузите фото или видео товара перед публикацией.')
        try:
            channels, _ = tariff_delivery(tariff)
            if channels:
                await validate_sale_channels(bot, channels, force=True)
        except ValueError as exc:
            return await tariff_screen(call, tariff, notice=str(exc))
    def publish(con):
        changed = con.execute("""UPDATE tariffs SET active=? WHERE id=? AND active!=?
            AND channel_ids=? AND delivery_urls=? AND duration_days=? AND allow_no_channel=?
            AND (?=0 OR (media_type IN ('photo','video','animation') AND trim(media_id)!=''))""",
            (int(active), int(tid), int(active), tariff['channel_ids'], tariff['delivery_urls'],
             tariff['duration_days'], tariff['allow_no_channel'], int(active))).rowcount
        if changed and active == '0':
            con.execute("""UPDATE orders SET status='expired' WHERE tariff_id=? AND provider='stars'
                AND status='pending' AND checkout_id=''""", (int(tid),))
        return changed
    changed = await db.atomic(publish)
    if changed:
        await record_tariff_version(db, int(tid), changed_by=call.from_user.id)
        await sync_catalog_version_positions(db, changed_by=call.from_user.id)
        await db.audit(call.from_user.id, 'tariff_edit', f'{tid}:active={active}')
    current = await shop.get_tariff(int(tid))
    notice = 'Параметры товара изменились. Проверьте их и повторите действие.' if current['active'] != int(active) else ''
    await tariff_screen(call, current, notice=notice)


@router.callback_query(F.data.regexp(r'^adm:tpreview:[0-9]{1,16}(?::details)?(?::media)?$'))
async def tariff_preview_admin(call: CallbackQuery, shop: Shop):
    parts = call.data.split(':')
    tid = int(parts[2])
    tariff = await shop.get_tariff(tid)
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()
    details = 'details' in parts[3:]
    from_library = parts[-1] == 'media'
    suffix = ':media' if from_library else ''
    section = tariff_section(tariff, tariff['stars'], details=details, rub=tariff['rub'],
                             project_name=await shop.db.project_name(),
                             separate_rub=await shop.ultra_separate_price(tariff))
    toggle = (cb('📦 Карточка', f'adm:tpreview:{tid}{suffix}') if details
              else cb('👀 Что внутри?', f'adm:tpreview:{tid}:details{suffix}'))
    if from_library:
        back = cb('◀️ К медиа тарифа', f'adm:media:tariff:{tid}')
    elif details:
        back = cb('◀️ К настройкам', f'adm:tinside:{tid}')
    else:
        back = cb('◀️ К товару', f'adm:t:{tid}')
    await send_section(call.message, section, markup=kb((toggle,), (back,)))


def tariff_value(field: str, text: str):
    if field in ('rub', 'stars', 'duration_days'):
        try:
            value = int(text)
        except ValueError:
            raise ShopError('Введите целое число.') from None
        if field == 'duration_days':
            if not 0 <= value <= MAX_DURATION_DAYS:
                raise ShopError('Срок должен быть от 0 до 3650 дней.')
        elif not 1 <= value <= 1_000_000:
            raise ShopError('Цена должна быть от 1 до 1 000 000.')
        return value
    if field in ('description', 'preview_description'):
        if len(text) > 650:
            raise ShopError('Описание должно быть не длиннее 650 символов.')
        return '' if text == '-' else text
    if not 1 <= len(text) <= 80:
        raise ShopError('Название должно содержать от 1 до 80 символов.')
    return text


DELIVERY_HINT = (
    'Перешлите любой пост из закрытого канала. Боту нужны права на приглашения и исключение участников. '
    'Он сам создаст ссылку с заявкой на вступление.\n'
    'Чтобы использовать свою ссылку с заявкой, пришлите ID канала, пробел и ссылку. '
    'Например <code>-1001234567890 https://t.me/+abc123</code>. Для нескольких каналов используйте отдельные строки.\n'
    'Бот использует эту ссылку во всех товарах с таким ID. Чтобы убрать её, пришлите ID и «-» через пробел.\n'
    'Можно указать ID каналов через запятую или готовые ссылки для бессрочной выдачи. '
    'Отправьте «-», чтобы продавать товар без привязки к каналу.'
)


def private_join_link(text: str) -> str:
    urls = telegram_links(text)
    if len(urls) != 1 or not urls[0].startswith(('https://t.me/+', 'https://t.me/joinchat/')):
        raise ShopError('Пришлите одну закрытую ссылку Telegram с заявкой на вступление.')
    return urls[0]


async def delivery_values(bot: Bot, text: str, days: int, *, origin=None, current_ids: str = ''):
    if origin:
        if not isinstance(origin, MessageOriginChannel):
            raise ShopError('Перешлите исходный пост именно из канала.')
        ids = list(dict.fromkeys([*channels_of(current_ids), origin.chat.id]))
        text = ','.join(map(str, ids))
    if text.lower().startswith('ссылка '):
        current = channels_of(current_ids)
        if len(current) != 1:
            raise ShopError('Привяжите один канал пересылкой или укажите ID рядом со ссылкой.')
        text = f'{current[0]} {text.split(maxsplit=1)[1]}'
    if text.lower().startswith('https://'):
        if days:
            raise ShopError('Для готовой ссылки установите срок 0 или привяжите канал.')
        return '', json.dumps(telegram_links(text)), {}
    if not text:
        raise ShopError('Пришлите ссылки, ID или «-», чтобы пропустить.')
    if text == '-':
        return '', '[]', {}
    parts = [line.split() for line in text.splitlines() if line.strip()]
    shared = {}
    if any(len(row) == 2 and (row[1] == '-' or row[1].startswith('https://')) for row in parts):
        if any(len(row) not in (1, 2) or not re.fullmatch(r'-[0-9]+', row[0]) for row in parts):
            raise ShopError('Пришлите по одному ID и ссылке на строку.')
        ids = channels_of(','.join(row[0] for row in parts))
        for chat_id, (_, *url_parts) in zip(ids, parts):
            if not url_parts:
                continue
            raw = url_parts[0]
            shared[chat_id] = '' if raw == '-' else private_join_link(raw)
    else:
        try:
            ids = channels_of(text)
        except ValueError:
            raise ShopError('Пришлите HTTPS-ссылки Telegram или числовые ID через запятую.') from None
    await validate_sale_channels(bot, ids)
    return ','.join(map(str, ids)), '[]', shared


def save_product_channel_links(con, links: dict[int, str]):
    for chat_id, url in links.items():
        if not url:
            con.execute('DELETE FROM product_channel_links WHERE chat_id=?', (chat_id,))
            continue
        if channel_link_conflicts(con, chat_id, url):
            raise ShopError('Эта ссылка уже привязана к другому каналу.')
        con.execute("""INSERT INTO product_channel_links(chat_id,url) VALUES(?,?)
            ON CONFLICT(chat_id) DO UPDATE SET url=excluded.url""", (chat_id, url))
        # Existing active purchases gain channel access as soon as their link is bound.
        timestamp = now()
        for order in con.execute("""SELECT o.id,o.channels,o.delivery_urls,p.id AS purchase_id,p.user_id
                FROM orders o JOIN purchases p ON p.order_id=o.id
                WHERE o.status='paid' AND o.refund_requested_at IS NULL
                  AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?)
                  AND EXISTS (SELECT 1 FROM json_each(o.delivery_urls) WHERE value=?)""", (timestamp, url)).fetchall():
            for channel in bind_order_channels(con, order):
                con.execute('INSERT OR IGNORE INTO grants(purchase_id,user_id,chat_id) VALUES(?,?,?)',
                            (order['purchase_id'], order['user_id'], channel))


def _save_delivery_bindings(con, tid: int, bound_ids: list[int], shared: dict[int, str]):
    for chat_id in bound_ids:
        retired = con.execute("""DELETE FROM tariff_channel_links
            WHERE tariff_id=? AND chat_id=? AND retired_at IS NOT NULL RETURNING retired_at""",
            (tid, chat_id)).fetchone()
        if retired:
            # Binding by ID is for new purchases. Preserve the retirement of
            # historical grants that were skipped during a previous rotation.
            con.execute("""UPDATE grants SET superseded_at=? WHERE chat_id=? AND superseded_at IS NULL
                AND purchase_id IN (SELECT id FROM purchases WHERE tariff_id=?)""",
                (retired['retired_at'], chat_id, tid))
    save_product_channel_links(con, shared)
    for chat_id in shared:
        previous = con.execute("""DELETE FROM tariff_channel_links
            WHERE tariff_id=? AND chat_id=? RETURNING url""", (tid, chat_id)).fetchone()
        if previous and previous['url']:
            # Mirrored links should follow the new shared URL. Independent
            # overrides, retired channels and individual corrections stay intact.
            con.execute("""DELETE FROM tariff_channel_links
                WHERE chat_id=? AND url=? AND retired_at IS NULL""", (chat_id, previous['url']))


@router.callback_query(F.data.regexp(r'^adm:tf:[0-9]{1,16}:[a-z_]+$'))
async def edit_field_start(call: CallbackQuery, state: FSMContext, shop: Shop):
    _, _, tid, field = call.data.split(':', 3)
    if field not in FIELD_NAMES and field not in ('delivery', 'buyer_link'):
        return await call.answer('Неизвестное поле.', show_alert=True)
    tariff = await shop.get_tariff(int(tid))
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    await state.set_state(AdminState.tariff_field)
    await state.set_data({'tid': int(tid), 'field': field})
    if field in ('delivery', 'channel_ids', 'buyer_link'):
        ids = channels_of(tariff['channel_ids'])
        if field == 'buyer_link':
            prompt = (
                'Пришлите закрытую ссылку, которую получит покупатель после оплаты. '
                'В Telegram при создании ссылки включите «Заявки на вступление». '
                'Бот должен быть администратором канала с правами приглашать и исключать участников.'
            )
            if not ids:
                prompt += '\n\nПосле ссылки перешлите пост из канала для привязки.'
            elif len(ids) > 1:
                prompt += '\n\nПосле ссылки перешлите пост из нужного канала товара.'
            if ids:
                prompt += '\n\nОтправьте «-», чтобы бот сам создавал приглашения для канала.'
            prompt += '\n\nСсылка действует для всех товаров с этим каналом, кроме товаров с отдельной ссылкой.'
        else:
            prompt = DELIVERY_HINT + '\n\nПересланный пост добавит канал к уже привязанным.'
            prompt += ' Чтобы заменить выдачу и перенести действующие доступы, откройте «Привязать новый канал».'
        if ids:
            current = await shop.db.read(
                """SELECT j.value AS chat_id, COALESCE(t.url,l.url) AS url FROM json_each(?) j
                    LEFT JOIN tariff_channel_links t ON t.tariff_id=? AND t.chat_id=j.value
                    LEFT JOIN product_channel_links l ON l.chat_id=j.value
                    WHERE COALESCE(t.url,l.url) IS NOT NULL""", (json.dumps(ids), int(tid)), many=True,
            )
            if current:
                prompt += '\n\n<b>Закрытые ссылки</b>\n' + '\n'.join(
                    f"<code>{row['chat_id']} {esc(row['url'])}</code>" for row in current
                )
        if tariff['delivery_urls'] != '[]':
            prompt += '\n\n<b>Текущие ссылки</b>\n' + '\n'.join(
                f'<code>{esc(url)}</code>' for url in json.loads(tariff['delivery_urls'])[:8])
    else:
        current = esc(str(tariff[field])[:260]) or '—'
        prompt = f"Текущее значение <code>{current}</code>\n\nПришлите новое значение."
        if field == 'preview_description':
            prompt += '\nДо 650 символов. Отправьте «-», чтобы использовать описание из карточки.'
        elif field == 'stars':
            prompt += '\nВведите цену в Stars целым числом. Цена в рублях задаётся отдельно.'
        elif field == 'rub':
            prompt += '\nЭта сумма используется для оплаты в рублях, зачёта Trade-In и расчёта скидок в ₽.'
    await call.answer()
    label = 'Ссылка покупателю' if field == 'buyer_link' else FIELD_NAMES.get(field, 'Выдача доступа')
    back = f'adm:tinside:{tid}' if field == 'preview_description' else f'adm:t:{tid}'
    await screen(call, f"<b>✏️ {label}</b>\n\n{prompt}", reply_markup=form_nav('◀️ Отменить', back))


@router.message(AdminState.tariff_field, ~F.text.startswith('/'))
@router.message(AdminState.tariff_field, F.forward_origin)
async def edit_field_save(message: Message, state: FSMContext, db: Database, bot: Bot, shop: Shop):
    data = await state.get_data()
    tid, field = data['tid'], data['field']
    text = (message.text or '').strip()
    try:
        if field not in FIELD_NAMES and field not in ('delivery', 'buyer_link'):
            raise ShopError('Откройте нужное поле в карточке товара.')
        tariff = await shop.get_tariff(tid)
        if not tariff:
            raise ShopError('Товар не найден.')
        if field in ('delivery', 'channel_ids', 'buyer_link'):
            origin = getattr(message, 'forward_origin', None)
            if field == 'buyer_link':
                channels = channels_of(tariff['channel_ids'])
                if not channels and len(json.loads(tariff['delivery_urls'])) > 1:
                    raise ShopError('У товара несколько готовых ссылок. Откройте «Настроить выдачу».')
                pending_link = data.get('pending_buyer_link')
                if pending_link:
                    if not isinstance(origin, MessageOriginChannel):
                        raise ShopError('Перешлите пост из канала, к которому относится ссылка.')
                    chat_id = origin.chat.id
                    if channels and chat_id not in channels:
                        raise ShopError('Перешлите пост из одного из привязанных каналов этого товара.')
                    buyer_link = pending_link
                else:
                    buyer_link = '-' if text == '-' and channels else private_join_link(text)
                    if len(channels) != 1:
                        await state.update_data(pending_buyer_link=buyer_link)
                        return await message.answer('Теперь перешлите пост из канала, к которому относится ссылка.')
                    chat_id = channels[0]
                await validate_sale_channels(bot, [chat_id])
                ids = ','.join(map(str, channels or [chat_id]))
                urls = tariff['delivery_urls'] if channels else '[]'
                shared = {chat_id: '' if buyer_link == '-' else buyer_link}
                allow_no_channel = 0
            else:
                ids, urls, shared = await delivery_values(
                    bot, text, tariff['duration_days'], origin=origin, current_ids=tariff['channel_ids'],
                )
                allow_no_channel = int(text == '-' and not origin)
            def save(con):
                bound_ids = channels_of(ids)
                if bound_ids:
                    ensure_non_partner_channels(con, bound_ids)
                updated = con.execute("""UPDATE tariffs SET channel_ids=?,delivery_urls=?,allow_no_channel=?
                    WHERE id=? AND active=? AND duration_days=? AND channel_ids=? AND delivery_urls=?
                      AND allow_no_channel=?""",
                    (ids, urls, allow_no_channel, tid, tariff['active'], tariff['duration_days'],
                     tariff['channel_ids'], tariff['delivery_urls'], tariff['allow_no_channel'])).rowcount
                if updated:
                    _save_delivery_bindings(con, tid, bound_ids, shared)
                return updated
            async with shop.delivery_lock, shop.entitlement_lock:
                changed = await db.atomic(save)
        else:
            val = tariff_value(field, text)
            if field == 'duration_days' and val and tariff['delivery_urls'] != '[]':
                raise ShopError('Срок можно задать для выдачи через ID канала.')
            if field == 'duration_days':
                changed = await db.execute('UPDATE tariffs SET duration_days=? WHERE id=? AND delivery_urls=?',
                                           (val, tid, tariff['delivery_urls']))
            else:
                changed = await db.execute(f'UPDATE tariffs SET {field}=? WHERE id=?', (val, tid))
        if not changed:
            raise ShopError('Товар изменился в другой сессии. Проверьте параметры и повторите ввод.')
    except ValueError as exc:
        return await message.answer(esc(exc))
    await record_tariff_version(db, tid, changed_by=message.from_user.id)
    if field in ('title', 'rub', 'stars'):
        await sync_catalog_version_positions(db, changed_by=message.from_user.id)
    await db.audit(message.from_user.id, 'tariff_edit', f'{tid}:{field}')
    await state.clear()
    render = tariff_inside_screen if field == 'preview_description' else tariff_screen
    await render(message, await shop.get_tariff(tid), notice='Изменения сохранены.')


@router.callback_query(F.data.regexp(r'^adm:dreplace:[0-9]{1,16}$'))
async def delivery_replace_start(call: CallbackQuery, state: FSMContext, shop: Shop):
    tid = int(call.data.rsplit(':', 1)[1])
    tariff = await shop.get_tariff(tid)
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()
    await state.set_state(AdminState.delivery_replace)
    await state.set_data({'tid': tid, 'tariff': tariff})
    count = len(channels_of(tariff['channel_ids']))
    if tid == 5 and tariff.get('tier') == 'ultra':
        note = ('Это комплект: новая ссылка заменит общий канал комплекта, '
                'а вложенные каналы отдельных товаров сохранятся автоматически. '
                'Покупатели с действующим доступом получат новую ссылку в «Моих доступах».')
    elif count > 1:
        note = (f'⚠️ Сейчас к товару привязано каналов: {count}. После привязки у этого товара останется один канал. '
                'Покупатели с действующим доступом получат новую ссылку в «Моих доступах».')
    else:
        note = ('После привязки у этого товара будет один канал. Покупатели с действующим доступом '
                'получат новую ссылку в «Моих доступах».')
    await screen(call, f"<b>Привязка канала · шаг 1 из 2</b>\n{esc(tariff['title'][:120])}\n\n"
                 'Пришлите новую закрытую ссылку с включёнными «Заявками на вступление».\n\n'
                 + note,
                 reply_markup=form_nav('‹ К товару', f'adm:t:{tid}'))


@router.callback_query(F.data.startswith('adm:dsel:'))
async def obsolete_delivery_picker(call: CallbackQuery):
    await call.answer('Вернитесь в карточку товара и нажмите «Привязать новый канал».', show_alert=True)


@router.message(AdminState.delivery_replace, F.forward_origin)
@router.message(AdminState.delivery_replace, F.text, ~F.text.startswith('/'))
async def delivery_replace_input(message: Message, state: FSMContext, bot: Bot, shop: Shop):
    data = await state.get_data()
    if 'tariff' not in data:
        return await message.answer('Откройте карточку товара и нажмите «Привязать новый канал».')
    buyer_link = data.get('buyer_link')
    origin = getattr(message, 'forward_origin', None)
    try:
        if origin is None:
            text = (message.text or '').strip()
            if buyer_link and not text.startswith('https://'):
                raise ShopError('Перешлите исходный пост из канала этой ссылки.')
            await state.update_data(buyer_link=private_join_link(text))
            return await message.answer(
                '<b>Привязка канала · шаг 2 из 2</b>\n\n'
                'Перешлите пост из канала этой ссылки. Бот проверит свои права и сразу сохранит замену.',
                reply_markup=form_nav('Отменить', f"adm:t:{data['tid']}"))
        if not buyer_link:
            raise ShopError('Сначала пришлите закрытую ссылку для покупателя.')
        if not isinstance(origin, MessageOriginChannel):
            raise ShopError('Перешлите исходный пост именно из канала этой ссылки.')
        new = origin.chat.id
        await validate_sale_channels(bot, [new], force=True)
        active, opened = await shop.replace_tariff_delivery(
            data['tariff'], new, shared_url=buyer_link, actor=message.from_user.id,
            channel_title=origin.chat.title or '', verified_rights=True,
        )
    except ShopError as exc:
        return await message.answer(esc(exc))
    except sqlite3.Error:
        log.exception('Could not save replacement for tariff %s', data['tid'])
        return await message.answer('Не удалось сохранить замену. Перешлите пост ещё раз.')
    await state.clear()
    await tariff_screen(message, await shop.get_tariff(data['tid']),
                        notice=f'✅ Привязан канал «{origin.chat.title or new}». '
                               f'Обновлено покупок: {active}, открытых заказов: {opened}.')


PRODUCT_STEPS = (
    ('title', 'Название', 'Например «VIP-канал» или «Все каналы [ТОП]».'),
    ('description', 'Описание', 'Напишите, что получает покупатель. «-» оставит описание пустым.'),
    ('stars', 'Цена в Stars', 'Введите целое число, например 250. Цена в рублях задаётся отдельно.'),
    ('rub', 'Цена в рублях', 'Введите целое число, например 900. Цена в Stars уже задана.'),
    ('duration_days', 'Срок в днях', 'Для бессрочного доступа и готовых ссылок укажите 0.'),
    ('delivery', 'Выдача доступа', DELIVERY_HINT),
)


async def product_step(target: Message | CallbackQuery, position: int):
    _, label, hint = PRODUCT_STEPS[position]
    back = (cb('◀️ Предыдущий шаг', f'adm:newt:back:{position}'),) if position else ()
    await screen(target, f'<b>➕ Новый товар · {position + 1}/{len(PRODUCT_STEPS)}</b>\n\n<b>{label}</b>\n{hint}',
                 reply_markup=kb(back, (cb('Отменить создание', 'adm:tariffs'),)))


@router.callback_query(F.data == 'adm:newt')
async def new_tariff_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminState.tariff_new)
    await state.update_data(values={})
    await call.answer()
    await product_step(call, 0)


@router.callback_query(F.data.regexp(r'^adm:newt:back:[1-5]$'), AdminState.tariff_new)
async def new_tariff_back(call: CallbackQuery, state: FSMContext):
    position = int(call.data.split(':')[-1])
    values = (await state.get_data())['values']
    if len(values) != position:
        return await call.answer('Используйте кнопки текущего шага.', show_alert=True)
    values.pop(PRODUCT_STEPS[position - 1][0])
    await state.update_data(values=values)
    await call.answer()
    await product_step(call, position - 1)


@router.message(AdminState.tariff_new, ~F.text.startswith('/'))
@router.message(AdminState.tariff_new, F.forward_origin)
async def new_tariff_save(message: Message, state: FSMContext, db: Database, bot: Bot, shop: Shop):
    values = dict((await state.get_data())['values'])
    text = (message.text or '').strip()
    position = len(values)
    origin = getattr(message, 'forward_origin', None)
    if not text and not (origin and PRODUCT_STEPS[position][0] == 'delivery'):
        return await message.answer('Пришлите значение текстом.')
    try:
        if position == 0 and text.count('|') == 5:
            title, description, rub, stars, days, text = (part.strip() for part in text.split('|'))
            raw = (title, description, stars, rub, days)
            values = {step[0]: tariff_value(step[0], value) for step, value in zip(PRODUCT_STEPS, raw)}
            position = len(values)
            await state.update_data(values=values)
        field = PRODUCT_STEPS[position][0]
        if field != 'delivery':
            values[field] = tariff_value(field, text)
            await state.update_data(values=values)
            return await product_step(message, position + 1)
        ids, urls, shared = await delivery_values(bot, text, values['duration_days'], origin=origin)
        def create(con):
            bound_ids = channels_of(ids)
            if bound_ids:
                ensure_non_partner_channels(con, bound_ids)
            row = con.execute("""INSERT INTO tariffs(title,description,rub,stars,duration_days,channel_ids,delivery_urls,
                                                  allow_no_channel,active)
                VALUES(?,?,?,?,?,?,?,?,0)""", (values['title'], values['description'], values['rub'], values['stars'],
                                             values['duration_days'], ids, urls, int(text == '-' and not origin)))
            save_product_channel_links(con, shared)
            return row.lastrowid
        async with shop.delivery_lock, shop.entitlement_lock:
            tid = await db.atomic(create)
    except ValueError as exc:
        return await message.answer(esc(exc))
    await record_tariff_version(db, tid, changed_by=message.from_user.id, reason='initial')
    await db.audit(message.from_user.id, 'tariff_new', str(tid))
    await state.clear()
    await tariff_screen(message, await shop.get_tariff(tid),
                        notice='Черновик сохранён. Загрузите фото или видео, проверьте карточку и опубликуйте товар.')


@router.callback_query(F.data.regexp(r'^adm:tp?m:[0-9]{1,16}$'))
@router.callback_query(F.data.regexp(r'^adm:media:tp?m:[0-9]{1,16}$'))
async def tariff_media_start(call: CallbackQuery, state: FSMContext, shop: Shop):
    route, tid_raw = call.data.split(':')[-2:]
    from_library = call.data.startswith('adm:media:')
    tid = int(tid_raw)
    tariff = await shop.get_tariff(tid)
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    target = 'preview' if route == 'tpm' else 'cover'
    await state.set_state(AdminState.tariff_media)
    await state.update_data(tid=tid, media_target=target, media_library=from_library)
    await call.answer()
    if target == 'preview':
        prompt = (
            '<b>🎬 Медиа «Что внутри?» (превью)</b>\n\n'
            'Пришлите фото, видео или GIF в Telegram для экрана «👀 Что внутри?».\n'
            'Если отдельное медиа не задано, используется обложка из карточки товара.\n'
            'Для удаления отдельного медиа превью отправьте «удалить».'
        )
    else:
        prompt = '<b>🖼 Медиа карточки товара</b>\n\nПришлите фото, видео или GIF в Telegram.'
        if not tariff['active']:
            prompt += '\nДля удаления обложки отправьте «удалить».'
    back = (f'adm:media:tariff:{tid}' if from_library else
            f'adm:tinside:{tid}' if target == 'preview' else f'adm:t:{tid}')
    await screen(call, prompt, reply_markup=form_nav('◀️ Отменить', back))


@router.message(AdminState.tariff_media, ~F.text.startswith('/'))
async def tariff_media_save(message: Message, state: FSMContext, db: Database, shop: Shop):
    data = await state.get_data()
    tid = data['tid']
    target = data.get('media_target', 'cover')
    tariff = await shop.get_tariff(tid)
    if not tariff:
        await state.clear()
        return await message.answer('Товар не найден.', reply_markup=form_nav('◀️ К товарам', 'adm:tariffs'))

    extracted = _extract_media_upload(message)
    if extracted is None:
        allow_clear = target == 'preview' or not tariff['active']
        hint = ('Пришлите фото, видео или GIF в Telegram (или слово «удалить»).'
                if allow_clear else 'Пришлите фото, видео или GIF в Telegram.')
        return await message.answer(hint)
    mid, kind = extracted
    remove = not mid
    saved_label = {'photo': 'Фото', 'video': 'Видео', 'animation': 'GIF'}.get(kind, 'Медиа')

    if target == 'preview':
        changed = await db.execute(
            'UPDATE tariffs SET preview_media_id=?,preview_media_type=? WHERE id=?',
            (mid, kind, tid),
        )
        audit_action = 'tariff_preview_media'
        notice = 'Отдельное медиа превью удалено.' if remove else f'{saved_label} превью сохранено.'
    else:
        if remove:
            changed = await db.execute(
                "UPDATE tariffs SET media_id='',media_type='' WHERE id=? AND active=0",
                (tid,),
            )
            notice = 'Обложка удалена.'
        else:
            changed = await db.execute(
                'UPDATE tariffs SET media_id=?,media_type=? WHERE id=?',
                (mid, kind, tid),
            )
            notice = f'{saved_label} карточки сохранено.'
        audit_action = 'tariff_media'

    tariff = await shop.get_tariff(tid)
    if not tariff:
        await state.clear()
        return await message.answer('Товар не найден.', reply_markup=form_nav('◀️ К товарам', 'adm:tariffs'))
    if not changed:
        return await message.answer('Чтобы удалить обложку, сначала скройте товар с витрины.',
                                    reply_markup=form_nav('◀️ К товару', f'adm:t:{tid}'))
    await record_tariff_version(db, tid, changed_by=message.from_user.id)
    await db.audit(message.from_user.id, audit_action, f"{tid}:{kind or 'clear'}")
    await state.clear()
    if data.get('media_library'):
        return await _tariff_media_choices(message, tariff, notice=notice)
    render = tariff_inside_screen if target == 'preview' else tariff_screen
    await render(message, tariff, notice=notice)


@router.callback_query(F.data == 'adm:media')
async def media_home(call: CallbackQuery):
    await call.answer()
    media_rows = (
        (cb('Обложки экранов', 'adm:media:screens', style='primary'),),
        (cb('Обложки тарифов и превью', 'adm:media:tariffs:0'),),
        (cb('Загрузить отзывы', 'adm:rpush:add', style='success'),
         cb('Список отзывов', 'adm:rpush:list:0')),
        (cb('Баннер промо-пуша', 'adm:ppush:media'),),
        (cb('📥 Выгрузить все медиа', 'adm:media:export'),),
    )
    await screen(call, '<b>🖼 Медиа проекта</b>',
                 reply_markup=kb(*media_rows),
                 rich_markup=kb(*media_rows, (cb('‹ Назад', 'adm:home'),)))


@router.callback_query(F.data == 'adm:media:export')
async def media_export(call: CallbackQuery, db: Database):
    await call.answer('Готовлю выгрузку…')
    await export_project_media(call.bot, call.from_user.id, db)


@router.callback_query(F.data == 'adm:media:screens')
async def media_screens(call: CallbackQuery, db: Database):
    stored = {row['key']: row for row in await db.read(
        "SELECT key,media_id,media_type FROM settings WHERE media_id!=''", many=True,
    )}
    await call.answer()
    ready_count = sum(_section_has_media(stored.get(key)) for key in SCREEN_TITLES)
    await screen(call, f'<b>Обложки экранов</b>\n\nЗагружено {ready_count} из {len(SCREEN_TITLES)}. '
                       'Выберите экран и пришлите фото, видео или GIF в этот чат.',
                 reply_markup=kb(
                     *((cb(f'{label} · {"есть" if _section_has_media(stored.get(key)) else "пусто"}',
                            f'adm:media:sf:{key}:media'),) for key, label in SCREEN_TITLES.items()),
                     (cb('◀️ Все медиа', 'adm:media'),),
                 ))


@router.callback_query(F.data.regexp(r'^adm:media:tariffs:[0-9]{1,6}$'))
async def media_tariffs(call: CallbackQuery, db: Database):
    page = int(call.data.rsplit(':', 1)[1])
    products = await db.read('SELECT * FROM tariffs ORDER BY active DESC,id LIMIT ? OFFSET ?',
                             (PAGE_SIZE + 1, page * PAGE_SIZE), many=True)
    await call.answer()
    await screen(call, '<b>Медиа тарифов</b>\n\nВыберите тариф для загрузки обложки или превью.',
                 reply_markup=kb(
                     *((cb(f'{"✓" if has_product_photo(t) else "○"} {button_tariff_name(t["title"], max_len=35)}',
                            f'adm:media:tariff:{t["id"]}'),) for t in products[:PAGE_SIZE]),
                     pager('adm:media:tariffs', page, len(products) > PAGE_SIZE),
                     (cb('◀️ Все медиа', 'adm:media'),),
                 ))


async def _tariff_media_choices(target: Message | CallbackQuery, tariff: dict, *, notice: str = ''):
    tid = tariff['id']
    cover = 'загружена' if has_product_photo(tariff) else 'пусто'
    preview = 'загружено' if tariff['preview_media_id'] else 'как в карточке'
    title = esc(tariff['title'])
    text = f'<b>🖼 {title}</b>\n\nОбложка · <b>{cover}</b>\nПревью · <b>{preview}</b>'
    if notice:
        text += f'\n\n✅ {esc(notice)}'
    await screen(target, text, reply_markup=kb(
        (cb('Загрузить обложку', f'adm:media:tm:{tid}', style='primary'),),
        (cb('Загрузить «Что внутри?»', f'adm:media:tpm:{tid}'),),
        (cb('Предпросмотр карточки', f'adm:tpreview:{tid}:media'),
         cb('Превью «Что внутри»', f'adm:tpreview:{tid}:details:media')),
        (cb('◀️ К тарифам', 'adm:media:tariffs:0'),),
    ))


@router.callback_query(F.data.regexp(r'^adm:media:tariff:[0-9]{1,16}$'))
async def media_tariff(call: CallbackQuery, shop: Shop):
    tariff = await shop.get_tariff(int(call.data.rsplit(':', 1)[1]))
    if not tariff:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()
    await _tariff_media_choices(call, tariff)


@router.callback_query(F.data == 'adm:sections')
async def sections(call: CallbackQuery, db: Database):
    placeholders = ','.join('?' for _ in SECTION_NAMES)
    stored = {
        row['key']: row
        for row in await db.read(
            f'SELECT key, value, media_id, media_type FROM settings WHERE key IN ({placeholders})',
            tuple(SECTION_NAMES),
            many=True,
        )
    }
    show_help = await help_visible(db)
    rows = []
    for key in SECTION_NAMES:
        row = stored.get(key) or {}
        has_media = _section_has_media(row)
        val = row.get('value') or ''
        badge = ' · 🖼' if has_media else ''
        if key not in MEDIA_ONLY and has_media and _utf16_len(val) > 950:
            badge += ' ⚠️'
        if key == 'help' and not show_help:
            badge += ' · 🙈 скрыт'
        rows.append([cb(f"{SECTION_TITLES.get(key, f'🖼 {key}')}{badge}", f'adm:section:{key}')])
    await call.answer()
    await screen(
        call,
        '<b>🖼 Тексты и баннеры</b>\n\n'
        'Выберите экран, чтобы посмотреть, скопировать или изменить его текст:\n'
        '• <b>Текстовые экраны</b> — можно писать с обычным форматированием Telegram или HTML-тегами.\n'
        '• <b>Экраны (баннер)</b> — Профиль, Оплата и Статистика: здесь задаётся только медиа-баннер.\n'
        '• <b>🖼</b> — баннер уже загружен.',
        reply_markup=kb(*rows),
        rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)),
    )


def _bounded_section_copy_block(val: str, used_chars: int, used_utf16: int) -> str:
    """Build a `<pre>` preview block that keeps the full card safely under Telegram's 4096-char limit."""
    note = '\n<i>…показана часть шаблона (полный текст откроется при нажатии «✏️ Изменить текст»).</i>'
    prefix = '📋 <b>Текущий текст (нажми, чтобы скопировать):</b>\n<pre>'
    max_total = 3950
    limit = min(len(val), 2600)
    while limit > 0:
        copy_body = esc(val[:limit])
        suffix = note if limit < len(val) else ''
        block = f'{prefix}{copy_body}</pre>{suffix}'
        if used_chars + len(block) <= max_total and used_utf16 + _utf16_len(block) <= max_total:
            return block
        if limit == 1:
            break
        limit = max(1, (limit * 3) // 4) if limit > 16 else limit - 1
    return '📋 <b>Текущий текст:</b>\n<i>(Скрыт в превью из-за большого объёма спецсимволов — нажми «✏️ Изменить текст».)</i>'


async def _render_section_card(target: CallbackQuery | Message, db: Database, section: str, *, notice: str = ''):
    row = await db.setting(section)
    val = (row or {}).get('value', '')
    has_media = _section_has_media(row)
    title = SECTION_TITLES.get(section, section)
    hint = SECTION_HINTS.get(section, '')
    media = {'photo': 'фото ✅', 'video': 'видео ✅', 'animation': 'GIF ✅'}.get((row or {}).get('media_type'), 'нет')

    rows = [
        (cb('🖼 Изменить баннер', f'adm:sf:{section}:media'),
         cb('👁 Предпросмотр', f'adm:spreview:{section}')),
    ]
    if section not in MEDIA_ONLY:
        rows.insert(0, (cb('✏️ Изменить текст', f'adm:sf:{section}:text', style='primary'),))
        default_val = DEFAULT_SETTINGS.get(section)
        if default_val is not None and val != default_val:
            rows.append((cb('↩️ Сбросить к стандарту', f'adm:sreset:{section}'),))
    show_help = await help_visible(db) if section == 'help' else None
    if show_help is not None:
        rows.append((cb(
            '🙈 Скрыть раздел «Помощь»' if show_help else '👁 Открыть раздел «Помощь»',
            f'adm:section_help:{int(not show_help)}',
        ),))
    rows.append((cb('◀️ Все разделы', 'adm:sections'),))

    parts = [f"<b>{esc(title)}</b>"]
    if notice:
        parts.append(notice)
    if hint:
        parts.append(f"<i>{esc(hint)}</i>")
    if show_help is not None:
        parts.append(f"👁 Раздел в меню: <b>{'открыт' if show_help else 'скрыт'}</b>")
    parts.append(f"🖼 Баннер: <b>{media}</b>")
    if section in MEDIA_ONLY:
        parts.append('Для этого экрана настраивается только фото или видео-баннер.')
    elif val:
        parts.append(_section_length_line(val, has_media))
        joined = '\n\n'.join(parts)
        parts.append(_bounded_section_copy_block(val, len(joined) + 2, _utf16_len(joined) + 2))
    else:
        parts.append('<i>Текст раздела пока не задан.</i>')
    await screen(target, '\n\n'.join(parts), reply_markup=kb(*rows))


@router.callback_query(F.data.startswith('adm:section:'))
async def section_card(call: CallbackQuery, db: Database):
    section = call.data.split(':')[2]
    if section not in SECTION_NAMES:
        return await call.answer('Неверный раздел')
    await call.answer()
    await _render_section_card(call, db, section)


@router.callback_query(F.data.regexp(r'^adm:section_help:[01]$'))
async def section_help_toggle(call: CallbackQuery, db: Database):
    value = call.data.rsplit(':', 1)[1]
    await _set_visibility_setting(db, call.from_user.id, 'help_visible', value)
    notice = ('✅ <b>Раздел «Помощь» открыт в меню бота.</b>'
              if value == '1' else '🙈 <b>Раздел «Помощь» скрыт из меню бота.</b>')
    await call.answer('Раздел открыт' if value == '1' else 'Раздел скрыт')
    await _render_section_card(call, db, 'help', notice=notice)


@router.callback_query(F.data.startswith('adm:sreset:'))
async def section_reset(call: CallbackQuery, db: Database):
    parts = call.data.split(':')
    section = parts[2] if len(parts) >= 3 else ''
    confirmed = len(parts) == 4 and parts[3] == 'yes'
    if section not in SECTION_NAMES or section in MEDIA_ONLY or section not in DEFAULT_SETTINGS:
        return await call.answer('Для этого раздела нет стандартного текста.', show_alert=True)
    if not confirmed:
        await call.answer()
        title = SECTION_TITLES.get(section, section)
        return await screen(
            call,
            f"<b>↩️ Сбросить текст раздела «{esc(title)}»?</b>\n\n"
            "Текущий текст заменится на стандартный шаблон. Загруженный баннер останется на месте.",
            reply_markup=kb(
                (cb('✅ Да, сбросить текст', f'adm:sreset:{section}:yes', style='danger'),),
                (cb('◀️ Отменить', f'adm:section:{section}'),),
            ),
        )
    await db.set_setting(section, DEFAULT_SETTINGS[section])
    await db.audit(call.from_user.id, 'section_edit', f'{section}:reset')
    await call.answer('Стандартный текст восстановлен')
    await _render_section_card(call, db, section, notice='✅ <b>Восстановлен стандартный текст раздела.</b>')


@router.callback_query(F.data.regexp(r'^adm:spreview:[a-z_]+(?::media)?$'))
async def section_preview(call: CallbackQuery, db: Database, bot: Bot, shop: Shop, config: Config):
    parts = call.data.split(':')
    section = parts[2]
    if section not in SECTION_NAMES:
        return await call.answer('Раздел не найден.', show_alert=True)
    await call.answer()
    from_library = len(parts) == 4
    markup = (
        kb((cb('Заменить баннер', f'adm:media:sf:{section}:media', style='primary'),),
           (cb('◀️ К обложкам экранов', 'adm:media:screens'),))
        if from_library else form_nav('◀️ К разделу', f'adm:section:{section}')
    )
    if section in ('welcome', 'welcome_back'):
        return await render_home(call, db, config, section_key=section, preview_markup=markup)
    if section == 'catalog':
        return await show_catalog(call, shop, db, preview_markup=markup)
    if section == 'profile':
        return await _send_profile(call.message, call.from_user, shop, db, config, preview_markup=markup)
    if section == 'info':
        return await render_info(call, db, preview_markup=markup)
    if section == 'help':
        return await render_help_message(call, db, bot, config, preview_markup=markup)
    if section == 'stats':
        return await render_stats(call, shop, db, preview_markup=markup)
    if section == 'payment':
        tariffs = await shop.catalogs()
        if tariffs:
            sample = tariffs[0]
            order = {'amount_stars': sample['stars'], 'amount_rub': sample['rub'],
                     'duration_days': sample['duration_days'], 'promo_code': '',
                     'channels': sample['channel_ids'], 'delivery_urls': sample['delivery_urls']}
            return await _send_checkout_screen(call.message, db, order, '', title=sample['title'],
                                               crypto_cb='', back_cb='', preview_markup=markup)
    row = await rendered_section(db, section, name=call.from_user.full_name, channel='Тестовый канал',
                                 bot_username=(await bot.me()).username or '')
    text = row['value'] or SECTION_TITLES[section]
    await send_section(call.message, {**row, 'value': text}, markup=markup)


@router.callback_query(F.data.startswith('adm:sf:'))
@router.callback_query(F.data.regexp(r'^adm:media:sf:[a-z_]+:media$'))
async def section_edit_start(call: CallbackQuery, state: FSMContext, db: Database):
    from_library = call.data.startswith('adm:media:')
    parts = call.data.split(':')[1:] if from_library else call.data.split(':')
    if len(parts) != 4:
        return await call.answer('Неверное поле')
    _, _, section, field = parts
    if section not in SECTION_NAMES or field not in ('text', 'media') or (
        field == 'text' and section in MEDIA_ONLY
    ):
        return await call.answer('Неверное поле')
    await state.set_state(AdminState.section_field)
    await state.update_data(section=section, field=field, media_library=from_library)
    title = SECTION_TITLES.get(section, section)
    if field == 'text':
        row = await db.setting(section) or {}
        current = row.get('value') or ''
        has_media = _section_has_media(row)
        copy_block = (f"📋 <b>Текущий текст (тапните, чтобы скопировать и отредактировать):</b>\n"
                      f"<pre>{esc(current[:2600])}</pre>\n\n"
                      if current else '')
        prompt = (
            f"<b>✏️ {esc(title)}</b>\n"
            f"<i>{esc(SECTION_HINTS.get(section, ''))}</i>\n\n"
            f"{copy_block}"
            "<b>Отправьте новый текст одним сообщением</b> (до 4000 символов).\n"
            "Можно оформлять прямо в Telegram (жирный, курсив, ссылки, цитата) <b>или</b> писать HTML-тегами.\n\n"
            f"<b>Авто-подстановки:</b>\n{_section_variables_hint(section)}\n\n"
            f"{_section_length_line(current, has_media) if current else ''}\n"
            "Отмена: кнопка ниже или /admin."
        )
        await send_text(call.message.answer, prompt, markup=form_nav('◀️ Отменить', f'adm:section:{section}'))
    else:
        back = 'adm:media:screens' if from_library else f'adm:section:{section}'
        current = _section_has_media(await db.setting(section))
        suffix = ':media' if from_library else ''
        rows = [(cb('👁 Текущий баннер', f'adm:spreview:{section}{suffix}'),)] if current else []
        rows.append((cb('◀️ Отменить', back),))
        await call.message.answer(
            f"<b>🖼 Баннер · {esc(title)}</b>\n\n"
            "Пришлите одно фото, видео или GIF прямо в этот чат.\n"
            "Чтобы убрать баннер, отправьте <code>удалить</code>.\n"
            "Отмена: кнопка ниже или /admin.",
            reply_markup=kb(*rows),
        )
    await call.answer()


@router.message(AdminState.section_field, ~F.text.startswith('/'))
async def section_edit_save(message: Message, state: FSMContext, db: Database):
    data = await state.get_data()
    section = data['section']
    title = SECTION_TITLES.get(section, section)
    if data['field'] == 'text':
        raw_html = _extract_section_html(message)
        if not raw_html or len(raw_html) > 4000:
            return await message.answer(
                '⚠️ Требуется текст до 4000 символов.',
                reply_markup=form_nav('◀️ Отменить', f'adm:section:{section}'),
            )
        try:
            validate_section_html(raw_html)
        except ValueError as exc:
            return await message.answer(
                f'⚠️ <b>Текст не сохранён:</b> {esc(exc)}\n\n'
                'Исправьте сообщение и отправьте заново, или нажмите «Отменить».',
                reply_markup=form_nav('◀️ Отменить', f'adm:section:{section}'),
            )
        await db.set_setting(section, raw_html)
        row = await db.setting(section) or {}
        extra_info = _section_length_line(raw_html, _section_has_media(row))
    else:
        extracted = _extract_media_upload(message)
        if extracted is None:
            back = 'adm:media:screens' if data.get('media_library') else f'adm:section:{section}'
            return await message.answer(
                '⚠️ Отправьте фото, видео, GIF или слово <code>удалить</code>.',
                reply_markup=form_nav('◀️ Отменить', back),
            )
        mid, kind = extracted
        await db.set_setting(section, media_id=mid, media_type=kind)
        row = await db.setting(section) or {}
        if mid and section not in MEDIA_ONLY:
            extra_info = 'Баннер обновлён.\n' + _section_length_line(row.get('value') or '', True)
        else:
            extra_info = 'Баннер удалён.' if not mid else 'Баннер обновлён.'
    await db.audit(message.from_user.id, 'section_edit', f"{section}:{data['field']}")
    await state.clear()
    if data.get('media_library'):
        next_index = SECTION_NAMES.index(section) + 1
        navigation = (cb('К списку обложек', 'adm:media:screens'),)
        if next_index < len(SECTION_NAMES):
            next_key = SECTION_NAMES[next_index]
            navigation = (cb('Следующий экран ›', f'adm:media:sf:{next_key}:media'), *navigation)
        return await message.answer(
            f'✅ <b>{esc(title)}</b>\n{extra_info}',
            reply_markup=kb(
                (cb('👁 Предпросмотр', f'adm:spreview:{section}:media', style='primary'),),
                (cb('Заменить', f'adm:media:sf:{section}:media'),),
                navigation,
                (cb('◀️ Все медиа', 'adm:media'),),
            ),
        )
    await message.answer(
        f'✅ <b>Раздел «{esc(title)}» сохранён.</b>\n{extra_info}',
        reply_markup=kb(
            (cb('👁 Посмотреть как у юзера', f'adm:spreview:{section}', style='primary'),),
            (cb('✏️ Изменить ещё раз', f'adm:sf:{section}:text'), cb('◀️ К разделу', f'adm:section:{section}'))
            if section not in MEDIA_ONLY else (cb('◀️ К разделу', f'adm:section:{section}'),),
        ),
    )


def _parse_promo_fields(raw_text: str, existing_code: str | None) -> tuple[str, int, int, int]:
    """Parse 'CODE 200 100' or 'CODE 20% 100' into (code, discount_rub, discount_percent, max_uses)."""
    tokens: list[str] = []
    for tok in (raw_text or '').upper().split():
        if tok == '%' and tokens:
            tokens[-1] = tokens[-1] + '%'
        else:
            tokens.append(tok)
    if existing_code:
        tokens.insert(0, existing_code)
    if len(tokens) != 3:
        raise ValueError('Укажите параметры в формате: КОД СКИДКА ЛИМИТ')
    code, raw_disc, raw_uses = tokens
    if not re.fullmatch(r'[A-Z0-9_]{1,28}', code):
        raise ValueError('Код должен содержать 1-28 латинских букв, цифр или _.')
    max_uses = int(raw_uses)
    if not 1 <= max_uses <= 1_000_000:
        raise ValueError('Лимит использований должен быть от 1 до 1000000.')
    if raw_disc.endswith('%'):
        pct = int(raw_disc[:-1])
        if not 1 <= pct <= 99:
            raise ValueError('Процент скидки должен быть от 1% до 99%.')
        return code, 0, pct, max_uses
    discount_rub = int(raw_disc)
    if not 1 <= discount_rub <= 1_000_000:
        raise ValueError('Скидка в ₽ должна быть от 1 до 1000000.')
    return code, discount_rub, 0, max_uses


@router.callback_query(F.data == 'adm:promos')
@router.callback_query(F.data.regexp(r'^adm:promos:[0-9]{1,6}$'))
async def promos(call: CallbackQuery, db: Database):
    await call.answer()
    page = int(call.data.split(':')[-1]) if call.data.count(':') == 2 else 0
    items = await db.read('SELECT * FROM promos WHERE is_personal=0 ORDER BY enabled DESC,code LIMIT ? OFFSET ?',
                          (PAGE_SIZE + 1, page * PAGE_SIZE), many=True)
    rows = [(cb(f"{'🟢' if p['enabled'] else '⚪'} {p['code']} · -{promo_discount_label(p)} · {p['used']}/{p['max_uses']}",
                f"adm:promo:card:{p['code']}"),) for p in items[:PAGE_SIZE]]
    rows.extend((pager('adm:promos', page, len(items) > PAGE_SIZE),
                 (cb('➕ Создать / изменить', 'adm:promo:new', style='success'), cb('🎁 Авто-пуш', 'adm:ppush'))))
    await screen(call, f"<b>🎫 Промокоды</b>\nСтраница {page + 1}"
                 + ('' if items else '\n\nПока нет промокодов.'), reply_markup=kb(*rows),
                 rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)))


@router.callback_query(F.data.regexp(r'^adm:promo:(card|toggle):[A-Z0-9_]{1,28}$'))
@router.callback_query(F.data.regexp(r'^adm:promo:set:[A-Z0-9_]{1,28}:[01]$'))
async def promo_card(call: CallbackQuery, db: Database):
    parts = call.data.split(':')
    code = parts[3]
    if len(parts) == 5:
        value = int(parts[4])
        if value == 1:
            target_promo = await db.read('SELECT * FROM promos WHERE code=?', (code,))
            if not target_promo:
                return await call.answer('Промокод не найден.', show_alert=True)
            if not promo_has_discount(target_promo):
                return await call.answer('Нельзя включить промокод с нулевой скидкой.', show_alert=True)
        changed = await db.execute('UPDATE promos SET enabled=? WHERE code=? AND enabled!=?', (value, code, value))
        if changed:
            await db.audit(call.from_user.id, 'promo_toggle', f'{code}={value}')
    promo = await db.read('SELECT * FROM promos WHERE code=?', (code,))
    if not promo:
        return await call.answer('Промокод не найден.', show_alert=True)
    await call.answer()
    status = 'Выключен' if not promo['enabled'] else 'Лимит исчерпан' if promo['used'] >= promo['max_uses'] else 'Активен'
    text = (f"<b>🎫 Промокод {esc(code)}</b>\n\n"
            f"Статус · {status}\nСкидка <b>{promo_discount_label(promo)}</b>\n"
            f"Использовано <b>{promo['used']}</b> из {promo['max_uses']}")
    rows = [(cb('✏️ Изменить скидку и лимит', f'adm:promo:edit:{code}'),)]
    if not promo.get('is_personal'):
        rows.append((cb('🎁 Назначить в авто-пуш', f'adm:ppush:setcode:{code}'),))
    rows.extend((
        (cb('Выключить' if promo['enabled'] else 'Включить',
            f"adm:promo:set:{code}:{int(not promo['enabled'])}",
            style='danger' if promo['enabled'] else 'success'),),
        (cb('◀️ Промокоды', 'adm:promos'),),
    ))
    await screen(call, text, reply_markup=kb(*rows))


@router.callback_query(F.data == 'adm:promo:new')
@router.callback_query(F.data.regexp(r'^adm:promo:edit:[A-Z0-9_]{1,28}$'))
async def promo_new_start(call: CallbackQuery, state: FSMContext, db: Database):
    parts = call.data.split(':')
    code = parts[-1] if len(parts) == 4 else None
    if code and not await db.read('SELECT 1 FROM promos WHERE code=?', (code,)):
        return await call.answer('Промокод не найден.', show_alert=True)
    await state.set_state(AdminState.promo_new)
    await state.update_data(code=code)
    await call.answer()
    text = (
        f'<b>✏️ {esc(code)}</b>\n\nВведите скидку (в ₽ или %) и лимит.\n'
        'Например <code>200 100</code> (200 ₽) или <code>20% 100</code> (20%).'
        if code else
        '<b>➕ Промокод</b>\n\nВведите код, скидку (в ₽ или %) и лимит.\n'
        'Например <code>VIP200 200 100</code> (200 ₽) или <code>VIP20 20% 100</code> (20%).'
    )
    await screen(call, text, reply_markup=form_nav('◀️ Отменить', f'adm:promo:card:{code}' if code else 'adm:promos'))


@router.message(AdminState.promo_new, ~F.text.startswith('/'))
async def promo_new_save(message: Message, state: FSMContext, db: Database):
    try:
        existing_code = (await state.get_data()).get('code')
        code, discount, discount_percent, max_uses = _parse_promo_fields(message.text or '', existing_code)
        await db.execute(
            '''INSERT INTO promos(code,discount,discount_percent,max_uses) VALUES(?,?,?,?)
               ON CONFLICT(code) DO UPDATE SET discount=excluded.discount,
               discount_percent=excluded.discount_percent,
               max_uses=excluded.max_uses''',
            (code, discount, discount_percent, max_uses),
        )
        await db.audit(message.from_user.id, 'promo_upsert', code)
        await state.clear()
        await message.answer('✅ Промокод сохранён.', reply_markup=form_nav('🎫 К промокоду', f'adm:promo:card:{code}'))
    except Exception as exc:
        await message.answer(f'Ошибка формата: {esc(exc)}\nПопробуйте ещё раз или /admin.')


SETTING_LABELS = {
    'project_name': '🏷 Название проекта',
    'support_url': '💬 Поддержка (HTTPS-ссылка)',
    'reviews_url': '⭐ Отзывы (HTTPS-ссылка)',
    'partnership_contact': '🤝 Сотрудничество (контакт/текст)',
    'upgrade_fixed_rub': '💳 Доплата за «Всё сразу»',
    'upgrade_credit_pct': '📊 Процент зачёта апгрейда',
}


async def _set_visibility_setting(db: Database, admin_id: int, key: str, value: str):
    await db.set_setting(key, value)
    await db.audit(admin_id, 'setting_edit', key)


@router.callback_query(F.data == 'adm:settings')
@router.callback_query(F.data.regexp(r'^adm:(contacts|reviews|help|upgrade|purchase_alerts):[01]$'))
async def settings(call: CallbackQuery, db: Database):
    if call.data != 'adm:settings':
        _, section, value = call.data.split(':')
        key = {
            'contacts': 'contacts_visible', 'reviews': 'reviews_visible', 'help': 'help_visible',
            'upgrade': 'upgrade_enabled', 'purchase_alerts': 'purchase_alerts_enabled',
        }[section]
        await _set_visibility_setting(db, call.from_user.id, key, value)
    visible = await contacts_visible(db)
    show_reviews = await reviews_visible(db)
    show_help = await help_visible(db)
    purchase_alerts = (await db.setting('purchase_alerts_enabled') or {}).get('value', '1') == '1'
    rows = [[cb(name, f'adm:setting:{field}')] for field, name in SETTING_LABELS.items()
            if field not in ('upgrade_fixed_rub', 'upgrade_credit_pct')]
    rows.append([cb('💳 Доплата за комплект', 'adm:setting:upgrade_fixed_rub'),
                 cb('📊 Процент зачёта', 'adm:setting:upgrade_credit_pct')])
    rows.append([
        cb('👁 Скрыть контакты' if visible else '👁 Показать контакты', f'adm:contacts:{int(not visible)}'),
        cb('👁 Скрыть отзывы' if show_reviews else '👁 Показать отзывы', f'adm:reviews:{int(not show_reviews)}'),
    ])
    rows.append([cb('👁 Скрыть раздел «Помощь»' if show_help else '👁 Открыть раздел «Помощь»',
                    f'adm:help:{int(not show_help)}')])
    rows.append([cb('🔔 Уведомления о покупках: вкл' if purchase_alerts else '🔕 Уведомления о покупках: выкл',
                    f'adm:purchase_alerts:{int(not purchase_alerts)}')])
    upgrade_enabled, fixed_rub, credit_pct = await upgrade_config(db)
    rows.append((cb('⏸ Выключить доплату за комплект' if upgrade_enabled else '▶️ Включить доплату за комплект',
                    f'adm:upgrade:{int(not upgrade_enabled)}'),))
    upgrade_mode = (
        f'фиксированная доплата {fmt_rub(fixed_rub)} ₽'
        if fixed_rub else f'автоматический зачёт ({credit_pct}%)'
    )
    text = (
        '<b>⚙️ Настройки и контакты</b>\n\n'
        f'Уведомления о покупках · <b>{"включены" if purchase_alerts else "выключены"}</b>\n'
        f'Переход на «Всё сразу» · <b>{"включён" if upgrade_enabled else "выключен"}</b>\n'
        f'Режим · {upgrade_mode}\n'
        'Доплата доступна покупателям с подходящими прошлыми заказами. '
        'При отключении комплект продаётся на общих условиях.'
    )
    if fixed_rub:
        text += '\nФиксированная доплата действует, когда она ниже обычной цены комплекта.'
    await call.answer()
    await screen(call, text,
                 reply_markup=kb(*rows),
                 rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)))


@router.callback_query(F.data.startswith('adm:setting:'))
async def settings_start(call: CallbackQuery, state: FSMContext, db: Database):
    key = call.data.split(':', 2)[2]
    if key not in SETTING_LABELS:
        return await call.answer('Нет такого параметра')
    old = await db.project_name() if key == 'project_name' else (await db.setting(key) or {}).get('value', '')
    await state.set_state(AdminState.settings_field)
    await state.update_data(key=key)
    prompt = f"<b>{SETTING_LABELS[key]}</b>\nТекущее: <code>{esc(old[:350]) or 'не задано'}</code>\n\n"
    if key == 'partnership_contact':
        prompt += 'Отправьте контакт менеджера (например, @manager, https://t.me/manager или пояснительный текст).\nДля удаления отправьте «-».\nОтмена: /admin'
    elif key in ('support_url', 'reviews_url'):
        prompt += 'Отправьте полную HTTPS-ссылку (например, https://t.me/my_support).\nДля удаления отправьте «-».\nОтмена: /admin'
    elif key == 'upgrade_fixed_rub':
        prompt += ('Введите сумму в рублях, которую покупатель заплатит за «Всё сразу» после прошлой покупки.\n'
                   'Введите 0 для автоматического зачёта прошлых оплат. Фиксированная доплата действует, '
                   'когда она ниже обычной цены комплекта.')
    elif key == 'upgrade_credit_pct':
        prompt += ('Введите, сколько процентов от прошлых оплат (от 1 до 100) зачитывать в скидку при апгрейде.\n'
                   'Например, 60 или 100. «-» восстановит 100%. Действует при выключенной фиксированной доплате.')
    else:
        prompt += (f'Пришлите новое название одной строкой, до 80 символов. «-» восстановит {DEFAULT_PROJECT_NAME}.\n'
                   'Тексты и нижнее меню будут использовать новое название.\nОтмена: /admin')
    await call.answer()
    await screen(call, prompt, reply_markup=form_nav('◀️ Отменить', 'adm:settings'))


@router.message(AdminState.settings_field, ~F.text.startswith('/'))
async def settings_save(message: Message, state: FSMContext, db: Database):
    key = (await state.get_data())['key']
    value = (message.text or '').strip()
    if not value:
        return await message.answer('Пришлите значение текстом.')
    if value == '-':
        value = {'project_name': DEFAULT_PROJECT_NAME, 'upgrade_fixed_rub': '0', 'upgrade_credit_pct': '100'}.get(key, '')
    if key == 'upgrade_fixed_rub':
        if not re.fullmatch(r'[0-9]{1,7}', value) or int(value) > 1_000_000:
            return await message.answer('Пришлите целую сумму от 0 до 1 000 000 ₽. Ноль включает автоматический зачёт.')
        value = str(int(value))
    if key == 'upgrade_credit_pct':
        if not re.fullmatch(r'[0-9]{1,3}', value) or not 1 <= int(value) <= 100:
            return await message.answer('Пришлите целое число от 1 до 100 (процент зачёта прошлых оплат).')
        value = str(int(value))
    if key == 'project_name' and (len(value.splitlines()) != 1 or any(ord(char) < 32 for char in value)):
        return await message.answer('Пришлите название одной строкой.')
    if key in ('support_url', 'reviews_url') and value and not is_https_url(value):
        return await message.answer('Нужна полная HTTPS-ссылка, например https://t.me/my_support')
    limit = 80 if key == 'project_name' else 2000
    if len(value) > limit:
        return await message.answer(f'Не более {limit} символов.')
    await db.set_setting(key, value)
    await db.audit(message.from_user.id, 'setting_edit', key)
    await state.clear()
    if key == 'project_name':
        text = f'✅ Название проекта сохранено — <b>{esc(value)}</b>.'
    elif key == 'upgrade_fixed_rub':
        text = (
            f'✅ Доплата за «Всё сразу» · <b>{fmt_rub(int(value))} ₽</b>.\n'
            'Предложение появится, когда эта сумма ниже обычной цены комплекта.'
            if int(value) else '✅ Включён автоматический расчёт доплаты с зачётом прошлых оплат.'
        )
    elif key == 'upgrade_credit_pct':
        text = f'✅ Процент зачёта при апгрейде · <b>{int(value)}%</b>.'
    else:
        text = '✅ Настройка сохранена.'
    await message.answer(text, reply_markup=form_nav('◀️ Настройки', 'adm:settings'))


ORDER_FILTERS = {
    'all': 'Все', 'review': 'На проверке', 'delivery': 'Выдача',
    'paid': 'Оплачены', 'pending': 'Ожидают оплаты', 'refunded': 'Возвраты',
}


async def orders_page(target: Message | CallbackQuery, db: Database, mode: str = 'all', page: int = 0,
                      user_id: int | None = None):
    conditions, args = [], []
    if mode == 'delivery':
        conditions.append(DELIVERY_CONDITION)
        args.append(now())
    elif mode != 'all':
        conditions.append('o.status=?')
        args.append(mode)
    if user_id is not None:
        conditions.append('o.user_id=?')
        args.append(user_id)
    where = 'WHERE ' + ' AND '.join(conditions) if conditions else ''
    items = await db.read(f"""SELECT o.* FROM orders o {where}
        ORDER BY o.created_at DESC,o.rowid DESC LIMIT ? OFFSET ?""",
        (*args, PAGE_SIZE + 1, page * PAGE_SIZE), many=True)
    rows = []
    if user_id is None:
        filters = [cb(label, f'adm:orders:{key}:0', style='primary' if mode == key else None)
                   for key, label in ORDER_FILTERS.items()]
        rows.extend((filters[:3], filters[3:]))
        route, back = f'adm:orders:{mode}', ()
        heading = ORDER_FILTERS[mode]
    else:
        route = f'adm:uorders:{user_id}'
        back = (cb('◀️ Пользователь', f'adm:user:{user_id}'),)
        heading = f'Пользователь {user_id}'
    for order in items[:PAGE_SIZE]:
        status = ORDER_STATUS.get(order['status'], order['status'])
        label = f"{order['id'][:8]} · {order_amount(order)} · {status}"
        rows.append((cb(label, f"adm:order:{order['id']}"),))
    rows.extend((pager(route, page, len(items) > PAGE_SIZE),
                 (cb('🔍 Найти заказ', 'adm:lookuporder'), cb('🔄 Обновить', f'{route}:{page}'), *back)))
    text = f"<b>💳 Заказы · {heading}</b>\nСтраница {page + 1}"
    if mode == 'delivery':
        text += '\nАктивные покупки, по которым ещё не доставлено уведомление.'
    if not items:
        text += '\n\nВ этом разделе пока пусто.'
    await screen(target, text, reply_markup=kb(*rows),
                 rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)) if user_id is None else None)


@router.callback_query(F.data == 'adm:orders')
@router.callback_query(F.data.regexp(r'^adm:orders:(all|review|delivery|paid|pending|refunded):[0-9]{1,6}$'))
async def orders(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    mode, page = (parts[2], int(parts[3])) if len(parts) == 4 else ('all', 0)
    await orders_page(call, db, mode, page)


@router.callback_query(F.data.regexp(r'^adm:uorders:[0-9]{1,16}:[0-9]{1,6}$'))
async def orders_for_user(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, uid, page = call.data.split(':')
    await orders_page(call, db, page=int(page), user_id=int(uid))


async def order_details(target: Message | CallbackQuery, db: Database, order: dict):
    order_id = order['id']
    purchase = await db.read("""SELECT p.*, (SELECT COUNT(*) FROM grants WHERE purchase_id=p.id AND state='error') AS errors,
        (SELECT COUNT(*) FROM grants WHERE purchase_id=p.id AND revoke_retry_at IS NOT NULL) AS revoke_errors
        FROM purchases p WHERE p.order_id=?""", (order_id,))
    rows = []
    if order['status'] == 'review' and order['provider'] == 'manual':
        rows.extend(((cb('✅ Подтвердить платёж', f'adm:approve:{order_id}', style='success'),),
                     (cb('❌ Отклонить', f'adm:reject:{order_id}', style='danger'),)))
    if order['provider'] == 'stars' and order['charge_id'] and order['status'] == 'paid':
        rows.append((cb('↩️ Возврат Stars', f'adm:refund:{order_id}'),))
    status_label = ORDER_STATUS.get(order['status'], 'Неизвестный статус')
    text = (f"<b>💳 Заказ · {status_label}</b>\n"
            f"<code>{esc(order_id)}</code>\n\n"
            f"📦 {esc(order['title'][:120])}\n"
            f"💰 <b>{order_amount(order)}</b> · {PROVIDERS.get(order['provider'], 'Другой способ')}\n"
            f"👤 Покупатель <code>{order['user_id']}</code>\n"
            f"🕓 Создан {short_date(order['created_at'])}\n")
    if order['paid_at']:
        text += f"Оплата {short_date(order['paid_at'])}\n"
    if order['refund_requested_at']:
        text += '\n⏳ Возврат ожидает подтверждения платёжной системы. Выдача приостановлена.\n'
    if order.get('invoice_failure_at') and not (order['payment_url'] or order['external_id']):
        reason = _ISSUE_REASONS.get(order.get('invoice_failure_kind'), 'Сбой создания счёта')
        text += f'\n⚠️ {reason} · {short_date(order["invoice_failure_at"])}\n'
    if order.get('reconcile_failure_at') and order['status'] in ('pending', 'expired'):
        text += f'\n⚠️ Ошибка сверки · {short_date(order["reconcile_failure_at"])}\n'
    if order['promo_code'] and order['checkout_id'] and order['status'] in ('pending', 'expired'):
        text += '\nПромокод зарезервирован до сверки платежа.\n'
    payment_id = order['charge_id'] or order['external_id']
    if payment_id:
        text += f"ID платежа <code>{esc(payment_id[:200])}</code>\n"
    if order['provider'] == 'stars':
        bot_id = int(order.get('payment_bot_id') or 0)
        rec = await db.read('SELECT username, display_name FROM stars_receivers WHERE bot_id=?', (bot_id,)) if bot_id > 0 else None
        text += f"Касса Stars · <b>{esc(admin_receiver_label(rec, bot_id))}</b>\n"
    if order['provider'] == 'cactuspay' and order['paid_at']:
        if order.get('cactus_fee_minor') is not None:
            text += (f"Комиссия CactusPay · <b>{fmt_money(order['cactus_fee_minor'] / 100)} ₽</b>\n"
                     f"После комиссии · <b>{fmt_money(order['net_rub'])} ₽</b>\n"
                     f"Зачислено в кассе · <b>{esc(order['cactus_credit_usd'])} USD</b>\n")
        else:
            text += (f"По расчётной комиссии ({fmt_money(order['fee_pct'])}%) · "
                     f"<b>≈ {fmt_money(order['net_rub'])} ₽</b>\n")
            if order['status'] == 'paid' and not order['refund_requested_at']:
                rows.append((cb('💱 Сверить зачисление', f'adm:cactuscredit:{order_id}', style='primary'),))
    elif order['provider'] == 'merchant001' and order['paid_at']:
        text += (f"Расчётная комиссия Merchant001 · <b>{order['fee_pct']:g}%</b>\n"
                 f"После комиссии · <b>≈ {fmt_money(order['net_rub'])} ₽</b>\n")
    if order['promo_code']:
        text += f"Промокод <code>{esc(order['promo_code'])}</code>\n"
    if order['greeting_event_id']:
        source = await db.read("""SELECT e.chat_id,c.title FROM greeting_events e
            LEFT JOIN welcome_channels c ON c.chat_id=e.chat_id WHERE e.id=?""", (order['greeting_event_id'],))
        if source:
            text += f"Источник · {esc((source['title'] or str(source['chat_id']))[:70])}\n"
    if order.get('partner_id'):
        partner_row = await db.read('SELECT project_name FROM partners WHERE user_id=?', (order['partner_id'],))
        pname = esc((partner_row or {}).get('project_name') or str(order['partner_id']))
        share_str = (f"{order['partner_stars']} ⭐" if order['provider'] == 'stars'
                     else f"{fmt_money(order.get('partner_rub') or 0)} ₽ (Net {fmt_money(order.get('net_rub') or 0)} ₽)")
        text += f"Партнёр · <b>{pname}</b> ({order.get('partner_share_pct') or 0}% → {share_str})\n"
        if order['provider'] == 'merchant001' and (order['partner_available_at'] or '') > now():
            text += f"Доля доступна с {short_date(order['partner_available_at'])}\n"
    links = [cb('👤 Покупатель', f"adm:user:{order['user_id']}")]
    if order.get('partner_id'):
        links.append(cb('🤝 Партнёр', f"adm:prt:card:{order['partner_id']}:7"))
    if purchase:
        if order['notice_sent']:
            status = 'уведомление отправлено'
        elif order['status'] == 'refunded':
            status = 'закрыта после возврата'
        elif order['refund_requested_at']:
            status = 'приостановлена на время возврата'
        elif purchase['expires_at'] and purchase['expires_at'] <= now():
            status = 'доступ завершён, уведомление не доставлено'
        else:
            status = 'уведомление в очереди'
        text += f"\n<b>Выдача</b> · {status}"
        if purchase['errors']:
            text += f" · ошибок приглашений {purchase['errors']}"
        if purchase['expires_at'] and purchase['expires_at'] <= now() and purchase['revoke_errors']:
            text += f" · ошибок исключения из каналов {purchase['revoke_errors']}"
        links.append(cb('🔑 Открыть доступ', f"adm:purchase:{purchase['id']}", style='primary'))
    if order['provider'] not in ('admin', 'manual', 'stars') and order['status'] in ('pending', 'expired', 'paid'):
        if order['external_id'] and (order['status'] != 'paid' or order['refund_requested_at']):
            rows.append((cb('🔄 Сверить платёж', f'adm:recheck:{order_id}', style='primary'),))
    if order.get('is_test'):
        text = "<b>🧪 ТЕСТОВЫЙ ЗАКАЗ</b>\n" + text
    rows.append((cb('✅ Снять «тестовый»', f'adm:otest:{order_id}:0') if order.get('is_test')
                 else cb('🧪 Пометить тестовым', f'adm:otest:{order_id}:1'),))
    rows.extend((links, (cb('◀️ Заказы', 'adm:orders'), cb('⚠️ Что проверить', 'adm:issues'))))
    await screen(target, text, reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:otest:[a-f0-9]{32}:[01]$'))
async def toggle_order_test_flag(call: CallbackQuery, shop: Shop, db: Database):
    _, _, order_id, raw_flag = call.data.split(':')
    flag = int(raw_flag)
    order = await shop.order(order_id)
    if not order:
        return await call.answer('Заказ не найден.', show_alert=True)
    await db.execute('UPDATE orders SET is_test=? WHERE id=?', (flag, order_id))
    await db.audit(call.from_user.id, 'order_test_flag', f'{order_id}:{flag}')
    await call.answer('Помечен как тестовый.' if flag else 'Пометка теста снята.')
    updated = await shop.order(order_id)
    await order_details(call, db, updated or {**order, 'is_test': flag})


@router.callback_query(F.data.regexp(r'^adm:order:[a-f0-9]{32}$'))
async def order_card(call: CallbackQuery, shop: Shop, db: Database):
    order = await shop.order(call.data.split(':')[2])
    if not order:
        return await call.answer('Заказ не найден.', show_alert=True)
    await call.answer()
    await order_details(call, db, order)


@router.callback_query(F.data.regexp(r'^adm:cactuscredit:[a-f0-9]{32}$'))
async def cactus_credit_start(call: CallbackQuery, state: FSMContext, shop: Shop):
    order_id = call.data.rsplit(':', 1)[1]
    order = await shop.order(order_id)
    if (not order or order['provider'] != 'cactuspay' or order['status'] != 'paid'
            or order['refund_requested_at'] or order['cactus_fee_minor'] is not None):
        return await call.answer('Сверка зачисления недоступна для этого заказа.', show_alert=True)
    await call.answer()
    await state.set_data({'cactus_order_id': order_id})
    await state.set_state(AdminState.cactus_credit)
    await screen(call, 'Перешли одно полное уведомление CactusPay Alerts об успешной оплате этого заказа.',
                 reply_markup=form_nav('‹ К заказу', f'adm:order:{order_id}'))


@router.message(AdminState.cactus_credit, F.text, ~F.text.startswith('/'))
async def cactus_credit_save(message: Message, state: FSMContext, shop: Shop, db: Database):
    order_id = (await state.get_data())['cactus_order_id']
    try:
        await shop.record_cactus_credit(order_id, message.text, message.from_user.id)
    except ShopError as exc:
        return await message.answer(esc(str(exc)), reply_markup=form_nav('‹ К заказу', f'adm:order:{order_id}'))
    await state.clear()
    await order_details(message, db, await shop.order(order_id))


@router.callback_query(F.data.regexp(r'^adm:recheck:[a-f0-9]{32}$'))
async def recheck_order(call: CallbackQuery, shop: Shop, payments: Payments, db: Database):
    order_id = call.data.rsplit(':', 1)[1]
    order = await shop.order(order_id)
    if (not order or order['provider'] not in shop.external_providers or not order['external_id']
            or order['status'] not in ('pending', 'expired', 'paid')):
        return await call.answer('Сверка кассы недоступна для этого заказа.', show_alert=True)
    await call.answer()
    try:
        await payments.reconcile(order)
    except (GatewayError, ClientError, TimeoutError, ShopError) as exc:
        log.info('Admin invoice reconciliation failed for order %s: %s', order_id, type(exc).__name__)
    await order_details(call, db, await shop.order(order_id) or order)


@router.callback_query(F.data.startswith('adm:refund:'))
async def refund_confirmation(call: CallbackQuery, shop: Shop):
    order = await shop.order(call.data.split(':', 2)[2])
    if not order or order['provider'] != 'stars' or not order['charge_id'] or order['status'] != 'paid':
        return await call.answer('Заказ недоступен для возврата.', show_alert=True)
    await call.answer()
    warning = '\n\nГотовая ссылка может остаться рабочей после возврата.' if order['delivery_urls'] != '[]' else ''
    await screen(call, f"<b>↩️ Подтверждение возврата</b>\n\nВернуть <b>{order['amount_stars']} ⭐</b> покупателю и закрыть доступ по заказу?{warning}",
        reply_markup=kb((cb('⚠️ Подтвердить возврат', f"adm:refundok:{order['id']}", style='danger'),),
                        (cb('◀️ Отмена', f"adm:order:{order['id']}"),)))


@router.callback_query(F.data.startswith('adm:refundok:'))
async def refund_confirmed(call: CallbackQuery, shop: Shop, db: Database, bot: Bot,
                           stars_receivers: StarsReceivers | None = None):
    await call.answer()
    order_id = call.data.split(':', 2)[2]
    order = await shop.order(order_id)
    if not order or order['provider'] != 'stars' or not order['charge_id'] or order['status'] != 'paid':
        return await call.message.answer('Заказ недоступен для возврата.')

    order_bot_id = int(order.get('payment_bot_id') or 0)
    refund_bot = bot
    if order_bot_id > 0:
        if stars_receivers is None:
            return await screen(
                call,
                '❌ Невозможно выполнить возврат: менеджер касс Stars недоступен. '
                'Возврат должен выполняться строго через исходную кассу.',
                reply_markup=form_nav('◀️ К заказу', f'adm:order:{order_id}'),
            )
        try:
            refund_bot = await stars_receivers.get_bot(order_bot_id)
        except StarsReceiverError as exc:
            return await screen(
                call,
                f'❌ Невозможно выполнить возврат через исходную кассу (<code>{order_bot_id}</code>): '
                f'{esc(str(exc))}',
                reply_markup=form_nav('◀️ К заказу', f'adm:order:{order_id}'),
            )

    async def request_refund():
        return await refund_bot.refund_star_payment(order['user_id'], order['charge_id'], request_timeout=10)

    try:
        await db.audit(call.from_user.id, 'stars_refund_requested', order_id)
        if order_bot_id == 0:
            changed = await shop.refund_stars(order['charge_id'], order['amount_stars'], user_id=order['user_id'],
                                              order_id=order_id, request_refund=request_refund)
        else:
            changed = await shop.refund_stars(order['charge_id'], order['amount_stars'], user_id=order['user_id'],
                                              order_id=order_id, payment_bot_id=order_bot_id,
                                              request_refund=request_refund)
    except (TelegramAPIError, TimeoutError, OSError):
        log.warning('Refund API did not confirm order %s', order_id, exc_info=True)
        current = await shop.order(order_id)
        text = ('Возврат ожидает сверки с Telegram. Выдача приостановлена.' if current['refund_requested_at']
                else 'Telegram отклонил возврат. Доступ сохранён. Проверьте данные и повторите попытку.')
        return await screen(call, text,
                            reply_markup=form_nav('◀️ К заказу', f'adm:order:{order_id}'))
    if changed:
        await db.audit(call.from_user.id, 'stars_refunded', order_id)
    await screen(call, '✅ Stars возвращены. Доступ по заказу закрыт.' if changed else
                 'Статус возврата смотрите в карточке заказа.',
                 reply_markup=form_nav('◀️ К заказу', f'adm:order:{order_id}'))


@router.callback_query(F.data == 'adm:lookuporder')
async def lookup_order_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminState.lookup_order)
    await call.answer()
    await screen(call, '<b>🔍 Найти заказ</b>\n\nВведите полный номер, первые 8 символов или ID платежа.',
                 reply_markup=form_nav('◀️ Отменить', 'adm:orders'))


@router.message(AdminState.lookup_order, ~F.text.startswith('/'))
async def lookup_order_finish(message: Message, state: FSMContext, db: Database):
    value = (message.text or '').strip().lstrip('#')
    if not value:
        return await message.answer('Введите номер заказа или платежа.')
    prefix = value.lower() + '%' if re.fullmatch(r'[0-9a-fA-F]{8}', value) else ''
    items = await db.read("""SELECT * FROM orders WHERE id=? OR charge_id=? OR external_id=? OR id LIKE ?
        ORDER BY created_at DESC LIMIT 2""", (value.lower(), value, value, prefix), many=True)
    if not items:
        return await message.answer('Заказ не найден. Проверьте номер или нажмите «Отменить».')
    if len(items) > 1:
        return await message.answer('Нашлось несколько заказов. Введите полный номер заказа.')
    await state.clear()
    await order_details(message, db, items[0])


@router.callback_query(F.data.startswith('adm:approve:'))
async def approve_manual(call: CallbackQuery, shop: Shop, db: Database,
                         bot: Bot | None = None, config: Config | None = None):
    order_id = call.data.split(':', 2)[2]
    try:
        changed = await shop.settle(order_id, 'manual')
    except ShopError as exc:
        return await call.answer(str(exc)[:180], show_alert=True)
    if changed:
        await db.audit(call.from_user.id, 'manual_payment_approved', order_id)
        bot_obj = bot or getattr(call, 'bot', None)
        if bot_obj is not None:
            await dispatch_whale_alerts(bot_obj, db, config)
    current = await shop.order(order_id)
    status = ('Уже оплачено.' if current and current['status'] == 'paid'
              else 'Заказ уже закрыт. Проверьте актуальный статус.')
    await call.answer('Подтверждено. Выдача доступа запущена.' if changed else status, show_alert=True)
    if call.message and current:
        await order_details(call, db, current)


@router.callback_query(F.data.startswith('adm:reject:'))
async def reject_manual(call: CallbackQuery, db: Database, bot: Bot):
    order_id = call.data.split(':', 2)[2]
    def txn(con):
        order = con.execute(
            "SELECT id, user_id FROM orders WHERE id=? AND provider='manual' AND status='review'",
            (order_id,),
        ).fetchone()
        if not order:
            return None
        changed = con.execute(
            "UPDATE orders SET status='failed' WHERE id=? AND provider='manual' AND status='review'",
            (order_id,),
        ).rowcount
        return dict(order) if changed else None
    rejected = await db.atomic(txn)
    if rejected:
        await db.audit(call.from_user.id, 'manual_payment_rejected', order_id)
        try:
            await bot.send_message(rejected['user_id'], f'❌ Ручной платёж по заказу <code>{order_id}</code> отклонён. Если средства списаны, обратись в поддержку с чеком.')
        except Exception:
            pass
    await call.answer('Отклонено.' if rejected else 'Статус уже изменился.', show_alert=True)
    if call.message:
        current = await db.read('SELECT * FROM orders WHERE id=?', (order_id,))
        if current:
            await order_details(call, db, current)


USERS_PAGE_SIZE = 5
USER_FILTER_MODES = (
    'recent', 'buyers', 'nobuy', 'unpaid', 'new', 'active', 'whales',
    'owner', 'partner', 'greeting', 'direct', 'alive', 'blocked', 'abandoners',
)
_USER_FILTER_REGEX = r'^adm:users:(recent|buyers|nobuy|unpaid|new|active|whales|owner|partner|greeting|direct|alive|blocked|abandoners):[0-9]{1,6}$'
_USER_FILTER_LABELS = {
    'recent': '🕒 Все (активность)',
    'buyers': '🛒 Покупатели',
    'nobuy': '⚪ Без покупок',
    'unpaid': '⏳ Неоплаченный счёт',
    'abandoners': '🔥 Бросили оплату (живы)',
    'alive': '🟢 Доступны (не забл.)',
    'blocked': '🚫 Заблокировали бота',
    'new': '🆕 Недавние регистрации',
    'active': '🔥 По активности',
    'whales': '🐋 Топ LTV',
    'owner': '💎 Мои источники',
    'partner': '🤝 Партнёры',
    'greeting': '👋 С приветствий',
    'direct': '🚀 Прямой запуск',
}
_LAST_USERS_CTX: dict[int, tuple[str, int]] = {}


@router.callback_query(F.data.regexp(r'^adm:usersfilters:(recent|buyers|nobuy|unpaid|new|active|whales|owner|partner|greeting|direct|alive|blocked|abandoners)$'))
async def user_filters_menu(call: CallbackQuery):
    current = call.data.rsplit(':', 1)[1]
    await call.answer()
    items = [cb(lbl, f'adm:users:{key}:0', style='primary' if key == current else None)
             for key, lbl in _USER_FILTER_LABELS.items()]
    rows = [tuple(items[i:i + 2]) for i in range(0, len(items), 2)]
    rows.append((cb('‹ К списку', f'adm:users:{current}:0'),))
    await screen(call, '<b>🎛 Фильтры пользователей</b>\n\nВыбери сегмент:', reply_markup=kb(*rows))


@router.callback_query(F.data == 'adm:users')
@router.callback_query(F.data.regexp(r'^adm:users:[0-9]{1,6}$'))
@router.callback_query(F.data.regexp(_USER_FILTER_REGEX))
async def user_list(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    if len(parts) == 4:
        mode, page = parts[2], int(parts[3])
    elif len(parts) == 3:
        mode, page = 'recent', int(parts[2])
    else:
        mode, page = 'recent', 0
    if call.from_user:
        _LAST_USERS_CTX[call.from_user.id] = (mode, page)

    summary, health = await asyncio.gather(users_origin_summary(db), audience_health_summary(db, None))
    total = summary['total']
    from_greetings = summary['from_greetings']
    direct = summary['direct']
    via_sql = via_greeting_sql('u')
    ts_now = now()

    if mode == 'whales':
        users = await db.read(
            f"""SELECT u.*, COALESCE(SUM(o.amount_rub), 0) AS ltv,
                       CASE WHEN {via_sql} THEN 1 ELSE 0 END AS via_greeting
                FROM users u
                JOIN orders o ON o.user_id=u.user_id
                WHERE o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
                GROUP BY u.user_id
                HAVING ltv > 0
                ORDER BY ltv DESC, u.last_seen DESC, u.user_id DESC
                LIMIT ? OFFSET ?""",
            (USERS_PAGE_SIZE + 1, page * USERS_PAGE_SIZE),
            many=True,
        )
        rows = [(
            cb(f"🐋 {u['ltv']} ₽ · {'👋' if u['via_greeting'] else '🚀'} "
               f"{(u['name'] or u['username'] or 'Пользователь')[:19]} · {u['user_id']}",
               f"adm:user:{u['user_id']}"),
        ) for u in users[:USERS_PAGE_SIZE]]
        subtitle = f"Топ покупателей по LTV ({fmt_rub(summary['whales'])})"
    else:
        where_sql = ''
        params: list = []
        order_sql = 'ORDER BY u.last_seen DESC, u.user_id DESC'
        subtitle = 'По последней активности'
        if mode == 'greeting':
            where_sql = f'WHERE {via_sql}'
            subtitle = f'Пришли с приветствий ({fmt_rub(from_greetings)})'
        elif mode == 'direct':
            where_sql = f'WHERE NOT ({via_sql})'
            subtitle = f'Просто с запуска бота ({fmt_rub(direct)})'
        elif mode == 'buyers':
            where_sql = (
                "WHERE EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id "
                "AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL)"
            )
            subtitle = 'Покупатели'
        elif mode == 'nobuy':
            where_sql = (
                "WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id "
                "AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL)"
            )
            subtitle = 'Без покупок'
        elif mode == 'unpaid':
            where_sql = (
                "WHERE EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id "
                "AND o.status='pending' AND o.expires_at>? AND o.provider!='admin' "
                "AND (o.invoice_sent_at IS NOT NULL OR o.payment_url!='' OR o.external_id!='' OR o.checkout_id!=''))"
            )
            params.append(ts_now)
            subtitle = 'С неоплаченным неистёкшим счётом'
        elif mode == 'new':
            order_sql = 'ORDER BY u.created_at DESC, u.user_id DESC'
            subtitle = 'Недавно зарегистрированные'
        elif mode == 'active':
            order_sql = 'ORDER BY u.last_seen DESC, u.user_id DESC'
            subtitle = 'По последней активности'
        elif mode == 'owner':
            where_sql = "WHERE COALESCE(u.source_kind, '') != 'partner'"
            subtitle = 'Мои источники'
        elif mode == 'partner':
            where_sql = "WHERE u.source_kind = 'partner'"
            subtitle = 'Партнёрский трафик'
        elif mode == 'blocked':
            where_sql = f'WHERE {is_blocked_sql("u")}'
            subtitle = f"Заблокировали бота ({fmt_rub(health['blocked'])})"
        elif mode == 'alive':
            where_sql = f'WHERE NOT {is_blocked_sql("u")}'
            subtitle = f"Доступны для сообщений ({fmt_rub(health['reachable'])})"
        elif mode == 'abandoners':
            where_sql = f'WHERE {hot_abandoners_sql("u")}'
            subtitle = f"Бросили оплату, доступны ({fmt_rub(health['abandoners_reachable'])})"
        users = await db.read(
            f"""SELECT u.*, CASE WHEN {via_sql} THEN 1 ELSE 0 END AS via_greeting
                FROM users u {where_sql}
                {order_sql}
                LIMIT ? OFFSET ?""",
            (*params, USERS_PAGE_SIZE + 1, page * USERS_PAGE_SIZE),
            many=True,
        )
        rows = [(
            cb(f"{'👋' if u['via_greeting'] else '🚀'} "
               f"{(u['name'] or u['username'] or 'Пользователь')[:27]} · {u['user_id']}",
               f"adm:user:{u['user_id']}"),
        ) for u in users[:USERS_PAGE_SIZE]]

    nav_modes_top = (
        cb('🕒 Все', 'adm:users:recent:0', style='primary' if mode in ('recent', 'active') else None),
        cb('🛒 Покупатели', 'adm:users:buyers:0', style='primary' if mode == 'buyers' else None),
        cb('⚪ Без покупок', 'adm:users:nobuy:0', style='primary' if mode == 'nobuy' else None),
    )
    nav_modes_origin = (
        cb(f'👋 Приветки · {fmt_rub(from_greetings)}', 'adm:users:greeting:0',
           style='primary' if mode == 'greeting' else None),
        cb(f'🚀 С запуска · {fmt_rub(direct)}', 'adm:users:direct:0',
           style='primary' if mode == 'direct' else None),
        cb('🐋 Топ LTV', 'adm:users:whales:0', style='primary' if mode == 'whales' else None),
    )
    all_rows = [nav_modes_top, nav_modes_origin, *rows]
    nav = pager(f'adm:users:{mode}', page, len(users) > USERS_PAGE_SIZE)
    if nav:
        all_rows.append(tuple(nav))
    all_rows.append((
        cb('🔍 Поиск', 'adm:lookupuser'),
        cb('🎛 Фильтры', f'adm:usersfilters:{mode}'),
        cb('🔄 Обновить', f'adm:users:{mode}:{page}'),
    ))
    note = '👋 — пришёл с приветствий · 🚀 — просто с запуска бота'
    text = (
        f"<b>👥 Пользователи</b>\n"
        f"Всего в базе: <b>{fmt_rub(total)}</b>\n"
        f"🟢 Доступны: <b>{fmt_rub(health['reachable'])}</b> ({conversion(health['reachable'], total)}) · "
        f"🚫 Забл.: <b>{fmt_rub(health['blocked'])}</b> ({conversion(health['blocked'], total)})\n"
        f"👋 С приветствий: <b>{fmt_rub(from_greetings)}</b> ({conversion(from_greetings, total)})\n"
        f"🚀 С запуска бота: <b>{fmt_rub(direct)}</b> ({conversion(direct, total)})\n\n"
        f"{subtitle} · стр. {page + 1}"
        + ('' if users else '\n\nЗдесь пока пусто.')
        + f'\n\n<i>{note}</i>'
    )
    stats_rows = [
        ('Всего в базе', fmt_rub(total)),
        ('🟢 Доступны / 🚫 Забл.', f"{fmt_rub(health['reachable'])} ({conversion(health['reachable'], total)}) / "
                                   f"{fmt_rub(health['blocked'])} ({conversion(health['blocked'], total)})"),
        ('👋 С приветствий', f'{fmt_rub(from_greetings)} ({conversion(from_greetings, total)})'),
        ('🚀 С запуска бота', f'{fmt_rub(direct)} ({conversion(direct, total)})'),
    ]
    if mode == 'whales':
        stats_rows.append(('🐋 Китов (с оплатами)', fmt_rub(summary['whales'])))
    rich_html = (
        '<h2>👥 Пользователи</h2>'
        + rich_table(stats_rows)
        + f'<p>{esc(subtitle)} · стр. {page + 1}</p>'
        + ('' if users else '<p>Здесь пока пусто.</p>')
        + f'<footer>{note}</footer>'
    )
    await screen(call, text, reply_markup=kb(*all_rows), rich_html=rich_html,
                 rich_markup=kb(*all_rows, (cb('‹ Назад', 'adm:home'),)))


async def user_details(target: Message | CallbackQuery, db: Database, user: dict):
    uid = user['user_id']
    rates = await revenue_rates(db)
    net_expr = net_revenue_sql('o')
    counts, purchases, origin_row, last_order = await asyncio.gather(
        db.read(f"""SELECT
            (SELECT COUNT(*) FROM orders WHERE user_id=:uid) AS orders,
            (SELECT COUNT(*) FROM orders WHERE user_id=:uid AND status='paid'
                AND provider!='admin' AND refund_requested_at IS NULL) AS paid_orders,
            (SELECT COALESCE(SUM(amount_rub), 0) FROM orders
                WHERE user_id=:uid AND status='paid' AND provider!='admin' AND refund_requested_at IS NULL) AS ltv,
            (SELECT COALESCE(SUM(CASE WHEN provider='stars' THEN amount_stars ELSE 0 END), 0) FROM orders
                WHERE user_id=:uid AND status='paid' AND provider!='admin' AND refund_requested_at IS NULL) AS stars_paid,
            (SELECT COALESCE(SUM(CASE WHEN provider!='stars' THEN amount_rub ELSE 0 END), 0) FROM orders
                WHERE user_id=:uid AND status='paid' AND provider!='admin' AND refund_requested_at IS NULL) AS rub_paid,
            (SELECT COALESCE(SUM(
                CASE WHEN o.provider='stars'
                     THEN (o.amount_stars - CASE WHEN o.partner_id IS NOT NULL THEN COALESCE(o.partner_stars, 0) ELSE 0 END)
                          * :star_usd * :usd_rub
                     ELSE ({net_expr}) - CASE WHEN o.partner_id IS NOT NULL THEN COALESCE(o.partner_rub, 0) ELSE 0 END
                END
            ), 0) FROM orders o
                WHERE o.user_id=:uid AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL) AS owner_income_rub,
            (SELECT COUNT(*) FROM purchases p JOIN orders o ON o.id=p.order_id
                WHERE p.user_id=:uid AND o.status='paid' AND o.refund_requested_at IS NULL
                  AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>:now)) AS active""",
            {'uid': uid, 'now': now(), **rates}),
        db.read("""SELECT p.* FROM purchases p JOIN orders o ON o.id=p.order_id WHERE p.user_id=?
            ORDER BY CASE WHEN o.status='paid' AND o.refund_requested_at IS NULL
                AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?) THEN 0 ELSE 1 END,p.id DESC LIMIT 4""",
            (uid, now()), many=True),
        db.read(
            f'SELECT CASE WHEN {via_greeting_sql("u")} THEN 1 ELSE 0 END AS via_greeting FROM users u WHERE u.user_id=?',
            (uid,),
        ),
        db.read(
            """SELECT id, provider, status, amount_rub, amount_stars, payment_bot_id, created_at
               FROM orders WHERE user_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (uid,),
        ),
    )
    origin_label = '👋 С приветствий' if (origin_row or {}).get('via_greeting') else '🚀 С запуска бота'
    username = '@' + esc(user['username']) if user['username'] else '—'
    partner_line = ''
    partner_row_btn = ()
    if user.get('source_kind') == 'partner' and user.get('source_partner_id'):
        partner = await db.read('SELECT project_name FROM partners WHERE user_id=?', (user['source_partner_id'],))
        pname = esc((partner or {}).get('project_name') or str(user['source_partner_id']))
        partner_line = f"\nИсточник · 🤝 <b>{pname}</b>"
        partner_row_btn = ((cb('🤝 Карточка партнёра', f"adm:prt:card:{user['source_partner_id']}:7"),),)
    elif user.get('source_kind') == 'owner':
        partner_line = '\nИсточник · 💎 <b>Мой трафик</b>'
    last_order_line = ''
    if last_order:
        prov_label = PROVIDERS.get(last_order['provider'], last_order['provider'])
        status_label = ORDER_STATUS.get(last_order['status'], last_order['status'])
        receiver_suffix = ''
        if last_order['provider'] == 'stars':
            bid = int(last_order.get('payment_bot_id') or 0)
            rec = await db.read('SELECT username, display_name FROM stars_receivers WHERE bot_id=?', (bid,)) if bid > 0 else None
            receiver_suffix = f' · {esc(admin_receiver_label(rec, bid))}'
        last_order_line = (
            f"\nПоследний заказ · <code>{esc(last_order['id'][:8])}</code> · "
            f"{order_amount(last_order)} ({esc(prov_label)}{receiver_suffix}) · {esc(status_label)}"
        )

    admin_uid = target.from_user.id if getattr(target, 'from_user', None) else 0
    back_mode, back_page = _LAST_USERS_CTX.get(admin_uid, ('recent', 0))
    back_cb = f'adm:users:{back_mode}:{back_page}'

    is_blocked = bool(
        (user.get('bot_blocked_at') or '')
        or (user.get('promo_push_retry_at') or '') >= '9999-'
        or (user.get('review_push_retry_at') or '') >= '9999-'
    )
    if is_blocked:
        src_map = {'my_chat_member': 'Telegram', 'broadcast_error': 'рассылка', 'push_error': 'автопуш'}
        blk_src = src_map.get(user.get('bot_blocked_source') or '', 'ошибка доставки')
        blk_when = short_date(user['bot_blocked_at']) if user.get('bot_blocked_at') else 'ранее'
        delivery_status = f'🚫 Заблокировал бота ({blk_when} · {blk_src})'
    elif user.get('broadcast_opt_out'):
        delivery_status = '🔕 Отписан от рассылок'
    elif user.get('bot_unblocked_at'):
        delivery_status = f"🟢 Доступен (вернулся {short_date(user['bot_unblocked_at'])})"
    else:
        delivery_status = '🟢 Доступен'

    test_badge = '\n🧪 <b>ТЕСТОВЫЙ АККАУНТ</b> (исключён из аналитики)' if user.get('is_test') else ''
    text = (f"👤 <b>{esc(user['name'][:100]) or 'Пользователь'}</b>{test_badge}\n"
            f"ID <code>{uid}</code> · {username}\n"
            f"Доставка · <b>{delivery_status}</b>\n"
            f"Регистрация {short_date(user['created_at'])}\n"
            f"Активность {short_date(user['last_seen'])}\n"
            f"Вход в бота · <b>{origin_label}</b>\n"
            f"Промокод <code>{esc(user['active_promo']) or '—'}</code>{partner_line}\n\n"
            f"Заказов <b>{counts['orders']}</b> · оплат <b>{counts['paid_orders']}</b> · "
            f"активных доступов <b>{counts['active']}</b>\n"
            f"Оплачено: <b>{fmt_rub(counts['stars_paid'])} ⭐</b> · <b>{fmt_rub(counts['rub_paid'])} ₽</b>\n"
            f"💰 Расчётный доход владельца · <b>~{fmt_money(counts['owner_income_rub'])} ₽</b>\n"
            f"LTV по рублёвому прайсу <b>{fmt_rub(counts['ltv'])} ₽</b>{last_order_line}")
    rows = [(cb(f"#{purchase['id']} · {purchase['title'][:38]}", f"adm:purchase:{purchase['id']}"),)
            for purchase in purchases]
    test_row = (
        (cb('✅ Снять «тестовый»', f'adm:utest:{uid}:0'),)
        if user.get('is_test')
        else (cb('🧪 Тестовый аккаунт', f'adm:utest:{uid}:1'), cb('🧪 + прошлые заказы', f'adm:utest:{uid}:all'))
    )
    rows.extend((*partner_row_btn,
                 test_row,
                 (cb('💳 Все заказы', f'adm:uorders:{uid}:0'),
                  cb('➕ Выдать доступ', f'adm:give:{uid}', style='success')),
                 (cb('🧭 История действий', f'adm:juser:{uid}:0'), cb('🔑 Все доступы', f'adm:uaccess:{uid}:0')),
                 (cb('🔄 Обновить', f'adm:user:{uid}'), cb('◀️ Пользователи', back_cb))))
    await screen(target, text, reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:utest:[0-9]{1,16}:(?:0|1|all)$'))
async def toggle_user_test_flag(call: CallbackQuery, db: Database):
    _, _, raw_uid, mode = call.data.split(':')
    uid = int(raw_uid)
    user = await db.read('SELECT * FROM users WHERE user_id=?', (uid,))
    if not user:
        return await call.answer('Пользователь не найден.', show_alert=True)
    if mode == 'all':
        def mark_all(con):
            con.execute('UPDATE users SET is_test=1 WHERE user_id=?', (uid,))
            cnt = con.execute('UPDATE orders SET is_test=1 WHERE user_id=? AND is_test=0', (uid,)).rowcount
            return cnt
        changed_orders = await db.atomic(mark_all)
        await db.audit(call.from_user.id, 'user_test_flag', f'{uid}:all:{changed_orders}')
        await call.answer(f'Аккаунт и заказы ({changed_orders}) помечены тестовыми.')
    else:
        flag = int(mode)
        await db.execute('UPDATE users SET is_test=? WHERE user_id=?', (flag, uid))
        await db.audit(call.from_user.id, 'user_test_flag', f'{uid}:{flag}')
        await call.answer('Аккаунт помечен тестовым (новые заказы тоже).' if flag else 'Пометка теста снята.')
    updated = await db.read('SELECT * FROM users WHERE user_id=?', (uid,))
    await user_details(call, db, updated or user)


@router.callback_query(F.data.regexp(r'^adm:user:[0-9]{1,16}$'))
async def user_card(call: CallbackQuery, db: Database):
    uid = int(call.data.split(':')[2])
    user = await db.read('SELECT * FROM users WHERE user_id=?', (uid,))
    if not user:
        return await call.answer('Пользователь не найден.', show_alert=True)
    await call.answer()
    await user_details(call, db, user)


@router.callback_query(F.data == 'adm:lookupuser')
async def lookup_user_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminState.lookup_user)
    await call.answer()
    await screen(call, '<b>🔍 Найти пользователя</b>\n\nВведите Telegram ID или @username.',
                 reply_markup=form_nav('◀️ Отменить', 'adm:users'))


@router.message(AdminState.lookup_user, ~F.text.startswith('/'))
async def lookup_user_finish(message: Message, state: FSMContext, db: Database):
    value = (message.text or '').strip().lstrip('@')
    if re.fullmatch(r'[0-9]{1,16}', value):
        users = await db.read('SELECT * FROM users WHERE user_id=?', (int(value),), many=True)
    elif re.fullmatch(r'[A-Za-z0-9_]{1,32}', value):
        users = await db.read('SELECT * FROM users WHERE username=? COLLATE NOCASE LIMIT 2', (value,), many=True)
    else:
        return await message.answer('Введите Telegram ID или @username.')
    if not users:
        return await message.answer('Пользователь не найден.')
    if len(users) > 1:
        return await message.answer('Этот username встречается в нескольких записях. Введите Telegram ID.')
    await state.clear()
    await user_details(message, db, users[0])


ACCESS_FILTERS = {'active': 'Активные', 'errors': 'С ошибками', 'all': 'Все'}


@router.callback_query(F.data == 'adm:grants')
@router.callback_query(F.data.regexp(r'^adm:grants:(active|errors|all):[0-9]{1,6}$'))
async def grant_menu(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    mode, page = (parts[2], int(parts[3])) if len(parts) == 4 else ('active', 0)
    active = "o.status='paid' AND o.refund_requested_at IS NULL AND (p.expires_at IS NULL OR p.expires_at>?)"
    predicate = {'active': active,
                 'errors': '(' + active + """ AND EXISTS (
                            SELECT 1 FROM grants g WHERE g.purchase_id=p.id AND g.state='error'
                              AND g.superseded_at IS NULL
                              AND NOT EXISTS (SELECT 1 FROM grant_delivery_links l WHERE l.grant_id=g.id AND l.url IS NOT NULL)))
                            OR (p.expires_at<=? AND EXISTS (SELECT 1 FROM grants g
                                WHERE g.purchase_id=p.id AND g.revoke_retry_at IS NOT NULL
                                  AND g.state NOT IN ('expired','revoked')))""",
                 'all': '1=1'}[mode]
    args = () if mode == 'all' else (now(), now()) if mode == 'errors' else (now(),)
    items = await db.read(f"""SELECT p.* FROM purchases p JOIN orders o ON o.id=p.order_id WHERE {predicate}
        ORDER BY p.id DESC LIMIT ? OFFSET ?""", (*args, PAGE_SIZE + 1, page * PAGE_SIZE), many=True)
    rows = [tuple(cb(label, f'adm:grants:{key}:0', style='primary' if mode == key else None)
                  for key, label in ACCESS_FILTERS.items())]
    rows.extend((cb(f"#{p['id']} · {p['title'][:28]} · {p['user_id']}", f"adm:purchase:{p['id']}"),)
                for p in items[:PAGE_SIZE])
    rows.extend((pager(f'adm:grants:{mode}', page, len(items) > PAGE_SIZE),
                 (cb('➕ Выдать доступ', 'adm:grant:new', style='success'),)))
    text = f'<b>🔑 Доступы · {ACCESS_FILTERS[mode]}</b>\nСтраница {page + 1}'
    await screen(call, text + ('' if items else '\n\nВ этом разделе пока пусто.'), reply_markup=kb(*rows),
                 rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)))


async def purchase_record(db: Database, purchase_id: int):
    return await db.read("""SELECT p.*,o.status AS order_status,o.notice_sent,o.notice_retry_at,o.delivery_urls,
        o.refund_requested_at
        FROM purchases p JOIN orders o ON o.id=p.order_id WHERE p.id=?""", (purchase_id,))


async def purchase_details(target: Message | CallbackQuery, db: Database, purchase: dict):
    pid = purchase['id']
    grants = await db.read("""SELECT g.*,l.url AS shared_url FROM grants g
        LEFT JOIN grant_delivery_links l ON l.grant_id=g.id
        WHERE g.purchase_id=? ORDER BY g.id""", (pid,), many=True)
    current = not purchase['expires_at'] or purchase['expires_at'] > now()
    refunded = purchase['order_status'] == 'refunded'
    paused = bool(purchase['refund_requested_at']) and not refunded
    active = current and purchase['order_status'] == 'paid' and not paused and not purchase.get('revoked_by_admin', 0)
    removal_errors = [grant for grant in grants if not current and grant['revoke_retry_at']
                      and grant['state'] not in ('expired', 'revoked')]
    status = 'Возврат' if refunded else 'Возврат проверяется' if paused else 'Отозван администратором' if purchase.get('revoked_by_admin', 0) else 'Активен' if active else 'Завершён'
    term_line = f"Действует до {short_date(purchase['expires_at'])}" if purchase['expires_at'] else 'Срок · <b>НАВСЕГДА</b>'
    text = (f"<b>🔑 Доступ #{pid}</b>\n{esc(purchase['title'][:110])}\n\n"
            f"Покупатель <code>{purchase['user_id']}</code>\n"
            f"Состояние <b>{status}</b>\n"
            f"{term_line}\n"
            f"Уведомление {'доставлено' if purchase['notice_sent'] else 'приостановлено' if paused else 'ожидает отправки' if active else 'не доставлено'}")
    if purchase['delivery_urls'] != '[]':
        text += '\nГотовая ссылка. Отзыв уберёт кнопку из кабинета. Уже выданная ссылка может остаться рабочей.'
    invite_errors = [g for g in grants if g['state'] == 'error' and not g['shared_url'] and not g['superseded_at']]
    if grants:
        states = ['replaced' if g['superseded_at'] else
                  'ready' if g['shared_url'] and g['state'] in ('need_link','creating','error') else g['state']
                  for g in grants]
        summary = ' · '.join(f"{GRANT_STATUS.get(state, state)} {states.count(state)}" for state in dict.fromkeys(states))
        text += f'\n\n<b>Каналы</b> · {summary}'
        errors = [f"<code>{g['chat_id']}</code> · {esc(g['last_error'][:130])}"
                  for g in grants if (g in invite_errors or g in removal_errors) and g['last_error']]
        if errors:
            text += '\n' + '\n'.join(errors[:5])
    if removal_errors:
        text += '\n\n⚠️ Не удалось исключить участника из каналов. Проверьте права бота и повторите отзыв.'
    rows = []
    if removal_errors:
        rows.append((cb('🔄 Повторить отзыв', f'adm:retryrevoke:{pid}', style='primary'),))
    if active and not purchase['refund_requested_at'] and (not purchase['notice_sent'] or invite_errors):
        rows.append((cb('🔄 Повторить выдачу', f'adm:retry:{pid}', style='primary'),))
    if active and not purchase['refund_requested_at'] and purchase['delivery_urls'] != '[]':
        rows.append((cb('🔗 Заменить ссылки в покупке', f'adm:fixlinks:{pid}'),))
    actions = []
    if purchase['expires_at'] and not refunded and not purchase['refund_requested_at']:
        actions.append(cb('↗️ Продлить', f'adm:extend:{pid}'))
    if active:
        actions.append(cb('Отозвать доступ', f'adm:revoke:{pid}', style='danger'))
    rows.extend((actions, (cb('💳 Заказ', f"adm:order:{purchase['order_id']}"),
                           cb('👤 Пользователь', f"adm:user:{purchase['user_id']}")),
                 (cb('◀️ Доступы', 'adm:grants'),)))
    await screen(target, text, reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:retryrevoke:[0-9]{1,16}$'))
async def retry_revocation(call: CallbackQuery, db: Database, access: AccessManager):
    pid = int(call.data.split(':')[2])
    await call.answer()
    async with access.lock:
        changed = await db.execute("""UPDATE grants SET revoke_retry_at=NULL
            WHERE purchase_id=? AND revoke_retry_at IS NOT NULL AND state NOT IN ('expired','revoked')
              AND EXISTS (SELECT 1 FROM purchases p WHERE p.id=grants.purchase_id AND p.expires_at<=?)""",
            (pid, now()))
    if changed:
        await db.audit(call.from_user.id, 'retry_revocation', str(pid))
    await screen(call, '✅ Повторный отзыв поставлен в ближайший цикл.' if changed else
                 'Повтор отзыва сейчас не требуется.',
                 reply_markup=form_nav('◀️ К доступу', f'adm:purchase:{pid}'))


@router.callback_query(F.data.regexp(r'^adm:purchase:[0-9]{1,16}$'))
async def purchase_card(call: CallbackQuery, db: Database):
    purchase = await purchase_record(db, int(call.data.split(':')[2]))
    if not purchase:
        return await call.answer('Доступ не найден.', show_alert=True)
    await call.answer()
    await purchase_details(call, db, purchase)


@router.callback_query(F.data.regexp(r'^adm:fixlinks:[0-9]{1,16}$'))
async def replace_links_start(call: CallbackQuery, db: Database, state: FSMContext):
    pid = int(call.data.split(':')[2])
    purchase = await purchase_record(db, pid)
    if (not purchase or purchase['order_status'] != 'paid' or purchase['refund_requested_at']
        or purchase['delivery_urls'] == '[]' or (purchase['expires_at'] and purchase['expires_at'] <= now())):
        return await call.answer('Эту покупку сейчас нельзя изменить.', show_alert=True)
    await state.set_state(AdminState.purchase_links)
    await state.update_data(pid=pid)
    await call.answer()
    await screen(call, '<b>Замена ссылок</b>\n\nПришлите полный набор новых ссылок Telegram, по одной на строку.',
                 reply_markup=form_nav('◀️ Отменить', f'adm:purchase:{pid}'))


@router.message(AdminState.purchase_links, ~F.text.startswith('/'))
async def replace_links_finish(message: Message, db: Database, shop: Shop, state: FSMContext):
    pid = (await state.get_data())['pid']
    try:
        changed = await shop.replace_purchase_links(pid, message.text or '')
    except ValueError as exc:
        return await message.answer(esc(exc))
    await state.clear()
    if changed:
        await db.audit(message.from_user.id, 'replace_purchase_links', str(pid))
    await screen(message, 'Ссылки заменены. Покупатель получит обновление.' if changed else
                 'Покупка больше недоступна для изменения.',
                 reply_markup=form_nav('◀️ К доступу', f'adm:purchase:{pid}'))


@router.callback_query(F.data.regexp(r'^adm:retry:[0-9]{1,16}$'))
async def retry_purchase(call: CallbackQuery, db: Database, access: AccessManager):
    pid = int(call.data.split(':')[2])
    await call.answer('Проверяю состояние доступа…')
    async with access.lock:
        def enqueue(con):
            timestamp = now()
            order = con.execute("""SELECT o.id FROM orders o JOIN purchases p ON p.order_id=o.id
                WHERE p.id=? AND o.status='paid' AND o.refund_requested_at IS NULL
                  AND (p.expires_at IS NULL OR p.expires_at>?)""",
                (pid, timestamp)).fetchone()
            if not order:
                return False
            grants = con.execute("""UPDATE grants SET state='need_link',processing_at=NULL
                WHERE purchase_id=? AND state='error' AND superseded_at IS NULL""", (pid,)).rowcount
            notice = con.execute("""UPDATE orders SET notice_retry_at=NULL
                WHERE id=? AND notice_sent=0 AND notice_retry_at IS NOT NULL""", (order['id'],)).rowcount
            return bool(grants or notice)
        changed = await db.atomic(enqueue)
    if changed:
        await db.audit(call.from_user.id, 'retry_access', str(pid))
    purchase = await purchase_record(db, pid)
    text = '✅ Выдача поставлена в ближайший цикл.' if changed else 'Для этого доступа повтор сейчас не требуется.'
    await screen(call, text, reply_markup=form_nav('◀️ К доступу', f"adm:purchase:{pid}" if purchase else 'adm:grants'))


@router.callback_query(F.data.regexp(r'^adm:uaccess:[0-9]{1,16}:[0-9]{1,6}$'))
async def user_access_list(call: CallbackQuery, db: Database):
    _, _, raw_uid, raw_page = call.data.split(':')
    uid, page = int(raw_uid), int(raw_page)
    await call.answer()
    items = await db.read("""SELECT p.*,o.status AS order_status,o.provider,o.refund_requested_at
        FROM purchases p JOIN orders o ON o.id=p.order_id WHERE p.user_id=?
        ORDER BY (p.revoked_by_admin=0 AND o.status='paid' AND o.refund_requested_at IS NULL
                  AND (p.expires_at IS NULL OR p.expires_at>?)) DESC,p.id DESC LIMIT 9 OFFSET ?""",
        (uid, now(), page*8), many=True)
    rows, lines = [], [f'<b>🔑 Доступы пользователя {uid}</b> · стр. {page+1}']
    for item in items[:8]:
        active = (not item['revoked_by_admin'] and item['order_status']=='paid' and not item['refund_requested_at']
                  and (not item['expires_at'] or item['expires_at']>now()))
        status = '🟢' if active else '⛔' if item['revoked_by_admin'] else '⚪'
        term = short_date(item['expires_at']) if item['expires_at'] else 'навсегда'
        lines.append(f"{status} #{item['id']} {esc(item['title'][:32])} · {term}")
        rows.append((cb(f"{status} #{item['id']} {item['title'][:38]}", f"adm:purchase:{item['id']}"),))
    if not items:
        lines.append('Нет доступов.')
    nav = pager(f'adm:uaccess:{uid}',page,len(items)>8)
    if nav:
        rows.append(tuple(nav))
    rows.extend([(cb('➕ Выдать доступ',f'adm:give:{uid}',style='success'),cb('🔄 Обновить',call.data)),
                 (cb('‹ Пользователь',f'adm:user:{uid}'),)])
    await screen(call,'\n'.join(lines),reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:give:[0-9]{1,16}(?::[0-9]{1,5})?$'))
async def grant_for_user(call: CallbackQuery, state: FSMContext, db: Database):
    parts = call.data.split(':')
    uid, page = int(parts[2]), int(parts[3]) if len(parts)>3 else 0
    if not await db.read('SELECT 1 FROM users WHERE user_id=?', (uid,)):
        return await call.answer('Пользователь не найден.', show_alert=True)
    items = await db.read('SELECT id,title,active,duration_days FROM tariffs ORDER BY active DESC,id LIMIT 9 OFFSET ?', (page*8,), many=True)
    rows = [(cb(f"{'📦' if t['active'] else '⚪'} #{t['id']} {t['title'][:38]}",f"adm:givepick:{uid}:{t['id']}"),)
              for t in items[:8]]
    nav = pager(f'adm:give:{uid}',page,len(items)>8)
    if nav:
        rows.append(tuple(nav))
    rows.append((cb('‹ Пользователь',f'adm:user:{uid}'),))
    await call.answer()
    await screen(call,f'<b>➕ Выдать доступ · {uid}</b>\n\nВыберите товар. Неактивные товары также доступны для ручной выдачи.',
                 reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:givepick:[0-9]{1,16}:[0-9]{1,16}$'))
async def grant_product(call: CallbackQuery, state: FSMContext, db: Database, shop: Shop):
    _,_,raw_uid,raw_tid=call.data.split(':')
    uid,tid=int(raw_uid),int(raw_tid)
    tariff=await shop.get_tariff(tid)
    if not tariff or not await db.read('SELECT 1 FROM users WHERE user_id=?',(uid,)):
        return await call.answer('Товар или пользователь не найден.',show_alert=True)
    try:
        _,urls=tariff_delivery(tariff)
    except (ValueError,ShopError) as exc:
        return await call.answer(str(exc)[:195],show_alert=True)
    await state.set_state(AdminState.grant)
    await state.update_data(uid=uid,tid=tid)
    await call.answer()
    rows=[]
    if not urls:
        rows.append(tuple(cb(f'{d} дн.',f'adm:givedays:{uid}:{tid}:{d}') for d in (1,3,7)))
        rows.append(tuple(cb(f'{d} дн.',f'adm:givedays:{uid}:{tid}:{d}') for d in (14,30,90)))
    rows.extend([(cb('♾ Выдать навсегда',f'adm:givedays:{uid}:{tid}:0',style='success'),),(cb('‹ Выбрать товар',f'adm:give:{uid}'),)])
    note=('Готовая общая ссылка: ограничить её срок технически нельзя.' if urls else
          f'Выберите срок или отправьте число дней от 1 до {MAX_DURATION_DAYS}.')
    await screen(call,f"<b>➕ {esc(tariff['title'])}</b>\nПользователь: <code>{uid}</code>\n\n{note}\nНажатие кнопки выполняет бесплатную выдачу.",
                 reply_markup=kb(*rows))


async def _grant_access(db,shop,bot,uid,tariff_id,days,actor):
    if not (0 < uid < 2**52 and 0 < tariff_id < 2**52 and 0 <= days <= MAX_DURATION_DAYS):
        raise ShopError('Проверьте ID и срок доступа.')
    tariff=await shop.get_tariff(tariff_id)
    if not tariff:
        raise ShopError('Товар не найден.')
    ids, _ = tariff_delivery(tariff)
    if ids:
        await validate_sale_channels(bot,ids)
    if not await db.read('SELECT 1 FROM users WHERE user_id=?',(uid,)):
        await db.register(uid)
    order=await shop.create_order(uid,tariff_id,'admin',duration_days=days)
    await shop.settle(order['id'],'admin')
    await db.audit(actor,'grant_access',f"{order['id']}:{days}")
    return await db.read('SELECT id FROM purchases WHERE order_id=?',(order['id'],))


@router.callback_query(F.data.regexp(r'^adm:givedays:[0-9]{1,16}:[0-9]{1,16}:[0-9]{1,4}$'), AdminState.grant)
async def grant_duration(call: CallbackQuery, state: FSMContext, db: Database, shop: Shop, bot: Bot):
    _,_,uid,tid,days=call.data.split(':'); uid,tid,days=int(uid),int(tid),int(days)
    data=await state.get_data()
    if data.get('uid')!=uid or data.get('tid')!=tid:
        return await call.answer('Откройте выдачу заново.',show_alert=True)
    await call.answer()
    # Consume the selected form before issuing; repeated stale callbacks cannot grant twice.
    await state.clear()
    try:
        purchase=await _grant_access(db,shop,bot,uid,tid,days,call.from_user.id)
    except (ValueError,ShopError) as exc:
        return await screen(call,f'Ошибка: {esc(exc)}',reply_markup=form_nav('‹ Повторить',f'adm:give:{uid}'))
    except Exception:
        log.exception('Manual grant failed')
        return await screen(call,'Не удалось подтвердить выдачу. Проверьте список доступов перед повтором.',
                            reply_markup=form_nav('‹ Доступы',f'adm:uaccess:{uid}:0'))
    await screen(call,'✅ Доступ выдан. Бот готовит доставку.',
                 reply_markup=kb((cb('🔑 К доступу',f"adm:purchase:{purchase['id']}"),),
                                 (cb('‹ Все доступы',f'adm:uaccess:{uid}:0'),)))


@router.callback_query(F.data.startswith('adm:givedays:'))
async def stale_grant_duration(call: CallbackQuery):
    await call.answer('Откройте выдачу заново.', show_alert=True)


@router.callback_query(F.data.regexp(r'^adm:extend:[0-9]{1,16}$'))
async def extend_purchase(call: CallbackQuery, state: FSMContext, db: Database):
    pid = int(call.data.split(':')[2])
    purchase = await purchase_record(db, pid)
    if not purchase or not purchase['expires_at'] or purchase['order_status'] == 'refunded' or purchase['refund_requested_at']:
        return await call.answer('Этот доступ нельзя продлить.', show_alert=True)
    await state.set_state(AdminState.extension)
    await state.update_data(pid=pid)
    await call.answer()
    await screen(call, f'<b>↗️ Продлить доступ #{pid}</b>\n\n'
                 'Введите количество дней. Для действующего доступа срок добавится к текущей дате окончания.',
                 reply_markup=form_nav('◀️ Отменить', f'adm:purchase:{pid}'))


@router.callback_query(F.data.regexp(r'^adm:revoke:[0-9]{1,16}$'))
async def revoke_purchase_prompt(call: CallbackQuery, db: Database):
    pid = int(call.data.split(':')[2])
    purchase = await purchase_record(db, pid)
    if not purchase:
        return await call.answer('Доступ не найден.', show_alert=True)
    await call.answer()
    await revoke_prompt(call, purchase)


async def revoke_prompt(target: Message | CallbackQuery, purchase: dict):
    pid = purchase['id']
    await screen(target, f"<b>⛔ Отозвать доступ #{pid}?</b>\n\n"
                 f"{esc(purchase['title'][:100])} · <code>{purchase['user_id']}</code>\n"
                 + ('Готовая ссылка исчезнет из кабинета. Уже выданная ссылка может остаться рабочей.'
                    if purchase['delivery_urls'] != '[]' else
                    'Бот исключит покупателя из каналов, к которым у него больше нет действующего доступа.'),
                 reply_markup=kb((cb('⚠️ Подтвердить отзыв', f'adm:revokeok:{pid}', style='danger'),),
                                 (cb('◀️ Отмена', f'adm:purchase:{pid}'),)))


@router.callback_query(F.data.regexp(r'^adm:revokeok:[0-9]{1,16}$'))
async def revoke_purchase(call: CallbackQuery, db: Database, access: AccessManager):
    pid = int(call.data.split(':')[2])
    await call.answer()
    async with access.shop.delivery_lock, access.lock:
        timestamp = now()
        changed = await db.execute("""UPDATE purchases SET expires_at=?, revoked_by_admin=1 WHERE id=?
            AND (expires_at IS NULL OR expires_at>?)""", (timestamp, pid, timestamp))
    if changed:
        await db.audit(call.from_user.id, 'revoke', str(pid))
    await screen(call, '✅ Доступ закрыт. Бот обработает выход из каналов.' if changed else
                 'Этот доступ уже завершён.',
                 reply_markup=form_nav('◀️ К доступу', f'adm:purchase:{pid}'))


@router.callback_query(F.data.startswith('adm:grant:'))
async def grant_start(call: CallbackQuery, state: FSMContext):
    what = call.data.split(':', 2)[2]
    if what == 'new':
        await state.set_state(AdminState.grant)
        text = ('<b>➕ Выдача доступа</b>\n\n'
                'Введите: <code>ID_ПОЛЬЗОВАТЕЛЯ ID_ТОВАРА ДНЕЙ</code>\n'
                'Например: <code>123456789 1 0</code> (<code>0</code> = навсегда).')
    elif what == 'extend':
        await state.set_state(AdminState.extension)
        text = ('<b>⏳ Продление доступа</b>\n\n'
                'Введите: <code>ID_ДОСТУПА ДНЕЙ</code>\n'
                'Продление считается от текущей даты окончания или от сегодняшнего дня.')
    elif what == 'revoke':
        await state.set_state(AdminState.revoke)
        text = ('<b>⛔ Отзыв доступа</b>\n\n'
                'Введите: <code>ID_ДОСТУПА</code>\n'
                'Доступ будет закрыт сразу после подтверждения.')
    else:
        return await call.answer('Неизвестная команда')
    await call.answer()
    await screen(call, text, reply_markup=form_nav('◀️ Отменить', 'adm:grants'))


@router.message(AdminState.grant, ~F.text.startswith('/'))
async def manual_grant(message: Message, state: FSMContext, db: Database,
                        shop: Shop, bot: Bot):
    try:
        data = await state.get_data()
        fields = (message.text or '').split()
        if data.get('tid'):
            fields.insert(0,str(data['tid']))
        if data.get('uid'):
            fields.insert(0,str(data['uid']))
        uid, tariff_id, days = map(int, fields)
        purchase = await _grant_access(db,shop,bot,uid,tariff_id,days,message.from_user.id)
        await state.clear()
        term = 'навсегда' if days == 0 else f'на {duration(days)}'
        await message.answer(f"✅ Доступ оформлен ({term}). Бот готовит приглашения.",
                             reply_markup=form_nav('🔑 Открыть доступ', f"adm:purchase:{purchase['id']}"))
    except (ValueError, ShopError) as exc:
        await message.answer(f'Ошибка: {esc(exc)}\nПовторите ввод или /admin.')
    except Exception:
        log.exception('Manual grant failed')
        await message.answer('Ошибка при выдаче. Проверьте логи.')


@router.message(AdminState.extension, ~F.text.startswith('/'))
async def extend(message: Message, state: FSMContext, db: Database, access: AccessManager):
    try:
        data = await state.get_data()
        fields = (message.text or '').split()
        if data.get('pid'):
            fields.insert(0, str(data['pid']))
        purchase_id, days = map(int, fields)
        if not (0 < purchase_id < 2 ** 52 and 1 <= days <= MAX_DURATION_DAYS):
            raise ValueError('Проверьте номер доступа и срок от 1 до 3650 дней.')
        def txn(con):
            row = con.execute("""SELECT p.*,o.status,o.refund_requested_at,o.delivery_urls FROM purchases p JOIN orders o ON o.id=p.order_id
                WHERE p.id=?""", (purchase_id,)).fetchone()
            if not row:
                raise ShopError('Покупка отсутствует.')
            if row['status'] == 'refunded' or row['refund_requested_at']:
                raise ShopError('Покупку в процессе возврата или после него нельзя продлить.')
            if not row['expires_at']:
                raise ShopError('Доступ бессрочный — его не нужно продлевать.')
            retired_grants = con.execute(
                """SELECT COUNT(*) FROM grants g
                    WHERE g.purchase_id=? AND g.superseded_at IS NULL
                      AND EXISTS (
                          SELECT 1 FROM tariff_channel_links t
                          WHERE t.tariff_id=? AND t.chat_id=g.chat_id AND t.retired_at IS NOT NULL
                      )""",
                (purchase_id, row['tariff_id']),
            ).fetchone()[0]
            active_channel_grants = con.execute(
                """SELECT COUNT(*) FROM grants g
                    WHERE g.purchase_id=? AND g.superseded_at IS NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM tariff_channel_links t
                          WHERE t.tariff_id=? AND t.chat_id=g.chat_id AND t.retired_at IS NOT NULL
                      )""",
                (purchase_id, row['tariff_id']),
            ).fetchone()[0]
            if retired_grants and not active_channel_grants and row['delivery_urls'] == '[]':
                raise ShopError('Старый канал этого товара уже заменён — продление не выполнено. Выдайте покупателю новый доступ к актуальному каналу.')
            current_dt = datetime.now(timezone.utc)
            was_closed = bool(row['revoked_by_admin']) or parse_date(row['expires_at']) <= current_dt
            base = max(parse_date(row['expires_at']), current_dt)
            end = (base + timedelta(days=days)).isoformat(timespec='seconds')
            con.execute(
                'UPDATE purchases SET expires_at=?, revoked_by_admin=0, expiry_notice_sent=0, pre_expiry_upsell_sent=0 WHERE id=?',
                (end, purchase_id),
            )
            con.execute('DELETE FROM purchase_expiry_messages WHERE purchase_id=?', (purchase_id,))
            con.execute(
                """UPDATE grants
                      SET revoke_retry_at=NULL,
                          last_error=''
                    WHERE purchase_id=? AND revoke_retry_at IS NOT NULL""",
                (purchase_id,),
            )
            reset_grants = con.execute(
                """UPDATE grants
                      SET state='need_link', last_error='', processing_at=NULL
                    WHERE purchase_id=? AND superseded_at IS NULL AND state IN ('expired', 'error')
                      AND NOT EXISTS (
                          SELECT 1 FROM tariff_channel_links t
                          WHERE t.tariff_id=? AND t.chat_id=grants.chat_id AND t.retired_at IS NOT NULL
                      )""",
                (purchase_id, row['tariff_id']),
            ).rowcount
            reopened = bool(reset_grants) or (was_closed and (bool(active_channel_grants) or row['delivery_urls'] != '[]'))
            if reopened:
                con.execute(
                    'UPDATE orders SET notice_sent=0, notice_retry_at=NULL WHERE id=?',
                    (row['order_id'],),
                )
            return end, reopened, int(retired_grants)
        async with access.lock:
            end, reopened, retired_grants = await db.atomic(txn)
        await db.audit(message.from_user.id, 'extend', f'{purchase_id}:{days}')
        await state.clear()
        note = ' Бот перевыпустит ссылки и уведомит покупателя.' if reopened else ''
        if retired_grants:
            note += ' ⚠️ Старый канал товара уже заменён — ссылка на него не переотправлена, выдайте доступ к новому каналу.'
        await message.answer(f'✅ Продлено до {short_date(end)}.{note}',
                             reply_markup=form_nav('🔑 Открыть доступ', f'adm:purchase:{purchase_id}'))
    except (ShopError, ValueError, TypeError) as exc:
        await message.answer(f'Ошибка: {esc(exc)}\nПовторите ввод или /admin.')


@router.message(AdminState.revoke, ~F.text.startswith('/'))
async def revoke(message: Message, state: FSMContext, db: Database):
    value = (message.text or '').strip()
    if not re.fullmatch(r'[0-9]{1,16}', value):
        return await message.answer('Введите номер доступа.')
    purchase = await purchase_record(db, int(value))
    if not purchase:
        return await message.answer('Доступ не найден.')
    await state.clear()
    await revoke_prompt(message, purchase)


_VIP_ORDER_SQL = (
    "(CASE COALESCE((SELECT t.tier FROM tariffs t WHERE t.id=o.tariff_id), '') "
    "WHEN 'ultra' THEN 1 WHEN 'diamond' THEN 1 WHEN 'regular' THEN 0 "
    "ELSE (UPPER(o.title) LIKE '%ULTRA%' OR UPPER(o.title) LIKE '%DIAMOND%') END = 1)"
)

BROADCAST_SEGMENTS = {
    'cold': (
        '❄️ Некупившие (0 покупок)',
        "NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id AND o.status='paid' "
        "AND o.provider!='admin' AND o.refund_requested_at IS NULL)",
    ),
    'buyers': (
        '💳 Купившие (все с оплатой)',
        "EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id AND o.status='paid' "
        "AND o.provider!='admin' AND o.refund_requested_at IS NULL)",
    ),
    'all': ('🌍 Все пользователи', '1=1'),
    'entry': (
        '🎯 Обычные покупатели (без ULTRA/DIAMOND)',
        "EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id AND o.status='paid' "
        "AND o.provider!='admin' AND o.refund_requested_at IS NULL) "
        "AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id AND o.status='paid' "
        f"AND o.provider!='admin' AND o.refund_requested_at IS NULL AND {_VIP_ORDER_SQL})",
    ),
    'whales': (
        '🐋 VIP и Киты (ULTRA / DIAMOND / LTV ≥ 1000 ₽)',
        "(EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id AND o.status='paid' "
        "AND o.provider!='admin' AND o.refund_requested_at IS NULL "
        f"AND {_VIP_ORDER_SQL}) "
        "OR COALESCE((SELECT SUM(o.amount_rub) FROM orders o WHERE o.user_id=u.user_id "
        "AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL), 0) >= 1000)",
    ),
}

_ACTIVE_BROADCASTS: dict[int, tuple[asyncio.Task, asyncio.Event]] = {}
_BROADCAST_START_LOCK = asyncio.Lock()
_BROADCAST_ALBUMS: dict[tuple[int, str], dict] = {}
_BROADCAST_ALBUM_IDLE_SEC = 0.65


def one_broadcast_at_a_time(handler):
    @wraps(handler)
    async def start(call, *args, **kwargs):
        if _BROADCAST_START_LOCK.locked() or any(not task.done() for task, _ in _ACTIVE_BROADCASTS.values()):
            return await call.answer('В данный момент уже выполняется другая рассылка. Дождитесь её окончания.', show_alert=True)
        async with _BROADCAST_START_LOCK:
            return await handler(call, *args, **kwargs)
    return start


class IncompleteBroadcastAlbum(Exception):
    pass


def _clear_broadcast_albums(user_id: int) -> None:
    """Drop any buffered album preview tasks owned by user_id."""
    for key in [k for k in _BROADCAST_ALBUMS if k[0] == user_id]:
        entry = _BROADCAST_ALBUMS.pop(key, None)
        task = entry.get('task') if entry else None
        if task and not task.done():
            task.cancel()


async def _copy_broadcast_post(bot: Bot, target_chat_id: int, from_chat_id: int, msg_ids: list[int], *,
                               protect_content: bool = True) -> list[int]:
    """Copy a single post or a multi-media album to target_chat_id."""
    if len(msg_ids) == 1:
        copied = await bot.copy_message(target_chat_id, from_chat_id, msg_ids[0], protect_content=protect_content)
        return [copied.message_id]
    copied = await bot.copy_messages(target_chat_id, from_chat_id, msg_ids, protect_content=protect_content)
    if len(copied) != len(msg_ids):
        raise IncompleteBroadcastAlbum
    return [item.message_id for item in copied]


async def _run_broadcast(bot: Bot, db: Database, admin_id: int, from_chat_id: int, msg_ids: int | list[int] | tuple[int, ...],
                         seg: str, users: list[dict], progress: Message, stop_event: asyncio.Event,
                         *, job_id: int | None = None):
    post_ids = [msg_ids] if isinstance(msg_ids, int) else [int(mid) for mid in msg_ids]
    counts = dict(sent=0, failed=0, skipped=0, unknown=0)
    if job_id is not None:
        counts.update({r['state']: r['n'] for r in await db.read(
            """SELECT state,COUNT(*) AS n FROM broadcast_recipients
               WHERE job_id=? AND state IN ('sent','failed','skipped','unknown') GROUP BY state""",
            (job_id,), many=True)})
    completed = sum(counts.values())
    total = len(users) + completed

    async def save_status(uid, status):
        if job_id is not None:
            await db.execute('UPDATE broadcast_recipients SET state=? WHERE job_id=? AND user_id=?',
                             (status, job_id, uid))
        if status in counts:
            counts[status] += 1

    try:
        for index, row in enumerate(users, 1 + completed):
            if stop_event.is_set():
                break
            uid = row['user_id']
            await save_status(uid, 'sending')
            try:
                try:
                    await _copy_broadcast_post(bot, uid, from_chat_id, post_ids)
                except TelegramRetryAfter as exc:
                    await save_status(uid, 'pending')
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=exc.retry_after)
                    except TimeoutError:
                        pass
                    else:
                        break
                    await save_status(uid, 'sending')
                    await _copy_broadcast_post(bot, uid, from_chat_id, post_ids)
            except (TimeoutError, ClientError, TelegramNetworkError, TelegramServerError):
                await save_status(uid, 'unknown')
            except Exception as exc:
                if is_permanent_delivery_error(exc):
                    try:
                        await mark_permanent_delivery_block(db, uid, source='broadcast_error')
                    except Exception:
                        pass
                await save_status(uid, 'failed')
            else:
                await save_status(uid, 'sent')
            if index % 25 == 0 and index < total and not stop_event.is_set():
                try:
                    await progress.edit_text(
                        f"⏳ Рассылка выполняется: <b>{index}/{total}</b>\n"
                        f"Доставлено <b>{counts['sent']}</b> · Ошибок <b>{counts['failed']}</b>",
                        reply_markup=kb((cb('🛑 Остановить рассылку', 'adm:bcast:stop', style='danger'),)),
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.07)
        stopped = stop_event.is_set()
        if job_id is not None:
            await db.execute('UPDATE broadcast_jobs SET state=? WHERE id=?',
                             ('stopped' if stopped else 'done', job_id))
        await db.audit(admin_id, 'broadcast_stopped' if stopped else 'broadcast', f"{seg}:{counts['sent']}/{total}")
        title = '🛑 <b>Рассылка остановлена</b>' if stopped else '✅ <b>Рассылка завершена</b>'
        summary = f"{title}\n\nДоставлено <b>{counts['sent']}</b>\nНе доставлено <b>{counts['failed']}</b>"
        if counts['skipped']:
            summary += f"\nПропущено <b>{counts['skipped']}</b>"
        if counts['unknown']:
            summary += f"\nДоставка не подтверждена <b>{counts['unknown']}</b>"
        done_kb = form_nav('📢 Новая рассылка', 'adm:broadcast')
        try:
            await progress.edit_text(summary, reply_markup=done_kb)
        except Exception:
            await safe_send(bot, admin_id, summary, done_kb)
    except Exception:
        log.exception('Background broadcast task failed for admin %s', admin_id)
    finally:
        current = _ACTIVE_BROADCASTS.get(admin_id)
        if current and current[1] is stop_event:
            _ACTIVE_BROADCASTS.pop(admin_id, None)


async def resume_manual_broadcast(bot: Bot, db: Database) -> asyncio.Task | None:
    def recover(con):
        job = con.execute("SELECT * FROM broadcast_jobs WHERE state='running' ORDER BY id LIMIT 1").fetchone()
        if job:
            con.execute("""UPDATE broadcast_recipients SET state='unknown'
                WHERE job_id=? AND state='sending'""", (job['id'],))
        return job

    job = await db.atomic(recover)
    if not job:
        return None
    users = await db.read("""SELECT user_id FROM broadcast_recipients
        WHERE job_id=? AND state='pending' ORDER BY user_id""", (job['id'],), many=True)
    progress = SimpleNamespace(edit_text=partial(bot.edit_message_text, chat_id=job['admin_id'], message_id=job['progress_id']))
    stop = asyncio.Event()
    task = asyncio.create_task(_run_broadcast(bot, db, job['admin_id'], job['source_chat_id'],
        json.loads(job['message_ids']), job['segment'], users, progress, stop, job_id=job['id']))
    _ACTIVE_BROADCASTS[job['admin_id']] = (task, stop)
    return task


async def stop_broadcast_tasks():
    tasks = [task for task, _ in _ACTIVE_BROADCASTS.values() if not task.done()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@router.callback_query(F.data == 'adm:broadcast')
async def broadcast_start(call: CallbackQuery, state: FSMContext, db: Database):
    _clear_broadcast_albums(call.from_user.id)
    await state.clear()
    await call.answer()
    rows = []
    for key, (label, where) in BROADCAST_SEGMENTS.items():
        count = (await db.read(f'SELECT COUNT(*) AS n FROM users u WHERE {where}'))['n']
        rows.append((cb(f'{label} · {count}', f'adm:bcast:seg:{key}', style='primary' if key in ('cold', 'buyers') else None),))
    await screen(
        call,
        '<b>📢 Новая рассылка · выбор аудитории</b>\n\nВыберите сегмент получателей:',
        reply_markup=kb(*rows),
        rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)),
    )


@router.callback_query(F.data.regexp(r'^adm:bcast:seg:(all|cold|buyers|entry|whales)$'))
async def broadcast_choose_segment(call: CallbackQuery, state: FSMContext, db: Database):
    _clear_broadcast_albums(call.from_user.id)
    seg = call.data.split(':')[3]
    label, where = BROADCAST_SEGMENTS[seg]
    count = (await db.read(f'SELECT COUNT(*) AS n FROM users u WHERE {where}'))['n']
    await state.set_state(AdminState.broadcast)
    await state.update_data(broadcast_segment=seg)
    await call.answer()
    await screen(
        call,
        f'<b>📢 Рассылка · {label}</b>\nПолучателей в сегменте: <b>{count}</b>\n\n'
        'Пришлите готовый пост: текст, фото, видео, документ или альбом из нескольких медиафайлов с подписью. Сначала вы увидите предпросмотр.',
        reply_markup=form_nav('◀️ Выбрать другой сегмент', 'adm:broadcast'),
    )


async def _flush_broadcast_album(
    key: tuple[int, str], chat_id: int, seg: str, label: str, where: str,
    state: FSMContext, db: Database, bot: Bot, anchor_message: Message,
) -> None:
    """Wait briefly for all album items to arrive, then render preview & confirmation."""
    entry = _BROADCAST_ALBUMS[key]
    try:
        count = (await db.read(f'SELECT COUNT(*) AS n FROM users u WHERE {where}'))['n']
        if not count:
            if await state.get_state() == AdminState.broadcast.state:
                await state.clear()
                await anchor_message.answer('В выбранном сегменте пока нет пользователей.')
            return
        loop = asyncio.get_running_loop()
        while True:
            remaining = _BROADCAST_ALBUM_IDLE_SEC - (loop.time() - entry['last_seen'])
            if remaining > 0:
                await asyncio.sleep(remaining)
                continue
            if await state.get_state() != AdminState.broadcast.state:
                return
            msg_ids = sorted(entry['msg_ids'])
            try:
                # The private admin preview is the source of the confirmed broadcast.
                preview_ids = await _copy_broadcast_post(bot, chat_id, chat_id, msg_ids, protect_content=False)
            except (TelegramAPIError, IncompleteBroadcastAlbum):
                await anchor_message.answer('Telegram не может скопировать этот альбом или тип медиа.')
                return
            if await state.get_state() != AdminState.broadcast.state:
                return
            if len(msg_ids) != len(entry['msg_ids']):
                continue
            kind = f'альбом ({len(preview_ids)} медиа)' if len(preview_ids) > 1 else 'сообщение'
            confirmation = await anchor_message.answer(
                f'📢 Сегмент: <b>{label}</b> (получателей: <b>{count}</b>). Отправить {kind} выше?',
                reply_markup=kb((cb('✅ Подтвердить и отправить', 'adm:sendbroadcast', style='success'),),
                                (cb('❌ Отмена', 'adm:home'),)),
            )
            if await state.get_state() != AdminState.broadcast.state:
                return
            if len(msg_ids) != len(entry['msg_ids']):
                continue
            await state.update_data(
                broadcast_msg_id=preview_ids[0],
                broadcast_msg_ids=preview_ids,
                broadcast_chat_id=chat_id,
                broadcast_confirmation_id=confirmation.message_id,
                broadcast_segment=seg,
                broadcast_album_id=key[1],
                broadcast_album_sources=msg_ids,
            )
            await state.set_state(AdminState.broadcast_confirm)
            return
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception('Failed to flush broadcast album %s', key)
    finally:
        if _BROADCAST_ALBUMS.get(key) is entry:
            _BROADCAST_ALBUMS.pop(key)


@router.message(AdminState.broadcast_confirm, F.media_group_id)
@router.message(AdminState.broadcast, ~F.text.startswith('/'))
async def broadcast_preview(message: Message, state: FSMContext, db: Database, bot: Bot):
    if message.text and message.text.startswith('/'):
        return await message.answer('Для отмены введите /admin.')
    data = await state.get_data()
    mgid = getattr(message, 'media_group_id', None)
    album_sources = []
    if await state.get_state() == AdminState.broadcast_confirm.state:
        if not mgid or str(mgid) != data.get('broadcast_album_id'):
            return
        album_sources = data['broadcast_album_sources']
        if message.message_id in album_sources:
            return
        await state.update_data(broadcast_confirmation_id=None)
        await state.set_state(AdminState.broadcast)
    seg = data.get('broadcast_segment')
    if seg not in BROADCAST_SEGMENTS:
        await state.clear()
        return await message.answer('Сегмент рассылки не найден. Выберите аудиторию заново.')
    label, where = BROADCAST_SEGMENTS[seg]
    user_id = getattr(getattr(message, 'from_user', None), 'id', message.chat.id)
    if mgid:
        key = (user_id, str(mgid))
        for other in [k for k in _BROADCAST_ALBUMS if k[0] == user_id and k != key]:
            stale = _BROADCAST_ALBUMS.pop(other, None)
            if stale and stale.get('task') and not stale['task'].done():
                stale['task'].cancel()
        entry = _BROADCAST_ALBUMS.get(key)
        now_t = asyncio.get_running_loop().time()
        if entry is None:
            entry = {'msg_ids': list(album_sources), 'last_seen': now_t, 'task': None}
            _BROADCAST_ALBUMS[key] = entry
        if message.message_id not in entry['msg_ids']:
            entry['msg_ids'].append(message.message_id)
        entry['last_seen'] = now_t
        if entry['task'] is None or entry['task'].done():
            entry['task'] = asyncio.create_task(
                _flush_broadcast_album(key, message.chat.id, seg, label, where, state, db, bot, message)
            )
        return
    _clear_broadcast_albums(user_id)
    count = (await db.read(f'SELECT COUNT(*) AS n FROM users u WHERE {where}'))['n']
    if not count:
        await state.clear()
        return await message.answer('В выбранном сегменте пока нет пользователей.')
    try:
        preview = await bot.copy_message(message.chat.id, message.chat.id, message.message_id, protect_content=False)
    except TelegramAPIError:
        return await message.answer('Telegram не может скопировать этот тип сообщения.')
    confirmation = await message.answer(
        f'📢 <b>Предпросмотр рассылки</b>\n\nАудитория · <b>{label}</b>\nПолучателей · <b>{count}</b>\n\n'
        'Проверь сообщение выше перед отправкой.',
        reply_markup=kb((cb('✅ Подтвердить и отправить', 'adm:sendbroadcast', style='success'),),
                        (cb('❌ Отмена', 'adm:home'),)),
    )
    await state.update_data(
        broadcast_msg_id=preview.message_id,
        broadcast_msg_ids=[preview.message_id],
        broadcast_chat_id=message.chat.id,
        broadcast_confirmation_id=confirmation.message_id,
        broadcast_segment=seg,
    )
    await state.set_state(AdminState.broadcast_confirm)


@router.callback_query(F.data == 'adm:bcast:stop')
async def broadcast_stop(call: CallbackQuery, db: Database):
    active = _ACTIVE_BROADCASTS.get(call.from_user.id)
    if not active or active[0].done():
        return await call.answer('Активной рассылки сейчас нет.', show_alert=True)
    active[1].set()
    await db.execute("UPDATE broadcast_jobs SET state='stopped' WHERE admin_id=? AND state='running'",
                     (call.from_user.id,))
    await call.answer('Останавливаем рассылку после текущего сообщения…')


@router.callback_query(F.data == 'adm:sendbroadcast', AdminState.broadcast_confirm)
@one_broadcast_at_a_time
async def broadcast_send(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot):
    data = await state.get_data()
    if call.message.message_id != data.get('broadcast_confirmation_id'):
        return await call.answer('Откройте последнее подтверждение.', show_alert=True)
    seg = data.get('broadcast_segment')
    if seg not in BROADCAST_SEGMENTS:
        await state.clear()
        return await call.answer('Сегмент рассылки не найден. Выберите аудиторию заново.', show_alert=True)
    _, where = BROADCAST_SEGMENTS[seg]
    users = await db.read(f'SELECT u.user_id FROM users u WHERE {where} ORDER BY u.user_id', many=True)
    if not users:
        await state.clear()
        return await call.answer('В выбранном сегменте больше нет получателей.', show_alert=True)
    progress = await call.message.answer(
        f'⏳ Рассылка выполняется (получателей: <b>{len(users)}</b>)…',
        reply_markup=kb((cb('🛑 Остановить рассылку', 'adm:bcast:stop', style='danger'),)),
    )
    stop_event = asyncio.Event()
    msg_ids = data.get('broadcast_msg_ids') or [data['broadcast_msg_id']]

    def enqueue(con):
        if con.execute("SELECT 1 FROM broadcast_jobs WHERE state='running'").fetchone():
            return None
        job_id = con.execute("""INSERT INTO broadcast_jobs(admin_id,source_chat_id,message_ids,progress_id,segment)
            VALUES(?,?,?,?,?)""", (call.from_user.id, data['broadcast_chat_id'], json.dumps(msg_ids),
                                    progress.message_id, seg)).lastrowid
        con.executemany('INSERT INTO broadcast_recipients(job_id,user_id) VALUES(?,?)',
                        ((job_id, row['user_id']) for row in users))
        return job_id

    job_id = await db.atomic(enqueue)
    if job_id is None:
        await progress.edit_text('Уже есть незавершённая рассылка.')
        return await call.answer('Дождитесь окончания текущей рассылки.', show_alert=True)
    await state.clear()
    task = asyncio.create_task(_run_broadcast(
        bot, db, call.from_user.id, data['broadcast_chat_id'], msg_ids,
        seg, users, progress, stop_event, job_id=job_id,
    ))
    _ACTIVE_BROADCASTS[call.from_user.id] = (task, stop_event)
    await call.answer('Рассылка запущена в фоне.')


# --- Automated & Manual Promo / Review Push Campaigns ---

_PROMO_DELAY_PRESETS = (15, 30, 60, 120, 180, 240, 360, 1440)
_REVIEW_DELAY_PRESETS = (15, 30, 60, 120, 360, 1440)
_REVIEW_INTERVAL_PRESETS = (0, 6, 12, 24, 48, 72)
_REVIEW_MAX_PRESETS = (1, 2, 3, 5, 10, 0)


def _fmt_delay_minutes(minutes: int) -> str:
    if minutes >= 60 and minutes % 60 == 0:
        return f'{minutes // 60} ч.'
    return f'{minutes} мин.'


def _short_preview(text: str, limit: int = 160) -> str:
    flat = ' '.join((text or '').split())
    return flat if len(flat) <= limit else flat[:limit - 1] + '…'


async def _render_promo_push_screen(target: Message | CallbackQuery, db: Database):
    cfg = await push_settings(db)
    enabled = cfg.get('promo_push_enabled') == '1'
    mode = cfg.get('promo_push_mode') or 'shared'
    code = (cfg.get('promo_push_code') or '').strip().upper()
    prefix = (cfg.get('promo_push_prefix') or 'VIP').strip().upper()
    disc_rub, disc_pct = parse_push_discount(cfg.get('promo_push_discount'))
    disc_label = promo_discount_label({'discount': disc_rub, 'discount_percent': disc_pct})
    ttl_hours = int_setting(cfg, 'promo_push_ttl_hours', 0, minimum=0)
    delay_min = int_setting(cfg, 'promo_push_delay_min', int(DEFAULT_SETTINGS['promo_push_delay_min']), minimum=1)
    premium_delay = int_setting(cfg, 'promo_push_premium_delay_hours', 24, minimum=1)
    premium_rub, premium_pct = parse_push_discount(cfg.get('promo_push_premium_discount'))
    premium_label = promo_discount_label({'discount': premium_rub, 'discount_percent': premium_pct})
    cold_enabled = cfg.get('cold_nudge_enabled') != '0'
    winback_enabled = cfg.get('winback_push_enabled') != '0'
    winback_label = ('Выкл.' if not winback_enabled else
                     'Вкл.' if enabled and mode == 'personal' else 'Ожидает персональный авто-пуш')

    warning = ''
    promo_row = None
    if mode == 'shared':
        promo_row = await db.read('SELECT * FROM promos WHERE code=? AND is_personal=0', (code,)) if code else None
        if not promo_row:
            code_line = f'Код: <b>{esc(code) or "не выбран"}</b> · ❌ не найден'
            warning = '\n⚠️ <b>Выберите или создайте активный промокод, иначе пуши не уйдут.</b>'
        elif not promo_has_discount(promo_row):
            code_line = f"Код: <code>{esc(promo_row['code'])}</code> · скидка <b>0 ₽</b>"
            warning = '\n⚠️ <b>Выбранный промокод не даёт скидку. Выберите другой код.</b>'
        else:
            expired = bool(promo_row['expires_at'] and promo_row['expires_at'] <= now())
            available = promo_row['enabled'] and promo_row['used'] < promo_row['max_uses'] and not expired
            p_status = '🟢 Активен' if available else '⚪ Недоступен'
            code_line = (
                f"Код: <code>{esc(promo_row['code'])}</code> · скидка <b>{promo_discount_label(promo_row)}</b> "
                f"({p_status}, {promo_row['used']}/{promo_row['max_uses']})"
            )
            if not available:
                warning = ('\n⚠️ <b>Срок действия выбранного промокода закончился.</b>' if expired else
                           '\n⚠️ <b>Выбранный промокод сейчас выключен или исчерпан.</b>')
        mode_block = f"Режим: <b>🏷 Общий код из админки</b>\n{code_line}"
    else:
        ttl_label = f'{ttl_hours} ч.' if ttl_hours > 0 else 'бессрочно'
        mode_block = (
            f"Режим: <b>🔐 Персональный код (генерируется под юзера)</b>\n"
            f"Префикс: <code>{esc(prefix)}_XXXXXX</code> · Скидка: <b>{disc_label}</b> · Срок: <b>{ttl_label}</b>"
        )

    media_row = await db.setting('promo_push_text')
    has_media = bool(media_row and (media_row.get('media_id') or '').strip())
    media_label = f"🟢 Есть ({media_row.get('media_type', 'photo')})" if has_media else "⚪ Нет"

    text = (
        "<b>🎁 Автопуши</b>\n\n"
        "Бот сам отправляет напоминания по действиям пользователя. Здесь настраиваются первое напоминание и цепочка со скидкой.\n\n"
        f"Пуш с промокодом · <b>{'🟢 Включён' if enabled else '⚪ Выключен'}</b>\n"
        f"{mode_block}\n"
        f"Баннер: <b>{media_label}</b>\n"
        f"Промокод после первого /start · <b>{_fmt_delay_minutes(delay_min)}</b> · Premium <b>{premium_delay} ч.</b>\n"
        f"Первое напоминание без выбора · <b>{'Вкл.' if cold_enabled else 'Выкл.'}</b>\n"
        f"Вторая волна со скидкой · <b>{winback_label}</b>"
        f"{warning}\n\n"
        f"<i>Текст:</i> <code>{esc(_short_preview(cfg.get('promo_push_text', '')))}</code>"
    )
    rows: list[tuple] = [
        (cb('⏸ Выключить авто-пуш' if enabled else '🟢 Включить авто-пуш',
            'adm:ppush:toggle', style='danger' if enabled else 'success'),),
        (cb(f"Режим: {'🏷 Общий код' if mode == 'shared' else '🔐 Персональный'}", 'adm:ppush:mode'),),
    ]
    if mode == 'shared':
        rows.append((cb('🎫 Выбрать промокод', 'adm:ppush:pick:0'), cb('➕ Новый промокод', 'adm:promo:new')))
        if promo_row and not promo_row['enabled'] and promo_has_discount(promo_row):
            rows.append((cb(f"🟢 Включить код {promo_row['code']}", f"adm:ppush:enablecode:{promo_row['code']}", style='success'),))
    else:
        rows.append((cb(f'🏷 Префикс: {prefix}', 'adm:ppush:edit:prefix'), cb(f'💰 Скидка: {disc_label}', 'adm:ppush:edit:discount')))
        rows.append((cb(f"⏳ Срок: {ttl_hours} ч." if ttl_hours else '⏳ Срок: бессрочно', 'adm:ppush:edit:ttl'),))
        rows.append((cb(f'⭐ Скидка Premium: {premium_label}', 'adm:ppush:edit:premium_discount'),
                     cb('✏️ Текст Premium', 'adm:ppush:edit:premium_text')))
    rows.extend((
        (cb(f'⏱ Premium: {premium_delay} ч.', 'adm:ppush:edit:premium_delay'),),
        (cb(f"Первое напоминание: {'вкл.' if cold_enabled else 'выкл.'}", 'adm:ppush:stage:cold'),
         cb(f"Возврат: {'вкл.' if winback_enabled else 'выкл.'}", 'adm:ppush:stage:winback')),
        (cb(f'⏱ Таймер: {_fmt_delay_minutes(delay_min)}', 'adm:ppush:delaymenu'), cb('✏️ Текст пуша', 'adm:ppush:edit:text')),
        (cb(f"🖼 Баннер ({'есть' if has_media else 'нет'})", 'adm:ppush:media'), cb('💜 Шаблон Luxury Hub', 'adm:ppush:tpl:luxury')),
        (cb('🔄 Шаблон 2026', 'adm:ppush:tpl:2026'), cb('🧪 Тест себе', 'adm:ppush:test')),
    ))
    if mode == 'personal':
        rows.append((cb('🧪 Тест Premium себе', 'adm:ppush:test:premium'),))
    rows.append((cb('🚀 Разослать сейчас', 'adm:ppush:blast'),))
    rows.append((cb('ℹ️ Как это работает', 'adm:pushguide:promo'),
                 cb('📊 Отчёт по дожимам', 'adm:campaigns:30')))
    await screen(target, text, reply_markup=kb(*rows),
                 rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)))


async def _micro_tariff(db: Database):
    return await db.read("""SELECT * FROM tariffs WHERE micro_offer=1 AND id=(
        SELECT value FROM settings WHERE key='micro_offer_tariff_id')""")


async def _render_micro_admin(target: Message | CallbackQuery, db: Database):
    cfg = await micro_settings(db)
    tariff = await _micro_tariff(db)
    back = (cb('‹ В админку', 'adm:home'),)
    if not tariff:
        return await screen(target, '<b>⭐ Скрытый микрооффер</b>\n\nСоздайте товар и настройте выдачу доступа.',
                            reply_markup=kb((cb('Создать скрытый товар', 'adm:micro:create', style='primary'),), back))
    tid = tariff['id']
    enabled = cfg['enabled'] == '1'
    totals = await db.read("""SELECT COUNT(sent_at) AS sent, COUNT(clicked_at) AS clicked,
        (SELECT COUNT(*) FROM orders WHERE order_kind='micro_offer' AND status='paid'
         AND refund_requested_at IS NULL AND provider!='admin') AS paid
        FROM campaign_touches WHERE campaign='micro_offer'""")
    text = (f"<b>⭐ Скрытый микрооффер · {'включён' if enabled else 'выключен'}</b>\n\n"
            f"{esc(tariff['title'])} · <b>{fmt_rub(tariff['stars'])} ⭐ / {fmt_rub(tariff['rub'])} ₽</b>\n"
            f"Доступ · {duration(tariff['duration_days'])}\n"
            f"Отправлено: {totals['sent']} · Открыли: {totals['clicked']} · Оплатили: {totals['paid']}\n\n"
            'Получатели — пользователи без покупок после Winback. Рубли доступны при включённом CryptoBot.')
    rows = [
        (cb('Выключить' if enabled else 'Включить', 'adm:micro:toggle', style='danger' if enabled else 'success'),),
        (cb('⭐ Цена в Stars', f'adm:tf:{tid}:stars'), cb('₽ Цена в рублях', f'adm:tf:{tid}:rub')),
        (cb('Товар и выдача доступа', f'adm:t:{tid}'),),
        *((cb(f'{label} · {cfg[key]} {unit}', f'adm:micro:edit:{key}'),)
          for key, (label, unit, _, _) in MICRO_FIELDS.items()),
        (cb('✏️ Текст пуша', 'adm:micro:edit:text'), cb('👁 Предпросмотр пуша', 'adm:micro:preview')),
        back,
    ]
    await screen(target, text, reply_markup=kb(*rows))


@router.callback_query(F.data == 'adm:micro')
async def micro_admin(call: CallbackQuery, db: Database):
    await call.answer()
    await _render_micro_admin(call, db)


@router.callback_query(F.data == 'adm:micro:create')
async def micro_admin_create(call: CallbackQuery, db: Database):
    def create(con):
        row = con.execute("SELECT value FROM settings WHERE key='micro_offer_tariff_id'").fetchone()
        if row and row['value'] and con.execute('SELECT 1 FROM tariffs WHERE id=?', (row['value'],)).fetchone():
            return None
        tid = con.execute("""INSERT INTO tariffs(title,description,rub,stars,duration_days,active,tier,micro_offer)
            VALUES(?,?,149,120,7,0,'regular',1)""",
                          ('Подборка недели', 'Доступ к закрытой подборке на неделю.')).lastrowid
        con.execute("""INSERT INTO settings(key,value) VALUES('micro_offer_tariff_id',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(tid),))
        return tid

    tid = await db.atomic(create)
    if tid:
        await record_tariff_version(db, tid, changed_by=call.from_user.id, reason='initial')
        await db.audit(call.from_user.id, 'micro_offer_create', str(tid))
    await call.answer()
    await _render_micro_admin(call, db)


@router.callback_query(F.data == 'adm:micro:toggle')
async def micro_admin_toggle(call: CallbackQuery, db: Database, bot: Bot):
    cfg = await micro_settings(db)
    enabled = cfg['enabled'] == '1'
    if not enabled:
        tariff = await _micro_tariff(db)
        if not tariff:
            return await call.answer('Сначала создайте скрытый товар.', show_alert=True)
        try:
            channels, _ = tariff_delivery(tariff)
            if channels:
                await validate_sale_channels(bot, channels, force=True)
        except ValueError as exc:
            return await call.answer(f'Настройте выдачу. {exc}'[:195], show_alert=True)
    value = '0' if enabled else '1'
    await db.set_setting('micro_offer_enabled', value)
    await db.audit(call.from_user.id, 'micro_offer_enabled', value)
    if value == '1':
        from .micro_offers import _title_duration_warning
        warn = _title_duration_warning(tariff)
        if warn:
            await call.answer(f'Включено, но проверьте: {warn}'[:195], show_alert=True)
        else:
            await call.answer()
    else:
        await call.answer()
    await _render_micro_admin(call, db)


@router.callback_query(F.data == 'adm:micro:preview')
async def micro_admin_preview(call: CallbackQuery, db: Database, payments: Payments | None = None):
    tariff = await _micro_tariff(db)
    if not tariff:
        return await call.answer('Сначала создайте скрытый товар.', show_alert=True)
    text = micro_offer_text(await micro_settings(db), tariff, name=call.from_user.full_name,
                            project=await db.project_name(), crypto=bool(payments and payments.crypto_enabled))
    await call.answer()
    markup = form_nav('‹ К микроофферу', 'adm:micro')
    if has_product_photo(tariff) and await safe_send_media(
            call.bot, call.from_user.id, tariff['media_id'], tariff['media_type'], text, markup):
        return
    await send_text(call.message.answer, text, markup)


@router.callback_query(F.data.regexp(r'^adm:micro:edit:(?:text|delay_days|window_days|ttl_hours)$'))
async def micro_admin_edit(call: CallbackQuery, state: FSMContext):
    field = call.data.rsplit(':', 1)[1]
    await state.set_state(AdminState.micro_offer_field)
    await state.update_data(micro_offer_field=field)
    if field == 'text':
        prompt = ('Пришлите текст пуша. Можно использовать HTML и переменные '
                  '<code>{title}</code>, <code>{price}</code>, <code>{stars}</code>, <code>{description}</code>, '
                  '<code>{hours}</code>, <code>{name}</code>, <code>{project_name}</code>.\n\n'
                  'Отправьте «-», чтобы вернуть исходный текст.')
    else:
        label, unit, minimum, maximum = MICRO_FIELDS[field]
        prompt = f'{label} · {unit}\n\nПришлите число от {minimum} до {maximum}.'
    await call.answer()
    await screen(call, prompt, reply_markup=form_nav('‹ Отмена', 'adm:micro'))


@router.message(AdminState.micro_offer_field, ~F.text.startswith('/'))
async def micro_admin_save(message: Message, state: FSMContext, db: Database):
    if not message.text:
        return await message.answer('Пришлите значение текстом.', reply_markup=form_nav('‹ Отмена', 'adm:micro'))
    field = (await state.get_data())['micro_offer_field']
    try:
        if field == 'text':
            value = _extract_section_html(message).strip()
            if value == '-':
                value = DEFAULT_SETTINGS['micro_offer_text']
            if _utf16_len(value) > 2500:
                raise ValueError('Текст должен помещаться в 2500 символов.')
            validate_section_html(value)
        else:
            _, _, minimum, maximum = MICRO_FIELDS[field]
            raw = message.text.strip()
            if not re.fullmatch(r'[0-9]{1,3}', raw) or not minimum <= int(raw) <= maximum:
                raise ValueError(f'Введите целое число от {minimum} до {maximum}.')
            value = str(int(raw))
    except ValueError as exc:
        return await message.answer(esc(exc), reply_markup=form_nav('‹ Отмена', 'adm:micro'))
    await db.set_setting(f'micro_offer_{field}', value)
    await db.audit(message.from_user.id, 'micro_offer_edit', field)
    await state.clear()
    await _render_micro_admin(message, db)


@router.callback_query(F.data == 'adm:ppush')
async def promo_push_home(call: CallbackQuery, db: Database):
    await call.answer()
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data.regexp(r'^adm:pushguide:(promo|reviews)$'))
async def push_guide(call: CallbackQuery):
    await call.answer()
    if call.data.endswith(':reviews'):
        back = 'adm:rpush'
        text = (
            '<b>⭐ Как работают пуши с отзывами</b>\n\n'
            '1. Загрузите скриншоты и включите показ отзывов. В автопуш попадают активные скриншоты.\n'
            '2. Выберите аудиторию и задержку. Для нового пользователя отсчёт идёт от входа в бота, '
            'для покупателя — от последней оплаты.\n'
            '3. Задайте интервал и максимум отзывов на одного человека. Интервал 0 включает только первую отправку. '
            'Один и тот же скриншот повторно одному человеку не отправляется.\n\n'
            'Общий текст задаёт подпись по умолчанию. Подпись отдельного отзыва можно задать в его карточке. '
            '«Тест себе» показывает сообщение в вашем чате.'
        )
    else:
        back = 'adm:ppush'
        text = (
            '<b>🎁 Как работают автопуши</b>\n\n'
            '<b>Без выбора.</b> Через 20 минут от первого /start, если человек ещё не открыл карточку и не начал оформлять заказ. '
            'Включается своим переключателем.\n'
            '<b>После просмотра.</b> Примерно через 12 минут, если человек открыл товар и не начал оплату.\n'
            '<b>Корзина.</b> Напоминание примерно через 15 минут после начала оплаты Stars или выставления внешнего счёта, '
            'если оплата ещё не подтверждена.\n'
            '<b>Промокод.</b> После заданной задержки от первого /start. Для Premium действует свой таймер. '
            'Общий код выбирается из списка, персональный создаётся отдельно для получателя.\n'
            '<b>Срок скидки.</b> Бот может напомнить в последний час действия персонального кода.\n'
            '<b>Вторая волна.</b> Не раньше чем через 28 часов после первого промопуша, если человек ещё не купил '
            'и выданная скидка больше не действует. Нужен включённый персональный авто-пуш.\n'
            '<b>После покупки.</b> При включённой доплате бот предлагает «Всё сразу» подходящим покупателям после выдачи или входа в канал.\n\n'
            'Между автоматическими рекламными сообщениями действует общий интервал в 2 часа. '
            '«Тест себе» показывает, как выглядит пуш. Результаты есть в отчёте по дожимам.'
        )
    await screen(call, text, reply_markup=form_nav('‹ К настройкам пушей', back))


@router.callback_query(F.data == 'adm:ppush:toggle')
async def promo_push_toggle(call: CallbackQuery, db: Database):
    cfg = await push_settings(db)
    new_val = '0' if cfg.get('promo_push_enabled') == '1' else '1'
    if new_val == '1' and (cfg.get('promo_push_mode') or 'shared') == 'shared':
        if not await resolve_shared_promo(db, cfg.get('promo_push_code', '')):
            await call.answer('Сначала выберите или включите активный промокод!', show_alert=True)
            return await _render_promo_push_screen(call, db)
    await db.set_setting('promo_push_enabled', new_val)
    await db.audit(call.from_user.id, 'promo_push_setting', f'enabled={new_val}')
    await call.answer('Авто-пуш промокодом включён.' if new_val == '1' else 'Авто-пуш промокодом выключен.')
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data.in_({'adm:ppush:stage:cold', 'adm:ppush:stage:winback'}))
async def promo_push_stage_toggle(call: CallbackQuery, db: Database):
    stage = call.data.rsplit(':', 1)[1]
    key = 'cold_nudge_enabled' if stage == 'cold' else 'winback_push_enabled'
    current = (await db.setting(key) or {}).get('value', '1')
    value = '1' if current == '0' else '0'
    await db.set_setting(key, value)
    await db.audit(call.from_user.id, 'promo_push_setting', f'{key}={value}')
    await call.answer('Включено' if value == '1' else 'Выключено')
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data == 'adm:ppush:mode')
async def promo_push_mode_switch(call: CallbackQuery, db: Database):
    cfg = await push_settings(db)
    new_mode = 'personal' if (cfg.get('promo_push_mode') or 'shared') == 'shared' else 'shared'
    await db.set_setting('promo_push_mode', new_mode)
    await db.audit(call.from_user.id, 'promo_push_setting', f'mode={new_mode}')
    await call.answer('Режим переключён.')
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data.regexp(r'^adm:ppush:enablecode:[A-Z0-9_]{1,28}$'))
async def promo_push_enable_code(call: CallbackQuery, db: Database):
    code = call.data.rsplit(':', 1)[1]
    promo = await db.read('SELECT * FROM promos WHERE code=?', (code,))
    if not promo:
        return await call.answer('Промокод не найден.', show_alert=True)
    if not promo_has_discount(promo):
        return await call.answer('Нельзя включить промокод без скидки.', show_alert=True)
    await db.execute('UPDATE promos SET enabled=1 WHERE code=?', (code,))
    await db.audit(call.from_user.id, 'promo_toggle', f'{code}=1')
    await call.answer(f'Промокод {code} включён.')
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data.regexp(r'^adm:ppush:pick:[0-9]{1,6}$'))
async def promo_push_pick_list(call: CallbackQuery, db: Database):
    await call.answer()
    page = int(call.data.rsplit(':', 1)[1])
    items = await db.read(
        """SELECT * FROM promos
           WHERE is_personal=0 AND (discount>0 OR COALESCE(discount_percent,0)>0)
           ORDER BY enabled DESC, code LIMIT ? OFFSET ?""",
        (PAGE_SIZE + 1, page * PAGE_SIZE),
        many=True,
    )
    rows = [
        (cb(f"{'🟢' if p['enabled'] else '⚪'} {p['code']} · -{promo_discount_label(p)} ({p['used']}/{p['max_uses']})",
            f"adm:ppush:setcode:{p['code']}"),)
        for p in items[:PAGE_SIZE]
    ]
    rows.extend((
        pager('adm:ppush:pick', page, len(items) > PAGE_SIZE),
        (cb('◀️ Назад', 'adm:ppush'),),
    ))
    await screen(
        call,
        '<b>🎫 Выбор промокода для авто-пуша</b>\n\nНажмите на код, чтобы привязать его к авто-пушу:',
        reply_markup=kb(*rows),
    )


@router.callback_query(F.data.regexp(r'^adm:ppush:setcode:[A-Z0-9_]{1,28}$'))
async def promo_push_set_code(call: CallbackQuery, db: Database):
    code = call.data.rsplit(':', 1)[1]
    if not await db.read(
        'SELECT 1 FROM promos WHERE code=? AND is_personal=0 AND (discount>0 OR COALESCE(discount_percent,0)>0)',
        (code,),
    ):
        return await call.answer('Промокод не найден или имеет нулевую скидку.', show_alert=True)
    await db.set_setting('promo_push_code', code)
    await db.audit(call.from_user.id, 'promo_push_setting', f'code={code}')
    await call.answer(f'Выбран промокод {code}.')
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data == 'adm:ppush:delaymenu')
async def promo_push_delay_menu(call: CallbackQuery, db: Database):
    await call.answer()
    current = int_setting(await push_settings(db), 'promo_push_delay_min', int(DEFAULT_SETTINGS['promo_push_delay_min']), minimum=1)
    buttons = [
        cb(_fmt_delay_minutes(m), f'adm:ppush:delay:{m}', style='primary' if m == current else None)
        for m in _PROMO_DELAY_PRESETS
    ]
    rows = [tuple(buttons[i:i + 3]) for i in range(0, len(buttons), 3)]
    rows.append((cb('✏️ Своё значение (мин)', 'adm:ppush:edit:delay'),))
    rows.append((cb('◀️ Назад', 'adm:ppush'),))
    await screen(
        call,
        f'<b>⏱ Таймер пуша с промокодом</b>\nТекущее: <b>{_fmt_delay_minutes(current)}</b> после /start\n\nВыберите задержку:',
        reply_markup=kb(*rows),
    )


@router.callback_query(F.data.regexp(r'^adm:ppush:delay:[0-9]{1,6}$'))
async def promo_push_set_delay(call: CallbackQuery, db: Database):
    minutes = max(1, min(43200, int(call.data.rsplit(':', 1)[1])))
    await db.set_setting('promo_push_delay_min', str(minutes))
    await db.audit(call.from_user.id, 'promo_push_setting', f'delay_min={minutes}')
    await call.answer(f'Таймер: {_fmt_delay_minutes(minutes)}.')
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data.in_({'adm:ppush:resettext', 'adm:ppush:resettext:premium'}))
async def promo_push_reset_text(call: CallbackQuery, db: Database):
    key = 'promo_push_premium_text' if call.data.endswith(':premium') else 'promo_push_text'
    await db.set_setting(key, DEFAULT_SETTINGS[key])
    await db.audit(call.from_user.id, 'promo_push_setting', f'reset_{key}')
    await call.answer('Текст сброшен к стандартному.')
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data.regexp(r'^adm:ppush:edit:(prefix|discount|ttl|delay|text|premium_discount|premium_delay|premium_text)$'))
async def promo_push_edit_start(call: CallbackQuery, state: FSMContext, db: Database):
    field = call.data.rsplit(':', 1)[1]
    await state.set_state(AdminState.promo_push_field)
    await state.update_data(ppush_field=field)
    await call.answer()
    if field == 'prefix':
        cur = (await db.setting('promo_push_prefix') or {}).get('value') or 'VIP'
        prompt = f'<b>🏷 Префикс персональных кодов</b>\nТекущий: <code>{esc(cur)}</code>\n\nОтправьте латинский префикс (1-12 символов, например <code>VIP</code> или <code>SALE</code>).'
    elif field in ('discount', 'premium_discount'):
        key = 'promo_push_' + field
        disc_rub, disc_pct = parse_push_discount((await db.setting(key) or {}).get('value') or DEFAULT_SETTINGS[key])
        cur_label = promo_discount_label({'discount': disc_rub, 'discount_percent': disc_pct})
        label = 'Скидка Premium' if field == 'premium_discount' else 'Скидка персонального кода'
        prompt = (
            f'<b>💰 {label} (₽ или %)</b>\nТекущая: <b>{cur_label}</b>\n\n'
            'Введите сумму в ₽ (<code>1</code>–<code>100000</code>, например <code>200</code>) '
            'или процент (<code>1%</code>–<code>99%</code>, например <code>20%</code>).'
        )
    elif field == 'ttl':
        cur = (await db.setting('promo_push_ttl_hours') or {}).get('value') or '0'
        prompt = f'<b>⏳ Срок действия персонального кода (часов)</b>\nТекущий: <b>{esc(cur)}</b> (0 = бессрочно)\n\nВведите число часов от 0 до 720.'
    elif field == 'delay':
        cur = (await db.setting('promo_push_delay_min') or {}).get('value') or DEFAULT_SETTINGS['promo_push_delay_min']
        prompt = f'<b>⏱ Задержка пуша (минуты)</b>\nТекущая: <b>{esc(cur)} мин.</b>\n\nВведите целое число минут от 1 до 43200.'
    elif field == 'premium_delay':
        cur = (await db.setting('promo_push_premium_delay_hours') or {}).get('value') or '24'
        prompt = f'<b>⏱ Задержка для Premium</b>\nТекущая: <b>{esc(cur)} ч.</b>\n\nВведите от 1 до 720 часов.'
    else:
        key = 'promo_push_' + field
        cur = (await db.setting(key) or {}).get('value') or DEFAULT_SETTINGS[key]
        reset_cb = 'adm:ppush:resettext:premium' if field == 'premium_text' else 'adm:ppush:resettext'
        label = 'Текст пуша для Premium' if field == 'premium_text' else 'Текст пуша с промокодом'
        prompt = (
            f'<b>✏️ {label}</b>\n\n'
            'Переменные:\n'
            '• <code>{name}</code> — имя пользователя\n'
            '• <code>{project_name}</code> — название проекта\n'
            '• <code>{code}</code> — промокод\n'
            '• <code>{discount} ₽</code> — скидка. Для процентов знак ₽ исчезнет автоматически.\n'
            '• <code>{ttl_note}</code> — срок действия (если задан)\n\n'
            f'Текущий шаблон:\n<pre>{esc(cur[:1500])}</pre>\n\nОтправьте новый текст.'
        )
        return await screen(
            call, prompt,
            reply_markup=kb((cb('🔄 Сбросить текст', reset_cb),), (cb('◀️ Отменить', 'adm:ppush'),)),
        )
    await screen(call, prompt, reply_markup=form_nav('◀️ Отменить', 'adm:ppush'))


@router.callback_query(F.data == 'adm:ppush:tpl:luxury')
async def promo_push_tpl_luxury(call: CallbackQuery, db: Database):
    await db.set_setting('promo_push_text', LUXURY_HUB_PROMO_TEXT)
    await db.audit(call.from_user.id, 'promo_push_setting', 'tpl=luxury_hub')
    await call.answer('💜 Шаблон Luxury Hub установлен!', show_alert=True)
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data == 'adm:ppush:tpl:2026')
async def promo_push_tpl_2026(call: CallbackQuery, db: Database):
    await db.set_setting('promo_push_text', DEFAULT_SETTINGS['promo_push_text'])
    await db.audit(call.from_user.id, 'promo_push_setting', 'tpl=2026')
    await call.answer('🔄 Шаблон 2026 установлен!', show_alert=True)
    await _render_promo_push_screen(call, db)


@router.callback_query(F.data == 'adm:ppush:media')
async def promo_push_media_start(call: CallbackQuery, state: FSMContext, db: Database):
    await state.set_state(AdminState.promo_push_field)
    await state.update_data(ppush_field='media')
    cur = await db.setting('promo_push_text')
    has_m = bool(cur and (cur.get('media_id') or '').strip())
    status = f"Текущий баннер: <b>{cur.get('media_type', 'photo')}</b>" if has_m else "Сейчас баннер не прикреплён."
    prompt = (
        f"<b>🖼 Баннер для пуша со скидкой (Luxury Hub стиль)</b>\n\n"
        f"{status}\n\n"
        "Отправьте фото, видео или GIF для баннера.\n"
        "Чтобы убрать баннер и отправлять только текст, отправьте слово <code>удалить</code>."
    )
    await call.answer()
    await screen(call, prompt, reply_markup=form_nav('◀️ Отменить', 'adm:ppush'))


@router.message(AdminState.promo_push_field, ~F.text.startswith('/'))
async def promo_push_edit_save(message: Message, state: FSMContext, db: Database):
    field = (await state.get_data()).get('ppush_field')
    raw = (message.text or '').strip()
    try:
        if field == 'media':
            if raw.lower() in ('удалить', 'delete', 'нет', 'none'):
                await db.set_setting('promo_push_text', media_id='', media_type='')
                await db.audit(message.from_user.id, 'promo_push_setting', 'media=deleted')
            else:
                extracted = _extract_media_upload(message)
                if extracted is None:
                    return await message.answer(
                        '⚠️ Отправьте фото, видео, GIF или слово <code>удалить</code>.',
                        reply_markup=form_nav('◀️ Отменить', 'adm:ppush'),
                    )
                mid, kind = extracted
                await db.set_setting('promo_push_text', media_id=mid, media_type=kind)
                await db.audit(message.from_user.id, 'promo_push_setting', f'media={kind}')
        elif field == 'prefix':
            clean = raw.upper()
            if not re.fullmatch(r'[A-Z0-9_]{1,12}', clean):
                raise ValueError('Используйте 1-12 символов A-Z, 0-9 или _.')
            await db.set_setting('promo_push_prefix', clean)
            await db.audit(message.from_user.id, 'promo_push_setting', f'prefix={clean}')
        elif field in ('discount', 'premium_discount'):
            disc_rub, disc_pct = parse_push_discount(raw, strict=True)
            stored = f'{disc_pct}%' if disc_pct > 0 else str(disc_rub)
            await db.set_setting('promo_push_' + field, stored)
            await db.audit(message.from_user.id, 'promo_push_setting', f'{field}={stored}')
        elif field == 'ttl':
            val = int(raw)
            if not 0 <= val <= 720:
                raise ValueError('Укажите от 0 до 720 часов.')
            await db.set_setting('promo_push_ttl_hours', str(val))
            await db.audit(message.from_user.id, 'promo_push_setting', f'ttl_hours={val}')
        elif field == 'delay':
            val = int(raw)
            if not 1 <= val <= 43_200:
                raise ValueError('Укажите от 1 до 43200 минут.')
            await db.set_setting('promo_push_delay_min', str(val))
            await db.audit(message.from_user.id, 'promo_push_setting', f'delay_min={val}')
        elif field == 'premium_delay':
            val = int(raw)
            if not 1 <= val <= 720:
                raise ValueError('Укажите от 1 до 720 часов.')
            await db.set_setting('promo_push_premium_delay_hours', str(val))
            await db.audit(message.from_user.id, 'promo_push_setting', f'premium_delay_hours={val}')
        elif field in ('text', 'premium_text'):
            html_body = _extract_section_html(message)
            validate_section_html(html_body)
            await db.set_setting('promo_push_' + field, html_body)
            await db.audit(message.from_user.id, 'promo_push_setting', field)
        else:
            await state.clear()
            return
    except ValueError as exc:
        return await message.answer(f'Ошибка: {esc(exc)}\nПопробуйте ещё раз или /admin.')
    await state.clear()
    await message.answer('✅ Настройка пуша сохранена.', reply_markup=form_nav('🎁 К авто-пушу', 'adm:ppush'))


@router.callback_query(F.data.in_({'adm:ppush:test', 'adm:ppush:test:premium'}))
async def promo_push_test(call: CallbackQuery, db: Database):
    user = {'user_id': call.from_user.id, 'name': call.from_user.full_name,
            'is_premium': call.data.endswith(':premium')}
    payload = await prepare_promo_push(db, user, dry_run=True)
    if not payload:
        return await call.answer('Выбранный промокод неактивен или исчерпан. Включите его или выберите другой.', show_alert=True)
    text, markup, _, _ = payload
    media_row = await db.setting('promo_push_text')
    mid = (media_row or {}).get('media_id') or ''
    kind = (media_row or {}).get('media_type') or 'photo'
    if mid:
        sent = await safe_send_media(call.bot, call.from_user.id, mid, kind, text, markup)
    else:
        sent = await safe_send_push_text(call.bot, call.from_user.id, text, markup)
    if sent:
        return await call.answer('Тестовый пуш отправлен.')
    await call.answer('Не удалось отправить ЛС клиенту (бот заблокирован или недоступен).', show_alert=True)


async def _run_promo_blast(bot: Bot, db: Database, admin_id: int, users: list[dict],
                           progress: Message, stop_event: asyncio.Event):
    success = fail = skipped = 0
    total = len(users)
    try:
        cfg = await push_settings(db)
        for index, user in enumerate(users, 1):
            if stop_event.is_set():
                break
            result = await send_promo_push_to_user(bot, db, user, cfg, retry_flood=True)
            if result == 'sent':
                success += 1
            elif result == 'skipped':
                skipped += 1
            else:
                fail += 1
                if result == 'flooded':
                    skipped += total - index
                    stop_event.set()
                    break
            if index % 25 == 0 and index < total and not stop_event.is_set():
                try:
                    await progress.edit_text(
                        f'⏳ Промо-пуш: <b>{index}/{total}</b>\n'
                        f'Доставлено <b>{success}</b> · Ошибок <b>{fail}</b>',
                        reply_markup=kb((cb('🛑 Остановить', 'adm:bcast:stop', style='danger'),)),
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.07)
        stopped = stop_event.is_set()
        await db.audit(admin_id, 'promo_push_blast', f'{success}/{total}')
        title = '🛑 <b>Промо-рассылка остановлена</b>' if stopped else '✅ <b>Промо-рассылка завершена</b>'
        summary = f'{title}\n\nДоставлено <b>{success}</b>\nНе доставлено <b>{fail}</b>\nПропущено <b>{skipped}</b>'
        done_kb = form_nav('🎁 К авто-пушу', 'adm:ppush')
        try:
            await progress.edit_text(summary, reply_markup=done_kb)
        except Exception:
            await safe_send(bot, admin_id, summary, done_kb)
    except Exception:
        log.exception('Promo blast failed for admin %s', admin_id)
    finally:
        current = _ACTIVE_BROADCASTS.get(admin_id)
        if current and current[1] is stop_event:
            _ACTIVE_BROADCASTS.pop(admin_id, None)


@router.callback_query(F.data == 'adm:ppush:blast')
async def promo_push_blast_confirm(call: CallbackQuery, db: Database):
    cfg = await push_settings(db)
    if (cfg.get('promo_push_mode') or 'shared') == 'shared':
        if not await resolve_shared_promo(db, cfg.get('promo_push_code', '')):
            return await call.answer('Сначала выберите и включите активный промокод!', show_alert=True)
    count = (await db.read(
        f'SELECT COUNT(*) AS n FROM users u WHERE {PROMO_PUSH_ELIGIBLE_SQL}', {'timestamp': now()},
    ))['n']
    if not count:
        return await call.answer('Нет некупивших пользователей, которые ещё не получали промо-пуш.', show_alert=True)
    await call.answer()
    await screen(
        call,
        f'<b>🚀 Ручная отправка промо-пуша</b>\n\n'
        f'Будет отправлено некупившим пользователям без пуша: <b>{count}</b> чел.\n'
        'Подтвердить запуск?',
        reply_markup=kb(
            (cb('✅ Запустить сейчас', 'adm:ppush:blastgo', style='success'),),
            (cb('◀️ Назад', 'adm:ppush'),),
        ),
    )


@router.callback_query(F.data == 'adm:ppush:blastgo')
@one_broadcast_at_a_time
async def promo_push_blast_go(call: CallbackQuery, db: Database, bot: Bot):
    users = await db.read(
        f'SELECT u.* FROM users u WHERE {PROMO_PUSH_ELIGIBLE_SQL} ORDER BY u.user_id',
        {'timestamp': now()}, many=True,
    )
    if not users:
        return await call.answer('Список получателей пуст.', show_alert=True)
    progress = await call.message.answer(
        f'⏳ Промо-пуш выполняется (получателей: <b>{len(users)}</b>)…',
        reply_markup=kb((cb('🛑 Остановить', 'adm:bcast:stop', style='danger'),)),
    )
    stop_event = asyncio.Event()
    task = asyncio.create_task(_run_promo_blast(bot, db, call.from_user.id, users, progress, stop_event))
    _ACTIVE_BROADCASTS[call.from_user.id] = (task, stop_event)
    await call.answer('Запущено в фоне.')


# --- Review Screenshots & Review Push Campaigns ---

def _rpush_interval_label(hours: int) -> str:
    return 'только 1 раз' if hours == 0 else f'через {hours} ч.'


def _rpush_max_label(count: int) -> str:
    return 'все скрины' if count == 0 else f'до {count} шт.'


async def _render_review_push_screen(target: Message | CallbackQuery, db: Database):
    cfg = await push_settings(db)
    enabled = cfg.get('review_push_enabled') == '1'
    audience = cfg.get('review_push_audience') or 'cold'
    if audience not in AUDIENCE_LABELS:
        audience = 'cold'
    delay_min = int_setting(cfg, 'review_push_delay_min', 120, minimum=1)
    interval_hours = int_setting(cfg, 'review_push_interval_hours', 24, minimum=0)
    max_per_user = int_setting(cfg, 'review_push_max_per_user', 3, minimum=0)
    order_mode = cfg.get('review_push_order') or 'seq'
    reviews_url = (cfg.get('reviews_url') or '').strip()

    counts = await db.read(
        """SELECT
            (SELECT COUNT(*) FROM reviews WHERE active=1) AS active_cnt,
            (SELECT COUNT(*) FROM reviews) AS total_cnt,
            (SELECT COUNT(*) FROM user_review_pushes) AS sent_total,
            (SELECT COUNT(DISTINCT user_id) FROM user_review_pushes) AS sent_users"""
    )
    warnings = []
    if cfg.get('reviews_visible') != '1' and enabled:
        warnings.append('⚠️ <b>Показ отзывов скрыт в настройках — авто-пуши сейчас на паузе.</b>')
    if not counts['active_cnt']:
        warnings.append('⚠️ <b>Загрузите хотя бы 1 скриншот отзыва, чтобы пуши уходили.</b>')
    warning = ('\n' + '\n'.join(warnings)) if warnings else ''
    text = (
        "<b>⭐ Отзывы и пуши со скриншотами</b>\n\n"
        "Автопуш присылает активный отзыв по расписанию выбранной аудитории.\n\n"
        f"Показ покупателям: <b>{'включён' if cfg.get('reviews_visible') == '1' else 'скрыт в настройках'}</b>\n"
        f"Авто-пуши: <b>{'🟢 Включены' if enabled else '⚪ Выключены'}</b>\n"
        f"Скриншотов в базе: <b>{counts['active_cnt']}</b> активных (всего {counts['total_cnt']})\n"
        f"Аудитория: <b>{AUDIENCE_LABELS[audience]}</b>\n"
        f"Первый пуш: <b>{_fmt_delay_minutes(delay_min)}</b> · Повтор: <b>{_rpush_interval_label(interval_hours)}</b>\n"
        f"Лимит на юзера: <b>{_rpush_max_label(max_per_user)}</b> · Порядок: <b>{'По очереди' if order_mode == 'seq' else 'Случайный'}</b>\n"
        f"Канал отзывов: <b>{'настроен' if is_https_url(reviews_url) else 'не указан (показ в боте)'}</b>\n"
        f"За всё время · <b>{counts['sent_total']}</b> отправок, <b>{counts['sent_users']}</b> получателей"
        f"{warning}\n\n"
        f"<i>Текст по умолч.:</i> <code>{esc(_short_preview(cfg.get('review_push_text', '')))}</code>"
    )
    rpush_rows = (
        (cb('⏸ Выключить авто-пуши' if enabled else '🟢 Включить авто-пуши',
            'adm:rpush:toggle', style='danger' if enabled else 'success'),),
        (cb(f"🖼 Скриншоты ({counts['active_cnt']}/{counts['total_cnt']})", 'adm:rpush:list:0', style='primary'),
         cb('➕ Загрузить скрины', 'adm:rpush:add')),
        (cb(f'👥 {AUDIENCE_LABELS[audience]}', 'adm:rpush:aud'),
         cb(f"🔀 {'По очереди' if order_mode == 'seq' else 'Случайно'}", 'adm:rpush:order')),
        (cb(f'⏱ Первый: {_fmt_delay_minutes(delay_min)}', 'adm:rpush:delaymenu'),
         cb(f'🔁 {_rpush_interval_label(interval_hours)}', 'adm:rpush:intmenu')),
        (cb(f'📊 Лимит: {_rpush_max_label(max_per_user)}', 'adm:rpush:maxmenu'),
         cb('✏️ Общий текст', 'adm:rpush:edit:text')),
        (cb('⭐ Ссылка на канал отзывов', 'adm:setting:reviews_url'),),
        (cb('🧪 Тест себе', 'adm:rpush:test'), cb('🚀 Разослать сейчас', 'adm:rpush:blast:0')),
        (cb('ℹ️ Как это работает', 'adm:pushguide:reviews'),
         cb('📊 Отчёт по дожимам', 'adm:campaigns:30')),
    )
    await screen(target, text, reply_markup=kb(*rpush_rows),
                 rich_markup=kb(*rpush_rows, (cb('‹ Назад', 'adm:home'),)))


@router.callback_query(F.data == 'adm:rpush')
async def review_push_home(call: CallbackQuery, db: Database):
    await call.answer()
    await _render_review_push_screen(call, db)


@router.callback_query(F.data == 'adm:rpush:toggle')
async def review_push_toggle(call: CallbackQuery, db: Database):
    cur = (await db.setting('review_push_enabled') or {}).get('value') == '1'
    new_val = '0' if cur else '1'
    if new_val == '1' and not await db.read('SELECT 1 FROM reviews WHERE active=1 LIMIT 1'):
        await call.answer('Сначала загрузите хотя бы один активный скриншот отзыва!', show_alert=True)
        return await _render_review_push_screen(call, db)
    await db.set_setting('review_push_enabled', new_val)
    await db.audit(call.from_user.id, 'review_push_setting', f'enabled={new_val}')
    await call.answer('Авто-пуши отзывов включены.' if new_val == '1' else 'Авто-пуши отзывов выключены.')
    await _render_review_push_screen(call, db)


@router.callback_query(F.data == 'adm:rpush:aud')
async def review_push_cycle_audience(call: CallbackQuery, db: Database):
    order = ('cold', 'buyers', 'all')
    cur = (await db.setting('review_push_audience') or {}).get('value') or 'cold'
    nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else 'cold'
    await db.set_setting('review_push_audience', nxt)
    await db.audit(call.from_user.id, 'review_push_setting', f'audience={nxt}')
    await call.answer(f'Аудитория: {AUDIENCE_LABELS[nxt]}')
    await _render_review_push_screen(call, db)


@router.callback_query(F.data == 'adm:rpush:order')
async def review_push_cycle_order(call: CallbackQuery, db: Database):
    cur = (await db.setting('review_push_order') or {}).get('value') or 'seq'
    nxt = 'random' if cur == 'seq' else 'seq'
    await db.set_setting('review_push_order', nxt)
    await db.audit(call.from_user.id, 'review_push_setting', f'order={nxt}')
    await call.answer('Порядок: Случайный' if nxt == 'random' else 'Порядок: По очереди')
    await _render_review_push_screen(call, db)


@router.callback_query(F.data == 'adm:rpush:delaymenu')
async def review_push_delay_menu(call: CallbackQuery, db: Database):
    await call.answer()
    current = int_setting(await push_settings(db), 'review_push_delay_min', 120, minimum=1)
    buttons = [
        cb(_fmt_delay_minutes(m), f'adm:rpush:delay:{m}', style='primary' if m == current else None)
        for m in _REVIEW_DELAY_PRESETS
    ]
    rows = [tuple(buttons[i:i + 3]) for i in range(0, len(buttons), 3)]
    rows.append((cb('✏️ Своё значение (мин)', 'adm:rpush:edit:delay'),))
    rows.append((cb('◀️ Назад', 'adm:rpush'),))
    await screen(call, f'<b>⏱ Задержка первого отзыва</b>\nТекущая: <b>{_fmt_delay_minutes(current)}</b>', reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:rpush:delay:[0-9]{1,6}$'))
async def review_push_set_delay(call: CallbackQuery, db: Database):
    minutes = max(1, min(43200, int(call.data.rsplit(':', 1)[1])))
    await db.set_setting('review_push_delay_min', str(minutes))
    await db.audit(call.from_user.id, 'review_push_setting', f'delay_min={minutes}')
    await call.answer(f'Первый пуш через {_fmt_delay_minutes(minutes)}.')
    await _render_review_push_screen(call, db)


@router.callback_query(F.data == 'adm:rpush:intmenu')
async def review_push_interval_menu(call: CallbackQuery, db: Database):
    await call.answer()
    current = int_setting(await push_settings(db), 'review_push_interval_hours', 24)
    buttons = [
        cb(_rpush_interval_label(h), f'adm:rpush:int:{h}', style='primary' if h == current else None)
        for h in _REVIEW_INTERVAL_PRESETS
    ]
    rows = [tuple(buttons[i:i + 3]) for i in range(0, len(buttons), 3)]
    rows.append((cb('✏️ Своё значение (часы)', 'adm:rpush:edit:interval'),))
    rows.append((cb('◀️ Назад', 'adm:rpush'),))
    await screen(call, f'<b>🔁 Интервал следующих отзывов</b>\nТекущий: <b>{_rpush_interval_label(current)}</b>', reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:rpush:int:[0-9]{1,5}$'))
async def review_push_set_interval(call: CallbackQuery, db: Database):
    hours = max(0, min(720, int(call.data.rsplit(':', 1)[1])))
    await db.set_setting('review_push_interval_hours', str(hours))
    await db.audit(call.from_user.id, 'review_push_setting', f'interval_hours={hours}')
    await call.answer(f'Повтор: {_rpush_interval_label(hours)}.')
    await _render_review_push_screen(call, db)


@router.callback_query(F.data == 'adm:rpush:maxmenu')
async def review_push_max_menu(call: CallbackQuery, db: Database):
    await call.answer()
    current = int_setting(await push_settings(db), 'review_push_max_per_user', 3)
    buttons = [
        cb(_rpush_max_label(c), f'adm:rpush:max:{c}', style='primary' if c == current else None)
        for c in _REVIEW_MAX_PRESETS
    ]
    rows = [tuple(buttons[i:i + 3]) for i in range(0, len(buttons), 3)]
    rows.append((cb('✏️ Свой лимит', 'adm:rpush:edit:max'),))
    rows.append((cb('◀️ Назад', 'adm:rpush'),))
    await screen(call, f'<b>📊 Лимит пушей отзывов на 1 пользователя</b>\nТекущий: <b>{_rpush_max_label(current)}</b>', reply_markup=kb(*rows))


@router.callback_query(F.data.regexp(r'^adm:rpush:max:[0-9]{1,5}$'))
async def review_push_set_max(call: CallbackQuery, db: Database):
    count = max(0, min(100, int(call.data.rsplit(':', 1)[1])))
    await db.set_setting('review_push_max_per_user', str(count))
    await db.audit(call.from_user.id, 'review_push_setting', f'max_per_user={count}')
    await call.answer(f'Лимит: {_rpush_max_label(count)}.')
    await _render_review_push_screen(call, db)


@router.callback_query(F.data == 'adm:rpush:resettext')
async def review_push_reset_text(call: CallbackQuery, db: Database):
    await db.set_setting('review_push_text', DEFAULT_SETTINGS['review_push_text'])
    await db.audit(call.from_user.id, 'review_push_setting', 'reset_text')
    await call.answer('Текст сброшен к стандартному.')
    await _render_review_push_screen(call, db)


@router.callback_query(F.data.regexp(r'^adm:rpush:edit:(delay|interval|max|text)$'))
async def review_push_edit_start(call: CallbackQuery, state: FSMContext, db: Database):
    field = call.data.rsplit(':', 1)[1]
    await state.set_state(AdminState.review_push_field)
    await state.update_data(rpush_field=field)
    await call.answer()
    if field == 'delay':
        prompt = '<b>⏱ Задержка первого отзыва (минуты)</b>\n\nВведите целое число минут от 1 до 43200.'
    elif field == 'interval':
        prompt = '<b>🔁 Интервал повторных отзывов (часы)</b>\n\nВведите число часов от 0 до 720 (0 = только 1 отзыв).'
    elif field == 'max':
        prompt = '<b>📊 Лимит отзывов на 1 пользователя</b>\n\nВведите число от 0 до 100 (0 = пока есть новые скриншоты).'
    else:
        cur = (await db.setting('review_push_text') or {}).get('value') or DEFAULT_SETTINGS['review_push_text']
        return await screen(
            call,
            '<b>✏️ Общий текст для пушей с отзывами</b>\n'
            'Используется, если у скриншота нет своей подписи.\n'
            'Переменные: <code>{name}</code>, <code>{project_name}</code>\n\n'
            f'Текущий:\n<pre>{esc(cur[:1500])}</pre>\n\nОтправьте новый текст.',
            reply_markup=kb((cb('🔄 Сбросить текст', 'adm:rpush:resettext'),), (cb('◀️ Отменить', 'adm:rpush'),)),
        )
    await screen(call, prompt, reply_markup=form_nav('◀️ Отменить', 'adm:rpush'))


@router.message(AdminState.review_push_field, ~F.text.startswith('/'))
async def review_push_edit_save(message: Message, state: FSMContext, db: Database):
    field = (await state.get_data()).get('rpush_field')
    raw = (message.text or '').strip()
    try:
        if field == 'delay':
            val = int(raw)
            if not 1 <= val <= 43_200:
                raise ValueError('Укажите от 1 до 43200 минут.')
            await db.set_setting('review_push_delay_min', str(val))
            await db.audit(message.from_user.id, 'review_push_setting', f'delay_min={val}')
        elif field == 'interval':
            val = int(raw)
            if not 0 <= val <= 720:
                raise ValueError('Укажите от 0 до 720 часов.')
            await db.set_setting('review_push_interval_hours', str(val))
            await db.audit(message.from_user.id, 'review_push_setting', f'interval_hours={val}')
        elif field == 'max':
            val = int(raw)
            if not 0 <= val <= 100:
                raise ValueError('Укажите от 0 до 100.')
            await db.set_setting('review_push_max_per_user', str(val))
            await db.audit(message.from_user.id, 'review_push_setting', f'max_per_user={val}')
        elif field == 'text':
            html_body = _extract_section_html(message)
            validate_section_html(html_body)
            await db.set_setting('review_push_text', html_body)
            await db.audit(message.from_user.id, 'review_push_setting', 'text')
        else:
            await state.clear()
            return
    except ValueError as exc:
        return await message.answer(f'Ошибка: {esc(exc)}\nПопробуйте ещё раз или /admin.')
    await state.clear()
    await message.answer('✅ Настройка пушей отзывов сохранена.', reply_markup=form_nav('⭐ К отзывам', 'adm:rpush'))


_REVIEW_ALBUM_NOTICES: dict[tuple[int, str], tuple[int, asyncio.Task]] = {}


async def _review_album_receipt(message: Message, key: tuple[int, str], active_count: int):
    await asyncio.sleep(0.8)
    uploaded, _ = _REVIEW_ALBUM_NOTICES.pop(key)
    try:
        await message.answer(
            f'✅ Альбом сохранён · <b>{uploaded}</b> медиа\nАктивных отзывов · <b>{active_count}</b>',
            reply_markup=kb((cb('Готово · к отзывам', 'adm:rpush:done', style='success'),),
                            (cb('Посмотреть карусель', 'adm:rpush:gallery:0'),),
                            (cb('◀️ Все медиа', 'adm:media'),)),
        )
    except TelegramAPIError:
        log.info('Could not send album receipt to admin %s', key[0])


@router.callback_query(F.data == 'adm:rpush:add')
async def review_add_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminState.review_add)
    await call.answer()
    await screen(
        call,
        '<b>📸 Загрузка скриншотов отзывов</b>\n\n'
        'Выберите несколько фото в галерее Telegram и отправьте одним альбомом. '
        'Также можно прислать отдельные фото, видео и GIF с подписью или без неё.\n\n'
        'Когда закончите, нажмите «Готово».',
        reply_markup=kb(
            (cb('Готово · к отзывам', 'adm:rpush:done', style='success'),),
            (cb('◀️ Все медиа', 'adm:media'),),
        ),
    )


@router.message(AdminState.review_add, ~F.text.startswith('/'))
async def review_add_receive(message: Message, db: Database, state: FSMContext | None = None):
    media = _extract_media_upload(message)
    if not media or not media[0]:
        return await message.answer('Пришлите фото, видео или GIF (либо нажмите «✅ Готово» или /admin).')
    media_id, media_type = media
    caption = _extract_caption_html(message) if message.caption else ''
    if caption:
        try:
            validate_section_html(caption)
        except ValueError as exc:
            return await message.answer(f'Ошибка в подписи: {esc(exc)}')
    def txn(con):
        cur = con.execute(
            'INSERT INTO reviews(media_id, media_type, caption, active, created_at) VALUES(?,?,?,1,?)',
            (media_id, media_type, caption, now()),
        )
        total = con.execute('SELECT COUNT(*) FROM reviews WHERE active=1').fetchone()[0]
        return cur.lastrowid, total
    review_id, total_active = await db.atomic(txn)
    await db.audit(message.from_user.id, 'review_add', str(review_id))
    if album_id := getattr(message, 'media_group_id', None):
        if state is not None:
            await state.update_data(review_album=album_id, review_album_at=monotonic())
        key = (message.from_user.id, album_id)
        pending = _REVIEW_ALBUM_NOTICES.get(key)
        uploaded = 1
        if pending:
            uploaded += pending[0]
            pending[1].cancel()
        task = asyncio.create_task(_review_album_receipt(message, key, total_active))
        _REVIEW_ALBUM_NOTICES[key] = (uploaded, task)
        return
    len_note = ('\nВ обычном режиме длинная подпись появится отдельным сообщением под скриншотом.'
                if _utf16_len(caption) > 950 else '')
    await message.answer(
        f'✅ Скриншот <b>#{review_id}</b> добавлен (активных в базе: <b>{total_active}</b>).{len_note}\n'
        'Отправьте следующий скриншот или нажмите «✅ Готово».',
        reply_markup=kb((cb('✅ Готово (к списку)', 'adm:rpush:done', style='success'),)),
    )


@router.message(AdminState.review_uploaded, F.media_group_id)
async def review_late_upload(message: Message, state: FSMContext, db: Database):
    data = await state.get_data()
    if data.get('review_album') == message.media_group_id and monotonic() - data.get('review_album_at', 0) < 20:
        await review_add_receive(message, db, state)


@router.callback_query(F.data == 'adm:rpush:done')
async def review_upload_done(call: CallbackQuery, state: FSMContext, db: Database):
    current = await state.get_state()
    if current not in (None, AdminState.review_add.state, AdminState.review_uploaded.state):
        return await call.answer('Форма загрузки отзывов закрыта.', show_alert=True)
    if any(user_id == call.from_user.id for user_id, _ in _REVIEW_ALBUM_NOTICES):
        return await call.answer('Альбом ещё загружается. Дождитесь подтверждения.', show_alert=True)
    if current == AdminState.review_add.state:
        if (await state.get_data()).get('review_album'):
            await state.set_state(AdminState.review_uploaded)
        else:
            await state.clear()
    await call.answer()
    await _render_review_list(call, db)


async def _render_review_list(target: Message | CallbackQuery, db: Database, page: int = 0):
    items = await db.read(
        'SELECT * FROM reviews ORDER BY active DESC, sort_order ASC, id ASC LIMIT ? OFFSET ?',
        (PAGE_SIZE + 1, page * PAGE_SIZE),
        many=True,
    )
    visible = await reviews_visible(db)
    has_active = await db.read('SELECT 1 FROM reviews WHERE active=1 LIMIT 1')
    rows = [
        (cb(
            f"{'🟢' if r['active'] else '⚪'} #{r['id']} · {'с подписью' if r['caption'].strip() else 'без подписи'}",
            f"adm:rpush:card:{r['id']}",
        ),)
        for r in items[:PAGE_SIZE]
    ]
    rows.extend((
        pager('adm:rpush:list', page, len(items) > PAGE_SIZE),
        (cb('➕ Загрузить ещё', 'adm:rpush:add', style='success'),),
        (cb('👁 Предпросмотр карусели', 'adm:rpush:gallery:0'),) if has_active else (),
        (cb('Скрыть отзывы' if visible else 'Показать покупателям', f'adm:rpush:publish:{int(not visible)}'),),
        (cb('◀️ Все медиа', 'adm:media'), cb('Пуши отзывов', 'adm:rpush')),
    ))
    await screen(
        target,
        f'<b>🖼 Отзывы · стр. {page + 1}</b>\n'
        f'Карусель для покупателей · <b>{"видна" if visible else "скрыта"}</b>\n'
        + ('Выберите скриншот для предпросмотра или настройки:' if items else '\nПока не загружено ни одного скриншота.'),
        reply_markup=kb(*rows),
    )


@router.callback_query(F.data.regexp(r'^adm:rpush:list:[0-9]{1,6}$'))
async def review_list(call: CallbackQuery, db: Database):
    await call.answer()
    await _render_review_list(call, db, int(call.data.rsplit(':', 1)[1]))


@router.callback_query(F.data.regexp(r'^adm:rpush:(gallery|viewer):[0-9]{1,6}$'))
async def review_gallery_preview(call: CallbackQuery, db: Database):
    _, _, mode, index = call.data.split(':')
    if await send_review_gallery(call, db, int(index), gallery=mode == 'gallery', admin_preview=True):
        await call.answer()
    else:
        await call.answer('Сначала загрузите активный отзыв.', show_alert=True)


@router.callback_query(F.data.regexp(r'^adm:rpush:publish:[01]$'))
async def review_gallery_visibility(call: CallbackQuery, db: Database):
    value = call.data.rsplit(':', 1)[1]
    url = (await db.setting('reviews_url') or {}).get('value', '').strip()
    if value == '1' and not is_https_url(url) and not await db.read('SELECT 1 FROM reviews WHERE active=1 LIMIT 1'):
        return await call.answer('Сначала загрузите отзыв или укажите ссылку на канал.', show_alert=True)
    await _set_visibility_setting(db, call.from_user.id, 'reviews_visible', value)
    await call.answer('Отзывы открыты' if value == '1' else 'Отзывы скрыты')
    await _render_review_list(call, db)


async def _render_review_card(target: Message | CallbackQuery, db: Database, review_id: int, *, send_preview: bool = True):
    review = await db.read('SELECT * FROM reviews WHERE id=?', (review_id,))
    if not review:
        if isinstance(target, CallbackQuery):
            return await target.answer('Скриншот не найден.', show_alert=True)
        return await target.answer('Скриншот не найден.')
    sent_cnt = (await db.read('SELECT COUNT(*) AS n FROM user_review_pushes WHERE review_id=?', (review_id,)))['n']
    status = '🟢 Активен' if review['active'] else '⚪ На паузе'
    cap_raw = review['caption'].strip()
    if cap_raw:
        preview_cap = cap_raw if len(cap_raw) <= 600 else cap_raw[:600] + '…'
        cap_desc = f'<pre>{esc(preview_cap)}</pre>'
    else:
        cap_desc = '<i>используется общий текст пушей</i>'
    text = (
        f"<b>⭐ Скриншот отзыва #{review['id']}</b>\n\n"
        f"Статус: <b>{status}</b> · Тип: <b>{review['media_type']}</b>\n"
        f"Отправок по базе: <b>{sent_cnt}</b>\n"
        f"Подпись:\n{cap_desc}"
    )
    markup = kb(
        (cb('✏️ Изменить подпись', f"adm:rpush:rcap:{review['id']}"),
         cb('⏸ На паузу' if review['active'] else '▶️ Включить', f"adm:rpush:rtog:{review['id']}")),
        (cb('🚀 Разослать этот скрин', f"adm:rpush:blast:{review['id']}", style='primary'),),
        (cb('🗑 Удалить', f"adm:rpush:rdel:{review['id']}", style='danger'), cb('◀️ К списку', 'adm:rpush:list:0')),
    )
    if send_preview:
        bot = target.bot
        chat_id = target.from_user.id
        await safe_send_media(bot, chat_id, review['media_id'], review['media_type'], '')
        msg = target if isinstance(target, Message) else target.message
        return await msg.answer(text, reply_markup=markup)
    return await screen(target, text, reply_markup=markup)


@router.callback_query(F.data.regexp(r'^adm:rpush:card:[0-9]{1,12}$'))
async def review_card(call: CallbackQuery, db: Database):
    await call.answer()
    await _render_review_card(call, db, int(call.data.rsplit(':', 1)[1]), send_preview=True)


@router.callback_query(F.data.regexp(r'^adm:rpush:rtog:[0-9]{1,12}$'))
async def review_toggle_one(call: CallbackQuery, db: Database):
    rid = int(call.data.rsplit(':', 1)[1])
    review = await db.read('SELECT active FROM reviews WHERE id=?', (rid,))
    if not review:
        return await call.answer('Скриншот не найден.', show_alert=True)
    new_active = int(not review['active'])
    await db.execute('UPDATE reviews SET active=? WHERE id=?', (new_active, rid))
    await db.audit(call.from_user.id, 'review_edit', f'{rid}:active={new_active}')
    await call.answer('Включён.' if new_active else 'Поставлен на паузу.')
    await _render_review_card(call, db, rid, send_preview=False)


@router.callback_query(F.data.regexp(r'^adm:rpush:rcap:[0-9]{1,12}$'))
async def review_caption_start(call: CallbackQuery, state: FSMContext, db: Database):
    rid = int(call.data.rsplit(':', 1)[1])
    if not await db.read('SELECT 1 FROM reviews WHERE id=?', (rid,)):
        return await call.answer('Скриншот не найден.', show_alert=True)
    await state.set_state(AdminState.review_caption)
    await state.update_data(review_id=rid)
    await call.answer()
    await screen(
        call,
        f'<b>✏️ Подпись к отзыву #{rid}</b>\n\n'
        'Отправьте текст подписи (можно с переменными <code>{name}</code>, <code>{project_name}</code>).\n'
        'Чтобы вернуть общий текст пушей, отправьте «-» или «удалить».',
        reply_markup=form_nav('◀️ Отменить', f'adm:rpush:card:{rid}'),
    )


@router.message(AdminState.review_caption, ~F.text.startswith('/'))
async def review_caption_save(message: Message, state: FSMContext, db: Database):
    rid = (await state.get_data()).get('review_id')
    raw = (message.text or '').strip()
    if raw.lower() in ('-', 'удалить'):
        caption = ''
    else:
        caption = _extract_section_html(message)
        try:
            validate_section_html(caption)
        except ValueError as exc:
            return await message.answer(f'Ошибка формата: {esc(exc)}\nПопробуйте ещё раз или /admin.')
    await db.execute('UPDATE reviews SET caption=? WHERE id=?', (caption, rid))
    await db.audit(message.from_user.id, 'review_edit', f'{rid}:caption')
    await state.clear()
    len_note = ('\n⚠️ Подпись длиннее 950 символов — при отправке пойдёт отдельным сообщением под скриншотом.'
                if _utf16_len(caption) > 950 else '')
    await message.answer(f'✅ Подпись сохранена.{len_note}', reply_markup=form_nav('⭐ К отзыву', f'adm:rpush:card:{rid}'))


@router.callback_query(F.data.regexp(r'^adm:rpush:rdel:[0-9]{1,12}$'))
async def review_delete_confirm(call: CallbackQuery, db: Database):
    rid = int(call.data.rsplit(':', 1)[1])
    if not await db.read('SELECT 1 FROM reviews WHERE id=?', (rid,)):
        return await call.answer('Скриншот не найден.', show_alert=True)
    await call.answer()
    await screen(
        call,
        f'<b>🗑 Удалить скриншот отзыва #{rid}?</b>\nЭто действие необратимо.',
        reply_markup=kb(
            (cb('🗑 Да, удалить', f'adm:rpush:rdelok:{rid}', style='danger'),),
            (cb('◀️ Отмена', f'adm:rpush:card:{rid}'),),
        ),
    )


@router.callback_query(F.data.regexp(r'^adm:rpush:rdelok:[0-9]{1,12}$'))
async def review_delete_execute(call: CallbackQuery, db: Database):
    rid = int(call.data.rsplit(':', 1)[1])
    await db.execute('DELETE FROM user_review_pushes WHERE review_id=?', (rid,))
    await db.execute('DELETE FROM reviews WHERE id=?', (rid,))
    await db.audit(call.from_user.id, 'review_delete', str(rid))
    await call.answer('Скриншот удалён.')
    await _render_review_list(call, db, 0)


@router.callback_query(F.data == 'adm:rpush:test')
async def review_push_test(call: CallbackQuery, db: Database, shop: Shop):
    review = await db.read('SELECT * FROM reviews WHERE active=1 ORDER BY sort_order ASC, id ASC LIMIT 1')
    if not review:
        review = await db.read('SELECT * FROM reviews ORDER BY id ASC LIMIT 1')
    if not review:
        return await call.answer('Сначала загрузите хотя бы один скриншот отзыва.', show_alert=True)
    user = {'user_id': call.from_user.id, 'name': call.from_user.full_name}
    caption, markup = await build_review_push(db, shop, user, review)
    if await safe_send_media(call.bot, call.from_user.id, review['media_id'], review['media_type'], caption, markup):
        return await call.answer('Тестовый пуш с отзывом отправлен.')
    await call.answer('Не удалось отправить ЛС клиенту (бот заблокирован или недоступен).', show_alert=True)


def _review_blast_where(seg: str, review_id: int) -> str:
    base = BROADCAST_SEGMENTS.get(seg, BROADCAST_SEGMENTS['cold'])[1]
    if review_id > 0:
        return f'({base}) AND NOT EXISTS (SELECT 1 FROM user_review_pushes urp WHERE urp.user_id=u.user_id AND urp.review_id={int(review_id)})'
    return (
        f'({base}) AND EXISTS (SELECT 1 FROM reviews r WHERE r.active=1 '
        'AND NOT EXISTS (SELECT 1 FROM user_review_pushes urp WHERE urp.user_id=u.user_id AND urp.review_id=r.id))'
    )


async def _run_review_blast(bot: Bot, db: Database, shop: Shop, admin_id: int,
                            review_id: int, seg: str, users: list[dict],
                            progress: Message, stop_event: asyncio.Event):
    success = fail = skipped = 0
    total = len(users)
    try:
        cfg = await push_settings(db)
        order_mode = cfg.get('review_push_order') or 'seq'
        fixed_review = await db.read('SELECT * FROM reviews WHERE id=?', (review_id,)) if review_id > 0 else None
        for index, user in enumerate(users, 1):
            if stop_event.is_set():
                break
            if review_id > 0 and not fixed_review:
                skipped += total - index + 1
                break
            result = await send_review_push_to_user(
                bot, db, shop, user, cfg,
                review=fixed_review, order_mode=order_mode, retry_flood=True,
            )
            if result == 'sent':
                success += 1
            elif result == 'skipped':
                skipped += 1
            else:
                fail += 1
                if result == 'flooded':
                    skipped += total - index
                    stop_event.set()
                    break
            if index % 25 == 0 and index < total and not stop_event.is_set():
                try:
                    await progress.edit_text(
                        f'⏳ Рассылка отзывов: <b>{index}/{total}</b>\n'
                        f'Доставлено <b>{success}</b> · Ошибок <b>{fail}</b>',
                        reply_markup=kb((cb('🛑 Остановить', 'adm:bcast:stop', style='danger'),)),
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.07)
        stopped = stop_event.is_set()
        await db.audit(admin_id, 'review_push_blast', f'{seg}:r{review_id}:{success}/{total}')
        title = '🛑 <b>Рассылка отзывов остановлена</b>' if stopped else '✅ <b>Рассылка отзывов завершена</b>'
        summary = f'{title}\n\nДоставлено <b>{success}</b>\nНе доставлено <b>{fail}</b>\nПропущено <b>{skipped}</b>'
        done_kb = form_nav('⭐ К отзывам', 'adm:rpush')
        try:
            await progress.edit_text(summary, reply_markup=done_kb)
        except Exception:
            await safe_send(bot, admin_id, summary, done_kb)
    except Exception:
        log.exception('Review blast failed for admin %s', admin_id)
    finally:
        current = _ACTIVE_BROADCASTS.get(admin_id)
        if current and current[1] is stop_event:
            _ACTIVE_BROADCASTS.pop(admin_id, None)


@router.callback_query(F.data.regexp(r'^adm:rpush:blast:[0-9]{1,12}$'))
async def review_blast_choose_segment(call: CallbackQuery, db: Database):
    if not await reviews_visible(db):
        return await call.answer('Включите показ отзывов в настройках перед рассылкой.', show_alert=True)
    rid = int(call.data.rsplit(':', 1)[1])
    if rid == 0 and not await db.read('SELECT 1 FROM reviews WHERE active=1 LIMIT 1'):
        return await call.answer('Сначала загрузите хотя бы 1 активный скриншот.', show_alert=True)
    if rid > 0 and not await db.read('SELECT 1 FROM reviews WHERE id=?', (rid,)):
        return await call.answer('Скриншот не найден.', show_alert=True)
    await call.answer()
    rows = []
    for seg in ('cold', 'buyers', 'entry', 'whales', 'all'):
        label = BROADCAST_SEGMENTS[seg][0]
        where = _review_blast_where(seg, rid)
        count = (await db.read(f'SELECT COUNT(*) AS n FROM users u WHERE {where}'))['n']
        rows.append((cb(f'{label} · {count}', f'adm:rpush:blastgo:{rid}:{seg}', style='primary' if seg in ('cold', 'buyers') else None),))
    rows.append((cb('◀️ Назад', f'adm:rpush:card:{rid}' if rid > 0 else 'adm:rpush'),))
    title = f'скриншот #{rid}' if rid > 0 else 'следующий непоказанный скриншот'
    await screen(
        call,
        f'<b>🚀 Ручная рассылка отзыва ({title})</b>\n\n'
        'Пользователи, которые уже получали этот скриншот, пропускаются автоматически.\n'
        'Выберите аудиторию для отправки:',
        reply_markup=kb(*rows),
    )


@router.callback_query(F.data.regexp(r'^adm:rpush:blastgo:[0-9]{1,12}:(cold|buyers|entry|whales|all)$'))
@one_broadcast_at_a_time
async def review_blast_go(call: CallbackQuery, db: Database, shop: Shop, bot: Bot):
    if not await reviews_visible(db):
        return await call.answer('Включите показ отзывов в настройках перед рассылкой.', show_alert=True)
    _, _, _, rid_s, seg = call.data.split(':')
    rid = int(rid_s)
    where = _review_blast_where(seg, rid)
    users = await db.read(f'SELECT u.* FROM users u WHERE {where} ORDER BY u.user_id', many=True)
    if not users:
        return await call.answer('В выбранном сегменте нет получателей для этого отзыва.', show_alert=True)
    progress = await call.message.answer(
        f'⏳ Рассылка отзывов выполняется (получателей: <b>{len(users)}</b>)…',
        reply_markup=kb((cb('🛑 Остановить', 'adm:bcast:stop', style='danger'),)),
    )
    stop_event = asyncio.Event()
    task = asyncio.create_task(_run_review_blast(bot, db, shop, call.from_user.id, rid, seg, users, progress, stop_event))
    _ACTIVE_BROADCASTS[call.from_user.id] = (task, stop_event)
    await call.answer('Рассылка отзывов запущена в фоне.')
