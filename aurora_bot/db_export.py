"""Consistent SQLite snapshots; private encrypted backups and allowlisted analysis CSVs."""
from __future__ import annotations

from contextlib import closing
import csv
import gzip
import hashlib
import hmac
import io
import json
import secrets
import shutil
import sqlite3
import zipfile
from pathlib import Path

from cryptography.fernet import Fernet
from .journey import TIMELINE_SQL

CHUNK_BYTES = 24 * 1024 * 1024


def snapshot(source: str, destination: Path):
    # No shell or copying the live WAL; SQLite's online backup produces a consistent database.
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True, timeout=15)) as src:
        with closing(sqlite3.connect(destination)) as dst:
            src.backup(dst, pages=256, sleep=0.05)
            if dst.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('SQLite snapshot integrity check failed')
    return destination


def encrypted_backup(source: str, directory: Path, key: str, name: str):
    vault = Fernet(key.encode('ascii'))
    raw = snapshot(source, directory / 'snapshot.sqlite3')
    compressed = directory / 'snapshot.sqlite3.gz'
    with raw.open('rb') as src, gzip.open(compressed, 'wb', compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    raw.unlink()
    parts = []
    with compressed.open('rb') as stream:
        for i, chunk in enumerate(iter(lambda: stream.read(CHUNK_BYTES), b''), 1):
            path = directory / f'{name}.sqlite3.gz.part{i:04d}.fernet'
            path.write_bytes(vault.encrypt(chunk))
            parts.append(path)
    compressed.unlink()
    return parts


def _safe_csv(value):
    if isinstance(value, str) and value.startswith(('=', '+', '-', '@', '\t', '\r')):
        return "'" + value
    return value


def analysis_export(source: str, directory: Path, name: str):
    """Deliberate field allowlist, not a sanitized copy of every DB table."""
    raw = snapshot(source, directory / 'snapshot.sqlite3')
    archive = directory / f'{name}_analysis.zip'
    salt = secrets.token_bytes(32)

    def pseudonym(kind, value):
        if value is None or value == '':
            return ''
        return hmac.new(salt,f'{kind}:{value}'.encode(),hashlib.sha256).hexdigest()[:24]

    with closing(sqlite3.connect(raw)) as con, zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as z:
        def write_csv(filename, sql, transforms=None):
            cur=con.execute(sql)
            cols=[x[0] for x in cur.description]
            transforms=transforms or {}
            with z.open(filename,'w') as f, io.TextIOWrapper(f, encoding='utf-8', newline='') as out:
                writer=csv.writer(out)
                writer.writerow(cols)
                for row in cur:
                    writer.writerow([_safe_csv(transforms[c](x) if c in transforms else x) for c,x in zip(cols,row)])
        customer=lambda v:pseudonym('user',v)
        order=lambda v:pseudonym('order',v)
        receiver=lambda v:'main' if not v else pseudonym('receiver',v)
        write_csv('users.csv', """SELECT user_id AS customer, created_at,first_start_at,last_seen,source_kind,
            is_premium,bot_blocked_at,bot_unblocked_at FROM users""",{'customer':customer})
        write_csv('products.csv',"""SELECT id AS product,title,rub,stars,duration_days,active FROM tariffs""")
        write_csv('orders.csv',"""SELECT id AS order_ref,user_id AS customer,tariff_id AS product,provider,
            payment_bot_id AS receiver,amount_rub,amount_stars,status,created_at,invoice_shown_at,
            checkout_shown_at,paid_at,expires_at,refund_requested_at,order_kind,net_rub,partner_rub,partner_stars,
            storefront_layout FROM orders WHERE provider!='admin'""",
            {'order_ref':order,'customer':customer,'receiver':receiver})
        write_csv('events.csv',f"""SELECT user_id AS customer,kind,event_key,tariff_id AS product,
            order_id AS order_ref,provider,page,layout,amount_rub,amount_stars,source_kind,premium,
            campaign_tag,occurred_at,historical,sequence FROM ({TIMELINE_SQL})
            ORDER BY user_id,julianday(occurred_at),sequence,event_key""",
            {'customer':customer,'order_ref':order})
        write_csv('campaigns.csv', """SELECT id AS touch,user_id AS customer,campaign,prepared_at,sent_at,clicked_at
            FROM campaign_touches""", {'customer':customer})
        write_csv('campaign_orders.csv', """SELECT order_id AS order_ref,touch_id AS touch,clicked_at
            FROM campaign_orders""", {'order_ref':order})
        write_csv('greetings.csv', """SELECT id AS greeting,chat_id AS source,user_id AS customer,partner_id AS partner,
            requested_at,sent_at,engaged_at,bot_started_at,touched_at,is_paid_entry
            FROM greeting_events""", {'greeting':lambda v:pseudonym('greeting',v),'source':lambda v:pseudonym('channel',v),
                                       'customer':customer,'partner':customer})
        write_csv('experiments.csv', """SELECT m.experiment_id,e.kind,m.user_id AS customer,m.variant,m.assigned_at,m.exposed_at,
            e.started_at,e.ended_at FROM sales_experiment_members m JOIN sales_experiments e ON e.id=m.experiment_id""",
            {'customer':customer})
        write_csv('screens_legacy_aggregate.csv',"""SELECT user_id AS customer,screen_key,tariff_id AS product,
            first_viewed_at,last_viewed_at,views_count FROM screen_views""",{'customer':customer})
        z.writestr('README.txt',"""Aurora: выгрузка для аналитики. UTC. Идентификаторы пользователей и заказов
псевдонимизированы случайным ключом на одну выгрузку: связываются между CSV,
но не между выгрузками. Не является полностью анонимной — храните приватно.
Секреты, Telegram ID, имена, сообщения, ссылки, токены и платёжные реквизиты не выгружаются.
events.csv: view = показ экрана, action = нажатие (не обязательно выполненное),
order = сохранённая дата события заказа, lifecycle = наблюдаемое событие.
Старые просмотры имеют ограниченную точность. Порядок событий в одну секунду
с неполной историей не гарантирован. Telegram не сообщает закрытие приложения,
открытие URL-кнопок и нативного окна Stars. Отсутствие активности не доказывает уход.
Цены на экранах записываются только с момента новой версии; исторические значения пусты.
При анализе не смешивайте покупателей и ручные выдачи. Даты в UTC.
""")
        z.writestr('schema.json',json.dumps({'version':1,'time_zone':'UTC','files':
            ['users.csv','products.csv','orders.csv','events.csv','screens_legacy_aggregate.csv','campaigns.csv','campaign_orders.csv','greetings.csv','experiments.csv']},ensure_ascii=False))
    raw.unlink()
    return archive
