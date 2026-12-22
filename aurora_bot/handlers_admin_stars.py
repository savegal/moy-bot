"""Admin UI for Telegram Stars receiver bots, routing, diagnostics, and analytics."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .admin_ui import form_nav, pager, screen, short_date
from .db import Database
from .stars_analytics import (
    STARS_HOLD_DAYS,
    all_receivers_overview,
    format_star_nanos,
    hold_estimate,
    receiver_metrics,
    receiver_transactions,
    receiver_window_totals,
    sync_bot_ledger,
)
from .stars_receivers import (
    ForeignWebhookError,
    ROUTING_MODES,
    StarsReceiverError,
    StarsReceivers,
    admin_receiver_label,
)
from .stars_security import extract_bot_tokens, mask_bot_token, redact_secrets
from .ui import cb, esc, fmt_money, fmt_rub, kb, rich_paragraphs, rich_table

log = logging.getLogger(__name__)
stars_admin_router = Router(name='admin_stars')

RECEIVERS_PAGE_SIZE = 5
TX_PAGE_SIZE = 8
STARS_PERIODS = {'1': '24 часа', '7': '7 дней', '30': '30 дней', 'all': 'Всё время'}
STATUS_BADGE = {'active': '🟢', 'paused': '⏸', 'reserve': '⚪', 'archived': '🗄'}
STATUS_LABEL = {
    'active': 'Активна',
    'paused': 'Пауза',
    'reserve': 'В резерве',
    'archived': 'В архиве',
}


class AdminStarsState(StatesGroup):
    add_token = State()
    replace_token = State()
    display_name = State()
    cap_value = State()


def _stars_period_days(period: str) -> int | None:
    return None if period == 'all' else int(period)


def _fmt_stars(val: int | None) -> str:
    return f'{fmt_rub(val)} ⭐' if val is not None else '—'


def _fmt_usd(val: float | None) -> str:
    if val is None:
        return '—'
    return f'${val:,.2f}'.replace(',', ' ')


def _fmt_pct(val: float | None) -> str:
    return f'{val:.1f}%'.replace('.', ',') if val is not None else '—'


def _cap_label(row: dict) -> str:
    parts = []
    if row.get('daily_cap_stars'):
        parts.append(f"{fmt_rub(row['daily_cap_stars'])} ⭐/сут")
    if row.get('daily_cap_count'):
        parts.append(f"{fmt_rub(row['daily_cap_count'])} счетов/сут")
    if not parts:
        return 'Без лимита'
    mode = 'по оплатам + резервам' if row.get('daily_cap_mode') == 'paid' else 'по созданным счетам'
    return f"{', '.join(parts)} ({mode}, UTC)"


async def _delete_secret_message(bot: Bot, message: Message) -> bool:
    try:
        return bool(await bot.delete_message(message.chat.id, message.message_id, request_timeout=5))
    except (TelegramAPIError, OSError, TimeoutError):
        return False


async def _render_stars_hub(
    target: Message | CallbackQuery,
    db: Database,
    stars_receivers: StarsReceivers,
    *,
    page: int = 0,
    notice: str = '',
) -> None:
    overview = await all_receivers_overview(db)
    routing = await stars_receivers.routing_settings()
    vault = stars_receivers.vault_status()
    receivers = overview['receivers']
    page = min(page, max(0, (max(1, len(receivers)) - 1) // RECEIVERS_PAGE_SIZE))
    slice_items = receivers[page * RECEIVERS_PAGE_SIZE:(page + 1) * RECEIVERS_PAGE_SIZE]

    mode_label = ROUTING_MODES.get(routing['mode'], routing['mode'])
    if routing['mode'] == 'single' and routing['selected_bot_id']:
        sel = next((r for r in receivers if r['bot_id'] == routing['selected_bot_id']), None)
        if sel:
            mode_label = f"одна касса (@{sel['username']})"

    main_bal = overview['main_hold']['total_stars']
    main_note = 'включён в общий итог' if overview['main_included'] else 'не синхронизирован'
    if overview['main_hold']['stale']:
        main_note += ', устаревшие данные'

    summary_rows = [
        ('Общий баланс', _fmt_stars(overview['total_stars'])),
        ('Доступно, оценка', _fmt_stars(overview['available_est'])),
        ('В холде, оценка', _fmt_stars(overview['hold_est'])),
        ('Кассы', f"{overview['receiver_count']} · активных: {overview['active_count']}"),
        ('Режим', mode_label),
        ('Последняя сверка', short_date(overview['last_sync_at'])),
        ('Основной бот', f"{_fmt_stars(main_bal)} ({main_note})"),
    ]
    lines = [
        '<b>⭐ Telegram Stars</b>',
        '━━━━━━━━━━━━━━━━━━',
        f"Общий баланс · <b>{_fmt_stars(overview['total_stars'])}</b>",
        f"Доступно, оценка · <b>{_fmt_stars(overview['available_est'])}</b>",
        f"В холде, оценка · <b>{_fmt_stars(overview['hold_est'])}</b>",
        '',
        f"Кассы: <b>{overview['receiver_count']}</b> · активных: <b>{overview['active_count']}</b>",
        f"Режим: <b>{esc(mode_label)}</b>",
        ('Основной бот принимает новые Stars' if not routing['linked_receivers'] else
         'Основной бот не принимает новые Stars при подключённых кассах'),
        f"Последняя сверка: <b>{short_date(overview['last_sync_at'])}</b>",
        f"Основной бот: <b>{_fmt_stars(main_bal)}</b> ({esc(main_note)})",
    ]
    if not vault.ok:
        lines.extend(['', f'⚠️ <i>{esc(vault.message)}</i>'])

    receiver_buttons = []
    if slice_items:
        lines.append('')
        for rec in slice_items:
            badge = '⚠️' if not rec['configured'] else STATUS_BADGE.get(rec['status'], '⚪')
            bal_text = _fmt_stars(rec['balance_stars'])
            stale_mark = ' (!)' if rec['hold']['stale'] or not rec['configured'] else ''
            name = f"@{rec['username']}"
            lines.append(f"{badge} {esc(name)} — <b>{bal_text}</b>{stale_mark}")
            receiver_buttons.append((
                cb(f"{badge} {name} · {bal_text}{stale_mark}"[:52], f"adm:stars:card:{rec['bot_id']}"),
            ))
    else:
        lines.extend(['', '<i>Внешние кассы пока не подключены. Новые счета идут через основной бот.</i>'])

    if overview['available_est'] is None and overview['total_stars'] not in (None, 0):
        lines.extend(['', '<i>Оценка доступных/холда: недостаточно данных для расчёта.</i>'])
    if notice:
        lines.extend(['', notice])

    rows = list(receiver_buttons)
    nav = pager('adm:stars:p', page, len(receivers) > (page + 1) * RECEIVERS_PAGE_SIZE)
    if nav:
        rows.append(tuple(nav))
    ready_reserve = sum(1 for r in receivers if r['configured'] and r['status'] == 'reserve')
    action_row = (
        (cb('➕ Добавить кассу', 'adm:stars:add', style='success'),
         cb(f'🟢 Акт. резерв ({ready_reserve})', 'adm:stars:actready', style='primary'))
        if ready_reserve
        else (cb('➕ Добавить кассу', 'adm:stars:add', style='success'),
              cb('⚙️ Приём Stars', 'adm:stars:mode'))
    )
    rows.append(action_row)
    if ready_reserve:
        rows.append((cb('⚙️ Приём Stars', 'adm:stars:mode'), cb('📊 Аналитика', 'adm:stars:an:7')))
        rows.append((cb('📜 Транз. осн. бота', 'adm:stars:tx:0:0'), cb('🔄 Обновить', f'adm:stars:p:{page}')))
        rows.append((cb('🔁 Синхр. все', 'adm:stars:syncall'), cb('‹ Назад', 'adm:payments')))
    else:
        rows.append((cb('📊 Аналитика', 'adm:stars:an:7'), cb('📜 Транз. осн. бота', 'adm:stars:tx:0:0')))
        rows.append((cb('🔁 Синхр. все', 'adm:stars:syncall'), cb('🔄 Обновить', f'adm:stars:p:{page}')))
        rows.append((cb('‹ Назад', 'adm:payments'),))

    rich = '<h2>⭐ Telegram Stars</h2>' + rich_table(summary_rows)
    if not vault.ok:
        rich += rich_paragraphs(f'⚠️ {vault.message}')
    if notice:
        rich += rich_paragraphs(notice)
    rich += f'<footer>Оценка холда: {STARS_HOLD_DAYS} дн. с даты транзакции (не официальный unlocked balance).</footer>'
    await screen(target, '\n'.join(lines), reply_markup=kb(*rows), rich_html=rich)


async def _render_receiver_card(
    target: Message | CallbackQuery,
    db: Database,
    stars_receivers: StarsReceivers,
    bot_id: int,
    *,
    notice: str = '',
) -> None:
    rec = await stars_receivers.get_receiver(bot_id)
    if not rec:
        if isinstance(target, CallbackQuery):
            return await target.answer('Касса не найдена.', show_alert=True)
        return await target.answer('Касса не найдена.', reply_markup=form_nav('‹ К кассам', 'adm:stars'))

    est, windows = await asyncio.gather(
        hold_estimate(db, bot_id),
        receiver_window_totals(db, bot_id),
    )
    badge = STATUS_BADGE.get(rec['status'], '⚪')
    status_text = STATUS_LABEL.get(rec['status'], rec['status'])
    if not rec['configured']:
        status_text += ' · ошибка настройки'
    webhook_text = 'работает' if rec['configured'] else (
        'обнаружен чужой webhook (требуется подтверждение)' if rec['last_error'] == 'foreign_webhook'
        else 'не настроен'
    )
    title = f"@{rec['username']}"
    if rec['display_name']:
        title = f"{rec['display_name']} ({title})"

    lines = [
        f"<b>⭐ {esc(title)}</b>",
        f"{badge} {esc(status_text)}",
        f"ID: <code>{bot_id}</code>",
        '',
        f"Баланс · <b>{_fmt_stars(est['total_stars'])}</b>",
        f"Оценка доступных · <b>{_fmt_stars(est['available_est'])}</b>",
        f"Оценка холда · <b>{_fmt_stars(est['hold_est'])}</b>",
    ]
    if not est['enough_data']:
        lines.append(f"<i>{esc(est['reason'])}</i>")
    elif est['reason']:
        lines.append(f"<i>{esc(est['reason'])}</i>")
    if est['stale'] and rec['last_error']:
        lines.append(f"⚠️ <i>Устаревшие данные: {esc(redact_secrets(rec['last_error'])[:120])}</i>")

    lines.extend([
        '',
        f"Сегодня (UTC): <b>{fmt_rub(windows['today_orders'])}</b> оплат · <b>{fmt_rub(windows['today_stars'])} ⭐</b>",
        f"За 7 дней: <b>{fmt_rub(windows['d7_orders'])}</b> оплат · <b>{fmt_rub(windows['d7_stars'])} ⭐</b>",
        f"Лимит: <b>{esc(_cap_label(rec))}</b>",
        f"Round-robin: <b>{'включена' if rec['rr_enabled'] else 'исключена'}</b>",
        f"Webhook: <b>{esc(webhook_text)}</b>",
        f"Последняя синхронизация: <b>{short_date(est['last_sync_at'])}</b>",
    ])
    if est['unlock_schedule']:
        lines.extend(['', '<b>Ожидаемые даты разблокировки (оценка):</b>'])
        for day_label, stars_amt in est['unlock_schedule'][:6]:
            lines.append(f'{day_label} — около <b>{fmt_rub(stars_amt)} ⭐</b>')
    if notice:
        lines.extend(['', notice])

    rows = []
    if not rec['configured']:
        if rec['last_error'] == 'foreign_webhook':
            rows.append((cb('⚠️ Перезаписать чужой webhook', f'adm:stars:fw:{bot_id}', style='danger'),))
        else:
            rows.append((cb('🔧 Повторить настройку webhook', f'adm:stars:hook:{bot_id}', style='primary'),))
    if rec['status'] == 'active':
        toggle_btn = cb('⏸ Пауза', f'adm:stars:st:{bot_id}:paused')
    elif rec['configured']:
        toggle_btn = cb('🟢 Активировать', f'adm:stars:st:{bot_id}:active', style='success')
    else:
        toggle_btn = cb('⚪ В резерве', f'adm:stars:st:{bot_id}:reserve')
    rows.extend([
        (toggle_btn, cb('📊 Транзакции', f'adm:stars:tx:{bot_id}:0')),
        (cb('📈 Аналитика', f'adm:stars:anb:{bot_id}:7'),
         cb('🔁 RR: Вкл' if rec['rr_enabled'] else '🔁 RR: Выкл', f'adm:stars:rrc:{bot_id}')),
        (cb('✏️ Название', f'adm:stars:ren:{bot_id}'), cb('🔑 Заменить токен', f'adm:stars:tok:{bot_id}')),
        (cb('🔄 Синхронизировать', f'adm:stars:sync:{bot_id}'), cb('🩺 Диагностика', f'adm:stars:diag:{bot_id}')),
        (cb('⚙️ Лимит счетов', f'adm:stars:cap:{bot_id}'), cb('🗄 Архивировать', f'adm:stars:archc:{bot_id}')),
        (cb('‹ Назад', 'adm:stars'),),
    ])
    rich = (
        f"<h2>⭐ {esc(title)}</h2>"
        + rich_table([
            ('Статус', f'{badge} {status_text}'),
            ('ID', bot_id),
            ('Баланс', _fmt_stars(est['total_stars'])),
            ('Доступно, оценка', _fmt_stars(est['available_est'])),
            ('В холде, оценка', _fmt_stars(est['hold_est'])),
            ('Сегодня (UTC)', f"{fmt_rub(windows['today_orders'])} · {fmt_rub(windows['today_stars'])} ⭐"),
            ('За 7 дней', f"{fmt_rub(windows['d7_orders'])} · {fmt_rub(windows['d7_stars'])} ⭐"),
            ('Webhook', webhook_text),
            ('Лимит', _cap_label(rec)),
            ('Синхронизация', short_date(est['last_sync_at'])),
        ])
    )
    if notice:
        rich += rich_paragraphs(notice)
    await screen(target, '\n'.join(lines), reply_markup=kb(*rows), rich_html=rich)


@stars_admin_router.callback_query(F.data == 'adm:stars')
@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:p:[0-9]{1,6}$'))
async def stars_hub(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    await call.answer()
    page = int(call.data.rsplit(':', 1)[1]) if call.data.startswith('adm:stars:p:') else 0
    await _render_stars_hub(call, db, stars_receivers, page=page)


@stars_admin_router.callback_query(F.data == 'adm:stars:syncall')
async def stars_sync_all(call: CallbackQuery, bot: Bot, db: Database, shop, stars_receivers: StarsReceivers):
    await call.answer('Синхронизация запущена…')
    sem = asyncio.Semaphore(3)
    receivers = await stars_receivers.list_receivers(include_archived=True)

    async def sync_one(bid: int):
        async with sem:
            target_bot = bot if bid == 0 else await stars_receivers.get_bot(bid)
            return await sync_bot_ledger(target_bot, db, shop, bot_id=bid)

    ids = [0, *(r['bot_id'] for r in receivers if r['configured'])]
    results = await asyncio.gather(*(sync_one(bid) for bid in ids), return_exceptions=True)
    ok_n = sum(1 for res in results if isinstance(res, dict) and res.get('ok'))
    fail_n = sum(1 for res in results if isinstance(res, Exception) or (isinstance(res, dict) and not res.get('ok') and not res.get('skipped')))
    notice = f'✅ Синхронизировано: <b>{ok_n}</b>' + (f' · с ошибками: <b>{fail_n}</b>' if fail_n else '')
    await _render_stars_hub(call, db, stars_receivers, notice=notice)


@stars_admin_router.callback_query(F.data == 'adm:stars:actready')
async def stars_activate_ready(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    try:
        activated, switched_mode = await stars_receivers.activate_ready_receivers(actor_id=call.from_user.id)
    except StarsReceiverError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    if not activated:
        return await call.answer('Нет настроенных касс в резерве.', show_alert=True)
    await call.answer(f'Активировано касс: {len(activated)}')
    notice = f'✅ Активировано касс из резерва: <b>{len(activated)}</b>.'
    if switched_mode:
        notice += f' Режим приёма переключён на <b>{esc(ROUTING_MODES[switched_mode])}</b>.'
    await _render_stars_hub(call, db, stars_receivers, notice=notice)


@stars_admin_router.callback_query(F.data == 'adm:stars:add')
async def stars_add_start(call: CallbackQuery, state: FSMContext, stars_receivers: StarsReceivers):
    vault = stars_receivers.vault_status()
    https_ok = stars_receivers.config.public_https_configured
    health_ok, health_note = await stars_receivers.probe_public_health() if https_ok else (False, 'не задан HTTPS PUBLIC_BASE_URL')
    await call.answer()
    if not vault.ok or not https_ok or not health_ok:
        crypto_ok = vault.code != 'missing_package'
        key_ok = vault.ok
        checks = [
            ('Пакет cryptography', '✅ установлен' if crypto_ok else '❌ отсутствует'),
            ('Ключ STARS_BOT_KEY', '✅ настроен' if key_ok else f'❌ {vault.message}'),
            ('HTTPS PUBLIC_BASE_URL', '✅ задан' if https_ok else '❌ не задан'),
            ('Доступность /health', f'✅ {health_note}' if health_ok else f'⚠️ {health_note}'),
        ]
        setup_lines = [
            '<b>🛠 Подготовка сервера к кассам Stars</b>',
            '',
            'Чтобы принимать Stars через отдельные боты, один раз проверь эти пункты в <code>.env</code>:',
            '',
            *[f'{k} · <b>{esc(v)}</b>' for k, v in checks],
        ]
        if not key_ok and crypto_ok:
            setup_lines.extend([
                '',
                '<b>Как сгенерировать ключ (один раз):</b>',
                '<code>python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"</code>',
                'Добавь строку <code>STARS_BOT_KEY=...</code> в <code>.env</code> и перезапусти бота.',
                '<i>Не меняй этот ключ после добавления касс — сохрани копию отдельно от БД!</i>',
            ])
        if https_ok and not health_ok:
            setup_lines.extend([
                '',
                '<i>Проверь, что Nginx/Caddy проксирует HTTPS-запросы <code>/webhooks/stars/</code> и <code>/health</code> на локальный порт бота.</i>',
            ])
        rows = [
            (cb('🔄 Проверить снова', 'adm:stars:add', style='primary'),),
            (cb('‹ К кассам', 'adm:stars'),),
        ]
        rich_setup = '<h2>🛠 Подготовка к кассам Stars</h2>' + rich_table(checks)
        if not key_ok and crypto_ok:
            rich_setup += rich_paragraphs(
                'Генерация ключа (один раз): '
                '<code>python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"</code>\n'
                'Добавь <code>STARS_BOT_KEY=...</code> в <code>.env</code> и перезапусти бота.'
            )
        if https_ok and not health_ok:
            rich_setup += rich_paragraphs(
                'Проверь, что Nginx/Caddy проксирует HTTPS-запросы /webhooks/stars/ и /health на локальный порт бота.'
            )
        return await screen(
            call,
            '\n'.join(setup_lines),
            reply_markup=kb(*rows),
            rich_html=rich_setup,
        )
    await state.set_state(AdminStarsState.add_token)
    await screen(
        call,
        '<b>➕ Подключение касс Stars</b>\n\n'
        'Пришли <b>1 токен или сразу несколько</b> (списком по строкам, через запятую или просто перешли сообщения от @BotFather).\n\n'
        'Бот сразу:\n'
        '• удалит сообщение с токеном из чата;\n'
        '• проверит каждый бот через Telegram API;\n'
        '• зашифрует токены и настроит защищённый webhook;\n'
        '• добавит кассы <b>в резерв</b> (включишь в 1 клик после проверки).\n\n'
        '<i>До 10 токенов за одно сообщение. /health сейчас: ✅ ' + esc(health_note) + '</i>',
        reply_markup=form_nav('◀️ Отменить', 'adm:stars'),
    )


@stars_admin_router.message(AdminStarsState.add_token, ~F.text.startswith('/'))
async def stars_add_finish(message: Message, bot: Bot, state: FSMContext, db: Database, stars_receivers: StarsReceivers):
    raw_text = (message.text or '').strip()
    if not raw_text:
        return await message.answer('Пришли токен(ы) BotFather текстовым сообщением (можно переслать сообщение от @BotFather).')
    tokens = extract_bot_tokens(raw_text, limit=10)
    deleted = await _delete_secret_message(bot, message)
    del_note = '' if deleted else '\n⚠️ Telegram не удалил сообщение с токеном — удали его вручную из чата.'
    await state.clear()
    if not tokens:
        await screen(
            message,
            f'❌ Не нашёл ни одного корректного токена BotFather в сообщении.{del_note}',
            reply_markup=kb((cb('🔁 Попробовать снова', 'adm:stars:add'),), (cb('‹ К кассам', 'adm:stars'),)),
        )
        return

    if len(tokens) == 1:
        token = tokens[0]
        try:
            rec = await stars_receivers.connect_receiver(token, actor_id=message.from_user.id)
        except ForeignWebhookError as exc:
            await screen(
                message,
                f'⚠️ <b>Обнаружен существующий webhook</b>\n\n'
                f'Бот ID <code>{exc.bot_id}</code> уже использует webhook:\n<code>{esc(exc.existing_url[:180])}</code>\n\n'
                f'Он не был перезаписан. Подтверди замену только если этот бот не нужен другому сервису.{del_note}',
                reply_markup=kb(
                    (cb('⚠️ Перезаписать webhook', f'adm:stars:fw:{exc.bot_id}', style='danger'),),
                    (cb('‹ К кассам', 'adm:stars'),),
                ),
            )
            return
        except StarsReceiverError as exc:
            await screen(
                message,
                f'❌ {esc(redact_secrets(exc, token))}{del_note}',
                reply_markup=form_nav('‹ К кассам', 'adm:stars'),
            )
            return
        await _render_receiver_card(
            message, db, stars_receivers, rec['bot_id'],
            notice=f'✅ Касса добавлена в резерв. Нажми «🟢 Активировать» после проверки.{del_note}',
        )
        return

    lines = [f'<b>➕ Результат подключения касс ({len(tokens)} шт.)</b>', '']
    added_ids: list[int] = []
    foreign_ids: list[int] = []
    for token in tokens:
        masked = mask_bot_token(token)
        try:
            rec = await stars_receivers.connect_receiver(token, actor_id=message.from_user.id)
            bal_txt = _fmt_stars(rec['balance_stars'])
            lines.append(f"✅ @{esc(rec['username'])} — в резерве · webhook OK · баланс {bal_txt}")
            added_ids.append(int(rec['bot_id']))
        except ForeignWebhookError as exc:
            lines.append(f"⚠️ ID <code>{exc.bot_id}</code> — обнаружен чужой webhook")
            foreign_ids.append(int(exc.bot_id))
        except StarsReceiverError as exc:
            lines.append(f"❌ <code>{esc(masked)}</code> — {esc(redact_secrets(exc, token)[:120])}")
    if del_note:
        lines.append(del_note)

    rows: list[tuple] = []
    if added_ids:
        rows.append((cb(f'🟢 Активировать готовые ({len(added_ids)})', 'adm:stars:actready', style='success'),))
    for bid in foreign_ids[:3]:
        rows.append((cb(f'⚠️ Перезаписать webhook {bid}', f'adm:stars:fw:{bid}', style='danger'),))
    rows.append((cb('⚙️ Режим приёма', 'adm:stars:mode'), cb('‹ К кассам', 'adm:stars')))
    await screen(message, '\n'.join(lines), reply_markup=kb(*rows))


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:fw:[0-9]{1,16}$'))
async def stars_confirm_foreign_webhook(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    await call.answer()
    try:
        await stars_receivers.retry_webhook(bot_id, actor_id=call.from_user.id, confirm_foreign_webhook=True)
    except StarsReceiverError as exc:
        return await _render_receiver_card(call, db, stars_receivers, bot_id, notice=f'❌ {esc(redact_secrets(exc))}')
    await _render_receiver_card(call, db, stars_receivers, bot_id, notice='✅ Webhook перезаписан и подтверждён.')


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:hook:[0-9]{1,16}$'))
async def stars_retry_webhook(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    await call.answer()
    try:
        await stars_receivers.retry_webhook(bot_id, actor_id=call.from_user.id)
    except ForeignWebhookError as exc:
        return await screen(
            call,
            f'⚠️ <b>Обнаружен чужой webhook</b>\n\n<code>{esc(exc.existing_url[:180])}</code>\n\nПерезаписать его?',
            reply_markup=kb(
                (cb('⚠️ Перезаписать', f'adm:stars:fw:{bot_id}', style='danger'),),
                (cb('‹ К карточке', f'adm:stars:card:{bot_id}'),),
            ),
        )
    except StarsReceiverError as exc:
        return await _render_receiver_card(call, db, stars_receivers, bot_id, notice=f'❌ {esc(redact_secrets(exc))}')
    await _render_receiver_card(call, db, stars_receivers, bot_id, notice='✅ Webhook настроен и подтверждён.')


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:card:[0-9]{1,16}$'))
async def stars_card(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    await call.answer()
    await _render_receiver_card(call, db, stars_receivers, bot_id)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:archc:[0-9]{1,16}$'))
async def stars_archive_confirm(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    rec = await stars_receivers.get_receiver(bot_id)
    if not rec:
        return await call.answer('Касса не найдена.', show_alert=True)
    stats = await db.read(
        "SELECT COUNT(*) AS total, COUNT(CASE WHEN status='pending' THEN 1 END) AS open_n "
        "FROM orders WHERE provider='stars' AND payment_bot_id=?",
        (bot_id,),
    ) or {}
    await call.answer()
    await screen(
        call,
        f"<b>🗄 Архивация кассы @{esc(rec['username'])}</b>\n\n"
        f"История заказов сохранится (всего: <b>{stats.get('total', 0)}</b>, открытых: <b>{stats.get('open_n', 0)}</b>).\n"
        'Новые счета на эту кассу создаваться не будут, но сверка, возвраты и уже открытые счета продолжат обрабатываться.',
        reply_markup=kb(
            (cb('🗄 Подтвердить архивацию', f'adm:stars:st:{bot_id}:archived', style='danger'),),
            (cb('‹ Отмена', f'adm:stars:card:{bot_id}'),),
        ),
    )


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:st:[0-9]{1,16}:(active|paused|reserve|archived)$'))
async def stars_change_status(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    _, _, _, raw_id, status = call.data.split(':')
    bot_id = int(raw_id)
    try:
        _, switched = await stars_receivers.set_status(bot_id, status, actor_id=call.from_user.id)
    except StarsReceiverError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    await call.answer(f'Статус: {STATUS_LABEL[status]}')
    notice = f'✅ Статус изменён на «{STATUS_LABEL[status]}».'
    if switched:
        notice += ' Режим приёма переключён на эту кассу.'
    await _render_receiver_card(call, db, stars_receivers, bot_id, notice=notice)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:ren:[0-9]{1,16}$'))
async def stars_rename_start(call: CallbackQuery, state: FSMContext, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    if not await stars_receivers.get_receiver(bot_id):
        return await call.answer('Касса не найдена.', show_alert=True)
    await state.set_state(AdminStarsState.display_name)
    await state.update_data(stars_bot_id=bot_id)
    await call.answer()
    await screen(
        call,
        'Отправь короткое название для этой кассы (до 60 символов) или «-» чтобы очистить.',
        reply_markup=form_nav('‹ Отменить', f'adm:stars:card:{bot_id}'),
    )


@stars_admin_router.message(AdminStarsState.display_name, ~F.text.startswith('/'))
async def stars_rename_save(message: Message, state: FSMContext, db: Database, stars_receivers: StarsReceivers):
    bot_id = (await state.get_data())['stars_bot_id']
    raw = (message.text or '').strip()
    name = '' if raw == '-' else raw
    await state.clear()
    await stars_receivers.set_display_name(bot_id, name, actor_id=message.from_user.id)
    await _render_receiver_card(message, db, stars_receivers, bot_id, notice='✅ Название обновлено.')


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:tok:[0-9]{1,16}$'))
async def stars_replace_token_start(call: CallbackQuery, state: FSMContext, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    if not await stars_receivers.get_receiver(bot_id):
        return await call.answer('Касса не найдена.', show_alert=True)
    vault = stars_receivers.vault_status()
    if not vault.ok:
        return await call.answer(vault.message[:195], show_alert=True)
    await state.set_state(AdminStarsState.replace_token)
    await state.update_data(stars_bot_id=bot_id)
    await call.answer()
    await screen(
        call,
        f'Пришли новый токен от @BotFather для кассы ID <code>{bot_id}</code>.\n'
        'Подмена токеном другого бота будет отклонена.',
        reply_markup=form_nav('‹ Отменить', f'adm:stars:card:{bot_id}'),
    )


@stars_admin_router.message(AdminStarsState.replace_token, ~F.text.startswith('/'))
async def stars_replace_token_save(message: Message, bot: Bot, state: FSMContext, db: Database, stars_receivers: StarsReceivers):
    bot_id = (await state.get_data())['stars_bot_id']
    token = (message.text or '').strip()
    deleted = await _delete_secret_message(bot, message)
    del_note = '' if deleted else '\n⚠️ Telegram не удалил сообщение — удали его вручную.'
    await state.clear()
    try:
        await stars_receivers.replace_token(bot_id, token, actor_id=message.from_user.id)
    except StarsReceiverError as exc:
        return await _render_receiver_card(
            message, db, stars_receivers, bot_id,
            notice=f'❌ {esc(redact_secrets(exc, token))}{del_note}',
        )
    await _render_receiver_card(
        message, db, stars_receivers, bot_id,
        notice=f'✅ Токен заменён, webhook обновлён и подтверждён.{del_note}',
    )


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:sync:[0-9]{1,16}$'))
async def stars_sync_one(call: CallbackQuery, db: Database, shop, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    await call.answer('Синхронизация…')
    try:
        receiver_bot = await stars_receivers.get_bot(bot_id)
    except StarsReceiverError as exc:
        return await _render_receiver_card(call, db, stars_receivers, bot_id, notice=f'❌ {esc(redact_secrets(exc))}')
    result = await sync_bot_ledger(receiver_bot, db, shop, bot_id=bot_id)
    if result.get('skipped'):
        notice = '⏳ Синхронизация этой кассы уже выполняется.'
    elif result.get('ok'):
        warn = f" · {esc(result['warning'])}" if result.get('warning') else ''
        notice = f"✅ Синхронизировано ({result['response_ms']} мс, стр.: {result['pages']}){warn}."
    else:
        notice = f"⚠️ Ошибка синхронизации (старые данные сохранены): {esc(redact_secrets(result.get('error', ''))[:140])}"
    await _render_receiver_card(call, db, stars_receivers, bot_id, notice=notice)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:diag:[0-9]{1,16}$'))
async def stars_diagnostics(call: CallbackQuery, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    await call.answer()
    try:
        diag = await stars_receivers.diagnostics(bot_id)
    except StarsReceiverError as exc:
        return await screen(call, f'❌ {esc(redact_secrets(exc))}', reply_markup=form_nav('‹ К кассам', 'adm:stars'))
    rows_table = [
        ('Бот', f"@{diag['username']} ({bot_id})"),
        ('Расшифровка ключа', '✅ OK' if diag['vault_ok'] else '❌ Ошибка'),
        ('getMe API', '✅ OK' if diag['me_ok'] else '❌ Ошибка'),
        ('Публичный /health', f"✅ {diag['public_health_note']}" if diag.get('public_health_ok') else f"⚠️ {diag.get('public_health_note') or 'не проверен'}"),
        ('Webhook', '✅ Работает' if diag['webhook_ok'] else '❌ Проблема'),
        ('Updates (pre_checkout)', '✅ OK' if diag.get('webhook_updates_ok') else '⚠️ Проверить'),
        ('Очередь webhook', diag['webhook_pending']),
        ('Allowed updates', ', '.join(diag['webhook_allowed']) or '—'),
        ('Stars API', '✅ OK' if diag['stars_api_ok'] else '⚠️ Недоступен'),
        ('Баланс', _fmt_stars(diag['balance_stars'])),
        ('Время ответа', f"{diag['response_ms']} мс" if diag['response_ms'] is not None else '—'),
        ('Заказы (откр./опл.)', f"{diag['open_orders']} / {diag['paid_orders']}"),
    ]
    if diag['webhook_error']:
        rows_table.append(('Ошибка webhook', diag['webhook_error']))
    if diag['last_error']:
        rows_table.append(('Примечание', diag['last_error']))
    text = f"<b>🩺 Диагностика @{esc(diag['username'])}</b>\n\n" + '\n'.join(
        f'{k} · <b>{esc(str(v))}</b>' for k, v in rows_table
    )
    await screen(
        call,
        text,
        reply_markup=kb(
            (cb('🔄 Повторить диагностику', f'adm:stars:diag:{bot_id}'),),
            (cb('‹ К карточке', f'adm:stars:card:{bot_id}'),),
        ),
        rich_html=f"<h2>🩺 Диагностика @{esc(diag['username'])}</h2>" + rich_table(rows_table),
    )


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:cap:[0-9]{1,16}$'))
async def stars_cap_menu(call: CallbackQuery, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    rec = await stars_receivers.get_receiver(bot_id)
    if not rec:
        return await call.answer('Касса не найдена.', show_alert=True)
    await call.answer()
    mode = rec['daily_cap_mode']
    text = (
        f"<b>⚙️ Лимит новых счетов · @{esc(rec['username'])}</b>\n\n"
        f"Текущий лимит: <b>{esc(_cap_label(rec))}</b>\n"
        'Расчёт ведётся строго по календарным суткам <b>UTC</b> с атомарной резервацией сумм '
        '(истёкшие неоплаченные счета освобождают лимит автоматически).'
    )
    rows = [
        (cb('Считать созданные счета', f'adm:stars:capm:{bot_id}:issued', style='primary' if mode == 'issued' else None),
         cb('Оплаты + активные резервы', f'adm:stars:capm:{bot_id}:paid', style='primary' if mode == 'paid' else None)),
        (cb('Без лимита', f'adm:stars:caps:{bot_id}:0'),
         cb('5 000 ⭐', f'adm:stars:caps:{bot_id}:5000'),
         cb('10 000 ⭐', f'adm:stars:caps:{bot_id}:10000')),
        (cb('✏️ Свой лимит ⭐', f'adm:stars:cape:{bot_id}:stars'),
         cb('✏️ Лимит счетов/сут', f'adm:stars:cape:{bot_id}:count')),
        (cb('‹ К карточке', f'adm:stars:card:{bot_id}'),),
    ]
    await screen(call, text, reply_markup=kb(*rows))


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:capm:[0-9]{1,16}:(issued|paid)$'))
async def stars_cap_mode(call: CallbackQuery, stars_receivers: StarsReceivers):
    _, _, _, raw_id, mode = call.data.split(':')
    bot_id = int(raw_id)
    await stars_receivers.set_daily_cap(bot_id, cap_mode=mode, actor_id=call.from_user.id)
    await call.answer('Режим лимита обновлён.')
    await stars_cap_menu(call.model_copy(update={'data': f'adm:stars:cap:{bot_id}'}), stars_receivers)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:caps:[0-9]{1,16}:[0-9]{1,9}$'))
async def stars_cap_preset(call: CallbackQuery, stars_receivers: StarsReceivers):
    _, _, _, raw_id, raw_stars = call.data.split(':')
    bot_id = int(raw_id)
    await stars_receivers.set_daily_cap(bot_id, cap_stars=int(raw_stars), actor_id=call.from_user.id)
    await call.answer('Лимит обновлён.')
    await stars_cap_menu(call.model_copy(update={'data': f'adm:stars:cap:{bot_id}'}), stars_receivers)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:cape:[0-9]{1,16}:(stars|count)$'))
async def stars_cap_edit_start(call: CallbackQuery, state: FSMContext):
    _, _, _, raw_id, kind = call.data.split(':')
    bot_id = int(raw_id)
    await state.set_state(AdminStarsState.cap_value)
    await state.update_data(stars_bot_id=bot_id, stars_cap_kind=kind)
    await call.answer()
    label = 'максимальную сумму Stars за сутки UTC (0 — без лимита)' if kind == 'stars' else 'максимальное число счетов за сутки UTC (0 — без лимита)'
    await screen(call, f'Введи целое число: {label}.', reply_markup=form_nav('‹ Отменить', f'adm:stars:cap:{bot_id}'))


@stars_admin_router.message(AdminStarsState.cap_value, ~F.text.startswith('/'))
async def stars_cap_edit_save(message: Message, state: FSMContext, db: Database, stars_receivers: StarsReceivers):
    data = await state.get_data()
    bot_id, kind = data['stars_bot_id'], data['stars_cap_kind']
    raw = (message.text or '').strip().replace(' ', '')
    if not raw.isdigit():
        return await message.answer('Нужно целое неотрицательное число.')
    value = int(raw)
    try:
        if kind == 'stars':
            await stars_receivers.set_daily_cap(bot_id, cap_stars=value, actor_id=message.from_user.id)
        else:
            await stars_receivers.set_daily_cap(bot_id, cap_count=value, actor_id=message.from_user.id)
    except StarsReceiverError as exc:
        return await message.answer(esc(exc))
    await state.clear()
    await _render_receiver_card(message, db, stars_receivers, bot_id, notice='✅ Лимит обновлён.')


@stars_admin_router.callback_query(F.data == 'adm:stars:mode')
@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:mode:[0-9]{1,5}$'))
async def stars_routing_screen(call: CallbackQuery, stars_receivers: StarsReceivers):
    await call.answer()
    page = int(call.data.rsplit(':', 1)[1]) if call.data.count(':') == 3 else 0
    await _render_routing_screen(call, stars_receivers, page=page)


async def _render_routing_screen(target: Message | CallbackQuery, stars_receivers: StarsReceivers,
                                 *, page: int = 0, notice: str = ''):
    routing = await stars_receivers.routing_settings()
    receivers = await stars_receivers.list_receivers(include_archived=False)
    active = [r for r in receivers if r['status'] == 'active' and r['configured']]
    mode = routing['mode']
    selected = routing['selected_bot_id']
    linked = routing['linked_receivers']
    per_page = 4
    total_pages = max(1, (len(active) + per_page - 1) // per_page)
    page = min(page, total_pages - 1)
    page_items = active[page * per_page:(page + 1) * per_page]

    lines = [
        '<b>⚙️ Настройки приёма Stars</b>',
        '',
        f"Режим: <b>{esc(ROUTING_MODES[mode])}</b>",
        f"Активных касс: <b>{len(active)}</b>",
        f"Основной бот: <b>{'не принимает новые платежи (кассы подключены)' if linked else 'принимает новые платежи автоматически'}</b>",
    ]
    if total_pages > 1:
        lines.append(f'Страница {page + 1} из {total_pages}')
    if notice:
        lines.extend(['', notice])
    rows = [
        (cb('Одна касса', 'adm:stars:setm:single', style='primary' if mode == 'single' else None),
         cb('Round-robin', 'adm:stars:setm:round_robin', style='primary' if mode == 'round_robin' else None)),
    ]
    for rec in page_items:
        if mode == 'single':
            mark = '✓ ' if rec['bot_id'] == selected else ''
            rows.append((cb(f"{mark}Выбрать @{rec['username']}", f"adm:stars:sel:{rec['bot_id']}",
                            style='success' if rec['bot_id'] == selected else None),))
        elif mode == 'round_robin':
            mark = '✅ ' if rec['rr_enabled'] else '⚪ '
            rows.append((cb(f"{mark}RR: @{rec['username']}", f"adm:stars:rr:{rec['bot_id']}"),))
    nav = pager('adm:stars:mode', page, (page + 1) * per_page < len(active))
    if nav and mode in ('single', 'round_robin'):
        rows.append(tuple(nav))
    rows.append((cb('‹ К кассам', 'adm:stars'),))
    await screen(target, '\n'.join(lines), reply_markup=kb(*rows))


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:setm:(main|single|round_robin)$'))
async def stars_set_mode(call: CallbackQuery, stars_receivers: StarsReceivers):
    mode = call.data.rsplit(':', 1)[1]
    selected_id = None
    if mode == 'single':
        routing = await stars_receivers.routing_settings()
        active = [r for r in await stars_receivers.list_receivers(include_archived=False)
                  if r['status'] == 'active' and r['configured']]
        if not any(r['bot_id'] == routing['selected_bot_id'] for r in active) and active:
            selected_id = active[0]['bot_id']
    try:
        await stars_receivers.set_routing_mode(mode, actor_id=call.from_user.id, selected_bot_id=selected_id)
    except StarsReceiverError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    await call.answer('Режим обновлён.')
    await _render_routing_screen(call, stars_receivers)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:sel:[0-9]{1,16}$'))
async def stars_select_single(call: CallbackQuery, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    try:
        await stars_receivers.set_routing_mode('single', actor_id=call.from_user.id, selected_bot_id=bot_id)
    except StarsReceiverError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    await call.answer('Основная касса выбрана.')
    await _render_routing_screen(call, stars_receivers)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:rrc:[0-9]{1,16}$'))
async def stars_toggle_rr_card(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    rec = await stars_receivers.get_receiver(bot_id)
    if not rec:
        return await call.answer('Касса не найдена.', show_alert=True)
    new_val = not bool(rec['rr_enabled'])
    await stars_receivers.set_rr_enabled(bot_id, new_val, actor_id=call.from_user.id)
    await call.answer('Включена в Round-robin' if new_val else 'Исключена из Round-robin')
    await _render_receiver_card(call, db, stars_receivers, bot_id)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:rr:[0-9]{1,16}$'))
async def stars_toggle_rr(call: CallbackQuery, stars_receivers: StarsReceivers):
    bot_id = int(call.data.rsplit(':', 1)[1])
    rec = await stars_receivers.get_receiver(bot_id)
    if not rec:
        return await call.answer('Касса не найдена.', show_alert=True)
    await stars_receivers.set_rr_enabled(bot_id, not bool(rec['rr_enabled']), actor_id=call.from_user.id)
    await call.answer('Пул round-robin обновлён.')
    await _render_routing_screen(call, stars_receivers)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:fb:[01]$'))
async def stars_toggle_fallback(call: CallbackQuery, stars_receivers: StarsReceivers):
    allow = call.data.endswith(':1')
    try:
        await stars_receivers.set_allow_main_fallback(allow, actor_id=call.from_user.id)
    except StarsReceiverError as exc:
        return await call.answer(str(exc)[:195], show_alert=True)
    await call.answer('Настройка сохранена.')
    await _render_routing_screen(call, stars_receivers)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:tx:[0-9]{1,16}:[0-9]{1,6}$'))
async def stars_transactions_page(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    _, _, _, raw_id, raw_page = call.data.split(':')
    bot_id, page = int(raw_id), int(raw_page)
    await call.answer()
    rec = await stars_receivers.get_receiver(bot_id) if bot_id > 0 else None
    label = admin_receiver_label(rec, bot_id)
    items = await receiver_transactions(db, bot_id, limit=TX_PAGE_SIZE + 1, offset=page * TX_PAGE_SIZE)
    lines = [f'<b>📊 Транзакции · {esc(label)}</b>', f'Страница {page + 1}', '']
    order_buttons = []
    for tx in items[:TX_PAGE_SIZE]:
        sign = '+' if tx['direction'] == 'in' else '−'
        mag_nanos = abs(int(tx['amount']) * 1_000_000_000 + int(tx['nanostar_amount'] or 0))
        amt_str = f"{sign}{format_star_nanos(mag_nanos)} ⭐"
        order_ref = f" · заказ <code>{esc(tx['order_id'][:8])}</code>" if tx['order_id'] else ''
        lines.append(
            f"• <b>{amt_str}</b> ({esc(tx['tx_type'])}) · {short_date(tx['tx_date'])}\n"
            f"  ID <code>{esc(tx['tx_id'][:32])}</code>{order_ref}"
        )
        if tx.get('order_status') and tx.get('order_id') and len(tx['order_id']) == 32 and len(order_buttons) < 3:
            order_buttons.append((cb(f"Заказ {tx['order_id'][:8]} · {tx['order_status']}", f"adm:order:{tx['order_id']}"),))
    if not items:
        lines.append('<i>В журнале транзакций пока пусто. Нажми «Синхронизировать».</i>')
    nav = pager(f'adm:stars:tx:{bot_id}', page, len(items) > TX_PAGE_SIZE)
    back = cb('‹ К карточке', f'adm:stars:card:{bot_id}') if bot_id > 0 else cb('‹ К кассам', 'adm:stars')
    rows = [*order_buttons]
    if nav:
        rows.append(tuple(nav))
    rows.append((cb('🔄 Обновить', f'adm:stars:tx:{bot_id}:{page}'), back))
    await screen(call, '\n'.join(lines), reply_markup=kb(*rows))


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:an:(1|7|30|all)(?::([0-9]{1,5}))?$'))
async def stars_analytics_all(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    parts = call.data.split(':')
    period = parts[3]
    page = int(parts[4]) if len(parts) >= 5 else 0
    await call.answer()
    days = _stars_period_days(period)
    summary, receivers, main_m = await asyncio.gather(
        receiver_metrics(db, None, days=days),
        stars_receivers.list_receivers(include_archived=True),
        receiver_metrics(db, 0, days=days),
    )
    table_rows = [
        ('Оплат', fmt_rub(summary['paid_orders'])),
        ('Уник. покупателей', fmt_rub(summary['unique_buyers'])),
        ('Stars (Gross)', f"{fmt_rub(summary['gross_stars'])} ⭐"),
        ('≈ Эквивалент', f"~{fmt_money(summary['approx_rub'])} ₽ ({_fmt_usd(summary['approx_usd'])})"),
        ('Курс оценки', f"${summary['star_usd']:g} × {summary['usd_rub']:g} ₽ = {fmt_money(summary['star_rub'])} ₽/⭐"),
        ('Ср. чек', f"{fmt_money(summary['avg_check_stars'])} ⭐" if summary['avg_check_stars'] is not None else '—'),
        ('Счетов / конверсия', f"{fmt_rub(summary['issued_invoices'])} · {_fmt_pct(summary['invoice_conversion'])}"),
        ('Возвраты', f"{fmt_rub(summary['refunded_orders'])} · {fmt_rub(summary['refunded_stars'])} ⭐"),
    ]
    lines = [f'<b>📊 Аналитика Stars · {STARS_PERIODS[period]}</b>', '']
    lines.extend(f'{k} · <b>{v}</b>' for k, v in table_rows)
    lines.extend(['', '<b>По кассам</b>'])
    main_label = 'Основной бот (истор.)' if any(r['status']!='archived' for r in receivers) else 'Основной бот'
    lines.append(
        f"• {main_label}: <b>{fmt_rub(main_m['paid_orders'])}</b> опл. · "
        f"<b>{fmt_rub(main_m['gross_stars'])} ⭐</b> · CR {_fmt_pct(main_m['invoice_conversion'])}"
    )
    per_page = 5
    total_pages = max(1, (len(receivers) + per_page - 1) // per_page)
    page = min(page, total_pages - 1)
    page_items = receivers[page * per_page:(page + 1) * per_page]
    rec_rows = []
    for rec in page_items:
        rm = await receiver_metrics(db, rec['bot_id'], days=days)
        lines.append(
            f"• @{esc(rec['username'])}: <b>{fmt_rub(rm['paid_orders'])}</b> опл. · "
            f"<b>{fmt_rub(rm['gross_stars'])} ⭐</b> · CR {_fmt_pct(rm['invoice_conversion'])}"
        )
        rec_rows.append((cb(f"📈 @{rec['username']}", f"adm:stars:anb:{rec['bot_id']}:{period}"),))
    if len(receivers) > per_page:
        lines.append(f'\n<i>Страница {page + 1} из {total_pages} (всего касс: {len(receivers)})</i>')
    stars_note = (
        'Конверсия считается по когорте счетов, созданных за период. '
        'Оценка Stars — по тарифу Fragment ($0,013/⭐ в TON после 21 дн. холда, без учёта спреда при выводе TON→₽).'
    )
    lines.extend(['', f'<i>{stars_note}</i>'])
    period_btns = tuple(
        cb(lbl, f'adm:stars:an:{key}', style='primary' if key == period else None)
        for key, lbl in STARS_PERIODS.items()
    )
    nav = pager(f'adm:stars:an:{period}', page, (page + 1) * per_page < len(receivers))
    rows = [period_btns, *rec_rows]
    if nav:
        rows.append(tuple(nav))
    rows.append((cb('🔄 Обновить', f'adm:stars:an:{period}:{page}'), cb('💱 Курс в Финансах', f'adm:statsfin:{period}:all')))
    rows.append((cb('‹ К кассам', 'adm:stars'),))
    rich = f'<h2>📊 Аналитика Stars · {STARS_PERIODS[period]}</h2>' + rich_table(table_rows) + f'<footer>{stars_note}</footer>'
    await screen(call, '\n'.join(lines), reply_markup=kb(*rows), rich_html=rich)


@stars_admin_router.callback_query(F.data.regexp(r'^adm:stars:anb:[0-9]{1,16}:(1|7|30|all)$'))
async def stars_analytics_one(call: CallbackQuery, db: Database, stars_receivers: StarsReceivers):
    _, _, _, raw_id, period = call.data.split(':')
    bot_id = int(raw_id)
    await call.answer()
    rec = await stars_receivers.get_receiver(bot_id)
    label = admin_receiver_label(rec, bot_id)
    days = _stars_period_days(period)
    m, est = await asyncio.gather(receiver_metrics(db, bot_id, days=days), hold_estimate(db, bot_id))
    table_rows = [
        ('Баланс', _fmt_stars(est['total_stars'])),
        ('Доступно / холд (оценка)', f"{_fmt_stars(est['available_est'])} / {_fmt_stars(est['hold_est'])}"),
        ('Оплат', fmt_rub(m['paid_orders'])),
        ('Уник. покупателей', fmt_rub(m['unique_buyers'])),
        ('Stars (Gross)', f"{fmt_rub(m['gross_stars'])} ⭐"),
        ('≈ Эквивалент', f"~{fmt_money(m['approx_rub'])} ₽ ({_fmt_usd(m['approx_usd'])})"),
        ('Курс оценки', f"${m['star_usd']:g} × {m['usd_rub']:g} ₽ = {fmt_money(m['star_rub'])} ₽/⭐"),
        ('Ср. чек', f"{fmt_money(m['avg_check_stars'])} ⭐" if m['avg_check_stars'] is not None else '—'),
        ('Счета / конверсия', f"{fmt_rub(m['issued_invoices'])} · {_fmt_pct(m['invoice_conversion'])}"),
        ('Возвраты', f"{fmt_rub(m['refunded_orders'])} · {fmt_rub(m['refunded_stars'])} ⭐"),
        ('Ожидают оплаты', fmt_rub(m['pending_orders'])),
    ]
    text = f'<b>📈 {esc(label)} · {STARS_PERIODS[period]}</b>\n\n' + '\n'.join(
        f'{k} · <b>{esc(str(v))}</b>' for k, v in table_rows
    )
    if est['stale']:
        text += '\n\n⚠️ <i>Показан последний успешный баланс (последняя синхронизация с ошибкой).</i>'
    period_btns = tuple(
        cb(lbl, f'adm:stars:anb:{bot_id}:{key}', style='primary' if key == period else None)
        for key, lbl in STARS_PERIODS.items()
    )
    rows = [
        period_btns,
        (cb('📊 Транзакции', f'adm:stars:tx:{bot_id}:0'), cb('🔄 Обновить', f'adm:stars:anb:{bot_id}:{period}')),
        (cb('‹ К карточке', f'adm:stars:card:{bot_id}'), cb('‹ Общая аналитика', f'adm:stars:an:{period}')),
    ]
    await screen(
        call,
        text,
        reply_markup=kb(*rows),
        rich_html=f'<h2>📈 {esc(label)} · {STARS_PERIODS[period]}</h2>' + rich_table(table_rows),
    )
