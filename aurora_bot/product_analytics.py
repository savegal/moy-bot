"""Catalog position impressions, tariff version history, and fixed-horizon cohort analytics."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import re

from .analytics import net_revenue_sql, report_cutoff, revenue_rates
from .db import Database, commercial_order_sql, non_test_user_exists_sql, non_test_user_sql, now
from .service import tariff_tier_kind

log = logging.getLogger(__name__)

CATALOG_PAGE_SIZE = 6

COHORT_HORIZONS: tuple[tuple[str, int, str], ...] = (
    ('5m', 300, '5 мин.'),
    ('1h', 3600, '1 час'),
    ('24h', 86400, '24 ч.'),
    ('3d', 3 * 86400, '3 дня'),
    ('7d', 7 * 86400, '7 дней'),
    ('30d', 30 * 86400, '30 дней'),
)

VERSION_FIELD_LABELS = {
    'baseline': 'Базовая версия',
    'initial': 'Создание товара',
    'title': 'Название',
    'description': 'Описание',
    'preview_description': 'Текст «Что внутри?»',
    'rub': 'Цена ₽',
    'stars': 'Цена ⭐',
    'duration_days': 'Срок',
    'tier': 'Класс',
    'active': 'Видимость',
    'media': 'Обложка',
    'preview_media': 'Медиа превью',
    'position': 'Позиция',
}

_FAR_FUTURE = '9999-12-31T23:59:59+00:00'


def is_tiktok_archive(tariff: dict) -> bool:
    name = re.sub(r'[^a-zа-я]', '', str(tariff.get('title') or '').lower())
    return ('tiktok' in name or 'тикток' in name) and 'архив' in name


def order_catalog_tariffs(tariffs: list[dict], catalog_order: str = '') -> list[dict]:
    """Return active tariffs in the exact order shown to buyers in show_catalog()."""
    ordered = list(tariffs)
    if catalog_order:
        positions = {tid.strip(): index for index, tid in enumerate(catalog_order.split(','))}
        ordered = sorted(ordered, key=lambda t: positions.get(str(t['id']), len(positions)))
    return sorted(
        ordered,
        key=lambda t: (
            0 if tariff_tier_kind(str(t.get('title') or ''), str(t.get('tier') or '')) == 'ultra'
            else 1 if is_tiktok_archive(t) else 2
        ),
    )


def compute_catalog_positions_con(con) -> tuple[dict[int, tuple[int, int, int]], str]:
    """Return ({tariff_id: (page, pos_on_page_1based, global_pos_1based)}, order_signature)."""
    active_rows = [
        dict(r) for r in con.execute('SELECT id, title, tier FROM tariffs WHERE active=1 ORDER BY rub, stars, id').fetchall()
    ]
    order_row = con.execute("SELECT value FROM settings WHERE key='catalog_order'").fetchone()
    catalog_order = str(order_row['value']) if order_row and order_row['value'] else ''
    ordered = order_catalog_tariffs(active_rows, catalog_order)
    sig = ','.join(str(t['id']) for t in ordered)
    pos_map: dict[int, tuple[int, int, int]] = {}
    for idx, t in enumerate(ordered):
        page = idx // CATALOG_PAGE_SIZE
        pos_on_page = (idx % CATALOG_PAGE_SIZE) + 1
        pos_map[int(t['id'])] = (page, pos_on_page, idx + 1)
    return pos_map, sig


def _changed_fields(prev: dict, cur: dict) -> list[str]:
    diffs: list[str] = []
    for col in ('title', 'description', 'preview_description', 'tier'):
        if str(prev.get(col) or '') != str(cur.get(col) or ''):
            diffs.append(col)
    for col in ('rub', 'stars', 'duration_days', 'active'):
        if int(prev.get(col) or 0) != int(cur.get(col) or 0):
            diffs.append(col)
    if (prev.get('media_id') or '', prev.get('media_type') or '') != (cur.get('media_id') or '', cur.get('media_type') or ''):
        diffs.append('media')
    if (prev.get('preview_media_id') or '', prev.get('preview_media_type') or '') != (
        cur.get('preview_media_id') or '', cur.get('preview_media_type') or ''
    ):
        diffs.append('preview_media')
    if (prev.get('catalog_page'), prev.get('catalog_position'), prev.get('catalog_global_position')) != (
        cur.get('catalog_page'), cur.get('catalog_position'), cur.get('catalog_global_position')
    ):
        diffs.append('position')
    return diffs


def _snapshot_dict(row, pos_map: dict[int, tuple[int, int, int]], sig: str) -> dict:
    tid = int(row['id'])
    pos = pos_map.get(tid) if int(row['active'] or 0) else None
    return {
        'tariff_id': tid,
        'title': str(row['title'] or ''),
        'description': str(row['description'] or ''),
        'preview_description': str(row['preview_description'] or ''),
        'rub': int(row['rub'] or 0),
        'stars': int(row['stars'] or 0),
        'duration_days': int(row['duration_days'] or 0),
        'tier': str(row['tier'] or ''),
        'active': int(row['active'] or 0),
        'media_id': str(row['media_id'] or ''),
        'media_type': str(row['media_type'] or ''),
        'preview_media_id': str(row['preview_media_id'] or ''),
        'preview_media_type': str(row['preview_media_type'] or ''),
        'catalog_page': pos[0] if pos else None,
        'catalog_position': pos[1] if pos else None,
        'catalog_global_position': pos[2] if pos else None,
        'order_signature': sig if pos else '',
    }


def record_tariff_version_con(
    con,
    tariff_id: int,
    *,
    changed_by: int | None = None,
    reason: str = '',
    pos_cache: tuple[dict[int, tuple[int, int, int]], str] | None = None,
    timestamp: str | None = None,
) -> int | None:
    """Create a new tariff_versions row if any tracked field changed; return active version ID."""
    row = con.execute('SELECT * FROM tariffs WHERE id=?', (int(tariff_id),)).fetchone()
    if not row:
        return None
    pos_map, sig = pos_cache if pos_cache is not None else compute_catalog_positions_con(con)
    cur = _snapshot_dict(row, pos_map, sig)
    prev = con.execute(
        'SELECT * FROM tariff_versions WHERE tariff_id=? ORDER BY version_no DESC, id DESC LIMIT 1',
        (cur['tariff_id'],),
    ).fetchone()
    stamp = timestamp or now()
    if prev:
        prev_d = dict(prev)
        diffs = _changed_fields(prev_d, cur)
        if not diffs:
            return int(prev_d['id'])
        version_no = int(prev_d['version_no']) + 1
        changed_fields = reason or ','.join(diffs)
        con.execute(
            'UPDATE tariff_versions SET ended_at=? WHERE id=? AND ended_at IS NULL',
            (stamp, prev_d['id']),
        )
    else:
        version_no = 1
        changed_fields = reason or 'initial'
    inserted = con.execute(
        """INSERT INTO tariff_versions(
               tariff_id, version_no, title, description, preview_description,
               rub, stars, duration_days, tier, active,
               media_id, media_type, preview_media_id, preview_media_type,
               catalog_page, catalog_position, catalog_global_position, order_signature,
               changed_fields, changed_by, created_at, ended_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)""",
        (
            cur['tariff_id'], version_no, cur['title'], cur['description'], cur['preview_description'],
            cur['rub'], cur['stars'], cur['duration_days'], cur['tier'], cur['active'],
            cur['media_id'], cur['media_type'], cur['preview_media_id'], cur['preview_media_type'],
            cur['catalog_page'], cur['catalog_position'], cur['catalog_global_position'], cur['order_signature'],
            changed_fields, changed_by, stamp,
        ),
    )
    return int(inserted.lastrowid)


def seed_baseline_tariff_versions_con(con) -> int:
    """Idempotently create baseline version 1 for any tariff lacking version history."""
    missing = con.execute(
        'SELECT id FROM tariffs t WHERE NOT EXISTS (SELECT 1 FROM tariff_versions v WHERE v.tariff_id=t.id) ORDER BY id'
    ).fetchall()
    if not missing:
        return 0
    pos_cache = compute_catalog_positions_con(con)
    stamp = now()
    for row in missing:
        record_tariff_version_con(con, int(row['id']), reason='baseline', pos_cache=pos_cache, timestamp=stamp)
    return len(missing)


def sync_catalog_version_positions_con(con, *, changed_by: int | None = None) -> int:
    """Record position-only versions for active tariffs shifted by catalog reordering/publishing."""
    pos_cache = compute_catalog_positions_con(con)
    stamp = now()
    rows = con.execute('SELECT id FROM tariffs WHERE active=1 ORDER BY id').fetchall()
    created = 0
    for row in rows:
        tid = int(row['id'])
        prev = con.execute(
            'SELECT id FROM tariff_versions WHERE tariff_id=? ORDER BY version_no DESC, id DESC LIMIT 1',
            (tid,),
        ).fetchone()
        ver_id = record_tariff_version_con(con, tid, changed_by=changed_by, pos_cache=pos_cache, timestamp=stamp)
        if ver_id and (not prev or ver_id != int(prev['id'])):
            created += 1
    return created


async def record_tariff_version(db: Database, tariff_id: int, *, changed_by: int | None = None, reason: str = '') -> None:
    if not hasattr(db, 'atomic'):
        return
    try:
        await db.atomic(lambda con: record_tariff_version_con(con, tariff_id, changed_by=changed_by, reason=reason))
    except Exception as exc:
        log.warning('Tariff version snapshot failed for %s: %s', tariff_id, type(exc).__name__)


async def sync_catalog_version_positions(db: Database, *, changed_by: int | None = None) -> None:
    if not hasattr(db, 'atomic'):
        return
    try:
        await db.atomic(lambda con: sync_catalog_version_positions_con(con, changed_by=changed_by))
    except Exception as exc:
        log.warning('Catalog position version sync failed: %s', type(exc).__name__)


async def record_catalog_impressions(
    db: Database,
    uid: int,
    page_items: list[dict],
    *,
    page: int,
    order_signature: str,
    layout: str = '',
    price_displayed: bool = False,
) -> None:
    """Persist one catalog_impressions row per product shown on a rendered catalog page."""
    if not page_items or not 0 < int(uid) < 2 ** 52 or not hasattr(db, 'atomic'):
        return
    stamp = datetime.now(timezone.utc).isoformat(timespec='microseconds')
    price_flag = int(bool(price_displayed))

    def write(con):
        user_row = con.execute('SELECT source_kind, is_premium FROM users WHERE user_id=?', (uid,)).fetchone()
        source_kind = str(user_row['source_kind'] or '') if user_row else ''
        premium = user_row['is_premium'] if user_row else None
        payload = []
        for idx, tariff in enumerate(page_items, 1):
            tid = int(tariff['id'])
            ver_row = con.execute(
                'SELECT id FROM tariff_versions WHERE tariff_id=? AND ended_at IS NULL ORDER BY version_no DESC, id DESC LIMIT 1',
                (tid,),
            ).fetchone()
            ver_id = int(ver_row['id']) if ver_row else None
            global_pos = page * CATALOG_PAGE_SIZE + idx
            payload.append((
                uid, tid, ver_id, page, idx, global_pos,
                int(tariff.get('rub') or 0), int(tariff.get('stars') or 0), price_flag,
                str(layout or ''), str(order_signature or ''), source_kind, premium, stamp,
            ))
        con.executemany(
            """INSERT INTO catalog_impressions(
                   user_id, tariff_id, tariff_version_id, page, position, global_position,
                   shown_rub, shown_stars, price_displayed, layout, order_signature, source_kind, premium, shown_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            payload,
        )

    try:
        await db.atomic(write)
    except Exception as exc:
        log.warning('Catalog impression tracking failed: %s', type(exc).__name__)


