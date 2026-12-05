"""存量作品观看渠道回填：用 TMDB 详情数据补齐具体平台名称与覆盖地区。

背景：历史 availability 行只有归一后的内部渠道（六大 + others），
"其他平台"看不到具体是哪个平台。本脚本逐部请求 TMDB
`/{type}/{tmdb_id}/watch/providers` 详情接口，用
`_provider_availability` 同一套解析逻辑回填 `provider_label` 与 region，
详情页自动展示具体名称（如 MUBI、爱奇艺）。

用法（容器内）：
    python -m app.backfill_channels [--limit N] [--concurrency 5] [--dry-run] [--newest-first]
    python -m app.backfill_channels --unverified-only --limit 50   # 只压降未核验存量
    python -m app.backfill_channels --unverified-only --chunk-size 20  # 调小写事务

核验语义（7.5）：
- 请求失败：不写库、不改动任何行；
- 请求成功：upsert 本次看到的渠道行，并把该片本次未出现的活跃行标记失效
  （只有单片核验成功后才发布否定结论）；
- 无论是否命中渠道都记录 `providers_checked_at`，空结果 30 天内不重复请求；
- 候选资格只看核验时间（未核验或已过期），资料完整性只影响优先级：
  优先组回填缺失数据，复查组定期复查完整老记录是否下架，
  固定预算避免复查组被优先组长期挤占，可分批、断点续跑。
"""

import argparse
import asyncio
import logging
import time

import httpx

from app.config import TMDB_API_KEY
from app.db import get_db_connection, init_db
from app.db.preferences import write_provider_offers
from app.db.utils import _utc_now
from app.fetcher.common import _provider_availability, _provider_offers
from app.fetcher.tmdb import fetch_tmdb

logger = logging.getLogger("channels-backfill")
CHUNK_SIZE = 50
# 成功后（含空结果）的重查间隔：TMDB 侧未来可能上架/下架，避免每次全量重复请求
RECHECK_DAYS = 30
# 整批提交后用 RESTART 归并 WAL：只等写者（本进程），不阻塞线上读请求，
# 且会把 WAL 写位置重置回起点，避免多批累积导致 checkpoint 成本二次增长。
CHECKPOINT_MODE = "RESTART"
# 回填连接的页缓存（KB）。默认 4MB 装不下一批脏页，SQLite 会在事务中途溢写主库，
# 既拖慢写入又与线上读请求抢占设备带宽。
CHUNK_CACHE_KB = 65536

# R4-04 候选资格：只按核验时间判断；资料完整性仅影响优先级，不再排除候选
_ELIGIBLE_CONDITION = (
    "t.providers_checked_at IS NULL"
    f" OR t.providers_checked_at < datetime('now', '-{RECHECK_DAYS} days')"
)
# R4-04 优先组：未核验或资料缺失（活跃渠道缺标签 / 无活跃渠道 /
# 仍有 provider_id=0 的活跃 offer），说明旧数据尚未形成逐地区否定结论
_PRIORITY_CONDITION = """
    (
        t.providers_checked_at IS NULL
        OR EXISTS (
            SELECT 1 FROM title_provider_availability a
            WHERE a.title_id = t.id AND a.is_active = 1
              AND (a.provider_label IS NULL OR a.provider_label = '')
        )
        OR NOT EXISTS (
            SELECT 1 FROM title_provider_availability a
            WHERE a.title_id = t.id AND a.is_active = 1
        )
        OR EXISTS (
            SELECT 1 FROM title_watch_offers o
            WHERE o.title_id = t.id AND o.is_active = 1 AND o.provider_id = 0
        )
    )
"""


def _fetch_candidate_group(cursor, condition, order, limit):
    """按条件取一组候选；limit=0 表示不限制。"""
    query = f"""
        SELECT t.id, t.tmdb_id, t.type, t.title
        FROM titles t
        WHERE ({_ELIGIBLE_CONDITION})
          AND {condition}
        ORDER BY {order}
    """
    params = []
    if limit and limit > 0:
        query += " LIMIT ?"
        params.append(limit)
    return [dict(row) for row in cursor.execute(query, params)]


