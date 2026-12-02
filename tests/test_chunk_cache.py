"""守护 src/backends/_chunk_cache.py：块级 TTS 缓存的读写契约与 key 稳定性。

为什么钉这些
------------
单集合成 8–12 分钟，中途失败若整集重来，试错代价极大。缓存的价值全在两条：
①命中的字节必须与首次写入完全一致（否则等于换了声音）；②任何影响音频的输入
一改，就必须算另一块（否则拿旧音色/旧语速的音频冒充）。这两条错了都不会报错，
只会静默出片，所以显式钉住。

seam：ChunkCache.lookup/store、make_key、synth_with_cache —— 都是模块公开接口，
不碰内部文件名布局。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.backends._chunk_cache import (  # noqa: E402
    ChunkCache, clean, make_key, model_fingerprint, synth_with_cache,
)

AUDIO = b"ID3\x04\x00\x00\x00\x00\x00\x00fake-mp3-bytes"


class ChunkCacheReadWriteTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "cache"
        self.cache = ChunkCache(self.root, enabled=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_lookup_missing_key_returns_none(self) -> None:
        self.assertIsNone(self.cache.lookup("deadbeef"))

    def test_store_then_lookup_returns_identical_bytes(self) -> None:
        self.cache.store("k1", AUDIO)
        self.assertEqual(self.cache.lookup("k1"), AUDIO)

    def test_store_creates_nested_cache_dir(self) -> None:
        self.cache.store("k2", AUDIO)
        self.assertTrue(self.root.is_dir())

    def test_empty_leftover_file_is_not_served_as_hit(self) -> None:
        self.cache.store("k3", AUDIO)
        self.cache.path_for("k3").write_bytes(b"")
        self.assertIsNone(self.cache.lookup("k3"))

    def test_store_leaves_no_partial_files(self) -> None:
        self.cache.store("k4", AUDIO)
        leftovers = [p.name for p in self.root.iterdir() if p.name != "k4.audio"]
        self.assertEqual(leftovers, [])

    def test_disabled_cache_never_reads_or_writes(self) -> None:
        cache = ChunkCache(self.root, enabled=False)
        cache.store("k5", AUDIO)
        self.assertFalse(self.root.exists())
        self.assertIsNone(cache.lookup("k5"))

    def test_counters_track_hit_and_miss(self) -> None:
        self.cache.lookup("nope")
        self.cache.store("k6", AUDIO)
        self.cache.lookup("k6")
        self.assertEqual((self.cache.hits, self.cache.misses), (1, 1))


class MakeKeyTest(unittest.TestCase):
    PARTS = dict(
        text="你好，世界。", voice="Serena", instruct="用平静的语气",
        language="Chinese", speed=1.0, format="mp3",
        model="Qwen3-TTS:4200000000:1700000000", chunker=1,
    )

    def test_same_inputs_same_key(self) -> None:
        self.assertEqual(make_key(**self.PARTS), make_key(**self.PARTS))

    def test_key_is_hex_digest(self) -> None:
        key = make_key(**self.PARTS)
        self.assertEqual(len(key), 64)
        int(key, 16)

    def test_changing_voice_changes_key(self) -> None:
        other = dict(self.PARTS, voice="Vivian")
        self.assertNotEqual(make_key(**self.PARTS), make_key(**other))

    def test_changing_speed_or_instruct_or_model_changes_key(self) -> None:
        base = make_key(**self.PARTS)
        for patch in ({"speed": 1.1}, {"instruct": ""}, {"model": "other"},
                      {"chunker": 2}, {"language": "English"}, {"format": "wav"}):
            with self.subTest(patch=patch):
                self.assertNotEqual(base, make_key(**dict(self.PARTS, **patch)))


class ValidatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "cache"
        self.cache = ChunkCache(self.root, enabled=True, validator=lambda b: b.startswith(b"ID3"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validator_rejects_corrupt_block_and_deletes_it(self) -> None:
        self.cache.store("bad", b"truncated-garbage")
        self.assertIsNone(self.cache.lookup("bad"))
        self.assertFalse(self.cache.path_for("bad").exists())
        self.assertEqual(self.cache.misses, 1)

    def test_validator_accepts_good_block(self) -> None:
        self.cache.store("good", AUDIO)
        self.assertEqual(self.cache.lookup("good"), AUDIO)


class BaselineTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = ChunkCache(Path(self._tmp.name) / "cache", enabled=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_baseline_roundtrip(self) -> None:
        self.assertIsNone(self.cache.load_baseline())
        self.cache.save_baseline(123.5, 7)
        base = self.cache.load_baseline()
        self.assertIsNotNone(base)
        self.assertEqual(base["elapsed_sec"], 123.5)
        self.assertEqual(base["chunks"], 7)

    def test_disabled_cache_has_no_baseline(self) -> None:
        cache = ChunkCache(Path(self._tmp.name) / "off", enabled=False)
        cache.save_baseline(1.0, 1)
        self.assertIsNone(cache.load_baseline())


class CleanTest(unittest.TestCase):
    def test_clean_removes_tree_and_returns_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "cache"
            (root / "sub").mkdir(parents=True)
            (root / "sub" / "a.audio").write_bytes(b"0123456789")
            self.assertEqual(clean(root), 10)
            self.assertFalse(root.exists())

    def test_clean_missing_dir_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(clean(Path(td) / "cache"), 0)

    def test_clean_refuses_home(self) -> None:
        with self.assertRaises(ValueError):
            clean(Path.home())
        with self.assertRaises(ValueError):
            clean(Path("/"))


class ModelFingerprintTest(unittest.TestCase):
    def test_missing_model_yields_unknown(self) -> None:
        self.assertEqual(model_fingerprint("/nonexistent/model-dir"), "unknown")

    def test_fingerprint_changes_with_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = Path(td) / "model.safetensors"
            w.write_bytes(b"a" * 10)
            first = model_fingerprint(td)
            w.write_bytes(b"a" * 20)
            self.assertNotEqual(first, model_fingerprint(td))


class SynthWithCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = ChunkCache(Path(self._tmp.name), enabled=True)
        self.calls = 0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _synth(self) -> bytes:
        self.calls += 1
        return AUDIO

    def test_miss_calls_synth_then_hit_does_not(self) -> None:
        self.assertEqual(asyncio.run(synth_with_cache(self.cache, "kk", self._synth)), AUDIO)
        self.assertEqual(asyncio.run(synth_with_cache(self.cache, "kk", self._synth)), AUDIO)
        self.assertEqual(self.calls, 1)
        self.assertEqual((self.cache.hits, self.cache.misses), (1, 1))


if __name__ == "__main__":
    unittest.main()
