# CapsWriter-Offline

Cloud-backed transcription tool for Windows with support for multiple providers.

## Quick Start

1. Install uv:
   ```bash
   pip install uv
   ```

2. Install dependencies:
   ```bash
   uv sync
   ```

3. Configure your API key:
   ```bash
   # Set your provider API key (e.g., OpenAI or Gemini)
   set OPENAI_API_KEY=your_key_here
   # or
   set GEMINI_API_KEY=your_key_here
   ```

4. Build, register, and launch the native WinUI application:
   ```bat
   winui\deploy-local.cmd -Launch
   ```

The WinUI process owns the Python backend (`core_client.py`) and communicates
with it over redirected standard input/output. For backend-only development or
file transcription, run:

```bash
uv run python core_client.py [optional-media-file]
```

See [`winui/README.md`](winui/README.md) for native shell build, deployment,
IPC, and validation details.

## Configuration

- Providers: Edit YAML files in `config/providers/`
- Provider YAML can declare multiple transcription models. The main GUI selects a
  unique `model · provider` pair. The home page's `识别模式` menu follows the
  selected model's capabilities. Choose the polishing and translation models
  separately under `设置` → `后处理模型`. Translation defaults to `跟随润色模型`.
  See [provider/model configuration](docs/provider-model-config.md)
  for schema-v2 examples and the legacy migration command.
