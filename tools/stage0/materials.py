"""Freeze the Stage 0 inputs and render only the snippets we supply."""
import hashlib
import json
import re
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
EDITION = "stage0-2"
STYLES = ("rust", "original")
FILES = ("card.md", "rust.md", "original.md", "tasks.toml", "keys.toml",
         "rubric.md", "calibration.toml", "materials.py", "review.py", "examiner.py")
INSTRUCTIONS = {
    "write": "Return the complete DAJ function. Copy the signature and all clauses unchanged, add the body and omit supplied type declarations.",
    "repair": "Return just the corrected braced body. The signature and contract are fixed.",
    "proof": "Return only inv and measure clauses for <gap>. The body and contract are fixed.",
    "spec": "Return only post clauses. The signature and any preconditions are fixed.",
    "audit": "Answer in English. Justify the conclusion using the supplied text.",
    "explain": "Answer in English. Explain the reasoning, including all requested cases.",
    "reuse": "Return just the braced body of the last function. Earlier functions are supplied by the catalogue. The contract is fixed.",
    "parallel": "Return just the braced body. The signature and contract are fixed.",
}


def read(name):
    return (HERE / name).read_text(encoding="utf-8").strip()


def digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def axes(task):
    kind = task["kind"]
    if kind in ("explain", "audit"):
        return ["contract"]
    fields = ["syntax", "discipline", "types"]
    if kind in ("write", "spec"):
        fields.append("contract")
    if kind not in ("proof", "spec"):
        fields.append("behaviour")
    if "R7" in task["rules"].split():
        fields.append("proof")
    if kind == "reuse":
        fields.append("reuse")
    return fields


def evidence(task):
    """Force explicit checks where a verdict alone is particularly easy to guess."""
    fields = ["probe", "independent"]
    if "proof" in axes(task):
        fields.extend(["entry", "preservation", "exit", "descent"])
    if task["kind"] == "reuse":
        fields.append("catalogue")
    if task["kind"] == "parallel":
        fields.append("independence")
    return fields


def render(source, style):
    """One-way rendering of curated code only. Never rewrite a submission."""
    if style == "rust":
        return source
    if style != "original":
        raise ValueError("unknown style")
    lines = []
    for line in source.splitlines():
        line = re.sub(r"^fn ", "", line)
        line = re.sub(r"\blet (mut )?(\w+(?:: \w+)?) = ",
                      lambda m: ("var " if m[1] else "") + m[2] + " := ", line)
        line = re.sub(r"\breturn ", "ret ", line).replace(";", "")
        line = re.sub(r"\bmatch ", "case ", line)
        line = re.sub(r"^(\s*(?:none|\w+\(\w+\))) => (.*),$", r"\1: \2", line)
        lines.append(line)
    return "\n".join(lines)


class Kit:
    def __init__(self):
        self.identity = digest({f: read(f) for f in FILES})
        if read("edition.txt") != f"{EDITION} {self.identity}":
            raise ValueError("edition mismatch: frozen materials changed")
        self.tasks = tomllib.loads(read("tasks.toml"))
        self.keys = tomllib.loads(read("keys.toml"))
        cal = tomllib.loads(read("calibration.toml"))
        self.cases = cal["cases"]
        self.practice = cal["tasks"]
        self.practice_keys = cal["keys"]
        self.cards = {style: read("card.md").replace("{STYLE}", read(style + ".md"))
                      for style in STYLES}
        self.rubric = read("rubric.md")
        self.validate()

    def validate(self):
        if (len(self.tasks) != 40 or set(self.tasks) != set(self.keys)
                or set(self.practice) != set(self.practice_keys)
                or set(self.practice) & set(self.tasks)
                or {t["kind"] for t in self.tasks.values()} != set(INSTRUCTIONS)):
            raise ValueError("incomplete task bank or key mismatch")
        for name in [*self.tasks, *self.practice]:
            task, key = self.lookup(name)
            if (not re.fullmatch("[a-z]+", name)
                    or set(task) != {"kind", "level", "rules", "ask", "source"}
                    or set(key) != {"answer", "probe", "why"}
                    or task["level"] not in ("easy", "medium", "hard")
                    or not re.fullmatch(r"R[1-9]( R[1-9])*", task["rules"])
                    or not all(v.strip() for v in [*task.values(), *key.values()])):
                raise ValueError(f"bad task or key: {name}")
        for case in self.cases:
            if case["fail"] and case["fail"] not in axes(self.practice[case["task"]]):
                raise ValueError("invalid calibration axis")

    def lookup(self, name):
        if name in self.tasks:
            return self.tasks[name], self.keys[name]
        return self.practice[name], self.practice_keys[name]

    def messages(self, name, style):
        task, _ = self.lookup(name)
        user = "\n\n".join((INSTRUCTIONS[task["kind"]], task["ask"],
                            render(task["source"], style)))
        return [{"role": "system", "content": self.cards[style]},
                {"role": "user", "content": user}]

    def reference(self, name, style):
        task, key = self.lookup(name)
        answer = key["answer"]
        if task["kind"] in ("audit", "explain"):
            return answer
        if task["kind"] == "write":
            signature = task["source"][task["source"].index("fn "):]
            answer = signature + "\n" + answer
        return render(answer, style)
