# Lab GPU-09: List commands

**Goal:** answer every command the title records into its lists. Clears run on the host GPU, into the host textures. Memory writes and upload memory work the way the title expects. Draws, dispatches and copies are counted and skipped until shaders run. Everything else (state, barriers, queries) is accepted.

**Time:** 1½ days.

**You'll touch:** `src/HLE/D3D12X.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 08 is done: the title's DLLs are mapped, and it stops recording its first frame's commands.

---

## Part 0: Three kinds of command

Lab 02 answered a list's lifecycle (close, reset) and the syncs. A frame records hundreds of other calls, and they fall into three kinds:

| Kind | Examples | What this lab does |
|---|---|---|
| **Work we can do** | clears, memory writes, upload allocation | do it, on the host GPU or the CPU |
| **Work that needs shaders** | draws, dispatches, copies of textures | count it and skip it |
| **State** | viewports, root arguments, barriers, queries, markers | accept it |

The middle row is where the milestone stops: a skipped draw leaves its render target as it was (cleared, which is what the title clears to), and the count says how much is waiting for shaders. State is accepted because nothing reads it until draws run.

---

## Part 1: Counting what's skipped

```cpp
// What the lists asked for since the last present that the host doesn't run
// yet (no shaders): said with each present's line.
static std::atomic<uint64_t> skippedDraws, skippedDispatches, skippedCopies;

static void STDMETHODCALLTYPE SkipDraw(List *) { skippedDraws++; }
static void STDMETHODCALLTYPE SkipDispatch(List *) { skippedDispatches++; }
static void STDMETHODCALLTYPE SkipCopy(List *) { skippedCopies++; }
```

Lab 10 prints and resets the counts with each presented frame.

---

## Part 2: Clears

