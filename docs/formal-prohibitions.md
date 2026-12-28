# Formal prohibitions and their guarantee boundaries

A rule the owner states explicitly and a machine can decide is enforced by code, not by the
model's memory. The model may forget an instruction, lose it after context compaction, run as a
fixer or reviewer that never loaded the skill, or get an owner exception for a different check;
the executable check runs the same way in each case. The first such rule is **no new code
comments**. Simplification and "no crutches" stay engineering judgment (see the end).

## No new code comments: one rule, one diagnostic

`ase/review/comments.py` is the single implementation. Every control point calls `added()` and
prints `describe()`: `path:line: no_new_comments: <comment> (remove this comment ...)`.

- **What a comment is** comes from each language's lexical syntax, not from line patterns:
  separate lines, comments after code, multi-line blocks, JSDoc, XML doc (`///`), Python
  docstrings, commented-out code, markup (`<!-- -->`, XAML, MSBuild), Razor (`@* *@` and C#
  blocks), Vue/Svelte script and style, SQL (`--`, nested `/* */`), template comments (Jinja,
  Twig, Nunjucks, Liquid, Handlebars, Mustache, ERB, EJS, Go templates, Blade) and the code inside
  EJS, ERB, Blade `@php` and PHP blocks, plus Dockerfiles, Makefiles and scripts that name their
  interpreter on the first line. Strings, template literals, regular expressions, raw and verbatim
  strings, heredocs and URLs are code.
- **What counts as added.** A comment whose text the file (or another changed file) already had
  is kept or moved; a comment that stays in place on lines the change left alone is kept first, so a
  copy added elsewhere is the new one. An edit of an existing comment may only remove words. On a
  line the change left alone, a comment may not take in characters that were code (wrapping code in
  a comment is new, words or not). In a changed block, the words of its changed comments, read in
  order, must be the words of the comments it removed there with some left out, in the same order;
  kept comments lend no words. Words are runs of letters and digits, compared after Unicode
  normalization and case folding, and text in angle brackets counts. Reflowing comment lines is
  therefore an edit, while a comment that gains any word is new, however small the change (`# rate`
  to `# tax rate`), and so are words taken from another comment out of order or a new comment with
  no words. Deleting another comment never makes room for one, and no line count decides it.
- **A step is judged against the branch's base.** A point that judges one step (the index against
  HEAD, the working tree against the index, a proposed file against the file on disk) reports what
  the step adds to the comments that are new since the base, counted by file and text: restoring a
  comment an earlier edit removed passes, a second copy does not. The base is the merge-base in
  finish, the merge-base with the hook's `--ci-base` (else HEAD), and HEAD for candidate edits.
  While a merge is being completed the hook counts the merged commit as part of the branch, and
  the first commit of a repository is compared with an empty tree.
  finish and the commit guard count over every file the branch changed. The pre-write hook and
  candidate edits see one file: a comment restored while its moved copy stays in another file gets
  only the hook's move warning, and a comment restored into another file than the one the base had
  it in is denied there; the commit guard, finish and ci-check judge both. The base is read only
  when the step adds a comment. Where any file the count needs, at the base or now, cannot be read
  or parsed, the step's own result stands, so a restore elsewhere is then reported too. When the
  count finds one copy too many, the message names one of the copies.
- **Exceptions are only the project's rules**: tool directives (`comment_directives`), test layout
  markers in test files (`test_markers`), generated code (generated paths, or a generator marker
  the base version already had), and a comment family the project turns off (`slash_comments`,
  `hash_comments`, `markup_comments`, `sql_comments`, `template_comments` set to `[]` in
  `[change_justification]` of `.devframework/config.toml`). A marker added to a hand-written file
  exempts nothing. A ledger `owner_approval`, an `--allow-*` override or any approval of another
  check does not lift the rule; it has no override flag.
- **Limits are listed, never reported as checked**: a changed text file that is neither parsed
  nor documentation, data or configuration (for example `.lua`, `.vb`, `.tf`, `.xml`, `.config`,
  `.graphql`, `.ipynb`), a file that is not valid in its language, unreadable text, or a new file
  that declares itself generated. They appear as `not_checked` in the gate result, as an INFO
  finding `no_new_comments_not_checked` in ci-check (it does not fail the check) and under "Not
  verified" in finish. Whether such a file should block instead is an owner decision.
- Nothing is removed automatically: the diagnostic names the comment; the implementer removes it.

## Where the rule runs and what it controls

| Point | Content checked | Effect | Needs |
| --- | --- | --- | --- |
| Runtime candidate edits (`ase` implementation sessions, `prepare_local_edits`) | each file a candidate would write, against the file on disk and HEAD | **prevented before the write**: the candidate is held | nothing |
| Pre-write hook (`PreToolUse`: Claude Code on Write, Edit, MultiEdit, NotebookEdit, Codex on `apply_patch`) | the proposed file against the file on disk and the base, files inside a Git repository; in a project folder without Git, or where Git cannot be started, against the file on disk only | **prevented before the write**: the tool call is denied; a whole comment another tracked file (without Git: another file in the project folder) already holds (a possible move with its code) is only warned about and left to the gate and finish | `scripts/install_agent_hooks.py --repo PROJECT`, for Codex with `--target codex` and the user's review in `/hooks` (opt-in, never installed automatically; the guard runs with `--comments`) |
| Gate (`ase gate`, `ase task finish`, `ase publish`) | the task's working tree against its recorded baseline (or the one taken at approval), every software task; without either it lists the rule as not checked | blocks APPROVED; `ase task verify` and the verification inside `ase task run` then start no independent session | nothing |
| Commit guard (same hook, `git commit` in Bash or PowerShell) | the index; with `-a`, `--patch`, paths (files, folders, globs) or `--pathspec-from-file`, also the working tree it commits; when the line starts with a plain `git add` (after `cd` if needed), every changed and new file; `cd` and `-C` are followed | **commit denied**; a commit chained after any other command (`python make.py && git commit`, `git add -f`, `git add $FILES`, also inside `sh -c`) is denied with a request to run it on its own, because the hook runs before the line | the hook with `--comments` |
| `ase task finish` | commits `merge-base..HEAD` (via ci-check), the index, the working tree and new files, each against its own stage and the merge-base | NOT_READY, with stage labels | nothing |
| Push guard (`git push`, `gh pr create` in Bash or PowerShell) | `ase ci-check` on `merge-base..HEAD` | **push denied** | the hook with `--ci-base` |
| `ase ci-check` in trusted CI (`templates/ci/ase-merge-check.yml`) | the PR's commits, rules from the base revision | **merge blocked** | a required status check in server-side branch protection |

