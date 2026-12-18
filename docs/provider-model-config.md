# Transcription provider and model configuration

Transcription configuration has three separate identities:

- A **provider** owns credentials, endpoints, regions, and other shared connection
  settings.
- A **model** belongs to exactly one provider and declares its upstream model name
  and capabilities.
- The active selection is a `(provider_id, model_id)` pair stored in
  `config/transcription_state.yaml`.

Provider IDs are YAML filename stems. Model IDs are keys below `models`. The GUI
shows `model name · provider name`, so providers may expose models with identical
display names without making the selection ambiguous.

## Recognition mode

The home page remembers `识别模式` separately for each provider and model.
Changes apply to the next recording. A model with only one input mode shows
that mode with the selector disabled.

| Selection | During recording | After release |
| --- | --- | --- |
| 文件上传 | Capture audio | Use the model's file endpoint |
| 实时 | Show live results, including revisions | Use the live result with the existing failure fallback |
| 实时 + 松键重识别 | Show only extensions of the current preview | Send the entire recording to the same model's file endpoint and publish one final result |

Hybrid mode requires both `live_audio` and `file_upload`. A provider that
rewrites an earlier word may cause the preview to pause until a compatible
update arrives. The final file response can replace any part of the preview.
The upload uses the full recording without pause trimming or acceleration.
Both passes can incur charges. If the file request fails or returns no text,
CapsWriter keeps a successful live result. Cancelling suppresses delivery.

The optional `model_final_redecode` map in `config/transcription_state.yaml`
defaults to false for each model. Hybrid mode saves both preferences together.

```yaml
model_modes:
  example/dual: live_audio
model_final_redecode:
  example/dual: true
```

## Gemini 3.5 Transcribe

Select `Gemini 3.5 Transcribe · Google Gemini` after setting `GEMINI_API_KEY`
or `GOOGLE_API_KEY`. Add the following entry to `config/providers/gemini.yaml`
and set `hidden: false` to show the provider. The model uses Google's public
`https://generativelanguage.googleapis.com` endpoint, even when the older
Gemini Flash entry uses a private proxy. To route this model through a proxy,
change its `base_url` to an endpoint that supports both `/upload/v1beta/files`
and `/v1beta/interactions`:

```yaml
hidden: false
settings:
  api_key: ${GEMINI_API_KEY}
models:
  gemini-3.5-transcribe:
    name: Gemini 3.5 Transcribe
    upstream_model: gemini-3.5-transcribe
    settings:
      api_surface: interactions
      model: gemini-3.5-transcribe
      base_url: https://generativelanguage.googleapis.com
      interactions_timeout_seconds: 300
      transcription_mode: smart
      custom_vocabulary_limit: 100
    modes:
      file_upload: {}
```

`api_surface: interactions` selects both the Interactions API transport and its
ASR capability profile. Omitted `api_surface` uses the older `generateContent`
path. Unknown values are rejected when the model is resolved.

The adapter uploads a completed recording through the Gemini Files API,
submits its URI to the Interactions API, reads `output_text`, and deletes the
uploaded file after the request. `transcription_mode: smart` removes filler
words and formats the text; set it to `verbatim` to preserve spoken wording.
The user lexicon becomes `custom_vocabulary` (up to 1,000 terms; the default
limit is 100). `language_hints` accepts BCP-47 codes; `zh-cn` and `en` are
mapped to Google's `cmn-Hans-CN` and `en-US`. With no hints, Gemini detects
the language automatically. Word timestamps and speaker diarization require
verbatim mode and cannot be combined with custom vocabulary. Word annotations
are retained in `TranscriptionResult.transport["word_annotations"]` when
requested. ASR prompt presets and other free-form context are not sent to this
dedicated model; the existing Gemini Flash model still uses `generateContent`
for prompt-conditioned audio transcription.

The file model supports completed recordings only. Google's separate
`gemini-3.5-transcribe-live` model requires a Live API streaming adapter and
is not included in this model entry.

## Single provider and model

```yaml
schema_version: 2
name: Example OpenAI-compatible service
type: openai
description: Example only
hidden: false
settings:
  api_key: ${EXAMPLE_API_KEY}
  base_url: https://api.example.com
  language: zh
models:
  gpt-4o-mini-transcribe:
    name: GPT-4o Mini Transcribe
    upstream_model: gpt-4o-mini-transcribe
    modes:
      file_upload: {}
```

## OpenRouter with multiple models

