"""Deterministic hazard triage. The model supplies facts; these rules set the severity floor.

Final severity = max(rules floor, model suggestion, photo assessment). Nothing lowers it.
Anything uncertain becomes Emergency with human review.
"""

from __future__ import annotations

from datetime import date
from enum import IntEnum, StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Severity(IntEnum):
    ROUTINE = 0
    SIGNIFICANT = 1
    EMERGENCY = 2
    EXTERNAL_EMERGENCY = 3  # gas, fire now, someone hurt: 999 / National Gas first


class Category(StrEnum):
    DAMP_MOULD = "damp_mould"
    ELECTRICAL = "electrical"
    FIRE = "fire"
    COLD_HEAT = "excess_cold_heat"
    STRUCTURAL = "structural"
    FALLS = "falls"
    HYGIENE = "hygiene"
    GAS = "gas"
    ROUTINE = "routine_repair"
    ANTISOCIAL = "antisocial_behaviour"
    OVERCROWDING = "overcrowding"


PHASE2 = {
    Category.DAMP_MOULD,
    Category.ELECTRICAL,
    Category.FIRE,
    Category.COLD_HEAT,
    Category.STRUCTURAL,
    Category.FALLS,
    Category.HYGIENE,
}
NOT_LANDLORD_FAULT = {Category.ANTISOCIAL, Category.OVERCROWDING}


class Occupants(BaseModel):
    model_config = ConfigDict(extra="forbid")
    under_5: bool = False
    over_65: bool = False
    pregnant: bool = False
    respiratory_condition: bool = False
    immune_condition: bool = False
    disability: bool = False

    @property
    def health_vulnerable(self) -> bool:
        return self.respiratory_condition or self.immune_condition or self.disability

    @property
    def any(self) -> bool:
        return any(self.model_dump().values())


class Facts(BaseModel):
    """What the caller said, structured by the model via the record_triage tool."""

    model_config = ConfigDict(extra="forbid")
    category: Category
    description: str = Field(max_length=2000)
    location: str | None = Field(default=None, max_length=200)
    occupants: Occupants = Field(default_factory=Occupants)
    tenure_social: bool | None = True  # None = caller unsure
    # immediate danger
    gas_smell: bool = False
    smoke_or_fire_now: bool = False
    someone_hurt_or_struggling_to_breathe: bool = False
    # category raisers
    symptoms_present: bool = False
    mould_in_sleeping_room: bool = False
    exposed_wires: bool = False
    sparking: bool = False
    burning_smell: bool = False
    water_near_electrics: bool = False
    no_working_smoke_alarm: bool = False
    no_heating: bool = False
    no_hot_water: bool = False
    cold_weather: bool | None = None  # None = infer from the date
    ceiling_sagging: bool = False
    widening_cracks: bool = False
    falling_masonry: bool = False
    broken_stair_balustrade_or_window_restrictor: bool = False
    sewage_inside: bool = False
    no_working_toilet: bool = False
    # model's own view and confidence
    model_severity: Severity | None = None
    uncertain: bool = False


class TriageResult(BaseModel):
    category: Category
    severity: Severity
    awaab_applies: bool
    human_review: bool
    reasons: list[str]
    sources: dict[str, Severity]
    questions: list[str]
    question_keys: list[str] = []


def _cold_season(today: date) -> bool:
    return today.month in (10, 11, 12, 1, 2, 3, 4)


