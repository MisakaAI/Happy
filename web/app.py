#!/usr/bin/env python3
"""
天气、空气质量与资产行情 FastAPI 服务

启动:
    uvicorn web.app:app --reload
    python -m web.app

原有兼容路由:
    GET /weather            无参数 -> 返回 weather.html；带 date -> 数据
    GET /air                同上，对应 air_quality 表
    GET /weather/now        最新一条天气
    GET /air/now            最新一条空气质量
    GET /weather/today      当天（系统时区）全部天气
    GET /air/today          当天（系统时区）全部空气质量

    GET /fx                 外汇页面；带 date 参数时返回外汇数据
    GET /fund               基金页面；带 date 参数时返回基金净值
    GET /gold               黄金页面；带 date 参数时返回黄金价格
    GET /{fx,gold}/now      每个品种的最新一条行情
    GET /{fx,gold}/today    当天全部行情
    GET /fund/now           每只基金的最新净值
    GET /fund/today         当天公布的基金净值
    GET /fund/recent        最近若干天的基金净值

新增统计与历史查询路由:
    GET /assets/{filename}  静态资源（CSS/JS/久留美立绘）
    GET /meta/ranges        各表可用时间范围与记录数
    GET /weather/history    天气历史区间（支持自动降采样与区间统计）
    GET /air/history        空气质量历史区间（支持自动降采样与区间统计）
    GET /fx/overview        全部币种最新牌价 + 较上交易日收盘涨跌 + 点差
    GET /fx/history         外汇历史区间（支持单币种统计与多币种对比）
    GET /fx/daily           外汇日 K 线（OHLC）
    GET /gold/overview      全部贵金属最新价 + 基准/持仓盈亏对比（可选本地配置）
    GET /gold/history       贵金属历史区间（支持自动降采样与区间统计）
    GET /gold/daily         贵金属日 K 线（OHLC）
    GET /fund/overview      全部基金最新净值 + 日涨跌/近7/30/90日/YTD收益
    GET /fund/history       基金历史区间（支持单基金最大回撤统计与多基金对比）
    GET /fund/daily         基金日 K 线（OHLC）
"""

import json
import os
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import date as date_type
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from queue import Empty, Full, LifoQueue
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse

load_dotenv()

DSN = os.getenv("DATABASE_URL", "").replace("+psycopg", "")
BASE_DIR = Path(__file__).parent
ASSETS_DIR = BASE_DIR / "assets"
HTML_PATHS = {
    "weather": BASE_DIR / "weather.html",
    "fx": BASE_DIR / "fx.html",
    "fund": BASE_DIR / "fund.html",
    "gold": BASE_DIR / "gold.html",
}

ASSET_WHITELIST: dict[str, tuple[Path, str]] = {
    "Fukuga_Kurumi.webp": (BASE_DIR / "Fukuga_Kurumi.webp", "public, max-age=86400"),
    "Fukuga_Kurumi_losscut.webp": (
        BASE_DIR / "Fukuga_Kurumi_losscut.webp",
        "public, max-age=86400",
    ),
    "theme.css": (ASSETS_DIR / "theme.css", "public, max-age=300"),
    "common.js": (ASSETS_DIR / "common.js", "public, max-age=300"),
}

# 本地持仓配置文件（已加入 .gitignore，文件或对应节点不存在时自动隐藏持仓盈亏模块）
HOLDINGS_PATH = BASE_DIR / "holdings.json"


