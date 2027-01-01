// A standalone GPU application embeds its shader and a verified scalar
// implementation. Every result is compared before any output is released.
#include "files.hpp"
#include "scalar.hpp"
#include <atomic>
#include <future>
#include <wgpu.h>

using namespace daj;
#ifdef __linux__
#include <dlfcn.h>
// WSLg's Mesa D3D12 renderer reports Unknown through the GL backend.
// Require an exact match with an actual device from the WSL CUDA driver.
// Never accept a CPU or infer hardware from a substring of the renderer.
static bool wsl_hardware(WGPUBackendType backend, WGPUAdapterType type, const string& renderer) {
    if (type != WGPUAdapterType_Unknown || backend != WGPUBackendType_OpenGL ||
        !fs::exists("/dev/dxg")) return false;
    std::unique_ptr<void, int(*)(void*)> driver(
        dlopen("/usr/lib/wsl/lib/libcuda.so.1", RTLD_NOW | RTLD_LOCAL), dlclose);
    if (!driver) return false;
    auto init = reinterpret_cast<int(*)(unsigned)>(dlsym(driver.get(), "cuInit"));
    auto count = reinterpret_cast<int(*)(int*)>(dlsym(driver.get(), "cuDeviceGetCount"));
    auto get = reinterpret_cast<int(*)(int*, int)>(dlsym(driver.get(), "cuDeviceGet"));
    auto name = reinterpret_cast<int(*)(char*, int, int)>(dlsym(driver.get(), "cuDeviceGetName"));
    int n = 0;
    if (!init || !count || !get || !name || init(0) || count(&n)) return false;
    for (int i = 0; i < n; ++i) {
        int device;
        std::vector<char> model(renderer.size()+1);
        if (get(&device, i) || name(model.data(), static_cast<int>(model.size()), device)) continue;
        if (renderer == "D3D12 (" + string(model.data()) + ")") return true;
    }
    return false;
}
#endif

using Words = std::vector<uint32_t>;
static std::atomic<bool> failed{false};

template<class T, auto release> struct GpuObject {
    T handle;
    explicit GpuObject(T p): handle(p) {
        if (!p) throw runtime_error("WebGPU resource unavailable");
    }
    GpuObject(const GpuObject&) = delete;
    ~GpuObject() { release(handle); }
    operator T() const { return handle; }
};

