"""Phase 2 diagnosis tests — synthetic traces, no machine and no real shots.

Each trace is built to exhibit one pattern. The assertions pin *behaviour* (which
change gets recommended, and what must never be recommended), not the specific
thresholds, so retuning a constant against real shots won't cascade into failures.
"""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from advisor import diagnose  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
BLOOMING = json.loads((ROOT / "data" / "profiles" / "community" / "Blooming_espresso.json").read_text())
HZ = 10.0


def _shot(points, **extra):
    """points: [(pressure, weight)] sampled at 10 Hz."""
    t = [i / HZ for i in range(len(points))]
    trace = {
        "t": t,
        "pressure": [p for p, _ in points],
        "weight": [w for _, w in points],
        "flow": [None] * len(points),          # this firmware sends none
        "temperature": [93.0] * len(points),
    }
    return {
        "durationSeconds": round(t[-1], 1),
        "finalWeightGrams": max(w for _, w in points),
        "peakPressureBar": max(p for p, _ in points),
        "sampleRateHz": HZ,
        "trace": trace,
        **extra,
    }


def _gusher():   # 50g in 14s, pressure never builds
    return _shot([(min(4.0, 0.15 * i), max(0.0, (i - 20) * 0.42)) for i in range(140)])


def _choked():   # 55s, only ~19g out, pressure pinned at 9 bar
    return _shot([(9.0 if i > 40 else i * 0.22, max(0.0, (i - 120) * 0.045)) for i in range(550)])


def _on_target():  # 47g in 32s at ~2 g/s, which is what Blooming espresso commands
    return _shot([(min(7.0, 0.175 * i), max(0.0, (i - 90) * 0.205)) for i in range(320)])


def _channeling():
    """A flow spike with a simultaneous pressure sag — water found a crack."""
    pts = []
    w = 0.0
    for i in range(320):
        p = min(7.0, 0.175 * i)
        rate = 0.205
        if 150 <= i < 170:          # the channel opens
            rate, p = 0.75, p - 2.0
        w += rate if i > 90 else 0.0
        pts.append((p, w))
    return _shot(pts)


# ── flow reconstruction ─────────────────────────────────────────────────────────


def test_flow_is_reconstructed_from_the_weight_curve():
    """The firmware sends no flow; predictive weight differentiates back into it."""
    t = [i / HZ for i in range(50)]
    trace = {"t": t, "weight": [i / HZ * 2.0 for i in range(50)]}  # exactly 2 g/s
    flow = diagnose.derive_flow(trace)
    mid = [f for f in flow[10:-10] if f is not None]
    assert mid, "no flow recovered"
    assert all(abs(f - 2.0) < 0.05 for f in mid), f"expected ~2 g/s, got {mid[:5]}"


def test_flow_handles_a_trace_with_no_weight():
    assert diagnose.derive_flow({"t": [0, 1], "weight": [None, None]}) == [None, None]
    assert diagnose.derive_flow({}) == []


# ── taste extraction ────────────────────────────────────────────────────────────


def test_taste_words_are_mined_from_free_text():
    assert "sour" in diagnose.taste_from_notes("a bit sour and thin")
    assert "thin" in diagnose.taste_from_notes("a bit sour and thin")
    assert "bitter" in diagnose.taste_from_notes("Harsh, ashy finish")
    assert diagnose.taste_from_notes("tastes like coffee") == set()
    assert diagnose.taste_from_notes(None) == set()


# ── the verdicts ────────────────────────────────────────────────────────────────


def test_a_gusher_says_grind_finer():
    d = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] == "grind_finer", d["headline"]
    assert d["evidence"]


