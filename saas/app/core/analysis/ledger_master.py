"""Master report from the AWB case ledger: numbers in Python, one AI call for the narrative.

Every count, ranking and table here is computed in code from ledger rows. The AI only receives a
compact summary (totals, ranked groups, categories, the worst open cases) and writes prose; it is
never asked to count. Case status is taken "as of the window end", so a past window shows what was
true then, not today.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime

from app.core.analysis.metrics import FLOAT_KEYS, METRIC_KEYS
from app.shared.ist import IST
from app.shared.logistics.tat import format_duration

DAY = 86400


def tag(group_id: str, name: str) -> str:
    clean = str(name or group_id).replace("|", "/").replace("}", ")").replace("{", "(")
    return "{{G:" + group_id + "|" + clean + "}}"


def cell(value) -> str:
    return str(value if value not in (None, "") else "-").replace("|", "/").replace("\n", " ").replace("\r", " ")


def role_basis(case: dict) -> str:
    """How the raising sender's role is known: verified (name pattern / directory), likely (behaviour), unknown."""
    if case["identity_status"] in ("seller", "employee"):
        return "verified"
    return "likely" if "(likely" in (case.get("seller_label") or "") else "unknown"


def status_at(case: dict, end: int) -> str:
    if case.get("resolution_at") and case["resolution_at"] <= end:
        return "resolved"
    if case.get("response_at") and case["response_at"] <= end:
        return "responded"
    return "open"


def hours(seconds) -> float | None:
    return round(seconds / 3600, 1) if seconds is not None else None


def compute(cases: list[dict], events: list[dict], groups: dict[str, dict], window: dict) -> dict:
    """All report numbers. `groups` maps group_id -> {group_id, group_name} for the selected groups."""
    start, end = window["from"], window["to"]
    in_window = defaultdict(Counter)  # case_id -> {kind: count inside the window}
    for event in events:
        in_window[event["case_id"]][event["kind"]] += 1
    per_group = {gid: dict(group_id=gid, group_name=g["group_name"], touched=0, new=0, follow_ups=0, open=0,
                           responded=0, resolved=0, unanswered_24h=0, tat=[]) for gid, g in groups.items()}
    categories, miles, identities = Counter(), Counter(), Counter()
    open_cases, tats = [], []
    totals = Counter()
    for case in cases:
        group = per_group.get(case["group_id"])
        if group is None:
            continue
        status = status_at(case, end)
        new = start <= case["raised_at"] <= end
        raises = in_window[case["id"]]["raise"]
        follow_ups = max(0, raises - (1 if new else 0))
        group["touched"] += 1
        group["new"] += new
        group["follow_ups"] += follow_ups
        group[status] += 1
        totals["touched"] += 1
        totals["new"] += new
        totals["carried_over"] += not new
        totals["follow_ups"] += follow_ups
        totals[status] += 1
        totals["responses_in_window"] += in_window[case["id"]]["response"]
        totals["resolutions_in_window"] += in_window[case["id"]]["resolution"]
        categories[case.get("category") or "Uncategorized"] += 1
        miles[case.get("mile") or "Unknown"] += 1
        identities[role_basis(case)] += 1
        if new and case.get("response_at") and case["response_at"] <= end:
            tat = case["response_at"] - case["raised_at"]
            tats.append(tat)
            group["tat"].append(tat)
        if status == "open":
            waiting = end - case["last_raised_at"]
            if waiting > DAY:
                group["unanswered_24h"] += 1
                totals["unanswered_24h"] += 1
            open_cases.append(dict(group_id=case["group_id"], group_name=group["group_name"], awb=case["awb"],
                                   seller=case.get("seller_label"), category=case.get("category"), mile=case.get("mile"),
                                   raised_at=case["raised_at"], age_hours=hours(end - case["raised_at"]),
                                   waiting_hours=hours(waiting), follow_ups=case["raise_count"] - 1,
                                   identity=case["identity_status"]))
    ranked = []
    for group in per_group.values():
        if not group["touched"]:
            continue
        tat = group.pop("tat")
        group["median_response_hours"] = hours(statistics.median(tat)) if tat else None
        # Higher = needs attention first: open load, neglect beyond a day, then repeated chasing.
        group["attention_score"] = group["open"] * 3 + group["unanswered_24h"] * 2 + group["follow_ups"]
        ranked.append(group)
    for group in per_group.values():
        group.pop("tat", None)
    ranked.sort(key=lambda g: (-g["attention_score"], -g["touched"], g["group_name"]))
    open_cases.sort(key=lambda c: (-(c["waiting_hours"] or 0), -c["follow_ups"]))
    known = identities["verified"] + identities["likely"]
    return dict(
        window=dict(label=window.get("label"), start=start, end=end),
        totals=dict(totals, groups_selected=len(groups), groups_with_cases=len(ranked)),
        response_hours=dict(median=hours(statistics.median(tats)) if tats else None,
                            p90=hours(sorted(tats)[int(len(tats) * 0.9) - 1]) if len(tats) >= 10 else None,
                            measured_cases=len(tats)),
        groups=ranked,
        categories=categories.most_common(),
        miles=dict(miles),
        identities=dict(identities),
        identity_coverage=round(known / totals["touched"], 3) if totals["touched"] else None,
        open_cases=open_cases,
    )


