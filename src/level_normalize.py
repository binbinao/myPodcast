"""句/≈1 s 窗短时电平归一：纯增益、不压动态（issue #12）。

为什么是这里
-----------
逐句音量阶梯产生在 TTS 段与段之间（5 个 backend 各自 concat），整集后处理是唯一
不动 backend 契约的接缝。做法只有一条：按「局部电平 vs 整集参考」给每段时间一个
纯增益（乘一个数），不改变波形形状 —— 动态范围、瞬态、重音都不受影响。

为什么不是 loudnorm / acompressor
--------------------------------
整集 loudnorm 只看积分响度，逐句阶梯会原样留下（实测 LRA=3 只能压到 3.4 LU）；
acompressor 会压动态，且对句界不敏感。二者都不能替代「按位置给增益」。

算法
----
1. 逐窗 RMS（astats, 窗口 = audio.level_normalize.hop_sec）→ 重采样到统一 hop 网格
2. 1 s 窗能量均值 = 局部电平（对句内起伏不敏感，跟的是「这一句多大声」）
3. 参考电平 = 活跃帧（max-30 dB 以内）处局部电平的中位数；增益 = 参考 - 局部电平
4. 静音/近静音帧不外推增益（前向/后向填充），避免把呼吸和底噪抬起来
5. 增益序列做前向+后向 EMA 平滑（smooth_sec，双向 → 无相位延迟），再 clamp ±max_gain_db
6. 曲线写入低采样率 f32 文件，aresample 到 48 kHz 后用 amultiply 乘回原信号

失败语义：任何一步失败抛 PipelineError，调用方保留原文件（不发布半成品）。
"""
from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

from .core import PipelineError
from .ffmpeg_util import probe_duration, run
from .level_norm_config import (  # noqa: F401 - LevelNormConfig/parse_* 是本模块对外 API
    DEFAULT_HOP_SEC,
    DEFAULT_MAX_GAIN_DB,
    DEFAULT_SMOOTH_SEC,
    DEFAULT_WINDOW_SEC,
    LevelNormConfig,
    parse_level_norm_config,
)
from .log import logger as log

PCM_SAMPLE_RATE = 48000
ACTIVE_RANGE_DB = 30.0      # 距最响帧 30 dB 以内算「活跃」；更低的当静音
MIN_ACTIVE_RATIO = 0.1      # 活跃帧占比低于此值 → 没有可信参考电平，跳过
MIN_ACTIVE_FRAMES = 3       # 活跃帧绝对值下限（短素材按比例算会少于 3 帧）
MIN_GAIN_DB = 0.1           # 全部增益都小于此值时不做乘法（省一次重采样）
MIN_SOURCE_WINDOWS = 1.5    # 素材短于这么多个窗 → 参考电平不可信，跳过

_FRAME_RE = r"pts_time:\s*([0-9.]+)"
_LEVEL_RE = r"lavfi\.astats\.Overall\.RMS_level=(-?[0-9.]+|-?inf)"


# ---------------------------------------------------------------------------
# 电平测量（ffmpeg astats，纯 Python 侧不碰逐样本 PCM）
# ---------------------------------------------------------------------------
def measure_levels(path: Path, *, hop_sec: float) -> list[float]:
    """逐窗 RMS（dBFS），窗长 = hop_sec。返回时间顺序、步长 hop_sec 的序列。

    用 asetnsamples 把帧切齐到 hop_sec 再 astats(reset=1)：astats 的 length 选项是
    「样本数」而不是秒，直接写 length=0.1 会退化成逐帧（约 21 ms）RMS —— 那是逐帧
    噪声而不是「这一句多大声」，实测会把增益曲线带成 ±6 dB 的抖动，反而制造抽吸。
    """
    frames = max(1, int(round(hop_sec * PCM_SAMPLE_RATE)))
    proc = run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(Path(path)),
         "-af", (f"aresample={PCM_SAMPLE_RATE},"
                 "aformat=sample_fmts=fltp:channel_layouts=mono,"
                 f"asetnsamples=n={frames},astats=metadata=1:reset=1,"
                 "ametadata=mode=print:file=-"),
         "-f", "null", "-"],
        step=f"测量逐窗电平 {Path(path).name}",
    )

    times: list[float] = []
    levels: list[float] = []
    pending_t: float | None = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("frame:"):
            m = re.search(_FRAME_RE, line)
            pending_t = float(m.group(1)) if m else None
        elif line.startswith("lavfi.astats.Overall.RMS_level="):
            raw = line.split("=", 1)[1].strip()
            if pending_t is not None:
                times.append(pending_t)
                levels.append(-120.0 if "inf" in raw else float(raw))
            pending_t = None
    if not levels:
        raise PipelineError(f"无法从 astats 输出解析电平: {Path(path).name}")

    duration = probe_duration(Path(path))
    n = max(1, int(math.ceil(duration / hop_sec)))
    out: list[float] = []
    j = 0
    for k in range(n):
        t = k * hop_sec
        # 末帧（times[-1]）通常是被 astats 截断的部分窗，落点不稳，始终不作为对齐目标，
        # 否则最后一段会被前面某帧的 RMS 顶替。
        while j + 1 < len(times) - 1 and times[j + 1] <= t:
            j += 1
        out.append(levels[j])
    return out


