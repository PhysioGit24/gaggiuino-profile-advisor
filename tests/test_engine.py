"""Engine tests — shape extraction, scoring, and the recommendations they produce.

Nothing pinned engine.py before v3, so every constant in it could drift silently.
These lock the behaviour that matters: which profile gets picked for each roast
level, that unsafe and filter-brewer profiles are never offered, that the
parameters stay inside the CLAUDE.md safety window, and that the output still
validates against schema/recommendation.schema.json.

Run directly (`python tests/test_engine.py`) or under pytest.
"""

import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from datetime import timedelta  # noqa: E402

from advisor import clock, engine, machine, matching, shots  # noqa: E402
from advisor import shape as shape_mod  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

BLOOMING = {
    "name": "Blooming espresso",
    "temperature": 93.0,
    "source": "community",
    "targetWeightGrams": 36.0,
    "phases": [
        {"type": "flow", "target": 4.0, "transition": "instant", "durationSeconds": 20.0,
         "exitCondition": {"type": "pressure", "value": 7.0}},
        {"type": "flow", "target": 0.0, "transition": "instant", "durationSeconds": 30.0,
         "exitCondition": {"type": "weight", "value": 5.0}},
        {"type": "flow", "target": 2.0, "transition": "ease", "durationSeconds": 5.0},
        {"type": "flow", "target": 2.0, "transition": "instant"},
    ],
}

NINE_BAR = {
    "name": "Stock - 9 Bar", "temperature": 93.0, "source": "community",
    "phases": [{"type": "pressure", "target": 9.0, "transition": "instant", "durationSeconds": 300.0}],
}

LEVER = {
    "name": "Londinium", "temperature": 92.0, "source": "community", "targetWeightGrams": 40.0,
    "phases": [
        {"type": "flow", "target": 9.0, "transition": "instant", "durationSeconds": 10.0,
         "exitCondition": {"type": "pressure", "value": 4.0}},
        {"type": "flow", "target": 0.0, "transition": "instant", "durationSeconds": 10.0},
        {"type": "pressure", "target": 9.0, "transition": "instant", "durationSeconds": 1.0},
        {"type": "pressure", "target": 9.0, "transition": "instant", "durationSeconds": 4.0},
        {"type": "pressure", "target": 3.0, "transition": "linear"},
    ],
}

BREWER = {
    "name": "F3.0-RFWLinear v1.0", "temperature": 93.0, "source": "community", "targetWeightGrams": 300.0,
    "phases": [
        {"type": "flow", "target": 5.0, "transition": "instant", "durationSeconds": 15.0},
        {"type": "flow", "target": 0.0, "transition": "instant", "durationSeconds": 30.0},
        {"type": "flow", "target": 1.3, "transition": "linear", "durationSeconds": 210.0},
    ],
}

UNSAFE = {
    "name": "Scalding", "temperature": 104.0, "source": "community",
    "phases": [{"type": "pressure", "target": 14.0, "transition": "instant", "durationSeconds": 30.0}],
}


def _coffee(**kw):
    return {"id": "test-coffee", "name": "Test", **kw}


# ── shape extraction ────────────────────────────────────────────────────────────


def test_bloom_is_detected_on_a_zero_flow_soak():
    """v2's classifier looked for a zero *pressure* phase; every real community
    bloom is written as flow 0.0, so it never fired."""
    s = shape_mod.describe(BLOOMING)
    assert s["bloomSeconds"] == 30.0
    assert s["gentleStartSeconds"] == 50.0  # 20s flow preinfusion + the 30s bloom
    assert s["peakPressureBar"] == 7.0      # read off the phase's pressure exit
    assert s["responsiveExits"] == 1
    assert not s["neverPressurized"]


def test_flat_nine_bar_has_no_gentle_start():
    s = shape_mod.describe(NINE_BAR)
    assert s["bloomSeconds"] == 0.0 and s["gentleStartSeconds"] == 0.0
    assert s["peakPressureBar"] == 9.0 and s["declineBar"] == 0.0
    assert s["easesOff"] is False


def test_lever_decline_is_measured():
    s = shape_mod.describe(LEVER)
    assert s["peakPressureBar"] == 9.0 and s["endPressureBar"] == 3.0
    assert s["declineBar"] == 6.0 and s["easesOff"] is True


