"""Consistent SQLite snapshots and complete pseudonymized analytical CSV exports."""
from __future__ import annotations

from contextlib import closing
import csv
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
from pathlib import Path
import secrets
import sqlite3
import zipfile

from .db import commercial_order_sql, non_test_user_sql
from .journey import SESSION_CTES, TIMELINE_SQL, _read_summary
from .product_analytics import COHORT_HORIZONS

TELEGRAM_FILE_BYTES = 49 * 1024 * 1024
CHUNK_BYTES = 40 * 1024 * 1024

_SAFE_SETTINGS_KEYS = (
    'partner_star_usd', 'partner_usd_rub', 'partner_usd_rub_mode',
    'partner_usd_rub_source', 'partner_usd_rub_updated_at',
    'partner_sbp_fee_pct', 'partner_crypto_fee_pct',
    'partner_merchant001_fee_pct', 'partner_merchant001_hold_days',
    'partner_stars_hold_days', 'partner_min_payout_rub', 'partners_visible',
    'upgrade_enabled', 'upgrade_credit_pct', 'upgrade_fixed_rub',
    'micro_offer_enabled', 'micro_offer_delay_days', 'micro_offer_ttl_hours',
    'micro_offer_window_days', 'micro_offer_tariff_id',
    'promo_push_enabled', 'promo_push_mode', 'promo_push_delay_min',
    'promo_push_discount', 'promo_push_premium_delay_hours',
    'promo_push_premium_discount', 'promo_push_ttl_hours',
    'review_push_enabled', 'review_push_audience', 'review_push_delay_min',
    'review_push_interval_hours', 'review_push_max_per_user', 'review_push_order',
    'cold_nudge_enabled', 'winback_push_enabled', 'purchase_alerts_enabled',
    'greeting_enabled', 'contacts_visible', 'help_visible', 'reviews_visible',
    'storefront_layout', 'stars_routing_mode', 'stars_allow_main_fallback',
    'project_started_at', 'catalog_order',
)

_OMITTED_TABLES_REASON = {
    'broadcast_jobs': 'operational queue / message IDs',
    'broadcast_recipients': 'operational broadcast delivery queue',
    'corrected_access_links': 'private invite URLs',
    'payment_support_tickets': 'free-form support messages and user names/usernames',
    'partner_tickets': 'free-form partner support messages',
    'product_channel_links': 'private invite URLs',
    'tariff_channel_links': 'private invite URLs',
    'stars_incoming_updates': 'transient webhook dedup queue',
    'stars_refund_inbox': 'internal pending charge IDs',
    'welcome_approvals': 'transient approval queue',
    'welcome_deliveries': 'transient greeting payload queue',
    'welcome_requests': 'transient dedup cache',
    'paid_order_channels': 'private channel IDs (covered by order/grants metadata)',
    'ops_alerts': 'operational alert cooldown state',
}


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def snapshot(source: str, destination: Path) -> Path:
    """Online backup of all committed database pages, including WAL contents."""
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True, timeout=15)) as src:
        with closing(sqlite3.connect(destination)) as dst:
            src.backup(dst, pages=256, sleep=0.05)
            check = dst.execute('PRAGMA integrity_check').fetchone()[0]
            if check != 'ok':
                raise RuntimeError(f'SQLite snapshot integrity check failed: {check}')
    return destination


def full_backup(source: str, directory: Path, name: str) -> Path:
    """Plain, restorable SQLite file containing every table and WAL commit."""
    return snapshot(source, directory / f'{name}.sqlite3')


def telegram_parts(path: Path) -> list[Path]:
    """Small files sent unchanged; split oversized exports into lossless binary parts."""
    if path.stat().st_size <= TELEGRAM_FILE_BYTES:
        return [path]
    parts = []
    with path.open('rb') as stream:
        for i, chunk in enumerate(iter(lambda: stream.read(CHUNK_BYTES), b''), 1):
            part = path.with_name(f'{path.name}.part{i:04d}')
            part.write_bytes(chunk)
            parts.append(part)
    return parts


