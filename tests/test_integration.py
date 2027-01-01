"""Integration tests — the real push and capture code driven against the mock
Gaggiuino (tests/mock_gaggiuino.py). No real machine, no mains risk.

Run directly (`python tests/test_integration.py`) or under pytest.
"""

import contextlib
import json
import pathlib
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import httpx  # noqa: E402

import mock_gaggiuino  # noqa: E402
from datetime import timedelta  # noqa: E402

from advisor import capture, card, clock, machine, shots, sync  # noqa: E402

card.READ_PAUSE_S = 0  # the pause is for the real card

ROOT = HERE.parent
BLOOMING_RAW = ROOT / "data" / "profiles" / "_raw" / "community" / "Blooming_espresso.json"


def test_push_imports_renamed_and_param_adjusted_then_replaces():
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "Blooming espresso", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}
    params = {"temperature": 94.5, "doseGrams": 18, "yieldGrams": 54}

    res = machine.push_profile(host, "community", normalized, raw, "Ky Kebero · Tsuk", params)
    assert res["status"] == "pushed", res
    assert res["message"] == f"Imported and selected 'Ky Kebero · Tsuk' on {host}.", res

    state = httpx.get(f"http://{host}/_sim/state").json()
    named = [p for p in state["profiles"] if p["name"] == "Ky Kebero · Tsuk"]
    assert len(named) == 1, f"expected one profile named for the coffee, got {state['profiles']}"
    assert state["selected_id"] == named[0]["id"], "pushed profile should be selected"

    # the stored body carries the baked-in recommendation
    body = httpx.get(f"http://{host}/api/profile/{named[0]['id']}").json()
    assert body["waterTemperature"] == 94.5
    assert body["globalStopConditions"]["weight"] == 54
    assert body["recipe"]["coffeeIn"] == 18 and body["recipe"]["ratio"] == 3.0

    # pushing again REPLACES (one profile of that name remains)
    machine.push_profile(host, "community", normalized, raw, "Ky Kebero · Tsuk", params)
    state2 = httpx.get(f"http://{host}/_sim/state").json()
    assert sum(1 for p in state2["profiles"] if p["name"] == "Ky Kebero · Tsuk") == 1


def test_repushing_the_same_shot_overwrites_instead_of_accumulating():
    """The bug this fixes, reproduced against a mock that now behaves like the
    firmware: it refuses to delete the *selected* profile.

    On the real machine that refusal was swallowed, so every temperature tweak
    left another profile behind — two called "yirgecshef · Olle", identical
    phases, 93°C and 92°C, no way to tell which was which. Pushing must import,
    select the new copy (which frees the old one), then delete the old one.
    """
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "Blooming espresso", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}

    for temp in (94.0, 93.0, 92.0):
        res = machine.push_profile(host, "community", normalized, raw, "Ky Kebero · Tsuk",
                                   {"temperature": temp, "doseGrams": 18, "yieldGrams": 54})
        assert res["status"] == "pushed", res
        assert "WARNING" not in res["message"], res["message"]

    state = httpx.get(f"http://{host}/_sim/state").json()
    named = [p for p in state["profiles"] if p["name"] == "Ky Kebero · Tsuk"]
    assert len(named) == 1, f"three pushes left {len(named)} profiles: {state['profiles']}"
    assert state["selected_id"] == named[0]["id"], "the surviving copy should be selected"
    body = httpx.get(f"http://{host}/api/profile/{named[0]['id']}").json()
    assert body["waterTemperature"] == 92.0, "the last push should be the one that survived"


def test_a_failed_delete_is_reported_rather_than_swallowed():
    """A silent failure here is what let duplicates build up unnoticed."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "B", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}

    machine.push_profile(host, "community", normalized, raw, "Dupe Bean", {"temperature": 94.0})
    # Point the replace at a profile id that doesn't exist: the delete must fail
    # loudly, and the message must tell the user what to do about it.
    res = machine.push_profile(host, "community", normalized, raw, "Dupe Bean",
                               {"temperature": 93.0}, replace_ids=[9999])
    assert res["status"] == "pushed"
    assert "WARNING" in res["message"] and "dedupe" in res["message"], res["message"]

    # And delete_profile itself reports the firmware's refusal in plain terms.
    state = httpx.get(f"http://{host}/_sim/state").json()
    refused = machine.delete_profile(host, state["selected_id"], confirm=True)
    assert refused["status"] == "error", refused
    assert "select another one first" in refused["message"], refused["message"]


def test_a_structural_change_becomes_a_new_version():
    """Same bean, different shot: both stay on the machine, the newer one named
    v2, and the difference is stated rather than left to memory."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "B", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}
    machine.push_profile(host, "community", normalized, raw, "Two Shot Bean",
                         {"temperature": 94.0, "yieldGrams": 54})

    same, _ = machine.build_push_body(raw, "Two Shot Bean", {"temperature": 92.0})
    plan = machine.plan_push(host, "Two Shot Bean", same)
    assert plan["action"] == "replace", plan
    assert plan["name"] == "Two Shot Bean"
    assert plan["diff"]["params"] and not plan["diff"]["structural"], plan["diff"]

    # A profile with different phases is a different shot.
    other = json.loads(BLOOMING_RAW.read_text())
    other["phases"] = other["phases"][:2]
    changed, _ = machine.build_push_body(other, "Two Shot Bean", {"temperature": 94.0})
    plan2 = machine.plan_push(host, "Two Shot Bean", changed)
    assert plan2["action"] == "newVersion", plan2
    assert plan2["name"] == "Two Shot Bean v2", plan2
    assert plan2["diff"]["structural"], plan2["diff"]

    # Push it, then confirm going *back* to the first shape reuses v1 rather
    # than inventing a v3.
    machine.push_profile(host, "community", normalized, other, plan2["name"],
                         {"temperature": 94.0}, replace_ids=plan2["replaceIds"])
    back = machine.plan_push(host, "Two Shot Bean", same)
    assert back["action"] == "replace" and back["name"] == "Two Shot Bean", back

    state = httpx.get(f"http://{host}/_sim/state").json()
    names = sorted(p["name"] for p in state["profiles"] if p["name"].startswith("Two Shot Bean"))
    assert names == ["Two Shot Bean", "Two Shot Bean v2"], names


def test_a_generated_profile_pushes_through_the_same_path_as_any_other():
    """A generated profile has no preserved firmware original, so one is built
    from it. The point of doing that rather than adding a second push path is
    that the safety-critical code — bounds check, name override, replace, select
    — has one caller shape and is exercised identically here."""
    import tempfile

    from advisor import generate, matching

    _httpd, host = mock_gaggiuino.start_in_thread()
    intent = matching.brew_intent({}, "light", 94.0, 49.5, 20, 12, 45)
    built = generate.build(intent, 94.0, 49.5, "Ky Kebero · Tsuk")

    with tempfile.TemporaryDirectory() as tmp:
        data_dir = pathlib.Path(tmp)
        saved = machine.save_generated_profile(data_dir, built["profile"])
        assert saved == "Ky Kebero · Tsuk"

        # It is now an ordinary library profile: findable by name, in both forms.
        normalized = machine.load_profile_file(data_dir, "generated", saved)
        raw = machine.load_raw_profile(data_dir, "generated", saved)
        assert normalized == built["profile"]
        assert raw is not None
        # ...and resolvable without being told which library it is in, which is
        # what lets a shot pulled on it still be diagnosed weeks later.
        assert machine.resolve_profile(data_dir, "machine", saved) == built["profile"]
        assert machine.profile_source_of(data_dir, saved) == "generated"

        res = machine.push_profile(host, "generated", normalized, raw, saved,
                                   {"temperature": 94.0, "doseGrams": 18, "yieldGrams": 49.5})
        assert res["status"] == "pushed", res

    state = httpx.get(f"http://{host}/_sim/state").json()
    named = [p for p in state["profiles"] if p["name"] == "Ky Kebero · Tsuk"]
    assert len(named) == 1, state["profiles"]
    body = httpx.get(f"http://{host}/api/profile/{named[0]['id']}").json()
    assert body["waterTemperature"] == 94.0
    assert body["globalStopConditions"]["weight"] == 49.5
    # The phases the preview showed are the phases the machine received.
    assert [p["type"] for p in body["phases"]] == ["FLOW", "FLOW", "PRESSURE", "PRESSURE"]
    assert body["phases"][2]["target"]["end"] == 9.0


