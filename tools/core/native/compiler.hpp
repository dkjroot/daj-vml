#pragma once
#include "files.hpp"
#include <algorithm>
#include <set>
#include <sstream>
#include "compiler_abi.hpp" // generated from the verified compiler's ADT and storage sites

namespace daj {
inline string source_file(const fs::path& path) {
    auto text = read_file(path);
    if (text.compare(0, 3, "\xef\xbb\xbf") == 0) text.erase(0, 3);
    return text;
}

// Discover files only. Stage 2 still sees and checks the use declarations.
class Tokens {
    const string& s;
    size_t i = 0;
public:
    explicit Tokens(const string& source): s(source) {}
    string next() {
        while (i < s.size()) {
            char c = s[i++];
            if (c == ' ' || c == '\n' || c == '\t' || c == '\r') continue;
            if (c == '#') {
                while (i < s.size() && s[i] != '\n') ++i;
                continue;
            }
            if (c == '"') {
                auto start_quote = i-1;
                while (i < s.size() && s[i] != '"' && s[i] != '\n') ++i;
                if (i < s.size()) ++i;
                return s.substr(start_quote, i-start_quote);
            }
            if (c == ':' && i < s.size() && s[i] == ':') { ++i; return "::"; }
            if (i < s.size() && ((s[i] == '=' && (c == '!' || c == '=' || c == '<' || c == '>')) ||
                (s[i] == '>' && (c == '-' || c == '=')) || (s[i] == '.' && c == '.'))) {
                ++i;
                return s.substr(i-2, 2);
            }
            if (!identifier(c)) return string(1, c);
            size_t start = i - 1;
            while (i < s.size() && identifier(s[i])) ++i;
            return s.substr(start, i - start);
        }
        return {};
    }
    static bool identifier(char c) {
        return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
               (c >= '0' && c <= '9') || c == '_';
    }
};

struct SourceLines {
    std::vector<std::pair<size_t, fs::path>> modules;
    size_t next = 1;
    void add(const fs::path& path, const string& source) {
        modules.emplace_back(next, path);
        next += 1 + std::count(source.begin(), source.end(), '\n');
    }
    string location(size_t line) const {
        for (auto it = modules.rbegin(); it != modules.rend(); ++it)
            if (it->first <= line)
                return it->second.u8string() + ":" + std::to_string(1 + line - it->first);
        return "generated entry predicate:" + std::to_string(line);
    }
};

inline string project(const fs::path& entry, SourceLines& lines) {
    auto root = fs::canonical(entry).parent_path();
    struct Frame { fs::path path; string text; bool leaving; };
    std::vector<Frame> stack{{fs::canonical(entry), {}, false}};
    std::set<fs::path> active, done;
    string result;
    while (!stack.empty()) {
        Frame frame = std::move(stack.back());
        stack.pop_back();
        const auto& path = frame.path;
        if (frame.leaving) {
            active.erase(path);
            done.insert(path);
            if (!result.empty()) result += '\n';
            if (!frame.text.empty() || !result.empty()) lines.add(path, frame.text);
            result += frame.text;
            continue;
        }
        if (done.count(path)) continue;
        if (!active.insert(path).second) throw runtime_error("cyclic import " + path.u8string());
        frame.text = source_file(path);
        Tokens tokens(frame.text);
        std::vector<fs::path> imports;
        for (auto t = tokens.next(); !t.empty(); t = tokens.next()) {
            if (t != "use") continue;
            fs::path module;
            do {
                auto part = tokens.next();
                if (part.empty() || part[0] < 'a' || part[0] > 'z')
                    throw runtime_error("invalid use in " + path.u8string());
                module /= part;
                t = tokens.next();
            } while (t == "::");
            if (t != ";") throw runtime_error("expected ; after use in " + path.u8string());
            auto target = fs::canonical(root / module.replace_extension(".daj"));
            auto rel = target.lexically_relative(root);
            if (rel.empty() || *rel.begin() == ".." || !fs::is_regular_file(target))
                throw runtime_error("import outside project: " + module.u8string());
            imports.push_back(target);
        }
        frame.leaving = true;
        stack.push_back(std::move(frame));
        for (auto it = imports.rbegin(); it != imports.rend(); ++it)
            stack.push_back({*it, {}, false});
    }
    return result;
}

inline Word symbol(const string& name) {
    Word h = 2166136261;
    for (unsigned char c : name) h = (h * 257 + c + 1) % 4294967291;
    return h;
}

struct CompileError: runtime_error {
    string variant;
    CompileError(string name, Word line):
        runtime_error(name + " at combined source line " + std::to_string(line)), variant(name) {}
};

inline string invoke(const string& binary, Word factor, const string& source, Word mode,
                     const string& entry, Word extra = 0, const std::vector<Word>& slots = {}) {
    Wasm compiler(binary);
    Word data = compiler.put(source, source_capacity * factor);
    Word src = compiler.words({source.size(), data});
    auto capacity = declaration_slots * factor;
    if (slots.size() > capacity) throw runtime_error("invalid declaration table");
    auto layout = slots;
    layout.resize(capacity);
    Word indices = compiler.words(layout);
    Word reply = compiler.call("run", {mode, src, mode == 7 || mode == 4 ? extra : symbol(entry), indices});
    if (compiler.word(reply, 0)) {
        Word error = compiler.word(reply, 2);
        Word tag = compiler.word(error, 0);
        if (tag >= std::size(errors)) throw runtime_error("unknown compiler diagnostic");
        throw CompileError(errors[tag].name, compiler.word(error, errors[tag].offset));
    }
    Word result = compiler.word(reply, 1);
    return compiler.bytes(compiler.word(result, 1), compiler.word(result, 0));
}

// Apply only reviewed storage edits. The template and patch list come from
// compiler_storage.py at bootstrap time, never from a user's input program.
inline string enlarged_source(Word factor) {
    string text;
    size_t pos = 0;
    for (auto site : storage_sites) {
        text.append(compiler_source, pos, site.start - pos);
        text += std::to_string(site.value + site.stride * (factor - 1));
        pos = site.stop;
    }
    text.append(compiler_source, pos);
    return text;
}

class Compiler {
    string seed, image;
    Word factor = 1;
    void grow() {
        Word next = factor * 2;
        if (next * token_slots * 50 > UINT32_MAX)
            throw runtime_error("compiler workspace exhausted Wasm32 memory");
        if (factor == 1 && invoke(seed, 1, compiler_source, 0, compiler_entry) != seed)
            throw runtime_error("compiler storage template does not match the installed seed");
        auto text = enlarged_source(next);
        auto larger = invoke(seed, 1, text, 0, compiler_entry);
        if (invoke(larger, next, text, 0, compiler_entry) != larger)
            throw runtime_error("resized compiler did not reproduce itself");
        image = std::move(larger);
        factor = next;
        std::cerr << "compiler storage x" << factor << " (fixed point, no new Z3 proof)\n";
    }
public:
    explicit Compiler(const fs::path& path): seed(read_file(path)), image(seed) {}
    string run(const string& source, Word mode, const string& entry = "", Word extra = 0, const std::vector<Word>& slots = {}) {
        while (source.size() > source_capacity * factor) grow();
        for (;;) {
            try { return invoke(image, factor, source, mode, entry, extra, slots); }
            catch (const CompileError& e) {
                auto& k = e.variant;
                if (k != "token_limit" && k != "table_full" && k != "ast_full" &&
                    k != "out_buf_full" && k != "code_buf_full") throw;
                // A malformed input can share a table diagnostic. There is
                // no reason to retry once even every input byte has a slot.
                if ((k == "table_full" || k == "ast_full") &&
                    source.size() <= declaration_slots * factor) throw;
                grow();
            }
        }
    }
};
} // namespace daj
