"""应用启动时的幂等数据库迁移。

Docker Compose 首次初始化只会在空数据卷上执行 ``db/init/*.sql``；
复用原有 ``pgdata`` 卷时这些脚本不会重跑。为了让
``docker compose up --build`` 沿用旧卷也能拿到自动编号修复，Web 进程
启动时执行与全新初始化同一份 canonical SQL
（``db/init/04_order_id_allocator.sql``）。

多 worker（gunicorn 2 workers）会同时启动，这里用**事务级** advisory lock
（``pg_advisory_xact_lock``，持有到 commit/rollback）把迁移完整串行化，
避免一个 worker 已放锁、另一个 worker 就开始并发改同一批系统目录元组
（PostgreSQL 可能报 ``tuple concurrently updated``）。SQL 本身全部幂等，
并对瞬时目录冲突做有限重试。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import psycopg2

logger = logging.getLogger("app.migrations")

# 固定的 bigint advisory lock key（任意不冲突常量即可）
MIGRATION_LOCK_KEY = 2026120501
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.3

MIGRATION_SQL_PATH = (
    Path(__file__).resolve().parent.parent
    / "db"
    / "init"
    / "04_order_id_allocator.sql"
)


def apply_startup_migrations(app) -> None:
    sql_path = MIGRATION_SQL_PATH
    if not sql_path.exists():
        logger.warning("迁移 SQL 不存在，跳过启动迁移：%s", sql_path)
        return

    sql = sql_path.read_text(encoding="utf-8")
    pool = app.extensions.get("pg_pool")
    if pool is None:
        logger.warning("数据库连接池尚未初始化，跳过启动迁移")
        return

    last_exc: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                # 事务级锁：随本事务 commit/rollback 自动释放，
                # 确保并发 worker 的迁移 DDL 端到端串行。
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
                cur.execute(sql)
            conn.commit()
            logger.info(
                "启动迁移已应用：%s（第 %d 次尝试成功）", sql_path.name, attempt
            )
            return
        except Exception as exc:  # noqa: BLE001 - 启动迁移需兜底重试后再失败
            last_exc = exc
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                "启动迁移第 %d/%d 次尝试失败：%s",
                attempt, MAX_ATTEMPTS, exc,
            )
            if attempt < MAX_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
        finally:
            try:
                if not conn.closed and conn.status != psycopg2.extensions.STATUS_READY:
                    conn.rollback()
            finally:
                pool.putconn(conn)

    logger.exception(
        "启动迁移在 %d 次尝试后仍失败：%s；release_orders 跳过待补录 ID 的"
        "自动编号修复未生效",
        MAX_ATTEMPTS, sql_path.name,
    )
    assert last_exc is not None
    raise last_exc
