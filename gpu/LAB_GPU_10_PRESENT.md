# Lab GPU-10: Present, the display, and the frame loop

**Goal:** the title presents its frames, and they appear in a window through a host swap chain, frame after frame. On the way, the title asks about the display it's presenting to, and makes its own window.

**Time:** 1 day.

**You'll touch:** `src/HLE/D3D12X.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 09 is done: the title records and submits whole frames, and stops at queue slot 32.

---

## Part 0: How a console title presents

On PC, a title owns a swap chain: it renders into the swap chain's back buffer and calls `Present`. The console has no swap chain object. A title renders into **its own** texture and hands that texture to the queue:

```
PresentX(plane count, planes, parameters)
```

A **plane** is one layer of the picture: the game's 3D view, and optionally overlay planes composited on top (a 4K HUD over a lower-resolution 3D view, say). Each plane names the resource to show and the frame's **token**, the number lab 02's frame clock handed out at the frame's origin. The system scans out the texture at the next vertical blank.

So present has two halves: getting the texture's pixels onto a host swap chain, and showing that swap chain in a window.

---

## Part 1: PresentX

The first fields of a plane, as the title fills them (72 bytes in all):

```cpp
// The first entries of a plane the title presents (72 bytes in all).
struct Plane {
  uint64_t token;
  uint32_t count;
  void *const *resources;
};

// Queue slot 32: PresentX(plane count, planes, parameters). The first
// plane's resource is shown; overlay planes come later.
static HRESULT STDMETHODCALLTYPE QueuePresentX(void *, UINT planes, const Plane *plane, const void *) {
  uint64_t frame = ++framesPresented;
  bool shown = false;
  if(planes && plane && plane->count && plane->resources && plane->resources[0] &&
     strcmp(ClassOf(plane->resources[0])->name, "ID3D12Resource") == 0) {
    Resource *r = (Resource *)plane->resources[0];
    if(r->host) shown = ShowTexture(r->host);
  }
  if(frame == 1 || frame % 60 == 0) {
    fprintf(stderr,
            "[frame] %llu presented (%s); since the last line: %llu draws, %llu dispatches, %llu copies skipped; "
            "%llu pipelines so far\n",
            (unsigned long long)frame, shown ? "shown" : "not shown", (unsigned long long)skippedDraws.exchange(0),
            (unsigned long long)skippedDispatches.exchange(0), (unsigned long long)skippedCopies.exchange(0),
            (unsigned long long)pipelinesAccepted.load());
  }
  return S_OK;
}
```

