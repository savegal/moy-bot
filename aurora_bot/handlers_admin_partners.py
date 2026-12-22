"""Owner admin console for partner applications, rate management, payouts, P&L report, and settings."""
from __future__ import annotations

import logging
import math
import re

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .admin_ui import PAGE_SIZE, form_nav, pager, screen
from .analytics import (
    partner_balance,
    partner_balance_con,
    partner_channels_list,
    partner_dashboard_stats,
    partners_report,
)
from .db import DEFAULT_SETTINGS, Database, now, partner_settings, partners_visible
from .fx import fx_source_label, sync_cbr_usd_rub
from .handlers_partner import _conversion, _period_days, _stars_usd_text, _usd_from_str, partner_approve_rows
from .ui import cb, display_date, esc, fmt_money, fmt_rub, kb, link, rich_table

log = logging.getLogger(__name__)
partner_admin_router = Router(name='admin_partners')

_PERIOD_TITLES = {'1': '24 часа', '7': '7 дней', '30': '30 дней', 'all': 'Всё время'}
_PERIOD_LABELS = {'1': '24ч', '7': '7д', '30': '30д', 'all': 'Всё'}

PRT_SETTING_META = {
    'partner_sbp_fee_pct': ('💳 Комиссия CactusPay и 2328 (%)', 0.0, 50.0, True),
    'partner_merchant001_fee_pct': ('💳 Комиссия Merchant001 (%)', 0.0, 50.0, True),
    'partner_merchant001_hold_days': ('⏳ Холд Merchant001 (дн.)', 0.0, 90.0, False),
    'partner_crypto_fee_pct': ('🪙 Комиссия CryptoBot (%)', 0.0, 50.0, True),
    'partner_stars_hold_days': ('⏳ Холд Telegram Stars (дн.)', 0.0, 90.0, False),
    'partner_min_payout_rub': ('💰 Мин. сумма запроса выплаты (₽)', 0.0, 1_000_000.0, False),
    'partner_star_usd': ('⭐ Оценка Stars для сводки ($/⭐)', 0.001, 1.0, True),
    'partner_usd_rub': ('💵 Курс USD для эквивалента (₽/$)', 10.0, 1000.0, True),
}


class AdminPartnerState(StatesGroup):
    custom_pct = State()
    payout_rub = State()
    payout_stars = State()
    payout_note = State()
    ticket_reply = State()
    setting = State()


def _prt_period_buttons(route: str, active: str, suffix: str = '') -> tuple:
    return tuple(
        cb(label, f'{route}:{key}{suffix}', style='primary' if key == active else None)
        for key, label in _PERIOD_LABELS.items()
    )


async def _notify_user(bot: Bot, user_id: int, text: str, markup=None):
    try:
        await bot.send_message(user_id, text, reply_markup=markup, request_timeout=5)
        return True
    except (TelegramAPIError, TimeoutError):
        return False


# --- Hub ---


async def render_partner_admin_hub(target: Message | CallbackQuery, db: Database):
    counts = await db.read("""SELECT
        (SELECT COUNT(*) FROM partner_applications WHERE status='new') AS new_apps,
        (SELECT COUNT(*) FROM partner_payout_requests WHERE status='open') AS open_reqs,
        (SELECT COUNT(*) FROM partners WHERE status='active') AS active_cnt,
        (SELECT COUNT(*) FROM partners WHERE status='paused') AS paused_cnt,
        (SELECT COUNT(*) FROM partner_tickets WHERE replied_at IS NULL) AS open_tickets""")
    visible = await partners_visible(db)
    summary = [
        ('Новых анкет', counts['new_apps']),
        ('Запросов выплат', counts['open_reqs']),
        ('Активных партнёров', counts['active_cnt']),
        ('На паузе', counts['paused_cnt']),
        ('Открытых сообщений', counts['open_tickets']),
        ('Витрина партнёрки', 'Включена' if visible else 'Скрыта'),
    ]
    text = "<b>🤝 Партнёрская программа (RevShare)</b>\n\n" + "\n".join(
        f"{k} · <b>{v}</b>" for k, v in summary
    )
    rich = "<h2>🤝 Партнёрская программа</h2>" + rich_table(summary)
    rows = (
        (cb(f"📥 Заявки ({counts['new_apps']})", 'adm:prt:apps:0',
            style='primary' if counts['new_apps'] else None),
         cb(f"💸 Выплаты ({counts['open_reqs']})", 'adm:prt:reqs',
            style='primary' if counts['open_reqs'] else None)),
        (cb(f"👥 Партнёры ({counts['active_cnt'] + counts['paused_cnt']})", 'adm:prt:list:0'),
         cb(f"💬 Сообщения ({counts['open_tickets']})", 'adm:prt:tickets',
            style='primary' if counts['open_tickets'] else None)),
        (cb('📊 Отчёт по партнёрам (30д)', 'adm:prt:report:30'),
         cb('⚙️ Настройки партнёрки', 'adm:prt:settings')),
    )
    await screen(target, text, reply_markup=kb(*rows), rich_html=rich,
                 rich_markup=kb(*rows, (cb('‹ Назад', 'adm:home'),)))


@partner_admin_router.callback_query(F.data == 'adm:prt')
async def partner_admin_hub(call: CallbackQuery, db: Database):
    await call.answer()
    await render_partner_admin_hub(call, db)


# --- Applications Review ---


async def _render_partner_apps(target: Message | CallbackQuery, db: Database, page: int = 0):
    items = await db.read(
        "SELECT * FROM partner_applications WHERE status='new' ORDER BY id DESC LIMIT ? OFFSET ?",
        (PAGE_SIZE + 1, page * PAGE_SIZE), many=True,
    )
    rows = [
        (cb(f"#{a['id']} · {a['project_name'][:24]} · {a['requested_pct']}% · {a['contact']}",
            f"adm:prt:app:{a['id']}"),)
        for a in items[:PAGE_SIZE]
    ]
    rows.extend((pager('adm:prt:apps', page, len(items) > PAGE_SIZE), (cb('◀️ Партнёры', 'adm:prt'),)))
    text = f"<b>📥 Заявки на сотрудничество</b>\nСтраница {page + 1}" + ('' if items else '\n\nНовых заявок пока нет.')
    await screen(target, text, reply_markup=kb(*rows))


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:apps:[0-9]{1,6}$'))
async def partner_apps_list(call: CallbackQuery, db: Database):
    await call.answer()
    await _render_partner_apps(call, db, int(call.data.rsplit(':', 1)[1]))


