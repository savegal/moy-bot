"""First-party navigation analytics. No message bodies, URLs, tokens or external tracking."""
from __future__ import annotations

import re
import logging
from contextvars import ContextVar
from datetime import datetime, timezone

from .db import Database

log = logging.getLogger(__name__)
tracking_enabled = ContextVar("journey_tracking_enabled", default=True)
SCREEN_LABELS = {
    'home': 'Главная', 'catalog': 'Каталог', 'tariff': 'Карточка', 'preview': 'Что внутри',
    'checkout': 'Способы оплаты', 'invoice': 'Счёт', 'profile': 'Профиль',
    'my_orders': 'Покупки', 'accesses': 'Мои доступы', 'access_card': 'Карточка доступа',
    'help': 'Помощь', 'reviews': 'Отзывы', 'info': 'О клубе', 'stats': 'Статистика',
    'start': 'Запуск', 'block': 'Блокировка', 'unblock': 'Разблокировка',
    'order': 'Заказ создан', 'paid': 'Оплата подтверждена', 'precheckout': 'Подтверждение Stars',
    'invoice_shown': 'Счёт показан', 'precheckout_rejected': 'Stars отклонён', 'check': 'Проверка оплаты',
    'pay_options': 'Нажал оплату', 'up_pay_options': 'Нажал апгрейд',
    'ext_pay': 'Выбрал способ оплаты', 'up_ext_pay': 'Выбрал способ апгрейда',
    'promo': 'Промокод', 'claim_promo': 'Применил скидку', 'claim_tariff': 'Скидка на товар',
    'claim_pay': 'Скидка при оплате', 'micro': 'Микрооффер', 'refresh': 'Обновил ссылку',
    'review_view': 'Листал отзывы', 'review_gallery': 'Листал отзывы',
    'contact:reviews': 'Открыл отзывы', 'contact:support': 'Открыл поддержку',
    'help_menu': 'Помощь', 'refresh_stats': 'Обновил статистику',
    'notifications': 'Настройки уведомлений', 'partnership': 'Партнёрство',
}


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def campaign_tag(value: str) -> str:
    # Only deliberately assigned acquisition labels; never arbitrary start payloads.
    return value if re.fullmatch(r'(?:vip|src)_[a-z0-9_-]{1,24}', value) else ''


def callback_fields(value: str) -> tuple[str, int, str, int, str] | None:
    """Allowlisted intent, product, provider, page and internal order ID."""
    p = (value or '').split(':')
    key = p[0]
    if value in ('contact:reviews', 'contact:reviews:catalog', 'contact:support'):
        return (':'.join(p[:2]), 0, '', 0, '')
    if key not in SCREEN_LABELS or key in ('start', 'block', 'unblock', 'order', 'paid', 'invoice_shown', 'precheckout'):
        return None
    tid, provider, page, order_id = 0, '', 0, ''
    if key in ('tariff', 'preview', 'pay_options', 'up_pay_options', 'claim_tariff', 'claim_pay'):
        if len(p) < 2 or not p[1].isdigit() or len(p[1]) > 16:
            return None
        tid = int(p[1])
    elif key in ('ext_pay', 'up_ext_pay'):
        if len(p) != 3 or p[1] not in ('stars', 'cryptopay', '2328', 'cactuspay', 'merchant001') or not re.fullmatch(r'[0-9]{1,16}', p[2]):
            return None
        provider, tid = p[1], int(p[2])
    elif key in ('catalog', 'accesses', 'my_orders', 'review_view', 'review_gallery'):
        if len(p) > 1 and re.fullmatch(r'[0-9]{1,8}', p[1]):
            page = int(p[1])
    elif key == 'check' and len(p) == 2 and re.fullmatch(r'[a-f0-9]{32}', p[1]):
        order_id = p[1]
    # Never retain raw callback, promo code, invitation or access-link IDs.
    return key, tid, provider, page, order_id


def insert_event(con, uid: int, kind: str, key: str, *, tariff_id: int = 0,
                 order_id: str = '', provider: str = '', page: int = 0, layout: str = '',
                 rub: int | None = None, stars: int | None = None, tag: str = '',
                 dedup: str | None = None, view_id: int | None = None,
                 occurred_at: str | None = None):
    if not 0 < uid < 2**52:
        return
    con.execute("""INSERT OR IGNORE INTO journey_events(
        user_id,kind,event_key,tariff_id,order_id,provider,page,layout,amount_rub,amount_stars,
        source_kind,premium,campaign_tag,occurred_at,dedup_key,view_id)
        SELECT ?,?,?,?,?,?,?,?,?,?,COALESCE(u.source_kind,''),u.is_premium,?,?,?,?
        FROM (SELECT 1) LEFT JOIN users u ON u.user_id=?""",
        (uid, kind, key, tariff_id, order_id, provider, page, layout, rub, stars,
         tag, occurred_at or stamp(), dedup, view_id, uid))