def test_long_flow_shot_is_not_mistaken_for_a_bloom():
    """Filter 2.1 holds 0.2 ml/s for 90s. That's the extraction, not a soak."""
    filter_21 = json.loads((DATA / "profiles" / "community" / "Filter_2.1.json").read_text())
    s = shape_mod.describe(filter_21)
    assert s["bloomSeconds"] == 0.0
    assert s["neverPressurized"] is True


def test_unsafe_profile_is_flagged():
    s = shape_mod.describe(UNSAFE)
    assert len(s["unsafe"]) == 2  # temperature and pressure both out of range


# ── scoring ─────────────────────────────────────────────────────────────────────


def _intent(roast, **over):
    coffee = _coffee(roastLevel=roast, **{k: v for k, v in over.items() if k in ("flavorNotes", "altitudeMeters")})
    too_fresh, stale = engine._FRESHNESS[roast]
    return matching.brew_intent(coffee, roast, over.get("temp", 93.0), over.get("yield", 45.0),
                                over.get("days"), too_fresh, stale)


def test_unsafe_and_brewer_profiles_are_excluded_not_ranked_low():
    intent = _intent("light")
    assert matching.score(shape_mod.describe(UNSAFE), intent)["excluded"] is True
    assert matching.score(shape_mod.describe(BREWER), intent)["excluded"] is True
    assert [r["name"] for r in matching.rank([UNSAFE, BREWER, BLOOMING], intent)] == ["Blooming espresso"]


def test_light_roast_prefers_the_bloom_over_flat_nine_bar():
    ranked = matching.rank([NINE_BAR, BLOOMING, LEVER], _intent("light"))
    assert ranked[0]["name"] == "Blooming espresso"
    assert ranked[-1]["name"] == "Stock - 9 Bar"


def test_dark_roast_prefers_a_shot_that_eases_off():
    ranked = matching.rank([NINE_BAR, LEVER], _intent("dark", temp=91.0, **{"yield": 36.0}))
    assert ranked[0]["name"] == "Londinium"


def test_fresh_coffee_asks_for_a_longer_bloom():
    rested = _intent("light", days=20)
    gassy = _intent("light", days=2)
    assert gassy["bloomSeconds"] > rested["bloomSeconds"]
    assert gassy["gentleStartSeconds"] > rested["gentleStartSeconds"]


def test_aromatic_notes_match_as_substrings():
    """v2 intersected whole strings, so "white floral" and "green tea" missed."""
    assert matching.is_aromatic(_coffee(flavorNotes=["white floral", "cocoa"])) is True
    assert matching.is_aromatic(_coffee(flavorNotes=["green tea"])) is True
    assert matching.is_aromatic(_coffee(flavorNotes=["chocolate", "walnut"])) is False


def test_high_altitude_wants_a_longer_gentle_start():
    plain = _intent("light")
    high = _intent("light", altitudeMeters={"min": 1900, "max": 2100})
    assert high["gentleStartSeconds"] > plain["gentleStartSeconds"]


# ── end-to-end recommendations ──────────────────────────────────────────────────


def _library():
    profiles = engine.load_profiles(DATA)
    assert profiles, "no synced profiles — run `recommend sync`"
    return profiles


def test_every_roast_level_gets_a_safe_in_library_recommendation():
    profiles = _library()
    names = {p["name"] for p in profiles}
    for roast in ("light", "medium-light", "medium", "medium-dark", "dark"):
        rec = engine.recommend(_coffee(roastLevel=roast, process="washed"), profiles, None)
        assert rec["recommendedProfile"]["name"] in names, roast
        assert engine.TEMP_HARD_MIN <= rec["suggestedTemperatureC"] <= engine.TEMP_HARD_MAX
        assert 85.0 <= rec["suggestedTemperatureC"] <= 98.0  # CLAUDE.md machine window
        assert rec["confidence"] in ("low", "medium", "high")
        assert rec["rationale"] and rec["grindDirection"]


def test_roast_level_moves_temperature_and_ratio_monotonically():
    profiles = _library()
    temps, ratios = [], []
    for roast in ("light", "medium-light", "medium", "medium-dark", "dark"):
        rec = engine.recommend(_coffee(roastLevel=roast), profiles, None)
        temps.append(rec["suggestedTemperatureC"])
        ratios.append(engine._parse_ratio(rec["suggestedRatio"]))
    assert temps == sorted(temps, reverse=True), temps
    assert ratios == sorted(ratios, reverse=True), ratios


