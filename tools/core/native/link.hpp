#pragma once
#include "compiler.hpp"

namespace daj {
// Stage 2 computes the call graph, ordinals, signatures and Wasm prelude,
// checks all functions and emits each requested length-prefixed object.
// The host can stream the objects into a section larger than a DAJ buffer.
inline string link_objects(Compiler& compiler, const string& source, const string& entry) {
    auto plan = compiler.run(source, 8, entry);
    auto field = [&](size_t at) -> uint32_t {
        if (at > plan.size() || plan.size() - at < 4) throw runtime_error("truncated link plan");
        uint32_t n;
        std::memcpy(&n, plan.data() + at, 4);
        return n;
    };
    const size_t count = field(plan.size() - 4);
    const size_t prefix = field(plan.size() - 8);
    if (count > (plan.size() - 8) / 16) throw runtime_error("invalid declaration count");
    const size_t records = plan.size() - 8 - 16 * count;
    if (prefix < 8 || prefix >= records) throw runtime_error("invalid Wasm prefix");

    struct Unit { Word name; size_t begin, end; };
    std::vector<Unit> units;
    std::vector<Word> slots;
    std::vector<size_t> order(count, count);
    size_t linked = 0, previous = 0;
    for (size_t i = 0; i < count; ++i) {
        auto at = records + 16*i;
        auto slot = field(at+4);
        Unit u{field(at), field(at+8), field(at+12)};
        if (u.begin || u.end) {
            if (u.begin < previous || u.begin >= u.end || u.end >= source.size() ||
                source[u.begin] != '{' || source[u.end] != '}') throw runtime_error("invalid function span");
            previous = u.end + 1;
        }
        units.push_back(u);
        slots.push_back(slot);
        if (slot) {
            if (slot < 17 || slot-17 >= count || order[slot-17] != count)
                throw runtime_error("invalid function ordinal");
            order[slot-17] = i;
            ++linked;
        }
    }
    if (!linked) throw runtime_error("no linked functions");
    auto payload = plan.substr(prefix, records-prefix);
    for (size_t i = 0; i < linked; ++i) {
        auto target = order[i];
        if (target == count) throw runtime_error("missing linked function");
        string text;
        size_t from = 0;
        for (size_t j = 0; j < count; ++j) {
            if (j == target || !units[j].end) continue;
            text.append(source, from, units[j].begin + 1 - from);
            from = units[j].end;
        }
        text.append(source, from);
        payload += compiler.run(text, 4, "", units[target].name, slots);
        if (payload.size() > UINT32_MAX) throw runtime_error("Wasm code section exceeds u32 byte length");
    }
    string binary = plan.substr(0, prefix);
    binary += char(10);
    for (size_t n = payload.size(); n; n >>= 7)
        binary += char((n & 127) | (n > 127 ? 128 : 0));
    std::cerr << linked << " DAJ objects linked\n";
    return binary + payload;
}
} // namespace daj
