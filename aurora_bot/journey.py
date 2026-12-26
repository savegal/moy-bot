"""First-party navigation analytics. No message bodies, URLs, tokens or external tracking."""
from __future__ import annotations

import asyncio
import re
import logging
from contextvars import ContextVar
from datetime import datetime, timezone

from .analytics import is_blocked_sql
from .db import Database, commercial_order_sql, non_test_user_sql

log = logging.getLogger(__name__)
tracking_enabled = ContextVar("journey_tracking_enabled", default=True)
interaction_ref = ContextVar("journey_interaction_ref", default="")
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
    'agreement': 'Условия', 'privacy': 'Политика данных', 'support': 'Контакт поддержки',
    'promo_form': 'Ввод промокода', 'promo_applied': 'Скидка применена', 'promo_rejected': 'Промокод отклонён',
    'payment_support': 'Обращение об оплате', 'support_submitted': 'Обращение сохранено',
    'invoice_issued': 'Счёт создан', 'invoice_error': 'Ошибка создания счёта',
    'invoice_rejected': 'Счёт отклонён', 'refund_requested': 'Запрошен возврат',
    'delivery_sent': 'Уведомление о доступе отправлено', 'access_granted': 'Доступ оформлен',
    'channel_joined': 'Вступление в канал', 'access_revoked': 'Доступ отозван',
    'manual_grant': 'Бесплатная выдача', 'checkout_unavailable': 'Stars недоступны',
    'delivery_error': 'Ошибка доставки', 'reconcile_error': 'Ошибка сверки',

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
    if value in ('doc:agreement','doc:privacy'):
        return (p[1],0,'',0,'')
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
    elif key == 'micro' and len(p)==3 and p[1] in ('buy','crypto'):
        provider = 'stars' if p[1]=='buy' else 'cryptopay'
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
    if order_id:
        # A forged callback must not associate another customer's order or prices.
        order = con.execute('SELECT tariff_id,provider,amount_rub,amount_stars FROM orders WHERE id=? AND user_id=?',
                            (order_id,uid)).fetchone()
        if not order:
            order_id = ''
        else:
            tariff_id = tariff_id or order['tariff_id'] or 0
            if kind != 'view':
                provider = provider or order['provider']
    con.execute("""INSERT OR IGNORE INTO journey_events(
        user_id,kind,event_key,tariff_id,order_id,provider,page,layout,amount_rub,amount_stars,
        source_kind,premium,campaign_tag,occurred_at,dedup_key,view_id,interaction_id)
        SELECT ?,?,?,?,?,?,?,?,?,?,COALESCE(u.source_kind,''),u.is_premium,?,?,?,?,?
        FROM (SELECT 1) LEFT JOIN users u ON u.user_id=?""",
        (uid, kind, key, tariff_id, order_id, provider, page, layout, rub, stars,
         tag, occurred_at or stamp(), dedup, view_id, interaction_ref.get(), uid))


async def record_action(db: Database, uid: int, key: str, *, kind: str = 'action', **kwargs):
    if not tracking_enabled.get() or not hasattr(db, 'atomic'):
        return
    ref=interaction_ref.get()
    if ref and not kwargs.get('dedup'):
        kwargs['dedup']=f"{kind}:{ref}:{key}:{kwargs.get('tariff_id',0)}"
    try:
        await db.atomic(lambda con: insert_event(con, uid, kind, key, **kwargs))
    except Exception as exc:
        # Telemetry must not block a payment or a customer screen.
        log.warning('Journey recording failed: %s', type(exc).__name__)