def _source_sql(alias: str, source: str) -> str:
    if source == 'owner':
        return f"AND COALESCE({alias}.source_kind, '') != 'partner'"
    if source == 'partner':
        return f"AND {alias}.source_kind = 'partner'"
    return ''


def _pct(part: int, total: int) -> float | None:
    return round(part / total * 100, 1) if total else None


def _owner_est_rub_expr(alias: str = 'o') -> str:
    net_expr = net_revenue_sql(alias)
    return (
        f"CASE WHEN {alias}.provider='stars' THEN {alias}.amount_stars * :star_usd * :usd_rub "
        f"ELSE {net_expr} END"
    )


async def catalog_position_report(db: Database, days: int | None, *, source: str = 'all') -> dict:
    """Measure impressions, CTR into tariff card, and 24h purchases by catalog slot and order."""
    cutoff = report_cutoff(days)
    rates = await revenue_rates(db)
    src_sql = _source_sql('ci', source)
    est_expr = _owner_est_rub_expr('o')

    base_cte = f"""WITH imps AS (
        SELECT ci.id, ci.user_id, ci.tariff_id, ci.page, ci.position, ci.global_position,
               ci.order_signature, ci.shown_at,
               CASE WHEN EXISTS (
                   SELECT 1 FROM journey_events j
                   WHERE j.user_id=ci.user_id AND j.tariff_id=ci.tariff_id
                     AND j.kind='view' AND j.event_key='tariff'
                     AND substr(j.occurred_at,1,19) >= substr(ci.shown_at,1,19)
                     AND j.occurred_at <= strftime('%Y-%m-%dT%H:%M:%S', ci.shown_at, '+24 hours') || '+00:00'
               ) OR EXISTS (
                   SELECT 1 FROM storefront_events se
                   WHERE se.user_id=ci.user_id AND se.tariff_id=ci.tariff_id
                     AND se.screen_key='tariff'
                     AND se.viewed_at >= ci.shown_at
                     AND se.viewed_at <= strftime('%Y-%m-%dT%H:%M:%S', ci.shown_at, '+24 hours') || '+00:00'
               ) THEN 1 ELSE 0 END AS opened,
               (SELECT COALESCE(MAX(1), 0) FROM orders o
                WHERE o.user_id=ci.user_id AND o.tariff_id=ci.tariff_id
                  AND o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND o.paid_at IS NOT NULL AND substr(o.paid_at,1,19) >= substr(ci.shown_at,1,19)
                  AND o.paid_at <= strftime('%Y-%m-%dT%H:%M:%S', ci.shown_at, '+24 hours') || '+00:00') AS bought
        FROM catalog_impressions ci
        WHERE ci.shown_at >= :cutoff AND {non_test_user_exists_sql('ci.user_id')} {src_sql}
    )"""
    params = {'cutoff': cutoff, **rates}

    totals_row, pos_rows, tp_rows, sig_rows = await asyncio.gather(
        db.read(
            f"""{base_cte}
            SELECT COUNT(*) AS impressions,
                   COUNT(DISTINCT user_id) AS users,
                   COUNT(DISTINCT CASE WHEN opened=1 THEN user_id END) AS opened_users,
                   COUNT(DISTINCT CASE WHEN bought=1 THEN user_id END) AS buyers
            FROM imps""",
            params,
        ),
        db.read(
            f"""{base_cte},
            slot_users AS (
                SELECT page, position, global_position, user_id,
                       COUNT(*) AS imps, MAX(opened) AS opened, MAX(bought) AS bought
                FROM imps GROUP BY page, position, global_position, user_id
            ),
            slot_rev AS (
                SELECT i.page, i.position, i.global_position,
                       COALESCE(SUM({est_expr}), 0) AS est_net_rub
                FROM orders o
                JOIN (
                    SELECT DISTINCT page, position, global_position, user_id, tariff_id
                    FROM imps WHERE bought=1
                ) i ON i.user_id=o.user_id AND i.tariff_id=o.tariff_id
                WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND EXISTS (
                      SELECT 1 FROM imps i2
                      WHERE i2.user_id=o.user_id AND i2.tariff_id=o.tariff_id
                        AND i2.page=i.page AND i2.position=i.position AND i2.global_position=i.global_position
                        AND substr(o.paid_at,1,19) >= substr(i2.shown_at,1,19)
                        AND o.paid_at <= strftime('%Y-%m-%dT%H:%M:%S', i2.shown_at, '+24 hours') || '+00:00'
                  )
                GROUP BY i.page, i.position, i.global_position
            )
            SELECT s.page, s.position, s.global_position,
                   SUM(s.imps) AS impressions,
                   COUNT(*) AS users,
                   SUM(s.opened) AS opened_users,
                   SUM(s.bought) AS buyers,
                   COALESCE(r.est_net_rub, 0) AS est_net_rub
            FROM slot_users s
            LEFT JOIN slot_rev r ON r.page=s.page AND r.position=s.position AND r.global_position=s.global_position
            GROUP BY s.page, s.position, s.global_position
            ORDER BY s.global_position ASC""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte},
            tp_users AS (
                SELECT tariff_id, page, position, global_position, user_id,
                       COUNT(*) AS imps, MAX(opened) AS opened, MAX(bought) AS bought
                FROM imps GROUP BY tariff_id, page, position, global_position, user_id
            ),
            tp_rev AS (
                SELECT i.tariff_id, i.page, i.position, i.global_position,
                       COALESCE(SUM({est_expr}), 0) AS est_net_rub
                FROM orders o
                JOIN (
                    SELECT DISTINCT tariff_id, page, position, global_position, user_id
                    FROM imps WHERE bought=1
                ) i ON i.user_id=o.user_id AND i.tariff_id=o.tariff_id
                WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND EXISTS (
                      SELECT 1 FROM imps i2
                      WHERE i2.user_id=o.user_id AND i2.tariff_id=o.tariff_id
                        AND i2.page=i.page AND i2.position=i.position AND i2.global_position=i.global_position
                        AND substr(o.paid_at,1,19) >= substr(i2.shown_at,1,19)
                        AND o.paid_at <= strftime('%Y-%m-%dT%H:%M:%S', i2.shown_at, '+24 hours') || '+00:00'
                  )
                GROUP BY i.tariff_id, i.page, i.position, i.global_position
            )
            SELECT s.tariff_id, COALESCE(t.title, 'Товар #' || s.tariff_id) AS title,
                   s.page, s.position, s.global_position,
                   SUM(s.imps) AS impressions,
                   COUNT(*) AS users,
                   SUM(s.opened) AS opened_users,
                   SUM(s.bought) AS buyers,
                   COALESCE(r.est_net_rub, 0) AS est_net_rub
            FROM tp_users s
            LEFT JOIN tariffs t ON t.id=s.tariff_id
            LEFT JOIN tp_rev r ON r.tariff_id=s.tariff_id AND r.page=s.page AND r.position=s.position AND r.global_position=s.global_position
            GROUP BY s.tariff_id, s.page, s.position, s.global_position
            ORDER BY s.tariff_id ASC, s.global_position ASC""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte},
            sig_users AS (
                SELECT order_signature, user_id,
                       COUNT(*) AS imps, MAX(opened) AS opened, MAX(bought) AS bought
                FROM imps WHERE order_signature!='' GROUP BY order_signature, user_id
            ),
            sig_rev AS (
                SELECT i.order_signature, COALESCE(SUM({est_expr}), 0) AS est_net_rub
                FROM orders o
                JOIN (
                    SELECT DISTINCT order_signature, user_id, tariff_id
                    FROM imps WHERE order_signature!='' AND bought=1
                ) i ON i.user_id=o.user_id AND i.tariff_id=o.tariff_id
                WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND EXISTS (
                      SELECT 1 FROM imps i2
                      WHERE i2.user_id=o.user_id AND i2.tariff_id=o.tariff_id
                        AND i2.order_signature=i.order_signature
                        AND substr(o.paid_at,1,19) >= substr(i2.shown_at,1,19)
                        AND o.paid_at <= strftime('%Y-%m-%dT%H:%M:%S', i2.shown_at, '+24 hours') || '+00:00'
                  )
                GROUP BY i.order_signature
            )
            SELECT s.order_signature, SUM(s.imps) AS impressions, COUNT(*) AS users,
                   SUM(s.opened) AS opened_users, SUM(s.bought) AS buyers,
                   COALESCE(r.est_net_rub, 0) AS est_net_rub
            FROM sig_users s
            LEFT JOIN sig_rev r ON r.order_signature=s.order_signature
            GROUP BY s.order_signature
            ORDER BY users DESC, impressions DESC LIMIT 5""",
            params,
            many=True,
        ),
    )

    def _enrich_slot(r: dict, *, include_tariff: bool = False) -> dict:
        u = int(r['users'] or 0)
        ou = int(r['opened_users'] or 0)
        b = int(r['buyers'] or 0)
        out = {
            'page': int(r['page']),
            'position': int(r['position']),
            'global_position': int(r['global_position']),
            'impressions': int(r['impressions'] or 0),
            'users': u,
            'opened_users': ou,
            'ctr_pct': _pct(ou, u),
            'buyers': b,
            'cr_pct': _pct(b, u),
            'est_net_rub': round(float(r.get('est_net_rub') or 0.0), 2),
        }
        if include_tariff:
            out['tariff_id'] = int(r['tariff_id'])
            out['title'] = str(r['title'])
        return out

    tot = totals_row or {}
    t_users = int(tot.get('users') or 0)
    t_open = int(tot.get('opened_users') or 0)
    t_buy = int(tot.get('buyers') or 0)
    return {
        'totals': {
            'impressions': int(tot.get('impressions') or 0),
            'users': t_users,
            'opened_users': t_open,
            'ctr_pct': _pct(t_open, t_users),
            'buyers': t_buy,
            'cr_pct': _pct(t_buy, t_users),
        },
        'by_position': [_enrich_slot(r) for r in pos_rows],
        'by_tariff_position': [_enrich_slot(r, include_tariff=True) for r in tp_rows],
        'by_order_signature': [
            {
                'order_signature': str(r['order_signature']),
                'impressions': int(r['impressions'] or 0),
                'users': int(r['users'] or 0),
                'opened_users': int(r['opened_users'] or 0),
                'ctr_pct': _pct(int(r['opened_users'] or 0), int(r['users'] or 0)),
                'buyers': int(r['buyers'] or 0),
                'cr_pct': _pct(int(r['buyers'] or 0), int(r['users'] or 0)),
                'est_net_rub': round(float(r.get('est_net_rub') or 0.0), 2),
            }
            for r in sig_rows
        ],
    }


