# Lab GPU-07: Root signatures, pipelines and the device's answers

**Goal:** the title builds the objects that describe how its shaders run (root signatures, tens of thousands of pipelines, query heaps, command signatures), registers its page pools, and asks the device what the GPU can do. None of the shaders run yet: this lab makes every one of those objects **exist**, correctly enough for the title's own code to use, and answers the device's questions as the console's GPU would.

**Time:** 1 day.

**You'll touch:** `src/HLE/D3D12X.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 06 is done: the title lays out its textures through XG and stops at root signatures and pipelines.

---

## Part 0: Accept now, run later

This milestone ends with the title presenting frames. It doesn't need its shaders to run for that: it needs its pipeline objects to **exist**, because its own rendering code keeps them, binds them, and copies data out of them. Running shaders means translating the console's shader code for the host, which is the next milestone's work.

So the rule for this lab: **make every object the title asks for, keep what a later translation will need, and refuse nothing the title can't do without.** Draws that would use these objects are counted and skipped (lab 09).

One kind of object can't wait, because the title reads it straight away: the **root signature**. And one question can't be answered with a shrug: the device's **feature support**, which decides the code paths the title takes for everything else.

---

## Part 1: Root signatures

A root signature describes the shader-visible slots (constants, descriptor tables, buffer addresses) that draws bind. The title creates them from serialized blobs, and serializes some of its own descriptions first, through D3D12's serializer.

### The serializer

`d3d12_xs.dll` exports `D3D12SerializeVersionedRootSignature`. The description is the desktop's, so the host's own serializer can do the work, with one exception: the console adds its own **flags**, from bit 24 up, which the host rejects:

```cpp
// The host's own serializer: the description is the desktop's, and the blob
// it returns is an ordinary COM object the title can use as it is.
static HRESULT WINAPI D3D12SerializeVersionedRootSignature(const D3D12_VERSIONED_ROOT_SIGNATURE_DESC *desc,
                                                           ID3DBlob **blob, ID3DBlob **error) {
  // The console's own flags (bit 24 and up) mean nothing to the host. Every
  // version's description starts with the same fields, flags among them.
  D3D12_VERSIONED_ROOT_SIGNATURE_DESC copy = *desc;
  copy.Desc_1_0.Flags = D3D12_ROOT_SIGNATURE_FLAGS(copy.Desc_1_0.Flags & 0x00FFFFFF);
  ID3DBlob *errors = nullptr;
  HRESULT hr = ::D3D12SerializeVersionedRootSignature(&copy, blob, &errors);
  if(FAILED(hr)) {
    fprintf(stderr, "[fail] D3D12SerializeVersionedRootSignature -> 0x%08lx: %s\n", hr,
            errors ? (const char *)errors->GetBufferPointer() : "");
  }
  if(error) *error = errors;
  else if(errors) errors->Release();
  return hr;
}
```

The blob it returns is an ordinary COM object (`ID3DBlob`): the title calls `GetBufferPointer` and `GetBufferSize` through its slots, which are IUnknown's plus two, the same everywhere. It can be handed to the title as it is.

### The object

```cpp
// --- root signatures ------------------------------------------------------

struct RootSignature {
  Object header;
  ID3D12RootSignature *host;        // +0x10: ours; null if the host refused the blob
  std::vector<uint8_t> *blob;       // the serialized form, for translating pipelines
};

static void RootSignatureDestroy(void *o) {
  RootSignature *r = (RootSignature *)o;
  if(r->host) r->host->Release();
  delete r->blob;
  ::operator delete(o);
}
```

```cpp
// Device slot 16: CreateRootSignature(node mask, blob, size, riid, out).
static HRESULT STDMETHODCALLTYPE CreateRootSignature(void *, UINT, const void *blob, SIZE_T size, REFIID riid,
                                                     void **out) {
  if(out) *out = nullptr;
  if(!blob || !size) return E_INVALIDARG;
  if(ClassFor(riid) != &rootSignature) return E_NOINTERFACE;
  RootSignature *r = (RootSignature *)New(rootSignature);
  r->blob = new std::vector<uint8_t>((const uint8_t *)blob, (const uint8_t *)blob + size);
  HRESULT hr = HostDevice()->CreateRootSignature(0, blob, size, IID_PPV_ARGS(&r->host));
  if(FAILED(hr)) fprintf(stderr, "[fail] host CreateRootSignature (%zu bytes) -> 0x%08lx\n", size, hr);
  *out = r;
  return S_OK;
}
```