# Order timestamps are reconstructed from durable records and have second precision.
# Do not pretend a scheduled expiry is a confirmed exit or an issued invoice is a click.
_ORDER_EVENTS = (
    ('order','created_at'), ('invoice_issued','invoice_sent_at'), ('invoice_shown','invoice_shown_at'),
    ('invoice_error','invoice_failure_at'), ('invoice_rejected','invoice_rejected_at'),
    ('reconcile_error','reconcile_failure_at'), ('paid','paid_at'),
    ('refund_requested','refund_requested_at'), ('delivery_sent','notice_sent_at'),
)
TIMELINE_SQL = """
SELECT id AS sequence,user_id,kind,event_key,tariff_id,order_id,provider,
       page,layout,amount_rub,amount_stars,source_kind,premium,campaign_tag,occurred_at,
       CASE WHEN view_id IS NOT NULL AND length(occurred_at)<=25 THEN 1 ELSE 0 END AS historical,
       interaction_id
FROM journey_events
""" + ''.join(f"""
UNION ALL
SELECT 0,user_id,'order','{event}',COALESCE(tariff_id,0),id,provider,0,COALESCE(storefront_layout,''),
       amount_rub,amount_stars,'',NULL,'',{column},1,''
FROM orders WHERE provider!='admin' AND {column} IS NOT NULL AND {column}!=''
""" for event,column in _ORDER_EVENTS) + """
UNION ALL
SELECT p.id,p.user_id,'lifecycle',CASE WHEN o.provider='admin' THEN 'manual_grant' ELSE 'access_granted' END,
       p.tariff_id,p.order_id,o.provider,0,'',NULL,NULL,'',NULL,'',p.started_at,1,''
FROM purchases p JOIN orders o ON o.id=p.order_id
UNION ALL
SELECT g.id,p.user_id,'lifecycle','channel_joined',p.tariff_id,p.order_id,o.provider,
       0,'',NULL,NULL,'',NULL,'',g.joined_at,1,''
FROM grants g JOIN purchases p ON p.id=g.purchase_id JOIN orders o ON o.id=p.order_id
WHERE g.joined_at IS NOT NULL
UNION ALL
SELECT a.id,p.user_id,'lifecycle','access_revoked',p.tariff_id,p.order_id,o.provider,
       0,'',NULL,NULL,'',NULL,'',a.created_at,1,''
FROM audit a JOIN purchases p ON p.id=CAST(a.subject AS INTEGER) JOIN orders o ON o.id=p.order_id
WHERE a.action='revoke' AND a.subject=CAST(p.id AS TEXT)
"""


async def user_timeline(db, uid: int, page: int, size: int = 12):
    return await db.read(f"""SELECT e.*,t.title FROM ({TIMELINE_SQL}) e
        LEFT JOIN tariffs t ON t.id=e.tariff_id WHERE e.user_id=?
        ORDER BY e.occurred_at DESC,e.sequence DESC,e.event_key,e.order_id
        LIMIT ? OFFSET ?""", (uid, size + 1, page * size), many=True)


def _filter(source: str) -> str:
    return {"all": "", "owner": "AND COALESCE(u.source_kind,'')!='partner'",
            "partner": "AND u.source_kind='partner'"}[source]


def _cohort(segment: str, alias='j') -> str:
    paid = (f"EXISTS(SELECT 1 FROM orders sale WHERE sale.user_id={alias}.user_id "
            f"AND {commercial_order_sql('sale')} AND sale.status='paid' AND sale.refund_requested_at IS NULL)")
    if segment == 'buyers':
        return 'AND ' + paid
    if segment == 'nonbuyers':
        return 'AND NOT ' + paid
    if segment == 'blocked':
        return f"AND {is_blocked_sql('u')}"
    return ''


