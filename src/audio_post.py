"""成片音频后处理：Intro/Outro 拼接 + 响度标准化（EBU R128）。

为什么放在 build 流水线的这里
---------------------------
拼接发生在 5 个 TTS backend 内部，各自做了段间静音 + concat。整集后处理唯一干净的
接缝是 build_episode_audio() 返回之后（见 src/build.py 的 [3/5] 步骤），此时手上
已经是一个完整的 mp3。本模块只接收「一个 mp3 + config」，不改任何 backend 契约。

处理顺序
--------
1. 入参校验（ffmpeg/ffprobe 可用、intro/outro 存在且可解码）
2. 拼接：intro -> 正文 -> outro（acrossfade，audio.crossfade_sec 可配，0 = 硬切）
3. 两遍 loudnorm：先用第一遍测量值渲染 PCM，再按需用 offset 在 PCM 域校正
4. 编码 mp3（显式 44.1 kHz / mono / 128 kbps）并复测；mp3 编码本身可能带来
   0.4~0.5 LU 的衰减（低码率单声道尤其明显），若偏差超出容差，从 PCM 带增益再编码
   一次（两次都从 PCM 编码，不存在有损代际）
5. 临时文件 os.replace 原子替换；任何失败都保留旧 mp3、清掉临时文件

响度口径（重要）
---------------
输出保持单声道。单声道文件在立体声设备上会被复制成左右两路，能量 +3 dB，因此
loudnorm 必须开 dual_mono=true、目标仍是播客标准 -16 LUFS / -1.5 dBTP：
这样「按双声道播放时」是 -16 LUFS，而用普通单声道 ebur128 测大约 -19 LUFS。
验收与日志也统一用 dual_mono=true 复测，避免两种口径混用差 3 LU。

CLI
---
    python -m src.audio_post --backfill              # 回填 output/ 下全部存量成片
    python -m src.audio_post --backfill --only ai-chips::ep-04
    python -m src.audio_post --backfill --jobs 6      # 存量 88 集约 15 分钟
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Mapping

import yaml

from . import level_normalize
from .config_util import as_float
from .core import EXIT_PIPELINE_FAIL, PipelineError
from .ffmpeg_util import last_json, probe_duration, run
from .level_normalize import LevelNormConfig, parse_level_norm_config
from .log import logger as log

# --- 输出规格（写死，不进 config：整站一致性 > 单集灵活）--------------------
OUTPUT_SAMPLE_RATE = 44100
OUTPUT_BITRATE = "128k"
# 兜底码率阶梯：极少数内容在 TP=-1.5 时 loudnorm 只能到 ~-16.4 LUFS，
# 128k 编码再衰减 ~0.4 LU 就会掉出 0.5 容差；此时升码率（编码损失更小）而不是
# 加 limiter 压缩动态 —— 只有确实达不到目标的集才会用上高码率。
OUTPUT_BITRATE_LADDER = ("128k", "192k", "256k")
PCM_SAMPLE_RATE = 48000          # loudnorm 内部按 192 kHz 处理，PCM 中间件用 48 kHz

# --- 验收容差 ---------------------------------------------------------------
TOLERANCE_LU = 0.5               # PCM 域 |I - target| 超过此值 → offset 校正
ENCODE_TOLERANCE_LU = 0.3        # mp3 编码后 |I - target| 超过此值 → 从 PCM 补一次增益
TP_ENCODE_JITTER_DB = 0.05       # 编码可能带来 ~0.05 dB 峰值抬升，留作补增益的上限余量
MIN_GAIN_DB = 0.05               # 小于此值的增益补偿没有意义（编码一次的成本更高）
PEAK_LIMITED_MARGIN_DB = 0.15    # PCM 峰值距上限 <0.15 dB 视为「峰值受限」，才允许 limiter 顶推
LIMITER_MIN_DEV_LU = 0.15        # 响度差 >0.15 LU 才值得冒压动态的风险顶推
MAX_OFFSET_CORRECTIONS = 2       # PCM 域最多校正次数（不循环编码 mp3）
LIMITER_MAX_PUSH_DB = 1.0        # 峰值受限内容的 limiter 顶推上限（更大就明显压动态了）
LIMITER_TP_MARGIN_DB = 0.2       # alimiter 限的是采样峰值，真峰值通常高 0.1~0.2 dB

DEFAULT_TARGET_LUFS = -16.0
DEFAULT_TRUE_PEAK_DB = -1.5
DEFAULT_LRA = 11.0
DEFAULT_CROSSFADE_SEC = 0.5


def _measure_filter(*, dual_mono: bool) -> str:
    """测量滤镜。dual_mono=true 是「单声道在立体声设备上播放」的口径（+3 LU）。"""
    return f"loudnorm=print_format=json:dual_mono={'true' if dual_mono else 'false'}"


@dataclass(frozen=True)
class AudioConfig:
    """config.yaml 中 audio 节的解析结果（路径已解析为绝对路径）。"""

    loudnorm_enabled: bool = True
    target_lufs: float = DEFAULT_TARGET_LUFS
    true_peak_db: float = DEFAULT_TRUE_PEAK_DB
    lra: float = DEFAULT_LRA
    intro: Path | None = None
    outro: Path | None = None
    crossfade_sec: float = DEFAULT_CROSSFADE_SEC
    level_norm: LevelNormConfig = LevelNormConfig()

    @property
    def needs_processing(self) -> bool:
        """无 intro/outro、未开 loudnorm 且未开短时电平归一时为 False（build 完全跳过）。"""
        return (
            self.loudnorm_enabled
            or self.level_norm.enabled
            or self.intro is not None
            or self.outro is not None
        )


# ---------------------------------------------------------------------------
# 配置解析与启动前校验（fail fast）
# ---------------------------------------------------------------------------
def _as_path(value: Any, field: str, base_dir: Path) -> Path | None:
    if value in (None, ""):
        return None
    p = Path(str(value)).expanduser()
    p = (base_dir / p).resolve() if not p.is_absolute() else p.resolve()
    if not p.is_file():
        raise PipelineError(
            f"config 的 {field} 指向的文件不存在: {p}",
            hint="把 intro/outro 放到 assets/audio/ 下，或把该字段设为 null。",
        )
    return p


def _path_field(raw: Any, field: str) -> Any:
    """intro/outro 的取值：null、{path: ...}、或直接给路径字符串。

    字符串写法是最容易被写出来的形式；早先只认 mapping，写错时会被静默忽略
    （成品没片头也不报错），这里显式接受字符串、其余类型一律 fail fast。
    """
    if raw in (None, ""):
        return None
    if isinstance(raw, Mapping):
        return raw.get("path")
    if isinstance(raw, (str, os.PathLike)):
        return raw
    raise PipelineError(
        f"config 的 {field} 必须是 {{path: ...}}、路径字符串或 null，当前是 {raw!r}"
    )


def parse_audio_config(cfg: Mapping[str, Any], *, base_dir: Path | None = None) -> AudioConfig:
    """把 cfg["audio"] 解析成 AudioConfig。

    缺省值即「默认开启 loudnorm、无 intro/outro、crossfade 0.5s」——与 issue #4 的
    拍板一致。未配置 audio 节的旧 config 也按默认值走。
    """
    if not isinstance(cfg, Mapping):
        raise PipelineError(f"config 顶层必须是 mapping，当前是 {type(cfg).__name__}")
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    audio = cfg.get("audio") or {}
    if not isinstance(audio, Mapping):
        raise PipelineError("config 的 audio 节必须是 mapping")

    loud = audio.get("loudnorm") or {}
    if not isinstance(loud, Mapping):
        raise PipelineError("config 的 audio.loudnorm 必须是 mapping")

    enabled = loud.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PipelineError(f"config 的 audio.loudnorm.enabled 必须是 true/false，当前是 {enabled!r}")

    target = as_float(loud.get("target_lufs"), "audio.loudnorm.target_lufs", DEFAULT_TARGET_LUFS)
    if not -70.0 <= target <= -5.0:
        raise PipelineError(f"audio.loudnorm.target_lufs 必须在 -70..-5 之间，当前是 {target}")

    tp = as_float(loud.get("true_peak_db"), "audio.loudnorm.true_peak_db", DEFAULT_TRUE_PEAK_DB)
    if not -9.0 <= tp <= 0.0:
        raise PipelineError(f"audio.loudnorm.true_peak_db 必须在 -9..0 之间，当前是 {tp}")

    lra = as_float(loud.get("lra"), "audio.loudnorm.lra", DEFAULT_LRA)
    if not 1.0 <= lra <= 50.0:
        raise PipelineError(f"audio.loudnorm.lra 必须在 1..50 之间，当前是 {lra}")

    intro_val = _path_field(audio.get("intro"), "audio.intro")
    outro_val = _path_field(audio.get("outro"), "audio.outro")

    crossfade = as_float(audio.get("crossfade_sec"), "audio.crossfade_sec", DEFAULT_CROSSFADE_SEC)
    if crossfade < 0:
        raise PipelineError(f"audio.crossfade_sec 不能为负，当前是 {crossfade}")

    return AudioConfig(
        loudnorm_enabled=enabled,
        target_lufs=target,
        true_peak_db=tp,
        lra=lra,
        intro=_as_path(intro_val, "audio.intro.path", base),
        outro=_as_path(outro_val, "audio.outro.path", base),
        crossfade_sec=crossfade,
        level_norm=parse_level_norm_config(audio.get("level_normalize")),
    )


def validate_audio_config(cfg: Mapping[str, Any], *, base_dir: Path | None = None) -> AudioConfig:
    """build 开始前调用：解析配置 + 检查 ffmpeg/输入文件，失败即抛（不产出半成品）。"""
    acfg = parse_audio_config(cfg, base_dir=base_dir)
    if not acfg.needs_processing:
        return acfg
    _require_ffmpeg()
    for role, path in (("intro", acfg.intro), ("outro", acfg.outro)):
        if path is None:
            continue
        _probe_audio_stream(path, role=role)
        # acrossfade 会按较短的一侧截断：crossfade 不短于片头/片尾时整段被吃掉，
        # ffmpeg 不会报错，必须在开跑前拦下来（body 的时长要到 TTS 之后才知道，
        # 在 postprocess_episode 里补一条同样的校验）。
        dur = probe_duration(path)
        if acfg.crossfade_sec > 0 and dur <= acfg.crossfade_sec:
            raise PipelineError(
                f"{role} 时长 {dur:.2f}s 不大于 audio.crossfade_sec={acfg.crossfade_sec}s，"
                "acrossfade 会把整段吃掉",
                hint="缩短 audio.crossfade_sec，或换更长的 intro/outro。",
            )
    return acfg


# ---------------------------------------------------------------------------
# ffmpeg 基础
# ---------------------------------------------------------------------------
def _require_ffmpeg() -> None:
    missing = [p for p in ("ffmpeg", "ffprobe") if shutil.which(p) is None]
    if missing:
        raise PipelineError(
            "后处理需要 ffmpeg/ffprobe，未找到: " + ", ".join(missing),
            hint="安装 ffmpeg（macOS: brew install ffmpeg / Debian: apt install ffmpeg）后重试。",
        )


def _probe_audio_stream(path: Path, *, role: str = "input") -> None:
    if not path.is_file():
        raise PipelineError(f"{role} 音频不存在: {path}")
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0 or "audio" not in (proc.stdout or ""):
        raise PipelineError(
            f"{role} 不是可解码的音频文件: {path}",
            hint=(proc.stderr or "").strip()[-400:] or None,
        )


def probe_duration_sec(path: Path) -> int:
    """整秒时长（截断，manifest 的统一口径）。"""
    return int(probe_duration(path))


def measure(path: Path, *, dual_mono: bool = True) -> dict[str, float]:
    """测量 I/TP/LRA。

    dual_mono=True（默认）是「单声道在立体声设备上被复制成两路」的口径，也是验收口径；
    传 False 可得到 ffmpeg 对单声道文件的原始读数（通常比 dual_mono 低约 3 LU），
    只用于日志里给人工试听作参考。
    """
    proc = run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-af", _measure_filter(dual_mono=dual_mono), "-f", "null", "-"],
        step=f"测量 {path.name}",
    )
    data = last_json(proc.stderr or "", step=f"测量 {path.name}")
    return {
        "i": float(data["input_i"]),
        "tp": float(data["input_tp"]),
        "lra": float(data["input_lra"]),
        "thresh": float(data["input_thresh"]),
    }


# ---------------------------------------------------------------------------
# 滤镜图
# ---------------------------------------------------------------------------
def _loudnorm_args(acfg: AudioConfig, measured: dict[str, float] | None, offset: float) -> str:
    parts = [f"I={acfg.target_lufs}", f"TP={acfg.true_peak_db}", f"LRA={acfg.lra}"]
    if measured is not None:
        parts += [
            f"measured_I={measured['i']}",
            f"measured_TP={measured['tp']}",
            f"measured_LRA={measured['lra']}",
            f"measured_thresh={measured['thresh']}",
            f"offset={offset:.2f}",
            "linear=true",
        ]
    parts += ["dual_mono=true", "print_format=json"]
    return "loudnorm=" + ":".join(parts)


_BODY = "body"


def _concat_chain(acfg: AudioConfig, *, n_inputs: int) -> str:
    """构造「各输入归一化 mono/48k + intro->正文->outro 拼接」的滤镜串。

    输入顺序：intro（若有）-> 正文 -> outro（若有）；拼接结果标签固定为 [_BODY]。
    """
    parts = []
    for i in range(n_inputs):
        parts.append(
            f"[{i}:a]aresample={PCM_SAMPLE_RATE},"
            f"aformat=sample_fmts=fltp:channel_layouts=mono[s{i}]"
        )
    labels = [f"s{i}" for i in range(n_inputs)]

    if n_inputs == 1:
        parts.append(f"[s0]anull[{_BODY}]")
        return ";".join(parts)

    if acfg.crossfade_sec <= 0:
        joined = "".join(f"[{lab}]" for lab in labels)
        parts.append(f"{joined}concat=n={n_inputs}:v=0:a=1[{_BODY}]")
        return ";".join(parts)

    acc = labels[0]
    for k, nxt in enumerate(labels[1:], start=1):
        out = f"x{k}"
        parts.append(
            f"[{acc}][{nxt}]acrossfade=d={acfg.crossfade_sec}:c1=tri:c2=tri[{out}]"
        )
        acc = out
    parts.append(f"[{acc}]anull[{_BODY}]")
    return ";".join(parts)


def _ffmpeg_inputs(mp3: Path, acfg: AudioConfig) -> tuple[list[str], int]:
    """返回 (ffmpeg 输入参数, 输入个数)，顺序：intro（若有）-> 正文 -> outro（若有）。"""
    order: list[Path] = []
    if acfg.intro is not None:
        order.append(acfg.intro)
    order.append(mp3)
    if acfg.outro is not None:
        order.append(acfg.outro)
    args: list[str] = []
    for p in order:
        args += ["-i", str(p)]
    return args, len(order)


def _measure_chain_loudness(inputs: list[str], chain: str, mp3: Path) -> dict[str, float]:
    """pass 1：测量「拼接后、归一化前」的响度（intro/outro 也计入整体）。"""
    proc = run(
        ["ffmpeg", "-hide_banner", "-nostats", *inputs,
         "-filter_complex", chain + f";[{_BODY}]" + _measure_filter(dual_mono=True),
         "-f", "null", "-"],
        step=f"测量 {mp3.name}（第一遍）",
    )
    raw = last_json(proc.stderr or "", step=f"测量 {mp3.name}（第一遍）")
    return {
        "i": float(raw["input_i"]),
        "tp": float(raw["input_tp"]),
        "lra": float(raw["input_lra"]),
        "thresh": float(raw["input_thresh"]),
    }


def _render_pcm(
    inputs: list[str],
    chain: str,
    mp3: Path,
    acfg: AudioConfig,
    *,
    measured: dict[str, float] | None,
    offset: float = 0.0,
    gain_db: float = 0.0,
    limiter_push: float = 0.0,
) -> tuple[Path, str]:
    """渲染一版归一化后的 PCM，返回 (wav 路径, loudnorm 的 normalization_type)。"""
    stages = [_loudnorm_args(acfg, measured, offset)] if acfg.loudnorm_enabled else ["anull"]
    if gain_db:
        stages.append(f"volume={gain_db:.2f}dB")
    if limiter_push:
        # alimiter 限的是采样峰值，真峰值通常再高 0.1~0.2 dB，按 margin 收紧上限
        limit_lin = 10 ** ((acfg.true_peak_db - LIMITER_TP_MARGIN_DB) / 20)
        stages.append(
            f"volume={limiter_push:.2f}dB,"
            f"alimiter=limit={limit_lin:.4f}:attack=5:release=50:level=disabled"
        )
    render_chain = chain + f";[{_BODY}]" + ",".join(stages) + "[out]"

    wav = _new_tmp(mp3.parent, ".pp", ".wav")
    proc = run(
        ["ffmpeg", "-y", "-hide_banner", "-nostats", *inputs,
         "-filter_complex", render_chain, "-map", "[out]",
         "-ar", str(PCM_SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_f32le", str(wav)],
        step=f"渲染 PCM {mp3.name}",
    )
    norm_type = "unknown"
    if acfg.loudnorm_enabled:
        try:
            norm_type = str(last_json(proc.stderr or "", step="渲染 PCM")["normalization_type"])
        except (PipelineError, KeyError):
            pass  # 拿不到不影响产物，日志里保持 unknown
    return wav, norm_type


def _encode_mp3(wav: Path, out: Path, *, bitrate: str, gain_db: float = 0.0) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-i", str(wav),
           "-map_metadata", "-1", "-ar", str(OUTPUT_SAMPLE_RATE), "-ac", "1"]
    if gain_db:
        cmd += ["-af", f"volume={gain_db:.2f}dB"]
    cmd += ["-c:a", "libmp3lame", "-b:a", bitrate, str(out)]
    run(cmd, step=f"编码 mp3 {out.name}（{bitrate}）")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def postprocess_episode(
    mp3: Path,
    cfg: Mapping[str, Any] | AudioConfig,
    *,
    base_dir: Path | None = None,
) -> tuple[int, int] | None:
    """对一个成片 mp3 做 intro/outro + loudnorm，**原地替换**。

    返回 (duration_sec, size_bytes)（替换后重新测量）；当 audio.loudnorm.enabled
    为 false 且没有配置 intro/outro 时返回 None —— 调用方据此保持原行为（字节一致）。

    失败时抛 PipelineError，旧 mp3 原样保留，不写半成品；阶梯码率全部用尽仍不达标
    也抛错（静默发布一个「已知不合规」的成片比失败更糟）。
    """
    mp3 = Path(mp3)
    acfg = cfg if isinstance(cfg, AudioConfig) else parse_audio_config(cfg, base_dir=base_dir)
    if not acfg.needs_processing:
        return None

    _require_ffmpeg()
    _probe_audio_stream(mp3, role="正文")
    # 正文比 crossfade 还短时 acrossfade 会把整段吃掉，ffmpeg 不会报错，提前拦下
    if acfg.crossfade_sec > 0:
        body_dur = probe_duration(mp3)
        if body_dur <= acfg.crossfade_sec:
            raise PipelineError(
                f"正文时长 {body_dur:.2f}s 不大于 audio.crossfade_sec={acfg.crossfade_sec}s，"
                "acrossfade 会把整段吃掉",
                hint="缩短 audio.crossfade_sec，或换更长的 intro/outro。",
            )

    wav: Path | None = None
    tmp_mp3: Path | None = None
    body_norm: Path | None = None
    try:
        # 短时电平归一在整集 loudnorm 之前、只作用于正文（intro/outro 保持原样）：
        # 先把正文渲染成 48k mono PCM 并乘上逐句增益，再交给拼接+loudnorm 流程。
        body: Path = mp3
        if acfg.level_norm.enabled:
            body_norm = _new_tmp(mp3.parent, ".pp", ".wav")
            info = level_normalize.normalize_levels(mp3, body_norm, acfg.level_norm)
            log.debug(
                f"[audio] {mp3.name} 短时电平归一: applied={info['applied']} "
                f"frames={info['frames']} span={info['gain_span_db']}dB"
            )
            body = body_norm
        inputs, n_inputs = _ffmpeg_inputs(body, acfg)
        chain = _concat_chain(acfg, n_inputs=n_inputs)
        measured = (
            _measure_chain_loudness(inputs, chain, mp3) if acfg.loudnorm_enabled else None
        )
        offset = 0.0
        gain_db = 0.0
        norm_type = "unknown"
        got: dict[str, float] | None = None

        for attempt in range(MAX_OFFSET_CORRECTIONS + 1):
            if wav is not None:
                wav.unlink(missing_ok=True)
            wav, norm_type = _render_pcm(
                inputs, chain, mp3, acfg,
                measured=measured, offset=offset, gain_db=gain_db,
            )
            if not acfg.loudnorm_enabled:
                break
            got = measure(wav)
            log.debug(
                f"[audio] {mp3.name} PCM 复测 I={got['i']:.2f} TP={got['tp']:.2f} "
                f"(offset={offset:+.2f} gain={gain_db:+.2f} {norm_type}, 第 {attempt + 1} 次)"
            )
            in_target = abs(got["i"] - acfg.target_lufs) <= TOLERANCE_LU
            peak_ok = got["tp"] <= acfg.true_peak_db
            if in_target and peak_ok:
                break
            if attempt >= MAX_OFFSET_CORRECTIONS:
                log.warning(
                    f"[audio] {mp3.name} 响度未在 PCM 域收敛：I={got['i']:.1f} LUFS "
                    f"(target {acfg.target_lufs})，TP={got['tp']:.1f} dBTP"
                )
                break
            dev = acfg.target_lufs - got["i"]
            # ffmpeg 9.x 在 linear=true 且给了 measured_* 时会忽略 offset（实测），
            # 只有 dynamic 模式才吃 offset —— linear 只能改增益后重渲。
            if norm_type == "linear":
                gain_db += dev
            else:
                offset += dev

        if acfg.loudnorm_enabled and got is not None:
            dev = acfg.target_lufs - got["i"]
            peak_limited = got["tp"] >= acfg.true_peak_db - PEAK_LIMITED_MARGIN_DB
            if dev > LIMITER_MIN_DEV_LU and peak_limited:
                push = min(dev, LIMITER_MAX_PUSH_DB)
                log.debug(f"[audio] {mp3.name} 峰值受限，limiter 顶推 {push:+.2f} dB")
                if wav is not None:
                    wav.unlink(missing_ok=True)
                wav, norm_type = _render_pcm(
                    inputs, chain, mp3, acfg,
                    measured=measured, offset=offset, gain_db=gain_db, limiter_push=push,
                )
                got = measure(wav)

        if wav is None:  # pragma: no cover - 循环必然赋值
            raise PipelineError(f"无法为 {mp3.name} 渲染 PCM")

        tmp_mp3 = _new_tmp(mp3.parent, ".pp", ".mp3")
        if acfg.loudnorm_enabled:
            # 先按 128k 编码；若响度/峰值仍掉出容差，升到更高码率再试（编码损失小）。
            # 每次编码都直接来自同一份 PCM，没有代际损失。
            chosen: tuple[str, dict[str, float]] | None = None
            final: dict[str, float] | None = None
            for bitrate in OUTPUT_BITRATE_LADDER:
                _encode_mp3(wav, tmp_mp3, bitrate=bitrate)
                final = measure(tmp_mp3)
                # mp3 低码率编码会轻微衰减响度和峰值（实测 128k mono 约 0.4~0.5 LU）；
                # 超出容差就从同一份 PCM 带增益再编码一次，无代际损失。
                dev = acfg.target_lufs - final["i"]
                # 补增益不能把峰值推过线：编码抖动留 TP_ENCODE_JITTER_DB 余量
                tp_room = (acfg.true_peak_db - TP_ENCODE_JITTER_DB) - final["tp"]
                if abs(dev) > ENCODE_TOLERANCE_LU or final["tp"] > acfg.true_peak_db:
                    gain = dev if dev < 0 else min(dev, tp_room)
                    if abs(gain) >= MIN_GAIN_DB:
                        log.debug(
                            f"[audio] {mp3.name} 编码后偏差 {dev:+.2f} LU，按 {gain:+.2f} dB 重编码"
                        )
                        _encode_mp3(wav, tmp_mp3, gain_db=gain, bitrate=bitrate)
                        final = measure(tmp_mp3)
                in_target = abs(final["i"] - acfg.target_lufs) <= TOLERANCE_LU
                peak_ok = final["tp"] <= acfg.true_peak_db
                if in_target and peak_ok:
                    chosen = (bitrate, final)
                    if bitrate != OUTPUT_BITRATE:
                        log.info(f"[audio] {mp3.name} 用 {bitrate} 编码才满足响度/峰值目标")
                    break
                log.debug(
                    f"[audio] {mp3.name} {bitrate} 后 I={final['i']:.2f} "
                    f"(目标 {acfg.target_lufs})，升码率重试"
                )
            if chosen is None:
                i_now = final["i"] if final is not None else float("nan")
                tp_now = final["tp"] if final is not None else float("nan")
                raise PipelineError(
                    f"后处理未达标：I={i_now:.1f} LUFS（目标 {acfg.target_lufs}±{TOLERANCE_LU}），"
                    f"TP={tp_now:.2f} dBTP（上限 {acfg.true_peak_db}）",
                    hint="素材峰值过密（如连续强冲击音）时无法在不压动态的前提下达标；"
                    "检查源音频或下调 audio.loudnorm.target_lufs 后重试。",
                )
            final = chosen[1]
            plain = measure(tmp_mp3, dual_mono=False)
            log.info(
                f"[audio] {mp3.name}: I={final['i']:.1f} LUFS / TP={final['tp']:.1f} dBTP "
                f"(target {acfg.target_lufs}/{acfg.true_peak_db}, dual_mono, "
                f"{norm_type}；单声道口径 I={plain['i']:.1f})"
            )
        else:
            _encode_mp3(wav, tmp_mp3, bitrate=OUTPUT_BITRATE)

        os.replace(tmp_mp3, mp3)
        tmp_mp3 = None
        return probe_duration_sec(mp3), mp3.stat().st_size
    finally:
        for p in (wav, tmp_mp3, body_norm):
            if p is not None:
                Path(p).unlink(missing_ok=True)


def _new_tmp(dir_: Path, prefix: str, suffix: str) -> Path:
    fd, name = tempfile.mkstemp(dir=str(dir_), prefix=prefix, suffix=suffix)
    os.close(fd)
    return Path(name)


# ---------------------------------------------------------------------------
# 回填存量成片（只跑 ffmpeg，不重跑 TTS）
# ---------------------------------------------------------------------------
_EP_DIR_RE = re.compile(r"^ep-[0-9]+$")


def audio_post_fingerprint(acfg: AudioConfig) -> dict[str, Any]:
    """后处理参数的指纹，写进 manifest，用来判断一集是否已经处理过。

    回填把磁盘上的 mp3 当「正文」再处理一遍；没有指纹时，配了 intro/outro 的第二次
    回填会再拼一层片头（实测 4.02s -> 5.54s -> 7.07s，且不报警）。
    """
    fp: dict[str, Any] = {
        # 关掉短时归一后处理路径与 #12 之前完全一致，沿用旧指纹（version 1），
        # 否则存量集会被误判成「配置变了」而整体重编码。
        "version": 3 if acfg.level_norm.enabled else 1,
        "loudnorm": {
            "enabled": acfg.loudnorm_enabled,
            "target_lufs": acfg.target_lufs,
            "true_peak_db": acfg.true_peak_db,
            "lra": acfg.lra,
        },
        "intro": str(acfg.intro) if acfg.intro is not None else None,
        "outro": str(acfg.outro) if acfg.outro is not None else None,
        "crossfade_sec": acfg.crossfade_sec,
    }
    if acfg.level_norm.enabled:
        fp["level_normalize"] = {
            "window_sec": acfg.level_norm.window_sec,
            "hop_sec": acfg.level_norm.hop_sec,
            "max_gain_db": acfg.level_norm.max_gain_db,
            "smooth_sec": acfg.level_norm.smooth_sec,
        }
        # 算法常量也进指纹：改活跃判定/最小增益等常量同样会让旧产物失效，
        # 否则「改了常量但配置没变」的集永远不会重跑。
        fp["level_algorithm"] = {
            "active_range_db": level_normalize.ACTIVE_RANGE_DB,
            "min_active_ratio": level_normalize.MIN_ACTIVE_RATIO,
            "min_active_frames": level_normalize.MIN_ACTIVE_FRAMES,
            "min_gain_db": level_normalize.MIN_GAIN_DB,
            "min_source_windows": level_normalize.MIN_SOURCE_WINDOWS,
        }
    return fp


def backfill(
    out_dir: Path,
    cfg: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
    only: list[str] | None = None,
    jobs: int = 1,
) -> dict[str, Any]:
    """回填 output/series/*/ep-*/episode.mp3：原地后处理 + 同步 manifest。

    only 里的键形如 ai-chips::ep-04（与 manifest _key 同构）。返回统计。

    幂等：manifest 里已记录同一份 audio_post 指纹的集直接跳过；已拼过不同
    intro/outro 的集拒绝再处理（会叠层），需要先从 git 还原原始 mp3。
    部分失败时，已成功的集仍会写回 manifest 并重建 feed（否则磁盘与 manifest
    不一致），最后才抛错。
    """
    from .feed import build_feed, build_index, load_manifest, save_manifest

    out_dir = Path(out_dir)
    series_dir = out_dir / "series"
    if not series_dir.is_dir():
        raise PipelineError(f"{series_dir} 不存在，没有可回填的成片")

    acfg = validate_audio_config(cfg, base_dir=base_dir)
    if not acfg.needs_processing:
        raise PipelineError(
            "audio.loudnorm.enabled=false 且未配置 intro/outro，回填无事可做",
            hint="回填的意义是给存量成片做归一化；要逐字节保持不变就别跑它。",
        )

    wanted = set(only or [])
    fp = audio_post_fingerprint(acfg)
    manifest = load_manifest(out_dir)
    by_key = {e.get("_key"): e for e in manifest.get("episodes", [])}

    targets: list[tuple[str, Path]] = []
    skipped: list[str] = []
    failed: list[tuple[str, str]] = []
    matched: set[str] = set()
    for series in sorted(p for p in series_dir.iterdir() if p.is_dir()):
        for ep_dir in sorted(p for p in series.iterdir() if p.is_dir()):
            if not _EP_DIR_RE.match(ep_dir.name):
                continue
            key = f"{series.name}::{ep_dir.name}"
            if wanted and key not in wanted:
                continue
            matched.add(key)
            mp3 = ep_dir / "episode.mp3"
            if not mp3.is_file():
                skipped.append(key)
                continue
            old_fp = (by_key.get(key) or {}).get("audio_post")
            if old_fp == fp:
                skipped.append(key)
                continue
            if isinstance(old_fp, Mapping) and (
                old_fp.get("intro"), old_fp.get("outro")
            ) != (fp["intro"], fp["outro"]):
                failed.append((
                    key,
                    "该集已拼接过不同的 intro/outro，重复回填会把片头/片尾叠层；"
                    "请先从 git 还原未处理的原始 mp3 再重跑",
                ))
                continue
            targets.append((key, mp3))

    if wanted and not matched:
        raise PipelineError(
            "--only 未匹配到任何一集: " + ", ".join(sorted(wanted)),
            hint="键的格式是 <series-slug>::ep-NN，例如 ai-chips::ep-04。",
        )

    def _work(item: tuple[str, Path]) -> tuple[str, tuple[int, int] | None, str | None]:
        key, mp3 = item
        try:
            return key, postprocess_episode(mp3, acfg), None
        except PipelineError as e:
            return key, None, str(e)

    # ffmpeg 是外部进程，线程池就能并行（GIL 不挡）；manifest 仍由主线程最后一次性写
    if jobs > 1 and len(targets) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=jobs) as ex:
            results = list(ex.map(_work, targets))
    else:
        results = [_work(t) for t in targets]

    done: list[tuple[str, tuple[int, int]]] = []
    for key, result, err in results:
        if err is not None:
            failed.append((key, err))
            log.error(f"[backfill] ✗ {key}: {err}")
        elif result is None:
            skipped.append(key)
        else:
            done.append((key, result))
            log.info(f"[backfill] ✓ {key} → {result[0]}s / {result[1] // 1024}KB")

    # 先把成功集落盘：磁盘已经改了，manifest/feed 必须跟上，否则站点与成片不一致
    today = date.today().isoformat()
    updated = 0
    for key, (duration, size) in done:
        entry = by_key.get(key)
        if entry is None:
            log.warning(f"[backfill] manifest 里没有 {key}，跳过回写（可用 build --skip-audio 注册）")
            continue
        entry["duration"] = duration
        entry["size"] = size
        entry["updated"] = today
        entry["audio_post"] = fp
        updated += 1
    save_manifest(out_dir, manifest)

    podcast = cfg.get("podcast", {}) if isinstance(cfg, Mapping) else {}
    feed = build_feed(out_dir, podcast)
    index = build_index(out_dir, podcast)
    log.info(f"[backfill] 完成：回填 {len(done)} / 跳过 {len(skipped)} / manifest 更新 {updated}")
    log.info(f"[backfill] RSS: {feed}")
    log.info(f"[backfill] 站点: {index}")

    if failed:
        log.error(f"[backfill] 失败 {len(failed)} 集：")
        for key, msg in failed:
            log.error(f"  - {key}: {msg}")
        raise PipelineError(
            f"回填有 {len(failed)} 集失败（已成功的 {len(done)} 集已写入 manifest 并重建 feed）",
            hint="修复失败集后重跑；成功集因指纹匹配会自动跳过。",
        )
    return {
        "done": [k for k, _ in done],
        "skipped": skipped,
        "manifest_updated": updated,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"需要正整数，收到 {raw!r}") from e
    if value < 1:
        raise argparse.ArgumentTypeError(f"需要 ≥1 的整数，收到 {value}")
    return value


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="成片音频后处理：Intro/Outro 拼接 + 响度标准化")
    ap.add_argument("--backfill", action="store_true", help="回填 output/ 下全部存量成片")
    ap.add_argument("--out", default="output", help="输出目录（默认 output）")
    ap.add_argument("--config", default="config.yaml", help="配置文件（默认 config.yaml）")
    ap.add_argument("--only", action="append", default=None, metavar="KEY",
                    help="只回填指定集，可重复，如 --only ai-chips::ep-04")
    ap.add_argument("--jobs", type=_positive_int, default=1, metavar="N",
                    help="并行 ffmpeg 进程数（默认 1；88 集存量用 6 约 15 分钟）")
    ap.add_argument("--log-level", default="INFO", help="日志级别（默认 INFO）")
    ap.add_argument("--log-file", default=None, help="同时追加写入日志文件")
    args = ap.parse_args(argv)

    from .log import configure
    configure(level=args.log_level, log_file=args.log_file)
    if not args.backfill:
        ap.print_help()
        return
    config_path = Path(args.config)
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    try:
        backfill(Path(args.out), cfg, base_dir=config_path.parent.resolve(),
                 only=args.only, jobs=args.jobs)
    except PipelineError as e:
        log.error(f"\n✗ 回填失败: {e}")
        if e.hint:
            log.error(f"  提示: {e.hint}")
        sys.exit(EXIT_PIPELINE_FAIL)


if __name__ == "__main__":  # pragma: no cover
    main()
