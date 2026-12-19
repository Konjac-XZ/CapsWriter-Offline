#include <windows.h>
#include <msctf.h>
#include <cstdio>
#include <cwchar>

// Exercise the same COM interface as MSCTF without activating a desktop profile.
int wmain(int argc, wchar_t** argv) {
    CLSID clsid{};
    if (argc != 3 || FAILED(CLSIDFromString(argv[1], &clsid))) {
        return 2;
    }
    HRESULT hr = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    if (FAILED(hr)) {
        std::fwprintf(stderr, L"CoInitializeEx failed: 0x%08lX\n", hr);
        return 1;
    }
    ITfTextInputProcessor* service = nullptr;
    hr = CoCreateInstance(clsid, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&service));
    bool matched = false;
    if (FAILED(hr)) {
        std::fwprintf(stderr, L"CoCreateInstance(ITfTextInputProcessor) failed: 0x%08lX\n", hr);
    } else {
        matched = GetModuleHandleW(argv[2]) != nullptr;
        if (!matched) {
            std::fwprintf(stderr, L"Expected TIP module not loaded: %ls\n", argv[2]);
        }
        service->Release();
    }
    CoUninitialize();
    return matched ? 0 : 1;
}