# Views define observable screen sessions, not time spent with the app in the foreground.
# A gap >30 minutes starts a new session; first/last within a report may be truncated.
SESSION_CTES = """
ordered AS (
 SELECT v.*,LAG(occurred_at) OVER w AS prev_at,LAG(event_key) OVER w AS prev_key,
 LAG(tariff_id) OVER w AS prev_tid FROM v
 WINDOW w AS (PARTITION BY user_id ORDER BY occurred_at,id)
), breaks AS (
 SELECT *,CASE WHEN prev_at IS NULL OR (julianday(occurred_at)-julianday(prev_at))*86400>1800.001
        THEN 1 ELSE 0 END AS new_session FROM ordered
), numbered AS (
 SELECT *,SUM(new_session) OVER(PARTITION BY user_id ORDER BY occurred_at,id ROWS UNBOUNDED PRECEDING) AS session_no
 FROM breaks
), sessions AS (
 SELECT *,FIRST_VALUE(id) OVER w AS session_id,ROW_NUMBER() OVER w AS position,
        LEAD(event_key) OVER w AS next_key,LEAD(tariff_id) OVER w AS next_tid,
        LEAD(occurred_at) OVER w AS next_at
 FROM numbered WINDOW w AS (PARTITION BY user_id,session_no ORDER BY occurred_at,id)
)
"""
PAY_WINDOW = 30
PRODUCT_WINDOW = 24