Only the first plane's first resource is shown, and only if it's one of ours (lab 03's `Resource`, with a host texture). Overlay planes come later; this title presents one plane.

Every frame counts; every 60th prints the frame line, which carries lab 09's counts and lab 07's pipeline total:

```
[frame] 60 presented (shown); since the last line: 178 draws, 0 dispatches, 0 copies skipped; 50563 pipelines so far
```

"Shown" means the frame reached the window. The counts are what's waiting for shaders.

---

## Part 2: A swap chain the size of the frame

```cpp
// The swap chain is the size and format of what the title presents: a
// plain copy fills it, and DXGI stretches it to the window.
static IDXGISwapChain3 *swapChain;
static UINT chainWidth, chainHeight;
static DXGI_FORMAT chainFormat;
static ID3D12CommandAllocator *presentAllocator;
static ID3D12GraphicsCommandList *presentList;
static std::atomic<uint64_t> framesPresented;

static DXGI_FORMAT ChainFormat(DXGI_FORMAT f) {
  switch(f) {
  case DXGI_FORMAT_R8G8B8A8_UNORM: case DXGI_FORMAT_R8G8B8A8_UNORM_SRGB: case DXGI_FORMAT_R8G8B8A8_TYPELESS:
    return DXGI_FORMAT_R8G8B8A8_UNORM;
  case DXGI_FORMAT_B8G8R8A8_UNORM: case DXGI_FORMAT_B8G8R8A8_UNORM_SRGB: case DXGI_FORMAT_B8G8R8A8_TYPELESS:
    return DXGI_FORMAT_B8G8R8A8_UNORM;
  case DXGI_FORMAT_R10G10B10A2_UNORM: case DXGI_FORMAT_R10G10B10A2_TYPELESS: return DXGI_FORMAT_R10G10B10A2_UNORM;
  case DXGI_FORMAT_R16G16B16A16_FLOAT: case DXGI_FORMAT_R16G16B16A16_TYPELESS: return DXGI_FORMAT_R16G16B16A16_FLOAT;
  default: return DXGI_FORMAT_UNKNOWN;
  }
}

static bool ShowTexture(ID3D12Resource *texture) {
  D3D12_RESOURCE_DESC d = texture->GetDesc();
  DXGI_FORMAT format = ChainFormat(d.Format);
  if(format == DXGI_FORMAT_UNKNOWN || d.Dimension != D3D12_RESOURCE_DIMENSION_TEXTURE2D) {
    static std::atomic<bool> said;
    if(!said.exchange(true)) fprintf(stderr, "[d3d12x] PresentX: format %d can't be shown yet\n", d.Format);
    return false;
  }
  if(!window && titleWindow) {
    window = titleWindow;
    HostDevice()->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&presentAllocator));
    HostDevice()->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, presentAllocator, nullptr,
                                    IID_PPV_ARGS(&presentList));
    presentList->Close();
  }
  if(!window) {
    HANDLE ready = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    CloseHandle(CreateThread(nullptr, 0, WindowThread, ready, 0, nullptr));
    WaitForSingleObject(ready, INFINITE);
    CloseHandle(ready);
    HostDevice()->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&presentAllocator));
    HostDevice()->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, presentAllocator, nullptr,
                                    IID_PPV_ARGS(&presentList));
    presentList->Close();
  }
  if(!swapChain || chainWidth != d.Width || chainHeight != d.Height || chainFormat != format) {
    if(swapChain) swapChain->Release();
    swapChain = nullptr;
    IDXGIFactory4 *factory = nullptr;
    CreateDXGIFactory2(0, IID_PPV_ARGS(&factory));
    DXGI_SWAP_CHAIN_DESC1 sc = {};
    sc.Width = UINT(d.Width);
    sc.Height = d.Height;
    sc.Format = format;
    sc.SampleDesc.Count = 1;
    sc.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    sc.BufferCount = 2;
    sc.Scaling = DXGI_SCALING_STRETCH;
    sc.SwapEffect = DXGI_SWAP_EFFECT_FLIP_DISCARD;
    IDXGISwapChain1 *one = nullptr;
    HRESULT hr = factory->CreateSwapChainForHwnd(Gpu::queue, window, &sc, nullptr, nullptr, &one);
    factory->Release();
    if(FAILED(hr)) {
      fprintf(stderr, "[fail] swap chain (%ux%u, format %d) -> 0x%08lx\n", sc.Width, sc.Height, format, hr);
      return false;
    }
    one->QueryInterface(IID_PPV_ARGS(&swapChain));
    one->Release();
    chainWidth = UINT(d.Width);
    chainHeight = d.Height;
    chainFormat = format;
    fprintf(stderr, "[d3d12x] swap chain %ux%u, format %d\n", chainWidth, chainHeight, format);
  }
  ID3D12Resource *back = nullptr;
  swapChain->GetBuffer(swapChain->GetCurrentBackBufferIndex(), IID_PPV_ARGS(&back));
  presentAllocator->Reset();
  presentList->Reset(presentAllocator, nullptr);
  D3D12_RESOURCE_BARRIER b[2] = {};
  b[0].Type = b[1].Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
  b[0].Transition = {texture, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_COMMON,
                     D3D12_RESOURCE_STATE_COPY_SOURCE};
  b[1].Transition = {back, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, D3D12_RESOURCE_STATE_PRESENT,
                     D3D12_RESOURCE_STATE_COPY_DEST};
  presentList->ResourceBarrier(2, b);
  D3D12_TEXTURE_COPY_LOCATION to = {back, D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX, {}};
  D3D12_TEXTURE_COPY_LOCATION from = {texture, D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX, {}};
  presentList->CopyTextureRegion(&to, 0, 0, 0, &from, nullptr);
  std::swap(b[0].Transition.StateBefore, b[0].Transition.StateAfter);
  std::swap(b[1].Transition.StateBefore, b[1].Transition.StateAfter);
  presentList->ResourceBarrier(2, b);
  presentList->Close();
  ID3D12CommandList *lists[] = {presentList};
  Gpu::Wait(Gpu::Execute(lists, 1));
  back->Release();
  swapChain->Present(0, 0);
  return true;
}
```

The swap chain is **the size and format of what the title presents**, not of the window. A plain copy fills it, and DXGI stretches it to the window (`DXGI_SCALING_STRETCH`). The title presents a 3840×2160 texture: the swap chain is 4K, and the window shows it scaled.

`ChainFormat` maps the texture's format to one a flip swap chain can take: the sRGB and typeless variants to their plain `UNORM` form (the copy is bit-exact either way). Anything else (a format a swap chain can't show) logs once and skips the frame.

