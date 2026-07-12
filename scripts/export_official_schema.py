#!/usr/bin/env python3
"""
export_official_schema.py
---------------------------
Transforms the pipeline's internal output (outputs/policy_health_report.json)
into the EXACT schema shown in the problem statement's "Expected Output by
Your System" example:

    {
      "findings": [
        {
          "finding_type": "CONFLICT" | "STALE" | "REDUNDANCY" |
                           "PARTIAL_REDUNDANCY" | "COMPLEMENTARY",
          "severity": "HIGH" | "MEDIUM" | "LOW",
          "policy_a": "Password Policy §3.1",       // conflicts/redundancy
          "policy_b": "Cloud Security Policy §5.2", // conflicts/redundancy
          "policy": "Password Policy v2.1",          // staleness only
          "description": "...",
          "scope_analysis": "...",                   // conflicts only
          "recommendation": "...",
          "compliance_impact": ["ISO 27001 A.5.1", "NIST IA-5"]
        }
      ],
      "policy_health_score": {
        "password_policy": 42,
        "cloud_security_policy": 78,
        "overall": 60
      }
    }

Internal fields map as follows:
    relationship        -> finding_type (with REDUNDANT further split into
                            REDUNDANCY vs PARTIAL_REDUNDANCY based on whether
                            scope matches exactly)
    explanation          -> description (kept) + scope_analysis (extracted)
    controls              -> compliance_impact
    (new)                 -> recommendation (templated per finding type/topic)

Usage:
    python scripts/export_official_schema.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.pipeline import OUTPUTS_DIR  # noqa: E402

POLICY_TITLES = {}  # populated from obligations.json at runtime: policy_id -> title


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")


def _policy_section_label(policy_id: str, section: str) -> str:
    title = POLICY_TITLES.get(policy_id, policy_id)
    return f"{title} §{section}"


def _policy_label(policy_id: str) -> str:
    return POLICY_TITLES.get(policy_id, policy_id)


def _recommendation_for(finding_type: str, d: dict) -> str:
    """Short, actionable recommendation text -- distinct from the longer
    audit-narrative `description`, matching the brief's example style
    ("Harmonize policies: Update Password Policy to exempt cloud systems
    with MFA, or update Cloud Security Policy to allow rotation as
    defense-in-depth.")."""
    topic = d.get("topic", "this obligation").replace("/", " / ")
    if finding_type == "CONFLICT":
        return (
            f"Harmonize the two policies on '{topic}': either scope one policy to "
            f"explicitly exempt the other's context, or escalate to the policy owners "
            f"to agree which control takes precedence."
        )
    if finding_type in ("REDUNDANCY", "PARTIAL_REDUNDANCY"):
        return (
            f"Cross-reference the two policies on '{topic}' (or consolidate ownership) "
            f"so a future update to one doesn't silently diverge from the other."
        )
    if finding_type == "COMPLEMENTARY":
        return (
            f"No action required, but confirm the exception/process governing '{topic}' "
            f"is still actively enforced and periodically re-validated."
        )
    if finding_type == "STALE":
        refs = d.get("deprecated_references") or []
        if refs:
            names = ", ".join(r["reference"] for r in refs)
            return f"Schedule immediate review; references deprecated standard(s): {names}."
        return "Schedule a review to confirm the policy still reflects current practice."
    return "Review finding and determine appropriate action."


def _scope_analysis_for(d: dict) -> str:
    """The schema wants scope reasoning as its own field, separate from the
    full narrative description. Pull out whichever sentence in our
    explanation discusses scope, rather than duplicating the whole
    narrative."""
    sentences = re.split(r"(?<=[.!?])\s+", d["explanation"])
    for s in sentences:
        if re.search(r"\bscope\b", s, re.IGNORECASE):
            return s.strip()
    return f"Topic '{d.get('topic', 'n/a')}' — see description for the full scope reasoning."


def build_findings(report: dict) -> list[dict]:
    findings = []

    for d in report.get("top_conflicts", []):
        findings.append({
            "finding_type": "CONFLICT",
            "severity": d["severity"],
            "policy_a": _policy_section_label(d["policy_a"], d["section_a"]),
            "policy_b": _policy_section_label(d["policy_b"], d["section_b"]),
            "description": d["explanation"],
            "scope_analysis": _scope_analysis_for(d),
            "recommendation": _recommendation_for("CONFLICT", d),
            "compliance_impact": d["controls"],
        })

    for d in report.get("top_redundancies", []):
        # Distinguish full REDUNDANCY (identical scope/strength -- true
        # duplication) from PARTIAL_REDUNDANCY (same governance goal, but
        # different scope or mechanism -- overlapping, not duplicate).
        finding_type = "REDUNDANCY" if d.get("match_reason") == "both" else "PARTIAL_REDUNDANCY"
        findings.append({
            "finding_type": finding_type,
            "severity": d["severity"],
            "policy_a": _policy_section_label(d["policy_a"], d["section_a"]),
            "policy_b": _policy_section_label(d["policy_b"], d["section_b"]),
            "description": d["explanation"],
            "recommendation": _recommendation_for(finding_type, d),
            "compliance_impact": d["controls"],
        })

    for d in report.get("top_complementary", []):
        findings.append({
            "finding_type": "COMPLEMENTARY",
            "severity": "INFO",
            "policy_a": _policy_section_label(d["policy_a"], d["section_a"]),
            "policy_b": _policy_section_label(d["policy_b"], d["section_b"]),
            "description": d["explanation"],
            "recommendation": _recommendation_for("COMPLEMENTARY", d),
            "compliance_impact": d["controls"],
        })

    for f in report.get("stalest_policies", []):
        if f["review_status"] not in ("stale", "critical"):
            continue
        severity = "HIGH" if f["review_status"] == "critical" else "MEDIUM"
        findings.append({
            "finding_type": "STALE",
            "severity": severity,
            "policy": f"{_policy_label(f['policy_id'])} (last reviewed {f['last_reviewed']})",
            "description": f["summary"],
            "recommendation": _recommendation_for("STALE", f),
            "compliance_impact": f["controls"],
        })

    # Sort HIGH -> MEDIUM -> LOW -> INFO, matching the example's ordering
    severity_rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "INFO": 3}
    findings.sort(key=lambda x: severity_rank.get(x["severity"], 9))
    return findings


