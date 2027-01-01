"""Shots the machine saved to its own memory card. Read-only: GET and nothing else.

Firmware with a card in it keeps every shot, whether or not this app was
watching, so the card can fill in what live capture missed.

    GET /api/shots/latest  -> [{"lastShotId": 42}]
    GET /api/shots/<id>    -> {id, timestamp, duration, datapoints, profile}

`timestamp` is epoch seconds. `duration` and every datapoint are integers scaled
by ten. That shape is the one ALERTua/gaggiuino_api reads from firmware c929939
and newer, and the machine's own page on firmware 11a5ca1 reads the same fields
from the same address.

Seen on the real machine (2026-12-31, firmware 12fe499): all 45 saved shots
opened after a power cycle, in that format, each stamped with its start and
taking 0.1 to 0.7 s. Before that, 11 quick reads worked and then every shot was
a 404 while the count still answered. Whether the quick reads caused it is
unproven; one at a time, a second apart, a new connection each, read all 45. So
that is how they are read.

A 404 therefore means a deleted shot or an unreadable card, and the count is not
proof that the shots can be read: scan() says so instead of reporting an empty
card.
"""

import json
import logging
import pathlib
import threading
import time
from datetime import datetime
from typing import Any, Callable

import httpx

from advisor import capture, clock, diagnose, jsonfile, pour, shots

log = logging.getLogger(__name__)

SOURCE = "memoryCard"
TIMEOUT_S = 10.0
# Gap before each shot read; quick-fire reads may be what made the card stop answering.
READ_PAUSE_S = 1.0
# Deleted shots leave holes in the ids; this many in a row is the end.
MAX_GAP = 5
# The card stamps a shot's start and live capture its end, so ends are compared;
# this is the clock drift and end-detection lag allowed between them.
MATCH_SLACK_S = 30.0
# A machine that never got the time reports 1970. Such a shot can't be placed.
EARLIEST = datetime(2025, 1, 1, tzinfo=clock.LOCAL).timestamp()
# Automatic checks: how long the machine must sit idle first, the least gap
# between two, and how many failures before waiting for a new connection or shot.
SETTLE_S = 60.0
MIN_GAP_S = 600.0
MAX_TRIES = 3
WARNING = {
    "level": "warn", "kind": "cardUnreadable",
    "text": ("The machine's SD card can't be read, so it isn't backing up your shots. Turn "
             "the machine off and on; if this stays, reseat the card."),
}

_COLUMNS = {
    "t": "timeInShot", "pressure": "pressure", "flow": "pumpFlow",
    "temperature": "temperature", "weight": "shotWeight", "water": "waterPumped",
    "targetPressure": "targetPressure", "targetFlow": "targetPumpFlow",
}


class CardError(Exception):
    """The machine answered, but not with shot history."""


class _Stopped(Exception):
    """may_read said no: a shot is running, or the app is closing."""


class NoHistory(CardError):
    """This firmware keeps no history, which is no fault of the card."""


def _get(client: httpx.Client, host: str, path: str,
         may_read: Callable[[], bool] | None = None) -> Any:
    """The decoded answer, or None for a 404."""
    if path != "latest":
        time.sleep(READ_PAUSE_S)
    if may_read and not may_read():  # asked after the pause: a shot can start during it
        raise _Stopped
    # A new connection each time, as in the run that read the whole card.
    r = client.get(f"http://{host}/api/shots/{path}", headers={"Connection": "close"})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    if isinstance(data, list):
        data = data[0] if data else None
    return data


def latest_id(client: httpx.Client, host: str) -> int:
    data = _get(client, host, "latest")
    if not isinstance(data, dict) or "lastShotId" not in data:
        raise NoHistory("this firmware has no shot history at /api/shots/latest")
    return int(data["lastShotId"])


def to_shot(raw: dict[str, Any]) -> dict[str, Any]:
    """A card shot in the shape live capture saves."""
    points = raw.get("datapoints") or {}
    trace = {name: [None if v is None else v / 10 for v in points.get(key) or []]
             for name, key in _COLUMNS.items()}
    t = trace["t"]
    poured = pour.find(t, trace["weight"])
    duration = float(raw["duration"]) / 10
    profile = raw.get("profile") or {}
    over = sum(b - a for a, b, p in zip(t, t[1:], trace["pressure"][1:])
               if p is not None and p > capture.OVER_PRESSURE_BAR)
    target = [v for v in points.get("targetTemperature") or [] if v]
    shot = {
        "timestamp": datetime.fromtimestamp(int(raw["timestamp"]), clock.LOCAL)
                             .isoformat(timespec="seconds"),
        "coffeeName": "",
        "profileName": profile.get("name") or None,
        "profileSource": "machine",
        "machineProfileId": profile.get("id"),
        "machineShotId": int(raw["id"]),
        "recordedBy": SOURCE,
        "durationSeconds": round(duration, 1),
        "finalWeightGrams": poured["yieldGrams"] if poured else None,
        "peakPressureBar": capture._ShotBuilder._peak(trace["pressure"]),
        "overPressureSeconds": round(over, 1),
        "sampleRateHz": round(len(t) / duration, 1) if duration > 0 and len(t) > 1 else None,
        "weightReported": poured is not None,
        "targetTemperatureC": target[-1] / 10 if target else None,
        "sampleCount": len(t),
        "source": {"weight": SOURCE, "flow": SOURCE},
        "trace": trace,
    }
    if over >= capture.OVER_PRESSURE_GRACE:
        shot["anomalies"] = ["overPressure"]
    return shot


