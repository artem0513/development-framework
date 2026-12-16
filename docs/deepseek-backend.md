# DeepSeek and OpenAI-compatible backends

DeepSeek can run the packet-only sessions of `ase task run` (implementation, diagnosis) and the
independent roles (`ac`, `review`) through its OpenAI-compatible chat completions API. It is not
a host chat backend: the lead, coordinator, native delegation and `bind-local` stay on Codex,
Claude Code or Copilot.

## Use

- Set the API key in the `DEEPSEEK_API_KEY` environment variable of the process that runs
  `ase`. The key is never put in argv, receipts, artifacts or state; the probe records only
  `auth_availability: key-present | key-missing`. Without the key the role is blocked with
  `API_KEY_MISSING` and nothing is sent.
- Only the DeepSeek worker receives the key: importing `ase` moves it out of the process
  environment into memory (`ase/child_environment.py`), so every other process `ase` starts
  (project test and access commands, Git with its hooks and fsmonitor, the other backends,
  protocol fixtures) runs without it. A user-level variable is still visible to every process the
  owner starts outside `ase`; an encrypted credential profile would narrow that further.
- Select it per role in the task contract:
  `"execution_policy": {"role_backends": {"ac": "deepseek", "review": "deepseek"}}`, or as the
  implementation backend (see the cheap mode below).
- Optional host `backend_config` record `deepseek`: `model` (default `deepseek-flash`),
  `max_output_tokens` (sent as `max_tokens`; without it the provider default applies, which can
  cut off whole-file edits), `base_url` and the usual runner limits. The key goes only to
  `https://api.deepseek.com`,
  a URL whose host is `localhost`, `127.0.0.1` or `[::1]` (plain HTTP allowed there), or, with `allow_custom_base_url: true`, any other HTTPS host or loopback address;
  anything else is blocked with `BASE_URL_NOT_ALLOWED`.

## Other models: `openai-compatible`

Any other model behind an OpenAI-compatible chat completions API with JSON mode
(`response_format: json_object`), hosted or on a local model server, runs the same packet-only
roles through the same worker.

- Host `backend_config` record `openai-compatible`: `base_url` and `model` are required
  (`BASE_URL_MISSING`, `MODEL_MISSING` otherwise). The base URL may carry a path prefix such as
  `https://llm.example.com/v1`; requests go to `<base_url>/chat/completions`. It must use HTTPS,
  or plain HTTP on a loopback host; anything else is blocked with `BASE_URL_NOT_ALLOWED`.
- The key goes in `ASE_OPENAI_COMPATIBLE_API_KEY`, held and delivered like the DeepSeek key.
  Each API backend's worker receives only its own key. A local server that ignores keys still
  needs a non-empty value; without one the role is blocked with `API_KEY_MISSING`.
- Select it per role: `"role_backends": {"review": "openai-compatible"}`. One configuration
  per project at a time. A server that rejects JSON mode answers with an API error, and the role
  is blocked with `BACKEND_ERROR`. The answer must carry the standard `id` and
  `finish_reason: stop` fields.

## Several backends for one role

A role may list backends in order of preference:
`"role_backends": {"review": ["deepseek", "openai-compatible", "codex"]}`. The role runs on the
first backend that is available. A backend counts as unavailable only when nothing was sent: its
CLI is not installed, or its probe blocks (for example `API_KEY_MISSING`, `WORKER_NOT_PINNED`,
`BASE_URL_MISSING`, `COPILOT_CLEAN_START_UNVERIFIED`). A session that started and then failed
(an API error, an exhausted quota, a timeout, an invalid answer) is not repeated on the next
backend; the role stays blocked as before. A backend that refuses the packet before launch
(`PROMPT_ARGUMENT_TOO_LARGE`, `CODEX_INPUT_TOO_LARGE`) also stops the role as before. The receipt
of the session that ran lists the skipped backends and their blockers in `fallback_from`. A stop
request or a used-up time budget ends the list. A single string works exactly as before.

