#!/usr/bin/env bash
# 发布入口：先在临时目录用现有 mp3 重渲 feed/index，再决定是否 push main。
#
# 前置条件：
#   - 工作区干净，且 .venv 已按 requirements.lock 安装依赖
#   - git-lfs、ffmpeg、ffprobe 可用，并能读取 GitHub LFS 音频
#   - 实际部署只在 main 分支执行
#
# 风险：
#   - 默认模式会执行 `git push origin main`，从而触发 publish.yml 并部署 GitHub Pages
#   - push 前请确认 output/ 中音频与草稿已审阅；脚本不会替用户提交或合并任何改动
#   - 只预览不发布请使用 `./scripts/deploy.sh --dry-run`
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="push"
case "${1:-}" in
  --dry-run) MODE="dry-run" ;;
  --push) MODE="push" ;;
  --help|-h)
    printf '用法: %s [--dry-run|--push]\n' "$0"
    printf '  --dry-run  仅在临时目录验证 feed/index，不 push\n'
    printf '  --push     验证通过后 push main，触发 GitHub Pages 部署（默认）\n'
    exit 0
    ;;
  "") ;;
  *)
    printf '用法: %s [--dry-run|--push]\n' "$0" >&2
    exit 2
    ;;
esac

fail() {
  printf '错误: %s\n' "$1" >&2
  exit 1
}

cd "$ROOT"
DIRTY="$(git status --porcelain)"
[ -z "$DIRTY" ] || {
  printf '错误: 工作区不干净，已停止部署。\n%s\n' "$DIRTY" >&2
  exit 1
}

[ -x "$ROOT/.venv/bin/python" ] || fail "缺少 .venv；先运行 ./scripts/quickstart.sh"
command -v git-lfs >/dev/null 2>&1 || fail "缺少 git-lfs；安装后运行 git lfs install"
command -v ffmpeg >/dev/null 2>&1 || fail "缺少 ffmpeg"
command -v ffprobe >/dev/null 2>&1 || fail "缺少 ffprobe"

PREVIEW="$(mktemp -d "${TMPDIR:-/tmp}/mypodcast-preview.XXXXXX")"
trap 'rm -rf "$PREVIEW"' EXIT

printf '==> 在临时目录还原 LFS 音频（不修改 output/）\n'
"$ROOT/.venv/bin/python" "$ROOT/scripts/quickstart_support.py" prepare-preview \
  --root "$ROOT" \
  --output "$PREVIEW"

printf '==> 本地 --skip-audio 渲染 feed/index\n'
TTS_BACKEND=edge-tts "$ROOT/.venv/bin/python" -m src.build "$PREVIEW/drafts" \
  --out "$PREVIEW/output" \
  --config "$ROOT/config.yaml" \
  --skip-audio
"$ROOT/.venv/bin/python" "$ROOT/scripts/quickstart_support.py" validate-preview \
  --output "$PREVIEW/output"

if [ "$MODE" = "dry-run" ]; then
  printf '\n--dry-run 完成：未 push，未触发 GitHub Pages。\n'
  printf '实际部署会执行: git push origin main\n'
  exit 0
fi

BRANCH="$(git branch --show-current)"
[ "$BRANCH" = "main" ] || fail "实际部署只允许在 main；当前分支是 $BRANCH"
printf '==> push main；GitHub Actions 将按 publish.yml 部署 Pages\n'
git push origin main
printf '部署已交给 GitHub Actions；可在 Actions 页面查看进度。\n'
