# The chat that leads a task

The chat that owns the original assignment stays the lead. Native workers return bounded findings; they do not create a second lead or impersonate a user approval. A share URL, a guessed thread or a worker ID is not the lead's identity.

Bind the chat once, on the root task, before the lead critiques:

```text
ase events bind-local TASK --backend codex|claude|copilot --user-message-ref ORIGINAL_AUTH --expected-revision 0
```

Pass the returned `payload.destination.thread_id` as `--thread-id` to `ase lead-review`; `next_action` of `ase lead-review status TASK` repeats it. Do not ask the owner for a chat ID. When the host exposes its real chat ID, `ase events bind TASK --file endpoint.json --user-message-ref ORIGINAL_AUTH --expected-revision 0` records it instead; the file contains `backend`, `thread_id` and `host_id` as observed in the native environment. A binding cannot be changed: another chat must not silently take over the task.

Results need no separate queue: `ase task run`, `check` and `verify` return them, `ase task gate`, `ase task findings` and `ase delegation list TASK` show the recorded ones again, and `ase delegation recover TASK` restores helper results that were already saved. A `verify` that was cut off can leave finished sessions unrecorded: run it again.

A captured result is evidence, not acceptance. Check its task, source and current bindings; a confirmed current in-scope defect or coverage gap enters the existing repair and review loop, a stale one is history, a genuine owner decision gets one concise question. Run fresh checks only when changed artifacts, actionable findings or unresolved evidence require them. Never rename work, reset attempts or weaken coverage to get approval.
