#!/usr/bin/env python3
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import jwt
import requests
from dotenv import dotenv_values

ENV = dotenv_values()

private_key_path = ENV.get("QWEATHER_PRIVATE_KEY")
private_key = Path(private_key_path).read_text(encoding="utf-8")
kid = ENV.get("QWEATHER_KID")
sub = ENV.get("QWEATHER_SUB")
url = ENV.get("QWEATHER_API_HOST")
lon = ENV.get("QWEATHER_DEFAULT_LON")
lat = ENV.get("QWEATHER_DEFAULT_LAT")

# 接口默认返回 UTC，展示统一转为北京时间
TZ = ZoneInfo("Asia/Shanghai")

# 风向方位代码 -> 中文
WIND_DIR = {
    "n": "北风",
    "nne": "东北偏北风",
    "ne": "东北风",
    "ene": "东北偏东风",
    "e": "东风",
    "ese": "东南偏东风",
    "se": "东南风",
    "sse": "东南偏南风",
    "s": "南风",
    "ssw": "西南偏南风",
    "sw": "西南风",
    "wsw": "西南偏西风",
    "w": "西风",
    "wnw": "西北偏西风",
    "nw": "西北风",
    "nnw": "西北偏北风",
    "none": "无持续风向",
    "vrb": "风向不定",
}

# 预警严重程度 -> 中文
SEVERITY = {
    "unknown": "未知",
    "minor": "轻微",
    "moderate": "中等",
    "severe": "严重",
    "extreme": "极端",
}

# 预警紧迫程度 -> 中文
URGENCY = {
    "immediate": "立即",
    "expected": "尽快",
    "future": "近期",
    "past": "已过去",
    "unknown": "未知",
}

# 预警颜色代码 -> 中文
COLOR = {
    "white": "白色",
    "gray": "灰色",
    "green": "绿色",
    "blue": "蓝色",
    "yellow": "黄色",
    "amber": "橙黄色",
    "orange": "橙色",
    "red": "红色",
    "purple": "紫色",
    "black": "黑色",
}


# JSON Web Token
def qweather_jwt(private_key: str = private_key, kid: str = kid, sub: str = sub) -> str:

    payload = {"iat": int(time.time()) - 30, "exp": int(time.time()) + 900, "sub": sub}
    headers = {"kid": kid}

    # Generate JWT
    encoded_jwt = jwt.encode(payload, private_key, algorithm="EdDSA", headers=headers)

    return encoded_jwt


# 通用 GET 请求（超时/连接错误及 429/5xx 自动重试）
def _get(
    path: str,
    token: str,
    url: str = url,
    params: dict | None = None,
    retries: int = 3,
    backoff: int = 2,
) -> dict:
    if retries < 1:
        raise ValueError("retries must be >= 1")
    last_err: Exception | None = None
    with requests.Session() as session:
        session.trust_env = False
        for attempt in range(1, retries + 1):
            try:
                r = session.get(
                    url + path,
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                    timeout=(10, 20),
                )
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                # 仅在网络异常、429 或 5xx 时重试，其他 4xx 直接抛出
                if (
                    isinstance(e, requests.HTTPError)
                    and e.response is not None
                    and e.response.status_code != 429
                    and e.response.status_code < 500
                ):
                    raise
                last_err = e
                if attempt < retries:
                    time.sleep(backoff * attempt)
    assert last_err is not None
    raise last_err


# 构造 localTime 查询参数
def _local_time_param(local_time: bool | None) -> dict:
    if local_time is None:
        return {}
    return {"localTime": str(local_time).lower()}


# 把 ISO 时间转为北京时间文本
def _format_time(ts: str, fmt: str = "%Y年%m月%d日 %H:%M") -> str:
    return datetime.fromisoformat(ts).astimezone(TZ).strftime(fmt)


# 风向代码转中文
def wind_dir_text(compass: str | None) -> str | None:
    if not compass:
        return None
    return WIND_DIR.get(compass, compass)


# 风速换算为 km/h 文本
def _format_speed(item: dict) -> str | None:
    value = item.get("value")
    if value is None:
        return None
    unit = item.get("unit") or "m/s"
    if unit == "m/s":
        return f"{value * 3.6:.1f} km/h"
    return f"{value} {unit}"


# 能见度换算为 km 文本
def _format_visibility(item: dict) -> str | None:
    value = item.get("value")
    if value is None:
        return None
    unit = item.get("unit") or "m"
    if unit == "m":
        return f"{value / 1000:.1f} km"
    return f"{value} {unit}"


