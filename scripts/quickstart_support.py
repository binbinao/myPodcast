"""quickstart/deploy 脚本的隔离配置与预览校验。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import yaml

NO_KEY_ENV = "MYPODCAST_QUICKSTART_NO_KEY"
LFS_POINTER = b"git-lfs.github.com/spec"


def build_config(source: Path, backend: str) -> dict[str, Any]:
    """复制主配置，只改 quickstart 必须隔离的字段。"""
    cfg = yaml.safe_load(source.read_text(encoding="utf-8"))
    cfg["llm"] = {
        "enable": True,
        "api_key": "",
        "api_key_env": [NO_KEY_ENV],
    }
    cfg.setdefault("tts", {})["backend"] = backend
    return cfg


def write_config(source: Path, output: Path, backend: str) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        yaml.safe_dump(build_config(source, backend), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def validate_preview(output: Path) -> tuple[int, int]:
    """校验隔离渲染产物，返回 (manifest 集数, feed item 数)。"""
    manifest_path = output / "manifest.json"
    feed_path = output / "feed.xml"
    index_path = output / "index.html"
    for path in (manifest_path, feed_path, index_path):
        if not path.is_file() or path.stat().st_size == 0:
            raise SystemExit(f"预览产物缺失或为空: {path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    episodes = manifest.get("episodes")
    if not isinstance(episodes, list) or not episodes:
        raise SystemExit("预览 manifest 没有 episodes")
    for episode in episodes:
        audio = output / str(episode.get("url", ""))
        if not audio.is_file() or audio.stat().st_size == 0:
            raise SystemExit(f"预览音频缺失或为空: {audio}")

    root = ET.parse(feed_path).getroot()
    items = root.findall("./channel/item")
    if len(items) != len(episodes):
        raise SystemExit(
            f"预览 feed item 数 {len(items)} 与 manifest 集数 {len(episodes)} 不一致"
        )
    index = index_path.read_text(encoding="utf-8")
    if 'id="player-audio"' not in index:
        raise SystemExit("预览 index.html 缺播放器")
    return len(episodes), len(items)


def prepare_preview(root: Path, output: Path) -> None:
    """复制发布输入到临时目录，并只在副本中还原 LFS 音频。"""
    for name in ("drafts", "output"):
        source = root / name
        target = output / name
        target.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target, dirs_exist_ok=True)

    restored = 0
    for pointer in sorted((output / "output" / "series").rglob("episode.mp3")):
        with pointer.open("rb") as handle:
            is_pointer = LFS_POINTER in handle.read(128)
        if not is_pointer:
            continue
        with pointer.open("rb") as handle:
            try:
                result = subprocess.run(
                    ["git", "lfs", "smudge"],
                    cwd=root,
                    stdin=handle,
                    capture_output=True,
                    check=True,
                )
            except subprocess.CalledProcessError as error:
                detail = error.stderr.decode(errors="replace").strip().splitlines()
                reason = detail[-1] if detail else "未知错误"
                raise SystemExit(
                    f"无法还原预览音频 {pointer.name}: {reason}\n"
                    "请确认 git-lfs 已安装、当前仓库有可用 remote，且网络能访问 GitHub LFS。"
                ) from error
        pointer.write_bytes(result.stdout)
        restored += 1
    print(f"预览输入准备完成: 还原 LFS 音频 {restored} 个")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    config_parser = subparsers.add_parser("config", help="写隔离配置")
    config_parser.add_argument("--source", type=Path, required=True)
    config_parser.add_argument("--output", type=Path, required=True)
    config_parser.add_argument(
        "--backend", default=os.environ.get("TTS_BACKEND", "edge-tts")
    )

    preview_parser = subparsers.add_parser("validate-preview", help="校验隔离渲染")
    preview_parser.add_argument("--output", type=Path, required=True)

    prepare_parser = subparsers.add_parser("prepare-preview", help="准备隔离渲染输入")
    prepare_parser.add_argument("--root", type=Path, required=True)
    prepare_parser.add_argument("--output", type=Path, required=True)

    args = parser.parse_args()
    if args.command == "config":
        write_config(args.source, args.output, args.backend)
        return
    if args.command == "prepare-preview":
        prepare_preview(args.root, args.output)
        return
    episodes, items = validate_preview(args.output)
    print(f"预览校验通过: manifest={episodes} 集, feed={items} 项")


if __name__ == "__main__":
    main()
