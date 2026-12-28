# Merge-gate findings

   **Devin scores like Codex (owner ruling, 2026-09-24).** Its comments open
   with `<!-- devin-review-comment {json} -->` and a marker: red is Devin's severe
   tier (bug / critical security), yellow its non-severe tier (bug / security
   warning), and 🔍 is informational, surfaced and never scored. The marker agrees
   with the metadata `kind` on every comment measured. A
   marker outside that closed set is FORMAT DRIFT: surfaced, never scored. A
   finding Devin posted twice counts once (dedup on its metadata `id`), unless
   someone else edited a copy: the edited copies and the untouched ones then
   count apart (#5001). It is
   parsed only for the `devin-ai-integration[bot]` Bot account, and its branch
   runs before the Codex badge match, so a Devin body QUOTING `![P1 Badge]` is
   scored once, as Devin. CodeRabbit Minor and below stay SURFACE-ONLY by owner
   ruling — only Devin gained scoring.

   **Clearing a finding below the floor:** a MAINTAINER's in-thread reply — or,
   for a DEVIN finding only, Devin itself replying in that finding's thread with a
   first line starting `✅ **Resolved**` (no bot can clear another's, and Codex and
   CodeRabbit findings still need a maintainer reply).

   **Clearing a FLOOR finding (#4933):** a reply with a line that starts with
   `Fixed in <sha>` (or `at`/`by`), outside quotes and code and unhedged, whose commit
   is one of the PR's own, single-parent, descending from the head the finding was
   posted on, and touching its file or its renamed name; the fix must still be in the
   head being merged (that head or its ancestor, with the file changed there since the
   finding was posted, so a fully reverted fix does not clear, #5000; a revert hidden by
   another change to the same file still clears); or the owner's
   `# floor-accept=<id>[,<id>]`. Any other reply clears nothing, and neither does
   `# review-override`. A reviewer's finding comment edited by anyone but that reviewer is a
   floor finding whatever it now says (off-diff and doc exclusions still apply),
   cleared only by that sigil (#5001). No agent deletes or minimizes a comment on an
   open PR (the push guard refuses it, #5065), and a review stating more inline comments than
   are present is a `[possibly deleted]` NOTE, never a block (Devin's body-delivered
   findings, #5789, are subtracted from its stated count first, but only when its
   body-findings marker equals its metadata tag count). MEASURED over the 739 floor findings on the 862 PRs merged
   2026-10-01 to 2026-11-20, two readers agreed that 73 replies did not fix a
   leak, destructive or fail-open finding they had cleared. This rule blocks 72; the
   73rd (#2878) turned out to be a real fix, cited in Devin's own reply.
   Devin's reviewer and its builder post under ONE login, so its `Resolved` is
   reply text, not an identity, and it never names a commit (MEASURED 0 of 23). On a
   thread carrying that marker, a `Fixed in <sha>` from Devin's own login counts and
   must pass the same test; the gate still LISTS the finding as
   `[Devin self-withdrawn]` so you can check the fix landed. A thread
   resolved in the GitHub UI does NOT clear a finding; reply instead. A finding
   Devin posted more than once counts once: each copy's diff and documentation
   scope is judged on its OWN anchor, the finding scores on its strongest copy
   that is eligible to score, and every copy carrying an unrecognised marker is
   reported as format drift, answered or not.

   **`auth` is deliberately NOT a critical input**, though it sits in
   `_DOMAIN_SENSITIVE_TAGS` and drives the depth gate. Its glob is
   `*auth* *session* …`, and MEASURED over 3,999 tracked files, 58 of the 59
   `auth`-tagged files (98%) match on **"session"** — CC-session machinery, not
   authentication. Exactly one is real (`dashboard/auth.py`). Re-inheriting that
   set is the obvious "cleanup"; don't.

   One thing the lane does not change: **a single CodeRabbit
   Critical or Major blocks on its own, but ONLY from the INLINE endpoint.**
   `_check_inline_review_findings` reads two channels and they are NOT symmetric:
   `pulls/N/comments` (findings anchored inline) feeds the score, while the review
   BODY — CodeRabbit's "Outside diff range comments", the findings it could not
   anchor — is surfaced loudly and scores **0.0 at every severity**. The
   `outside_critical` / `outside_major` accumulators appear in no term of
   `score = len(p1) + 0.5*len(p2) + 1.0*len(cr_block)`, deliberately: an
   undelivered finding has no comment thread, so there is no maintainer-reply
   route to clear it. Read them anyway; nothing there will stop a merge. The
   gate's own block message prints the whole formula; read it rather than
   reciting this.
   A finding is excluded from the score when a MAINTAINER reply engages it, or
   when it is on a DOCUMENTATION path.
   **`_is_doc_path` is ANY prose extension at ANY depth — not an allowlist of
   directories.** OWNER DECISION 2026-09-04 (`815e0dbd2`, #1689) widened it:
   `.md`/`.markdown`/`.rst`/`.adoc` anywhere, plus a known doc STEM
   (CHANGELOG/README/LICENSE/…) with `.txt` or no extension. So `AGENTS.md`,
   every `SKILL.md`, `CLAUDE.md` and all of `.claude/**/*.md` ARE doc paths — and
   with the default `_DEFAULT_DOC_FINDINGS_MODE = "skip"` a finding on one NEVER
   scores, at any severity. Findings are still SURFACED in every mode; the lever
   decides only whether they COUNT.
   ⚠ This paragraph previously stated the exact opposite — that those files
   "return False from `_is_doc_path`, so a P1 anchored on one contributes its
   full 1.0" — describing the pre-#1689 world. It was itself a correction of an
   earlier error (see the callout below) and went stale the same way, which is
   the point: **verify a gate claim against the symbol before relying on it, and
   distrust this file most where it sounds most certain.**
   Pure WARNINGs/NOTEs (non-P1/P2) → merge allowed.
   **This paragraph used to say "any P1" blocks, which was FALSE, and the
   divergence cost a whole session.** A P1 anchored on `CHANGELOG.md` merged
   (#1606, 2026-09-03) with no override; a session read this text, saw the merge,
   concluded the gate had a hole, and built a reversal of the owner's directive
   before checking whether one existed. Docs describe intent, code describes
   reality — and when they disagree, suspect the doc. Verify against
   `git_push_guard.py` before concluding the gate misbehaved.

   **A doc-path P1 is still usually a CODE finding.** A changelog is where a PR
   states its own blast radius, so a P1 there typically means *"your stated blast
   radius is wrong"* — the anchor is prose, the defect is not. #1606's was
   anchored on the sentence "the quiet path is a hand-edited overlay", which was
   false: the settings writer persisted `default: glm-5.2` alone, so settings-UI
   users hit the quiet path too. Correctly non-blocking; still needed fixing.

## Lane classifier

   The light lane is `.md`/`.rst`/`.markdown`/`.adoc`, plus `.txt` and the
   extensionless form ONLY on a known documentation stem (`CHANGELOG.txt` and a
   bare `LICENSE` yes, `requirements.txt` no — the same split `_is_doc_path`
   makes), plus tests and fixtures (`review_scope._is_lane_light`). Those
   spellings are matched DIRECTLY rather than behind `_category`, because
   `_category` calls `.adoc` and an extensionless `README` **code** — so an
   earlier draft that listed them behind it advertised prose formats nothing
   could reach.

   **A PROMPT SURFACE is prose here.** `_category` calls `SKILL.md`,
   `.claude/commands/*.md` and `src/genesis/skills/**/*.md` *code*; the lane
   reads them as what they are. MEASURED: this is the single biggest effect of
   the lane's own vocabulary — 14 of 40 recent PRs classify `light` where the
   inherited tagger said `standard` — and it is mostly INERT, because 11 of those
   14 touch nothing whose findings score at all (every path is an `_is_doc_path`
   and `doc_findings` defaults to `skip`). Where it bites is a prose-plus-TESTS
   PR, whose test findings then clear at 3.0.

   MEASURED over the 40 most recently merged PRs:
   critical 35.0%, standard 20.0%, light 45.0% (a SLIDING window — see the
   classifier docstring; re-running will not reproduce it, and a difference is
   the merge queue moving, not a regression). The lane comes from
   `review_scope.classify_lane`, which FAILS CLOSED to `critical` on an
   unreadable file list — the lane relaxes a threshold, so the safe default is
   the one that relaxes nothing.

   ⚠ **A stable distribution is NOT a coverage proof, and neither is a passing
   example.** Building this lane produced the same miss twice, each time caught by
   a method the previous one could not reach:

   * A draft held critical at an unchanged 30.0% while having silently stopped
     classifying `*route*`/`*controller*`/`*endpoint*` paths as critical — same
     percentage, different membership, because none of the 40 sampled PRs touched
     such a file. A **constructed test case** found it; the measurement could not.
   * Four route-defining modules — `src/genesis/hosting/**` and
     `dashboard/_blueprint.py`, one serving `/genesis/login` — were still outside
     the lane after that fix. Every constructed case passed and the distribution
     reproduced to the decimal. Only an **enumeration over every tracked module**
     found them, which is why that class is now locked by a population check
     rather than by more examples.

   When you change what feeds a classifier: diff the per-item ASSIGNMENTS rather
   than the totals, and lock a category by enumerating its population rather than
   by naming the members you happened to think of.

## Override log

   The override is logged — one metadata row per sigil, written as one file per
   merge under `~/.genesis/merge_overrides/` (sigil, PR, bound head, which gate it
   waived, and the verdict THAT GUARD returned: `allowed` / `asked` / `blocked` /
   `error`), so "was this escape reached for?" is a query rather than a survey:
   `cat ~/.genesis/merge_overrides/*.jsonl`. One file per merge rather than one
   shared log, so a multi-sigil merge is a single atomic record and the writer
   never maintains a file on the merge path. The store is bounded to 5 MB by the
   daily `disk_hygiene.sh` timer (`scripts/prune_hook_audit_logs.py`, oldest whole
   records dropped) and backed up by `backup.sh` §6d.
   `blocked` matters: a sigil can be appended to a command that some OTHER gate
   inside the same guard then stops, which is a real signal but not an override
   that took effect, and `asked` means the decision went to a human who may still
   have denied it. Read `allowed` as "the sigil was accepted HERE", never as "the
   merge happened": other PreToolUse matchers and the harness's own permission
   prompt sit downstream of this guard and can still stop the command.
   Never any command text — the row is metadata only, because a trailing comment
   rides a Bash command that can carry a credential.
   **Scope, stated so the log is not read as more complete than it is:** the eight
   PR-merge sigils are covered (`# review-override`, `# ci-override`,
   `# stale-review-override`, `# scheduled-review-override`,
   `# substitute-review`, `# rework-override`, `# floor-accept`,
   `# cli-review`), from the point the
   PR is resolved onward. A merge rejected BEFORE that point writes nothing —
   no `--admin`, an unresolvable repo/PR, a compound carrying two publish/merge
   operations, or a merge compounded with a local `git merge` into main are the
   ones measured, and the list is illustrative rather than exhaustive: anything
   that blocks before the PR resolves leaves no row. No OTHER sigil in
   `shell_parse._KNOWN_SIGILS` is recorded either — `# depth-ack`,
   `# discard-override` and `# full-suite-ok` belong to gates outside this guard
   and announce themselves on stderr only. The command-scoped
   `# merge-to-main-override` is NOT logged: it waives a
   gate that short-circuits BEFORE the branch is resolved, so a row could only
   say the ack was typed, never that it waived anything. The former local
   `# audit-ack` and `# escalation-ack` authorize no current gate and are no longer
   recognized by the parser. `# final-round-accept` remains
   parser-compatible for stale worktrees but authorizes no current gate. Native round
   approvals are decisions rather than sigils and are deliberately not written as
   reusable receipts.
   `# cli-review` is noted `codex-freshness` and amended to
   `codex-freshness:cli:<reviewer>` (lowercase, non-alphanumerics as `-`, at most
   32 characters) when its file stood in, so the row names the reviewer.
   `# stale-review-override` is noted `codex-freshness+base-invariant` and amended
   once freshness is decided (#5028b-2): `codex-freshness:earlier-<sha12>+base-invariant`
   when Codex's clean verdict on that earlier commit stood in,
   `codex-freshness:at-head-<sha12>+base-invariant` when a clean verdict naming the head
   by its full id stood in, `base-invariant` when
   Codex was current or a substitute stood in. A blocked attempt keeps the class label.

## Stale-review override (`# stale-review-override`, #5028b-2)

   The sigil waives the base invariant (`_check_base_is_default`, unchanged) and,
   only when the normal freshness check blocks, Codex freshness: it stands when
   Codex's newest word on the PR is a clean verdict on an EARLIER commit of it, or
   one naming the head by its full commit id (`_codex_clean_earlier`). The merge is bound to the head on every route.

   Every Codex issue comment is one event, classified by `codex_comment_event` (the
   one classifier, shared with `pr_queue_sweep._codex_state`) and timed by
   `codex_event_time`. A summary verdict is timed by its Code Review row's own
   `<relative-time datetime>` (a `completed` state line takes the row naming its
   commit; a running or failed one never does). The
   summary is one comment holding several rows, so its `lastEditedAt` can belong to
   another row (a Security Review update) and must not lift an old verdict over a
   later usage-limit reply (#5787): the gate ranks a clean state line with no such
   row at the summary's `createdAt`, and a not-clean one at its `lastEditedAt`, the
   choices that refuse more. Other summary events take `lastEditedAt`, else
   `createdAt`; every other comment `createdAt`. Task replies are skipped. The
   newest decides; on a tie the event that is not clean wins.

   | Event kind | Read as |
   |---|---|
   | `state`: `completed`, `has_any_findings` exactly false | clean, the full sha |
   | `state`: any other status, or completed with findings | not clean |
   | `state-unparsed` (a state line that does not parse) | could not check |
   | `summary-row` (no state line; the Code Review row Completed) | clean, a 7-40 hex id (7 in the measured format) |
   | `summary-other` | not clean |
   | `receipt` (the clean wording plus "Reviewed commit"; a marker alone is not clean) | clean, a prefix |
   | `bounce:usage-limit`, `bounce:error` | not clean (they name no commit) |
   | `findings` | permanent refusal |
   | `unclassified` | not clean |

   The clean verdict's commit (a full sha, or a prefix resolved repo-wide) must be in
   the PR's commit list. It may be the head itself only when the verdict names it by
   its FULL id (a state line, or a receipt with all 40 hex), when the normal check
   does not accept it (for example after a head force-push, #4828's shape; owner
   ruling 2026-12-14); the log row then reads `codex-freshness:at-head-<sha12>+base-invariant`
   and the NOTE says the verdict names the head. No Codex review record (dismissed
   included, a thread-reply wrapper excluded) may be submitted at or after the
   verdict, sit on that commit, sit off the list, or sit after it in the list. After
   a base change only a receipt answering an `@codex review` made after the cool-down
   counts (#5721's rule). A foreign edit on a Codex comment refuses for good, as at
   the head; the head-history veto is not applied here, because a rewrite that
   dropped the commit fails the list check.

   Could not check (refused, "Retry"): Codex's comments or reviews unreadable, a
   review with no submission time, the commit list unreadable or at GitHub's
   250-commit cap, the head missing from it, a time or state line that does not
   parse. The GraphQL read keeps its caps (100 comments, 50 edits per Codex comment).

   When the verdict stands, the merge's last NOTE prints the unreviewed range:
   `unreviewed since that verdict: N commit(s), M file(s)` (one advisory `compare`
   read; `count not available` when it fails, `300+` at GitHub's file cap) and the
   `git log <verdict12>..<head12> --oneline` command. With `# substitute-review`
   beside it, a refused override falls through to the substitute (owner ruling
   2026-12-14); a hook-surface evidence refusal does not.

## CLI review evidence (`# cli-review=<file>`, #5028)

   The file lives in the override evidence directory
   (`GENESIS_OVERRIDE_REVIEW_EVIDENCE_DIR`) as `<repo_slug>__<pr>__<head40>.txt`, the
   repo slug being `owner_repo` of the repo the merge targets (with no `--repo`, the
   working directory's; `--check-pr` resolves it the same way); the sigil's value must
   equal that name. The gate opens it once without following a symlink
   and checks: a regular file owned by the session's user, 200 to 65536 bytes,
   strict UTF-8, and each of these lines exactly once (a second line starting with
   the same key counts, and a line starting with a key spelled with non-ASCII
   look-alike letters, such as `VERDİCT:`, is refused). After NFKD normalization, dropping invisible format
   characters and combining marks, and casefolding, the substring "verdict" may occur only once in the
   whole file, on its line, so a second verdict is refused when bolded, bulleted,
   numbered, plural, joined with an underscore, in full-width letters, with a dotted
   or dotless i, or split by a format character such as a zero-width space.
   Look-alike letters from other scripts, other filler characters inside the word,
   and a contrary conclusion that never says "verdict", are not caught:

       Head: <40 lowercase hex, the live head>
       Reviewer: <[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}>
       Scope: full diff <base12>..<head12>
       VERDICT: MERGE-SAFE        (or: VERDICT: no P1/P2)

   `head12` must be the head's prefix and `base12` must not be the prefix of any of
   the PR's own commits (one commit-list read; unreadable blocks). The hash the
   receipt carries is of the same bytes that were checked. Like the hook-surface
   evidence, the file is session-written: an anti-autopilot floor, not proof.

## Merge receipt

   The override log is local to one install. The **receipt** (#5027) is the
   public record: the merge arm appends `Gate-*` lines to the squash body file at
   allow time, in the same final paragraph as `Squashed-From`, so they land as
   trailers in the squash commit on main and `git log --format=%(trailers)` reads
   them on any clone.

   | Trailer | Grammar | Meaning |
   |---|---|---|
   | `Gate-verdict` | `PASSED` \| `PASSED-UNVERIFIED` \| `OVERRIDDEN` | derived from the rows: `OVERRIDDEN` when any row is `waived` or a sigil made a gate skip its read; else `PASSED-UNVERIFIED` when any row is `unverified`; else `PASSED` |
   | `Gate-rows` | `<row>=ok\|n/a\|unverified\|waived …` | each blocking gate's outcome, in the arm's order (`_RECEIPT_ROWS`), recorded by that gate as it decides |
   | `Gate-sigils` | `none` \| `<sigil>=<waived>,…` | each noted sigil with the override log's `waived` value, used or not |
   | `Gate-stand-in` | `<login>[,…]@<head12>` | the substitute reviewer(s), when one stood in; a CLI reviewer under `# cli-review` is written `cli-<reviewer>@<head12>` |
   | `Gate-stand-in-evidence` | `sha256:<12 hex>` | only beside a CLI stand-in: the first 12 hex of the sha256 of the evidence file the gate validated |
   | `Gate-session` | 8 hex | the merging session: the hook payload's `session_id`, then `GENESIS_SESSION_ID`, then `CLAUDE_CODE_SESSION_ID` |
   | `Gate-install` | 8 hex | the install id, the same prefix the `Install:` commit trailer carries |
   | `Gate-incomplete` | field names | a field that was unknown or failed its grammar, left out rather than written raw |

   Row values (owner rulings, #5027 round 1):

   - `ok`: the gate read and passed it.
   - `n/a`: out of the gate's scope here. CI `absent` or `incomplete` off the
     canonical repo, the scheduled-review gate off it, a pin file this PR leaves
     alone, a PR that is not a rework.
   - `unverified`: passed without being judged. A fail-open read (CI `unknown`, a
     pin check that could not verify, an unreadable rework contract), or a sigil
     that makes the gate skip its read: `stale-review-override` on
     `base-branch` (before #5028b-2 also on `codex-at-head`), `review-override` on `review-body`,
     `scheduled-review-override`, `rework-override`. Nobody knows whether those
     gates would have blocked, so the row never claims a waiver; the verdict
     still reads `OVERRIDDEN`, since the sigil, not a read, let them pass.
   - `waived`: a sigil let through what the gate would have blocked. `ci` under
     `# ci-override` on red or pending, on absent or incomplete on the
     canonical repo, or in any state for a fork PR that changes CI-defining
     files. `codex-at-head` when a substitute or a CLI review stood in,
     or, under `# stale-review-override`, Codex's clean verdict on an earlier commit
     or naming the head by its full id.
     `inline-findings` when `# floor-accept` was used, or when `#
     review-override` let an unreadable scan or a score at the lane threshold
     through (that scan still runs under the sigil, so the gate knows).

   A sigil present but unused (CI already green, a substitute Codex made
   unnecessary) changes no row. Every grammar is closed
   (`gh_merge.RECEIPT_GRAMMAR`), so no path, hostname or message can reach a
   public commit. A row no gate recorded leaves `Gate-rows` and `Gate-verdict`
   out, named in `Gate-incomplete`, and never reads `ok`.

   **Read it with `git log --format=%(trailers)`**, which reads the commit's final
   trailer block, the one the gate writes. `git interpret-trailers --parse` splits
   on a `---` line and can land on an earlier block. A PR body line starting with
   an exact key the gate writes (`Squashed-From:`, `Genesis-Session:`, or a
   receipt key such as `Gate-rows:`, in any case and after leading blanks, since
   git's trailer readers match keys case-insensitively) is refused when the merge
   carries the body file, so the PR text cannot pose as a receipt. `gate-surface:`
   and other look-alikes are not reserved.

   **The receipt is a record, not a signature, and not universal.** The arm writes
   it only when the merge carries `--body-file`. An override merge (any noted
   sigil) without the file is refused whenever the gate can produce one for that
   head, by the same producer as `--check-pr`'s `body-file` row, and the refusal
   prints the command with the file written (owner ruling, #5027). The check runs
   last, after every gate has passed, so it spends only the budget they left. An
   override merge whose PR body has a line starting with a gate-only key is
   refused with that key named, to be reworded. A plain merge
   may leave the file off. So **no receipt means "no gate record"**, never proof
   of a bypass: a plain merge left the file off, the PR could not be composed (250
   or more commits, an unreadable body), or a hook was killed before the write. Nothing
   authenticates a receipt either: a merge outside the gate (the web UI, another
   harness) can carry receipt-shaped lines. An audit counts receipts it finds; it
   cannot infer anything from their absence.

   A file holding the body plus exactly one valid receipt is accepted (an earlier
   attempt that another PreToolUse hook stopped). The arm strips that receipt at
   the argv stage, before any network gate, so a hook killed during the slow gates
   leaves `gh` the bare body and never an earlier decision. The gate's own receipt
   is written last, after every check and a strict re-read. Any other extra text
   is refused.

   **Tabulate them with `scripts/merge_receipts.py --since <date>`** (add
   `--repo <owner/name> --rounds` for each PR's review-round count, `--json` for
   the rows). It reads the raw message, not git's lenient trailer reader, and
   puts each first-parent merge in one class: a receipt exactly as the gate
   writes it, in the `Squashed-From` paragraph (a verdict named in
   `Gate-incomplete` reads `unknown`); a malformed one (a value off its grammar,
   a repeated or miscased key, a folded line, a missing key, a verdict its rows
   contradict, or `Gate-*` lines with no `Squashed-From`, which is receipt-shaped
   text from a PR body); a merge that used the gate's body file but has no
   receipt; and a merge with no gate record. The third class means the merge ran without this
   gate: an owner's `!` command (hooks never see it), a merge outside any session,
   or an install whose hook copy predates the receipt. Over the first 27 merges
   after the receipt shipped, 9 of the 12 in that class came from an install that
   had not yet pulled it, 1 was an owner `!` merge, and 2 had no session on either
   install (measured 2026-12-06).

## Scheduled-review inventory

  Why an inventory and not a diagnosis: the previous shape picked one cause per kind and
  hid the rest, and every one of nine review findings across six rounds was a hidden fact
  — a refused `[P1]` on an older commit hidden behind a typo at the current one, the only
  evidence a review had ever run hidden by a drive-by comment. Precedence is the right
  shape for a VERDICT; for a REPORT, hiding a true fact is never correct.

## CI traps

9. **`gh run rerun` CANNOT clear a failure caused by a broken base.** It replays
   the ORIGINAL merge commit rather than recomputing one against current main,
   so re-running a PR whose base was broken faithfully reproduces the breakage.
   MEASURED: a re-run started 15 minutes AFTER the fix merged still failed, and
   `git merge-base --is-ancestor <fix-sha> refs/pull/<N>/merge` returned false —
   the pull request's merge ref did not contain the fix. Only a push or
   `gh pr update-branch <N>` reliably recomputes it, and both move the head.
   Closing and reopening the PR is NOT a substitute. MEASURED 2026-10-01: a
   reopen fired a new CI run that checked out a merge ref GitHub had built about
   three and a half hours earlier, on a main several merges behind. Whatever you
   try, read the job log's `HEAD is now at <merge sha>
   Merge <head> into <base>` line and confirm the base is the main you expect.
   "CI re-fired" is not evidence that it tested current main. Two consequences: do not "just
   re-run" someone's stale red, and do not tell them it will clear — it will
   not, and their next push clears it for free anyway.

10. **`gh run view --log-failed` truncates and shows only PASSED lines.** On a
    large suite it cuts around 44%, so a FAILING job reads as a clean log with
    no failure in it — the most misleading possible output, because it looks
    like an answer. It reported nothing useful on three separate attempts in one
    session. To find what actually failed, reproduce locally against a clean
    `origin/main` checkout (which is what identified it, twice), or fetch the
    raw job log rather than the CLI's rendering.

11. **Two individually-GREEN PRs can break main, and nothing warns you.** PR A
    adds a repo-wide invariant test (one that ENUMERATES modules or consumers and
    asserts a property); PR B adds a violation of it. Each is green against a
    main that lacks the other, neither diff touches the other's files, so there
    is no textual conflict, no reviewer signal, and both merge clean — then main
    goes red, and because PR CI builds the merge commit it fails EVERY open PR on
    a test unrelated to their changes. MEASURED 2026-09-08: a chokepoint test
    requiring every consumer of the shared shell parser to use the checked entry
    point, and a guard importing the unchecked one, merged an hour apart.
    This is NOT the structural collision described under the architecture-session
    rule (closing-session, "Some PRs are not a review problem") — that one is main superseding a mechanism the PR uses, and it is
    visible from the PR's own files. Here neither PR can see the other.
    The detectable signature is a new ENUMERATING invariant test landing while
    other PRs are in flight: when you merge one, re-run it against the other open
    PRs' merge commits before merging them, not just against its own branch.
    Sequencing follows from the same fact — batch merges rather than interleaving
    them with active pushes, because each merge invalidates every other PR's
    mergeability and manufactures the false "CI never ran" signal (closing-session, Pre-Merge Gate, "A CONFLICTING PR silently suppresses the whole CI suite").
