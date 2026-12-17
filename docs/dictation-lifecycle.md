# 一次语音输入的生命周期

每次录音或重试都会在启动异步工作前向 `DictationSession.claim` 申请前台位置。只有成功取得位置的调用者能启动发送端。实时录音和重试各有独立的 `DictationTask`，重试继承原录音的模式，分配新的任务 ID。

## 阶段与所有权

| 时点 | 负责模块 | 约束 |
| --- | --- | --- |
| 快捷键启动 | `keyboard/shortcut_handler.py` | 采集开始、音频边界和延迟清理使用同一个任务 ID。启动失败时归还位置。 |
| 重试受理 | `audio/retry_request.py` | 检查最近录音并取得位置后才能确认受理。调度被拒或协程首次执行前被取消时归还位置。 |
| 录音与识别 | `audio/send_audio.py` | 流式失败可在同一任务内回退到文件上传。重试直接从识别阶段开始。 |
| 识别事件 | `pipeline/transcription_state.py` | 允许多次修订。成功入队的终结事件只有一个。识别结束后仍可能需要润色、翻译和交付。 |
| 文本处理 | `pipeline/final_text.py`、`pipeline/text_stage.py` | 可跳过润色，翻译按原始模式决定。预览要等宿主回执，取消后不再启动下一阶段。 |
| 交付 | `pipeline/recv_result.py` | 丢弃过期或重复事件。只有确认提交或已执行兜底粘贴才计入成功。无法安全交付时保留结果供取回，取消时不发布文本。 |
| 上屏后编辑 | `tsf_ipc/bridge.py`、`polish/history.py` | 按宿主提交会话跟踪，可以跨越前台任务结束。旧会话的计时器不能影响新会话。 |

## 并发边界

- 录音线程和事件循环共用会话锁来申请和释放位置。锁内不做 I/O、不等待异步工作、不获取采集锁。跨线程取消使用任务自己的事件标记。
- Esc 只能阻止尚未发出的提交或粘贴。在宿主确认最终修订后、发出提交前还要检查取消标记。已交付的结果不会因归档期间取消而撤销。
- 发送端清理、结果消费、录音归档三者都结束后才允许下一次输入。取消等待归档的协程无法停止已开始的磁盘写入。提前放行可能导致旧任务覆盖新录音的重试索引。
- 会话只为上次结果保留文本和指标。延迟的录音清理另用最近的任务 ID 校验归属。

## 回归入口

`tests/test_dictation.py` 检查阶段转换、并发申请与终结事件。`tests/test_dictation_pipeline.py` 串起流式结果、润色、翻译、归档与交付。`tests/test_recv_result_abandon.py` 和 `tests/test_tsf_ipc_bridge.py` 检查取消、目标变化和宿主回执顺序。`tests/test_shortcut_recording_lifecycle.py` 和 `tests/test_audio_archive_lifecycle.py` 检查设备与归档清理。