# ---------------------------------------------------------------------------
# 增益估计（纯函数，单测不需要 ffmpeg）
# ---------------------------------------------------------------------------
def energy_mean_levels(levels: list[float], window_frames: int) -> list[float]:
    """窗内能量均值（dB -> 线性功率 -> 平均 -> dB），与 ebur128 I 的能量口径一致。

    为什么不用 dB 中位数：语音的 dB 分布是右偏的，中位数低估「响度密度高」的段落，
    实测同一集极差只从 4.45 降到 3.47 LU；换成能量均值后同一集降到 0.68 LU。
    """
    win = min(max(1, int(window_frames)), len(levels) or 1)
    n = len(levels)
    if win == 1 or n == 0:
        return list(levels)
    # 中心对齐但长度恒为 win 帧（奇数窗天生对称；偶数窗左少右多一帧），
    # 不用 i-half..i+half 那种写法：win 为偶数时会多算一帧，1 s/0.1 s 实际成 1.1 s。
    left = (win - 1) // 2
    last_lo = max(0, n - win)
    power = [10.0 ** (v / 10.0) for v in levels]
    prefix = [0.0] * (n + 1)
    for i, p in enumerate(power):
        prefix[i + 1] = prefix[i] + p
    out: list[float] = []
    for i in range(n):
        lo = min(max(0, i - left), last_lo)
        hi = lo + win
        out.append(10.0 * math.log10(max(1e-12, (prefix[hi] - prefix[lo]) / win)))
    return out


def smooth_gains(gains: list[float], *, hop_sec: float, smooth_sec: float) -> list[float]:
    """前向 + 后向 EMA（零相位）：smooth_sec 是时间常数，不是硬窗口。"""
    if smooth_sec <= 0 or not gains:
        return list(gains)
    alpha = 1.0 - math.exp(-hop_sec / smooth_sec)
    fwd: list[float] = []
    prev = gains[0]
    for g in gains:
        prev = alpha * g + (1 - alpha) * prev
        fwd.append(prev)
    bwd: list[float] = [0.0] * len(gains)
    prev = fwd[-1]
    for i in range(len(gains) - 1, -1, -1):
        prev = alpha * fwd[i] + (1 - alpha) * prev
        bwd[i] = prev
    return bwd


def estimate_gains(levels: list[float], cfg: LevelNormConfig) -> list[float]:
    """按局部电平与整集参考之差给出逐帧增益（dB）。全静音/参考不可信时返回 []。"""
    if not levels:
        return []
    win_frames = max(1, int(round(cfg.window_sec / cfg.hop_sec)))
    local = energy_mean_levels(levels, win_frames)

    # 活跃判定用「原始逐帧电平」而不是窗内均值：静音帧一旦被窗里的语音拉高，
    # 就会被误判成活跃段，然后按 ref 抬 +max_gain（呼吸/底噪被顶起来）。
    loudest = max(levels)
    active_thr = loudest - ACTIVE_RANGE_DB
    active = [i for i, v in enumerate(levels) if v >= active_thr]
    if len(active) < max(MIN_ACTIVE_FRAMES, int(len(local) * MIN_ACTIVE_RATIO)):
        return []

    ref = median([local[i] for i in active])

    raw: list[float | None] = [None] * len(local)
    for i in active:
        raw[i] = max(-cfg.max_gain_db, min(cfg.max_gain_db, ref - local[i]))

    # 静音帧不外推增益：先前向填充（沿用上一条的增益），开头没有前值时后向填充。
    # 若直接按 ref - (-90dB) 算，每段停顿都会把呼吸/底噪顶到 +max_gain_db。
    last: float | None = None
    for i, g in enumerate(raw):
        if g is None:
            raw[i] = last
        else:
            last = g
    nxt: float | None = None
    for i in range(len(raw) - 1, -1, -1):
        if raw[i] is None:
            raw[i] = nxt
        else:
            nxt = raw[i]
    filled = [0.0 if g is None else g for g in raw]

    smoothed = smooth_gains(filled, hop_sec=cfg.hop_sec, smooth_sec=cfg.smooth_sec)
    return [max(-cfg.max_gain_db, min(cfg.max_gain_db, g)) for g in smoothed]


