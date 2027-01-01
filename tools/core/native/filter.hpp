#pragma once
#include "files.hpp"
#include <algorithm>

namespace daj {
// The caller chooses both paths. The application can narrow these grants,
// but cannot request additional files or supply a path from Wasm memory.
inline void validate_relative(const string& path) {
    for (size_t start = 0; ; ) {
        auto slash = path.find('/', start);
        auto part = path.substr(start, slash - start);
        if (part.empty() || part.back() == '.' || part.back() == ' ' ||
            part.find_first_of("\\:*?\"<>|") != string::npos)
            throw runtime_error("invalid relative file path");
        for (unsigned char c : part)
            if (c < 32 || c == 127) throw runtime_error("invalid file path byte");
#ifdef _WIN32
        auto stem = part.substr(0, part.find('.'));
        for (auto& c : stem) if (c >= 'a' && c <= 'z') c -= 'a' - 'A';
        if (stem == "CON" || stem == "NUL" || stem == "AUX" || stem == "PRN" ||
            stem == "CONIN$" || stem == "CONOUT$" ||
            stem.rfind("COM",0) == 0 && stem.size() == 4 && stem[3] >= '0' && stem[3] <= '9' ||
            stem.rfind("LPT",0) == 0 && stem.size() == 4 && stem[3] >= '0' && stem[3] <= '9')
            throw runtime_error("invalid device path");
#endif
        if (slash == string::npos) return;
        start = slash+1;
    }
}

// As with the reference package host, the user owns the jail directory
// and keeps its contents stable while the program runs.
inline fs::path granted(const fs::path& root, const string& scope, const string& name, bool output) {
    validate_relative(scope);
    validate_relative(name);
    if (name.rfind(scope + "/", 0) != 0) throw runtime_error("file outside granted directory");
    auto target = root;
    for (const auto& part : fs::u8path(name)) {
        target /= part;
        auto state = fs::symlink_status(target);
        if (fs::is_symlink(state)) throw runtime_error("links are not granted");
#ifdef _WIN32
        auto attrs = GetFileAttributesW(target.c_str());
        if (attrs != INVALID_FILE_ATTRIBUTES && (attrs & FILE_ATTRIBUTE_REPARSE_POINT))
            throw runtime_error("reparse points are not granted");
#endif
    }
    if (output) {
        if (!fs::is_directory(target.parent_path())) throw runtime_error("missing output directory");
    } else if (!fs::is_regular_file(target) || fs::hard_link_count(target) != 1)
        throw runtime_error("expected a regular, unlinked input file");
    return target;
}

inline void run_filter(const Wasm& app, const string& abi, const std::vector<string>& args) {
    if (args.size() != 6 || args[0] != "--jail-dir" || args[2] != "--read" || args[4] != "--write")
        throw runtime_error("file filter needs --jail-dir ROOT --read input/file --write output/file");
    auto split = abi.find('\n', 5);
    if (split == string::npos) throw runtime_error("invalid filter ABI");
    uint32_t capacity;
    std::memcpy(&capacity, abi.data()+1, 4);
    auto root = fs::canonical(fs::u8path(args[1]));
    auto src = granted(root, abi.substr(5,split-5), args[3], false);
    auto dst = granted(root, abi.substr(split+1), args[5], true);
    if (fs::file_size(src) > capacity) throw runtime_error("input exceeds declared buffer capacity");
    auto bytes = read_file(src);
    auto data = app.put(bytes, capacity);
    auto result = app.call("run", {app.words({bytes.size(), data})});
    auto used = app.word(result, 0);
    if (used > capacity) throw runtime_error("invalid buffer length returned");
    write_new(dst, app.bytes(app.word(result, 1), used));
}
} // namespace daj