def test_a_choked_shot_says_grind_coarser():
    d = diagnose.diagnose(_choked(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] == "grind_coarser", d["headline"]


def test_an_on_target_shot_is_left_alone():
    d = diagnose.diagnose(_on_target(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] is None, d["headline"]


def test_channeling_never_recommends_a_grind_change():
    """domain-knowledge.md is explicit: this is distribution, not grind, and
    grinding finer makes it worse."""
    d = diagnose.diagnose(_channeling(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] == "distribution", d["headline"]
    assert "grind" not in (d["change"] or "")

    # Slow *and* sour is the same story even without a detectable spike.
    slow_sour = diagnose.diagnose(_choked(), BLOOMING, target_yield_grams=45.0)
    assert slow_sour["change"] == "grind_coarser"      # bitter/no-taste path
    slow_sour = diagnose.diagnose({**_choked(), "notes": "really sour"}, BLOOMING,
                                  target_yield_grams=45.0)
    assert slow_sour["change"] == "distribution", slow_sour["headline"]


def test_taste_steers_the_recipe_when_timing_is_already_right():
    on_target = _on_target()
    hot = diagnose.diagnose({**on_target, "notes": "sour"}, BLOOMING, target_yield_grams=45.0)
    assert hot["change"] == "recipe_hotter"
    cool = diagnose.diagnose({**on_target, "notes": "bitter"}, BLOOMING, target_yield_grams=45.0)
    assert cool["change"] == "recipe_shorter"    # 45 g of 18 is 1:2.5, so ratio first


def test_without_taste_notes_it_says_so_instead_of_guessing():
    d = diagnose.diagnose(_on_target(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] is None
    assert "note" in d["headline"].lower()
    assert d["confidence"] == "low"


def test_the_cameron_guard_stops_a_third_consecutive_finer():
    """Extraction yield vs grind has a peak (Cameron et al. 2020) — past it,
    finer grinds channel and extract less, so repeating the advice can't work."""
    acted = {"grindSetting": "12", "diagnosis": {"change": "grind_finer"}}
    history = [acted, acted]
    d = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0, history=history)
    assert d["change"] == "dose_or_prep", d["headline"]
    assert any("Cameron" in e or "extract less" in e for e in d["evidence"])

    # One prior "finer" is still fine to repeat.
    d1 = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0,
                           history=[acted])
    assert d1["change"] == "grind_finer"


def test_advice_nobody_acted_on_does_not_count_towards_the_guard():
    """Every saved shot gets a verdict now; only ones with feedback were looked at."""
    ignored = {"diagnosis": {"change": "grind_finer"}}
    d = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0, history=[ignored] * 3)
    assert d["change"] == "grind_finer", d["headline"]
    for key, value in (("rating", 2), ("notes", "sour"), ("grindSetting", "12")):
        d = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0,
                              history=[{**ignored, key: value}, ignored, {**ignored, key: value}])
        assert d["change"] == "dose_or_prep", key


def test_for_shot_reads_only_earlier_shots_of_the_same_coffee():
    import tempfile

    from advisor import shots

    data = pathlib.Path(tempfile.mkdtemp())
    for cid, ts in (("a", "1"), ("a", "3"), ("b", "0"), (None, "0")):
        shots.save_shot(data, cid, {"timestamp": ts})
    seen, real = [], diagnose.diagnose
    diagnose.diagnose = lambda shot, profile=None, **kw: seen.append(kw["history"]) or {}
    try:
        for cid in ("a", None, shots.UNASSIGNED):
            diagnose.for_shot(data, {"timestamp": "2", "coffeeId": cid})
    finally:
        diagnose.diagnose = real
    assert [[s["timestamp"] for s in h] for h in seen] == [["1"], [], []]


def test_a_shot_with_no_weight_is_not_diagnosed():
    dead = _shot([(9.0, 0.0)] * 200)
    d = diagnose.diagnose(dead, BLOOMING, target_yield_grams=45.0)
    assert d["change"] is None
    assert d["confidence"] == "low"


def test_a_flagged_shot_is_not_diagnosed():
    d = diagnose.diagnose({**_gusher(), "anomalies": ["truncated"]}, BLOOMING)
    assert d["change"] is None
    assert "flagged" in d["headline"].lower()


