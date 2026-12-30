# One-tap shot verdict: implementation plan

> For the implementer: do one task at a time, in order, one commit each, tests first. Tick each box when done.

**Goal:** after each shot the app asks one question, "Better, same or worse than the
last one?", and one tap saves the answer. The answers replace guesswork about which
shots were good, and they are the data a separate learner needs later.

- The newest shot's card opens with the shot it is compared to ("yesterday 09:12,
  36 g in 26 s") and three buttons: Better, Same, Worse.
- One tap saves. The same button again clears it; another one changes it.
- The grind box is already filled with last time's number.
- Stars, notes, yield and profile are still there, under "More".

**In scope:** two fixes the answers depend on, the question, a record of what changed
between two shots, and an export.
**Not in scope:** any learning in this repo (the learner is a separate project, don't
build it), any new way to send something to the machine, new dependencies, verdicts
for shots recorded before this.

## Constraints

- Never use the real machine: test against `tests/mock_gaggiuino.py`. Don't touch the
  live copy or its service.
- Every new field is optional. A shot without it behaves as "not answered".
- The repo is public: no recorded shots, real bean names or addresses in tests, docs
  or screenshots.
- `tests/run_all.py` must pass after every task (242 tests at the start).

## Fit with the automatic grind check (merged)

- `curve_check` keeps deciding fast/slow for stepped profiles. The new duration limit
  in task 1 only applies where it returns `None`.
- The "you liked this one" rule applies to every profile, stepped ones too: a shot
  rated 4 or 5 with no complaint never gets advice to change something.
- The old "Diagnose" button is now "Save & update". Shots are diagnosed when saved,
  so `verdictBlock` and the curve stay visible, outside "More".

## Tasks

### 0. Make each test file runnable on its own
- [x] Move the `__main__` block to the end of `test_offline.py`, `test_engine.py` and
  `test_diagnose.py`; tests written below it are skipped when the file runs directly.

### 1. Stop advising changes to a good shot
Files: `diagnose.py`, `calibrate.py`, `tests/test_diagnose.py`, `tests/test_offline.py`

The fast limit is compared with the time since the first drop, not the length of the
shot, so a normal 27 s shot is called fast.

- [x] `_is_fast`: compare `FALLBACK_FAST_SECONDS` with `facts["durationSeconds"]`.
  Leave `_is_slow` and `_clock` alone. Docstring: a shot that soaks 14 s and then
  gushes for 10 s is no longer called fast; missing that one beats wrong advice on a
  normal shot.
- [x] `calibrate._diagnose_thresholds`: compute the fast limit from total durations
  too (the slow one stays on extraction time), and fix the "extracted in" wording for it.
- [x] `diagnose()`, just before the fast/slow check: rating 4 or 5 and notes with none
  of sour, bitter, astringent, thin, flat returns no change, "You liked this one, so
  keep everything where it is." Flagged, no-weight, stale and channeling checks still
  come first.
- [x] Tests, on Londinium with 40 g out:

| Shot | Expected |
|---|---|
| 27 s, first drop 8 s, no notes | no grind advice |
| 27 s, rated 5, "sweet and balanced" | keep everything |
| 26 s, rated 5, "sour" | raise the temperature |
| 17 s, first drop 3 s, no notes | grind finer |
| 17 s, first drop 3 s, rated 5, "sweet" | keep everything |

  Plus: a stepped profile whose curve says finer, rated 5 and "sweet": keep everything.

### 2. Recommend only what there is evidence for
Files: `shots.py`, `engine.py`, `tests/test_engine.py`, `tests/test_offline.py`, `tests/test_integration.py`

- [x] Pure function `shots.best_known(records, plausible) -> dict | None`, returned by
  `engine._usable_shot`. `plausible` is the engine's existing 12-90 s check. Pass the
  shots from every id in `_shot_lookup_ids`.

Eligible: has a profile name, no blocking anomaly, plausible duration, not rated 1 or
2. Oldest first, starting with no best:

1. Verdict "worse" and no best yet: the shot it was compared to becomes best, if
   eligible, even when the worse shot itself isn't.
2. Rated 4 or 5: becomes best, unless the current best has a higher rating.
3. Verdict "better": becomes best if there is none yet, or if it was compared to the
   current best.
4. Anything else ("same", 3 stars, no answer) changes nothing.

- [x] With no best shot the rules choose, as for a new bean. The explanation says which case:
  - best found: why it counts ("you rated it 5/5" / "you said it beat the shot before";
    for rule 1, that the next shot was worse).
  - shots but no best: "You've pulled this coffee N times but haven't said which was
    good, so this comes from the rules."
  - the rules pick a profile whose latest shot on this bean was rated 1-2 or "worse":
    say so, and that the grind may be the cause. Don't change the pick. Compare with
    `machine.structural_key`, as `preview._shot_history` does.
- [x] Give the shot a rating of 4 in `test_logged_shot_is_reused_but_a_broken_one_is_not`,
  `test_engine_will_not_learn_from_a_flagged_shot` and
  `test_pushing_from_the_web_page_end_to_end`, keeping the rest of what they check. The
  second now expects the earlier good shot after a later flagged one, not nothing.