async def record_action(db: Database, uid: int, key: str, *, kind: str = 'action', **kwargs):
    if not tracking_enabled.get() or not hasattr(db, 'atomic'):
        return
    try:
        await db.atomic(lambda con: insert_event(con, uid, kind, key, **kwargs))
    except Exception as exc:
        # Telemetry must not block a payment or a customer screen.
        log.warning('Journey recording failed: %s', type(exc).__name__)


# Reconstruct historical orders from actual saved timestamps, rather than inventing
# clicks on URL buttons or native payment dialogs. An order timestamp has second precision.
TIMELINE_SQL = """
SELECT id AS sequence, user_id, kind, event_key, tariff_id, order_id, provider,
       page, layout, amount_rub, amount_stars, source_kind, premium, campaign_tag,
       occurred_at, CASE WHEN view_id IS NOT NULL AND length(occurred_at)<=25 THEN 1 ELSE 0 END AS historical
FROM journey_events
UNION ALL
SELECT 0,user_id,'order','order',COALESCE(tariff_id,0),id,provider,0,COALESCE(storefront_layout,''),
       amount_rub,amount_stars,'',NULL,'',created_at,1
FROM orders WHERE provider!='admin'
UNION ALL
SELECT 0,user_id,'order','invoice_shown',COALESCE(tariff_id,0),id,provider,0,COALESCE(storefront_layout,''),
       amount_rub,amount_stars,'',NULL,'',invoice_shown_at,1
FROM orders WHERE provider!='admin' AND invoice_shown_at IS NOT NULL
UNION ALL
SELECT 0,user_id,'order','paid',COALESCE(tariff_id,0),id,provider,0,COALESCE(storefront_layout,''),
       amount_rub,amount_stars,'',NULL,'',paid_at,1
FROM orders WHERE provider!='admin' AND paid_at IS NOT NULL AND status IN ('paid','refunded')
"""


async def user_timeline(db, uid: int, page: int, size: int = 12):
    return await db.read(f"""SELECT e.*,t.title FROM ({TIMELINE_SQL}) e
        LEFT JOIN tariffs t ON t.id=e.tariff_id WHERE e.user_id=?
        ORDER BY julianday(e.occurred_at) DESC,e.sequence DESC,e.event_key
        LIMIT ? OFFSET ?""", (uid, size + 1, page * size), many=True)


def _filter(source: str) -> str:
    return {"all": "", "owner": "AND COALESCE(u.source_kind,'')!='partner'",
            "partner": "AND u.source_kind='partner'"}[source]


def _cohort(segment: str) -> str:
    paid = "EXISTS(SELECT 1 FROM orders o WHERE o.user_id=j.user_id AND o.provider!='admin' AND o.status='paid' AND o.refund_requested_at IS NULL)"
    if segment == 'buyers':
        return 'AND ' + paid
    if segment == 'nonbuyers':
        return 'AND NOT ' + paid
    if segment == 'blocked':
        return "AND COALESCE(u.bot_blocked_at,'')!=''"
    return ''