def test_light_roast_picks_a_blooming_shaped_profile():
    profiles = _library()
    rec = engine.recommend(_coffee(roastLevel="light", process="washed"), profiles, None)
    chosen = next(p for p in profiles if p["name"] == rec["recommendedProfile"]["name"])
    assert shape_mod.describe(chosen)["bloomSeconds"] >= 20.0


def test_dark_roast_picks_a_profile_that_eases_off():
    profiles = _library()
    rec = engine.recommend(_coffee(roastLevel="dark", process="natural"), profiles, None)
    chosen = next(p for p in profiles if p["name"] == rec["recommendedProfile"]["name"])
    assert shape_mod.describe(chosen)["easesOff"] is True


def test_filter_brewers_are_never_recommended_for_espresso():
    profiles = _library()
    brewers = {p["name"] for p in profiles if shape_mod.describe(p)["isBrewer"]}
    assert brewers, "expected the 300g F3.0 profiles in the library"
    for roast in ("light", "medium-light", "medium", "medium-dark", "dark"):
        rec = engine.recommend(_coffee(roastLevel=roast), profiles, None)
        offered = {rec["recommendedProfile"]["name"]} | {a["name"] for a in rec.get("alternatives", [])}
        assert not (offered & brewers), (roast, offered & brewers)


def test_missing_process_is_not_asserted():
    """v2 defaulted an unstated process to washed and then said so in the rationale."""
    profiles = _library()
    rec = engine.recommend(_coffee(roastLevel="medium"), profiles, None)
    assert "washed" not in rec["rationale"].lower()
    assert engine._parse_ratio(rec["suggestedRatio"]) == 2.5  # no silent +0.25


def test_alternatives_are_distinct_and_explained():
    profiles = _library()
    for roast in ("light", "medium", "dark"):
        rec = engine.recommend(_coffee(roastLevel=roast), profiles, None)
        alts = rec.get("alternatives", [])
        assert len(alts) <= 2
        names = [a["name"] for a in alts]
        assert len(names) == len(set(names))
        assert rec["recommendedProfile"]["name"] not in names
        assert all(a["why"] and len(a["why"]) > 20 for a in alts)


def test_empty_library_still_returns_usable_parameters():
    rec = engine.recommend(_coffee(roastLevel="light"), [], None)
    assert rec["confidence"] == "low"
    assert rec["suggestedTemperatureC"] and rec["suggestedYieldGrams"]
    assert "sync" in rec["rationale"]


def test_logged_shot_is_reused_but_a_broken_one_is_not():
    profiles = _library()
    d = pathlib.Path(tempfile.mkdtemp())
    coffee = _coffee(roastLevel="light", process="washed")

    shots.save_shot(d, coffee["id"], {"timestamp": "2026-09-01T10:00:00", "profileName": "Zer0",
                                      "profileSource": "community", "durationSeconds": 31.0,
                                      "rating": 4, "finalWeightGrams": 44.0, "peakPressureBar": 6.1})
    rec = engine.recommend(coffee, profiles, d)
    assert rec["recommendedProfile"]["name"] == "Zer0"
    assert "already pulled this coffee" in rec["rationale"]
    # the fast path still carries full parameters, which v2 dropped
    assert rec["suggestedTemperatureC"] and rec["suggestedYieldGrams"] and rec["suggestedRatio"]

    # a 6-second gusher is a record of something going wrong, not a recommendation
    shots.save_shot(d, coffee["id"], {"timestamp": "2026-09-02T10:00:00", "profileName": "Salami Shot v0.1",
                                      "profileSource": "community", "durationSeconds": 6.0})
    assert engine.recommend(coffee, profiles, d)["recommendedProfile"]["name"] != "Salami Shot v0.1"


def test_output_validates_against_the_schema():
    import jsonschema

    schema = json.loads((ROOT / "schema" / "recommendation.schema.json").read_text())
    profiles = _library()
    cases = [
        _coffee(roastLevel="light", process="washed", flavorNotes=["jasmine", "bergamot"]),
        _coffee(roastLevel="dark", process="natural", roastDate="2026-09-03"),
        _coffee(roastLevel="medium", altitudeMeters={"min": 1800, "max": 2000}),
        _coffee(roastLevel="medium-dark", roasterSuggestedRatio="1:2.3", roasterSuggestedDoseGrams=20.0),
    ]
    for coffee in cases:
        jsonschema.validate(engine.recommend(coffee, profiles, None), schema)
    jsonschema.validate(engine.recommend(cases[0], [], None), schema)