The copy is a host list of its own, submitted through `Gpu::Execute` and waited for, like every submission (lab 02). The texture goes `COMMON` → `COPY_SOURCE` → `COMMON` around the copy, as lab 09's clears do; the back buffer goes `PRESENT` → `COPY_DEST` → `PRESENT`. Then `Present(0, 0)`: no vsync, because the title paces itself with lab 02's frame clock.

The swap chain is created on **`Gpu::queue`**, the memory system's queue: every submission goes there (lab 02), so the copy and the title's work are in order on one queue.

---

## Part 3: The window is the title's

The title makes a window, as a PC title would: `CreateWindowExA`, with its class and title, and it pumps its own messages (`PeekMessageA`, `DispatchMessageA`). If present opened a window of its own as well, you'd see two, one of them empty. So remember the title's first top-level window, and present into it:

```cpp
// The window the title's frames are shown in: the title's own when it has
// made one (it pumps its messages itself), else ours, on a thread of its own
// that keeps its messages moving.
static HWND window;
static std::atomic<HWND> titleWindow;

// The title makes its window as on PC; its first top-level one is where we
// present.
static HWND WINAPI TitleCreateWindowExA(DWORD exStyle, const char *className, const char *name, DWORD style, int x,
                                       int y, int width, int height, HWND parent, HMENU menu, HINSTANCE instance,
                                       void *param) {
  HWND h = CreateWindowExA(exStyle, className, name, style, x, y, width, height, parent, menu, instance, param);
  HWND none = nullptr;
  if(h && !parent && titleWindow.compare_exchange_strong(none, h)) {
    fprintf(stderr, "[d3d12x] the title's window %p (%s): frames are shown there\n", (void *)h, name ? name : "-");
  }
  return h;
}

static LRESULT CALLBACK WindowProc(HWND h, UINT message, WPARAM w, LPARAM l) {
  if(message == WM_CLOSE) {
    TerminateProcess(GetCurrentProcess(), 0);
    return 0;
  }
  return DefWindowProcW(h, message, w, l);
}

static DWORD WINAPI WindowThread(void *ready) {
  WNDCLASSW c = {};
  c.lpfnWndProc = WindowProc;
  c.hInstance = GetModuleHandleW(nullptr);
  c.lpszClassName = L"Wolfhound";
  c.hCursor = LoadCursor(nullptr, IDC_ARROW);
  RegisterClassW(&c);
  RECT r = {0, 0, 1280, 720};
  AdjustWindowRect(&r, WS_OVERLAPPEDWINDOW, FALSE);
  window = CreateWindowW(L"Wolfhound", L"Wolfhound", WS_OVERLAPPEDWINDOW | WS_VISIBLE, CW_USEDEFAULT, CW_USEDEFAULT,
                         r.right - r.left, r.bottom - r.top, nullptr, nullptr, c.hInstance, nullptr);
  SetEvent((HANDLE)ready);
  MSG m;
  while(GetMessageW(&m, nullptr, 0, 0) > 0) {
    TranslateMessage(&m);
    DispatchMessageW(&m);
  }
  return 0;
}
```

Export it with the device's, under the import set the title uses:

```cpp
  {"ext-ms-win-rtcore-ntuser-window-ansi-l1-1-0.dll", "CreateWindowExA", (void *)&TitleCreateWindowExA},
```

Our own window remains for a title that never makes one: a window thread of its own that pumps its messages, closed by ending the process. (`ShowTexture` opens it on the first frame, if `titleWindow` is still null.)

---

## Part 4: Signal2X and the fence's address

Two more queue and fence calls come with present:

```cpp
static HRESULT STDMETHODCALLTYPE QueueSignal2X(void *q, Fence *fence, UINT64 value, const void *, const void *) {
  return QueueSignal((Queue *)q, fence, value);
}
```

