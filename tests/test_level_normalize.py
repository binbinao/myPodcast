"""句/≈1 s 窗短时电平归一（src/level_normalize.py）的契约测试。

钉住 issue #12 agent brief：
1. 纯增益、不压动态：增益只由「1 s 窗能量均值」与整集参考之差决定
2. clamp ±max_gain_db；静音帧不外推增益（不放大呼吸/底噪）
3. 平滑：相邻帧增益差有上限（避免抽吸）
4. 非法配置 fail fast（PipelineError）
5. 端到端：多段阶梯音源经 postprocess_episode 后，≥5 s 语音泡逐泡 I 极差 <= 2.0 LU
6. enabled=false 时完全不进入该阶段（字节等价）
7. audio_post 指纹包含 level_normalize，改配置会触发重跑
"""
from __future__ import annotations

import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.audio_probe import bubble_loudness  # noqa: E402
from src.audio_post import (  # noqa: E402
    audio_post_fingerprint,
    measure,
    parse_audio_config,
    postprocess_episode,
)
from src.core import PipelineError  # noqa: E402
from src.level_normalize import (  # noqa: E402
    LevelNormConfig,
    energy_mean_levels,
    estimate_gains,
    normalize_levels,
    parse_level_norm_config,
    smooth_gains,
)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
HAS_FFMPEG = bool(FFMPEG and FFPROBE)


def _tone(path: Path, *, seconds: float, freq: float = 220.0,
          volume: float = 0.02, sample_rate: int = 48000) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i",
         f"sine=frequency={freq}:sample_rate={sample_rate}:duration={seconds}",
         "-af", f"volume={volume}", "-ac", "1", "-ar", str(sample_rate),
         "-c:a", "libmp3lame", "-b:a", "128k", str(path)],
        check=True,
    )
    return path


def _stepped_episode(path: Path) -> Path:
    """4 段 5 s 阶梯音（音量差约 24 dB）+ 0.8 s 静音间隔：模拟 TTS 逐句音量阶梯。"""
    segs: list[Path] = []
    volumes = (0.26, 0.60, 0.42, 0.33)  # RMS ≈ -32.8/-26.5/-29.6/-31.7 dBFS
    for i, v in enumerate(volumes):
        seg = path.with_name(f"seg{i}.wav")
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", f"sine=frequency={220 + i * 20}:sample_rate=48000:duration=5",
             "-af", f"volume={v}", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(seg)],
            check=True,
        )
        segs.append(seg)
        if i < len(volumes) - 1:
            gap = path.with_name(f"gap{i}.wav")
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=0.8",
                 "-c:a", "pcm_s16le", str(gap)],
                check=True,
            )
            segs.append(gap)
    args: list[str] = []
    for s in segs:
        args += ["-i", str(s)]
    graph = "".join(f"[{i}:a]" for i in range(len(segs)))
    graph += f"concat=n={len(segs)}:v=0:a=1[out]"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args,
         "-filter_complex", graph, "-map", "[out]",
         "-ac", "1", "-ar", "48000", "-c:a", "libmp3lame", "-b:a", "128k", str(path)],
        check=True,
    )
    return path


class TestParseLevelNormConfig(unittest.TestCase):
    def test_defaults_enabled_one_second_window(self) -> None:
        cfg = parse_level_norm_config(None)
        self.assertTrue(cfg.enabled)
        self.assertAlmostEqual(cfg.window_sec, 1.0)
        self.assertAlmostEqual(cfg.max_gain_db, 8.0)
        self.assertAlmostEqual(cfg.smooth_sec, 0.35)
        self.assertGreater(cfg.hop_sec, 0)

    def test_disabled(self) -> None:
        cfg = parse_level_norm_config({"enabled": False})
        self.assertFalse(cfg.enabled)

    def test_invalid_values_fail_fast(self) -> None:
        for bad in (
            {"window_sec": 0},
            {"window_sec": 10},
            {"hop_sec": 0},
            {"hop_sec": 5},
            {"max_gain_db": -1},
            {"max_gain_db": 40},
            {"smooth_sec": -0.1},
            {"smooth_sec": 5},
            {"enabled": "yes"},
        ):
            with self.subTest(bad=bad), self.assertRaises(PipelineError):
                parse_level_norm_config(bad)