def _read_summary(con, cutoff, source, segment):
    def rows(sql, many=True):
        cur=con.execute(sql,{'cutoff':cutoff})
        return [dict(r) for r in cur] if many else dict(cur.fetchone())
    where=f"j.kind='view' AND j.occurred_at>=:cutoff AND {non_test_user_sql('u')} {_filter(source)} {_cohort(segment)}"
    base=f"""SELECT j.*,COALESCE(t.title,'') AS title FROM journey_events j
        LEFT JOIN users u ON u.user_id=j.user_id LEFT JOIN tariffs t ON t.id=j.tariff_id WHERE {where}"""
    totals=rows(f"""WITH v AS ({base}) SELECT COUNT(*) AS views,COUNT(DISTINCT user_id) AS users,
        COALESCE(SUM(event_key='tariff'),0) AS cards,COALESCE(SUM(event_key='preview'),0) AS previews,
        COALESCE(SUM(event_key='checkout'),0) AS checkouts,
        COALESCE(SUM(event_key='invoice' OR (event_key='checkout' AND provider='stars')),0) AS invoice_views
        FROM v""",False)
    # Card-attributed purchases must follow the same product card within 24h.
    # Second-resolution payment time makes the same second ambiguous; exclude that pair.
    products=rows(f"""WITH v AS ({base}), p AS (
        SELECT tariff_id,MAX(title) AS title,COUNT(*) AS views,COUNT(DISTINCT user_id) AS users,
          SUM(event_key='tariff') AS cards,SUM(event_key='preview') AS previews,
          SUM(event_key='checkout') AS checkouts,SUM(event_key='invoice' OR (event_key='checkout' AND provider='stars')) AS invoices,
          COUNT(DISTINCT CASE WHEN event_key='tariff' THEN user_id END) AS card_users,
          COUNT(DISTINCT CASE WHEN event_key='preview' THEN user_id END) AS preview_users,
          COUNT(DISTINCT CASE WHEN event_key='checkout' THEN user_id END) AS checkout_users,
          COUNT(DISTINCT CASE WHEN event_key='invoice' OR (event_key='checkout' AND provider='stars') THEN user_id END) AS invoice_users
        FROM v WHERE tariff_id>0 AND event_key IN ('tariff','preview','checkout','invoice')
        GROUP BY tariff_id
    ), paid AS (
        SELECT o.tariff_id,COUNT(*) AS paid_orders,COUNT(DISTINCT o.user_id) AS paid_users,
          SUM(CASE WHEN o.provider='stars' THEN o.amount_stars ELSE 0 END) AS paid_stars,
          SUM(CASE WHEN o.provider!='stars' THEN o.amount_rub ELSE 0 END) AS paid_rub
        FROM orders o LEFT JOIN users u ON u.user_id=o.user_id
        WHERE {commercial_order_sql('o')} AND {non_test_user_sql('u')} AND o.status='paid' AND o.refund_requested_at IS NULL
          AND o.paid_at>=:cutoff {_filter(source)} {_cohort(segment,'o')}
          AND EXISTS(SELECT 1 FROM journey_events j WHERE j.user_id=o.user_id
            AND j.tariff_id=o.tariff_id AND j.kind='view' AND j.event_key='tariff'
            AND j.occurred_at>=:cutoff AND j.occurred_at>=strftime('%Y-%m-%dT%H:%M:%S',o.paid_at,'-24 hours')||'+00:00'
            AND substr(j.occurred_at,1,19)<substr(o.paid_at,1,19))
        GROUP BY o.tariff_id
    ) SELECT p.*,COALESCE(paid.paid_orders,0) AS paid_orders,COALESCE(paid.paid_users,0) AS paid_users,
        COALESCE(paid.paid_stars,0) AS paid_stars,COALESCE(paid.paid_rub,0) AS paid_rub
        FROM p LEFT JOIN paid USING(tariff_id) ORDER BY p.cards DESC,p.views DESC,p.tariff_id""")
    transitions=rows(f"""WITH v AS ({base}),{SESSION_CTES}
        SELECT prev_key,prev_tid,event_key,tariff_id,COUNT(*) AS n,COUNT(DISTINCT user_id) AS users
        FROM sessions WHERE new_session=0 GROUP BY prev_key,prev_tid,event_key,tariff_id
        ORDER BY n DESC,prev_key,event_key,prev_tid,tariff_id LIMIT 20""")
    endpoints=rows(f"""WITH v AS ({base}),{SESSION_CTES}
        SELECT 'first' AS point,event_key,tariff_id,COUNT(*) AS n FROM sessions WHERE position=1
        GROUP BY event_key,tariff_id UNION ALL SELECT 'last',event_key,tariff_id,COUNT(*) FROM sessions WHERE next_key IS NULL
        GROUP BY event_key,tariff_id ORDER BY point,n DESC,event_key,tariff_id""")
    user_endpoints=rows(f"""WITH v AS ({base}), ranked AS (
        SELECT *,ROW_NUMBER() OVER(PARTITION BY user_id ORDER BY occurred_at,id) AS first_n,
            ROW_NUMBER() OVER(PARTITION BY user_id ORDER BY occurred_at DESC,id DESC) AS last_n FROM v
        ) SELECT 'first' AS point,event_key,tariff_id,COUNT(*) AS n FROM ranked WHERE first_n=1
        GROUP BY event_key,tariff_id UNION ALL SELECT 'last',event_key,tariff_id,COUNT(*) FROM ranked WHERE last_n=1
        GROUP BY event_key,tariff_id ORDER BY point,n DESC,event_key,tariff_id""")
    session_stats=rows(f"""WITH v AS ({base}),{SESSION_CTES}, grouped AS (
        SELECT user_id,session_id,COUNT(*) AS n,(julianday(MAX(occurred_at))-julianday(MIN(occurred_at)))*86400 AS span
        FROM sessions GROUP BY user_id,session_id
    ), participants AS (SELECT user_id,COUNT(*) AS n FROM grouped GROUP BY user_id)
    SELECT COUNT(*) AS sessions,COALESCE(SUM(n=1),0) AS single_screen,
        COALESCE(ROUND(AVG(n),2),0) AS avg_screens,COALESCE(ROUND(AVG(span)),0) AS avg_span,
        (SELECT COUNT(*) FROM participants WHERE n>1) AS returning_users FROM grouped""",False)
    paid_base=f"""SELECT o.id,o.user_id,o.paid_at FROM orders o LEFT JOIN users u ON u.user_id=o.user_id
        WHERE {commercial_order_sql('o')} AND {non_test_user_sql('u')} AND o.status='paid' AND o.refund_requested_at IS NULL
        AND o.paid_at>=:cutoff {_filter(source)} {_cohort(segment,'o')}"""
    # Nearest observations within 30 min; use the user/time index, no cross-user join explosion.
    payment_neighbors=rows(f"""WITH paid AS ({paid_base}),neighbors AS (
        SELECT p.id,
          (SELECT j.id FROM journey_events j WHERE j.user_id=p.user_id AND j.kind='view'
           AND j.occurred_at>=:cutoff AND j.occurred_at>=strftime('%Y-%m-%dT%H:%M:%S',p.paid_at,'-30 minutes')||'+00:00'
           AND substr(j.occurred_at,1,19)<substr(p.paid_at,1,19) AND j.occurred_at<p.paid_at
           ORDER BY j.occurred_at DESC,j.id DESC LIMIT 1) AS before_id,
          (SELECT j.id FROM journey_events j WHERE j.user_id=p.user_id AND j.kind='view'
           AND j.occurred_at>=strftime('%Y-%m-%dT%H:%M:%S',p.paid_at,'+1 second')||'+00:00'
           AND j.occurred_at<=strftime('%Y-%m-%dT%H:%M:%S',p.paid_at,'+30 minutes')||'+00:00'
           ORDER BY j.occurred_at,j.id LIMIT 1) AS after_id
        FROM paid p
    )
    SELECT 'before' AS point,j.event_key,j.tariff_id,COUNT(*) AS n FROM neighbors n
        JOIN journey_events j ON j.id=n.before_id GROUP BY j.event_key,j.tariff_id
    UNION ALL SELECT 'after',j.event_key,j.tariff_id,COUNT(*) FROM neighbors n
        JOIN journey_events j ON j.id=n.after_id GROUP BY j.event_key,j.tariff_id ORDER BY point,n DESC""")
    payment_total=rows(f"WITH paid AS ({paid_base}) SELECT COUNT(*) AS n FROM paid",False)['n']
    coverage={point:sum(x['n'] for x in payment_neighbors if x['point']==point) for point in ('before','after')}
    tags=rows(f"""WITH starts AS (
        SELECT j.user_id,j.campaign_tag,j.occurred_at,u.first_start_at,
          ROW_NUMBER() OVER(PARTITION BY j.user_id ORDER BY j.occurred_at,j.id) AS rn
        FROM journey_events j LEFT JOIN users u ON u.user_id=j.user_id
        WHERE j.event_key='start' AND j.campaign_tag!='' AND j.occurred_at>=:cutoff AND {non_test_user_sql('u')} {_filter(source)} {_cohort(segment)}
    ) SELECT campaign_tag,COUNT(*) AS users,COALESCE(SUM(first_start_at>=:cutoff),0) AS new_in_period,
        SUM(EXISTS(SELECT 1 FROM orders o WHERE o.user_id=s.user_id AND {commercial_order_sql('o')}
          AND o.status='paid' AND o.refund_requested_at IS NULL
          AND substr(o.paid_at,1,19)>substr(s.occurred_at,1,19)
          AND julianday(o.paid_at)<=julianday(s.occurred_at)+7)) AS buyers
        FROM starts s WHERE rn=1 GROUP BY campaign_tag ORDER BY users DESC,campaign_tag LIMIT 8""")
    return dict(totals=totals,products=products,transitions=transitions,endpoints=endpoints,
                session_stats=session_stats,user_endpoints=user_endpoints,payment_neighbors=payment_neighbors,payment_total=payment_total,
                payment_coverage=coverage,tags=tags)