Queue slot **34**, `Signal2X(fence, value, bottom-of-pipe sync, top-of-pipe sync)`, is a signal with the console's pipeline syncs attached. Our submissions have finished when they return, so it signals at once, like lab 02's `Signal`.

Fence slot 12, `FenceGpuAddress`, you wrote in lab 02; this is where the title starts using it, to let lists write fence values (lab 09).

```cpp
  queue.Table()[32] = (void *)&QueuePresentX;
  queue.Table()[34] = (void *)&QueueSignal2X;
```

---

## Part 5: The display

Run it, and the first frame is shown. A frame or two later the title stops in its render loop, on a null pointer, with this in the log:

```
[probe] ID3D12Device QueryInterface {54ec77fa-1377-44e6-8c32-88fd5f44c84c} -> E_NOINTERFACE
```

That's `IDXGIDevice`. The title asks the device for its DXGI side, to find **the display it presents to**: the adapter, its output, and the output's display modes. On the console there's one GPU with one output, and the display mode is set by the system.

The DXGI objects are four static objects, with method tables in the PC interfaces' order:

```cpp
// --- DXGI: one adapter with one output, reached from the device ------------

// The title asks the device for its DXGI device, and from there the adapter
// and the output, to learn the display's modes. Four static objects; their
// tables follow the PC interfaces' order.
struct Static {
  Object header;
  IUnknown *host;   // none
};

static constexpr IID dxgiDeviceIids[] = {
  {0x54ec77fa, 0x1377, 0x44e6, {0x8c, 0x32, 0x88, 0xfd, 0x5f, 0x44, 0xc8, 0x4c}},
  {0x77db970f, 0x6276, 0x48ba, {0xba, 0x28, 0x07, 0x01, 0x43, 0xb4, 0x39, 0x2c}},
  {0x05008617, 0xfbfd, 0x4051, {0xa7, 0x90, 0x14, 0x48, 0x84, 0xb4, 0xf6, 0xa9}},
};
static constexpr IID adapterIids[] = {
  {0x2411e7e1, 0x12ac, 0x4ccf, {0xbd, 0x14, 0x97, 0x98, 0xe8, 0x53, 0x4d, 0xc0}},
  {0x29038f61, 0x3839, 0x4626, {0x91, 0xfd, 0x08, 0x68, 0x79, 0x01, 0x1a, 0x05}},
  {0x0aa1ae0a, 0xfa0e, 0x4b84, {0x86, 0x44, 0xe0, 0x5f, 0xf8, 0xe5, 0xac, 0xb5}},
};
static constexpr IID factoryIids[] = {
  {0x7b7166ec, 0x21c7, 0x44ae, {0xb2, 0x1a, 0xc9, 0xae, 0x32, 0x1a, 0xe3, 0x69}},
  {0x770aae78, 0xf26f, 0x4dba, {0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87}},
  {0x50c83a1c, 0xe072, 0x4c48, {0x87, 0xb0, 0x36, 0x30, 0xfa, 0x36, 0xa6, 0xd0}},
};
static constexpr IID outputIid = {0xae02eedb, 0xc735, 0x4690, {0x8d, 0x52, 0x5a, 0x8d, 0xc2, 0x02, 0x13, 0xaa}};

static Class dxgiDevice{"IDXGIDevice", dxgiDeviceIids[0], {dxgiDeviceIids[1], dxgiDeviceIids[2]}, 0,
                        offsetof(Static, host), sizeof(Static), Kept, {}};
static Class dxgiAdapter{"IDXGIAdapter", adapterIids[0], {adapterIids[1], adapterIids[2]}, 0,
                         offsetof(Static, host), sizeof(Static), Kept, {}};
static Class dxgiFactory{"IDXGIFactory", factoryIids[0], {factoryIids[1], factoryIids[2]}, 0,
                         offsetof(Static, host), sizeof(Static), Kept, {}};
static Class dxgiOutput{"IDXGIOutput", outputIid, {}, 0, offsetof(Static, host), sizeof(Static), Kept, {}};
static Static theDxgiDevice, theAdapter, theFactory, theOutput;

static HRESULT Hand(Static &o, void **out) {
  InterlockedIncrement(&o.header.refs);
  *out = &o;
  return S_OK;
}

static bool In(REFIID riid, const IID *iids, size_t n) {
  for(size_t i = 0; i < n; i++) if(riid == iids[i]) return true;
  return false;
}

// Slot 6 (GetParent) of each: the device's parent is the adapter, the
// adapter's the factory, the output's the adapter.
static HRESULT STDMETHODCALLTYPE DxgiDeviceParent(void *, REFIID riid, void **out) {
  if(!In(riid, adapterIids, 3)) return E_NOINTERFACE;
  return Hand(theAdapter, out);
}
static HRESULT STDMETHODCALLTYPE DxgiGetAdapter(void *, void **out) { return Hand(theAdapter, out); }
static HRESULT STDMETHODCALLTYPE AdapterParent(void *, REFIID riid, void **out) {
  if(!In(riid, factoryIids, 3)) return E_NOINTERFACE;
  return Hand(theFactory, out);
}
static HRESULT STDMETHODCALLTYPE OutputParent(void *, REFIID riid, void **out) {
  if(!In(riid, adapterIids, 3)) return E_NOINTERFACE;
  return Hand(theAdapter, out);
}

// Adapter slot 7, EnumOutputs(index, out): the one output. Factory slots 7
// and 12, EnumAdapters(1): the one adapter.
static HRESULT STDMETHODCALLTYPE EnumOutputs(void *, UINT index, void **out) {
  if(index) return DXGI_ERROR_NOT_FOUND;
  return Hand(theOutput, out);
}
static HRESULT STDMETHODCALLTYPE EnumAdapters(void *, UINT index, void **out) {
  if(index) return DXGI_ERROR_NOT_FOUND;
  return Hand(theAdapter, out);
}

// Adapter slot 8, GetDesc: an AMD GPU with the console's memory split
// (10 GiB GPU-optimal, 3.5 GiB standard, as on Series X).
static HRESULT STDMETHODCALLTYPE AdapterDesc(void *, DXGI_ADAPTER_DESC *out) {
  if(!out) return E_INVALIDARG;
  *out = {};
  wcscpy_s(out->Description, L"Wolfhound console GPU");
  out->VendorId = 0x1002;
  out->DedicatedVideoMemory = SIZE_T(10) << 30;
  out->SharedSystemMemory = SIZE_T(7) << 29;
  out->AdapterLuid = {1, 0};
  return S_OK;
}

// Output slot 21: GetDisplayModeList(format, flags, count, modes): one
// mode, the console's 4K display at 60 Hz, progressive.
struct ConsoleMode {
  UINT width, height, refresh[2], format, scanlines, scaling, flags;
};
static_assert(sizeof(ConsoleMode) == 32, "the console's mode record");

static HRESULT STDMETHODCALLTYPE DisplayModes(void *, UINT, UINT, UINT *count, ConsoleMode *modes) {
  if(!count) return E_INVALIDARG;
  if(!modes) {
    *count = 1;
    return S_OK;
  }
  if(*count < 1) return DXGI_ERROR_MORE_DATA;
  *count = 1;
  modes[0] = {3840, 2160, {60, 1}, 0, 1, 0, 0};
  return S_OK;
}

// The device answers for the DXGI device, and the DXGI device for the device.
static HRESULT DxgiQuery(Object *self, REFIID riid, void **out) {
  const Class *c = ClassOf(self);
  if(c == &device && In(riid, dxgiDeviceIids, 3)) return Hand(theDxgiDevice, out);
  if(c == &dxgiDevice && ClassFor(riid) == &device) return QueryInterface(&theDevice.header, riid, out);
  return E_NOINTERFACE;
}
```