A root signature keeps its **blob**: translating a pipeline later needs it. It also tries to make the host root signature, which works for blobs the host's serializer made. Blobs the title compiled into its shaders may carry console-only parts the host refuses: those get a log line and no host object, and the title still gets its object.

> **The root signature is in the shader.** On the console, as on PC, a shader can carry its root signature in its container (a `RTS0` part, or the console's private one). The title reads blobs out of its shader containers and creates root signatures from them, and it parses those containers itself before it does. If its shaders are wrong in memory, this is where it fails. The last lab of this milestone tracks such a failure down.

---

## Part 2: Pipelines, accepted

```cpp
// --- pipelines -------------------------------------------------------------

// Pipelines are accepted, not run: the title's own state code needs the
// objects, and its draws are skipped until shaders are translated. The 32
// bytes after the header are the packet the title copies into its lists
// inline; they stay zero.
struct Pipeline {
  Object header;
  uint32_t packet[8];               // +0x10
  IUnknown *host;                   // none yet
  uint32_t kind;                    // 0 graphics, 1 compute
};
static_assert(offsetof(Pipeline, packet) == 0x10, "the title copies the packet");

static std::atomic<uint64_t> pipelinesAccepted;
```

The 32 bytes after the header are a **packet** the title copies into its command lists when it binds the pipeline, with inline code (lab 02's put pointer is zero, so the copy is never used, but the bytes are read). They stay zero.

```cpp
static HRESULT NewPipeline(uint32_t kind, REFIID riid, void **out) {
  if(out) *out = nullptr;
  if(ClassFor(riid) != &pipeline) return E_NOINTERFACE;
  Pipeline *p = (Pipeline *)New(pipeline);
  p->kind = kind;
  *out = p;
  uint64_t n = ++pipelinesAccepted;
  if(n == 1 || n % 1000 == 0) fprintf(stderr, "[d3d12x] %llu pipelines accepted (not run: no shaders yet)\n",
                                      (unsigned long long)n);
  return S_OK;
}

// Device slots 10 and 11: Create{Graphics,Compute}PipelineState(desc, riid, out).
static HRESULT STDMETHODCALLTYPE CreateGraphicsPipeline(void *, const void *, REFIID riid, void **out) {
  return NewPipeline(0, riid, out);
}
static HRESULT STDMETHODCALLTYPE CreateComputePipeline(void *, const void *, REFIID riid, void **out) {
  return NewPipeline(1, riid, out);
}
// Device slot 62: CreateComputePipelineX(desc, extension count, extensions, riid, out).
static HRESULT STDMETHODCALLTYPE CreateComputePipelineX(void *, const void *, UINT, const void *, REFIID riid,
                                                        void **out) {
  return NewPipeline(1, riid, out);
}
// Device slots 57 and 67 are the title's fast path into its precompiled
// pipeline library. They stay refused: the title then falls back to a
// creation method above.
// Device slot 86: CreatePipelineState(stream desc, riid, out).
static HRESULT STDMETHODCALLTYPE CreatePipelineStream(void *, const void *, REFIID riid, void **out) {
  return NewPipeline(0, riid, out);
}
```

Four slots create pipelines:

| Slot | Call |
|---|---|
| 10 | `CreateGraphicsPipelineState(desc, riid, out)` |
| 11 | `CreateComputePipelineState(desc, riid, out)` |
| 62 | the console's compute creation: `(desc, extension count, extensions, riid, out)` |
| 86 | `CreatePipelineState(stream desc, riid, out)`, the stream form |

And two that stay **refused**, 57 and 67: they create pipelines from the title's library of precompiled pipelines. That's the title's fast path. When it's refused, the title falls back to compiling the pipeline from its description through one of the four above. Accepting them would need the library's format; refusing costs only time at start-up.

The count goes into the frame line of lab 10. It climbs past 50,000: the title creates its pipelines as it meets new materials.

---

## Part 3: The device's answers

### Why not forward

Lab 01 forwarded `CheckFeatureSupport` (slot 13) to the host. The host is a PC GPU, and the title is a console title: it picks code paths by these answers, expecting the **console's** answers. A PC GPU might say "tiled resources tier 2", "no 64 KiB swizzle", or support a format the console doesn't, and the title would take a path it was never tested on.

There's a sharper problem too: the console's options record is **one field longer** than the PC's. Forwarding with the console's size gets `E_INVALIDARG` from the host, and the title stops.

### The console's answers

```cpp
// Device slot 13: CheckFeatureSupport(feature, data, size), answered as the
// console's GPU (RDNA2) would, not the PC's: the title picks its paths by
// these, and the console's options record is one field longer than PC's.
static const uint32_t consoleOptions[16] = {
  1,  // double-precision shader operations
  1,  // output-merger logic operations
  2,  // minimum precision: 16-bit
  3,  // tiled resources tier
  3,  // resource binding tier
  1,  // stencil reference from pixel shaders
  1,  // typed UAV loads of more formats
  1,  // rasterizer-ordered views
  3,  // conservative rasterization tier
  40, // GPU address bits per resource
  0,  // 64 KiB standard swizzle
  0,  // the console's own field
  0,  // cross-node sharing tier
  0,  // cross-adapter row-major textures
  1,  // viewport and render target index from any stage
  2,  // resource heap tier
};

static HRESULT STDMETHODCALLTYPE CheckFeatureSupport(void *, UINT feature, void *data, UINT size) {
  if(!data) return E_INVALIDARG;
  switch(feature) {
  case 0:   // options
    if(size != sizeof consoleOptions) return E_INVALIDARG;
    memcpy(data, consoleOptions, sizeof consoleOptions);
    return S_OK;
  case 1: { // architecture: one node, not tile-based, unified, cache-coherent
    if(size != 16) return E_INVALIDARG;
    uint32_t *a = (uint32_t *)data;
    if(a[0] != 0) return E_INVALIDARG;
    a[1] = 0;
    a[2] = 1;
    a[3] = 1;
    return S_OK;
  }
  case 2: { // feature levels: the highest asked for, up to 12_2
    struct Levels { UINT count; const UINT *requested; UINT highest; } *q = (Levels *)data;
    if(size != sizeof(Levels) || !q->requested) return E_INVALIDARG;
    UINT best = 0;
    for(UINT i = 0; i < q->count; i++) {
      if(q->requested[i] <= 0xc200 && q->requested[i] > best) best = q->requested[i];
    }
    if(!best) return DXGI_ERROR_UNSUPPORTED;
    q->highest = best;
    return S_OK;
  }
  case 3: { // format support: every use of every format
    if(size != 12) return E_INVALIDARG;
    uint32_t *q = (uint32_t *)data;
    q[1] = 0x7fffffff;
    q[2] = 0xffff;
    return S_OK;
  }
  case 4: { // multisample quality levels: one, for the counts the hardware has
    if(size != 16) return E_INVALIDARG;
    uint32_t *q = (uint32_t *)data;
    q[3] = q[1] == 1 || q[1] == 2 || q[1] == 4 || q[1] == 8;
    return S_OK;
  }
  default: {
    static std::atomic<int> said;
    if(said++ < 8) fprintf(stderr, "[d3d12x] CheckFeatureSupport(%u): not answered\n", feature);
    return E_NOTIMPL;
  }
  }
}
```

The options are the console GPU's (RDNA2): 16-bit minimum precision, tier 3 tiled resources and binding, rasterizer-ordered views, 40 address bits. Architecture says one node, unified memory, cache-coherent: the console's memory is one memory, which is exactly what the title assumes elsewhere. Feature levels go up to 12_2. Every format supports everything, and the multisample counts the hardware has (1, 2, 4, 8) have one quality level.

Anything else is logged and refused: the log says which feature the title asked, so you can answer it when it matters.

---

## Part 4: Query heaps and command signatures

```cpp
// --- query heaps and command signatures -----------------------------------

struct QueryHeap {
  Object header;
  D3D12_QUERY_HEAP_DESC desc;       // +0x10
  ID3D12QueryHeap *host;            // ours
};

// A command signature: what each record of an ExecuteIndirect holds.
struct CommandSignature {
  Object header;
  uint32_t stride;                  // +0x10
  uint32_t pad;
  IUnknown *host;                   // none yet
  std::vector<D3D12_INDIRECT_ARGUMENT_DESC> *arguments;
};

static void CommandSignatureDestroy(void *o) {
  delete ((CommandSignature *)o)->arguments;
  ::operator delete(o);
}
```

```cpp
// Device slot 39: CreateQueryHeap(desc, riid, out): a host query heap of the
// same kind.
static HRESULT STDMETHODCALLTYPE CreateQueryHeap(void *, const D3D12_QUERY_HEAP_DESC *desc, REFIID riid,
                                                 void **out) {
  if(out) *out = nullptr;
  if(!desc) return E_INVALIDARG;
  if(ClassFor(riid) != &queryHeap) return E_NOINTERFACE;
  D3D12_QUERY_HEAP_DESC host = *desc;
  host.NodeMask = 0;
  ID3D12QueryHeap *made = nullptr;
  HRESULT hr = HostDevice()->CreateQueryHeap(&host, IID_PPV_ARGS(&made));
  if(FAILED(hr)) {
    fprintf(stderr, "[fail] CreateQueryHeap(type %d, count %u) -> 0x%08lx\n", desc->Type, desc->Count, hr);
    return hr;
  }
  QueryHeap *q = (QueryHeap *)New(queryHeap);
  q->desc = *desc;
  q->host = made;
  *out = q;
  return S_OK;
}

// Device slot 41: CreateCommandSignature(desc, root signature, riid, out).
// Its arguments are kept for ExecuteIndirect.
static HRESULT STDMETHODCALLTYPE CreateCommandSignature(void *, const D3D12_COMMAND_SIGNATURE_DESC *desc, void *,
                                                        REFIID riid, void **out) {
  if(out) *out = nullptr;
  if(!desc) return E_INVALIDARG;
  if(ClassFor(riid) != &commandSignature) return E_NOINTERFACE;
  CommandSignature *c = (CommandSignature *)New(commandSignature);
  c->stride = desc->ByteStride;
  c->arguments = new std::vector<D3D12_INDIRECT_ARGUMENT_DESC>(desc->pArgumentDescs,
                                                               desc->pArgumentDescs + desc->NumArgumentDescs);
  *out = c;
  return S_OK;
}
```

A query heap is a host query heap of the same kind: queries are GPU work, and the host GPU does them. A command signature describes what each record of an `ExecuteIndirect` holds; it keeps its arguments, for when indirect draws run.

---

## Part 5: Page pools

The title maps its own physical pages into **tiled resources** (resources whose memory is mapped page by page) from **page pools**: a range of 64 KiB pages it registers with the device.

```cpp
// Page pools: 64 KiB pages the title maps into tiled resources by page
// index. The memory is a region already (a 64 KiB-page reservation the title
// made); the device only names it. A handle is an index plus one.
static std::mutex poolLock;
static std::vector<std::pair<uint64_t, uint32_t>> pagePools;

// Device slot 74: RegisterPagePoolX(address, page count, handle out).
static HRESULT STDMETHODCALLTYPE RegisterPagePoolX(void *, UINT64 address, UINT pages, UINT64 *handle) {
  if(!handle || !pages || (address & 0xFFFF)) return E_INVALIDARG;
  std::lock_guard<std::mutex> hold(poolLock);
  pagePools.push_back({address, pages});
  *handle = pagePools.size();
  fprintf(stderr, "[d3d12x] RegisterPagePoolX(%p, %u pages) -> handle %llu\n", (void *)address, pages,
          (unsigned long long)*handle);
  return S_OK;
}

// Device slot 75: UnregisterPagePoolX(handle).
static HRESULT STDMETHODCALLTYPE UnregisterPagePoolX(void *, UINT64 handle) {
  std::lock_guard<std::mutex> hold(poolLock);
  if(!handle || handle > pagePools.size() || !pagePools[handle - 1].second) return E_INVALIDARG;
  pagePools[handle - 1] = {0, 0};
  return S_OK;
}
```

The memory is already a region: the title reserved it with `XMemVirtualAlloc` and mapped its pages itself (memory lab 03 and 11). The device only names the range. A handle is an index plus one, so 0 stays "none".

---

## Part 6: The table

```cpp
  device.Table()[10] = (void *)&CreateGraphicsPipeline;
  device.Table()[11] = (void *)&CreateComputePipeline;
  device.Table()[13] = (void *)&CheckFeatureSupport;
  device.Table()[16] = (void *)&CreateRootSignature;
  device.Table()[39] = (void *)&CreateQueryHeap;
  device.Table()[41] = (void *)&CreateCommandSignature;
  device.Table()[62] = (void *)&CreateComputePipelineX;
  device.Table()[69] = (void *)&Ignored;   // the debug layer's error filter
  device.Table()[74] = (void *)&RegisterPagePoolX;
  device.Table()[75] = (void *)&UnregisterPagePoolX;
  device.Table()[86] = (void *)&CreatePipelineStream;
```

Slot 69 takes a filter for the console's debug layer, which we don't have; accepting it is harmless.

The four classes:

```cpp
static Class queryHeap{"ID3D12QueryHeap", __uuidof(ID3D12QueryHeap), pageable, 8, offsetof(QueryHeap, host),
                       sizeof(QueryHeap), nullptr, {}};
static Class commandSignature{"ID3D12CommandSignature", __uuidof(ID3D12CommandSignature), pageable, 8,
                              offsetof(CommandSignature, host), sizeof(CommandSignature), CommandSignatureDestroy,
                              {}};

static Class rootSignature{"ID3D12RootSignature", __uuidof(ID3D12RootSignature), pageable, 8,
                           offsetof(RootSignature, host), sizeof(RootSignature), RootSignatureDestroy, {}};

static Class pipeline{"ID3D12PipelineState", __uuidof(ID3D12PipelineState), pageable, 9, offsetof(Pipeline, host),
                      sizeof(Pipeline), nullptr, {}};
```

and their tables, which have nothing but `GetDevice` and ignored private data:

```cpp
  Build(pipeline, nullptr, {});
  pipeline.Table()[7] = (void *)&GetDevice;
  for(int i : {3, 4, 5, 6}) pipeline.Table()[i] = (void *)&Ignored;
  Build(rootSignature, nullptr, {});
  rootSignature.Table()[7] = (void *)&GetDevice;
  for(int i : {3, 4, 5, 6}) rootSignature.Table()[i] = (void *)&Ignored;
  Build(queryHeap, nullptr, {});
  queryHeap.Table()[7] = (void *)&GetDevice;
  Build(commandSignature, nullptr, {});
  commandSignature.Table()[7] = (void *)&GetDevice;
  for(Class *c : {&queryHeap, &commandSignature}) {
    for(int i : {3, 4, 5, 6}) c->Table()[i] = (void *)&Ignored;
  }
```

Add the four to `classes[]` and to `Wrap`'s refusals. Export the serializer next to the device's exports:

```cpp
  {"d3d12_xs.dll", "D3D12SerializeVersionedRootSignature",
   (void *)&D3D12SerializeVersionedRootSignature},
```

---

## Part 7: Run it

```
[d3d12x] 1 pipelines accepted (not run: no shaders yet)
[d3d12x] RegisterPagePoolX(0000000E52D00000, 99776 pages) -> handle 1
```

Pipelines count up by the thousand. The title registers its page pool, the 99,776 pages it allocated at start-up, and loads its first shaders.

Its next stop is a library of its own: one of the **DLLs it ships**, which the loader has never had to load. That's lab 08.

---

## Part 8: Tests

```cpp
// GPU lab 07: root signatures, pipelines, the device's answers.
TEST_CLASS(LabGpu07PipelineObjects) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  static void *Device() {
    using Create = HRESULT(WINAPI *)(void *, const void *, REFIID, void **);
    auto create = (Create)HLE::HleFind("d3d12_xs.dll", "D3D12XboxCreateDevice");
    void *device = nullptr;
    Assert::AreEqual(S_OK, create(nullptr, nullptr, __uuidof(ID3D12Device11), &device));
    return device;
  }

  static void Release(void *object) { Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(object, 2)(object); }

 public:
  TEST_METHOD(TheOptionsAreTheConsoles) {
    void *device = Device();
    using Check = HRESULT(STDMETHODCALLTYPE *)(void *, UINT, void *, UINT);
    uint32_t options[16] = {};
    Assert::AreEqual(S_OK, Slot<Check>(device, 13)(device, 0, options, sizeof options));
    Assert::AreEqual(3u, options[3], L"tiled resources tier 3");
    Assert::AreEqual(40u, options[9], L"40 address bits");
    uint32_t desktop[15] = {};
    Assert::AreEqual(E_INVALIDARG, Slot<Check>(device, 13)(device, 0, desktop, sizeof desktop),
                     L"the console's record is one field longer");
    Release(device);
  }

  TEST_METHOD(SerializedRootSignaturesAreAccepted) {
    void *device = Device();
    using Serialize = HRESULT(WINAPI *)(const D3D12_VERSIONED_ROOT_SIGNATURE_DESC *, ID3DBlob **, ID3DBlob **);
    auto serialize = (Serialize)HLE::HleFind("d3d12_xs.dll", "D3D12SerializeVersionedRootSignature");
    D3D12_VERSIONED_ROOT_SIGNATURE_DESC desc = {D3D_ROOT_SIGNATURE_VERSION_1_1};
    desc.Desc_1_1.Flags = D3D12_ROOT_SIGNATURE_FLAGS(0x01000000 | D3D12_ROOT_SIGNATURE_FLAG_ALLOW_INPUT_ASSEMBLER_INPUT_LAYOUT);
    ID3DBlob *blob = nullptr;
    Assert::AreEqual(S_OK, serialize(&desc, &blob, nullptr), L"a console flag is dropped, not refused");
    using Create = HRESULT(STDMETHODCALLTYPE *)(void *, UINT, const void *, SIZE_T, REFIID, void **);
    void *root = nullptr;
    Assert::AreEqual(S_OK, Slot<Create>(device, 16)(device, 0, blob->GetBufferPointer(), blob->GetBufferSize(),
                                                    __uuidof(ID3D12RootSignature), &root));
    Assert::IsNotNull(HLE::D3D12X::HostOf(root), L"the host made one too");
    Release(root);
    blob->Release();
    Release(device);
  }

  TEST_METHOD(PipelinesAreAcceptedWithAZeroPacket) {
    void *device = Device();
    using Create = HRESULT(STDMETHODCALLTYPE *)(void *, const void *, REFIID, void **);
    void *pipeline = nullptr;
    Assert::AreEqual(S_OK, Slot<Create>(device, 86)(device, nullptr, __uuidof(ID3D12PipelineState), &pipeline));
    for(int i = 0; i < 8; i++) Assert::AreEqual(0u, ((uint32_t *)((uint8_t *)pipeline + 0x10))[i]);
    Release(pipeline);
    Release(device);
  }

  TEST_METHOD(PagePoolHandlesStartAtOne) {
    void *device = Device();
    using Register = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64, UINT, UINT64 *);
    using Unregister = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64);
    UINT64 handle = 0;
    Assert::AreEqual(S_OK, Slot<Register>(device, 74)(device, 0x10000000, 16, &handle));
    Assert::IsTrue(handle >= 1);
    Assert::AreEqual(E_INVALIDARG, Slot<Register>(device, 74)(device, 0x10001000, 16, &handle),
                     L"pools start on a 64 KiB page");
    Assert::AreEqual(S_OK, Slot<Unregister>(device, 75)(device, handle));
    Release(device);
  }
};
```

---

## Exercises

**7.1** A pipeline's packet stays zero. The title binds the pipeline into a list, and its inline code copies the packet. Why doesn't that matter here, and when would it start to?

**7.2** A blob from the title's shaders fails the host's `CreateRootSignature`. The title still gets an object. What breaks later, and when?

**7.3** Why must `CheckFeatureSupport(0, ...)` refuse the desktop's record size, instead of filling the first 15 fields?

---

## Done when

- [ ] root signatures keep their blob, and the serializer drops the console's flags;
- [ ] pipelines are accepted with a zero packet, and counted; 57 and 67 stay refused;
- [ ] `CheckFeatureSupport` answers as the console;
- [ ] query heaps, command signatures and page pools exist;
- [ ] the title stops at one of its own DLLs;
- [ ] all `LabGpu07` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 7.1</summary>

The copy goes into the list's packet memory at the put pointer, but the put pointer and limits are zero (lab 02), so the inline code never writes packets: it calls our methods instead, and our `SetPipelineState` is ignored for now. It would matter if we ever let the title write packets itself (non-zero limits): then the GPU would read our zero packet as the pipeline's state. Translating packets isn't this design; translating calls is.
</details>

<details>
<summary>Exercise 7.2</summary>

Nothing, until a draw needs a host pipeline: the host pipeline is built from the host root signature, which doesn't exist for that blob. That's the next milestone's problem, and the blob is kept so it can be translated then.
</details>

<details>
<summary>Exercise 7.3</summary>

The size is how D3D12 tells callers apart: a caller with the desktop's record compiled against the desktop's header and expects the desktop's meanings. Filling 15 fields with the console's values would be wrong for it in one place (the console's own field sits before the last desktop fields, so the meanings shift). Refusing is the documented answer for a wrong size; this title always asks with the console's.
</details>
