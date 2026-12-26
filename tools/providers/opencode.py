#!/usr/bin/env python3
# OpenCode Go API 工具：查询可用模型与剩余用量

from datetime import datetime
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests

if __package__:
    from .config import ENV, Provider
else:
    from config import ENV, Provider

# OpenCode 通过 reasoning_effort 透传，仅把 ultra 归一为 max
OPENCODE_EFFORT_MAP = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "max",
}


def build_thinking_params(
    model_name: str, thinking: bool, effort: str
) -> dict[str, Any]:
    """构造 OpenCode / OpenCode Go 推理强度参数。"""
    return {
        "reasoning_effort": OPENCODE_EFFORT_MAP[effort] if thinking else "none"
    }


def build_headers() -> dict[str, str]:
    """构造 OpenCode 对话请求头：标识客户端 UA 并为每次对话生成会话 ID。"""
    return {
        "User-Agent": "HAPPY-LLM/1.0",
        "x-opencode-session": str(uuid4()),
    }


# OpenCode 与 OpenCode Go 的 OpenAI 兼容接口地址
OPENCODE_BASE_URL = "https://opencode.ai/inference/openai/v1"
OPENCODE_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"

# OpenCode API（非 Go 模型，选择器写作 opencode/<model-id>）
OPENCODE = Provider(
    base_url=OPENCODE_BASE_URL,
    api_key=ENV.get("OPENCODE_API_KEY"),
    thinking_params=build_thinking_params,
    headers_factory=build_headers,
)

# OpenCode Go（选择器写作 opencode-go/<model-id>）
# 可选模型：deepseek-v4.1-flash / deepseek-v4.1-flash-fast / kimi-k3.1-pro / kimi-k3.2-flash / muse-ember-1.1
OPENCODE_GO = Provider(
    base_url=OPENCODE_GO_BASE_URL,
    api_key=ENV.get("OPENCODE_API_KEY"),
    thinking_params=build_thinking_params,
    headers_factory=build_headers,
)

# 非 Go 模型列表接口
API_BASE = "https://opencode.ai/inference/v1"
# OpenCode Go 用量接口
GO_API_BASE = "https://opencode.ai/inference/go/v1"
TIMEOUT = 60.0
TZ = ZoneInfo("Asia/Shanghai")

STATUS_TEXT = {
    "ok": "正常",
    "rate-limited": "已限流",
}


def _headers(api_key: str | None) -> dict[str, str]:
    """使用指定 API Key 构造请求头。"""
    if not api_key:
        raise ValueError("Missing OPENCODE_API_KEY in .env")
    return {"Authorization": f"Bearer {api_key}"}


def _fetch_models(api_base: str, api_key: str | None) -> dict[str, str]:
    """从指定 API 地址获取模型列表，返回 {模型 id: 模型名称}。"""
    response = requests.get(
        f"{api_base}/models",
        headers=_headers(api_key),
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return {
        item["id"]: item.get("name", item["id"])
        for item in response.json().get("data", [])
        if item.get("type") == "chat"
    }


def fetch_models() -> dict[str, str]:
    """获取 OpenCode 当前可用的非 Go 模型，返回 {模型 id: 模型名称}。"""
    return _fetch_models(API_BASE, OPENCODE.api_key)


def fetch_go_models() -> dict[str, str]:
    """获取 OpenCode Go 当前可用的模型，返回 {模型 id: 模型名称}。"""
    return _fetch_models(GO_API_BASE, OPENCODE_GO.api_key)


def fetch_usage() -> dict:
    """获取 OpenCode Go 的剩余用量信息。"""
    response = requests.get(
        f"{GO_API_BASE}/usage",
        headers=_headers(OPENCODE_GO.api_key),
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return response.json().get("usage", {})


def format_models(models: dict[str, str], title: str = "可用模型：") -> str:
    """将模型列表格式化为带标题的便于阅读的文本。"""
    lines = "\n".join(f"- {name} ({model_id})" for model_id, name in models.items())
    return f"{title}\n{lines}"


def _format_reset(value: str | None) -> str:
    """将 ISO 8601 重置时间转为北京时间。"""
    if not value:
        return ""
    reset = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TZ)
    return reset.strftime("%Y-%m-%d %H:%M")


def format_usage(usage: dict) -> str:
    """将剩余用量信息格式化为多行中文描述。"""
    labels = {"rolling": "滚动窗口", "weekly": "每周", "monthly": "每月"}
    lines = []
    for key, label in labels.items():
        info = usage.get(key)
        if not info or "percent" not in info:
            continue
        remaining = max(0, round(100 - info["percent"], 2))
        status = STATUS_TEXT.get(info.get("status"), info.get("status", "未知"))
        reset = _format_reset(info.get("resetsAt"))
        suffix = f"，重置于 {reset}" if reset else ""
        lines.append(f"- {label}剩余 {remaining:g}%（{status}{suffix}）")
    if not lines:
        return "剩余用量：暂无数据。"
    return "剩余用量：\n" + "\n".join(lines) + "。"


if __name__ == "__main__":
    print(format_models(fetch_models(), "OpenCode 可用模型："))
    print(format_models(fetch_go_models(), "OpenCode Go 可用模型："))
    print(format_usage(fetch_usage()))