static Words dispatch(const string& shader, const std::vector<Words>& inputs) {
    GpuObject<WGPUInstance, wgpuInstanceRelease> instance(wgpuCreateInstance(nullptr));
    WGPURequestAdapterOptions options = WGPU_REQUEST_ADAPTER_OPTIONS_INIT;
    options.powerPreference = WGPUPowerPreference_HighPerformance;
    std::promise<WGPUAdapter> adapter_result;
    WGPURequestAdapterCallbackInfo ac = WGPU_REQUEST_ADAPTER_CALLBACK_INFO_INIT;
    ac.mode = WGPUCallbackMode_AllowSpontaneous;
    ac.userdata1 = &adapter_result;
    ac.callback = [](WGPURequestAdapterStatus status, WGPUAdapter a, WGPUStringView, void* p, void*) {
        static_cast<std::promise<WGPUAdapter>*>(p)->set_value(status == WGPURequestAdapterStatus_Success ? a : nullptr);
    };
    wgpuInstanceRequestAdapter(instance, &options, ac);
    GpuObject<WGPUAdapter, wgpuAdapterRelease> adapter(adapter_result.get_future().get());
    WGPUAdapterInfo info = WGPU_ADAPTER_INFO_INIT;
    if (wgpuAdapterGetInfo(adapter, &info) != WGPUStatus_Success) throw runtime_error("missing GPU adapter info");
    auto type = info.adapterType;
    auto name = info.device.data ? string(info.device.data, info.device.length) : "unnamed adapter";
    bool hardware = type == WGPUAdapterType_DiscreteGPU || type == WGPUAdapterType_IntegratedGPU;
#ifdef __linux__
    hardware = hardware || wsl_hardware(info.backendType, type, name);
#endif
    wgpuAdapterInfoFreeMembers(info);
    if (!hardware)
        throw runtime_error("hardware WebGPU adapter required, got " + name);
    std::cerr << "WebGPU: " << name << "\n";

    std::promise<WGPUDevice> device_result;
    WGPURequestDeviceCallbackInfo dc = WGPU_REQUEST_DEVICE_CALLBACK_INFO_INIT;
    dc.mode = WGPUCallbackMode_AllowSpontaneous;
    dc.userdata1 = &device_result;
    dc.callback = [](WGPURequestDeviceStatus status, WGPUDevice d, WGPUStringView, void* p, void*) {
        static_cast<std::promise<WGPUDevice>*>(p)->set_value(status == WGPURequestDeviceStatus_Success ? d : nullptr);
    };
    WGPUDeviceDescriptor desc = WGPU_DEVICE_DESCRIPTOR_INIT;
    desc.uncapturedErrorCallbackInfo.callback = [](const WGPUDevice*, WGPUErrorType, WGPUStringView message, void*, void*) {
        failed = true;
        std::cerr << string(message.data, message.length) << "\n";
    };
    wgpuAdapterRequestDevice(adapter, &desc, dc);
    GpuObject<WGPUDevice, wgpuDeviceRelease> device(device_result.get_future().get());
    GpuObject<WGPUQueue, wgpuQueueRelease> queue(wgpuDeviceGetQueue(device));
    WGPULimits limits = WGPU_LIMITS_INIT;
    const auto lanes = inputs.front().size();
    const auto bytes = lanes * sizeof(uint32_t);
    const auto groups = (lanes + 63) / 64;
    if (wgpuDeviceGetLimits(device, &limits) != WGPUStatus_Success ||
        bytes > limits.maxStorageBufferBindingSize || bytes > limits.maxBufferSize ||
        groups > limits.maxComputeWorkgroupsPerDimension || inputs.size()+1 > limits.maxStorageBuffersPerShaderStage)
        throw runtime_error("kernel dispatch exceeds WebGPU device limits");

    WGPUShaderSourceWGSL wgsl = WGPU_SHADER_SOURCE_WGSL_INIT;
    wgsl.code = {shader.data(), shader.size()};
    WGPUShaderModuleDescriptor module_desc = WGPU_SHADER_MODULE_DESCRIPTOR_INIT;
    module_desc.nextInChain = &wgsl.chain;
    GpuObject<WGPUShaderModule, wgpuShaderModuleRelease> module(wgpuDeviceCreateShaderModule(device, &module_desc));
    if (failed) throw runtime_error("shader rejected");
    WGPUComputePipelineDescriptor pd = WGPU_COMPUTE_PIPELINE_DESCRIPTOR_INIT;
    pd.compute.module = module;
    pd.compute.entryPoint = {"main", 4};
    GpuObject<WGPUComputePipeline, wgpuComputePipelineRelease> pipeline(wgpuDeviceCreateComputePipeline(device, &pd));
    if (failed) throw runtime_error("compute pipeline rejected");
    GpuObject<WGPUBindGroupLayout, wgpuBindGroupLayoutRelease> layout(wgpuComputePipelineGetBindGroupLayout(pipeline, 0));
    auto buffer = [&](WGPUBufferUsage usage) {
        WGPUBufferDescriptor bd = WGPU_BUFFER_DESCRIPTOR_INIT;
        bd.usage = usage;
        bd.size = bytes;
        return wgpuDeviceCreateBuffer(device, &bd);
    };
    using Buffer = GpuObject<WGPUBuffer, wgpuBufferRelease>;
    std::vector<std::unique_ptr<Buffer>> arrays;
    std::vector<WGPUBindGroupEntry> entries;
    for (size_t i = 0; i <= inputs.size(); ++i) {
        bool read = i < inputs.size();
        auto b = buffer(WGPUBufferUsage_Storage | (read ? WGPUBufferUsage_CopyDst : WGPUBufferUsage_CopySrc));
        arrays.push_back(std::make_unique<Buffer>(b));
        if (read) wgpuQueueWriteBuffer(queue, b, 0, inputs[i].data(), bytes);
        WGPUBindGroupEntry entry = WGPU_BIND_GROUP_ENTRY_INIT;
        entry.binding = static_cast<uint32_t>(i);
        entry.buffer = b;
        entry.size = bytes;
        entries.push_back(entry);
    }
    WGPUBindGroupDescriptor bg = WGPU_BIND_GROUP_DESCRIPTOR_INIT;
    bg.layout = layout;
    bg.entryCount = entries.size();
    bg.entries = entries.data();
    GpuObject<WGPUBindGroup, wgpuBindGroupRelease> bindings(wgpuDeviceCreateBindGroup(device, &bg));
    Buffer staging(buffer(WGPUBufferUsage_CopyDst | WGPUBufferUsage_MapRead));
    GpuObject<WGPUCommandEncoder, wgpuCommandEncoderRelease> encoder(wgpuDeviceCreateCommandEncoder(device, nullptr));
    GpuObject<WGPUComputePassEncoder, wgpuComputePassEncoderRelease> pass(wgpuCommandEncoderBeginComputePass(encoder, nullptr));
    wgpuComputePassEncoderSetPipeline(pass, pipeline);
    wgpuComputePassEncoderSetBindGroup(pass, 0, bindings, 0, nullptr);
    wgpuComputePassEncoderDispatchWorkgroups(pass, static_cast<uint32_t>(groups), 1, 1);
    wgpuComputePassEncoderEnd(pass);
    wgpuCommandEncoderCopyBufferToBuffer(encoder, entries.back().buffer, 0, staging, 0, bytes);
    GpuObject<WGPUCommandBuffer, wgpuCommandBufferRelease> command(wgpuCommandEncoderFinish(encoder, nullptr));
    if (failed) throw runtime_error("invalid GPU commands");
    wgpuQueueSubmit(queue, 1, &command.handle);
    std::promise<bool> mapped;
    WGPUBufferMapCallbackInfo mc = WGPU_BUFFER_MAP_CALLBACK_INFO_INIT;
    mc.mode = WGPUCallbackMode_AllowSpontaneous;
    mc.userdata1 = &mapped;
    mc.callback = [](WGPUMapAsyncStatus status, WGPUStringView, void* p, void*) {
        static_cast<std::promise<bool>*>(p)->set_value(status == WGPUMapAsyncStatus_Success);
    };
    wgpuBufferMapAsync(staging, WGPUMapMode_Read, 0, bytes, mc);
    wgpuDevicePoll(device, true, nullptr);
    if (!mapped.get_future().get() || failed) throw runtime_error("WebGPU readback failed");
    auto data = wgpuBufferGetConstMappedRange(staging, 0, bytes);
    if (!data) throw runtime_error("missing GPU result");
    Words result(lanes);
    std::memcpy(result.data(), data, bytes);
    wgpuBufferUnmap(staging);
    return result;
}