```yaml
schema_version: 2
name: OpenRouter
type: openrouter
description: OpenRouter transcription models
settings:
  api_key: ${OPENROUTER_API_KEY}
  base_url: https://openrouter.ai
  dump_request_json: false
models:
  chirp-3:
    name: Chirp 3
    upstream_model: google/chirp-3
    incremental_output: true
    settings:
      prompt_provider_slug: google-vertex
    modes:
      file_upload: {}
  gpt-4o-transcribe:
    name: GPT-4o Transcribe
    upstream_model: openai/gpt-4o-transcribe
    incremental_output: true
    settings:
      prompt_provider_slug: openai
    modes:
      file_upload: {}
  gpt-transcribe:
    name: GPT Transcribe
    upstream_model: openai/gpt-transcribe
    incremental_output: true
    settings:
      prompt_provider_slug: openai
      languages: [zh-cn, en]
    modes:
      file_upload: {}
```

OpenRouter's top-level transcription `prompt` is ignored. The adapter therefore
places context below `provider.options[provider_slug]`: OpenAI transcription
models receive `prompt`, while Chirp 3 receives Google Speech V2's nested
`config.features.customPromptConfig`. GPT Transcribe additionally receives the
GUI user lexicon as `keywords` and its expected languages as `languages`.

All OpenRouter models above stream partial text from a completed file upload,
so they declare `incremental_output: true`. They do not declare `live_audio`:
incremental HTTP/SSE output is not a WebSocket Realtime transcription session.

## OpenAI current and legacy transcription models

For a new checkout, copy the tracked [official OpenAI template](examples/openai.yaml)
to `config/providers/openai.yaml` (create the directory if needed). Existing local
configurations should be compared and updated deliberately, without overwriting
personal settings. The template reads `OPENAI_API_KEY` and does not select a model
over an existing valid selection.

Keep the current OpenAI transcription family and the older GPT-4o model in
separate provider groups so the model selector makes the protocol generation
explicit:

```yaml
# config/providers/openai.yaml
schema_version: 2
name: OpenAI
type: openai
settings:
  api_key: ${OPENAI_API_KEY}
  base_url: https://api.openai.com
  openai_omit_response_format: true
  stream: true
models:
  gpt-transcribe:
    name: GPT Transcribe
    upstream_model: gpt-transcribe
    incremental_output: true
    settings:
      languages: [zh-cn, en]
    modes:
      file_upload: {}
  gpt-live-transcribe:
    name: GPT Live Transcribe
    upstream_model: gpt-live-transcribe
    incremental_output: true
    default_mode: live_audio
    settings:
      delay: low
      languages: [zh-cn, en]
    modes:
      live_audio: {}
```

`gpt-transcribe` uploads a completed file to `/v1/audio/transcriptions` and may
stream `transcript.text.delta` events while that file is processed.
The visible `OpenAI` provider uses the official `https://api.openai.com/v1`
endpoint and reads `OPENAI_API_KEY`; adding it does not change the active model.
`gpt-live-transcribe` opens `/v1/realtime?intent=transcription` over WebSocket
(without a URL `model` parameter), sends 24 kHz mono
PCM16 chunks with `input_audio_buffer.append`, and commits the turn with
`input_audio_buffer.commit`. Both models receive free-form context as `prompt`,
user lexicon terms as `keywords`, and the configured language list as
`languages`; neither request includes the legacy singular `language` field.
Live sessions use `session.update` with `type: transcription` and disable
server turn detection; releasing the recording key commits the audio turn.

