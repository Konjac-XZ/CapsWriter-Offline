# Polish model request profiles

Choose the two LiteLLM models in `设置` → `后处理模型` or edit the top-level
fields in `config/polish/polish.yaml`. Polishing uses `model`. Translation uses
`translation_model` when set. An empty or missing value selects `跟随润色模型`
and follows future changes to `model`. Choosing a specific translation model
keeps it fixed even if it currently matches the polishing model.

Both steps share the endpoint and credentials. Each applies the `foreground`
profile for its own model and uses its own prompt. Model-specific request
options belong under `litellm.model_profiles`, keyed by the complete LiteLLM
model ID. Add the following entries to existing configurations to preserve the
current Qwen, MiMo, DeepSeek, and Doubao behavior:

```yaml
litellm:
  model_profiles:
    openai/qwen3.6-flash: &qwen_flash
      thinking_location: omit
      foreground:
        reasoning_effort: null
        extra_body: {enable_thinking: false}
      reflection:
        reasoning_effort: null
        thinking: null
        extra_body: {enable_thinking: true}
    openai/qwen3.8-flash: *qwen_flash
    openai/mimo-v2.5: &gateway_thinking
      thinking_location: extra_body
      foreground:
        reasoning_effort: null
        extra_body:
          thinking: {type: disabled}
    openai/mimo-v2.5-pro: *gateway_thinking
    openai/mimo-v2.6-flash: *gateway_thinking
    openai/mimo-v2.6-pro: *gateway_thinking
    openai/deepseek-flash: *gateway_thinking
    openai/doubao-seed-2-0-lite-260428: *gateway_thinking
```

`foreground` and `reflection` may override `reasoning_effort`, `thinking`, and
`extra_body`; an explicit `null` clears the corresponding request field.
`thinking_location` places a non-null `thinking` value at `top_level` (the
default), in `extra_body`, or omits it. Models without a profile use LiteLLM's
generic reasoning-capability check for foreground requests and pass reflection
thinking at the top level. Add a profile under each additional full model ID
that needs different behavior.
