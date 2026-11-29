"""成片后处理（src/audio_post.py）的契约测试。

钉住 issue #4 agent brief 的核心行为：
1. 默认归一化到 -16 LUFS / -1.5 dBTP（dual_mono 口径，mono 输出）
2. intro/outro 拼接 + acrossfade，时长 = 三段之和 - 2 x crossfade
3. enabled=false 且无 intro/outro -> 完全跳过后处理、字节不变
4. 失败（缺 ffmpeg / 输入损坏）抛 PipelineError，旧 mp3 保留
5. 回填同步 manifest 的 duration/size

所有 fixture 用 ffmpeg lavfi 现场生成，测试不写仓库 output/。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.audio_post import (  # noqa: E402
    TOLERANCE_LU,
    backfill,
    measure,
    parse_audio_config,
    postprocess_episode,
    validate_audio_config,
)
from src.core import PipelineError  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
HAS_FFMPEG = bool(FFMPEG and FFPROBE)


def _tone(path: Path, *, seconds: float, freq: float = 220.0,
          volume: float = 0.02, sample_rate: int = 24000) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i",
         f"sine=frequency={freq}:sample_rate={sample_rate}:duration={seconds}",
         "-af", f"volume={volume}", "-ac", "1", "-ar", str(sample_rate),
         "-c:a", "libmp3lame", "-b:a", "96k", str(path)],
        check=True,
    )
    return path


def _spiky(path: Path, *, seconds: float = 10) -> Path:
    """高峰均比的「说话 + 偶发爆音」素材：loudnorm 在 TP 顶到 -1.5 时够不到 -16，
    用来钉住 limiter 顶推路径（峰值受限内容也必须落进验收窗口）。"""
    expr = r"0.02*sin(2*PI*220*t)+if(lt(mod(t\,1.5)\,0.03)\,0.5\,0)"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"aevalsrc={expr}:s=24000:d={seconds}",
         "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", "96k", str(path)],
        check=True,
    )
    return path


def _impulse_train(path: Path, *, seconds: float = 20) -> Path:
    """峰均比极大：几乎全静音 + 每 2s 一次 10ms 冲击（实测 I=-24.1 / TP=-1.54，
    阶梯码率 + limiter 都够不到组合目标），用来钉住「不达标就失败、不静默发布」。"""
    expr = r"if(lt(mod(t\,2)\,0.01)\,0.9\,0.001*sin(2*PI*220*t))"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"aevalsrc={expr}:s=24000:d={seconds}",
         "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", "96k", str(path)],
        check=True,
    )
    return path


def _probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate,channels",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    stream = json.loads(out)["streams"][0]
    return {"sample_rate": int(stream["sample_rate"]), "channels": int(stream["channels"])}


class _TmpCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestParseConfig(_TmpCase):
    def test_defaults_are_loudnorm_on_without_intro_outro(self) -> None:
        acfg = parse_audio_config({}, base_dir=self.tmp)
        self.assertTrue(acfg.loudnorm_enabled)
        self.assertEqual(acfg.target_lufs, -16.0)
        self.assertEqual(acfg.true_peak_db, -1.5)
        self.assertEqual(acfg.crossfade_sec, 0.5)
        self.assertIsNone(acfg.intro)
        self.assertIsNone(acfg.outro)

    def test_relative_asset_path_resolves_against_base_dir(self) -> None:
        intro = _tone(self.tmp / "intro.mp3", seconds=1)
        acfg = parse_audio_config(
            {"audio": {"intro": {"path": "intro.mp3"}}}, base_dir=self.tmp
        )
        self.assertEqual(acfg.intro, intro.resolve())

    def test_missing_intro_path_fails_fast(self) -> None:
        with self.assertRaises(PipelineError):
            parse_audio_config({"audio": {"intro": {"path": "nope.mp3"}}}, base_dir=self.tmp)

    def test_out_of_range_target_rejected(self) -> None:
        with self.assertRaises(PipelineError):
            parse_audio_config({"audio": {"loudnorm": {"target_lufs": -3}}}, base_dir=self.tmp)

    def test_string_intro_is_accepted(self) -> None:
        intro = _tone(self.tmp / "intro.mp3", seconds=1)
        acfg = parse_audio_config({"audio": {"intro": "intro.mp3"}}, base_dir=self.tmp)
        self.assertEqual(acfg.intro, intro.resolve())

    def test_non_path_intro_type_rejected(self) -> None:
        with self.assertRaises(PipelineError):
            parse_audio_config({"audio": {"intro": 42}}, base_dir=self.tmp)

    def test_crossfade_not_shorter_than_intro_rejected(self) -> None:
        _tone(self.tmp / "intro.mp3", seconds=1)
        with self.assertRaises(PipelineError):
            validate_audio_config(
                {"audio": {"intro": {"path": "intro.mp3"}, "crossfade_sec": 1.5}},
                base_dir=self.tmp,
            )

    def test_disabled_without_intro_outro_needs_no_processing(self) -> None:
        # 两个阶段都关掉才算「完全跳过后处理」；level_normalize 缺省开启（issue #12）
        acfg = parse_audio_config(
            {"audio": {"loudnorm": {"enabled": False},
                       "level_normalize": {"enabled": False}}},
            base_dir=self.tmp,
        )
        self.assertFalse(acfg.needs_processing)

    def test_level_normalize_alone_requires_processing(self) -> None:
        acfg = parse_audio_config(
            {"audio": {"loudnorm": {"enabled": False}}}, base_dir=self.tmp
        )
        self.assertTrue(acfg.needs_processing,
                        "loudnorm 关了但短时归一还在，仍需进入后处理")


@unittest.skipUnless(HAS_FFMPEG, "需要 ffmpeg/ffprobe")
class TestPostprocess(_TmpCase):
    def test_normalizes_to_target_and_mono_44k(self) -> None:
        mp3 = _tone(self.tmp / "episode.mp3", seconds=8)
        post = postprocess_episode(mp3, {"audio": {}}, base_dir=self.tmp)
        self.assertIsNotNone(post)
        duration, size = post  # type: ignore[misc]
        self.assertGreater(size, 4096)
        self.assertLessEqual(abs(duration - 8), 1)

        got = measure(mp3)
        self.assertLessEqual(abs(got["i"] - (-16.0)), TOLERANCE_LU,
                             f"整集响度应落在 -16±0.5 LUFS，实际 {got['i']}")
        self.assertLessEqual(got["tp"], -1.5,
                             f"真峰值应 <= -1.5 dBTP，实际 {got['tp']}")
        fmt = _probe(mp3)
        self.assertEqual(fmt["channels"], 1, "输出必须保持单声道（dual_mono 口径）")
        self.assertEqual(fmt["sample_rate"], 44100, "输出采样率必须显式固定")

    def test_crest_heavy_content_still_meets_both_targets(self) -> None:
        # 回归：峰值受限内容以前只能到 -16.5~-16.6（TP 已在 -1.5），靠 limiter 顶推才达标
        mp3 = _spiky(self.tmp / "episode.mp3", seconds=10)
        post = postprocess_episode(mp3, {"audio": {}}, base_dir=self.tmp)
        self.assertIsNotNone(post)
        got = measure(mp3)
        self.assertLessEqual(abs(got["i"] - (-16.0)), TOLERANCE_LU,
                             f"陡峭内容也应落进 -16±0.5，实际 {got['i']}")
        self.assertLessEqual(got["tp"], -1.5,
                             f"真峰值应 <= -1.5 dBTP，实际 {got['tp']}")
        fmt = _probe(mp3)
        self.assertEqual(fmt["channels"], 1)
        self.assertEqual(fmt["sample_rate"], 44100)

    def test_dual_mono_reading_is_3lu_higher_than_plain(self) -> None:
        mp3 = _tone(self.tmp / "episode.mp3", seconds=4)
        dual = measure(mp3, dual_mono=True)
        plain = measure(mp3, dual_mono=False)
        self.assertLessEqual(abs((dual["i"] - plain["i"]) - 3.0), 0.3,
                             "dual_mono 口径应比单声道读数高约 3 LU（复制成两路）")

    def test_intro_outro_crossfade_duration(self) -> None:
        body = _tone(self.tmp / "body.mp3", seconds=6, freq=220)
        intro = _tone(self.tmp / "intro.mp3", seconds=3, freq=660)
        outro = _tone(self.tmp / "outro.mp3", seconds=2, freq=330)
        cfg = {
            "audio": {
                "intro": {"path": "intro.mp3"},
                "outro": {"path": "outro.mp3"},
                "crossfade_sec": 0.5,
            }
        }
        post = postprocess_episode(body, cfg, base_dir=self.tmp)
        self.assertIsNotNone(post)
        duration, _ = post  # type: ignore[misc]
        expected = 3 + 6 + 2 - 2 * 0.5
        self.assertLessEqual(abs(duration - expected), 1,
                             f"时长应为三段之和 - 2x0.5s ≈ {expected}s，实际 {duration}s")
        self.assertGreater(intro.stat().st_size, 0)
        self.assertGreater(outro.stat().st_size, 0)

    def test_hard_cut_when_crossfade_zero(self) -> None:
        body = _tone(self.tmp / "body.mp3", seconds=4)
        intro = _tone(self.tmp / "intro.mp3", seconds=2, freq=660)
        cfg = {
            "audio": {
                "intro": {"path": "intro.mp3"},
                "crossfade_sec": 0,
            }
        }
        post = postprocess_episode(body, cfg, base_dir=self.tmp)
        self.assertIsNotNone(post)
        duration, _ = post  # type: ignore[misc]
        self.assertLessEqual(abs(duration - 6), 1)

    def test_disabled_is_byte_identical_noop(self) -> None:
        mp3 = _tone(self.tmp / "episode.mp3", seconds=3)
        before = mp3.read_bytes()
        result = postprocess_episode(
            mp3,
            {"audio": {"loudnorm": {"enabled": False},
                       "level_normalize": {"enabled": False}}},
            base_dir=self.tmp,
        )
        self.assertIsNone(result, "未启用且无 intro/outro 时必须返回 None（build 走原路径）")
        self.assertEqual(mp3.read_bytes(), before, "跳过后处理时文件必须字节一致")

    def test_corrupt_input_keeps_old_file(self) -> None:
        mp3 = self.tmp / "episode.mp3"
        mp3.write_bytes(b"this is not audio" * 100)
        before = mp3.read_bytes()
        with self.assertRaises(PipelineError):
            postprocess_episode(mp3, {"audio": {}}, base_dir=self.tmp)
        self.assertEqual(mp3.read_bytes(), before, "失败时必须保留旧 mp3")
        leftovers = list(self.tmp.glob(".pp*"))
        self.assertEqual(leftovers, [], f"失败后不应残留临时文件: {leftovers}")

    def test_missing_ffmpeg_raises(self) -> None:
        mp3 = _tone(self.tmp / "episode.mp3", seconds=1)
        with mock.patch("src.audio_post.shutil.which", return_value=None):
            with self.assertRaises(PipelineError):
                postprocess_episode(mp3, {"audio": {}}, base_dir=self.tmp)

    def test_unreachable_target_raises_and_keeps_old_file(self) -> None:
        mp3 = _impulse_train(self.tmp / "episode.mp3")
        before = mp3.read_bytes()
        with self.assertRaises(PipelineError):
            postprocess_episode(mp3, {"audio": {}}, base_dir=self.tmp)
        self.assertEqual(mp3.read_bytes(), before, "未达标时不能覆盖原文件")
        leftovers = list(self.tmp.glob(".pp*"))
        self.assertEqual(leftovers, [], f"失败后不应残留临时文件: {leftovers}")

    def test_validate_rejects_undecodable_intro(self) -> None:
        bad = self.tmp / "intro.mp3"
        bad.write_bytes(b"junk" * 500)
        with self.assertRaises(PipelineError):
            validate_audio_config(
                {"audio": {"intro": {"path": "intro.mp3"}}}, base_dir=self.tmp
            )


@unittest.skipUnless(HAS_FFMPEG, "需要 ffmpeg/ffprobe")
class TestBuildIntegration(_TmpCase):
    """build 侧的失败语义：配置错误在 TTS 前失败；后处理失败保留旧成片。"""

    def _draft(self) -> Path:
        draft = self.tmp / "drafts" / "series-x" / "ep-01.md"
        draft.parent.mkdir(parents=True)
        draft.write_text(
            """---