async def journey_summary(db, cutoff: str, source: str, segment: str):
    # All metrics see the same snapshot. WAL readers do not take a write lock.
    def work():
        with db.connect() as con:
            con.execute('BEGIN')
            return _read_summary(con,cutoff,source,segment)
    return await asyncio.to_thread(work)


async def product_viewers(db, tid: int, cutoff: str, page: int, size: int = 10, *, source='all', segment='all'):
    return await db.read(f"""SELECT j.user_id,COUNT(*) AS views,MIN(j.occurred_at) AS first,MAX(j.occurred_at) AS latest,
        SUM(j.event_key='tariff') AS cards,SUM(j.event_key='preview') AS previews,
        SUM(j.event_key='checkout') AS checkouts,SUM(j.event_key='invoice' OR (j.event_key='checkout' AND j.provider='stars')) AS invoices,
        EXISTS(SELECT 1 FROM orders o WHERE o.user_id=j.user_id AND o.tariff_id=j.tariff_id
            AND o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL) AS bought
        FROM journey_events j LEFT JOIN users u ON u.user_id=j.user_id
        WHERE j.kind='view' AND j.tariff_id=? AND j.occurred_at>=? AND {non_test_user_sql('u')}
        AND j.event_key IN ('tariff','preview','checkout','invoice') {_filter(source)} {_cohort(segment)}
        GROUP BY j.user_id ORDER BY latest DESC,j.user_id LIMIT ? OFFSET ?""",
        (tid,cutoff,size+1,page*size), many=True)


