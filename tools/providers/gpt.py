#!/usr/bin/env python3
# OpenAI 官方模型配置

from typing import Any

if __package__:
    from .config import ENV, Provider
else:
    from config import ENV, Provider

# OpenAI Chat Completions 支持 none / minimal / low / medium / high / xhigh
OPENAI_EFFORT_MAP = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
    "ultra": "xhigh",
}


def build_thinking_params(
    model_name: str, thinking: bool, effort: str
) -> dict[str, Any]:
    """构造 OpenAI 推理强度参数。"""
    return {
        "reasoning_effort": OPENAI_EFFORT_MAP[effort] if thinking else "none"
    }


# OpenAI 官方服务商配置
GPT = Provider(
    api_key=ENV.get("OPENAI_API_KEY"),
    thinking_params=build_thinking_params,
)
