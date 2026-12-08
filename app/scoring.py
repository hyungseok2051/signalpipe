"""ICP fit, signal scoring (0-100) and the "Why Now" outreach brief generator.

The score is deliberately explainable: every point comes from one of five
factors, and the breakdown is stored with the signal so a seller can see why
an account surfaced today.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import DEFAULT_ICP
from .entity import CompanyRef

SIGNAL_LABELS: dict[str, str] = {
    "ma_acquisition": "M&A / Acquisition",
    "ipo_filing": "IPO / Public Offering",
    "funding_round": "Funding Round",
    "federal_award": "Federal Contract Award",
    "material_agreement": "Material Agreement",
    "exec_change": "Executive Change",
    "expansion": "Expansion / New Site",
    "partnership": "Partnership",
    "federal_regulation": "Regulatory Action",
    "product_launch": "Product Launch",
    "dev_momentum": "Engineering Momentum",
    "earnings": "Earnings / Guidance",
    "layoffs": "Layoffs / Restructuring",
    "other_event": "Other Event",
}

# What a seller of B2B services typically pitches when this happens, and the
# angle for the first touch. Used by the rule-based brief generator.
SIGNAL_PLAYBOOK: dict[str, dict[str, str]] = {
    "ma_acquisition": {
        "trigger": "a closed or announced acquisition",
        "angle": "Post-merger integration: systems consolidation, data migration, and a 90-day integration plan the combined org will need immediately.",
        "opening": "Saw {company} just closed {detail} - integration work usually starts with duplicate systems, not org charts.",
        "pain": "duplicate tooling, integration backlog, key-person risk",
    },
    "ipo_filing": {
        "trigger": "an IPO registration",
        "angle": "Pre-IPO readiness: financial controls, audit trail, security posture, and reporting infrastructure ahead of the S-1 review cycle.",
        "opening": "{company} filed {detail} - most teams underestimate the controls work the underwriters will ask for.",
        "pain": "audit readiness, SOC 2, reporting automation",
    },
    "funding_round": {
        "trigger": "a new funding round",
        "angle": "Deployment plan for fresh capital: hiring ramp, tooling consolidation, and the operating cadence a board will expect next quarter.",
        "opening": "Congrats on {detail} at {company} - the next 90 days are usually about turning the round into headcount and systems.",
        "pain": "hiring ramp, process debt, board reporting",
    },
    "federal_award": {
        "trigger": "a new federal award",
        "angle": "Contract execution support: compliance documentation, staffing ramp against the period of performance, and reporting that survives an audit.",
        "opening": "{company} just won {detail} - the compliance clock starts on day one of the period of performance.",
        "pain": "compliance, staffing ramp, contract reporting",
    },
    "material_agreement": {
        "trigger": "a material agreement",
        "angle": "Operationalizing the new agreement: workflow, data exchange, and the internal owners who have to deliver on it.",
        "opening": "{company} disclosed {detail} this week - new agreements usually expose process gaps within a quarter.",
        "pain": "workflow gaps, vendor handoff, delivery risk",
    },
    "exec_change": {
        "trigger": "a senior leadership change",
        "angle": "New-leader window: a 90-day assessment of current vendors, spend, and roadmap before the new executive locks in a plan.",
        "opening": "New leadership at {company} usually means a vendor and roadmap review in the first 90 days.",
        "pain": "vendor churn risk, re-org, budget reset",
    },
    "expansion": {
        "trigger": "an expansion or new location",
        "angle": "Multi-site rollout: repeatable deployment, regional staffing, and the reporting layer that keeps new sites consistent.",
        "opening": "{company} is expanding - the second site is where the process either standardizes or breaks.",
        "pain": "repeatable rollout, regional hiring, standardization",
    },
    "partnership": {
        "trigger": "a new partnership",
        "angle": "Partner enablement: integration surface, shared SLAs, and joint pipeline the partnership needs to produce revenue.",
        "opening": "{company} announced {detail} - partnerships usually stall on integration and enablement, not on the press release.",
        "pain": "integration, enablement, shared metrics",
    },
    "federal_regulation": {
        "trigger": "a new regulatory action",
        "angle": "Compliance window: map the rule to current controls, close documentation gaps, and prepare evidence ahead of the effective date.",
        "opening": "New rule activity around {detail} - the affected teams usually need a compliance gap map before the comment period closes.",
        "pain": "compliance mapping, documentation, audit evidence",
    },
    "product_launch": {
        "trigger": "a product release",
        "angle": "Launch follow-through: adoption instrumentation, pricing packaging, and support readiness for the new surface.",
        "opening": "{company} shipped {detail} - launches tend to reveal adoption and packaging gaps in the first month.",
        "pain": "adoption, packaging, support load",
    },
    "dev_momentum": {
        "trigger": "accelerating engineering activity",
        "angle": "Developer platform fit: CI/CD, observability, or security tooling the team's release cadence is already asking for.",
        "opening": "{company}'s engineering output is accelerating - that is usually the moment tooling debt becomes a hiring problem.",
        "pain": "tooling debt, CI reliability, onboarding",
    },
    "earnings": {
        "trigger": "an earnings disclosure",
        "angle": "Efficiency narrative: cost-per-transaction, automation, and the operating metrics that show up in the next quarter's guidance.",
        "opening": "{company} just reported - guidance usually turns into a spend review before it turns into a hiring plan.",
        "pain": "margin pressure, efficiency targets, automation",
    },
    "layoffs": {
        "trigger": "a restructuring",
        "angle": "Do-more-with-less: automation of the workflows the remaining team now owns.",
        "opening": "After the restructuring at {company}, the same output is expected from a smaller team.",
        "pain": "capacity gap, automation, retained-scope risk",
    },
    "other_event": {
        "trigger": "a public company event",
        "angle": "Discovery call anchored on the event: what changed, who owns it, and what breaks first.",
        "opening": "Saw the {company} news on {detail} - worth a short conversation on what it changes for your team.",
        "pain": "unknown - qualify on the call",
    },
}

# Keyword rules used when an API gives us free text instead of structured codes
# (GDELT headlines, EDGAR keyword search, Federal Register abstracts).
TYPE_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("ma_acquisition", ("acquire", "acquisition", "merger", "to buy", "takeover", "definitive agreement to purchase")),
    ("ipo_filing", ("ipo", "initial public offering", "s-1", "direct listing", "goes public")),
    ("funding_round", ("raises", "raised", "series a", "series b", "series c", "series d", "funding round", "seed round", "valuation")),
    ("exec_change", ("appoints", "appointed", "names new ceo", "new chief", "resigns", "steps down", "cfo", "ceo")),
    ("expansion", ("expansion", "expands", "new facility", "new plant", "opens office", "new headquarters", "groundbreaking")),
    ("layoffs", ("layoff", "layoffs", "job cuts", "restructuring", "workforce reduction")),
    ("partnership", ("partnership", "partners with", "joint venture", "strategic alliance", "collaboration")),
    ("federal_regulation", ("final rule", "proposed rule", "regulation", "compliance deadline", "rulemaking")),
    ("product_launch", ("launches", "launch", "unveils", "releases new", "general availability")),
    ("earnings", ("earnings", "quarterly results", "revenue guidance", "beats estimates", "misses estimates")),
]

GRADE_BANDS: list[tuple[float, str]] = [(85, "A+"), (70, "A"), (55, "B"), (40, "C"), (0, "D")]


def classify_text(text: str | None) -> str:
    """Best-effort signal type from free text (used by GDELT / keyword search)."""
    if not text:
        return "other_event"
    low = text.lower()
    best: tuple[int, str] = (0, "other_event")
    for signal_type, keywords in TYPE_KEYWORDS:
        for kw in keywords:
            if kw in low:
                weight = len(kw)
                if weight > best[0]:
                    best = (weight, signal_type)
    return best[1]


def signal_label(signal_type: str) -> str:
    return SIGNAL_LABELS.get(signal_type, signal_type.replace("_", " ").title())


def grade_for(score: float) -> str:
    for threshold, grade in GRADE_BANDS:
        if score >= threshold:
            return grade
    return "D"


def recency_factor(published_at: datetime | None, now: datetime | None = None, half_life_days: float = 7.0) -> float:
    """Exponential decay: today = 1.0, one half-life ago = 0.5."""
    if published_at is None:
        return 0.3
    now = now or datetime.now(timezone.utc)
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    age_days = (now - published_at).total_seconds() / 86400.0
    if age_days < 0:
        age_days = 0.0
    return round(2 ** (-age_days / half_life_days), 4)


def _band_for_employees(band: str | None) -> str | None:
    return band


def fit_factor(company: CompanyRef | None, icp: dict[str, Any] | None = None, hint_industry: str | None = None) -> tuple[float, dict[str, Any]]:
    """ICP fit in 0..1 from industry, geography and size. Unknowns are neutral."""
    icp = icp or DEFAULT_ICP
    industries = [i.lower() for i in icp.get("industries", [])]
    bands = set(icp.get("employee_bands", []))
    geos = [g.upper() for g in icp.get("geographies", [])]

    if company is None:
        industry = hint_industry
        geo_known = False
        band = None
    else:
        industry = company.industry or hint_industry
        geo_known = bool(company.country)
        band = _band_for_employees(company.employee_band)

    if industry:
        industry_fit = 1.0 if industry.lower() in industries else 0.35
    else:
        industry_fit = 0.5

    if not geo_known:
        geo_fit = 0.55
    else:
        geo_fit = 1.0 if (company and (company.country or "").upper() in geos) else 0.4

    if not band:
        size_fit = 0.55
    else:
        size_fit = 1.0 if band in bands else 0.45

    total = round(0.5 * industry_fit + 0.25 * geo_fit + 0.25 * size_fit, 4)
    return total, {
        "industry": industry or "unknown",
        "industry_fit": industry_fit,
        "geo_fit": geo_fit,
        "size_fit": size_fit,
    }


def corroboration_factor(source_count: int, type_count: int) -> float:
    """More independent sources / signal types around one account = stronger."""
    source_count = max(1, source_count)
    type_count = max(1, type_count)
    return round(min(1.0, 0.3 + 0.25 * (source_count - 1) + 0.15 * (type_count - 1)), 4)


def value_factor(value_usd: float | None) -> float:
    if not value_usd or value_usd <= 0:
        return 0.35
    return round(min(1.0, math.log10(1 + float(value_usd)) / 10.0), 4)


@dataclass
class ScoreResult:
    score: float
    grade: str
    breakdown: dict[str, Any] = field(default_factory=dict)


WEIGHTS = {
    "strength": 0.32,
    "recency": 0.22,
    "fit": 0.20,
    "corroboration": 0.14,
    "value": 0.12,
}


def score_signal(
    signal_type: str,
    published_at: datetime | None,
    company: CompanyRef | None = None,
    *,
    icp: dict[str, Any] | None = None,
    source_count: int = 1,
    type_count: int = 1,
    value_usd: float | None = None,
    hint_industry: str | None = None,
    now: datetime | None = None,
) -> ScoreResult:
    icp = icp or DEFAULT_ICP
    weights_map: dict[str, float] = icp.get("signal_weights", {})
    strength = float(weights_map.get(signal_type, 0.45))
    recency = recency_factor(published_at, now=now)
    fit, fit_detail = fit_factor(company, icp, hint_industry=hint_industry)
    corroboration = corroboration_factor(source_count, type_count)
    value = value_factor(value_usd)

    raw = (
        WEIGHTS["strength"] * strength
        + WEIGHTS["recency"] * recency
        + WEIGHTS["fit"] * fit
        + WEIGHTS["corroboration"] * corroboration
        + WEIGHTS["value"] * value
    )
    score = round(min(100.0, max(0.0, raw * 100)), 1)
    breakdown = {
        "strength": round(strength, 3),
        "recency": recency,
        "fit": fit,
        "corroboration": corroboration,
        "value": value,
        "source_count": source_count,
        "type_count": type_count,
        "value_usd": value_usd,
        "weights": WEIGHTS,
        "fit_detail": fit_detail,
    }
    return ScoreResult(score=score, grade=grade_for(score), breakdown=breakdown)


# --- "Why Now" brief --------------------------------------------------------

def _fmt_money(value: float | None) -> str:
    if not value:
        return ""
    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:.1f}B"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:,.0f}"


def _fmt_date(value: datetime | None) -> str:
    if not value:
        return "date unknown"
    return value.strftime("%b %d, %Y")


def build_why_now(
    *,
    company_name: str,
    signal_type: str,
    title: str,
    published_at: datetime | None,
    source: str,
    url: str | None,
    facts: dict[str, Any] | None = None,
    score: float | None = None,
    breakdown: dict[str, Any] | None = None,
    icp: dict[str, Any] | None = None,
) -> str:
    """Rule-based outreach brief. Deterministic, no LLM required."""
    facts = facts or {}
    breakdown = breakdown or {}
    icp = icp or DEFAULT_ICP
    play = SIGNAL_PLAYBOOK.get(signal_type, SIGNAL_PLAYBOOK["other_event"])

    detail = facts.get("detail") or title
    if len(str(detail)) > 140:
        detail = str(detail)[:137].rstrip() + "..."

    company = company_name or "This account"
    lines: list[str] = []
    lines.append(f"### Why now - {company}")
    lines.append("")
    lines.append("**What happened**")
    lines.append(f"- {_fmt_date(published_at)}: {title}")
    if facts.get("form"):
        items = facts.get("items") or []
        item_txt = f" (Item {', '.join(str(i) for i in items)})" if items else ""
        lines.append(f"- Filed form {facts['form']}{item_txt} with the SEC")
    if facts.get("agency"):
        lines.append(f"- Awarding agency: {facts['agency']}")
    if facts.get("award_amount"):
        lines.append(f"- Award value: {_fmt_money(facts['award_amount'])}")
    if facts.get("value_note"):
        lines.append(f"- {facts['value_note']}")
    if facts.get("industry"):
        lines.append(f"- Industry: {facts['industry']}")
    if facts.get("keyword"):
        lines.append(f"- Matched on: \"{facts['keyword']}\"")

    lines.append("")
    lines.append("**Why it matters now**")
    fit_detail = breakdown.get("fit_detail", {})
    industry_txt = fit_detail.get("industry") if isinstance(fit_detail, dict) else None
    icp_name = icp.get("name", "your ICP")
    fit_line = (
        f"- {company} sits in {industry_txt}, inside the {icp_name} profile."
        if industry_txt and industry_txt != "unknown"
        else f"- Account fit for {icp_name} is not yet confirmed - qualify industry and size on the call."
    )
    lines.append(fit_line)
    if score is not None:
        lines.append(f"- Signal strength {score}/100 (grade {grade_for(score)}) - {play['trigger']} is one of the highest-intent triggers in the playbook.")
    else:
        lines.append(f"- {play['trigger'].capitalize()} is a high-intent buying trigger.")
    if breakdown.get("source_count", 1) and breakdown.get("source_count", 1) > 1:
        lines.append(f"- Corroborated across {breakdown['source_count']} independent sources.")
    lines.append(f"- Likely pain: {play['pain']}.")

    lines.append("")
    lines.append("**Suggested angle**")
    lines.append(f"- {play['angle']}")
    lines.append(f"- Opening line: \"{play['opening'].format(company=company, detail=detail)}\"")

    lines.append("")
    lines.append("**Source**")
    lines.append(f"- {source}" + (f" - {url}" if url else ""))
    return "\n".join(lines)


def build_llm_prompt(
    *,
    company_name: str,
    signal_type: str,
    title: str,
    summary: str | None,
    published_at: datetime | None,
    facts: dict[str, Any] | None,
    icp: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Prompt scaffold so a customer can plug in their own LLM (BYO key)."""
    icp = icp or DEFAULT_ICP
    system = (
        "You are a B2B outbound strategist. Write a 120-word 'why now' note for a seller. "
        "Be specific, cite only the supplied facts, never invent numbers, and end with one concrete opening line."
    )
    user = (
        f"ICP: {icp.get('name')} | industries={icp.get('industries')}\n"
        f"Company: {company_name}\n"
        f"Signal type: {signal_label(signal_type)}\n"
        f"Headline: {title}\n"
        f"Summary: {summary or 'n/a'}\n"
        f"Date: {_fmt_date(published_at)}\n"
        f"Facts: {facts or {}}\n"
        "Task: explain why this is a buying signal today, name the likely operational pain, and give one opening line."
    )
    return {"system": system, "user": user}