def _load_holdings() -> dict:
    """读取本地持仓配置 {gold: {...}, fund: {...}}，文件不存在或无效时返回空字典。"""
    if not HOLDINGS_PATH.is_file():
        return {}
    try:
        data = json.loads(HOLDINGS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_gold_holdings() -> dict[str, dict]:
    """从 holdings.json 读取贵金属持仓 {code: {grams, cost}}。"""
    raw = _load_holdings().get("gold")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for key, item in raw.items():
        if not isinstance(item, dict):
            continue
        try:
            grams = float(item["grams"])
            cost = float(item["cost"])
            if grams > 0 and cost > 0:
                out[str(key).strip().upper()] = {"grams": grams, "cost": cost}
        except (ValueError, KeyError, TypeError):
            continue
    return out


def _match_gold_holding(holdings: dict[str, dict], code: str) -> dict | None:
    return holdings.get(code.strip().upper())


def _gold_holding_qty(grams: float, code: str) -> float:
    """将持仓克数换算为品种报价单位数量（AGTD 为元/千克，其余为元/克）。"""
    return grams / 1000.0 if code.strip().upper() == "AGTD" else grams


def _load_fund_holdings() -> dict[str, dict]:
    """从 holdings.json 读取基金持仓 {code_or_keyword: {shares, cost}}。"""
    raw = _load_holdings().get("fund")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for key, item in raw.items():
        if not isinstance(item, dict):
            continue
        try:
            shares = float(item["shares"])
            cost = float(item["cost"])
            if shares > 0 and cost > 0:
                out[str(key).strip()] = {"shares": shares, "cost": cost}
        except (ValueError, KeyError, TypeError):
            continue
    return out


def _match_fund_holding(
    holdings: dict[str, dict], code: str, name: str | None
) -> dict | None:
    if code in holdings:
        return holdings[code]
    if name:
        matches = [
            (key, val)
            for key, val in holdings.items()
            if not key.isdigit() and key in name
        ]
        if len(matches) == 1:
            return matches[0][1]
        if len(matches) > 1:
            matches.sort(key=lambda item: len(item[0]), reverse=True)
            if len(matches[0][0]) > len(matches[1][0]):
                return matches[0][1]
    return None


def _resolve_fund_holdings_map(
    holdings: dict[str, dict], rows: list[dict]
) -> dict[str, dict]:
    """为基金列表分配持仓：精确 code 优先；关键字仅在唯一命中一只未匹配基金时生效。"""
    assigned: dict[str, dict] = {}
    used_keys: set[str] = set()
    for r in rows:
        code = str(r.get("code") or "")
        if code and code in holdings:
            assigned[code] = holdings[code]
            used_keys.add(code)

    keyword_candidates: dict[str, list[str]] = {}
    for key in holdings:
        if key in used_keys or key.isdigit():
            continue
        matched_codes = [
            str(r.get("code") or "")
            for r in rows
            if str(r.get("code") or "") not in assigned
            and r.get("name")
            and key in str(r["name"])
        ]
        if len(matched_codes) == 1:
            keyword_candidates.setdefault(matched_codes[0], []).append(key)

    for code, keys in keyword_candidates.items():
        if len(keys) == 1:
            assigned[code] = holdings[keys[0]]
        else:
            keys.sort(key=len, reverse=True)
            if len(keys[0]) > len(keys[1]):
                assigned[code] = holdings[keys[0]]
    return assigned


# 统一时区配置：Python 与 PostgreSQL 共用同一 IANA 时区，避免跨时区部署出现偏差
TZ_NAME = os.getenv("TZ") or "Asia/Shanghai"
try:
    LOCAL_TZ = ZoneInfo(TZ_NAME)
except ZoneInfoNotFoundError:
    TZ_NAME = "Asia/Shanghai"
    LOCAL_TZ = ZoneInfo(TZ_NAME)


class _SimpleConnectionPool:
    """轻量级线程安全 psycopg 连接池（用于只读查询，避免每次请求重复建连）。"""

    def __init__(self, max_size: int = 8) -> None:
        self._pool: LifoQueue[psycopg.Connection] = LifoQueue(maxsize=max_size)

    def _new_conn(self) -> psycopg.Connection:
        _check_dsn()
        return psycopg.connect(DSN, autocommit=True)

    @contextmanager
    def connection(self):
        conn: psycopg.Connection | None = None
        while True:
            try:
                candidate = self._pool.get_nowait()
            except Empty:
                break
            if not candidate.closed and not candidate.broken:
                conn = candidate
                break
            with suppress(Exception):
                candidate.close()
        if conn is None:
            conn = self._new_conn()
        try:
            yield conn
        except psycopg.OperationalError:
            with suppress(Exception):
                conn.close()
            raise
        else:
            if conn.closed or conn.broken:
                with suppress(Exception):
                    conn.close()
            else:
                try:
                    self._pool.put_nowait(conn)
                except Full:
                    conn.close()

    def close_all(self) -> None:
        while True:
            try:
                conn = self._pool.get_nowait()
            except Empty:
                break
            with suppress(Exception):
                conn.close()


_DB_POOL = _SimpleConnectionPool(max_size=8)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        yield
    finally:
        _DB_POOL.close_all()


app = FastAPI(title="Happy Data API", lifespan=_lifespan)

# 表名 -> (表名, 时间列)；weather 按观测时间，air_quality 按入库时间
TABLES = {
    "weather": ("weather", "obs_time"),
    "air": ("air_quality", "created_at"),
}

# 行情类型 -> (表名, 时间列)
MARKET_TABLES = {
    "fx": ("fx_rate", "ts"),
    "gold": ("gold", "ts"),
}


# --- 工具函数 ---


def _check_dsn() -> None:
    if not DSN:
        raise HTTPException(500, "DATABASE_URL 未配置")


def _parse_date(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y%m%d").replace(tzinfo=LOCAL_TZ)
    except ValueError:
        raise HTTPException(400, f"date 格式错误: {value}，应为 YYYYMMDD") from None


def _parse_hhmm(value: str):
    try:
        return datetime.strptime(value, "%H%M").time()
    except ValueError:
        raise HTTPException(400, f"时间格式错误: {value}，应为 HHMM") from None


def _serialize(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = v.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(v, date_type):
            out[k] = v.isoformat()
        elif isinstance(v, Decimal):
            out[k] = float(v)
        else:
            out[k] = v
    return out


def _at(day: datetime, hhmm: str) -> datetime:
    return datetime.combine(day.date(), _parse_hhmm(hhmm), tzinfo=LOCAL_TZ)


def _today_start() -> datetime:
    return datetime.now(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)


def _resolve_ts_window(
    days: int | None,
    start_date: str | None,
    end_date: str | None,
    default_days: int = 1,
) -> tuple[datetime | None, datetime, int]:
    """解析时间窗口，返回 (start_dt_or_none, end_dt_exclusive, span_days)。"""
    if start_date or end_date:
        if not start_date or not end_date:
            raise HTTPException(400, "start_date 与 end_date 必须同时提供，格式 YYYYMMDD")
        lo = _parse_date(start_date)
        hi = _parse_date(end_date) + timedelta(days=1)
        if hi <= lo:
            raise HTTPException(400, "end_date 不能早于 start_date")
        span = max(1, (hi - lo).days)
        return lo, hi, span

    d = default_days if days is None else days
    end_dt = _today_start() + timedelta(days=1)
    if d == 0:
        return None, end_dt, 3650
    start_dt = end_dt - timedelta(days=d)
    return start_dt, end_dt, d


def _resolve_date_window(
    days: int | None,
    start_date: str | None,
    end_date: str | None,
    default_days: int = 180,
) -> tuple[date_type | None, date_type]:
    """解析日期窗口（用于 fund_nav），返回 (start_date_or_none, end_date_exclusive)。"""
    if start_date or end_date:
        if not start_date or not end_date:
            raise HTTPException(400, "start_date 与 end_date 必须同时提供，格式 YYYYMMDD")
        lo = _parse_date(start_date).date()
        hi = _parse_date(end_date).date() + timedelta(days=1)
        if hi <= lo:
            raise HTTPException(400, "end_date 不能早于 start_date")
        return lo, hi

    d = default_days if days is None else days
    end_d = datetime.now(LOCAL_TZ).date() + timedelta(days=1)
    if d == 0:
        return None, end_d
    return end_d - timedelta(days=d), end_d


def _round_opt(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _pct_change(current: float | None, base: float | None) -> float | None:
    if current is None or base is None or base == 0:
        return None
    return round((current - base) / base * 100, 4)


def _bucket_seconds_for_market(span_days: int) -> int:
    if span_days <= 1:
        return 0
    if span_days <= 3:
        return 300  # 5 分钟
    if span_days <= 7:
        return 900  # 15 分钟
    if span_days <= 30:
        return 3600  # 1 小时
    if span_days <= 90:
        return 14400  # 4 小时
    return 86400  # 1 天


def _bucket_seconds_for_weather(span_days: int) -> int:
    if span_days <= 3:
        return 0
    if span_days <= 14:
        return 3600  # 1 小时
    if span_days <= 60:
        return 10800  # 3 小时
    return 86400  # 1 天


def _local_bucket_expr(ts_col: str, bucket: int) -> tuple[str, tuple]:
    """生成按 TZ_NAME 本地时间对齐的 PostgreSQL 分桶表达式及参数。"""
    if bucket >= 86400:
        return (
            f"date_trunc('day', {ts_col} AT TIME ZONE %s) AT TIME ZONE %s",
            (TZ_NAME, TZ_NAME),
        )
    return (
        f"(timestamp 'epoch' + (FLOOR(EXTRACT(EPOCH FROM ({ts_col} AT TIME ZONE %s)) / %s) * %s) * INTERVAL '1 second') AT TIME ZONE %s",
        (TZ_NAME, bucket, bucket, TZ_NAME),
    )


def _exec_fetch_all(
    conn: psycopg.Connection, query: str, params: tuple = ()
) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(query, params)
        cols = [d[0] for d in cur.description]
        return [_serialize(dict(zip(cols, row, strict=True))) for row in cur.fetchall()]


def _fetch_all(
    query: str, params: tuple = (), conn: psycopg.Connection | None = None
) -> list[dict]:
    """执行固定 SQL 并返回可 JSON 序列化的字典列表。"""
    if conn is not None:
        return _exec_fetch_all(conn, query, params)
    with _DB_POOL.connection() as pooled_conn:
        return _exec_fetch_all(pooled_conn, query, params)


def _fetch_one(
    query: str, params: tuple = (), conn: psycopg.Connection | None = None
) -> dict | None:
    rows = _fetch_all(query, params, conn=conn)
    return rows[0] if rows else None


# --- 原有底层查询函数 ---


def _query_range(table: str, ts_col: str, start: datetime, end: datetime) -> list[dict]:
    return _fetch_all(
        f"SELECT * FROM {table} "
        f"WHERE {ts_col} >= %s AND {ts_col} < %s ORDER BY {ts_col}",
        (start, end),
    )


def _query_latest(table: str, ts_col: str) -> dict | None:
    return _fetch_one(f"SELECT * FROM {table} ORDER BY {ts_col} DESC LIMIT 1")


def _query_closest(
    table: str,
    ts_col: str,
    target: datetime,
    day_start: datetime,
    day_end: datetime,
) -> dict | None:
    return _fetch_one(
        f"SELECT * FROM {table} "
        f"WHERE {ts_col} >= %s AND {ts_col} < %s "
        f"ORDER BY ABS(EXTRACT(EPOCH FROM ({ts_col} - %s))) ASC LIMIT 1",
        (day_start, day_end, target),
    )


def _market_range(
    kind: str, start: datetime, end: datetime, code: str | None = None
) -> list[dict]:
    table, ts_col = MARKET_TABLES[kind]
    code_sql = " AND code = %s" if code else ""
    params = (start, end, code) if code else (start, end)
    return _fetch_all(
        f"SELECT * FROM {table} "
        f"WHERE {ts_col} >= %s AND {ts_col} < %s{code_sql} "
        f"ORDER BY {ts_col}, code",
        params,
    )


def _market_latest(kind: str, code: str | None = None) -> dict | list[dict] | None:
    table, ts_col = MARKET_TABLES[kind]
    if code:
        return _fetch_one(
            f"SELECT * FROM {table} WHERE code = %s ORDER BY {ts_col} DESC LIMIT 1",
            (code,),
        )

    return _fetch_all(
        "WITH RECURSIVE codes AS ("
        f"(SELECT code FROM {table} ORDER BY code LIMIT 1) "
        "UNION ALL "
        f"SELECT (SELECT code FROM {table} WHERE code > c.code ORDER BY code LIMIT 1) "
        "FROM codes c WHERE c.code IS NOT NULL"
        "), latest AS ("
        "SELECT l.* FROM codes c "
        "CROSS JOIN LATERAL ("
        f"SELECT * FROM {table} WHERE code = c.code ORDER BY {ts_col} DESC LIMIT 1"
        ") l WHERE c.code IS NOT NULL"
        ") SELECT * FROM latest ORDER BY code"
    )


def _market_closest(
    kind: str,
    target: datetime,
    day_start: datetime,
    day_end: datetime,
    code: str | None = None,
) -> dict | list[dict] | None:
    table, ts_col = MARKET_TABLES[kind]
    if code:
        return _fetch_one(
            f"SELECT * FROM {table} "
            f"WHERE code = %s AND {ts_col} >= %s AND {ts_col} < %s "
            f"ORDER BY ABS(EXTRACT(EPOCH FROM ({ts_col} - %s))) ASC LIMIT 1",
            (code, day_start, day_end, target),
        )

    return _fetch_all(
        f"SELECT * FROM ("
        f"SELECT DISTINCT ON (code) * FROM {table} "
        f"WHERE {ts_col} >= %s AND {ts_col} < %s "
        f"ORDER BY code, ABS(EXTRACT(EPOCH FROM ({ts_col} - %s))) ASC"
        f") AS closest ORDER BY code",
        (day_start, day_end, target),
    )


def _market_by_date(
    kind: str,
    date: str,
    start: str | None,
    end: str | None,
    t: str | None,
    code: str | None,
) -> dict | list | None:
    day = _parse_date(date)
    day_end = day + timedelta(days=1)
    if t is not None:
        return _market_closest(kind, _at(day, t), day, day_end, code)

    if start is not None or end is not None:
        if start is None or end is None:
            raise HTTPException(400, "start 与 end 必须同时提供，格式 HHMM")
        lo = _at(day, start)
        hi = _at(day, end) + timedelta(minutes=1)
        return _market_range(kind, lo, hi, code)

    return _market_range(kind, day, day_end, code)


FUND_SELECT = """
SELECT f.code, f.name, f.manager, n.nav_date, n.net_value
FROM fund_nav AS n
JOIN fund AS f ON f.id = n.fund_id
"""


def _fund_range(
    start: date_type, end: date_type, code: str | None = None
) -> list[dict]:
    code_sql = " AND f.code = %s" if code else ""
    params = (start, end, code) if code else (start, end)
    return _fetch_all(
        FUND_SELECT
        + f"WHERE n.nav_date >= %s AND n.nav_date < %s{code_sql} "
        + "ORDER BY n.nav_date, f.code",
        params,
    )


def _fund_latest(code: str | None = None) -> dict | list[dict] | None:
    if code:
        return _fetch_one(
            FUND_SELECT + "WHERE f.code = %s ORDER BY n.nav_date DESC LIMIT 1",
            (code,),
        )

    return _fetch_all(
        "SELECT * FROM ("
        "SELECT DISTINCT ON (f.code) f.code, f.name, f.manager, "
        "n.nav_date, n.net_value "
        "FROM fund_nav AS n JOIN fund AS f ON f.id = n.fund_id "
        "ORDER BY f.code, n.nav_date DESC"
        ") AS latest ORDER BY code"
    )


def _by_date(
    table: str,
    ts_col: str,
    date: str,
    start: str | None,
    end: str | None,
    t: str | None,
) -> dict | list | None:
    day = _parse_date(date)
    day_end = day + timedelta(days=1)

    if t is not None:
        return _query_closest(table, ts_col, _at(day, t), day, day_end)

    if start is not None or end is not None:
        if start is None or end is None:
            raise HTTPException(400, "start 与 end 必须同时提供，格式 HHMM")
        lo = _at(day, start)
        hi = _at(day, end) + timedelta(minutes=1)
        return _query_range(table, ts_col, lo, hi)

    return _query_range(table, ts_col, day, day_end)


# --- 静态资源与元数据路由 ---


@app.get("/")
def root():
    return RedirectResponse(url="/weather")


@app.get("/assets/{filename}")
def get_asset(filename: str):
    item = ASSET_WHITELIST.get(filename)
    if not item:
        raise HTTPException(404, "资源不存在")
    path, cache_control = item
    if not path.is_file():
        raise HTTPException(404, "资源文件缺失")
    return FileResponse(path, headers={"Cache-Control": cache_control})


@app.get("/meta/ranges")
def meta_ranges():
    """返回各数据表的最早/最新时间与总记录数（复用单连接执行）。"""
    specs = [
        ("weather", "weather", "obs_time"),
        ("air", "air_quality", "created_at"),
        ("fx", "fx_rate", "ts"),
        ("gold", "gold", "ts"),
        ("fund", "fund_nav", "nav_date"),
    ]
    result = {}
    with _DB_POOL.connection() as conn:
        for key, table, col in specs:
            row = _fetch_one(
                f"SELECT COUNT(*) AS count, MIN({col}) AS min_ts, MAX({col}) AS max_ts "
                f"FROM {table}",
                conn=conn,
            )
            result[key] = row or {"count": 0, "min_ts": None, "max_ts": None}
    return result


# --- 天气与空气质量 ---


def _serve(
    kind: str, date: str | None, start: str | None, end: str | None, t: str | None
):
    if date is None:
        return FileResponse(HTML_PATHS["weather"])
    table, ts_col = TABLES[kind]
    return _by_date(table, ts_col, date, start, end, t)


@app.get("/weather")
def weather(
    date: str | None = Query(default=None, description="YYYYMMDD"),
    start: str | None = Query(default=None, description="HHMM"),
    end: str | None = Query(default=None, description="HHMM"),
    time: str | None = Query(default=None, description="HHMM"),
):
    return _serve("weather", date, start, end, time)


@app.get("/air")
def air(
    date: str | None = Query(default=None, description="YYYYMMDD"),
    start: str | None = Query(default=None, description="HHMM"),
    end: str | None = Query(default=None, description="HHMM"),
    time: str | None = Query(default=None, description="HHMM"),
):
    return _serve("air", date, start, end, time)


@app.get("/weather/now")
def weather_now():
    return _query_latest(*TABLES["weather"])


@app.get("/air/now")
def air_now():
    return _query_latest(*TABLES["air"])


@app.get("/weather/today")
def weather_today():
    day = _today_start()
    return _query_range(*TABLES["weather"], day, day + timedelta(days=1))


@app.get("/air/today")
def air_today():
    day = _today_start()
    return _query_range(*TABLES["air"], day, day + timedelta(days=1))


@app.get("/weather/history")
def weather_history(
    days: int | None = Query(default=None, ge=0, le=3650),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    start_dt, end_dt, span_days = _resolve_ts_window(days, start_date, end_date, 1)
    where_sql = "obs_time < %s" if start_dt is None else "obs_time >= %s AND obs_time < %s"
    params = (end_dt,) if start_dt is None else (start_dt, end_dt)

    bucket = _bucket_seconds_for_weather(span_days)
    with _DB_POOL.connection() as conn:
        if bucket == 0:
            items = _fetch_all(
                f"SELECT obs_time, temp, feels_like, weather_text, icon, "
                f"wind_dir, wind_scale, wind_speed, humidity, precip, pressure, vis, cloud, dew "
                f"FROM weather WHERE {where_sql} ORDER BY obs_time",
                params,
                conn=conn,
            )
        else:
            bucket_sql, bucket_params = _local_bucket_expr("obs_time", bucket)
            items = _fetch_all(
                f"SELECT "
                f"{bucket_sql} AS obs_time, "
                f"ROUND(AVG(temp)::numeric, 1) AS temp, "
                f"ROUND(AVG(feels_like)::numeric, 1) AS feels_like, "
                f"ROUND(AVG(humidity)::numeric, 1) AS humidity, "
                f"ROUND(SUM(precip)::numeric, 2) AS precip, "
                f"ROUND(AVG(pressure)::numeric, 1) AS pressure, "
                f"ROUND(AVG(wind_speed)::numeric, 1) AS wind_speed, "
                f"ROUND(AVG(vis)::numeric, 1) AS vis, "
                f"ROUND(AVG(cloud)::numeric, 1) AS cloud, "
                f"ROUND(AVG(dew)::numeric, 1) AS dew "
                f"FROM weather WHERE {where_sql} "
                f"GROUP BY 1 ORDER BY 1",
                (*bucket_params, *params),
                conn=conn,
            )

        summary = _fetch_one(
            f"SELECT "
            f"COUNT(*) AS count, "
            f"MIN(temp) AS min_temp, "
            f"MAX(temp) AS max_temp, "
            f"ROUND(AVG(temp)::numeric, 1) AS avg_temp, "
            f"ROUND(AVG(humidity)::numeric, 1) AS avg_humidity, "
            f"ROUND(SUM(precip)::numeric, 2) AS total_precip, "
            f"MAX(wind_speed) AS max_wind_speed, "
            f"ROUND(AVG(pressure)::numeric, 1) AS avg_pressure "
            f"FROM weather WHERE {where_sql}",
            params,
            conn=conn,
        )
    return {"bucket_seconds": bucket, "items": items, "summary": summary}


@app.get("/air/history")
def air_history(
    days: int | None = Query(default=None, ge=0, le=3650),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    start_dt, end_dt, span_days = _resolve_ts_window(days, start_date, end_date, 1)
    where_sql = (
        "created_at < %s" if start_dt is None else "created_at >= %s AND created_at < %s"
    )
    params = (end_dt,) if start_dt is None else (start_dt, end_dt)

    bucket = _bucket_seconds_for_weather(span_days)
    with _DB_POOL.connection() as conn:
        if bucket == 0:
            items = _fetch_all(
                f"SELECT created_at, aqi, aqi_level, pm25, pm10, no2, o3, so2, co, "
                f"stations, primary_pollutant "
                f"FROM air_quality WHERE {where_sql} ORDER BY created_at",
                params,
                conn=conn,
            )
        else:
            bucket_sql, bucket_params = _local_bucket_expr("created_at", bucket)
            items = _fetch_all(
                f"SELECT "
                f"{bucket_sql} AS created_at, "
                f"ROUND(AVG(aqi)::numeric, 1) AS aqi, "
                f"ROUND(AVG(pm25)::numeric, 1) AS pm25, "
                f"ROUND(AVG(pm10)::numeric, 1) AS pm10, "
                f"ROUND(AVG(no2)::numeric, 1) AS no2, "
                f"ROUND(AVG(o3)::numeric, 1) AS o3, "
                f"ROUND(AVG(so2)::numeric, 1) AS so2, "
                f"ROUND(AVG(co)::numeric, 2) AS co "
                f"FROM air_quality WHERE {where_sql} "
                f"GROUP BY 1 ORDER BY 1",
                (*bucket_params, *params),
                conn=conn,
            )

        summary = _fetch_one(
            f"SELECT "
            f"COUNT(*) AS count, "
            f"ROUND(AVG(aqi)::numeric, 1) AS avg_aqi, "
            f"MAX(aqi) AS max_aqi, "
            f"MIN(aqi) AS min_aqi, "
            f"ROUND(AVG(pm25)::numeric, 1) AS avg_pm25, "
            f"ROUND(AVG(pm10)::numeric, 1) AS avg_pm10, "
            f"ROUND(AVG(CASE WHEN aqi <= 100 THEN 100.0 ELSE 0.0 END) "
            f"FILTER (WHERE aqi IS NOT NULL)::numeric, 1) AS good_ratio, "
            f"MODE() WITHIN GROUP (ORDER BY primary_pollutant) "
            f"FILTER (WHERE primary_pollutant IS NOT NULL AND primary_pollutant <> '') "
            f"AS dominant_pollutant "
            f"FROM air_quality WHERE {where_sql}",
            params,
            conn=conn,
        )
    return {"bucket_seconds": bucket, "items": items, "summary": summary}


# --- 外汇与黄金 ---


def _serve_market(
    kind: str,
    date: str | None,
    start: str | None,
    end: str | None,
    t: str | None,
    code: str | None,
):
    if date is None:
        return FileResponse(HTML_PATHS[kind])
    return _market_by_date(kind, date, start, end, t, code)


@app.get("/fx")
def fx(
    date: str | None = Query(default=None, description="YYYYMMDD"),
    start: str | None = Query(default=None, description="HHMM"),
    end: str | None = Query(default=None, description="HHMM"),
    time: str | None = Query(default=None, description="HHMM"),
    code: str | None = Query(default=None, description="币种代码，如 USD"),
):
    return _serve_market("fx", date, start, end, time, code)


@app.get("/gold")
def gold(
    date: str | None = Query(default=None, description="YYYYMMDD"),
    start: str | None = Query(default=None, description="HHMM"),
    end: str | None = Query(default=None, description="HHMM"),
    time: str | None = Query(default=None, description="HHMM"),
    code: str | None = Query(default=None, description="黄金品种代码，如 AUTD"),
):
    return _serve_market("gold", date, start, end, time, code)


@app.get("/fx/now")
def fx_now(code: str | None = Query(default=None)):
    return _market_latest("fx", code)


@app.get("/gold/now")
def gold_now(code: str | None = Query(default=None)):
    return _market_latest("gold", code)


@app.get("/fx/today")
def fx_today(code: str | None = Query(default=None)):
    day = _today_start()
    return _market_range("fx", day, day + timedelta(days=1), code)


@app.get("/gold/today")
def gold_today(code: str | None = Query(default=None)):
    day = _today_start()
    return _market_range("gold", day, day + timedelta(days=1), code)


@app.get("/fx/overview")
def fx_overview():
    """全部币种最新牌价，附带上一交易日收盘价、涨跌幅与点差。"""
    rows = _fetch_all(
        """
        WITH RECURSIVE codes AS (
            (SELECT code FROM fx_rate ORDER BY code LIMIT 1)
            UNION ALL
            SELECT (SELECT code FROM fx_rate WHERE code > c.code ORDER BY code LIMIT 1)
            FROM codes c WHERE c.code IS NOT NULL
        ),
        latest AS (
            SELECT l.code, l.name, l.spot_bid, l.spot_ask, l.cash_bid, l.cash_ask, l.ts,
                date_trunc('day', l.ts AT TIME ZONE %s) AT TIME ZONE %s AS day_start
            FROM codes c
            CROSS JOIN LATERAL (
                SELECT code, name, spot_bid, spot_ask, cash_bid, cash_ask, ts
                FROM fx_rate
                WHERE code = c.code
                ORDER BY ts DESC
                LIMIT 1
            ) l
            WHERE c.code IS NOT NULL
        )
        SELECT
            l.code, l.name, l.spot_bid, l.spot_ask, l.cash_bid, l.cash_ask, l.ts,
            p.spot_ask AS prev_close,
            p.spot_bid AS prev_spot_bid,
            p.ts AS prev_close_ts
        FROM latest l
        LEFT JOIN LATERAL (
            SELECT spot_ask, spot_bid, ts
            FROM fx_rate f
            WHERE f.code = l.code
              AND f.ts < l.day_start
            ORDER BY f.ts DESC
            LIMIT 1
        ) p ON TRUE
        ORDER BY l.code
        """,
        (TZ_NAME, TZ_NAME),
    )
    for r in rows:
        ask = r.get("spot_ask")
        bid = r.get("spot_bid")
        prev = r.get("prev_close")
        r["spread"] = _round_opt(ask - bid, 4) if ask is not None and bid is not None else None
        r["change"] = _round_opt(ask - prev, 4) if ask is not None and prev is not None else None
        r["change_pct"] = _pct_change(ask, prev)
    return rows


def _summarize_fx_items(items: list[dict]) -> dict:
    asks = [r["spot_ask"] for r in items if r.get("spot_ask") is not None]
    if not items or not asks:
        return {
            "count": len(items),
            "open": None,
            "close": None,
            "high": None,
            "low": None,
            "avg": None,
            "change": None,
            "change_pct": None,
            "latest_spread": None,
        }
    first, last = asks[0], asks[-1]
    last_row = items[-1]
    spread = (
        _round_opt(last_row["spot_ask"] - last_row["spot_bid"], 4)
        if last_row.get("spot_ask") is not None and last_row.get("spot_bid") is not None
        else None
    )
    return {
        "count": len(items),
        "open": _round_opt(first, 4),
        "close": _round_opt(last, 4),
        "high": _round_opt(max(asks), 4),
        "low": _round_opt(min(asks), 4),
        "avg": _round_opt(sum(asks) / len(asks), 4),
        "change": _round_opt(last - first, 4),
        "change_pct": _pct_change(last, first),
        "latest_spread": spread,
    }


@app.get("/fx/history")
def fx_history(
    code: str = Query(default="USD", description="币种代码，多个用逗号分隔"),
    days: int | None = Query(default=None, ge=0, le=3650),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    codes = [c.strip() for c in code.split(",") if c.strip()]
    if not codes:
        raise HTTPException(400, "code 不能为空")

    start_dt, end_dt, span_days = _resolve_ts_window(days, start_date, end_date, 1)
    where_sql = "code = ANY(%s) AND ts < %s" if start_dt is None else "code = ANY(%s) AND ts >= %s AND ts < %s"
    params = (codes, end_dt) if start_dt is None else (codes, start_dt, end_dt)

    bucket = _bucket_seconds_for_market(span_days)
    if bucket == 0:
        rows = _fetch_all(
            f"SELECT code, name, spot_bid, spot_ask, cash_bid, cash_ask, ts "
            f"FROM fx_rate WHERE {where_sql} ORDER BY ts, code",
            params,
        )
    else:
        bucket_sql, bucket_params = _local_bucket_expr("ts", bucket)
        rows = _fetch_all(
            f"SELECT "
            f"code, MAX(name) AS name, "
            f"{bucket_sql} AS ts, "
            f"ROUND(AVG(spot_bid)::numeric, 4) AS spot_bid, "
            f"ROUND(AVG(spot_ask)::numeric, 4) AS spot_ask, "
            f"ROUND(AVG(cash_bid)::numeric, 4) AS cash_bid, "
            f"ROUND(AVG(cash_ask)::numeric, 4) AS cash_ask "
            f"FROM fx_rate WHERE {where_sql} "
            f"GROUP BY code, 3 ORDER BY 3, code",
            (*bucket_params, *params),
        )

    if len(codes) == 1:
        return {
            "code": codes[0],
            "bucket_seconds": bucket,
            "items": rows,
            "summary": _summarize_fx_items(rows),
        }

    grouped: dict[str, list[dict]] = {c: [] for c in codes}
    for r in rows:
        grouped.setdefault(r["code"], []).append(r)
    return {
        "codes": codes,
        "bucket_seconds": bucket,
        "series": grouped,
        "summaries": {c: _summarize_fx_items(grouped.get(c, [])) for c in codes},
    }


@app.get("/fx/daily")
def fx_daily(
    code: str = Query(default="USD", description="币种代码"),
    days: int | None = Query(default=None, ge=0, le=3650),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    """按交易日聚合外汇现汇卖出价 OHLC 日 K 线数据。"""
    start_dt, end_dt, _ = _resolve_ts_window(days, start_date, end_date, 90)
    where_sql = (
        "code = %s AND ts < %s"
        if start_dt is None
        else "code = %s AND ts >= %s AND ts < %s"
    )
    params = (
        (TZ_NAME, code, end_dt)
        if start_dt is None
        else (TZ_NAME, code, start_dt, end_dt)
    )

    items = _fetch_all(
        f"""
        WITH base AS (
            SELECT
                (ts AT TIME ZONE %s)::date AS trade_date,
                spot_ask,
                ts
            FROM fx_rate
            WHERE {where_sql}
        ),
        ordered AS (
            SELECT
                trade_date,
                spot_ask,
                FIRST_VALUE(spot_ask) OVER (
                    PARTITION BY trade_date ORDER BY ts ASC
                ) AS open_price,
                FIRST_VALUE(spot_ask) OVER (
                    PARTITION BY trade_date ORDER BY ts DESC
                ) AS close_price
            FROM base
        )
        SELECT
            trade_date,
            MIN(open_price) AS open,
            MAX(spot_ask) AS high,
            MIN(spot_ask) AS low,
            MIN(close_price) AS close,
            ROUND(AVG(spot_ask)::numeric, 4) AS avg,
            COUNT(*) AS ticks
        FROM ordered
        GROUP BY trade_date
        ORDER BY trade_date ASC
        """,
        params,
    )
    prev_close = None
    for row in items:
        c = row.get("close")
        row["change"] = (
            _round_opt(c - prev_close, 4)
            if prev_close is not None and c is not None
            else None
        )
        row["change_pct"] = _pct_change(c, prev_close)
        prev_close = c
    return {"code": code, "items": items}


@app.get("/gold/overview")
def gold_overview():
    """全部贵金属最新价，附带上一交易日收盘价、当日高低价与基准价对比。"""
    rows = _fetch_all(
        """
        WITH RECURSIVE codes AS (
            (SELECT code FROM gold ORDER BY code LIMIT 1)
            UNION ALL
            SELECT (SELECT code FROM gold WHERE code > c.code ORDER BY code LIMIT 1)
            FROM codes c WHERE c.code IS NOT NULL
        ),
        latest AS (
            SELECT l.code, l.price, l.ts,
                date_trunc('day', l.ts AT TIME ZONE %s) AT TIME ZONE %s AS day_start,
                (date_trunc('day', l.ts AT TIME ZONE %s) + INTERVAL '1 day') AT TIME ZONE %s AS day_end
            FROM codes c
            CROSS JOIN LATERAL (
                SELECT code, price, ts
                FROM gold
                WHERE code = c.code
                ORDER BY ts DESC
                LIMIT 1
            ) l
            WHERE c.code IS NOT NULL
        )
        SELECT
            l.code, l.price, l.ts,
            p.price AS prev_close,
            p.ts AS prev_close_ts,
            d.day_open, d.day_high, d.day_low
        FROM latest l
        LEFT JOIN LATERAL (
            SELECT price, ts
            FROM gold g
            WHERE g.code = l.code
              AND g.ts < l.day_start
            ORDER BY g.ts DESC
            LIMIT 1
        ) p ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                (ARRAY_AGG(price ORDER BY ts ASC))[1] AS day_open,
                MAX(price) AS day_high,
                MIN(price) AS day_low
            FROM gold g
            WHERE g.code = l.code
              AND g.ts >= l.day_start
              AND g.ts < l.day_end
        ) d ON TRUE
        ORDER BY l.code
        """,
        (TZ_NAME, TZ_NAME, TZ_NAME, TZ_NAME),
    )
    holdings = _load_gold_holdings()
    for r in rows:
        code = str(r.get("code") or "")
        is_silver = code.upper() == "AGTD"
        price = r.get("price")
        prev = r.get("prev_close")

        r["is_silver"] = is_silver
        r["prev_change"] = _round_opt(price - prev, 4) if price is not None and prev is not None else None
        r["prev_change_pct"] = _pct_change(price, prev)

        h = _match_gold_holding(holdings, code)
        if h is not None and price is not None:
            grams = h["grams"]
            cost = h["cost"]
            qty = _gold_holding_qty(grams, code)
            mv = price * qty
            cost_price = cost / qty
            r["has_holding"] = True
            r["cost_price"] = _round_opt(cost_price, 4)
            r["pnl"] = _round_opt(mv - cost, 2)
            r["pnl_pct"] = _pct_change(mv, cost)
            r["benchmark_price"] = r["cost_price"]
            r["benchmark_label"] = "持仓盈亏"
            r["benchmark_change"] = _round_opt(price - cost_price, 4)
            r["benchmark_change_pct"] = r["pnl_pct"]
            r["holding_grams"] = grams
        else:
            r["has_holding"] = False
            r["cost_price"] = None
            r["pnl"] = None
            r["pnl_pct"] = None
            r["benchmark_price"] = prev
            r["benchmark_label"] = "上交易日收盘"
            r["benchmark_change"] = r["prev_change"]
            r["benchmark_change_pct"] = r["prev_change_pct"]
            r["holding_grams"] = None
    return rows


def _summarize_gold_items(items: list[dict]) -> dict:
    prices = [r["price"] for r in items if r.get("price") is not None]
    if not items or not prices:
        return {
            "count": len(items),
            "open": None,
            "close": None,
            "high": None,
            "low": None,
            "avg": None,
            "change": None,
            "change_pct": None,
            "amplitude_pct": None,
        }
    first, last = prices[0], prices[-1]
    hi, lo = max(prices), min(prices)
    return {
        "count": len(items),
        "open": _round_opt(first, 2),
        "close": _round_opt(last, 2),
        "high": _round_opt(hi, 2),
        "low": _round_opt(lo, 2),
        "avg": _round_opt(sum(prices) / len(prices), 2),
        "change": _round_opt(last - first, 2),
        "change_pct": _pct_change(last, first),
        "amplitude_pct": _pct_change(hi, lo),
    }


@app.get("/gold/history")
def gold_history(
    code: str = Query(default="AUTD", description="贵金属品种代码"),
    days: int | None = Query(default=None, ge=0, le=3650),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    start_dt, end_dt, span_days = _resolve_ts_window(days, start_date, end_date, 1)
    where_sql = "code = %s AND ts < %s" if start_dt is None else "code = %s AND ts >= %s AND ts < %s"
    params = (code, end_dt) if start_dt is None else (code, start_dt, end_dt)

    bucket = _bucket_seconds_for_market(span_days)
    if bucket == 0:
        items = _fetch_all(
            f"SELECT code, price, ts FROM gold WHERE {where_sql} ORDER BY ts",
            params,
        )
    else:
        bucket_sql, bucket_params = _local_bucket_expr("ts", bucket)
        items = _fetch_all(
            f"SELECT "
            f"code, "
            f"{bucket_sql} AS ts, "
            f"ROUND(AVG(price)::numeric, 2) AS price, "
            f"MAX(price) AS high, "
            f"MIN(price) AS low "
            f"FROM gold WHERE {where_sql} "
            f"GROUP BY code, 2 ORDER BY 2",
            (*bucket_params, *params),
        )

    h = _match_gold_holding(_load_gold_holdings(), code)
    cost_price = None
    if h is not None:
        qty = _gold_holding_qty(h["grams"], code)
        cost = h["cost"]
        cost_price = _round_opt(cost / qty, 4)
        for row in items:
            p = row.get("price")
            row["pnl"] = _round_opt(p * qty - cost, 2) if p is not None else None
    return {
        "code": code,
        "has_holding": h is not None,
        "cost_price": cost_price,
        "benchmark_price": cost_price,
        "holding_grams": h["grams"] if h else None,
        "bucket_seconds": bucket,
        "items": items,
        "summary": _summarize_gold_items(items),
    }


@app.get("/gold/daily")
def gold_daily(
    code: str = Query(default="AUTD", description="贵金属品种代码"),
    days: int | None = Query(default=None, ge=0, le=3650),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    """按交易日聚合贵金属 OHLC 日 K 线数据。"""
    start_dt, end_dt, _ = _resolve_ts_window(days, start_date, end_date, 90)
    where_sql = "code = %s AND ts < %s" if start_dt is None else "code = %s AND ts >= %s AND ts < %s"
    params = (TZ_NAME, code, end_dt) if start_dt is None else (TZ_NAME, code, start_dt, end_dt)

    items = _fetch_all(
        f"""
        WITH base AS (
            SELECT
                (ts AT TIME ZONE %s)::date AS trade_date,
                price,
                ts
            FROM gold
            WHERE {where_sql}
        ),
        ordered AS (
            SELECT
                trade_date,
                price,
                FIRST_VALUE(price) OVER (PARTITION BY trade_date ORDER BY ts ASC) AS open_price,
                FIRST_VALUE(price) OVER (PARTITION BY trade_date ORDER BY ts DESC) AS close_price
            FROM base
        )
        SELECT
            trade_date,
            MIN(open_price) AS open,
            MAX(price) AS high,
            MIN(price) AS low,
            MIN(close_price) AS close,
            ROUND(AVG(price)::numeric, 2) AS avg,
            COUNT(*) AS ticks
        FROM ordered
        GROUP BY trade_date
        ORDER BY trade_date ASC
        """,
        params,
    )
    prev_close = None
    for row in items:
        c = row.get("close")
        row["change"] = _round_opt(c - prev_close, 2) if prev_close is not None and c is not None else None
        row["change_pct"] = _pct_change(c, prev_close)
        prev_close = c

    h = _match_gold_holding(_load_gold_holdings(), code)
    cost_price = (
        _round_opt(h["cost"] / _gold_holding_qty(h["grams"], code), 4)
        if h is not None
        else None
    )
    return {
        "code": code,
        "has_holding": h is not None,
        "cost_price": cost_price,
        "benchmark_price": cost_price,
        "holding_grams": h["grams"] if h else None,
        "items": items,
    }


# --- 基金 ---


@app.get("/fund")
def fund(
    date: str | None = Query(default=None, description="YYYYMMDD"),
    code: str | None = Query(default=None, description="基金代码"),
):
    if date is None:
        return FileResponse(HTML_PATHS["fund"])
    day = _parse_date(date).date()
    return _fund_range(day, day + timedelta(days=1), code)


@app.get("/fund/now")
def fund_now(code: str | None = Query(default=None)):
    return _fund_latest(code)


@app.get("/fund/today")
def fund_today(code: str | None = Query(default=None)):
    day = datetime.now(LOCAL_TZ).date()
    return _fund_range(day, day + timedelta(days=1), code)


@app.get("/fund/recent")
def fund_recent(
    days: int = Query(default=90, ge=1, le=3660),
    code: str | None = Query(default=None),
):
    today = datetime.now(LOCAL_TZ).date()
    return _fund_range(
        today - timedelta(days=days - 1), today + timedelta(days=1), code
    )


@app.get("/fund/overview")
def fund_overview():
    """全部基金最新净值及日涨跌、近 7/30/90 日与今年以来收益率。"""
    rows = _fetch_all(
        """
        WITH latest AS (
            SELECT DISTINCT ON (f.id)
                f.id AS fund_id, f.code, f.name, f.manager,
                n.nav_date, n.net_value
            FROM fund_nav AS n
            JOIN fund AS f ON f.id = n.fund_id
            ORDER BY f.id, n.nav_date DESC
        )
        SELECT
            l.code, l.name, l.manager, l.nav_date, l.net_value,
            prev.net_value AS prev_nav,
            prev.nav_date AS prev_date,
            d7.net_value AS nav_7d,
            d30.net_value AS nav_30d,
            d90.net_value AS nav_90d,
            ytd.net_value AS nav_ytd
        FROM latest l
        LEFT JOIN LATERAL (
            SELECT nav_date, net_value FROM fund_nav
            WHERE fund_id = l.fund_id AND nav_date < l.nav_date
            ORDER BY nav_date DESC LIMIT 1
        ) prev ON TRUE
        LEFT JOIN LATERAL (
            SELECT net_value FROM fund_nav
            WHERE fund_id = l.fund_id AND nav_date <= l.nav_date - INTERVAL '7 days'
            ORDER BY nav_date DESC LIMIT 1
        ) d7 ON TRUE
        LEFT JOIN LATERAL (
            SELECT net_value FROM fund_nav
            WHERE fund_id = l.fund_id AND nav_date <= l.nav_date - INTERVAL '30 days'
            ORDER BY nav_date DESC LIMIT 1
        ) d30 ON TRUE
        LEFT JOIN LATERAL (
            SELECT net_value FROM fund_nav
            WHERE fund_id = l.fund_id AND nav_date <= l.nav_date - INTERVAL '90 days'
            ORDER BY nav_date DESC LIMIT 1
        ) d90 ON TRUE
        LEFT JOIN LATERAL (
            SELECT net_value FROM fund_nav
            WHERE fund_id = l.fund_id
              AND nav_date < date_trunc('year', l.nav_date)::date
            ORDER BY nav_date DESC LIMIT 1
        ) ytd ON TRUE
        ORDER BY l.code
        """
    )
    holdings_map = _resolve_fund_holdings_map(_load_fund_holdings(), rows)
    for r in rows:
        cur = r.get("net_value")
        prev = r.get("prev_nav")
        r["day_change"] = _round_opt(cur - prev, 4) if cur is not None and prev is not None else None
        r["day_change_pct"] = _pct_change(cur, prev)
        r["ret_7d"] = _pct_change(cur, r.get("nav_7d"))
        r["ret_30d"] = _pct_change(cur, r.get("nav_30d"))
        r["ret_90d"] = _pct_change(cur, r.get("nav_90d"))
        r["ret_ytd"] = _pct_change(cur, r.get("nav_ytd"))

        h = holdings_map.get(str(r.get("code") or ""))
        if h is not None and cur is not None:
            shares = h["shares"]
            cost = h["cost"]
            mv = cur * shares
            r["has_holding"] = True
            r["cost_nav"] = _round_opt(cost / shares, 4)
            r["pnl"] = _round_opt(mv - cost, 2)
            r["pnl_pct"] = _pct_change(mv, cost)
        else:
            r["has_holding"] = False
            r["cost_nav"] = None
            r["pnl"] = None
            r["pnl_pct"] = None
    return rows


def _summarize_fund_items(items: list[dict]) -> dict:
    vals = [r["net_value"] for r in items if r.get("net_value") is not None]
    if not items or not vals:
        for row in items:
            row["day_change_pct"] = None
        return {
            "count": 0,
            "start_nav": None,
            "end_nav": None,
            "high": None,
            "low": None,
            "return_pct": None,
            "max_drawdown_pct": None,
        }
    peak = vals[0]
    max_dd = 0.0
    prev = None
    for row in items:
        v = row.get("net_value")
        row["day_change_pct"] = _pct_change(v, prev)
        prev = v
        if v is not None:
            if v > peak:
                peak = v
            dd = (peak - v) / peak * 100 if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd

    return {
        "count": len(vals),
        "start_nav": _round_opt(vals[0], 4),
        "end_nav": _round_opt(vals[-1], 4),
        "high": _round_opt(max(vals), 4),
        "low": _round_opt(min(vals), 4),
        "return_pct": _pct_change(vals[-1], vals[0]),
        "max_drawdown_pct": round(max_dd, 4),
    }


@app.get("/fund/history")
def fund_history(
    code: str = Query(description="基金代码，多个用逗号分隔"),
    days: int | None = Query(default=None, ge=0, le=3660),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    codes = [c.strip() for c in code.split(",") if c.strip()]
    if not codes:
        raise HTTPException(400, "code 不能为空")

    start_d, end_d = _resolve_date_window(days, start_date, end_date, 180)
    if start_d is None:
        rows = _fetch_all(
            FUND_SELECT + "WHERE f.code = ANY(%s) AND n.nav_date < %s ORDER BY n.nav_date, f.code",
            (codes, end_d),
        )
    else:
        rows = _fetch_all(
            FUND_SELECT
            + "WHERE f.code = ANY(%s) AND n.nav_date >= %s AND n.nav_date < %s "
            + "ORDER BY n.nav_date, f.code",
            (codes, start_d, end_d),
        )

    if len(codes) == 1:
        summary = _summarize_fund_items(rows)
        holdings = _load_fund_holdings()
        h = _match_fund_holding(
            holdings, codes[0], rows[0].get("name") if rows else None
        )
        if h is not None:
            shares = h["shares"]
            cost = h["cost"]
            for row in rows:
                nv = row.get("net_value")
                row["pnl"] = _round_opt(nv * shares - cost, 2) if nv is not None else None
        return {
            "code": codes[0],
            "has_holding": h is not None,
            "cost_nav": _round_opt(h["cost"] / h["shares"], 4) if h else None,
            "items": rows,
            "summary": summary,
        }

    grouped: dict[str, list[dict]] = {c: [] for c in codes}
    for r in rows:
        grouped.setdefault(r["code"], []).append(r)
    summaries = {c: _summarize_fund_items(grouped.get(c, [])) for c in codes}
    return {"codes": codes, "series": grouped, "summaries": summaries}


@app.get("/fund/daily")
def fund_daily(
    code: str = Query(description="基金代码"),
    days: int | None = Query(default=None, ge=0, le=3660),
    start_date: str | None = Query(default=None, description="YYYYMMDD"),
    end_date: str | None = Query(default=None, description="YYYYMMDD"),
):
    """按交易日生成基金净值 OHLC 日 K 线数据（开盘取上一交易日净值）。"""
    start_d, end_d = _resolve_date_window(days, start_date, end_date, 90)
    prev_close = None
    with _DB_POOL.connection() as conn:
        if start_d is None:
            rows = _fetch_all(
                FUND_SELECT
                + "WHERE f.code = %s AND n.nav_date < %s ORDER BY n.nav_date",
                (code, end_d),
                conn=conn,
            )
        else:
            rows = _fetch_all(
                FUND_SELECT
                + "WHERE f.code = %s AND n.nav_date >= %s AND n.nav_date < %s "
                + "ORDER BY n.nav_date",
                (code, start_d, end_d),
                conn=conn,
            )
            if rows:
                prev_row = _fetch_one(
                    "SELECT n.net_value "
                    "FROM fund_nav AS n "
                    "JOIN fund AS f ON f.id = n.fund_id "
                    "WHERE f.code = %s AND n.nav_date < %s "
                    "ORDER BY n.nav_date DESC LIMIT 1",
                    (code, start_d),
                    conn=conn,
                )
                if prev_row is not None:
                    prev_close = prev_row.get("net_value")

    items = []
    for row in rows:
        close = row.get("net_value")
        if close is None:
            continue
        open_price = prev_close if prev_close is not None else close
        open_r = _round_opt(open_price, 4)
        close_r = _round_opt(close, 4)
        items.append(
            {
                "trade_date": row.get("nav_date"),
                "open": open_r,
                "high": max(open_r, close_r),
                "low": min(open_r, close_r),
                "close": close_r,
                "avg": close_r,
                "ticks": 1,
                "change": (
                    _round_opt(close - prev_close, 4)
                    if prev_close is not None
                    else None
                ),
                "change_pct": _pct_change(close, prev_close),
            }
        )
        prev_close = close

    return {
        "code": code,
        "name": rows[0].get("name") if rows else None,
        "items": items,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("web.app:app", host="0.0.0.0", port=8000, reload=True)