- [x] Tests: one per rule, "5 stars then 1 star returns the 5-star shot", "better than a
  shot that wasn't the best changes nothing", and the three explanations.

### 3. Record the settings each shot ran on
Files: `capture.py`, `tests/test_poller.py`, `tests/test_integration.py`

Pushing a profile again overwrites it under the same name, so an older shot's dose and
target are lost. Save them when the shot starts.

- [x] `Watcher._start_meta`: look the profile up by name with `machine.resolve_profile`
  and its raw copy with `load_raw_profile` (local files only; the raw loader needs the
  real library, not "machine"). Add `settings` to the saved shot:
  `{"profileKey", "targetYieldGrams", "doseGrams"}`. `profileKey` is the first 12
  characters of the SHA-256 of `machine.structural_key(normalized profile)`.
- [x] Unknown values are `null`, never a guess. A failed lookup is logged and the shot
  is recorded anyway.
- [x] Tests: a simulated shot after a push carries the pushed dose and yield; an unknown
  profile gives nulls; a lookup that raises still saves the shot.

### 4. Save the answer
Files: `shots.py`, `web.py`, `tests/test_offline.py`, `tests/test_integration.py`

| New field on a shot | Meaning |
|---|---|
| `verdict` | "better", "same" or "worse" |
| `comparedTo` | timestamp of the compared shot, fixed when the answer is given |
| `grindSource` | "typed", or "carried" when the pre-filled number was left alone |

- [x] `shots.previous_shot(records, shot)`: newest earlier shot of the same bean with no
  blocking anomaly, at most 14 days older. Unassigned shots have none.
- [x] `recent_summaries` adds the new fields and a `previous` object: timestamp,
  duration, yield, grind, and whether its diagnosis said to change the grind.
- [x] `POST /api/shots/verdict` with `{timestamp, verdict, comparedTo, grindSetting,
  grindSource}`. A null verdict clears `verdict` and `comparedTo`.
- [x] The server works out the previous shot itself. If it differs from the `comparedTo`
  sent: 409, "A newer shot came in. Check which one you're comparing.", save nothing.
- [x] Unknown `verdict` or `grindSource` value: 400. Unknown shot: 404. Nothing to
  compare with: 400. Clearing always works on a known shot.
- [x] A missing `grindSource` leaves the saved one alone, so changing an answer doesn't
  relabel a typed number. `/api/shots/rate` accepts the same optional field, because
  the pre-filled box is saved from there too. An empty grind clears both.
- [x] Uses the normal `do_POST` path (`web.refusal()`), and counts as activity for the
  power timer like the other shot commands.
- [x] Tests: save, change, clear; each error; a request from another website is refused;
  old shots without the fields still load.

### 5. Ask the question
File: `web.py`

- [x] `rateBlock`: compared shot and three buttons first, then the grind box. Stars,
  notes, yield, profile and "Save & update" go under a "More" toggle, open if the shot
  already has a rating or notes.
- [x] No previous shot: "No recent shot of this coffee to compare with. Next time I'll ask how it compares."
  Unassigned: "Assign this shot to a coffee to compare it."
- [x] Pre-fill the grind box from the previous shot, labelled "same as last time". If the
  previous diagnosis said to change the grind, leave it empty with the placeholder
  "was 12 — now?", so an old number isn't saved by accident.
- [x] Buttons at least 44 px high, show the saved choice, use `aria-pressed`.
- [x] Add the new fields to the signature in `renderShots`, and blur the button after
  saving: that function skips redrawing while anything in the card has focus.
- [x] Check in a browser at phone width against the mock: two shots, tap, reload, change,
  clear. `/_sim/brew` shots are too short to be kept, so seed with `shots.save_shot`.

### 6. Export the comparisons
Files: `shots.py`, `cli.py`, `tests/test_offline.py`

- [x] `shots.changed(shot, previous)` returns `{"changed": [{"what", "from", "to"}],
  "unknown": [...]}` for grind, temperature, dose, target yield and profile. A value
  missing on either side is unknown, not unchanged.
- [x] `recommend export-verdicts [--out FILE]` writes JSON, by default to
  `data/state/verdicts.json` (git-ignored). Each pair: bean id, roast level, both shots'
  settings and results, the verdict, the output of `changed`. No curves.
- [x] It prints four counts: could be answered, answered, usable, beans covered. Only
  shots with `settings` count. Usable: answered, grind known on both sides, and at least
  one known change.
- [x] Tests: a missing grind is unknown; counts are right on a mixed log and an empty
  one; the command sends nothing to the machine.

### 7. Update the docs
- [x] `README.md` (diagnosing a shot, the history rule in "How the recommendation
  works", the export command), `docs/SPEC.md` 3.0, 3.1 and 5, the storage part of
  `docs/DESIGN.md`, docstrings of changed modules. Leave `docs/case-study.md` alone.

## Done when

- All tests pass, with the three changed tests explained in the pull request.
- On a phone-width screen a new shot is answered with one tap, and it survives a reload.
- An unrated shot no longer changes the recommendation, and a shot rated 5 with no
  complaint never gets advice to change something.
- The export runs on an empty log, an old log and a new one.
