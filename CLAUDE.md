# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this is

Writing Council: a multi-agent fiction pipeline. A council of Claude-backed agents
plans, writes, reviews, and revises a short story, then exports it as a manuscript
.docx. Two entry points: a CLI script and a Flask browser UI.

## Running

```bash
python consult_the_council.py   # CLI run; story config is inline at the top of the file,
                                 # including SOURCE_STORY_PATH for a rewrite run
python server.py                # browser UI at http://127.0.0.1:5000 (or launch.bat)
python -m pytest tests -q      # Python test suite (server tests need flask installed)
npm test                        # JS test suite (static/index.html), vitest + jsdom
```

Requires `ANTHROPIC_API_KEY` in `.env` at the repo root. Runs are long (minutes) and
billed — never start a real council run just to verify code; the tests mock the council.

## Architecture

- `orchestrator.py` — `WritingCouncil.run()` drives three nested loops:
  Outer (Inner → Middle → prose-cleanup passes), Middle (4 reviewers in parallel →
  Inner), Inner (plan → write → parallel checkers → plan_revision → revise). The Inner
  checker fan-out runs Consistency + AIFailure + `EngineReviewerAgent` on every run
  (`max_workers` 3), plus Strangeness + Sensory on `NON-EARTH` (`max_workers` 5).
  The prose-cleanup pass runs Consistency + AIFailure(prose) + `VarianceReviewerAgent`
  (`max_workers` 3) on every run.
- `agents/` — one class per agent, all subclassing `agents/base_agent.py:BaseAgent`
  (shared Anthropic client; `_call_claude`, `_call_claude_with_image`, and
  `_call_claude_json`). System prompts live as module-level string constants in each
  agent file.
- **Structured outputs.** Anything Python parses comes back as a JSON schema
  (`output_config.format`, via `_call_claude_json(system, user, schema)`), not as a text
  format the prompt has to police: revision plans (`REVISION_PLAN_SCHEMA` /
  `PROSE_REVISION_SCHEMA` in `planning_agent.py`), sectionizer anchors, and the intake
  brief. A refusal raises `RefusalError` before any parse; a response cut off at
  `max_tokens` or not valid JSON raises `StructuredOutputError` rather than returning a
  partial dict (a plan truncated mid-list would silently drop the fixes after the cut).
  Prompts describe the fields and keep every judgment rule; they no longer carry
  format-protecting rules ("one line per section", "exact format", "no numbering").
  Agents that need to log or display the result also return the rendered text as
  `output`, so logs, the UI, and `replay_effort.py` are unchanged.
