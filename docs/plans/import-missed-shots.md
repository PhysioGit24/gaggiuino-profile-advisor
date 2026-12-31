# Fill gaps from the SD card automatically: implementation plan

> For the implementer: do one task at a time, in order, one commit each, tests first. Tick each box when done.

**Goal:** every shot ends up in the history if either source caught it. Live capture stays the
main record. When it missed a shot (app or slimpad down, network lost), the app fetches that shot
from the machine's SD card by itself. When the card is down, live capture carries on as today and
the page says the card can't be read.

**How:** `card.AutoImport`, a background thread started by `serve`, checks the card once the
machine has been online and idle for a minute after the app starts, the machine reconnects or a shot is recorded. It
reads only shots newer than the last one it dealt with, saves the ones live capture lacks, and
remembers how far it got.

**Not in scope:** writing to the card (unsupported upstream), merging the two traces of one shot,
guessing the bean, new dependencies, new page layout.

## What was seen on the real machine (2026-12-31, firmware 12fe499)
- All 45 shots opened after a power cycle, with the format `card.to_shot` expects. A shot is
  stamped with its **start**. Shots took 0.1 to 0.7 s each to read.
- Before that, 11 quick reads worked, then `import-shots` timed out, then every shot was a 404 after
  about 4.5 s while `/api/shots/latest` still answered 45. Whether the quick reads caused it is
  unproven. One at a time, 1 s apart, a new connection each, read all 45 without a failure.
- So a 404 means either a deleted shot or an unreadable card. The newest shot tells them apart.
- The card missed at least 7 shots that live capture recorded since 2026-12-26.

## Constraints
- GET only. Never test against the real machine; use `tests/mock_gaggiuino.py`.
- Never read the card while a shot is running, and never in parallel.
- Importing isn't activity: it must not touch the smart plug's idle timer.
- Imported shots are unassigned. No personal data in tests, docs or the pull request.
- Tests: `.venv/bin/python tests/run_all.py` (needs `.venv` and `recommend sync --skip-stock` first).

## Tasks

### 1. Read the card gently
Files: `src/advisor/card.py`, `tests/test_integration.py`
- [x] `git cherry-pick aafcd38` (an unreadable card gets a clear error, not "no saved shots").
- [x] `READ_PAUSE_S = 1.0`. Every shot read uses a new connection (`Connection: close`) and waits
      this long after the previous read. `scan` (and so `import-shots`) uses it. Tests set it to 0.
- [x] Move the status rule in `scan` ("undated" / "short" / "new") into `_status(raw, shot) -> str`.
- [x] Update the module docstring to what was seen above.
- Tests: the existing card tests pass; the mock sees one request at a time with `Connection: close`.

### 2. One automatic check
Files: `src/advisor/card.py`, `tests/test_integration.py`
- [x] `check_new(host, data_dir, may_read: Callable[[], bool]) -> int`, returning how many it saved:
  1. Return 0 unless `may_read()`. Read `latest`. Last id dealt with comes from
     `data/state/card_import.json` `{"lastId": 45}`; missing or damaged means 0. If `latest` is
     lower than it, the card was replaced or wiped: start again from 0.
  2. No shots at all: return 0. Nothing newer: still open the newest (step 3), then return 0, so a
     card that stopped saving is noticed.
  3. Open the newest shot first. 404: raise `CardError` (unreadable), remember nothing new.
  4. Read the rest oldest first, asking `may_read()` before each. If it says no, stop there.
  5. If any was a 404, open the newest again. Still opens: they were deleted, move on. Doesn't:
     the card dropped out, so `lastId` stays below the first 404, and raise `CardError`.
  6. Compare what was read with `shots.list_shots` through `match_recorded`, save the "new" ones
     with `save_new`, then write `lastId` with `jsonfile.write`. Save before remembering: a crash
     between them is harmless, because the next check finds the shots already recorded.
  7. A timeout partway keeps what was read, moves `lastId` only past that, and raises.
  8. A shot in an unknown format is logged and skipped. It must not block later ones.
- [x] `card_import.json` also keeps `claimed` (times of records already matched), so a shot
      missed right after a checked one is not mistaken for it.
- Tests: fills only the missed shot; a second check opens no shot; a deleted id is passed over; a
  dropout partway keeps `lastId` and the next check finishes with no duplicates; a lower `latest`
  starts over; `may_read` turning false stops and resumes later; a bad shot doesn't block; the
  mock receives no POST.

### 3. Run it by itself
Files: `src/advisor/card.py`, `src/advisor/capture.py`, `src/advisor/web.py`, `tests/test_integration.py`
- [x] `Watcher.idle() -> bool`: online, no shot being recorded, brew switch and steam off, and no
      finished shot still waiting to be saved (otherwise the card's copy would be a duplicate).
- [x] `card.AutoImport(watcher)` with `start()`, `stop()` and `warning() -> dict | None`. A check is
      due at start, each time the watcher goes from offline to online, and after live capture saves
      a shot; a newly due check resets the retry count. It runs once `idle()` has
      held for `SETTLE_S = 60`, at least `MIN_GAP_S = 600` after the previous one. After a failure
      it tries again after `MIN_GAP_S`, three times at most, then waits for the next reconnect or saved shot.
      Nothing it raises may end the thread. Read `watcher.host` for each check.
- [x] Log one line for each import ("Imported 2 shots from the memory card") and each new failure.
- [x] `serve` starts and stops it. `_handle_machine` adds `warning()` to `warnings`:
      `{"level": "warn", "kind": "cardUnreadable", "text": "The machine's SD card can't be read, so it isn't backing up your shots. Turn the machine off and on; if this stays, reseat the card."}`.
      It clears after a check that works. Firmware without shot history gives no warning.
- [x] Reconnects are counted by `Watcher.connections`, so a blip between two ticks is not missed.
- Tests, with short delays: a shot pulled while the app was off appears once the app starts; one
  recorded live isn't doubled; nothing is read while a shot runs; an unreadable card warns and
  live capture still records; the warning clears; the plug's idle timer isn't touched.

### 4. Docs
- [x] README "Recording shots", "Shot capture" and the `import-shots` row; CLAUDE.md layout and
      hardware lines (card confirmed 2026-12-31, automatic); the storage part of `docs/DESIGN.md`.

### 5. Finish
- [ ] Full suite, code review, fixes, pull request. Eshed merges.
- [ ] After the merge and restart: check on the real machine that the first automatic check adds
      nothing (all 45 are already in), then that it brings in a shot pulled with the app stopped.

## Review focus
- The network drops mid-shot: live capture saves a cut-off record, and the card's copy counts as
  already recorded. It is not doubled, and not repaired either.
- Two shots pulled a minute apart, one of them missed.
- The machine's clock is unset (1970): skipped, as `import-shots` does.
- The app is stopped halfway through a check.
- The machine is switched off halfway through a check.
