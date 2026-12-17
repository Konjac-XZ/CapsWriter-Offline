# 一次语音输入的生命周期

每次录音或重试都会在启动异步工作前向 `DictationSession.claim` 申请前台位置。只有成功取得位置的调用者能启动发送端。实时录音和重试各有独立的 `DictationTask`，重试继承原录音的模式，分配新的任务 ID。

## 阶段与所有权

| 时点 | 负责模块 | 约束 |
| --- | --- | --- |
| 输入判断 | `keyboard/interaction.py`、`keyboard/shortcut_handler.py` | 按键重复、松开和跨模式停止由同一组规则判断。Esc 取消不释放仍按住的录音键。原生命令也在工作线程执行时判断开始或停止。 |
| 录音控制 | `keyboard/recording_controller.py`、`keyboard/recording_media.py` | 先占用任务位置，再启动设备。首帧抵达才显示聆听。只在原 COM 工作线程恢复本次改动过的播放器状态。 |
| 设备与采集 | `audio/stream.py`、`audio/recording.py`、`audio/events.py` | 设备可跨录音复用。每次采集有独立队列，开始事件携带后处理选项快照，音频块和结束或取消事件携带同一任务 ID。 |
| 重试受理 | `audio/retry_request.py` | 检查最近录音并取得位置后才能确认受理。调度被拒或协程首次执行前被取消时归还位置。 |
| 读取音频 | `audio/collection.py`、`audio/recording_copy.py` | 达到录音阈值后按序发送积攒的帧。松键跨过阈值时冲刷末帧。可选副本写入失败会清理残件并继续识别。 |
| 识别方式 | `audio/send_audio.py`、`transcribe/live.py`、`transcribe/file_submission.py` | 发送端调度实时识别和文件提交，共用任务 ID、模型选择和终结事件。 |
| 归档与上传 | `audio/recording_archive.py`、`audio/upload.py` | 先为本次录音保留重试索引，再编码并归档完整音频。文件上传可以裁剪和加速，缩短版单独保存。 |
| 识别事件 | `pipeline/transcription_state.py` | 允许多次修订。成功入队的终结事件只有一个。识别结束后仍可能需要润色、翻译和交付。 |
| 文本处理 | `pipeline/final_text.py`、`pipeline/text_stage.py` | 可跳过润色，翻译按原始模式决定。预览要等宿主回执，取消后不再启动下一阶段。 |
| 交付 | `pipeline/recv_result.py` | 丢弃过期或重复事件。只有确认提交或已执行兜底粘贴才计入成功。无法安全交付时保留结果供取回，取消时不发布文本。 |
| 上屏后编辑 | `tsf_ipc/bridge.py`、`polish/history.py` | 按宿主提交会话跟踪，可以跨越前台任务结束。旧会话的计时器不能影响新会话。 |

## 识别与回退

| 情况 | 后续动作 |
| --- | --- |
| 录音不足阈值，或用户取消 | 结束实时会话，不发起文件识别。已启动的归档写入仍须收尾。 |
| 实时识别成功 | 直接交付结果，与完整录音归档并行。跳过文件预处理和上传。 |
| 实时识别返回空结果、失败，或传输异常 | 模型支持文件输入时在原任务内进行文件识别。否则保留空结果或报告失败。已回退后丢弃实时服务迟到的修订。 |
| 首次文件识别检测到无语音 | 保留完整录音并返回空结果，跳过识别请求。 |
| 手动重试 | 使用新任务和当前后处理选项，保留原录音模式。无语音或解码失败时仍提交完整录音。 |

## 并发边界

- 录音线程和事件循环共用会话锁来申请和释放位置。锁内不做 I/O、不等待异步工作、不获取采集锁。跨线程取消使用任务自己的事件标记。
- Esc 只能阻止尚未发出的提交或粘贴。在宿主确认最终修订后、发出提交前还要检查取消标记。已交付的结果不会因归档期间取消而撤销。
- 发送端清理、结果消费、录音归档三者都结束后才允许下一次输入。取消等待归档的协程无法停止已开始的磁盘写入。提前放行可能导致旧任务覆盖新录音的重试索引。
- 完成事件接手预取与预热任务。成功消费、丢弃过期事件或异常退出时均释放这些任务。预取自行取消时，主识别仍可继续。
- `pipeline/shutdown.py` 先关闭录音和重试入口，再取消未完成的请求，恢复播放器，等发送端和归档结束，最后排空结果队列。消费者意外停止时直接回收未处理事件。WinUI 等待整个后端退出的上限为 3 秒，其中语音任务收尾最多等待 2 秒。独立启动后端时这一步最多等待 5 秒。超时后记录警告并继续关闭服务。
- 会话只为上次结果保留文本和指标。延迟的录音清理另用最近的任务 ID 校验归属。

## 回归入口

- `tests/support/dictation.py` 提供可暂停的识别、归档、润色和翻译步骤，使用真实的采集队列、发送端和结果消费者。跨步骤回归放在 `tests/test_dictation_pipeline.py`。
- `tests/test_recording_keys.py`、`tests/test_shortcut_interaction.py` 和 `tests/test_native_recording_responsiveness.py` 覆盖按键判断、工作线程顺序和取消。
- `tests/test_audio_stream.py`、`tests/test_audio_recording.py` 和 `tests/test_audio_send_audio.py` 覆盖设备热切换、首帧、录音边界和副本故障。
- `tests/test_audio_silence_submission.py`、`tests/test_audio_archive_lifecycle.py` 和 `tests/test_transcription_state.py` 覆盖文件回退、静音、归档和迟到事件。
- `tests/test_dictation.py`、`tests/test_recv_result_abandon.py` 和 `tests/test_async_submission.py` 覆盖任务归属、取消与清理。