def test_only_recipe_verdicts_get_pushable_parameters():
    """The asymmetry the UI depends on: a temperature or ratio change is
    something the app can push, a grind change is something you do at the
    grinder. A push button on 'grind finer' would be theatre."""
    on_target = _on_target()
    on_target["targetTemperatureC"] = 93.0

    hot = diagnose.diagnose({**on_target, "notes": "sour"}, BLOOMING, target_yield_grams=45.0)
    assert hot["change"] == "recipe_hotter"
    assert hot["suggested"]["temperature"] == 94.0
    assert hot["suggested"]["from"]["temperature"] == 93.0

    cool = diagnose.diagnose({**on_target, "notes": "bitter", "settings": {"targetYieldGrams": 36}},
                             BLOOMING)
    assert cool["suggested"]["temperature"] == 92.0

    thin = diagnose.diagnose({**on_target, "notes": "thin"}, BLOOMING, target_yield_grams=45.0)
    assert thin["change"] == "recipe_shorter" and thin["suggested"]["yieldGrams"] < thin["facts"]["yieldGrams"]

    # Nothing pushable for the mechanical fixes.
    for shot, note in ((_gusher(), "sour"), (_choked(), "bitter"), (_channeling(), None)):
        d = diagnose.diagnose({**shot, "targetTemperatureC": 93.0, "notes": note},
                              BLOOMING, target_yield_grams=45.0)
        assert "suggested" not in d, f"{d['change']} must not offer a push"

    # Unknown setpoint -> say what to do, don't invent a number.
    no_setpoint = diagnose.diagnose({**_on_target(), "notes": "sour"}, BLOOMING, target_yield_grams=45.0)
    assert no_setpoint["change"] == "recipe_hotter" and "suggested" not in no_setpoint


def test_the_stored_verdict_keeps_its_pushable_parameters():
    """Dropping `suggested` from the saved part silently removes the push button,
    which is how it broke the first time."""
    result = diagnose.diagnose({**_on_target(), "notes": "sour", "targetTemperatureC": 93.0},
                               BLOOMING, target_yield_grams=45.0)
    kept = diagnose.stored(result)
    assert kept["suggested"] == result["suggested"] and kept["evidence"] == result["evidence"]
    assert "facts" not in kept


# ── taste that the grinder cannot fix ───────────────────────────────────────────


def test_sour_and_bitter_together_is_channeling_not_a_recipe_change():
    """The single most valuable diagnostic rule in the literature, and the one
    this used to get backwards: part of the puck over-extracted while the rest
    barely extracted. No grind move fixes it — finer cures the sour and worsens
    the bitter, coarser does the reverse — and *raising the temperature*, which
    is what the on-time branch used to do (it tested "sour" first), makes the
    bitter half worse for nothing."""
    shot = _on_target()
    shot["notes"] = "sour and bitter at the same time, weirdly"
    d = diagnose.diagnose(shot, BLOOMING)
    assert d["change"] == "distribution", d["change"]
    assert d["change"] != "recipe_hotter"
    assert "sour and bitter" in " ".join(d["evidence"]).lower()

    # ...and it must not need the trace to agree: this shot has no flow spike.
    assert diagnose.summarize(shot, BLOOMING)["channeling"] is False


def test_a_blend_gets_the_split_qualified_rather_than_blamed_on_prep():
    """Components of different density dial in at different grinds, so a blend
    can taste split with nothing wrong with the puck. Same verdict, honest
    caveat."""
    shot = _on_target()
    shot["notes"] = "sour and bitter"
    plain = diagnose.diagnose(shot, BLOOMING, coffee={"name": "Single"})
    blend = diagnose.diagnose(shot, BLOOMING, coffee={"name": "House", "isBlend": True})
    assert plain["change"] == blend["change"] == "distribution"
    assert not any("blend" in e.lower() for e in plain["evidence"])
    assert any("blend" in e.lower() for e in blend["evidence"])


def test_astringency_asks_for_coarser_not_cooler():
    """Astringency is a drying mouthfeel from fines and oxidised lipids, not an
    over-extracted taste. It used to be a synonym for "bitter", which sent an
    on-time astringent shot to recipe_cooler — the one move that cannot help."""
    shot = _on_target()
    shot["notes"] = "really astringent, dries my mouth out"
    d = diagnose.diagnose(shot, BLOOMING)
    assert d["change"] == "grind_coarser", d["change"]
    assert d["change"] != "recipe_cooler"

    # An astringent *slow* shot was already told to coarsen; that must not change.
    slow = _choked()
    slow["notes"] = "astringent"
    assert diagnose.diagnose(slow, BLOOMING)["change"] == "grind_coarser"

    # And plain bitterness still means cooler, so the split didn't swallow it.
    bitter = _on_target()
    bitter["notes"] = "bitter"
    assert diagnose.diagnose(bitter, BLOOMING)["change"] == "recipe_cooler"