async def _render_app_card(target: Message | CallbackQuery, app: dict):
    aid = app['id']
    facts = [
        ('Заявка №', aid),
        ('Пользователь ID', app['user_id']),
        ('Контакт', app['contact']),
        ('Проект', app['project_name']),
        ('Объём / запрос', f"{app['volume_tier']} ({app['requested_pct']}%)"),
        ('Источник', app['traffic_source']),
        ('Стабильность / планы', app['stability_note'] or '—'),
        ('Комментарий', app['comment'] or '—'),
        ('Статус', app['status']),
    ]
    text = f"<b>📥 Заявка на партнёрство #{aid}</b>\n\n" + "\n".join(f"{k} · <b>{esc(str(v))}</b>" for k, v in facts)
    rich = f"<h2>📥 Заявка на партнёрство #{aid}</h2>" + rich_table(facts)
    rows = []
    if app['status'] == 'new':
        rows.extend(partner_approve_rows(aid))
    if (app.get('contact') or '').startswith('@'):
        rows.append((link(f"💬 Написать {app['contact']}", f"https://t.me/{app['contact'][1:]}"),))
    rows.append((cb('◀️ К заявкам', 'adm:prt:apps:0'), cb('🤝 Меню партнёрки', 'adm:prt')))
    await screen(target, text, reply_markup=kb(*rows), rich_html=rich)


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:app:[0-9]{1,12}$'))
async def partner_app_detail(call: CallbackQuery, db: Database):
    aid = int(call.data.rsplit(':', 1)[1])
    app = await db.read('SELECT * FROM partner_applications WHERE id=?', (aid,))
    if not app:
        return await call.answer('Заявка не найдена.', show_alert=True)
    await call.answer()
    await _render_app_card(call, app)


async def _approve_application(db: Database, bot: Bot, admin_id: int, app_id: int, share_pct: int) -> dict | None:
    timestamp = now()

    def txn(con):
        app = con.execute('SELECT * FROM partner_applications WHERE id=?', (app_id,)).fetchone()
        if not app or app['status'] != 'new':
            return None
        con.execute("UPDATE partner_applications SET status='approved', reviewed_at=?, reviewed_by=? WHERE id=?",
                    (timestamp, admin_id, app_id))
        con.execute("""INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at)
            VALUES(?,?,?,?,'active',?)
            ON CONFLICT(user_id) DO UPDATE SET project_name=excluded.project_name,
                contact=excluded.contact, share_pct=excluded.share_pct, status='active'""",
            (app['user_id'], app['project_name'], app['contact'], share_pct, timestamp))
        return dict(app)

    approved = await db.atomic(txn)
    if not approved:
        return None
    await db.audit(admin_id, 'partner_approve', f"app={app_id}:uid={approved['user_id']}:pct={share_pct}")
    await _notify_user(
        bot,
        approved['user_id'],
        f"🎉 <b>Заявка №{app_id} одобрена!</b>\n\n"
        f"Проект: <b>{esc(approved['project_name'])}</b>\n"
        f"Утверждённая ставка: <b>{share_pct}%</b> от чистой выручки.\n\n"
        "Открывайте личный кабинет и подключайте первый канал:",
        markup=kb((cb('📊 Открыть кабинет партнёра', 'prt:home', style='success'),)),
    )
    return approved


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:appok:[0-9]{1,12}:[0-9]{1,2}$'))
async def partner_app_approve(call: CallbackQuery, bot: Bot, db: Database):
    _, _, _, raw_id, raw_pct = call.data.split(':')
    app_id, pct = int(raw_id), int(raw_pct)
    if not 1 <= pct <= 95:
        return await call.answer('Некорректный процент (1–95%).', show_alert=True)
    approved = await _approve_application(db, bot, call.from_user.id, app_id, pct)
    if not approved:
        return await call.answer('Заявка уже обработана или не найдена.', show_alert=True)
    await call.answer(f'Одобрено: {pct}%')
    await _render_partner_card(call, db, approved['user_id'], '7')


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:apppct:[0-9]{1,12}$'))
async def partner_app_custom_pct_start(call: CallbackQuery, state: FSMContext, db: Database):
    app_id = int(call.data.rsplit(':', 1)[1])
    app = await db.read('SELECT * FROM partner_applications WHERE id=?', (app_id,))
    if not app or app['status'] != 'new':
        return await call.answer('Заявка уже обработана или не найдена.', show_alert=True)
    await state.set_state(AdminPartnerState.custom_pct)
    await state.update_data(mode='app', target_id=app_id)
    await call.answer()
    await screen(call, f"<b>✏️ Ставка для заявки #{app_id}</b>\n\nВведите процент партнёра целым числом от 1 до 95 (например <code>75</code>):",
                 reply_markup=form_nav('◀️ Отменить', f'adm:prt:app:{app_id}'))


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:apprej:[0-9]{1,12}$'))
async def partner_app_reject(call: CallbackQuery, bot: Bot, db: Database):
    app_id = int(call.data.rsplit(':', 1)[1])
    timestamp = now()

    def txn(con):
        app = con.execute('SELECT * FROM partner_applications WHERE id=?', (app_id,)).fetchone()
        if not app or app['status'] != 'new':
            return None
        con.execute("UPDATE partner_applications SET status='rejected', reviewed_at=?, reviewed_by=? WHERE id=?",
                    (timestamp, call.from_user.id, app_id))
        return dict(app)

    rejected = await db.atomic(txn)
    if not rejected:
        return await call.answer('Заявка уже обработана или не найдена.', show_alert=True)
    await db.audit(call.from_user.id, 'partner_reject', f"app={app_id}:uid={rejected['user_id']}")
    await _notify_user(
        bot,
        rejected['user_id'],
        f"Спасибо за заявку по проекту «{esc(rejected['project_name'])}». "
        "Сейчас мы не готовы подключить этот проект к партнёрской программе.",
    )
    await call.answer('Заявка отклонена.')
    await _render_partner_apps(call, db, 0)


# --- Partners List, Detail Card, Rate & Status & Channel Detach ---


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:list:[0-9]{1,6}$'))
async def partner_list(call: CallbackQuery, db: Database):
    await call.answer()
    page = int(call.data.rsplit(':', 1)[1])
    items = await db.read(
        """SELECT p.*, (SELECT COUNT(*) FROM welcome_channels c WHERE c.partner_id=p.user_id AND c.owner_type='partner') AS ch_cnt
           FROM partners p ORDER BY p.status='active' DESC, p.created_at DESC LIMIT ? OFFSET ?""",
        (PAGE_SIZE + 1, page * PAGE_SIZE), many=True,
    )
    rows = [
        (cb(f"{'🟢' if p['status'] == 'active' else '⛔'} {p['project_name'][:24]} · {p['share_pct']}% · {p['ch_cnt']} кан.",
            f"adm:prt:card:{p['user_id']}:7"),)
        for p in items[:PAGE_SIZE]
    ]
    rows.extend((pager('adm:prt:list', page, len(items) > PAGE_SIZE), (cb('◀️ Партнёры', 'adm:prt'),)))
    await screen(call, f"<b>👥 Партнёры</b>\nСтраница {page + 1}" + ('' if items else '\n\nПартнёров пока нет.'),
                 reply_markup=kb(*rows))