def test_a_profile_outside_the_safety_bounds_is_never_generated():
    """The generator can only be as safe as its own gate, so the gate is checked
    against the real engine rather than a synthetic intent: every roast level,
    every archetype, fresh and stale, must produce something that passes."""
    from advisor import engine, generate

    profiles = engine.load_profiles(ROOT / "data")
    for roast in ("light", "medium-light", "medium", "medium-dark", "dark"):
        for roast_date in (None, str(clock.today() - timedelta(days=2)),
                           str(clock.today() - timedelta(days=200))):
            coffee = {"id": "t", "name": "T", "roastLevel": roast}
            if roast_date:
                coffee["roastDate"] = roast_date
            g = engine.recommend(coffee, profiles, None).get("generated")
            assert g, (roast, roast_date)
            generate.self_check(g["profile"])   # raises if it drifted out of range


@contextlib.contextmanager
def _chooser():
    """The web app against a mock machine, with one saved coffee and two versions
    of its profile on the machine, alike but for their phases."""
    from http.server import ThreadingHTTPServer

    from advisor import store, web

    httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    store.save_coffee(data_dir, {"name": "Invented Hill", "roaster": "Nobody", "roastLevel": "light"})
    for shape, source in (("flat", "community"), ("bloom", "generated"), ("other", "stock")):
        raw = {"name": shape, "phases": [{"type": shape}]}
        machine._save_both(data_dir, source, shape, raw, raw)
        if shape != "other":
            httpd.state.add_profile({**raw, "name": "Invented Hill · Nobody" + (" v2" if shape == "bloom" else "")})
    ids = {p["name"]: p["id"] for p in httpd.state.profiles}
    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": host})
    app = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=app.serve_forever, daemon=True).start()

    def choose(profile="", source="", coffee="invented-hill-nobody"):
        r = httpx.post(f"http://127.0.0.1:{app.server_address[1]}/api/active-coffee", timeout=30,
                       json={"coffeeId": coffee, "profileName": profile, "profileSource": source})
        assert r.status_code == 200, r.text
        assert (shots.get_active_coffee(data_dir) or {}).get("coffeeId", "") == coffee, "the filing must be saved"
        return r.json().get("machine")

    def posts():
        return [path for method, path, _ in httpd.state.requests if method == "POST"]

    try:
        yield choose, posts, httpd, handler, ids
    finally:
        app.shutdown()
        app.server_close()
        httpd.shutdown()
        httpd.server_close()


def test_choosing_a_coffee_switches_the_machine_to_the_chosen_version():
    first, second = "Invented Hill · Nobody", "Invented Hill · Nobody v2"
    with _chooser() as (choose, posts, httpd, _, ids):
        assert choose() == {"status": "selected", "message": f"The machine is now on '{second}'."}
        assert posts() == [f"/api/profile-select/{ids[second]}"]
        assert choose()["status"] == "selected" and len(posts()) == 1, "already on it: no POST"
        assert choose("flat", "community")["status"] == "selected"
        assert httpd.state.selected_id == ids[first]
        assert choose()["status"] == "selected" and len(posts()) == 2, "no profile named: keep it"
        assert choose("bloom", "generated")["status"] == "selected"
        assert httpd.state.selected_id == ids[second]
        # Other phases than any version on the machine: it needs pushing.
        assert choose("other", "stock") == {
            "status": "needsPush", "message": f"This profile for '{first}' isn't on the machine yet."}
        assert len(posts()) == 3


def test_choosing_a_coffee_sends_nothing_when_it_should_not():
    with _chooser() as (choose, posts, httpd, handler, ids):
        assert choose(coffee="") is None, "clearing"
        httpd.state.profiles = [p for p in httpd.state.profiles if "Hill" not in p["name"]]
        assert choose() == {"status": "needsPush",
                            "message": "'Invented Hill · Nobody' isn't on the machine yet."}
        assert posts() == []
    with _chooser() as (choose, posts, httpd, handler, ids):
        for flag in ("brewActive", "brewSwitchState"):
            httpd.state.script = [{"profileId": "1", flag: True}]
            assert choose() == {"status": "busy",
                                "message": "A shot is running, so the machine wasn't switched."}
        assert posts() == []
    with _chooser() as (choose, posts, httpd, handler, ids):
        choose()                                      # leaves a cached profile list behind
        handler.machine_host = "127.0.0.1:9"
        assert choose()["status"] == "offline", "a cached list is not an answer"
        assert len(posts()) == 1


def test_choosing_a_coffee_never_acts_on_what_it_could_not_read():
    def failing(httpd, prefix):
        class Flaky(httpd.RequestHandlerClass):
            def do_GET(self):
                if self.path.startswith(prefix):
                    self._json({"error": "timed out"}, status=500)
                else:
                    super().do_GET()

        httpd.RequestHandlerClass = Flaky

    # Status answers, the list doesn't, and an earlier list is cached.
    with _chooser() as (choose, posts, httpd, handler, ids):
        assert machine.list_profiles(handler.machine_host, handler.data_dir)
        failing(httpd, "/api/profiles/all")
        assert choose()["status"] == "offline"
        assert posts() == []
    # A version that wouldn't give up its body may be the one chosen.
    with _chooser() as (choose, posts, httpd, _, ids):
        failing(httpd, "/api/profile/")
        assert choose("flat", "community")["status"] == "offline"
        assert posts() == []
    # The shot starts after the first status read.
    with _chooser() as (choose, posts, httpd, _, ids):
        httpd.state.script = [{"profileId": "1"}, {"profileId": "1", "brewActive": True}]
        assert choose()["status"] == "busy"
        assert posts() == []


def test_a_switch_the_machine_never_confirms_is_reported():
    with _chooser() as (choose, posts, httpd, _, ids):
        # The status keeps naming the old profile.
        httpd.state.script = [{"profileId": "1"}]
        handler_cls = httpd.RequestHandlerClass

        class Deaf(handler_cls):
            def do_POST(self):
                self._log_request()
                self._json({})

        httpd.RequestHandlerClass = Deaf
        assert choose() == {"status": "failed",
                            "message": "The machine didn't confirm the switch. Check its screen."}
        assert len(posts()) == 1


def test_capture_records_a_simulated_shot():
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")

    # speed the detector up for the test
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/brew")   # arm the simulated shot
    # let the watcher walk the brew script and finalize the shot
    deadline = time.time() + 6
    recs = []
    while time.time() < deadline:
        recs = shots.list_shots(data_dir, "ky-kebero-tsuk")
        if recs:
            break
        time.sleep(0.2)
    w.stop()

    assert recs, "no shot was recorded from the simulated brew"
    s = recs[0]
    assert s["profileName"] == "Blooming espresso"
    assert s["diagnosis"]["headline"] and s["diagnosis"]["evidence"]
    assert w.snapshot()["lastShot"]["diagnosis"] == s["diagnosis"]
    assert s["peakPressureBar"] and s["peakPressureBar"] >= 8.0
    assert s["finalWeightGrams"] and s["finalWeightGrams"] >= 40
    assert s["trace"]["pressure"], "trace should carry the pressure curve"
    assert s["trace"]["weight"], "trace should carry the weight curve"
    # This firmware sends no flow field, so the column is present but empty —
    # a missing metric, not a broken sensor.
    assert all(v is None for v in s["trace"]["flow"]), "firmware 15a737d reports no flow"


def test_a_shot_after_a_push_records_the_pushed_dose_and_yield():
    httpd, host = mock_gaggiuino.start_in_thread()
    # The mock's status always names this profile, so the push has to keep the name.
    httpd.state.profiles.clear()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    raw = json.loads(BLOOMING_RAW.read_text())
    machine._save_both(data_dir, "community", raw["name"],
                       sync.normalize_profile(raw, "community"), raw)
    pushed = machine.push_prepared(machine.prepare_push(
        host, data_dir, "community", raw["name"], params={"doseGrams": 17.5, "yieldGrams": 45}))
    assert pushed["status"] == "pushed", pushed

    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1
    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/brew")
    deadline = time.time() + 6
    while not shots.list_shots(data_dir) and time.time() < deadline:
        time.sleep(0.2)
    w.stop()

    (s,) = shots.list_shots(data_dir)
    assert s["settings"]["doseGrams"] == 17.5 and s["settings"]["targetYieldGrams"] == 45, s["settings"]
    assert len(s["settings"]["profileKey"]) == 12


def _finished_shot(data_dir, profile_name, truncated=False):
    """The record saved for a shot started with `profile_name` on the machine."""
    w = capture.Watcher(data_dir, "127.0.0.1:9")
    meta = w._start_meta({"profileName": profile_name})
    builder = capture._ShotBuilder()
    for i in range(300):
        builder.add({"pressure": 9.0, "temperature": 93.0, "weight": i / 10, "flow": None},
                    now=i / 10)
    w._finish(builder, meta, truncated=truncated)
    (saved,) = shots.list_shots(data_dir)
    return saved


