"""audio.level_normalize 的配置模型与解析（issue #12）。

单独一层是为了让 level_normalize.py 只装「测量 + 增益数学」，配置校验的所有非法
情形（范围、hop > window、类型）能在不动音频代码的前提下单测。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .config_util import as_float
from .core import PipelineError

DEFAULT_WINDOW_SEC = 1.0
DEFAULT_HOP_SEC = 0.1
DEFAULT_MAX_GAIN_DB = 8.0
DEFAULT_SMOOTH_SEC = 0.35


@dataclass(frozen=True)
class LevelNormConfig:
    """config.yaml 中 audio.level_normalize 的解析结果。"""

    enabled: bool = True
    window_sec: float = DEFAULT_WINDOW_SEC
    hop_sec: float = DEFAULT_HOP_SEC
    max_gain_db: float = DEFAULT_MAX_GAIN_DB
    smooth_sec: float = DEFAULT_SMOOTH_SEC


def parse_level_norm_config(raw: Any) -> LevelNormConfig:
    """解析 audio.level_normalize；缺省即「开启、1 s 窗、±8 dB、0.35 s 平滑」。"""
    if raw is None:
        return LevelNormConfig()
    if not isinstance(raw, Mapping):
        raise PipelineError(
            f"config 的 audio.level_normalize 必须是 mapping，当前是 {type(raw).__name__}"
        )

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PipelineError(
            f"audio.level_normalize.enabled 必须是 true/false，当前是 {enabled!r}"
        )

    window = as_float(raw.get("window_sec"), "audio.level_normalize.window_sec", DEFAULT_WINDOW_SEC)
    if not 0.2 <= window <= 3.0:
        raise PipelineError(
            f"audio.level_normalize.window_sec 必须在 0.2..3.0 之间，当前是 {window}"
        )

    hop = as_float(raw.get("hop_sec"), "audio.level_normalize.hop_sec", DEFAULT_HOP_SEC)
    if not 0.02 <= hop <= 0.5:
        raise PipelineError(f"audio.level_normalize.hop_sec 必须在 0.02..0.5 之间，当前是 {hop}")
    if hop > window:
        raise PipelineError(
            f"audio.level_normalize.hop_sec（{hop}）不能大于 window_sec（{window}）"
        )

    max_gain = as_float(raw.get("max_gain_db"), "audio.level_normalize.max_gain_db",
                        DEFAULT_MAX_GAIN_DB)
    if not 0.0 <= max_gain <= 24.0:
        raise PipelineError(
            f"audio.level_normalize.max_gain_db 必须在 0..24 之间，当前是 {max_gain}"
        )

    smooth = as_float(raw.get("smooth_sec"), "audio.level_normalize.smooth_sec",
                      DEFAULT_SMOOTH_SEC)
    if not 0.0 <= smooth <= 3.0:
        raise PipelineError(f"audio.level_normalize.smooth_sec 必须在 0..3 之间，当前是 {smooth}")

    return LevelNormConfig(enabled=enabled, window_sec=window, hop_sec=hop,
                           max_gain_db=max_gain, smooth_sec=smooth)