async def product_journey_details(db,tid:int,cutoff:str,source='all',segment='all'):
    """Chronological in-session stages for one product, independent of aggregate views."""
    return await db.read(f"""WITH v AS (
        SELECT j.* FROM journey_events j LEFT JOIN users u ON u.user_id=j.user_id
        WHERE j.kind='view' AND j.occurred_at>=:cutoff AND {non_test_user_sql('u')} {_filter(source)} {_cohort(segment)}
            AND EXISTS(SELECT 1 FROM journey_events t WHERE t.user_id=j.user_id AND t.tariff_id=:tid
                AND t.kind='view' AND t.event_key='tariff' AND t.occurred_at>=:cutoff)
    ), {SESSION_CTES}, first_cards AS (
        SELECT user_id,session_id,MIN(position) AS card_pos,COUNT(*) AS card_views
        FROM sessions WHERE event_key='tariff' AND tariff_id=:tid GROUP BY user_id,session_id
    ), stages AS (
        SELECT c.user_id,c.session_id,c.card_views,
          MIN(CASE WHEN s.event_key='preview' AND s.tariff_id=:tid AND s.position>c.card_pos THEN s.position END) AS preview_pos,
          MIN(CASE WHEN s.event_key='checkout' AND s.tariff_id=:tid AND s.position>c.card_pos THEN s.position END) AS checkout_pos,
          MAX(CASE WHEN s.tariff_id=:tid AND (s.event_key='invoice' OR (s.event_key='checkout' AND s.provider='stars'))
                    AND s.position>c.card_pos THEN s.position END) AS invoice_pos,
          MAX(CASE WHEN s.event_key='tariff' AND s.tariff_id=:tid AND s.position>c.card_pos
                    AND (s.prev_key!='tariff' OR s.prev_tid!=:tid) THEN 1 ELSE 0 END) AS returned
        FROM first_cards c JOIN sessions s USING(user_id,session_id)
        GROUP BY c.user_id,c.session_id
    ) SELECT COUNT(*) AS card_sessions,COUNT(DISTINCT user_id) AS card_users,
        COUNT(DISTINCT CASE WHEN preview_pos IS NOT NULL THEN user_id END) AS after_preview,
        COUNT(DISTINCT CASE WHEN checkout_pos IS NOT NULL THEN user_id END) AS after_checkout,
        COUNT(DISTINCT CASE WHEN invoice_pos IS NOT NULL THEN user_id END) AS after_invoice,
        COUNT(DISTINCT CASE WHEN checkout_pos IS NOT NULL AND invoice_pos>=checkout_pos THEN user_id END) AS checkout_then_invoice,
        COUNT(DISTINCT CASE WHEN card_views>1 THEN user_id END) AS repeat_card,
        COUNT(DISTINCT CASE WHEN returned=1 THEN user_id END) AS returned_card
        FROM stages""",{'tid':tid,'cutoff':cutoff})
