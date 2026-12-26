#!/usr/bin/env python3
"""压缩 fx_rate 中长时间不变的报价数据。

同一 code 在同一自然日（Asia/Shanghai）内按 ts 排序，若连续记录的四个报价字段
(spot_bid, spot_ask, cash_bid, cash_ask) 完全相同，则视为一个不变区间。
对持续时长达到阈值的区间，仅保留首尾两条记录，删除中间记录。

注意：
- 按自然日切分不变区间，确保不会跨日删除中间日期的记录（兼容日 K 线与按日查询）。
- 指定 --start-date / --end-date 时，跨日期边界的不变区间会按边界截断后再计算持续时长。
- 删除中间记录会减少平稳时段的采样点数，可能影响基于等权样本的均值统计。
- 若表数据量很大，首次清理建议配合 --code 或日期范围分批执行。

用法:
    # 预览将被删除的数量（默认 dry-run，不修改数据库）
    python tools/optimize_fx.py

    # 只统计持续 60 分钟以上的不变区间
    python tools/optimize_fx.py --min-minutes 60

    # 实际删除并自动执行 VACUUM ANALYZE fx_rate
    python tools/optimize_fx.py --min-minutes 60 --apply
"""

import argparse
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv

load_dotenv()

DSN = os.getenv("DATABASE_URL", "").replace("+psycopg", "")
TZ_NAME = "Asia/Shanghai"
LOCAL_TZ = ZoneInfo(TZ_NAME)
TABLE = "fx_rate"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="删除 fx_rate 中同日长时间不变区间的中间记录，仅保留首尾。"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际执行删除；默认仅统计并打印将被删除的数量（dry-run）",
    )
    parser.add_argument(
        "--min-minutes",
        type=int,
        default=0,
        help="不变区间持续多少分钟以上才压缩，默认 0（所有连续 3 条及以上相同记录均压缩）",
    )
    parser.add_argument(
        "--code",
        default=None,
        help="仅处理指定币种，多个用逗号分隔，如 USD,JPY",
    )
    parser.add_argument(
        "--start-date",
        default=None,
        metavar="YYYYMMDD",
        help="仅处理该日期及之后的记录（按 Asia/Shanghai 计算）",
    )
    parser.add_argument(
        "--end-date",
        default=None,
        metavar="YYYYMMDD",
        help="仅处理该日期及之前的记录（按 Asia/Shanghai 计算）",
    )
    args = parser.parse_args()
    if args.min_minutes < 0:
        parser.error("--min-minutes 不能小于 0")
    return args


def parse_date(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y%m%d").replace(tzinfo=LOCAL_TZ)
    except ValueError as exc:
        raise SystemExit(f"日期格式错误: {value}，应为 YYYYMMDD") from exc


def build_params(args: argparse.Namespace) -> tuple[str, dict]:
    filters: list[str] = []
    params: dict = {
        "min_minutes": args.min_minutes,
        "tz_name": TZ_NAME,
    }

    if args.code is not None:
        codes = [c.strip().upper() for c in args.code.split(",") if c.strip()]
        if not codes:
            raise SystemExit("--code 不能为空")
        filters.append("code = ANY(%(codes)s)")
        params["codes"] = codes

    if args.start_date:
        params["start_dt"] = parse_date(args.start_date)
        filters.append("ts >= %(start_dt)s")

    if args.end_date:
        params["end_dt"] = parse_date(args.end_date) + timedelta(days=1)
        filters.append("ts < %(end_dt)s")

    if "start_dt" in params and "end_dt" in params:
        if params["start_dt"] >= params["end_dt"]:
            raise SystemExit("--start-date 不能晚于 --end-date")

    where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
    return where_sql, params


def build_candidate_cte(where_sql: str) -> str:
    # 按 (code, 自然日) 分组、ts 排序；相邻行四个报价字段全部相同则 new_run = 0。
    # 通过累加 new_run 给每个连续不变区间编号，再取该区间的首尾时间。
    return f"""
    WITH base AS (
        SELECT
            id,
            code,
            ts,
            (ts AT TIME ZONE %(tz_name)s)::date AS trade_date,
            spot_bid,
            spot_ask,
            cash_bid,
            cash_ask
        FROM {TABLE}
        {where_sql}
    ),
    ordered AS (
        SELECT
            id,
            code,
            trade_date,
            ts,
            CASE
                WHEN (
                    spot_bid, spot_ask, cash_bid, cash_ask
                ) IS NOT DISTINCT FROM (
                    LAG(spot_bid) OVER w,
                    LAG(spot_ask) OVER w,
                    LAG(cash_bid) OVER w,
                    LAG(cash_ask) OVER w
                ) THEN 0
                ELSE 1
            END AS new_run
        FROM base
        WINDOW w AS (PARTITION BY code, trade_date ORDER BY ts)
    ),
    grouped AS (
        SELECT
            id,
            code,
            trade_date,
            ts,
            SUM(new_run) OVER (
                PARTITION BY code, trade_date
                ORDER BY ts
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            ) AS run_id
        FROM ordered
    ),
    runs AS (
        SELECT
            id,
            ts,
            MIN(ts) OVER (PARTITION BY code, trade_date, run_id) AS run_start,
            MAX(ts) OVER (PARTITION BY code, trade_date, run_id) AS run_end
        FROM grouped
    ),
    candidates AS (
        SELECT id
        FROM runs
        WHERE ts > run_start
          AND ts < run_end
          AND run_end - run_start >= (
              %(min_minutes)s * INTERVAL '1 minute'
          )
    )
    """


def main() -> int:
    args = parse_args()
    if not DSN:
        raise SystemExit("DATABASE_URL is not set in .env")

    where_sql, params = build_params(args)
    cte = build_candidate_cte(where_sql)
    count_sql = f"{cte} SELECT COUNT(*) FROM candidates"
    delete_sql = (
        f"{cte} "
        f"DELETE FROM {TABLE} AS f "
        f"USING candidates AS c "
        f"WHERE f.id = c.id"
    )

    with psycopg.connect(DSN) as conn:
        if not args.apply:
            with conn.cursor() as cur:
                cur.execute(count_sql, params)
                row = cur.fetchone()
                count = row[0] if row else 0
            print(f"待删除记录数: {count}")
            print(
                "dry-run 模式，未修改数据库。"
                "如需实际删除并执行 VACUUM ANALYZE fx_rate，请追加 --apply。"
            )
            return 0

        with conn.cursor() as cur:
            cur.execute(delete_sql, params)
            deleted = cur.rowcount
        conn.commit()

        print(f"已删除记录数: {deleted}")
        if deleted == 0:
            print(f"无待删除记录，跳过 VACUUM ANALYZE {TABLE}。")
            return 0

        # VACUUM 不能在事务块内执行，提交后切换到 autocommit。
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"VACUUM ANALYZE {TABLE}")
        print(f"VACUUM ANALYZE {TABLE} 完成")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
