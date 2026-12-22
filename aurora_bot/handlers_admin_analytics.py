"""Owner-only admin screens for catalog position analytics, tariff versions, and cohort horizons."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.types import CallbackQuery

from .admin_ui import pager, screen, short_date
from .db import Database
from .product_analytics import (
    catalog_position_report,
    cohort_horizon_report,
    tariff_version_comparison,
    tariffs_versions_overview,
)
from .ui import cb, esc, fmt_money, fmt_rub, kb, rich_table

analytics_extra_router = Router(name='admin_analytics_extra')

_POS_PERIODS = {'1': '24ч', '7': '7д', '30': '30д', 'all': 'Всё'}
_COH_PERIODS = {'7': '7д', '30': '30д', '90': '90д', 'all': 'Всё'}
_SOURCES = {'all': 'Все', 'owner': 'Мои', 'partner': 'Партн.'}
_COH_SEGS = {'all': 'Все', 'premium': '⭐ Prem', 'regular': 'Обычн.'}
_VERSIONS_PAGE_SIZE = 5


def _pct_txt(val: float | None) -> str:
    return f'{val:.1f}%'.replace('.', ',') if val is not None else '—'


def _bar(val: float | None, max_val: float, width: int = 8) -> str:
    if val is None or max_val <= 0:
        return '░' * width
    filled = max(1 if val > 0 else 0, min(width, round(val / max_val * width)))
    return '▓' * filled + '░' * (width - filled)


def _period_tabs(prefix: str, active: str, mapping: dict[str, str], suffix: str = '') -> tuple:
    return tuple(
        cb(lbl, f'{prefix}:{k}{suffix}', style='primary' if k == active else None)
        for k, lbl in mapping.items()
    )


def _source_tabs(prefix: str, period: str, active: str, suffix: str = '') -> tuple:
    return tuple(
        cb(lbl, f'{prefix}:{period}:{k}{suffix}', style='primary' if k == active else None)
        for k, lbl in _SOURCES.items()
    )


# --- 1. Catalog Position Analytics ---

@analytics_extra_router.callback_query(F.data.regexp(r'^adm:catpos:(1|7|30|all):(all|owner|partner)$'))
async def catalog_position_screen(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source = call.data.split(':')
    days = None if period == 'all' else int(period)
    rep = await catalog_position_report(db, days, source=source)
    tot = rep['totals']
    src_tag = {'all': '', 'owner': ' · Мой трафик', 'partner': ' · Партнёры'}[source]
    heading = f'📐 Позиции каталога{src_tag} · {_POS_PERIODS[period]}'

    summary_rows = [
        ('Показов позиций', fmt_rub(tot['impressions'])),
        ('Уник. зрителей', fmt_rub(tot['users'])),
        ('Открыли карточку (CTR)', f"{fmt_rub(tot['opened_users'])} ({_pct_txt(tot['ctr_pct'])})"),
        ('Купили за 24 ч. (CR)', f"{fmt_rub(tot['buyers'])} ({_pct_txt(tot['cr_pct'])})"),
    ]
    slot_rows = [
        (
            f"Стр.{r['page'] + 1} · #{r['position']} (общ.{r['global_position']})",
            f"{fmt_rub(r['users'])} чел. · CTR {_pct_txt(r['ctr_pct'])} · куп. {r['buyers']} ({_pct_txt(r['cr_pct'])})",
        )
        for r in rep['by_position'][:10]
    ]
    tp_rows = [
        (
            f"#{r['tariff_id']} {r['title'][:18]} · поз.{r['global_position']}",
            f"{fmt_rub(r['users'])} чел. · CTR {_pct_txt(r['ctr_pct'])} · {r['buyers']} опл. · ~{fmt_rub(round(r['est_net_rub']))} ₽",
        )
        for r in rep['by_tariff_position'][:10]
    ]
    sig_rows = [
        (
            f"Порядок {r['order_signature'][:22]}",
            f"{fmt_rub(r['users'])} чел. · CTR {_pct_txt(r['ctr_pct'])} · куп. {r['buyers']} ({_pct_txt(r['cr_pct'])}) · ~{fmt_rub(round(r['est_net_rub']))} ₽",
        )
        for r in rep['by_order_signature']
    ]
    note = (
        'Показы записываются с момента включения этой аналитики (история не додумывается). '
        'CTR и покупки считаются в окне 24 ч. после показа той же карточки.'
    )

    def _blk(title: str, rows_data: list[tuple[str, str]]) -> str:
        return f'<b>{esc(title)}</b>\n' + '\n'.join(f'{esc(k)} · <b>{esc(v)}</b>' for k, v in rows_data)

    text_parts = [f'<b>{esc(heading)}</b>\n━━━━━━━━━━━━━━━━━━', _blk('Сводка', summary_rows)]
    rich_parts = [f'<h2>{esc(heading)}</h2>', '<h3>Сводка</h3>' + rich_table(summary_rows)]
    if slot_rows:
        text_parts.append(_blk('Эффективность мест (слотов)', slot_rows))
        rich_parts.append('<h3>По местам в каталоге</h3>' + rich_table(slot_rows))
        text_parts.append(_blk('Товар × позиция', tp_rows))
        rich_parts.append('<h3>Товар × позиция</h3>' + rich_table(tp_rows))
        if sig_rows:
            text_parts.append(_blk('Порядок карточек (ID)', sig_rows))
            rich_parts.append('<h3>Сравнение порядков</h3>' + rich_table(sig_rows))
    else:
        empty = 'Пока нет записанных показов каталога за выбранный период. Откройте каталог или дождитесь трафика.'
        text_parts.append(f'<i>{empty}</i>')
        rich_parts.append(f'<p>{empty}</p>')
    text_parts.append(f'<i>{note}</i>')
    rich_parts.append(f'<footer>{note}</footer>')

    rows = (
        _source_tabs('adm:catpos', period, source),
        _period_tabs('adm:catpos', period, _POS_PERIODS, f':{source}'),
        (cb('🕘 Версии и цены', 'adm:tver:list'), cb('📈 Когорты (сроки)', f'adm:cohorts:{period if period != "1" else "7"}:{source}:all')),
        (cb('🔄 Обновить', call.data), cb('‹ Аналитика', f'adm:stats:{period}:{source}')),
    )
    await screen(call, '\n\n'.join(text_parts), reply_markup=kb(*rows), rich_html=''.join(rich_parts))


# --- 2. Tariff Version History & Price Comparison ---

_LIST_PAGE_SIZE = 6


@analytics_extra_router.callback_query(F.data == 'adm:tver:list')
@analytics_extra_router.callback_query(F.data.regexp(r'^adm:tver:list:[0-9]{1,5}$'))
async def tariff_versions_list_screen(call: CallbackQuery, db: Database):
    await call.answer()
    page = int(call.data.rsplit(':', 1)[1]) if call.data.count(':') == 3 else 0
    items = await tariffs_versions_overview(db)
    total_pages = max(1, (len(items) + _LIST_PAGE_SIZE - 1) // _LIST_PAGE_SIZE)
    page = min(page, total_pages - 1)
    page_items = items[page * _LIST_PAGE_SIZE:(page + 1) * _LIST_PAGE_SIZE]
    heading = '🕘 История версий и цен'
    lines = [
        f'<b>{heading}</b>',
        'Выбери товар, чтобы сравнить конверсию и выручку по версиям карточек и цен:',
    ]
    if total_pages > 1:
        lines.append(f'<i>Страница {page + 1} из {total_pages} (товаров: {len(items)})</i>')
    lines.append('')
    table_rows = []
    buttons = []
    for t in page_items:
        status = '🟢' if t['active'] else '⚪'
        ver_cnt = int(t['version_count'] or 0)
        when = short_date(t['last_changed_at'])[:10] if t['last_changed_at'] else '—'
        summary = f"{fmt_rub(t['rub'])} ₽ / {fmt_rub(t['stars'])} ⭐ · v{ver_cnt} · {when}"
        lines.append(f"{status} <b>#{t['id']} {esc(t['title'][:32])}</b>\n   {esc(summary)}")
        table_rows.append((f"{status} #{t['id']} {t['title'][:24]}", summary))
        buttons.append((cb(f"{status} #{t['id']} {t['title'][:24]} (v{ver_cnt})", f"adm:tver:{t['id']}:0"),))
    nav = pager('adm:tver:list', page, (page + 1) * _LIST_PAGE_SIZE < len(items))
    if nav:
        buttons.append(tuple(nav))
    buttons.append((cb('📐 Позиции каталога', 'adm:catpos:7:all'), cb('‹ Аналитика', 'adm:stats:7:all')))
    note = 'Каждое изменение цены, названия, описания, обложки, публикации или позиции сохраняется новой версией.'
    rich = f'<h2>{heading}</h2>' + rich_table(table_rows) + f'<footer>{note}</footer>'
    await screen(call, '\n'.join(lines) + f'\n\n<i>{note}</i>', reply_markup=kb(*buttons), rich_html=rich)


@analytics_extra_router.callback_query(F.data.regexp(r'^adm:tver:[0-9]{1,16}:[0-9]{1,5}$'))
async def tariff_versions_detail_screen(call: CallbackQuery, db: Database):
    _, _, raw_tid, raw_page = call.data.split(':')
    tid, page = int(raw_tid), int(raw_page)
    data = await tariff_version_comparison(db, tid)
    if not data:
        return await call.answer('Товар не найден.', show_alert=True)
    await call.answer()
    tariff = data['tariff']
    versions = data['versions']
    total_pages = max(1, (len(versions) + _VERSIONS_PAGE_SIZE - 1) // _VERSIONS_PAGE_SIZE)
    page = min(page, total_pages - 1)
    slice_items = versions[page * _VERSIONS_PAGE_SIZE:(page + 1) * _VERSIONS_PAGE_SIZE]

    heading = f"🕘 Версии #{tid} · {tariff['title'][:32]}"
    text_lines = [
        f'<b>{esc(heading)}</b>',
        f"Сейчас: <b>{fmt_rub(tariff['rub'])} ₽ / {fmt_rub(tariff['stars'])} ⭐</b> · версий: <b>{len(versions)}</b>",
        '',
    ]
    rich_blocks = [
        f'<h2>{esc(heading)}</h2>',
        f"<p>Сейчас: <b>{fmt_rub(tariff['rub'])} ₽ / {fmt_rub(tariff['stars'])} ⭐</b> · версий: <b>{len(versions)}</b></p>",
    ]
    for v in slice_items:
        dt_from = short_date(v['created_at'])
        dt_to = short_date(v['ended_at']) if v['ended_at'] else 'сейчас'
        pos_txt = f"#{v['catalog_global_position']} (стр. {v['catalog_page'] + 1})" if v['catalog_global_position'] else 'скрыт'
        extra_diffs = len(v['diff_lines']) - 4
        diff_txt = '; '.join(v['diff_lines'][:4]) + (f' (+{extra_diffs})' if extra_diffs > 0 else '')
        rev_pv = f"~{fmt_money(v['rev_per_visitor'])} ₽" if v['rev_per_visitor'] is not None else '—'
        v_rows = [
            ('Период', f'{dt_from} → {dt_to}'),
            ('Цена', f"{fmt_rub(v['rub'])} ₽ / {fmt_rub(v['stars'])} ⭐"),
            ('Позиция / вид', f"{pos_txt} · {'виден' if v['active'] else 'скрыт'}"),
            ('Изменения', diff_txt),
            ('Показы / посетители', f"{fmt_rub(v['imp_users'])} / {fmt_rub(v['visitors'])}"),
            ('Покупки / CR', f"{fmt_rub(v['buyers'])} ({_pct_txt(v['cr_pct'])})"),
            ('Выручка (оценка)', f"~{fmt_rub(round(v['est_net_rub']))} ₽ · {rev_pv}/пос."),
        ]
        title_line = f"v{v['version_no']} · {fmt_rub(v['rub'])} ₽ / {fmt_rub(v['stars'])} ⭐"
        text_lines.append(f'<b>{esc(title_line)}</b>')
        text_lines.extend(f'{esc(k)} · <b>{esc(val)}</b>' for k, val in v_rows)
        text_lines.append('')
        rich_blocks.append(f'<h3>{esc(title_line)}</h3>' + rich_table(v_rows))

    note = (
        'Посетители и покупки относятся к окну действия версии [от создания до следующей правки]. '
        'Выручка — расчётная чистыми (СБП после комиссии, Stars по курсу вывода).'
    )
    text_lines.append(f'<i>{note}</i>')
    rich_blocks.append(f'<footer>{note}</footer>')

    rows = []
    nav = pager(f'adm:tver:{tid}', page, (page + 1) * _VERSIONS_PAGE_SIZE < len(versions))
    if nav:
        rows.append(tuple(nav))
    rows.extend([
        (cb('📦 К карточке товара', f'adm:t:{tid}'), cb('🔄 Обновить', call.data)),
        (cb('‹ Все товары (версии)', 'adm:tver:list'), cb('‹ Аналитика', 'adm:stats:7:all')),
    ])
    await screen(call, '\n'.join(text_lines), reply_markup=kb(*rows), rich_html=''.join(rich_blocks))


# --- 3. Fixed-Horizon Cohort Conversion Analytics ---

@analytics_extra_router.callback_query(
    F.data.regexp(r'^adm:cohorts:(7|30|90|all):(all|owner|partner):(all|premium|regular)$')
)
async def cohort_horizons_screen(call: CallbackQuery, db: Database):
    await call.answer()
    _, _, period, source, segment = call.data.split(':')
    days = None if period == 'all' else int(period)
    rep = await cohort_horizon_report(db, days, source=source, segment=segment)
    src_tag = {'all': '', 'owner': ' · Мои', 'partner': ' · Партн.'}[source]
    seg_tag = {'all': '', 'premium': ' · Premium', 'regular': ' · Без Prem.'}[segment]
    heading = f'📈 Когорты по срокам{src_tag}{seg_tag} · {_COH_PERIODS[period]}'

    max_cr = max((h['cr_pct'] or 0.0 for h in rep['horizons']), default=0.0)
    horizon_rows = []
    for h in rep['horizons']:
        cr_str = f"{h['cr_pct']:.2f}%".replace('.', ',') if h['cr_pct'] is not None else '—'
        arpu_str = f"~{fmt_money(h['arpu'])} ₽" if h['arpu'] is not None else '—'
        delayed = f" (+{h['marginal_buyers']})" if h['marginal_buyers'] and h['key'] != '5m' else ''
        horizon_rows.append((
            h['label'],
            f"{_bar(h['cr_pct'], max_cr)} {cr_str} · {h['buyers']}{delayed}/{h['eligible']} · ARPU {arpu_str}",
        ))

    day_rows = []
    for d in rep['by_day'][:8]:
        parts = []
        for k in ('5m', '1h', '24h', '3d', '7d', '30d'):
            info = d['horizons'][k]
            parts.append(f"{info['cr_pct']:.0f}%" if info['cr_pct'] is not None else '—')
        day_rows.append((f"{d['day']} ({d['users']})", ' / '.join(parts)))

    note = (
        'В знаменателе каждого окна учитываются только пользователи, чьё окно уже полностью прошло '
        '(«—» означает, что когорта ещё не созрела). Число в скобках (+N) — отложенные первые покупки '
        'внутри нового окна. Дневная таблица: 5м / 1ч / 24ч / 3д / 7д / 30д.'
    )

    def _blk(title: str, rows_data: list[tuple[str, str]]) -> str:
        return f'<b>{esc(title)}</b>\n' + '\n'.join(f'{esc(k)} · <b>{esc(v)}</b>' for k, v in rows_data)

    text_parts = [
        f"<b>{esc(heading)}</b>\nНовых пользователей в выборке: <b>{fmt_rub(rep['total_users'])}</b>",
        _blk('Накопленная конверсия по окнам', horizon_rows),
    ]
    rich_parts = [
        f'<h2>{esc(heading)}</h2>',
        f"<p>Новых пользователей: <b>{fmt_rub(rep['total_users'])}</b></p>",
        '<h3>Накопленная конверсия</h3>' + rich_table(horizon_rows),
    ]
    if day_rows:
        text_parts.append(_blk('По дням (5м / 1ч / 24ч / 3д / 7д / 30д)', day_rows))
        rich_parts.append('<h3>По дням (5м / 1ч / 24ч / 3д / 7д / 30д)</h3>' + rich_table(day_rows))
    text_parts.append(f'<i>{note}</i>')
    rich_parts.append(f'<footer>{note}</footer>')

    stats_period = 'all' if period in ('90', 'all') else period
    rows = (
        _period_tabs('adm:cohorts', period, _COH_PERIODS, f':{source}:{segment}'),
        _source_tabs('adm:cohorts', period, source, f':{segment}'),
        tuple(
            cb(lbl, f'adm:cohorts:{period}:{source}:{seg}', style='primary' if seg == segment else None)
            for seg, lbl in _COH_SEGS.items()
        ),
        (cb('🧭 Поведение когорт', f'adm:behavior:{stats_period}:{source}'), cb('📐 Позиции каталога', f'adm:catpos:{stats_period}:{source}')),
        (cb('🔄 Обновить', call.data), cb('‹ Аналитика', f'adm:stats:{stats_period}:{source}')),
    )
    await screen(call, '\n\n'.join(text_parts), reply_markup=kb(*rows), rich_html=''.join(rich_parts))