What each answers:

| Object | Slot | Method | Answer |
|---|---|---|---|
| DXGI device | 6 | `GetParent` | the adapter |
| | 7 | `GetAdapter` | the adapter |
| adapter | 6 | `GetParent` | the factory |
| | 7 | `EnumOutputs` | output 0, then `NOT_FOUND` |
| | 8 | `GetDesc` | an AMD GPU (`0x1002`) with the console's memory split |
| factory | 7, 12 | `EnumAdapters`, `EnumAdapters1` | adapter 0, then `NOT_FOUND` |
| output | 6 | `GetParent` | the adapter |
| | 21 | display modes | one: 3840×2160 at 60 Hz, progressive |

The output's mode record is the console's, 32 bytes: size, refresh rate as a fraction, format, scanline order, scaling, flags. The two-call pattern is the usual one: with a null array the title gets the count, then it calls again with room.

`QueryInterface` asks `DxgiQuery` first, so the device answers for the DXGI device and the DXGI device for the device:

```cpp
static HRESULT DxgiQuery(Object *self, REFIID riid, void **out);

static HRESULT STDMETHODCALLTYPE QueryInterface(Object *self, REFIID riid, void **out) {
  const Class *c = ClassOf(self);
  if(HRESULT hr = DxgiQuery(self, riid, out); hr != E_NOINTERFACE) return hr;
  // ... lab 02's QueryInterface, unchanged ...
```

