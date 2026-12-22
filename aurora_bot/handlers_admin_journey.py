"""Owner-only journey reports; mounted under the existing administration router."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from cryptography.fernet import Fernet
from .db_export import encrypted_backup, analysis_export

from aiogram import Router, F
from aiogram.types import CallbackQuery, FSInputFile

from .admin_ui import screen, pager
from .analytics import report_cutoff
from .journey import journey_summary, user_timeline, product_viewers, SCREEN_LABELS
from .ui import cb, kb, esc, fmt_rub

journey_admin_router = Router(name='admin_journey')
PERIOD = {'1': '24 часа', '7': '7 дней', '30': '30 дней', 'all': 'Всё время'}
SOURCE = {'all': 'Все', 'owner': 'Мои', 'partner': 'Партнёры'}
SEGMENT = {'all': 'Все', 'buyers': 'Покупатели', 'nonbuyers': 'Без покупки', 'blocked': 'Блок'}
SIZE = 7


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
           '', '<b>Первые / последние наблюдаемые экраны</b>']
    for point,title in (('first','В начале'),('last','В конце')):
        entries=[r for r in result['endpoints'] if r['point']==point][:4]
        lines.append(title+': '+(' · '.join(f"{esc(label(r['event_key'],r['tariff_id']))} {r['n']}" for r in entries) or '—'))
    lines.extend(['','<b>Частые переходы (до 30 мин.)</b>'])
    lines.extend(f"{esc(label(r['prev_key'],r['prev_tid']))} → {esc(label(r['event_key'],r['tariff_id']))} · {r['n']} ({r['users']} чел.)"
                 for r in result['transitions'][:7])
    if result['payment_neighbors']:
        lines.extend(['','<b>Ближайшие экраны до / после оплаты</b>'])
        for point,title in (('before','До'),('after','После')):
            items=[r for r in result['payment_neighbors'] if r['point']==point][:4]
            lines.append(title+': '+(' · '.join(f"{esc(label(r['event_key'],r['tariff_id']))} {r['n']}" for r in items) or '—'))
    if result['tags']:
        lines.extend(['','<b>Метки переходника · запуски / покупатели</b>'])
        for tag in result['tags'][:5]:
            lines.append(f"{esc(tag['campaign_tag'])} · {tag['users']} / {tag['buyers']} ({100*tag['buyers']/tag['users']:.1f}%)")
        lines.append('<i>Первая метка в периоде, покупки после запуска; не счётчик кликов.</i>')
    lines.extend(['','<b>Карточки · просмотры / люди / превью / оплата / счёт</b>'])
    products=result['products']; start=page*SIZE
    rows=navigation(period,source,segment)
    for item in products[start:start+SIZE]:
        tid=item['tariff_id']
        lines.append(f"#{tid} {esc((item['title'] or 'Товар')[:28])} · {item['cards']}/{item['users']}/{item['previews']}/{item['checkouts']}/{item['invoices']}")
        rows.append((cb(f"👥 #{tid} {str(item['title'] or 'Товар')[:32]}",f'adm:jprod:{tid}:{period}:{source}:{segment}:0'),))
    nav=pager(f'adm:journey:{period}:{source}:{segment}',page,start+SIZE<len(products))
    if nav: rows.append(tuple(nav))
    lines.extend(['','<i>Только наблюдаемые события. Последний экран не означает выход из приложения. '
                  'Нативное окно Stars и URL-клики Telegram не сообщает. События в секунду оплаты не используются в сравнении. '
                  'Для старых записей известны только ранее записанные просмотры.</i>'])
    rows.extend([(cb('📦 Экспорт аналитики','adm:dbexport'),cb('🔄 Обновить',call.data)),(cb('‹ Аналитика',f'adm:stats:{period}:{source}'),)])
    await screen(call,'\n'.join(lines),reply_markup=kb(*rows))


@journey_admin_router.callback_query(F.data.regexp(r'^adm:jprod:[0-9]{1,12}:(1|7|30|all):(all|owner|partner):(all|buyers|nonbuyers|blocked):[0-9]{1,5}$'))
async def journey_product(call: CallbackQuery,db):
    await call.answer()
    _,_,tid,period,source,segment,page=call.data.split(':'); tid,page=int(tid),int(page)
    items=await product_viewers(db,tid,cutoff(period),page,10,source=source,segment=segment)
    tariff=await db.read('SELECT title FROM tariffs WHERE id=?',(tid,))
    lines=[f"<b>👥 #{tid} {esc((tariff or {}).get('title','Товар')[:90])}</b>", f'{PERIOD[period]} · {SEGMENT[segment]} · стр. {page+1}', '',
           'Карточка / превью / экран оплаты / счёт']
    rows=[]
    for x in items[:10]:
        lines.append(f"<code>{x['user_id']}</code> · {x['cards']}/{x['previews']}/{x['checkouts']}/{x['invoices']} · {esc(x['latest'][:16])} UTC")
        rows.append((cb(f"👤 {x['user_id']} · история",f"adm:juser:{x['user_id']}:0"),))
    nav=pager(f'adm:jprod:{tid}:{period}:{source}:{segment}',page,len(items)>10)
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
        lines.append(f"{esc(e['occurred_at'][:19].replace('T',' '))} {typ} {esc(label(key,e['tariff_id']))}{product}{provider}{tag}")
    if not items: lines.append('Нет записей за эту страницу.')
    lines.append('\n<i>👁 показан экран · 👆 нажатие · 💳 запись заказа. Порядок событий в одну секунду старой истории может быть неопределим.</i>')
    rows=[]
    nav=pager(f'adm:juser:{uid}',page,len(items)>12)
    if nav: rows.append(tuple(nav))
    rows.extend([(cb('🔄 Обновить',call.data),cb('👤 Пользователь',f'adm:user:{uid}')),(cb('‹ Аналитика','adm:journey:7:all:all:0'),)])
    await screen(call,'\n'.join(lines),reply_markup=kb(*rows))



_EXPORT_LOCK = asyncio.Lock()


@journey_admin_router.callback_query(F.data == 'adm:dbexport')
async def export_menu(call: CallbackQuery,config):
    await call.answer()
    text=('<b>📦 Выгрузка базы</b>\n\n'
          '<b>📊 Для анализа</b> — ZIP с CSV: действия, заказы, цены, когорты. '
          'Без реальных Telegram ID, личных сообщений, ссылок и секретов. Идентификаторы связаны внутри выгрузки.\n\n'
          '<b>🔐 Полная копия</b> — вся SQLite база с настройками, статистикой и заказами, '
          'в зашифрованных частях. Только для резервного копирования. Не отправляйте её нейросетям. '
          'Файлы конфигурации сервера и ключи вне SQLite не входят.\n\n'
          f"Ключ полной копии: {'настроен' if config.admin_backup_key else 'не задан (ADMIN_BACKUP_KEY в .env)'}.")
    await screen(call,text,reply_markup=kb((cb('📊 Выгрузить аналитику','adm:export:analysis',style='primary'),),
                                          (cb('🔐 Полная база','adm:export:ask'),),
                                          (cb('‹ Назад','adm:home'),)))


@journey_admin_router.callback_query(F.data == 'adm:export:ask')
async def export_confirm(call: CallbackQuery,config):
    if not config.admin_backup_key:
        return await call.answer('Настройте ADMIN_BACKUP_KEY в .env и перезапустите бот. См. документацию.',show_alert=True)
    try:
        Fernet(config.admin_backup_key.encode('ascii'))
    except (ValueError,UnicodeError):
        return await call.answer('Некорректный ADMIN_BACKUP_KEY.',show_alert=True)
    await call.answer()
    await screen(call,'<b>🔐 Полная копия SQLite</b>\n\nВ архиве есть личные данные и настройки. '
                 'Зашифрованные части отправятся только в этот личный чат. Ключ хранится отдельно.',
                 reply_markup=kb((cb('Подтвердить выгрузку','adm:export:full',style='danger'),),
                                 (cb('‹ Назад','adm:dbexport'),)))


@journey_admin_router.callback_query(F.data.in_({'adm:export:analysis','adm:export:full'}))
async def export_db(call: CallbackQuery,db,config,bot):
    # Defense in depth: only preconfigured owner in their own DM receives a snapshot.
    if call.from_user.id not in config.admin_ids or call.message.chat.id != call.from_user.id:
        return await call.answer('Нет доступа.',show_alert=True)
    if _EXPORT_LOCK.locked():
        return await call.answer('Выгрузка уже выполняется.',show_alert=True)
    full=call.data.endswith(':full')
    if full:
        try:
            Fernet(config.admin_backup_key.encode('ascii'))
        except (ValueError,UnicodeError):
            return await call.answer('Настройте корректный ADMIN_BACKUP_KEY.',show_alert=True)
    await call.answer('Готовлю снимок базы…')
    async with _EXPORT_LOCK:
        try:
            with tempfile.TemporaryDirectory(prefix='aurora-export-') as tmp:
                name=datetime.now(timezone.utc).strftime('aurora_%Y%m%d_%H%M%S')
                if full:
                    files=await asyncio.to_thread(encrypted_backup,db.path,Path(tmp),config.admin_backup_key,name)
                else:
                    files=[await asyncio.to_thread(analysis_export,db.path,Path(tmp),name)]
                for i,path in enumerate(files,1):
                    if path.stat().st_size>49*1024*1024:
                        raise RuntimeError('export exceeds Telegram file limit')
                    caption=(f'🔐 Зашифрованная SQLite · часть {i}/{len(files)}. Скачайте все части.' if full
                             else '📊 Аналитика: CSV + описание. Псевдонимы действуют в рамках этой выгрузки.')
                    await bot.send_document(call.from_user.id,FSInputFile(path),caption=caption,request_timeout=120)
                await db.audit(call.from_user.id,'database_export','full_encrypted' if full else 'analysis')
        except Exception:
            # Never expose a filesystem path, secret or raw DB contents to the chat on error.
            await call.message.answer('Не удалось отправить выгрузку. Проверьте ключ, размер и доступность Telegram; повторите позже.')
