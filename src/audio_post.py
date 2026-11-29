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
import json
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

from .core import EXIT_PIPELINE_FAIL, PipelineError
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
TP_TOLERANCE_DB = 0.1            # mp3 编码可能带来 ~0.1 dB 峰值抬升，留一点余量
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

    @property
    def needs_processing(self) -> bool:
        """无 intro/outro 且未开 loudnorm 时为 False —— 此时 build 必须完全跳过后处理。"""
        return self.loudnorm_enabled or self.intro is not None or self.outro is not None


# ---------------------------------------------------------------------------
# 配置解析与启动前校验（fail fast）
# ---------------------------------------------------------------------------
def _as_float(value: Any, field: str, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as e:
        raise PipelineError(f"config 的 {field} 必须是数字，当前是 {value!r}") from e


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


def parse_audio_config(cfg: Mapping[str, Any], *, base_dir: Path | None = None) -> AudioConfig:
    """把 cfg["audio"] 解析成 AudioConfig。

    缺省值即「默认开启 loudnorm、无 intro/outro、crossfade 0.5s」——与 issue #4 的
    拍板一致。未配置 audio 节的旧 config 也按默认值走。
    """
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    audio = (cfg.get("audio") or {}) if isinstance(cfg, Mapping) else {}
    if not isinstance(audio, Mapping):
        raise PipelineError("config 的 audio 节必须是 mapping")

    loud = audio.get("loudnorm") or {}
    if not isinstance(loud, Mapping):
        raise PipelineError("config 的 audio.loudnorm 必须是 mapping")

    enabled = loud.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PipelineError(f"config 的 audio.loudnorm.enabled 必须是 true/false，当前是 {enabled!r}")

    target = _as_float(loud.get("target_lufs"), "audio.loudnorm.target_lufs", DEFAULT_TARGET_LUFS)
    if not -70.0 <= target <= -5.0:
        raise PipelineError(f"audio.loudnorm.target_lufs 必须在 -70..-5 之间，当前是 {target}")

    tp = _as_float(loud.get("true_peak_db"), "audio.loudnorm.true_peak_db", DEFAULT_TRUE_PEAK_DB)
    if not -9.0 <= tp <= 0.0:
        raise PipelineError(f"audio.loudnorm.true_peak_db 必须在 -9..0 之间，当前是 {tp}")

    lra = _as_float(loud.get("lra"), "audio.loudnorm.lra", DEFAULT_LRA)
    if not 1.0 <= lra <= 50.0:
        raise PipelineError(f"audio.loudnorm.lra 必须在 1..50 之间，当前是 {lra}")

    intro_raw, outro_raw = audio.get("intro"), audio.get("outro")
    intro_val = intro_raw.get("path") if isinstance(intro_raw, Mapping) else None
    outro_val = outro_raw.get("path") if isinstance(outro_raw, Mapping) else None

    crossfade = _as_float(audio.get("crossfade_sec"), "audio.crossfade_sec", DEFAULT_CROSSFADE_SEC)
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
    )


def validate_audio_config(cfg: Mapping[str, Any], *, base_dir: Path | None = None) -> AudioConfig:
    """build 开始前调用：解析配置 + 检查 ffmpeg/输入文件，失败即抛（不产出半成品）。"""
    acfg = parse_audio_config(cfg, base_dir=base_dir)
    if not acfg.needs_processing:
        return acfg
    _require_ffmpeg()
    for role, path in (("intro", acfg.intro), ("outro", acfg.outro)):
        if path is not None:
            _probe_audio_stream(path, role=role)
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


def _run(cmd: list[str], *, step: str) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as e:  # pragma: no cover - 已由 _require_ffmpeg 提前拦截
        raise PipelineError(f"{step} 无法执行 ffmpeg: {e}") from e
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-12:]
        raise PipelineError(
            f"{step} 失败（ffmpeg exit {proc.returncode}）",
            hint=" | ".join(tail) or None,
        )
    return proc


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
    """整秒时长（截断，与 src/build.py::_ffprobe_duration 的 manifest 口径一致）。"""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True,
    )
    try:
        return int(float(proc.stdout.strip()))
    except ValueError:
        return 0


def _last_json(text: str) -> dict[str, Any]:
    """从 ffmpeg stderr 里取最后一对完整的 {...}（loudnorm 的 print_format=json）。"""
    end = text.rfind("}")
    while end != -1:
        start = text.rfind("{", 0, end)
        if start == -1:
            break
        try:
            data = json.loads(text[start:end + 1])
            if isinstance(data, dict) and "input_i" in data:
                return data
        except json.JSONDecodeError:
            pass
        end = start - 1
    raise PipelineError("无法从 ffmpeg 输出解析 loudnorm 测量结果", hint=text[-400:] or None)