def test_flat_and_papery_stop_the_advice_instead_of_redirecting_it():
    """Neither is an extraction fault: flat is water alkalinity or a baked
    roast, papery is oxidised coffee. Sending you to the grinder for either
    wastes a bag."""
    flat = _on_target()
    flat["notes"] = "flat and dull, no life to it"
    d = diagnose.diagnose(flat, BLOOMING)
    assert d["change"] is None
    assert "water" in " ".join(d["evidence"]).lower()

    stale = _on_target()
    stale["notes"] = "papery, tastes like cardboard"
    d = diagnose.diagnose(stale, BLOOMING, coffee={"roastDate": "2020-01-01"})
    assert d["change"] is None
    assert any("off roast" in e for e in d["evidence"])


def test_astringent_is_no_longer_a_synonym_for_bitter():
    assert diagnose.taste_from_notes("astringent") == {"astringent"}
    assert diagnose.taste_from_notes("bitter") == {"bitter"}
    assert diagnose.taste_from_notes("papery") == {"stale"}
    assert diagnose.taste_from_notes("flat") == {"flat"}


def test_taste_words_are_whole_words_and_not_denied_ones():
    read = diagnose.taste_from_notes
    assert read("Nothing wrong, lovely") == {"good"}
    assert read("started well") == set()
    for denied in ("not bitter", "not so bitter", "wasn't too bitter", "wasn’t bitter",
                   "no bitterness", "not sour or bitter", "not at all bitter"):
        assert read(denied) == set(), denied
    assert read("not sour but bitter") == {"bitter"}
    assert read("burnt bitter") == {"bitter"}
    assert read("not bitter at first, then bitter") == {"bitter"}
    assert read("under-extracted") == read("underextracted") == {"sour"}
    assert read("thinner, some sourness") == {"thin", "sour"}


# ── stepped profiles: the curve check ───────────────────────────────────────────

STEPPED = {"phases": [{"type": "flow", "target": x} for x in (5.0, 1.0, 3.5)]}


def _stepped(end_bar=7.0, at_ramp=5.0, pump=3.5, seconds=30, **extra):
    """Fill to 8 s, soak to 20 s, then ramp. `at_ramp` grams are in the cup at 20 s."""
    n = int(seconds * HZ)
    t = [i / HZ for i in range(n)]
    target_flow = [min(5.0, 0.4 + x) if x < 8 else 1.0 if x < 20 else 3.5 for x in t]
    water, total = [], 0.0
    for x, f in zip(t, target_flow):
        total += (pump if x >= 20 else f) / HZ
        water.append(round(total, 3))
    weight = [max(0.0, at_ramp * (x - 6) / 14) if x < 20
              else at_ramp + (36 - at_ramp) * (x - 20) / 10 for x in t]
    pressure = [min(end_bar, 0.5 * x) for x in t]
    trace = {"t": t, "pressure": pressure, "weight": weight, "water": water,
             "flow": [pump if x >= 20 else f for x, f in zip(t, target_flow)],
             "targetPressure": [9.0] * n, "targetFlow": target_flow}
    return {"durationSeconds": seconds, "finalWeightGrams": max(weight), "trace": trace, **extra}


def _judge(shot):
    return diagnose.diagnose(shot, STEPPED, target_yield_grams=36.0)


def _loose(**kw):
    return _stepped(end_bar=3.0, at_ramp=22.0, **kw)


def test_only_a_profile_with_different_rates_is_stepped():
    assert diagnose.summarize(_on_target(), BLOOMING)["curve"] is None
    assert diagnose.summarize(_stepped(), None)["curve"] is None
    assert diagnose.summarize(_stepped(), STEPPED)["curve"]["verdict"] == "leave"


def test_a_tracked_stepped_shot_is_not_called_choked():
    d = _judge(_stepped())
    assert d["facts"]["avgFlowGs"] < 3.5 * diagnose.FLOW_UNDERSHOOT   # the old trap
    assert d["change"] is None and d["headline"].startswith("Leave the grind"), d
    assert d["confidence"] == "low"
    said = " ".join(d["evidence"])
    assert "choked" not in said and "commands" not in said


def test_a_loose_curve_says_finer_and_a_pinned_one_coarser():
    assert _judge(_loose())["change"] == "grind_finer"
    d = _judge(_stepped(end_bar=9.0, pump=1.5))
    assert d["change"] == "grind_coarser", d["headline"]
    # Choked needs no ramp: it can end before the ramp is 3 s old.
    assert _judge(_stepped(end_bar=9.0, pump=1.5, seconds=22))["change"] == "grind_coarser"


