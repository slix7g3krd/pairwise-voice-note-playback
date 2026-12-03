"""语音消息录制与播放领域模块。

修复点与函数对应关系：

1. 波形按真实采样        -> :func:`vnt_wave_real`
   波形条数与时长全部由 PCM 样本与真实采样率推导，不再按固定采样率
   凭空绘制，进度条与波形天然对齐。

2. 焦点按播放切换        -> :func:`vnt_focus_switch`
   全局唯一音频焦点：开始播放新语音时先停掉旧语音并释放其焦点，
   任意时刻至多一条语音持有焦点，杜绝两条同时出声。

3. 已读按完成阈值        -> :func:`vnt_read_threshold`
   只有播放进度达到完成阈值（默认 90%）或播放完成事件才标记已读，
   听到一半退出保持未读。

4. 缓冲按分段下载        -> :func:`vnt_segment_buffer`
   弱网下按 Range 分段下载，仅为已缓冲部分生成波形，未缓冲段以
   ``None`` 占位，卡住时不再展示完整时长的假波形。

5. 手势按取消阈值        -> :func:`vnt_gesture_cancel`
   长按录音后手指移出按钮超过取消阈值即取消，界面同步退出录音态。

6. 状态按录音结果        -> :func:`vnt_state_result`
   录音界面状态只由录音结果（完成 / 取消 / 失败 / 录制中）推导，
   录音已停止时绝不可能仍显示“录音中”。

其余函数为语音消息的生命周期辅助：加载、构建、渲染、校验、
指标、审计、降级、确定性检查与事件重放。

所有公开入口都接受单个整数（作为确定性种子），便于契约测试与
无外部环境下的演示；正常调用时传入领域对象（dict）即可。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

# ---------------------------------------------------------------------------
# 领域常量
# ---------------------------------------------------------------------------

DEFAULT_SAMPLE_RATE = 16000          # 真实采样率：16kHz / 16bit 单声道
DEFAULT_BAR_COUNT = 40               # 波形默认条数
READ_COMPLETION_THRESHOLD = 0.90     # 已读完成阈值：播放到 90% 才算已读
CANCEL_DISTANCE_THRESHOLD = 60.0     # 手势取消阈值：移出按钮 60px 取消
SEGMENT_BYTES = 4096                 # 分段下载的单段字节数
BYTES_PER_SAMPLE = 2                 # 16bit PCM：每样本 2 字节

# 录音结果码（录音组件回调 / 原生层返回）
RESULT_RECORDING = 0
RESULT_COMPLETED = 1
RESULT_CANCELLED = 2
RESULT_FAILED = 3


# ---------------------------------------------------------------------------
# 领域数据结构
# ---------------------------------------------------------------------------

@dataclass
class VoiceNote:
    """一条语音消息的领域模型。"""

    note_id: str
    duration_ms: int
    sample_rate: int = DEFAULT_SAMPLE_RATE
    samples: List[int] = field(default_factory=list)
    waveform: List[float] = field(default_factory=list)
    is_remote: bool = False
    url: Optional[str] = None
    total_bytes: Optional[int] = None
    buffered_bytes: int = 0
    is_read: bool = False
    play_progress: float = 0.0
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "duration_ms": self.duration_ms,
            "sample_rate": self.sample_rate,
            "samples": list(self.samples),
            "waveform": list(self.waveform),
            "is_remote": self.is_remote,
            "url": self.url,
            "total_bytes": self.total_bytes,
            "buffered_bytes": self.buffered_bytes,
            "is_read": self.is_read,
            "play_progress": self.play_progress,
            "error": self.error,
        }


@dataclass
class BufferState:
    """分段下载 / 缓冲状态。"""

    note_id: str
    total_bytes: int
    segment_bytes: int
    downloaded_segments: List[int]
    buffered_bytes: int
    playable_ms: int
    total_ms: int
    stalled: bool
    bars: List[Optional[float]]

    @property
    def complete(self) -> bool:
        return self.buffered_bytes >= self.total_bytes

    def to_dict(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "total_bytes": self.total_bytes,
            "segment_bytes": self.segment_bytes,
            "downloaded_segments": list(self.downloaded_segments),
            "buffered_bytes": self.buffered_bytes,
            "playable_ms": self.playable_ms,
            "total_ms": self.total_ms,
            "stalled": self.stalled,
            "complete": self.complete,
            "bars": list(self.bars),
        }


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _seeded_samples(seed: int, sample_rate: int = DEFAULT_SAMPLE_RATE,
                    duration_ms: Optional[int] = None) -> List[int]:
    """由种子合成确定性 PCM 样本（线性同余 + 衰减正弦），不依赖随机库。"""
    if duration_ms is None:
        # 种子决定 2~5 秒的确定性时长，避免演示数据时长恒定
        duration_ms = 2000 + (seed * 37 % 3000)
    frame_count = max(1, round(sample_rate * duration_ms / 1000))
    samples: List[int] = []
    state = max(1, seed)
    for i in range(frame_count):
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        jitter = (state % 201) - 100
        envelope = 1.0 - i / max(1, frame_count)
        tone = int(12000 * envelope * (0.6 + 0.4 * ((i // 200) % 2)))
        samples.append(max(-32768, min(32767, tone + jitter)))
    return samples


def _rms_abs(samples: Sequence[int]) -> float:
    if not samples:
        return 0.0
    total = sum(s * s for s in samples)
    return (total / len(samples)) ** 0.5


def _build_bars(samples: Sequence[int], bar_count: int) -> List[float]:
    """把真实样本按时间均分聚合成 ``bar_count`` 条归一化波形。"""
    bar_count = max(1, int(bar_count))
    if not samples:
        return [0.0] * bar_count
    peak = max((abs(s) for s in samples), default=1) or 1
    width = max(1, len(samples) // bar_count)
    bars: List[float] = []
    for index in range(bar_count):
        start = index * width
        end = len(samples) if index == bar_count - 1 else min(len(samples), start + width)
        chunk = samples[start:end]
        bars.append(round(_rms_abs(chunk) / peak, 4))
    return bars


def _coerce_note(value: Any) -> Dict[str, Any]:
    """把整数种子 / dict / VoiceNote 统一成 note dict。"""
    if isinstance(value, VoiceNote):
        return value.to_dict()
    if _is_int(value):
        result = vnt_wave_real(value)
        return {
            "note_id": "note-%d" % value,
            "duration_ms": result["duration_ms"],
            "sample_rate": result["sample_rate"],
            "samples": result["samples"],
            "waveform": result["bars"],
            "is_remote": False,
            "total_bytes": len(result["samples"]) * BYTES_PER_SAMPLE,
            "buffered_bytes": len(result["samples"]) * BYTES_PER_SAMPLE,
        }
    if isinstance(value, dict):
        return value
    raise TypeError("无法识别的语音消息类型: %r" % type(value).__name__)


# ---------------------------------------------------------------------------
# 1. 波形按真实采样
# ---------------------------------------------------------------------------

def vnt_wave_real(samples: Any, sample_rate: int = DEFAULT_SAMPLE_RATE,
                  bar_count: int = DEFAULT_BAR_COUNT) -> Dict[str, Any]:
    """按真实 PCM 样本与真实采样率生成波形与时长。

    ``samples`` 为整数时视作种子，合成确定性演示样本。

    返回的 ``duration_ms`` 由 ``len(samples) / sample_rate`` 推导，
    波形条数与样本按时间均分对齐——播放进度与波形不可能再错位。
    """
    if _is_int(samples):
        sample_rate = int(sample_rate) if _is_int(sample_rate) and sample_rate > 0 else DEFAULT_SAMPLE_RATE
        pcm = _seeded_samples(samples, sample_rate)
    elif isinstance(samples, Sequence) and not isinstance(samples, (str, bytes)) \
            and all(_is_int(s) for s in samples):
        pcm = list(samples)
    elif isinstance(samples, dict):
        pcm = list(samples.get("samples") or ())
        sample_rate = int(samples.get("sample_rate") or sample_rate)
        bar_count = int(samples.get("bar_count") or bar_count)
    else:
        raise ValueError("vnt_wave_real 需要 PCM 样本列表或整数种子")

    if sample_rate <= 0:
        raise ValueError("采样率必须为正数")

    bars = _build_bars(pcm, bar_count)
    duration_ms = round(len(pcm) * 1000 / sample_rate)
    return {
        "sample_rate": sample_rate,
        "sample_count": len(pcm),
        "samples": pcm,
        "duration_ms": duration_ms,
        "bars": bars,
        "bar_count": len(bars),
        # 每条波形对应的真实毫秒区间，供进度指示器精确对齐
        "bar_window_ms": round(duration_ms / len(bars), 3),
        "peak": max((abs(s) for s in pcm), default=0),
        "rms": round(_rms_abs(pcm), 3),
    }


# ---------------------------------------------------------------------------
# 2. 焦点按播放切换
# ---------------------------------------------------------------------------

class AudioFocusManager:
    """单焦点音频管理器：同一时刻只允许一条语音播放。"""

    def __init__(self) -> None:
        self.owner: Optional[str] = None
        self.playing: Dict[str, bool] = {}
        self.log: List[Dict[str, Any]] = []

    def play(self, note_id: str) -> Dict[str, Any]:
        events: List[Dict[str, Any]] = []
        # 切换焦点：先停掉并释放上一条，防止两条同时出声
        if self.owner is not None and self.owner != note_id:
            previous = self.owner
            self.playing[previous] = False
            events.append({"event": "stop", "note_id": previous, "reason": "focus_switch"})
            events.append({"event": "abandon_focus", "note_id": previous})
        if self.owner != note_id:
            events.append({"event": "request_focus", "note_id": note_id})
        self.owner = note_id
        self.playing[note_id] = True
        events.append({"event": "play", "note_id": note_id})
        self.log.extend(events)
        return {
            "owner": self.owner,
            "playing": dict(self.playing),
            "events": events,
            "concurrent_players": sum(1 for flag in self.playing.values() if flag),
        }

    def stop(self, note_id: Optional[str] = None) -> Dict[str, Any]:
        target = note_id or self.owner
        events: List[Dict[str, Any]] = []
        if target is not None and self.playing.get(target):
            self.playing[target] = False
            events.append({"event": "stop", "note_id": target, "reason": "explicit"})
        if self.owner == target:
            events.append({"event": "abandon_focus", "note_id": target})
            self.owner = None
        self.log.extend(events)
        return {
            "owner": self.owner,
            "playing": dict(self.playing),
            "events": events,
            "concurrent_players": sum(1 for flag in self.playing.values() if flag),
        }


def vnt_focus_switch(actions: Any) -> Dict[str, Any]:
    """按播放动作序列切换音频焦点。

    ``actions`` 可为：

    * 整数种子：生成一条确定性演示序列（播放 A、切到 B、停 B）；
    * ``str``：单条语音 id，直接播放；
    * 动作序列：元素为 ``"play:<id>"`` / ``"stop:<id>"`` / ``"stop"``，
      或 ``{"action": "play"|"stop", "note_id": ...}``。
    """
    manager = AudioFocusManager()
    if _is_int(actions):
        script = [
            {"action": "play", "note_id": "note-%d-a" % actions},
            {"action": "play", "note_id": "note-%d-b" % actions},
            {"action": "stop", "note_id": "note-%d-b" % actions},
        ]
    elif isinstance(actions, str):
        script = [{"action": "play", "note_id": actions}]
    else:
        script = []
        for item in actions or ():
            if isinstance(item, dict):
                script.append({"action": item.get("action", "play"),
                               "note_id": item.get("note_id")})
            elif isinstance(item, str) and ":" in item:
                name, note_id = item.split(":", 1)
                script.append({"action": name.strip(), "note_id": note_id.strip()})
            else:
                script.append({"action": str(item), "note_id": None})

    transitions: List[Dict[str, Any]] = []
    for step in script:
        if step["action"] == "play":
            outcome = manager.play(step["note_id"])
        else:
            outcome = manager.stop(step.get("note_id"))
        transitions.append({"step": step, **outcome})

    return {
        "owner": manager.owner,
        "playing": manager.playing,
        "events": manager.log,
        "transitions": transitions,
        # 不变量：任何瞬间并发播放数都不超过 1
        "max_concurrent_players": max(
            (frame["concurrent_players"] for frame in transitions), default=0
        ),
        "focus_invariant_held": all(
            frame["concurrent_players"] <= 1 for frame in transitions
        ),
    }


# ---------------------------------------------------------------------------
# 3. 已读按完成阈值
# ---------------------------------------------------------------------------

def vnt_read_threshold(progress: Any,
                       threshold: float = READ_COMPLETION_THRESHOLD,
                       finished: Optional[bool] = None) -> Dict[str, Any]:
    """按完成阈值判定语音是否已读。

    ``progress`` 可为 0~1 的播放进度、整数（按百分比 / 种子解释，
    整数 1 表示 1% 进度，不会误判已读）或播放会话 dict。
    只有 ``progress >= threshold`` 或收到播放完成事件才标记已读。
    """
    if isinstance(progress, dict):
        session = progress
        raw = session.get("play_progress", 0.0)
        threshold = float(session.get("threshold", threshold))
        finished = session.get("finished", finished)
    else:
        raw = progress

    if _is_int(raw):
        ratio = raw / 100.0
    else:
        ratio = float(raw)
    ratio = max(0.0, min(1.0, ratio))

    is_finished = bool(finished) if finished is not None else ratio >= 1.0
    is_read = is_finished or ratio >= threshold

    return {
        "progress": round(ratio, 4),
        "threshold": threshold,
        "finished": is_finished,
        "is_read": is_read,
        "reason": "finished" if is_finished else (
            "threshold_reached" if ratio >= threshold else "below_threshold"
        ),
    }


# ---------------------------------------------------------------------------
# 4. 缓冲按分段下载
# ---------------------------------------------------------------------------

def vnt_segment_buffer(note: Any,
                       downloaded_segments: Optional[Sequence[int]] = None,
                       segment_bytes: int = SEGMENT_BYTES,
                       stalled: bool = False,
                       bar_count: int = DEFAULT_BAR_COUNT) -> Dict[str, Any]:
    """分段下载并只为已缓冲部分生成波形。

    弱网下语音按 ``segment_bytes`` 的 Range 段下载；卡住（``stalled``）
    时保留已下载段、停止推进。波形条数固定为 ``bar_count``，未缓冲
    部分以 ``None`` 占位，界面不会再按完整时长显示假波形。
    """
    data = _coerce_note(note)
    note_id = data.get("note_id", "note-unknown")
    sample_rate = int(data.get("sample_rate") or DEFAULT_SAMPLE_RATE)
    total_samples = len(data.get("samples") or ())

    if total_samples == 0:
        total_bytes = int(data.get("total_bytes") or 0)
        total_samples = max(1, total_bytes // BYTES_PER_SAMPLE)
    else:
        total_bytes = int(data.get("total_bytes")
                          or total_samples * BYTES_PER_SAMPLE)

    total_segments = max(1, (total_bytes + segment_bytes - 1) // segment_bytes)

    if downloaded_segments is None:
        if _is_int(note):
            # 种子演示：下载约一半段后弱网卡住
            have = max(1, total_segments // 2)
            downloaded = list(range(have))
            stalled = True
        elif data.get("buffered_bytes"):
            have_segments = max(
                1,
                (int(data["buffered_bytes"]) + segment_bytes - 1) // segment_bytes,
            )
            downloaded = list(range(min(have_segments, total_segments)))
        else:
            downloaded = list(range(total_segments))
    else:
        downloaded = sorted({
            int(seg) for seg in downloaded_segments
            if 0 <= int(seg) < total_segments
        })

    buffered_bytes = min(total_bytes, len(downloaded) * segment_bytes)
    if stalled:
        # 卡住时最后一段视为不完整，只拿到段内已落盘的部分
        buffered_bytes = min(buffered_bytes,
                             max(0, buffered_bytes - segment_bytes // 2))
    buffered_samples = min(total_samples, buffered_bytes // BYTES_PER_SAMPLE)

    total_ms = round(total_samples * 1000 / sample_rate)
    playable_ms = round(buffered_samples * 1000 / sample_rate)

    samples = data.get("samples") or _seeded_samples(
        note if _is_int(note) else 1, sample_rate, total_ms
    )
    full_bars = _build_bars(samples, bar_count)
    bars: List[Optional[float]] = []
    for index, value in enumerate(full_bars):
        buffered = (index + 1) / bar_count <= (buffered_samples / total_samples)
        bars.append(value if buffered else None)

    state = BufferState(
        note_id=note_id,
        total_bytes=total_bytes,
        segment_bytes=segment_bytes,
        downloaded_segments=downloaded,
        buffered_bytes=buffered_bytes,
        playable_ms=playable_ms,
        total_ms=total_ms,
        stalled=stalled,
        bars=bars,
    )
    result = state.to_dict()
    result["buffered_ratio"] = round(buffered_bytes / total_bytes, 4) if total_bytes else 0.0
    result["buffered_bar_count"] = sum(1 for bar in bars if bar is not None)
    result["pending_segments"] = [
        seg for seg in range(total_segments) if seg not in set(downloaded)
    ]
    return result


# ---------------------------------------------------------------------------
# 5. 手势按取消阈值
# ---------------------------------------------------------------------------

def vnt_gesture_cancel(gesture: Any,
                       cancel_distance: float = CANCEL_DISTANCE_THRESHOLD) -> Dict[str, Any]:
    """根据手指位移是否越过取消阈值决定录音手势结果。

    ``gesture`` 为整数种子时合成“上滑移出按钮”的演示手势；也可传
    dict（``move_y`` 向上为负、``distance`` 直接给位移、``phase`` 为
    ``press`` / ``move`` / ``release``）或位移数值。

    关键修复：一旦判定取消，``recording_ui`` 立即为 ``False``，
    不会再出现录音已停止而界面仍显示录音中的情况。
    """
    if _is_int(gesture):
        gesture = {"phase": "release", "move_y": -float(cancel_distance + gesture * 10)}
    elif isinstance(gesture, (int, float)) and not isinstance(gesture, bool):
        gesture = {"phase": "release", "distance": float(gesture)}
    elif not isinstance(gesture, dict):
        raise ValueError("vnt_gesture_cancel 需要手势 dict、位移数值或整数种子")

    phase = gesture.get("phase", "move")
    if "distance" in gesture:
        distance = abs(float(gesture["distance"]))
    else:
        move_x = float(gesture.get("move_x", 0.0))
        move_y = float(gesture.get("move_y", 0.0))
        distance = (move_x * move_x + move_y * move_y) ** 0.5

    cancelled = distance >= cancel_distance
    if phase == "press":
        action = "start_recording"
    elif cancelled:
        action = "cancel_recording"
    elif phase == "release":
        action = "finish_recording"
    else:
        action = "continue_recording"

    recording_ui = action == "start_recording" or action == "continue_recording"
    return {
        "phase": phase,
        "distance": round(distance, 3),
        "cancel_distance": cancel_distance,
        "cancelled": cancelled,
        "action": action,
        # 界面状态严格跟随手势结果
        "recording_ui": recording_ui,
        "hint": "松开手指，取消发送" if cancelled else "松开发送，上滑取消",
    }


# ---------------------------------------------------------------------------
# 6. 状态按录音结果
# ---------------------------------------------------------------------------

_RESULT_STATE = {
    RESULT_RECORDING: "recording",
    RESULT_COMPLETED: "idle",
    RESULT_CANCELLED: "idle",
    RESULT_FAILED: "error",
}


def vnt_state_result(result: Any) -> Dict[str, Any]:
    """由录音结果推导界面状态。

    ``result`` 接受结果码整数（0 录制中 / 1 完成 / 2 取消 / 3 失败）、
    结果名字符串，或包含 ``result`` 的回调 dict。

    界面状态只来源于录音结果：结果不是“录制中”时，``recording_ui``
    必然为 ``False``，从根上消除“录音停了但还显示录音中”的卡死态。
    """
    if isinstance(result, dict):
        raw = result.get("result", result.get("state", RESULT_RECORDING))
        error = result.get("error")
    else:
        raw = result
        error = None

    if isinstance(raw, str):
        name = raw.strip().lower()
        mapping = {
            "recording": RESULT_RECORDING,
            "completed": RESULT_COMPLETED,
            "complete": RESULT_COMPLETED,
            "cancelled": RESULT_CANCELLED,
            "canceled": RESULT_CANCELLED,
            "failed": RESULT_FAILED,
            "error": RESULT_FAILED,
        }
        code = mapping.get(name)
        if code is None:
            raise ValueError("未知录音结果: %r" % raw)
    elif _is_int(raw):
        code = int(raw)
        if code not in _RESULT_STATE:
            raise ValueError("未知录音结果码: %r" % raw)
    else:
        raise ValueError("vnt_state_result 需要结果码或结果名")

    state = _RESULT_STATE[code]
    return {
        "result_code": code,
        "result": ("recording", "completed", "cancelled", "failed")[code],
        "ui_state": state,
        "recording_ui": code == RESULT_RECORDING,
        "can_send": code == RESULT_COMPLETED,
        "error": error if code == RESULT_FAILED else None,
    }


# ---------------------------------------------------------------------------
# 生命周期：加载 / 构建 / 渲染 / 校验
# ---------------------------------------------------------------------------

def build_voicenote(seed_or_fields: Any, **overrides: Any) -> Dict[str, Any]:
    """构建一条语音消息；整数种子生成确定性演示数据。"""
    if _is_int(seed_or_fields):
        wave = vnt_wave_real(seed_or_fields)
        note = VoiceNote(
            note_id="note-%d" % seed_or_fields,
            duration_ms=wave["duration_ms"],
            sample_rate=wave["sample_rate"],
            samples=wave["samples"],
            waveform=wave["bars"],
        )
        data = note.to_dict()
    elif isinstance(seed_or_fields, dict):
        data = _coerce_note(seed_or_fields)
    else:
        raise ValueError("build_voicenote 需要整数种子或字段 dict")

    data.update(overrides)
    errors = validate_voicenote(data)["errors"]
    if errors:
        raise ValueError("语音消息字段不合法: %s" % "; ".join(errors))
    return data


def load_voicenote(payload: Any) -> Dict[str, Any]:
    """从 dict / JSON 字符串 / 种子加载语音消息。"""
    if _is_int(payload):
        return build_voicenote(payload)
    if isinstance(payload, VoiceNote):
        data = payload.to_dict()
    elif isinstance(payload, str):
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ValueError("语音消息 JSON 解析失败: %s" % exc) from exc
    elif isinstance(payload, dict):
        data = dict(payload)
    else:
        raise ValueError("load_voicenote 不支持的载荷类型: %r" % type(payload).__name__)

    if not isinstance(data, dict) or "note_id" not in data:
        raise ValueError("语音消息缺少 note_id")
    return data


def render_voicenote(note: Any) -> Dict[str, Any]:
    """渲染语音消息视图模型：波形、时长、已读点、缓冲占位全部对齐。"""
    data = _coerce_note(note)
    sample_rate = int(data.get("sample_rate") or DEFAULT_SAMPLE_RATE)
    samples = data.get("samples") or ()
    if samples:
        wave = vnt_wave_real(samples, sample_rate)
        duration_ms = wave["duration_ms"]
        bars: List[Optional[float]] = list(wave["bars"])
    else:
        duration_ms = int(data.get("duration_ms") or 0)
        bars = list(data.get("waveform") or [])

    total_bytes = int(data.get("total_bytes") or len(samples) * BYTES_PER_SAMPLE)
    buffered_bytes = int(data.get("buffered_bytes") or total_bytes)
    if total_bytes and buffered_bytes < total_bytes:
        buffered_ratio = buffered_bytes / total_bytes
        bars = [
            value if index < round(len(bars) * buffered_ratio) else None
            for index, value in enumerate(bars)
        ]

    progress = float(data.get("play_progress") or 0.0)
    read = vnt_read_threshold(progress)
    return {
        "note_id": data["note_id"],
        "duration_ms": duration_ms,
        "buffered_ms": round(duration_ms * (buffered_bytes / total_bytes))
        if total_bytes else duration_ms,
        "bars": bars,
        "play_progress": round(min(1.0, progress), 4),
        "is_read": read["is_read"],
        "read_mark_ms": round(duration_ms * READ_COMPLETION_THRESHOLD),
        "is_remote": bool(data.get("is_remote")),
        "error": data.get("error"),
    }


def validate_voicenote(note: Any) -> Dict[str, Any]:
    """校验语音消息字段，返回结构化错误列表（空列表即合法）。"""
    data = _coerce_note(note)
    errors: List[str] = []

    if not data.get("note_id"):
        errors.append("note_id 不能为空")
    if int(data.get("sample_rate") or 0) <= 0:
        errors.append("sample_rate 必须为正数")
    if int(data.get("duration_ms") or 0) < 0:
        errors.append("duration_ms 不能为负数")

    samples = data.get("samples") or ()
    if samples:
        if any(not _is_int(s) or not -32768 <= s <= 32767 for s in samples):
            errors.append("samples 必须是 16bit PCM 整数 (-32768~32767)")
        expected_ms = round(len(samples) * 1000 / int(data.get("sample_rate") or 1))
        if data.get("duration_ms") and abs(int(data["duration_ms"]) - expected_ms) > 5:
            errors.append("duration_ms 与 samples/sample_rate 推导值不一致")

    total_bytes = int(data.get("total_bytes") or 0)
    buffered_bytes = int(data.get("buffered_bytes") or 0)
    if buffered_bytes < 0 or (total_bytes and buffered_bytes > total_bytes):
        errors.append("buffered_bytes 超出 [0, total_bytes] 范围")
    progress = float(data.get("play_progress") or 0.0)
    if not 0.0 <= progress <= 1.0:
        errors.append("play_progress 必须落在 [0, 1]")

    return {"valid": not errors, "errors": errors, "note_id": data.get("note_id")}


# ---------------------------------------------------------------------------
# 指标 / 审计 / 降级
# ---------------------------------------------------------------------------

def metrics_voicenote(notes: Any) -> Dict[str, Any]:
    """统计语音消息集合的播放与缓冲指标。"""
    if _is_int(notes):
        notes = [build_voicenote(notes), build_voicenote(notes + 1)]
    items = [_coerce_note(item) for item in notes]
    if not items:
        return {"total": 0, "read_count": 0, "unread_count": 0, "read_rate": 0.0,
                "remote_count": 0, "avg_duration_ms": 0, "total_duration_ms": 0,
                "avg_buffered_ratio": 0.0, "stalled_count": 0}

    read_count = sum(
        1 for item in items
        if vnt_read_threshold(item.get("play_progress", 0.0))["is_read"]
    )
    remote = [item for item in items if item.get("is_remote")]
    durations = [int(item.get("duration_ms") or 0) for item in items]

    buffered_ratios: List[float] = []
    stalled = 0
    for item in items:
        total = int(item.get("total_bytes") or 0)
        buffered = int(item.get("buffered_bytes") or 0)
        if total:
            buffered_ratios.append(buffered / total)
        if item.get("stalled") or (total and 0 < buffered < total):
            stalled += 1

    return {
        "total": len(items),
        "read_count": read_count,
        "unread_count": len(items) - read_count,
        "read_rate": round(read_count / len(items), 4),
        "remote_count": len(remote),
        "avg_duration_ms": round(sum(durations) / len(durations), 2),
        "total_duration_ms": sum(durations),
        "avg_buffered_ratio": round(
            sum(buffered_ratios) / len(buffered_ratios), 4
        ) if buffered_ratios else 1.0,
        "stalled_count": stalled,
    }


def audit_voicenote(context: Any) -> Dict[str, Any]:
    """对播放上下文做不变量审计，返回违规项列表。"""
    if _is_int(context):
        context = vnt_focus_switch(context)
    if not isinstance(context, dict):
        raise ValueError("audit_voicenote 需要上下文 dict 或整数种子")

    findings: List[Dict[str, str]] = []

    playing = context.get("playing") or {}
    concurrent = [note_id for note_id, flag in playing.items() if flag]
    if len(concurrent) > 1:
        findings.append({
            "code": "focus_violation",
            "severity": "high",
            "message": "存在 %d 条语音同时播放: %s" % (len(concurrent), concurrent),
        })
    if context.get("focus_invariant_held") is False:
        findings.append({
            "code": "focus_invariant_broken",
            "severity": "high",
            "message": "历史帧中出现过并发播放",
        })

    for note in context.get("notes") or ():
        data = _coerce_note(note)
        total = int(data.get("total_bytes") or 0)
        buffered = int(data.get("buffered_bytes") or 0)
        if total and buffered > total:
            findings.append({
                "code": "buffer_overrun", "severity": "medium",
                "message": "%s 缓冲字节超过总大小" % data.get("note_id"),
            })
        if data.get("is_read") and float(data.get("play_progress") or 0.0) < READ_COMPLETION_THRESHOLD:
            findings.append({
                "code": "premature_read", "severity": "medium",
                "message": "%s 未达完成阈值却被标记已读" % data.get("note_id"),
            })

    for frame in context.get("buffer_states") or ():
        if not isinstance(frame, dict):
            continue
        if frame.get("stalled") and None not in (frame.get("bars") or ()):
            findings.append({
                "code": "fake_full_waveform", "severity": "medium",
                "message": "%s 缓冲卡住却展示完整波形" % frame.get("note_id"),
            })

    return {
        "passed": not findings,
        "finding_count": len(findings),
        "findings": findings,
        "rules": [
            "single_audio_focus",
            "read_requires_completion_threshold",
            "buffer_within_total_bytes",
            "partial_waveform_while_stalled",
        ],
    }


def fallback_voicenote(error: Any) -> Dict[str, Any]:
    """异常 / 弱网降级：返回可渲染的占位视图而不是崩溃。"""
    if _is_int(error):
        error = {"type": "network_timeout", "retryable": True, "seed": error}
    if isinstance(error, str):
        error = {"type": error, "message": error}
    if not isinstance(error, dict):
        error = {"type": "unknown_error"}

    retryable = bool(error.get("retryable", error.get("type") in {
        "network_timeout", "network_error", "segment_stall", "timeout",
    }))
    return {
        "degraded": True,
        "error_type": error.get("type", "unknown_error"),
        "message": error.get("message", "语音暂时不可用"),
        "retryable": retryable,
        "bars": [],
        "duration_ms": 0,
        "recording_ui": False,
        "action": "retry_download" if retryable else "show_error",
    }


# ---------------------------------------------------------------------------
# 确定性 / 重放
# ---------------------------------------------------------------------------

def determinism_voicenote(seed: Any) -> Dict[str, Any]:
    """同一种子重复构建与渲染，结果必须逐字节一致。"""
    if not _is_int(seed):
        seed = 1
    first = render_voicenote(build_voicenote(seed))
    second = render_voicenote(build_voicenote(seed))
    third_wave = vnt_wave_real(seed)
    stable = (
        json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
        and third_wave == vnt_wave_real(seed)
    )
    return {
        "seed": seed,
        "deterministic": stable,
        "render": first,
        "wave_signature": {
            "duration_ms": third_wave["duration_ms"],
            "rms": third_wave["rms"],
            "bar_count": third_wave["bar_count"],
        },
    }


def replay_voicenote(script: Any) -> Dict[str, Any]:
    """重放一条确定性事件脚本，逐步产出状态并在最后做审计。

    覆盖六类修复的端到端链路：真实波形 -> 焦点切换 -> 分段缓冲卡住
    -> 手势取消 -> 录音结果推状态 -> 阈值已读。
    """
    if _is_int(script):
        seed = script
        local_note = build_voicenote(seed)
        remote_note = dict(build_voicenote(seed + 100),
                           is_remote=True, url="https://example.invalid/v.amr")
        script = [
            {"event": "build", "note": local_note},
            {"event": "play", "note_id": local_note["note_id"]},
            {"event": "play", "note_id": remote_note["note_id"]},
            {"event": "buffer", "note": remote_note},
            {"event": "gesture", "distance": CANCEL_DISTANCE_THRESHOLD + 10},
            {"event": "record_result", "result": RESULT_CANCELLED},
            {"event": "progress", "note_id": local_note["note_id"], "progress": 0.5},
            {"event": "progress", "note_id": local_note["note_id"], "progress": 1.0},
        ]
    if not isinstance(script, (list, tuple)):
        raise ValueError("replay_voicenote 需要事件脚本序列或整数种子")

    focus = AudioFocusManager()
    notes: Dict[str, Dict[str, Any]] = {}
    buffer_states: List[Dict[str, Any]] = []
    trace: List[Dict[str, Any]] = []

    def handle_build(event: Dict[str, Any]) -> Dict[str, Any]:
        built = _coerce_note(event["note"])
        notes[built["note_id"]] = built
        return {"built": built["note_id"]}

    def handle_buffer(event: Dict[str, Any]) -> Dict[str, Any]:
        state = vnt_segment_buffer(event["note"])
        buffer_states.append(state)
        return state

    handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
        "build": handle_build,
        "play": lambda evt: focus.play(evt["note_id"]),
        "stop": lambda evt: focus.stop(evt.get("note_id")),
        "buffer": handle_buffer,
        "gesture": lambda evt: vnt_gesture_cancel(
            evt.get("gesture", {"distance": evt.get("distance", 0.0),
                                "phase": evt.get("phase", "release")})
        ),
        "record_result": lambda evt: vnt_state_result(evt["result"]),
        "progress": lambda evt: _apply_progress(notes, evt),
    }

    for index, event in enumerate(script):
        event_type = event.get("event") if isinstance(event, dict) else str(event)
        handler = handlers.get(event_type)
        if handler is None:
            outcome = {"skipped": True, "reason": "unknown_event:%s" % event_type}
        else:
            outcome = handler(event)
        trace.append({
            "index": index,
            "event": event,
            "outcome": outcome,
            "focus_owner": focus.owner,
        })

    audit = audit_voicenote({
        "playing": focus.playing,
        "focus_invariant_held": all(
            frame["outcome"].get("concurrent_players", 0) <= 1
            for frame in trace
            if isinstance(frame["outcome"], dict)
        ),
        "notes": list(notes.values()),
        "buffer_states": buffer_states,
    })
    return {
        "steps": trace,
        "final_focus_owner": focus.owner,
        "notes": notes,
        "buffer_states": buffer_states,
        "audit": audit,
        "success": audit["passed"],
    }


def _apply_progress(notes: Dict[str, Dict[str, Any]], event: Dict[str, Any]) -> Dict[str, Any]:
    note = notes.get(event["note_id"])
    if note is None:
        return {"error": "note_not_found", "note_id": event.get("note_id")}
    note["play_progress"] = float(event["progress"])
    verdict = vnt_read_threshold(note["play_progress"])
    note["is_read"] = verdict["is_read"]
    return {"note_id": note["note_id"], **verdict}
