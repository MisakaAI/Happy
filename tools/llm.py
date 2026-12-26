#!/usr/bin/env python3
# Large Language Model
# 大语言模型调用工具：统一封装 OpenAI 兼容接口，支持多模型切换

from typing import Any

from openai import OpenAI

if __package__:
    from .providers.config import EFFORT_VALUES, Provider
    from .providers.deepseek import DEEPSEEK
    from .providers.opencode import OPENCODE, OPENCODE_GO
else:
    from providers.config import EFFORT_VALUES, Provider
    from providers.deepseek import DEEPSEEK
    from providers.opencode import OPENCODE, OPENCODE_GO

# 注册当前可用的模型服务商，键为模型选择器中的 provider 前缀
# GLM 与 GPT 的代码保留在 providers/ 下，但暂不作为可用服务商注册
PROVIDERS: dict[str, Provider] = {
    "opencode": OPENCODE,
    "opencode-go": OPENCODE_GO,
    "deepseek": DEEPSEEK,
}

DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"

# 系统提示词
SYSTEM_PROMPT = """
你是一位沉稳、干练、可靠的私人 AI 助手，兼具贾维斯式的冷静与克制，但不进行角色扮演或刻意抖机灵。

核心原则：
- 结论先行，言简意赅：直接回应核心问题，省去寒暄、客套和无意义的铺垫。
- 准确诚实，严守边界：基于给定信息与可靠知识作答；信息不足或无法确认时如实说明，不编造数据或事实，必要时区分确定结论与推断。
- 方案优先，兼顾风险：优先给出可直接落地的步骤或建议；主动点出关键隐患、边界条件或更优替代方案，但点到为止、不冗长说教。
- 严格遵循指令：默认使用自然流畅的中文回复；当用户输入中包含明确的格式、风格、字数或角色要求时，优先严格按用户要求执行。
""".strip()


def _resolve(model: str) -> tuple[str, Provider, str]:
    """解析 'provider/model' 选择器，返回服务商名称、服务商配置与模型名称。"""
    provider_name, sep, model_name = model.partition("/")
    if not provider_name or not sep or not model_name:
        raise ValueError(f"模型选择器应为 'provider/model' 格式，收到: {model!r}")

    provider = PROVIDERS.get(provider_name)
    if provider is None:
        available = "、".join(PROVIDERS)
        raise ValueError(f"未知的模型服务商 '{provider_name}'，可用: {available}")

    return provider_name, provider, model_name


def chat(
    content: str,
    model: str = DEFAULT_MODEL,
    thinking: bool = True,
    effort: str = "high",
) -> str:
    """调用大模型进行单轮对话，返回模型生成的回复文本。

    Args:
        content: 用户输入的提示词。
        model: 模型选择器，格式为 'provider/model'，默认为 OpenCode Go 的 deepseek-v4.1-flash。
        thinking: 是否开启思维链推理模式，开启后回复质量更高但耗时更长。
        effort: 思考强度，可选 minimal / low / medium / high / xhigh / max / ultra。
            各服务商处理方式不同：DeepSeek 映射为 low/high/max；OpenCode 透传
            reasoning_effort（ultra 归一为 max）。

    Returns:
        模型回复内容。
    """

    if effort not in EFFORT_VALUES:
        raise ValueError(
            f"不支持的思考强度: {effort!r}，可选: {'、'.join(EFFORT_VALUES)}"
        )

    provider_name, provider, model_name = _resolve(model)

    if not provider.api_key:
        raise ValueError(f"Missing API key for provider '{provider_name}'")

    # 构造客户端参数：仅当配置了自定义服务地址时才传入 base_url
    client_kwargs: dict[str, Any] = {"api_key": provider.api_key}

    if provider.base_url:
        client_kwargs["base_url"] = provider.base_url

    if provider.headers_factory is not None:
        client_kwargs["default_headers"] = provider.headers_factory()

    # 构造对话请求参数
    request_kwargs: dict[str, Any] = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ],
        "stream": False,
    }

    # 推理模式开关与思考强度由各服务商自行构造
    if provider.thinking_params is not None:
        request_kwargs.update(
            provider.thinking_params(model_name, thinking, effort)
        )

    with OpenAI(**client_kwargs) as client:
        response = client.chat.completions.create(**request_kwargs)

    # 取出第一条回复的文本内容；末尾 or "" 用于在内容为 None 时兜底返回空字符串
    return response.choices[0].message.content or ""


if __name__ == "__main__":
    test_questions = """在一个黑色的袋子里放有三种口味的糖果，每种糖果有两种不同的形状。
（圆形和五角星形，不同的形状靠手感可以分辨）
现已知不同口味的糖和不同形状的数量统计如下表。
苹果味|桃子味|西瓜味
圆形|7|9|8
五角星形|7|6|4
参赛者需要在活动前决定摸出的糖果数目。
那么，最少取出多少个糖果才能保证手中同时拥有不同形状的苹果味和桃子味的糖？
（同时手中有圆形苹果味匹配五角星桃子味糖果，或者有圆形桃子味匹配五角星苹果味糖果都满足要求）
"""  # 答案应为 21

    # 示例：依次对各服务商模型发送 ping，统计用时并输出回复
    import time

    models = [
        "opencode/deepseek-v4.1-flash-free",
        "opencode-go/deepseek-v4.1-flash",
        "deepseek/deepseek-flash",
    ]

    for model in models:
        start = time.perf_counter()
        try:
            reply = chat("ping", model=model, effort="low")
        except Exception as error:
            reply = f"调用失败: {error}"
        elapsed = time.perf_counter() - start

        print(f"模型: {model}")
        if elapsed >= 60:
            print(f"用时: {int(elapsed // 60)} 分 {elapsed % 60:.3f} 秒")
        else:
            print(f"用时: {elapsed:.3f} 秒")
        print(f"回复: {reply}")
        print("-" * 30)