def test_a_shot_stopped_in_or_just_past_the_soak_is_not_called_choked():
    soak = _stepped(end_bar=4.0, seconds=18)
    soak["trace"]["targetPressure"] = [4.0] * len(soak["trace"]["t"])
    for shot in (soak, _stepped(end_bar=9.0, seconds=20.4)):
        assert _judge(shot)["facts"]["curve"]["verdict"] == "unknown"
        del shot["trace"]["flow"]
        said = _judge(shot)["facts"]["curve"]
        assert said["verdict"] == "unknown" and "choke" not in said["evidence"][0], said


def test_a_typed_yield_below_the_scale_does_not_inflate_the_cup_share():
    shot = _stepped(end_bar=3.0, at_ramp=15.0, yieldGrams=20.0)
    curve = diagnose.summarize(shot, STEPPED)["curve"]
    assert curve["verdict"] == "leave" and curve["cupShareAtRamp"] <= 0.5, curve


def test_another_verdict_still_breaks_the_finer_streak_without_feedback():
    acted = {"grindSetting": "12", "diagnosis": {"change": "grind_finer"}}
    d = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0,
                          history=[acted, {"diagnosis": {"change": "grind_coarser"}}, acted])
    assert d["change"] == "grind_finer", d["headline"]


def test_one_finer_signal_is_not_enough():
    assert _judge(_stepped(end_bar=3.0))["change"] is None
    assert _judge(_stepped(at_ramp=22.0))["change"] is None


def test_an_unreadable_curve_says_so_and_claims_nothing():
    shot = _loose()
    del shot["trace"]["water"]
    d = _judge(shot)
    assert d["change"] is None and d["headline"].startswith("Can't judge"), d
    assert "compared" in " ".join(d["evidence"])
    assert _judge(_loose(seconds=22))["facts"]["curve"]["verdict"] == "unknown"
    for note in ("sour", "bitter", "thin", "flat"):
        said = _judge({**shot, "notes": note})
        text = said["headline"] + " ".join(said["evidence"])
        assert "Timing is good" not in text and "sensible flow" not in text, text
    assert _judge({**shot, "notes": "sour"})["change"] == "recipe_hotter"
    # Far short of the yield after 25 s is slow whatever the curve says.
    assert _judge({**shot, "yieldGrams": 20.0})["change"] == "grind_coarser"


def test_a_fill_easing_in_is_not_the_start_of_the_ramp():
    shot = _stepped(end_bar=6.0, seconds=14)
    n = len(shot["trace"]["t"])
    shot["trace"]["targetFlow"] = [0.4 + 4.3 * i / (n - 1) for i in range(n)]
    shot["trace"]["weight"] = [0.6 + 0.2 * t for t in shot["trace"]["t"]]
    assert _judge(shot)["facts"]["curve"]["verdict"] == "unknown"


def test_water_left_from_the_previous_shot_is_ignored():
    shot = _loose()
    shot["trace"]["water"][:10] = [500.0] * 10
    assert _judge(shot)["facts"]["curve"] == _judge(_loose())["facts"]["curve"]


def test_gaps_in_the_trace_do_not_raise():
    shot = _loose()
    for key in ("targetPressure", "targetFlow", "weight"):
        shot["trace"][key][::3] = [None] * len(shot["trace"][key][::3])
        shot["trace"][key][195:201] = [None] * 6
    assert _judge(shot)["change"] == "grind_finer"


def test_channeling_on_a_loose_curve_is_still_distribution():
    shot = _loose()
    for i in range(240, 250):
        shot["trace"]["pressure"][i] -= 2.0
    w = shot["trace"]["weight"]
    for i in range(240, len(w)):
        w[i] += 0.5 * min(i - 239, 10)
    assert _judge(shot)["change"] == "distribution"


def test_calibration_keeps_stepped_shots_out_of_the_flow_ratios():
    from advisor import calibrate

    facts = {"extractionSeconds": 24.0, "avgFlowGs": 2.0, "commandedFlowMlS": 3.5}
    for curve, counted in ((None, 8), ({"verdict": "leave"}, 0)):
        out = calibrate._diagnose_thresholds([{"rating": 5, "facts": {**facts, "curve": curve}}] * 8)
        assert out["FLOW_FAST"]["shots"] == out["FLOW_UNDERSHOOT"]["shots"] == counted
        assert out["FALLBACK_SLOW_SECONDS"]["shots"] == 8