def rules_floor(f: Facts, today: date) -> tuple[Severity, list[str]]:
    reasons: list[str] = []
    occ = f.occupants

    if f.gas_smell:
        return Severity.EXTERNAL_EMERGENCY, ["Gas smell: National Gas Emergency Service first"]
    if f.smoke_or_fire_now:
        return Severity.EXTERNAL_EMERGENCY, ["Smoke or fire now: 999 first"]
    if f.someone_hurt_or_struggling_to_breathe:
        return Severity.EXTERNAL_EMERGENCY, ["Someone hurt or struggling to breathe: 999 first"]
    if f.category is Category.GAS:
        return Severity.EXTERNAL_EMERGENCY, ["Any gas report is an emergency"]

    if f.category not in PHASE2:
        return Severity.ROUTINE, ["Not a phase 2 hazard category"]

    floor = Severity.SIGNIFICANT
    reasons.append(f"{f.category.value} is a phase 2 hazard")

    def raise_(why: str) -> None:
        nonlocal floor
        floor = max(floor, Severity.EMERGENCY)
        reasons.append(why)

    match f.category:
        case Category.DAMP_MOULD:
            if occ.under_5:
                raise_("Child under 5 in a home with damp or mould")
            if occ.pregnant:
                raise_("Pregnancy in a home with damp or mould")
            if occ.respiratory_condition or occ.immune_condition:
                raise_("Respiratory or immune condition in a home with damp or mould")
            if f.mould_in_sleeping_room and f.symptoms_present:
                raise_("Mould where someone sleeps, with symptoms")
        case Category.ELECTRICAL:
            for flag, why in (
                (f.exposed_wires, "Exposed wires"),
                (f.sparking, "Sparking"),
                (f.burning_smell, "Burning smell"),
                (f.water_near_electrics, "Water near electrics"),
            ):
                if flag:
                    raise_(why)
        case Category.FIRE:
            if f.no_working_smoke_alarm and occ.any:
                raise_("No working smoke alarm with a vulnerable occupant")
        case Category.COLD_HEAT:
            cold = f.cold_weather if f.cold_weather is not None else _cold_season(today)
            vulnerable = occ.over_65 or occ.under_5 or occ.health_vulnerable or occ.pregnant
            if (f.no_heating or f.no_hot_water) and vulnerable and cold:
                raise_("No heating or hot water in cold weather with a vulnerable occupant")
        case Category.STRUCTURAL:
            for flag, why in (
                (f.ceiling_sagging, "Ceiling sagging"),
                (f.widening_cracks, "Widening cracks"),
                (f.falling_masonry, "Falling masonry"),
            ):
                if flag:
                    raise_(why)
        case Category.FALLS:
            if f.broken_stair_balustrade_or_window_restrictor and (occ.under_5 or occ.over_65):
                raise_("Fall hazard with a young child or older person at home")
        case Category.HYGIENE:
            if f.sewage_inside:
                raise_("Sewage inside the home")
            if f.no_working_toilet:
                raise_("No working toilet")
    return floor, reasons


_QUESTIONS: dict[Category, list[tuple[str, str]]] = {
    Category.DAMP_MOULD: [
        (
            "occupants",
            "Does anyone at home have a baby or child under five, a pregnancy, or a "
            "breathing or immune condition?",
        ),
        ("mould_in_sleeping_room", "Is the mould in a room where someone sleeps?"),
    ],
    Category.ELECTRICAL: [
        ("sparking", "Is anything sparking, smelling of burning, or near water?"),
    ],
    Category.COLD_HEAT: [
        ("occupants", "Is anyone at home over 65, under five, or living with a health condition?"),
    ],
    Category.FALLS: [
        ("occupants", "Is there a young child or an older person living there?"),
    ],
    Category.FIRE: [
        ("no_working_smoke_alarm", "Do you have a working smoke alarm?"),
    ],
}


def triage(
    facts: Facts,
    *,
    today: date,
    photo_severity: Severity | None = None,
    asked: set[str] | None = None,
) -> TriageResult:
    floor, reasons = rules_floor(facts, today)
    sources: dict[str, Severity] = {"rules": floor}
    if facts.model_severity is not None:
        sources["model"] = facts.model_severity
    if photo_severity is not None:
        sources["photo"] = photo_severity
    if facts.uncertain:
        sources["uncertain"] = Severity.EMERGENCY
        reasons.append("Unclear report: treated as an emergency pending human review")
    severity = max(sources.values())

    out_of_scope = facts.category in NOT_LANDLORD_FAULT or facts.tenure_social is False
    awaab = facts.category in PHASE2 and not out_of_scope
    if out_of_scope:
        # Severity describes the hazard and is never lowered; only the legal clock is off.
        reasons.append("Outside Awaab's Law (not a social landlord's building fault)")

    asked = asked or set()
    pending = [(key, q) for key, q in _QUESTIONS.get(facts.category, []) if key not in asked]
    if severity >= Severity.EMERGENCY:
        pending = []  # no more questions once it is an emergency: act
    return TriageResult(
        category=facts.category,
        severity=severity,
        awaab_applies=awaab,
        human_review=facts.uncertain or facts.tenure_social is None,
        reasons=reasons,
        sources=sources,
        questions=[q for _, q in pending[:2]],
        question_keys=[key for key, _ in pending[:2]],
    )
