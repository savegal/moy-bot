"""Owner-only journey reports; mounted under the existing administration router."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from .db_export import full_backup, analysis_export, file_sha256, telegram_parts

from aiogram import Router, F
from aiogram.types import CallbackQuery, FSInputFile

from .admin_ui import screen, pager
from .analytics import report_cutoff
from .journey import journey_summary, user_timeline, product_viewers, product_journey_details, SCREEN_LABELS
from .ui import cb, kb, esc, fmt_rub

journey_admin_router = Router(name='admin_journey')
PERIOD = {'1': '24 часа', '7': '7 дней', '30': '30 дней', 'all': 'Всё время'}
SOURCE = {'all': 'Все', 'owner': 'Мои', 'partner': 'Партнёры'}
SEGMENT = {'all': 'Все', 'buyers': 'Покупатели', 'nonbuyers': 'Без покупки', 'blocked': 'Блок'}
SIZE = 4
VIEWER_SIZE = 7


def label(key, tid=0):
    return SCREEN_LABELS.get(key, key) + (f' #{tid}' if tid else '')


def cutoff(period):
    return report_cutoff(None if period == 'all' else int(period))


def navigation(period, source, segment):
    return [
        tuple(cb(k, f'adm:journey:{p}:{source}:{segment}:0', style='primary' if p==period else None)
              for p,k in PERIOD.items()),
        tuple(cb(k, f'adm:journey:{period}:{s}:{segment}:0', style='primary' if s==source else None)
              for s,k in SOURCE.items()),
        tuple(cb(k, f'adm:journey:{period}:{source}:{seg}:0', style='primary' if seg==segment else None)
              for seg,k in SEGMENT.items()),
    ]


@journey_admin_router.callback_query(F.data.regexp(r'^adm:journey:(1|7|30|all):(all|owner|partner):(all|buyers|nonbuyers|blocked):[0-9]{1,5}$'))
async def journey_dashboard(call: CallbackQuery, db):
    await call.answer()
    _,_,period,source,segment,raw_page=call.data.split(':')
    page=int(raw_page)
    result=await journey_summary(db,cutoff(period),source,segment)
    totals=result['totals']
    lines=[f'<b>🧭 Путь покупателей · {PERIOD[period]}</b>',
           f'{SOURCE[source]} · {SEGMENT[segment]}',
           f"Просмотров: <b>{fmt_rub(totals['views'])}</b> · людей: <b>{fmt_rub(totals['users'])}</b>",
           f"Карточек: {fmt_rub(totals['cards'] or 0)} · превью: {fmt_rub(totals['previews'] or 0)}",
           f"Выбор оплаты: {totals['checkouts']} · показ счёта: {totals['invoice_views']}",
           '', '<b>Сеансы просмотра (разрыв &gt; 30 мин.)</b>']
    session=result['session_stats']
    lines.extend([f"Сеансов: <b>{session['sessions']}</b> · одноэкранных: {session['single_screen']}",
                  f"Экраны/сеанс: {session['avg_screens']} · повторные посетители: {session['returning_users']}",
                  f"Средний интервал первого–последнего экрана: {session['avg_span']} с",
                  '', '<b>Первый / последний экран сеанса</b>'])
    for point,title in (('first','В начале'),('last','В конце')):
        entries=[r for r in result['endpoints'] if r['point']==point][:4]
        lines.append(title+': '+(' · '.join(f"{esc(label(r['event_key'],r['tariff_id']))} {r['n']}" for r in entries) or '—'))
    lines.extend(['','<b>Первый / последний экран человека за период</b>'])
    for point,title in (('first','Первый'),('last','Последний')):
        items=[r for r in result['user_endpoints'] if r['point']==point][:3]
        lines.append(title+': '+(' · '.join(f"{esc(label(r['event_key'],r['tariff_id']))} {r['n']}" for r in items) or '—'))
    lines.extend(['','<b>Частые переходы (до 30 мин.)</b>'])
    lines.extend(f"{esc(label(r['prev_key'],r['prev_tid']))} → {esc(label(r['event_key'],r['tariff_id']))} · {r['n']} ({r['users']} чел.)"
                 for r in result['transitions'][:7])
    if result['payment_total']:
        coverage=result['payment_coverage']
        lines.extend(['','<b>До / после оплаты (±30 мин.)</b>',
          f"Оплат: {result['payment_total']} · есть экран до: {coverage['before']} · после: {coverage['after']}"])
        for point,title in (('before','До'),('after','После')):
            items=[r for r in result['payment_neighbors'] if r['point']==point][:4]
            lines.append(title+': '+(' · '.join(f"{esc(label(r['event_key'],r['tariff_id']))} {r['n']}" for r in items) or '—'))
    if result['tags']:
        lines.extend(['','<b>Метки переходника · запуски / покупатели</b>'])
        for tag in result['tags'][:5]:
            lines.append(f"{esc(tag['campaign_tag'])} · {tag['users']} / {tag['buyers']} ({100*tag['buyers']/tag['users']:.1f}%) · новых за период: {tag['new_in_period']}")
        lines.append('<i>Первая метка в периоде, покупка за 7 дней после запуска; не счётчик кликов.</i>')
    lines.extend(['','<b>Товары · карточка / превью / выбор / счёт / покупатель</b>'])
    products=result['products']; start=page*SIZE
    rows=navigation(period,source,segment)
    for item in products[start:start+SIZE]:
        tid=item['tariff_id']
        cr=100*item['paid_users']/item['card_users'] if item['card_users'] else 0
        lines.append(f"#{tid} {esc((item['title'] or 'Товар')[:28])} · <b>{item['card_users']}</b>/{item['preview_users']}/{item['checkout_users']}/{item['invoice_users']}/{item['paid_users']} · {cr:.1f}%")
        rows.append((cb(f"👥 #{tid} {str(item['title'] or 'Товар')[:32]}",f'adm:jprod:{tid}:{period}:{source}:{segment}:0'),))
    nav=pager(f'adm:journey:{period}:{source}:{segment}',page,start+SIZE<len(products))
    if nav: rows.append(tuple(nav))
    lines.extend(['','<i>Ступени — уникальные люди, не обязательная линейная воронка. Покупка связана с карточкой того же товара за 24 ч, не причинный эффект. Фильтры по текущей когорте. '
                  'Сеансы ограничены периодом; интервал экранов не время в приложении. Без URL-кликов, закрытий приложения и неоднозначной секунды оплаты.</i>'])
    rows.extend([(cb('📦 Экспорт аналитики','adm:dbexport'),cb('🔄 Обновить',call.data)),(cb('‹ Аналитика',f'adm:stats:{period}:{source}'),)])
    await screen(call,'\n'.join(lines),reply_markup=kb(*rows))


@journey_admin_router.callback_query(F.data.regexp(r'^adm:jprod:[0-9]{1,16}:(1|7|30|all):(all|owner|partner):(all|buyers|nonbuyers|blocked):[0-9]{1,5}$'))
async def journey_product(call: CallbackQuery,db):
    await call.answer()
    _,_,tid,period,source,segment,page=call.data.split(':'); tid,page=int(tid),int(page)
    items=await product_viewers(db,tid,cutoff(period),page,VIEWER_SIZE,source=source,segment=segment)
    tariff=await db.read('SELECT title FROM tariffs WHERE id=?',(tid,))
    details=await product_journey_details(db,tid,cutoff(period),source,segment)
    lines=[f"<b>👥 #{tid} {esc((tariff or {}).get('title','Товар')[:90])}</b>",
           f'{PERIOD[period]} · {SOURCE[source]} · {SEGMENT[segment]} · стр. {page+1}', '',
           '<b>После карточки в том же сеансе · уникальные люди</b>',
           f"Карточка: <b>{details['card_users']}</b> · сеансов: {details['card_sessions']}",
           f"Превью: {details['after_preview']} · способы оплаты: {details['after_checkout']} · счёт: {details['after_invoice']}",
           f"Выбор → счёт: {details['checkout_then_invoice']} · повтор карточки: {details['repeat_card']} · возврат с другого экрана: {details['returned_card']}",
           '', 'Карточка / превью / экран оплаты / счёт (показы)',
           '✅ — есть оплаченный, не возвращённый заказ этого товара (за всё время).']
    rows=[]
    for x in items[:VIEWER_SIZE]:
        lines.append(f"{'✅' if x['bought'] else '▫️'} <code>{x['user_id']}</code> · {x['cards']}/{x['previews']}/{x['checkouts']}/{x['invoices']} · {esc(x['latest'][:16])} UTC")
        rows.append((cb(f"👤 {x['user_id']} · история",f"adm:juser:{x['user_id']}:0"),))
    nav=pager(f'adm:jprod:{tid}:{period}:{source}:{segment}',page,len(items)>VIEWER_SIZE)
    if nav: rows.append(tuple(nav))
    rows.extend([(cb('🔄 Обновить',call.data),),(cb('‹ Путь покупателей',f'adm:journey:{period}:{source}:{segment}:0'),)])
    await screen(call,'\n'.join(lines),reply_markup=kb(*rows))


@journey_admin_router.callback_query(F.data.regexp(r'^adm:juser:[0-9]{1,16}:[0-9]{1,6}$'))
async def journey_user(call: CallbackQuery,db):
    await call.answer()
    _,_,uid,page=call.data.split(':'); uid,page=int(uid),int(page)
    items=await user_timeline(db,uid,page)
    lines=[f'<b>🧭 История действий · {uid}</b>',f'Сначала новые · стр. {page+1} · UTC','']
    for e in items[:12]:
        key=e['event_key']; typ={'view':'👁','action':'👆','order':'💳','lifecycle':'•'}.get(e['kind'],'•')
        product=f" · {esc(str(e['title'])[:28])}" if e.get('title') else ''
        provider=f" · {esc(e['provider'])}" if e['provider'] else ''
        tag=f" · {esc(e['campaign_tag'])}" if e['campaign_tag'] else ''
        price = (f" · {e['amount_rub']} ₽" if e['amount_rub'] is not None else '')
        if e['amount_stars'] is not None:
            price+=f" / {e['amount_stars']} ⭐"
        extra=(f" · стр. {e['page']+1}" if e['page'] else '')+(f" · #{esc(e['order_id'][:8])}" if e['order_id'] else '')
        time = e['occurred_at'][:23] if not e['historical'] else e['occurred_at'][:19]
        lines.append(f"{esc(time.replace('T',' '))} {typ} {esc(label(key,e['tariff_id']))}{product}{provider}{tag}{price}{extra}")
    if not items: lines.append('Нет записей за эту страницу.')
    lines.append('\n<i>👁 показан экран · 👆 нажатие · 💳 запись заказа. 💳 и даты из базы имеют точность до секунды; порядок внутри той же секунды может быть неопределим.</i>')
    rows=[]
    nav=pager(f'adm:juser:{uid}',page,len(items)>12)
    if nav: rows.append(tuple(nav))
    rows.extend([(cb('🔄 Обновить',call.data),cb('👤 Пользователь',f'adm:user:{uid}')),(cb('‹ Аналитика','adm:journey:7:all:all:0'),)])
    await screen(call,'\n'.join(lines),reply_markup=kb(*rows))



_EXPORT_LOCK = asyncio.Lock()


@journey_admin_router.callback_query(F.data == 'adm:dbexport')
async def export_menu(call: CallbackQuery):
    await call.answer()
    text=('<b>📦 Выгрузка базы</b>\n\n'
          '<b>📊 Для анализа (v3, полная)</b> — ZIP со всеми аналитическими таблицами в CSV: '
          'пользователи, товары, история версий и цен, показы позиций каталога, заказы и сверка CactusPay, '
          'полная хронология, сеансы, покупки, выдача, кампании, микроофферы, промокоды (хэш), отзывы, '
          'Stars-транзакции/аномалии, партнёрка, когорты (5м/1ч/24ч/3д/7д/30д), настройки, аудит и '
          'инвентарь всех таблиц (<code>table_inventory.csv</code>). '
          'Личные идентификаторы, контакты, сообщения и секреты заменены псевдонимами / исключены.\n\n'
          '<b>🗃 Полная база</b> — 100% бинарная копия SQLite (<code>PRAGMA integrity_check</code>) '
          'со всеми таблицами, текстами и WAL-записями. Без шифрования и <code>.env</code>/ключей вне БД. '
          'Только для личного безопасного хранения.')
    await screen(call,text,reply_markup=kb((cb('📊 Выгрузить аналитику','adm:export:analysis',style='primary'),),
                                          (cb('🗃 Полная база','adm:export:ask'),),
                                          (cb('‹ Назад','adm:home'),)))


@journey_admin_router.callback_query(F.data == 'adm:export:ask')
async def export_confirm(call: CallbackQuery):
    await call.answer()
    await screen(call,'<b>🗃 Полная копия SQLite</b>\n\nФайл не зашифрован и содержит личные данные, '
                 'настройки и платёжные записи. Telegram-чат с ботом не имеет сквозного шифрования. '
                 'Скачайте копию в безопасное место; для передачи нейросети используйте аналитический ZIP.',
                 reply_markup=kb((cb('Скачать полную базу','adm:export:full',style='danger'),),
                                 (cb('‹ Назад','adm:dbexport'),)))


@journey_admin_router.callback_query(F.data.in_({'adm:export:analysis','adm:export:full'}))
async def export_db(call: CallbackQuery,db,config,bot):
    if (call.from_user.id not in config.admin_ids or not call.message
            or call.message.chat.type!='private' or call.message.chat.id!=call.from_user.id):
        return await call.answer('Нет доступа.',show_alert=True)
    if _EXPORT_LOCK.locked():
        return await call.answer('Выгрузка уже выполняется.',show_alert=True)
    full=call.data.endswith(':full')
    async with _EXPORT_LOCK:
        await call.answer('Готовлю снимок базы…')
        try:
            with tempfile.TemporaryDirectory(prefix='aurora-export-') as tmp:
                name=datetime.now(timezone.utc).strftime('aurora_%Y%m%d_%H%M%S')
                path=await asyncio.to_thread(full_backup if full else analysis_export,db.path,Path(tmp),name)
                digest=(await asyncio.to_thread(file_sha256,path))[:12]
                files=await asyncio.to_thread(telegram_parts,path)
                for i,part in enumerate(files,1):
                    caption=(f'🗃 Полная SQLite (integrity_check OK · SHA256 {digest}…). Без шифрования, не передавайте посторонним.' if full
                             else f'📊 Полная аналитика v3 CSV (SHA256 {digest}…). Псевдонимы действуют внутри этой выгрузки.')
                    if len(files)>1:
                        caption+=f' Часть {i}/{len(files)}; скачайте и объедините все части по порядку (см. документацию).'
                    await bot.send_document(call.from_user.id,FSInputFile(part),caption=caption,request_timeout=120)
                await db.audit(call.from_user.id,'database_export','full_plain' if full else 'analysis')
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('Database export failed: %s',type(exc).__name__)
            await call.message.answer('Не удалось отправить выгрузку. Проверьте свободное место и доступность Telegram; повторите позже.')