title: "测试集"
series: "X 系列"
series_slug: "series-x"
episode: 1
total: 1
---
[host] 这是一段测试文字，长度足够，不会触发段落为空保护。
""",
            encoding="utf-8",
        )
        return draft

    def test_run_rejects_missing_intro_before_tts(self) -> None:
        from src import build as build_mod

        draft = self._draft()
        out_dir = self.tmp / "out"
        out_dir.mkdir()
        config = self.tmp / "config.yaml"
        config.write_text(
            "tts:\n  backend: edge-tts\naudio:\n  intro:\n    path: missing-intro.mp3\n",
            encoding="utf-8",
        )
        with mock.patch.object(build_mod, "build_episode_audio",
                               side_effect=AssertionError("TTS 不应被调用")) as tts:
            with self.assertRaises(PipelineError):
                build_mod.run(draft.parent, out_dir, config)
        tts.assert_not_called()

    def test_run_one_restores_published_mp3_on_postprocess_failure(self) -> None:
        from src import build as build_mod
        from src.naming import ep_output_dir

        draft = self._draft()
        out_dir = self.tmp / "out"
        out_dir.mkdir()
        ep_dir = Path(ep_output_dir(str(out_dir), "X 系列", 1, "series-x"))
        ep_dir.mkdir(parents=True)
        published = ep_dir / "episode.mp3"
        _tone(published, seconds=2)
        before = published.read_bytes()

        def fake_build(segments, voice_map, cfg, out, title, **kwargs):
            mp3 = Path(ep_output_dir(str(out), "X 系列", 1, "series-x")) / "episode.mp3"
            _tone(mp3, seconds=3, volume=0.5)
            return mp3, 3

        cfg = {
            "podcast": {}, "tts": {"backend": "edge-tts"}, "llm": {"enable": False},
            "audio": {"loudnorm": {"enabled": True}},
        }
        with mock.patch.object(build_mod, "build_episode_audio", side_effect=fake_build):
            with mock.patch.object(build_mod, "postprocess_episode",
                                   side_effect=PipelineError("后处理未达标")):
                with self.assertRaises(PipelineError):
                    build_mod.run_one(draft, out_dir, cfg, base_dir=self.tmp)

        self.assertEqual(published.read_bytes(), before, "后处理失败必须还原上一次发布的 mp3")
        self.assertEqual(list(ep_dir.glob(".*.pre-post")), [], "临时备份不能残留")

    def test_run_one_postprocesses_and_syncs_manifest(self) -> None:
        from src import build as build_mod
        from src.naming import ep_output_dir

        draft = self.tmp / "drafts" / "series-x" / "ep-01.md"
        draft.parent.mkdir(parents=True)
        draft.write_text(
            """---