Official references: [Realtime transcription](https://developers.openai.com/api/docs/guides/realtime-transcription)
and [File transcription](https://developers.openai.com/api/docs/guides/speech-to-text).

The older provider uses `name: OpenAI Legacy` and exposes only
`gpt-4o-transcribe` in file-upload mode. The two provider files may share the
same API key and base URL today while remaining independently configurable for
a future compatible endpoint.

## Vercel and Cloudflare AI Gateway placeholders

The local catalog also contains `vercel-ai-gateway.yaml` and
`cloudflare-ai-gateway.yaml`. Both deliberately remain experimental and are not
selected by default. Their target models are the current `GPT Live Transcribe`
and `GPT Transcribe`; `GPT-4o Transcribe` is not used as a substitute.

Vercel's public model catalog does not yet expose either target model. Its live
transcription catalog does expose `openai/gpt-realtime-whisper`, so the local
`vercel-ai-gateway/gpt-live-transcribe` entry keeps the target display identity
but temporarily routes to that upstream model. The file-transcription entry is
declared as `openai/gpt-transcribe` ahead of availability and can return
`model_not_found` until Vercel publishes it. Vercel uses its AI SDK v4
transcription protocol rather than OpenAI's wire format:

- file audio is JSON-posted to
  `https://ai-gateway.vercel.sh/v4/ai/transcription-model` with Base64 audio,
  `mediaType`, model headers, and `providerOptions.openai`;
- live audio opens the matching `/transcription-model?ai-model-id=...`
  WebSocket, sends a `transcription-stream.start` JSON frame, raw 24 kHz PCM16
  binary frames, and a `transcription-stream.audio-done` frame;
- the desktop client may authenticate the WebSocket directly with its Gateway
  API key. The short-lived browser token flow is not needed because CapsWriter
  is not exposing credentials to browser code.

Cloudflare uses the provider-native OpenAI route:

```text
https://gateway.ai.cloudflare.com/v1/<account-id>/<gateway-id>/openai
wss://gateway.ai.cloudflare.com/v1/<account-id>/<gateway-id>/openai?model=gpt-live-transcribe
```

Set `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_AI_GATEWAY_ID`,
`CLOUDFLARE_AI_GATEWAY_API_TOKEN`, and `OPENAI_API_KEY`. The OpenAI key remains
in `Authorization`; the Cloudflare authenticated-gateway token is sent as
`cf-aig-authorization`. This provider-native path intentionally keeps the exact
upstream model names `gpt-live-transcribe` and `gpt-transcribe`, even while the
public Cloudflare model catalog and upstream availability are still catching
up. If the OpenAI key is stored in Cloudflare BYOK instead, adjust the local
credential fields according to the gateway's authentication mode before use.

These gateway entries are configuration and protocol readiness, not live
service validation. Before enabling either one, re-check the gateway model
catalog, account entitlement, billing/BYOK configuration, and current event
schema, then perform a short real-audio test.

Every provider supports `dump_request_json`, and the setting defaults to
`false`. Set it to `true` in that provider's top-level `settings` to write one
provider-bound request dump under the system temporary directory at
`CapsWriter-Offline/request-dumps/<provider-id>`. File-upload dumps include the
audio as Base64; live-audio dumps record the immutable session setup (streamed
audio chunks are not retained). Effective settings are included for debugging,
but API keys, secrets, tokens, passwords, and credentials are replaced with
`***`. The emitted `request_dump=...` log line reports the full path.

Another provider may also declare `name: GPT-4o Transcribe`; its composite model
reference remains different because its provider ID differs.

## File upload and live audio on one logical model

```yaml
schema_version: 2
name: Alibaba Model Studio
type: qwen-audio
description: Qwen Audio file and realtime transports
settings:
  api_key: ${DASHSCOPE_API_KEY}
  region: cn-beijing
models:
  qwen-audio-3.1-asr-flash-message:
    name: Qwen Audio 3.1 ASR Flash Message
    upstream_model: qwen-audio-3.1-asr-flash-message
    default_mode: live_audio
    modes:
      live_audio:
        settings:
          model: qwen-audio-3.1-asr-flash-message
  qwen-audio-3.1-asr-flash:
    name: Qwen Audio 3.1 ASR Flash
    upstream_model: qwen-audio-3.1-asr-flash
    default_mode: file_upload
    modes:
      file_upload:
        settings:
          model: qwen-audio-3.1-asr-flash
      live_audio:
        settings:
          model: qwen-audio-3.1-asr-flash-streaming
  qwen-audio-3.0-asr-flash:
    name: Qwen Audio 3.0 ASR Flash
    upstream_model: qwen-audio-3.0-asr-flash
    default_mode: file_upload
    modes:
      file_upload:
        settings:
          model: qwen-audio-3.0-asr-flash
      live_audio:
        settings:
          model: qwen-audio-3.0-asr-flash-streaming
```

Qwen Audio 3.1 Flash supports `speaker_diarization_enabled: true` and
`keep_dialect: true` in its `file_upload` settings. The live model supports
`keep_dialect: true` and `vad_model: near_meeting_16k` or
`far_field_meeting_16k`. Speaker diarization causes Alibaba to ignore language
hints and `keep_dialect`. The 3.1 Filetrans model uses a separate asynchronous
API that requires a hosted audio URL, so it is not a mode of this microphone
and local-file provider.
The 3.1 Message model is a separate live-audio choice. It supports hotwords,
context, `keep_dialect`, `vad_model`, and optional
`disfluency_removal_enabled` and `intermediate_result_enabled` settings. It
requires 16 kHz audio and does not accept `language_hints` or semantic
punctuation options. Existing Qwen Audio provider configurations gain both
3.1 choices when loaded, even if their local YAML has not been updated.
For local Base64 uploads, the app limits 3.1 audio to 15 MiB to stay within
Alibaba's gateway request limits; the model's 2 GB limit applies to hosted URLs.

`live_audio` means audio frames are sent while recording. It is independent of
incremental HTTP/SSE output after a complete file upload. A file model that emits
incremental response text can set `incremental_output: true` without declaring
`live_audio`.

## Migrating legacy YAML

Preview changes without writing:

```powershell
uv run python -m src.provider.migrate_config
```

Create timestamped `.bak` files and atomically write schema-v2 YAML:

```powershell
uv run python -m src.provider.migrate_config --write
```

Use `--config-dir PATH` for another provider directory. Legacy files remain
readable without migration. `settings.model` becomes the implicit `default`
model; `realtime` and `realtime_model` become live-audio mode configuration;
`stream` remains an output-delivery setting and does not enable live audio.