class TestEstimateGains(unittest.TestCase):
    HOP = 0.1

    def _steps(self) -> list[float]:
        # 2 s @ -30 dBFS 语音，2 s @ -20 dBFS 语音
        return [-30.0] * 20 + [-20.0] * 20

    def test_louder_segment_gets_negative_gain(self) -> None:
        gains = estimate_gains(self._steps(), LevelNormConfig(hop_sec=self.HOP))
        self.assertEqual(len(gains), 40)
        quiet = sum(gains[2:18]) / 16
        loud = sum(gains[22:38]) / 16
        self.assertGreater(quiet - loud, 8.0,
                           f"安静段应被抬升、大声段被压低，实测 {quiet:.1f} vs {loud:.1f}")

    def test_gain_is_clamped(self) -> None:
        levels = [-38.0] * 20 + [-10.0] * 20
        gains = estimate_gains(levels, LevelNormConfig(hop_sec=self.HOP, max_gain_db=8.0))
        self.assertLessEqual(max(gains), 8.0 + 1e-6)
        self.assertGreaterEqual(min(gains), -8.0 - 1e-6)

    def test_silence_does_not_boost(self) -> None:
        levels = [-20.0] * 20 + [-90.0] * 20
        gains = estimate_gains(levels, LevelNormConfig(hop_sec=self.HOP))
        tail = gains[30:]
        self.assertTrue(all(abs(g - gains[-1]) < 3.0 for g in tail),
                        f"静音段增益应保持（不把底噪抬起来），实测尾部 {tail[:5]}")
        self.assertLessEqual(max(tail), max(gains[:20]) + 3.0)

    def test_smoothing_limits_step_between_frames(self) -> None:
        alt = [-25.0] * 30 + [-15.0] * 30
        gains = estimate_gains(alt, LevelNormConfig(hop_sec=self.HOP, smooth_sec=0.5))
        steps = [abs(b - a) for a, b in zip(gains, gains[1:])]
        self.assertLessEqual(max(steps[5:]), 3.0,
                             f"相邻帧增益差应被平滑限制，实测 {max(steps[5:]):.2f} dB")

    def test_hop_is_carried_through(self) -> None:
        self.assertEqual(len(estimate_gains([-20.0] * 10, LevelNormConfig(hop_sec=0.25))), 10)

    def test_energy_mean_matches_manual_average(self) -> None:
        levels = [-20.0, -20.0, -30.0, -30.0, -30.0, -20.0]
        got = energy_mean_levels(levels, 3)
        for i, v in enumerate(got):
            lo = min(max(0, i - 1), len(levels) - 3)
            frames = levels[lo:lo + 3]
            power = sum(10.0 ** (x / 10.0) for x in frames) / 3
            self.assertAlmostEqual(v, 10.0 * math.log10(power), places=6,
                                   msg=f"第 {i} 帧应是长度恒为 3 的能量均值")

    def test_window_sec_changes_gain_profile(self) -> None:
        levels = [-30.0] * 10 + [-10.0] * 20 + [-30.0] * 10
        short = estimate_gains(levels, LevelNormConfig(hop_sec=self.HOP, window_sec=0.5))
        long = estimate_gains(levels, LevelNormConfig(hop_sec=self.HOP, window_sec=2.0))
        self.assertEqual(len(short), len(long))
        self.assertGreater(max(abs(a - b) for a, b in zip(short, long)), 0.5,
                           "window_sec 必须真的改变局部电平，而不是被忽略")

    def test_smooth_gains_is_monotone_toward_target(self) -> None:
        raw = [0.0] * 10 + [10.0] * 40
        out = smooth_gains(raw, hop_sec=0.1, smooth_sec=0.5)
        self.assertLess(out[10], 10.0, "第一帧不能立刻跳到目标（要平滑）")
        self.assertAlmostEqual(out[-1], 10.0, places=1, msg="稳态应收敛到目标增益")


