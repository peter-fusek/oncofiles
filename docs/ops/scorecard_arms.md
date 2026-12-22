# Scorecard sampling arms (dry runs)

Per-job arguments of the two scorecard tools for A/B "arms" that test the
model-card sampling against today's settings. They exist only on the dry-run
scorecards (and, for `qwen_pp0`, the dry previews): no write path takes them,
no env variable can select the dry-only values, and a job that sets none of
them sends the production request.

The ops CLI passes `--json` to the tool unchanged, so the names below are the
JSON keys. See [ops_cli.md](ops_cli.md) for the CLI and
[status_kinds.md](status_kinds.md) for polling.

## Classification: `curated_classify_scorecard`

| Argument | Values | Meaning |
|---|---|---|
| `sampling` | `"greedy"`, `"thinking"`, `"non_thinking"`, null | Works with either `prompt_variant`. `greedy` = temperature 0 (under v1 exactly today's request, reported as `legacy`). `thinking` = model-card thinking profile (temperature 1.0, top_p 0.95, top_k 20). `non_thinking` = model-card non-thinking profile (temperature 0.7, top_p 0.8, top_k 20, presence_penalty 1.5); scorecard only, not a value of `CURATED_CLASSIFY_SAMPLING`. null = the request's own (v1: legacy; v2: the env). |
| `prompt_variant` | `"v1"`, `"v2"`, null | Unchanged. |
| `reasoning_marker` | `"on"`, `"off"`, null | Unchanged. `"on"` = thinking off + marker. Under v1, `sampling` changes only the sampling parameters; whether the model reasons is this argument. |

Any other `sampling` value answers `{"error": "invalid_value", "param": "sampling"}`
before a job slot or run row exists.

Echo:

- `settings.sampling`: the effective mode (`legacy`, `greedy`, `thinking`, `non_thinking`).
- `settings.sampling_params`: `temperature`, `top_p`, `top_k`, `presence_penalty` as sent (null = not sent).
- `settings.overrides.sampling`: what the job set.
- `versions.sampling`: the effective mode. A different value is listed in
  `definition_changed`; the aggregate `delta` and `per_document_delta` are
  still given (as for `prompt_variant`). A `reasoning_marker` or `model` that
  differs from the baseline still withholds the aggregate delta.

Example, the arm "v1 + marker on + non-thinking profile":

```sh
docker exec <app> python -m oncofiles.ops curated_classify_scorecard \
  --patient example-patient \
  --json '{"document_ids": [101, 102], "label": "arm-v1-marker-nonthinking", "compare_to_label": "arm-base", "prompt_variant": "v1", "reasoning_marker": "on", "sampling": "non_thinking"}'
```

Status: `--status classify_scorecard`.

## Extraction: `curated_extraction_scorecard`

| Argument | Values | Meaning |
|---|---|---|
| `sampling` | `"greedy"`, `"qwen"`, `"qwen_pp0"`, null | `qwen_pp0` = the model-card non-thinking profile with the presence penalty set to zero (its other parameters as `non_thinking` above), whatever the thinking mode. Dry only, not a value of `LLM_EXTRACT_SAMPLING` (an env set to it falls back to `qwen`). null = the env. |
| `answer_budget` | int, 1000 to 8000, null | `max_tokens` of every thinking-off extraction call of this job, instead of `LLM_EXTRACT_ANSWER_BUDGET` (default 4000). Refused when thinking is effectively on (`"thinking": "on"` or `LLM_EXTRACT_THINKING=on`). The lab code-proposal step keeps the configured budget. |

Bounds of `answer_budget`: under about 1000 tokens even one dense chunk is cut;
8000 still fits the 32k context together with the largest system prompt and a
10k-token page (the clinical context guard). The timeout per call is unchanged
(`timeout_s`, default 300 s), so a larger budget may need a larger `timeout_s`.

A value out of range, an unknown `sampling`, or `answer_budget` with thinking
on raises a validation error before a job slot or run row exists.

Echo:

- `settings.sampling` and `settings.temperature` / `top_p` / `top_k` / `presence_penalty`: effective.
- `settings.max_tokens`: the effective budget.
- `settings.overrides.sampling`, `settings.overrides.answer_budget`: what the job set.
- `versions.sampling`, `versions.answer_budget` (strings): only when the job
  set them. A baseline with another value, or without one, is not comparable
  (`baseline_comparable: false`, no `delta`); two jobs that set neither
  compare as before.

Example:

```sh
docker exec <app> python -m oncofiles.ops curated_extraction_scorecard \
  --patient example-patient \
  --json '{"document_ids": [201, 202], "lab_document_ids": [301], "label": "arm-pp0-6000", "compare_to_label": "arm-pp0-6000", "sampling": "qwen_pp0", "answer_budget": 6000}'
```

Status: `--status extraction_scorecard`.

`qwen_pp0` is also accepted as `sampling` by the dry previews
`curated_llm_extract_preview` and `curated_clinical_extract_preview` (and the
dry runs of the extract tools); `answer_budget` only by the scorecard. A real
write (`"dry_run": false`) refuses every override.