def _safe_csv(value):
    if isinstance(value, str) and value.lstrip(' \t\r\n\ufeff').startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def _table_exists(con: sqlite3.Connection, table: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _compute_cohort_csv_rows(con: sqlite3.Connection, rates: dict[str, float]) -> tuple[list[list], list[list]]:
    now_unix = int(datetime.now(timezone.utc).timestamp())
    sbp_fee = rates.get('partner_sbp_fee_pct', 14.0)
    crypto_fee = rates.get('partner_crypto_fee_pct', 3.0)
    m001_fee = rates.get('partner_merchant001_fee_pct', 12.0)
    star_usd = rates.get('partner_star_usd', 0.013)
    usd_rub = rates.get('partner_usd_rub', 83.21)
    est_expr = (
        "CASE WHEN o.provider='stars' THEN o.amount_stars * :star_usd * :usd_rub "
        "WHEN o.net_rub>0 OR o.cactus_fee_minor IS NOT NULL THEN o.net_rub "
        "WHEN o.provider='cryptopay' THEN ROUND(o.amount_rub*(100.0-:crypto_fee)/100.0, 2) "
        "WHEN o.provider='merchant001' THEN ROUND(o.amount_rub*(100.0-:m001_fee)/100.0, 2) "
        "ELSE ROUND(o.amount_rub*(100.0-:sbp_fee)/100.0, 2) END"
    )
    rows = con.execute(
        f"""WITH cohort AS (
                SELECT u.user_id,
                       COALESCE(u.first_start_at, u.created_at) AS start_at,
                       CAST(strftime('%s', COALESCE(u.first_start_at, u.created_at)) AS INTEGER) AS start_unix,
                       substr(COALESCE(u.first_start_at, u.created_at), 1, 10) AS start_day
                FROM users u WHERE COALESCE(u.first_start_at, u.created_at) IS NOT NULL
                  AND {non_test_user_sql('u')}
            ),
            paid AS (
                SELECT o.user_id,
                       CAST(strftime('%s', o.paid_at) AS INTEGER) AS paid_unix,
                       ({est_expr}) AS est_net_rub
                FROM orders o JOIN cohort c ON c.user_id=o.user_id
                WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND o.paid_at IS NOT NULL AND CAST(strftime('%s', o.paid_at) AS INTEGER) >= c.start_unix
            )
            SELECT c.start_unix, c.start_day,
                   MIN(p.paid_unix) AS first_paid_unix,
                   GROUP_CONCAT(p.paid_unix || ':' || ROUND(p.est_net_rub, 4), ',') AS pay_pairs
            FROM cohort c LEFT JOIN paid p ON p.user_id=c.user_id
            GROUP BY c.user_id""",
        {'star_usd': star_usd, 'usd_rub': usd_rub, 'sbp_fee': sbp_fee, 'crypto_fee': crypto_fee, 'm001_fee': m001_fee},
    ).fetchall()

    parsed = []
    for r in rows:
        su = int(r['start_unix'] or 0)
        if su <= 0:
            continue
        age_sec = max(0, now_unix - su)
        fp = int(r['first_paid_unix']) if r['first_paid_unix'] is not None else None
        fd = (fp - su) if fp is not None else None
        pays = []
        if r['pay_pairs']:
            for chunk in str(r['pay_pairs']).split(','):
                ts_s, _, amt_s = chunk.partition(':')
                try:
                    pays.append((int(ts_s) - su, float(amt_s)))
                except ValueError:
                    continue
        parsed.append((str(r['start_day']), age_sec, fd, pays))

    horizon_rows = []
    prev_sec = -1
    for key, sec, label in COHORT_HORIZONS:
        elig = buyers = marginal = 0
        rev = 0.0
        for _, age_sec, fd, pays in parsed:
            if age_sec < sec:
                continue
            elig += 1
            if fd is not None and fd <= sec:
                buyers += 1
                if fd > prev_sec:
                    marginal += 1
            for delta, amt in pays:
                if delta <= sec:
                    rev += amt
        cr = round(buyers / elig * 100, 2) if elig else ''
        arpu = round(rev / elig, 2) if elig else ''
        horizon_rows.append([key, label, sec, elig, buyers, marginal, cr, round(rev, 2), arpu])
        prev_sec = sec

    by_day: dict[str, list] = {}
    for day_str, age_sec, fd, pays in parsed:
        by_day.setdefault(day_str, []).append((age_sec, fd))
    daily_rows = []
    for day_str in sorted(by_day.keys()):
        grp = by_day[day_str]
        rec: list = [day_str, len(grp)]
        for _, sec, _ in COHORT_HORIZONS:
            elig = sum(1 for a, _ in grp if a >= sec)
            mature = elig == len(grp) and len(grp) > 0
            b_cnt = sum(1 for a, fd in grp if a >= sec and fd is not None and fd <= sec) if mature else ''
            cr = round(b_cnt / elig * 100, 2) if mature else ''
            rec.extend([int(mature), b_cnt, cr])
        daily_rows.append(rec)
    return horizon_rows, daily_rows


def analysis_export(source: str, directory: Path, name: str) -> Path:
    """Complete analytical export v3 with consistent HMAC pseudonymization and zero secrets."""
    raw = snapshot(source, directory / 'snapshot.sqlite3')
    archive = directory / f'{name}_analysis.zip'
    salt = secrets.token_bytes(32)
    metadata: dict = {
        'version': 3,
        'time_zone': 'UTC',
        'exported_at': datetime.now(timezone.utc).isoformat(),
        'tables': {},
        'sqlite_inventory': [],
        'session_gap_minutes': 30,
        'product_attribution_hours': 24,
        'campaign_attribution_days': 7,
    }

    def pseudonym(kind: str, value) -> str:
        if value is None or value == '':
            return ''
        return hmac.new(salt, f'{kind}:{value}'.encode(), hashlib.sha256).hexdigest()[:24]

    try:
        with closing(sqlite3.connect(raw)) as con, zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            con.row_factory = sqlite3.Row
            exported_source_tables: set[str] = set()

            def write_rows(filename: str, cols: list[str], rows, transforms=None):
                transforms = transforms or {}
                count = 0
                with z.open(filename, 'w', force_zip64=True) as f, io.TextIOWrapper(f, encoding='utf-8', newline='') as out:
                    writer = csv.writer(out)
                    writer.writerow(cols)
                    for row in rows:
                        writer.writerow([_safe_csv(transforms[c](x) if c in transforms else x) for c, x in zip(cols, row)])
                        count += 1
                metadata['tables'][filename] = {'rows': count, 'columns': cols}

            def write_csv(filename: str, sql: str, transforms=None, *, source_tables=()):
                cur = con.execute(sql)
                write_rows(filename, [x[0] for x in cur.description], cur, transforms)
                exported_source_tables.update(source_tables)

            def parse_micro_terms(raw_terms: str) -> tuple:
                try:
                    data = json.loads(raw_terms or '{}')
                except ValueError:
                    return '', '', '', ''
                return (
                    data.get('rub', ''),
                    data.get('stars', ''),
                    data.get('duration_days', ''),
                    data.get('allow_no_channel', ''),
                )

            def customer(v):
                return pseudonym('user', v)

            def order(v):
                return pseudonym('order', v)

            def receiver(v):
                return 'main' if not v else pseudonym('receiver', v)

            def channel(v):
                return pseudonym('channel', v)

            def greeting(v):
                return pseudonym('greeting', v)

            def interaction(v):
                return pseudonym('interaction', v)

            def promo(v):
                return pseudonym('promo', v)

            def tx(v):
                return pseudonym('tx', v)

            def invite(v):
                return pseudonym('invite', v)

            def actor(v):
                return pseudonym('actor', v)

            # Core entities
            write_csv(
                'users.csv',
                """SELECT user_id AS customer, created_at, first_start_at, last_seen,
                          source_kind, source_partner_id AS partner, source_locked_until,
                          is_premium, bot_blocked_at, bot_blocked_source, bot_unblocked_at,
                          active_promo AS active_promo_ref, last_viewed_tariff_id AS last_viewed_product,
                          last_viewed_at, view_reminder_sent, view_reminder_sent_at,
                          promo_push_sent, promo_push_sent_at, promo_push_code AS promo_push_ref,
                          promo_expiry_reminder_sent, cold_nudge_sent, winback_push_sent,
                          last_review_push_at, broadcast_opt_in, broadcast_opt_out, menu_revision, is_test
                   FROM users""",
                {'customer': customer, 'partner': customer, 'active_promo_ref': promo, 'promo_push_ref': promo},
                source_tables=('users',),
            )
            write_csv(
                'products.csv',
                """SELECT id AS product, title, description, preview_description, rub, stars,
                          duration_days, active, tier, micro_offer, media_type, preview_media_type, allow_no_channel
                   FROM tariffs""",
                source_tables=('tariffs',),
            )
            if _table_exists(con, 'tariff_versions'):
                write_csv(
                    'tariff_versions.csv',
                    """SELECT id AS version_id, tariff_id AS product, version_no, title, description,
                              preview_description, rub, stars, duration_days, tier, active,
                              media_type, preview_media_type,
                              catalog_page, catalog_position, catalog_global_position, order_signature,
                              changed_fields, changed_by AS actor_ref, created_at, ended_at
                       FROM tariff_versions ORDER BY tariff_id, version_no""",
                    {'actor_ref': actor},
                    source_tables=('tariff_versions',),
                )
            if _table_exists(con, 'catalog_impressions'):
                write_csv(
                    'catalog_impressions.csv',
                    """SELECT id, user_id AS customer, tariff_id AS product, tariff_version_id AS version_id,
                              page, position, global_position, shown_rub, shown_stars, price_displayed,
                              layout, order_signature, source_kind, premium, shown_at
                       FROM catalog_impressions ORDER BY shown_at, id""",
                    {'customer': customer},
                    source_tables=('catalog_impressions',),
                )

            write_csv(
                'orders.csv',
                """SELECT id AS order_ref, user_id AS customer, tariff_id AS product, provider,
                          payment_bot_id AS receiver, amount_rub, amount_stars, status,
                          created_at, invoice_sent_at, invoice_shown_at, checkout_shown_at,
                          paid_at, expires_at, refund_requested_at, order_kind,
                          promo_code AS promo_ref, net_rub, fee_pct,
                          cactus_fee_minor, cactus_credit_usd, cactus_reconciled_at,
                          partner_id AS partner, partner_share_pct, partner_rub, partner_stars, partner_available_at,
                          storefront_layout, storefront_experiment_id, greeting_event_id AS greeting,
                          duration_days, notice_sent, notice_sent_at, invoice_failure_at, invoice_failure_kind,
                          invoice_rejected_at, reconcile_failure_at, cart_reminder_sent, whale_alert_sent, is_test,
                          CASE WHEN provider!='admin' AND COALESCE(is_test,0)=0 AND status='paid' AND refund_requested_at IS NULL THEN 1 ELSE 0 END AS is_revenue
                   FROM orders""",
                {'order_ref': order, 'customer': customer, 'receiver': receiver, 'partner': customer,
                 'greeting': greeting, 'promo_ref': promo},
                source_tables=('orders',),
            )
            write_csv(
                'events.csv',
                f"""SELECT user_id AS customer, kind, event_key, tariff_id AS product,
                           order_id AS order_ref, provider, page, layout, amount_rub, amount_stars,
                           source_kind, premium, campaign_tag, occurred_at, historical, sequence,
                           interaction_id AS interaction
                    FROM ({TIMELINE_SQL}) ORDER BY user_id, occurred_at, sequence, event_key, order_id""",
                {'customer': customer, 'order_ref': order, 'interaction': interaction},
                source_tables=('journey_events',),
            )
            write_csv(
                'session_views.csv',
                f"""WITH v AS (SELECT * FROM journey_events WHERE kind='view'),{SESSION_CTES}
                    SELECT user_id AS customer, session_id, position, id AS event_id, event_key,
                           tariff_id AS product, page, occurred_at,
                           CASE WHEN position>1 THEN prev_key END AS previous_screen,
                           CASE WHEN position>1 THEN prev_tid END AS previous_product,
                           next_key AS next_screen, next_tid AS next_product,
                           CASE WHEN next_at IS NOT NULL THEN ROUND((julianday(next_at)-julianday(occurred_at))*86400,3) END AS seconds_to_next
                    FROM sessions ORDER BY user_id, session_id, position""",
                {'customer': customer},
            )
            write_csv(
                'sessions.csv',
                f"""WITH v AS (SELECT * FROM journey_events WHERE kind='view'),{SESSION_CTES}
                    SELECT user_id AS customer, session_id, MIN(occurred_at) AS first_view, MAX(occurred_at) AS last_view,
                           COUNT(*) AS views, COUNT(DISTINCT event_key) AS screen_types,
                           MAX(CASE WHEN position=1 THEN event_key END) AS first_screen,
                           MAX(CASE WHEN next_key IS NULL THEN event_key END) AS last_screen,
                           SUM(event_key='tariff') AS card_views, SUM(event_key='preview') AS previews,
                           SUM(event_key='checkout') AS checkout_views,
                           SUM(event_key='invoice' OR (event_key='checkout' AND provider='stars')) AS invoice_views,
                           ROUND((julianday(MAX(occurred_at))-julianday(MIN(occurred_at)))*86400,3) AS observed_span_seconds
                    FROM sessions GROUP BY user_id, session_id ORDER BY user_id, first_view""",
                {'customer': customer},
            )
            write_csv(
                'purchases.csv',
                """SELECT p.id AS purchase, p.order_id AS order_ref, p.user_id AS customer,
                          p.tariff_id AS product, p.started_at, p.expires_at, p.revoked_by_admin,
                          p.expiry_notice_sent, p.post_join_upsell_sent, p.pre_expiry_upsell_sent,
                          o.provider, o.status
                   FROM purchases p JOIN orders o ON o.id=p.order_id""",
                {'order_ref': order, 'customer': customer},
                source_tables=('purchases',),
            )
            if _table_exists(con, 'purchase_expiry_messages'):
                write_csv(
                    'purchase_expiry_messages.csv',
                    """SELECT purchase_id AS purchase, before_sent_at, after_sent_at, before_retry_at, after_retry_at
                       FROM purchase_expiry_messages""",
                    source_tables=('purchase_expiry_messages',),
                )
            write_csv(
                'delivery.csv',
                """SELECT g.purchase_id AS purchase, g.user_id AS customer, g.chat_id AS channel,
                          g.state, g.joined_at, g.invite_expires_at, g.superseded_at,
                          CASE WHEN g.last_error!='' THEN 1 ELSE 0 END AS has_delivery_error
                   FROM grants g""",
                {'customer': customer, 'channel': channel},
                source_tables=('grants',),
            )
            if _table_exists(con, 'access_link_reports'):
                write_csv(
                    'access_link_reports.csv',
                    """SELECT id, grant_id, observed_chat_id AS channel, created_at, corrected_at
                       FROM access_link_reports""",
                    {'channel': channel},
                    source_tables=('access_link_reports',),
                )

            # Marketing, promos, reviews, experiments, acquisition
            write_csv(
                'campaigns.csv',
                """SELECT id AS touch, user_id AS customer, campaign, prepared_at, sent_at, clicked_at
                   FROM campaign_touches""",
                {'customer': customer},
                source_tables=('campaign_touches',),
            )
            write_csv(
                'campaign_orders.csv',
                """SELECT order_id AS order_ref, touch_id AS touch, clicked_at FROM campaign_orders""",
                {'order_ref': order},
                source_tables=('campaign_orders',),
            )
            if _table_exists(con, 'micro_offers'):
                m_cur = con.execute('SELECT user_id, touch_id, tariff_id, terms, expires_at FROM micro_offers')
                write_rows(
                    'micro_offers.csv',
                    ['customer', 'touch', 'product', 'expires_at', 'offer_rub', 'offer_stars', 'duration_days', 'allow_no_channel'],
                    (
                        [customer(r['user_id']), r['touch_id'], r['tariff_id'], r['expires_at'], *parse_micro_terms(r['terms'])]
                        for r in m_cur
                    ),
                )
                exported_source_tables.add('micro_offers')
            if _table_exists(con, 'promos'):
                write_csv(
                    'promos.csv',
                    """SELECT code AS promo_ref, discount, discount_percent, max_uses, used,
                              enabled, is_personal, owner_user_id AS owner_customer, expires_at
                       FROM promos""",
                    {'promo_ref': promo, 'owner_customer': customer},
                    source_tables=('promos',),
                )
            if _table_exists(con, 'promo_redemptions'):
                write_csv(
                    'promo_redemptions.csv',
                    """SELECT code AS promo_ref, user_id AS customer, order_id AS order_ref FROM promo_redemptions""",
                    {'promo_ref': promo, 'customer': customer, 'order_ref': order},
                    source_tables=('promo_redemptions',),
                )
            if _table_exists(con, 'reviews'):
                write_csv(
                    'reviews_meta.csv',
                    """SELECT id AS review_id, media_type, active, sort_order, created_at FROM reviews""",
                    source_tables=('reviews',),
                )
            if _table_exists(con, 'user_review_pushes'):
                write_csv(
                    'review_pushes.csv',
                    """SELECT user_id AS customer, review_id, sent_at FROM user_review_pushes""",
                    {'customer': customer},
                    source_tables=('user_review_pushes',),
                )
            if _table_exists(con, 'welcome_channels'):
                write_csv(
                    'welcome_channels.csv',
                    """SELECT chat_id AS channel, owner_type, partner_id AS partner,
                              is_admin, can_invite, enabled, auto_approve, rights_at
                       FROM welcome_channels""",
                    {'channel': channel, 'partner': customer},
                    source_tables=('welcome_channels',),
                )
            write_csv(
                'greetings.csv',
                """SELECT id AS greeting, chat_id AS source, user_id AS customer, partner_id AS partner,
                          invite_source AS invite_ref, requested_at, sent_at, engaged_at,
                          bot_started_at, touched_at, is_paid_entry
                   FROM greeting_events""",
                {'greeting': greeting, 'source': channel, 'customer': customer, 'partner': customer, 'invite_ref': invite},
                source_tables=('greeting_events',),
            )
            write_csv(
                'experiments.csv',
                """SELECT m.experiment_id, e.kind, m.user_id AS customer, m.variant,
                          m.assigned_at, m.exposed_at, e.started_at, e.ended_at
                   FROM sales_experiment_members m JOIN sales_experiments e ON e.id=m.experiment_id""",
                {'customer': customer},
                source_tables=('sales_experiment_members', 'sales_experiments'),
            )
            write_csv(
                'screens_legacy_aggregate.csv',
                """SELECT user_id AS customer, screen_key, tariff_id AS product,
                          first_viewed_at, last_viewed_at, views_count FROM screen_views""",
                {'customer': customer},
                source_tables=('screen_views',),
            )
            if _table_exists(con, 'storefront_events'):
                write_csv(
                    'storefront_events_raw.csv',
                    """SELECT id, user_id AS customer, screen_key, tariff_id AS product,
                              viewed_at, greeting_event_id AS greeting
                       FROM storefront_events ORDER BY id""",
                    {'customer': customer, 'greeting': greeting},
                    source_tables=('storefront_events',),
                )
            if _table_exists(con, 'storefront_views'):
                write_csv(
                    'storefront_views.csv',
                    """SELECT storefront_layout, user_id AS customer, last_viewed_at, last_checkout_at
                       FROM storefront_views""",
                    {'customer': customer},
                    source_tables=('storefront_views',),
                )
            if _table_exists(con, 'simulated_sales'):
                write_csv(
                    'simulated_sales.csv',
                    """SELECT id, title, timestamp FROM simulated_sales""",
                    source_tables=('simulated_sales',),
                )

            # Stars receivers & ledger (zero tokens/secrets)
            if _table_exists(con, 'stars_receivers'):
                write_csv(
                    'stars_receivers.csv',
                    """SELECT bot_id AS receiver, status, configured, rr_enabled,
                              daily_cap_stars, daily_cap_count, daily_cap_mode,
                              balance_stars, balance_nanos, last_sync_at, created_at
                       FROM stars_receivers""",
                    {'receiver': receiver},
                    source_tables=('stars_receivers',),
                )
            if _table_exists(con, 'stars_sync_state'):
                write_csv(
                    'stars_sync_state.csv',
                    """SELECT bot_id AS receiver, ledger_offset, history_complete,
                              balance_stars, balance_nanos, last_sync_at, last_error_at, last_response_ms
                       FROM stars_sync_state""",
                    {'receiver': receiver},
                    source_tables=('stars_sync_state',),
                )
            if _table_exists(con, 'stars_transaction_log'):
                write_csv(
                    'stars_transactions.csv',
                    """SELECT bot_id AS receiver, tx_id AS tx_ref, direction, tx_type, partner_type,
                              amount, nanostar_amount, tx_date, user_id AS customer,
                              order_id AS order_ref, synced_at
                       FROM stars_transaction_log ORDER BY tx_date, bot_id""",
                    {'receiver': receiver, 'tx_ref': tx, 'customer': customer, 'order_ref': order},
                    source_tables=('stars_transaction_log',),
                )
            if _table_exists(con, 'stars_payment_anomalies'):
                write_csv(
                    'stars_anomalies.csv',
                    """SELECT bot_id AS receiver, update_id, kind, order_id AS order_ref,
                              user_id AS customer, amount, created_at
                       FROM stars_payment_anomalies""",
                    {'receiver': receiver, 'order_ref': order, 'customer': customer},
                    source_tables=('stars_payment_anomalies',),
                )

            # Partnership finance (zero contacts, wallets, notes, or message bodies)
            if _table_exists(con, 'partners'):
                write_csv(
                    'partners.csv',
                    """SELECT user_id AS partner, share_pct, status, created_at FROM partners""",
                    {'partner': customer},
                    source_tables=('partners',),
                )
            if _table_exists(con, 'partner_applications'):
                write_csv(
                    'partner_applications_meta.csv',
                    """SELECT id, user_id AS customer, volume_tier, requested_pct,
                              status, created_at, reviewed_at, reviewed_by AS actor_ref
                       FROM partner_applications""",
                    {'customer': customer, 'actor_ref': actor},
                    source_tables=('partner_applications',),
                )
            if _table_exists(con, 'partner_payouts'):
                write_csv(
                    'partner_payouts.csv',
                    """SELECT id, partner_id AS partner, amount_rub, amount_stars,
                              usd_equivalent, admin_id AS actor_ref, created_at
                       FROM partner_payouts""",
                    {'partner': customer, 'actor_ref': actor},
                    source_tables=('partner_payouts',),
                )
            if _table_exists(con, 'partner_payout_requests'):
                write_csv(
                    'partner_payout_requests_meta.csv',
                    """SELECT id, partner_id AS partner, requested_rub, requested_stars,
                              status, created_at, resolved_at
                       FROM partner_payout_requests""",
                    {'partner': customer},
                    source_tables=('partner_payout_requests',),
                )
            if _table_exists(con, 'audit'):
                write_csv(
                    'audit_actions.csv',
                    """SELECT id, actor AS actor_ref, action, created_at FROM audit ORDER BY id""",
                    {'actor_ref': actor},
                    source_tables=('audit',),
                )

            # Allowlisted non-secret settings (numeric, boolean flags, modes, timestamps)
            placeholders = ','.join('?' for _ in _SAFE_SETTINGS_KEYS)
            safe_rows = con.execute(
                f'SELECT key, value FROM settings WHERE key IN ({placeholders}) ORDER BY key',
                _SAFE_SETTINGS_KEYS,
            ).fetchall()
            write_rows('safe_settings.csv', ['key', 'value'], ([r['key'], r['value']] for r in safe_rows))
            write_csv(
                'accounting_rates.csv',
                """SELECT key, CAST(value AS REAL) AS value FROM settings
                   WHERE key IN ('partner_star_usd','partner_usd_rub','partner_sbp_fee_pct',
                                 'partner_crypto_fee_pct','partner_merchant001_fee_pct')""",
                source_tables=('settings',),
            )
            rates_map = {
                r['key']: float(r['value'])
                for r in con.execute(
                    """SELECT key, value FROM settings
                       WHERE key IN ('partner_star_usd','partner_usd_rub','partner_sbp_fee_pct',
                                     'partner_crypto_fee_pct','partner_merchant001_fee_pct')"""
                ).fetchall()
                if str(r['value'] or '').strip()
            }

            # Precomputed cohort horizons & journey summary
            h_rows, d_rows = _compute_cohort_csv_rows(con, rates_map)
            write_rows(
                'cohort_horizons.csv',
                ['horizon', 'label', 'seconds', 'eligible', 'buyers', 'marginal_buyers', 'cr_pct', 'est_net_rub', 'arpu'],
                h_rows,
            )
            daily_cols = ['day', 'users']
            for key, _, _ in COHORT_HORIZONS:
                daily_cols.extend([f'{key}_mature', f'{key}_buyers', f'{key}_cr_pct'])
            write_rows('cohort_daily.csv', daily_cols, d_rows)

            report = _read_summary(con, '', 'all', 'all')
            report_files = [
                ('product_metrics.csv', 'products', 'tariff_id title views users cards previews checkouts invoices card_users preview_users checkout_users invoice_users paid_orders paid_users paid_stars paid_rub'),
                ('transitions_top20.csv', 'transitions', 'prev_key prev_tid event_key tariff_id n users'),
                ('session_endpoints.csv', 'endpoints', 'point event_key tariff_id n'),
                ('user_endpoints.csv', 'user_endpoints', 'point event_key tariff_id n'),
                ('payment_neighbors.csv', 'payment_neighbors', 'point event_key tariff_id n'),
                ('campaign_tags_top8.csv', 'tags', 'campaign_tag users new_in_period buyers'),
            ]
            for fname, key, fields in report_files:
                columns = fields.split()
                write_rows(fname, columns, ([row[c] for c in columns] for row in report[key]))

            # Full SQLite inventory for 100% transparency
            inv_rows = []
            all_tables = [
                r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
            ]
            for tbl in all_tables:
                cnt = int(con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                if tbl in exported_source_tables:
                    status = 'exported_pseudonymized'
                    note = ''
                elif tbl in _OMITTED_TABLES_REASON:
                    status = 'omitted_security_or_transient'
                    note = _OMITTED_TABLES_REASON[tbl]
                else:
                    status = 'not_in_allowlist'
                    note = ''
                inv_rows.append([tbl, cnt, status, note])
                metadata['sqlite_inventory'].append({'table': tbl, 'rows': cnt, 'status': status, 'note': note})
            write_rows('table_inventory.csv', ['table', 'rows', 'status', 'note'], inv_rows)

            metadata['totals'] = report['totals']
            metadata['session_stats'] = report['session_stats']
            metadata['payment_total'] = report['payment_total']
            metadata['payment_coverage'] = report['payment_coverage']
            metadata['tables_exported_count'] = len(exported_source_tables)
            metadata['tables_total_count'] = len(all_tables)

            z.writestr('README.txt', """Aurora · полная аналитическая выгрузка v3 · UTC.
Псевдонимы (customer, order_ref, receiver, channel, greeting, promo_ref, tx_ref, invite_ref, actor_ref)
одинаковы внутри одной выгрузки и меняются при следующей.
Это не гарантированно анонимные данные — проверяйте названия/описания товаров перед передачей.
Секреты (.env, STARS_BOT_KEY, токены касс, webhook secrets), Telegram ID, имена, username,
сообщения поддержки, контакты, реквизиты и приватные ссылки НЕ экспортируются.
Включены: пользователи, товары, версии товаров/цен, показы позиций каталога, заказы (включая сверку CactusPay),
полная хронология событий, сеансы, покупки, выдача/ссылки-отчёты, кампании, микроофферы, промокоды (хэш),
отзывы (метаданные), приветственные каналы/события, A/B-тесты, Stars-кассы/транзакции/аномалии, партнёрка (мета/выплаты),
действия аудита (без subject), безопасные числовые настройки, когорты (5м/1ч/24ч/3д/7д/30д) и инвентарь всех таблиц SQLite.
Для 100% бинарной копии всей БД используйте «Полная база» (только для личного безопасного хранения).
""")
            z.writestr('schema.json', json.dumps(metadata, ensure_ascii=False, indent=2))
        return archive
    finally:
        raw.unlink(missing_ok=True)