async def _render_partner_card(target: Message | CallbackQuery, db: Database, partner_id: int, period: str = '7'):
    partner = await db.read('SELECT * FROM partners WHERE user_id=?', (partner_id,))
    if not partner:
        return
    cfg = await partner_settings(db)
    star_usd = _usd_from_str(cfg, 'partner_star_usd', float(DEFAULT_SETTINGS['partner_star_usd']))
    stats = await partner_dashboard_stats(db, partner_id, _period_days(period))
    bal = await partner_balance(db, partner_id)
    channels = await partner_channels_list(db, partner_id)
    owner_rub = round(stats['rub_net'] - stats['partner_rub'], 2)
    owner_stars = stats['stars_gross'] - stats['partner_stars']

    p_title = _PERIOD_TITLES[period]
    cr_text = _conversion(stats['cohort_buyers'], stats['applicants'])
    orders_line = f"{fmt_rub(stats['orders'])} зак. ({fmt_rub(stats['buyers'])} пок.)"
    if stats['avg_check_rub'] is not None:
        orders_line += f" · ср. ~{fmt_money(stats['avg_check_rub'])} ₽"
    facts = [
        ('ID / Контакт', f"{partner_id} · {partner['contact'] or '—'}"),
        ('Ставка / Статус', f"{partner['share_pct']}% · {'Активен' if partner['status'] == 'active' else 'Приостановлен'}"),
        ('Каналы', len(channels)),
        (f'Воронка ({p_title})', f"{fmt_rub(stats['applicants'])} заяв. → {fmt_rub(stats['started'])} /start · CR {cr_text}"),
        (f'Оплаты ({p_title})', orders_line),
        ('Доля партнёра (период)', f"{fmt_money(stats['partner_rub'])} ₽ · {fmt_rub(stats['partner_stars'])} ⭐"),
        ('Ваша доля (период)', f"{fmt_money(owner_rub)} ₽ · {fmt_rub(owner_stars)} ⭐"),
    ]
    if stats['refunded_orders']:
        facts.append((
            'Возвраты за период',
            f"{fmt_rub(stats['refunded_orders'])} шт. · {fmt_money(stats['refunded_rub'])} ₽ · {fmt_rub(stats['refunded_stars'])} ⭐",
        ))
    if stats['cactus_pending']:
        facts.append(('CactusPay без сверки', f"{fmt_rub(stats['cactus_pending'])} опл."))
    bal_facts = [
        ('К выплате сейчас', f"{fmt_money(bal['available_rub'])} ₽ · {fmt_rub(bal['available_stars'])} ⭐ ({_stars_usd_text(bal['available_stars'], star_usd)})"),
        ('Stars в холде', f"{fmt_rub(bal['hold_stars'])} ⭐"),
    ]
    if bal['hold_rub']:
        bal_facts.append(('Рубли в холде Merchant001', f"{fmt_money(bal['hold_rub'])} ₽"))
    if bal.get('next_unlock_at'):
        bal_facts.append(('Ближайшая разблокировка', display_date(bal['next_unlock_at'])))
    bal_facts.append(('Выплачено всего', f"{fmt_money(bal['paid_rub'])} ₽ · {fmt_rub(bal['paid_stars'])} ⭐"))
    ch_lines = [
        (ch['title'][:36] or str(ch['chat_id']),
         f"ID {ch['chat_id']} · {fmt_rub(ch['applicants'])}→{fmt_rub(ch['started'])} · "
         f"{fmt_rub(ch['paid_orders'])} опл. · {fmt_money(ch['partner_rub'])} ₽ / {fmt_rub(ch['partner_stars'])} ⭐")
        for ch in channels
    ]
    title = esc(partner['project_name'])
    text = (
        f"<b>👤 Партнёр · {title}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        + "\n".join(f"{k} · <b>{esc(str(v))}</b>" for k, v in facts)
        + "\n\n<b>Баланс (всё время)</b>\n"
        + "\n".join(f"{k} · <b>{esc(str(v))}</b>" for k, v in bal_facts)
    )
    if ch_lines:
        text += "\n\n<b>Подключённые каналы</b>\n" + "\n".join(f"{esc(k)} · <b>{v}</b>" for k, v in ch_lines)
    rich = (
        f"<h2>👤 {title}</h2>"
        "<h3>Показатели</h3>" + rich_table(facts)
        + "<h3>Баланс (всё время)</h3>" + rich_table(bal_facts)
        + ("<h3>Каналы</h3>" + rich_table(ch_lines) if ch_lines else '<p>Каналы ещё не подключены.</p>')
    )
    req_id = bal['open_request']['id'] if bal['open_request'] else 0
    rows = [
        tuple(
            cb(label, f'adm:prt:card:{partner_id}:{key}', style='primary' if key == period else None)
            for key, label in _PERIOD_LABELS.items()
        ),
        (cb('💸 Отметить выплату', f'adm:prt:pay:{partner_id}:{req_id}', style='success'),
         cb('✏️ Изменить %', f'adm:prt:rate:{partner_id}', style='primary')),
    ]
    if partner['status'] == 'active':
        rows.append((cb('⛔ Приостановить', f'adm:prt:status:{partner_id}:paused', style='danger'),))
    else:
        rows.append((cb('▶️ Активировать', f'adm:prt:status:{partner_id}:active', style='success'),))
    # Rich messages support at most 10 <tg-button-row> blocks; pair detach buttons above 5 channels.
    if len(channels) <= 5:
        for ch in channels:
            rows.append((cb(f"🔌 Отвязать {ch['title'][:22] or ch['chat_id']}", f"adm:prt:detach:{partner_id}:{ch['chat_id']}"),))
    else:
        capped = channels[:10]
        for idx in range(0, len(capped), 2):
            rows.append(tuple(
                cb(f"🔌 {ch['title'][:14] or ch['chat_id']}", f"adm:prt:detach:{partner_id}:{ch['chat_id']}")
                for ch in capped[idx:idx + 2]
            ))
    if (partner.get('contact') or '').startswith('@'):
        rows.append((link(f"💬 Написать {partner['contact']}", f"https://t.me/{partner['contact'][1:]}"),))
    rows.append((cb('◀️ Все партнёры', 'adm:prt:list:0'), cb('🤝 Меню', 'adm:prt')))
    await screen(target, text, reply_markup=kb(*rows), rich_html=rich)


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:card:[0-9]{1,18}:(1|7|30|all)$'))
async def partner_card_cb(call: CallbackQuery, db: Database):
    _, _, _, raw_id, period = call.data.split(':')
    pid = int(raw_id)
    if not await db.read('SELECT 1 FROM partners WHERE user_id=?', (pid,)):
        return await call.answer('Партнёр не найден.', show_alert=True)
    await call.answer()
    await _render_partner_card(call, db, pid, period)


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:rate:[0-9]{1,18}$'))
async def partner_rate_start(call: CallbackQuery, state: FSMContext, db: Database):
    pid = int(call.data.rsplit(':', 1)[1])
    partner = await db.read('SELECT * FROM partners WHERE user_id=?', (pid,))
    if not partner:
        return await call.answer('Партнёр не найден.', show_alert=True)
    await state.set_state(AdminPartnerState.custom_pct)
    await state.update_data(mode='partner', target_id=pid)
    await call.answer()
    await screen(
        call,
        f"<b>✏️ Изменить ставку партнёру «{esc(partner['project_name'])}»</b>\n"
        f"Текущая ставка: <b>{partner['share_pct']}%</b>.\n\n"
        "Введите новый процент (1–95). Он применится только к новым заказам и не изменит прошлые начисления:",
        reply_markup=form_nav('◀️ Отменить', f'adm:prt:card:{pid}:7'),
    )


