// Small native file, solver and execution host. All DAJ compilation, SMT
// generation, formatting and scalar ABI discovery run in the DAJ image.
#include "compiler.hpp"
#include "scalar.hpp"
#include <z3.h>

using namespace daj;

static void check_queries(const string& smt, const SourceLines& lines) {
    std::vector<string> claims;
    std::istringstream commands(smt);
    for (string line; std::getline(commands, line); ) {
        if (line.compare(0, 6, ";; VC ") != 0) continue;
        std::istringstream label(line.substr(6));
        size_t id, at;
        string kind;
        if (!(label >> id >> kind >> at)) throw runtime_error("invalid proof label");
        claims.push_back(lines.location(at) + ": " + kind);
    }
    size_t count = 0;
    for (size_t pos = 0; (pos = smt.find("(check-sat)", pos)) != string::npos; ++pos) ++count;
    if (!count || count != claims.size() || smt.find('\0') != string::npos) throw runtime_error("missing proof queries");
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
        if (!(stream >> verdict)) throw runtime_error("missing proof result");
        if (verdict != "unsat")
            throw runtime_error(claims[i-1] + " proof query " + std::to_string(i) + " failed (" + verdict + ")");
    }
    if (stream >> verdict) throw runtime_error("unexpected solver response: " + answers);
    std::cerr << count << " Stage 2 proof queries passed\n";
}

static const char* usage =
    "daj bootstrap <sh_vc_smt.daj> --out <compiler.wasm>\n"
    "daj compile <source.daj> --entry <name> --out <file.wasm>\n"
    "daj run <source.daj> --entry <name> [arguments...]\n"
    "daj build <source.daj> --entry <name> --exe <program>\n"
    "daj check|smt|fmt <source.daj>\n"
    "compile emits Wasm without discharging proofs. check, run and build require\n"
    "the scalar proof subset. run and build also verify entry checks.\n";

static int driver(const std::vector<string>& args) {
    if (args.size() == 2 && args[1] == "--help") { std::cout << usage; return 0; }
    if (args.size() < 3) throw runtime_error(usage);
    auto command = args[1];
    bool bootstrap = command == "bootstrap", build = command == "build";
    bool run = command == "run";
    if (run) {
        if (args.size() < 5 || args[3] != "--entry") throw runtime_error(usage);
    } else if (command == "compile" || build) {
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
    SourceLines lines;
    auto source = project(path, lines);
    if (bootstrap) {
        auto next = compiler.run(source, 0, compiler_entry);
        if (invoke(next, 1, source, 0, compiler_entry) != next)
            throw runtime_error("compiler failed to reproduce itself");
        write_new(fs::u8path(args[4]), next);
        std::cout << "DAJ fixed point: " << next.size() << " bytes\n";
        return 0;
    }
    if (command == "smt" || command == "check" || build || run) {
        auto smt = compiler.run(source, 2);
        if (command == "smt") std::cout << smt;
        else check_queries(smt, lines);
        if (!build && !run) return 0;
    }
    const string& name = args[4];
    auto wasm = compiler.run(source, 0, name);
    Wasm app(wasm);
    if (build || run) {
        auto abi = compiler.run(source, 6, name);
        auto split = abi.find('\0');
        if (split != string::npos) {
            // The verifier treats contracts as mathematical expressions. Check
            // the generated predicate as executable DAJ for every typed input.
            auto predicate = abi.substr(split + 1);
            check_queries(compiler.run(predicate, 2), SourceLines{});
            auto guard = compiler.run(predicate, 0, name);
            Wasm validate_guard(guard);
            abi.resize(split + 1);
            abi += guard;
        }
        if (run) {
            run_scalar(app, std::move(abi), {args.begin() + 5, args.end()});
            return 0;
        }
        auto launcher = read_file(home / "daj-runner.bin");
        write_new(fs::u8path(args[6]), pack(std::move(launcher), wasm, abi), true);
    } else {
        write_new(fs::u8path(args[6]), wasm);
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
