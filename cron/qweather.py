#!/usr/bin/env python3

# 初始化数据表
# python -m cron.save_weather init

# 采集实时天气
# python -m cron.save_weather weather

# CRON 每 10 分钟执行一次
# (60分钟/10分钟)*24小时*31天=4464次
# */10 * * * * cd $(pwd) && PYTHONPATH=$(pwd) $(pwd)/.venv/bin/python -m cron.save_weather weather >> /dev/null 2>> $(pwd)/logs/error.log

# 采集空气质量
# python -m cron.save_weather air

# CRON 每 30 分钟执行一次（避开整点）
# (60分钟/30分钟)*24小时*31天=1488次
# 15,45 * * * * cd $(pwd) && PYTHONPATH=$(pwd) $(pwd)/.venv/bin/python -m cron.save_weather air >> /dev/null 2>> $(pwd)/logs/error.log


import json
import os
import sys
from datetime import datetime

import psycopg
from dotenv import load_dotenv

from tools.exmail import send_failure_mail
from tools.qweather import (
    fetch_air_quality,
    fetch_weather_now,
    qweather_jwt,
    wind_dir_text,
)

load_dotenv()

DSN = os.getenv("DATABASE_URL", "").replace("+psycopg", "")
FAILURE_MAIL_COOLDOWN_SECONDS = 6 * 3600


# 安全转换为整数，空值返回 None。
def to_int(v):
    if v in (None, ""):
        return None
    return int(round(float(v)))


# 安全转换为浮点数，空值返回 None。
def to_float(v):
    if v in (None, ""):
        return None
    return float(v)


# 数据库表结构定义
SCHEMA = """
-- 实时天气表，按观测时间去重
CREATE TABLE IF NOT EXISTS weather (
    obs_time     TIMESTAMPTZ PRIMARY KEY,  -- 观测时间
    temp         INTEGER,                  -- 温度 ℃
    feels_like   INTEGER,                  -- 体感温度 ℃
    icon         VARCHAR(8),               -- 天气图标代码
    weather_text VARCHAR(32),              -- 天气描述
    wind_360     INTEGER,                  -- 风向角度
    wind_dir     VARCHAR(32),              -- 风向文字
    wind_scale   VARCHAR(8),               -- 风力等级
    wind_speed   INTEGER,                  -- 风速 km/h
    humidity     INTEGER,                  -- 湿度 %
    precip       REAL,                     -- 降水量 mm
    pressure     INTEGER,                  -- 气压 hPa
    vis          INTEGER,                  -- 能见度 km
    cloud        INTEGER,                  -- 云量 %
    dew          INTEGER,                  -- 露点温度 ℃
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 空气质量表，每次采集追加一行
CREATE TABLE IF NOT EXISTS air_quality (
    id                SERIAL PRIMARY KEY,
    aqi               INTEGER,             -- 空气质量指数
    aqi_level         INTEGER,             -- 指数等级
    pm25              REAL,                -- PM2.5 浓度
    pm10              REAL,                -- PM10 浓度
    no2               REAL,                -- NO2 浓度
    o3                REAL,                -- O3 浓度
    so2               REAL,                -- SO2 浓度
    co                REAL,                -- CO 浓度
    stations          VARCHAR(30),         -- 监测站名称
    primary_pollutant VARCHAR(64),         -- 首要污染物
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


# 创建 weather 与 air_quality 表（幂等，可重复执行）
def init_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(SCHEMA)
    conn.commit()


# 将实时天气数据写入 weather 表，并按 obs_time 去重
def insert_weather(conn, data: dict) -> int:
    if not isinstance(data.get("condition"), dict):
        raise ValueError(
            f"Missing 'condition' object: {json.dumps(data, ensure_ascii=False)}"
        )

    obs_time = datetime.fromisoformat(data["validTime"])

    condition = data.get("condition") or {}
    wind = data.get("wind") or {}
    direction = wind.get("direction") or {}
    speed = wind.get("speed") or {}
    precipitation = data.get("precipitation") or {}
    amount = precipitation.get("amount") or {}

    # 风速统一转换为 km/h
    speed_value = speed.get("value")
    if speed_value is not None and (speed.get("unit") or "m/s") == "m/s":
        speed_value = speed_value * 3.6

    # 能见度统一转换为 km
    visibility = (data.get("visibility") or {}).get("value")
    if (
        visibility is not None
        and ((data.get("visibility") or {}).get("unit") or "m") == "m"
    ):
        visibility = visibility / 1000

    # 相对湿度与云量原始值为 0-1
    humidity = data.get("humidity")
    cloud = data.get("cloudCover")

    wind_scale = wind.get("scale")

    row = (
        obs_time,
        to_int((data.get("temperature") or {}).get("value")),  # 温度
        to_int((data.get("feelsLike") or {}).get("value")),  # 体感温度
        condition.get("code") or None,  # 天气现象代码（对应图标代码）
        condition.get("text") or None,  # 天气描述
        to_int(direction.get("degree")),  # 风向角度
        wind_dir_text(direction.get("compass")) or None,  # 风向
        str(wind_scale) if wind_scale is not None else None,  # 风力等级
        to_int(speed_value),  # 风速 km/h
        to_int(humidity * 100) if humidity is not None else None,  # 湿度 %
        to_float(amount.get("value")),  # 降水量 mm
        to_int((data.get("pressure") or {}).get("value")),  # 气压 hPa
        to_int(visibility),  # 能见度 km
        to_int(cloud * 100) if cloud is not None else None,  # 云量 %
        to_int((data.get("dewPoint") or {}).get("value")),  # 露点温度
    )

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO weather (
                obs_time, temp, feels_like, icon, weather_text,
                wind_360, wind_dir, wind_scale, wind_speed,
                humidity, precip, pressure, vis, cloud, dew,
                created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (obs_time) DO NOTHING;
            """,
            row,
        )
        return cur.rowcount