@partner_admin_router.message(AdminPartnerState.custom_pct, ~F.text.startswith('/'))
async def partner_custom_pct_save(message: Message, state: FSMContext, bot: Bot, db: Database):
    raw = (message.text or '').strip()
    if not re.fullmatch(r'[0-9]{1,2}', raw) or not 1 <= int(raw) <= 95:
        return await message.answer('Введите целое число процентов от 1 до 95.')
    pct = int(raw)
    data = await state.get_data()
    mode, target_id = data['mode'], data['target_id']
    await state.clear()
    if mode == 'app':
        approved = await _approve_application(db, bot, message.from_user.id, target_id, pct)
        if not approved:
            return await message.answer('Заявка уже обработана или не найдена.', reply_markup=form_nav('📋 Заявки', 'adm:prt:apps:0'))
        return await _render_partner_card(message, db, approved['user_id'], '7')
    await db.execute('UPDATE partners SET share_pct=? WHERE user_id=?', (pct, target_id))
    await db.audit(message.from_user.id, 'partner_rate', f'uid={target_id}:pct={pct}')
    await _notify_user(bot, target_id, f"📈 Ваша партнёрская ставка обновлена: <b>{pct}%</b> (применяется к новым заказам).")
    await _render_partner_card(message, db, target_id, '7')


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:status:[0-9]{1,18}:(active|paused)$'))
async def partner_status_toggle(call: CallbackQuery, bot: Bot, db: Database):
    _, _, _, raw_id, status = call.data.split(':')
    pid = int(raw_id)

    def txn(con):
        row = con.execute('SELECT * FROM partners WHERE user_id=?', (pid,)).fetchone()
        if not row:
            return None
        con.execute('UPDATE partners SET status=? WHERE user_id=?', (status, pid))
        if status == 'paused':
            con.execute("UPDATE welcome_channels SET enabled=0 WHERE partner_id=? AND owner_type='partner'", (pid,))
        return dict(row)

    partner = await db.atomic(txn)
    if not partner:
        return await call.answer('Партнёр не найден.', show_alert=True)
    await db.audit(call.from_user.id, 'partner_status', f'uid={pid}:status={status}')
    await _notify_user(
        bot, pid,
        '▶️ Ваш партнёрский кабинет снова активирован!' if status == 'active'
        else '⛔ Ваш партнёрский кабинет приостановлен администратором.',
    )
    await call.answer('Статус обновлён.')
    await _render_partner_card(call, db, pid, '7')


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:detach:[0-9]{1,18}:-[0-9]{1,16}$'))
async def partner_detach_channel(call: CallbackQuery, bot: Bot, db: Database):
    _, _, _, raw_pid, raw_cid = call.data.split(':')
    pid, chat_id = int(raw_pid), int(raw_cid)
    changed = await db.execute(
        "UPDATE welcome_channels SET owner_type='owner', partner_id=NULL, enabled=0, auto_approve=0 WHERE chat_id=? AND partner_id=?",
        (chat_id, pid),
    )
    if not changed:
        return await call.answer('Канал уже отвязан.', show_alert=True)
    await db.audit(call.from_user.id, 'partner_detach_channel', f'uid={pid}:chat={chat_id}')
    await _notify_user(bot, pid, f"🔌 Канал ID <code>{chat_id}</code> отвязан администратором от вашего партнёрского кабинета.")
    await call.answer('Канал отвязан от партнёра.')
    await _render_partner_card(call, db, pid, '7')


# --- Payout Requests & Payout Recording ---


@partner_admin_router.callback_query(F.data == 'adm:prt:reqs')
async def partner_payout_reqs(call: CallbackQuery, db: Database):
    await call.answer()
    reqs = await db.read("""SELECT r.*, p.project_name, p.contact FROM partner_payout_requests r
        JOIN partners p ON p.user_id=r.partner_id
        WHERE r.status='open' ORDER BY r.id DESC""", many=True)
    rows = [
        (cb(f"#{r['id']} · {r['project_name'][:20]} · {fmt_money(r['requested_rub'])} ₽ / {r['requested_stars']} ⭐",
            f"adm:prt:pay:{r['partner_id']}:{r['id']}"),)
        for r in reqs[:15]
    ]
    rows.append((cb('◀️ Партнёры', 'adm:prt'),))
    text = "<b>💸 Запросы на выплату</b>\n\n" + (
        "\n\n".join(
            f"<b>#{r['id']} · {esc(r['project_name'])}</b> ({esc(r['contact'])})\n"
            f"Остаток по запросу: {fmt_money(r['requested_rub'])} ₽ · {fmt_rub(r['requested_stars'])} ⭐\n"
            f"Комментарий: {esc(r['wallet_note'] or '—')}"
            for r in reqs[:15]
        ) if reqs else 'Открытых запросов на выплату нет.'
    )
    await screen(call, text, reply_markup=kb(*rows))


async def _prompt_payout_stars(target: Message | CallbackQuery, state: FSMContext, db: Database, pid: int, req_id: int, rub: float):
    bal = await partner_balance(db, pid)
    avail_stars = max(0, bal['available_stars'])
    await state.set_state(AdminPartnerState.payout_stars)
    await state.update_data(pid=pid, req_id=req_id, rub=rub)
    rows = []
    if avail_stars > 0:
        rows.append((cb(f'Выплатить все {fmt_rub(avail_stars)} ⭐', f'adm:prt:paybtn:stars:{avail_stars}', style='success'),))
    rows.append((cb('0 ⭐ (только рубли)', 'adm:prt:paybtn:stars:0'),))
    rows.append((cb('◀️ Отменить', f'adm:prt:card:{pid}:7'),))
    await screen(
        target,
        f"<b>💸 Выплата партнёру · Шаг 2/3</b>\n"
        f"К выплате в рублях: <b>{fmt_money(rub)} ₽</b>\n"
        f"Доступно Stars: <b>{fmt_rub(bal['available_stars'])} ⭐</b>\n\n"
        "Введите количество ⭐ к списанию (целое число ≥ 0) или нажмите кнопку:",
        reply_markup=kb(*rows),
    )


