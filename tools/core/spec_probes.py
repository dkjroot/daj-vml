"""Intent review. Every allowed outcome shown here must replay in Core."""

import z3

from spec_logic import (Inconclusive, Option, concrete, count, equal, fields, fixed,
                        fresh, substitute)


def probe(shape, replay):
    spec, result = shape.spec, shape.result
    query, reports = shape.budget.query, shape.row["probes"]

    def example(code, message, condition, *outputs, names=()):
        # Prefer a small, readable example, then search the entire domain.
        numbers = [v for x in (*shape.inputs.values(), result, other)
                   for v in fields(x) if z3.is_int(v)]
        small = z3.And(*(z3.And(-2 <= v, v <= 2) for v in numbers))
        model = query(shape.allowed, condition, small)
        if model is None:
            model = query(shape.allowed, condition)
        if model is None:
            reports.append(dict(code=code, status="absent", parameters=list(names)))
            return
        inputs = shape.data(model)
        values = [concrete(fixed(model, v)) for v in outputs]
        replay(spec, inputs, *values)
        if len(values) == 2 and values[0] == values[1]:
            raise Inconclusive("concrete results are identical")
        if code == "MISSED_MATCH":
            if values != [None] or inputs[names[1]] not in inputs[names[0]]:
                raise Inconclusive("could not reproduce missed match")
        if code == "LOST_DUPLICATE":
            xs = inputs[names[0]]
            if not any(xs.count(x) > 1 and xs.count(x) > values[0].count(x) for x in xs):
                raise Inconclusive("could not reproduce duplicate loss")
        reports.append(dict(code=code, status="example", message=message, parameters=list(names),
                            inputs=inputs, results=values))

    other, valid = fresh(spec.result.type, shape.n)
    also = z3.And(valid, substitute(shape.post, result, other))
    if isinstance(result, Option):
        example("TWO_PAYLOADS", "Two different present answers are permitted. Is either acceptable?",
                z3.And(also, result.present, other.present, result.payload < other.payload),
                result, other)
        example("ABSENCE_OR_VALUE", "Both absence and a present answer are permitted. Should the value be required?",
                z3.And(also, z3.Not(result.present), other.present), result, other)
        if query(shape.allowed, result.present) is None:
            # This is a statement about possible outcomes, not just one example.
            reports.append(dict(code="ONLY_NONE", status="proved",
                                message="Only absence is permitted on admitted inputs."))
        absent = Option(z3.BoolVal(False), z3.IntVal(0))
        if query(shape.admitted, z3.Not(substitute(shape.post, result, absent))) is None:
            inputs = shape.row["admitted_example"]
            replay(spec, inputs, None)
            reports.append(dict(code="ALWAYS_NONE", status="proved", inputs=inputs, results=[None],
                                message="Returning none for every admitted input satisfies the contract."))
        else:
            reports.append(dict(code="ALWAYS_NONE", status="refuted"))
        for p in spec.params:
            array = shape.inputs[p.name]
            if not isinstance(array, tuple):
                continue
            for key in spec.params:
                if key.type != p.type.split("]")[1]:
                    continue
                matches = z3.Or(*(x == shape.inputs[key.name] for x in array))
                example("MISSED_MATCH",
                        f"None is legal even though {p.name} contains {key.name}.",
                        z3.And(matches, z3.Not(result.present)), result, names=(p.name, key.name))
    else:
        example("CHOICE", "Two distinct answers are permitted for one input.",
                z3.And(also, z3.Not(equal(result, other))), result, other)

    if isinstance(result, tuple):
        for p in spec.params:
            if p.type != spec.result.type:
                continue
            array = shape.inputs[p.name]
            loses = z3.Or(*(z3.And(count(array, x) >= 2, count(result, x) < count(array, x))
                            for x in array))
            example("LOST_DUPLICATE",
                    f"A repeated value in {p.name} can occur fewer times in the result. Must counts match?",
                    loses, result, names=(p.name,))

    for term, rejected in zip(spec.post, shape.rejections, strict=True):
        if query(shape.admitted, shape.valid, rejected) is None:
            reports.append(dict(code="IMPLIED", status="proved", line=term.at.line,
                                message=f"Postcondition on line {term.at.line} adds no restriction"
                                        " after the preceding clauses."))
    if query(shape.admitted, shape.valid, z3.Not(shape.post)) is None:
        reports.append(dict(code="UNRESTRICTED", status="proved",
                            message="Every well-typed result is legal on every admitted input."))

    # Try a constant independent of every input. A SAT answer needs a
    # second, quantifier-free check for a counterexample to that constant.
    variables = [v for x in shape.inputs.values() for v in fields(x)]
    if variables:
        condition = z3.ForAll(variables, z3.Implies(shape.admitted, shape.post))
        model = query(shape.valid, condition)
        if model is None:
            reports.append(dict(code="CONSTANT", status="refuted"))
        else:
            proposal = fixed(model, result)
            if query(shape.admitted, z3.Not(substitute(shape.post, result, proposal))) is not None:
                raise Inconclusive("counterexample to a proposed constant")
            answer, inputs = concrete(proposal), shape.row["admitted_example"]
            replay(spec, inputs, answer)
            reports.append(dict(code="CONSTANT", status="proved", inputs=inputs, results=[answer],
                                message="One fixed result works for every admitted input."))

    for p in spec.params:
        x = shape.inputs[p.name]
        changed, valid = fresh(p.type, shape.n)
        pair = z3.And(shape.admitted, valid, substitute(shape.pre, x, changed),
                      z3.Not(equal(x, changed)))
        varied = query(pair)
        code = "INDEPENDENT"
        if varied is None:
            reports.append(dict(code=code, parameter=p.name, status="no_variation"))
        elif query(pair, shape.valid, shape.post, z3.Not(substitute(shape.post, x, changed))) is None:
            # Swapping the two admitted inputs establishes the converse.
            inputs = shape.data(varied)
            alternative = shape.data(varied, {p.name: changed})
            replay(spec, inputs)
            replay(spec, alternative)
            reports.append(dict(code=code, parameter=p.name, status="proved",
                                inputs=inputs, alternative=alternative,
                                message=f"Varying {p.name} alone never changes the allowed answers."))
        else:
            reports.append(dict(code=code, parameter=p.name, status="refuted"))
