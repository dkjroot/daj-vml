#include "files.hpp"
#include "scalar.hpp"
#include "filter.hpp"

using namespace daj;

#ifdef _WIN32
int wmain(int argc, wchar_t** argv) try {
    std::vector<string> args;
    for (int i = 1; i < argc; ++i) args.push_back(fs::path(argv[i]).u8string());
#else
int main(int argc, char** argv) try {
    std::vector<string> args(argv+1, argv+argc);
#endif
    auto payload = unpack(read_file(executable()));
    Wasm app(payload.first);
    auto& abi = payload.second;
    if (abi.front() == 'B') run_filter(app, abi, args);
    else run_scalar(app, std::move(abi), args);
    return 0;
} catch (const std::exception& e) {
    std::cerr << "daj app: " << e.what() << '\n';
    return 1;
}
