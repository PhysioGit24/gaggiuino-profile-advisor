"""Shot records + active-coffee state — plain JSON on disk.

Captured shots live in data/shots/<coffeeId>.json in the exact shape the engine's
Stage-0 history fast path already reads (`engine._bean_shots`): a top-level
{coffeeId, shots:[...]} where each shot carries timestamp/profileName/profileSource.
We add the actual brew trace and a few summary numbers on top. Shots recorded with
no active coffee land under the "_unassigned" id and can be reassigned later.

What the user says about a shot lives on it: a rating, or a better/same/worse
`verdict` against the shot at `comparedTo`. That evidence, not recency, picks the
bean's best shot (`best_known`); `comparisons` pairs the answered shots for export.
An aborted shot is never the one compared with.
"""

import json
import logging
import pathlib
from datetime import datetime, timedelta
from typing import Any

from advisor import clock, jsonfile
from advisor.coffee_input import is_plain_id

log = logging.getLogger(__name__)

UNASSIGNED = "_unassigned"
# Further back than this, nobody remembers how the shot tasted.
PREVIOUS_MAX_AGE = timedelta(days=14)
# A shot that stopped here was abandoned: by the cup, or by the clock with no scale.
ABORTED_UNDER_GRAMS, ABORTED_UNDER_SECONDS = 10, 10


def _shots_dir(data_dir: pathlib.Path) -> pathlib.Path:
    d = data_dir / "shots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _shots_path(data_dir: pathlib.Path, coffee_id: str) -> pathlib.Path:
    if not is_plain_id(coffee_id):
        raise ValueError(f"'{coffee_id}' isn't a coffee id")
    return _shots_dir(data_dir) / f"{coffee_id}.json"


def _read_file(path: pathlib.Path) -> dict[str, Any]:
    """The file's record, or {} when there is none or it can't be understood."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _read_for_update(path: pathlib.Path) -> dict[str, Any]:
    """Like `_read_file`, for a caller about to write the answer back.

    A damaged file is moved aside first: treating it as empty would replace a
    coffee's whole history with one shot. A file that merely can't be read right
    now raises, for the same reason.
    """
    if not path.exists():
        return {}
    text = path.read_bytes()
    try:
        doc = json.loads(text)
        if isinstance(doc, dict) and isinstance(doc.get("shots", []), list):
            return doc
    except ValueError:
        pass
    n = 1
    while (aside := path.with_name(f"{path.name}.damaged-{n}")).exists():
        n += 1
    path.rename(aside)
    log.error("%s couldn't be read, so it was kept as %s and a new file started.",
              path.name, aside.name)
    return {}


def save_shot(data_dir: pathlib.Path, coffee_id: str | None, shot: dict[str, Any]) -> str:
    """Append a shot record to its coffee's file. Returns the coffee id it was filed under."""
    cid = coffee_id or UNASSIGNED
    path = _shots_path(data_dir, cid)
    with jsonfile.lock(path.parent):
        doc = _read_for_update(path)
        doc.setdefault("coffeeId", cid)
        doc.setdefault("shots", []).append(shot)
        jsonfile.write(path, doc)
    return cid


def list_shots(data_dir: pathlib.Path, coffee_id: str | None = None) -> list[dict[str, Any]]:
    """Return shot records. For one coffee, that coffee's shots; otherwise all shots
    across every file, each tagged with its coffeeId, newest first."""
    d = data_dir / "shots"
    if not d.exists():
        return []
    out: list[dict[str, Any]] = []
    files = [_shots_path(data_dir, coffee_id)] if coffee_id else sorted(d.glob("*.json"))
    for f in files:
        doc = _read_file(f)
        cid = doc.get("coffeeId", f.stem)
        for s in doc.get("shots", []):
            rec = dict(s)
            rec.setdefault("coffeeId", cid)
            out.append(rec)
    out.sort(key=lambda s: s.get("timestamp", ""), reverse=True)
    return out


_recent: tuple[Any, list[dict[str, Any]]] | None = None


