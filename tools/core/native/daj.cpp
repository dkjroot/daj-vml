// Small native file, solver and execution host. All DAJ compilation, SMT
// generation, formatting and scalar ABI discovery run in the DAJ image.
#include "compiler.hpp"
#include <z3.h>

using namespace daj;

static void check_queries(const string& smt) {
    size_t count = 0;
    for (size_t pos = 0; (pos = smt.find("(check-sat)", pos)) != string::npos; ++pos) ++count;
    if (!count || smt.find('\0') != string::npos) throw runtime_error("missing proof queries");
    auto cfg = Z3_mk_config();
    auto ctx = Z3_mk_context(cfg);
    Z3_del_config(cfg);
    Z3_set_error_handler(ctx, nullptr);
    auto raw = Z3_eval_smtlib2_string(ctx, smt.c_str());
    string answers = raw ? raw : "";
    bool ok = Z3_get_error_code(ctx) == Z3_OK;
    Z3_del_context(ctx);
    if (!ok) throw runtime_error("solver failed: " + answers);
    std::istringstream stream(answers);
    string verdict;
    for (size_t i = 1; i <= count; ++i) {
        if (!(stream >> verdict) || verdict != "unsat")
            throw runtime_error("proof query " + std::to_string(i) + " failed: " + answers);
    }
    if (stream >> verdict) throw runtime_error("unexpected solver response: " + answers);
    std::cerr << count << " Stage 2 proof queries passed\n";
}

static const char* usage =
    "daj bootstrap <sh_vc_smt.daj> --out <compiler.wasm>\n"
    "daj compile <source.daj> --entry <name> --out <file.wasm>\n"
    "daj build <source.daj> --entry <name> --exe <program>\n"
    "daj check|smt|fmt <source.daj>\n"
    "compile emits Wasm without discharging proofs. check and build require\n"
    "the straight-line SMT subset. build needs a scalar entry without preconditions.\n";

static int driver(const std::vector<string>& args) {
    if (args.size() == 2 && args[1] == "--help") { std::cout << usage; return 0; }
    if (args.size() < 3) throw runtime_error(usage);
    auto command = args[1];
    bool bootstrap = command == "bootstrap", build = command == "build";
    bool emit = command == "compile" || build;
    if (emit) {
        if (args.size() != 7 || args[3] != "--entry" || args[5] != (build ? "--exe" : "--out"))
            throw runtime_error(usage);
    } else if (bootstrap) {
        if (args.size() != 5 || args[3] != "--out") throw runtime_error(usage);
    } else if (args.size() != 3 || (command != "fmt" && command != "check" && command != "smt"))
        throw runtime_error(usage);

    auto home = executable().parent_path();
    Compiler compiler(home / "stage2.wasm");
    auto path = fs::u8path(args[2]);
    if (command == "fmt") {
        std::cout << compiler.run(source_file(path), 1);
        return 0;
    }
    auto source = project(path);
    if (bootstrap) {
        auto next = compiler.run(source, 0, compiler_entry);
        if (invoke(next, 1, source, 0, compiler_entry) != next)
            throw runtime_error("compiler failed to reproduce itself");
        write_new(fs::u8path(args[4]), next);
        std::cout << "DAJ fixed point: " << next.size() << " bytes\n";
        return 0;
    }
    if (command == "smt" || command == "check" || build) {
        auto smt = compiler.run(source, 2);
        if (command == "smt") std::cout << smt;
        else check_queries(smt);
        if (!build) return 0;
    }
    const string& name = args[4];
    auto wasm = compiler.run(source, 0, name);
    Wasm validate(wasm);
    auto out = fs::u8path(args[6]);
    if (build) {
        auto abi = compiler.run(source, 5, name);
        auto launcher = read_file(home / "daj-runner.bin");
        write_new(out, pack(std::move(launcher), wasm, abi), true);
    } else {
        write_new(out, wasm);
        std::cerr << "compiled without proof discharge\n";
    }
    return 0;
}

#ifdef _WIN32
int wmain(int argc, wchar_t** argv) try {
    _setmode(_fileno(stdout), _O_BINARY);
    std::vector<string> args;
    for (int i = 0; i < argc; ++i) args.push_back(fs::path(argv[i]).u8string());
    return driver(args);
#else
int main(int argc, char** argv) try {
    return driver({argv, argv + argc});
#endif
} catch (const std::exception& e) {
    std::cerr << "daj: " << e.what() << '\n';
    return 1;
}