async def _prompt_payout_note(target: Message | CallbackQuery, state: FSMContext, pid: int, rub: float, stars: int):
    await state.set_state(AdminPartnerState.payout_note)
    await state.update_data(stars=stars)
    rows = (
        (cb('Сохранить без комментария', 'adm:prt:paybtn:note', style='success'),),
        (cb('◀️ Отменить', f'adm:prt:card:{pid}:7'),),
    )
    await screen(
        target,
        f"<b>💸 Выплата партнёру · Шаг 3/3</b>\n"
        f"Сумма: <b>{fmt_money(rub)} ₽</b> + <b>{fmt_rub(stars)} ⭐</b>\n\n"
        "Введите комментарий (например <code>USDT TRC20</code>) или нажмите кнопку:",
        reply_markup=kb(*rows),
    )


async def _commit_payout(target: Message | CallbackQuery, bot: Bot, db: Database, state: FSMContext,
                         admin_id: int, note: str):
    data = await state.get_data()
    pid, req_id, rub, stars = data['pid'], data['req_id'], round(float(data['rub']), 2), int(data['stars'])
    await state.clear()
    back = form_nav('◀️ К партнёру', f'adm:prt:card:{pid}:7')
    if not math.isfinite(rub) or rub < 0 or stars < 0 or (rub == 0 and stars == 0):
        if isinstance(target, CallbackQuery):
            await target.answer('Проверьте сумму выплаты.', show_alert=True)
        return await screen(target, '❌ Укажите положительную сумму в ₽ и/или ⭐.', reply_markup=back)
    cfg = await partner_settings(db)
    star_usd = _usd_from_str(cfg, 'partner_star_usd', float(DEFAULT_SETTINGS['partner_star_usd']))
    usd_rub = _usd_from_str(cfg, 'partner_usd_rub', float(DEFAULT_SETTINGS['partner_usd_rub']))
    usd_eq = round(rub / usd_rub + stars * star_usd, 2)
    timestamp = now()

    def txn(con):
        if not con.execute('SELECT 1 FROM partners WHERE user_id=?', (pid,)).fetchone():
            return 'Партнёр не найден.'
        bal = partner_balance_con(con, pid, timestamp)
        request = bal['open_request']
        if req_id and (not request or request['id'] != req_id):
            return 'Запрос выплаты уже закрыт или относится к другому партнёру.'
        if req_id and list(data.get('request_amounts') or []) != [request['requested_rub'], request['requested_stars']]:
            return 'Запрос выплаты изменился. Откройте его заново.'
        available_rub = max(0, bal['available_rub'])
        available_stars = max(0, bal['available_stars'])
        if rub > available_rub or stars > available_stars:
            return f'Баланс изменился. Доступно {fmt_money(available_rub)} ₽ и {fmt_rub(available_stars)} ⭐.'
        con.execute("""INSERT INTO partner_payouts
            (partner_id,amount_rub,amount_stars,usd_equivalent,method_note,admin_id,created_at)
            VALUES(?,?,?,?,?,?,?)""", (pid, rub, stars, usd_eq, note, admin_id, timestamp))
        if request:
            remaining_rub = round(max(0, min(request['requested_rub'], available_rub) - rub), 2)
            remaining_stars = max(0, min(request['requested_stars'], available_stars) - stars)
            if remaining_rub or remaining_stars:
                con.execute('UPDATE partner_payout_requests SET requested_rub=?, requested_stars=? WHERE id=?',
                            (remaining_rub, remaining_stars, request['id']))
            else:
                con.execute("UPDATE partner_payout_requests SET status='paid', resolved_at=? WHERE id=?",
                            (timestamp, request['id']))
        return None

    error = await db.atomic(txn)
    if isinstance(target, CallbackQuery):
        await target.answer(error or 'Выплата зафиксирована.', show_alert=bool(error))
    if error:
        return await screen(target, esc(error), reply_markup=back)
    await db.audit(admin_id, 'partner_payout', f'uid={pid}:rub={rub}:stars={stars}')
    parts = ([f"{fmt_money(rub)} ₽"] if rub > 0 else []) + ([f"{fmt_rub(stars)} ⭐"] if stars > 0 else [])
    await _notify_user(
        bot, pid,
        f"💸 <b>Зафиксирована выплата: {' + '.join(parts)}</b>\n"
        + (f"Комментарий: <b>{esc(note)}</b>\n" if note else '')
        + "Баланс в личном кабинете обновлён.",
        markup=kb((cb('📊 Открыть кабинет', 'prt:home'),)),
    )
    await _render_partner_card(target, db, pid, '7')


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:pay:[0-9]{1,18}:[0-9]{1,12}$'))
async def partner_payout_start(call: CallbackQuery, state: FSMContext, db: Database):
    _, _, _, raw_pid, raw_req = call.data.split(':')
    pid, req_id = int(raw_pid), int(raw_req)
    partner = await db.read('SELECT * FROM partners WHERE user_id=?', (pid,))
    if not partner:
        return await call.answer('Партнёр не найден.', show_alert=True)
    bal = await partner_balance(db, pid)
    request = bal['open_request']
    if req_id and (not request or request['id'] != req_id):
        return await call.answer('Запрос выплаты уже закрыт или относится к другому партнёру.', show_alert=True)
    avail_rub = max(0.0, round(bal['available_rub'], 2))
    await state.set_state(AdminPartnerState.payout_rub)
    await state.update_data(pid=pid, req_id=req_id,
                            request_amounts=[request['requested_rub'], request['requested_stars']] if req_id else None)
    await call.answer()
    rows = []
    if avail_rub > 0:
        rows.append((cb(f'Выплатить все {fmt_money(avail_rub)} ₽', f'adm:prt:paybtn:rub:{avail_rub}', style='success'),))
    rows.append((cb('0 ₽ (только Stars)', 'adm:prt:paybtn:rub:0'),))
    rows.append((cb('◀️ Отменить', f'adm:prt:card:{pid}:7'),))
    await screen(
        call,
        f"<b>💸 Выплата · {esc(partner['project_name'])} (Шаг 1/3)</b>\n"
        f"Доступно: <b>{fmt_money(bal['available_rub'])} ₽</b> и <b>{fmt_rub(bal['available_stars'])} ⭐</b>\n\n"
        "Введите сумму в рублях к списанию (≥ 0) или нажмите кнопку:",
        reply_markup=kb(*rows),
    )


@partner_admin_router.callback_query(AdminPartnerState.payout_rub, F.data.regexp(r'^adm:prt:paybtn:rub:[0-9]+(?:\.[0-9]+)?$'))
async def partner_payout_rub_btn(call: CallbackQuery, state: FSMContext, db: Database):
    rub = round(float(call.data.rsplit(':', 1)[1]), 2)
    data = await state.get_data()
    await call.answer()
    await _prompt_payout_stars(call, state, db, data['pid'], data['req_id'], rub)