# ── shots you liked, and how long "fast" is ─────────────────────────────────────

LONDINIUM = json.loads((ROOT / "data" / "profiles" / "community" / "Londinium.json").read_text())


def _londinium(seconds, first_drop, **extra):
    """40 g out, first drop at `first_drop` s."""
    pts = [(min(9.0, 2.0 * i / HZ),
            40.0 * max(0.0, i / HZ - first_drop + 0.5) / (seconds - first_drop + 0.5))
           for i in range(int(seconds * HZ) + 1)]
    return diagnose.diagnose(_shot(pts, **extra), LONDINIUM)


def test_a_normal_length_shot_is_not_called_fast():
    d = _londinium(27, 8)
    assert d["change"] is None, d["headline"]


def test_a_short_shot_still_says_finer():
    assert _londinium(17, 3)["change"] == "grind_finer"


def test_a_shot_you_liked_is_left_alone():
    for shot in (_londinium(27, 8, rating=5, notes="sweet and balanced"),
                 _londinium(17, 3, rating=5, notes="sweet"),
                 _londinium(17, 3, rating=4),
                 _judge(_loose(rating=5, notes="sweet"))):
        assert shot["change"] is None, shot["headline"]
        assert shot["headline"] == "You liked this one, so keep everything where it is."


def test_a_complaint_outranks_the_rating():
    d = _londinium(26, 8, rating=5, notes="sour")
    assert d["change"] == "recipe_hotter", d["headline"]


def test_thin_and_bitter_together_means_less_water():
    on = diagnose.diagnose({**_on_target(), "notes": "thin and harsh"}, BLOOMING, target_yield_grams=45.0)
    assert on["change"] == "recipe_shorter", on["headline"]
    assert on["suggested"]["yieldGrams"] < on["facts"]["yieldGrams"]
    for note, change in (("bitter", "recipe_shorter"), ("thin", "recipe_shorter")):
        d = diagnose.diagnose({**_on_target(), "notes": note}, BLOOMING, target_yield_grams=45.0)
        assert d["change"] == change, (note, d["headline"])


def test_a_shorter_shot_never_raises_the_target():
    def suggested(target):
        shot = {**_on_target(), "notes": "thin"}
        if target:
            shot["settings"] = {"targetYieldGrams": target}
        d = diagnose.diagnose(shot, BLOOMING)
        assert d["change"] == "recipe_shorter", d["headline"]
        return d["facts"], d["suggested"]

    facts, _ = suggested(None)
    poured, authored = facts["yieldGrams"], facts["authoredYieldGrams"]
    for target in (poured - 6, poured + 6, None):
        _, s = suggested(target)
        base = min(poured, target or authored or poured)
        assert s == {"yieldGrams": round(base * 0.9, 1), "from": {"yieldGrams": base}}, (target, s)


def test_bitter_shortens_the_ratio_first_and_cools_only_when_it_is_short():
    def judged(target, coffee=None, notes="bitter, a little ashy"):
        shot = {**_on_target(), "notes": notes, "targetTemperatureC": 92.0,
                "settings": {"targetYieldGrams": target}}
        return diagnose.diagnose(shot, BLOOMING, target_yield_grams=target, coffee=coffee)

    d = judged(40)
    assert d["change"] == "recipe_shorter", d["headline"]
    assert d["suggested"] == {"yieldGrams": 36.0, "from": {"yieldGrams": 40}}
    assert "Bitter usually goes with a longer ratio, so shorten it before touching the temperature." in d["evidence"]
    assert d["secondary"] == "If it's still bitter next time, drop the temperature 1°C."
    assert d["evidence"][0].startswith("1:2.6 (46.9g) in 31.9s")
    assert "Target was 1:2.2 (40g)." in d["evidence"][0]

    for short in (judged(36), judged(40, {"preferredDoseGrams": 20})):
        assert short["change"] == "recipe_cooler", short["headline"]
        assert short["suggested"]["temperature"] == 91.0
        assert "Bitter at an already short ratio, so it's temperature." in short["evidence"]
        assert not short["secondary"]
    assert "Target was 1:2 (40g)." in judged(40, {"preferredDoseGrams": 20})["evidence"][0]
    # The button must never read "1:2 → 1:2": short is judged as the screen rounds it.
    assert judged(37)["suggested"]["yieldGrams"] == 36
    assert judged(36.5)["change"] == "recipe_cooler"
    assert judged(37.1, {"preferredDoseGrams": 18.3})["change"] == "recipe_cooler"
    # Without a passed-in target, the shot's own beats the profile's.
    own = diagnose.diagnose({**_on_target(), "settings": {"targetYieldGrams": 40}},
                            {**BLOOMING, "globalStopConditions": {"weight": 36}})
    assert "Target was 1:2.2 (40g)." in own["evidence"][0], own["evidence"]
    # Thin has no floor.
    assert judged(36, notes="thin and bitter")["suggested"]["yieldGrams"] == 32.4