def _describe_version_diff(prev: dict | None, cur: dict) -> list[str]:
    if not prev:
        tag = VERSION_FIELD_LABELS.get(cur.get('changed_fields', ''), cur.get('changed_fields', '') or 'Создание')
        return [tag]
    lines: list[str] = []
    if int(prev['rub']) != int(cur['rub']):
        lines.append(f"Цена ₽: {prev['rub']} → {cur['rub']}")
    if int(prev['stars']) != int(cur['stars']):
        lines.append(f"Цена ⭐: {prev['stars']} → {cur['stars']}")
    if str(prev['title']) != str(cur['title']):
        lines.append(f"Название: «{str(prev['title'])[:24]}» → «{str(cur['title'])[:24]}»")
    if str(prev['description']) != str(cur['description']):
        lines.append('Описание изменено')
    if str(prev['preview_description']) != str(cur['preview_description']):
        lines.append('Текст «Что внутри?» изменён')
    if (prev['media_id'], prev['media_type']) != (cur['media_id'], cur['media_type']):
        lines.append(f"Обложка: {prev['media_type'] or 'нет'} → {cur['media_type'] or 'нет'}")
    if (prev['preview_media_id'], prev['preview_media_type']) != (cur['preview_media_id'], cur['preview_media_type']):
        lines.append(f"Медиа превью: {prev['preview_media_type'] or 'нет'} → {cur['preview_media_type'] or 'нет'}")
    if int(prev['duration_days']) != int(cur['duration_days']):
        lines.append(f"Срок: {prev['duration_days']} → {cur['duration_days']} дн.")
    if str(prev['tier']) != str(cur['tier']):
        lines.append(f"Класс: {prev['tier'] or 'обычный'} → {cur['tier'] or 'обычный'}")
    if int(prev['active']) != int(cur['active']):
        lines.append('Опубликован' if cur['active'] else 'Скрыт с витрины')
    if (prev['catalog_page'], prev['catalog_global_position']) != (cur['catalog_page'], cur['catalog_global_position']):
        old_pos = f"#{prev['catalog_global_position']} (стр. {prev['catalog_page'] + 1})" if prev['catalog_global_position'] else 'скрыт'
        new_pos = f"#{cur['catalog_global_position']} (стр. {cur['catalog_page'] + 1})" if cur['catalog_global_position'] else 'скрыт'
        lines.append(f'Позиция: {old_pos} → {new_pos}')
    return lines or [VERSION_FIELD_LABELS.get(cur.get('changed_fields', ''), cur.get('changed_fields', '') or 'Обновление')]


