# Repository Guidelines

## Project Structure & Module Organization
- `core_client.py` runs the Python speech-to-text backend; `winui/CapsWriter.WinUI` is the only desktop GUI and owns that backend process.
- Reusable Python logic lives in `src/` (audio, providers, pipelines, native-GUI API, and clipboard integrations); extend these modules first when adding shared behavior.
- Configuration defaults sit in `config.toml` and supporting schemas under `config/`; UI art and documentation assets live in `assets/`.
- Models and cached downloads live under `models/` and `downloads/`; keep large binaries out of commits unless intentionally updated.

## Build, Test, and Development Commands
- `uv sync` installs all dependencies into a managed virtual environment.
- `uv run python core_server.py` starts the offline ASR server using the model selected in `config.toml` (note: server functionality has been removed).
- `uv run python core_client.py` launches the microphone listener; pass a media path to transcribe a file instead of live input.
- `winui\deploy-local.cmd -Launch` builds, registers, and launches the native WinUI GUI.
- TSF TIP side-by-side installation changes system TSF categories and must run through Windows `sudo`, for example `sudo.exe --inline --chdir <repo> <repo>\.venv\Scripts\python.exe <repo>\native\tsf_speech_tip\manage_registration.py install --skip-build`; restart host applications afterward so they load the newly registered DLL.

## Coding Style & Naming Conventions
- Follow PEP 8 with 4-space indentation and snake_case for Python functions/modules; use standard .NET naming conventions for WinUI code.
- Prefer explicit type hints and structured logging via `rich` and `typer`; reserve bare `print` calls for bootstrap diagnostics.
- Choose logging levels according to operational significance: use `TRACE` for high-frequency execution details, `DEBUG` for development diagnostics, `INFO` for meaningful business milestones, `WARNING` for recoverable problems, and `ERROR`/`CRITICAL` for actionable failures. Do not bulk-promote or overuse `INFO` and higher levels.
- This is personal-use software. Preserve detailed, content-rich logs for debugging, including user text and learned preferences; do not reduce or redact them solely for privacy concerns. Continue to protect API tokens and other secrets.
- Keep configuration keys lowercase_with_underscores to align with `config.Config` parsing.
- Unless the user explicitly requests it, keep settings controls to concise labels only; do not add explanatory, helper, subtitle, or descriptive text beneath or beside them.

## Testing Guidelines
- Use `uv run ruff check .` frequently while editing Python, and run `uv run ruff format --check .` before committing; apply `uv run ruff format <paths>` when formatting is needed.
- Use `uv run ty check` frequently to catch type regressions, especially after changing shared data structures, async task flow, provider interfaces, or test doubles.
- Use `python test_replicate.py <audio>` to exercise external provider uploads; mock network calls when promoting these flows to automated tests.
- Place new automated checks in `tests/` and target async flows with `pytest` plus `pytest-asyncio`; mirror filenames from `src/` for traceability.
- Verify GUI edits by deploying the native WinUI application, then capture before/after screenshots of modified dialogs.
- Unless the user gives different instructions or an exceptional obstacle prevents it (for example, a required resource is in use), always rebuild, deploy, and launch the new version before reporting that the work is complete.
- When deploying or restarting this repository's WinUI app, it is acceptable to forcibly stop its running `CapsWriter.WinUI.exe` process as `winui/deploy-local.cmd` does. Do not repeatedly ask for confirmation; verify the process belongs to this checkout before stopping it.
- Computer Use is optional and should be used only when GUI interaction is necessary for the requested task and the user has not asked to keep control of the desktop. A build or deployment alone does not require Computer Use.
- Whenever a compiled Windows GUI is rebuilt or redeployed and will be opened with Computer Use for testing, reset the Node REPL with `node_repl.js_reset` before interacting with the rebuilt application. Treat every build/deploy as invalidating the previous Node REPL state, exec context, window handles, screenshots, and accessibility element indices.
- After that reset, import `@oai/sky`, rediscover the target window, and perform the current state/action sequence in the same fresh `node_repl.js` exec. Do not reuse a cached `globalThis.sky` client or other Computer Use bindings from an earlier exec; cross-exec reuse can fail with `node_repl exec context not found`.

## Commit & Pull Request Guidelines
- Follow the existing Conventional Commit pattern (`feat:`, `refactor:`, `chore:`) and keep subject lines within 72 characters.
- Reference related issues, list manual test steps (server, client, GUI), and attach screenshots for UI-visible changes.
- Call out model or config migrations in the PR description so maintainers can refresh packaged assets.

## Configuration & Security Notes
- Never commit API tokens, personal audio, or `.env` files; document required variables instead.
- Record every change to `config.toml` defaults and provide migration snippets to keep packaged binaries in sync with source.

## Tooling & Shell Usage
- Use `rg`/`rg --files` for searches; fall back only if unavailable.
- Use the `apply_patch` to edit files
- Avoid PowerShell-specific commands.
- When working inside WSL2, always use the Windows host toolchain for this repository (for example, `.venv/Scripts/python.exe`, `ruff.exe`, and `ty.exe`). Never run the Linux `uv` against the repository's Windows virtual environment.