title: "测试集"
series: "X 系列"
series_slug: "series-x"
episode: 1
total: 1
---
[host] 这是一段测试文字，长度足够，不会触发段落为空保护。
""",
            encoding="utf-8",
        )
        out_dir = self.tmp / "out"
        out_dir.mkdir()

        def fake_build(segments, voice_map, cfg, out, title, **kwargs):
            ep_dir = Path(ep_output_dir(str(out), cfg.get("series_title", "X 系列"), 1, "series-x"))
            ep_dir.mkdir(parents=True, exist_ok=True)
            mp3 = ep_dir / "episode.mp3"
            _tone(mp3, seconds=3, volume=0.05)
            return mp3, 3

        cfg = {
            "podcast": {}, "tts": {"backend": "edge-tts"}, "llm": {"enable": False},
            "audio": {"loudnorm": {"enabled": True}},
        }
        with mock.patch.object(build_mod, "build_episode_audio", side_effect=fake_build):
            build_mod.run_one(draft, out_dir, cfg, base_dir=self.tmp)

        mp3 = Path(ep_output_dir(str(out_dir), "X 系列", 1, "series-x")) / "episode.mp3"
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        entry = manifest["episodes"][0]
        self.assertEqual(entry["size"], mp3.stat().st_size, "manifest size 必须是后处理后的实际大小")
        got = measure(mp3)
        self.assertLessEqual(abs(got["i"] - (-16.0)), TOLERANCE_LU,
                             "build 产物应已完成响度归一化")


@unittest.skipUnless(HAS_FFMPEG, "需要 ffmpeg/ffprobe")
class TestBackfill(_TmpCase):
    def test_backfill_updates_manifest_and_rebuilds_feed(self) -> None:
        out = self.tmp / "output"
        ep_dir = out / "series" / "demo" / "ep-01"
        ep_dir.mkdir(parents=True)
        mp3 = _tone(ep_dir / "episode.mp3", seconds=4)
        (out / "manifest.json").write_text(
            json.dumps({"episodes": [{
                "_key": "demo::ep-01", "slug": "demo", "ep_index": 1,
                "title": "Demo", "series": "Demo", "episode": 1, "total": 1,
                "duration": 0, "size": 0,
                "url": "series/demo/ep-01/episode.mp3",
                "date": "2026-01-01", "created": "2026-01-01",
                "updated": "2026-01-01", "format": "solo", "chapter": "",
                "voice": "", "description": "", "subtitle": "", "source_hash": None,
            }]}),
            encoding="utf-8",
        )
        cfg = {"audio": {"loudnorm": {"enabled": True}}, "podcast": {"title": "T", "website": "https://example.com"}}
        result = backfill(out, cfg, base_dir=self.tmp)
        self.assertEqual(result["done"], ["demo::ep-01"])

        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        entry = manifest["episodes"][0]
        self.assertGreater(entry["duration"], 0, "回填后 manifest duration 必须更新")
        self.assertEqual(entry["size"], mp3.stat().st_size, "回填后 manifest size 必须与磁盘一致")
        self.assertTrue((out / "feed.xml").is_file())
        self.assertTrue((out / "index.html").is_file())

    def test_backfill_parallel_jobs(self) -> None:
        out = self.tmp / "output"
        episodes = []
        for idx in (1, 2):
            ep_dir = out / "series" / "demo" / f"ep-0{idx}"
            ep_dir.mkdir(parents=True)
            _tone(ep_dir / "episode.mp3", seconds=2, freq=220 + idx)
            episodes.append({
                "_key": f"demo::ep-0{idx}", "slug": "demo", "ep_index": idx,
                "title": f"Demo {idx}", "series": "Demo", "episode": idx, "total": 2,
                "duration": 0, "size": 0,
                "url": f"series/demo/ep-0{idx}/episode.mp3",
                "date": "2026-01-01", "created": "2026-01-01", "updated": "2026-01-01",
                "format": "solo", "chapter": "", "voice": "", "description": "",
                "subtitle": "", "source_hash": None,
            })
        (out / "manifest.json").write_text(json.dumps({"episodes": episodes}), encoding="utf-8")
        cfg = {"audio": {"loudnorm": {"enabled": True}}, "podcast": {"title": "T"}}
        result = backfill(out, cfg, base_dir=self.tmp, jobs=2)
        self.assertEqual(sorted(result["done"]), ["demo::ep-01", "demo::ep-02"])
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        for entry in manifest["episodes"]:
            self.assertGreater(entry["duration"], 0)
            self.assertGreater(entry["size"], 4096)

    def _seed_manifest(self, out: Path, keys: list[tuple[str, int]]) -> None:
        episodes = []
        for slug, idx in keys:
            episodes.append({
                "_key": f"{slug}::ep-{idx:02d}", "slug": slug, "ep_index": idx,
                "title": f"{slug} {idx}", "series": slug, "episode": idx, "total": len(keys),
                "duration": 0, "size": 0,
                "url": f"series/{slug}/ep-{idx:02d}/episode.mp3",
                "date": "2026-01-01", "created": "2026-01-01", "updated": "2026-01-01",
                "format": "solo", "chapter": "", "voice": "", "description": "",
                "subtitle": "", "source_hash": None,
            })
        (out / "manifest.json").write_text(json.dumps({"episodes": episodes}), encoding="utf-8")

    def test_backfill_is_idempotent_with_intro(self) -> None:
        out = self.tmp / "output"
        ep_dir = out / "series" / "demo" / "ep-01"
        ep_dir.mkdir(parents=True)
        _tone(ep_dir / "episode.mp3", seconds=4)
        _tone(self.tmp / "intro.mp3", seconds=1)
        self._seed_manifest(out, [("demo", 1)])
        cfg = {
            "audio": {"intro": {"path": "intro.mp3"}},
            "podcast": {"title": "T", "website": "https://example.com"},
        }
        first = backfill(out, cfg, base_dir=self.tmp)
        self.assertEqual(first["done"], ["demo::ep-01"])
        mp3 = ep_dir / "episode.mp3"
        duration_once = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["episodes"][0]["duration"]

        second = backfill(out, cfg, base_dir=self.tmp)
        self.assertEqual(second["done"], [], "已回填过的集不能再次拼接 intro")
        self.assertEqual(second["skipped"], ["demo::ep-01"])
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["episodes"][0]["duration"], duration_once)
        self.assertIn("audio_post", manifest["episodes"][0], "manifest 应记后处理指纹")
        self.assertGreater(mp3.stat().st_size, 0)

    def test_backfill_partial_failure_still_persists_successes(self) -> None:
        out = self.tmp / "output"
        good = out / "series" / "demo" / "ep-01"
        bad = out / "series" / "demo" / "ep-02"
        good.mkdir(parents=True)
        bad.mkdir(parents=True)
        _tone(good / "episode.mp3", seconds=3)
        (bad / "episode.mp3").write_bytes(b"not audio" * 200)
        self._seed_manifest(out, [("demo", 1), ("demo", 2)])
        cfg = {"audio": {"loudnorm": {"enabled": True}},
               "podcast": {"title": "T", "website": "https://example.com"}}

        with self.assertRaises(PipelineError):
            backfill(out, cfg, base_dir=self.tmp)

        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        entry = next(e for e in manifest["episodes"] if e["_key"] == "demo::ep-01")
        self.assertGreater(entry["duration"], 0, "成功的集必须已写入 manifest")
        self.assertGreater(entry["size"], 0)
        self.assertIn("audio_post", entry)
        self.assertTrue((out / "feed.xml").is_file(), "成功集应触发 feed 重建")

    def test_backfill_only_unmatched_raises(self) -> None:
        out = self.tmp / "output"
        ep_dir = out / "series" / "demo" / "ep-01"
        ep_dir.mkdir(parents=True)
        _tone(ep_dir / "episode.mp3", seconds=2)
        self._seed_manifest(out, [("demo", 1)])
        with self.assertRaises(PipelineError):
            backfill(out, {"audio": {"loudnorm": {"enabled": True}}},
                     base_dir=self.tmp, only=["demo::ep-09"])

    def test_backfill_refuses_when_no_processing_needed(self) -> None:
        out = self.tmp / "output"
        (out / "series").mkdir(parents=True)
        with self.assertRaises(PipelineError):
            backfill(out, {"audio": {"loudnorm": {"enabled": False},
                                     "level_normalize": {"enabled": False}}},
                     base_dir=self.tmp)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
