# Inbox evaluation evidence and reuse

The inbox composes `src/genesis/identity/INBOX_EVALUATE.md`, the complete
`evaluate` and `user_evaluate` skills, and its precedence footer. The inbox
template controls output shape; the embedded skills supply the analysis.
Standalone evaluations use their skill's template. Slash commands remain
pointers to those skills.

Evaluate the distinctive mechanism before choosing a disposition. Compare it
with the current Genesis implementation, including quality and failure handling,
rather than treating a shared category as equivalence. Consider direct use,
integration and separable upstream components before rebuilding. A foreign
runtime affects integration cost; legitimate privacy, license, architectural-core
and equivalence constraints still justify non-adoption.

Both evaluator templates request `why_not_adopt` for ADAPT: the reusable option
considered and evidence for choosing adaptation over direct integration, with
uncertainty and search limits preserved. The existing Recommendation parser
retains the full trimmed nonempty string. Missing, blank, null or nonstring
values become `None`; ADAPT then emits a generic warning without rejecting the
recommendation or changing routing, approvals or capability-build ownership.
The optional field is appended after `classification`, preserving the original
positional constructor prefix. Other actions may retain it without requiring it.
This records an explanation; it does not validate the decision or establish a
measured improvement in model judgment. Existing evaluations remain usable.

Each evaluated item includes a concise `### Evidence` section after its
recommendation and before comparison/lenses. It records a source claim and short
quote from acquired text, or an acquisition limitation; the relevant current
Genesis mechanism or specific user evidence; and labelled inference/unknowns.
Quoted source headings use Markdown quote prefixes. Dedicated `**Source:**`
fields and existing Recommendation YAML fields remain required as before.

This is a model-reported record, not mechanically verified source grounding.
A fetch attempt, available text, a matching quotation and a sound interpretation
are different claims. Missing content must remain unknown. The Evidence record
added no acquisition gate, parser, model stage or provider setting; the second
opinion below is a separate model stage.

Saving an item establishes attention rather than agreement, priority or a user
preference. The evaluator must keep explicit facts, inference and unknowns
distinct. `user_signal` observations require explicit user evidence. When wired
and enabled, the existing asynchronous memory extractor reads the curated output;
it may fail or find nothing durable. The extractor is unchanged by this delivery.
Bounded prompt experiments did not fully preserve uncertainty: an unsupported
claim or comparison could still reach the isolated store. A separate extraction
design is needed before claiming that durable memories retain these distinctions.
Existing confidence handling, dedup, external-untrusted provenance and the kill
switch remain unchanged. Source overlap compares extraction with the evaluation
text, not the original source, and does not verify the truth of a stored claim.

Under a capability-build bracket, `action: BUILD` remains the contract. A
`build` verdict needs a real allowed repository artifact and all five nonempty
`build_spec` lists. An existing CLI plus a necessary skill/integration can meet
that contract. A pure operator install, config/scripts/install-home change, or
empty diff cannot complete through the PR build lane: use `needs_discussion`
and name the adoption/access decision. Do not fabricate an adapter, infer host
installation permission or rebuild the tool to satisfy the lane. Cognitive-core
work remains a `dont_build` scope refusal. Ordinary evaluations retain
ADOPT/ADAPT/WATCH/IGNORE and the existing personal action vocabulary.

Prompt compliance needs behavioral qualification in addition to contract tests.
Frozen OLD/NEW comparisons should keep model, effort and supplied evidence
identical, inspect every output, and treat infrastructure/model mismatches as
inconclusive. Reasoning-only snapshots do not certify live source acquisition.
Any future memory-extraction change needs separate qualification through
`9_fact_extraction`; improving evaluator output alone does not qualify extraction.
Controlled scan/response/consumer/baseline tests establish downstream compatibility;
they do not substitute for either model comparison.

The bounded synthetic comparison demonstrated the install-only BUILD discussion
boundary, while both prompt versions still produced some unsupported traction
scores. That is evidence for a narrow improvement, not general source fidelity
or reliable memory extraction.

## Second opinion

