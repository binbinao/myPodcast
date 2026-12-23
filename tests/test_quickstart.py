"""quickstart 隔离、部署预览与示例资产契约。"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.build import load_config

SUPPORT_PATH = ROOT / "scripts" / "quickstart_support.py"
spec = importlib.util.spec_from_file_location("quickstart_support", SUPPORT_PATH)
assert spec and spec.loader
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)


class TestQuickstartConfig(unittest.TestCase):
    def test_config_isolates_llm_key_and_selects_edge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "config.yaml"
            support.write_config(ROOT / "config.yaml", output, "edge-tts")
            cfg = yaml.safe_load(output.read_text(encoding="utf-8"))
        self.assertEqual(cfg["tts"]["backend"], "edge-tts")
        self.assertEqual(cfg["llm"]["api_key_env"], [support.NO_KEY_ENV])
        self.assertEqual(cfg["llm"]["api_key"], "")

    def test_tts_backend_env_overrides_only_when_set(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            default = load_config(ROOT / "config.yaml")
        with mock.patch.dict(os.environ, {"TTS_BACKEND": "EDGE-TTS"}, clear=True):
            override = load_config(ROOT / "config.yaml")
        self.assertEqual(default["tts"]["backend"], "qwen3-local")
        self.assertEqual(override["tts"]["backend"], "edge-tts")


class TestPreviewValidation(unittest.TestCase):
    def test_valid_preview_returns_counts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            audio = out / "series" / "demo" / "ep-01" / "episode.mp3"
            audio.parent.mkdir(parents=True)
            audio.write_bytes(b"audio")
            (out / "manifest.json").write_text(
                '{"episodes": [{"url": "series/demo/ep-01/episode.mp3"}]}',
                encoding="utf-8",
            )
            (out / "feed.xml").write_text(
                '<rss><channel><item /></channel></rss>', encoding="utf-8"
            )
            (out / "index.html").write_text(
                '<audio id="player-audio"></audio>', encoding="utf-8"
            )
            self.assertEqual(support.validate_preview(out), (1, 1))

    def test_missing_audio_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "manifest.json").write_text(
                '{"episodes": [{"url": "series/demo/ep-01/episode.mp3"}]}',
                encoding="utf-8",
            )
            (out / "feed.xml").write_text(
                '<rss><channel><item /></channel></rss>', encoding="utf-8"
            )
            (out / "index.html").write_text(
                '<audio id="player-audio"></audio>', encoding="utf-8"
            )
            with self.assertRaises(SystemExit):
                support.validate_preview(out)

    def test_prepare_preview_restores_only_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root"
            preview = Path(td) / "preview"
            audio = root / "output" / "series" / "demo" / "ep-01" / "episode.mp3"
            audio.parent.mkdir(parents=True)
            audio.write_bytes(
                b"version https://git-lfs.github.com/spec/v1\nsize 4\n"
            )
            draft = root / "drafts" / "demo" / "ep-01.md"
            draft.parent.mkdir(parents=True)
            draft.write_text("[host] demo", encoding="utf-8")
            with mock.patch.object(
                support.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=b"data"),
            ):
                support.prepare_preview(root, preview)
            copied = preview / audio.relative_to(root)
            self.assertEqual(copied.read_bytes(), b"data")
            self.assertIn(b"git-lfs", audio.read_bytes())

    def test_prepare_preview_reports_lfs_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root"
            preview = Path(td) / "preview"
            audio = root / "output" / "series" / "demo" / "ep-01" / "episode.mp3"
            audio.parent.mkdir(parents=True)
            audio.write_bytes(b"version https://git-lfs.github.com/spec/v1\n")
            (root / "drafts").mkdir()
            failure = subprocess.CalledProcessError(
                2, ["git", "lfs", "smudge"], stderr=b"network unavailable"
            )
            with mock.patch.object(support.subprocess, "run", side_effect=failure):
                with self.assertRaisesRegex(SystemExit, "network unavailable"):
                    support.prepare_preview(root, preview)


class TestQuickstartAssets(unittest.TestCase):
    def test_article_is_single_solo_episode(self) -> None:
        article = (ROOT / "examples" / "quickstart" / "article.md").read_text(
            encoding="utf-8"
        )
        meta = yaml.safe_load(article.split("---", 2)[1])
        self.assertEqual(meta["format"], "solo")
        self.assertEqual(meta["split_strategy"], "by_chars")
        self.assertEqual(meta["series_slug"], "quickstart-demo")

    def test_example_audio_is_small_and_not_lfs(self) -> None:
        audio = ROOT / "examples" / "quickstart" / "quickstart-demo.mp3"
        self.assertTrue(audio.is_file())
        self.assertLessEqual(audio.stat().st_size, 1_500_000)
        proc = subprocess.run(
            ["git", "check-attr", "filter", "--", str(audio.relative_to(ROOT))],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        self.assertNotIn("filter: lfs", proc.stdout)

    def test_shell_entrypoints_are_valid_and_isolated(self) -> None:
        quickstart = ROOT / "scripts" / "quickstart.sh"
        deploy = ROOT / "scripts" / "deploy.sh"
        for script in (quickstart, deploy):
            subprocess.run(["bash", "-n", str(script)], check=True)
        text = quickstart.read_text(encoding="utf-8")
        self.assertIn('WORK="$ROOT/.quickstart"', text)
        self.assertIn('--drafts "$WORK/drafts"', text)
        self.assertIn('--out "$WORK/output"', text)
        self.assertNotIn("--drafts drafts", text)
        self.assertNotIn("--out output", text)

    def test_deploy_guards_dirty_tree_and_supports_dry_run(self) -> None:
        text = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
        self.assertIn("git status --porcelain", text)
        self.assertIn("--dry-run", text)
        self.assertIn("风险", text)
        self.assertIn("前置条件", text)
        self.assertIn("--skip-audio", text)
        self.assertIn("prepare-preview", text)
        self.assertIn("git push origin main", text)


if __name__ == "__main__":
    unittest.main()
