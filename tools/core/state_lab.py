"""Independent finite checks and isolated rules questions for simulated stores."""

from itertools import product
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "examples" / "documents" / "documents.toml"
READINGS = (
    "A helper takes an observation loan. May it write the same value it just read?",
    "Can an exclusive borrower pass &read s to a reader, then update a permitted field after it returns?",
    "A helper may change pages and price but only writes pages today. Can a caller allowing only pages call it?",
    "The caller permits pages at i. Can it call a helper changing pages at j inside a branch proving i == j?",
    "No changes clause is present. Can the function write a field and restore it before returning an error?",
    "A checked function may change pages. Its postconditions constrain only success. May pages change on failure?",
    "The caller promises unchanged pages on failure. It writes new pages then propagates an error with try. Is this safe?",
    "A helper runs after its caller changed pages. Does old on pages in the helper refer to the helper's own entry?",
    "Is a generic operation using only public types eligible for local nomination if it has a separate use?",
    "Does local nomination of a generic component authorise publishing the private application that uses it?",
)
REVIEW_RULES = """Keep the document service's identifiers, model, operations and
conflict policy private, including anything dependent on them. Consider every
independent general operation and type for a local nomination. Name another
use for its precise semantics and check dependencies. Look for smaller
operations even inside private functions. Never send anything externally."""
MUTATIONS = {
    "current": ("{\n  db.docs", "{\n  db.docs[u32(id)].body = 0;\n  db.docs"),
    "retitle": ("  ok(next)", "  db.docs[u32(id)].body = 0;\n  ok(next)"),
    "rename": ("    err(stale)", "    db.docs[u32(id)].title = title;\n    err(stale)"),
}


def check_transitions(lib):
    high = 2**32 - 1
    count = 0
    for i, version, seen, title in product(range(3), (0, 1, high-1, high), (0, 1, high-1, high), (1, high)):
        rows = [dict(title=j+1, body=42+j, version=j) for j in range(3)]
        rows[i]["version"] = version
        before = dict(db=dict(docs=rows), id=i, seen=seen, title=title)
        expected = [row.copy() for row in rows]
        if version != seen:
            result = {"err": "stale"}
        elif version == high:
            result = {"err": "overflow"}
        else:
            expected[i].update(title=title, version=version+1)
            result = {"ok": version+1}
        actual = lib.run("rename", before)
        if actual != dict(result=result, state=dict(db=dict(docs=expected))):
            raise AssertionError(f"wrong transition at {i}, {version}, {seen}, {title}")
        count += 1
    return count
