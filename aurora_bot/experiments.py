"""Owner-only experiments with persistent, mutually exclusive variants."""
from __future__ import annotations

from hashlib import sha256

from .db import Database, now
from .storefront import INLINE_LAYOUT, POST_LAYOUT, selected_layout, storefront_experiment_for

EXPERIMENT_DAYS = 7
VARIANTS = {'layout': (INLINE_LAYOUT, POST_LAYOUT), 'promo': ('sent', 'holdout')}
PROMO_HOLDOUT_SQL = f"""EXISTS (
    SELECT 1 FROM sales_experiment_members m JOIN sales_experiments x ON x.id=m.experiment_id
    WHERE m.user_id=u.user_id AND m.variant='holdout' AND x.kind='promo'
      AND (x.ended_at IS NULL OR datetime(m.assigned_at,'+{EXPERIMENT_DAYS} days')>datetime(:timestamp))
)"""


def assign_con(con, experiment, user_id: int) -> str:
    experiment_id = experiment['id']
    variants = VARIANTS[experiment['kind']]
    bucket = sha256(f'{experiment_id}:{user_id}'.encode()).digest()[0] % len(variants)
    variant = variants[bucket]
    con.execute('''INSERT OR IGNORE INTO sales_experiment_members(experiment_id,user_id,variant,assigned_at)
        VALUES(?,?,?,?)''', (experiment_id, user_id, variant, now()))
    return variant


def exposure_con(con, experiment_id: int, user_id: int, timestamp: str) -> None:
    con.execute('''UPDATE sales_experiment_members SET exposed_at=COALESCE(exposed_at,?)
        WHERE experiment_id=? AND user_id=?''', (timestamp, experiment_id, user_id))


async def record_layout_exposure(db: Database, user_id: int) -> None:
    experiment_id = storefront_experiment_for(user_id)
    if experiment_id is not None:
        await db.atomic(lambda con: exposure_con(con, experiment_id, user_id, now()))


async def user_layout(db: Database, user_id: int, *, eligible: bool = True, enroll: bool = False) -> tuple[str, int | None]:
    if eligible:
        sql = """SELECT x.id, x.kind, x.started_at, m.variant, u.first_start_at
            FROM sales_experiments x JOIN users u ON u.user_id=?
            LEFT JOIN sales_experiment_members m ON m.experiment_id=x.id AND m.user_id=u.user_id
            WHERE x.kind='layout' AND x.ended_at IS NULL AND COALESCE(u.source_kind,'')!='partner'
              AND NOT EXISTS (SELECT 1 FROM partners p WHERE p.user_id=u.user_id)"""
        experiment = await db.read(sql, (user_id,))
        if experiment and experiment['variant']:
            return experiment['variant'], experiment['id']
        if enroll and experiment and (experiment['first_start_at'] or '') >= experiment['started_at']:
            def assign(con):
                current = con.execute(sql, (user_id,)).fetchone()
                if current and (current['first_start_at'] or '') >= current['started_at']:
                    return current['variant'] or assign_con(con, current, user_id), current['id']
                return None

            if assigned := await db.atomic(assign):
                return assigned
    return await selected_layout(db), None


async def change_experiment(db: Database, actor: int, kind: str, *, stop_id: int | None = None) -> bool:
    def txn(con):
        timestamp = now()
        if stop_id is None:
            result = con.execute('INSERT OR IGNORE INTO sales_experiments(kind,started_at) VALUES(?,?)', (kind, timestamp))
            experiment_id = result.lastrowid
        else:
            result = con.execute('UPDATE sales_experiments SET ended_at=? WHERE id=? AND kind=? AND ended_at IS NULL',
                                 (timestamp, stop_id, kind))
            experiment_id = stop_id
        if not result.rowcount:
            return False
        action = 'sales_experiment_stop' if stop_id is not None else 'sales_experiment_start'
        con.execute('INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                    (actor, action, f'{kind}:{experiment_id}', timestamp))
        return True

    return await db.atomic(txn)


async def promo_experiment_assignment(db: Database, user_id: int, eligibility_sql: str) -> tuple[int, str] | None:
    if not await db.read("""SELECT 1 FROM sales_experiments WHERE kind='promo' AND ended_at IS NULL
        UNION ALL SELECT 1 FROM sales_experiment_members WHERE user_id=? AND variant='holdout' LIMIT 1""", (user_id,)):
        return None

    def assign(con):
        params = {'user_id': user_id, 'timestamp': now()}
        user = con.execute(f'''SELECT {PROMO_HOLDOUT_SQL} AS held FROM users u WHERE u.user_id=:user_id
            AND COALESCE(u.source_kind,'')!='partner' AND {eligibility_sql}
            AND NOT EXISTS (SELECT 1 FROM partners p WHERE p.user_id=u.user_id)''', params).fetchone()
        if not user:
            return None
        if user['held']:
            return 0, 'holdout'
        experiment = con.execute("SELECT id,kind FROM sales_experiments WHERE kind='promo' AND ended_at IS NULL").fetchone()
        if experiment:
            return experiment['id'], assign_con(con, experiment, user_id)
        return None

    return await db.atomic(assign)


async def promo_experiment_delivered(db: Database, experiment_id: int, user_id: int) -> None:
    await db.atomic(lambda con: exposure_con(con, experiment_id, user_id, now()))