The packet of a role must fit every backend of its list, so it is sized for the smallest of them.

## Cheap mode: an API model implements, host CLIs verify

`ase task run` gives its implementer only a packet: the model returns whole-file edits, and `ase`
applies them inside the approved scope, runs the approved checks and starts the independent
sessions. An API backend can therefore implement while host CLIs judge the result:

`"execution_policy": {"backend": "deepseek", "role_backends": {"ac": "codex", "review": "codex"}}`

- With an API `backend`, both `ac` and `review` must be set to codex, claude or copilot (or a
  list of them), and software work must keep `"test_adequacy": {"version": 1, "required": true}`
  (`ase task create` adds it to software contracts); otherwise the contract is rejected.
  Test adequacy, the blind pass and the justification passes run on the review backend.
- The gate does not change: completion still needs the executed checks, independent acceptance,
  review and, for software work, test adequacy from those host backends, plus the lead's own
  passes where the contract configures them. The API answer is only a candidate. A rejected
  candidate goes back with the findings; when repeated attempts make no verified progress,
  automatic changes stop for that stage, and revising `backend` (a new approval) alone does not
  lift the stop. The lead then fixes the code inside the approved scope and runs
  `ase task resume`; once that verified progress clears the stop, later candidates use the
  revised backend.
- Tokens are saved on implementation and diagnosis sessions. Every rejected candidate still
  costs a full host verification round (the configured blind, justification and adequacy
  passes, acceptance, review), so a model that is often rejected can cost more host tokens than
  a host implementer.
- The model's edits run on this machine under your account when the approved checks execute,
  as a host implementer's do; API keys stay hidden from those checks.
- Edits come back as whole files: set `max_output_tokens` and `max_packet_bytes` for the model.
  Some OpenAI-hosted models want `max_completion_tokens` instead of `max_tokens` and answer
  with an API error (`BACKEND_ERROR`); leave `max_output_tokens` unset for them.
- Only `ase task run` and `ase task resume` on the full path use it; a quick-lane contract with
  an API backend is rejected, and edits the lead makes itself are not involved.
- Keep the backend and who implements out of every proposal field (summary, steps, technical
  notes). `execution_policy` already records it; plan text such as "DeepSeek writes the
  candidate" becomes an approved requirement that independent acceptance must prove from the
  packet, and blocks when it cannot. The same holds when the owner's own request names the
  implementer.

## How it runs

There is no DeepSeek agent CLI. The pinned executable is the Python interpreter running
`ase/adapters/deepseek_worker.py` in isolated mode (`-I`). The packet goes on stdin, the
schema in the run's schema artifact; the worker makes one request with
`response_format: json_object` and prints one result line. The receipt records the interpreter
and its hash. The probe records the script the interpreter actually runs and that script's hash,
and blocks with `WORKER_NOT_PINNED` unless the interpreter is the one running `ase` (or
`allow_custom_interpreter: true`) and the script is the bundled worker. Only then is the key
delivered. A receipt verifies only when its argv ran that recorded worker script. API errors, malformed or oversized responses are result lines
with `is_error: true`, with the key redacted in raw and encoded forms. The model is given no tools, so the
packet-only policy holds by construction; there is no OS sandbox.

## Limits

- JSON mode guarantees a JSON object, not the schema: the Runner validates the answer
  against the schema and blocks with `SCHEMA_INVALID` otherwise.
- The API does not report the model's context window, so the packet budget stays at the
  default of 1 MiB, about 350K tokens at 3 bytes per token. For a model with a smaller window,
  set `max_packet_bytes` in its `backend_config` record to about
  (context window - max output - 64K tokens) x 3. The model's window must exceed max output
  plus 64K tokens; a smaller model cannot take a packet with the policy beside it. An oversized
  change then gets the packet-too-large advice (split or diff context) before anything is sent,
  not an API error.
- Like the other backends, this is a local reliability layer: a hostile same-user agent can
  still change the worker or the environment. Only a trusted CI runner can enforce more.
