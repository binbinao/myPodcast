"""块级 TTS 音频缓存：命中直接复用磁盘字节，未命中合成后原子落盘。

为什么需要
----------
本机 Qwen3-TTS 单集合成 8–12 分钟。中途失败（模型 OOM、Ctrl-C、断电）原先只能整集
重来。缓存把「已合成过的块」变成资产：重跑只补缺失的块。

四条硬约束
----------
1. **字节自洽**：命中返回的必须就是首次落盘的字节。生成是采样的、非确定的，
   所以缓存的价值只在「同一份输入复用同一份音频」，不做任何再编码。
2. **key 覆盖所有影响音频的输入**（文本/音色/语气指令/语言/语速/格式/模型指纹/
   切块器版本）。漏一项 → 改音色后命中旧音色，静默出错。模型指纹优先取服务
   /health 报出的 model_path，换权重/换机器都会改变它。
3. **原子写**：先写临时文件再 rename。进程被 kill 时最多留下 .tmp，不会被下次
   当成命中。
4. **读时校验**：空文件、或 validator 判为不可解码的块按 miss 处理并删除。
   validator 由调用方注入（本模块不依赖 ffmpeg）。

位置优先级：config `tts.qwen3_local.cache_dir` > `QWEN_TTS_CACHE_DIR` >
`$XDG_CACHE_HOME/myPodcast/tts/qwen3-local`。

清理：见 src/backends/chunk_cache_cli.py（拆出去是为了避开 -m 二次 import 的警告）：

    python -m src.backends.chunk_cache_cli --clean     # 先打印占用再删
    python -m src.backends.chunk_cache_cli --path      # 只打印目录
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

# key 负载格式版本：字段语义变化时递增，旧的缓存整体失效（比逐个迁移便宜）
KEY_VERSION = 1
# 切块边界一变（chunk_text 语义或 chunk_chars 默认值调整）就递增，让旧缓存整体失效
CHUNKER_VERSION = 1
# 服务默认加载的权重目录（与 scripts/qwen3-tts-local/run.sh 的默认值一致）；
# 仅作为拿不到 /health 时的兜底指纹来源，不会真的被读进来。
DEFAULT_MODEL_PATH = "/Users/jiduobin/.workbuddy/models/Qwen3-TTS-12Hz-1.7B-CustomVoice"
BASELINE_NAME = "_last_run.json"


def make_key(**parts: Any) -> str:
    """把影响音频的输入规范化后哈希。字段名固定、排序稳定，故同输入必同 key。"""
    payload = json.dumps(
        {"v": KEY_VERSION, **parts},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def model_fingerprint(model_path: str | None = None) -> str:
    """权重指纹：目录名 + 文件大小 + mtime。换模型/换机器/重新下载都会变。

    拿不到权重文件时返回 `unknown`，由调用方连同 base_url 一起决定是否告警；
    不返回固定常量冒充真实指纹。
    """
    raw = (model_path or os.environ.get("QWEN_TTS_MODEL_PATH") or DEFAULT_MODEL_PATH).strip()
    if not raw:
        return "unknown"
    p = Path(raw).expanduser()
    weights = p / "model.safetensors" if p.is_dir() else p
    try:
        st = weights.stat()
    except OSError:
        return "unknown"
    name = weights.parent.name if weights.name == "model.safetensors" else weights.name
    return f"{name}:{st.st_size}:{int(st.st_mtime)}"


def cache_root(configured: str | None = None) -> Path:
    """缓存目录：config 优先，其次环境变量，最后 XDG 默认。"""
    for candidate in (configured, os.environ.get("QWEN_TTS_CACHE_DIR")):
        text = str(candidate or "").strip()
        if text:
            return Path(text).expanduser()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "myPodcast" / "tts" / "qwen3-local"


class ChunkCache:
    """目录级缓存。root=None 或 enabled=False 时退化为「永远 miss、不写盘」。"""

    def __init__(
        self,
        root: str | Path | None,
        enabled: bool = True,
        validator: Callable[[bytes], bool] | None = None,
    ) -> None:
        self.root = Path(root).expanduser() if root else None
        self.enabled = bool(enabled) and self.root is not None
        self.validator = validator
        self.hits = 0
        self.misses = 0

    def path_for(self, key: str) -> Path:
        assert self.root is not None
        return self.root / f"{key}.audio"

    def lookup(self, key: str) -> bytes | None:
        if not self.enabled:
            return None
        p = self.path_for(key)
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            self.misses += 1
            return None
        if not data or (self.validator is not None and not self.validator(data)):
            # 半截/损坏文件：删掉，按 miss 处理
            p.unlink(missing_ok=True)
            self.misses += 1
            return None
        self.hits += 1
        return data

    def store(self, key: str, data: bytes) -> None:
        if not self.enabled or not data:
            return
        p = self.path_for(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.parent / f".{key}.{os.getpid()}.tmp"
        try:
            tmp.write_bytes(data)
            os.replace(tmp, p)  # 同目录 rename，原子
        finally:
            tmp.unlink(missing_ok=True)

    def load_baseline(self) -> dict[str, Any] | None:
        """上一次成功跑完的耗时/块数，用来在重跑时打印对比。"""
        if not self.enabled:
            return None
        assert self.root is not None
        try:
            data = json.loads((self.root / BASELINE_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def save_baseline(self, elapsed_sec: float, chunks: int) -> None:
        if not self.enabled:
            return
        assert self.root is not None
        self.root.mkdir(parents=True, exist_ok=True)
        p = self.root / BASELINE_NAME
        tmp = self.root / f".{BASELINE_NAME}.{os.getpid()}.tmp"
        try:
            tmp.write_text(
                json.dumps({"at": time.time(), "elapsed_sec": elapsed_sec, "chunks": chunks}),
                encoding="utf-8",
            )
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)


async def synth_with_cache(
    cache: ChunkCache,
    key: str,
    synth: Callable[[], Awaitable[bytes]],
) -> bytes:
    """先查缓存；miss 才调用 synth，并落盘。"""
    data = cache.lookup(key)
    if data is not None:
        return data
    audio = await synth()
    cache.store(key, audio)
    return audio


def _assert_cleanable(root: Path) -> Path:
    r = root.expanduser().resolve()
    if r == Path("/") or r == Path.home().resolve() or len(r.parts) <= 3:
        raise ValueError(f"拒绝清理可疑目录：{r}")
    return r


def clean(root: str | Path) -> int:
    """删除缓存目录并返回释放的字节数；目录不存在返回 0。"""
    import shutil

    r = _assert_cleanable(Path(root))
    if not r.exists():
        return 0
    freed = sum(p.stat().st_size for p in r.rglob("*") if p.is_file())
    shutil.rmtree(r)
    return freed