def _epoch(shot: dict[str, Any]) -> float | None:
    try:
        return datetime.fromisoformat(shot["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _end(shot: dict[str, Any]) -> tuple[float, float] | None:
    """(when the shot ended, how long it ran). Card records are start-stamped."""
    at = _epoch(shot)
    if at is None:
        return None
    seconds = shot.get("durationSeconds") or 0
    return (at + seconds if shot.get("recordedBy") == SOURCE else at), seconds


def match_recorded(
    card_shots: list[dict[str, Any]], recorded: list[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """{index of a card shot: the record live capture already has of it}.

    A pair is the same shot if they end within MATCH_SLACK_S of each other, or
    ran at overlapping times (a record cut off mid-shot ends early). One record
    answers for one card shot, closest ends first.
    """
    pairs = []
    for i, shot in enumerate(card_shots):
        for j, rec in enumerate(recorded):
            a, b = _end(shot), _end(rec)
            if a is None or b is None:
                continue
            apart = abs(a[0] - b[0])
            if apart <= MATCH_SLACK_S or (a[0] - a[1] < b[0] and b[0] - b[1] < a[0]):
                pairs.append((apart, i, j))
    out: dict[int, dict[str, Any]] = {}
    used: set[int] = set()
    for _, i, j in sorted(pairs):
        if i not in out and j not in used:
            out[i] = recorded[j]
            used.add(j)
    return out


def _status(raw: dict[str, Any], shot: dict[str, Any]) -> str:
    if int(raw["timestamp"]) < EARLIEST:
        return "undated"
    if shot["durationSeconds"] < capture.MIN_SHOT_SECONDS:
        return "short"
    return "new"


def scan(host: str, data_dir: pathlib.Path, limit: int = 50) -> list[dict[str, Any]]:
    """The newest `limit` card shots, each {"id", "status", "shot", "recorded"}.

    status: "new", "have" (already recorded), "short" (a flush) or "undated".
    """
    found: list[dict[str, Any]] = []
    with httpx.Client(timeout=TIMEOUT_S) as client:
        newest = latest_id(client, host)
        shot_id, gap = newest, 0
        while shot_id > 0 and len(found) < limit and gap < MAX_GAP:
            raw = _get(client, host, str(shot_id))
            if raw is None:
                gap += 1
            else:
                gap = 0
                try:
                    shot = to_shot(raw)
                    status = _status(raw, shot)
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    raise CardError(f"shot {shot_id} isn't in the expected format ({exc!r})") from exc
                found.append({"id": shot_id, "status": status, "shot": shot, "recorded": None})
            shot_id -= 1
    if newest > 0 and not found:
        raise CardError(
            f"the machine counts {newest} saved shots but couldn't open the newest ones. "
            "Check the card is in and formatted as FAT32, then restart the machine")

    matches = match_recorded([f["shot"] for f in found], shots.list_shots(data_dir))
    for i, rec in matches.items():
        found[i]["recorded"] = rec
        if found[i]["status"] == "new":
            found[i]["status"] = "have"
    return found


def save_new(data_dir: pathlib.Path, found: list[dict[str, Any]]) -> int:
    """File the new ones, oldest first. They go in unassigned: the card doesn't
    know which bean was in the basket, and a guess would teach the wrong coffee."""
    new = [f["shot"] for f in reversed(found) if f["status"] == "new"]
    for shot in new:
        diagnose.attach(data_dir, shot, None)
        shots.save_shot(data_dir, None, shot)
    return len(new)


def check_new(host: str, data_dir: pathlib.Path, may_read: Callable[[], bool]) -> int:
    """Read the shots newer than the last check's, save the ones live capture
    lacks and return how many. `may_read` is asked before reading, so a check
    gives way to a shot being pulled.

    "lastId" never passes a shot that wasn't read, unless it was confirmed
    deleted (404 while the newest still opens) or had an unknown format.
    """
    if not may_read():
        return 0
    state = data_dir / "state" / "card_import.json"
    try:
        doc = json.loads(state.read_text(encoding="utf-8"))
        last, claimed = int(doc["lastId"]), set(doc.get("claimed") or [])
    except (OSError, ValueError, KeyError, TypeError):
        last, claimed = 0, set()

    read: dict[int, Any] = {}  # id -> the answer, None for a 404
    confirmed, failure = False, None
    with httpx.Client(timeout=TIMEOUT_S) as client:
        def open_shot(shot_id: int) -> Any:
            try:
                return _get(client, host, str(shot_id), may_read)
            except ValueError:
                return {}  # not JSON: an unknown format

        newest = latest_id(client, host)
        if newest < last:  # the card was replaced or wiped
            last, claimed = 0, set()
            jsonfile.write(state, {"lastId": 0, "claimed": []})
        if newest == 0:
            return 0
        # Opened even with nothing new: a card that stopped saving never counts higher.
        try:
            read[newest] = open_shot(newest)
        except _Stopped:
            return 0
        if read[newest] is None:
            raise CardError(f"the machine counts {newest} saved shots but couldn't open the newest")
        if newest == last:
            return 0
        try:
            for shot_id in range(last + 1, newest):
                read[shot_id] = open_shot(shot_id)
            if None in read.values():
                # Still opens: the 404s were deleted shots. Doesn't: the card dropped out.
                confirmed = open_shot(newest) is not None
                if not confirmed:
                    failure = CardError("the card stopped answering partway through")
        except _Stopped:
            pass
        except httpx.HTTPError as exc:
            failure = exc

    through = last
    while through + 1 in read and (read[through + 1] is not None or confirmed):
        through += 1

    found = []  # newest first, as save_new expects
    for shot_id in sorted(read, reverse=True):
        raw = read[shot_id]
        if raw is None:
            continue
        try:
            shot = to_shot(raw)
            found.append({"id": shot_id, "status": _status(raw, shot), "shot": shot})
        except Exception as exc:  # one odd shot must not block the later ones
            log.warning("Skipped card shot %d: not in the expected format (%r)", shot_id, exc)

    # A record that already answered for an earlier check's shot can't also
    # answer for a missed one pulled right after it.
    recorded = [r for r in shots.list_shots(data_dir) if r.get("timestamp") not in claimed]
    matches = match_recorded([f["shot"] for f in found], recorded)
    for i, f in enumerate(found):
        if i in matches and f["status"] == "new":
            f["status"] = "have"
        if f["id"] <= through and (i in matches or f["status"] == "new"):
            claimed.add(matches.get(i, f["shot"]).get("timestamp"))
    saved = save_new(data_dir, found)
    if saved:
        log.info("Imported %d shot%s from the memory card", saved, "" if saved == 1 else "s")
    # Saved before remembered: after a crash here the next check finds them recorded.
    jsonfile.write(state, {"lastId": through, "claimed": sorted(claimed)[-20:]})
    if failure:
        raise failure
    return saved


class AutoImport:
    """Runs check_new by itself: at start, after each new connection (see
    Watcher.connections) and after each shot live capture saves, once the machine
    has sat idle for a while."""

    def __init__(self, watcher: "capture.Watcher", settle_s: float = SETTLE_S,
                 min_gap_s: float = MIN_GAP_S, tick_s: float = 1.0) -> None:
        self.watcher = watcher
        self.settle_s, self.min_gap_s, self.tick_s = settle_s, min_gap_s, tick_s
        self._warning: dict[str, str] | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="card-import", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(5)

    def warning(self) -> dict[str, str] | None:
        return self._warning

    def _run(self) -> None:
        seen = idle_since = checked_at = failure = None
        due, tries = True, 0
        while not self._stop.is_set():
            try:
                events = (self.watcher.connections, self.watcher.saves)
                if events != seen:
                    seen, due, tries = events, True, 0
                now = time.monotonic()
                if not self.watcher.idle():
                    idle_since = None
                elif idle_since is None:
                    idle_since = now
                if (due and idle_since is not None and now - idle_since >= self.settle_s
                        and (checked_at is None or now - checked_at >= self.min_gap_s)):
                    interrupted = False

                    def may_read() -> bool:
                        nonlocal interrupted
                        ok = not self._stop.is_set() and self.watcher.idle()
                        interrupted = interrupted or not ok
                        return ok

                    try:
                        check_new(self.watcher.host, self.watcher.data_dir, may_read)
                        if not interrupted:  # cut short: still due, to finish later
                            due, failure, self._warning = False, None, None
                    except NoHistory as exc:
                        due, self._warning = False, None
                        log.info("No automatic import: %s.", exc)
                    except Exception as exc:
                        tries += 1
                        due = tries < MAX_TRIES
                        if isinstance(exc, CardError):  # not a machine that went away
                            self._warning = WARNING
                        reason = f"{type(exc).__name__}: {exc}"
                        if reason != failure:
                            log.warning("Couldn't check the memory card: %s", reason)
                        failure = reason
                    finally:
                        checked_at = time.monotonic()
            except Exception:
                log.exception("The automatic card check failed.")
            self._stop.wait(self.tick_s)
