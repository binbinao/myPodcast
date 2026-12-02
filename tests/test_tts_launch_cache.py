"""守护「一键启动」的三个承诺：默认禁 JIT 且可覆盖、缓存目录只解析一处、缓存可一命令清掉。

为什么钉在脚本与 CLI 上
----------------------
这两条都是「出错时静默」的：JIT 只在干净环境炸，缓存清理出错只在磁盘涨满时才想起。
shell 里只保留转发逻辑（真跑要拉起模型），目录解析与删除都在
`python -m src.backends.chunk_cache_cli` 里，测试直接打这个 CLI，不依赖 zsh。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

RUN_SH = ROOT / "scripts" / "qwen3-tts-local" / "run.sh"
START_SH = ROOT / "scripts" / "start-qwen-tts-local.sh"
CLEAN_CMD = "-m src.backends.chunk_cache_cli --clean"


def _run_cleaner(args: list[str], *, env_extra: dict[str, str] | None = None,
                 cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    env.pop("QWEN_TTS_CACHE_DIR", None)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "src.backends.chunk_cache_cli", *args],
        capture_output=True, text=True, env=env, cwd=cwd or ROOT, timeout=30,
    )


class LaunchScriptContractTest(unittest.TestCase):
    def test_run_sh_exports_jit_off_by_default_with_override(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertIn('export NUMBA_DISABLE_JIT="${NUMBA_DISABLE_JIT:-1}"', text)

    def test_run_sh_documents_why_and_how_to_override(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertIn("NUMBA_DISABLE_JIT", text)
        self.assertIn("${NUMBA_DISABLE_JIT:-1}", text)

    def test_cache_clean_delegates_to_single_python_implementation(self) -> None:
        # 目录解析只允许有一处（Python），shell 不得自己拼路径再 rm -rf
        for path in (RUN_SH, START_SH):
            text = path.read_text(encoding="utf-8")
            with self.subTest(script=path.name):
                self.assertIn(CLEAN_CMD, text)
                self.assertNotIn("rm -rf", text)

    def test_start_script_cleans_before_venv_and_model_checks(self) -> None:
        text = START_SH.read_text(encoding="utf-8")
        self.assertLess(text.index(CLEAN_CMD), text.index("Python 环境缺失"))

    def test_config_exposes_cache_switch_and_dir(self) -> None:
        import yaml
        cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        q = cfg["tts"]["qwen3_local"]
        self.assertIs(q["cache"], True)
        self.assertEqual(q["cache_dir"], "")


class CleanCacheCliTest(unittest.TestCase):
    def test_clean_removes_dir_and_reports_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            (cache / "sub").mkdir(parents=True)
            (cache / "sub" / "block.audio").write_bytes(b"x" * 2048)
            r = _run_cleaner(["--clean"], env_extra={"QWEN_TTS_CACHE_DIR": str(cache)})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse(cache.exists())
            self.assertIn(str(cache), r.stdout)
            self.assertIn("当前占用", r.stdout)
            self.assertIn("已清理", r.stdout)

    def test_path_mode_does_not_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            cache.mkdir()
            r = _run_cleaner(["--path"], env_extra={"QWEN_TTS_CACHE_DIR": str(cache)})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(str(cache), r.stdout)
            self.assertTrue(cache.exists())

    def test_config_cache_dir_wins_over_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "from-config"
            (cache / "x").mkdir(parents=True)
            (cache / "x" / "a.audio").write_bytes(b"y")
            (Path(td) / "config.yaml").write_text(
                "tts:\n  qwen3_local:\n    cache_dir: '%s'\n" % cache, encoding="utf-8"
            )
            r = _run_cleaner(
                ["--clean"], cwd=Path(td),
                env_extra={"QWEN_TTS_CACHE_DIR": str(Path(td) / "from-env")},
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse(cache.exists(), "config.cache_dir 应优先于环境变量")


if __name__ == "__main__":
    unittest.main()
