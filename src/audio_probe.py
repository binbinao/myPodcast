"""语音泡响度探针：silencedetect 切泡 + 逐泡 ebur128 积分响度。

为什么需要它
-----------
issue #12 的验收口径是「>=5 s 语音泡逐泡 I 的极差 <= 2.0 LU」，而不是整集 I ——
整集 I 会被片头/静音/单句拉平，看不出逐句音量阶梯。这里把口径固化成可执行函数，
build/回填后的验收与人工排查共用同一份实现，避免两种量法各说各话。

口径（与 agent brief 一致）
--------------------------
1. silencedetect=noise=-35dB:d=0.5 得到静音区间，取补集即语音泡
2. 只保留时长 >= min_sec（默认 5.0 s）的泡（更短的泡统计噪声大，不参与判定）
3. 每个泡单独跑 loudnorm print_format=json:dual_mono=true，取 input_i 作为该泡 I
4. 判定：max(I) - min(I) <= 2.0 LU

CLI
---
    python -m src.audio_probe output/series/ai-ability-debate/ep-01/episode.mp3
    python -m src.audio_probe output/series/*/ep-*/episode.mp3 --json

退出码：0 = 全部通过；1 = 有集极差 > 2.0 LU；2 = 输入/ffmpeg 错误（可直接当门禁用）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from .core import PipelineError
from .ffmpeg_util import last_json, probe_duration, run

DEFAULT_NOISE_DB = -35.0
DEFAULT_MIN_SILENCE_SEC = 0.5
DEFAULT_MIN_BUBBLE_SEC = 5.0
PASS_SPREAD_LU = 2.0

_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?[0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?[0-9.]+)")


def detect_bubbles(
    path: Path,
    *,
    min_sec: float = DEFAULT_MIN_BUBBLE_SEC,
    noise_db: float = DEFAULT_NOISE_DB,
    min_silence_sec: float = DEFAULT_MIN_SILENCE_SEC,
) -> list[tuple[float, float]]:
    """返回时长 >= min_sec 的语音泡 [(start, end), ...]（秒）。"""
    path = Path(path)
    if not path.is_file():
        raise PipelineError(f"探针输入不存在: {path}")
    proc = run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-af", f"silencedetect=noise={noise_db}dB:d={min_silence_sec}",
         "-f", "null", "-"],
        step=f"检测静音 {path.name}",
    )
    stderr = proc.stderr or ""
    starts = [float(m) for m in _SILENCE_START_RE.findall(stderr)]
    ends = [float(m) for m in _SILENCE_END_RE.findall(stderr)]
    duration = probe_duration(path)

    bubbles: list[tuple[float, float]] = []
    cursor = 0.0
    for i, start in enumerate(starts):
        start = max(0.0, start)
        if start > cursor:
            bubbles.append((cursor, start))
        cursor = ends[i] if i < len(ends) else duration
    if cursor < duration:
        bubbles.append((cursor, duration))

    return [(a, b) for a, b in bubbles if b - a >= min_sec]


def measure_bubble(path: Path, start: float, end: float) -> dict[str, float]:
    """测单个语音泡的 I/TP（dual_mono，与整集验收同口径）。"""
    proc = run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
         "-i", str(path), "-af", "loudnorm=print_format=json:dual_mono=true",
         "-f", "null", "-"],
        step=f"测量语音泡 {start:.1f}-{end:.1f}s",
    )
    data = last_json(proc.stderr or "", step=f"语音泡 {start:.1f}-{end:.1f}s")
    return {"i": float(data["input_i"]), "tp": float(data["input_tp"])}


def bubble_loudness(
    path: Path,
    *,
    min_sec: float = DEFAULT_MIN_BUBBLE_SEC,
    noise_db: float = DEFAULT_NOISE_DB,
) -> list[float]:
    """逐泡 I 列表（顺序与时间轴一致）。"""
    return [
        measure_bubble(path, s, e)["i"]
        for s, e in detect_bubbles(path, min_sec=min_sec, noise_db=noise_db)
    ]


def probe_report(
    path: Path,
    *,
    min_sec: float = DEFAULT_MIN_BUBBLE_SEC,
    noise_db: float = DEFAULT_NOISE_DB,
) -> dict[str, Any]:
    """完整报告：泡明细 + 极差 + 是否达标（=单一语音泡视为 vacuous pass）。"""
    path = Path(path)
    bubbles = []
    for start, end in detect_bubbles(path, min_sec=min_sec, noise_db=noise_db):
        got = measure_bubble(path, start, end)
        bubbles.append({"start": round(start, 3), "end": round(end, 3),
                        "duration": round(end - start, 3),
                        "i": round(got["i"], 2), "tp": round(got["tp"], 2)})
    values = [b["i"] for b in bubbles]
    spread = round(max(values) - min(values), 2) if values else 0.0
    return {
        "path": str(path),
        "min_sec": min_sec,
        "noise_db": noise_db,
        "count": len(bubbles),
        "spread_lu": spread,
        "limit_lu": PASS_SPREAD_LU,
        "pass": spread <= PASS_SPREAD_LU,
        "bubbles": bubbles,
    }


def _fmt(report: dict[str, Any]) -> str:
    lines = [
        f"{report['path']}",
        f"  语音泡 {report['count']} 个（>= {report['min_sec']}s，噪声门限 {report['noise_db']}dB）",
    ]
    for b in report["bubbles"]:
        lines.append(
            f"  {b['start']:>7.2f}-{b['end']:>7.2f}s ({b['duration']:>5.1f}s)"
            f"  I={b['i']:>7.2f} LUFS  TP={b['tp']:>6.2f}"
        )
    verdict = "PASS" if report["pass"] else "FAIL"
    lines.append(f"  极差 {report['spread_lu']:.2f} LU（上限 {report['limit_lu']}）  -> {verdict}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="语音泡逐泡响度探针（>=5s 泡极差 <=2 LU）")
    ap.add_argument("files", nargs="+", help="一个或多个 mp3")
    ap.add_argument("--min-sec", type=float, default=DEFAULT_MIN_BUBBLE_SEC,
                    help=f"语音泡最短时长（默认 {DEFAULT_MIN_BUBBLE_SEC}）")
    ap.add_argument("--noise-db", type=float, default=DEFAULT_NOISE_DB,
                    help=f"silencedetect 噪声门限（默认 {DEFAULT_NOISE_DB}）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON（单文件为对象，多文件为数组）")
    args = ap.parse_args(argv)

    reports = []
    failed = False
    for name in args.files:
        try:
            report = probe_report(Path(name), min_sec=args.min_sec, noise_db=args.noise_db)
        except PipelineError as e:
            print(f"✗ {name}: {e}", file=sys.stderr)
            return 2
        reports.append(report)
        if not report["pass"]:
            failed = True
        elif report["count"] == 0:
            print(f"! {name}: 没有 >= {args.min_sec}s 的语音泡，无法判定", file=sys.stderr)

    if args.json:
        print(json.dumps(reports[0] if len(reports) == 1 else reports,
                         ensure_ascii=False, indent=2))
    else:
        print("\n".join(_fmt(r) for r in reports))
        if failed:
            print("\n有集未通过 —— 逐泡极差 > 2.0 LU，需要排查（见 issue #12）")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