- Gemini 3.5 Transcribe: Set `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) and select
  `Gemini 3.5 Transcribe · Google Gemini` in the model selector. It transcribes
  completed recordings through Google's Interactions API. See the
  [provider configuration guide](docs/provider-model-config.md) for its modes
  and supported settings.
- Qwen Audio Legacy: The `qwen-audio-legacy` realtime path uses the official `OmniRealtimeConversation` SDK for `qwen3-asr-flash-realtime`. Choose `文件上传` for its official SDK file path. Set `workspace_id` and clear an explicit `realtime_url` to use the region-specific workspace endpoint automatically.
- Qwen Audio 3.0/3.1 ASR: Set `DASHSCOPE_API_KEY`, then select a Qwen Audio model in the GUI. The 3.1 Flash choice uses `qwen-audio-3.1-asr-flash` for file upload and `qwen-audio-3.1-asr-flash-streaming` for live audio; the 3.1 Message choice uses `qwen-audio-3.1-asr-flash-message` for live audio. The existing 3.0 model remains available. Use `识别模式` to select the Flash input mode. Optionally fill `workspace_id` in `config/providers/qwen.yaml` to use a dedicated Beijing or Singapore workspace endpoint. See [provider model configuration](docs/provider-model-config.md) for the model entries.
  The GUI user lexicon is sent as inline Qwen hotwords on the next recording (`use_user_lexicon: true`, default weight `4`). Provider-specific `vocabulary` entries add terms or override weights. Invalid/over-limit terms are skipped with a console diagnostic.
  Qwen ASR context is independently configurable under `asr_context`: by default it reuses the shared capture task to send up to four finalized input-history messages plus one caret-local textbox excerpt before the audio message. Each message is capped at 400 characters; vision summaries and LLM polish instructions are never sent. The upload waits at most `capture_timeout_ms` for capture, then continues without context.
  To inspect the outgoing HTTP payload or streaming SDK construction parameters, set both `debug: true` and `log_request_payload: true` in the provider YAML. The debug copy keeps model, context, vocabulary, and parameters, but omits all audio content and never includes request headers or the API key.
- Client settings: Edit `config.toml`
- Optional LLM polishing: text and multimodal LLM requests use the in-process LiteLLM SDK. Set a LiteLLM-native `provider/model` identifier in `config/polish/polish.yaml`. Model-specific reasoning and request-body options are configured through [polish model profiles](docs/polish-model-profiles.md). For a custom OpenAI-compatible endpoint, keep the endpoint and credential in `.env` or `.env.local`:
   ```env
   LLM_POLISH_BASE_URL=https://api.openai.com
   LLM_POLISH_API_KEY=your_key_here
   ```
   Runtime state is stored in `%LOCALAPPDATA%\CapsWriter-Offline\State\capswriter.db`
   using SQLite WAL mode. The current task constraint, finalized-input history,
   and daily input totals survive restarts. Existing `finalized_history.json` and
   `daily_input.json` files are imported once and retained as
   `.migrated.bak`; configuration, credentials, and audio caches remain outside
   the database.
   ```yaml
   model: openai/gpt-4.1-mini
   litellm:
     request_options: {}
   ```
   Foreground polishing warns as soon as no useful streamed text has arrived
   after 5 seconds. It also warns when at least 40% of the latest 12 TTFT
   samples (at most 30 minutes old, with at least 8 samples) take 4 seconds or
   longer. The warning clears at 20% or less. These defaults apply when the
   following optional section is absent from `config/polish/polish.yaml`:
   ```yaml
   ttft_monitor:
     enabled: true
     hard_limit_ms: 5000
     slow_threshold_ms: 4000
     window_size: 12
     window_seconds: 1800
     min_samples: 8
     warning_fraction: 0.4
     recovery_fraction: 0.2
   ```
   Requests with no streamed text have no TTFT sample, including non-streaming
   fallbacks; they can still trigger the live 5-second warning. Diagnostic logs
   retain every breach, while GUI warnings for repeated breaches of the same
   model and endpoint are limited to once per 10 minutes.
   When these workload-specific overrides are absent, LiteLLM reads the standard environment variables and default endpoint for the model's provider. To use OpenRouter, set `OPENROUTER_API_KEY` and prefix the complete OpenRouter model slug with `openrouter/`:
   ```env
   OPENROUTER_API_KEY=your_openrouter_key_here
   ```
   ```yaml
   model: openrouter/deepseek/deepseek-v3.2
   litellm:
     request_options:
       provider:
         only: [friendli]
         allow_fallbacks: false
         require_parameters: true
         data_collection: deny
   ```
   `litellm.request_options` is forwarded to LiteLLM except for application-owned fields such as model, messages, stream, credentials, endpoint, and timeout. The provider layer streams by default and falls back to one non-streaming request when streaming is unavailable. Polishing runs in the foreground, so it disables thinking to minimize latency. Reflection runs in the background, so it should use the strongest thinking mode the selected model supports to improve the accuracy of learned rules. Polishing still runs before regex replacement and whitespace reformatting in the live microphone pipeline.
   Correction-based personalization is opt-in. When the following section is
   present, trusted TSF post-commit edits are retained in the local SQLite state
   database, summarized with the configured polish LLM while the client is idle,
   and retrieved by keyword for later polish requests:
   ```yaml
   personalization:
     enabled: true
     reflection:
       enabled: true
       poll_seconds: 30
       settle_seconds: 120
       batch_size: 6
       lease_seconds: 180
       max_input_chars: 8000
       max_output_tokens: 2048
       temperature: 0.2
       # Configure exactly one of the following forms:
       reasoning_effort: high
       # thinking:
       #   type: enabled
       retry_base_seconds: 60
       retry_max_seconds: 3600
     retrieval:
       enabled: true
       fuzzy_enabled: true
       pinyin_enabled: true
       max_rules: 5
       max_prompt_chars: 1600
   ```
   Clearing recent-output history does not erase queued corrections or learned
   rules. Each settled reflection batch sends the committed and
   user-corrected text to the same LiteLLM provider/model used for polishing. Remove or
   disable the section if durable correction records and background requests are
   not desired.
   Rule reflection only learns from the direct committed-to-corrected edit;
   an empty tracked range ends the committed session without recording a deletion.
   Unanchored replacements must remain textually continuous with the last accepted
   version; unrelated content ends the old session instead of updating history.
   Retrieval keeps exact keyword hits at the highest confidence, then conservatively
   considers separator variants, length-aware local string similarity, and Chinese
   homophones of terminology triggers containing at least four Han characters. These
   local candidate checks do not add a model request; the existing polish request still
   decides whether a retrieved rule is relevant. Set `fuzzy_enabled` or
   `pinyin_enabled` to `false` to disable either fallback. Tracking also expires
   after two minutes. Every valid rule activates from its first correction when it has
   a valid trigger. Keywords supply triggers; avoided text is the fallback. Pure
   punctuation edits are discarded. Direct reversals wait in the Reflection page for
   **Use new**, **Keep old**, or **Later**; the older rule remains active until resolved.
   Manually disabled rules stay disabled. Existing `max_preferences` values are read as
   `max_rules` during migration, but new configuration should use `max_rules`.
   Existing learned entries, evidence, usage, and deletion suppressions migrate on the
   next launch. Model-generated numeric confidence is not used.
   LLM polish also runs two post-processors by default. `smart_quotes.enabled=true` conservatively turns abused straight quotes into Chinese quotes while protecting Markdown code, inline code, URLs, paths, HTML, math, frontmatter, and structured text. `duplicate_sentence_end_punctuation.enabled=true` removes trailing sentence-ending punctuation from the polished result when the captured insertion point is already immediately followed by `。`, `！`, `？`, `…`, or a supported width variant.
   When `textbox_context.enabled=true`, the registered TSF Speech TIP is the preferred context source. It reads a bounded window around the insertion point in a read-only edit session and returns text, caret, selection, and the actual host process without changing the document. If no foreground TIP responds, capture falls back to Windows UI Automation in this order: focused element → `TextPattern` → `ValuePattern` → `LegacyIAccessible`. `textbox_context.max_tokens` limits the attached textbox context with a lightweight token estimate; the default is 600. `tsf_speech_tip_context_timeout_ms` controls the initial TIP/context wait independently from composition ACK timing.
   F15 records speech for transcription and polishing. F16 opens the WinUI main window. To restore Chinese–English translation on F16, set `[client]` `translation_shortcut_enabled = true` in `config.toml` and restart CapsWriter. With translation enabled, pressing either recording key ends the active recording in the mode that started it. Translation uses the polished text when available, otherwise the ASR text. If translation fails, CapsWriter keeps that input. Set `toggle_textbox_context_shortcut` to a key other than F16 or leave it empty.
   Existing `polish.yaml` files need no migration: CapsWriter supplies a translation prompt when `translation_prompt` is absent. To customize it in a packaged configuration, add `translation_prompt: "Translate the ASR transcript into English or Simplified Chinese; output only the translation."` at the top level, or edit **LLM Translation Prompt** in the Configuration page.
   Set `textbox_context.debug=true` in `config/polish/polish.yaml` to log why each UIA fallback stage succeeded or returned empty text. Context logs record source/host/length but never the captured text.
- Use `python provider_switch.py --list` to see available providers

### Regex replacement rules

On the **正则替换** page, edits are saved automatically. The ASR and polish lists
are saved separately and run in list order. The ASR list runs on the complete
transcript before polishing. The polish list runs on the complete polished text.
Both lists use Python regular expressions and replacement templates.

Use the CLI from the repository directory in PowerShell, including while the
desktop app is closed:

~~~powershell
uv run python scripts/regex_rules.py add asr --pattern '\bfoo\b' --replacement 'bar'
$rules = uv run python scripts/regex_rules.py list asr | ConvertFrom-Json
uv run python scripts/regex_rules.py update asr 1 --revision $rules.revision --replacement 'baz'
$rules = uv run python scripts/regex_rules.py list asr | ConvertFrom-Json
uv run python scripts/regex_rules.py delete asr 1 --revision $rules.revision
~~~

Use `polish` in place of `asr` for the other list. `update` changes only the
fields you supply. Use `--replacement=` to match and remove text, and
`--no-enabled` or `--no-ignore-case` to turn either option off. The CLI reports
the list and its revision as JSON. Rule positions start at 1. If the list changes
before an update or deletion, the command exits with status 3. List the rules
again and check the target position before retrying.

The CLI and desktop app share `config/regex.yaml`. Writes through either
interface validate patterns and replacement templates and are committed
atomically. The running backend picks up changes at the next final replacement
without a restart.

## Documentation

- `CLAUDE.md`: Technical architecture and component details
- `AGENTS.md`: Development workflow and agent integration

## Requirements

- Python 3.11+
- Windows OS
- uv package manager
