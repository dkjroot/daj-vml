// The import-free DAJ ABI uses only i64 arguments and results. These are
// the corresponding wasm.h declarations for the shared Wasmtime C library.
#pragma once
#include <cstdint>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

namespace daj {
using std::string;
using std::runtime_error;
using Word = uint64_t;
template<class T> struct Vec { size_t size; T* data; };
struct Val { uint8_t kind; union { int64_t i64; int32_t i32; void* ref; } of; };
struct Engine;
struct Store;
struct Module;
struct Instance;
struct External;
struct Export;
struct Func;
struct Memory;
struct Trap;
extern "C" {
Engine* wasm_engine_new();
void wasm_engine_delete(Engine*);
Store* wasm_store_new(Engine*);
void wasm_store_delete(Store*);
Module* wasm_module_new(Store*, const Vec<char>*);
void wasm_module_delete(Module*);
void wasm_module_exports(const Module*, Vec<Export*>*);
const Vec<char>* wasm_exporttype_name(const Export*);
void wasm_exporttype_vec_delete(Vec<Export*>*);
Instance* wasm_instance_new(Store*, const Module*, const Vec<External*>*, Trap**);
void wasm_instance_delete(Instance*);
void wasm_instance_exports(const Instance*, Vec<External*>*);
void wasm_extern_vec_delete(Vec<External*>*);
Memory* wasm_extern_as_memory(External*);
Func* wasm_extern_as_func(External*);
size_t wasm_func_param_arity(const Func*);
size_t wasm_func_result_arity(const Func*);
Trap* wasm_func_call(const Func*, const Vec<Val>*, Vec<Val>*);
void wasm_trap_message(const Trap*, Vec<char>*);
void wasm_trap_delete(Trap*);
void wasm_byte_vec_delete(Vec<char>*);
char* wasm_memory_data(Memory*);
size_t wasm_memory_data_size(const Memory*);
}

inline void check_trap(Trap* trap) {
    if (!trap) return;
    Vec<char> message{};
    wasm_trap_message(trap, &message);
    string text(message.data, message.size);
    wasm_byte_vec_delete(&message);
    wasm_trap_delete(trap);
    throw runtime_error("Wasm trap: " + text);
}

template<class T, auto destroy> struct Owned {
    T* ptr = nullptr;
    Owned() = default;
    Owned(const Owned&) = delete;
    void set(T* p) {
        if (!p) throw runtime_error("cannot load import-free Wasm module");
        ptr = p;
    }
    ~Owned() { if (ptr) destroy(ptr); }
};

class Wasm {
    Owned<Engine, wasm_engine_delete> engine;
    Owned<Store, wasm_store_delete> store;
    Owned<Module, wasm_module_delete> module;
    Owned<Instance, wasm_instance_delete> instance;
    struct Exports {
        Vec<External*> values{};
        Vec<Export*> names{};
        ~Exports() {
            wasm_extern_vec_delete(&values);
            wasm_exporttype_vec_delete(&names);
        }
    } exports;
    Memory* memory;
    External* find(const string& name) const {
        for (size_t i = 0; i < exports.names.size; ++i) {
            auto key = wasm_exporttype_name(exports.names.data[i]);
            if (name.compare(0, name.size(), key->data, key->size) == 0)
                return exports.values.data[i];
        }
        throw runtime_error("missing Wasm export " + name);
    }
    char* span(Word p, Word size) const {
        Word end = wasm_memory_data_size(memory);
        if (p < 8 || p % 8 || p > end || size > end - p)
            throw runtime_error("invalid DAJ memory range");
        return wasm_memory_data(memory) + p;
    }

public:
    explicit Wasm(const string& bytes) {
        engine.set(wasm_engine_new());
        store.set(wasm_store_new(engine.ptr));
        Vec<char> data{bytes.size(), const_cast<char*>(bytes.data())};
        module.set(wasm_module_new(store.ptr, &data));
        Vec<External*> imports{};
        Trap* trap = nullptr;
        auto inst = wasm_instance_new(store.ptr, module.ptr, &imports, &trap);
        check_trap(trap);
        instance.set(inst);
        wasm_module_exports(module.ptr, &exports.names);
        wasm_instance_exports(instance.ptr, &exports.values);
        if (exports.names.size != exports.values.size) throw runtime_error("invalid Wasm exports");
        memory = wasm_extern_as_memory(find("memory"));
        if (!memory) throw runtime_error("missing DAJ memory");
    }

    Word call(const string& name, const std::vector<Word>& args) const {
        auto fn = wasm_extern_as_func(find(name));
        if (!fn || wasm_func_param_arity(fn) != args.size() || wasm_func_result_arity(fn) != 1)
            throw runtime_error("unexpected DAJ signature for " + name);
        std::vector<Val> raw(args.size());
        for (size_t i = 0; i < args.size(); ++i) {
            raw[i].kind = 1; // WASM_I64
            std::memcpy(&raw[i].of.i64, &args[i], 8);
        }
        Vec<Val> inputs{raw.size(), raw.data()};
        Val result{};
        Vec<Val> outputs{1, &result};
        check_trap(wasm_func_call(fn, &inputs, &outputs));
        if (result.kind != 1) throw runtime_error("expected an i64 Wasm result");
        return static_cast<Word>(result.of.i64);
    }

    Word put(const string& bytes, Word capacity) const {
        if (bytes.size() > capacity) throw runtime_error("source exceeds compiler storage");
        Word p = call("alloc_bytes", {capacity});
        std::memcpy(span(p, capacity), bytes.data(), bytes.size());
        return p;
    }
    Word words(const std::vector<Word>& data) const {
        Word p = call("alloc", {data.size()});
        std::memcpy(span(p, data.size()*8), data.data(), data.size()*8);
        return p;
    }
    Word word(Word p, size_t i) const {
        Word v;
        std::memcpy(&v, span(p, (i+1)*8) + i*8, 8);
        return v;
    }
    string bytes(Word p, Word n) const { return string(span(p, n), n); }
};
} // namespace daj