and `BuildAll` builds their tables:

```cpp
  Build(dxgiDevice, nullptr, {});
  dxgiDevice.Table()[6] = (void *)&DxgiDeviceParent;
  dxgiDevice.Table()[7] = (void *)&DxgiGetAdapter;
  Build(dxgiAdapter, nullptr, {});
  dxgiAdapter.Table()[6] = (void *)&AdapterParent;
  dxgiAdapter.Table()[7] = (void *)&EnumOutputs;
  dxgiAdapter.Table()[8] = (void *)&AdapterDesc;
  Build(dxgiFactory, nullptr, {});
  dxgiFactory.Table()[7] = (void *)&EnumAdapters;
  dxgiFactory.Table()[12] = (void *)&EnumAdapters;
  Build(dxgiOutput, nullptr, {});
  dxgiOutput.Table()[6] = (void *)&OutputParent;
  dxgiOutput.Table()[21] = (void *)&DisplayModes;
  for(auto [c, o] : {std::pair{&dxgiDevice, &theDxgiDevice}, {&dxgiAdapter, &theAdapter}, {&dxgiFactory, &theFactory},
                     {&dxgiOutput, &theOutput}}) {
    for(int i : {3, 4, 5}) c->Table()[i] = (void *)&Ignored;
    c->Table()[0] = (void *)&QueryInterface;
    c->Table()[1] = (void *)&AddRef;
    c->Table()[2] = (void *)&Release;
    o->header.vtable = c->Table();
    o->header.refs = 1;
  }
```

> **Not the cause.** With DXGI answering, the title finds its output and carries on further; it still stops a frame or two later. That stop is in its shader programs, not the display, and the next lab tracks it down. Keep DXGI: the title needs the display either way.

---

## Part 6: Tests