def test_recommendation_is_deterministic():
    profiles = _library()
    coffee = _coffee(roastLevel="medium-light", process="natural", roastDate="2026-08-15")
    first = engine.recommend(coffee, profiles, None)
    for _ in range(3):
        assert engine.recommend(coffee, list(reversed(profiles)), None) == first


# ── bean attributes that were collected but never read ──────────────────────────


def test_robusta_fraction_lowers_the_temperature_and_still_clamps():
    """Robusta carries far more chlorogenic acid, so it reaches bitterness and
    astringency sooner and wants less extraction energy."""
    profiles = _library()
    plain = engine.recommend(_coffee(roastLevel="medium"), profiles, None)
    mixed = engine.recommend(_coffee(roastLevel="medium", robustaPercent=30), profiles, None)
    assert mixed["suggestedTemperatureC"] < plain["suggestedTemperatureC"]
    assert "robusta" in mixed["rationale"].lower()

    # Absent or zero must change nothing at all.
    for value in (None, 0):
        c = _coffee(roastLevel="medium")
        if value is not None:
            c["robustaPercent"] = value
        assert engine.recommend(c, profiles, None)["suggestedTemperatureC"] == \
            plain["suggestedTemperatureC"]

    # Even 100% robusta on a dark roast stays inside the safety window.
    hot = engine.recommend(_coffee(roastLevel="dark", robustaPercent=100), profiles, None)
    assert engine.TEMP_HARD_MIN <= hot["suggestedTemperatureC"] <= engine.TEMP_HARD_MAX


def test_ethiopian_lots_are_told_to_start_coarser():
    """Rao's fines observation is the one origin claim strong enough to act on.
    `variety` and `origin` were collected by the scanner and the form and then
    read by nothing at all."""
    profiles = _library()
    eth = _coffee(roastLevel="light", origin={"country": "Ethiopia", "region": "Yirgacheffe"})
    col = _coffee(roastLevel="light", origin={"country": "Colombia", "region": "Huila"})
    assert "fines" in engine.recommend(eth, profiles, None)["grindDirection"]
    assert "fines" not in engine.recommend(col, profiles, None)["grindDirection"]

    # The variety field reaches it too, not just the country.
    pac = _coffee(roastLevel="medium", variety="Pacamara")
    assert "unevenly" in engine.recommend(pac, profiles, None)["grindDirection"]

    # A bean with no origin at all still gets a sentence, and no stray text.
    bare = engine.recommend(_coffee(roastLevel="medium"), profiles, None)["grindDirection"]
    assert bare and "fines" not in bare


# ── the turbo branch ────────────────────────────────────────────────────────────

TURBO = {
    "name": "Zer0-like", "temperature": 95.0, "source": "community",
    "targetWeightGrams": 49.0,
    "phases": [
        {"type": "flow", "target": 5.0, "transition": "ease", "durationSeconds": 15.0,
         "exitCondition": {"type": "pressure", "value": 6.0}},
        {"type": "flow", "target": 1.0, "transition": "ease", "durationSeconds": 10.0},
        {"type": "flow", "target": 3.5, "transition": "ease"},
    ],
}


def test_a_six_bar_espresso_is_not_scored_as_filter_coffee():
    """The bug that made turbo unrecommendable, and it had nothing to do with
    the weights. `neverPressurized` starts at 6.5 bar, and the scorer gave every
    profile under that a hard zero on peak pressure — so a 6-bar shot, which is
    an ordinary low-pressure espresso, was being judged as though it were
    brewing filter coffee in a portafilter."""
    shape = shape_mod.describe(TURBO)
    assert shape["peakPressureBar"] == 6.0
    assert shape["neverPressurized"] is True      # still true, still means 6.5

    intent = matching.brew_intent(_coffee(), "light", 94.0, 49.5, None, 12, 45)
    fits = matching.score(shape, intent)["fits"]
    assert fits["peak"] > 0.0, "a 6 bar espresso must not score zero on pressure"

    # ...but something genuinely not making espresso still does.
    brewer = dict(TURBO, name="Filterish", phases=[
        {"type": "flow", "target": 0.2, "transition": "instant", "durationSeconds": 90.0}])
    assert matching.score(shape_mod.describe(brewer), intent)["fits"]["peak"] == 0.0