Each result is computed again from the exact content at that point; nothing reuses an earlier
PASS. ci-check reports `checked: {base, merge_base, head, rules}`, where `rules` is the version of
the comment rules and the project patterns applied, so a result shows what it judged. The rule
runs first in ci-check and on its own: another check that fails, or an owner override of the
diff budget, test removal, skipped tests or protected paths, never skips it.

## Guarantee boundaries

- **Prevention before a write exists for the runtime's own candidate edits and, with the hook,
  for the editing tools it intercepts.** A file written through the shell (`printf ... > file`, a
  script, `sed -i`) or by another host (Copilot CLI) is not seen before the write. It is
  found afterwards by the gate, finish, the commit guard and ci-check. No local mechanism
  physically prevents a write.
- **The local rules live in the project's private configuration.** Locally the comment families
  and exemptions come from `.devframework/config.toml`. In a private installation that file is
  excluded from Git; the gate compares its rules with those recorded at approval and rejects a
  change the owner did not allow, but the other local checks read the edited file at once.
  finish shows the rules version it judged by (`ci_check.checked.rules`); CI reads only a
  configuration the base revision tracks.
- **Without `--ci-base` the hook knows no branch base.** Its commit and pre-write checks then
  compare with HEAD, so they deny restoring a comment that an earlier commit of the branch
  removed; finish and ci-check accept it. Installing the hook with `--ci-base` removes this.
- **What an update changes in installed hooks.** The commit and pre-write checks need
  `--comments`, and Claude's PowerShell tool needs the matcher `Bash|PowerShell`. A
  new run of the hook installer adds them, and an update with `setup_project.py` runs it; it updates an earlier guard entry in place and keeps its `--ci-base`, also the one of a guard that an earlier install left in the
  shared `.claude/settings.json`. A push guard installed earlier with `--ci-base` runs the current
  `ase ci-check`, so after a framework update it already denies a push that adds a comment, as
  finish and CI do.
- **Local publication checks are accident barriers.** An agent with a shell can run `git push`
  without the hook, push through a route the hook does not parse (a script, an alias), or remove the hook. A
  plain `git push` to a remote without server-side checks publishes the commits (the regression
  test pushes a commented commit to a local bare remote to show this).
- **Only a server-side check binds publication**: the trusted CI job required by branch
  protection, with the framework checked out from a pinned commit, judges the PR whatever path
  pushed it.
- The comment rule covers the languages listed above; other code files are listed as not
  checked. Heuristic corners: JSX text containing quotes or slashes is read as JavaScript until
  the end of the line; C# comments inside Razor `@if { }` blocks are found only on lines that start
  with them; a JavaScript statement that starts with a regular expression right after `}` is read
  as a division; MySQL `#` comments and backslash escapes in SQL strings, Perl POD and `#if 0`
  blocks are not read as such. The commit guard does not expand Git aliases (`git ci -am`) or
  commands run through `eval` or `xargs`; finish, the push guard and CI still judge what such a
  commit adds. In a line that adds named files and commits them, a comment also counts as moved when
  its old place was changed but not added. A Groovy slashy string (`/.../`) is read as code only when it holds no `//`.

## Enforcement options (not installed; the owner decides per repository)

1. **Mandatory server-side check** (recommended first): copy `templates/ci/ase-merge-check.yml`
   into a protected location, call it from the repository's pull-request workflow and make the
   job a required status check for the default branch. Direct pushes to the default branch are
   then refused by the server, and every PR is judged on its own content.
2. **Controlled writes and a single publication channel**: run the agent without a general shell
   (an allowlist of commands), with file edits only through the intercepted tools, and with
   push rights only for a separate publishing identity used by `ase publish` / `ase task finish`
   after READY. The agent's own credentials get read access only. This turns "found after the
   write" into "cannot be published without the check", but it changes how the agent works and
   needs the owner's setup of identities and permissions.

## Simplification and crutches: engineering judgment, not formal rules

The skills ask for the simplest correct solution before code and for a simplification pass over
the whole PR diff (against the merge-base, uncommitted edits included) after the first
implementation, after review remarks and before handing over. The independent reviewer and the
complexity check look for a simpler variant on their own, name the place, the change and the
evidence that the agreed behaviour stays, or the concrete regression of a rejected variant
(`rejected_simplifications`). None of this is a formal prohibition: no line or file quota, no
score, no block for taste. Masking a fault with a timer, retry, unagreed fallback, swallowed
exception, weaker type or disabled test is a review finding; skipped tests and removed assertions
are already flagged by ci-check for the owner.
