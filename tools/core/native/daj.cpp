// Small native file, solver and execution host. All DAJ compilation, SMT
// generation, formatting and scalar ABI discovery run in the DAJ image.
#include "link.hpp"
#include "kernel.hpp"
#include "scalar.hpp"
#include "filter.hpp"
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

static string fresh_name(const string& source, const string& stem) {
    std::set<Word> names;
    Tokens tokens(source);
    for (auto t = tokens.next(); !t.empty(); t = tokens.next()) names.insert(symbol(t));
    for (size_t i = 0; ; ++i) {
        string name = stem + std::to_string(i);
        if (!names.count(symbol(name))) return name;
    }
}

// The DAJ front end already parsed each one-line example. Check that it
// can execute safely, then run it in a fresh instance with no host imports.
static void test_examples(Compiler& compiler, const string& source, const SourceLines& lines, Word frames) {
    auto name = fresh_name(source, "daj_test_example");
    std::istringstream input(source);
    size_t number = 0, count = 0;
    for (string line; std::getline(input, line); ) {
        ++number;
        Tokens tokens(line);
        if (tokens.next() != "example") continue;
        auto location = lines.location(number);
        auto expr = line.substr(line.find("example") + 7);
        auto program = source + "\nfn " + name + "() -> r: bool\n  post true\n{\n" + expr + "\n}\n";
        try {
            check_queries(compiler.run(program, frames ? 7 : 2, "", frames), lines);
            Wasm example(compiler.run(program, 0, name));
            if (example.call("run", {}) != 1) throw runtime_error("example returned false");
        } catch (const std::exception& e) {
            throw runtime_error(location + ": " + e.what());
        }
        ++count;
    }
    if (!count) throw runtime_error("no inline examples found");
    std::cout << count << " examples passed\n";
}

static string filter_abi(Compiler& compiler, const string& source, const string& name) {
    string input, output;
    Tokens tokens(source);
    for (auto t = tokens.next(); !t.empty(); t = tokens.next()) {
        if (t != "grant") continue;
        if (tokens.next() != "fs" || tokens.next() != ".") throw runtime_error("unsupported grant");
        auto permission = tokens.next();
        auto quoted = tokens.next();
        if ((permission != "read" && permission != "write") || quoted.size() < 3 ||
            quoted.front() != '"' || quoted.back() != '"') throw runtime_error("invalid file grant");
        auto& scope = permission == "read" ? input : output;
        if (!scope.empty()) throw runtime_error("ambiguous file grant");
        scope = quoted.substr(1, quoted.size()-2);
        validate_relative(scope);
    }
    if (input.empty() || output.empty()) throw runtime_error("file filter requires fs.read and fs.write grants");
    auto cap = compiler.run(source, 9, name);
    if (cap.size() != 4) throw runtime_error("invalid buffer ABI");
    return "B" + cap + input + "\n" + output;
}

static const char* usage =
    "daj bootstrap <sh_vc_smt.daj> --out <compiler.wasm>\n"
    "daj compile <source.daj> --entry <name> --out <file.wasm>\n"
    "daj run <source.daj> --entry <name> [arguments...]\n"
    "daj build <source.daj> --entry <name> --exe <program>\n"
    "daj package <source.daj> --entry <byte_filter> --exe <program>\n"
    "daj wgsl <kernel.daj>\n"
    "daj kernel <kernel.daj> --exe <program>\n"
    "daj check|prove|test|smt|fmt <source.daj>\n"
    "Use --separate before --entry for compile, run or build.\n"
    "Add --stack-frames N after the source for check, prove, test, smt, run or build.\n"
    "compile emits Wasm without discharging proofs. check, run and build require\n"
    "Stage 2 proofs. run and build also verify scalar entry checks.\n";