@unittest.skipUnless(HAS_FFMPEG, "需要 ffmpeg/ffprobe")
class TestNormalizeLevelsEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stepped_source_without_normalization_has_wide_spread(self) -> None:
        mp3 = _stepped_episode(self.tmp / "episode.mp3")
        postprocess_episode(mp3, {"audio": {"level_normalize": {"enabled": False}}},
                            base_dir=self.tmp)
        bubbles = bubble_loudness(mp3, min_sec=4.0)
        self.assertEqual(len(bubbles), 4, f"应识别出 4 个语音泡，实测 {len(bubbles)}")
        spread = max(bubbles) - min(bubbles)
        self.assertGreater(spread, 4.0,
                           f"未做短时归一化时逐泡极差应明显 >4 LU（样本构造），实测 {spread:.2f}")

    def test_stepped_source_is_flattened_to_two_lu(self) -> None:
        mp3 = _stepped_episode(self.tmp / "episode.mp3")
        post = postprocess_episode(mp3, {"audio": {}}, base_dir=self.tmp)
        self.assertIsNotNone(post)
        bubbles = bubble_loudness(mp3, min_sec=4.0)
        self.assertEqual(len(bubbles), 4)
        spread = max(bubbles) - min(bubbles)
        self.assertLessEqual(spread, 2.0,
                             f"逐泡 I 极差应 <=2.0 LU，实测 {spread:.2f}（{bubbles}）")

    def test_disabled_stage_is_never_called(self) -> None:
        mp3 = _tone(self.tmp / "episode.mp3", seconds=4)
        with mock.patch("src.audio_post.level_normalize.normalize_levels",
                        side_effect=AssertionError("enabled=false 时不得进入该阶段")):
            postprocess_episode(
                mp3, {"audio": {"level_normalize": {"enabled": False}}}, base_dir=self.tmp
            )

    def test_failure_keeps_old_file(self) -> None:
        mp3 = _tone(self.tmp / "episode.mp3", seconds=4)
        before = mp3.read_bytes()
        with mock.patch("src.audio_post.level_normalize.normalize_levels",
                        side_effect=PipelineError("boom")):
            with self.assertRaises(PipelineError):
                postprocess_episode(mp3, {"audio": {}}, base_dir=self.tmp)
        self.assertEqual(mp3.read_bytes(), before, "失败时必须保留旧 mp3")
        self.assertEqual(list(self.tmp.glob(".pp*")), [], "失败后不应残留临时文件")

    def test_fingerprint_covers_level_normalize(self) -> None:
        on = audio_post_fingerprint(parse_audio_config({"audio": {}}, base_dir=self.tmp))
        off = audio_post_fingerprint(parse_audio_config(
            {"audio": {"level_normalize": {"enabled": False}}}, base_dir=self.tmp))
        self.assertEqual(on["version"], 3)
        self.assertIn("level_normalize", on)
        self.assertIn("level_algorithm", on, "算法常量也要进指纹，改常量才会触发重跑")
        self.assertEqual(off["version"], 1, "关掉后应退回 #12 之前的指纹")
        self.assertNotIn("level_normalize", off)
        self.assertNotIn("level_algorithm", off)


@unittest.skipUnless(HAS_FFMPEG, "需要 ffmpeg/ffprobe")
class TestNormalizeLevelsFileApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_returns_summary_and_writes_wav(self) -> None:
        src = _stepped_episode(self.tmp / "body.mp3")
        dst = self.tmp / "body_norm.wav"
        info = normalize_levels(src, dst, LevelNormConfig())
        self.assertTrue(dst.is_file())
        self.assertGreater(info["frames"], 0)
        self.assertGreater(info["gain_span_db"], 6.0)

    def test_short_source_is_skipped_gracefully(self) -> None:
        src = _tone(self.tmp / "tiny.mp3", seconds=0.5)
        dst = self.tmp / "tiny_norm.wav"
        info = normalize_levels(src, dst, LevelNormConfig(window_sec=1.0))
        self.assertFalse(info["applied"], "极短素材没有稳定参考电平，应跳过而不是报错")
        self.assertTrue(dst.is_file())
