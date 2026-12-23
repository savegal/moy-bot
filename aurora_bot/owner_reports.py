"""Cohort, experiment and operational reports for the owner's analytics."""
from __future__ import annotations

from time import time

from .analytics import net_revenue_sql, request_cutoff, revenue_rates
from .db import Database, commercial_order_sql, in_seconds, non_test_user_exists_sql, now, owner_acquisition_sql
from .experiments import EXPERIMENT_DAYS

TRAFFIC_DAYS = 7
REQUEST_RATE_RUB = 3


def _traffic_cohort() -> str:
    return f"""requests AS (
        SELECT e.id,e.chat_id,e.user_id,e.invite_source,e.invite_label,e.requested_at,
               e.requested_at+:window AS deadline,
               CASE WHEN CAST(strftime('%s',e.bot_started_at) AS INTEGER) BETWEEN e.requested_at AND e.requested_at+:window
                    THEN e.bot_started_at END AS started_at
        FROM greeting_events e
        WHERE e.requested_at BETWEEN :cutoff AND :today AND {owner_acquisition_sql('e')}
          AND {non_test_user_exists_sql('e.user_id')}
          AND (:chat IS NULL OR e.chat_id=:chat)
          AND (:invite IS NULL OR COALESCE(e.invite_source,'unknown')=:invite)
    )"""


def _traffic_params(days: int | None, chat_id: int | None, invite_source: str | None) -> dict:
    return {'cutoff': request_cutoff(days), 'today': int(time()), 'window': TRAFFIC_DAYS * 86400,
            'chat': chat_id, 'invite': invite_source}


async def traffic_revenue(db: Database, days: int | None, *, chat_id: int | None = None,
                          invite_source: str | None = None, groups: bool = False,
                          limit: int = 1, offset: int = 0) -> list[dict]:
    params = {**_traffic_params(days, chat_id, invite_source), **await revenue_rates(db), 'limit': limit, 'offset': offset}
    if groups and chat_id is None:
        group = 'r.chat_id'
        title = 'COALESCE(w.title, CAST(r.chat_id AS TEXT))'
    elif groups:
        group = "COALESCE(r.invite_source,'unknown')"
        title = "COALESCE(MAX(NULLIF(r.invite_label,'')), 'Без метки' || COALESCE(' · ' || substr(r.invite_source,1,6), ''))"
    else:
        group, title = 'NULL', "''"
    grouping = f'GROUP BY {group}' if groups else ''
    return await db.read(f"""WITH {_traffic_cohort()}, paid AS (
        SELECT r.id, COUNT(*) AS orders,
               SUM({net_revenue_sql('o')}) AS net,
               SUM(CASE WHEN o.provider='stars' THEN o.amount_stars ELSE 0 END) AS stars
        FROM requests r JOIN orders o ON o.greeting_event_id=r.id AND o.user_id=r.user_id
        WHERE r.started_at IS NOT NULL AND o.created_at>=r.started_at
          AND o.status='paid' AND o.refund_requested_at IS NULL AND {commercial_order_sql('o')} AND o.partner_id IS NULL
          AND o.paid_at>=o.created_at AND CAST(strftime('%s',o.paid_at) AS INTEGER)<=r.deadline
        GROUP BY r.id
    )
    SELECT {group} AS source, {title} AS title, COUNT(r.id) AS requests,
           COUNT(DISTINCT r.user_id) AS applicants,
           COUNT(DISTINCT CASE WHEN r.deadline>:today THEN r.user_id END) AS open_window,
           COUNT(DISTINCT CASE WHEN p.orders>0 THEN r.user_id END) AS buyers, COALESCE(SUM(p.orders),0) AS orders,
           ROUND(COALESCE(SUM(p.net + p.stars*:star_usd*:usd_rub),0),2) AS bot_rub
    FROM requests r LEFT JOIN paid p ON p.id=r.id
    LEFT JOIN welcome_channels w ON w.chat_id=r.chat_id
    {grouping} ORDER BY requests DESC, source LIMIT :limit OFFSET :offset""", params, many=True)