@partner_admin_router.message(AdminPartnerState.payout_rub, ~F.text.startswith('/'))
async def partner_payout_rub_text(message: Message, state: FSMContext, db: Database):
    raw = (message.text or '').strip().replace(',', '.')
    try:
        rub = round(float(raw), 2)
        if not 0 <= rub <= 100_000_000:
            raise ValueError
    except ValueError:
        return await message.answer('Введите неотрицательную сумму в рублях (например <code>15000</code> или <code>0</code>).')
    data = await state.get_data()
    await _prompt_payout_stars(message, state, db, data['pid'], data['req_id'], rub)


@partner_admin_router.callback_query(AdminPartnerState.payout_stars, F.data.regexp(r'^adm:prt:paybtn:stars:[0-9]+$'))
async def partner_payout_stars_btn(call: CallbackQuery, state: FSMContext):
    stars = int(call.data.rsplit(':', 1)[1])
    data = await state.get_data()
    await call.answer()
    await _prompt_payout_note(call, state, data['pid'], data['rub'], stars)


@partner_admin_router.message(AdminPartnerState.payout_stars, ~F.text.startswith('/'))
async def partner_payout_stars_text(message: Message, state: FSMContext):
    raw = (message.text or '').strip()
    if not re.fullmatch(r'[0-9]{1,9}', raw):
        return await message.answer('Введите целое неотрицательное количество Stars (например <code>5000</code> или <code>0</code>).')
    data = await state.get_data()
    await _prompt_payout_note(message, state, data['pid'], data['rub'], int(raw))


@partner_admin_router.callback_query(AdminPartnerState.payout_note, F.data == 'adm:prt:paybtn:note')
async def partner_payout_note_btn(call: CallbackQuery, bot: Bot, db: Database, state: FSMContext):
    await _commit_payout(call, bot, db, state, call.from_user.id, '')


@partner_admin_router.message(AdminPartnerState.payout_note, ~F.text.startswith('/'))
async def partner_payout_note_text(message: Message, bot: Bot, db: Database, state: FSMContext):
    note = ' '.join((message.text or '').split()).strip()[:160]
    await _commit_payout(message, bot, db, state, message.from_user.id, '' if note == '-' else note)


# --- Tickets, P&L Report & Settings ---


@partner_admin_router.callback_query(F.data == 'adm:prt:tickets')
async def partner_tickets_list(call: CallbackQuery, db: Database):
    await call.answer()
    items = await db.read("""SELECT t.*, p.project_name FROM partner_tickets t
        JOIN partners p ON p.user_id=t.partner_id
        WHERE t.replied_at IS NULL ORDER BY t.id DESC LIMIT 12""", many=True)
    rows = [
        (cb(f"#{t['id']} · {t['project_name'][:24]}", f"adm:prt:reply:{t['id']}", style='primary'),)
        for t in items
    ]
    rows.append((cb('◀️ Партнёры', 'adm:prt'),))
    text = "<b>💬 Сообщения от партнёров</b>\n\n" + (
        "\n\n".join(f"<b>#{t['id']} · {esc(t['project_name'])}</b>\n{esc(t['body'][:300])}" for t in items)
        if items else 'Неотвеченных обращений нет.'
    )
    await screen(call, text, reply_markup=kb(*rows))


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:reply:[0-9]{1,12}$'))
async def partner_ticket_reply_start(call: CallbackQuery, state: FSMContext, db: Database):
    tid = int(call.data.rsplit(':', 1)[1])
    ticket = await db.read('SELECT * FROM partner_tickets WHERE id=? AND replied_at IS NULL', (tid,))
    if not ticket:
        return await call.answer('Обращение уже закрыто или не найдено.', show_alert=True)
    await state.set_state(AdminPartnerState.ticket_reply)
    await state.update_data(ticket_id=tid)
    await call.answer()
    await screen(call, f"<b>💬 Ответ на обращение партнёра #{tid}</b>\n\n{esc(ticket['body'][:1500])}\n\nПришлите текст ответа:",
                 reply_markup=form_nav('◀️ Отменить', 'adm:prt:tickets'))


@partner_admin_router.message(AdminPartnerState.ticket_reply, ~F.text.startswith('/'))
async def partner_ticket_reply_send(message: Message, state: FSMContext, bot: Bot, db: Database):
    body = (message.text or '').strip()
    if not body or len(body) > 2000:
        return await message.answer('Напишите ответ текстом до 2000 символов.')
    tid = (await state.get_data())['ticket_id']
    stamp = now()
    ticket = await db.atomic(
        lambda con: con.execute(
            "UPDATE partner_tickets SET replied_at=?, admin_id=?, reply_text=? WHERE id=? AND replied_at IS NULL RETURNING partner_id",
            (stamp, message.from_user.id, body, tid),
        ).fetchone()
    )
    await state.clear()
    if not ticket:
        return await message.answer('Обращение уже обработано.', reply_markup=form_nav('◀️ Партнёры', 'adm:prt'))
    delivered = await _notify_user(bot, ticket['partner_id'], f"💬 <b>Ответ менеджера на сообщение #{tid}</b>\n\n{esc(body)}")
    if not delivered:
        await db.execute("UPDATE partner_tickets SET replied_at=NULL, admin_id=NULL, reply_text=NULL WHERE id=?", (tid,))
        return await message.answer('Telegram не подтвердил доставку. Попробуйте позже.', reply_markup=form_nav('◀️ Партнёры', 'adm:prt'))
    await db.audit(message.from_user.id, 'partner_reply', str(tid))
    await screen(message, f'✅ Ответ партнёру на обращение #{tid} отправлен.',
                 reply_markup=form_nav('◀️ К обращениям', 'adm:prt:tickets'))


_REPORT_PAGE_SIZE = 5


