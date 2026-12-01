# Meeting handoff format

The handoff is the only meeting output the main session receives, pasted or delivered as-is. Keep it to at most 60 lines, with no greetings, narration of the call or chatter. Write every section in this order and write "none" for an empty one. Write it in the owner's language; ready messages use their recipient's language. Name participants by role or by the names the owner uses, with no other personal details.

```markdown
# Meeting handoff
Meeting: <title>; <YYYY-MM-DD>; participants: <roles>

## Decisions
- <decision> (decided by <role>)

## Work items
### <PR or ticket>
- Change: <imperative>
- Remove/revert: <what> (why: <reason>)
- Done during the call: <action> (owner asked)

## Questions to ask
- To <role>: "<ready message text>"

## Verified facts
- <fact> (`<file>:<line>`)

## Corrections
- Earlier: <claim>. Actually: <fact> (<evidence>)

## Not decided / conflicts
- <topic>: (a) <reading> → <outcome>; (b) <reading> → <outcome>

## Next steps for the main session
1. <step>
```

- **Decisions**: only what a participant decided or accepted, with who decided. An unanswered suggestion goes under "Not decided".
- **Work items**: one block per PR or ticket; requested changes as imperative bullets, plus what to remove or revert and why. Omit the "Done during the call" line when nothing was done.
- **Questions to ask**: addressed to a person or role, with a ready message text.
- **Verified facts**: only what was actually checked during the call, with file and line; an unchecked claim is not a fact.
- **Corrections**: every earlier statement in this session that turned out wrong, including ones made before the meeting.
- **Not decided / conflicts**: both readings and what each would change.
- **Next steps**: ordered actions for the main session. Sending the questions, posting or publishing still needs the owner's explicit OK.