def test_light_roasts_are_offered_the_other_extreme_and_dark_ones_are_not():
    """Light roasts fail in the middle: they want a long soak or a coarse fast
    shot, not something between. Only scoring the first meant every light-roast
    answer was a variation on one idea. Dark roasts are excluded on purpose —
    porous and already soluble, they strip to flat and hollow this way."""
    profiles = _library()

    for roast in ("light", "medium-light"):
        rec = engine.recommend(_coffee(roastLevel=roast), profiles, None)
        whys = " ".join(a["why"] for a in rec.get("alternatives", []))
        assert "other extreme" in whys, f"{roast} was offered no turbo alternative"
        # It changes the grind and the ratio, so it must say so.
        assert "coarser" in whys and ":" in whys

    for roast in ("medium", "medium-dark", "dark"):
        rec = engine.recommend(_coffee(roastLevel=roast), profiles, None)
        whys = " ".join(a["why"] for a in rec.get("alternatives", []))
        assert "other extreme" not in whys, f"{roast} should never be sent turbo"

    assert matching.archetypes_for("light") == ("classic", "turbo")
    assert matching.archetypes_for("dark") == ("classic",)


def test_a_still_degassing_bean_is_not_sent_coarse_and_fast():
    """A gassy puck run coarse at low pressure is a gusher, not a turbo shot."""
    profiles = _library()
    fresh = engine.recommend(
        _coffee(roastLevel="light", roastDate=str(clock.today() - timedelta(days=2))),
        profiles, None)
    rested = engine.recommend(
        _coffee(roastLevel="light", roastDate=str(clock.today() - timedelta(days=20))),
        profiles, None)
    assert "other extreme" not in " ".join(a["why"] for a in fresh.get("alternatives", []))
    assert "other extreme" in " ".join(a["why"] for a in rested.get("alternatives", []))


def test_the_turbo_branch_never_takes_the_recommendation_itself():
    """The two branches score against different targets, so their numbers answer
    different questions and are not comparable. Letting the bigger one win would
    just favour whichever intent is easier to satisfy."""
    profiles = _library()
    for roast in ("light", "medium-light"):
        rec = engine.recommend(_coffee(roastLevel=roast), profiles, None)
        turbo = [a for a in rec.get("alternatives", []) if "other extreme" in a["why"]]
        assert turbo, roast
        assert rec["recommendedProfile"]["name"] != turbo[0]["name"]


def test_a_name_in_both_libraries_does_not_flip_with_directory_order():
    """Zer0, Adaptive, Blooming espresso and IUIUIU Classic all exist in both
    libraries with identical phases. Ties broke on name alone, so the winner
    fell through to input order and the same coffee could be handed a "stock" or
    a "community" answer depending on how the directory was walked."""
    profiles = _library()
    intent = matching.brew_intent(_coffee(), "light", 94.0, 49.5, None, 12, 45)
    forward = [(r["name"], r["source"]) for r in matching.rank(profiles, intent)]
    reverse = [(r["name"], r["source"]) for r in matching.rank(list(reversed(profiles)), intent)]
    assert forward == reverse
    # Stock wins such a tie: it is already on the machine, so it can be selected
    # on the touchscreen rather than pushed.
    dupes = {n for n, _ in forward if [x for x, _ in forward].count(n) > 1}
    for name in dupes:
        assert next(s for n, s in forward if n == name) == "stock"


# ── Stage 0: only a shot there is evidence for ──────────────────────────────────


def _s(n, **kw):
    return {"timestamp": f"2026-09-{n:02d}T10:00:00", "profileName": f"P{n}",
            "durationSeconds": 30.0, **kw}


def _best(*records):
    before = json.dumps(records)
    got = shots.best_known(list(records), engine._plausible)
    assert json.dumps(records) == before, "inputs were changed"
    return got and (got["profileName"], got["whyBest"])


def _vs(n, verdict, other, **kw):
    return _s(n, verdict=verdict, comparedTo=_s(other)["timestamp"], **kw)


def test_no_evidence_means_no_best_shot():
    assert _best() is None
    assert _best(_s(1), _s(2, rating=3), _vs(3, "same", 2), _s(4, rating="5")) is None


