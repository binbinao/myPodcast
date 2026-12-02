"""块级 TTS 缓存的清理入口：`python -m src.backends.chunk_cache_cli --clean`。

为什么单独一个模块
----------------
`src/backends/__init__.py` 为了注册 backend 会 eager import 所有后端，其中包括
`qwen3_local` → `_chunk_cache`。如果把 CLI 写在 `_chunk_cache` 里并用 `-m`
启动，runpy 会二次执行同一模块并抛 RuntimeWarning。入口放这里即可避开，
也让「清理」只依赖标准库 + 可选的 yaml。
"""
from __future__ import annotations

import argparse
from pathlib import Path

from ._chunk_cache import cache_root, clean


def _config_cache_dir(config_path: Path) -> str | None:
    """从 config.yaml 读 cache_dir；yaml 不可用（裸 python3）时退回 None。"""
    try:
        import yaml
    except ImportError:
        return None
    try:
        cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return None
    node = (cfg.get("tts") or {}).get("qwen3_local") or {}
    text = str(node.get("cache_dir") or "").strip()
    return text or None


def _human(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def _dir_size(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m src.backends.chunk_cache_cli",
        description="块级 TTS 缓存清理（与合成共用同一套目录优先级）",
    )
    ap.add_argument("--clean", action="store_true", help="删除缓存目录（先打印占用）")
    ap.add_argument("--path", action="store_true", help="只打印缓存目录路径")
    args = ap.parse_args(argv)

    root = cache_root(_config_cache_dir(Path("config.yaml")))
    if args.path or not args.clean:
        print(f"· 缓存目录：{root}")
        return 0
    if not root.exists():
        print(f"· 缓存目录不存在，无需清理：{root}")
        return 0
    print(f"· 缓存目录：{root}")
    print(f"· 当前占用：{_human(_dir_size(root))}")
    freed = clean(root)
    print(f"✓ 已清理：{root}（释放 {_human(freed)}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