def metrics(facts: dict) -> dict:
    """The legacy master totals shape, so saved-report screens keep working."""
    t = facts["totals"]
    out = {key: None if key in FLOAT_KEYS else 0 for key in METRIC_KEYS}
    out.update(raised=t.get("new", 0), closed=t.get("resolved", 0), verified_closed=t.get("resolved", 0),
               pending=t.get("open", 0) + t.get("responded", 0), responded_meaningful=t.get("responded", 0),
               missed=t.get("unanswered_24h", 0), follow_ups_seller=t.get("follow_ups", 0),
               staff_responses_to_followups=t.get("responses_in_window", 0),
               first_mile=sum(n for m, n in facts["miles"].items() if m.lower().startswith("first")),
               last_mile=sum(n for m, n in facts["miles"].items() if m.lower().startswith("last")))
    return out


def ai_input(facts: dict, case_limit: int) -> str:
    """Compact JSON for the single narrative call; group names carry the exact tag to cite."""
    def group(g):
        return {**{k: g[k] for k in ("touched", "new", "open", "responded", "resolved", "unanswered_24h",
                                      "follow_ups", "median_response_hours")}, "tag": tag(g["group_id"], g["group_name"])}
    return json.dumps(dict(
        window=facts["window"]["label"],
        totals=facts["totals"],
        response_hours=facts["response_hours"],
        identity_coverage=facts["identity_coverage"],
        identities=facts["identities"],
        groups_ranked=[group(g) for g in facts["groups"][:40]],
        categories=facts["categories"][:15],
        miles=facts["miles"],
        worst_open_cases=[{**{k: c[k] for k in ("awb", "seller", "category", "mile", "age_hours", "waiting_hours",
                                                 "follow_ups")}, "tag": tag(c["group_id"], c["group_name"])}
                          for c in facts["open_cases"][:case_limit]],
    ), ensure_ascii=False, default=str)


def when(ts) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M") if ts else "-"


