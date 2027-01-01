# One-tap push, and the machine follows the coffee you choose

> Asked for by Eshed on 1 Jan 2027 after the first live test. Built with /ponytail (smallest
> working diff). One task at a time, tests first, one commit each. Tick boxes when done.

**What was wrong**

- "Push 92° → 91°" opened the sheet with empty dose and yield boxes, which looked required.
  Left empty, the library profile's own numbers would go out silently (Londinium: 20 g).
  For a yield fix the temperature box was empty too, and the library's can differ from what
  the shot ran on (Zer0: 95 in the library, 93 on the machine).
- "I'm brewing this" and the coffee picker only decide where shots are filed. The machine
  stays on whatever profile it had.

## Constraints

- Nothing new or changed reaches the machine without the preview and "Confirm push".
- Choosing a coffee may only *select* a profile that is already on the machine. Eshed asked
  for this to happen without a second tap. Never during a shot.
- Tests use `tests/mock_gaggiuino.py` only. `tests/run_all.py` passes after every task.

### 1. The push sheet needs no typing
Files: `web.py`, `shots.py`, `tests/test_offline.py`

- [x] `shot_summary` includes `settings`.
- [x] `applyFix` always sends all three numbers, changing one thing only:
  temperature = suggested, else the shot's `targetTemperatureC`;
  yield = suggested, else `settings.targetYieldGrams`, else the weighed `yieldGrams`, else
  `finalWeightGrams`, rounded to 1 g; dose = the bean's `preferredDoseGrams`, else 18
  (`engine.DEFAULT_DOSE_GRAMS`; say so in a comment).
- [x] The sheet shows the three numbers as text ("91 °C, was 92", "18 g in", "40 g out"), then
  what will happen, the changes, the bounds line, and a full-width "Confirm push" with
  Cancel. The three boxes move into a closed "Change the numbers" fold, which opens by
  itself when a number is missing or out of range. "Remember these for this bean" stays
  visible. This is the same sheet for every push.

### 2. Choosing a coffee switches the machine
Files: `machine.py`, `web.py`, `tests/test_integration.py`, `tests/test_offline.py`,
`tests/mock_gaggiuino.py` (only if its status lacks `profileId`)

- [x] `machine.select_for_bean(host, data_dir, bean_name, source="", name="") -> dict` returns
  `{"status", "message"}`:
  - `family_on_machine(host, bean_name)`. With a profile `name`, pick the newest member with the
    same `structural_key` as its raw copy; without one, the selected member, else the newest.
  - none: `needsPush`, "'X' isn't on the machine yet."
  - already selected: `selected`, no POST.
  - a shot is running (`brewActive` or `brewSwitchState` in a fresh status read): `busy`,
    "A shot is running, so the machine wasn't switched."
  - else POST `/api/profile-select/<id>`, then read the status until `profileId` matches (up to
    3 reads, 1 s apart): `selected`, "The machine is now on 'X'." If it never matches:
    `failed`, "The machine didn't confirm the switch. Check its screen."
  - machine off or unreachable: `offline`, "The machine isn't answering, so it wasn't switched.
    Choose the coffee again when it's on." A cached profile list must not count as an answer.
- [x] `POST /api/active-coffee` saves the active coffee first, as now, then calls it with
  `profile_name_for(name, roaster)` from the saved record, and adds its result as `machine`.
  A switch that fails never undoes or blocks the filing. Clearing the coffee sends nothing.
- [x] Page: the result shows as a status line on Today's coffee card ("Switching the
  machine…" while waiting). On `needsPush` from "I'm brewing this" (library or generated),
  the push sheet opens with the recommended numbers, ready for one "Confirm push". From the
  picker the line adds "Open it in Coffees and tap Push."
- [x] Add `select_for_bean` to the sanctioned writers in
  `test_nothing_writes_to_the_machine_outside_push_profile`, saying why, and check in a test
  that it only ever POSTs to `/api/profile-select/`.
- [x] Tests over HTTP: switches; already on it sends no POST; not on the machine; two versions
  picks the one with the chosen phases; a shot running; machine off; clearing.

### 3. Check and document
- [x] Phone check at 390x844 against the mock: the fix button to "Confirm push" with no typing;
  "I'm brewing this" for a coffee already on the machine and for a new one.
- [x] README, SPEC (routes, push sheet), `machine.py` docstring, and the safety section of
  CLAUDE.md: choosing a coffee selects an existing profile, everything else still confirms.
- [x] Code review, fixes, pull request.

