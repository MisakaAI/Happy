#!/usr/bin/env python3
"""web.app 单元测试与接口测试（不依赖真实数据库）。"""

import importlib
import unittest
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

web_app = importlib.import_module("web.app")


class FakeCursor:
    def __init__(self, calls: list[tuple[str, tuple]], responses: list[tuple[list[str], list[tuple]]]):
        self._calls = calls
        self._responses = responses
        self.description = []
        self._rows: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query: str, params: tuple = ()):
        self._calls.append((query, params))
        if self._responses:
            cols, rows = self._responses.pop(0)
            self.description = [(c,) for c in cols]
            self._rows = rows
        else:
            self.description = [("count",)]
            self._rows = [(0,)]

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, calls: list[tuple[str, tuple]], responses: list[tuple[list[str], list[tuple]]]):
        self._calls = calls
        self._responses = responses
        self.closed = False
        self.broken = False

    def cursor(self):
        return FakeCursor(self._calls, self._responses)


class WebAppUnitTests(unittest.TestCase):
    def test_timezone_unified(self):
        self.assertIsInstance(web_app.LOCAL_TZ, ZoneInfo)
        self.assertEqual(web_app.LOCAL_TZ.key, web_app.TZ_NAME)

    def test_local_bucket_expr(self):
        sql_day, params_day = web_app._local_bucket_expr("obs_time", 86400)
        self.assertIn("date_trunc('day', obs_time AT TIME ZONE %s) AT TIME ZONE %s", sql_day)
        self.assertEqual(params_day, (web_app.TZ_NAME, web_app.TZ_NAME))

        sql_3h, params_3h = web_app._local_bucket_expr("ts", 10800)
        self.assertIn("ts AT TIME ZONE %s", sql_3h)
        self.assertIn("AT TIME ZONE %s", sql_3h)
        self.assertEqual(params_3h, (web_app.TZ_NAME, 10800, 10800, web_app.TZ_NAME))

    def test_summarize_all_null_values_safe(self):
        fx_summary = web_app._summarize_fx_items([{"spot_ask": None, "spot_bid": None}])
        self.assertEqual(fx_summary["count"], 1)
        self.assertIsNone(fx_summary["avg"])

        gold_summary = web_app._summarize_gold_items([{"price": None}])
        self.assertEqual(gold_summary["count"], 1)
        self.assertIsNone(gold_summary["high"])

        fund_items = [{"net_value": None}]
        fund_summary = web_app._summarize_fund_items(fund_items)
        self.assertEqual(fund_summary["count"], 0)
        self.assertIsNone(fund_summary["return_pct"])
        self.assertIsNone(fund_items[0]["day_change_pct"])

    def test_resolve_fund_holdings_unique_keyword_and_exact_priority(self):
        holdings = {
            "017641": {"shares": 100.0, "cost": 150.0},
            "沪深300": {"shares": 200.0, "cost": 300.0},
            "纳斯达克": {"shares": 50.0, "cost": 80.0},
        }
        rows = [
            {"code": "017641", "name": "广发沪深300ETF联接A"},
            {"code": "000051", "name": "华夏沪深300ETF联接A"},
            {"code": "000961", "name": "天弘沪深300ETF联接A"},
            {"code": "019172", "name": "某纳斯达克100指数A"},
        ]
        resolved = web_app._resolve_fund_holdings_map(holdings, rows)
        # 精确 code 命中
        self.assertEqual(resolved["017641"]["shares"], 100.0)
        # 关键字“沪深300”同时命中 000051 和 000961，应拒绝重复分配
        self.assertNotIn("000051", resolved)
        self.assertNotIn("000961", resolved)
        # 关键字“纳斯达克”唯一命中 019172
        self.assertEqual(resolved["019172"]["shares"], 50.0)