async def tariffs_versions_overview(db: Database) -> list[dict]:
    """List every tariff with version count, current price, and latest change timestamp."""
    rows = await db.read(
        """SELECT t.id, t.title, t.rub, t.stars, t.active,
                  COALESCE(v.cnt, 0) AS version_count,
                  COALESCE(v.last_at, '') AS last_changed_at,
                  COALESCE(v.last_fields, '') AS last_fields
           FROM tariffs t
           LEFT JOIN (
               SELECT tariff_id,
                      COUNT(*) AS cnt,
                      MAX(created_at) AS last_at,
                      (SELECT v2.changed_fields FROM tariff_versions v2
                       WHERE v2.tariff_id=tariff_versions.tariff_id
                       ORDER BY v2.version_no DESC, v2.id DESC LIMIT 1) AS last_fields
               FROM tariff_versions GROUP BY tariff_id
           ) v ON v.tariff_id=t.id
           ORDER BY t.active DESC, t.id ASC""",
        many=True,
    )
    return [dict(r) for r in rows]


async def tariff_version_comparison(db: Database, tariff_id: int, *, source: str = 'all') -> dict | None:
    """Return full version archive for one tariff with visitors, CR, and revenue per version."""
    rates = await revenue_rates(db)
    est_expr = _owner_est_rub_expr('o')
    user_src = _source_sql('u', source)
    imp_src = _source_sql('ci', source)

    def work():
        with db.connect() as con:
            con.execute('BEGIN')
            t_row = con.execute('SELECT id, title, rub, stars, active FROM tariffs WHERE id=?', (int(tariff_id),)).fetchone()
            if not t_row:
                return None
            versions_asc = [
                dict(r) for r in con.execute(
                    'SELECT * FROM tariff_versions WHERE tariff_id=? ORDER BY version_no ASC, id ASC',
                    (int(tariff_id),),
                ).fetchall()
            ]
            items: list[dict] = []
            prev: dict | None = None
            for cur in versions_asc:
                start_at = cur['created_at']
                end_at = cur['ended_at'] or _FAR_FUTURE
                params = {'tid': int(tariff_id), 'vid': int(cur['id']), 'start': start_at, 'end': end_at, **rates}
                imp_row = con.execute(
                    f"""SELECT COUNT(DISTINCT ci.user_id) AS imp_users
                        FROM catalog_impressions ci
                        WHERE ci.tariff_version_id=:vid AND {non_test_user_exists_sql('ci.user_id')} {imp_src}""",
                    params,
                ).fetchone()
                vis_row = con.execute(
                    f"""SELECT COUNT(DISTINCT user_id) AS visitors FROM (
                            SELECT j.user_id FROM journey_events j
                            LEFT JOIN users u ON u.user_id=j.user_id
                            WHERE j.tariff_id=:tid AND j.kind='view' AND j.event_key='tariff'
                              AND j.occurred_at >= :start AND j.occurred_at < :end
                              AND {non_test_user_sql('u')} {user_src}
                            UNION
                            SELECT se.user_id FROM storefront_events se
                            LEFT JOIN users u ON u.user_id=se.user_id
                            WHERE se.tariff_id=:tid AND se.screen_key='tariff'
                              AND se.viewed_at >= :start AND se.viewed_at < :end
                              AND {non_test_user_sql('u')} {user_src}
                        )""",
                    params,
                ).fetchone()
                pay_row = con.execute(
                    f"""SELECT COUNT(*) AS orders,
                               COUNT(DISTINCT o.user_id) AS buyers,
                               COALESCE(SUM(CASE WHEN o.provider!='stars' THEN o.amount_rub ELSE 0 END), 0) AS gross_rub,
                               COALESCE(SUM(CASE WHEN o.provider='stars' THEN o.amount_stars ELSE 0 END), 0) AS gross_stars,
                               COALESCE(SUM({est_expr}), 0) AS est_net_rub
                        FROM orders o
                        LEFT JOIN users u ON u.user_id=o.user_id
                        WHERE o.tariff_id=:tid AND o.status='paid' AND {commercial_order_sql('o')}
                          AND o.refund_requested_at IS NULL
                          AND o.paid_at IS NOT NULL AND o.paid_at >= :start AND o.paid_at < :end
                          AND {non_test_user_sql('u')} {user_src}""",
                    params,
                ).fetchone()
                visitors = int(vis_row['visitors'] or 0)
                buyers = int(pay_row['buyers'] or 0)
                est_net = round(float(pay_row['est_net_rub'] or 0.0), 2)
                items.append({
                    **cur,
                    'diff_lines': _describe_version_diff(prev, cur),
                    'imp_users': int(imp_row['imp_users'] or 0),
                    'visitors': visitors,
                    'buyers': buyers,
                    'orders': int(pay_row['orders'] or 0),
                    'gross_rub': round(float(pay_row['gross_rub'] or 0.0), 2),
                    'gross_stars': int(pay_row['gross_stars'] or 0),
                    'est_net_rub': est_net,
                    'cr_pct': _pct(buyers, visitors),
                    'rev_per_visitor': round(est_net / visitors, 2) if visitors else None,
                })
                prev = cur
            items.reverse()
            return {'tariff': dict(t_row), 'versions': items}

    return await asyncio.to_thread(work)