def measure(path: Path, *, dual_mono: bool = True) -> dict[str, float]:
    """测量 I/TP/LRA。

    dual_mono=True（默认）是「单声道在立体声设备上被复制成两路」的口径，也是验收口径；
    传 False 可得到 ffmpeg 对单声道文件的原始读数（通常比 dual_mono 低约 3 LU），
    只用于日志里给人工试听作参考。
    """
    proc = _run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-af", _measure_filter(dual_mono=dual_mono), "-f", "null", "-"],
        step=f"测量 {path.name}",
    )
    data = _last_json(proc.stderr or "")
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


def _concat_chain(acfg: AudioConfig, *, n_inputs: int) -> tuple[str, str]:
    """构造「各输入归一化 mono/48k + intro->正文->outro 拼接」的滤镜片段。

    返回 (滤镜串, 拼接结果标签)。输入顺序：intro（若有）-> 正文 -> outro（若有）。
    """
    labels = []
    parts = []
    for i in range(n_inputs):
        parts.append(
            f"[{i}:a]aresample={PCM_SAMPLE_RATE},"
            f"aformat=sample_fmts=fltp:channel_layouts=mono[s{i}]"
        )
        labels.append(f"s{i}")

    if n_inputs == 1:
        parts.append("[s0]anull[body]")
        return ";".join(parts), "body"

    if acfg.crossfade_sec <= 0:
        joined = "".join(f"[{lab}]" for lab in labels)
        parts.append(f"{joined}concat=n={n_inputs}:v=0:a=1[body]")
        return ";".join(parts), "body"

    acc = labels[0]
    for k, nxt in enumerate(labels[1:], start=1):
        out = f"x{k}"
        parts.append(
            f"[{acc}][{nxt}]acrossfade=d={acfg.crossfade_sec}:c1=tri:c2=tri[{out}]"
        )
        acc = out
    parts.append(f"[{acc}]anull[body]")
    return ";".join(parts), "body"


