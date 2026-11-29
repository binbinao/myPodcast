# assets/audio

放 Intro / Outro 音频的地方（可选）。在 `config.yaml` 里填：

```yaml
audio:
  intro:
    path: assets/audio/intro.mp3
  outro:
    path: assets/audio/outro.mp3
  crossfade_sec: 0.5
```

约定：

- 相对路径按 **config.yaml 所在目录** 解析，所以写 `assets/audio/...` 即可。
- 小文件（几十 KB ~ 几百 KB）直接入 git，**不进 LFS**；LFS 只覆盖 `output/series/**/*.mp3`。
- 格式随意（ffmpeg 能解码即可），会被重采样成 mono、44.1 kHz 再与正文拼接。
- `crossfade_sec: 0` 为硬切；超过片头/正文实际时长时 ffmpeg 会报错并在 build 开始前拦截。
- 配置了文件但路径写错：build 会在开始前直接失败（不会跑完 TTS 才炸）。
