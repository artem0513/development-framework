# Remarks in a merge or pull request thread

Other findings (a validator's, a reviewer session's, the owner's doubt in chat) follow [Verify and finish](../SKILL.md#verify-and-finish). The project's own rules for access, tests, evidence and publication win where they say more. This page grants no right to push, comment or publish.

## 1. Try to confirm the remark

- Read the whole thread. Compare the head SHA the remark was made on with the one the merge request has now: the remark may already be fixed or point at moved lines.
- Reproduce it on one concrete input: the caller, the operation, the data. Trace the path to the result and name the first point where it differs from what the remark expects. A remark about form (name, placement, style) is checked against the project's rules and sibling code instead.
- Compare with the original requirement, the contract, sibling implementations and the existing tests. When compatibility with older code is the question, find the exact place there and run both on the same input.

## 2. Keep the evidence

- The thread link, paths with line numbers, the checked SHA, the input, the expected and the actual result; for a test, its command and actual output. A screenshot only for what text cannot show, such as an interface before and after the fix.
- Store it outside the repository or in a folder Git ignores. No secrets, tokens, personal data or unrelated windows.

## 3. Decide

- **Confirmed and in this change's scope:** fix the cause where it arises ([solution design](solution-design.md#4-fix-at-the-source-for-every-consumer)), rerun the original scenario and the required checks. After an authorized push, check that the merge request shows the new SHA.
- **Confirmed but outside the ticket**, or a request to refactor or rename code this change did not add: the author of a remark is not the owner, so it goes to the owner ([out-of-scope discovery](../SKILL.md#out-of-scope-discovery)) and is not fixed here.
- **A request for a code comment:** decline it with the reason unless the project's rules exempt it ([no new code comments](../SKILL.md#solution-rules)).
- **Disproved:** keep the behaviour. Name what the proposed change would alter: who would see an error, what would be stored, which caller would get another result.
- **The evidence does not decide, or an agreed contract would change:** show the owner what was checked and one input with its result under each reading. Hold that behaviour, continue other approved work.

## 4. Reply

- In the same thread, only where the owner authorized it: the verdict, the input and its result, file and lines, and the project's own checks that were run. Name an unrun check as not run.
- After posting, check that the reply is visible and attached to the right remark.
- In a managed task a reply closes no finding of the independent review.
