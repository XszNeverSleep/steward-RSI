Prompt files for the health agent. Keep prompts as files (not inline strings):
they are hashed into run manifests and are an allowed Optimizer edit target.

Loaded by `personal_agent.runtime.prompts` with `join_lines=True`: every line is one clause and
lines are concatenated without separators, so a template renders exactly like the former inline
string. Placeholders are `{{name}}`; rendering fails on missing or unexpected variables.

| File | Used by | Variables |
|---|---|---|
| `plan.md` | free-text planner system prompt | `catalog` (tool JSON schemas), `today` (本机日期 YYYY-MM-DD) |
| `plan_push.md` | planner add-on when phone delivery is push | — |
| `plan_upload.md` | planner add-on when the phone uploads to the server (shortcut/App, not real-time) | — |
| `plan_cache_only.md` | planner add-on for the testbench read-only cache chat | — |
| `plan_no_phone.md` | planner add-on when no phone cache provider is wired | — |
| `plan_phone_values.md` | planner add-on when phone values are authorized | `metrics` |
| `plan_synthetic.md` | planner add-on for demo (synthetic) identities | — |
| `plan_history.md` | planner add-on when conversation history is present | — |
| `reply.md` | grounded reply writer | — |
| `reply_phone.md` | concise reply for plain phone-data queries | — |
| `reply_triage.md` | reply add-on for symptom triage (`H4`/`K4`): answer the user's actual question first, then urgency/departments/red flags | — |
| `reply_consult.md` | answer for a general health question (`health.consult`, sub_function `CONSULT`) | — |
| `reply_synthetic.md` | reply add-on for demo identities | — |

The first line of `plan.md` must keep the words “健康” and “规划器”: scripted integration
models route on it.