class WebAppAPITests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(web_app.app)

    def _mock_pool(self, responses: list[tuple[list[str], list[tuple]]]):
        calls: list[tuple[str, tuple]] = []
        conn_count = 0

        @contextmanager
        def fake_connection():
            nonlocal conn_count
            conn_count += 1
            yield FakeConn(calls, responses)

        return calls, lambda: conn_count, patch.object(web_app._DB_POOL, "connection", fake_connection)

    def test_meta_ranges_uses_single_connection(self):
        responses = [
            (["count", "min_ts", "max_ts"], [(10, datetime(2026, 1, 1, tzinfo=web_app.LOCAL_TZ), datetime(2026, 1, 2, tzinfo=web_app.LOCAL_TZ))]),
            (["count", "min_ts", "max_ts"], [(5, None, None)]),
            (["count", "min_ts", "max_ts"], [(20, None, None)]),
            (["count", "min_ts", "max_ts"], [(15, None, None)]),
            (["count", "min_ts", "max_ts"], [(30, None, None)]),
        ]
        calls, get_conn_count, ctx = self._mock_pool(responses)
        with ctx:
            res = self.client.get("/meta/ranges")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(get_conn_count(), 1)
        self.assertEqual(len(calls), 5)
        self.assertEqual(res.json()["weather"]["count"], 10)

    def test_weather_and_air_history_sql_and_validation(self):
        # 反向日期区间应返回 400
        bad = self.client.get("/weather/history?start_date=20260810&end_date=20260801")
        self.assertEqual(bad.status_code, 400)

        # 天气 > 60 天应使用本地日分桶，且降水不 COALESCE 为 0
        calls, get_conn_count, ctx = self._mock_pool([
            (["obs_time", "temp", "feels_like", "humidity", "precip", "pressure", "wind_speed", "vis", "cloud", "dew"], []),
            (["count", "min_temp", "max_temp", "avg_temp", "avg_humidity", "total_precip", "max_wind_speed", "avg_pressure"], [(0, None, None, None, None, None, None, None)]),
        ])
        with ctx:
            res = self.client.get("/weather/history?days=90")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(get_conn_count(), 1)
        self.assertIn("date_trunc('day', obs_time AT TIME ZONE %s) AT TIME ZONE %s", calls[0][0])
        self.assertNotIn("COALESCE(precip, 0)", calls[0][0])
        self.assertNotIn("COALESCE(precip, 0)", calls[1][0])

        # 空气统计 good_ratio 应排除 aqi IS NULL
        calls_air, _, ctx_air = self._mock_pool([
            (["created_at", "aqi", "pm25", "pm10", "no2", "o3", "so2", "co"], []),
            (["count", "avg_aqi", "max_aqi", "min_aqi", "avg_pm25", "avg_pm10", "good_ratio", "dominant_pollutant"], [(1, None, None, None, None, None, None, None)]),
        ])
        with ctx_air:
            res_air = self.client.get("/air/history?days=30")
        self.assertEqual(res_air.status_code, 200)
        self.assertIn("FILTER (WHERE aqi IS NOT NULL)", calls_air[1][0])

    def test_overview_queries_use_index_friendly_range_predicates(self):
        calls_fx, _, ctx_fx = self._mock_pool([
            (["code", "name", "spot_bid", "spot_ask", "cash_bid", "cash_ask", "ts", "prev_close", "prev_spot_bid", "prev_close_ts"], []),
        ])
        with ctx_fx:
            res = self.client.get("/fx/overview")
        self.assertEqual(res.status_code, 200)
        self.assertIn("f.ts < l.day_start", calls_fx[0][0])
        self.assertNotIn("(f.ts AT TIME ZONE", calls_fx[0][0])

        calls_gold, _, ctx_gold = self._mock_pool([
            (["code", "price", "ts", "prev_close", "prev_close_ts", "day_open", "day_high", "day_low"], []),
        ])
        with ctx_gold:
            res = self.client.get("/gold/overview")
        self.assertEqual(res.status_code, 200)
        self.assertIn("g.ts < l.day_start", calls_gold[0][0])
        self.assertIn("g.ts >= l.day_start", calls_gold[0][0])
        self.assertNotIn("(g.ts AT TIME ZONE", calls_gold[0][0])

    def test_snapshot_queries_bounded_to_requested_day(self):
        calls, _, ctx = self._mock_pool([
            (["obs_time", "temp"], []),
        ])
        with ctx:
            res = self.client.get("/weather?date=20260802&time=1200")
        self.assertEqual(res.status_code, 200)
        self.assertIn("WHERE obs_time >= %s AND obs_time < %s", calls[0][0])

        calls_fx, _, ctx_fx = self._mock_pool([
            (["code", "spot_ask", "ts"], []),
        ])
        with ctx_fx:
            res_fx = self.client.get("/fx?date=20260802&time=1200&code=USD")
        self.assertEqual(res_fx.status_code, 200)
        self.assertIn("WHERE code = %s AND ts >= %s AND ts < %s", calls_fx[0][0])

    def test_daily_endpoints_build_ohlc(self):
        calls_fx, _, ctx_fx = self._mock_pool([
            (
                ["trade_date", "open", "high", "low", "close", "avg", "ticks"],
                [
                    (datetime(2026, 8, 1).date(), 7.1, 7.2, 7.0, 7.15, 7.12, 10),
                    (datetime(2026, 8, 2).date(), 7.15, 7.3, 7.1, 7.25, 7.2, 10),
                ],
            )
        ])
        with ctx_fx:
            res_fx = self.client.get("/fx/daily?code=USD&days=30")
        self.assertEqual(res_fx.status_code, 200)
        self.assertIn("(ts AT TIME ZONE %s)::date AS trade_date", calls_fx[0][0])
        fx_items = res_fx.json()["items"]
        self.assertEqual(len(fx_items), 2)
        self.assertIsNone(fx_items[0]["change"])
        self.assertAlmostEqual(fx_items[1]["change"], 0.1, places=4)

        calls_fund, _, ctx_fund = self._mock_pool([
            (
                ["code", "name", "manager", "nav_date", "net_value"],
                [
                    ("017641", "广发基金", None, datetime(2026, 8, 1).date(), 1.0),
                    ("017641", "广发基金", None, datetime(2026, 8, 2).date(), 1.1),
                ],
            ),
            (
                ["net_value"],
                [(0.95,)],
            ),
        ])
        with ctx_fund:
            res_fund = self.client.get("/fund/daily?code=017641&days=30")
        self.assertEqual(res_fund.status_code, 200)
        self.assertIn("ORDER BY n.nav_date", calls_fund[0][0])
        self.assertIn("n.nav_date < %s ORDER BY n.nav_date DESC LIMIT 1", calls_fund[1][0])
        fund_items = res_fund.json()["items"]
        self.assertEqual(fund_items[0]["open"], 0.95)
        self.assertEqual(fund_items[0]["close"], 1.0)
        self.assertAlmostEqual(fund_items[0]["change"], 0.05, places=4)
        self.assertEqual(fund_items[1]["trade_date"], "2026-08-02")
        self.assertEqual(fund_items[1]["open"], 1.0)
        self.assertEqual(fund_items[1]["close"], 1.1)
        self.assertEqual(fund_items[1]["high"], 1.1)
        self.assertEqual(fund_items[1]["low"], 1.0)
        self.assertAlmostEqual(fund_items[1]["change"], 0.1, places=4)

        calls_all, _, ctx_all = self._mock_pool([
            (["code", "name", "manager", "nav_date", "net_value"], []),
        ])
        with ctx_all:
            res_all = self.client.get("/fund/daily?code=017641&days=0")
        self.assertEqual(res_all.status_code, 200)
        self.assertEqual(len(calls_all), 1)
        self.assertEqual(res_all.json()["items"], [])
        self.assertIsNone(res_all.json()["name"])

    def test_assets_whitelist_and_not_found(self):
        ok = self.client.get("/assets/common.js")
        self.assertEqual(ok.status_code, 200)
        missing = self.client.get("/assets/../../etc/passwd")
        self.assertEqual(missing.status_code, 404)
        unknown = self.client.get("/assets/not_allowed.js")
        self.assertEqual(unknown.status_code, 404)


if __name__ == "__main__":
    unittest.main()
