#!/usr/bin/env python3
# 智谱 GLM 模型配置（通过 OpenAI 兼容接口接入）

from typing import Any

if __package__:
    from .config import ENV, Provider
else:
    from config import ENV, Provider

# 强制思考模型：传入 thinking.type=disabled 会报错
GLM_FORCED_THINKING_MODELS = ("glm-5.4", "glm-5.3")

# GLM-5.4 / GLM-5.3 系列：仅支持 max / high / low，其余输入会报错
GLM_STRICT_EFFORT_MAP = {
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "max",
    "max": "max",
    "ultra": "max",
}

# GLM-5.2：支持 max / xhigh / high / medium / low / minimal，
# 服务端会把 low/medium 映射为 high、xhigh 映射为 max，minimal 代表放弃思考
GLM_52_EFFORT_MAP = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "max",
}


def _match_model_prefix(lower_model: str, prefixes: tuple[str, ...]) -> bool:
    """按版本号边界匹配模型名称，避免如 glm-5.2 误匹配 glm-5.20。"""
    return any(
        lower_model == prefix or lower_model.startswith(f"{prefix}-")
        for prefix in prefixes
    )


def build_thinking_params(
    model_name: str, thinking: bool, effort: str
) -> dict[str, Any]:
    """构造 GLM 深度思考模式与强度参数。"""
    lower_model = model_name.lower()
    is_forced_thinking = _match_model_prefix(
        lower_model, GLM_FORCED_THINKING_MODELS
    )

    if not thinking and is_forced_thinking:
        raise ValueError(f"模型 {model_name} 强制开启深度思考，不支持 thinking=False")

    params: dict[str, Any] = {
        "extra_body": {
            "thinking": {"type": "enabled" if thinking else "disabled"}
        }
    }

    if thinking:
        if is_forced_thinking:
            params["reasoning_effort"] = GLM_STRICT_EFFORT_MAP[effort]
        elif _match_model_prefix(lower_model, ("glm-5.2",)):
            params["reasoning_effort"] = GLM_52_EFFORT_MAP[effort]
        # 更早模型不支持 reasoning_effort，仅传 thinking 开关

    return params


# 智谱 GLM 服务商配置（通过 OpenAI 兼容接口接入）
GLM = Provider(
    base_url="https://open.bigmodel.cn/api/paas/v4",
    api_key=ENV.get("ZAI_API_KEY"),
    thinking_params=build_thinking_params,
)