# ---------------------------------------------------------------------------
# 应用增益（低采样率控制信号 x 原信号）
# ---------------------------------------------------------------------------
def apply_gain_curve(src: Path, dst: Path, gains: list[float], *, hop_sec: float) -> None:
    """把逐帧增益乘回原信号，输出 48 kHz / mono / pcm_f32le。"""
    src, dst = Path(src), Path(dst)
    if not gains:
        raise PipelineError("增益序列为空，拒绝应用")
    rate = max(1, int(round(1.0 / hop_sec)))
    curve = [10.0 ** (g / 20.0) for g in gains]
    curve += [curve[-1]] * rate  # 尾部补 1 s，保证 amultiply 按音频长度截断

    raw = bytearray()
    for v in curve:
        raw += struct.pack("<f", v)
    curve_path = dst.with_suffix(".curve.f32")
    curve_path.write_bytes(bytes(raw))
    try:
        run(
            ["ffmpeg", "-y", "-hide_banner", "-nostats",
             "-i", str(src),
             "-f", "f32le", "-ar", str(rate), "-ac", "1", "-i", str(curve_path),
             "-filter_complex",
             (f"[0:a]aresample={PCM_SAMPLE_RATE},"
              "aformat=sample_fmts=fltp:channel_layouts=mono[a];"
              f"[1:a]aresample={PCM_SAMPLE_RATE},"
              "aformat=sample_fmts=fltp:channel_layouts=mono[g];"
              "[a][g]amultiply[out]"),
             "-map", "[out]", "-ar", str(PCM_SAMPLE_RATE), "-ac", "1",
             "-c:a", "pcm_f32le", str(dst)],
            step=f"应用短时电平增益 {src.name}",
        )
    finally:
        curve_path.unlink(missing_ok=True)


def _decode_to_pcm(src: Path, dst: Path) -> None:
    run(
        ["ffmpeg", "-y", "-hide_banner", "-nostats", "-i", str(src),
         "-ar", str(PCM_SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_f32le", str(dst)],
        step=f"解码 {src.name}",
    )


def normalize_levels(src: Path, dst: Path, cfg: LevelNormConfig) -> dict[str, Any]:
    """对 src 做短时电平归一，写 dst；返回摘要（applied / 帧数 / 增益跨度 / 原因）。"""
    src, dst = Path(src), Path(dst)
    duration = probe_duration(src)
    if duration < cfg.window_sec * MIN_SOURCE_WINDOWS:
        _decode_to_pcm(src, dst)
        return {"applied": False, "reason": "素材短于 1.5 个窗，参考电平不可信，已跳过",
                "frames": 0, "gain_span_db": 0.0, "max_gain_db": None}

    levels = measure_levels(src, hop_sec=cfg.hop_sec)
    gains = estimate_gains(levels, cfg)
    if not gains:
        _decode_to_pcm(src, dst)
        return {"applied": False, "reason": "没有可信的活跃段，已跳过",
                "frames": len(levels), "gain_span_db": 0.0, "max_gain_db": None}

    span = max(gains) - min(gains)
    if max(abs(g) for g in gains) < MIN_GAIN_DB:
        _decode_to_pcm(src, dst)
        return {"applied": False, "reason": "电平已均匀，无需增益",
                "frames": len(gains), "gain_span_db": round(span, 2), "max_gain_db": None}

    apply_gain_curve(src, dst, gains, hop_sec=cfg.hop_sec)
    info = {"applied": True, "frames": len(gains), "gain_span_db": round(span, 2),
            "max_gain_db": round(max(abs(g) for g in gains), 2), "reason": None}
    log.debug(f"[level] {src.name} 短时归一：增益跨度 {span:.1f} dB（clamp ±{cfg.max_gain_db}）")
    return info