def recent_summaries(data_dir: pathlib.Path, limit: int = 10) -> list[dict[str, Any]]:
    """The newest shots, summarised. Rereads the log only when a file changed:
    the page asks every two seconds and each shot carries its full trace."""
    global _recent
    stats = [(str(f), f.stat()) for f in sorted((data_dir / "shots").glob("*.json"))]
    key = (limit, str(data_dir), [(f, s.st_mtime_ns, s.st_size, s.st_ino) for f, s in stats])
    cached = _recent
    if cached is None or cached[0] != key:
        records = list_shots(data_dir)
        cached = _recent = (key, [_listed(records, s) for s in records[:limit]])
    return cached[1]


def _listed(records: list[dict[str, Any]], shot: dict[str, Any]) -> dict[str, Any]:
    return {**shot_summary(shot), "previous": _previous_summary(previous_shot(records, shot))}


def page(data_dir: pathlib.Path, before: str | None, limit: int = 30) -> dict[str, Any]:
    """Shots strictly older than `before` (all of them for None), newest first.

    A shot without a readable timestamp has no place in the order and is left
    out. Shots of one moment stay on one page, since the next starts after it.
    Raises ValueError when `before` isn't a timestamp.
    """
    edge = None
    if before is not None and (edge := _when(before)) is None:
        raise ValueError(f"'{before}' isn't a timestamp")
    records = list_shots(data_dir)
    older = [(when, s) for s in records
             if (when := _when(s.get("timestamp"))) and (edge is None or when < edge)]
    older.sort(key=lambda pair: pair[0], reverse=True)
    end = min(limit, len(older))
    while 0 < end < len(older) and older[end][0] == older[end - 1][0]:
        end += 1
    return {"shots": [_listed(records, s) for _, s in older[:end]], "more": end < len(older)}


def _when(timestamp: Any) -> datetime | None:
    """A shot's timestamp as a moment, or None. Old ones carry no zone: local."""
    try:
        when = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=clock.LOCAL)


def _aborted(shot: dict[str, Any]) -> bool:
    grams = shot.get("yieldGrams") or shot.get("finalWeightGrams")
    if grams:
        return grams < ABORTED_UNDER_GRAMS
    seconds = shot.get("durationSeconds")
    return seconds is not None and seconds < ABORTED_UNDER_SECONDS


def previous_shot(records: list[dict[str, Any]], shot: dict[str, Any]) -> dict[str, Any] | None:
    """The shot `shot` is compared with: the newest earlier clean, finished one of its bean."""
    cid, when = shot.get("coffeeId"), _when(shot.get("timestamp"))
    if not cid or cid == UNASSIGNED or when is None:
        return None
    earlier = [
        (then, s) for s in records
        if s.get("coffeeId") == cid and not blocking_anomalies(s) and not _aborted(s)
        and (then := _when(s.get("timestamp")))
        and timedelta(0) < when - then <= PREVIOUS_MAX_AGE]
    return max(earlier, key=lambda pair: pair[0])[1] if earlier else None


