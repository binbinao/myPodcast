# Quickstart 示例

`article.md` 是一篇无需 LLM key 的单集短文。运行仓库根目录的
`./scripts/quickstart.sh` 后，脚本会在 `.quickstart/` 下独立生成草稿和音频，
不会写入 `raw/`、`drafts/` 或 `output/`。

## 已生成示例

- 音频：`quickstart-demo.mp3`
- 生成方式：`./scripts/quickstart.sh`
- 本次生成路径：`.quickstart/output/series/quickstart-demo/ep-01/episode.mp3`
- 语音后端：edge-tts（无需 key，需要联网）

示例音频由上面的文章经 `prepare` 生成 skeleton 草稿，再由 `build` 合成。
脚本不会覆盖仓库内这份示例；需要更新时，请复制本次生成路径中的 mp3 到本目录。
