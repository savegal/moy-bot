"""Consistent SQLite snapshots and allowlisted, pseudonymized analytical CSVs."""
from __future__ import annotations

from contextlib import closing
import csv
import hashlib
import hmac
import io
import json
import secrets
import sqlite3
import zipfile
from pathlib import Path
from datetime import datetime, timezone

from .journey import TIMELINE_SQL, SESSION_CTES, _read_summary

TELEGRAM_FILE_BYTES = 49 * 1024 * 1024
CHUNK_BYTES = 40 * 1024 * 1024


def snapshot(source: str, destination: Path):
    """Online backup of all committed database pages, including WAL contents."""
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True, timeout=15)) as src:
        with closing(sqlite3.connect(destination)) as dst:
            src.backup(dst, pages=256, sleep=0.05)
            if dst.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('SQLite snapshot integrity check failed')
    return destination


def full_backup(source: str, directory: Path, name: str):
    """Plain, restorable SQLite file. No encryption keys or server configuration."""
    return snapshot(source,directory/f'{name}.sqlite3')


def telegram_parts(path: Path):
    """Small files sent unchanged; split oversized exports into lossless binary parts."""
    if path.stat().st_size<=TELEGRAM_FILE_BYTES:
        return [path]
    parts=[]
    with path.open('rb') as stream:
        for i,chunk in enumerate(iter(lambda:stream.read(CHUNK_BYTES),b''),1):
            part=path.with_name(f'{path.name}.part{i:04d}')
            part.write_bytes(chunk)
            parts.append(part)
    return parts


def _safe_csv(value):
    if isinstance(value,str) and value.lstrip(' \t\r\n\ufeff').startswith(('=','+','-','@')):
        return "'" + value
    return value