async def owner_sales_funnel(db: Database, days: int | None) -> dict:
    return await db.read(f"""WITH {_traffic_cohort()}, cards AS (
        SELECT r.id, r.user_id, r.deadline, v.tariff_id, MIN(v.viewed_at) AS viewed_at
        FROM requests r JOIN storefront_events v ON v.greeting_event_id=r.id AND v.user_id=r.user_id
        WHERE v.screen_key='tariff' AND r.started_at IS NOT NULL
          AND v.viewed_at>=r.started_at AND CAST(strftime('%s',v.viewed_at) AS INTEGER)<=r.deadline
        GROUP BY r.id,v.tariff_id
    ), invoices AS (
        SELECT c.user_id,c.deadline,o.id,o.status,o.paid_at,o.refund_requested_at,o.notice_sent_at,
               COALESCE(o.invoice_shown_at,o.checkout_shown_at) AS shown_at
        FROM cards c JOIN orders o ON o.greeting_event_id=c.id AND o.user_id=c.user_id AND o.tariff_id=c.tariff_id
        WHERE o.created_at>=c.viewed_at AND {commercial_order_sql('o')} AND o.partner_id IS NULL
          AND COALESCE(o.invoice_shown_at,o.checkout_shown_at)>=o.created_at
          AND CAST(strftime('%s',COALESCE(o.invoice_shown_at,o.checkout_shown_at)) AS INTEGER)<=c.deadline
    ), payments AS (
        SELECT * FROM invoices WHERE status='paid' AND refund_requested_at IS NULL AND paid_at>=shown_at
          AND CAST(strftime('%s',paid_at) AS INTEGER)<=deadline
    )
    SELECT COUNT(*) AS requests, COUNT(DISTINCT user_id) AS applicants,
           COUNT(DISTINCT CASE WHEN started_at IS NOT NULL THEN user_id END) AS started,
           (SELECT COUNT(DISTINCT user_id) FROM cards) AS cards,
           (SELECT COUNT(DISTINCT user_id) FROM invoices) AS invoices,
           (SELECT COUNT(DISTINCT user_id) FROM payments) AS paid,
           (SELECT COUNT(DISTINCT user_id) FROM payments WHERE notice_sent_at>=paid_at
              AND CAST(strftime('%s',notice_sent_at) AS INTEGER)<=deadline) AS delivered
    FROM requests""", _traffic_params(days, None, None))


ISSUE_LABELS = {
    'invoice': 'Счёт не создался', 'reconcile': 'Нужна сверка', 'delivery': 'Доступ ждёт выдачи',
}

_ORDER_ISSUES = """invoice_attempts AS (
    SELECT o.id,o.title,o.provider,o.invoice_failure_kind AS reason,o.invoice_failure_at AS since
    FROM orders o
    WHERE o.provider!='admin' AND o.status IN ('pending','expired','failed') AND o.refund_requested_at IS NULL
      AND o.invoice_failure_at>=:recent AND o.payment_url='' AND o.external_id=''
      AND NOT EXISTS (
          SELECT 1 FROM orders newer WHERE newer.user_id=o.user_id AND newer.provider=o.provider
            AND newer.tariff_id IS o.tariff_id AND newer.id!=o.id AND newer.created_at>=o.created_at
            AND (newer.payment_url!='' OR newer.external_id!='' OR newer.paid_at IS NOT NULL)
      )
), issues AS (
    SELECT id,title,provider,reason,since,CASE WHEN reason='rejected' THEN 'invoice' ELSE 'reconcile' END AS kind
    FROM invoice_attempts
    UNION ALL
    SELECT id,title,provider,CASE WHEN refund_requested_at IS NOT NULL THEN 'refund' ELSE 'manual' END,
           COALESCE(refund_requested_at,created_at),'reconcile'
    FROM orders WHERE status IN ('pending','paid','expired','review')
      AND (refund_requested_at IS NOT NULL OR status='review')
    UNION ALL
    SELECT id,title,provider,'check',reconcile_failure_at,'reconcile' FROM orders
    WHERE status IN ('pending','expired') AND refund_requested_at IS NULL
      AND external_id!='' AND reconcile_failure_at>=:recent
    UNION ALL
    SELECT o.id,o.title,o.provider,CASE WHEN o.notice_retry_at IS NULL THEN 'access' ELSE 'retry' END,
           COALESCE(o.paid_at,o.created_at),'delivery'
    FROM orders o WHERE o.status='paid' AND o.refund_requested_at IS NULL AND o.notice_sent=0
      AND EXISTS (SELECT 1 FROM purchases p WHERE p.order_id=o.id AND p.revoked_by_admin=0
                  AND (p.expires_at IS NULL OR p.expires_at>:now))
)"""


