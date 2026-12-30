# Automatic grind check: implementation plan

> For the implementer: do one task at a time, tests first. Tick each box when done.

**Goal:** after every saved shot, with no button or setting, the app compares the
recorded curve with the profile's targets and says finer, coarser, leave it, or
"can't tell", with the reason and the graph.

**Approach:** measure the final ramp in `diagnose.py`, run the existing
`diagnose()` when a shot is saved, and show the result already on the shot card.
No new dependency, page, setting or machine write.

## Constraints

- A failed diagnosis must never lose or delay a shot.
- Channeling never gets a grind verdict. One change at a time.
- A graph can't taste: with no tasting note, "leave it" is low confidence.
- Never compare shots with each other: the active coffee may be out of date.
- Nothing is sent to the machine. Tests use synthetic traces and the mock machine.
- The repo is public: no recorded shots or bean names in tests or docs.

## The rule

Applies to a *stepped* profile: the flow/pressure phases after the last bloom hold
more than one distinct (type, target) and the last one is flow. `commanded` is
that last target. Single-rate and pressure-ending profiles keep today's rules.

- `end`: last sample where `water` rose by more than 0.05 ml. Never use the
  column's maximum: it can open with the previous shot's total.
- `ramp start`: last sample before `end`, after first drop, with
  `targetFlow <= commanded / 2`. It only counts if `targetFlow` was above that at
  an earlier sample: fills ease up from near zero.
- `limit`: `targetPressure` at `end`. In a flow phase it is a cap, not a goal.
- **Coarser:** pressure at `end` >= limit - 0.5 bar and mean pump flow over the
  last second < 0.6 x commanded. Doesn't need a ramp start, but that second needs
  a recorded `targetFlow`, all of it > commanded / 2 (not still in the soak).
- **Finer:** pressure at `end` < limit / 2 and at least 50% of the yield was in the
  cup at ramp start. Both are required. The share is of the typed yield or the
  last weight reading, whichever is larger.
- **Can't tell:** water or targets missing, no ramp start, or under 3 s of ramp
  (unless the coarser rule matched). No grind verdict, and the reason is given.
- **Leave it:** anything else.

Tried read-only on the recorded shots: the false "coarser" goes away on this kind
of profile and no shot is called choked. The limits (50%, half the cap) come from
a handful of unrated shots, so they are named constants with that caveat.

## Tasks

### 1. Correct verdict (`diagnose.py`, `calibrate.py`, `tests/test_diagnose.py`)

Produces `curve_check(trace, profile, yield_g) -> dict | None`: `None` when the
profile isn't stepped, otherwise `{"verdict": "finer"|"coarser"|"leave"|"unknown",
"evidence": [str], "pressureAtEnd", "limitBar", "cupShareAtRamp", "pumpFlow"}`.
`summarize()` returns it as `facts["curve"]`.

- [x] Failing tests with a synthetic three-phase trace (fill 5, soak 1, ramp 3.5):
  tracked shot gives `change is None`; loose shot gives `grind_finer`; pinned at
  the cap with pump at 1.5 ml/s gives `grind_coarser`; only one finer signal gives
  `None`; no `water` gives `None` and says it couldn't compare; opening `water`
  left over from the previous shot doesn't change the result; `None` gaps in the
  targets don't raise; channeling on a loose curve still gives `distribution`.
- [x] `_is_fast` / `_is_slow` use `facts["curve"]` when present, instead of average
  flow. Keep the "under 70% of target yield after 25 s" slow rule.
- [x] Add the curve evidence to the result. With no taste note, say "Leave the
  grind where it is" for `leave` and "Can't judge the grind" for `unknown`.
- [x] `calibrate._diagnose_thresholds` skips stepped shots for the two flow ratios,
  since their average includes the soak. Test it.
- [x] `tests/run_all.py` passes. Commit.

### 2. Run it on every saved shot (`diagnose.py`, `capture.py`, `card.py`, `web.py`, `cli.py`)

Produces `for_shot(data_dir, shot) -> dict` (looks up profile, earlier shots and
coffee, then calls `diagnose()`) and `stored(result) -> dict` (the saved part).
They replace the copies in `web._handle_shot_rate` and `cli`'s diagnose command.

- [x] Failing tests: a shot captured from the mock machine is saved with a
  `diagnosis`; if `for_shot` raises, the shot is still saved without one and the
  error is logged; a card import gets one too; rating a shot replaces it.
- [x] Attach the diagnosis before `save_shot` in `Watcher._save_pending` and
  `card.save_new`, so it is one write.
- [x] `_finer_streak` ignores shots with no rating, notes or grind setting.
  Otherwise three automatic "finer" verdicts nobody acted on would trigger
  "stop going finer". Test it.
- [x] Suite passes. Commit.

### 3. Show it (`web.py`)

- [x] The newest shot's card opens its curve by itself. Older shots keep the
  button. The 2-second refresh must not refetch or close it.
- [x] Label dashed pressure "target / limit bar".
- [x] Rename the "Diagnose" button "Save & update", since the verdict is already there.
- [x] Check in a browser against `tests/mock_gaggiuino.py`: pull a simulated shot and
  see verdict and both curves with no click. Commit.

### 4. Docs and PR

- [x] Update the `diagnose.py` docstring, `docs/SPEC.md` 3.0 and `docs/DESIGN.md`.
- [ ] Code review, fix findings, open the PR.

After merge: pull main in the live checkout and restart the service. The live app
is also behind main, so that restart brings in the December fixes too.

## Not included

- Verdicts for shots already recorded; pressing the button on one still works.
- A finer/leave verdict where a pressure phase leads into the final flow phase.
  Those get "can't tell" unless choked.
- Notifications, and detecting that the active coffee is out of date.