def test_a_worse_shot_points_back_at_the_one_it_was_compared_to():
    assert _best(_s(1), _vs(2, "worse", 1, rating=1)) == ("P1", "worse")
    assert _best(_s(1, rating=2), _vs(2, "worse", 1)) is None
    assert _best(_s(1, durationSeconds=6.0), _vs(2, "worse", 1)) is None
    assert _best(_s(1, rating=4), _s(2), _vs(3, "worse", 2)) == ("P1", "rated")


def test_a_high_rating_becomes_best_unless_the_best_is_rated_higher():
    assert _best(_s(2, rating=4), _s(1, rating=4)) == ("P2", "rated")
    assert _best(_s(1, rating=5), _s(2, rating=4)) == ("P1", "rated")
    assert _best(_s(1, rating=5), _s(2, rating=1)) == ("P1", "rated")
    assert _best(_s(1, rating=5, anomalies=["truncated"])) is None
    assert _best(_s(1, rating=5, profileName="")) is None


def test_better_counts_from_nothing_or_against_the_best():
    assert _best(_s(1), _vs(2, "better", 1)) == ("P2", "better")
    assert _best(_s(1, rating=4), _vs(2, "better", 1)) == ("P2", "better")


def test_better_than_a_shot_that_was_not_the_best_changes_nothing():
    assert _best(_s(1, rating=4), _s(2), _vs(3, "better", 2)) == ("P1", "rated")


def test_shots_under_two_ids_are_merged_and_counted_once():
    d = pathlib.Path(tempfile.mkdtemp())
    coffee = _coffee(name="Two Files", roastLevel="light")
    first, second = engine._shot_lookup_ids(coffee)
    shots.save_shot(d, second, _s(1))
    shots.save_shot(d, first, _s(2))
    shots.save_shot(d, second, _s(2))
    assert "pulled this coffee 2 times" in engine.recommend(coffee, _library(), d)["rationale"]
    shots.save_shot(d, first, _vs(3, "worse", 1))
    assert engine._usable_shot(d, coffee)["profileName"] == "P1"


def test_the_explanation_says_why_the_shot_counts():
    d = pathlib.Path(tempfile.mkdtemp())
    for cid, records, why in (
        ("rated", [_s(1, rating=5)], "you rated it 5/5"),
        ("better", [_s(1), _vs(2, "better", 1)], "you said it beat the shot before"),
        ("worse", [_s(1), _vs(2, "worse", 1)], "you said the next shot was worse"),
    ):
        for record in records:
            shots.save_shot(d, cid, record)
        rec = engine.recommend(_coffee(id=cid, name="", roastLevel="light"), _library(), d)
        assert why in rec["rationale"], rec["rationale"]


def test_shots_nobody_judged_leave_it_to_the_rules():
    d = pathlib.Path(tempfile.mkdtemp())
    coffee = _coffee(roastLevel="light")
    shots.save_shot(d, coffee["id"], _s(1))
    shots.save_shot(d, coffee["id"], _s(2))
    rec = engine.recommend(coffee, _library(), d)
    plain = engine.recommend(coffee, _library(), None)
    assert rec["recommendedProfile"] == plain["recommendedProfile"]
    assert rec["rationale"].startswith(
        "You've pulled this coffee 2 times but haven't said which was good, "
        "so this comes from the rules.")


def test_a_rule_pick_you_disliked_is_named_but_not_changed():
    profiles = _library()
    coffee = _coffee(roastLevel="light")
    plain = engine.recommend(coffee, profiles, None)["recommendedProfile"]
    picked = next(p for p in profiles
                  if (p["name"], p["source"]) == (plain["name"], plain["source"]))
    for extra in ({"rating": 2}, {"verdict": "worse"}, {}):
        d = pathlib.Path(tempfile.mkdtemp())
        folder = d / "profiles" / "community"
        folder.mkdir(parents=True)
        # Pushed under another name: matched by its phases.
        (folder / machine.safe_filename("My bean")).write_text(
            json.dumps({**picked, "name": "My bean", "source": "community"}))
        shots.save_shot(d, coffee["id"], _s(1, profileName="My bean", **extra))
        rec = engine.recommend(coffee, profiles, d)
        assert rec["recommendedProfile"] == plain
        assert ("grind may be the cause" in rec["rationale"]) == bool(extra), rec["rationale"]


