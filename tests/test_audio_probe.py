"""语音泡探针（src/audio_probe.py，含 CLI）的契约测试。

验收口径（issue #12）：silencedetect -35 dB / d=0.5 -> 取 >=5 s 语音泡 -> 逐泡 ebur128 I
（dual_mono）-> 极差 <= 2.0 LU。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.audio_probe import bubble_loudness, detect_bubbles, probe_report  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
HAS_FFMPEG = bool(FFMPEG and FFPROBE)


def _tone(path: Path, *, seconds: float, volume: float, freq: float = 220.0) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}",
         "-af", f"volume={volume}", "-ac", "1", "-ar", "48000",
         "-c:a", "libmp3lame", "-b:a", "128k", str(path)],
        check=True,
    )
    return path


def _two_bubbles(tmp: Path) -> Path:
    a = _tone(tmp / "a.wav", seconds=6, volume=0.26)
    gap = tmp / "gap.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1",
         "-c:a", "pcm_s16le", str(gap)],
        check=True,
    )
    b = _tone(tmp / "b.wav", seconds=6, volume=0.70, freq=330)
    out = tmp / "two.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-i", str(a), "-i", str(gap), "-i", str(b),
         "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]", "-map", "[out]",
         "-ac", "1", "-ar", "48000", "-c:a", "libmp3lame", "-b:a", "128k", str(out)],
        check=True,
    )
    return out


@unittest.skipUnless(HAS_FFMPEG, "需要 ffmpeg/ffprobe")
class TestProbe(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_detects_two_bubbles(self) -> None:
        mp3 = _two_bubbles(self.tmp)
        bubbles = detect_bubbles(mp3, min_sec=5.0)
        self.assertEqual(len(bubbles), 2, f"应识别出 2 个 >=5 s 语音泡，实测 {bubbles}")
        self.assertLess(bubbles[0][1], bubbles[1][0], "语音泡应按时序、不重叠")

    def test_bubble_loudness_tracks_level_difference(self) -> None:
        mp3 = _two_bubbles(self.tmp)
        values = bubble_loudness(mp3, min_sec=5.0)
        self.assertEqual(len(values), 2)
        self.assertGreater(values[1] - values[0], 6.0,
                           f"第二段应明显更响（约 +8.6 dB），实测 {values}")

    def test_report_marks_failure_above_two_lu(self) -> None:
        report = probe_report(_two_bubbles(self.tmp), min_sec=5.0)
        self.assertEqual(report["count"], 2)
        self.assertGreater(report["spread_lu"], 2.0)
        self.assertFalse(report["pass"], "极差 >2 LU 时 pass 必须为 false")
        self.assertEqual(len(report["bubbles"]), 2)
        for b in report["bubbles"]:
            self.assertLess(b["start"], b["end"])

    def test_report_on_single_bubble_is_vacuous_pass(self) -> None:
        mp3 = _tone(self.tmp / "one.mp3", seconds=6, volume=0.26)
        report = probe_report(mp3, min_sec=5.0)
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["spread_lu"], 0.0)
        self.assertTrue(report["pass"])

    def test_cli_script_emits_json(self) -> None:
        mp3 = _two_bubbles(self.tmp)
        proc = subprocess.run(
            [sys.executable, "-m", "src.audio_probe", str(mp3), "--min-sec", "5", "--json"],
            capture_output=True, text=True, cwd=str(ROOT),
        )
        self.assertEqual(proc.returncode, 1, proc.stderr[-800:])  # 有集不达标 → 非零，可当门禁
        data = json.loads(proc.stdout)
        self.assertEqual(data["count"], 2)
        self.assertFalse(data["pass"])