async def cohort_horizon_report(
    db: Database,
    days: int | None = 30,
    *,
    source: str = 'all',
    segment: str = 'all',
    now_dt: datetime | None = None,
) -> dict:
    """Compute cumulative conversion & revenue at fixed horizons (5m, 1h, 24h, 3d, 7d, 30d).

    Only users whose age >= horizon are included in that horizon's denominator (mature cohorts).
    """
    ref_dt = now_dt or datetime.now(timezone.utc)
    now_unix = int(ref_dt.timestamp())
    cutoff = report_cutoff(days)
    rates = await revenue_rates(db)
    est_expr = _owner_est_rub_expr('o')

    where_parts = ['COALESCE(u.first_start_at, u.created_at) IS NOT NULL', non_test_user_sql('u')]
    if days is not None:
        where_parts.append('COALESCE(u.first_start_at, u.created_at) >= :cutoff')
    if source == 'owner':
        where_parts.append("COALESCE(u.source_kind, '') != 'partner'")
    elif source == 'partner':
        where_parts.append("u.source_kind = 'partner'")
    if segment == 'premium':
        where_parts.append('COALESCE(u.is_premium, 0) != 0')
    elif segment == 'regular':
        where_parts.append('COALESCE(u.is_premium, 0) = 0')
    where_sql = ' AND '.join(where_parts)

    rows = await db.read(
        f"""WITH cohort AS (
                SELECT u.user_id,
                       COALESCE(u.first_start_at, u.created_at) AS start_at,
                       CAST(strftime('%s', COALESCE(u.first_start_at, u.created_at)) AS INTEGER) AS start_unix,
                       substr(COALESCE(u.first_start_at, u.created_at), 1, 10) AS start_day
                FROM users u
                WHERE {where_sql}
            ),
            paid AS (
                SELECT o.user_id,
                       CAST(strftime('%s', o.paid_at) AS INTEGER) AS paid_unix,
                       ({est_expr}) AS est_net_rub
                FROM orders o
                JOIN cohort c ON c.user_id=o.user_id
                WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND o.paid_at IS NOT NULL
                  AND CAST(strftime('%s', o.paid_at) AS INTEGER) >= c.start_unix
            )
            SELECT c.user_id, c.start_unix, c.start_day,
                   MIN(p.paid_unix) AS first_paid_unix,
                   GROUP_CONCAT(p.paid_unix || ':' || ROUND(p.est_net_rub, 4), ',') AS pay_pairs
            FROM cohort c
            LEFT JOIN paid p ON p.user_id=c.user_id
            GROUP BY c.user_id""",
        {'cutoff': cutoff, **rates},
        many=True,
    )

    parsed = []
    for r in rows:
        start_unix = int(r['start_unix'] or 0)
        if start_unix <= 0:
            continue
        age_sec = now_unix - start_unix
        if age_sec < 0:
            age_sec = 0
        fp_unix = int(r['first_paid_unix']) if r['first_paid_unix'] is not None else None
        first_delta = (fp_unix - start_unix) if fp_unix is not None else None
        pays: list[tuple[int, float]] = []
        raw_pairs = r['pay_pairs'] or ''
        if raw_pairs:
            for chunk in str(raw_pairs).split(','):
                ts_s, _, amt_s = chunk.partition(':')
                try:
                    pays.append((int(ts_s) - start_unix, float(amt_s)))
                except ValueError:
                    continue
        parsed.append((str(r['start_day']), age_sec, first_delta, pays))

    horizons_out: list[dict] = []
    prev_sec = -1
    for key, sec, label in COHORT_HORIZONS:
        eligible = 0
        buyers = 0
        marginal = 0
        rev = 0.0
        for _, age_sec, first_delta, pays in parsed:
            if age_sec < sec:
                continue
            eligible += 1
            if first_delta is not None and first_delta <= sec:
                buyers += 1
                if first_delta > prev_sec:
                    marginal += 1
            for delta, amt in pays:
                if delta <= sec:
                    rev += amt
        rev = round(rev, 2)
        horizons_out.append({
            'key': key,
            'seconds': sec,
            'label': label,
            'eligible': eligible,
            'buyers': buyers,
            'marginal_buyers': marginal,
            'cr_pct': round(buyers / eligible * 100, 2) if eligible else None,
            'est_net_rub': rev,
            'arpu': round(rev / eligible, 2) if eligible else None,
        })
        prev_sec = sec

    by_day_map: dict[str, list] = {}
    for day_str, age_sec, first_delta, pays in parsed:
        by_day_map.setdefault(day_str, []).append((age_sec, first_delta, pays))

    by_day: list[dict] = []
    for day_str in sorted(by_day_map.keys(), reverse=True)[:10]:
        grp = by_day_map[day_str]
        day_horizons: dict[str, dict] = {}
        for key, sec, _ in COHORT_HORIZONS:
            elig = sum(1 for age_sec, _, _ in grp if age_sec >= sec)
            mature = elig == len(grp) and len(grp) > 0
            b_cnt = sum(1 for age_sec, fd, _ in grp if age_sec >= sec and fd is not None and fd <= sec) if mature else 0
            day_horizons[key] = {
                'eligible': elig,
                'buyers': b_cnt,
                'cr_pct': round(b_cnt / elig * 100, 1) if mature else None,
            }
        by_day.append({'day': day_str, 'users': len(grp), 'horizons': day_horizons})

    return {
        'total_users': len(parsed),
        'horizons': horizons_out,
        'by_day': by_day,
    }