def test_settings_are_unknown_rather_than_guessed():
    nothing = {"profileKey": None, "targetYieldGrams": None, "doseGrams": None}
    assert _finished_shot(pathlib.Path(tempfile.mkdtemp()), "Never synced")["settings"] == nothing


def test_a_target_yield_of_zero_is_none_set():
    data_dir = pathlib.Path(tempfile.mkdtemp())
    raw = json.loads(BLOOMING_RAW.read_text())
    profile = {**sync.normalize_profile(raw, "community"), "targetWeightGrams": 0}
    machine._save_both(data_dir, "community", raw["name"], profile, raw)
    assert _finished_shot(data_dir, raw["name"])["settings"]["targetYieldGrams"] is None


def test_the_profile_key_ignores_dose_and_yield_and_survives_truncation():
    raw = json.loads(BLOOMING_RAW.read_text())
    keys = []
    for target, truncated in ((36, False), (45, True)):
        data_dir = pathlib.Path(tempfile.mkdtemp())
        profile = {**sync.normalize_profile(raw, "community"), "targetWeightGrams": target}
        machine._save_both(data_dir, "community", raw["name"], profile, {**raw, "recipe": {}})
        saved = _finished_shot(data_dir, raw["name"], truncated)
        assert saved["settings"]["targetYieldGrams"] == target
        assert saved["settings"]["doseGrams"] is None
        keys.append(saved["settings"]["profileKey"])
    assert saved["anomalies"] == ["truncated"] and keys[0] == keys[1]


def test_the_newer_of_the_pushed_and_stock_copies_gives_the_settings():
    import os

    raw = json.loads(BLOOMING_RAW.read_text())
    profile = sync.normalize_profile(raw, "community")
    for newer, expected in (("stock", 40), ("pushed", 45)):
        data_dir = pathlib.Path(tempfile.mkdtemp())
        for source, grams, dose in (("pushed", 45, 18), ("stock", 40, 16)):
            machine._save_both(data_dir, source, raw["name"],
                               {**profile, "targetWeightGrams": grams},
                               {**raw, "recipe": {"coffeeIn": dose}})
            path = data_dir / "profiles" / source / machine.safe_filename(raw["name"])
            os.utime(path, (2000, 2000) if source == newer else (1000, 1000))
        settings = _finished_shot(data_dir, raw["name"])["settings"]
        assert settings["targetYieldGrams"] == expected, (newer, settings)
        assert settings["doseGrams"] == (16 if newer == "stock" else 18)
        assert machine.resolve_profile(data_dir, "machine", raw["name"])["targetWeightGrams"] == 45


def test_a_failed_settings_lookup_still_saves_the_shot():
    real = machine.load_profile_file

    def boom(*a):
        raise OSError("unreadable")

    machine.load_profile_file = boom
    try:
        saved = _finished_shot(pathlib.Path(tempfile.mkdtemp()), "Blooming espresso")
    finally:
        machine.load_profile_file = real
    assert saved["profileName"] == "Blooming espresso"
    assert set(saved["settings"].values()) == {None}


def test_capture_samples_fast_and_evenly():
    """Diagnosis differentiates the weight curve to recover flow, so sample rate
    is the limit on how well a shot can be read. Two self-inflicted problems used
    to cap it at 3 Hz: a fresh TCP connection per poll, and waiting a full
    interval *after* the request. A third put a 1s hole at the shot start, where
    the pressure ramp lives, by choosing the cadence before reading the sample."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "rate-test", "Rate", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.5, 1

    w = capture.Watcher(data_dir, host)          # default cadence, not a test override
    w.start()
    httpx.post(f"http://{host}/_sim/brew")
    deadline = time.time() + 10
    recs = []
    while time.time() < deadline:
        recs = shots.list_shots(data_dir, "rate-test")
        if recs:
            break
        time.sleep(0.2)
    w.stop()

    assert recs, "no shot captured"
    s = recs[0]
    assert s["sampleRateHz"] and s["sampleRateHz"] >= 6.0, f"only {s['sampleRateHz']} Hz"

    t = s["trace"]["t"]
    gaps = [t[i + 1] - t[i] for i in range(len(t) - 1)]
    # No idle-cadence hole anywhere, least of all at the start.
    assert max(gaps) < 0.5, f"a {max(gaps):.2f}s gap in the trace"


def test_steaming_is_not_recorded_as_a_shot():
    """Steam pressure clears the brew threshold; only steamSwitchState rules it out."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/steam")
    time.sleep(3)
    w.stop()
    assert shots.list_shots(data_dir, "ky-kebero-tsuk") == [], "a steam cycle was logged as a shot"


def test_stuck_brew_switch_is_capped_and_not_filed_as_a_phantom_shot():
    """The 2026-09-05 failure: the switch is a toggle, so brewSwitchState never
    cleared, the shot never finalized, and every later shot was blocked.

    The cap still fires. What changed is what happens next: with no flow and no
    weight there was no extraction, so the trace trims back to its start and
    MIN_SHOT_SECONDS rejects it rather than filing four minutes of 13 bar and
    zero grams as a shot. The fault itself is not lost — the over-pressure watch
    reports it live, which is the instrument that matters here.
    """
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1
    capture.MAX_SHOT_S, capture.OVER_PRESSURE_GRACE = 2.0, 0.5

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/stuck")
    time.sleep(6)
    snap = w.snapshot()
    w.stop()

    # No phantom shot, and — the actual 2026-09-05 bug — not wedged either:
    # the loop finalized and went back to idle instead of accumulating forever.
    assert shots.list_shots(data_dir, "ky-kebero-tsuk") == [], "a no-flow wedge was filed as a shot"
    assert snap["capturing"] is False, "the capture loop never finalized"

    # The 13 bar is still reported, which is the whole point of watching.
    kinds = {x["kind"] for x in snap["warnings"]}
    assert "overPressure" in kinds, snap["warnings"]


