"""守护 qwen3-local 的块级缓存行为：重跑复用已完成块，不再请求服务。

为什么用「服务调用次数」当判据
------------------------------
缓存的目的是「中断后不重跑整集」。用户可观察的只有两件事：耗时下降、日志里
命中块数 > 0。直接量耗时在 CI 里不稳定，所以用「第二次运行是否还发 TTS 请求」
作为等价判据 —— 不发请求，就不可能重新合成。

隔离方式：只替换网络边界（_health / _speak），ffmpeg 拼接与 ffprobe 真跑，
这样测的是真实生成路径，而不是 mock 出来的形状。
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.backends import qwen3_local as mod  # noqa: E402
from src.backends.qwen3_local import Qwen3LocalBackend  # noqa: E402

SEED: bytes = b""


def setUpModule() -> None:
    global SEED
    if not shutil.which("ffmpeg"):
        raise unittest.SkipTest("需要 ffmpeg")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "seed.mp3"
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i",
             "anullsrc=channel_layout=mono:sample_rate=24000", "-t", "0.4",
             "-c:a", "libmp3lame", "-q:a", "9", str(p)],
            capture_output=True, check=True,
        )
        SEED = p.read_bytes()


SEGMENTS = [
    {"role": "host", "text": "第一段。"},
    {"role": "guest", "text": "第二段。"},
]
VOICES = {"host": "Serena", "guest": "Vivian", "default": "Serena"}


class CacheBehaviorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cache_dir = self.tmp / "cache"
        self.calls: list[str] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, *, cache: bool = True) -> dict:
        return {
            "tts": {
                "pause_ms": 0,
                "qwen3_local": {
                    "base_url": "http://127.0.0.1:1",
                    "chunk_chars": 200,
                    "cache": cache,
                    "cache_dir": str(self.cache_dir),
                },
            }
        }

    async def _fake_speak(self, text: str, voice: str, **kw) -> bytes:
        self.calls.append(text)
        return SEED

    def _patches(self):
        return (
            mock.patch.object(mod, "_health", lambda *a, **k: {"engine": {}}),
            mock.patch.object(mod, "_speak", self._fake_speak),
        )

    def _run(self, out: Path, cfg: dict) -> int:
        backend = Qwen3LocalBackend()
        return asyncio.run(backend.generate(SEGMENTS, VOICES, cfg, out))

    def test_second_run_reuses_cached_chunks_and_logs_stats(self) -> None:
        p1, p2 = self._patches()
        with p1, p2:
            d1 = self._run(self.tmp / "a.mp3", self._cfg())
            first_calls = len(self.calls)
            with self.assertLogs("mypodcast", level="INFO") as cm:
                d2 = self._run(self.tmp / "b.mp3", self._cfg())

        self.assertEqual(first_calls, 2)
        self.assertEqual(len(self.calls), 2, "第二次运行不应再发 TTS 请求")
        joined = "\n".join(cm.output)
        self.assertIn("缓存命中 2 块", joined)
        self.assertIn("未命中 0 块", joined)
        # 重跑必须打印与上次的耗时对比，而不只是本次数字（Q2①）
        self.assertIn("上次同样 2 块耗时", joined)
        # 时长取自真实 ffprobe；两条路径的块字节相同，听感等价（Q2② 允许 ±1s）
        self.assertLessEqual(abs(d1 - d2), 1)
        for name in ("a.mp3", "b.mp3"):
            self.assertGreater((self.tmp / name).stat().st_size, 0)
        self.assertEqual(len(list(self.cache_dir.glob("*.audio"))), 2)

    def test_cache_hit_bytes_equal_first_write(self) -> None:
        p1, p2 = self._patches()
        with p1, p2:
            self._run(self.tmp / "a.mp3", self._cfg())
            stored = {p.name: p.read_bytes() for p in self.cache_dir.glob("*.audio")}
            self._run(self.tmp / "b.mp3", self._cfg())
        self.assertEqual(
            {p.name: p.read_bytes() for p in self.cache_dir.glob("*.audio")}, stored
        )
        self.assertTrue(all(v == SEED for v in stored.values()))

    def test_partial_cache_resumes_only_missing_chunks(self) -> None:
        p1, p2 = self._patches()
        with p1, p2:
            self._run(self.tmp / "a.mp3", self._cfg())
            blocks = sorted(self.cache_dir.glob("*.audio"))
            blocks[0].unlink()  # 模拟中断：只完成了一块
            with self.assertLogs("mypodcast", level="INFO") as cm:
                self._run(self.tmp / "b.mp3", self._cfg())
        self.assertEqual(len(self.calls), 3, "只应补合成缺失的那一块")
        joined = "\n".join(cm.output)
        self.assertIn("缓存命中 1 块", joined)
        self.assertIn("未命中 1 块", joined)

    def test_truncated_cache_block_is_rejected_and_resynthesized(self) -> None:
        p1, p2 = self._patches()
        with p1, p2:
            self._run(self.tmp / "a.mp3", self._cfg())
            blocks = sorted(self.cache_dir.glob("*.audio"))
            blocks[0].write_bytes(b"\x00junk")  # 非空但不可解码
            with self.assertLogs("mypodcast", level="INFO") as cm:
                self._run(self.tmp / "b.mp3", self._cfg())
        self.assertEqual(len(self.calls), 3)
        self.assertIn("未命中 1 块", "\n".join(cm.output))

    def test_cache_disabled_speaks_every_run(self) -> None:
        p1, p2 = self._patches()
        with p1, p2:
            self._run(self.tmp / "a.mp3", self._cfg(cache=False))
            self._run(self.tmp / "b.mp3", self._cfg(cache=False))
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(self.cache_dir.exists())


if __name__ == "__main__":
    unittest.main()
