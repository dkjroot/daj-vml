"""Human-facing view of the declaration review. JSON retains every query status."""

import json


def display(value):
    if value is None:
        return "none"
    if isinstance(value, dict):
        if list(value) == ["some"]:
            return f"some({display(value['some'])})"
        if list(value) == ["ok"]:
            return f"ok({display(value['ok'])})"
        if list(value) == ["err"]:
            return f"err({value['err']})"
    return json.dumps(value)


def case(row):
    parts = [f"{name}={display(value)}" for name, value in row["inputs"].items()]
    given = ", ".join(parts) or "no parameters"
    if row.get("results"):
        return given + " -> " + " or ".join(map(display, row["results"]))
    return given


def render(report):
    scope = report["scope"]
    if report["lengths"] is not None:
        scope += " " + str(report["lengths"]) + ". Other lengths remain open."
    lines = [f"{report['name']}  {report['status'].upper()}  ({scope})",
             "Declaration only. No implementation or designer intent checked."]
    examples, conclusions = {}, {}
    for row in report["shapes"]:
        n = row["length"]
        label = "scalar" if n is None else f"n={n}"
        if row["status"] == "consistent":
            lines.append(f"  {label}  Defined clauses, admitted inputs, a result for each.")
        elif "issue" in row:
            issue = row["issue"]
            at = f" at {issue['line']}:{issue['column']}" if "line" in issue else ""
            lines.append(f"  {label}  {issue['code']}{at}  {issue['message']}")
            if "inputs" in row:
                lines.append("    " + case(row))
        else:
            pending = ", ".join(k for k, v in row["checks"].items() if v == "pending")
            lines.append(f"  {label}  OPEN  {pending}  ({row['reason']})")
        if "review_open" in row:
            lines.append(f"  {label}  Intent probes incomplete ({row['review_open']})")
        for p in row["probes"]:
            if p["status"] == "example":
                examples.setdefault((p["code"], p["message"]), (label, p))
            elif p["status"] == "proved":
                # Don't repeat an always-none answer as a constant.
                if p["code"] == "CONSTANT" and p["results"] == [None]:
                    continue
                text = p["message"]
                if p["code"] == "CONSTANT":
                    text += " Try " + display(p["results"][0]) + "."
                conclusions.setdefault(text, []).append(label)

    if examples:
        lines.append("Permitted behaviour to review (one replayed example per finding)")
        for label, p in examples.values():
            lines.extend([f"  {p['message']}", f"    {label}  {case(p)}"])
    if conclusions:
        lines.append("Properties of the contract within the listed scopes")
        for message, labels in conclusions.items():
            lines.append(f"  {', '.join(labels)}  {message}")
    lines.append("A choice may be intentional. Use --json for individual checks and probes.")
    return "\n".join(lines)