# 天气实况/逐小时预报共用的字段格式化
def _format_fields(item: dict, include_probability: bool = False) -> list[str]:
    lines = []

    # 天气现象
    text = (item.get("condition") or {}).get("text")
    if text:
        lines.append(f"天气: {text}")

    # 温度类字段
    for key, label in (
        ("temperature", "温度"),
        ("feelsLike", "体感温度"),
        ("dewPoint", "露点温度"),
    ):
        value_item = item.get(key) or {}
        if value_item.get("value") is not None:
            lines.append(
                f"{label}: {value_item['value']} {value_item.get('unit', '°C')}"
            )

    # 风
    wind = item.get("wind") or {}
    direction = wind.get("direction") or {}
    if direction.get("compass") or direction.get("degree") is not None:
        compass = wind_dir_text(direction.get("compass")) or "-"
        lines.append(f"风向: {compass} ({direction.get('degree', '-')}°)")
    if wind.get("scale") is not None:
        lines.append(f"风力: {wind['scale']} 级")
    speed = _format_speed(wind.get("speed") or {})
    if speed:
        lines.append(f"风速: {speed}")

    # 阵风
    gust = _format_speed(item.get("windGust") or {})
    if gust:
        lines.append(f"阵风风速: {gust}")

    # 相对湿度（0-1）
    humidity = item.get("humidity")
    if humidity is not None:
        lines.append(f"相对湿度: {round(humidity * 100)}%")

    # 降水
    precipitation = item.get("precipitation") or {}
    amount = precipitation.get("amount") or {}
    if amount.get("value") is not None:
        lines.append(f"降水量: {amount['value']} {amount.get('unit', 'mm')}")
    if include_probability:
        probability = precipitation.get("probability")
        if probability is not None:
            lines.append(f"降水概率: {round(probability * 100)}%")

    # 海平面气压
    pressure = item.get("pressure") or {}
    if pressure.get("value") is not None:
        lines.append(f"气压: {pressure['value']} {pressure.get('unit', 'hPa')}")

    # 能见度
    visibility = _format_visibility(item.get("visibility") or {})
    if visibility:
        lines.append(f"能见度: {visibility}")

    # 云量（0-1）
    cloud = item.get("cloudCover")
    if cloud is not None:
        lines.append(f"云量: {round(cloud * 100)}%")

    # 紫外线指数
    uv = item.get("uvIndex")
    if uv is not None:
        lines.append(f"紫外线指数: {uv}")

    return lines


# 实时天气
def fetch_weather_now(
    token: str,
    lon: str = lon,
    lat: str = lat,
    url: str = url,
    local_time: bool | None = None,
) -> dict:
    params = _local_time_param(local_time) or None
    return _get(f"/weather/v1/current/{lat}/{lon}", token, url, params)


# 实时天气 格式化输出
def format_weather(data: dict) -> str:

    if not isinstance(data.get("condition"), dict):
        raise ValueError(
            f"Missing 'condition' object: {json.dumps(data, ensure_ascii=False)}"
        )

    lines = []

    # 数据观测时间
    valid_time = data.get("validTime")
    if valid_time:
        lines.append(f"数据观测时间: {_format_time(valid_time)}")

    lines.extend(_format_fields(data))

    return "\n".join(lines)


# 实时天气预警
def fetch_weather_alert(
    token: str,
    lon: str = lon,
    lat: str = lat,
    url: str = url,
    local_time: bool | None = None,
) -> dict:
    params = _local_time_param(local_time) or None
    return _get(f"/weatheralert/v1/current/{lat}/{lon}", token, url, params)


# 实时天气预警 格式化输出
def format_weather_alert(data: dict) -> str:

    alerts = data.get("alerts") or []
    if (data.get("metadata") or {}).get("zeroResult") or not alerts:
        return "当前无生效的天气预警"

    blocks = []

    for alert in alerts:
        lines = []

        if (alert.get("messageType") or {}).get("code") == "cancel":
            lines.append("状态: 预警取消")

        event = (alert.get("eventType") or {}).get("name")
        if event:
            color = (alert.get("color") or {}).get("code")
            suffix = f"（{COLOR.get(color, color)}）" if color else ""
            lines.append(f"预警类型: {event}{suffix}")

        severity = alert.get("severity")
        if severity:
            lines.append(f"严重程度: {SEVERITY.get(severity, severity)}")

        urgency = alert.get("urgency")
        if urgency:
            lines.append(f"紧迫程度: {URGENCY.get(urgency, urgency)}")

        sender = alert.get("senderName")
        if sender:
            lines.append(f"发布机构: {sender}")

        for key, label in (
            ("issuedTime", "发布时间"),
            ("effectiveTime", "生效时间"),
            ("expireTime", "失效时间"),
        ):
            ts = alert.get(key)
            if ts:
                lines.append(f"{label}: {_format_time(ts)}")

        headline = alert.get("headline")
        if headline:
            lines.append(f"标题: {headline}")

        description = alert.get("description")
        if description:
            lines.append(f"描述: {description}")

        instruction = alert.get("instruction")
        if instruction:
            lines.append(f"防御指南: {instruction}")

        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