```cpp
// GPU lab 10: present, the display, the frame loop.
TEST_CLASS(LabGpu10Present) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  static void *Device() {
    using Create = HRESULT(WINAPI *)(void *, const void *, REFIID, void **);
    auto create = (Create)HLE::HleFind("d3d12_xs.dll", "D3D12XboxCreateDevice");
    void *device = nullptr;
    Assert::AreEqual(S_OK, create(nullptr, nullptr, __uuidof(ID3D12Device11), &device));
    return device;
  }

  static void Release(void *object) { Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(object, 2)(object); }

  static constexpr IID dxgiDevice = {0x54ec77fa, 0x1377, 0x44e6, {0x8c, 0x32, 0x88, 0xfd, 0x5f, 0x44, 0xc8, 0x4c}};

 public:
  TEST_METHOD(TheDeviceHasADisplay) {
    void *device = Device();
    using Query = HRESULT(STDMETHODCALLTYPE *)(void *, REFIID, void **);
    void *dxgi = nullptr;
    Assert::AreEqual(S_OK, Slot<Query>(device, 0)(device, dxgiDevice, &dxgi));
    using GetAdapter = HRESULT(STDMETHODCALLTYPE *)(void *, void **);
    void *adapter = nullptr;
    Assert::AreEqual(S_OK, Slot<GetAdapter>(dxgi, 7)(dxgi, &adapter));
    using EnumOutputs = HRESULT(STDMETHODCALLTYPE *)(void *, UINT, void **);
    void *output = nullptr;
    Assert::AreEqual(S_OK, Slot<EnumOutputs>(adapter, 7)(adapter, 0, &output));
    void *none = nullptr;
    Assert::AreEqual(DXGI_ERROR_NOT_FOUND, Slot<EnumOutputs>(adapter, 7)(adapter, 1, &none));
    DXGI_ADAPTER_DESC desc = {};
    using Desc = HRESULT(STDMETHODCALLTYPE *)(void *, DXGI_ADAPTER_DESC *);
    Assert::AreEqual(S_OK, Slot<Desc>(adapter, 8)(adapter, &desc));
    Assert::AreEqual(0x1002u, desc.VendorId);
    Release(output);
    Release(adapter);
    Release(dxgi);
    Release(device);
  }

  TEST_METHOD(OneModeAt60Hz) {
    void *device = Device();
    using Query = HRESULT(STDMETHODCALLTYPE *)(void *, REFIID, void **);
    void *dxgi = nullptr, *adapter = nullptr, *output = nullptr;
    Slot<Query>(device, 0)(device, dxgiDevice, &dxgi);
    Slot<HRESULT(STDMETHODCALLTYPE *)(void *, void **)>(dxgi, 7)(dxgi, &adapter);
    Slot<HRESULT(STDMETHODCALLTYPE *)(void *, UINT, void **)>(adapter, 7)(adapter, 0, &output);
    using Modes = HRESULT(STDMETHODCALLTYPE *)(void *, UINT, UINT, UINT *, void *);
    UINT count = 0;
    Assert::AreEqual(S_OK, Slot<Modes>(output, 21)(output, 0, 0, &count, nullptr));
    Assert::AreEqual(1u, count);
    UINT mode[8] = {};
    Assert::AreEqual(S_OK, Slot<Modes>(output, 21)(output, 0, 0, &count, mode));
    Assert::AreEqual(3840u, mode[0]);
    Assert::AreEqual(2160u, mode[1]);
    Assert::AreEqual(60u, mode[2] / mode[3]);
    Release(output);
    Release(adapter);
    Release(dxgi);
    Release(device);
  }

  TEST_METHOD(TheDXGIDeviceAnswersForTheDevice) {
    void *device = Device();
    using Query = HRESULT(STDMETHODCALLTYPE *)(void *, REFIID, void **);
    void *dxgi = nullptr, *back = nullptr;
    Slot<Query>(device, 0)(device, dxgiDevice, &dxgi);
    Assert::AreEqual(S_OK, Slot<Query>(dxgi, 0)(dxgi, __uuidof(ID3D12Device), &back));
    Assert::IsTrue(back == device);
    Release(back);
    Release(dxgi);
    Release(device);
  }
};
```

Add `#include <dxgi.h>` to `GpuTests.cpp`, for the adapter's description and the error codes.

Present itself isn't tested here: it opens a window and a swap chain, which a test run shouldn't. Run the title for that.

---

## Exercises

**10.1** The swap chain is 3840×2160, and the window is 1280×720. Why not make the swap chain the window's size and scale in the copy?

**10.2** `ShowTexture` waits for its copy before `Present`. What would you see if it didn't, given that the title's next frame clears the same texture?

**10.3** The title creates a second top-level window later (a dialog, say). Where are frames shown?

---

## Done when

- [ ] `PresentX` copies the first plane's texture into a swap chain of its size, and presents it;
- [ ] frames show in the title's own window, and a frame line prints every 60 frames;
- [ ] the device answers for DXGI: one adapter, one output, one 4K mode at 60 Hz;
- [ ] the title shows a frame or two, then stops in its render loop (the next lab's hunt);
- [ ] all `LabGpu10` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 10.1</summary>

A copy can't scale: `CopyTextureRegion` copies texels one for one. Scaling would take a draw with a shader, which is more machinery than present needs. A swap chain of the texture's size makes the copy exact, and DXGI's own scaling stretches it to the window for free. It also means a window resize needs nothing from us.
</details>

<details>
<summary>Exercise 10.2</summary>

Usually nothing wrong, sometimes torn or cleared frames: the copy and the title's next frame both go to `Gpu::queue` in order, so the queue alone keeps them ordered. But without the wait, the title's CPU could reuse resources the copy still reads, and the frame line's "shown" would mean "queued". The wait keeps "presented" meaning what it says, at the cost of overlap, the same trade as lab 02's submissions.
</details>

<details>
<summary>Exercise 10.3</summary>

In the first one. `titleWindow` is set once, by the first top-level window the title creates (`compare_exchange_strong` against null), and later windows never replace it. For this title the first top-level window is its main one.
</details>