@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:report:(1|7|30|all)(?::([0-9]{1,5}))?$'))
async def partner_pnl_report_cb(call: CallbackQuery, db: Database):
    await call.answer()
    parts = call.data.split(':')
    period = parts[3]
    requested_page = int(parts[4]) if len(parts) > 4 else 0
    rows_data = await partners_report(db, _period_days(period))
    total_pages = max(1, math.ceil(len(rows_data) / _REPORT_PAGE_SIZE))
    page = min(requested_page, total_pages - 1)
    page_rows = rows_data[page * _REPORT_PAGE_SIZE:(page + 1) * _REPORT_PAGE_SIZE]

    heading = f"📊 Сверка по партнёрам · {_PERIOD_TITLES[period]}"
    buttons = [_prt_period_buttons('adm:prt:report', period)]
    tot_prt_rub = round(sum(float(r['partner_rub'] or 0) for r in rows_data), 2)
    tot_prt_stars = sum(int(r['partner_stars'] or 0) for r in rows_data)
    tot_own_rub = round(sum(float(r['net_rub'] or 0) - float(r['partner_rub'] or 0) for r in rows_data), 2)
    tot_own_stars = sum(int(r['gross_stars'] or 0) - int(r['partner_stars'] or 0) for r in rows_data)
    tot_due_rub = round(sum(max(0, float(r['due_rub'] or 0)) for r in rows_data), 2)
    tot_due_stars = sum(max(0, int(r['due_stars'] or 0)) for r in rows_data)
    tot_overpaid_rub = round(sum(max(0, -float(r['due_rub'] or 0)) for r in rows_data), 2)
    tot_overpaid_stars = sum(max(0, -int(r['due_stars'] or 0)) for r in rows_data)
    tot_hold_rub = round(sum(float(r['hold_rub'] or 0) for r in rows_data), 2)
    tot_hold_stars = sum(int(r['hold_stars'] or 0) for r in rows_data)
    tot_refunds = sum(int(r['refunded_orders'] or 0) for r in rows_data)
    tot_cactus = sum(int(r['cactus_pending'] or 0) for r in rows_data)

    plain_blocks = []
    rich_blocks = []
    for item in page_rows:
        owner_rub = round(float(item['net_rub'] or 0) - float(item['partner_rub'] or 0), 2)
        owner_stars = int(item['gross_stars'] or 0) - int(item['partner_stars'] or 0)
        due_rub = round(float(item['due_rub'] or 0), 2)
        due_stars = int(item['due_stars'] or 0)
        if due_rub == 0:
            due_rub = 0.0
        status_icon = '🟢' if item['status'] == 'active' else '⛔'
        p_rows = [
            ('Воронка', f"{fmt_rub(item['applicants'])} заяв. → {fmt_rub(item['started'])} /start"),
            ('Оплаты', f"{fmt_rub(item['orders'])} зак. ({fmt_rub(item['buyers'])} пок.)"),
            (f"Партнёру ({item['share_pct']}%)", f"{fmt_money(item['partner_rub'])} ₽ · {fmt_rub(item['partner_stars'])} ⭐"),
            ('Ваша доля', f"{fmt_money(owner_rub)} ₽ · {fmt_rub(owner_stars)} ⭐"),
        ]
        if item['refunded_orders']:
            p_rows.append(('Возвраты (период)', f"{fmt_rub(item['refunded_orders'])} шт."))
        if item['cactus_pending']:
            p_rows.append(('CactusPay без сверки', f"{fmt_rub(item['cactus_pending'])} опл."))
        if due_rub or due_stars:
            due_row_label = 'Переплата (всё время)' if (due_rub < 0 or due_stars < 0) else 'Долг (всё время)'
            p_rows.append((due_row_label, f"{fmt_money(due_rub)} ₽ · {fmt_rub(due_stars)} ⭐"))
        if item['hold_rub']:
            p_rows.append(('Рубли в холде Merchant001', f"{fmt_money(item['hold_rub'])} ₽"))
        if item['hold_stars']:
            p_rows.append(('Stars в холде', f"{fmt_rub(item['hold_stars'])} ⭐"))
        p_title = esc(item['project_name'][:32])
        plain_blocks.append(
            f"<b>{status_icon} {p_title}</b>\n" + "\n".join(f"{k} · <b>{v}</b>" for k, v in p_rows)
        )
        rich_blocks.append(f"<h3>{status_icon} {p_title}</h3>" + rich_table(p_rows))

        due_parts = []
        if due_rub:
            due_parts.append(f"{fmt_money(due_rub)} ₽")
        if due_stars:
            due_parts.append(f"{fmt_rub(due_stars)} ⭐")
        if due_rub < 0 or due_stars < 0:
            due_label = '↺ ' + ' · '.join(due_parts)
        else:
            due_label = ' · '.join(due_parts) if due_parts else '0 ₽'
        buttons.append((cb(f"{status_icon} {item['project_name'][:18]} · {due_label}",
                           f"adm:prt:card:{item['user_id']}:{period}"),))

    nav_pager = pager(f'adm:prt:report:{period}', page, (page + 1) * _REPORT_PAGE_SIZE < len(rows_data))
    if nav_pager:
        buttons.append(tuple(nav_pager))
    buttons.append((cb('◀️ Партнёры', 'adm:prt'), cb('📊 Общая аналитика', f'adm:stats:{period}')))

    summary_rows = [
        ('Партнёрам за период', f'{fmt_money(tot_prt_rub)} ₽ · {fmt_rub(tot_prt_stars)} ⭐'),
        ('Ваша доля за период', f'{fmt_money(tot_own_rub)} ₽ · {fmt_rub(tot_own_stars)} ⭐'),
        ('Доступный долг (всего)', f'{fmt_money(tot_due_rub)} ₽ · {fmt_rub(tot_due_stars)} ⭐'),
    ]
    if tot_overpaid_rub or tot_overpaid_stars:
        summary_rows.append(('Переплаты (долг за ним)', f'{fmt_money(tot_overpaid_rub)} ₽ · {fmt_rub(tot_overpaid_stars)} ⭐'))
    if tot_hold_stars:
        summary_rows.append(('Stars в холде (всего)', f'{fmt_rub(tot_hold_stars)} ⭐'))
    if tot_hold_rub:
        summary_rows.append(('Рубли в холде Merchant001', f'{fmt_money(tot_hold_rub)} ₽'))
    if tot_refunds:
        summary_rows.append(('Возвратов за период', f'{fmt_rub(tot_refunds)} шт.'))
    if tot_cactus:
        summary_rows.append(('CactusPay без сверки', f'{fmt_rub(tot_cactus)} опл.'))
    subtitle = f"Партнёров: {len(rows_data)} · Страница {page + 1} из {total_pages}" if total_pages > 1 else ''
    if rows_data:
        totals_line = '<b>Итого по всем партнёрам</b>\n' + '\n'.join(f'{k} · <b>{v}</b>' for k, v in summary_rows) + '\n\n'
        note = 'Для Merchant001 и несверенных платежей CactusPay используется расчётная ставка из настроек.'
        text = (f"<b>{heading}</b>" + (f"\n{subtitle}" if subtitle else '') + f"\n\n{totals_line}"
                + "\n\n".join(plain_blocks) + f"\n\n<i>{note}</i>")
        rich = (
            f"<h2>{heading}</h2>"
            + (f"<p>Партнёров: <b>{len(rows_data)}</b> · Страница {page + 1} из {total_pages}</p>" if subtitle else '')
            + "<h3>Итого за период</h3>" + rich_table(summary_rows)
            + ''.join(rich_blocks)
            + f"<footer>{note}</footer>"
        )
    else:
        empty = 'Партнёров пока нет.'
        text = f"<b>{heading}</b>\n\n{empty}"
        rich = f"<h2>{heading}</h2><p>{empty}</p>"
    await screen(call, text, reply_markup=kb(*buttons), rich_html=rich)


