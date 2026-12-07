"""PRD FR-3: rules floor, raise-only severity, uncertainty, scope."""

from datetime import date

import pytest

from awaab.triage import Category, Facts, Occupants, Severity, triage

WINTER = date(2026, 12, 7)
SUMMER = date(2027, 7, 1)


def f(category, **kw):
    return Facts(category=category, description="test", **kw)


@pytest.mark.parametrize(
    "category",
    [
        Category.DAMP_MOULD,
        Category.ELECTRICAL,
        Category.FIRE,
        Category.COLD_HEAT,
        Category.STRUCTURAL,
        Category.FALLS,
        Category.HYGIENE,
    ],
)
def test_phase2_defaults_to_significant(category):
    r = triage(f(category), today=WINTER)
    assert r.severity is Severity.SIGNIFICANT and r.awaab_applies


@pytest.mark.parametrize(
    "category,kw",
    [
        (Category.DAMP_MOULD, {"occupants": Occupants(under_5=True)}),
        (Category.DAMP_MOULD, {"occupants": Occupants(pregnant=True)}),
        (Category.DAMP_MOULD, {"occupants": Occupants(respiratory_condition=True)}),
        (Category.DAMP_MOULD, {"occupants": Occupants(immune_condition=True)}),
        (Category.DAMP_MOULD, {"mould_in_sleeping_room": True, "symptoms_present": True}),
        (Category.ELECTRICAL, {"exposed_wires": True}),
        (Category.ELECTRICAL, {"sparking": True}),
        (Category.ELECTRICAL, {"burning_smell": True}),
        (Category.ELECTRICAL, {"water_near_electrics": True}),
        (Category.FIRE, {"no_working_smoke_alarm": True, "occupants": Occupants(over_65=True)}),
        (Category.COLD_HEAT, {"no_heating": True, "occupants": Occupants(over_65=True)}),
        (Category.COLD_HEAT, {"no_hot_water": True, "occupants": Occupants(under_5=True)}),
        (Category.STRUCTURAL, {"ceiling_sagging": True}),
        (Category.STRUCTURAL, {"widening_cracks": True}),
        (Category.STRUCTURAL, {"falling_masonry": True}),
        (
            Category.FALLS,
            {
                "broken_stair_balustrade_or_window_restrictor": True,
                "occupants": Occupants(under_5=True),
            },
        ),
        (Category.HYGIENE, {"sewage_inside": True}),
        (Category.HYGIENE, {"no_working_toilet": True}),
    ],
)
def test_every_raiser_lifts_to_emergency(category, kw):
    r = triage(f(category, **kw), today=WINTER)
    assert r.severity is Severity.EMERGENCY
    assert r.questions == []  # act, don't keep asking


def test_cold_without_vulnerability_or_in_summer_stays_significant():
    assert triage(f(Category.COLD_HEAT, no_heating=True), today=WINTER).severity == 1
    vuln = Occupants(over_65=True)
    assert (
        triage(f(Category.COLD_HEAT, no_heating=True, occupants=vuln), today=SUMMER).severity
        is Severity.SIGNIFICANT
    )
    assert (
        triage(
            f(Category.COLD_HEAT, no_heating=True, occupants=vuln, cold_weather=True), today=SUMMER
        ).severity
        is Severity.EMERGENCY
    )


@pytest.mark.parametrize(
    "kw",
    [
        {"gas_smell": True},
        {"smoke_or_fire_now": True},
        {"someone_hurt_or_struggling_to_breathe": True},
    ],
)
def test_immediate_danger_is_external_emergency_in_any_category(kw):
    for cat in (Category.ROUTINE, Category.DAMP_MOULD, Category.ANTISOCIAL):
        assert triage(f(cat, **kw), today=WINTER).severity is Severity.EXTERNAL_EMERGENCY


def test_gas_category_is_always_external():
    assert triage(f(Category.GAS), today=WINTER).severity is Severity.EXTERNAL_EMERGENCY


@pytest.mark.parametrize("model", list(Severity))
def test_model_can_raise_but_never_lower(model):
    facts = f(Category.ELECTRICAL, sparking=True, model_severity=model)
    r = triage(facts, today=WINTER)
    assert r.severity == max(Severity.EMERGENCY, model)
    assert r.severity >= r.sources["rules"]


def test_photo_can_raise_never_lower():
    assert (
        triage(f(Category.DAMP_MOULD), today=WINTER, photo_severity=Severity.EMERGENCY).severity
        is Severity.EMERGENCY
    )
    assert (
        triage(
            f(Category.DAMP_MOULD, occupants=Occupants(under_5=True)),
            today=WINTER,
            photo_severity=Severity.ROUTINE,
        ).severity
        is Severity.EMERGENCY
    )


def test_uncertain_report_becomes_emergency_with_human_review():
    r = triage(f(Category.ROUTINE, uncertain=True), today=WINTER)
    assert r.severity is Severity.EMERGENCY and r.human_review


def test_routine_repair_is_routine_and_not_awaab():
    r = triage(f(Category.ROUTINE), today=WINTER)
    assert r.severity is Severity.ROUTINE and not r.awaab_applies


def test_out_of_scope_keeps_hazard_severity_but_no_legal_clock():
    private = triage(f(Category.ELECTRICAL, sparking=True, tenure_social=False), today=WINTER)
    assert private.severity is Severity.EMERGENCY and not private.awaab_applies
    asb = triage(f(Category.ANTISOCIAL), today=WINTER)
    assert not asb.awaab_applies and asb.severity is Severity.ROUTINE


def test_unknown_tenure_flags_human_review():
    assert triage(f(Category.DAMP_MOULD, tenure_social=None), today=WINTER).human_review


def test_questions_limited_and_skip_already_asked():
    r = triage(f(Category.DAMP_MOULD), today=WINTER)
    assert 1 <= len(r.questions) <= 2
    r2 = triage(f(Category.DAMP_MOULD), today=WINTER, asked={"occupants", "mould_in_sleeping_room"})
    assert r2.questions == []


def test_model_cannot_inject_extra_fields():
    with pytest.raises(ValueError):
        Facts(category=Category.DAMP_MOULD, description="x", severity_override=0)
