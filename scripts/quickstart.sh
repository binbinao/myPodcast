#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$ROOT/.quickstart"
ARTICLE="$ROOT/examples/quickstart/article.md"
PYTHON="$ROOT/.venv/bin/python"

fail() {
  printf '错误: %s\n' "$1" >&2
  exit 1
}

install_hint() {
  printf '  macOS: brew install %s\n' "$1" >&2
  printf '  Debian/Ubuntu: sudo apt-get install %s\n' "$2" >&2
}

command -v python3.13 >/dev/null 2>&1 || {
  printf '错误: 缺少 python3.13\n' >&2
  install_hint python@3.13 python3.13
  exit 1
}
command -v ffmpeg >/dev/null 2>&1 || {
  printf '错误: 缺少 ffmpeg\n' >&2
  install_hint ffmpeg ffmpeg
  exit 1
}
command -v ffprobe >/dev/null 2>&1 || {
  printf '错误: 缺少 ffprobe\n' >&2
  install_hint ffmpeg ffmpeg
  exit 1
}

if [ ! -x "$PYTHON" ]; then
  printf '==> 创建 .venv\n'
  python3.13 -m venv "$ROOT/.venv"
fi
"$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 13) else 1)' || \
  fail ".venv 不是 Python 3.13；删除 .venv 后重试"

printf '==> 安装 requirements.lock\n'
"$PYTHON" -m pip install -r "$ROOT/requirements.lock"

mkdir -p "$WORK"
TTS_BACKEND=edge-tts "$PYTHON" "$ROOT/scripts/quickstart_support.py" config \
  --source "$ROOT/config.yaml" \
  --output "$WORK/config.yaml" \
  --backend edge-tts

printf '==> prepare：无 LLM key，生成 skeleton 草稿\n'
env -u MYPODCAST_QUICKSTART_NO_KEY TTS_BACKEND=edge-tts \
  "$PYTHON" -m src.prepare \
  --article "$ARTICLE" \
  --drafts "$WORK/drafts" \
  --config "$WORK/config.yaml" \
  --yes

printf '==> build：edge-tts 合成示例音频\n'
env -u MYPODCAST_QUICKSTART_NO_KEY TTS_BACKEND=edge-tts \
  "$PYTHON" -m src.build "$WORK/drafts" \
  --out "$WORK/output" \
  --config "$WORK/config.yaml"

AUDIO="$WORK/output/series/quickstart-demo/ep-01/episode.mp3"
[ -s "$AUDIO" ] || fail "未生成示例音频: $AUDIO"

printf '\nquickstart 完成\n'
printf '  本次音频: %s\n' "$AUDIO"
printf '  仓库示例: %s\n' "$ROOT/examples/quickstart/quickstart-demo.mp3"
printf '  试听后，把自己的文章放入 raw/，再按 README 的完整流程运行。\n'
