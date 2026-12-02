"""Qwen3-TTS 音色表与 prosody → instruct 翻译（纯数据，便于被 build/测试直接引用）。

为什么单独一层
------------
音色目录与情绪映射是一份**稳定数据**，与 HTTP 传输、缓存、ffmpeg 拼接无关；
原先和 300 行上限的传输实现挤在 qwen3_local.py 里。抽出来后改音色/加情绪
不必动合成路径。
"""
from __future__ import annotations

from typing import Any

# 9 个预置音色（Qwen3-TTS-12Hz-1.7B-CustomVoice 官方音色表）
SPEAKERS = {
    "Vivian": "明亮微飒·年轻女声",
    "Serena": "温暖柔和·年轻女声",
    "Uncle_Fu": "醇厚低沉·成熟男声",
    "Dylan": "北京口音·青年男声",
    "Eric": "成都口音·活泼男声",
    "Ryan": "节奏感强·男声（英文母语）",
    "Aiden": "阳光美式·男声（英文母语）",
    "Ono_Anna": "轻快日系·女声",
    "Sohee": "温暖韩系·女声",
}

# prosody emotion 标签 → 自然语言指令（instruct）
_EMO_INSTRUCTIONS = {
    "happy": "用轻快愉悦的语气",
    "excited": "用兴奋昂扬的语气",
    "sad": "用低沉伤感的语气",
    "angry": "用愤怒的语气",
    "fearful": "用紧张不安的语气",
    "surprised": "用惊讶的语气",
    "calm": "用平静沉稳的语气",
    "fluent": "用流畅自然的语气",
    "whisper": "用轻声细语的语气",
    "neutral": "用自然平稳的语气",
    "question": "用带疑问上扬的语气",
    "thoughtful": "用沉思的语气",
    "serious": "用严肃认真的语气",
}


def build_instruct(seg: dict[str, Any], base: str, use_emotion: bool) -> str | None:
    """段 emotion → instruct 自然语言指令。"""
    instructions = base or ""
    if use_emotion and seg.get("emotion"):
        emo = str(seg["emotion"])
        if emo in _EMO_INSTRUCTIONS and emo != "calm":
            prefix = _EMO_INSTRUCTIONS[emo]
            instructions = f"{prefix}，{instructions}" if instructions else f"{prefix}，自然流畅，适合播客朗读"
    return instructions or None