def test_a_dead_tail_is_ended_and_trimmed_with_the_switch_left_on():
    """A shot that finishes while the switch is still up closes seconds after
    the water stops, and the flat tail never reaches disk."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1
    capture.MAX_SHOT_S, capture.IDLE_TIMEOUT_S = 60.0, 1.5

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/plateau")
    deadline = time.time() + 12
    recs = []
    while time.time() < deadline:
        recs = shots.list_shots(data_dir, "ky-kebero-tsuk")
        if recs:
            break
        time.sleep(0.2)
    w.stop()

    assert recs, "flow stopping should have ended the shot"
    s = recs[0]
    # Ended on the dead tail, well before the cap.
    assert s["durationSeconds"] < capture.MAX_SHOT_S / 2, s["durationSeconds"]
    assert s["finalWeightGrams"] and s["finalWeightGrams"] >= 30
    # The record is clean: the tail was trimmed, so there is nothing wrong with
    # it. How it ended is recorded as information, not as a fault.
    assert not s.get("anomalies"), s.get("anomalies")
    assert s["endedOn"] == capture.END_FLOW_IDLE, s["endedOn"]
    assert s["trimmedSamples"] > 0, "the flat tail should have been trimmed"


def test_watcher_reports_why_it_cannot_connect():
    """An unreachable machine must say so, not just read as offline."""
    data_dir = pathlib.Path(tempfile.mkdtemp())
    w = capture.Watcher(data_dir, "127.0.0.1:9", idle_interval=0.1)  # discard port
    w.start()
    time.sleep(1.5)
    snap = w.snapshot()
    w.stop()
    assert snap["online"] is False
    assert snap["host"] == "127.0.0.1:9"
    assert snap["lastError"], "offline with no reason is the bug this fixes"


def test_a_failed_diagnosis_or_save_never_loses_the_shot():
    import logging

    from advisor import diagnose

    data_dir = pathlib.Path(tempfile.mkdtemp())
    w = capture.Watcher(data_dir, "127.0.0.1:9")
    logged = []
    handler = logging.Handler()
    handler.emit = lambda record: logged.append(record.getMessage())
    logging.getLogger("advisor").addHandler(handler)
    real_for_shot, real_save = diagnose.for_shot, shots.save_shot

    def boom(*a, **kw):
        raise RuntimeError("boom")

    try:
        diagnose.for_shot = boom
        w._unsaved.append(("bean", {"timestamp": "1"}))
        w._save_pending()
        (saved,) = shots.list_shots(data_dir)
        assert "diagnosis" not in saved
        assert any("diagnose" in m for m in logged), logged

        # The disk is full once: the retry saves it, verdict and all.
        diagnose.for_shot, shots.save_shot = real_for_shot, boom
        w._unsaved.append(("bean", {"timestamp": "2"}))
        w._save_pending()
        shots.save_shot = real_save
        w._save_pending()
        newest = shots.list_shots(data_dir)[0]
        assert newest["timestamp"] == "2" and newest["diagnosis"]["headline"]
        assert len(shots.list_shots(data_dir)) == 2
    finally:
        diagnose.for_shot, shots.save_shot = real_for_shot, real_save
        logging.getLogger("advisor").removeHandler(handler)


def test_rating_a_shot_replaces_its_automatic_diagnosis():
    import threading
    from http.server import ThreadingHTTPServer

    from advisor import web

    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.save_shot(data_dir, "bean", {"timestamp": "1", "diagnosis": {"headline": "old"}})
    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": "127.0.0.1:9"})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        r = httpx.post(f"http://127.0.0.1:{httpd.server_address[1]}/api/shots/rate",
                       json={"timestamp": "1", "rating": 4})
        assert r.status_code == 200, r.text
        (saved,) = shots.list_shots(data_dir)
        assert saved["diagnosis"]["headline"] == r.json()["diagnosis"]["headline"] != "old"
        assert saved["diagnosis"]["evidence"] and "facts" not in saved["diagnosis"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_gemini_reads_only_what_the_word_list_cannot_and_the_note_is_never_lost():
    import os
    from http.server import ThreadingHTTPServer

    from advisor import vision, web

    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.save_shot(data_dir, "bean", {"timestamp": "1"})
    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": "127.0.0.1:9"})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    calls, during = [], []

    def read(note):
        calls.append(note)
        assert shots.list_shots(data_dir)[0]["notes"] == note, "saved before asking"
        for edit in during:
            shots.annotate_shot(data_dir, "1", notes=edit)
        if "boom" in note:
            raise RuntimeError("secret detail")
        return [] if "odd" in note else ["sour"]

    def save(note, ts="1"):
        r = httpx.post(f"http://127.0.0.1:{httpd.server_address[1]}/api/shots/rate",
                       json={"timestamp": ts, "notes": note})
        return r.json()

    def saved():
        return shots.list_shots(data_dir)[0]

    real, key = vision.read_taste_note, os.environ.pop("GEMINI_API_KEY", None)
    vision.read_taste_note = read
    try:
        save("kind of lemon juice")
        assert calls == [] and saved()["notes"] == "kind of lemon juice"
        os.environ["GEMINI_API_KEY"] = "dummy"
        assert "No shot" in save("lemon juice", ts="2")["error"] and calls == []
        save("sour")
        assert calls == []
        for _ in range(2):
            assert save("kind of lemon juice")["diagnosis"]["taste"] == ["sour"]
        assert calls == ["kind of lemon juice"]
        assert saved()["tasteRead"] == {"note": "kind of lemon juice", "tastes": ["sour"]}
        assert shots.shot_summary(saved())["tasteRead"] == saved()["tasteRead"]

        for _ in range(2):
            save("odd one")
        assert calls[1:] == ["odd one"] and saved()["tasteRead"]["tastes"] == []

        r = save("boom juice")
        assert r["tasteError"].startswith("Saved.") and "secret" not in str(r)
        assert saved()["notes"] == "boom juice" and r["diagnosis"]["taste"] == []

        during.append("bitter")
        for note in ("lemonade", "boom again"):
            assert save(note)["diagnosis"]["taste"] == ["bitter"], note
        during.clear()

        shots.annotate_shot(data_dir, "1", notes="never read")
        n = len(calls)
        httpx.post(f"http://127.0.0.1:{httpd.server_address[1]}/api/shots/rate",
                   json={"timestamp": "1", "grindSetting": "5"})
        assert len(calls) == n, "a grind-only save asks nothing"

        assert save("")["diagnosis"]["taste"] == [] and len(calls) == n
    finally:
        vision.read_taste_note = real
        os.environ.pop("GEMINI_API_KEY", None)
        if key is not None:
            os.environ["GEMINI_API_KEY"] = key
        httpd.shutdown()
        httpd.server_close()


def test_a_verdict_is_saved_changed_cleared_and_checked():
    import threading
    from http.server import ThreadingHTTPServer

    from advisor import web

    data_dir = pathlib.Path(tempfile.mkdtemp())
    first, second = "2026-09-19T10:00:00+03:00", "2026-09-20T10:00:00+03:00"
    shots.save_shot(data_dir, "bean", {"timestamp": first})
    shots.save_shot(data_dir, "bean", {"timestamp": second})
    touched = []
    power = type("P", (), {"touch": lambda self: touched.append(1),
                           "snapshot": lambda self: {"configured": False}})()
    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": "127.0.0.1:9",
                                          "power": power})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(path="verdict", **body):
        return httpx.post(f"{base}/api/shots/{path}", json=body)

    def saved(ts=second):
        rec = next(s for s in shots.list_shots(data_dir) if s["timestamp"] == ts)
        return {k: rec[k] for k in ("verdict", "comparedTo", "grindSetting", "grindSource") if k in rec}

    answer = {"timestamp": second, "verdict": "better", "comparedTo": first}
    # The page names the compared shot's day by these, not by the browser's clock.
    today, yesterday = httpx.get(f"{base}/api/machine").json()["days"]
    assert today == str(clock.today()) and yesterday == str(clock.today() - timedelta(days=1))
    try:
        r = post(**answer, grindSetting="12", grindSource="carried")
        assert r.status_code == 200 and r.json()["ok"], r.text
        assert r.json()["recentShots"][0]["verdict"] == "better"
        assert saved() == {"verdict": "better", "comparedTo": first,
                           "grindSetting": "12", "grindSource": "carried"}
        assert touched
        # Changing the answer doesn't relabel the number.
        assert post(**{**answer, "verdict": "worse"}, grindSetting="12").status_code == 200
        assert saved()["verdict"] == "worse" and saved()["grindSource"] == "carried"
        assert post(timestamp=second, verdict=None).status_code == 200
        assert saved() == {"grindSetting": "12", "grindSource": "carried"}

        assert post("rate", timestamp=second, grindSetting="11", grindSource="typed").status_code == 200
        assert saved() == {"grindSetting": "11", "grindSource": "typed"}
        assert post("rate", timestamp=second, grindSetting="11").status_code == 200
        assert saved()["grindSource"] == "typed"
        assert post("rate", timestamp=second, grindSetting="9", grindSource="guess").status_code == 400
        assert saved()["grindSetting"] == "11"
        assert post("rate", timestamp=second, grindSetting="").status_code == 200
        assert saved() == {}

        # The grind's own Save sends nothing else, so nothing else changes.
        kept = {"rating": 4, "notes": "sweet", "yieldGrams": 36.5, "profileName": "Zer0"}
        assert post("rate", timestamp=second, **kept).status_code == 200
        assert post("rate", timestamp=second, grindSetting="8", grindSource="typed").status_code == 200
        rec = shots.list_shots(data_dir)[0]
        assert {k: rec[k] for k in kept} == kept and rec["grindSetting"] == "8"
        assert post("rate", timestamp=second, grindSetting="").status_code == 200

        for bad, status in (
            ({**answer, "verdict": "great"}, 400),
            ({**answer, "verdict": ["better"]}, 400),
            ({**answer, "comparedTo": 5}, 400),
            ({**answer, "timestamp": 5}, 400),
            ({**answer, "grindSource": "guess"}, 400),
            ({**answer, "grindSetting": ["12"]}, 400),
            ({"timestamp": second}, 400),                       # no verdict at all
            ({**answer, "timestamp": "2026-01-01T00:00:00"}, 404),
            ({**answer, "timestamp": first}, 400),              # nothing before it
            ({**answer, "comparedTo": "2026-09-18T10:00:00"}, 409),
        ):
            r = post(**bad)
            assert r.status_code == status and r.json()["error"], (bad, r.text)
        for raw in (b"[1]", b"{not json", b""):
            assert httpx.post(f"{base}/api/shots/verdict", content=raw).status_code == 400, raw
        r = post(**{**answer, "comparedTo": None})
        assert r.json()["error"] == "A newer shot came in. Check which one you're comparing."
        r = httpx.post(f"{base}/api/shots/verdict", json=answer,
                       headers={"Origin": "http://evil.example"})
        assert r.status_code == 403
        assert saved() == {}
        # Clearing works with nothing to compare with.
        assert post(timestamp=first, verdict=None).status_code == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def _card_shot(shot_id, when, pour_to=37.0, seconds=30):
    """A memory-card shot: integers scaled by ten, opening on an un-tared cup."""
    n = seconds * 2
    weight = [2501] * 6 + [round(10 * pour_to * i / (n - 7)) for i in range(n - 6)]
    flat = lambda v: [v] * n  # noqa: E731
    return {
        "id": shot_id, "timestamp": int(when.timestamp()), "duration": seconds * 10,
        "profile": {"id": 1, "name": "IUIUIU Classic"},
        "datapoints": {
            "timeInShot": [i * 5 for i in range(n)], "pressure": flat(90), "pumpFlow": flat(23),
            "weightFlow": flat(15), "temperature": flat(925), "shotWeight": weight,
            "waterPumped": flat(0), "targetTemperature": flat(930),
            "targetPumpFlow": flat(0), "targetPressure": flat(90),
        },
    }


def test_the_memory_card_fills_in_only_what_live_capture_missed():
    from datetime import datetime, timedelta

    from advisor import card, clock

    capture.MIN_SHOT_SECONDS = 5.0      # other tests here lower it
    httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    seen = datetime(2026, 12, 5, 15, 17, 15, tzinfo=clock.LOCAL)
    shots.save_shot(data_dir, "olle", {"timestamp": seen.isoformat(), "durationSeconds": 28.4,
                                       "finalWeightGrams": 41.1})
    httpd.state.card = {
        1: _card_shot(1, datetime(1970, 1, 2, tzinfo=clock.LOCAL)),
        3: _card_shot(3, seen - timedelta(seconds=30)),       # the recorded one, stamped at its start
        4: _card_shot(4, seen + timedelta(seconds=75)),       # pulled right after, missed
        5: _card_shot(5, seen + timedelta(hours=1), seconds=3),
    }

    found = card.scan(host, data_dir)
    assert {f["id"]: f["status"] for f in found} == {5: "short", 4: "new", 3: "have", 1: "undated"}
    assert len(shots.list_shots(data_dir)) == 1, "looking must not save"

    assert card.save_new(data_dir, found) == 1
    (got,) = shots.list_shots(data_dir, shots.UNASSIGNED)
    assert got["machineShotId"] == 4 and got["durationSeconds"] == 30.0
    assert got["finalWeightGrams"] == 37.0 and got["peakPressureBar"] == 9.0
    assert got["targetTemperatureC"] == 93.0 and got["trace"]["t"][-1] == 29.5
    assert got["diagnosis"]["headline"]

    # Running it again finds nothing new.
    assert card.save_new(data_dir, card.scan(host, data_dir)) == 0


def test_firmware_without_shot_history_is_reported_not_guessed_at():
    from advisor import card

    httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    assert card.scan(host, data_dir) == []          # an empty card is not an error
    httpd.state.card = {40: None}                   # counted, but every file is a 404
    try:
        card.scan(host, data_dir)
    except card.CardError as exc:
        assert "40 saved shots" in str(exc), exc
    else:
        raise AssertionError("unreadable shots passed for an empty card")
    httpd.state.card = {1: {"id": 1, "unexpected": True}}
    try:
        card.scan(host, data_dir)
    except card.CardError:
        return
    raise AssertionError("an unknown format was accepted")


def test_card_shots_are_read_one_at_a_time_on_new_connections():
    httpd, host = mock_gaggiuino.start_in_thread()
    now = clock.now()
    httpd.state.card = {i: _card_shot(i, now) for i in (1, 2, 3)}
    card.READ_PAUSE_S = 0.1
    try:
        began = time.monotonic()
        card.scan(host, pathlib.Path(tempfile.mkdtemp()))
        assert time.monotonic() - began >= 0.3, "no pause between shot reads"
    finally:
        card.READ_PAUSE_S = 0
    assert len(httpd.state.requests) == 4
    assert all(m == "GET" and c == "close" for m, _, c in httpd.state.requests), httpd.state.requests


def _card_of(*ids):
    """A mock whose card holds shots `ids`, ten minutes apart, and an empty log."""
    capture.MIN_SHOT_SECONDS = 5.0
    httpd, host = mock_gaggiuino.start_in_thread()
    start = clock.now() - timedelta(days=1)
    httpd.state.card = {i: _card_shot(i, start + timedelta(minutes=10 * i)) for i in ids}
    return httpd, host, pathlib.Path(tempfile.mkdtemp()), start


def _imported(data_dir):
    return sorted(s["machineShotId"] for s in shots.list_shots(data_dir) if "machineShotId" in s)


def _last_id(data_dir):
    return json.loads((data_dir / "state" / "card_import.json").read_text())["lastId"]


def _opened(httpd):
    """The shot ids read since the last call."""
    ids = [int(p.rsplit("/", 1)[-1]) for _, p, _ in httpd.state.requests
           if p.startswith("/api/shots/") and not p.endswith("latest")]
    httpd.state.requests.clear()
    return ids


def _card_error(host, data_dir):
    try:
        card.check_new(host, data_dir, lambda: True)
    except card.CardError:
        return
    raise AssertionError("an unreadable card passed")


def test_a_check_saves_only_what_was_missed_and_then_opens_only_the_newest():
    httpd, host, data_dir, start = _card_of(1, 2, 3)
    seen = start + timedelta(minutes=20, seconds=30)
    shots.save_shot(data_dir, "olle", {"timestamp": seen.isoformat(), "durationSeconds": 30.0})
    assert card.check_new(host, data_dir, lambda: True) == 2
    assert _imported(data_dir) == [1, 3] and _last_id(data_dir) == 3
    assert {m for m, _, _ in httpd.state.requests} == {"GET"}
    _opened(httpd)
    assert card.check_new(host, data_dir, lambda: True) == 0
    assert _opened(httpd) == [3]


def test_a_check_leaves_the_card_alone_when_it_may_not_read():
    httpd, host, data_dir, _ = _card_of(1)
    assert card.check_new(host, data_dir, lambda: False) == 0
    assert httpd.state.requests == []


def test_a_deleted_shot_is_passed_over():
    httpd, host, data_dir, _ = _card_of(1, 3)
    assert card.check_new(host, data_dir, lambda: True) == 2
    assert _imported(data_dir) == [1, 3] and _last_id(data_dir) == 3
    assert _opened(httpd) == [3, 1, 2, 3], "newest first, and again after a 404"


def test_an_unreadable_card_is_an_error_and_remembers_nothing():
    httpd, host, data_dir, _ = _card_of(1, 2)
    httpd.state.card_reads_left = 0
    _card_error(host, data_dir)
    assert shots.list_shots(data_dir) == []
    assert not (data_dir / "state" / "card_import.json").exists()


def test_a_card_dropping_out_partway_is_finished_by_the_next_check():
    httpd, host, data_dir, _ = _card_of(1, 2, 3, 4)
    httpd.state.card_reads_left = 2          # the newest and shot 1
    _card_error(host, data_dir)
    assert _imported(data_dir) == [1, 4] and _last_id(data_dir) == 1
    httpd.state.card_reads_left = None
    assert card.check_new(host, data_dir, lambda: True) == 2
    assert _imported(data_dir) == [1, 2, 3, 4] and _last_id(data_dir) == 4


def test_a_timeout_partway_keeps_what_was_read():
    httpd, host, data_dir, _ = _card_of(1, 2, 3)
    real = card._get

    def stalls(client, host, path, *rest):
        if path == "2":
            raise httpx.ReadTimeout("card stalled")
        return real(client, host, path, *rest)

    card._get = stalls
    try:
        card.check_new(host, data_dir, lambda: True)
    except httpx.ReadTimeout:
        pass
    else:
        raise AssertionError("the timeout was swallowed")
    finally:
        card._get = real
    assert _imported(data_dir) == [1, 3] and _last_id(data_dir) == 1


def test_a_replaced_card_is_read_from_the_start():
    httpd, host, data_dir, start = _card_of(1, 2, 3)
    assert card.check_new(host, data_dir, lambda: True) == 3
    httpd.state.card = {}                                   # wiped
    assert card.check_new(host, data_dir, lambda: True) == 0
    assert _last_id(data_dir) == 0
    httpd.state.card = {i: _card_shot(i, start + timedelta(hours=2 + i)) for i in (1, 2)}
    assert card.check_new(host, data_dir, lambda: True) == 2
    assert _last_id(data_dir) == 2 and len(shots.list_shots(data_dir)) == 5


def test_a_check_stopped_for_a_shot_resumes_later():
    httpd, host, data_dir, _ = _card_of(1, 2, 3, 4)
    answers = iter([True, True, True])       # the start, the newest, shot 1
    assert card.check_new(host, data_dir, lambda: next(answers, False)) == 2
    assert _opened(httpd) == [4, 1] and _last_id(data_dir) == 1
    assert card.check_new(host, data_dir, lambda: True) == 2
    assert _imported(data_dir) == [1, 2, 3, 4]


def test_a_shot_in_an_unknown_format_does_not_block_the_others():
    httpd, host, data_dir, _ = _card_of(1, 2, 3)
    httpd.state.card[2] = {"id": 2, "unexpected": True}
    assert card.check_new(host, data_dir, lambda: True) == 2
    assert _imported(data_dir) == [1, 3] and _last_id(data_dir) == 3


def test_a_missed_shot_right_after_an_already_checked_one_is_not_lost():
    httpd, host, data_dir, start = _card_of(1)
    seen = start + timedelta(minutes=10, seconds=30)
    shots.save_shot(data_dir, "olle", {"timestamp": seen.isoformat(), "durationSeconds": 30.0})
    assert card.check_new(host, data_dir, lambda: True) == 0
    httpd.state.card[2] = _card_shot(2, start + timedelta(minutes=11, seconds=15))
    assert card.check_new(host, data_dir, lambda: True) == 1
    assert _imported(data_dir) == [2]


def _until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "gave up waiting"
        time.sleep(0.02)


@contextlib.contextmanager
def _auto_import(host, data_dir, **watcher_args):
    watcher = capture.Watcher(data_dir, host, idle_interval=0.05, active_interval=0.05,
                              **watcher_args)
    auto = card.AutoImport(watcher, settle_s=0.2, min_gap_s=0, tick_s=0.02)
    watcher.start()
    auto.start()
    try:
        yield watcher, auto
    finally:
        auto.stop()
        watcher.stop()


def _card_reads(httpd):
    return [p for _, p, _ in list(httpd.state.requests) if p.startswith("/api/shots/")]


def test_missed_shots_are_imported_by_themselves_without_touching_the_plug():
    httpd, host, data_dir, start = _card_of(1, 2)
    seen = start + timedelta(minutes=10, seconds=30)
    shots.save_shot(data_dir, "olle", {"timestamp": seen.isoformat(), "durationSeconds": 30.0})
    touched = []
    with _auto_import(host, data_dir, on_shot=lambda: touched.append(1)) as (_, auto):
        _until(lambda: _imported(data_dir) == [2])
        assert len(shots.list_shots(data_dir)) == 2, "the recorded one was doubled"
        assert auto.warning() is None and not touched


def test_the_card_is_not_read_while_a_shot_runs():
    httpd, host, data_dir, _ = _card_of(1)
    httpd.state.script = [mock_gaggiuino._frame(9.0, 93.0, 0.0, brewing=True)]
    with _auto_import(host, data_dir) as (watcher, _):
        _until(lambda: watcher.snapshot()["capturing"])
        time.sleep(0.5)                                   # well past the settle time
        assert _card_reads(httpd) == []
        httpd.state.script = [dict(mock_gaggiuino._IDLE)]
        _until(lambda: _imported(data_dir) == [1])


def test_the_watcher_is_idle_only_when_nothing_is_happening():
    httpd, host = mock_gaggiuino.start_in_thread()
    w = capture.Watcher(pathlib.Path(tempfile.mkdtemp()), host, idle_interval=0.05)
    assert not w.idle(), "never seen the machine"
    w.start()
    try:
        _until(w.idle)
        for busy in ({"brewing": True}, {"steaming": True}):
            httpd.state.script = [mock_gaggiuino._frame(0.1, 93.0, 0.0, **busy)]
            _until(lambda: not w.idle())
            httpd.state.script = [dict(mock_gaggiuino._IDLE)]
            _until(w.idle)
        w._unsaved.append((None, {}))
        assert not w.idle(), "a shot is still waiting to be saved"
    finally:
        w.stop()
        w._thread.join(5)
    w._unsaved.clear()
    w._seen -= 60
    assert not w.idle(), "an old sample says nothing about now"


def _restart(httpd):
    """The machine is turned off and on: its upTime starts again."""
    httpd.state.script = [{**mock_gaggiuino._IDLE, "upTime": "3"}]
    httpd.state.script_i = 0


def test_only_a_power_on_counts_as_one():
    booted = threading.Semaphore(0)
    w = capture.Watcher(pathlib.Path(tempfile.mkdtemp()), "a", on_boot=booted.release)

    def boots(up, now, host="a"):
        w._count_connection(host, {} if up is None else {"upTime": up}, now)
        w._seen = now
        return booted.acquire(timeout=0.2)

    assert not boots("500", 1.0), "the app restarted beside a machine that was on"
    assert not boots("530", 31.0), "a slow reply, upTime still rising"
    assert not boots("900", 400.0), "a long WiFi drop"
    assert not boots(None, 401.0) and not boots("junk", 402.0)
    assert boots("5", 410.0), "lower than before: turned off and on"
    assert not boots("35", 440.0), "once per power-on"
    assert not boots("300", 441.0, host="b"), "another address, on a while"
    assert not boots("200", 442.0, host="c"), "lower, but another address"
    assert not boots(None, 443.0, host="d") and not boots("800", 444.0, host="d")
    assert boots("60", 445.0, host="e"), "another address, just turned on"

    first = capture.Watcher(pathlib.Path(tempfile.mkdtemp()), "a", on_boot=booted.release)
    first._count_connection("a", {"upTime": "40"}, 1.0)
    assert booted.acquire(timeout=1), "first sight of a machine that has just come on"


def test_a_failing_or_slow_boot_action_never_holds_up_the_watcher():
    release, ran = threading.Event(), threading.Event()

    def boom():
        ran.set()
        release.wait(5)
        raise RuntimeError("no")

    httpd, host = mock_gaggiuino.start_in_thread()
    _restart(httpd)
    w = capture.Watcher(pathlib.Path(tempfile.mkdtemp()), host, idle_interval=0.05, on_boot=boom)
    w.start()
    try:
        assert ran.wait(5)
        seen = w._seen
        _until(lambda: w._seen > seen)      # still polling while it runs
        release.set()
        seen = w._seen
        _until(lambda: w._seen > seen)      # and after it raised
        assert w._thread.is_alive()
    finally:
        release.set()
        w.stop()
        w._thread.join(5)
        httpd.shutdown()


def test_turning_the_machine_on_selects_the_chosen_coffee():
    from advisor import web

    name = "Invented Hill · Nobody v2"
    with _chooser() as (choose, posts, httpd, handler, ids):
        shots.set_active_coffee(handler.data_dir, "invented-hill-nobody")
        _restart(httpd)
        done = threading.Event()

        def on_boot():
            web.switch_on_boot(handler.data_dir, lambda: handler.machine_host)
            done.set()

        w = capture.Watcher(handler.data_dir, handler.machine_host, idle_interval=0.05, on_boot=on_boot)
        w.start()
        try:
            assert done.wait(10)
        finally:
            w.stop()
            w._thread.join(5)
        assert posts() == [f"/api/profile-select/{ids[name]}"]


def test_turning_the_machine_on_sends_nothing_when_it_should_not():
    from advisor import web

    with _chooser() as (choose, posts, httpd, handler, ids):
        host = lambda: handler.machine_host
        assert web.switch_on_boot(handler.data_dir, host) is None, "no coffee chosen"
        shots.set_active_coffee(handler.data_dir, "invented-hill-nobody")
        httpd.state.script = [{"profileId": "1", "brewActive": True}]
        assert web.switch_on_boot(handler.data_dir, host)["status"] == "busy"
        httpd.state.profiles = [p for p in httpd.state.profiles if "Hill" not in p["name"]]
        assert web.switch_on_boot(handler.data_dir, host)["status"] == "needsPush"
        assert posts() == []


def test_an_offline_machine_is_tried_three_times():
    from advisor import web

    real, web.BOOT_RETRY_S = web.BOOT_RETRY_S, 0.01
    try:
        with _chooser() as (choose, posts, httpd, handler, ids):
            shots.set_active_coffee(handler.data_dir, "invented-hill-nobody")
            tries = []

            def host(answers_on):
                tries.append(1)
                return handler.machine_host if len(tries) >= answers_on else "127.0.0.1:9"

            assert web.switch_on_boot(handler.data_dir, lambda: host(4))["status"] == "offline"
            assert len(tries) == 3 and posts() == []
            tries.clear()
            assert web.switch_on_boot(handler.data_dir, lambda: host(3))["status"] == "selected"
            assert len(posts()) == 1
    finally:
        web.BOOT_RETRY_S = real


def test_only_a_restart_a_long_drop_or_a_new_address_is_a_new_connection():
    w = capture.Watcher(pathlib.Path(tempfile.mkdtemp()), "a")

    def seen(up, now, host="a"):
        w._count_connection(host, {} if up is None else {"upTime": up}, now)
        w._seen = now
        return w.connections

    assert seen("100", 1.0) == 1, "the first"
    assert seen("130", 31.0) == 1, "a brief drop, upTime still rising"
    assert seen(None, 32.0) == 1 and seen("junk", 33.0) == 1
    assert seen("5", 40.0) == 2, "restarted, however brief the drop"
    assert seen("200", 40.0 + capture.RECONNECT_S) == 3, "a long drop"
    assert seen("201", 101.0, host="b") == 4, "another address"


def test_brief_drops_do_not_restart_the_tries_on_an_unreadable_card():
    httpd, host, data_dir, _ = _card_of(1)
    httpd.state.card_reads_left = 0
    with _auto_import(host, data_dir) as (watcher, _):
        fetch, drop = watcher._fetch, threading.Event()

        def flaky():
            if drop.is_set():
                drop.clear()
                raise httpx.ConnectError("stalled")
            return fetch()

        watcher._fetch = flaky

        def tried():  # a drop mid-check only cuts it short: count the shot reads
            return _card_reads(httpd).count("/api/shots/1")

        for n in (1, 2, 3):
            _until(lambda: tried() >= n)
            drop.set()
            _until(lambda: not drop.is_set() and watcher.snapshot()["online"])
        time.sleep(1.5)                                   # past the pause between reads
        assert tried() == 3, "a brief drop reset the count"
        _restart(httpd)                                            # a new event
        _until(lambda: tried() == 6)


def test_an_unreadable_card_warns_capture_carries_on_and_it_clears_on_reconnect():
    httpd, host, data_dir, _ = _card_of(1)
    httpd.state.card_reads_left = 0
    shortest, capture.MIN_SHOT_SECONDS = capture.MIN_SHOT_SECONDS, 0.3
    try:
        with _auto_import(host, data_dir) as (watcher, auto):
            _until(lambda: len(_card_reads(httpd)) == 6)      # three tries, latest + newest
            time.sleep(0.4)
            assert len(_card_reads(httpd)) == 6, "kept trying a bad card"
            assert auto.warning()["kind"] == "cardUnreadable"
            httpd.state.arm_brew()
            _until(lambda: shots.list_shots(data_dir))
            assert auto.warning(), "cleared without a check that worked"
            httpd.state.card_reads_left = None
            _restart(httpd)
            _until(lambda: _imported(data_dir) == [1])
            _until(lambda: auto.warning() is None)
    finally:
        capture.MIN_SHOT_SECONDS = shortest


def test_no_history_or_a_lost_machine_is_not_a_card_warning():
    httpd, host, data_dir, _ = _card_of(1)
    httpd.state.card = None                                   # no /api/shots at all
    with _auto_import(host, data_dir) as (_, auto):
        _until(lambda: _card_reads(httpd))
        time.sleep(0.3)
        assert auto.warning() is None and len(_card_reads(httpd)) == 1

    real, calls = card._get, []

    def switched_off(client, host, path, *rest):
        calls.append(path)
        raise (RuntimeError("a bug") if len(calls) == 1 else httpx.ConnectError("gone"))

    card._get = switched_off
    try:
        with _auto_import(host, data_dir) as (_, auto):
            _until(lambda: len(calls) == 3)                   # the thread outlived both
            assert auto.warning() is None
    finally:
        card._get = real


def test_a_check_cut_short_by_a_shot_is_finished_afterwards():
    httpd, host, data_dir, _ = _card_of(1, 2, 3)
    real = card._get

    def brew_starts(client, host, path, *rest):
        if path == "2" and len(_card_reads(httpd)) < 4:
            httpd.state.script = [mock_gaggiuino._frame(0.1, 93.0, 0.0, steaming=True)]
            time.sleep(0.3)
        return real(client, host, path, *rest)

    card._get = brew_starts
    try:
        with _auto_import(host, data_dir) as (watcher, _):
            _until(lambda: _imported(data_dir) == [1, 3])
            httpd.state.script = [dict(mock_gaggiuino._IDLE)]
            _until(lambda: _imported(data_dir) == [1, 2, 3])
    finally:
        card._get = real


def test_the_automatic_check_stops_at_once():
    w = capture.Watcher(pathlib.Path(tempfile.mkdtemp()), "127.0.0.1:9")
    auto = card.AutoImport(w, tick_s=60)
    auto.start()
    began = time.monotonic()
    auto.stop()
    assert time.monotonic() - began < 1 and not auto._thread.is_alive()


def test_the_page_is_told_when_the_card_cannot_be_read():
    from http.server import ThreadingHTTPServer

    from advisor import web

    class Broken:
        def warning(self):
            return {"level": "warn", "kind": "cardUnreadable", "text": "no card"}

    handler = type("H", (web._Handler,), {"data_dir": pathlib.Path(tempfile.mkdtemp()),
                                          "machine_host": "127.0.0.1:9", "card_import": Broken()})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        got = httpx.get(f"http://127.0.0.1:{httpd.server_address[1]}/api/machine").json()
        assert [w["kind"] for w in got["warnings"]] == ["cardUnreadable"], got
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_card_that_stops_saving_warns_until_the_newest_opens_again():
    httpd, host, data_dir, _ = _card_of(1, 2)
    assert card.check_new(host, data_dir, lambda: True) == 2
    _opened(httpd)
    httpd.state.card_reads_left = 0                           # nothing new, and unreadable
    with _auto_import(host, data_dir) as (watcher, auto):
        _until(lambda: auto.warning())
        assert _last_id(data_dir) == 2
        _until(lambda: len(_card_reads(httpd)) == 6)          # three tries
        _opened(httpd)
        httpd.state.card_reads_left = None
        _restart(httpd)
        _until(lambda: auto.warning() is None)
        time.sleep(0.3)
        assert _opened(httpd) == [2], "exactly one shot read"


def test_a_shot_recorded_live_triggers_a_check_and_is_not_doubled():
    httpd, host, data_dir, _ = _card_of(1)
    shortest, capture.MIN_SHOT_SECONDS = capture.MIN_SHOT_SECONDS, 0.3
    try:
        with _auto_import(host, data_dir):
            _until(lambda: _imported(data_dir) == [1])
            httpd.state.card[2] = _card_shot(2, clock.now() - timedelta(seconds=29))  # its card copy
            _opened(httpd)
            time.sleep(0.4)
            assert _card_reads(httpd) == [], "no check was due yet"
            httpd.state.arm_brew()
            _until(lambda: (data_dir / "state" / "card_import.json").exists()
                   and _last_id(data_dir) == 2)
            assert len(shots.list_shots(data_dir)) == 2 and _imported(data_dir) == [1]
    finally:
        capture.MIN_SHOT_SECONDS = shortest


def _live(data_dir, start, began, seconds):
    """A live record as the app saves it: stamped when the shot ended."""
    end = start + timedelta(seconds=began + seconds)
    shots.save_shot(data_dir, "olle", {"timestamp": end.isoformat(), "durationSeconds": seconds})


def test_of_two_shots_a_minute_apart_the_missed_one_is_the_one_imported():
    for recorded, missed in ((1, 2), (2, 1)):
        httpd, host, data_dir, start = _card_of()
        begins = {1: 0, 2: 50}
        httpd.state.card = {i: _card_shot(i, start + timedelta(seconds=b)) for i, b in begins.items()}
        _live(data_dir, start, begins[recorded], 30)
        assert card.check_new(host, data_dir, lambda: True) == 1
        assert _imported(data_dir) == [missed], f"shot {recorded} was the recorded one"


def test_a_record_cut_off_mid_shot_is_not_doubled():
    httpd, host, data_dir, start = _card_of()
    httpd.state.card = {1: _card_shot(1, start, seconds=60)}
    _live(data_dir, start, 0, 15)
    assert card.check_new(host, data_dir, lambda: True) == 0


def test_a_stopped_check_does_not_give_a_missed_shot_the_next_ones_record():
    httpd, host, data_dir, start = _card_of()
    httpd.state.card = {i: _card_shot(i, start + timedelta(seconds=b))
                        for i, b in ((1, 0), (2, 50), (3, 900))}
    _live(data_dir, start, 50, 30)
    answers = iter([True, True, True])        # the start, the newest, shot 1
    card.check_new(host, data_dir, lambda: next(answers, False))
    assert _imported(data_dir) == [1, 3] and _last_id(data_dir) == 1


def test_a_shot_starting_during_the_pause_stops_the_read():
    httpd, host, data_dir, _ = _card_of(1, 2)
    brewing = threading.Event()
    threading.Timer(0.1, brewing.set).start()
    card.READ_PAUSE_S = 0.3
    try:
        assert card.check_new(host, data_dir, lambda: not brewing.is_set()) == 0
    finally:
        card.READ_PAUSE_S = 0
    assert _card_reads(httpd) == ["/api/shots/latest"]
    assert not (data_dir / "state" / "card_import.json").exists()


def test_another_website_cannot_give_the_app_commands():
    """Any page open in a browser on this network can POST here. With no login,
    where the request came from is the only thing separating it from you."""
    import threading
    from http.server import ThreadingHTTPServer

    from advisor import web

    data_dir = pathlib.Path(tempfile.mkdtemp())
    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": "127.0.0.1:9"})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    here = f"127.0.0.1:{httpd.server_address[1]}"

    def post(**headers):
        shots.set_active_coffee(data_dir, "mine", "Mine")
        # text/plain is what a hostile page uses: it needs no CORS preflight.
        r = httpx.post(f"http://{here}/api/active-coffee", content='{"coffeeId": "theirs"}',
                       headers={"Content-Type": "text/plain",
                                **{k.replace("_", "-"): v for k, v in headers.items()}})
        changed = (shots.get_active_coffee(data_dir) or {}).get("coffeeId") != "mine"
        assert changed == (r.status_code != 403), (headers, r.status_code, changed)
        return r.status_code

    try:
        assert post(Origin="https://evil.example") == 403
        assert post(Origin="null") == 403
        assert post(Origin="http://127.0.0.1:1") == 403, "another port is another site"
        assert post(Sec_Fetch_Site="cross-site") == 403
        # DNS rebinding: the site's own domain, pointed at this box.
        assert post(Host="evil.example:8765", Origin="http://evil.example:8765") == 403

        assert post(Origin=f"http://{here}", Sec_Fetch_Site="same-origin") == 200
        for name in ("slimbox:8765", "box.local:8765", "192.0.2.5:8765", "[::1]:8765"):
            assert post(Host=name, Origin=f"http://{name}") == 200, name
        assert post() == 200, "curl and scripts still work"
        assert httpx.get(f"http://{here}/").headers["X-Frame-Options"] == "DENY"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_new_install_fetches_its_own_profiles_once():
    from advisor import sync

    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    calls = []

    def fake(folder):
        calls.append(folder.name)
        if len(calls) == 1:
            raise OSError("no internet yet")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "A.json").write_text("{}")
        return 1

    real = sync.sync_community, sync.sync_stock
    sync.sync_community, sync.sync_stock = fake, lambda h, folder: fake(folder)
    try:
        # Offline at first, and the machine is off: nothing raised, nothing ready.
        assert sync.fill_missing(data_dir, None) == {"community": False, "stock": False}
        assert sync.fill_missing(data_dir, None) == {"community": True, "stock": False}
        # The machine is switched on later.
        assert sync.fill_missing(data_dir, host) == {"community": True, "stock": True}
        # Once there, a library is left alone.
        before = len(calls)
        assert sync.fill_missing(data_dir, host) == {"community": True, "stock": True}
        assert len(calls) == before
    finally:
        sync.sync_community, sync.sync_stock = real


def test_pushing_from_the_web_page_end_to_end():
    """Edit a number, read the preview, confirm, and look at what arrived."""
    import threading
    from http.server import ThreadingHTTPServer

    from advisor import sync, web

    _mock, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    raw = json.loads(BLOOMING_RAW.read_text())
    folder = data_dir / "profiles" / "community"
    folder.mkdir(parents=True)
    assert sync._write_profile(sync.normalize_profile(raw, "community"), folder, "community", raw=raw)

    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": host})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, **body):
        r = httpx.post(f"http://127.0.0.1:{httpd.server_address[1]}{path}", json=body)
        return r.status_code, r.json()

    def on_machine():
        return [p for p in httpx.get(f"http://{host}/_sim/state").json()["profiles"]
                if p["name"].startswith("Guji")]

    bean = {"name": "Guji", "roaster": "Tsuk", "roastLevel": "light"}
    push = {"name": raw["name"], "source": "community", "coffeeName": "Guji", "coffeeRoaster": "Tsuk",
            "temperature": 90, "doseGrams": 18, "yieldGrams": 45}
    try:
        _, rec = post("/api/recommend", **bean)
        saved = rec["savedCoffeeId"]

        _, preview = post("/api/apply", **push)
        assert preview["profile"]["temperature"] == 90, "the preview shows the number you typed"
        assert preview["profile"]["targetWeightGrams"] == 45 and not on_machine()
        _, refused = post("/api/apply", **{**push, "temperature": 120})
        assert refused["boundsOk"] is False

        _, done = post("/api/apply", **push, rememberFor=saved, confirm=True)
        assert done["status"] == "pushed" and done["remembered"]["temperature"] == 90
        (arrived,) = on_machine()
        body = httpx.get(f"http://{host}/api/profile/{arrived['id']}").json()
        assert body["waterTemperature"] == 90 and body["phases"] == raw["phases"]

        # What was pushed is what a later shot is judged against, not the
        # generated profile that carries the same name.
        kept = machine.resolve_profile(data_dir, "machine", "Guji · Tsuk")
        assert kept["source"] == "pushed"
        assert machine.load_raw_profile(data_dir, "pushed", "Guji · Tsuk")["phases"] == raw["phases"]

        # The pinned numbers come back, and the profile from a logged shot can
        # itself be pushed again although the shot calls its source "machine".
        shots.save_shot(data_dir, saved, {"timestamp": "2026-12-01T09:00:00+02:00",
                                          "profileName": "Guji · Tsuk", "profileSource": "machine",
                                          "durationSeconds": 30, "rating": 4})
        _, again = post("/api/recommend", **bean)
        rec = again["recommendation"]
        assert rec["suggestedTemperatureC"] == 90
        from advisor.validation import validate_recommendation
        validate_recommendation(rec)
        ref = rec["recommendedProfile"]
        status, done = post("/api/apply", **{**push, "name": ref["name"], "source": ref["source"],
                                             "temperature": 91}, confirm=True)
        assert status == 200 and done["status"] == "pushed", done
        assert len(on_machine()) == 1, "same shot, so it replaced the old one"
        # A correction sends one number and leaves the rest alone.
        _, done = post("/api/apply", name=ref["name"], source="machine", coffeeName="Guji",
                       coffeeRoaster="Tsuk", temperature=92, confirm=True)
        assert done["status"] == "pushed"
        (arrived,) = on_machine()
        body = httpx.get(f"http://{host}/api/profile/{arrived['id']}").json()
        assert body["waterTemperature"] == 92 and body["globalStopConditions"]["weight"] == 45
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_dropped_connection_mid_frame_does_not_spin():
    import socket
    import threading

    srv = socket.create_server(("127.0.0.1", 0))

    def serve():
        import base64
        import hashlib
        conn, _ = srv.accept()
        req = conn.recv(4096).decode()
        key = req.split("Sec-WebSocket-Key: ")[1].split("\r\n")[0]
        ok = base64.b64encode(hashlib.sha1((key + machine._WS_GUID).encode()).digest()).decode()
        # One whole 200-byte frame, then a header cut off in its length field.
        conn.sendall(f"HTTP/1.1 101 x\r\nSec-WebSocket-Accept: {ok}\r\n\r\n".encode()
                     + b"\x82\x7e\x00\xc8" + b"a" * 200 + b"\x82\x7e")
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    out = []
    t = threading.Thread(target=lambda: out.extend(
        machine.ws_listen(f"127.0.0.1:{srv.getsockname()[1]}", seconds=30)), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "still reading a closed connection"
    assert [len(p) for _, _, p in out] == [200]


def test_a_push_deletes_only_what_the_preview_named():
    """Previewed while the machine was off, confirmed once it was on."""
    from advisor import sync

    httpd, host = mock_gaggiuino.start_in_thread()
    httpd.state.add_profile({"name": "Bean", "waterTemperature": 93, "phases": []})
    data_dir = pathlib.Path(tempfile.mkdtemp())
    raw = json.loads(BLOOMING_RAW.read_text())
    folder = data_dir / "profiles" / "community"
    folder.mkdir(parents=True)
    sync._write_profile(sync.normalize_profile(raw, "community"), folder, "community", raw=raw)
    prepared = machine.prepare_push("127.0.0.1:9", data_dir, "community", raw["name"], "Bean",
                                    {"yieldGrams": 45})
    assert "Replaces" not in machine.describe_push(prepared)
    assert machine.push_prepared({**prepared, "host": host})["status"] == "pushed"
    assert sum(p["name"] == "Bean" for p in httpd.state.profiles) == 2, "nobody agreed to a delete"


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} integration tests passed.")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)