def analysis_export(source: str, directory: Path, name: str):
    """Explicit field allowlist. No raw customer identifiers, support text or payment secrets."""
    raw = snapshot(source,directory/'snapshot.sqlite3')
    archive = directory/f'{name}_analysis.zip'
    salt = secrets.token_bytes(32)
    metadata = {'version':2,'time_zone':'UTC','exported_at':datetime.now(timezone.utc).isoformat(),
                'tables':{},'session_gap_minutes':30,'product_attribution_hours':24,'campaign_attribution_days':7}

    def pseudonym(kind,value):
        if value is None or value=='':
            return ''
        return hmac.new(salt,f'{kind}:{value}'.encode(),hashlib.sha256).hexdigest()[:24]

    try:
        with closing(sqlite3.connect(raw)) as con, zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED,allowZip64=True) as z:
            con.row_factory=sqlite3.Row

            def write_rows(filename,cols,rows,transforms=None):
                transforms=transforms or {}
                count=0
                with z.open(filename,'w',force_zip64=True) as f, io.TextIOWrapper(f,encoding='utf-8',newline='') as out:
                    writer=csv.writer(out)
                    writer.writerow(cols)
                    for row in rows:
                        writer.writerow([_safe_csv(transforms[c](x) if c in transforms else x) for c,x in zip(cols,row)])
                        count+=1
                metadata['tables'][filename]={'rows':count,'columns':cols}

            def write_csv(filename,sql,transforms=None):
                cur=con.execute(sql)
                write_rows(filename,[x[0] for x in cur.description],cur,transforms)

            customer=lambda v:pseudonym('user',v)
            order=lambda v:pseudonym('order',v)
            receiver=lambda v:'main' if not v else pseudonym('receiver',v)
            channel=lambda v:pseudonym('channel',v)
            greeting=lambda v:pseudonym('greeting',v)
            interaction=lambda v:pseudonym('interaction',v)

            write_csv('users.csv', """SELECT user_id AS customer,created_at,first_start_at,last_seen,source_kind,
                source_partner_id AS partner,is_premium,bot_blocked_at,bot_unblocked_at,
                last_viewed_tariff_id,last_viewed_at,view_reminder_sent_at,promo_push_sent_at,last_review_push_at,
                broadcast_opt_in,broadcast_opt_out FROM users""",{'customer':customer,'partner':customer})
            write_csv('products.csv',"""SELECT id AS product,title,rub,stars,duration_days,active,tier,micro_offer
                FROM tariffs""")
            write_csv('orders.csv',"""SELECT id AS order_ref,user_id AS customer,tariff_id AS product,provider,
                payment_bot_id AS receiver,amount_rub,amount_stars,status,created_at,invoice_sent_at,invoice_shown_at,
                checkout_shown_at,paid_at,expires_at,refund_requested_at,order_kind,net_rub,partner_rub,partner_stars,
                storefront_layout,storefront_experiment_id,fee_pct,partner_id AS partner,greeting_event_id AS greeting,
                duration_days,notice_sent,notice_sent_at,invoice_failure_at,invoice_failure_kind,invoice_rejected_at,
                reconcile_failure_at,cart_reminder_sent,
                CASE WHEN provider!='admin' AND status='paid' AND refund_requested_at IS NULL THEN 1 ELSE 0 END AS is_revenue
                FROM orders""",{'order_ref':order,'customer':customer,'receiver':receiver,'partner':customer,'greeting':greeting})
            write_csv('events.csv',f"""SELECT user_id AS customer,kind,event_key,tariff_id AS product,
                order_id AS order_ref,provider,page,layout,amount_rub,amount_stars,source_kind,premium,
                campaign_tag,occurred_at,historical,sequence,interaction_id AS interaction
                FROM ({TIMELINE_SQL}) ORDER BY user_id,occurred_at,sequence,event_key,order_id""",
                {'customer':customer,'order_ref':order,'interaction':interaction})
            # Session rows and individual screen positions make raw sequences easy to
            # analyze without relying on the order of ZIP records or guessing inactivity.
            write_csv('session_views.csv',f"""WITH v AS (SELECT * FROM journey_events WHERE kind='view'),{SESSION_CTES}
                SELECT user_id AS customer,session_id,position,id AS event_id,event_key,tariff_id AS product,page,
                occurred_at,CASE WHEN position>1 THEN prev_key END AS previous_screen,
                CASE WHEN position>1 THEN prev_tid END AS previous_product,next_key AS next_screen,next_tid AS next_product,
                CASE WHEN next_at IS NOT NULL THEN ROUND((julianday(next_at)-julianday(occurred_at))*86400,3) END AS seconds_to_next
                FROM sessions ORDER BY user_id,session_id,position""",{'customer':customer})
            write_csv('sessions.csv',f"""WITH v AS (SELECT * FROM journey_events WHERE kind='view'),{SESSION_CTES}
                SELECT user_id AS customer,session_id,MIN(occurred_at) AS first_view,MAX(occurred_at) AS last_view,
                COUNT(*) AS views,COUNT(DISTINCT event_key) AS screen_types,
                MAX(CASE WHEN position=1 THEN event_key END) AS first_screen,
                MAX(CASE WHEN next_key IS NULL THEN event_key END) AS last_screen,
                SUM(event_key='tariff') AS card_views,SUM(event_key='preview') AS previews,
                SUM(event_key='checkout') AS checkout_views,
                SUM(event_key='invoice' OR (event_key='checkout' AND provider='stars')) AS invoice_views,
                ROUND((julianday(MAX(occurred_at))-julianday(MIN(occurred_at)))*86400,3) AS observed_span_seconds
                FROM sessions GROUP BY user_id,session_id ORDER BY user_id,first_view""",{'customer':customer})
            write_csv('purchases.csv',"""SELECT p.id AS purchase,p.order_id AS order_ref,p.user_id AS customer,
                p.tariff_id AS product,p.started_at,p.expires_at,p.revoked_by_admin,o.provider,o.status
                FROM purchases p JOIN orders o ON o.id=p.order_id""",{'order_ref':order,'customer':customer})
            write_csv('delivery.csv',"""SELECT g.purchase_id AS purchase,g.user_id AS customer,g.chat_id AS channel,
                g.state,g.joined_at,g.invite_expires_at,g.superseded_at,
                CASE WHEN g.last_error!='' THEN 1 ELSE 0 END AS has_delivery_error
                FROM grants g""",{'customer':customer,'channel':channel})
            write_csv('campaigns.csv',"""SELECT id AS touch,user_id AS customer,campaign,prepared_at,sent_at,clicked_at
                FROM campaign_touches""",{'customer':customer})
            write_csv('campaign_orders.csv',"""SELECT order_id AS order_ref,touch_id AS touch,clicked_at FROM campaign_orders""",
                      {'order_ref':order})
            write_csv('greetings.csv',"""SELECT id AS greeting,chat_id AS source,user_id AS customer,partner_id AS partner,
                requested_at,sent_at,engaged_at,bot_started_at,touched_at,is_paid_entry
                FROM greeting_events""",{'greeting':greeting,'source':channel,'customer':customer,'partner':customer})
            write_csv('experiments.csv',"""SELECT m.experiment_id,e.kind,m.user_id AS customer,m.variant,m.assigned_at,m.exposed_at,
                e.started_at,e.ended_at FROM sales_experiment_members m JOIN sales_experiments e ON e.id=m.experiment_id""",
                {'customer':customer})
            write_csv('screens_legacy_aggregate.csv',"""SELECT user_id AS customer,screen_key,tariff_id AS product,
                first_viewed_at,last_viewed_at,views_count FROM screen_views""",{'customer':customer})
            # Only non-secret numeric accounting settings, not arbitrary settings values.
            write_csv('accounting_rates.csv',"""SELECT key,CAST(value AS REAL) AS value FROM settings
                WHERE key IN ('partner_star_usd','partner_usd_rub','partner_sbp_fee_pct',
                'partner_crypto_fee_pct','partner_merchant001_fee_pct')""")
            report=_read_summary(con,'','all','all')
            report_files=[
                ('product_metrics.csv','products','tariff_id title views users cards previews checkouts invoices card_users preview_users checkout_users invoice_users paid_orders paid_users paid_stars paid_rub'),
                ('transitions_top20.csv','transitions','prev_key prev_tid event_key tariff_id n users'),
                ('session_endpoints.csv','endpoints','point event_key tariff_id n'),
                ('user_endpoints.csv','user_endpoints','point event_key tariff_id n'),
                ('payment_neighbors.csv','payment_neighbors','point event_key tariff_id n'),
                ('campaign_tags_top8.csv','tags','campaign_tag users new_in_period buyers')]
            for fname,key,fields in report_files:
                columns=fields.split()
                write_rows(fname,columns,([row[c] for c in columns] for row in report[key]))
            metadata['totals']=report['totals']
            metadata['session_stats']=report['session_stats']
            metadata['payment_total']=report['payment_total']
            metadata['payment_coverage']=report['payment_coverage']
            z.writestr('README.txt',"""Aurora · аналитическая выгрузка v2 · UTC.
Псевдонимы связывают строки внутри одной выгрузки, но меняются при следующей.
Это не гарантированно анонимные данные. Не передавайте посторонним, проверяйте
введённые администратором названия товаров на чувствительную информацию.
Секреты, Telegram ID, имена, сообщения, приватные ссылки и реквизиты не экспортируются отдельными полями.
orders.csv: is_revenue=1 означает оплаченный неотозванный по возврату платёж.
Ручные выдачи provider=admin, НЕ выручка. Stars и рубли не складывать без курса.
events.csv: view — показ, action — намерение, order/lifecycle — зафиксированная дата.
historical=1 — дата с секундной точностью, в т.ч. производные записи заказов.
interaction связывает запрос и показ; пусто в старых записях/событиях вне запроса.
session_views.csv: положение в сеансе наблюдаемых экранов, разрыв >30 минут.
seconds_to_next / observed_span_seconds не равны времени чтения или открытого приложения.
product_metrics.csv: ступени уникальных пользователей независимы, paid_users — купившие
тот же товар в течение 24 ч после наблюдаемой карточки; оплаты в ту же секунду исключены.
payment_neighbors.csv: ближайший экран в ±30 минут вокруг оплаты; отсутствие записи не доказывает уход.
campaign_tags_top8.csv: первая метка за период, покупка после запуска в течение 7 дней.
Периодные когорты в отчёте бота определяются текущим состоянием пользователя.
Telegram не сообщает открытие внешних URL, нативного окна Stars и закрытие приложения.
Старые агрегаты не преобразуются в вымышленные индивидуальные события.
Схема, количество строк и покрытия событий: schema.json.
""")
            z.writestr('schema.json',json.dumps(metadata,ensure_ascii=False,indent=2))
        return archive
    finally:
        raw.unlink(missing_ok=True)