def test_one_unjudged_pull_is_worded_for_one():
    d = pathlib.Path(tempfile.mkdtemp())
    coffee = _coffee(roastLevel="light")
    shots.save_shot(d, coffee["id"], _s(1))
    assert engine.recommend(coffee, _library(), d)["rationale"].startswith(
        "You've pulled this coffee once but haven't said if it was good, "
        "so this comes from the rules.")


def test_a_winner_missing_from_the_library_skips_the_warning():
    d = pathlib.Path(tempfile.mkdtemp())
    coffee = _coffee(roastLevel="light")
    shots.save_shot(d, coffee["id"], _s(1, rating=1))
    real = matching.rank
    matching.rank = lambda *a: [{**r, "source": "elsewhere"} for r in real(*a)]
    try:
        rec = engine.recommend(coffee, _library(), d)
    finally:
        matching.rank = real
    assert "grind may be the cause" not in rec["rationale"]


def test_judged_shots_that_do_not_count_are_not_called_unjudged():
    for records, said in (
        ([_s(1, rating=3)], "once and it doesn't count as a good one yet, "),
        ([_s(1, verdict="same"), _s(2)], "2 times and none counts as a good one yet, "),
    ):
        d = pathlib.Path(tempfile.mkdtemp())
        coffee = _coffee(roastLevel="light")
        for record in records:
            shots.save_shot(d, coffee["id"], record)
        assert engine.recommend(coffee, _library(), d)["rationale"].startswith(
            f"You've pulled this coffee {said}so this comes from the rules.")


def test_a_shot_in_two_files_keeps_the_rating_on_either_copy():
    coffee = _coffee(name="Two Copies", roastLevel="light")
    first, second = engine._shot_lookup_ids(coffee)
    for rated, plain in ((first, second), (second, first)):
        d = pathlib.Path(tempfile.mkdtemp())
        shots.save_shot(d, rated, _s(1, rating=5))
        shots.save_shot(d, plain, _s(1))
        (only,) = engine._bean_shots(d, coffee)
        assert only["rating"] == 5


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
    print(f"\n{len(fns) - failed}/{len(fns)} engine tests passed.")
    return failed == 0


# ── your overrides ──────────────────────────────────────────────────────────────
#
# The engine works out a temperature and a ratio; these let you disagree. The
# rule is that the most specific instruction wins outright, per field, and that
# the safety clamp still has the last word and says so when it bites.


def _bean(**over):
    base = {"id": "ovr-bean", "name": "Override Bean", "roastLevel": "light"}
    base.update(over)
    return base


def test_a_bean_you_have_pinned_gets_the_number_you_pinned():
    from advisor import engine

    plain = engine.recipe_for(_bean())
    assert plain["temperatureC"] == 94.0 and plain["ratio"] == "1:2.75"

    pinned = engine.recipe_for(_bean(preferredTemperatureC=91.0))
    assert pinned["temperatureC"] == 91.0
    assert pinned["ratio"] == "1:2.75", "pinning temperature must not disturb the ratio"
    assert any("91" in n for n in pinned["notes"]), pinned["notes"]

    ratio = engine.recipe_for(_bean(preferredRatio="1:2"))
    assert ratio["ratio"] == "1:2"
    assert ratio["temperatureC"] == 94.0, "pinning the ratio must not disturb temperature"


def test_a_standing_offset_moves_everything_that_is_not_pinned():
    import tempfile

    from advisor import engine, prefs

    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        prefs.save(d, temperatureOffsetC=-1.5, ratioOffset=0.25)

        shifted = engine.recipe_for(_bean(), d)
        assert shifted["temperatureC"] == 92.5, shifted["temperatureC"]
        assert shifted["ratio"] == "1:3", shifted["ratio"]

        # ...but a pinned bean means what it says, not "that minus your degree".
        pinned = engine.recipe_for(_bean(preferredTemperatureC=91.0), d)
        assert pinned["temperatureC"] == 91.0, pinned["temperatureC"]
        # The unpinned field still takes the standing offset.
        assert pinned["ratio"] == "1:3", pinned["ratio"]


