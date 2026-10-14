# Completed-recording silence preprocessing

Microphone recordings uploaded as files are checked locally with Silero VAD
v6.2.3 through CPU ONNX Runtime. A thinking pause never ends a recording.
Successful live ASR sessions and general media-file transcription are unchanged.

Non-speech gaps of at least 1.5 seconds are shortened to 0.5 seconds (250 ms on
each side of speech). Leading or trailing non-speech of at least 1.5 seconds
retains 250 ms next to speech. Shorter gaps and captured speech samples are
preserved. The detector uses 16 kHz analysis audio, 512-sample frames, speech/exit
thresholds 0.5/0.35, and 100 ms silence boundaries, with no minimum speech length.

The original complete recording remains in the existing archive and optional
saved audio. When VAD shortens a recording, both the complete and shortened
versions are saved. The shortened file has `.trimmed` before its extension
(for example `recording.trimmed.mp3`). Playback and Markdown audio links prefer
the shortened version; retry starts from the complete version. Both variants
share the archive retention budget. Optional saved files are renamed together
after successful transcription. Unchanged recordings have one complete file,
and their upload reuses the archived payload.
Existing recording duration and input-speed statistics refer to the full recording;
DEBUG diagnostics and result transport metadata also record submitted duration,
removed duration, and preprocessing time.

Successful shortening also emits the INFO event `transcription.silence_trimmed`,
showing original duration, upload duration, seconds removed, and percentage
removed. Unchanged recordings do not emit this trimming event.

## Configuration migration

Add this key to the existing `[client]` table in `config.toml`:

```toml
trim_long_pauses = true
```

Older configs with no key default to `true`. An explicit `false` is preserved.
The WinUI Settings toggle **缩短长停顿** updates this key atomically, preserving
comments and other settings, and takes effect on the next recording. Manual
retry uses the current setting. Turning the toggle off still retains no-speech
detection for accidental recordings.

An initial completed-file request with no detected speech is archived, logged
as `transcription.no_speech_skipped` at INFO, and completes as an empty result
without calling ASR. An explicit retry always submits, including when VAD finds
no speech. Disable trimming before retry to upload the full recording unchanged.
If decoding, detection, or shortened-copy encoding fails, a warning is logged
and the full original payload is uploaded instead. VAD detects speech, not the
identity of the speaker; background voices can be retained, and quiet speech
can be missed. The original archive and explicit retry are the recovery path.

## Setup

```bat
uv sync
.venv\Scripts\python.exe scripts\provision_silero_vad.py
```

`winui\deploy-local.cmd` also runs the provisioning helper before deployment.
It does not download during recording or submission. Cached inference works
offline. If provisioning fails, deployment continues with a warning and ASR
uses full audio until the model becomes available.

Model location: `models/silero-vad-v6.2.3.onnx` (ignored by Git).
Upstream revision: `5cd7945676eb32225748052e2e6a0580e4686a08`.
SHA-256: `1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3`.
The upstream MIT license is retained in `licenses/silero-vad.txt`.

The GUI protocol adds `trim_long_pauses` to `get_configuration` and supports
`set_trim_long_pauses` with `{ "enabled": true }` (strict JSON boolean), returning
`{ "enabled": true, "apply_mode": "next_recording" }` after persistence succeeds.
