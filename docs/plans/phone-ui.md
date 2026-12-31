# Phone-only UI Implementation Plan

> Built task by task by the implementer subagent. Tick each box when it is done.

**Goal:** Replace the web page with a phone-only app in the style Eshed approved
(31 Dec 2026): a ring per shot, four tabs, RAL 8007 brown, and a coffee list you fill by
photographing bags with a free Gemini key.

**Architecture:** Still one self-contained page in `web.py`, no framework, no build step.
The server gains one page of older shots, a "save coffee" route and a font file. Gemini is
a third provider in `vision.py`.

**Spec:** the decisions below. There is no separate spec document.

## Decisions

- Colours: RAL 8007 (`#785441`, a screen approximation) fills buttons. The ring uses a
  lighter tint, `#9a6a48`, because 8007 itself is 2.9:1 on the background and would be
  hard to see. Text accents `#d0a07c`. Background `#120d0a`, card `#241a14`,
  raised `#3a2a20`, line `#3a2a20`, text `#fbeedd`, muted `#b59f92`, dots `#e0b05c`.
- Headings use Bricolage Grotesque (open licence, OFL). Hebrew falls back to the system font.
- Tabs: Today, Shots, Coffees, Machine. Settings live in Machine.
- Phone only: one column, `max-width:430px`, centred on a wide screen. No desktop layout.
- Bag photos are read and thrown away. They are never stored.
- Only what is printed on the bag is filled in. Web lookup is out: Google Search needs a
  billed key on the current Gemini models (pricing page, checked 31 Dec 2026).
- Name and roaster are fixed once a coffee is saved, because shots are filed under them.
  To rename, delete and add again.

## Global constraints

- Never use the real machine or the live service. Test against `tests/mock_gaggiuino.py`
  with a scratch `--data-dir`. No test may call Google.
- Pushing keeps its confirm step and still goes through `machine.prepare_push` and
  `push_prepared`. No temperature, PID or other machine setting is added.
- Every POST still goes through `web.refusal()`. No new GET changes anything.
- The Gemini key comes from the environment only. It never appears in the page, a log, a
  URL or an error message.
- The repo is public: tests, docs and screenshots use invented coffees and shots.
- The page never calls `new Date(`; timestamps are sliced. Coffee names keep `dir="auto"`.
- Controls are at least 44 px tall. Every input has a label. Text contrast is at least 4.5:1.
- Tests that pin the page are updated to the new markup on purpose, keeping what each one
  protects. None is deleted just to pass.
- Tests: run each `tests/test_*.py` file as its own process, all at once, with
  `<main checkout>/.venv/bin/python`. All must pass after every task. The baseline passes.

## Review focus

1. Two bags photographed together, one unreadable: the good one can still be saved.
2. A bag with no roast level: the app asks for it and does not guess.
3. The free limit is used up (HTTP 429): a plain message, and typing still works.
4. A shot with no weight or no pressure trace: the ring is drawn thin, with no error.
5. A half-typed note while the 2-second refresh runs: the text survives.

## Tasks

### 1. Shot data for the new screens
Files: `shots.py`, `web.py`, `tests/test_offline.py`

- [x] `previous_shot` skips aborted shots: known yield under 10 g, or no yield and under
  10 s. Test: a 1.4 g / 12 s shot between two normal ones is not the one compared with;
  a 24 s shot with no weight still is.
- [x] `shot_summary` gains `ring`: `ring_points(shot, n=40) -> list[float]`, the pressure
  trace averaged into `n` buckets, 1 decimal, `[]` without a trace. Test both, plus nulls.
- [x] `shots.page(data_dir, before: str | None, limit: int = 30) -> dict` returns
  `{"shots": [...], "more": bool}`, newest first, strictly older than `before`, in the
  same shape as `recent_summaries`. Compare moments, not strings.
- [x] `GET /api/shots?before=<timestamp>` returns it. A bad `before` gives 400. Test over
  HTTP, including that paging through everything lists each shot once.

### 2. Save a coffee without asking for a recommendation
Files: `store.py`, `web.py`, `schema/coffee.schema.json`, `tests/test_offline.py`

- [x] Move the form parsing in `_handle_recommend` to `_coffee_from_form(form) -> dict`;
  both routes use it.
- [x] `POST /api/coffees/save` takes the same form fields and returns `{"id", "existed",
  "coffees"}`. No name or no roast level gives 400 with a sentence saying which.
- [x] Optional `bagRoastDate` (ISO date) is stored when the form has a roast date.
  `roastDate` stays unstored. The coffee page sends it back as `roastDate` when it asks for
  a recommendation. Old files without it stay readable.
- [x] Tests: save then list; the same coffee again merges and keeps pinned settings;
  a request from another site is refused.

