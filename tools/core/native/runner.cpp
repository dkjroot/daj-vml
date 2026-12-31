#include "files.hpp"
#include <charconv>

using namespace daj;

static Word argument(char type, const string& text) {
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

int main(int argc, char** argv) try {
    string file = read_file(executable());
    if (file.size() < 24 || file.compare(file.size()-8, 8, magic))
        throw runtime_error("missing DAJ application");
    Word sizes[2];
    size_t end = file.size() - 24;
    std::memcpy(sizes, file.data() + end, sizeof sizes);
    if (!sizes[1] || sizes[1] > end || sizes[0] > end - sizes[1])
        throw runtime_error("invalid DAJ application lengths");
    size_t start = end - sizes[1];
    string abi = file.substr(start, sizes[1]);
    if (static_cast<size_t>(argc) != abi.size())
        throw runtime_error("expected " + std::to_string(abi.size()-1) + " arguments");
    std::vector<Word> args;
    for (int i = 1; i < argc; ++i) args.push_back(argument(abi[i], argv[i]));
    Wasm app(file.substr(start - sizes[0], sizes[0]));
    auto result = app.call("run", args);
    if (abi[0] == 5 && result <= 1) std::cout << (result ? "true" : "false");
    else if (abi[0] == 3) std::cout << static_cast<int32_t>(result);
    else if (abi[0] == 4 || (abi[0] == 2 && result <= UINT32_MAX) ||
             (abi[0] == 1 && result <= UINT8_MAX)) std::cout << result;
    else throw runtime_error("invalid scalar result");
    std::cout << '\n';
    return 0;
} catch (const std::exception& e) {
    std::cerr << "daj app: " << e.what() << '\n';
    return 1;
}
