#!/usr/bin/env python3

# 天气 & 骑行建议
# python -m cron.cycling_tips
# CRON 周一至周五 7:40
# 40 7 * * 1-5 cd $(pwd) && PYTHONPATH=$(pwd) $(pwd)/.venv/bin/python -m cron.cycling_tips >> /dev/null 2>> $(pwd)/logs/error.log


import json
import os
import time
from datetime import datetime
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from tools.astrbot import message
from tools.exmail import send_failure_mail
from tools.llm import DEFAULT_MODEL, chat
from tools.qweather import fetch_weather_forecast, qweather_jwt

load_dotenv()

DSN = os.getenv("DATABASE_URL", "").replace("+psycopg", "")

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompt.json"


def load_prompt(key: str = "cycling_tips") -> str:
    data = json.loads(PROMPT_PATH.read_text(encoding="utf-8"))
    if key not in data:
        raise KeyError(f"Prompt key '{key}' not found in {PROMPT_PATH}")

    value = data[key]
    if isinstance(value, list):
        if not all(isinstance(item, str) for item in value):
            raise ValueError(f"Prompt '{key}' list must contain only strings")
        text = "\n".join(value).strip()
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError(f"Prompt '{key}' must be a string or list of strings")

    if not text:
        raise ValueError(f"Prompt '{key}' is empty in {PROMPT_PATH}")
    return text


def main():
    # 检查数据库连接字符串
    if not DSN:
        raise RuntimeError("DATABASE_URL is not set in .env")

    # 连接到 PostgreSQL 数据库
    with (
        psycopg.connect(DSN) as conn,
        conn.cursor(row_factory=psycopg.rows.dict_row) as cur,
    ):
        # 查询 weather 表的最新一条记录
        cur.execute("SELECT * FROM weather ORDER BY created_at DESC LIMIT 1")
        weather = cur.fetchone()  # 获取一条记录

        # 查询 air_quality 表的最新一条记录
        cur.execute("SELECT * FROM air_quality ORDER BY created_at DESC LIMIT 1")
        air_quality = cur.fetchone()  # 获取一条记录

    token = qweather_jwt()  # JWT
    hourly = fetch_weather_forecast(token)  # 24小时天气预报

    prompt = load_prompt()
    text = f"{prompt}\n"

    text += f"Current weather data: {weather}\n"
    text += f"Current air quality Data: {air_quality}\n"
    text += f"Weather forecast for the next 24 hours: {hourly.get('hours', [])}\n"

    start = time.time()
    content = chat(text, model=DEFAULT_MODEL)
    end = time.time()
    elapsed = end - start

    message(
        f"【{datetime.now().strftime('%Y年%m月%d日')}】\n\n{content}\n\n本次思考用时: {elapsed:.3f}秒（{DEFAULT_MODEL}）"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_failure_mail("cron.cycling_tips", exc)
        raise