# 从空气质量指数列表中优先选取(cn-mee)数据，否则取第一个
def pick_index(indexes: list[dict]) -> dict | None:
    for item in indexes:
        if item.get("code") == "cn-mee":
            return item
    return indexes[0] if indexes else None


# 实时空气质量
def fetch_air_quality(
    token: str,
    lon: str = lon,
    lat: str = lat,
    url: str = url,
    lang: str | None = None,
) -> dict:
    params = {"lang": lang} if lang else None
    return _get(f"/airquality/v1/current/{lat}/{lon}", token, url, params)


# 实时空气质量 格式化输出
def format_air_quality(data: dict) -> str:

    lines = []

    # 空气质量指数（优先 cn-mee）
    index = pick_index(data.get("indexes") or [])
    if index:
        aqi = index.get("aqiDisplay") or index.get("aqi")
        lines.append(f"空气质量指数（AQI）: {aqi}")

        level = index.get("level")
        category = index.get("category")
        if level is not None or category:
            text = " ".join(str(v) for v in (level, category) if v)
            lines.append(f"空气质量等级: {text}")

        primary = index.get("primaryPollutant")
        if primary:
            name = primary.get("fullName") or primary.get("name")
            lines.append(f"首要污染物: {name}")
        else:
            lines.append("首要污染物: 无")

        health = index.get("health") or {}
        effect = health.get("effect")
        if effect:
            lines.append(f"健康影响: {effect}")
        advice = (health.get("advice") or {}).get("generalPopulation")
        if advice:
            lines.append(f"健康建议: {advice}")

    # 污染物浓度
    for pollutant in data.get("pollutants") or []:
        concentration = pollutant.get("concentration") or {}
        value = concentration.get("value")
        if value is None:
            continue
        name = pollutant.get("fullName") or pollutant.get("name")
        lines.append(f"{name}: {value} {concentration.get('unit', '')}")

    # 监测站名称
    stations = data.get("stations") or []
    names = [str(s["name"]) for s in stations if s.get("name")]
    if names:
        lines.append(f"监测站名称: {', '.join(names)}")

    return "\n".join(lines)


# 逐小时天气预报
def fetch_weather_forecast(
    token: str,
    lon: str = lon,
    lat: str = lat,
    url: str = url,
    hours: int | None = None,
    local_time: bool | None = None,
) -> dict:
    params = _local_time_param(local_time)
    if hours is not None:
        params["hours"] = hours
    return _get(f"/weather/v1/hourly/{lat}/{lon}", token, url, params or None)


# 逐小时天气预报 格式化输出
def format_weather_forecast(data: dict) -> str:

    lines = []

    for h in data.get("hours") or []:
        # 预报时间
        forecast_time = h.get("forecastTime")
        if forecast_time:
            lines.append(f"\n({_format_time(forecast_time, '%m-%d %H:%M')})")

        lines.extend(_format_fields(h, include_probability=True))

    if not lines:
        return "暂无逐小时天气预报数据"

    return "\n".join(lines)


if __name__ == "__main__":
    token = qweather_jwt()  # JWT
    now = fetch_weather_now(token)  # 实时天气
    air = fetch_air_quality(token)  # 实时空气质量
    hourly = fetch_weather_forecast(token)  # 24小时天气预报
    alerts = fetch_weather_alert(token)  # 实时天气预警

    print(f"QWeather JWT: {token}")
    print("-" * 30)
    print(f"[实时天气]\n{format_weather(now)}")
    print("-" * 30)
    print(f"[实时空气质量]\n{format_air_quality(air)}")
    print("-" * 30)
    print(f"[24小时天气预报]\n{format_weather_forecast(hourly)}")
    print("-" * 30)
    print(f"[实时天气预警]\n{format_weather_alert(alerts)}")