def test_a_standing_offset_is_bounded():
    """A mistyped -10 would flatten every roast level onto the clamp floor, and
    the clamp would hide it."""
    import tempfile

    from advisor import prefs

    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        saved = prefs.save(d, temperatureOffsetC=-40.0, ratioOffset=99.0)
        assert saved["temperatureOffsetC"] == -prefs.MAX_TEMPERATURE_OFFSET_C
        assert saved["ratioOffset"] == prefs.MAX_RATIO_OFFSET
        # ...and a hand-edited file is clamped on the way back in, too.
        (d / "state" / prefs.STATE_FILE).write_text('{"temperatureOffsetC": -40}')
        assert prefs.load(d)["temperatureOffsetC"] == -prefs.MAX_TEMPERATURE_OFFSET_C


def test_the_safety_clamp_still_binds_an_override_and_says_so():
    from advisor import engine

    hot = engine.recipe_for(_bean(preferredTemperatureC=99.0))
    assert hot["temperatureC"] == engine.TEMP_HARD_MAX
    assert any("outside" in n and "96" in n for n in hot["notes"]), hot["notes"]

    cold = engine.recipe_for(_bean(preferredTemperatureC=70.0))
    assert cold["temperatureC"] == engine.TEMP_HARD_MIN
    assert any("outside" in n for n in cold["notes"]), cold["notes"]


def test_an_override_always_shows_up_in_the_rationale():
    """No number should be silently yours — if the engine didn't choose it, the
    rationale has to say who did."""
    from advisor import engine

    profiles = engine.load_profiles(ROOT / "data")
    rec = engine.recommend(_bean(preferredTemperatureC=91.0, preferredRatio="1:2"),
                           profiles, ROOT / "data")
    assert rec["suggestedTemperatureC"] == 91.0
    assert rec["suggestedRatio"] == "1:2"
    assert "91" in rec["rationale"] and "1:2" in rec["rationale"], rec["rationale"]


def test_a_standing_offset_replaces_the_learned_one_rather_than_stacking():
    """Both move the same lever. Applying both counts one preference twice: you
    set -1C, you rate the resulting shots well, calibration learns -1C from those
    ratings, and the total quietly becomes -2C."""
    import tempfile
    from unittest import mock

    from advisor import engine, prefs

    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        with mock.patch("advisor.calibrate.roast_offsets", return_value=(-1.0, -0.2)):
            learned = engine.recipe_for(_bean(), d)
            assert learned["temperatureC"] == 93.0, "the learned offset should apply alone"

            prefs.save(d, temperatureOffsetC=-1.0)
            both = engine.recipe_for(_bean(), d)
            # -1 from the preference, NOT -2 from preference plus learned.
            assert both["temperatureC"] == 93.0, both["temperatureC"]
            assert any("set aside" in n for n in both["notes"]), both["notes"]
            # The ratio has no standing preference, so what the shots said still applies.
            assert both["ratio"] != "1:2.75", both["ratio"]


def test_preferences_never_feed_the_learner():
    """calibrate reads the shot log and nothing else. Setting a preference must
    not change a single coefficient."""
    import tempfile

    from advisor import calibrate, prefs

    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        before = calibrate.coefficients(d)
        prefs.save(d, temperatureOffsetC=-3.0, ratioOffset=1.0)
        assert calibrate.coefficients(d) == before


def test_a_junk_ratio_is_ignored_rather_than_crashing():
    from advisor import engine

    for junk in ("nonsense", "", "1:", ":2", "1:0"):
        result = engine.recipe_for(_bean(preferredRatio=junk))
        assert result["ratio"] == "1:2.75", f"{junk!r} should have been ignored"


def test_a_pinned_dose_beats_the_roasters_and_the_default():
    from advisor import engine

    assert engine.recipe_for(_bean())["doseGrams"] == engine.DEFAULT_DOSE_GRAMS
    assert engine.recipe_for(_bean(roasterSuggestedDoseGrams=20.0))["doseGrams"] == 20.0
    both = _bean(roasterSuggestedDoseGrams=20.0, preferredDoseGrams=17.0)
    assert engine.recipe_for(both)["doseGrams"] == 17.0


def test_the_push_modal_lets_you_change_the_numbers():
    from advisor import web

    for marker in ('id="ovrTemp"', 'id="ovrDose"', 'id="ovrRatio"', 'id="ovrRemember"',
                   "overrideParams", "checkOverrides", "refreshPushPreview",
                   'id="prefTemp"', "/api/prefs"):
        assert marker in web._PAGE, marker
    # The preview is re-run when a number changes, so what's shown is what's sent.
    assert "refreshPushPreview()" in web._PAGE


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)