- Model tiers (`agents/base_agent.py`): `DEFAULT_MODEL` (`claude-sonnet-5-6`) for
  planner/writer, `FEEDBACK_MODEL` (`claude-haiku-5-5`) for reviewers,
  `INITIAL_DRAFT_MODEL` (`claude-opus-5-6`) for the first plan + first write only.
  **Thinking can't be disabled on Opus/Sonnet 5.6** — `{"type": "disabled"}` is a 400 on
  both — so `_request_params(model, max_tokens)` picks per model: Opus 5.6 at effort
  `medium`, Sonnet 5.6 adaptive at effort `low` (both set explicitly), anything else
  (Haiku 5.5, a test override) keeps thinking disabled. Haiku 5.5 has no server-side
  refusal fallback, so `_stream` re-sends a declined Haiku call to `DEFAULT_MODEL`
  (`_REFUSAL_FALLBACK`); `RefusalError` is raised only if Sonnet declines too.
  Opus 5.6 requires 30-day data retention (400 under zero data retention).
  `_call_claude(effort=...)` overrides the level (ignored on thinking-disabled models);
  only `SensoryQuotaAgent` passes one (`SENSORY_EFFORT`, `medium`). Variance and both
  `plan_revision` calls were replayed at `low` vs `medium` on identical inputs
  (`replay_effort.py`, which rebuilds any analysis call's inputs from a run log) and stay
  at `low`; Sensory at `low` miscounted a thin section as in-band. (Those replays ran on
  the 5.5 models and have not been repeated on 5.6.)
  The 5.6 models also get `THINKING_HEADROOM` (16k) on `max_tokens` — thinking counts
  toward the limit — and server-side refusal fallback (`fallbacks: "default"`, beta
  `server-side-fallback-2026-07-01`). Both call methods go through `_send`, which
  **streams** (`beta.messages.stream` → `get_final_message`): the SDK refuses non-streaming
  `max_tokens` above ~21k. `_first_text` raises `RefusalError` (with the category) on a
  refusal that survives fallback and reads blocks by type, since a response can open with
  a thinking block. `_call_claude_json` also raises `StructuredOutputError` on
  `stop_reason: "schema_enforcement_failed"`. New models need an `_EFFORT_BY_MODEL` entry or they fall back to
  disabled thinking (a 400 on any model that rejects it).
  `PlanningAgent.run`/`WriterAgent.run` take an optional
  `model` override (falls back to `self.model`); the orchestrator passes
  `INITIAL_DRAFT_MODEL` at those two initial call sites, so on an EARTH run all revisions
  stay on Sonnet. (On a `NON-EARTH` run the writer is Opus on every pass — see World tiers.)
- `ai_writing_failure_modes.md` — taxonomy the `AIFailureCheckerAgent` reviews against;
  injected into its system prompts.
- Drafts carry `<<<SECTION N>>>` markers so revisions can target sections (diff-style);
  markers are stripped once at the very end of `run()`. `plan_revision` /
  `plan_revision_prose` return `{"revision": <dict>, "output": <JSON for the log>}`
  where the dict holds `structural_operations` (MOVE/MERGE), `section_revisions` (one
  instruction per section — Python merges a section's split entries with `"; "` and
  collapses whitespace, since the old line format silently kept only the last) and
  `general_notes`; `WriterAgent.revise(revision=...)` consumes it directly. The prose
  pass's schema has only `section_revisions`, so "no moves, no general notes" is enforced
  by shape, not by prompt.
- `document_writer.py` — manuscript-format .docx export under `story_outputs/<title>/`.
- `server.py` + `static/index.html` — Flask UI. Single self-contained HTML file:
  inline CSS (dark/light via CSS custom properties on `body.light`) and inline JS.
- `logs/` — every run writes a full per-step log (`run_<timestamp>.log`).

## World tiers (`world_class.py`)

Three tiers, split on **sensory ground** — would a reader's body know this room? — not on
how many rules differ from ours. `world_class.py` holds the constants and one predicate per
capability (`wants_canon`, `wants_bible`, `wants_opus_writer`,
`wants_strangeness_reviewers`, `wants_smaller_sections`, `is_non_earth`); no call site
re-derives a tier by comparing strings. **An EARTH run is byte-for-byte the base pipeline.**

| | EARTH | SECONDARY | NON-EARTH |
|---|---|---|---|
| canon sheet | — | ✓ | ✓ |
| world bible + `revise_with_world_bible` | — | — | ✓ |
| writer on Opus after pass 1 | — | — | ✓ |
| Strangeness + Sensory reviewers | — | — | ✓ |
| more/smaller sections | — | — | ✓ |
| reviewers canon-aware (`with_canon`) | — | ✓ | ✓ |

SECONDARY is magic in a real city, alt-history, near-future Earth, a known fictional
universe whose furniture is ours. It gets its departure set written down without paying for
a sensory bible it does not need. Classifying such a world NON-EARTH (which the old binary
did — see PR #21) buys three Opus calls and two one-way "more world-surface" reviewers on
material the model already knows.

- `PlanningAgent.run` always emits `<<<WORLD_CLASS: EARTH|SECONDARY|NON-EARTH>>>` as the
  first line and, on NON-EARTH only, chunks into more/smaller sections.
  `WritingCouncil._parse_world_class(plan, override=)` reads and strips the tag; a missing
  or unreadable tag falls back to EARTH, the tier that buys nothing.
- `run(world_class=...)` overrides the planner — `"auto"` (default), `"EARTH"`,
  `"SECONDARY"`, `"NON-EARTH"`, normalized by `world_class.normalize` (raises on anything
  else). Threaded like `constraint`: server `/run` (400 on a bad tier), CLI `WORLD_CLASS`,
  and a UI select. The tag is stripped either way — the writer never sees it.
- `WorldBuilderAgent` (Opus, once) turns the plan text into a `=== CANON SHEET ===` (short
  authoritative rules) + `=== WORLD BIBLE ===` (dense sensory detail bank) — canon emitted
  first so truncation only ever costs the bible tail. `canon_only=True` (SECONDARY) uses a
  separate prompt that emits rules and explicitly refuses to write a sensory bank. Reads the
  plan (which already holds any image WORLD DEDUCTION), not raw images. Injects
  `trope_blacklist.md` like `ai_writing_failure_modes.md`.
- `PlanningAgent.revise_with_world_bible` (Opus) rewrites the plan to exploit the world
  before the first write. Returns a full plan (not a revision-plan dict).
- `WriterAgent` runs on Opus for **all** passes on NON-EARTH, with canon + bible +
  blacklist in context (`_world_block`). Reviewers get the **canon only**, never the bible.
- Two Inner-loop reviewers (Sonnet), added to the checker fan-out only on NON-EARTH
  (they raise `max_workers` from the base 3 to 5): `StrangenessReviewerAgent` (flags prose
  too Earth-tame) and `SensoryQuotaAgent` (bans abstraction hedge-nouns; holds sensory
  density inside a two-sided band and reports register repetition — see Variance).
  `EngineReviewerAgent` (see Story engine section) gains its weird-with-spine clause
  whenever a canon sheet exists: strangeness that sits on no causal beat is flagged
  `[CRAFT]` (noise), so `plan_revision` fixes it and it survives the prose-pass force-all.
- The six existing reviewers are canon-aware via `agents/world_calibration.py:with_canon`,
  which tags findings `[CRAFT]` vs `[WORLD]` and lowers authority near canon-elements —
  **PeerWriter and AIFailureChecker are exempt** (`lower_authority=False`).
  `plan_revision`/`plan_revision_prose` take `canon_aware=` (true for SECONDARY too, not
  just NON-EARTH): fix `[CRAFT]`, treat `[WORLD]` as intent (and the prose pass drops
  `[WORLD]` even under force-all). `with_canon(prompt, "")` returns the prompt unchanged —
  that identity is what keeps EARTH byte-for-byte, so existing prompt-string tests are the
  regression guard.
- Cost: a NON-EARTH run is ~3–5× an EARTH run (three Opus calls before the first write +
  Opus on every write) — a deliberate tradeoff, and the reason the classifier is told to
  reach for the tier sparingly. `run()` returns `world_class` and keeps `non_earth`
  (NON-EARTH only) for the server, CLI, and UI.

## Variance and the anti-monotony guards

Every reviewer optimizes a per-section property; nine passes of that converge on a draft
where each paragraph is defensible and the sequence reads mechanical (see PR #20).

- `agents/variance_agent.py:VarianceReviewerAgent` (DEFAULT_MODEL — counting a construction
  across a whole draft is the job) runs in `_run_prose_pass`, which always sees the full
  story; the Inner fan-out may pass only the sections the writer touched, and a repetition
  count on a subset means nothing. It reports the top-N repeated *techniques* with counts
  and section spread, quotes the three worst instances, names the ones to keep, and demands
  at least half the rest be cut or replaced. Findings reach `plan_revision_prose` as
  `variance_feedback` and are force-fixed like prose findings. **Runs on EARTH too.**
- `SensoryQuotaAgent` holds a two-sided band (`DENSITY_FLOOR`/`DENSITY_CEILING`, overridable
  per run). It was a one-way ratchet that could only ask for more; net-additive instructions
  are now forbidden at or above the floor (a swap must name what it cuts).
- Repetition findings are carved out of the `[WORLD]` bucket in `with_canon` — tic density,
  unvarying rhythm, tonal homogenization are **always `[CRAFT]`**, however well the repeated
  move fits the world. Before that carve-out the tic detector excused its own findings as
  world-consistent, and `_PROSE_BUCKET_CLAUSE` then dropped them.

## Story engine, escalation, and constraints

Craft insights from `theory-of-the-good-unique-short-story.md`, applied on **every** run
(EARTH included — these deliberately changed the base prompts):

- `PlanningAgent` emits a `STORY ENGINE` block at the top of the plan: name the *obvious*
  engine the premise reaches for, then the *chosen* one (mood / voice / situation / structure
  / language / constraint / document-form / plot-character), biased toward a non-default power
  source. Each section also carries a "How it escalates" field — the one term (stake, option,
  alliance, want) that beat changes from the previous. `WriterAgent` treats the declared
  engine as binding.
- `EngineReviewerAgent` (`agents/engine_agent.py`, `FEEDBACK_MODEL`) is the Inner-loop reviewer
  for both: engine adherence and causality/escalation (does beat N cause N+1; does exposition
  ascend to rising action). Canon-aware via `with_canon` whenever a canon sheet exists.
- `constraint` is an optional hard formal rule threaded like `style` end-to-end (`run` param →
  `PlanningAgent.run` → `WriterAgent.run`/`revise` via a `_constraint_block`, plus server, CLI,
  and browser UI). The planner translates it into checkable rules; the writer obeys it on every
  pass. Countable constraints (exact word count, forbidden words) are verified deterministically
  in `constraints.py:check_constraint` and returned as `constraint_check` (surfaced by `/run`,
  the CLI, and the UI). Non-countable constraints (document-form, second-person) lean on the
  engine reviewer.

## Length (`plan_length.py`)

Same policy as `constraints.py`: anything countable is counted in Python, not trusted to a
model. One run produced a plan headed `Total: 14,589 words across 20 sections` that then
enumerated **8 sections budgeted at 6,050 words**; the writer hit that plan to within 2.6%
and the story came out 44% short. Nothing between the two counted.

- `check_plan_length(plan, target_length, tolerance=0.15)` → `declared` / `target` / `ratio`
  / `sections` / `passed`, or **`None` when there is nothing to judge** (no parseable target,
  or a plan with no budgets) — so an unrecognised target behaves exactly as it did before.
  Budget parsing prefers explicit `Budget: N words` and `standard | N words` entries and
  falls back to `~Nw` half-budgets only when none are found: both notations appeared in the
  failing run and summing them would double-count. Lines containing `total` are skipped, or
  the header line the plan contradicts would be counted as a section budget and mask the bug.
- `WritingCouncil._enforce_plan_length` runs it in `_run_inner` right before the initial
  write — after any `revise_with_world_bible`, since that Opus rewrite is the plan the writer
  actually receives and it carried the bad arithmetic forward verbatim. On a miss it calls
  `PlanningAgent.fix_plan_length` (Opus, `PLAN_FIX_MAX_TOKENS` 16000 — the corrected plan is
  *longer*, which the 8192 default would truncate) with the exact counts in the prompt.
  **One retry, accepted whatever it returns**: a second miss is rarer than a re-plan loop is
  expensive. A plan that adds up costs no extra call. Skipped on the revise path, where the
  plan describes an existing draft whose length is the draft's, not the target's.
- `target_length` now reaches `WriterAgent.run`/`revise` via a `_length_block` (rendered only
  when non-empty, like `_constraint_block`). The writer previously knew the target only
  through the plan's budgets, so when those were wrong nothing on the write side could notice.

## Images

The planner can deduce world rules from reference images (WORLD DEDUCTION section).
The image parameter is a path/URL string **or a list of them**, accepted end-to-end:
`WritingCouncil.run(image=...)` → `PlanningAgent.run(image=...)` →
`BaseAgent._call_claude_with_image(images=...)` (one image block per entry).

Browser flow: photos are held client-side (`uploadedPhotos` array) with a thumbnail
strip — per-photo X button and remove-all; removed photos are excluded from the payload.
`POST /run` accepts `image_files: [{data: <dataURI>, filename}]`, writes one temp file
per photo, and deletes them all after the run. Legacy single `image_file`/`image_url`
fields still work.

## Story intake and rewrite

`WritingCouncil.run(source_story=...)` rewrites an uploaded `.txt`/`.md`/`.docx` story
instead of writing one from `idea`. `rewrite_mode` picks one of two paths:

- **reimagine** (default) — `_run_inner`'s initial branch runs as normal, but
  `PlanningAgent.run` gets the intake `brief` (and `rewrite_notes`) alongside `idea`;
  the original prose itself never reaches the writer.
- **revise** — `_run_revise_setup` plans the existing story (`plan_existing=True`),
  classifies it, world-builds if the tier calls for it, and sectionizes it;
  `_run_inner(seeded=True, ...)` then skips the plan and initial-write calls and starts straight at the checker
  fan-out, so the uploaded draft is the first draft the review/revise loops see.

- `agents/intake_agent.py:IntakeAgent` (DEFAULT_MODEL) digests the source text into a
  schema-constrained brief (`BRIEF_SCHEMA`: title, world-class guess + reason, genre,
  setting, world rules, characters, plot, structure, intent, length, synopsis — so no
  field can go missing). `run()` returns `fields` (keyed by `BRIEF_FIELDS`, which
  `_merge_brief` reads) and `output`, the same `=== STORY BRIEF ===` block rendered by
  `render_brief` for the planner, UI, and CLI. Its `WORLD_CLASS_GUESS` is an enum of the
  three tiers and advisory only —
  `PlanningAgent` remains the sole authority for the `<<<WORLD_CLASS>>>` tag that trips
  the tier, on both rewrite paths.
- The whole brief text reaches `PlanningAgent` (as `brief`, plus `source_story` and
  `PLAN_EXISTING_ADDENDUM` on revise) so it can plan off everything the intake noticed.
  `WritingCouncil._merge_brief`, by contrast, only backfills unset **craft params** —
  `idea`, `world_rules`, `framework`, `target_length`, `title` — a non-empty user value
  always wins over the brief. `target_audience`, `style`, and `constraint` have no brief
  fallback; the user owns them outright.
- On revise, `PLAN_EXISTING_ADDENDUM` overrides `CLASSIFY_ADDENDUM`'s NON-EARTH
  "more, smaller sections" rule: section count must follow the draft's own scene
  structure, or `agents/sectionizer_agent.py` can't map planned sections onto it.
  `SectionizerAgent` (FEEDBACK_MODEL) returns one anchor phrase per section as a JSON
  array (`ANCHORS_SCHEMA`); Python
  (`insert_markers`) inserts the `<<<SECTION N>>>` markers deterministically — the
  prose is never re-emitted by the model, so it can't mutate. `fallback_sectionize`
  groups the draft by scene-break glyphs or blank lines if the anchors don't fit the
  draft cleanly.
- A NON-EARTH revise run still runs `WorldBuilderAgent` for canon/bible, but
  `PlanningAgent.revise_with_world_bible` is deliberately skipped — it rewrites the plan
  to exploit the world, which would pull the plan away from the draft it has to describe.
- `story_intake.py:load_story_text` reads the file and has no policy of its own: it
  doesn't strip manuscript front matter (the intake prompt is told to ignore it) and
  doesn't enforce a length cap. `MAX_SOURCE_WORDS` (110,000 words) is enforced in
  `WritingCouncil.run` and raises; `REVISE_WARN_WORDS` (20,000 words) only warns, since
  revise re-sends the full draft to the writer and every checker on each pass.
- A title inherited from the original — the brief's `TITLE`, else the uploaded filename
  stem — advances its version marker via `story_intake.bump_title_version`, since a
  rewrite is a new version of what it came from: `The Sforzato` → `The Sforzato v2`,
  `v2` → `v3`, `v2.3` → `v3.0` (dotted: lower components zeroed), `sforzato_v2_3` →
  `sforzato_v3` (underscored: lower components dropped). Only the highest-placed
  component advances. A marker must be `v`-prefixed, so `Blade Runner 2049` is treated
  as a title, not a version. A user-typed title is used verbatim — no bump.
- `run()` returns `intake_brief`, `rewrite_mode`, and the resolved `title` and
  `target_length` (post-merge) alongside the usual
  `story`/`world_class`/`non_earth`/`planning_details`.
- `server.py`'s `/run` accepts `story_file` (uploaded, written to a temp path and cleaned
  up after the run) or `story_text` (pasted), plus `rewrite_mode`/`rewrite_notes`.
  `static/index.html` adds an upload control, mode radios, a notes box, and blanks
  target length/audience on upload (with a restore control) since a rewrite run can take
  those from the brief.

## Conventions

- Tests characterize behavior with mocked LLM calls (`unittest.mock.patch`); server
  tests patch `server.WritingCouncil`. No real API calls in tests.
- Prompt edits are the product: writer/checker/planner system prompts encode hard-won
  style rules (em-dash rationing, tic-density reporting, forced prose-fix passes).
  Change wording deliberately and keep the escaped-newline string style.
- Branch model: `feature/*` branches; PRs have historically targeted the branch they
  build on (check `origin/HEAD` before assuming `master`).