def render(facts: dict, case_limit: int) -> str:
    t, r = facts["totals"], facts["response_hours"]
    lines = ["## Key numbers (computed in code)", "", "| Measure | Value |", "| --- | --- |"]
    for label, value in [
        ("Groups selected / with AWB cases", f"{t['groups_selected']} / {t['groups_with_cases']}"),
        ("AWB cases active in window", t.get("touched", 0)),
        ("New in window / carried over", f"{t.get('new', 0)} / {t.get('carried_over', 0)}"),
        ("Open at window end", t.get("open", 0)),
        ("Open and waiting > 24 h", t.get("unanswered_24h", 0)),
        ("Staff responded (not yet resolved)", t.get("responded", 0)),
        ("Resolved", t.get("resolved", 0)),
        ("Seller follow-ups in window", t.get("follow_ups", 0)),
        ("Median first response", format_duration(r["median"] * 3600) if r["median"] is not None else "Not available"),
        ("90th percentile first response", format_duration(r["p90"] * 3600) if r["p90"] is not None else "Not available"),
    ]:
        lines.append(f"| {label} | {cell(value)} |")
    lines += ["", "## Groups needing attention", "",
              "| Group | Cases | New | Open | Waiting > 24 h | Follow-ups | Responded | Resolved | Median response |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for g in facts["groups"][:30]:
        median = format_duration(g["median_response_hours"] * 3600) if g["median_response_hours"] is not None else "-"
        lines.append(f"| {tag(g['group_id'], g['group_name'])} | {g['touched']} | {g['new']} | {g['open']} | "
                     f"{g['unanswered_24h']} | {g['follow_ups']} | {g['responded']} | {g['resolved']} | {median} |")
    if len(facts["groups"]) > 30:
        lines.append(f"\n{len(facts['groups']) - 30} more groups have cases; see the AWB table for every row.")
    lines += ["", "## Categories", "", "| Category | Cases |", "| --- | --- |"]
    lines += [f"| {cell(name)} | {count} |" for name, count in facts["categories"][:15]]
    lines += ["", "## First vs last mile", "", "| Mile | Cases |", "| --- | --- |"]
    lines += [f"| {cell(name)} | {count} |" for name, count in sorted(facts["miles"].items(), key=lambda x: -x[1])]
    shown = facts["open_cases"][:min(50, case_limit)]
    lines += ["", f"## Longest-waiting open AWBs (top {len(shown)} of {len(facts['open_cases'])})", "",
              "| Group | AWB | Seller | Category | Raised | Waiting | Follow-ups |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for c in shown:
        lines.append(f"| {tag(c['group_id'], c['group_name'])} | {cell(c['awb'])} | {cell(c['seller'])} | "
                     f"{cell(c['category'])} | {when(c['raised_at'])} | {format_duration((c['waiting_hours'] or 0) * 3600)} | "
                     f"{c['follow_ups']} |")
    lines += ["", "## Data quality", ""]
    coverage = facts["identity_coverage"]
    if coverage is not None and coverage < 0.8:
        lines.append(f"- Only {round(coverage * 100)}% of cases have a sender with a known role. Staff replies from "
                     "senders of unknown role cannot be linked, so open counts may be overstated.")
    ids = facts["identities"]
    lines.append(f"- Sender roles: {ids.get('verified', 0)} cases verified by the Name-ID-Role pattern, "
                 f"{ids.get('likely', 0)} likely (from behaviour), {ids.get('unknown', 0)} unknown.")
    lines.append("- Built from the AWB ledger (code rules over saved messages); the AI wrote only the narrative above.")
    return "\n".join(lines)


def rows(cases: list[dict], names: dict[str, str], end: int) -> list[dict]:
    """The master AWB table (master_rows.HEADERS) straight from ledger cases."""
    from app.core.analysis.master_rows import report_time, stamp

    output = []
    for c in cases:
        response = c["response_at"] if c.get("response_at") and c["response_at"] <= end else None
        resolution = c["resolution_at"] if c.get("resolution_at") and c["resolution_at"] <= end else None
        values = [names.get(c["group_id"], c["group_id"]), stamp(c["raised_at"]),
                  c.get("seller_label") or "❓ Unknown",  # Already carries its sign: 🛒 👤 ⚠️ ❓
                  c["raise_count"], c["awb"], c.get("mile") or "-",
                  c.get("category") or "-", c.get("order_status") or "Unknown", c.get("priority") or "normal",
                  (c.get("staff_response") or "none") if response else "none", report_time(c["raised_at"], "%I:%M %p").lower(),
                  format_duration(response - c["raised_at"]) if response else "-",
                  datetime.fromtimestamp(response, IST).strftime("%d-%b-%Y") if response else "-",
                  datetime.fromtimestamp(resolution, IST).strftime("%d-%b-%Y") if resolution else "-"]
        output.append(dict(values=values, groupId=c["group_id"], awb=c["awb"], raisedAt=c["raised_at"],
                           responseAt=response, resolutionAt=resolution,
                           orderStatusSource=c.get("order_status_source") or "Unknown", identityStatus=c["identity_status"],
                           sourceMessageIds=list(c["source_message_ids"]),
                           responseMessageId=c["response_message_id"] if response else None,
                           resolutionMessageId=c["resolution_message_id"] if resolution else None))
    return output


def is_ledger_report(report: dict) -> bool:
    return str(report.get("prompt_version") or "").startswith("ledger:")


def report_rows(runtime, report: dict) -> list[dict]:
    groups = json.loads(report.get("scope_group_ids") or "[]")
    window = {"from": report["period_start"], "to": report["period_end"]}
    names = {g["group_id"]: g["group_name"] for g in runtime.groups.list()}
    return rows(runtime.ledger.cases(window, groups), names, window["to"])