async def _render_partner_settings(call: CallbackQuery, db: Database, *, notice: str = ''):
    cfg = await partner_settings(db)
    visible = cfg['partners_visible'] == '1'
    fx_src = fx_source_label(cfg['partner_usd_rub_mode'], cfg['partner_usd_rub_source'])
    star_usd = _usd_from_str(cfg, 'partner_star_usd', float(DEFAULT_SETTINGS['partner_star_usd']))
    usd_rub = _usd_from_str(cfg, 'partner_usd_rub', float(DEFAULT_SETTINGS['partner_usd_rub']))
    facts = [
        ('Кнопка «Сотрудничество»', 'Видна в Профиле и Помощи' if visible else 'Скрыта'),
        ('Расчётная комиссия CactusPay и 2328', f"{cfg['partner_sbp_fee_pct']}%"),
        ('Расчётная комиссия Merchant001', f"{cfg['partner_merchant001_fee_pct']}%"),
        ('Холд Merchant001 с момента подтверждения', f"{cfg['partner_merchant001_hold_days']} дн."),
        ('Комиссия CryptoBot', f"{cfg['partner_crypto_fee_pct']}%"),
        ('Холд Telegram Stars', f"{cfg['partner_stars_hold_days']} дн."),
        ('Мин. запрос выплаты', f"{cfg['partner_min_payout_rub']} ₽"),
        ('Оценка Stars / USD', f"${star_usd:g} · {usd_rub:g} ₽/$ = {fmt_money(star_usd * usd_rub)} ₽/⭐ ({fx_src})"),
    ]
    rows = [
        (cb('👁 Скрыть «Сотрудничество»' if visible else '👁 Показать «Сотрудничество»',
            f'adm:prt:vis:{int(not visible)}', style='danger' if visible else 'success'),),
        *((cb(label, f'adm:prt:cfg:{key}'),)
          for key, (label, *_) in PRT_SETTING_META.items()
          if key not in ('partner_star_usd', 'partner_usd_rub')),
        (cb('⭐ Курс $/⭐', 'adm:prt:cfg:partner_star_usd'),
         cb('💵 Курс ₽/$', 'adm:prt:cfg:partner_usd_rub')),
        (cb('🔄 Обновить курс USD по ЦБ РФ', 'adm:prt:fxsync'),),
        (cb('◀️ Партнёры', 'adm:prt'),),
    ]
    head = "<b>⚙️ Настройки партнёрки</b>" + (f"\n\n{notice}" if notice else '')
    text = f"{head}\n\n" + "\n".join(f"{k} · <b>{esc(v)}</b>" for k, v in facts)
    rich_head = "<h2>⚙️ Настройки партнёрки</h2>" + (f"<p>{notice}</p>" if notice else '')
    await screen(call, text, reply_markup=kb(*rows), rich_html=rich_head + rich_table(facts))


@partner_admin_router.callback_query(F.data == 'adm:prt:settings')
@partner_admin_router.callback_query(F.data.regexp(r'^adm:prt:vis:[01]$'))
async def partner_settings_screen(call: CallbackQuery, db: Database):
    if call.data.startswith('adm:prt:vis:'):
        val = call.data.rsplit(':', 1)[1]
        await db.set_setting('partners_visible', val)
        await db.audit(call.from_user.id, 'partner_setting', f'partners_visible={val}')
    await call.answer()
    await _render_partner_settings(call, db)


@partner_admin_router.callback_query(F.data == 'adm:prt:fxsync')
async def partner_fx_sync(call: CallbackQuery, db: Database):
    ok, rate, reason = await sync_cbr_usd_rub(db, force=True)
    if ok and rate is not None:
        await call.answer(f'Курс обновлён по ЦБ РФ: {rate:.2f} ₽/$')
        notice = f'✅ Курс USD обновлён по ЦБ РФ: <b>{fmt_money(rate)} ₽/$</b>.'
    else:
        await call.answer('ЦБ РФ временно недоступен, оставлен текущий курс.', show_alert=True)
        notice = f'⚠️ Не удалось получить курс ЦБ РФ ({esc(reason)}), сохранён текущий.'
    await _render_partner_settings(call, db, notice=notice)


@partner_admin_router.callback_query(F.data.startswith('adm:prt:cfg:'))
async def partner_setting_start(call: CallbackQuery, state: FSMContext, db: Database):
    key = call.data.split(':', 3)[3]
    if key not in PRT_SETTING_META:
        return await call.answer('Неизвестная настройка.', show_alert=True)
    label, low, high, is_float = PRT_SETTING_META[key]
    current = (await partner_settings(db))[key]
    await state.set_state(AdminPartnerState.setting)
    await state.update_data(key=key)
    await call.answer()
    hint = f"От {low:g} до {high:g}" + (" (можно с точкой, например 12.5)" if is_float else " (целое число)")
    await screen(
        call,
        f"<b>{esc(label)}</b>\nТекущее значение: <code>{esc(current)}</code>\n\n"
        f"Пришлите новое значение. {hint}. «-» — сбросить к умолчанию.",
        reply_markup=form_nav('◀️ Отменить', 'adm:prt:settings'),
    )


@partner_admin_router.message(AdminPartnerState.setting, ~F.text.startswith('/'))
async def partner_setting_save(message: Message, state: FSMContext, db: Database):
    key = (await state.get_data())['key']
    label, low, high, is_float = PRT_SETTING_META[key]
    raw = (message.text or '').strip().replace(',', '.')
    if raw == '-':
        value = DEFAULT_SETTINGS[key]
    else:
        try:
            num = float(raw) if is_float else int(raw)
            if not is_float and not re.fullmatch(r'[0-9]{1,8}', raw):
                raise ValueError
            if not low <= num <= high:
                raise ValueError
        except ValueError:
            return await message.answer(f'Введите {"число" if is_float else "целое число"} от {low:g} до {high:g}.')
        value = f'{num:g}' if is_float else str(num)
    await db.set_setting(key, value)
    extra_note = ''
    if key == 'partner_usd_rub':
        if raw == '-':
            await db.set_setting('partner_usd_rub_mode', 'auto')
            await db.set_setting('partner_usd_rub_source', 'default')
            await db.set_setting('partner_usd_rub_updated_at', now())
            extra_note = '\nАвтообновление по ЦБ РФ снова включено.'
        else:
            await db.set_setting('partner_usd_rub_mode', 'manual')
            await db.set_setting('partner_usd_rub_source', 'manual')
            await db.set_setting('partner_usd_rub_updated_at', now())
            extra_note = '\nКурс зафиксирован вручную (автообновление ЦБ приостановлено; «-» вернёт авто).'
    await db.audit(message.from_user.id, 'partner_setting', f'{key}={value}')
    await state.clear()
    await screen(message, f'✅ Сохранено: <b>{esc(label)}</b> = <code>{esc(value)}</code>{extra_note}',
                 reply_markup=form_nav('⚙️ Настройки партнёрки', 'adm:prt:settings'))
