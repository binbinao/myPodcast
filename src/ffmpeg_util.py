"""ffmpeg / ffprobe 调用的共享小工具（issue #12 抽出）。

为什么单独一层
------------
audio_post / audio_probe / level_normalize 都需要「跑 ffmpeg，失败时把 stderr 尾部
带进 PipelineError」，以及从 ffmpeg 的 stderr 里抠出 JSON。原本三处各有一份实现，
连 stderr 尾部行数都不一致（8 行 vs 12 行），排障时看到的提示不一样。

约定
----
- 任何失败都抛 PipelineError（带 hint），调用方不再自己拼错误文案；
- 只做「调用 + 解析」，不做业务判断，方便直接 mock。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .core import PipelineError

# 失败提示里保留的 stderr 尾部行数：够看到 ffmpeg 的具体报错，又不至于刷屏。
STDERR_TAIL_LINES = 12


def run(
    cmd: list[str], *, step: str, tail: int = STDERR_TAIL_LINES
) -> subprocess.CompletedProcess[str]:
    """跑一条 ffmpeg/ffprobe 命令；非零退出就抛 PipelineError（带 stderr 尾部）。"""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as e:
        raise PipelineError(f"{step} 无法执行 ffmpeg: {e}") from e
    if proc.returncode != 0:
        lines = (proc.stderr or "").strip().splitlines()[-tail:]
        raise PipelineError(
            f"{step} 失败（ffmpeg exit {proc.returncode}）",
            hint=" | ".join(lines) or None,
        )
    return proc


def probe_duration(path: Path) -> float:
    """精确时长（秒）；解析不出来就报错，不能静默当 0 让 manifest 记错。"""
    path = Path(path)
    proc = run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        step=f"读取时长 {path.name}",
    )
    raw = (proc.stdout or "").strip()
    try:
        return float(raw)
    except ValueError as e:
        raise PipelineError(f"无法解析 {path.name} 的时长: {raw!r}") from e


def last_json(text: str, *, step: str, required_key: str = "input_i") -> dict[str, Any]:
    """从 ffmpeg stderr 里取最后一对包含 required_key 的完整 {...}。

    loudnorm 的 print_format=json 会把测量结果打在 stderr，前后还有别的日志；
    用「从后往前配对花括号」而不是正则，避免嵌套对象被截断。
    """
    end = text.rfind("}")
    while end != -1:
        start = text.rfind("{", 0, end)
        if start == -1:
            break
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict) and required_key in data:
            return data
        end = start - 1
    raise PipelineError(f"无法从 ffmpeg 输出解析 {step} 结果", hint=text[-400:] or None)
