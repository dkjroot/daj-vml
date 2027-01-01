#pragma once
#include "compiler.hpp"
#include <map>

namespace daj {
// Independent map lanes only. Indexing is structural: an input can only
// be read at this lane's index and the output is assigned exactly once.
// Generate identifiers rather than interpolating user text into WGSL.
struct MapKernel {
    string scalar, shader, widths;
    std::map<string,string> inputs, locals;
    string output, lane, size;
    Tokens tokens;
    string t;

    void next() { t = tokens.next(); }
    bool take(const string& expected) {
        if (t != expected) return false;
        next();
        return true;
    }
    void need(const string& expected) {
        if (!take(expected)) throw runtime_error("kernel expected '" + expected + "', found '" + t + "'");
    }
    string identifier() {
        if (t.empty() || t[0] < 'a' || t[0] > 'z') throw runtime_error("expected kernel identifier");
        auto name = t;
        next();
        if (name == size || name == output || inputs.count(name) || locals.count(name) || name == lane)
            throw runtime_error("duplicate kernel identifier: " + name);
        return name;
    }
    string array() {
        need("["); need(size); need("]");
        auto ty = t;
        if (!take("u32") && !take("u8")) throw runtime_error("kernel needs u8 or u32 arrays");
        return ty;
    }

    // DAJ checks the lane's types, arithmetic and quantified contract
    // instantiated at an arbitrary index. Expressions remain in source order.
    string expression(const string& index, bool contract) {
        string result;
        while (!t.empty() && t != ";" && t != "post" && !(contract && t == "{")) {
            auto word = t;
            next();
            if (inputs.count(word) || word == output) {
                need("["); need(index); need("]");
                if (word == output && !contract) throw runtime_error("output read in map lane");
                word = word == output ? "answer" : inputs.at(word);
            } else if (!contract && locals.count(word)) {
                word = locals.at(word);
            } else if (word == "u32" || word == "if" || word == "else" || word == "{" || word == "}" ||
                       word == "(" || word == ")" || word == "+" || word == "-" || word == "*" ||
                       word == "/" || word == "%" || word == "<" || word == ">" || word == "==" ||
                       word == "!=" || word == ">=" || word == "<=" || (contract && word == "=>")) {
                // Common DAJ/WGSL operators. The parser rejects an invalid combination.
            } else if (word.find_first_not_of("0123456789") != string::npos) {
                throw runtime_error("unsupported kernel expression near " + word);
            }
            result += word + " ";
        }
        return result;
    }

    explicit MapKernel(const string& source): tokens(source) {
        next();
        need("kernel"); identifier(); need("["); size = identifier(); need("]"); need("(");
        scalar = "@device\nfn daj_lane(";
        string loads;
        do {
            auto key = identifier();
            need(":");
            auto type = array();
            auto slot = std::to_string(inputs.size());
            auto name = "arg" + slot;
            if (!inputs.empty()) scalar += ", ";
            scalar += name + ": " + type;
            inputs[key] = name;
            widths += type == "u8" ? char(1) : char(2);
            shader += "@group(0) @binding(" + slot + ") var<storage, read> src" + slot + ": array<u32>;\n";
            loads += "  let " + name + " = src" + slot + "[id.x];\n";
        } while (take(","));
        need(")"); need("->"); output = identifier(); need(":");
        auto type = array();
        scalar += ") -> answer: " + type + "\n";
        shader += "@group(0) @binding(" + std::to_string(inputs.size()) + ") var<storage, read_write> dst: array<u32>;\n"
                  "@compute @workgroup_size(64)\nfn main(@builtin(global_invocation_id) id: vec3<u32>) {\n"
                  "  if (id.x >= arrayLength(&dst)) { return; }\n" + loads;
        need("each"); lane = identifier(); need("in"); need("0"); need(".."); need(size);
        while (take("post")) {
            need("all");
            string index;
            if (t == lane) { index = lane; next(); }
            else index = identifier();
            need("<"); need(size); need(":");
            scalar += "  post " + expression(index, true) + "\n";
        }
        need("{");
        scalar += "{\n";
        while (take("let")) {
            auto name = identifier();
            need("=");
            auto value = expression(lane, false);
            need(";");
            auto local = "tmp" + std::to_string(locals.size());
            locals[name] = local;
            string binding = "  let " + local + ": u32 = " + value + ";\n";
            shader += binding;
            scalar += binding;
        }
        need(output); need("["); need(lane); need("]"); need("=");
        auto result = expression(lane, false);
        need(";"); need("}");
        if (!t.empty()) throw runtime_error("expected one kernel per source file");
        scalar += "  " + result + "\n}\n";
        if (result.rfind("if ", 0) == 0) {
            auto left = result.find("{ "), mid = result.find("} else { "), end = result.rfind("} ");
            if (left == string::npos || mid == string::npos || end == string::npos ||
                left >= mid || mid+9 >= end || end+2 != result.size())
                throw runtime_error("unsupported kernel branch");
            shader += "  " + result.substr(0, left) + "{ dst[id.x] = " + result.substr(left+2, mid-left-2) +
                      "; } else { dst[id.x] = " + result.substr(mid+9, end-mid-9) + "; }\n";
        } else shader += "  dst[id.x] = " + result + ";\n";
        shader += "}\n";
    }
};
} // namespace daj