# 从 AQI 指数列表中优先选取(cn-mee)数据，否则取第一个
def pick_index(indexes: list[dict]) -> dict | None:
    for item in indexes:
        if item.get("code") == "cn-mee":
            return item
    return indexes[0] if indexes else None


# 从监测站列表中提取第一个有效站名，截断至30字符。
def pick_station_name(stations: list[dict]) -> str | None:
    for station in stations:
        name = station.get("name")
        if name not in (None, ""):
            return str(name)[:30]
    return None


# 将污染物列表转换为 {code: concentration} 映射
def pollutant_map(pollutants: list[dict]) -> dict[str, float]:
    values = {}
    for p in pollutants:
        code = p.get("code")
        concentration = p.get("concentration") or {}
        value = concentration.get("value")
        if code in (None, "") or value in (None, ""):
            continue
        values[str(code)] = float(value)
    return values


# 将空气质量数据写入 air_quality 表
def insert_air_quality(conn, payload: dict) -> int:
    index = pick_index(payload.get("indexes", []))
    if not index:
        raise ValueError(f"Empty indexes: {json.dumps(payload, ensure_ascii=False)}")

    pollutants = pollutant_map(payload.get("pollutants", []))
    station_name = pick_station_name(payload.get("stations", []))

    aqi = to_int(index.get("aqi"))
    level = to_int(index.get("level"))
    primary = (index.get("primaryPollutant") or {}).get("name")

    row = (
        aqi,
        level,
        to_float(pollutants.get("pm2p5")),  # PM2.5 浓度
        to_float(pollutants.get("pm10")),  # PM10 浓度
        to_float(pollutants.get("no2")),  # NO2 浓度
        to_float(pollutants.get("o3")),  # O3 浓度
        to_float(pollutants.get("so2")),  # SO2 浓度
        to_float(pollutants.get("co")),  # CO 浓度
        station_name,  # 监测站名称
        primary,  # 首要污染物
    )

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO air_quality (
                aqi, aqi_level, pm25, pm10, no2, o3, so2, co, stations, primary_pollutant,
                created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now());
            """,
            row,
        )
        return cur.rowcount


# 支持的采集任务类型
TASKS = {"weather": "fetch_weather_now", "air": "fetch_air_quality"}


def main():
    # 检查数据库连接字符串
    if not DSN:
        raise RuntimeError("DATABASE_URL is not set in .env")

    # 从命令行参数读取要执行的任务类型
    task = sys.argv[1] if len(sys.argv) > 1 else None

    # init 仅建表，无需鉴权与采集
    if task == "init":
        with psycopg.connect(DSN) as conn:
            init_schema(conn)
        print("Initialized: weather, air_quality")
        return

    if task not in TASKS:
        print(
            f"Usage: python -m cron.qweather <init|{'|'.join(TASKS)}>",
            file=sys.stderr,
        )
        sys.exit(1)

    # 生成和风天气 API 鉴权 Token
    token = qweather_jwt()

    # 先拉取接口数据，避免 HTTP 重试期间占用数据库连接
    if task == "weather":
        data = fetch_weather_now(token)  # 拉取实时天气数据
    else:
        data = fetch_air_quality(token)  # 拉取空气质量数据

    # 连接数据库并根据任务类型入库
    with psycopg.connect(DSN) as conn:
        if task == "weather":
            count = insert_weather(conn, data)  # 写入 weather 表
            conn.commit()  # 提交事务
            print(f"Inserted: weather={count} row(s)")
        elif task == "air":
            count = insert_air_quality(conn, data)  # 写入 air_quality 表
            conn.commit()  # 提交事务
            print(f"Inserted: air_quality={count} row(s)")


if __name__ == "__main__":
    task = sys.argv[1] if len(sys.argv) > 1 else None
    task_name = f"cron.qweather:{task}" if task else "cron.qweather"
    try:
        main()
    except Exception as exc:
        send_failure_mail(
            task_name, exc, cooldown_seconds=FAILURE_MAIL_COOLDOWN_SECONDS
        )
        raise