static int driver(std::vector<string> args) {
    if (args.size() == 2 && args[1] == "--help") { std::cout << usage; return 0; }
    if (args.size() < 3) throw runtime_error(usage);
    auto command = args[1];
    bool package = command == "package";
    bool bootstrap = command == "bootstrap", build = command == "build" || package;
    bool run = command == "run", test = command == "test";
    bool check = command == "check" || command == "prove" || test;

    Word frames = 0;
    if (args.size() >= 5 && args[3] == "--stack-frames") {
        if (!(run || build || check || command == "smt")) throw runtime_error(usage);
        frames = scalar_argument(4, args[4]);
        if (!frames) throw runtime_error("--stack-frames requires a positive integer");
        args.erase(args.begin() + 3, args.begin() + 5);
    }
    bool separate = args.size() > 3 && args[3] == "--separate";
    if (separate) {
        if (!run && !build && command != "compile") throw runtime_error(usage);
        args.erase(args.begin() + 3);
    }
    if (run) {
        if (args.size() < 5 || args[3] != "--entry") throw runtime_error(usage);
    } else if (command == "compile" || build) {
        if (args.size() != 7 || args[3] != "--entry" || args[5] != (build ? "--exe" : "--out"))
            throw runtime_error(usage);
    } else if (command == "kernel") {
        if (args.size() != 5 || args[3] != "--exe") throw runtime_error(usage);
    } else if (bootstrap) {
        if (args.size() != 5 || args[3] != "--out") throw runtime_error(usage);
    } else if (args.size() != 3 || (command != "fmt" && command != "wgsl" && !check && command != "smt"))
        throw runtime_error(usage);

    auto home = executable().parent_path();
    Compiler compiler(home / "stage2.wasm");
    auto path = fs::u8path(args[2]);
    if (command == "fmt") {
        std::cout << compiler.run(source_file(path), 1);
        return 0;
    }
    SourceLines lines;
    if (command == "kernel" || command == "wgsl") {
        auto input = source_file(path);
        MapKernel kernel(input);
        lines.add("generated kernel lane", kernel.scalar);
        check_queries(compiler.run(kernel.scalar, 2), lines);
        auto binary = compiler.run(kernel.scalar, 0, "daj_lane");
        Wasm validate(binary);
        if (command == "wgsl") {
            std::cout << kernel.shader;
        } else {
            auto runner = read_file(home / "daj-gpu.bin");
            string abi = kernel.widths + '\0' + kernel.shader;
            write_new(fs::u8path(args[4]), pack(std::move(runner), binary, abi), true);
        }
        return 0;
    }
    auto source = project(path, lines);
    if (bootstrap) {
        auto next = compiler.run(source, 0, compiler_entry);
        if (invoke(next, 1, source, 0, compiler_entry) != next)
            throw runtime_error("compiler failed to reproduce itself");
        write_new(fs::u8path(args[4]), next);
        std::cout << "DAJ fixed point: " << next.size() << " bytes\n";
        return 0;
    }
    if (command == "smt" || check || build || run) {
        auto smt = compiler.run(source, frames ? 7 : 2, "", frames);
        if (command == "smt") std::cout << smt;
        else check_queries(smt, lines);
        if (test) test_examples(compiler, source, lines, frames);
        if (!build && !run) return 0;
    }
    const string& name = args[4];
    auto wasm = separate ? link_objects(compiler, source, name) : compiler.run(source, 0, name);
    Wasm app(wasm);
    if (build || run) {
        auto abi = package ? filter_abi(compiler, source, name) : compiler.run(source, 6, name);
        auto split = abi.find('\0');
        if (!package && split != string::npos) {
            // The verifier treats contracts as mathematical expressions. Check
            // the generated predicate as executable DAJ for every typed input.
            auto predicate = abi.substr(split + 1);
            // The predicate can call helpers, including imported functions.
            // Give it a fresh name in the original project. Check for DAJ
            // symbol collisions as well as textual conflicts.
            auto guard_name = fresh_name(source, "daj_entry_guard");
            auto params = predicate.find('(');
            if (params == string::npos) throw runtime_error("invalid generated entry predicate");
            predicate = source + "\nfn " + guard_name + predicate.substr(params);
            lines.add("generated entry predicate", "");
            check_queries(compiler.run(predicate, frames ? 7 : 2, "", frames), lines);
            auto guard = compiler.run(predicate, 0, guard_name);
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
