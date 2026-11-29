"""config.yaml 字段的严格解析助手（audio_post 与 level_normalize 共用）。

两个模块都要把 YAML 里的数字读成 float，并且非法时给同一句错误；复制两份时
一旦有人改了错误文案，用户看到的提示就会随字段来源而变。
"""
from __future__ import annotations

from typing import Any

from .core import PipelineError


def as_float(raw: Any, field: str, default: float) -> float:
    """把 config 里的数字读成 float；None 用 default，类型错就抛 PipelineError。"""
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError) as e:
        raise PipelineError(f"config 的 {field} 必须是数字，当前是 {raw!r}") from e
