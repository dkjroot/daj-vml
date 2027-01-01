#pragma once
#include "wasm.hpp"
#include <filesystem>
#include <fstream>
#include <iostream>
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#else
#include <fcntl.h>
#include <unistd.h>
#endif

namespace daj {
namespace fs = std::filesystem;
inline fs::path executable() {
#ifdef _WIN32
    std::vector<wchar_t> buf(512);
    for (;;) {
        auto n = GetModuleFileNameW(nullptr, buf.data(), static_cast<DWORD>(buf.size()));
        if (!n) throw runtime_error("cannot locate executable");
        if (n < buf.size()) return fs::path(buf.begin(), buf.begin() + n);
        buf.resize(buf.size()*2);
    }
#else
    return fs::read_symlink("/proc/self/exe");
#endif
}

inline string read_file(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    if (!file) throw runtime_error("cannot read " + path.u8string());
    file.exceptions(std::ios::badbit);
    return string(std::istreambuf_iterator<char>(file), {});
}

inline void write_new(const fs::path& path, const string& bytes, bool program = false) {
#ifdef _WIN32
    int fd = _wopen(path.c_str(), _O_BINARY | _O_WRONLY | _O_CREAT | _O_EXCL, 0600);
    FILE* file = fd < 0 ? nullptr : _fdopen(fd, "wb");
#else
    int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL, program ? 0755 : 0644);
    FILE* file = fd < 0 ? nullptr : fdopen(fd, "wb");
#endif
    if (!file) throw runtime_error("cannot create fresh output " + path.u8string());
    bool ok = fwrite(bytes.data(), 1, bytes.size(), file) == bytes.size();
    if (fclose(file) || !ok) {
        fs::remove(path);
        throw runtime_error("write failed for " + path.u8string());
    }
}

// Executable trailer: Wasm bytes, scalar type codes with an optional NUL
// and entry predicate Wasm (or B, u32 byte capacity, read scope, LF, write\n// scope for a file filter), two little-endian lengths and magic.
inline const string magic = "DAJAPP01";
inline string pack(string launcher, const string& wasm, const string& abi) {
    Word sizes[] = {wasm.size(), abi.size()};
    launcher += wasm;
    launcher += abi;
    launcher.append(reinterpret_cast<const char*>(sizes), sizeof sizes);
    return launcher + magic;
}
inline std::pair<string, string> unpack(const string& file) {
    if (file.size() < 24 || file.compare(file.size()-8, 8, magic))
        throw runtime_error("missing DAJ application");
    Word sizes[2];
    size_t end = file.size() - 24;
    std::memcpy(sizes, file.data() + end, sizeof sizes);
    if (!sizes[1] || sizes[1] > end || sizes[0] > end - sizes[1])
        throw runtime_error("invalid DAJ application lengths");
    size_t start = end - sizes[1];
    return {file.substr(start-sizes[0], sizes[0]), file.substr(start, sizes[1])};
}
} // namespace daj
