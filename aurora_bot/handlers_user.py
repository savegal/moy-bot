"""User-facing handlers: browse catalog, view tariffs, pay, manage profile and access."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from secrets import randbelow
from time import monotonic

from aiogram import Router, Bot, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import Message, CallbackQuery, Update, InputRichMessage, PreCheckoutQuery, LabeledPrice
from aiohttp import ClientError

from .alerts import dispatch_whale_alerts, paying_perk_rows
from .pushes import render_push_template, safe_send_media
from .analytics import (
    CAMPAIGN_CALLBACK, attribute_campaign_order, campaign_click, mark_permanent_delivery_block,
    mark_user_unblocked, record_engagement, record_invoice_failure,
    record_invoice_shown, record_screen_view,
)
from .config import Config
from .db import DEFAULT_PROJECT_NAME, DEFAULT_SETTINGS, Database, contacts_visible, help_visible, now, partners_visible, reviews_visible, in_seconds
from .service import (
    Shop, ShopError, StarsUnavailable, RENEWAL_WINDOW_SECONDS, available_quick_promo, price_with_promo, promo_discount_label, tariff_delivery,
    tariff_is_available, tariff_tier_kind, upgrade_settings,
)
from .experiments import record_layout_exposure, user_layout
from .journey import callback_fields, campaign_tag, record_action, tracking_enabled, interaction_ref, stamp
from .payments import GatewayError, GatewayUnavailable, Payments
from .access import AccessManager, ChannelCheckUnavailable, validate_sale_channels
from .greetings import WELCOME_CHAT_TYPES, WelcomeDelivery, greet_request, membership_changed
from .legal import get_terms_of_service, get_privacy_policy
from .live_stats import get_live_recent_purchases
from .product_analytics import CATALOG_PAGE_SIZE, is_tiktok_archive, order_catalog_tariffs, record_catalog_impressions
from .storefront import INLINE_LAYOUT, storefront_layout_for, storefront_scope
from .ui import (
    button_tariff_name, cb, channel_entry_label, display_date, kb, link, esc, duration, duration_phrase, fmt_rub, is_https_url, is_menu_navigation_text,
    menu, remaining_time_label, rendered_section, send_section, send_text,
    has_tariff_preview, plain_html, rich_media, rich_paragraphs, rich_section_heading, rich_table, send_rich_card,
    short_tariff_name, tariff_section, MENU_CATALOG, MENU_ACCESS, MENU_REVIEWS, MENU_PROFILE,
    MENU_HELP, MENU_HELP_SIMPLE, MENU_INFO,
    MENU_HOME, MENU_LEGACY_CATALOG, MENU_STATS_PREFIX,
)

router = Router(name='user')
router.message.filter(F.chat.type == 'private')
router.callback_query.filter(F.message.chat.type == 'private')
logger = logging.getLogger(__name__)


@router.callback_query.outer_middleware()
async def track_campaign_callback(handler, event, data):
    match = CAMPAIGN_CALLBACK.fullmatch(event.data or '')
    if match:
        touch_id = int(match[1])
        if touch_id >= 2 ** 63 or not await campaign_click(data['db'], event.from_user.id, touch_id):
            return await event.answer('Предложение устарело. Открой магазин через меню.', show_alert=True)
        event = event.model_copy(update={'data': match[2]})
    return await handler(event, data)


@router.message.middleware()
@router.callback_query.middleware()
async def track_shop_interaction(handler, event, data):
    user = event.from_user
    db = data['db']
    is_start = False
    if user and not user.is_bot:
        premium = int(bool(user.is_premium))
        if await db.read('SELECT 1 FROM users WHERE user_id=? AND is_premium!=?', (user.id, premium)):
            await db.execute('UPDATE users SET is_premium=? WHERE user_id=?', (premium, user.id))
        if isinstance(event, CallbackQuery):
            await record_engagement(db, user.id)
            if isinstance(event.message, Message):
                await refresh_project_menu(event.message, db, user.id)
        elif event.text:
            command = event.text.split(maxsplit=1)
            is_start = bool(command and command[0].split('@')[0] == '/start')
            if not is_start:
                await record_engagement(db, user.id)
                if isinstance(event, Message):
                    await refresh_project_menu(event, db, user.id)
    state = data.get('state')
    if state and await state.get_state() in (UserInput.promo.state, UserInput.payment_support.state):
        navigating = (isinstance(event, CallbackQuery) and event.data != 'promo') or (
            isinstance(event, Message) and is_menu_navigation_text(event.text))
        if navigating:
            await state.clear()
    eligible = bool(user and not user.is_bot and user.id not in getattr(data.get('config'), 'admin_ids', ()))
    token = tracking_enabled.set(eligible)
    ref = (f'callback:{user.id}:{event.id}' if user and isinstance(event, CallbackQuery)
           else f'message:{user.id}:{event.message_id}' if user and getattr(event,'message_id',None) is not None else '')
    ref_token = interaction_ref.set(ref)
    # Stamp the intent before dispatch; write after the handler to avoid adding
    # a SQLite write lock to the path before Telegram receives its screen/answer.
    fields = callback_fields(event.data) if eligible and isinstance(event, CallbackQuery) else None
    clicked_at = stamp()
    try:
        if user and not user.is_bot and not is_start:
            layout, experiment_id = await user_layout(db, user.id, eligible=eligible)
            with storefront_scope(layout, user.id, experiment_id=experiment_id):
                return await handler(event, data)
        return await handler(event, data)
    finally:
        try:
            if fields:
                key, tid, provider, page, order_id = fields
                await record_action(db,user.id,key,tariff_id=tid,provider=provider,page=page,order_id=order_id,
                                    dedup=f'{ref}:{key}:{tid}:{page}:{provider}',occurred_at=clicked_at)
        finally:
            interaction_ref.reset(ref_token)
            tracking_enabled.reset(token)


class UserInput(StatesGroup):
    promo = State()
    payment_support = State()


async def terms_for_bot(db: Database, project_name: str) -> str:
    if not await help_visible(db):
        help_label = None
    else:
        help_label = MENU_HELP_SIMPLE
    return get_terms_of_service(project_name, help_label=help_label)


async def _help_back_markup(db: Database):
    return kb((cb('◀️ Назад в Помощь', 'help_menu'),)) if await help_visible(db) else None


async def project_menu_settings(db: Database, user_id: int):
    return await db.read("""SELECT
        (SELECT value FROM settings WHERE key='project_name') AS project_name,
        COALESCE((SELECT value!='0' FROM settings WHERE key='help_visible'), 1) AS show_help,
        (SELECT CAST(value AS INTEGER) FROM settings WHERE key='menu_revision') AS revision,
        (SELECT menu_revision FROM users WHERE user_id=?) AS shown_revision""", (user_id,))


async def refresh_project_menu(message: Message, db: Database, user_id: int, *, force: bool = False):
    if getattr(message, 'bot', None) is None:
        return
    settings = await project_menu_settings(db, user_id)
    if settings['shown_revision'] is None or (not force and settings['shown_revision'] == settings['revision']):
        return
    try:
        await message.answer('Меню обновлено.', reply_markup=menu(), request_timeout=3)
    except (TelegramAPIError, TimeoutError):
        return
    await db.execute('UPDATE users SET menu_revision=? WHERE user_id=?', (settings['revision'], user_id))


@router.message(CommandStart())
async def welcome(message: Message, db: Database, shop: Shop, config: Config, state: FSMContext,
                  payments: Payments | None = None):
    if not message.from_user:
        return

    await state.clear()

    # Check for deep-linking arguments (e.g. /start agreement or /start privacy)
    parts = (message.text or '').split(maxsplit=1)
    deep_arg = parts[1].strip().lower() if len(parts) > 1 else ''
    existing = await db.read('SELECT first_start_at FROM users WHERE user_id=?', (message.from_user.id,))
    await db.register(message.from_user.id, message.from_user.username or '', message.from_user.full_name,
                      via_start=True, is_premium=bool(getattr(message.from_user, 'is_premium', False)))
    await record_engagement(db, message.from_user.id, deep_arg, started=True)
    if message.from_user.id not in config.admin_ids:
        await record_action(db, message.from_user.id, 'start', tag=campaign_tag(deep_arg),
                            dedup=(f'start:{message.from_user.id}:{message.message_id}'
                                   if getattr(message, 'message_id', None) is not None else None))
    first_start = not (existing or {}).get('first_start_at')
    layout, experiment_id = await user_layout(db, message.from_user.id,
                                              eligible=message.from_user.id not in config.admin_ids, enroll=first_start)
    with storefront_scope(layout, message.from_user.id, experiment_id=experiment_id):
        await _finish_welcome(message, db, shop, config, deep_arg, existing is not None)


async def _finish_welcome(message: Message, db: Database, shop: Shop, config: Config, deep_arg: str, existing: bool):
    if deep_arg.startswith('g_'):
        if existing:
            await refresh_project_menu(message, db, message.from_user.id)
        return await show_catalog(message, shop, db)
    if deep_arg:
        project_name = await db.project_name()
        if deep_arg in ('agreement', 'terms', 'tos'):
            await send_text(message.answer, await terms_for_bot(db, project_name), await _help_back_markup(db))
            await _track_view(db, message, 'agreement')
            return
        elif deep_arg in ('privacy', 'policy'):
            await send_text(message.answer, get_privacy_policy(project_name), await _help_back_markup(db))
            await _track_view(db, message, 'privacy')
            return
    if existing:
        await refresh_project_menu(message, db, message.from_user.id, force=not deep_arg)
    await render_home(message, db, config, section_key='welcome_back' if existing else 'welcome')


@router.my_chat_member(F.chat.type.in_(WELCOME_CHAT_TYPES))
async def discover_channel(event, db: Database):
    await membership_changed(event, db)


@router.my_chat_member(F.chat.type == 'private')
async def private_chat_member_changed(event, db: Database, event_update: Update | None = None, config: Config | None = None):
    chat = getattr(event, 'chat', None)
    user_id = getattr(chat, 'id', 0)
    if not user_id or isinstance(user_id, bool) or user_id <= 0:
        return
    status = getattr(getattr(event, 'new_chat_member', None), 'status', '')
    if status == 'kicked':
        await mark_permanent_delivery_block(db, user_id, source='my_chat_member')
        if config is None or user_id not in config.admin_ids:
            await record_action(db, user_id, 'block', kind='lifecycle',
                                dedup=f'member:{event_update.update_id}' if event_update is not None else None)
    elif status == 'member':
        await mark_user_unblocked(db, user_id)
        if config is None or user_id not in config.admin_ids:
            await record_action(db, user_id, 'unblock', kind='lifecycle',
                                dedup=f'member:{event_update.update_id}' if event_update is not None else None)


@router.chat_join_request()
async def join_request(request, bot: Bot, db: Database, access: AccessManager, config: Config | None = None,
                       event_update: Update | None = None, welcome_delivery: WelcomeDelivery | None = None):
    update_id = event_update.update_id if event_update is not None else None
    moved = None
    admin_request = bool(config and request.from_user.id in config.admin_ids)

    async def greet_product():
        nonlocal moved
        moved = await access.moved_purchase_for_request(request)
        if moved or admin_request:
            if moved:
                text = '🔄 Канал обновился. Новый вход уже в твоих доступах.'
                button = cb('🔓 Открыть доступ', f"access_card:{moved['id']}")
            else:
                text = '👁 Для проверки автоматического входа используй аккаунт с действующим доступом к этому товару.'
                button = cb('📦 Товары', 'adm:tariffs')
            try:
                await bot.send_message(request.user_chat_id, text, reply_markup=kb((button,)), request_timeout=5)
            except (TelegramAPIError, TimeoutError):
                logger.info('Could not send join guidance for channel %s', request.chat.id)
            return
        await greet_request(bot, db, request, paid_channel=True, update_id=update_id, delivery=welcome_delivery)

    result = await access.on_join_request(request, greet=greet_product)
    if result == 'unhandled':
        await greet_request(bot, db, request, update_id=update_id, delivery=welcome_delivery)
    elif config and not moved and (result == 'approved' or not admin_request):
        await access.report_wrong_channel(bot, request, config.admin_ids, approved=result == 'approved')


@router.message(Command('cancel'))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer('Действие отменено.')


# --- Catalog ---

async def render_home(target: Message | CallbackQuery, db: Database, config: Config, *,
                      section_key: str = 'welcome_back', preview_markup=None):
    user = target.from_user
    message = target.message if isinstance(target, CallbackQuery) else target
    settings = await project_menu_settings(db, user.id)
    row = await rendered_section(db, section_key, name=user.full_name)
    if not row.get('media_id'):
        other_key = 'welcome' if section_key == 'welcome_back' else 'welcome_back'
        other = await db.setting(other_key) or {}
        row.update(media_id=other.get('media_id', ''), media_type=other.get('media_type', ''))
    account_buttons = [cb('👤 Профиль', 'profile')]
    if settings['show_help']:
        account_buttons.append(cb('💬 Помощь', 'help_menu'))
    project_buttons = (cb('💎 О клубе', 'info'), cb('📊 Статистика', 'stats'))
    archive_buttons = (cb('📱 Посмотреть архивы', 'catalog', style='primary'),)
    reviews_row = (cb('⭐ Отзывы', 'contact:reviews'),) if await _reviews_available(db) else ()
    extra_rows = []
    if await db.read("SELECT 1 FROM partners WHERE user_id=? AND status='active'", (user.id,)):
        extra_rows.append((cb('📊 Кабинет партнёра', 'prt:home', style='success'),))
    if user.id in config.admin_ids:
        extra_rows.append((cb('🛡 Панель управления', 'adm:home'),))
    heading = esc(settings['project_name'] or DEFAULT_PROJECT_NAME)
    intro, separator, last_line = row['value'].rpartition('\n\n')
    if separator and last_line.startswith('👇') and '\n' not in last_line:
        body = rich_paragraphs(intro) + f'<blockquote>{last_line}</blockquote>'
    else:
        body = rich_paragraphs(row['value'])
    row['rich_html'] = f'<h2>{heading}</h2>' + body
    row['edit_rich'] = isinstance(target, CallbackQuery)
    if preview_markup is not None:
        await send_section(message, row, preview_markup)
        return
    if storefront_layout_for(user.id) == INLINE_LAYOUT:
        info, stats = project_buttons
        await send_section(message, row, kb(archive_buttons, account_buttons, (*reviews_row, info),
                                           (stats,), *extra_rows))
        await record_layout_exposure(db, user.id)
        await _track_view(db, target, "home")
        return
    if reviews_row:
        extra_rows.insert(0, reviews_row)
    rich_project_buttons = tuple(button.model_copy(update={'style': 'link'}) for button in project_buttons)
    await send_section(
        message, row, kb(archive_buttons, account_buttons, project_buttons, *extra_rows),
        rich_markup=kb(archive_buttons, account_buttons, rich_project_buttons, *extra_rows),
    )
    await record_layout_exposure(db, user.id)
    await _track_view(db, target, "home")


@router.message(Command('menu'))
@router.message(F.text == MENU_HOME)
async def menu_message(message: Message, db: Database, config: Config):
    await db.register(message.from_user.id, message.from_user.username or '', message.from_user.full_name)
    await refresh_project_menu(message, db, message.from_user.id)
    await render_home(message, db, config)


@router.callback_query(F.data == 'home')
async def menu_callback(call: CallbackQuery, db: Database, config: Config):
    await call.answer()
    await render_home(call, db, config)


async def _render_upgrade_note(db: Database, section: str, text: str) -> str:
    enabled, fixed_rub = await upgrade_settings(db)
    if enabled and not fixed_rub:
        return text
    catalog_prefix = '💡 При переходе на «ВСЁ СРАЗУ»'
    help_prefix = '• <b>Можно ли обновиться до «Всё сразу» с доплатой?</b>'
    prefix = catalog_prefix if section == 'catalog' else help_prefix
    for paragraph in DEFAULT_SETTINGS[section].split('\n\n'):
        if paragraph.startswith(prefix):
            if not enabled:
                return text.replace(paragraph + '\n\n', '')
            replacement = 'После покупки подходящего раздела предложение с доплатой появится в «Моих доступах».'
            if section == 'help':
                replacement = f'{help_prefix}\n{replacement}'
            else:
                replacement = f'💡 {replacement}'
            return text.replace(paragraph, replacement)
    return text


async def show_catalog(target: Message | CallbackQuery, shop: Shop, db: Database, page: int = 0, *,
                       preview_markup=None):
    tariffs = await shop.catalogs()
    catalog_order = (await db.setting('catalog_order') or {}).get('value', '')
    tariffs = order_catalog_tariffs(tariffs, catalog_order)
    order_signature = ','.join(str(t['id']) for t in tariffs)
    promo = await shop.user_promo(target.from_user.id) if tariffs else None
    page_size = CATALOG_PAGE_SIZE
    page = min(page, max(0, (len(tariffs) - 1) // page_size))
    page_items = tariffs[page * page_size:(page + 1) * page_size]
    rows = []
    for t in page_items:
        raw_title = t['title']
        tier_kind = tariff_tier_kind(raw_title, t.get('tier', ''))
        tiktok = is_tiktok_archive(t)
        style = 'primary' if tier_kind == 'ultra' else 'success' if tiktok else None
        title = short_tariff_name(raw_title, max_len=38)
        if tiktok:
            title = f'🔥 {title}'
        rows.append([cb(title, f"tariff:{t['id']}", style=style)])
    navigation = []
    if page:
        navigation.append(cb('◀️ Предыдущие', f'catalog:{page - 1}'))
    if (page + 1) * page_size < len(tariffs):
        navigation.append(cb('Следующие ▶️', f'catalog:{page + 1}'))
    if navigation:
        rows.append(navigation)
    if tariffs and not promo:
        quick_promo, quick_cb, _ = await available_quick_promo(db, target.from_user.id)
        if quick_promo:
            rows.append([cb(
                f"🎁 Применить скидку {promo_discount_label(quick_promo)}",
                quick_cb,
                style='success',
            )])
    if tariffs and hasattr(shop, 'upgrade_offers'):
        rows.extend(await paying_perk_rows(shop, db, target.from_user.id, open_card=True))
    if tariffs and preview_markup is None:
        trust_row = [cb('💬 Помощь', 'help_menu'), cb('💎 О клубе', 'info')] if await help_visible(db) else [cb('💎 О клубе', 'info')]
        rows.append(trust_row)
    if tariffs and preview_markup is None and await _reviews_available(db):
        rows.append((cb('⭐ Отзывы участников', 'contact:reviews:catalog'),))
    row = await rendered_section(db, 'catalog', name=target.from_user.full_name)
    row['value'] = await _render_upgrade_note(db, 'catalog', row['value'])
    if not tariffs:
        row['value'] = 'Каталог временно пуст. Новые товары появятся здесь после публикации.'
    elif promo:
        rem = remaining_time_label(promo.get('expires_at'))
        rem_note = f' (действует ещё {rem})' if rem else ''
        promo_note = (
            f"🎫 <b>Скидка {promo_discount_label(promo)} активна</b>{rem_note}\n"
            f"Код <code>{esc(promo['code'])}</code> · итоговая цена в карточке товара"
        )
        row['value'] = f"{row['value']}\n\n<blockquote>{promo_note}</blockquote>"
    heading, body = rich_section_heading(row['value'], '✨ Каталог')
    row['rich_html'] = heading + rich_paragraphs(body)
    if navigation:
        row['rich_html'] += f'<footer>Страница {page + 1} из {(len(tariffs) + page_size - 1) // page_size}</footer>'
    row['edit_rich'] = isinstance(target, CallbackQuery)
    msg = target.message if hasattr(target, 'message') else target
    markup = preview_markup or (kb(*rows) if rows else None)
    if markup is None and storefront_layout_for(target.from_user.id) == INLINE_LAYOUT:
        markup = kb((cb('‹ Главное меню', 'home'),))
    rich_markup = kb(*rows, (cb('‹ Назад', 'home'),)) if preview_markup is None else None
    await send_section(msg, row, markup, fallback='Каталог временно пуст.', rich_markup=rich_markup)
    await _track_view(db, target, 'catalog', skip=preview_markup is not None, page=page)
    if (preview_markup is None and tracking_enabled.get() and page_items
            and not getattr(target.from_user, 'is_bot', False)):
        await record_catalog_impressions(
            db,
            target.from_user.id,
            page_items,
            page=page,
            order_signature=order_signature,
            layout=storefront_layout_for(target.from_user.id),
            price_displayed=False,
        )


@router.message(F.text.in_({MENU_CATALOG, MENU_LEGACY_CATALOG, '◈ Каталог', 'Каталог', '🔐 Доступ к контенту'}))
async def catalog_message(message: Message, shop: Shop, db: Database):
    await db.register(message.from_user.id, message.from_user.username or '', message.from_user.full_name)
    await show_catalog(message, shop, db)


@router.callback_query(F.data == 'catalog')
@router.callback_query(F.data.regexp(r'^catalog:[0-9]{1,8}$'))
async def catalog_callback(call: CallbackQuery, shop: Shop, db: Database):
    await call.answer()
    await show_catalog(call, shop, db, int(call.data.partition(':')[2] or 0))


# --- Tariff Card & Payment Selection ---

async def _track_view(db: Database, target_or_user, screen_key: str, tariff_id: int = 0, *,
                      skip: bool = False, **metadata) -> None:
    if skip or not tracking_enabled.get():
        return
    user = getattr(target_or_user, 'from_user', target_or_user)
    uid = getattr(user, 'id', None)
    if uid and not getattr(user, 'is_bot', False):
        try:
            await record_screen_view(db, uid, screen_key, tariff_id, **metadata)
        except Exception as exc:
            logger.warning('Screen analytics failed: %s', type(exc).__name__)


async def _record_tariff_interest(db: Database, user_id: int, tariff_id: int):
    timestamp = now()
    await db.execute(
        """UPDATE users SET last_viewed_tariff_id=?, last_viewed_at=?,
               view_reminder_sent=CASE
                   WHEN COALESCE(julianday(view_reminder_sent_at), 0)<=julianday(?, '-1 day') THEN 0
                   ELSE view_reminder_sent
               END
           WHERE user_id=?""",
        (tariff_id, timestamp, timestamp, user_id),
    )


async def _render_tariff_view(call: CallbackQuery, shop: Shop, tid: int, *, is_preview: bool,
                              answer_callback: bool = True):
    t = await shop.get_tariff(tid)
    if not t or not t['active']:
        if answer_callback:
            return await call.answer('Тариф временно недоступен' if not is_preview else 'Тариф недоступен', show_alert=True)
        return await call.message.answer('Тариф временно недоступен.')
    await shop.db.register(
        call.from_user.id,
        getattr(call.from_user, 'username', None) or '',
        getattr(call.from_user, 'full_name', None) or '',
    )
    await _record_tariff_interest(shop.db, call.from_user.id, tid)

    rub, stars, code = await shop.user_price(call.from_user.id, t)
    offers = await shop.upgrade_offers(call.from_user.id)
    is_paying = await shop.is_paying_user(call.from_user.id)
    upgrade = next((item for item in offers if item['tariff']['id'] == tid), None)
    effective_upgrade = upgrade if (upgrade and upgrade['rub'] < rub) else None
    ultra_offer = next((item for item in offers if item['kind'] == 'ULTRA'), None)
    already_has_ultra_or_above = is_paying and ultra_offer is None

    async def _bundle_upsell_button():
        tier_kind = tariff_tier_kind(t['title'], t.get('tier', ''))
        if tier_kind != '' or t['rub'] >= 1000 or already_has_ultra_or_above:
            return None, False
        ultra = next(
            (u for u in await shop.catalogs()
             if u['id'] != tid and tariff_tier_kind(u['title'], u.get('tier', '')) == 'ultra'
             and tariff_is_available(u)),
            None,
        )
        if not ultra:
            return None, False
        name = button_tariff_name(ultra['title'], 'Комплект', max_len=22)
        if re.match(r'^ВС[ЕЁ] СРАЗУ\b', name, re.IGNORECASE):
            name = 'ВСЁ СРАЗУ'
        bundle_rub, _, _ = await shop.user_price(call.from_user.id, ultra)
        has_buyer_upgrade = bool(ultra_offer and ultra_offer['tariff']['id'] == ultra['id'])
        if has_buyer_upgrade:
            bundle_rub = min(bundle_rub, ultra_offer['rub'])
        difference = bundle_rub - rub
        if difference < 0:
            return cb(f'🔥 {name} за {fmt_rub(bundle_rub)} ₽ (выгоднее)', f"tariff:{ultra['id']}"), has_buyer_upgrade
        if difference == 0:
            return cb(f'🔥 {name} за {fmt_rub(bundle_rub)} ₽ · та же цена', f"tariff:{ultra['id']}"), has_buyer_upgrade
        return cb(f'👑 {name} · +{fmt_rub(difference)} ₽', f"tariff:{ultra['id']}"), False

    available = tariff_is_available(t)
    owned = await shop.purchase_block(call.from_user.id, tid) if available else ''
    has_preview = not is_preview and has_tariff_preview(t)
    rows = []
    if owned:
        rows.append((cb('🔓 Мои доступы', 'accesses', style='primary'),))
    elif available and effective_upgrade:
        rows.append((cb('⚡ Оформить апгрейд', f"up_pay_options:{t['id']}", style='success'),))
    elif available:
        rows.append((cb('💳 Получить доступ', f"pay_options:{t['id']}", style='success'),))
        upsell_btn, upsell_cheaper_upgrade = await _bundle_upsell_button()
        if not is_preview and not code and rub:
            quick_promo, _, _ = await available_quick_promo(shop.db, call.from_user.id)
            if quick_promo:
                disc_rub, _ = price_with_promo(
                    rub, t['stars'], quick_promo['discount'], int(quick_promo.get('discount_percent') or 0),
                )
                if disc_rub < rub:
                    rows.append((cb(
                        f"🎁 Применить скидку {promo_discount_label(quick_promo)}",
                        f"claim_tariff:{t['id']}:{quick_promo['code']}",
                    ),))
        if has_preview:
            preview_row = (cb('👀 Что внутри', f"preview:{t['id']}", style='primary'),)
            if upsell_btn and upsell_cheaper_upgrade:
                rows.insert(1, (upsell_btn,))
                rows.append(preview_row)
            else:
                rows.append(preview_row)
                if upsell_btn:
                    rows.append((upsell_btn,))
        elif upsell_btn:
            rows.insert(1, (upsell_btn,))
    if has_preview and (owned or not available or effective_upgrade):
        rows.append((cb('👀 Что внутри', f"preview:{t['id']}", style='primary'),))
    back_cb = f"tariff:{t['id']}" if is_preview else 'catalog'
    rows.append((cb('‹ К карточке' if is_preview else '‹ К каталогу', back_cb),))
    if answer_callback:
        await call.answer()
    section = tariff_section(t, stars, details=is_preview, rub=rub, promo=code, upgrade=effective_upgrade,
                             project_name=await shop.db.project_name(),
                             separate_rub=await shop.ultra_separate_price(t),
                             inline=storefront_layout_for(call.from_user.id) == INLINE_LAYOUT)
    if owned or not available:
        note = owned or 'Оформление доступа к этому разделу пока недоступно.'
        section['value'] += f'\n\n{note}'
        section['rich_html'] += rich_paragraphs(note)
    await send_section(call.message, section, markup=kb(*rows))
    await _track_view(shop.db, call, 'preview' if is_preview else 'tariff', tid,
                      rub=effective_upgrade['rub'] if effective_upgrade else rub,
                      stars=effective_upgrade['stars'] if effective_upgrade else stars)


@router.callback_query(F.data.regexp(r'^tariff:[0-9]{1,16}$'))
async def tariff_card(call: CallbackQuery, shop: Shop):
    tid = int(call.data.split(':')[1])
    await _render_tariff_view(call, shop, tid, is_preview=False)


@router.callback_query(F.data.regexp(r'^preview:[0-9]{1,16}$'))
async def tariff_preview(call: CallbackQuery, shop: Shop):
    tid = int(call.data.split(':')[1])
    await _render_tariff_view(call, shop, tid, is_preview=True)


async def _stars_invoice_for_order(bot: Bot, shop: Shop, db: Database, order: dict, *,
                                   stars_receivers=None, config: Config | None = None) -> tuple[str | None, dict]:
    """Reuse or create a Telegram Stars invoice link without sending a separate invoice post."""
    if order['payment_url']:
        return order['payment_url'], order
    try:
        if channels := json.loads(order['channels']):
            await validate_sale_channels(bot, channels)
    except ChannelCheckUnavailable:
        raise
    except ShopError as exc:
        await db.execute(
            """UPDATE orders SET status='failed',invoice_failure_at=?,invoice_rejected_at=?,invoice_failure_kind='rejected'
               WHERE id=? AND status='pending'
               AND checkout_id='' AND invoice_sending_at IS NULL AND invoice_sent_at IS NULL""",
            (now(), now(), order['id']),
        )
        from .alerts import fire_ops_alert
        await fire_ops_alert(
            bot, db, config, f"channel_check:{order.get('tariff_id') or 0}:{order['provider']}",
            f'⚠️ <b>Отклонён счёт (проблема с каналом)</b>\n'
            f'Тариф: {esc(str(order.get("title") or "")[:60])} (#{order.get("tariff_id")})\n'
            f'Заказ: <code>{order["id"][:8]}</code> · {order["provider"]}\n'
            f'Причина: {esc(str(exc)[:220])}',
        )
        raise
    payment_bot_id = int(order.get('payment_bot_id') or 0)
    invoice_bot = bot
    if payment_bot_id != 0:
        if stars_receivers is None:
            raise ShopError('Сервис оплаты временно недоступен. Попробуй позже или открой /paysupport.')
        try:
            invoice_bot = await stars_receivers.get_bot(payment_bot_id)
        except Exception as exc:
            logger.error('Could not resolve Stars receiver %s for order %s: %s',
                         payment_bot_id, order['id'], type(exc).__name__)
            from .alerts import fire_ops_alert
            await fire_ops_alert(
                bot, db, config, f'stars:receiver:{payment_bot_id}',
                f'⚠️ <b>Касса Stars недоступна</b>\n'
                f'Касса: <code>{payment_bot_id}</code>\n'
                f'Заказ: <code>{order["id"][:8]}</code>\n'
                f'Проверь раздел «Платежи → Telegram Stars».',
            )
            raise ShopError('Сервис оплаты временно недоступен. Попробуй позже или открой /paysupport.') from None
    if not await shop.claim_invoice(order['id']):
        for _ in range(3):
            await asyncio.sleep(0.15)
            latest = await shop.order(order['id'])
            if latest and latest['payment_url']:
                return latest['payment_url'], latest
        return None, order
    term_label = duration(order['duration_days'])
    try:
        invoice_url = await invoice_bot.create_invoice_link(
            title=(order['title'][:32].strip() or 'Доступ'),
            description=f"{order['title']} · {term_label}. Разовая оплата."[:255],
            payload=order['id'],
            currency='XTR',
            provider_token='',
            prices=[LabeledPrice(label='Доступ', amount=order['amount_stars'])],
            request_timeout=10,
        )
    except Exception as exc:
        await shop.release_invoice_claim(order['id'])
        failure_kind = 'rejected' if isinstance(exc, TelegramBadRequest) else 'uncertain'
        await record_invoice_failure(db, order['id'], failure_kind)
        from .alerts import fire_ops_alert
        await fire_ops_alert(
            bot, db, config, f"invoice_{failure_kind}:stars:{order.get('tariff_id') or 0}",
            f'⚠️ <b>Сбой создания счёта Stars ({failure_kind})</b>\n'
            f'Тариф: {esc(str(order.get("title") or "")[:60])} (#{order.get("tariff_id")})\n'
            f'Заказ: <code>{order["id"][:8]}</code>\n'
            f'Ошибка: {esc(type(exc).__name__)}: {esc(str(exc)[:180])}',
        )
        raise
    await shop.mark_invoice_sent(order['id'], invoice_url)
    return invoice_url, order


async def _stream_checkout_draft(message: Message, heading: str, facts: str) -> bool:
    if not isinstance(message, Message) or message.bot is None or message.chat.type != 'private':
        return False
    if message.business_connection_id or storefront_layout_for(message.chat.id) == INLINE_LAYOUT:
        return False

    draft_id = randbelow(2**31 - 1) + 1
    shown = False
    for partial in (heading, heading + facts):
        if shown:
            await asyncio.sleep(0.25)
        try:
            accepted = await message.bot.send_rich_message_draft(
                chat_id=message.chat.id,
                message_thread_id=message.message_thread_id if message.is_topic_message else None,
                draft_id=draft_id, rich_message=InputRichMessage(html=partial), request_timeout=1,
            )
        except (TelegramAPIError, TimeoutError):
            break
        if not accepted:
            break
        shown = True
    return shown


def _checkout_body(heading: str, title: str, facts: list[tuple[str, str]], note: str) -> tuple[str, str, str]:
    title = esc(title)
    text = f"<b>{heading}</b>\n{title}\n\n" + '\n'.join(
        f'{label} · <b>{esc(value)}</b>' for label, value in facts
    ) + f'\n\n<i>{esc(note)}</i>'
    intro = f'<h2>{heading}</h2><p><b>{title}</b></p>'
    return text, intro, rich_table(facts)


async def _send_checkout_screen(target_msg: Message, db: Database, order: dict, invoice_url: str, *,
                                title: str, crypto_cb: str, back_cb: str,
                                credit_rub: int = 0, fixed_upgrade: bool = False,
                                payments: Payments | None = None, preview_markup=None):
    stars = order['amount_stars']
    rub = order['amount_rub']
    code = order['promo_code']
    has_crypto = bool(payments and payments.crypto_enabled and rub)
    is_micro = order.get('order_kind') == 'micro_offer'
    min_bank_rub = getattr(payments, 'bank_min_rub', 1) if payments else 1
    max_bank_rub = getattr(payments, 'bank_max_rub', None)
    bank_provider = (payments.bank_checkout_provider
                     if payments and not is_micro and rub >= min_bank_rub
                     and (max_bank_rub is None or rub <= max_bank_rub) else None)
    price = f'{fmt_rub(stars)} Stars' if invoice_url or preview_markup is not None else ''
    if bank_provider or has_crypto:
        price += (' или ' if price else '') + f'{fmt_rub(rub)} ₽'
    facts = [('Срок доступа', duration_phrase(order['duration_days'])), ('К оплате', price)]
    if credit_rub:
        facts.append(('Скидка после покупки' if fixed_upgrade else 'Зачтено', f'{fmt_rub(credit_rub)} ₽'))
    elif code:
        promo_row = await db.read('SELECT expires_at FROM promos WHERE code=?', (code,))
        remaining = remaining_time_label((promo_row or {}).get('expires_at'))
        promo_value = f'{code} · ещё {remaining}' if remaining else code
        facts.append(('Промокод', promo_value))

    has_delivery = any(order.get(key) not in (None, '', '[]') for key in ('channels', 'delivery_urls'))
    delivery = 'Ссылка появится в «Моих доступах»' if has_delivery else 'Заказ появится в «Моих покупках»'
    note = f'Разовая оплата. {delivery}.'
    text, intro, table = _checkout_body('Оплата доступа', title, facts, note)
    rows = []
    if bank_provider:
        prefix = 'up_ext_pay' if order['order_kind'] == 'upgrade' else 'ext_pay'
        rows.append((cb(f'💳 Карта РФ / СБП · {fmt_rub(rub)} ₽',
                        f"{prefix}:{bank_provider}:{order['tariff_id']}", style='primary'),))
    if invoice_url:
        rows.append((link(f'⭐ Оплатить {fmt_rub(stars)} Stars', invoice_url, style='success'),))
    if has_crypto:
        rows.append((cb(f'💎 Оплатить через CryptoBot · {fmt_rub(rub)} ₽', crypto_cb),))

    if not code and not credit_rub and order.get('order_kind') == 'tariff' and order.get('tariff_id') and rub:
        quick_promo, _, _ = await available_quick_promo(db, order['user_id'])
        if quick_promo:
            disc_rub, disc_stars = price_with_promo(
                rub, stars, quick_promo['discount'], int(quick_promo.get('discount_percent') or 0),
            )
            if (invoice_url and disc_stars < stars) or ((bank_provider or has_crypto) and disc_rub < rub):
                rows.append((cb(
                    f"🎁 Применить скидку {promo_discount_label(quick_promo)}",
                    f"claim_pay:{order['tariff_id']}:{quick_promo['code']}",
                ),))

    back_label = ('‹ К каталогу' if is_micro else '‹ К карточке' if back_cb.startswith('tariff:') else '‹ К доступам')
    rows.append((cb(back_label, back_cb),))
    section = await db.setting('payment') or {}
    draft_shown = preview_markup is None and await _stream_checkout_draft(target_msg, intro, table)
    section['value'] = text
    note_tag = 'blockquote' if storefront_layout_for(order.get('user_id')) == INLINE_LAYOUT else 'footer'
    section['rich_html'] = intro + table + f'<{note_tag}>{esc(note)}</{note_tag}>'
    section['edit_rich'] = not draft_shown
    await send_section(target_msg, section, markup=preview_markup or kb(*rows))
    if preview_markup is None:
        if invoice_url:
            await record_invoice_shown(db, order['id'])
        if order.get('user_id') and order.get('tariff_id') and tracking_enabled.get():
            try:
                await record_screen_view(db, order['user_id'], 'checkout', order['tariff_id'],
                                         order_id=order.get('id',''), provider='stars' if invoice_url else '',
                                         rub=order['amount_rub'] if bank_provider or has_crypto else None,
                                         stars=order['amount_stars'] if invoice_url else None, journey_only=not bool(invoice_url))
            except Exception as exc:
                logger.warning('Checkout analytics failed: %s', type(exc).__name__)


async def _configured_support_url(db: Database) -> str:
    if not await contacts_visible(db):
        return ''
    support_url = (await db.setting('support_url') or {}).get('value', '').strip()
    return support_url if is_https_url(support_url) else ''


def _has_external_checkout(payments, rub: int) -> bool:
    if not payments or rub <= 0:
        return False
    return bool(payments.crypto_enabled or (payments.bank_checkout_provider
        and rub>=getattr(payments,'bank_min_rub',1)
        and (getattr(payments,'bank_max_rub',None) is None or rub<=payments.bank_max_rub)))


def _checkout_quote(uid,tariff,rub,stars,code,*,kind='tariff'):
    # Display only: no phantom external order is created until a provider is chosen.
    channels,urls=tariff_delivery(tariff)
    return dict(id='',user_id=uid,tariff_id=tariff['id'],title=tariff['title'],amount_rub=rub,
                amount_stars=stars,promo_code=code,duration_days=tariff['duration_days'] if kind=='tariff' else 0,
                channels=json.dumps(channels),delivery_urls=json.dumps(urls),order_kind=kind)


async def _open_pay_options(call: CallbackQuery, bot: Bot, shop: Shop, db: Database, tariff_id: int, *,
                            payments: Payments | None = None, config: Config | None = None,
                            toast: str | None = None, stars_receivers=None):
    tariff = await shop.get_tariff(tariff_id)
    if not tariff or not tariff['active'] or not (tariff['channel_ids'] or tariff['delivery_urls'] != '[]' or tariff.get('allow_no_channel')):
        return await call.answer('Товар пока недоступен. Напиши в поддержку.', show_alert=True)
    await db.register(
        call.from_user.id,
        getattr(call.from_user, 'username', None) or '',
        getattr(call.from_user, 'full_name', '') or '',
    )
    try:
        order = await shop.create_order(call.from_user.id, tariff_id, 'stars')
        await attribute_campaign_order(db, order['id'])
        invoice_url, order = await _stars_invoice_for_order(
            bot, shop, db, order, stars_receivers=stars_receivers, config=config,
        )
    except StarsUnavailable as exc:
        # Retain the owner alert (deduplicated) and still keep independent payment methods reachable.
        if config is not None and 'Приём Telegram Stars временно недоступен' in str(exc):
            from .alerts import fire_ops_alert
            await fire_ops_alert(
                bot, db, config, 'stars:no_receiver',
                '⚠️ <b>Нет доступной кассы Telegram Stars</b>\n'
                'Покупатель не смог создать счёт Stars. Проверь статус и дневные лимиты в «Платежи → Telegram Stars».',
            )
        rub,stars,code=await shop.user_price(call.from_user.id,tariff)
        if not _has_external_checkout(payments,rub):
            await record_action(db,call.from_user.id,'checkout_unavailable',kind='lifecycle',tariff_id=tariff_id,provider='stars')
            return await call.answer(str(exc)[:195],show_alert=True)
        order=_checkout_quote(call.from_user.id,tariff,rub,stars,code)
        invoice_url=''
        await record_action(db,call.from_user.id,'checkout_unavailable',kind='lifecycle',tariff_id=tariff_id,provider='stars')
    except ShopError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    except Exception:
        logger.exception('Invoice link generation failed')
        return await call.answer('Сервис временно недоступен. Попробуй позже или открой /paysupport.', show_alert=True)
    if not invoice_url and not _has_external_checkout(payments,order['amount_rub']):
        return await call.answer('Счёт уже формируется. Попробуй ещё раз через секунду.', show_alert=True)

    await _record_tariff_interest(db, call.from_user.id, tariff_id)
    await call.answer(toast) if toast else await call.answer()
    await _send_checkout_screen(
        call.message, db, order, invoice_url, title=tariff['title'],
        crypto_cb=f'ext_pay:cryptopay:{tariff_id}', back_cb=f'tariff:{tariff_id}',
        payments=payments,
    )


@router.callback_query(F.data.regexp(r'^pay_options:[0-9]{1,16}$'))
async def pay_options(call: CallbackQuery, bot: Bot, shop: Shop, db: Database,
                      payments: Payments | None = None, config: Config | None = None,
                      stars_receivers=None):
    tariff_id = int(call.data.split(':')[1])
    await _open_pay_options(call, bot, shop, db, tariff_id, payments=payments, config=config,
                            stars_receivers=stars_receivers)


@router.callback_query(F.data.regexp(r'^up_pay_options:[0-9]{1,16}$'))
async def upgrade_pay_options(call: CallbackQuery, bot: Bot, shop: Shop, db: Database,
                              payments: Payments | None = None, config: Config | None = None,
                              stars_receivers=None):
    tariff_id = int(call.data.split(':')[1])
    await db.register(
        call.from_user.id,
        getattr(call.from_user, 'username', None) or '',
        getattr(call.from_user, 'full_name', '') or '',
    )
    offers = await shop.upgrade_offers(call.from_user.id)
    offer = next((item for item in offers if item['tariff']['id'] == tariff_id), None)
    if not offer:
        return await call.answer('Персональное предложение апгрейда больше недоступно.', show_alert=True)
    try:
        order = await shop.create_upgrade_order(call.from_user.id, tariff_id, 'stars')
        await attribute_campaign_order(db, order['id'])
        invoice_url, order = await _stars_invoice_for_order(
            bot, shop, db, order, stars_receivers=stars_receivers, config=config,
        )
    except StarsUnavailable as exc:
        if config is not None:
            from .alerts import fire_ops_alert
            await fire_ops_alert(
                bot, db, config, 'stars:no_receiver',
                '⚠️ <b>Нет доступной кассы Telegram Stars</b>\n'
                'Покупатель не смог создать счёт апгрейда Stars. Проверь статус и лимиты в «Платежи → Telegram Stars».',
            )
        rub,stars=offer['rub'],offer['stars']
        if not _has_external_checkout(payments,rub):
            return await call.answer(str(exc)[:195],show_alert=True)
        order=_checkout_quote(call.from_user.id,offer['tariff'],rub,stars,'',kind='upgrade')
        invoice_url=''
        await record_action(db,call.from_user.id,'checkout_unavailable',kind='lifecycle',tariff_id=tariff_id,provider='stars')
    except ShopError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    except Exception:
        logger.exception('Upgrade invoice generation failed')
        return await call.answer('Сервис временно недоступен. Попробуй позже или открой /paysupport.', show_alert=True)
    if not invoice_url and not _has_external_checkout(payments,order['amount_rub']):
        return await call.answer('Счёт уже формируется. Попробуй ещё раз через секунду.', show_alert=True)

    await call.answer()
    await _send_checkout_screen(
        call.message, db, order, invoice_url, title=order['title'],
        crypto_cb=f'up_ext_pay:cryptopay:{tariff_id}', back_cb='accesses',
        credit_rub=offer['tariff']['rub'] - order['amount_rub'],
        fixed_upgrade=offer.get('fixed_price', False), payments=payments,
    )


async def _reusable_external_invoice(db: Database, user_id: int, *, provider: str, rub: int,
                                     channels: list[int], urls: list[str], tariff_id: int | None = None,
                                     duration_days: int = 0, promo_code: str = '',
                                     order_kind: str = 'tariff', retry_creation: bool = False) -> dict | None:
    """Reuse an open invoice or a repeatable provider request with unchanged terms."""
    rows = await db.read(
        """SELECT * FROM orders
           WHERE user_id=? AND tariff_id=? AND order_kind=? AND provider=? AND status='pending'
             AND amount_rub=? AND promo_code=? AND duration_days=?
             AND refund_requested_at IS NULL AND expires_at>?
             AND ((external_id!='' AND payment_url!='')
                  OR ((? OR provider='2328') AND external_id='' AND invoice_sending_at IS NOT NULL))
           ORDER BY created_at DESC, rowid DESC""",
        (user_id, tariff_id, order_kind, provider, rub, promo_code, duration_days, now(), retry_creation),
        many=True,
    )
    for row in rows:
        if (json.loads(row['channels']) == channels
                and json.loads(row['delivery_urls']) == urls):
            return row
    return None


async def _issue_external_order(payments: Payments, order: dict, *, notify_creating=None,
                                bot: Bot | None = None, config: Config | None = None) -> tuple[dict, str]:
    await attribute_campaign_order(payments.shop.db, order['id'])
    if notify_creating is not None and not (order.get('external_id') and order.get('payment_url')):
        await notify_creating()
    try:
        _, pay_url = await payments.create_external(order)
    except ShopError:
        raise
    except Exception as exc:
        rejected = isinstance(exc, GatewayError) and not isinstance(exc, GatewayUnavailable)
        failure_kind = 'rejected' if rejected else 'uncertain'
        await record_invoice_failure(payments.shop.db, order['id'], failure_kind)
        if bot is not None and config is not None:
            from .alerts import fire_ops_alert
            await fire_ops_alert(
                bot, payments.shop.db, config, f"invoice_{failure_kind}:{order['provider']}",
                f"⚠️ <b>Сбой создания счёта ({order['provider']} · {failure_kind})</b>\n"
                f"Тариф: {esc(str(order.get('title') or '')[:60])} (#{order.get('tariff_id')})\n"
                f"Заказ: <code>{order['id'][:8]}</code>\n"
                f"Ошибка: {esc(type(exc).__name__)}: {esc(str(exc)[:180])}",
            )
        raise
    return await payments.shop.order(order['id']) or order, pay_url


def _ensure_bank_amount(payments: Payments, provider: str, rub: int) -> None:
    if provider != payments.bank_checkout_provider:
        return
    min_rub = getattr(payments, 'bank_min_rub', 1)
    max_rub = getattr(payments, 'bank_max_rub', None)
    if rub < min_rub:
        raise ShopError(f'Минимальная сумма оплаты картой / СБП — {min_rub} ₽. Выбери другой способ.')
    if max_rub is not None and rub > max_rub:
        raise ShopError(f'Максимальная сумма оплаты картой / СБП — {max_rub} ₽. Выбери другой способ.')


async def _send_external_invoice_card(call: CallbackQuery, db: Database, payments: Payments, *,
                                      provider: str, back_cb: str, resolve_order):
    is_bank = provider == payments.bank_checkout_provider
    is_merchant = provider == 'merchant001'
    if not is_bank and (provider != 'cryptopay' or not payments.crypto_enabled):
        return await call.answer('Этот способ оплаты недоступен. Открой товар заново.', show_alert=True)

    await db.register(
        call.from_user.id,
        getattr(call.from_user, 'username', None) or '',
        getattr(call.from_user, 'full_name', '') or '',
    )
    answered = False
    wait_msg = None

    async def notify_creating():
        nonlocal answered, wait_msg
        if not is_bank or wait_msg is not None:
            return
        if not answered:
            answered = True
            try:
                await call.answer()
            except (TelegramAPIError, TimeoutError):
                pass
        if isinstance(call.message, Message):
            try:
                wait_msg = await call.message.answer('⏳ Подождите, формируем счёт…', request_timeout=3)
            except (TelegramAPIError, TimeoutError):
                wait_msg = None

    async def remove_wait_msg():
        nonlocal wait_msg
        if wait_msg is not None and hasattr(wait_msg, 'delete'):
            try:
                await wait_msg.delete()
            except (TelegramAPIError, TimeoutError):
                pass
        wait_msg = None

    async def reply_error(message: str):
        await remove_wait_msg()
        if not answered:
            return await call.answer(message[:195], show_alert=True)
        if isinstance(call.message, Message):
            retry_markup = kb((cb('◀️ К способам оплаты', back_cb, style='primary'),)) if back_cb else None
            await call.message.answer(message, reply_markup=retry_markup)

    try:
        lock = payments.checkout_locks.setdefault(call.from_user.id, asyncio.Lock())
        async with lock:
            order, pay_url = await resolve_order(notify_creating)
    except ShopError as exc:
        logger.warning('External checkout rejected (%s, user=%s): %s', provider, call.from_user.id, exc)
        return await reply_error(str(exc))
    except Exception as exc:
        logger.warning('External invoice creation failed (%s): %s', provider, type(exc).__name__)
        if is_merchant and isinstance(exc, (GatewayUnavailable, ClientError, TimeoutError)):
            return await reply_error('Счёт ещё формируется. Попробуй снова выбрать оплату картой / СБП чуть позже.')
        return await reply_error('Не удалось создать счёт. Выбери другой способ оплаты или напиши в поддержку.')

    if not answered:
        await call.answer()
    amount = f"{fmt_rub(order['amount_rub'])} ₽"
    method = 'Карта РФ / СБП' if is_bank else 'CryptoBot'
    facts = [('Способ оплаты', method), ('Сумма к оплате', amount)]
    if order['promo_code']:
        facts.append(('Промокод', order['promo_code']))
    remaining = remaining_time_label(order['expires_at'])
    if is_merchant:
        facts.append(('Срок оплаты', 'На странице оплаты'))
    elif remaining:
        facts.append(('Счёт действует', remaining))
    note = 'После перевода бот проверит оплату автоматически. Статус можно обновить вручную.'
    if is_merchant:
        note = 'Оплати указанную сумму одним переводом. Бот проверит оплату автоматически.'
    title = 'Счёт для оплаты' if is_bank else 'Счёт CryptoBot'
    text, intro, table = _checkout_body(title, order['title'], facts, note)
    pay_button = '💳 Открыть счёт' if is_bank else '💎 Открыть счёт в CryptoBot'
    markup = kb(
        (link(pay_button, pay_url, style='success'),),
        (cb('🔄 Проверить оплату', f"check:{order['id']}"),),
        (cb('‹ К способам оплаты', back_cb),),
    )
    try:
        draft_shown = await _stream_checkout_draft(call.message, intro, table)
        note_tag = 'blockquote' if storefront_layout_for(call.from_user.id) == INLINE_LAYOUT else 'footer'
        await send_section(call.message, {
            'value': text, 'rich_html': intro + table + f'<{note_tag}>{esc(note)}</{note_tag}>',
            'edit_rich': not draft_shown,
        }, markup=markup)
        await record_invoice_shown(db, order['id'])
        if order.get('tariff_id'):
            await _track_view(db, call, 'checkout', order['tariff_id'], order_id=order['id'],
                              provider=order['provider'], rub=order['amount_rub'], stars=None,
                              journey_screen='invoice')
    finally:
        await remove_wait_msg()


async def _check_micro_offer_duration_drift(bot: Bot, db: Database, config: Config | None, order: dict) -> None:
    tid = order.get('tariff_id')
    if not tid or config is None:
        return
    tariff = await db.read('SELECT id, duration_days FROM tariffs WHERE id=?', (tid,))
    if not tariff:
        return
    try:
        t_days = int(tariff['duration_days'])
        o_days = int(order['duration_days'])
    except (TypeError, ValueError):
        return
    if t_days != o_days:
        from .alerts import fire_ops_alert
        await fire_ops_alert(
            bot, db, config, f'micro_offer:duration_drift:{tid}',
            f'⚠️ <b>Расхождение срока микрооффера</b>\n'
            f'Тариф #{tid}: в тарифе {t_days} дн., а в ранее отправленном terms {o_days} дн.\n'
            f'Заказ: <code>{order["id"][:8]}</code> (сохранены условия отправки).',
        )


@router.callback_query(F.data.regexp(r'^micro:(?:buy|crypto):[0-9]{1,19}$'))
async def micro_checkout(call: CallbackQuery, bot: Bot, shop: Shop, db: Database,
                         payments: Payments | None = None, config: Config | None = None,
                         stars_receivers=None):
    _, method, raw_touch = call.data.split(':')
    touch = int(raw_touch)
    if not 0 < touch < 2**63:
        return await call.answer('Предложение недоступно.', show_alert=True)
    user_id = call.from_user.id
    if method == 'crypto':
        if not payments or not payments.crypto_enabled:
            return await call.answer('Оплата через CryptoBot недоступна.', show_alert=True)

        async def resolve(notify_creating=None):
            order = await shop.create_micro_order(user_id, touch, 'cryptopay')
            await _check_micro_offer_duration_drift(bot, db, config, order)
            if channels := json.loads(order['channels']):
                try:
                    await validate_sale_channels(bot, channels)
                except ChannelCheckUnavailable:
                    raise
                except ShopError as exc:
                    from .alerts import fire_ops_alert
                    await fire_ops_alert(
                        bot, db, config, f"channel_check:{order.get('tariff_id') or 0}:cryptopay",
                        f'⚠️ <b>Проблема с каналом микрооффера</b>\nЗаказ: <code>{order["id"][:8]}</code>\nПричина: {esc(str(exc)[:220])}',
                    )
                    raise
            return await _issue_external_order(payments, order, notify_creating=notify_creating, bot=bot, config=config)

        return await _send_external_invoice_card(call, db, payments, provider='cryptopay',
                                                 back_cb=f'micro:buy:{touch}', resolve_order=resolve)
    try:
        order = await shop.create_micro_order(user_id, touch, 'stars')
        await _check_micro_offer_duration_drift(bot, db, config, order)
        invoice_url, order = await _stars_invoice_for_order(
            bot, shop, db, order, stars_receivers=stars_receivers, config=config,
        )
    except StarsUnavailable as exc:
        if config is not None:
            from .alerts import fire_ops_alert
            await fire_ops_alert(
                bot, db, config, 'stars:no_receiver',
                '⚠️ <b>Нет доступной кассы Telegram Stars</b>\n'
                'Покупатель не смог открыть микрооффер Stars. Проверь статус и лимиты в «Платежи → Telegram Stars».',
            )
        return await call.answer(str(exc)[:195], show_alert=True)
    except ShopError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    except Exception:
        logger.exception('Private offer Stars checkout failed')
        return await call.answer('Не удалось открыть счёт. Попробуй чуть позже.', show_alert=True)
    if not invoice_url:
        return await call.answer('Счёт ещё формируется. Попробуй чуть позже.', show_alert=True)
    await call.answer()
    await _send_checkout_screen(call.message, db, order, invoice_url, title=order['title'],
                                crypto_cb=f'micro:crypto:{touch}', back_cb='catalog', payments=payments)


@router.callback_query(F.data.regexp(r'^ext_pay:[a-z][a-z0-9_]{0,23}:[0-9]{1,16}$'))
async def external_pay_invoice(call: CallbackQuery, bot: Bot, shop: Shop, db: Database,
                               payments: Payments, config: Config):
    _, provider, raw_tid = call.data.split(':')
    tariff_id = int(raw_tid)
    tariff = await shop.get_tariff(tariff_id)
    if not tariff or not tariff['active'] or not (tariff['channel_ids'] or tariff['delivery_urls'] != '[]' or tariff.get('allow_no_channel')):
        return await call.answer('Товар пока недоступен. Напиши в поддержку.', show_alert=True)

    async def resolve(notify_creating=None):
        if blocked := await shop.purchase_block(call.from_user.id, tariff_id):
            raise ShopError(blocked)
        channels, urls = tariff_delivery(tariff)
        if channels:
            try:
                await validate_sale_channels(bot, channels)
            except ChannelCheckUnavailable:
                raise
            except ShopError as exc:
                from .alerts import fire_ops_alert
                await fire_ops_alert(
                    bot, db, config, f'channel_check:{tariff_id}:{provider}',
                    f'⚠️ <b>Проблема с каналом при оплате</b>\n'
                    f'Тариф: {esc(str(tariff.get("title") or "")[:60])} (#{tariff_id}) · {provider}\n'
                    f'Причина: {esc(str(exc)[:220])}',
                )
                raise
        rub, _, promo_code = await shop.user_price(call.from_user.id, tariff)
        _ensure_bank_amount(payments, provider, rub)
        reused = await _reusable_external_invoice(
            db, call.from_user.id, provider=provider, rub=rub, channels=channels, urls=urls,
            tariff_id=tariff_id, duration_days=tariff['duration_days'], promo_code=promo_code, order_kind='tariff',
            retry_creation=provider in shop.retryable_invoice_providers,
        )
        order = reused or await shop.create_order(call.from_user.id, tariff_id, provider)
        return await _issue_external_order(payments, order, notify_creating=notify_creating, bot=bot, config=config)

    await _send_external_invoice_card(
        call, db, payments, provider=provider,
        back_cb=f'pay_options:{tariff_id}', resolve_order=resolve,
    )


@router.callback_query(F.data.regexp(r'^up_ext_pay:[a-z][a-z0-9_]{0,23}:[0-9]{1,16}$'))
async def upgrade_external_pay_invoice(call: CallbackQuery, bot: Bot, shop: Shop, db: Database,
                                       payments: Payments, config: Config):
    _, provider, raw_tid = call.data.split(':')
    tariff_id = int(raw_tid)

    async def resolve(notify_creating=None):
        offers = await shop.upgrade_offers(call.from_user.id)
        offer = next((item for item in offers if item['tariff']['id'] == tariff_id), None)
        if not offer:
            raise ShopError('Предложение апгрейда больше недоступно.')
        tariff = offer['tariff']
        channels, urls = tariff_delivery(tariff)
        if channels:
            try:
                await validate_sale_channels(bot, channels)
            except ChannelCheckUnavailable:
                raise
            except ShopError as exc:
                from .alerts import fire_ops_alert
                await fire_ops_alert(
                    bot, db, config, f'channel_check:{tariff_id}:{provider}',
                    f'⚠️ <b>Проблема с каналом при апгрейде</b>\n'
                    f'Тариф: {esc(str(tariff.get("title") or "")[:60])} (#{tariff_id}) · {provider}\n'
                    f'Причина: {esc(str(exc)[:220])}',
                )
                raise
        _ensure_bank_amount(payments, provider, offer['rub'])
        reused = await _reusable_external_invoice(
            db, call.from_user.id, provider=provider, rub=offer['rub'], channels=channels, urls=urls,
            tariff_id=tariff_id, duration_days=0, promo_code='', order_kind='upgrade',
            retry_creation=provider in shop.retryable_invoice_providers,
        )
        order = reused or await shop.create_upgrade_order(call.from_user.id, tariff_id, provider)
        return await _issue_external_order(payments, order, notify_creating=notify_creating, bot=bot, config=config)

    await _send_external_invoice_card(
        call, db, payments, provider=provider,
        back_cb=f'up_pay_options:{tariff_id}', resolve_order=resolve,
    )


@router.callback_query(F.data.regexp(r'^(?:up_)?ext_pay:2328:[0-9]{1,16}$'))
@router.callback_query(F.data.startswith('review:'))
@router.callback_query(F.data.startswith('pay:'))
@router.callback_query(F.data.regexp(r'^buy:[0-9]+$'))
@router.callback_query(F.data.regexp(r'^terms:[0-9]+$'))
async def old_checkout(call: CallbackQuery):
    await call.answer('Открой товар заново, чтобы перейти к оплате.', show_alert=True)


async def process_stars_pre_checkout(query: PreCheckoutQuery, shop: Shop, main_bot: Bot, *,
                                     payment_bot_id: int = 0, answer_bot: Bot | None = None, config: Config | None = None) -> None:
    """Validate and answer a Stars pre_checkout_query scoped strictly to payment_bot_id."""
    deadline = monotonic() + 6.5
    bot_id = int(payment_bot_id)
    deferred_alert: tuple[str, str] | None = None
    transient_channel_error = False

    async def authorize():
        nonlocal deferred_alert, transient_channel_error
        order = await shop.order(query.invoice_payload)
        if (query.currency != 'XTR' or not order or order['provider'] != 'stars'
                or int(order.get('payment_bot_id') or 0) != bot_id
                or order['user_id'] != query.from_user.id or order['amount_stars'] != query.total_amount
                or order['status'] != 'pending' or order['expires_at'] <= now()):
            return False
        if channels := json.loads(order['channels']):
            if main_bot is None:
                return False
            try:
                await validate_sale_channels(main_bot, channels)
            except ChannelCheckUnavailable:
                transient_channel_error = True
                raise
            except ShopError as exc:
                deferred_alert = (
                    f"channel_check:{order.get('tariff_id') or 0}:precheckout",
                    f'⚠️ <b>Отклонён pre-checkout Stars (канал)</b>\n'
                    f'Тариф: {esc(str(order.get("title") or "")[:60])} (#{order.get("tariff_id")})\n'
                    f'Заказ: <code>{order["id"][:8]}</code>\n'
                    f'Причина: {esc(str(exc)[:220])}',
                )
                raise
        if bot_id == 0:
            return await shop.authorize_stars(order['id'], query.from_user.id, query.total_amount, query.id,
                                              deadline=deadline, ignore_repeat=True)
        return await shop.authorize_stars(order['id'], query.from_user.id, query.total_amount, query.id,
                                          deadline=deadline, ignore_repeat=True, payment_bot_id=bot_id)

    try:
        ok = await asyncio.wait_for(authorize(), timeout=7)
    except (ValueError, TimeoutError, sqlite3.Error) as exc:
        logger.info('Pre-checkout rejected for order %r: %s', query.invoice_payload, type(exc).__name__)
        ok = False
    if ok is None:
        return
    error_message = (
        None if ok
        else 'Временно не удалось проверить канал из-за сбоя Telegram. Попробуй ещё раз через минуту.'
        if transient_channel_error
        else 'Счёт, канал или скидка недоступны. Открой тариф заново или напиши в /paysupport.'
    )
    try:
        if answer_bot is not None:
            acknowledged = await asyncio.wait_for(
                answer_bot.answer_pre_checkout_query(query.id, ok=ok, error_message=error_message, request_timeout=2.5),
                timeout=2.5,
            )
        else:
            acknowledged = await asyncio.wait_for(query.answer(ok=ok, error_message=error_message), timeout=2.5)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter) as exc:
        logger.info('Telegram rejected pre-checkout answer for order %r: %s',
                    query.invoice_payload, type(exc).__name__)
        acknowledged = False
    if deferred_alert is not None and main_bot is not None and hasattr(shop, 'db'):
        from .alerts import fire_ops_alert
        await fire_ops_alert(main_bot, shop.db, config, deferred_alert[0], deferred_alert[1])
    if ok and acknowledged is False:
        await shop.release_stars_checkout(query.invoice_payload, query.id)
    if (hasattr(shop, 'db') and (config is None or query.from_user.id not in config.admin_ids)
            and re.fullmatch(r'[a-f0-9]{32}', query.invoice_payload or '')):
        await record_action(shop.db, query.from_user.id, 'precheckout' if ok and acknowledged else 'precheckout_rejected',
                            kind='lifecycle', provider='stars', order_id=query.invoice_payload,
                            dedup=f'precheckout:{bot_id}:{query.id}')


@router.pre_checkout_query()
async def before_checkout(query: PreCheckoutQuery, shop: Shop, bot: Bot, config: Config | None = None):
    if config is None:
        await process_stars_pre_checkout(query, shop, bot, payment_bot_id=0)
    else:
        await process_stars_pre_checkout(query, shop, bot, payment_bot_id=0, config=config)


async def _finalize_paid_tariff(bot: Bot | None, shop: Shop, config: Config | None,
                                 access: AccessManager | None, order_id: str) -> bool:
    """Emit whale alerts and immediately attempt access provisioning; return True if notice was sent."""
    if bot is not None:
        await dispatch_whale_alerts(bot, shop.db, config)
    if access is not None and bot is not None:
        try:
            await access.provision(bot)
        except Exception:
            logger.warning('Immediate access provisioning deferred for order %s', order_id, exc_info=True)
    latest = await shop.order(order_id)
    return bool(latest and latest['notice_sent'])


async def process_stars_successful_payment(payment, user_id: int, paid_at, shop: Shop, *,
                                           payment_bot_id: int = 0) -> tuple[bool, str | None]:
    """Atomically validate and settle a Stars successful_payment for payment_bot_id."""
    bot_id = int(payment_bot_id)
    try:
        if payment.currency != 'XTR':
            raise ShopError('Неверная валюта Stars.')
        order = await shop.order(payment.invoice_payload)
        if (not order or order['provider'] != 'stars'
                or int(order.get('payment_bot_id') or 0) != bot_id
                or order['user_id'] != user_id
                or order['amount_stars'] != payment.total_amount):
            raise ShopError('Платёж Stars не соответствует заказу или кассе.')
        if bot_id == 0:
            changed = await shop.settle_stars(
                payment.invoice_payload, user_id, payment.total_amount,
                payment.telegram_payment_charge_id, paid_at=paid_at,
            )
        else:
            changed = await shop.settle_stars(
                payment.invoice_payload, user_id, payment.total_amount,
                payment.telegram_payment_charge_id, paid_at=paid_at,
                payment_bot_id=bot_id,
            )
    except ShopError as exc:
        logger.error('Could not settle Stars order %r (bot=%s): %s', payment.invoice_payload, bot_id, exc)
        return False, str(exc)
    return changed, None


@router.message(F.successful_payment)
async def successful_stars(message: Message, shop: Shop, config: Config | None = None,
                           access: AccessManager | None = None):
    payment = message.successful_payment
    changed, mismatch = await process_stars_successful_payment(
        payment, message.from_user.id, message.date, shop, payment_bot_id=0,
    )
    if mismatch is not None:
        await message.answer('Сохрани чек и напиши в /paysupport для сверки платежа.')
    elif changed:
        bot = getattr(message, 'bot', None)
        delivered = await _finalize_paid_tariff(bot, shop, config, access, payment.invoice_payload)
        if delivered:
            return
        perks = await paying_perk_rows(shop, shop.db, message.from_user.id)
        rows = [(cb('🔓 Мои доступы', 'accesses', style='success'),), *perks]
        order = await shop.order(payment.invoice_payload)
        if order and order['channels'] == '[]' and order['delivery_urls'] == '[]':
            return await message.answer(
                '✅ <b>Покупка подтверждена!</b> Товар добавлен в «🧾 Мои покупки».',
                reply_markup=kb((cb('🧾 Мои покупки', 'my_orders', style='success'),), *perks),
            )
        await message.answer(
            '✅ <b>Оплата подтверждена</b>\n\n'
            'Готовим ссылку на вход. Она появится здесь и в разделе «Мои доступы».',
            reply_markup=kb(*rows)
        )


@router.message(F.refunded_payment)
async def refunded_stars(message: Message, shop: Shop):
    payment = message.refunded_payment
    if payment.currency == 'XTR':
        await shop.refund_stars(payment.telegram_payment_charge_id, payment.total_amount,
                                order_id=payment.invoice_payload)


@router.callback_query(F.data.startswith('check:'))
async def check_payment(call: CallbackQuery, bot: Bot, shop: Shop, payments: Payments,
                        config: Config | None = None, access: AccessManager | None = None):
    order = await shop.order(call.data.split(':')[1])
    if not order or order['user_id'] != call.from_user.id:
        return await call.answer('Заказ не найден', show_alert=True)
    if order['refund_requested_at'] or order['status'] == 'refunded':
        status = 'Возврат подтверждён.' if order['status'] == 'refunded' else 'Возврат проверяется.'
        return await call.answer(status, show_alert=True)
    if order['status'] == 'failed':
        return await call.answer('Этот счёт уже закрыт или оплачен другим платежом.', show_alert=True)
    if order['status'] == 'paid':
        return await call.answer(
            'Оплата подтверждена! Доступ в разделе «🔓 Мои доступы».',
            show_alert=True,
        )
    await call.answer()
    markup = None
    reconciliation_error = None
    try:
        await payments.reconcile(order)
    except ShopError as exc:
        reconciliation_error = str(exc)
    except Exception:
        logger.exception('Payment reconciliation failed')
        reconciliation_error = 'Касса сейчас не отвечает. Проверка повторится автоматически.'

    current = await shop.order(order['id']) or order
    if current['status'] == 'failed':
        text = 'Этот счёт уже закрыт или оплачен другим платежом.'
    elif current['status'] == 'refunded':
        text = 'Возврат подтверждён.'
    elif current['refund_requested_at']:
        text = 'Возврат проверяется.'
    elif current['status'] == 'paid':
        if await _finalize_paid_tariff(bot, shop, config, access, current['id']):
            return
        perks = await paying_perk_rows(shop, shop.db, call.from_user.id)
        if current['channels'] == '[]' and current['delivery_urls'] == '[]':
            text = '✅ <b>Покупка подтверждена!</b> Товар добавлен в «🧾 Мои покупки».'
            markup = kb((cb('🧾 Мои покупки', 'my_orders', style='success'),), *perks)
        else:
            text = ('✅ <b>Оплата подтверждена</b>\n\n'
                    'Готовим ссылку на вход. Она появится здесь и в разделе «Мои доступы».')
            markup = kb((cb('🔓 Мои доступы', 'accesses', style='success'),), *perks)
    elif current['provider'] == 'merchant001' and (current['status'] == 'expired' or current['expires_at'] <= now()):
        text = ('⌛ <b>Срок счёта истёк</b>\n\nЕсли ты уже перевёл деньги, подожди подтверждения. '
                'Бот продолжит проверку автоматически.')
        markup = kb((cb('🔄 Проверить ещё раз', f"check:{current['id']}", style='primary'),))
    elif reconciliation_error is not None:
        text = reconciliation_error
    else:
        text = ('⏳ <b>Проверяем оплату</b>\n\n'
                'Когда платёж подтвердится, бот сообщит об этом автоматически.')
        pending_rows = [(cb('🔄 Проверить ещё раз', f"check:{current['id']}", style='primary'),)]
        if is_https_url(current.get('payment_url') or ''):
            is_bank = current['provider'] == '2328' or current['provider'] in getattr(payments, 'bank_adapters', {})
            invoice_style = 'primary' if is_bank else None
            pending_rows.append((link('🔥 Открыть счёт для оплаты', current['payment_url'], style=invoice_style),))
        markup = kb(*pending_rows)
    if markup and isinstance(call.message, Message) and call.message.rich_message:
        rich_markup = kb(*markup.inline_keyboard, (cb('‹ Назад', 'home'),))
        await send_section(call.message, {
            'value': text, 'rich_html': rich_paragraphs(text), 'edit_rich': True,
        }, markup=markup, rich_markup=rich_markup)
    elif markup:
        await bot.send_message(call.from_user.id, text, reply_markup=markup, request_timeout=5)
    else:
        await bot.send_message(call.from_user.id, text, request_timeout=5)


# --- Profile / Account ---

async def _send_profile(target_message: Message, user_obj, shop: Shop, db: Database, config: Config,
                        *, preview_markup=None):
    uid = user_obj.id
    full_name = getattr(user_obj, 'full_name', '') or ''
    username = getattr(user_obj, 'username', None) or ''
    if preview_markup is None:
        await db.register(uid, username, full_name)
        await refresh_project_menu(target_message, db, uid)
    user = await shop.profile(uid)
    reg_date = display_date((user or {}).get('created_at'))
    active_promo = await shop.user_promo(uid)
    promo = active_promo['code'] if active_promo else ''
    quick_promo = None
    quick_promo_cb = 'claim_promo'
    redeemed_luxury = False
    if not promo:
        quick_promo, quick_promo_cb, redeemed_luxury = await available_quick_promo(db, uid, user=user)
    if promo:
        promo_line = f"<code>{esc(promo)}</code> · скидка {promo_discount_label(active_promo)}"
    elif quick_promo:
        promo_line = f"Доступна скидка {promo_discount_label(quick_promo)}"
    elif redeemed_luxury:
        promo_line = 'Промокод уже использован'
    else:
        promo_line = 'Пока не применён'
    project_name = await db.project_name()
    text = (
        f"👤 <b>Профиль · {esc(project_name)}</b>\n\n"
        f"🆔 Твой ID: <code>{uid}</code>\n"
        f"👤 Профиль: <b>{esc(full_name)}</b>\n"
        f"🗓️ В клубе с: <b>{reg_date}</b>\n\n"
        f"🎫 <b>Промокод</b>\n{promo_line}"
    )
    rows = [(cb('🔓 Мои доступы', 'accesses', style='primary'),)]
    if quick_promo:
        rows.append((cb(f"🎁 Применить скидку {promo_discount_label(quick_promo)}", quick_promo_cb, style='success'),))
    rows.append((cb('🧾 Мои покупки', 'my_orders'), cb('🎫 Ввести код', 'promo')))
    rows.extend(await paying_perk_rows(shop, db, uid))
    if await db.read("SELECT 1 FROM partners WHERE user_id=? AND status='active'", (uid,)):
        rows.append((cb('📊 Кабинет партнёра', 'prt:home', style='success'),))
    elif await partners_visible(db):
        rows.append((cb('🤝 Партнёрство · до 90%', 'prt:offer'),))
    if uid in config.admin_ids:
        rows.append((cb('🛡 Панель управления (Admin)', 'adm:home'),))
    row = await db.setting('profile') or {}
    identity = rich_table([('Telegram ID', uid), ('Имя', full_name or '—'), ('В клубе с', reg_date)])
    rich_html = (f'<h2>Профиль</h2><p>{esc(project_name)}</p>{identity}'
                 f'<h3>Промокод</h3><p>{promo_line}</p>')
    markup = preview_markup or kb(*rows)
    rich_markup = kb(*rows, (cb('‹ Назад', 'home'),)) if preview_markup is None else None
    await send_section(target_message, {**row, 'value': text, 'rich_html': rich_html, 'edit_rich': True},
                       markup=markup, rich_markup=rich_markup)
    await _track_view(db, user_obj, 'profile', skip=preview_markup is not None)


@router.message(Command('profile'))
@router.message(F.text.in_({MENU_PROFILE, '◇ Мой аккаунт', 'Мой аккаунт', '👤 Мой аккаунт'}))
async def profile_message(message: Message, shop: Shop, db: Database, config: Config):
    await _send_profile(message, message.from_user, shop, db, config)


@router.callback_query(F.data == 'profile')
async def profile_callback(call: CallbackQuery, shop: Shop, db: Database, config: Config):
    await call.answer()
    await _send_profile(call.message, call.from_user, shop, db, config)


@router.callback_query(F.data == 'my_orders')
@router.callback_query(F.data.regexp(r'^my_orders:[0-9]{1,8}$'))
async def my_orders(call: CallbackQuery, db: Database):
    await call.answer()
    page_size = 8
    page = int(call.data.partition(':')[2] or 0)
    purchases = await db.read("""SELECT title, provider, amount_rub, amount_stars,
               COALESCE(paid_at,created_at) AS paid_date FROM orders
        WHERE user_id=? AND status='paid' AND provider!='admin' AND refund_requested_at IS NULL
        ORDER BY COALESCE(paid_at,created_at) DESC, rowid DESC LIMIT ? OFFSET ?""",
        (call.from_user.id, page_size + 1, page * page_size), many=True)
    has_more = len(purchases) > page_size
    heading = '🧾 <b>Мои покупки</b>'
    if page or has_more:
        heading += f' · страница {page + 1}'
    entries = []
    for purchase in purchases[:page_size]:
        title = esc(purchase['title'])
        day = display_date(purchase['paid_date'])
        amount = (f"{fmt_rub(purchase['amount_stars'])} Stars" if purchase['provider'] == 'stars'
                  else f"{fmt_rub(purchase['amount_rub'])} ₽")
        entries.append(f'<b>{title}</b>\n{day} · {amount}')
    body = '\n\n'.join(entries)
    navigation = []
    if page:
        navigation.append(cb('◀️ Предыдущие', f'my_orders:{page - 1}'))
    if has_more:
        navigation.append(cb('Следующие ▶️', f'my_orders:{page + 1}'))
    rows = [navigation, (cb('🔓 Мои доступы', 'accesses', style='primary'),)] if purchases else [
        navigation, (cb('✨ Открыть каталог', 'catalog', style='primary'),),
    ]
    rows.append((cb('‹ В профиль', 'profile'),))
    await send_section(call.message, {
        'value': f"{heading}\n\n{body or '<i>Покупок пока нет.</i>'}",
        'rich_html': '<h2>Мои покупки</h2>' + ''.join(rich_paragraphs(item) for item in entries)
                     + (rich_paragraphs('Покупок пока нет.') if not entries else '')
                     + (f'<footer>Страница {page + 1}</footer>' if page or has_more else ''),
        'edit_rich': True,
    }, markup=kb(*rows))
    await _track_view(db, call, 'my_orders', page=page)


@router.callback_query(F.data == 'notifications')
@router.callback_query(F.data.in_({'notifications:0', 'notifications:1'}))
async def notifications(call: CallbackQuery):
    # Old posts can still contain the former settings button.
    await call.answer('Уведомления включены.')


@router.message(F.text.in_({MENU_ACCESS, '🔓 Мои доступы'}))
async def accesses_message(message: Message, shop: Shop):
    await my_accesses(message, shop, page=0)


@router.callback_query(F.data == 'accesses')
@router.callback_query(F.data.regexp(r'^accesses:[0-9]{1,8}$'))
async def my_accesses(target: Message | CallbackQuery, shop: Shop, page: int = 0):
    if hasattr(target, 'message') and getattr(target, 'message', None) is not None:
        user_id = target.from_user.id
        msg = target.message
        if hasattr(target, 'answer'):
            await target.answer()
        if hasattr(target, 'data') and ':' in (getattr(target, 'data', '') or ''):
            page = int(target.data.partition(':')[2] or 0)
    else:
        user_id = target.from_user.id
        msg = target
    page_size = 5
    purchases = await shop.purchases(user_id, limit=page_size + 1, offset=page * page_size)
    perks = await paying_perk_rows(shop, shop.db, user_id) if page == 0 else []
    if not purchases and not page:
        empty_rows = [(cb('✨ Открыть каталог', 'catalog', style='primary'),), *perks]
        if await send_rich_card(
            msg,
            '<h2>Мои доступы</h2><p>Здесь появятся ссылки на разделы после оплаты.</p>',
            kb(*empty_rows, (cb('‹ Назад', 'home'),)),
            edit=isinstance(target, CallbackQuery),
        ):
            await _track_view(shop.db, target, 'accesses', page=page)
            return
        result = await msg.answer(
            '🔓 <b>Мои доступы</b>\n\n'
            'Здесь появятся ссылки на разделы после оплаты.',
            reply_markup=kb(*empty_rows),
        )
        await _track_view(shop.db, target, 'accesses', page=page)
        return result
    rows = [(cb(button_tariff_name(p['title'], max_len=40), f"access_card:{p['id']}"),)
            for p in purchases[:page_size]]
    buttons = []
    if page:
        buttons.append(cb('◀️ Предыдущие', f'accesses:{page - 1}'))
    if len(purchases) > page_size:
        buttons.append(cb('Следующие ▶️', f'accesses:{page + 1}'))
    if buttons:
        rows.append(tuple(buttons))
    text = '🔓 <b>Мои доступы</b>\n\nВыбери приобретённый раздел.'
    all_rows = [*rows, *perks]
    await send_section(msg, {
        'value': text, 'rich_html': '<h2>Мои доступы</h2><p>Выбери приобретённый раздел.</p>',
        'edit_rich': isinstance(target, CallbackQuery),
    }, markup=kb(*all_rows), rich_markup=kb(*all_rows, (cb('‹ Назад', 'home'),)))
    await _track_view(shop.db, target, 'accesses', page=page)


@router.callback_query(F.data.regexp(r'^access_card:[0-9]{1,18}$'))
async def access_card(call: CallbackQuery, shop: Shop):
    user_id = call.from_user.id
    purchase_id = int(call.data.partition(':')[2])
    async with shop.delivery_lock:
        purchase = await shop.purchase_for_user(user_id, purchase_id)
        grants = await shop.purchase_grants(purchase_id) if purchase else []
    if not purchase:
        return await call.answer('Доступ не найден.', show_alert=True)
    await call.answer()
    timestamp = now()
    expired = bool(purchase['expires_at'] and purchase['expires_at'] <= timestamp)
    if purchase['order_status'] == 'refunded':
        state = 'Возвращён'
    elif purchase['refund_requested_at']:
        state = 'Возврат проверяется'
    else:
        state = 'Отозван' if purchase['revoked_by_admin'] else 'Истёк' if expired else 'Активен'
    expiry = display_date(purchase['expires_at']) if purchase['expires_at'] else 'Навсегда'
    term_label = 'Действовал до' if expired else 'Срок доступа'
    rows = []
    if state == 'Активен':
        for index, url in enumerate(json.loads(purchase['delivery_urls']), 1):
            rows.append((link(f'🔗 Открыть канал {index}', url, style='success'),))
        for grant in grants:
            if grant['state'] in ('expired', 'revoked'):
                continue
            enter_label = channel_entry_label(grant.get('channel_title'))
            if grant['shared_url']:
                rows.append((link(enter_label, grant['shared_url'], style='success'),))
            elif grant['invite_url'] and (grant['invite_expires_at'] or '') > timestamp and grant['state'] in ('ready', 'joined'):
                rows.append((link(enter_label, grant['invite_url'], style='success'),
                             cb('Обновить', f"refresh:{grant['id']}")))
            else:
                refresh_label = channel_entry_label(
                    grant.get('channel_title'), fallback='🔄 Получить ссылку', prefix='🔄 Ссылка · ', max_len=26,
                )
                rows.append((cb(refresh_label, f"refresh:{grant['id']}", style='primary'),))
    if (purchase['expires_at'] and purchase['expires_at'] <= in_seconds(RENEWAL_WINDOW_SECONDS)
            and not await shop.purchase_block(user_id, purchase['tariff_id'])
            and tariff_is_available(await shop.get_tariff(purchase['tariff_id']))):
        rows.append((cb('Продлить доступ', f"tariff:{purchase['tariff_id']}", style='success'),))
    rows.append((cb('‹ Мои доступы', 'accesses'),))
    title = esc(purchase['title'])
    await send_section(call.message, {
        'value': f"<b>{title}</b>\n\nСтатус · <b>{state}</b>\n{term_label} · <b>{expiry}</b>",
        'rich_html': f'<h2>{title}</h2>' + rich_table([('Статус', state), (term_label, expiry)]),
        'edit_rich': False,
    }, markup=kb(*rows))
    await _track_view(shop.db, call, 'access_card', purchase['tariff_id'], order_id=purchase.get('order_id',''))


@router.callback_query(F.data.regexp(r'^refresh:[0-9]{1,16}$'))
async def refresh_invite(call: CallbackQuery, access: AccessManager, bot: Bot):
    try:
        grant_id = int(call.data.split(':')[1])
        shared_url = await access.current_shared_invite(call.from_user.id, grant_id)
        if shared_url:
            await call.answer()
            return await call.message.answer('🔗 Актуальная ссылка для входа:',
                                             reply_markup=kb((link('Войти в канал', shared_url, style='success'),)))
        changed = await access.refresh_user(bot, call.from_user.id, grant_id)
        if not changed:
            moved = await access.db.read("""SELECT p.id FROM grants g JOIN purchases p ON p.id=g.purchase_id
                JOIN orders o ON o.id=p.order_id WHERE g.id=? AND g.user_id=? AND g.superseded_at IS NOT NULL
                  AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?)
                  AND o.status='paid' AND o.refund_requested_at IS NULL""",
                (grant_id, call.from_user.id, now()))
            if moved:
                await call.answer()
                return await call.message.answer('🔄 Канал обновился. Открой доступ, чтобы получить новый вход.',
                    reply_markup=kb((cb('🔓 Открыть доступ', f"access_card:{moved['id']}"),)))
            return await call.answer('Ссылка пока недоступна. Проверь срок доступа или повтори позже.', show_alert=True)
        grant = await access.db.read('SELECT * FROM grants WHERE id=? AND user_id=?',
                                   (grant_id, call.from_user.id))
        await call.message.answer(
            '✅ <b>Новая персональная ссылка готова!</b>\n\n'
            'Жми кнопку ниже, чтобы перейти в закрытый канал:',
            reply_markup=kb((link('🔗 Войти в канал', grant['invite_url'], style='success'),)),
        )
        await call.answer('Ссылка успешно обновлена.')
    except Exception:
        logger.exception('Invite refresh failed')
        await call.answer('Не удалось обновить ссылку. Напиши в поддержку.', show_alert=True)


@router.message(Command('promo'))
@router.callback_query(F.data == 'promo')
async def promo_start(target: Message | CallbackQuery, state: FSMContext, db: Database | None = None):
    await state.set_state(UserInput.promo)
    msg = target.message if hasattr(target, 'message') else target
    await msg.answer(
        '🎫 <b>Активация промокода</b>\n\n'
        'Отправь код одним сообщением. После применения увидишь итоговую цену в карточке товара.',
        reply_markup=kb((cb('‹ В профиль', 'profile'),))
    )
    if msg is not target:
        await target.answer()
    if db is not None:
        await _track_view(db, target, 'promo_form')


@router.callback_query(F.data == 'claim_promo')
@router.callback_query(F.data.regexp(r'^claim_promo:[A-Z0-9_]{1,28}$'))
async def claim_promo_one_click(call: CallbackQuery, shop: Shop, db: Database):
    username = getattr(call.from_user, 'username', None) or ''
    await db.register(call.from_user.id, username, call.from_user.full_name)
    code = call.data.partition(':')[2] or 'LUXURYNEW'
    try:
        promo = await shop.activate_promo(call.from_user.id, code)
        await call.answer(
            f"Скидка {promo_discount_label(promo)} применена.",
        )
    except ShopError as exc:
        await call.answer(str(exc), show_alert=True)
    await show_catalog(call, shop, db)


@router.callback_query(F.data.regexp(r'^claim_tariff:[0-9]{1,16}:[A-Z0-9_]{1,28}$'))
async def claim_promo_on_tariff(call: CallbackQuery, shop: Shop, db: Database):
    _, raw_tid, code = call.data.split(':')
    tid = int(raw_tid)
    await db.register(
        call.from_user.id,
        getattr(call.from_user, 'username', None) or '',
        getattr(call.from_user, 'full_name', '') or '',
    )
    try:
        promo = await shop.activate_promo(call.from_user.id, code)
        await call.answer(f"🔥 Скидка {promo_discount_label(promo)} применена!")
    except ShopError as exc:
        await call.answer(str(exc), show_alert=True)
    await _render_tariff_view(call, shop, tid, is_preview=False, answer_callback=False)


@router.callback_query(F.data.regexp(r'^claim_pay:[0-9]{1,16}:[A-Z0-9_]{1,28}$'))
async def claim_promo_on_checkout(call: CallbackQuery, bot: Bot, shop: Shop, db: Database,
                                    payments: Payments | None = None, config: Config | None = None,
                                    stars_receivers=None):
    _, raw_tid, code = call.data.split(':')
    await db.register(
        call.from_user.id,
        getattr(call.from_user, 'username', None) or '',
        getattr(call.from_user, 'full_name', '') or '',
    )
    try:
        promo = await shop.activate_promo(call.from_user.id, code)
    except ShopError as exc:
        return await call.answer(str(exc), show_alert=True)
    await _open_pay_options(
        call, bot, shop, db, int(raw_tid),
        payments=payments, config=config,
        toast=f"🔥 Скидка {promo_discount_label(promo)} применена!",
        stars_receivers=stars_receivers,
    )


# --- Help, Legal, and Cooperation ---

def _rich_help(content: str) -> str:
    blocks = []
    for paragraph in re.split(r'\n[ \t]*\n', content):
        question = re.fullmatch(r'(?:•\s*)?<b>([^<]+\?)</b>\s*\n(.+)', paragraph, re.S)
        if question:
            title, answer = question.groups()
            blocks.append(f'<details><summary>{title}</summary>{rich_paragraphs(answer)}</details>')
        else:
            blocks.append(rich_paragraphs(paragraph))
    return ''.join(blocks)


async def _reviews_available(db: Database) -> bool:
    if not await reviews_visible(db):
        return False
    if await db.read('SELECT 1 FROM reviews WHERE active=1 LIMIT 1'):
        return True
    setting = await db.setting('reviews_url') or {}
    return is_https_url(setting.get('value', '').strip())


async def render_help_message(target: Message | CallbackQuery, db: Database, bot: Bot, config: Config | None = None,
                              *, preview_markup=None):
    bot_info = await bot.get_me()
    bot_username = bot_info.username or ''
    row = await rendered_section(db, 'help', name=target.from_user.full_name, bot_username=bot_username)
    row['value'] = await _render_upgrade_note(db, 'help', row['value'])
    content = row['value']
    heading, body = rich_section_heading(content, 'Помощь')

    visible = await contacts_visible(db)
    support_url = (await db.setting('support_url') or {}).get('value', '').strip() if visible else ''
    show_reviews = await _reviews_available(db)

    rows = []
    if is_https_url(support_url):
        rows.append([link('💬 Поддержка', support_url, style='primary')])

    if show_reviews:
        rows.append([await _reviews_button(db)])

    user_id = target.from_user.id if target.from_user else 0
    if visible and (await db.setting('partnership_contact') or {}).get('value', '').strip():
        rows.append([cb('🤝 Сотрудничество', 'partnership')])
    if await db.read("SELECT 1 FROM partners WHERE user_id=? AND status='active'", (user_id,)):
        rows.append([cb('📊 Кабинет партнёра', 'prt:home', style='success')])
    elif await partners_visible(db):
        rows.append([cb('🤝 Партнёрство · до 90%', 'prt:offer')])

    rows.append([cb('🎫 Промокод', 'promo'), cb('👤 Профиль', 'profile')])
    if config and user_id in config.admin_ids:
        rows.append([cb('🛡 Панель управления (Admin)', 'adm:home')])
    msg = target.message if hasattr(target, 'message') else target
    markup = preview_markup or kb(*rows)
    rich_markup = kb(*rows, (cb('‹ Назад', 'home'),)) if preview_markup is None else None
    await send_section(msg, {**row, 'rich_html': heading + _rich_help(body),
                             'edit_rich': isinstance(target, CallbackQuery)},
                       markup=markup, fallback=content, rich_markup=rich_markup)
    await _track_view(db, target, 'help', skip=preview_markup is not None)


@router.message(F.text.in_({MENU_HELP, MENU_HELP_SIMPLE, '💬 Помощь / Отзывы', '☏ Помощь', 'Помощь', '❓ Помощь/Отзывы'}))
async def help_message(message: Message, db: Database, bot: Bot, config: Config):
    if not await help_visible(db):
        return await message.answer('Раздел «Помощь» временно скрыт.')
    await render_help_message(message, db, bot, config)


@router.callback_query(F.data == 'help_menu')
async def help_callback(call: CallbackQuery, db: Database, bot: Bot, config: Config):
    if not await help_visible(db):
        return await call.answer('Раздел временно недоступен.', show_alert=True)
    await call.answer()
    await render_help_message(call, db, bot, config)


@router.callback_query(F.data == 'contact:support')
async def support_fallback(call: CallbackQuery, db: Database):
    support_url = await _configured_support_url(db)
    if is_https_url(support_url):
        await call.answer()
        support_row = (link('💬 Написать в поддержку ↗', support_url),)
        await send_section(call.message, {
            'value': '💬 <b>Служба поддержки</b>\n\nНажми кнопку ниже, чтобы написать администратору:',
            'rich_html': '<h2>Служба поддержки</h2><p>Нажми кнопку ниже, чтобы написать администратору:</p>',
            'edit_rich': True,
        }, markup=kb(support_row), rich_markup=kb(support_row, (cb('‹ Назад', 'home'),)))
        await _track_view(db, call, 'support')
    else:
        await call.answer('Контакт поддержки недоступен.', show_alert=True)


REVIEW_PAGE_SIZE = 6


async def _reviews_button(db: Database):
    url = (await db.setting('reviews_url') or {}).get('value', '').strip()
    if is_https_url(url) and not await db.read('SELECT 1 FROM reviews WHERE active=1 LIMIT 1'):
        return link('⭐ Отзывы ↗', url)
    return cb('⭐ Смотреть отзывы', 'contact:reviews', style='primary')


def _review_caption(review: dict, name: str, project: str) -> str:
    return render_push_template(review['caption'], name=name, project_name=project)


async def send_review_gallery(call: CallbackQuery, db: Database, index: int = 0, *,
                              gallery: bool = True, admin_preview: bool = False,
                              from_catalog: bool = False) -> bool:
    total = (await db.read('SELECT COUNT(*) AS n FROM reviews WHERE active=1'))['n']
    if not total:
        return False
    pos = min(index * REVIEW_PAGE_SIZE, total - 1) if gallery else index % total
    if gallery:
        pos -= pos % REVIEW_PAGE_SIZE
    items = await db.read("""SELECT * FROM reviews WHERE active=1 ORDER BY sort_order, id LIMIT ? OFFSET ?""",
                          (REVIEW_PAGE_SIZE if gallery else 1, pos), many=True)
    if not items:
        return False
    project = await db.project_name()
    name = call.from_user.full_name
    heading = f'⭐ Отзывы · {esc(project)}'
    gallery_route = 'adm:rpush:gallery' if admin_preview else 'review_gallery'
    item_route = 'adm:rpush:viewer' if admin_preview else 'review_view'
    back = [(cb('◀️ К отзывам', 'adm:rpush:list:0'),)] if admin_preview else [(cb('‹ Назад', 'home'),)]
    suffix = ':catalog' if from_catalog else ''
    if from_catalog:
        back = [(cb('‹ К каталогу', 'catalog'),)]
    delivered = False
    if gallery:
        tags, media, captions = [], [], []
        for review in items:
            tag, embedded = rich_media(review['media_id'], review['media_type'], f"review_{review['id']}")
            if embedded:
                caption = plain_html(_review_caption(review, name, project)).strip()
                tags.append(tag)
                media.append(embedded)
                if caption:
                    captions.append((pos + len(tags), caption))
        if media:
            reviews = ''.join(tags)
            if len(media) > 1:
                reviews = f'<tg-slideshow>{reviews}</tg-slideshow>'
            if captions:
                notes = ''.join(rich_paragraphs(f'<b>{number}.</b> {esc(caption)}') for number, caption in captions)
                reviews += f'<h3>Комментарии к скриншотам</h3>{notes}'
            page = pos // REVIEW_PAGE_SIZE
            pages = (total + REVIEW_PAGE_SIZE - 1) // REVIEW_PAGE_SIZE
            navigation = []
            if pos:
                navigation.append(cb('‹ Предыдущая', f'{gallery_route}:{page - 1}{suffix}'))
            if pos + REVIEW_PAGE_SIZE < total:
                navigation.append(cb('Следующая подборка ›' if not pos else 'Следующая ›',
                                     f'{gallery_route}:{page + 1}{suffix}'))
            rows = [navigation] if navigation else []
            url = (await db.setting('reviews_url') or {}).get('value', '').strip()
            if is_https_url(url):
                rows.append((link('Канал с отзывами', url),))
            if len(media) > 1:
                rows.append((cb('Открыть по одному', f'{item_route}:{pos}{suffix}'),))
            rows.extend(back)
            page_label = f'<footer>Подборка {page + 1}/{pages}</footer>' if pages > 1 else ''
            body = f'<h2>{heading}</h2><p>Скриншоты отзывов о проекте.</p>{reviews}{page_label}'
            if await send_rich_card(call.message, body, kb(*rows) if rows else None, media, edit=True):
                delivered = True
    if not delivered:
        review = items[0]
        caption = _review_caption(review, name, project).strip()
        position_label = f'Отзыв {pos + 1} из {total}'
        rows: list[tuple] = []
        if total > 1:
            if pos:
                rows.append((cb('‹ Предыдущий', f'{item_route}:{pos - 1}{suffix}'),))
            rows.append((cb(f'Следующий › ({pos + 1}/{total})', f'{item_route}:{(pos + 1) % total}{suffix}'),))
        if not gallery and total > 1:
            rows.append((cb('К карусели', f'{gallery_route}:{pos // REVIEW_PAGE_SIZE}{suffix}'),))
        rows.extend(back)
        markup = kb(*rows) if rows else None
        tag, media = rich_media(review['media_id'], review['media_type'], 'review')
        if media and not gallery and await send_rich_card(
            call.message, f'<h2>{heading}</h2><p>{position_label}</p>{tag}' + rich_paragraphs(caption),
            markup, [media], edit=True,
        ):
            delivered = True
        else:
            media_caption = f'<b>{heading}</b>\n{position_label}' + (f'\n\n{caption}' if caption else '')
            if await safe_send_media(call.bot, call.from_user.id, review['media_id'], review['media_type'], media_caption, markup):
                delivered = True
            elif total > 1 and isinstance(call.message, Message):
                await call.message.answer('Это фото сейчас недоступно. Можно открыть следующий отзыв.', reply_markup=markup)
                delivered = True
    if delivered and not admin_preview:
        await _track_view(db, call, 'reviews', page=pos // REVIEW_PAGE_SIZE if gallery else pos)
    return delivered


@router.callback_query(F.data.in_({'contact:reviews', 'contact:reviews:catalog'}))
async def reviews_fallback(call: CallbackQuery, db: Database, shop: Shop):
    if not await reviews_visible(db):
        return await call.answer('Раздел временно недоступен.', show_alert=True)
    reviews_url = (await db.setting('reviews_url') or {}).get('value', '').strip()
    from_catalog = call.data == 'contact:reviews:catalog'
    if await send_review_gallery(call, db, from_catalog=from_catalog):
        await call.answer()
    elif is_https_url(reviews_url):
        await call.answer()
        reviews_row = (link('⭐ Читать отзывы ↗', reviews_url),)
        back = (cb('‹ К каталогу', 'catalog'),) if from_catalog else (cb('‹ Назад', 'home'),)
        await send_section(call.message, {
            'value': '⭐ <b>Отзывы наших участников</b>\n\nНажми кнопку ниже, чтобы перейти в канал с отзывами:',
            'rich_html': '<h2>Отзывы наших участников</h2><p>Нажми кнопку ниже, чтобы перейти в канал с отзывами:</p>',
            'edit_rich': True,
        }, markup=kb(reviews_row, back) if from_catalog else kb(reviews_row), rich_markup=kb(reviews_row, back))
        await _track_view(db, call, 'reviews')
    else:
        await call.answer('Канал с отзывами временно настраивается администратором.', show_alert=True)


@router.callback_query(F.data.regexp(r'^review_(?:view|gallery):[0-9]{1,6}(?::catalog)?$'))
async def reviews_viewer_next(call: CallbackQuery, db: Database, shop: Shop):
    if not await reviews_visible(db):
        return await call.answer('Раздел временно недоступен.', show_alert=True)
    route, index, *context = call.data.split(':')
    if not await send_review_gallery(call, db, int(index), gallery=route == 'review_gallery',
                                     from_catalog=bool(context)):
        return await call.answer('Отзывы временно недоступны.', show_alert=True)
    await call.answer()


@router.callback_query(F.data == 'partnership')
async def partnership_handler(call: CallbackQuery, db: Database):
    contact = (await db.setting('partnership_contact') or {}).get('value', '').strip()
    if not contact or not await contacts_visible(db):
        return await call.answer('Контакт для сотрудничества недоступен.', show_alert=True)

    text = (
        "🤝 <b>Сотрудничество и реклама</b>\n\n"
        "Мы всегда открыты к предложениям по рекламе, взаимному пиару и покупке свежих сливов/архивов.\n\n"
        "Для связи с менеджером:\n"
        f"<blockquote>{esc(contact)}</blockquote>"
    )

    rows = []
    if re.fullmatch(r'@[A-Za-z][A-Za-z0-9_]{3,31}', contact):
        rows.append([link('💬 Написать менеджеру ↗', f"https://t.me/{contact[1:]}")])
    elif contact.startswith('https://t.me/') and is_https_url(contact):
        rows.append([link('💬 Написать менеджеру ↗', contact)])
    if await help_visible(db):
        rows.append([cb('◀️ Назад в Помощь', 'help_menu')])
        await call.answer()
        await call.message.answer(text, reply_markup=kb(*rows))
        await _track_view(db, call, 'partnership')
        return

    await call.answer()
    await send_section(
        call.message,
        {'value': text, 'rich_html': rich_paragraphs(text), 'edit_rich': True},
        markup=kb(*rows) if rows else None,
        rich_markup=kb(*rows, (cb('‹ Назад', 'home'),)),
    )
    await _track_view(db, call, 'partnership')


# Legal Documents Handlers
@router.callback_query(F.data == 'doc:agreement')
async def agreement_callback(call: CallbackQuery, db: Database):
    project_name = await db.project_name()
    await call.answer()
    await send_text(call.message.answer, await terms_for_bot(db, project_name), await _help_back_markup(db))
    await _track_view(db, call, 'agreement')


@router.callback_query(F.data == 'doc:privacy')
async def privacy_callback(call: CallbackQuery, db: Database):
    project_name = await db.project_name()
    await call.answer()
    await send_text(call.message.answer, get_privacy_policy(project_name), await _help_back_markup(db))
    await _track_view(db, call, 'privacy')


@router.message(Command('agreement'))
@router.message(Command('terms'))
async def agreement_cmd(message: Message, db: Database):
    project_name = await db.project_name()
    await send_text(message.answer, await terms_for_bot(db, project_name), await _help_back_markup(db))
    await _track_view(db, message, 'agreement')


@router.message(Command('privacy'))
async def privacy_cmd(message: Message, db: Database):
    project_name = await db.project_name()
    await send_text(message.answer, get_privacy_policy(project_name), await _help_back_markup(db))
    await _track_view(db, message, 'privacy')


# --- Info ---

@router.message(F.text.in_({MENU_REVIEWS, MENU_INFO, '⭐ Отзывы и обновления', '≡ Информация', 'Информация', 'ℹ️ Информация'}))
@router.callback_query(F.data == 'info')
async def info_message(message: Message | CallbackQuery, db: Database):
    if isinstance(message, CallbackQuery):
        await message.answer()
    await render_info(message, db)


async def render_info(target: Message | CallbackQuery, db: Database, *, preview_markup=None):
    rows = [(cb('✨ Открыть каталог', 'catalog', style='primary'),)]
    if preview_markup is None and await _reviews_available(db):
        rows.append((await _reviews_button(db),))
    markup = preview_markup or kb(*rows)
    rich_markup = kb(*rows, (cb('‹ Назад', 'home'),)) if preview_markup is None else None
    row = await rendered_section(db, 'info', name=target.from_user.full_name)
    started = await db.setting('project_started_at')
    since = (started or {}).get('value', '')[:10]
    facts = [('Доступ после оплаты', 'Автоматически')]
    if since:
        facts.insert(0, ('Дата запуска', since))
    heading, body = rich_section_heading(row['value'], '💎 О клубе')
    row['rich_html'] = heading + rich_paragraphs(body) + rich_table(facts)
    row['value'] += '\n\n' + '\n'.join(f'{esc(label)} · <b>{esc(str(value))}</b>' for label, value in facts)
    row['edit_rich'] = isinstance(target, CallbackQuery)
    await send_section(target.message if row['edit_rich'] else target, row, markup=markup, rich_markup=rich_markup)
    await _track_view(db, target, 'info', skip=preview_markup is not None)


# --- Statistics & Live Recent Purchases ---


async def render_stats(target: Message | CallbackQuery, shop: Shop, db: Database, *, preview_markup=None):
    stats = await get_live_recent_purchases(shop, db)
    lines = '\n'.join(
        f"✅ {esc(title)} — {esc(ago)}"
        for title, ago, _ in stats['recent_feed']
    )
    project_name = await db.project_name()
    heading = f'Статистика · {esc(project_name)}'
    facts = []
    if stats['days_working']:
        facts.append(('Проект работает', f"{stats['days_working']} дн."))
    if stats['featured_tariff']:
        facts.append(('Популярный раздел', stats['featured_tariff']))

    text = f"📊 <b>{heading}</b>"
    rich = f'<h2>{heading}</h2>'
    if facts:
        text += '\n\n' + '\n'.join(f'{label} · <b>{esc(str(value))}</b>' for label, value in facts)
        rich += rich_table(facts)
    if lines:
        text += f"\n\n🛒 <b>Лента покупок</b>\n{lines}"
        rich += '<h3>Лента покупок</h3>' + rich_paragraphs(lines)
    else:
        empty = 'Пока в ленте нет событий.'
        text += f'\n\n{empty}'
        rich += rich_paragraphs(empty)

    refresh_row = (cb('🔄 Обновить статистику', 'refresh_stats'),)
    markup = preview_markup or kb(refresh_row)
    rich_markup = kb(refresh_row, (cb('‹ Назад', 'home'),)) if preview_markup is None else None
    stats_row = await db.setting('stats')
    msg = target.message if hasattr(target, 'message') else target
    await send_section(msg, {**(stats_row or {}), 'value': text, 'rich_html': rich,
                             'edit_rich': isinstance(target, CallbackQuery)},
                       markup=markup, rich_markup=rich_markup)
    await _track_view(db, target, 'stats', skip=preview_markup is not None)


@router.message(F.text.startswith((MENU_STATS_PREFIX, '💜 Статистика', '▥ Статистика', 'Статистика')))
async def stats_message(message: Message, shop: Shop, db: Database):
    await render_stats(message, shop, db)


@router.callback_query(F.data.in_({'stats', 'refresh_stats'}))
async def refresh_stats_callback(call: CallbackQuery, shop: Shop, db: Database):
    await call.answer('Статистика обновлена!' if call.data == 'refresh_stats' else None)
    await render_stats(call, shop, db)


@router.message(Command('paysupport'))
async def payment_support(message: Message, state: FSMContext, db: Database | None = None):
    await state.set_state(UserInput.payment_support)
    await message.answer('🛟 Опиши вопрос об оплате одним сообщением. Чтобы выйти, отправь /cancel.')
    if db is not None:
        await _track_view(db, message, 'payment_support')


@router.message(UserInput.payment_support)
async def submit_payment_support(message: Message, db: Database, config: Config, bot: Bot, state: FSMContext):
    body = (message.text or '').strip()
    if not body or len(body.encode('utf-16-le')) // 2 > 3000:
        return await message.answer('Пришли текст обращения до 3000 символов.')
    user = message.from_user
    username = user.username or ''
    name = user.full_name

    def save(con):
        return con.execute("""INSERT INTO payment_support_tickets(user_id,name,username,body,created_at)
            VALUES(?,?,?,?,?)""", (user.id, name, username, body, now())).lastrowid

    ticket = await db.atomic(save)
    await state.clear()
    await record_action(db, user.id, 'support_submitted', kind='lifecycle')
    if await deliver_support_ticket(bot, db, config, ticket):
        await message.answer(f'Обращение №{ticket} отправлено администратору.')
    else:
        await message.answer(f'Обращение №{ticket} сохранено. Бот повторит отправку администратору.')


async def deliver_support_ticket(bot: Bot, db: Database, config: Config, ticket_id: int) -> bool:
    def claim(con):
        return con.execute("""UPDATE payment_support_tickets SET notify_retry_at=?
            WHERE id=? AND notified_at IS NULL AND COALESCE(notify_retry_at,'')<=?
            RETURNING user_id,name,username,body""", (in_seconds(120), ticket_id, now())).fetchone()

    ticket = await db.atomic(claim)
    if not ticket:
        return bool(await db.read('SELECT 1 FROM payment_support_tickets WHERE id=? AND notified_at IS NOT NULL',
                                  (ticket_id,)))
    sent = False
    username = '@' + ticket['username'] if ticket['username'] else 'без username'
    for admin_id in config.admin_ids:
        try:
            await bot.send_message(
                admin_id, f"🛟 Обращение по оплате №{ticket_id}\n"
                f"От {ticket['name']} · {username} · ID {ticket['user_id']}\n\n{ticket['body']}",
                parse_mode=None, request_timeout=5,
                reply_markup=kb((cb('Ответить', f'adm:paysupport:{ticket_id}'),)),
            )
            sent = True
        except (TelegramAPIError, TimeoutError):
            logger.warning('Payment support ticket %s could not be sent to an administrator', ticket_id)
    if sent:
        await db.execute('UPDATE payment_support_tickets SET notified_at=? WHERE id=?', (now(), ticket_id))
    return sent


async def retry_payment_support(bot: Bot, db: Database, config: Config):
    pending = await db.read("""SELECT id FROM payment_support_tickets WHERE notified_at IS NULL
        AND COALESCE(notify_retry_at,'')<=? ORDER BY id LIMIT 15""", (now(),), many=True)
    for ticket in pending:
        await deliver_support_ticket(bot, db, config, ticket['id'])


@router.message(UserInput.promo, ~F.text.startswith('/'))
async def promo_finish(message: Message, state: FSMContext, shop: Shop, db: Database):
    if not message.text:
        return await message.answer('Отправь код текстом.')
    await db.register(message.from_user.id, message.from_user.username or '', message.from_user.full_name)
    try:
        promo = await shop.activate_promo(message.from_user.id, message.text)
        await state.clear()
        await message.answer(
            f"🎫 <b>Скидка {promo_discount_label(promo)} применена</b>\n\n"
            f"Код <code>{esc(promo['code'])}</code>. Итоговая цена указана в карточках товаров.",
            reply_markup=kb((cb('✨ Каталог со скидкой', 'catalog', style='primary'),))
        )
        await record_action(db, message.from_user.id, 'promo_applied', kind='lifecycle')
    except ShopError as exc:
        await message.answer(esc(exc) + '\nПопробуй другой код или введи /cancel.')
        await record_action(db, message.from_user.id, 'promo_rejected', kind='lifecycle')


@router.chat_member()
async def member_left(event, db: Database, access: AccessManager, bot: Bot | None = None):
    try:
        old_status = event.old_chat_member.status
        new_status = event.new_chat_member.status
        uid = event.new_chat_member.user.id
        previously_outside = old_status in ('left', 'kicked') or (
            old_status == 'restricted' and not event.old_chat_member.is_member)
        joined = new_status == 'member' or (new_status == 'restricted' and event.new_chat_member.is_member)
        if bot is not None and previously_outside and joined and not event.new_chat_member.user.is_bot:
            await access.block_replaced_channel_entry(bot, event.chat.id, uid, event.date)
        if new_status not in ('left', 'kicked') or old_status in ('left', 'kicked'):
            return
        async with access.lock:
            await db.execute("""UPDATE grants SET state='need_link'
                WHERE chat_id=? AND user_id=? AND state='joined' AND superseded_at IS NULL AND purchase_id IN
                (SELECT id FROM purchases WHERE expires_at IS NULL OR expires_at>?)""",
                (event.chat.id, uid, now()))
    except Exception:
        logger.exception('Failed to process member-left update')
