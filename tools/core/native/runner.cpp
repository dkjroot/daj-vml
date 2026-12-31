#include "files.hpp"
#include "scalar.hpp"

using namespace daj;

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
    Wasm app(file.substr(start - sizes[0], sizes[0]));
    run_scalar(app, file.substr(start, sizes[1]), {argv + 1, argv + argc});
    return 0;
} catch (const std::exception& e) {
    std::cerr << "daj app: " << e.what() << '\n';
    return 1;
}
