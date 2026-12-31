#pragma once
#include "wasm.hpp"
#include <charconv>
#include <iostream>

namespace daj {
inline Word scalar_argument(char type, const string& text) {
    if (type == 5) {
        if (text == "true") return 1;
        if (text == "false") return 0;
        throw runtime_error("expected true or false");
    }
    auto end = text.data() + text.size();
    if (type == 3) {
        int32_t value;
        auto r = std::from_chars(text.data(), end, value);
        if (r.ec == std::errc{} && r.ptr == end) return static_cast<Word>(value);
    } else {
        Word value;
        auto r = std::from_chars(text.data(), end, value);
        if (r.ec == std::errc{} && r.ptr == end &&
            ((type == 1 && value <= UINT8_MAX) || (type == 2 && value <= UINT32_MAX) || type == 4))
            return value;
    }
    throw runtime_error("invalid or out-of-range integer: " + text);
}

// Both the standalone launcher and the driver's run command take this path.
inline void run_scalar(const Wasm& app, string abi, const std::vector<string>& inputs) {
    auto split = abi.find('\0');
    string guard;
    if (split != string::npos) {
        guard = abi.substr(split + 1);
        if (guard.empty()) throw runtime_error("missing entry predicate");
        abi.resize(split);
    }
    if (abi.empty()) throw runtime_error("missing scalar signature");
    if (inputs.size() != abi.size() - 1)
        throw runtime_error("expected " + std::to_string(abi.size()-1) + " arguments");
    std::vector<Word> args;
    for (size_t i = 0; i < inputs.size(); ++i) args.push_back(scalar_argument(abi[i+1], inputs[i]));
    if (!guard.empty() && Wasm(guard).call("run", args) != 1)
        throw runtime_error("entry precondition failed");
    auto result = app.call("run", args);
    if (abi[0] == 5 && result <= 1) std::cout << (result ? "true" : "false");
    else if (abi[0] == 3) std::cout << static_cast<int32_t>(result);
    else if (abi[0] == 4 || (abi[0] == 2 && result <= UINT32_MAX) ||
             (abi[0] == 1 && result <= UINT8_MAX)) std::cout << result;
    else throw runtime_error("invalid scalar result");
    std::cout << '\n';
}
} // namespace daj