def _ffmpeg_inputs(mp3: Path, acfg: AudioConfig) -> list[str]:
    """返回 ffmpeg 输入参数，顺序：intro（若有）-> 正文 -> outro（若有）。"""
    order: list[Path] = []
    if acfg.intro is not None:
        order.append(acfg.intro)
    order.append(mp3)
    if acfg.outro is not None:
        order.append(acfg.outro)
    args: list[str] = []
    for p in order:
        args += ["-i", str(p)]
    return args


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

    失败时抛 PipelineError，旧 mp3 原样保留，不写半成品。
    """
    mp3 = Path(mp3)
    acfg = cfg if isinstance(cfg, AudioConfig) else parse_audio_config(cfg, base_dir=base_dir)
    if not acfg.needs_processing:
        return None

    _require_ffmpeg()
    _probe_audio_stream(mp3, role="正文")

    inputs = _ffmpeg_inputs(mp3, acfg)
    chain, body = _concat_chain(acfg, n_inputs=len(inputs) // 2)

    wav: Path | None = None
    tmp_mp3: Path | None = None
    try:
        # pass 1：测量「拼接后、归一化前」的响度（intro/outro 也计入整体）
        measure_chain = chain + f";[{body}]" + _measure_filter(dual_mono=True)
        proc = _run(
            ["ffmpeg", "-hide_banner", "-nostats", *inputs,
             "-filter_complex", measure_chain, "-f", "null", "-"],
            step=f"测量 {mp3.name}（第一遍）",
        )
        raw = _last_json(proc.stderr or "")
        measured = {
            "i": float(raw["input_i"]),
            "tp": float(raw["input_tp"]),
            "lra": float(raw["input_lra"]),
            "thresh": float(raw["input_thresh"]),
        }

        offset = 0.0
        norm_type = "unknown"
        for attempt in range(MAX_OFFSET_CORRECTIONS + 1):
            norm = _loudnorm_args(acfg, measured, offset) if acfg.loudnorm_enabled else "anull"
            render_chain = chain + f";[{body}]" + norm + "[out]"
            wav = _new_tmp(mp3.parent, ".pp", ".wav")
            render = _run(
                ["ffmpeg", "-y", "-hide_banner", "-nostats", *inputs,
                 "-filter_complex", render_chain, "-map", "[out]",
                 "-ar", str(PCM_SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_f32le", str(wav)],
                step=f"渲染 PCM {mp3.name}",
            )
            if acfg.loudnorm_enabled:
                try:
                    norm_type = str(_last_json(render.stderr or "")["normalization_type"])
                except (PipelineError, KeyError):
                    pass  # 拿不到不影响产物，日志里保持 unknown
            if not acfg.loudnorm_enabled:
                break
            got = measure(wav)
            log.debug(
                f"[audio] {mp3.name} PCM 复测 I={got['i']:.2f} TP={got['tp']:.2f} "
                f"(offset={offset:+.2f}, 第 {attempt + 1} 次)"
            )
            in_target = abs(got["i"] - acfg.target_lufs) <= TOLERANCE_LU
            peak_ok = got["tp"] <= acfg.true_peak_db + TP_TOLERANCE_DB
            if in_target and peak_ok:
                break
            if attempt >= MAX_OFFSET_CORRECTIONS:
                log.warning(
                    f"[audio] {mp3.name} 响度未收敛：I={got['i']:.1f} LUFS "
                    f"(target {acfg.target_lufs})，TP={got['tp']:.1f} dBTP"
                )
                break
            offset += acfg.target_lufs - got["i"]
            wav.unlink(missing_ok=True)
            wav = None

        if acfg.loudnorm_enabled and wav is not None:
            dev = acfg.target_lufs - got["i"]
            peak_limited = got["tp"] >= acfg.true_peak_db - 0.15
        else:
            dev = 0.0
            peak_limited = False

        # 峰值受限内容：loudnorm 在 TP 顶到 -1.5 时只能到 ~-16.4，而 128k 编码还会再掉
        # ~0.4 LU。此时用一级温和 limiter（限幅 ≤1 dB）把 PCM 顶到目标，编码后再靠增益补偿。
        # 只有 TP 已经贴着上限、响度仍低于目标时才走这条；普通内容永远走不到。
        if acfg.loudnorm_enabled and wav is not None and dev > 0.15 and peak_limited:
            push = min(dev, LIMITER_MAX_PUSH_DB)
            limit_lin = 10 ** ((acfg.true_peak_db - LIMITER_TP_MARGIN_DB) / 20)
            norm = _loudnorm_args(acfg, measured, offset)
            render_chain = (
                chain + f";[{body}]" + norm
                + f",volume={push:.2f}dB,"
                + f"alimiter=limit={limit_lin:.4f}:attack=5:release=50:level=disabled"
                + "[out]"
            )
            wav.unlink(missing_ok=True)
            wav = _new_tmp(mp3.parent, ".pp", ".wav")
            _run(
                ["ffmpeg", "-y", "-hide_banner", "-nostats", *inputs,
                 "-filter_complex", render_chain, "-map", "[out]",
                 "-ar", str(PCM_SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_f32le", str(wav)],
                step=f"渲染 PCM {mp3.name}（limiter 顶推）",
            )
            got = measure(wav)
            log.debug(
                f"[audio] {mp3.name} 峰值受限：limiter 顶推 {push:+.2f} dB → "
                f"PCM I={got['i']:.2f} TP={got['tp']:.2f}"
            )

        assert wav is not None
        tmp_mp3 = _new_tmp(mp3.parent, ".pp", ".mp3")

        def _encode(gain_db: float = 0.0, bitrate: str = OUTPUT_BITRATE) -> None:
            assert wav is not None and tmp_mp3 is not None
            cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-i", str(wav),
                   "-map_metadata", "-1", "-ar", str(OUTPUT_SAMPLE_RATE), "-ac", "1"]
            if gain_db:
                cmd += ["-af", f"volume={gain_db:.2f}dB"]
            cmd += ["-c:a", "libmp3lame", "-b:a", bitrate, str(tmp_mp3)]
            _run(cmd, step=f"编码 mp3 {mp3.name}（{bitrate}）")

        if acfg.loudnorm_enabled:
            # 先按 128k 编码；若响度/峰值仍掉出容差，升到更高码率再试（编码损失小）。
            # 每次编码都直接来自同一份 PCM，没有代际损失；高码率只在极少数集上触发。
            final: dict[str, float] = {}
            for bitrate in OUTPUT_BITRATE_LADDER:
                _encode(bitrate=bitrate)
                final = measure(tmp_mp3)
                # mp3 低码率编码会轻微衰减响度和峰值（实测 128k mono 约 0.4~0.5 LU）；
                # 超出容差就从同一份 PCM 带增益再编码一次，无代际损失。
                dev = acfg.target_lufs - final["i"]
                # 峰值只留 0.05 dB 编码抖动余量：验收要求 TP <= -1.5，补增益不能把峰值推过线
                tp_room = (acfg.true_peak_db - 0.05) - final["tp"]
                if abs(dev) > ENCODE_TOLERANCE_LU or final["tp"] > acfg.true_peak_db + TP_TOLERANCE_DB:
                    gain = dev if dev < 0 else min(dev, tp_room)
                    if abs(gain) >= 0.05:
                        log.debug(f"[audio] {mp3.name} 编码后偏差 {dev:+.2f} LU，按 {gain:+.2f} dB 重编码")
                        _encode(gain, bitrate=bitrate)
                        final = measure(tmp_mp3)
                in_target = abs(final["i"] - acfg.target_lufs) <= TOLERANCE_LU
                peak_ok = final["tp"] <= acfg.true_peak_db + TP_TOLERANCE_DB
                if (in_target and peak_ok) or bitrate == OUTPUT_BITRATE_LADDER[-1]:
                    if bitrate != OUTPUT_BITRATE:
                        log.info(f"[audio] {mp3.name} 用 {bitrate} 编码才满足响度/峰值目标")
                    break
                log.debug(
                    f"[audio] {mp3.name} {bitrate} 后 I={final['i']:.2f} "
                    f"(目标 {acfg.target_lufs})，升码率重试"
                )
            plain = measure(tmp_mp3, dual_mono=False)
            log.info(
                f"[audio] {mp3.name}: I={final['i']:.1f} LUFS / TP={final['tp']:.1f} dBTP "
                f"(target {acfg.target_lufs}/{acfg.true_peak_db}, dual_mono, "
                f"{norm_type}；单声道口径 I={plain['i']:.1f})"
            )
            if abs(final["i"] - acfg.target_lufs) > TOLERANCE_LU:
                log.warning(f"[audio] {mp3.name} 编码后偏差仍超过 {TOLERANCE_LU} LU，建议试听确认")
            if final["tp"] > acfg.true_peak_db + TP_TOLERANCE_DB:
                log.warning(f"[audio] {mp3.name} 编码后真峰值 {final['tp']:.2f} dBTP 高于目标")

        os.replace(tmp_mp3, mp3)
        tmp_mp3 = None
        return probe_duration_sec(mp3), mp3.stat().st_size
    finally:
        for p in (wav, tmp_mp3):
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
    targets: list[tuple[str, Path]] = []
    skipped: list[str] = []
    for series in sorted(p for p in series_dir.iterdir() if p.is_dir()):
        for ep_dir in sorted(p for p in series.iterdir() if p.is_dir()):
            if not _EP_DIR_RE.match(ep_dir.name):
                continue
            key = f"{series.name}::{ep_dir.name}"
            if wanted and key not in wanted:
                continue
            mp3 = ep_dir / "episode.mp3"
            if not mp3.is_file():
                skipped.append(key)
                continue
            targets.append((key, mp3))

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
    failed: list[tuple[str, str]] = []
    for key, result, err in results:
        if err is not None:
            failed.append((key, err))
            log.error(f"[backfill] ✗ {key}: {err}")
        elif result is None:
            skipped.append(key)
        else:
            done.append((key, result))
            log.info(f"[backfill] ✓ {key} → {result[0]}s / {result[1] // 1024}KB")

    if failed:
        log.error(f"[backfill] 失败 {len(failed)} 集，未更新 manifest（避免半成品入站）")
        for key, msg in failed:
            log.error(f"  - {key}: {msg}")
        raise PipelineError(
            f"回填失败 {len(failed)} 集",
            hint="修复后重跑；已成功的集可重复回填（幂等）。",
        )

    manifest = load_manifest(out_dir)
    by_key = {e.get("_key"): e for e in manifest.get("episodes", [])}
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
        updated += 1
    save_manifest(out_dir, manifest)

    podcast = cfg.get("podcast", {}) if isinstance(cfg, Mapping) else {}
    feed = build_feed(out_dir, podcast)
    index = build_index(out_dir, podcast)
    log.info(f"[backfill] 完成：回填 {len(done)} / 跳过 {len(skipped)} / manifest 更新 {updated}")
    log.info(f"[backfill] RSS: {feed}")
    log.info(f"[backfill] 站点: {index}")
    return {
        "done": [k for k, _ in done],
        "skipped": skipped,
        "failed": [],
        "manifest_updated": updated,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="成片音频后处理：Intro/Outro 拼接 + 响度标准化")
    ap.add_argument("--backfill", action="store_true", help="回填 output/ 下全部存量成片")
    ap.add_argument("--out", default="output", help="输出目录（默认 output）")
    ap.add_argument("--config", default="config.yaml", help="配置文件（默认 config.yaml）")
    ap.add_argument("--only", action="append", default=None, metavar="KEY",
                    help="只回填指定集，可重复，如 --only ai-chips::ep-04")
    ap.add_argument("--jobs", type=int, default=1, metavar="N",
                    help="并行 ffmpeg 进程数（默认 1；8.7 小时存量用 6 约 15 分钟）")
    args = ap.parse_args(argv)

    from .log import configure
    configure(level="INFO")
    if not args.backfill:
        ap.print_help()
        return
    config_path = Path(args.config)
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    try:
        backfill(Path(args.out), cfg, base_dir=config_path.parent.resolve(),
                 only=args.only, jobs=max(1, args.jobs))
    except PipelineError as e:
        log.error(f"\n✗ 回填失败: {e}")
        if e.hint:
            log.error(f"  提示: {e.hint}")
        sys.exit(EXIT_PIPELINE_FAIL)


if __name__ == "__main__":  # pragma: no cover
    main()