## Added 1 Jan 2027: bitter means a shorter ratio, and the app speaks in ratios

Eshed: bitterness usually goes with longer ratios, so the advice should shorten the ratio; and
say "ratio" instead of "in and out". Reading chosen: shorten first, and go cooler only when the
ratio is already short. Basis: craft guides (Pete Licata's compass: smaller ratio for bitter).

Dose everywhere below = the bean's `preferredDoseGrams`, else `engine.DEFAULT_DOSE_GRAMS` (18).
Not the profile author's dose in `settings.doseGrams`. Ratio = yield / dose, written "1:2.2".

### 4. Bitter: ratio first, temperature second
Files: `diagnose.py`, `tests/test_diagnose.py`, `docs/SPEC.md` 3.0, `docs/research-sources.md`

- [x] Base = the smaller of poured yield and target (as `recipe_shorter` has it). On a
  normally timed shot tasting bitter, without thin: new yield = the larger of 0.9 x base and
  2 x dose. Base ratio, to 1 decimal as shown, above 2: `recipe_shorter` with that yield, evidence "Bitter
  usually goes with a longer ratio, so shorten it before touching the temperature.",
  secondary "If it's still bitter next time, drop the temperature 1°C.". Otherwise
  `recipe_cooler`, evidence "Bitter at an already short ratio, so it's temperature.", no
  secondary. Thin, and thin with bitter, keep 0.9 x base with no floor.
- [x] Tests: 40 g target, 18 g dose, "bitter, a little ashy": shorter, 40 to 36 g. 36 g target:
  cooler. A bean with a 20 g dose and 40 g target: cooler. Sour, astringent, fast, slow
  and channeling answers unchanged.
- [x] `_timing_line`: "1:2.2 (40.2g) in 31.6s, ... Target was 1:2.2 (40g)."

### 5. Ratios on screen
Files: `web.py`, `machine.py`, `tests/test_offline.py`

- [x] One page helper turns a yield and dose into "1:2.2" (1 decimal, trailing ".0" dropped).
- [x] Push sheet rows: "91 °C, was 92" and "Ratio 1:2, was 1:2.2". No "g in" or "g out" rows.
- [x] Fix button: "Push 1:2.2 → 1:2". Recommendation: drop the in/out chip, keep the ratio chip.
- [x] `push_lines`: instead of "Sends 18g in, 36g out", end with "18 g dose, stops at 36 g in the
  cup." for every action that has both numbers, so what is sent is still on screen; a
  temperature that isn't in the changes stays named. Leave the dose and yield lines out of the
  changes when a ratio line is there.
- [x] "Change the numbers": Temperature, Ratio ("1:" and a number, up to 2 decimals) and Dose.
  Yield = ratio x dose to the nearest 0.5 g. An untouched sheet sends exactly the numbers it
  was opened with. Range checks still run on the resulting yield.
- [x] Weights measured on the scale (the ring, the live shot, the curve, the "yield g" box)
  stay in grams.
- [x] Phone check, docs (README, SPEC), review, PR 9 updated.

## Added 1 Jan 2027, after the real-machine test: also when the machine turns on

Choosing a coffee switched the real machine (0.4 s, confirmed by its status). But the machine
goes back to its own default (Zer0) at power-on, and nothing switched it again.

### 6. Switch to the chosen coffee at power-on
Files: `capture.py`, `web.py`, `tests/test_poller.py`, `tests/test_integration.py`, `README.md`,
`CLAUDE.md` safety line

- [x] `Watcher(on_boot=...)`, next to `on_shot`. Called once per power-on, decided from `upTime`:
  lower than the last one seen, or the first one seen and under 120 s. A WiFi drop, a slow
  reply, an app restart beside a machine that has been on a while, or a new address on a
  long-running machine must not trigger it: a profile picked on the touchscreen stays.
- [x] It runs in its own daemon thread, so polling and shot capture never wait for it.
- [x] `web.select_active(data_dir, host) -> dict | None`: the lookup now inside
  `_handle_active_coffee` moved out, reading the saved active coffee. Used by both.
- [x] On `offline` it tries again, 3 times in all, 10 s apart, reading the active coffee afresh each
  time. Anything else ends it. The result is logged. It doesn't count as activity for the
  power timer.
- [x] Tests: each trigger and non-trigger above; power-on selects the chosen coffee on the mock;
  no coffee chosen, or not on the machine, sends no POST; a shot already running isn't
  interrupted; offline then back is retried.
- [x] Docs, review, pull request.

Not done: the `CLAUDE.md` safety line, left for Eshed to approve.