def build_policy_health_score(report: dict) -> dict:
    scores = {}
    values = []
    for p in report.get("policy_scores", []):
        key = _slug(_policy_label(p["policy_id"]))
        scores[key] = p["health_score"]
        values.append(p["health_score"])
    scores["overall"] = round(sum(values) / len(values)) if values else 0
    return scores


def main():
    report_path = OUTPUTS_DIR / "policy_health_report.json"
    obligations_path = OUTPUTS_DIR / "obligations.json"
    if not report_path.exists():
        print("No report found — run `python scripts/run_pipeline.py` first.")
        sys.exit(1)

    report = json.loads(report_path.read_text())

    global POLICY_TITLES
    if obligations_path.exists():
        obligations = json.loads(obligations_path.read_text())
        POLICY_TITLES = {o["policy_id"]: o["policy_title"] for o in obligations}
    # Fill in any policy IDs missing from obligations (e.g. one with zero
    # extracted obligations) using policy_scores, which covers every policy.
    for p in report.get("policy_scores", []):
        POLICY_TITLES.setdefault(p["policy_id"], p.get("title", p["policy_id"]))

    output = {
        "findings": build_findings(report),
        "policy_health_score": build_policy_health_score(report),
    }

    out_path = OUTPUTS_DIR / "findings_official_schema.json"
    out_path.write_text(json.dumps(output, indent=2))
    print(f"Wrote {out_path}")
    print(f"  {len(output['findings'])} findings, "
          f"{len(output['policy_health_score']) - 1} policies scored")


if __name__ == "__main__":
    main()