async def order_issue_counts(db: Database) -> dict[str, int]:
    rows = await db.read(f'WITH {_ORDER_ISSUES} SELECT kind,COUNT(*) AS n FROM issues GROUP BY kind',
                         {'recent': in_seconds(-86400), 'now': now()}, many=True)
    return {**dict.fromkeys(ISSUE_LABELS, 0), **{row['kind']: row['n'] for row in rows}}


async def order_issues(db: Database, kind: str, limit: int, offset: int) -> list[dict]:
    return await db.read(f'''WITH {_ORDER_ISSUES} SELECT * FROM issues WHERE kind=:kind
        ORDER BY since, id LIMIT :limit OFFSET :offset''',
                         {'recent': in_seconds(-86400), 'now': now(), 'kind': kind,
                          'limit': limit, 'offset': offset}, many=True)


async def experiment_results(db: Database, experiment: dict) -> list[dict]:
    is_layout = experiment['kind'] == 'layout'
    exposed = ('CASE WHEN x.ended_at IS NULL OR m.exposed_at<=x.ended_at THEN m.exposed_at END'
               if is_layout else 'm.exposed_at')
    anchor = exposed if is_layout else 'm.assigned_at'
    order_filter = ('AND o.storefront_experiment_id=m.experiment_id AND o.storefront_layout=m.variant '
                    'AND o.created_at>=m.assigned_at') if is_layout else ''
    return await db.read(f"""WITH members AS (
        SELECT m.*, {anchor} AS start_at, {exposed} AS reached_at,
               strftime('%Y-%m-%dT%H:%M:%S+00:00',{anchor},:window) AS finish_at
        FROM sales_experiment_members m JOIN sales_experiments x ON x.id=m.experiment_id
        WHERE m.experiment_id=:id AND {non_test_user_exists_sql('m.user_id')}
    ), orders_by_member AS (
        SELECT m.user_id, COUNT(*) AS orders,
               SUM({net_revenue_sql('o')} + CASE WHEN o.provider='stars' THEN o.amount_stars*:star_usd*:usd_rub ELSE 0 END) AS net
        FROM members m JOIN orders o ON o.user_id=m.user_id
        WHERE m.finish_at<=:now AND o.paid_at BETWEEN m.start_at AND m.finish_at
          AND {commercial_order_sql('o')} AND o.partner_id IS NULL AND o.refund_requested_at IS NULL AND o.status='paid'
          {order_filter}
        GROUP BY m.user_id
    )
    SELECT m.variant, COUNT(*) AS assigned, COUNT(m.reached_at) AS exposed,
           COUNT(CASE WHEN m.finish_at<=:now THEN 1 END) AS measured,
           COUNT(o.user_id) AS buyers, COALESCE(SUM(o.orders),0) AS orders, ROUND(COALESCE(SUM(o.net),0),2) AS net
    FROM members m LEFT JOIN orders_by_member o ON o.user_id=m.user_id GROUP BY m.variant""",
                         {**await revenue_rates(db), 'id': experiment['id'], 'now': now(),
                          'window': f'+{EXPERIMENT_DAYS} days'}, many=True)
