"""各模型服务商配置与查询工具（GLM、GPT 代码保留但暂不启用）。"""

from importlib import import_module

__all__ = ["DEEPSEEK", "OPENCODE", "OPENCODE_GO"]

_ATTRS = {
    "DEEPSEEK": (".deepseek", "DEEPSEEK"),
    "OPENCODE": (".opencode", "OPENCODE"),
    "OPENCODE_GO": (".opencode", "OPENCODE_GO"),
}


def __getattr__(name: str):
    if name in _ATTRS:
        module_name, attr = _ATTRS[name]
        return getattr(import_module(module_name, __name__), attr)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
