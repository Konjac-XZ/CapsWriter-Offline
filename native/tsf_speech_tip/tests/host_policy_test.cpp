#include "host_policy.h"
#include <objbase.h>
#include <cstdio>

int wmain(int argc, wchar_t** argv) {
    if (argc != 2 && argc != 3) return 1;
    // Optional private legacy runtime must be loaded before the TIP.
    HMODULE runtime = argc == 3 ? LoadLibraryW(argv[2]) : nullptr;
    if (argc == 3 && !runtime) return 10;
    if (!caps_writer::MatchesBlockedProcess(L"hPsCaN.ExE", L"HPScan.exe") ||
        caps_writer::MatchesBlockedProcess(L"OtherHPScan.exe", L"HPScan.exe") ||
        caps_writer::MatchesBlockedProcess(L"HPScan.exe", L"C:\\HPScan.exe") ||
        caps_writer::MatchesBlockedProcess(L"HPScan.exe", L"")) return 2;
#ifdef CAPSW_TEST_ALLOWED_HOST
    if (caps_writer::IsHostBlocked()) return 3;
#else
    if (!caps_writer::IsHostBlocked()) return 3;
#endif
    const HMODULE module = LoadLibraryW(argv[1]);
    if (!module) return 4;
    using GetClass = HRESULT(STDAPICALLTYPE*)(REFCLSID, REFIID, void**);
    const auto get_class = reinterpret_cast<GetClass>(
        GetProcAddress(module, "DllGetClassObject"));
    if (!get_class) return 5;
    const CLSID clsid = {0xb635f2d7, 0x83a5, 0x462d,
        {0xa3, 0xce, 0xda, 0x82, 0x84, 0xb4, 0x9d, 0x93}};
    void* object = reinterpret_cast<void*>(1);
    const HRESULT result = get_class(clsid, IID_IClassFactory, &object);
#ifdef CAPSW_TEST_ALLOWED_HOST
    if (FAILED(result) || object == nullptr) return 6;
    auto* factory = static_cast<IClassFactory*>(object);
    IUnknown* service = nullptr;
    if (FAILED(factory->CreateInstance(nullptr, IID_IUnknown,
            reinterpret_cast<void**>(&service))) || !service) return 7;
    service->Release();
    factory->Release();
    using CanUnload = HRESULT(STDAPICALLTYPE*)();
    const auto can_unload = reinterpret_cast<CanUnload>(
        GetProcAddress(module, "DllCanUnloadNow"));
    // Exercises diagnostic sink Close(), including its std::mutex lock.
    if (!can_unload || can_unload() != S_OK) return 8;
#else
    if (result != CLASS_E_CLASSNOTAVAILABLE || object != nullptr) return 6;
#endif
    FreeLibrary(module);
    if (runtime) FreeLibrary(runtime);
    std::puts("Host policy and runtime compatibility checks passed");
    return 0;
}