### 3. Read bags with Gemini
Files: `vision.py`, `web.py`, `.env.example`, `compose.yaml`, `tests/test_offline.py`

- [x] Provider `gemini`, key `GEMINI_API_KEY`, default model `gemini-3.8-flash`.
  `GAGGIUINO_VISION_PROVIDER` still wins; otherwise it is tried after the existing two.
- [x] `_call_gemini(model, image_b64, media_type) -> str`: POST
  `https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`, header
  `x-goog-api-key`, body `contents[0].parts` = `inline_data` {`mime_type`, `data`} then the
  existing prompt. Join the text parts of the first candidate and skip any marked `thought`.
  No candidate raises `RuntimeError("Gemini couldn't read that photo.")`.
- [x] 429 becomes "The free Gemini limit is used up for now. Try later or type it in."
  400/401/403 for a bad key becomes "Gemini refused the key. Check GEMINI_API_KEY."
- [x] `GET /api/prefs` adds `"canScan": bool` (never the key), from `vision.configured()`.
- [x] Tests with a stubbed `httpx.post`: request shape, reply to fields, 429, refused key,
  empty reply, and that no error contains the key.

### 4. New look and tabs
Files: `web.py`, `src/advisor/assets/bricolage.woff2`, `src/advisor/assets/OFL.txt`,
`pyproject.toml`, `tests/test_offline.py`

- [x] Subset the font to Latin with `fonttools` in a scratch venv (not a dependency). Serve
  it at `GET /font.woff2`; add the assets to package data so Docker has them.
- [x] Colour variables, cards, rows, buttons and bottom tab bar as in Decisions. Respect
  the phone's safe areas. Each tab is a view; the last one is remembered as today.
- [x] `ring(points, size, opts) -> svg string`: thickness follows pressure from 0 to 10 bar,
  clockwise from the top with a small gap, round ends. One function for every size.
- [x] Animations stop under `prefers-reduced-motion`. Sheets close with the back button.

### 5. Today and the live shot
Files: `web.py`, `tests/test_offline.py`, `tests/test_engine.py`

- [x] Today: the last shot's ring with seconds, grams and profile; Better / Same / Worse;
  the grind box; the advice; and, when the advice asks for a taste note, a visible note box.
  Stars, yield and profile stay under "More". Title is "Today's shot" or "Last shot".
- [x] While a shot runs: the ring fills toward 60 s with live seconds, bar and grams,
  polling every second and going back to two after. If the weight is missing, show "—".
- [x] Keep drafts, "Got it" and reopen, every entry of `warnings`, the power button and the full curve.
- [x] Curve labels at least 11 px on a 390 px screen, in the page's colours, not overlapping,
  on the compare screen too.

### 6. Shots
Files: `web.py`, `tests/test_offline.py`

- [x] Shots grouped under Today, Yesterday, then the date, each with its small ring. Tapping
  one opens it with the same controls as Today. "Show older" loads the next page.
- [x] An unassigned shot can be filed under any saved coffee, not only the active one, through
  the existing `/api/shots/assign`. Shots imported from the SD card arrive unassigned.

### 7. Coffees
Files: `web.py`, `tests/test_offline.py`

- [x] The list: "Brewing now", then all coffees. "Add" offers photograph a bag, choose
  several photos, or type it in. Without a key, the photo choices say how to set it up.
- [x] Photos are read one after another behind a filling ring. Each bag becomes a card to
  check, and nothing is saved until its Save is tapped. A failed bag offers retry or typing.
- [x] The coffee page: its details, days since roast (worked out by the server), Edit,
  "I'm brewing this", its best profile with the reasons, the generated profile, alternatives,
  Push and Compare. Delete asks first.
- [x] Clearing a field in Edit clears it on disk: Edit sends `replace: true`, which drops the form's
  own fields from the old record before merging. Pinned settings survive. Test both.

### 8. Compare, push and Machine
Files: `web.py`, `tests/test_offline.py`, `tests/test_engine.py`

- [x] Compare: one line per profile with score and one-line difference; tap for the rest.
- [x] Push: each change listed once, the bounds check visible, the raw JSON folded away.
- [x] Machine: status, power, address, preferences, what your shots taught it, profiles on
  the machine, and a button that opens the machine's own screen.

### 9. Check and document
- [x] Walk every screen with Playwright at 390x844 and 360x640 against the mock machine: a
  live shot, a Hebrew name, no scale, machine offline. No console errors, no sideways scroll.
- [ ] README (free key setup and what Google does with the photos), `docs/DESIGN.md`, the
  CLAUDE.md UI and environment lines, and new screenshots from invented data.
- [ ] Code review, fixes, then the pull request.