async def journey_summary(db, cutoff: str, source: str, segment: str):
    """Exact recorded views in the selected time window. Same-screen repeats count."""
    where = f"j.kind='view' AND j.occurred_at>=:cutoff {_filter(source)} {_cohort(segment)}"
    base = f"""SELECT j.*,COALESCE(t.title,'') AS title
        FROM journey_events j LEFT JOIN users u ON u.user_id=j.user_id
        LEFT JOIN tariffs t ON t.id=j.tariff_id WHERE {where}"""
    params = {'cutoff': cutoff}
    totals = await db.read(f"""WITH v AS ({base})
        SELECT COUNT(*) AS views,COUNT(DISTINCT user_id) AS users,
        SUM(CASE WHEN event_key='tariff' THEN 1 ELSE 0 END) AS cards,
        SUM(CASE WHEN event_key='preview' THEN 1 ELSE 0 END) AS previews FROM v""", params)
    products = await db.read(f"""WITH v AS ({base})
        SELECT tariff_id,MAX(title) AS title,COUNT(*) AS views,COUNT(DISTINCT user_id) AS users,
            SUM(event_key='tariff') AS cards,SUM(event_key='preview') AS previews,
            SUM(event_key='checkout') AS checkouts, SUM(event_key='invoice') AS invoices
        FROM v WHERE tariff_id>0 AND event_key IN ('tariff','preview','checkout','invoice')
        GROUP BY tariff_id ORDER BY views DESC,tariff_id""", params, many=True)
    transitions = await db.read(f"""WITH v AS ({base}), seq AS (
        SELECT *,LAG(event_key) OVER w AS prev_key,LAG(tariff_id) OVER w AS prev_tid,
               LAG(occurred_at) OVER w AS prev_at
        FROM v WINDOW w AS (PARTITION BY user_id ORDER BY julianday(occurred_at),id)
        )
        SELECT prev_key,prev_tid,event_key,tariff_id,COUNT(*) AS n,COUNT(DISTINCT user_id) AS users
        FROM seq WHERE prev_key IS NOT NULL AND (julianday(occurred_at)-julianday(prev_at))*1440<=30.00001
        GROUP BY prev_key,prev_tid,event_key,tariff_id ORDER BY n DESC,prev_key,event_key
        LIMIT 20""", params, many=True)
    endpoints = await db.read(f"""WITH v AS ({base}), seq AS (
        SELECT *,ROW_NUMBER() OVER(PARTITION BY user_id ORDER BY julianday(occurred_at),id) AS first_n,
        ROW_NUMBER() OVER(PARTITION BY user_id ORDER BY julianday(occurred_at) DESC,id DESC) AS last_n
        FROM v)
        SELECT 'first' AS point,event_key,tariff_id,COUNT(*) AS n FROM seq WHERE first_n=1
        GROUP BY event_key,tariff_id UNION ALL
        SELECT 'last',event_key,tariff_id,COUNT(*) FROM seq WHERE last_n=1
        GROUP BY event_key,tariff_id ORDER BY point,n DESC""", params, many=True)
    payment_neighbors = await db.read(f"""WITH v AS ({base}), paid AS (
        SELECT o.id,o.user_id,o.paid_at FROM orders o JOIN users u ON u.user_id=o.user_id
        WHERE o.provider!='admin' AND o.status='paid' AND o.refund_requested_at IS NULL
        AND o.paid_at>=:cutoff {_filter(source)}
        ), neighbors AS (
        SELECT p.id,
           (SELECT v.id FROM v WHERE v.user_id=p.user_id AND julianday(v.occurred_at)<julianday(p.paid_at)
            ORDER BY julianday(v.occurred_at) DESC,v.id DESC LIMIT 1) before_id,
           (SELECT v.id FROM v WHERE v.user_id=p.user_id AND CAST(strftime('%s',v.occurred_at) AS INTEGER)>CAST(strftime('%s',p.paid_at) AS INTEGER)
            ORDER BY julianday(v.occurred_at),v.id LIMIT 1) after_id
        FROM paid p
        )
        SELECT 'before' AS point,v.event_key,v.tariff_id,COUNT(*) AS n
        FROM neighbors n JOIN v ON v.id=n.before_id GROUP BY v.event_key,v.tariff_id
        UNION ALL SELECT 'after',v.event_key,v.tariff_id,COUNT(*)
        FROM neighbors n JOIN v ON v.id=n.after_id GROUP BY v.event_key,v.tariff_id
        ORDER BY point,n DESC""", params, many=True) if segment in ('all','buyers') else []
    tags = await db.read(f"""WITH starts AS (
        SELECT j.user_id,j.campaign_tag,j.occurred_at,
               ROW_NUMBER() OVER(PARTITION BY j.user_id ORDER BY j.occurred_at,j.id) AS rn
        FROM journey_events j LEFT JOIN users u ON u.user_id=j.user_id
        WHERE j.event_key='start' AND j.campaign_tag!='' AND j.occurred_at>=:cutoff
              {_filter(source)} {_cohort(segment)}
        )
        SELECT campaign_tag,COUNT(*) AS users,
          SUM(EXISTS(SELECT 1 FROM orders o WHERE o.user_id=s.user_id AND o.provider!='admin'
             AND o.status='paid' AND o.refund_requested_at IS NULL
             AND julianday(o.paid_at)>=julianday(s.occurred_at))) AS buyers
        FROM starts s WHERE rn=1 GROUP BY campaign_tag ORDER BY users DESC,campaign_tag LIMIT 8""",
        params,many=True)
    return dict(totals=totals,products=products,transitions=transitions,endpoints=endpoints,
                payment_neighbors=payment_neighbors,tags=tags)


async def product_viewers(db, tid: int, cutoff: str, page: int, size: int = 10, *, source='all', segment='all'):
    return await db.read(f"""SELECT j.user_id, COUNT(*) AS views,MAX(j.occurred_at) AS latest,
        SUM(j.event_key='tariff') AS cards,SUM(j.event_key='preview') AS previews,
        SUM(j.event_key='checkout') AS checkouts,SUM(j.event_key='invoice') AS invoices
        FROM journey_events j LEFT JOIN users u ON u.user_id=j.user_id
        WHERE j.kind='view' AND j.tariff_id=? AND j.occurred_at>=?
        AND j.event_key IN ('tariff','preview','checkout','invoice') {_filter(source)} {_cohort(segment)}
        GROUP BY j.user_id ORDER BY latest DESC,j.user_id LIMIT ? OFFSET ?""",
        (tid,cutoff,size+1,page*size), many=True)