def test_thin_and_bitter_does_not_outrank_the_curve():
    for shot, change in ((_gusher(), "grind_finer"), (_choked(), "grind_coarser"),
                         (_channeling(), "distribution")):
        d = diagnose.diagnose({**shot, "notes": "thin and harsh"}, BLOOMING, target_yield_grams=45.0)
        assert d["change"] == change, d["headline"]


def test_a_stored_reading_counts_only_for_its_note_and_after_the_word_list():
    read = {"note": "kind of lemon juice", "tastes": ["sour"]}
    shot = {**_on_target(), "notes": "kind of lemon juice", "tasteRead": read}
    assert diagnose.taste_of(shot) == {"sour"}
    assert diagnose.diagnose(shot, BLOOMING, target_yield_grams=45.0)["change"] == "recipe_hotter"
    for note in ("like aspirin", None):
        assert diagnose.taste_of({**shot, "notes": note}) == set()
    assert diagnose.taste_of({**shot, "notes": "bitter", "tasteRead": {**read, "note": "bitter"}}) == {"bitter"}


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
    print(f"\n{len(fns) - failed}/{len(fns)} diagnose tests passed.")
    return failed == 0


def test_a_preinfusion_fill_is_not_the_commanded_extraction_flow():
    """The first real shot this tool ever measured was judged "it choked" because
    the profile opens with a 9 ml/s fill, blooms, and then runs the whole
    extraction on pressure. Taking "the last flow phase" read that fill as the
    command and compared water going in during preinfusion against coffee coming
    out during extraction."""
    pressure_body = {"phases": [
        {"type": "flow", "target": 9.0},      # preinfusion fill
        {"type": "flow", "target": 0.0},      # bloom
        {"type": "pressure", "target": 9.0},
        {"type": "pressure", "target": 3.0},  # the body: pressure-controlled
    ]}
    assert diagnose._commanded_flow(pressure_body) is None

    flow_body = {"phases": [
        {"type": "flow", "target": 9.0},
        {"type": "flow", "target": 0.0},      # bloom
        {"type": "pressure", "target": 9.0},  # a ramp...
        {"type": "flow", "target": 2.0},      # ...into a flow-controlled body
    ]}
    assert diagnose._commanded_flow(flow_body) == 2.0

    assert diagnose._commanded_flow(None) is None
    assert diagnose._commanded_flow({"phases": []}) is None


def test_timing_is_judged_on_the_extraction_not_the_bloom():
    """A profile that soaks for 10 s makes every shot on it 10 s longer. Judging
    the total against a 45 s "too slow" line blames the grinder for a decision
    the profile author made."""
    n = 60
    trace = {"t": [i for i in range(n)],
             "pressure": [9.0] * n,
             "weight": [0.0] * 5 + [(i - 5) * 1.2 for i in range(5, n)]}
    shot = {"durationSeconds": 46.0, "yieldGrams": 49.9, "finalWeightGrams": 49.9,
            "trace": trace}
    facts = diagnose.summarize(shot)
    assert facts["extractionSeconds"] and facts["extractionSeconds"] < facts["durationSeconds"]
    # 46 s total is past the 45 s line; the 41-odd seconds that mattered are not.
    assert diagnose._is_slow(facts, None) is False
    assert diagnose._clock(facts) == facts["extractionSeconds"]

    # Nothing ever dripped: fall back to the total, which is its own answer.
    assert diagnose._clock({"extractionSeconds": None, "durationSeconds": 46.0}) == 46.0


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)
