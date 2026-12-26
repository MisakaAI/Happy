#!/usr/bin/env python3
# DeepSeek API 工具：查询支持的模型列表与账户余额（用量）

from typing import Any

import requests

if __package__:
    from .config import ENV, Provider
else:
    from config import ENV, Provider

BASE_URL = "https://api.deepseek.com"
TIMEOUT = 60.0

# DeepSeek 文档映射：请求值仅发送 low / high / max
DEEPSEEK_EFFORT_MAP = {
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
    "ultra": "max",
}


def build_thinking_params(
    model_name: str, thinking: bool, effort: str
) -> dict[str, Any]:
    """构造 DeepSeek 思考模式与强度参数。"""
    params: dict[str, Any] = {
        "extra_body": {"thinking": {"type": "enabled" if thinking else "disabled"}}
    }
    if thinking:
        params["reasoning_effort"] = DEEPSEEK_EFFORT_MAP[effort]
    return params


# DeepSeek 服务商配置（通过 OpenAI 兼容接口接入）
DEEPSEEK = Provider(
    base_url=BASE_URL,
    api_key=ENV.get("DEEPSEEK_API_KEY"),
    thinking_params=build_thinking_params,
)


def _headers() -> dict[str, str]:
    """使用 DEEPSEEK_API_KEY 构造请求头。"""
    if not DEEPSEEK.api_key:
        raise ValueError("Missing DEEPSEEK_API_KEY in .env")
    return {"Authorization": f"Bearer {DEEPSEEK.api_key}"}


def fetch_models() -> dict[str, str]:
    """获取 DeepSeek 当前支持的模型，返回 {模型 id: 模型名称}。"""
    response = requests.get(
        f"{BASE_URL}/models",
        headers=_headers(),
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return {
        item["id"]: item.get("name", item["id"])
        for item in response.json().get("data", [])
    }


def fetch_balance() -> dict:
    """获取 DeepSeek 账户余额与用量信息。"""
    response = requests.get(
        f"{BASE_URL}/user/balance",
        headers=_headers(),
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


# 常见货币符号映射，未列出的货币不显示符号
CURRENCY_SYMBOLS = {
    "CNY": "¥",
    "USD": "$",
    "EUR": "€",
    "JPY": "¥",
    "HKD": "HK$",
    "GBP": "£",
    "KRW": "₩",
    "TWD": "NT$",
    "SGD": "S$",
    "AUD": "A$",
    "CAD": "C$",
}


def _money(amount: str, currency: str) -> str:
    """根据货币标识拼接对应符号与金额。"""
    symbol = CURRENCY_SYMBOLS.get(currency)
    if symbol is not None:
        return f"{symbol}{amount}"
    return f"{currency} {amount}" if currency else amount


def format_balance(balance: dict) -> str:
    """将余额信息格式化为中文描述。"""
    status = "可用" if balance.get("is_available") else "不可用"
    infos = "；".join(
        f"总余额 {_money(info['total_balance'], info['currency'])}"
        f"（赠送 {_money(info['granted_balance'], info['currency'])}，"
        f"充值 {_money(info['topped_up_balance'], info['currency'])}）"
        for info in balance.get("balance_infos", [])
    )
    if not infos:
        return f"账户状态：{status}（无余额信息）。"
    return f"账户状态：{status}\n{infos}。"


def format_models(models: dict[str, str]) -> str:
    """将模型列表格式化为便于阅读的文本。"""
    return "\n".join(f"- {name} ({model_id})" for model_id, name in models.items())


if __name__ == "__main__":
    print("支持的模型：")
    print(format_models(fetch_models()))
    print(format_balance(fetch_balance()))
