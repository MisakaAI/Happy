#!/usr/bin/env python3
# 大模型服务商配置基类，各服务均兼容 OpenAI 接口规范。

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

# 读取项目根目录 .env 文件中的环境变量，统一用于获取各模型的 API 密钥
ENV = dotenv_values(Path(__file__).resolve().parents[2] / ".env")

# 统一的思考强度取值，各服务商按自身规则映射
EFFORT_VALUES = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")

# 根据模型名、思考开关与强度生成服务商特有的请求参数
ThinkingParamsBuilder = Callable[[str, bool, str], dict[str, Any]]
# 每次对话动态生成服务商特有的默认请求头
HeadersFactory = Callable[[], dict[str, str]]


@dataclass(frozen=True)  # frozen=True 使配置实例不可变，避免运行时被误改
class Provider:
    """模型服务商配置，各服务均兼容 OpenAI 接口规范。"""

    api_key: str | None = field(repr=False)  # API 密钥（从 .env 读取，避免日志泄漏）
    base_url: str | None = None  # 服务地址，None 表示使用官方默认地址
    thinking_params: ThinkingParamsBuilder | None = None  # 思考参数构造器
    headers_factory: HeadersFactory | None = None  # 动态请求头构造器