int main(int argc, char** argv) try {
    auto app = unpack(read_file(executable()));
    Wasm reference(app.first);
    auto width = app.second.find('\0');
    if (!width || width == string::npos) throw runtime_error("missing kernel signature");
    std::vector<Words> inputs(width);
    size_t col = 0;
    auto push = [&](const string& text) {
        inputs[col].push_back(static_cast<uint32_t>(scalar_argument(app.second[col], text)));
        col = (col + 1) % width;
    };
    for (int i = 1; i < argc; ++i) push(argv[i]);
    if (argc == 1) for (string s; std::cin >> s; ) push(s);
    if (col) throw runtime_error("incomplete input lane, expected " + std::to_string(width) + " values per lane");
    if (inputs.front().empty()) return 0;
    auto result = dispatch(app.second.substr(width+1), inputs);
    std::vector<Word> args(width);
    for (size_t i = 0; i < result.size(); ++i) {
        for (size_t j = 0; j < width; ++j) args[j] = inputs[j][i];
        if (reference.call("run", args) != result[i])
            throw runtime_error("GPU/Wasm mismatch at lane " + std::to_string(i));
    }
    for (auto value : result) std::cout << value << '\n';
    return 0;
} catch (const std::exception& e) {
    std::cerr << "daj kernel: " << e.what() << '\n';
    return 1;
}