def _merge_candidate_groups(priority, routine, limit):
    """合并两级队列：复查组保留约一半名额（至少 1 条），一组不足由另一组补足。"""
    if not limit:
        return priority + routine
    if not priority:
        return routine[:limit]
    if not routine:
        return priority[:limit]
    quota_routine = max(1, limit // 2)
    quota_priority = limit - quota_routine
    if quota_priority <= 0:
        # limit=1 无法同时给两组配额：优先保证未核验/资料缺失组先回填，
        # 复查组名额从下一个批次开始生效。
        return priority[:limit]
    selected_priority = priority[:quota_priority]
    selected_routine = routine[:quota_routine]
    need = limit - len(selected_priority) - len(selected_routine)
    if need > 0:
        selected_priority += priority[len(selected_priority):len(selected_priority) + need]
        need = limit - len(selected_priority) - len(selected_routine)
        if need > 0:
            selected_routine += routine[len(selected_routine):len(selected_routine) + need]
    return selected_priority + selected_routine


def _load_candidates(limit=0, newest_first=False, unverified_only=False):
    """加载两级候选队列（R4-04）。

    候选资格只看 providers_checked_at：为空（从未核验）或早于 RECHECK_DAYS 天。
    资料完整性只影响优先级，不再排除候选：
    - 优先组：从未核验，或资料缺失（活跃渠道缺标签 / 无活跃渠道 /
      仍有 provider_id=0 的活跃 offer）；
    - 复查组：已成功核验且资料完整，但已过复查期，用于发现渠道下架。

    limit>0 时为复查组保留约一半名额（至少 1 条），任一组不足时由另一组补足，
    避免完整老记录长期被缺失数据挤出。输出顺序为优先组在前；组内保持确定性：
    默认按 t.id 升序，newest_first 时按上映日期倒序。

    unverified_only=True 时只取从未核验的条目：复查组与「已核验但资料不全」的
    条目都不占名额，用于专门压降「未核验」存量。
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        order = "date(t.release_date) DESC, t.id DESC" if newest_first else "t.id"
        fetch_limit = limit if limit and limit > 0 else 0
        if unverified_only:
            return _fetch_candidate_group(
                cursor, "t.providers_checked_at IS NULL", order, fetch_limit
            )
        # 两组各取 limit 条：某组不足时才有足够数据由另一组补足
        priority = _fetch_candidate_group(cursor, _PRIORITY_CONDITION, order, fetch_limit)
        routine = _fetch_candidate_group(cursor, f"NOT {_PRIORITY_CONDITION}", order, fetch_limit)
        return _merge_candidate_groups(priority, routine, fetch_limit)
    finally:
        conn.close()


def _write_channels(cursor, title_id, providers, regions, labels, observed_at, offers=None):
    """在调用方给定的游标上写入渠道（不管理事务）。

    upsert 本次命中行，并把未出现的活跃行标记失效。空结果同样会停用该片所有
    活跃渠道并记录检查时间（30 天内不重复请求）。
    """
    touched = 0
    seen = []
    for provider in providers:
        cursor.execute(
            "INSERT OR IGNORE INTO title_providers (title_id, provider_name) VALUES (?,?)",
            (title_id, provider),
        )
        label = " / ".join(dict.fromkeys(labels.get(provider) or []))
        for region in regions.get(provider) or [""]:
            cursor.execute("""
                INSERT INTO title_provider_availability
                    (title_id, provider_name, region, monetization_type,
                     first_seen_at, last_seen_at, is_active, provider_label)
                VALUES (?, ?, ?, 'mixed', ?, ?, 1, ?)
                ON CONFLICT(title_id, provider_name, region, monetization_type)
                DO UPDATE SET last_seen_at=excluded.last_seen_at, is_active=1,
                    provider_label=COALESCE(NULLIF(excluded.provider_label, ''),
                        title_provider_availability.provider_label)
            """, (title_id, provider, region, observed_at, observed_at, label))
            touched += 1
            seen.append((provider, region))
        if label:
            # 顺带标注同渠道的历史行（如迁移遗留的空 region 行），使其退出候选集
            cursor.execute("""
                UPDATE title_provider_availability
                SET provider_label = ?
                WHERE title_id = ? AND provider_name = ?
                  AND (provider_label IS NULL OR provider_label = '')
            """, (label, title_id, provider))
    # 本次核验未出现的活跃行失效：只有请求成功才会走到这里
    if seen:
        placeholders = ",".join("(?,?)" for _ in seen)
        flat = [value for pair in seen for value in pair]
        cursor.execute(f"""
            UPDATE title_provider_availability
            SET is_active = 0
            WHERE title_id = ? AND is_active = 1
              AND (provider_name, region) NOT IN (VALUES {placeholders})
        """, (title_id, *flat))
    else:
        cursor.execute("""
            UPDATE title_provider_availability
            SET is_active = 0
            WHERE title_id = ? AND is_active = 1
        """, (title_id,))
    # R02：成功核验后同步重建逐地区 offer 的否定结论
    if offers is not None:
        cursor.execute("""
            UPDATE title_watch_offers SET is_active = 0
            WHERE title_id = ? AND is_active = 1
        """, (title_id,))
        touched += write_provider_offers(cursor, title_id, offers, observed_at)
    cursor.execute(
        "UPDATE titles SET providers_checked_at = ? WHERE id = ?",
        (observed_at, title_id),
    )
    return touched


def _save_channels(title_id, providers, regions, labels, observed_at, offers=None):
    """单片核验成功后写入渠道（自带连接与事务）。"""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        touched = _write_channels(
            cursor, title_id, providers, regions, labels, observed_at, offers
        )
        conn.commit()
        return touched
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _save_chunk(pending):
    """整批写入一个事务，提交后显式归并 WAL。

    慢速存储（如 USB）上逐片提交会与线上读请求争抢 WAL checkpoint，把读接口拖到
    超时甚至 500；改为每批一个事务并关闭自动 checkpoint 后，写入阶段几乎不占 IO，
    checkpoint 集中到提交后一次完成且不阻塞读请求。

    页缓存放大到 64MB：默认 4MB 装不下一批的脏页，SQLite 会在事务中途溢写主库，
    既拖慢写入又与读请求抢占设备带宽。

    pending: [(result_dict, observed_at), ...]，均为请求成功的条目。
    """
    conn = get_db_connection()
    try:
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute(f"PRAGMA cache_size = -{CHUNK_CACHE_KB}")
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        rows = 0
        for result, observed_at in pending:
            rows += _write_channels(
                cursor, result["id"], result["providers"], result["regions"],
                result["labels"], observed_at, result.get("offers"),
            )
        conn.commit()
        started = time.time()
        checkpoint = conn.execute(f"PRAGMA wal_checkpoint({CHECKPOINT_MODE})").fetchone()
        fallback = False
        if checkpoint is not None and checkpoint[0]:
            # RESTART 需要所有读事务退出才能重置 WAL 写位置；线上有并发读时
            # 它会等到 busy_timeout 超时并一帧未复制，WAL 只会越堆越大。
            # 退化为 PASSIVE：不阻塞读请求，至少把已提交帧复制回主库。
            fallback = True
            checkpoint = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        logger.info(
            "channels-backfill chunk committed rows=%s checkpoint(busy,log,done)=%s%s in %.1fs",
            rows, tuple(checkpoint) if checkpoint is not None else None,
            " (fallback=PASSIVE)" if fallback else "", time.time() - started,
        )
        return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def _resolve_one(row, client, semaphore):
    async with semaphore:
        endpoint = f"/{'movie' if row['type'] == 'movie' else 'tv'}/{row['tmdb_id']}/watch/providers"
        payload = await fetch_tmdb(endpoint, {"language": "en-US"}, client=client)
    providers, regions, labels = _provider_availability(payload or {})
    offers = _provider_offers(payload or {})
    return {
        "id": row["id"],
        "providers": providers,
        "regions": regions,
        "labels": labels,
        "offers": offers,
    }


async def run(limit=0, concurrency=5, dry_run=False, newest_first=False,
              unverified_only=False, chunk_size=CHUNK_SIZE):
    await asyncio.to_thread(init_db)
    candidates = await asyncio.to_thread(
        _load_candidates, limit, newest_first, unverified_only
    )
    total = len(candidates)
    logger.info("channels-backfill candidates: %s", total)
    stats = {"total": total, "processed": 0, "rows": 0, "empty": 0, "failed": 0}
    if not total:
        return stats
    if not TMDB_API_KEY:
        raise RuntimeError("TMDB_API_KEY is required")

    semaphore = asyncio.Semaphore(max(1, concurrency))
    chunk_size = max(1, chunk_size)
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
        for start in range(0, total, chunk_size):
            chunk = candidates[start:start + chunk_size]
            results = await asyncio.gather(
                *(_resolve_one(row, client, semaphore) for row in chunk),
                return_exceptions=True,
            )
            pending = []
            for row, result in zip(chunk, results):
                stats["processed"] += 1
                if isinstance(result, Exception):
                    # 请求失败：不写库、不改动任何行，等待下轮
                    stats["failed"] += 1
                    logger.warning(
                        "channels-backfill failed id=%s tmdb=%s: %s",
                        row["id"], row["tmdb_id"], result,
                    )
                    continue
                if not result["providers"]:
                    stats["empty"] += 1
                if not dry_run:
                    # 成功核验（含空结果）：整批攒进一个事务写入
                    pending.append((result, _utc_now()))
            if pending:
                try:
                    stats["rows"] += await asyncio.to_thread(_save_chunk, pending)
                except Exception as exc:  # noqa: BLE001
                    # 整批回滚：这批条目未记录核验时间，下轮仍是候选；
                    # 不因单批锁竞争中止整轮长跑。
                    logger.warning(
                        "channels-backfill chunk write failed (rolled back, %s items): %s: %s",
                        len(pending), type(exc).__name__, exc,
                    )
            logger.info(
                "progress %s/%s rows=%s empty=%s failed=%s",
                min(start + chunk_size, total), total,
                stats["rows"], stats["empty"], stats["failed"],
            )
    return stats


def main():
    parser = argparse.ArgumentParser(description="Backfill watch channel labels/regions for stored titles")
    parser.add_argument("--limit", type=int, default=0, help="0 = all candidates")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--newest-first", action="store_true", help="优先回填最新上映的作品")
    parser.add_argument(
        "--unverified-only", action="store_true",
        help="只处理从未核验的条目（不把名额分给复查组），用于压降未核验存量",
    )
    parser.add_argument(
        "--chunk-size", type=int, default=CHUNK_SIZE,
        help=f"每个写事务的条目数（默认 {CHUNK_SIZE}）；慢速存储上可调小",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    stats = asyncio.run(run(
        limit=args.limit, concurrency=args.concurrency,
        dry_run=args.dry_run, newest_first=args.newest_first,
        unverified_only=args.unverified_only, chunk_size=args.chunk_size,
    ))
    logger.info("channels-backfill finished: %s", stats)


if __name__ == "__main__":
    main()
