# pairwise-voice-note-playback

## 领域

应用开发

## 主题

语音消息录制与播放

## 说明

波形按真实采样、焦点按播放切换、已读按完成阈值。

## 目录

- `mobile/__init__.py`
- `mobile/voicenote.py`：语音消息领域模块，15 个入口函数与 2 个领域数据类
- `tests/test_voicenote.py`：15 个参数化契约用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

## 修复映射

| 故障 | 修复函数 | 规则 |
| --- | --- | --- |
| 波形按固定采样率绘制，进度对不上 | `vnt_wave_real` | 时长由 `len(samples)/sample_rate` 推导，波形按真实样本时间均分聚合 |
| 切语音不释放焦点，两条同时出声 | `vnt_focus_switch` / `AudioFocusManager` | 全局单焦点，播放新语音前先停止并释放旧语音，并发播放数恒 ≤ 1 |
| 听一半退出被标已读 | `vnt_read_threshold` | 进度达 90% 完成阈值（或播放完成事件）才标已读 |
| 弱网卡住却显示完整波形 | `vnt_segment_buffer` | Range 分段下载，未缓冲段波形以 `None` 占位，只暴露可播放时长 |
| 手指移出按钮界面仍显示录音中 | `vnt_gesture_cancel` | 位移越过 60px 取消阈值即取消，`recording_ui` 同步退出录音态 |
| 录音停止后界面状态卡死 | `vnt_state_result` | 界面状态只由录音结果（录制中/完成/取消/失败）推导 |

## 状态

15 个契约用例全部通过；另附端到端重放 `replay_voicenote` 与不变量审计 `audit_voicenote`。