A clear takes a view (a handle, which is an address in one of lab 04's heaps) and a colour or depth. The slot holds lab 04's record, with the resource and the view's description; the resource has its host texture (lab 03). Make a host view of the host texture, and clear it:

```cpp
// A host texture moved from COMMON to `state` and back around one command,
// so every command stands alone whatever order lists are recorded in.
static void Around(ID3D12GraphicsCommandList *list, ID3D12Resource *texture, D3D12_RESOURCE_STATES state,
                   bool before) {
  D3D12_RESOURCE_BARRIER b = {};
  b.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
  b.Transition.pResource = texture;
  b.Transition.Subresource = D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES;
  b.Transition.StateBefore = before ? D3D12_RESOURCE_STATE_COMMON : state;
  b.Transition.StateAfter = before ? state : D3D12_RESOURCE_STATE_COMMON;
  list->ResourceBarrier(1, &b);
}

// One render target and one depth view per recording thread: a clear reads
// its view when it's recorded, so the slot is free again straight after.
static D3D12_CPU_DESCRIPTOR_HANDLE ScratchView(D3D12_DESCRIPTOR_HEAP_TYPE type) {
  thread_local ID3D12DescriptorHeap *heaps[2];
  ID3D12DescriptorHeap *&h = heaps[type == D3D12_DESCRIPTOR_HEAP_TYPE_DSV];
  if(!h) {
    D3D12_DESCRIPTOR_HEAP_DESC d = {type, 1, D3D12_DESCRIPTOR_HEAP_FLAG_NONE, 0};
    HostDevice()->CreateDescriptorHeap(&d, IID_PPV_ARGS(&h));
  }
  return h->GetCPUDescriptorHandleForHeapStart();
}

// Slot 52: ClearRenderTargetView(view, color, rect count, rects).
static void STDMETHODCALLTYPE ListClearRtv(List *self, D3D12_CPU_DESCRIPTOR_HANDLE view, const FLOAT *color,
                                           UINT count, const D3D12_RECT *rects) {
  const TargetRecord *r = (const TargetRecord *)view.ptr;
  if(!self->open || !r || r->tag != RECORD_RTV || !r->resource) return;
  ID3D12Resource *texture = ((Resource *)r->resource)->host;
  if(!texture) return;
  D3D12_RENDER_TARGET_VIEW_DESC desc = r->rtv;
  desc.Format = HostFormat(desc.Format);
  D3D12_CPU_DESCRIPTOR_HANDLE at = ScratchView(D3D12_DESCRIPTOR_HEAP_TYPE_RTV);
  HostDevice()->CreateRenderTargetView(texture, r->described ? &desc : nullptr, at);
  Around(self->host, texture, D3D12_RESOURCE_STATE_RENDER_TARGET, true);
  self->host->ClearRenderTargetView(at, color, count, rects);
  Around(self->host, texture, D3D12_RESOURCE_STATE_RENDER_TARGET, false);
}

// Slot 51: ClearDepthStencilView(view, flags, depth, stencil, rect count, rects).
static void STDMETHODCALLTYPE ListClearDsv(List *self, D3D12_CPU_DESCRIPTOR_HANDLE view, D3D12_CLEAR_FLAGS flags,
                                           FLOAT depth, UINT8 stencil, UINT count, const D3D12_RECT *rects) {
  const TargetRecord *r = (const TargetRecord *)view.ptr;
  if(!self->open || !r || r->tag != RECORD_DSV || !r->resource) return;
  ID3D12Resource *texture = ((Resource *)r->resource)->host;
  if(!texture) return;
  D3D12_DEPTH_STENCIL_VIEW_DESC desc = r->dsv;
  desc.Format = HostFormat(desc.Format);
  D3D12_CPU_DESCRIPTOR_HANDLE at = ScratchView(D3D12_DESCRIPTOR_HEAP_TYPE_DSV);
  HostDevice()->CreateDepthStencilView(texture, r->described ? &desc : nullptr, at);
  Around(self->host, texture, D3D12_RESOURCE_STATE_DEPTH_WRITE, true);
  self->host->ClearDepthStencilView(at, flags, depth, stencil, count, rects);
  Around(self->host, texture, D3D12_RESOURCE_STATE_DEPTH_WRITE, false);
}
```

Three details:

- **A view per thread, reused.** The host's clear reads the view's descriptor when it's *recorded*, so the descriptor slot is free again as soon as `ClearRenderTargetView` returns. One slot per kind per recording thread is enough, and `thread_local` gives each recording thread its own. (A shared heap would need a lock around every clear.)
- **`COMMON` around every command.** The host texture lives in `COMMON` between commands, and each command moves it into the state it needs and back (`Around`). Lists are recorded on many threads in any order and submitted in another; with every command standing alone, no list needs to know what state another list left a texture in. It costs two barriers per clear. When draws run, this is the first thing to optimize.
- **The format.** A depth view's console format (118–120) becomes the host's stand-in (lab 03's `HostFormat`), the same as the texture's.

Clears are at slots 51 and 52, below 59, so `ListSlot` doesn't move them.

---

## Part 3: Memory writes

The console lets a list **write a value to memory** when the GPU reaches that point: older slots 69 (32-bit) and 70 (64-bit), with the address, the value, and flags. The title uses them to mark progress: a frame counter in a buffer, a fence value at lab 02's `FenceGpuAddress`. Flags 1 and 2 ask for a timestamp (the GPU's clock or the system's) instead of the value.

The host has no such command. But lab 02's submission waits for its work, so "when the GPU reaches this point" is, at the latest, "when the submission has finished". Keep the writes with the list and do them then, with the CPU:

```cpp
// A memory write a list makes at the bottom of the pipe: kept with the list
// and done by the CPU once its submission has finished (queues wait for
// their submissions, so that's when the title could first see it).
struct PendingWrite {
  uint64_t address;
  uint64_t value;
  uint32_t bytes;
  uint32_t what;                    // 0 the value, 1 the GPU's clock, 2 the system's
};

struct Ours {
  std::vector<PendingWrite> writes;
  // Upload memory (newer slot 148): title memory in 1 MiB chunks, so it's
  // in regions like the rest; reused from the start at each Reset.
  std::vector<std::pair<uint8_t *, uint64_t>> chunks;   // address, size
  size_t chunk = 0;
  uint64_t used = 0;
};
```

```cpp
// Older slots 69 and 70: (address, value, flush, flags). Flags 1 and 2 ask
// for the GPU's and the system's clock instead of the value.
static void STDMETHODCALLTYPE ListWrite32(List *self, UINT64 address, UINT value, UINT, UINT) {
  if(address) self->ours->writes.push_back({address, value, 4, 0});
}

static void STDMETHODCALLTYPE ListWrite64(List *self, UINT64 address, UINT64 value, UINT, UINT flags) {
  if(address) self->ours->writes.push_back({address, value, 8, flags == 1 || flags == 2 ? flags : 0});
}

// Older slots 71 and 72: the list waits for a memory value. Our queues run
// submissions one at a time, in order, so what a list waits for was written
// already or never will be; noted once.
static void STDMETHODCALLTYPE ListWaitValue(List *, UINT64 address, UINT, UINT64, UINT64, UINT) {
  static std::atomic<bool> said;
  if(!said.exchange(true)) fprintf(stderr, "[d3d12x] list waits on memory at %p: not held back\n", (void *)address);
}
```

```cpp
// The writes of lists whose submission has finished, in order.
static void DoWrites(UINT count, List *const *lists) {
  for(UINT i = 0; i < count; i++) {
    if(!lists[i]) continue;
    for(const PendingWrite &w : lists[i]->ours->writes) {
      uint64_t value = w.value;
      if(w.what) {
        LARGE_INTEGER now;
        QueryPerformanceCounter(&now);
        value = uint64_t(now.QuadPart);
      }
      if(w.bytes == 4) *(volatile uint32_t *)w.address = uint32_t(value);
      else *(volatile uint64_t *)w.address = value;
    }
  }
}
```

The writes are in submission order, after everything the list did, which is what the title can observe on the console too (it can only look at the memory after the GPU has passed the write). The timestamp is the CPU's performance counter: the title only compares timestamps with each other.

Older slots 71 and 72 make a list **wait** until memory holds a value. Our queues run one submission at a time, in order, and each finishes before the next starts, so whatever a list waits for has been written already, or never will be. Holding the list back would deadlock; note the first wait and move on.

`QueueExecute` does the writes after the wait, and also when a submission has no host lists (a list with only writes in it):

```cpp
// Slot 10: ExecuteCommandLists. Through the memory system's Execute (it
// uploads what the lists read first), then waited for: the work is done
// when this returns, so a Signal after it completes at once.
static void STDMETHODCALLTYPE QueueExecute(Queue *self, UINT count, List *const *lists) {
  std::vector<ID3D12CommandList *> host = HostLists(count, lists);
  if(host.empty()) {
    DoWrites(count, lists);
    return;
  }
  uint64_t done = Gpu::Execute(host.data(), uint32_t(host.size()));
  Gpu::Wait(done);
  DoWrites(count, lists);
  (void)self;
}
```

> **The memory architecture still holds.** A write is done by the CPU, to title memory, after the GPU has finished the submission: it's an ordinary CPU write, which the memory system's write watch sees like any other (memory lab 05). Nothing new is shadowed.

---

## Part 4: Upload memory

Newer titles ask their lists for **upload memory**: a few bytes the CPU writes now and the GPU reads when the list runs (newer slot 148, `(size, alignment)`). The list owns it until it's reset.

On the console that's just memory. Here it has to be memory the GPU can see, which means **title memory in a region** (lab 03's `TitleMemory`), so the memory system mirrors it before the submission. Allocating a region per request would make thousands of regions per frame, so hand it out from 1 MiB chunks, kept with the list and reused from the start at each reset:

```cpp
// Newer slot 148: (size, alignment) -> memory the list owns until it's
// reset, which the CPU writes and the GPU reads at the same address.
static void *STDMETHODCALLTYPE ListAllocateUpload(List *self, UINT64 size, UINT64 alignment) {
  static constexpr uint64_t CHUNK = 1 << 20;
  Ours &o = *self->ours;
  uint64_t align = alignment > 16 ? alignment : 16;
  if(align & (align - 1)) return nullptr;
  while(true) {
    if(o.chunk < o.chunks.size()) {
      auto &c = o.chunks[o.chunk];
      uint64_t at = (o.used + align - 1) / align * align;
      if(at + size <= c.second) {
        o.used = at + size;
        return c.first + at;
      }
      o.chunk++;
      o.used = 0;
      continue;
    }
    uint64_t bytes = size + align > CHUNK ? (size + align + 0xFFFF) & ~0xFFFFull : CHUNK;
    uint8_t *memory = TitleMemory(bytes);
    if(!memory) return nullptr;
    o.chunks.push_back({memory, bytes});
  }
}
```

A request larger than a chunk gets a chunk of its own size. Chunks are freed with the list, and a reset only rewinds:

```cpp
static void FreeTitleMemory(void *at);

static void ListDestroy(void *o) {
  List *l = (List *)o;
  if(l->host) l->host->Release();
  if(l->ours) {
    for(auto &c : l->ours->chunks) FreeTitleMemory(c.first);
    delete l->ours;
  }
  ::operator delete(o);
}
```

```cpp
static HRESULT STDMETHODCALLTYPE ListReset(List *self, Allocator *allocator, void *) {
  if(allocator) self->allocator = allocator;
  self->ours->writes.clear();
  self->ours->chunk = 0;
  self->ours->used = 0;
  Gpu::ListReset(self->host);
  HRESULT hr = self->host->Reset(self->allocator->host, nullptr);
  self->open = SUCCEEDED(hr);
  if(FAILED(hr)) fprintf(stderr, "[fail] list Reset -> 0x%08lx\n", hr);
  return hr;
}
```

---

## Part 5: The list's table

```cpp
  Build(list, D3D12GraphicsCommandList7Names, {});
  list.Table()[7] = (void *)&GetDevice;
  list.Table()[8] = (void *)&ListType;
  list.Table()[9] = (void *)&ListClose;
  list.Table()[10] = (void *)&ListReset;
  list.Table()[ListSlot(129)] = (void *)&ListSync;   // top of pipe
  list.Table()[ListSlot(130)] = (void *)&ListSync;   // bottom of pipe
  list.Table()[ListSlot(137)] = (void *)&ListResetX;
  list.Table()[142] = (void *)&Ignored;               // newer: a state call, purpose unknown
  for(int i : {12, 13, 59, 78, 98, 127}) list.Table()[ListSlot(i)] = (void *)&SkipDraw;   // draws, indirect, mesh
  list.Table()[14] = (void *)&SkipDispatch;
  list.Table()[ListSlot(78)] = (void *)&SkipDispatch;                                     // DispatchX
  for(int i : {15, 16, 17, 19, 60, 83, 84}) list.Table()[ListSlot(i)] = (void *)&SkipCopy;
  for(int i : {20, 21, 22, 23, 24, 25, 26, 28, 29, 30, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45,
               46, 47, 48, 50, 68, 73, 99, 124})
    list.Table()[ListSlot(i)] = (void *)&Ignored;                                         // state, queries, barriers
  list.Table()[51] = (void *)&ListClearDsv;
  list.Table()[52] = (void *)&ListClearRtv;
  list.Table()[ListSlot(69)] = (void *)&ListWrite32;
  list.Table()[ListSlot(70)] = (void *)&ListWrite64;
  list.Table()[ListSlot(71)] = (void *)&ListWaitValue;
  list.Table()[ListSlot(72)] = (void *)&ListWaitValue;
  list.Table()[146] = (void *)&Ignored;                                                   // newer: barrier groups
  list.Table()[148] = (void *)&ListAllocateUpload;
  for(int i : {3, 4, 5, 6}) list.Table()[i] = (void *)&Ignored;
```

Read the lists against the slot table of the console's list (older numbering, so `ListSlot` applies):

- **Draws**: 12 `DrawInstanced`, 13 `DrawIndexedInstanced`, 59 `ExecuteIndirect`, 98 and 127 mesh dispatches. **Dispatches**: 14 `Dispatch`, 78 `DispatchX`.
- **Copies**: 15 `CopyBufferRegion`, 16 `CopyTextureRegion`, 17 `CopyResource`, 19 `ResolveSubresource`, 60 the console's memory copy, 83 and 84 the console's texture copies.
- **State**: 20–48 (topology, viewports, scissors, blend factor, stencil reference, pipeline, barriers, queries, descriptor heaps, root signatures and arguments, index and vertex buffers), 50 `OMSetRenderTargets`, 68 depth bounds, 73 a pixel shader ordering hint, 99 a driver hint, 124 shading rate.
- **Newer-only**, at absolute slots: 142 a state call whose purpose isn't known yet (accepted), 146 barrier groups, 148 upload memory.

Each of these was found the same way as everything else: the probe named the slot, and the slot table of the console's list (or a call site, read with `wtrace.py`) said what it is. A slot that's missing from all three lists still probes, and the log says so.

> **Why not forward state to the host list?** The host list would take it, but every argument that names something (a root signature, a descriptor heap, a GPU address) names **our** objects and **title** addresses. Forwarding passes those to the host, which would read them as its own (lab 01, exercise 1.3). Translating state means translating each argument, which is what the next milestone does, when draws need it.

---

## Part 6: Run it

The title records whole frames now: clears, writes and uploads run, draws and dispatches are counted. It submits each frame, and then hands the result to the display:

```
[probe] ID3D12CommandQueue slot 32 (console)( ... ) -> E_NOTIMPL
```

Queue slot 32 is **`PresentX`**. That's lab 10.

---

## Part 7: Tests

```cpp
// GPU lab 09: list commands.
TEST_CLASS(LabGpu09ListCommands) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  static void *Device() {
    using Create = HRESULT(WINAPI *)(void *, const void *, REFIID, void **);
    auto create = (Create)HLE::HleFind("d3d12_xs.dll", "D3D12XboxCreateDevice");
    void *device = nullptr;
    Assert::AreEqual(S_OK, create(nullptr, nullptr, __uuidof(ID3D12Device11), &device));
    return device;
  }

  static void Release(void *object) { Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(object, 2)(object); }

  struct Recording {
    void *device, *allocator, *list, *queue;
  };

  static Recording Record() {
    Recording r{Device()};
    using CreateAllocator = HRESULT(STDMETHODCALLTYPE *)(void *, D3D12_COMMAND_LIST_TYPE, REFIID, void **);
    Assert::AreEqual(S_OK, Slot<CreateAllocator>(r.device, 9)(r.device, D3D12_COMMAND_LIST_TYPE_DIRECT,
                                                               __uuidof(ID3D12CommandAllocator), &r.allocator));
    struct ListDescX { UINT type, flags, nodeMask, batch; } desc{0, 6, 1, 0};
    using CreateList = HRESULT(STDMETHODCALLTYPE *)(void *, const ListDescX *, void *, void *, REFIID, void **);
    static constexpr IID consoleList6 = {0xc3827890, 0x4024, 0x474c,
                                         {0x98, 0xcf, 0x64, 0x5b, 0x51, 0xdc, 0x48, 0x74}};
    Assert::AreEqual(S_OK, Slot<CreateList>(r.device, 73)(r.device, &desc, r.allocator, nullptr, consoleList6, &r.list));
    D3D12_COMMAND_QUEUE_DESC qd = {D3D12_COMMAND_LIST_TYPE_DIRECT};
    using CreateQueue = HRESULT(STDMETHODCALLTYPE *)(void *, const D3D12_COMMAND_QUEUE_DESC *, REFIID, void **);
    Assert::AreEqual(S_OK, Slot<CreateQueue>(r.device, 8)(r.device, &qd, __uuidof(ID3D12CommandQueue), &r.queue));
    return r;
  }

  static void Submit(Recording &r) {
    using Execute = void(STDMETHODCALLTYPE *)(void *, UINT, void *const *);
    Slot<Execute>(r.queue, 10)(r.queue, 1, &r.list);
  }

  static void Done(Recording &r) {
    Release(r.list);
    Release(r.allocator);
    Release(r.queue);
    Release(r.device);
  }

 public:
  TEST_METHOD(WritesLandWhenTheSubmissionHasFinished) {
    Recording r = Record();
    static volatile uint32_t word = 0;
    static volatile uint64_t wide = 0;
    using Write32 = void(STDMETHODCALLTYPE *)(void *, UINT64, UINT, UINT, UINT);
    using Write64 = void(STDMETHODCALLTYPE *)(void *, UINT64, UINT64, UINT, UINT);
    Slot<Write32>(r.list, 71)(r.list, (UINT64)&word, 7, 0, 0);    // older 69
    Slot<Write64>(r.list, 72)(r.list, (UINT64)&wide, 9, 0, 0);    // older 70
    Assert::AreEqual(0u, (uint32_t)word, L"nothing until the submission");
    Submit(r);
    Assert::AreEqual(7u, (uint32_t)word);
    Assert::AreEqual(9ull, (uint64_t)wide);
    Done(r);
  }

  TEST_METHOD(UploadMemoryIsTitleMemoryReusedAfterReset) {
    Recording r = Record();
    using Upload = void *(STDMETHODCALLTYPE *)(void *, UINT64, UINT64);
    uint8_t *a = (uint8_t *)Slot<Upload>(r.list, 148)(r.list, 100, 256);
    uint8_t *b = (uint8_t *)Slot<Upload>(r.list, 148)(r.list, 100, 256);
    Assert::IsNotNull(a);
    Assert::AreEqual(0ull, uint64_t(a) % 256);
    Assert::AreEqual(256ll, (long long)(b - a), L"one after the other, aligned");
    a[0] = 1;   // the CPU writes it
    using Close = HRESULT(STDMETHODCALLTYPE *)(void *);
    using Reset = HRESULT(STDMETHODCALLTYPE *)(void *, void *, void *);
    Slot<Close>(r.list, 9)(r.list);
    Assert::AreEqual(S_OK, Slot<Reset>(r.list, 10)(r.list, r.allocator, nullptr));
    Assert::IsTrue(a == Slot<Upload>(r.list, 148)(r.list, 100, 256), L"rewound to the start");
    Done(r);
  }

  TEST_METHOD(DrawsAreAcceptedAndTheListStillSubmits) {
    Recording r = Record();
    using Draw = void(STDMETHODCALLTYPE *)(void *, UINT, UINT, UINT, UINT);
    using Dispatch = void(STDMETHODCALLTYPE *)(void *, UINT, UINT, UINT);
    Slot<Draw>(r.list, 12)(r.list, 3, 1, 0, 0);
    Slot<Dispatch>(r.list, 14)(r.list, 1, 1, 1);
    Submit(r);
    Done(r);
  }
};
```

---

## Exercises

**9.1** A list records a memory write, and the title reads that memory before submitting the list. On the console it would read the old value. What does it read here?

**9.2** Two lists clear the same render target, recorded on two threads in either order, and submitted in one call. What state is the texture in between them, and why does it not matter which was recorded first?

**9.3** The title asks for 3 MiB of upload memory from a list. Follow `ListAllocateUpload`. How many chunks does the list have afterwards, and what happens at its next reset?

**9.4** Why would forwarding `RSSetViewports` (slot 21) to the host list be safe, but `SetGraphicsRootSignature` (slot 34) not?

---

## Done when

- [ ] clears run on the host GPU, through a per-thread view, with the texture in `COMMON` between commands;
- [ ] memory writes land when their submission has finished; waits are noted;
- [ ] upload memory comes from title memory in 1 MiB chunks, rewound at reset;
- [ ] draws, dispatches and copies are counted and skipped; state is accepted;
- [ ] the title stops at queue slot 32, `PresentX`;
- [ ] all `LabGpu09` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 9.1</summary>

The old value too: the write is kept with the list and only done after the submission finishes, so before submission nothing has changed. The two agree for every order the title could observe.
</details>

<details>
<summary>Exercise 9.2</summary>

`COMMON`. Each clear moves the texture from `COMMON` to `RENDER_TARGET` and back, within its own list. Whatever order the lists are submitted in, each starts and ends with the texture in `COMMON`, so the second clear's barrier is always right. Recording order never enters into it.
</details>

<details>
<summary>Exercise 9.3</summary>

One more chunk, of `size + align` rounded up to 64 KiB, because the request doesn't fit a 1 MiB chunk. At the next reset, `chunk` and `used` go back to 0, so the next allocations come from the first chunk again; the large chunk stays in the list, and is reused when a request reaches it, or freed with the list.
</details>

<details>
<summary>Exercise 9.4</summary>

A viewport is numbers: x, y, width, height, depths. The host reads them exactly as the title means them. A root signature argument is a pointer to **our** root signature object; the host would treat it as an `ID3D12RootSignature` and call its methods through host slot numbers, or read its private fields. Forward only arguments that mean the same thing on both sides.
</details>