An evaluation that passes its URL checks gets a second, independent
recommendation (#2802), rendered by the monitor as a `### Second opinion`
section at the end of the response file. A second model (the
`inbox_second_opinion` routing call site: Gemini Helium at medium thinking, then
gpt-oss-120b on Groq at low reasoning effort, whose free daily budget other call
sites share, with NVIDIA's Nemotron Ultra between them where an install's routing
overlay adds it; API only, never paid) reads the
item's source pages through the `web_fetch` path, the owner's note, and the
evaluation's facts: the primer, `### Evidence`, and the overlap table without
its Gap column. The Gap column is found by its header, so the other columns go
under whatever names the evaluator gave them; a section that does not hold one table with four
columns, exactly one header starting "Gap" and rows as wide as the header is
not sent, and the prompt says so. It never sees the evaluator's
Summary, Recommendation, Gap column, synthesis line or lenses, nor USER.md,
USER_KNOWLEDGE.md or memory. Opus's Evidence is sent as written, including
any owner context it cites. Every URL in the note is fetched, in batches of at
most five, until a 150-second fetch budget runs out; a URL not reached is
listed by its position. Several URLs at once go through web_fetch's batch
path, which needs `API_KEY_TINYFISH`; a single URL takes the full fallback
chain, and so does each page a batch did not read, retried one at a time
inside the same budget. A page whose own fetch failed but whose video captions
were read is sent as those captions, and its line in the section reads
"read (video captions only; page HTTP 403)"; a batch page read that way is
still retried alone, and the full page wins. The error text a fetch result
carries for a page or its video goes to the second model as a labelled line,
through the same scrub, apart from the page, so an error line the scrub
withholds does not cost the page; a page's error lines are clipped together
at 20,000 characters like its text. The response file shows only the fixed
wording. A URL at a private address is fetched like any
other; its address is redacted and its text is scrubbed like any page. The prompt passes the shared egress scrub (`genesis.security.egress_scrub`)
in its redact-only form: the transcript scrubber's credential redaction is
applied to the text as written, without the 64-bracket JSON budget that
withheld ordinary markdown (`genesis.security.prose_scrub`), plus three
rules decoding would otherwise supply: a member or assignment whose key names
a credential (quoted, a code key, or an `UPPER_CASE` name) loses its value to
the end of the line, and on until any brackets it opened close, the same rule
the shared policy uses for its own quoted keys; signature and token values in
URLs; and credential assignments in code samples (`api_key="..."`); then the
final scans. It runs on the note and facts together
(withheld means no second opinion), then on each page alone (a withheld page is
left out and named). A setup line such as `export OPENAI_API_KEY="..."` goes out
with its value cut. Text whose escaped line breaks would reveal a credential
once decoded is withheld. The shared scrubber still misses some shapes
(standalone JWTs, non-English password labels, keys its vocabulary does not
name, and values that sit on later lines: a YAML block value under `key: |` or
`key: >`, a value continued on an indented next line, a list-item key whose
value is such a block, and a credential more than 256 lines into a structure),
tracked in
#6028. A value from the install's secrets file is cut wherever it appears,
whatever its layout, when it is at least 16 characters long and its variable
name marks it as a secret (or it is a URL carrying credentials); a shorter
stored secret is not matched by value and is cut only by the label rules
above.

**What turning it on sends, and where.** It is on by default. Each completed
evaluation sends the owner's note, the evaluation's facts and the fetched pages,
after the scrub above, to the `inbox_second_opinion` call site: Google Gemini on
the configured API key, or, when Gemini fails, Groq (and NVIDIA's API catalog
where an overlay adds it). On Google's free tier Google may use requests to
improve its products, and NVIDIA's free trial terms let NVIDIA use inputs to
improve its models; Groq's published data policy (checked 2026-12-31) keeps no inputs by default. Set `second_opinion_enabled: false` in the
inbox config, or point the call site at other providers, to change that.

**Which model answered.** The section names the route and the model that wrote
it, and each pass emits one `second_opinion.pass` inbox event (route, model and
outcome: "answered" or the reason there is no answer), so the split between
Helium and its backups can be counted. The first model's attempt gets the
pass's remaining time less 40 s (but at least 30 s); the backups keep the rest.

Only the response file carries the section. The URL checks, follow-ups, the
build lane, the baseline, triage and memory extraction read the evaluation
alone, so the second model's wording cannot trigger a retry, hide an uncovered
URL or create a follow-up.

**When the two recommendations differ.** The file starts with one line,
"Split verdict: <evaluation model> <X>, <second model> <Y>" (with several
items, one line per differing item, "Split verdict (item N): ...", where N
counts the evaluation's recommendations in order), then the evaluation
unchanged. `<evaluation model>` is the model the evaluation ran on: the
inbox's `model` setting, or the fallback model when the setting is not one the
monitor can use;
`<second model>` is the model id the routing configuration gives the provider
that answered (the section's `Model:` line can show a different name: the one
the provider reports serving). A name that is not 1 to 64 letters, digits or
`._:-` is shown as "the evaluation" or "the second model" instead.
A capability-build item is never compared. An item whose own action is not a
word of its list is compared too, shown as "(unlisted action)"; its text never
reaches the line or a follow-up. Follow-up creation takes only the
second model's recommendation word, never its text: the follow-up the
evaluation creates for that item ends its reason with "<second model>
recommends <Y>.", and when the evaluation would leave the item without a
visible row (IGNORE or potential_skip, or WATCH and bookmark, whose rows are
tabled) while the second model recommends adopt, adapt or explore, one
low-priority, unpinned follow-up is created: "[SPLIT] <title>: <second model>
recommends <Y>, <evaluation model> <X>. Both are in <response file>." It is
created once per page and recommendation, whatever the model names (the page
is named by the item's Source URL, or by its title when it has none, so two
pages with one title get a row each), and only when the response file was
written and shows the second opinion.

The section's model-written strings are written as quoted lines with
backticks removed and asterisks escaped, and the section is checked against the
recommendation parser and the Source-field reader; a section that would change
either is replaced by "not available (render check)". Every failure (an
outbound-scan hold, an egress scrub that could not load, every provider
failing, the five-minute bound, an
unparseable answer, a recommendation outside the item's vocabulary) is a
labelled "not available (<reason>)", and the item completes. An item with no
parsed recommendation gets no section. `second_opinion_enabled: false` in the
inbox config writes the evaluation alone, as before.

The section is a second model's report, not verification: it can be wrong in
the same ways the evaluation can, and it cannot check claims about Genesis.
