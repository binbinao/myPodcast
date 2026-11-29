# myPodcast 高层流程图（写稿 → Review → 转 MP3）

> 一页式高层视角，只看三件事：怎么产出脚本、怎么人工 review、怎么合成 MP3。

## 三层数据流 + 三阶段动作

```mermaid
flowchart LR
    subgraph S1["① 写稿（src.prepare）"]
        direction LR
        R["📄 raw/&lt;date-slug&gt;.md<br/>MD 正文 + frontmatter"] -->|split +<br/>LLM generate| D["📝 drafts/&lt;series&gt;/ep-XX.md<br/>[host] / [guest] 口播稿<br/>ai_stage = generated"]
    end

    subgraph S2["② Review（人工）"]
        direction LR
        D -->|编辑文案 /<br/>调整分段| E["✍️ 人工编辑<br/>drafts/&lt;series&gt;/ep-XX.md"]
        E -->|--mark-reviewed<br/>或 --freeze| M["✅ ai_stage = reviewed / frozen"]
    end

    subgraph S3["③ 转 MP3（src.build）"]
        direction LR
        M -->|parse + validate| V["🔍 脚本质量门禁<br/>emoji / 零宽 / 角色标签"]
        V -->|TTS 合成<br/>qwen3-local（默认）/ edge-tts / minimax / SCNet / Fish| A["🎙 原始拼接 mp3<br/>段间 600ms 静音"]
        A -->|正文短时电平归一 + intro/outro<br/>+ 两遍 loudnorm · src.audio_post| T["🎙 episode.mp3<br/>-16 LUFS / -1.5 dBTP<br/>+ shownotes.md"]
        T -->|register| F["📡 feed.xml + index.html<br/>+ manifest.json"]
    end

    style S1 fill:#e8f4ff,stroke:#1e88e5
    style S2 fill:#fff4e6,stroke:#fb8c00
    style S3 fill:#e8f5e9,stroke:#43a047
```

## 三阶段一句话

| 阶段 | 入口命令 | 输入 | 输出 | 关键产物 |
|---|---|---|---|---|
| **① 写稿** | `python -m src.prepare` | `raw/*.md` | `drafts/<series>/ep-XX.md` | 口播脚本（自动 LLM 改写或半自动骨架） |
| **② Review** | `python -m src.prepare --mark-reviewed <series>` | 人工编辑后的 draft | `ai_stage: reviewed/frozen` 的 draft | 锁稿脚本（build 静默消费） |
| **③ 转 MP3** | `python -m src.build drafts/<series>` | reviewed draft | `output/series/<slug>/ep-NN/episode.mp3` + 站点 | 可发布的音频 + RSS |

## 关键契约

- **评审门**：`drafts/` 是 source of truth；`build` 只读 draft，不再二次 LLM 改写（避免吃掉人工修改）。
- **断点续传**：`manifest.json` 记录 `source_hash`，未变即跳过整集；支持 `--only` / `--from` / `--retry-failed` / `--force`。
- **stage 告警**：`reviewed` / `frozen` 静默；`generated` / `skeleton` 提示先 review 再 build。
- **产出全部入库**：mp3 + shownotes + manifest 入 git 跟踪，CI 走 `--skip-audio` 不重合成。
- **音频后处理**（`src/audio_post.py`，在 TTS 返回之后、写 shownotes/manifest 之前）：
  - 顺序：正文短时电平归一（`src/level_normalize.py`）→ intro → 正文 → outro（`acrossfade`，`audio.crossfade_sec`，0 = 硬切）→ 整集两遍 loudnorm。
  - **短时电平归一**（issue #12，治 TTS 逐句音量阶梯）：约 1 s 窗内的能量均值（活跃帧）作为局部电平，与整集参考相减得到增益；纯增益（`amultiply`）不压动态，`audio.level_normalize.max_gain_db` 默认 ±8 dB，增益按 `smooth_sec` 平滑；静音段不外推（不抬呼吸/底噪）。配置 `audio.level_normalize.{enabled,window_sec,hop_sec,max_gain_db,smooth_sec}`，非法值抛 `PipelineError`。
  - 验收口径：`>=5 s` 语音泡逐泡 `ebur128` I 极差 ≤ 2.0 LU；`python -m src.audio_probe <episode.mp3...> [--json]` 直接打表（单泡 vacuous pass；有集不达标退出码 1，可直接当门禁）。
  - 目标 **-16 LUFS / -1.5 dBTP**，口径 `dual_mono=true`（单声道在立体声设备上被复制成两路；普通单声道读数约 -19）。
  - 输出固定 mono / 44.1 kHz，默认 128 kbps；编码后复测，偏差 > 0.3 LU 时从同一份 PCM 带增益再编码（无有损代际）；仍未落进 -16±0.5 LU / TP≤-1.5 dBTP 就升码率（192k → 256k），只有最终选中的那档真正编码一次。
  - 峰值受限内容（TP 已顶到 -1.5 时 loudnorm 只能到 ~-16.4）：先做 ≤1 dB 的 alimiter 顶推，仍不达标再升码率（192k → 256k，只有极少数集触发，日志会写明用了哪档）。
  - 开关：`audio.loudnorm.enabled: false`、`audio.level_normalize.enabled: false` 且未配 intro/outro ⇒ 完全跳过后处理，字节与旧行为一致。
  - 存量回填：`python -m src.audio_post --backfill [--jobs 6] [--only series::ep-01]`，同步 manifest 的 duration/size 并写入 `audio_post` 后处理指纹；指纹含 `level_normalize` 配置，新开短时归一时存量集会自动重跑一遍（输入仍是已发布的 episode.mp3，不再叠 intro/outro）。已按同一套 intro/outro 回填过的集直接跳过（幂等），配置变了会拒绝重拼片头避免叠层。
  - 失败语义：缺 ffmpeg / 输入损坏 / 目标不可达（阶梯耗尽仍未达标）⇒ `PipelineError`（build 计入 `EXIT_PIPELINE_FAIL`），旧 mp3 保留、无临时文件残留；回填部分失败时先落盘成功集再报错。

## 文件位置

```
raw/                   # 源文章（MD + frontmatter）
  └── YYYY-MM-DD-slug.md
drafts/                # 评审门（人工可改）
  └── YYYY-MM-DD-slug/
      ├── ep-01.md     # [host] / [guest] 口播稿
      └── ep-02.md
output/                # 最终产物（mp3 + 站点，入库）
  └── series/<slug>/
      ├── ep-01/episode.mp3 + shownotes.md
      └── ep-02/episode.mp3 + shownotes.md
feed.xml
index.html
manifest.json
```