def _previous_summary(shot: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the page needs to name the compared shot and pre-fill the grind."""
    if shot is None:
        return None
    return {
        "timestamp": shot.get("timestamp"),
        "durationSeconds": shot.get("durationSeconds"),
        "yieldGrams": shot.get("yieldGrams") or shot.get("finalWeightGrams") or None,
        "grindSetting": shot.get("grindSetting"),
        "grindChangeAdvised": (shot.get("diagnosis") or {}).get("change")
        in ("grind_finer", "grind_coarser"),
    }


def _settings_of(shot: dict[str, Any]) -> dict[str, Any]:
    """What a shot was pulled with. None where it was never recorded."""
    saved = shot.get("settings") or {}
    return {"grindSetting": shot.get("grindSetting"),
            "temperatureC": shot.get("targetTemperatureC"),
            "doseGrams": saved.get("doseGrams"),
            "targetYieldGrams": saved.get("targetYieldGrams"),
            "profileKey": saved.get("profileKey")}


_COMPARED = (("grind", "grindSetting"), ("temperature", "temperatureC"), ("dose", "doseGrams"),
             ("targetYield", "targetYieldGrams"), ("profile", "profileKey"))


def changed(shot: dict[str, Any], previous: dict[str, Any]) -> dict[str, list]:
    """What differs between two shots. A value missing on either side is
    unknown, not unchanged."""
    def comparable(what, value):
        if what != "profile":        # a hex key can look like a number
            try:
                return float(value)  # 12, "12" and "12.0" are one grind
            except (TypeError, ValueError):
                pass
        return None if value is None else str(value).strip() or None

    out: dict[str, list] = {"changed": [], "unknown": []}
    old, new = _settings_of(previous), _settings_of(shot)
    for what, key in _COMPARED:
        a, b = comparable(what, old[key]), comparable(what, new[key])
        if a is None or b is None:
            out["unknown"].append(what)
        elif a != b:
            out["changed"].append({"what": what, "from": old[key], "to": new[key]})
    return out


def comparisons(records: list[dict[str, Any]], roast_of) -> tuple[list, dict[str, int]]:
    """The answered shots paired with what they were compared to, and counts.

    Only shots with recorded `settings` count. `roast_of(coffee_id)` gives the
    bean's roast level. No curves.
    """
    def side(shot):
        return {"timestamp": shot.get("timestamp"), "profileName": shot.get("profileName"),
                **_settings_of(shot), "grindSource": shot.get("grindSource"),
                "durationSeconds": shot.get("durationSeconds"),
                "yieldGrams": shot.get("yieldGrams") or shot.get("finalWeightGrams") or None,
                "peakPressureBar": shot.get("peakPressureBar"),
                "rating": shot.get("rating"), "anomalies": shot.get("anomalies") or []}

    by_time = {(s.get("coffeeId"), s.get("timestamp")): s for s in records}
    pairs, could, answered = [], 0, 0
    for shot in sorted(records, key=lambda s: s.get("timestamp") or ""):
        if not shot.get("settings"):
            continue
        if not shot.get("verdict"):
            could += previous_shot(records, shot) is not None
            continue
        could, answered = could + 1, answered + 1
        cid = shot.get("coffeeId")
        previous = by_time.get((cid, shot.get("comparedTo")))
        if previous is None:        # deleted or moved since: nothing to compare
            continue
        diff = changed(shot, previous)
        usable = bool(diff["changed"]) and "grind" not in diff["unknown"]
        pairs.append({"beanId": cid, "roastLevel": roast_of(cid), "verdict": shot["verdict"],
                      "usable": usable, "shot": side(shot), "comparedTo": side(previous),
                      **diff})
    usable = [p for p in pairs if p["usable"]]
    return pairs, {"couldBeAnswered": could, "answered": answered, "usable": len(usable),
                   "beansCovered": len({p["beanId"] for p in usable})}


def assign_shot(data_dir: pathlib.Path, timestamp: str, to_coffee_id: str) -> bool:
    """Move a shot (matched by timestamp) out of _unassigned onto a real coffee."""
    if not timestamp or not to_coffee_id:
        return False
    src = _shots_path(data_dir, UNASSIGNED)
    if to_coffee_id == UNASSIGNED:
        return False
    with jsonfile.lock(src.parent):
        doc = _read_file(src)
        shots = doc.get("shots", [])
        idx = next((i for i, s in enumerate(shots) if s.get("timestamp") == timestamp), None)
        if idx is None:
            return False
        shot = shots.pop(idx)
        shot["coffeeId"] = to_coffee_id
        # Saved in its new place before it leaves the old one, so a failure in
        # between leaves the shot twice rather than nowhere.
        save_shot(data_dir, to_coffee_id, shot)
        jsonfile.write(src, doc)
    return True


def annotate_shot(data_dir: pathlib.Path, timestamp: str, **fields: Any) -> dict[str, Any] | None:
    """Attach rating / notes / grindSetting / diagnosis to a stored shot.

    Searches every coffee's file, since the caller generally knows the timestamp
    but not which bean it was filed under. Returns the updated record, or None.
    """
    if not timestamp:
        return None
    d = data_dir / "shots"
    if not d.exists():
        return None
    with jsonfile.lock(d):
        for f in sorted(d.glob("*.json")):
            doc = _read_file(f)
            for shot in doc.get("shots", []):
                if shot.get("timestamp") != timestamp:
                    continue
                # Settings were the old profile's: unknown now, never a guess.
                name = fields.get("profileName")
                if name and name != shot.get("profileName") and shot.get("settings"):
                    shot["settings"] = dict.fromkeys(shot["settings"])
                for key, value in fields.items():
                    if value is None:
                        shot.pop(key, None)   # explicit None clears
                    else:
                        shot[key] = value
                jsonfile.write(f, doc)
                out = dict(shot)
                out.setdefault("coffeeId", doc.get("coffeeId", f.stem))
                return out
    return None


# Flags that describe how a shot ended rather than something going wrong with
# it. `switchLeftOn` is here for records written before the capture layer
# started trimming dead tails: back then a left-on switch really did mean a
# damaged trace, and now it doesn't, so the flag must stop blocking without
# anyone having to edit files on disk.
_INFORMATIONAL_ANOMALIES = frozenset({"switchLeftOn"})


def blocking_anomalies(shot: dict[str, Any]) -> list[str]:
    """The flags that make this shot unfit to learn from.

    The single place that answers "is this record trustworthy?" — `diagnose`,
    the engine's Stage-0 fast path and `calibrate` all ask through here, so
    there is one definition rather than three copies of `shot["anomalies"]`
    that can drift apart.
    """
    return [a for a in (shot.get("anomalies") or []) if a not in _INFORMATIONAL_ANOMALIES]


def best_known(records: list[dict[str, Any]], plausible) -> dict[str, Any] | None:
    """The shot of one bean there is evidence for, or None.

    Being the latest is not evidence: only a rating or a verdict makes a shot
    best. `plausible(shot)` is the engine's duration check. Returns a copy with
    `whyBest`: "rated", "better" or "worse" (the shot after it was worse).
    """
    def stars(shot):
        rating = shot.get("rating")
        return rating if isinstance(rating, (int, float)) else None

    def eligible(shot):
        return bool(shot.get("profileName") and not blocking_anomalies(shot)
                    and plausible(shot) and (stars(shot) is None or stars(shot) > 2))

    by_time = {s["timestamp"]: s for s in records if s.get("timestamp")}
    best, why = None, ""
    for shot in sorted(records, key=lambda s: s.get("timestamp") or ""):
        verdict = shot.get("verdict")
        if verdict == "worse" and best is None:
            other = by_time.get(shot.get("comparedTo"))
            if other and eligible(other):
                best, why = other, "worse"
        if not eligible(shot):
            continue
        if (stars(shot) or 0) >= 4 and (best is None or stars(shot) >= (stars(best) or 0)):
            best, why = shot, "rated"
        elif verdict == "better" and (
                best is None or shot.get("comparedTo") == best.get("timestamp")):
            best, why = shot, "better"
    return {**best, "whyBest": why} if best else None


def ring_points(shot: dict[str, Any], n: int = 40) -> list[float]:
    """The pressure trace averaged into at most `n` buckets, for drawing a ring."""
    trace = (shot.get("trace") or {}).get("pressure") or []
    n = min(n, len(trace))
    out = []
    for i in range(n):
        values = [v for v in trace[i * len(trace) // n:(i + 1) * len(trace) // n] if v is not None]
        if values:
            out.append(round(sum(values) / len(values), 1))
    return out


def shot_summary(shot: dict[str, Any]) -> dict[str, Any]:
    """Compact view of a shot for lists/UI (no full trace arrays)."""
    return {
        "coffeeId": shot.get("coffeeId"),
        "timestamp": shot.get("timestamp"),
        "coffeeName": shot.get("coffeeName"),
        "profileName": shot.get("profileName"),
        "profileSource": shot.get("profileSource"),
        "durationSeconds": shot.get("durationSeconds"),
        "finalWeightGrams": shot.get("finalWeightGrams"),
        "peakPressureBar": shot.get("peakPressureBar"),
        "sampleRateHz": shot.get("sampleRateHz"),
        "targetTemperatureC": shot.get("targetTemperatureC"),
        "rating": shot.get("rating"),
        "notes": shot.get("notes"),
        # Gemini's reading of a note the word list couldn't read.
        "tasteRead": shot.get("tasteRead"),
        "grindSetting": shot.get("grindSetting"),
        # "typed", or "carried" when the pre-filled number was left alone.
        "grindSource": shot.get("grindSource"),
        # "better" / "same" / "worse" than the shot at `comparedTo`.
        "verdict": shot.get("verdict"),
        "comparedTo": shot.get("comparedTo"),
        # What you weighed in the cup, when you weighed it — the machine's own
        # yield is predictive at best and absent at worst.
        "yieldGrams": shot.get("yieldGrams"),
        # Which feed each number came from ("ws" / "rest" / "waterPumped").
        "source": shot.get("source"),
        "diagnosis": shot.get("diagnosis"),
        # Why a shot looked wrong (truncated / overPressure) — the list is
        # where anyone will actually look for it.
        "anomalies": shot.get("anomalies") or [],
        # How it ended (switchOff / flowIdle / maxDuration) and how much flat
        # tail was cut before saving. Information, not a fault.
        "endedOn": shot.get("endedOn"),
        "trimmedSamples": shot.get("trimmedSamples"),
        # A measured roast reading, if one was linked to this shot. Set through
        # annotate_shot like every other added field, so the record layout is
        # untouched and an unlinked shot simply has None here.
        "roastReadingId": shot.get("roastReadingId"),
        "settings": shot.get("settings"),
        "ring": ring_points(shot),
    }


# ── active coffee state ─────────────────────────────────────────────────────────


def _state_dir(data_dir: pathlib.Path) -> pathlib.Path:
    d = data_dir / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path(data_dir: pathlib.Path) -> pathlib.Path:
    return _state_dir(data_dir) / "active_coffee.json"


def set_active_coffee(
    data_dir: pathlib.Path,
    coffee_id: str | None,
    coffee_name: str = "",
    profile_name: str = "",
    profile_source: str = "",
) -> dict[str, Any]:
    if coffee_id and not is_plain_id(coffee_id):
        raise ValueError(f"'{coffee_id}' isn't a coffee id")
    state = {
        "coffeeId": coffee_id or "",
        "coffeeName": coffee_name or "",
        "profileName": profile_name or "",
        "profileSource": profile_source or "",
    }
    jsonfile.write(_state_path(data_dir), state)
    return state


def get_active_coffee(data_dir: pathlib.Path) -> dict[str, Any] | None:
    path = data_dir / "state" / "active_coffee.json"
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text())
    except Exception:
        return None
    return state if is_plain_id(state.get("coffeeId")) else None


# ── machine address ─────────────────────────────────────────────────────────────
#
# `gaggiuino.local` is mDNS, and mDNS is not resolvable on every box (it needs
# avahi-daemon, or mdns4_minimal in nsswitch.conf), so the address has
# to be overridable without editing code or the launcher. Lives under
# data/state/, which is gitignored — a LAN address stays out of the repo.


def set_machine_host(data_dir: pathlib.Path, host: str) -> str:
    host = (host or "").strip()
    jsonfile.write(_state_dir(data_dir) / "machine.json", {"host": host})
    return host


def get_machine_host(data_dir: pathlib.Path) -> str | None:
    """The saved machine address, or None if none has been set."""
    path = data_dir / "state" / "machine.json"
    if not path.exists():
        return None
    try:
        return (json.loads(path.read_text()).get("host") or "").strip() or None
    except Exception:
        return None
