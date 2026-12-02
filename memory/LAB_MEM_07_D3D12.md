# Lab 07: D3D12 for a memory system

**Goal:** a host D3D12 device, a queue and a fence, wrapped in `Gpu::Init`, `Gpu::Run` and `Gpu::WaitFence`, and proof that you can move bytes CPU → VRAM → CPU and know when each step is done. No rendering: only the parts of D3D12 a memory system needs, explained from scratch.

**Time:** one to one and a half days, mostly reading and experimenting.

**You'll touch:** new `include/Gpu.h` and `src/Gpu/Gpu.cpp` (both projects), `MemoryTests.cpp`.

**Before you start:** labs 01–06 are done. You don't need to know any D3D12. If you've followed a "hello triangle" tutorial, Parts 1–3 will be partly familiar; read them anyway, because the memory parts are what tutorials skip.

---

## Part 0: The GPU is another computer

The most useful mental model: **the GPU is a separate computer** inside yours, with its own processor, its own memory (VRAM, 8 GB on your RTX 3060) and a cable to the CPU (PCIe, about 13 GB/s each way on your PC).

```
   CPU ── system RAM (DDR4, ~40 GB/s)
    │
    │ PCIe, ~13 GB/s
    │
   GPU ── VRAM (GDDR6, ~360 GB/s)
```

Three consequences shape everything:

1. **The GPU works asynchronously.** You don't call the GPU like a function. You write a list of commands, hand it over, and carry on. The GPU gets to it later, maybe milliseconds later. You need a way to know when it's done: a **fence**.
2. **Where memory lives decides how fast each side reaches it.** The GPU reads VRAM ten times faster than it reads system RAM over PCIe. The CPU reads system RAM fine but VRAM terribly (lab 12's BAR measurements: 0.07 GB/s).
3. **Nothing moves by itself.** Bytes get from system RAM to VRAM because a command says "copy". That's the mirror's whole job (labs 08–10).

The console has none of these problems: one chip, one memory. That's why the title never copies anything, and why *we* must.

---

## Part 1: Device, queue, command lists

### The device

`ID3D12Device` represents one GPU. It **creates** things (resources, queues, lists) but does no work itself.

```cpp
IDXGIFactory6 *factory;
CreateDXGIFactory2(0, IID_PPV_ARGS(&factory));
IDXGIAdapter1 *adapter;   // a GPU: pick the fast one, not the integrated one
factory->EnumAdapterByGpuPreference(0, DXGI_GPU_PREFERENCE_HIGH_PERFORMANCE, IID_PPV_ARGS(&adapter));
ID3D12Device *device;
D3D12CreateDevice(adapter, D3D_FEATURE_LEVEL_12_0, IID_PPV_ARGS(&device));
```

`IID_PPV_ARGS(&x)` is a macro that passes both the interface's ID and the pointer to fill. It's the COM way of asking "give me this kind of object".

### The queue

`ID3D12CommandQueue` is the GPU's **inbox**. Work you submit to one queue runs **in submission order**. We use one **direct** queue, which accepts every kind of command. One queue keeps ordering simple: the copies we submit before the title's work will run before it.

```cpp
D3D12_COMMAND_QUEUE_DESC qd{D3D12_COMMAND_LIST_TYPE_DIRECT};
ID3D12CommandQueue *queue;
device->CreateCommandQueue(&qd, IID_PPV_ARGS(&queue));
```

### Command lists and allocators

You don't send commands one by one. You **record** them into an `ID3D12GraphicsCommandList`, close it, and submit the whole list. The commands are stored in memory owned by an `ID3D12CommandAllocator`.

```cpp
ID3D12CommandAllocator *alloc;
device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&alloc));
ID3D12GraphicsCommandList *list;
device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, alloc, nullptr, IID_PPV_ARGS(&list));
// A new list starts open (recording). Record, then:
list->Close();
ID3D12CommandList *lists[] = {list};
queue->ExecuteCommandLists(1, lists);   // submitted: the GPU runs it when it gets to it
```

**The rule that will matter in lab 09:** an allocator's memory holds the commands *until the GPU has executed them*. You may `Reset` the allocator, to reuse its memory for a new recording, **only after the GPU has finished** every list recorded with it. Reset too early and the GPU reads commands you're overwriting: garbage, or a device removal. The list object itself can be reset and re-recorded as soon as it has been submitted, but always with an allocator the GPU is done with.

---

## Part 2: Fences: knowing when the GPU is done

An `ID3D12Fence` is a 64-bit counter that both sides can see:
- `queue->Signal(fence, v)` puts a command in the queue: "when you get **here**, set the fence to `v`";
- `fence->GetCompletedValue()` reads the current value on the CPU;
- `fence->SetEventOnCompletion(v, event)` waits until it reaches `v`. With a **null** event, it blocks the calling thread until then.

So "submit, then know when it's done" looks like:

```cpp
queue->ExecuteCommandLists(1, lists);
queue->Signal(fence, ++fenceValue);            // reached after the lists finish
// ... later, when we need the result:
if (fence->GetCompletedValue() < fenceValue)
  fence->SetEventOnCompletion(fenceValue, nullptr);   // block until then
```

### One counter, always increasing

Make every submission of ours signal the **next** value of **one** fence. Then "has submission N finished?" is just `GetCompletedValue() >= N`, and "everything before N has finished" comes for free, because the queue runs in order.

There's a trap, though. If two threads each do `++fenceValue` then `Signal`, they can signal out of order: thread A takes 5, thread B takes 6, B signals 6 first, and A's signal of 5 then sets the fence *backwards*. So the increment, the submit and the signal must happen together, under one lock:

```cpp
static ID3D12Fence *g_fence;
static uint64_t g_fenceValue;
static SRWLOCK g_signalLock = SRWLOCK_INIT;

// Submits `lists` (none is fine: just a marker) and returns the fence value
// that says they're done.
uint64_t Run(ID3D12CommandList *const *lists, UINT n) {
  AcquireSRWLockExclusive(&g_signalLock);
  if (n) queue->ExecuteCommandLists(n, lists);
  uint64_t v = ++g_fenceValue;
  queue->Signal(g_fence, v);
  ReleaseSRWLockExclusive(&g_signalLock);
  return v;
}

void WaitFence(uint64_t v) {
  if (g_fence->GetCompletedValue() >= v) return;   // already done: no system call
  g_fence->SetEventOnCompletion(v, nullptr);
}
```

> **Exercise 2.1:** `WaitFence(0)` returns at once. Why is that useful (look ahead to the ring segments in lab 09)?

---

## Part 3: Memory on the GPU side: heaps and resources

### Resources

Anything the GPU reads or writes is a **resource**. For a memory system, only **buffers** matter: a plain run of bytes with a size, like a `malloc` block the GPU can see. Every buffer has a **GPU virtual address** (`GetGPUVirtualAddress()`), a 64-bit address in the GPU's own address space, which shaders use like a pointer.

### Heap types: where the bytes live

When you create a resource, you choose a **heap type**, which decides where its memory is and who can reach it cheaply:

| Heap type | Lives in | CPU can | GPU reads it | Used for |
|---|---|---|---|---|
| `DEFAULT` | VRAM | nothing | fast | the mirror (lab 08) |
| `UPLOAD` | system RAM, write-combined | write (fast if sequential), read (slow) | over PCIe | staging bytes going up (lab 09) |
| `READBACK` | system RAM, cached | read fast | (GPU writes it over PCIe) | staging bytes coming down (lab 10) |
| `GPU_UPLOAD` | VRAM, through the BAR | write over PCIe, read terribly | fast | lab 12, when supported |

**Write-combined** is worth a sentence. The CPU collects writes to such memory in small buffers and sends them out in bursts, without caching. Writing sequentially is fast; reading is very slow (no cache), and so is writing scattered bytes. `memcpy` into an upload buffer is the right pattern; reading it back is the wrong one.

```cpp
// A committed resource: a buffer and its own memory, made together.
static ID3D12Resource *MakeBuffer(D3D12_HEAP_TYPE type, UINT64 bytes, D3D12_RESOURCE_STATES state) {
  D3D12_HEAP_PROPERTIES hp{type};
  D3D12_RESOURCE_DESC d{D3D12_RESOURCE_DIMENSION_BUFFER, 0, bytes, 1, 1, 1, DXGI_FORMAT_UNKNOWN, {1, 0},
                        D3D12_TEXTURE_LAYOUT_ROW_MAJOR, D3D12_RESOURCE_FLAG_NONE};
  ID3D12Resource *r = nullptr;
  device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &d, state, nullptr, IID_PPV_ARGS(&r));
  return r;
}
```

Every buffer description looks like this: dimension `BUFFER`, width = size in bytes, height, depth and mip levels 1, format `UNKNOWN`, one sample, and `ROW_MAJOR` layout (bytes in order).

The **initial state** has rules per heap type: `UPLOAD` buffers must start in `GENERIC_READ` and `READBACK` buffers in `COPY_DEST`, and both stay there forever. `DEFAULT` buffers usually start in `COMMON`.

### Mapping: the CPU's pointer

`UPLOAD` and `READBACK` buffers can be **mapped**: `Map` gives a CPU pointer to their memory, valid until `Unmap`. Persistently mapped (mapped once, never unmapped) is fine and is what we'll do:

```cpp
uint8_t *cpu;
uploadBuffer->Map(0, nullptr, (void **)&cpu);   // subresource 0, "might read anything", out pointer
```

### Resource states, briefly

D3D12 makes you declare how a resource is being used (copy source, copy destination, shader resource, …) and transition between uses with **barriers**, so the GPU can flush caches at the right moments. Buffers get a big simplification, **implicit promotion and decay**:
- a buffer in `COMMON` is automatically **promoted** to `COPY_SOURCE` or `COPY_DEST` the first time a list copies from or to it;
- at the end of each `ExecuteCommandLists` call, it **decays** back to `COMMON`.

So **copies between buffers need no barriers**, as long as each buffer is only read or only written within one `ExecuteCommandLists`. Lab 09 relies on this: it submits uploads in their own `ExecuteCommandLists` call, so the mirror is back in `COMMON` before the title's work uses it.

---

## Part 4: `Gpu::Init`

```cpp
// include/Gpu.h
#pragma once
#include <Windows.h>
#include <d3d12.h>
#include <cstdint>

namespace Gpu {

extern ID3D12Device *device;
extern ID3D12CommandQueue *queue;
extern bool uma;           // cache-coherent unified memory (lab 12)
extern bool uploadHeaps;   // GPU_UPLOAD heaps available (lab 12)

bool Init();                                            // once; cheap to call again
uint64_t Run(ID3D12CommandList *const *lists, UINT n);  // submit, signal, return the value
void WaitFence(uint64_t value);
uint64_t Completed();

}  // namespace Gpu
```

```cpp
// src/Gpu/Gpu.cpp
#define NOMINMAX
#include "Gpu.h"
#include <dxgi1_6.h>
#include <cstdio>

#pragma comment(lib, "d3d12.lib")
#pragma comment(lib, "dxgi.lib")

namespace Gpu {

ID3D12Device *device;
ID3D12CommandQueue *queue;
bool uma, uploadHeaps;

static ID3D12Fence *g_fence;
static uint64_t g_fenceValue;
static SRWLOCK g_signalLock = SRWLOCK_INIT;

bool Init() {
  // InitOnceExecuteOnce runs the function exactly once, even if several
  // threads call Init at the same moment; the others wait for it to finish.
  static INIT_ONCE once = INIT_ONCE_STATIC_INIT;
  InitOnceExecuteOnce(&once, [](INIT_ONCE *, void *, void **) -> BOOL {
#ifdef _DEBUG
    ID3D12Debug *debug;   // the debug layer: explains misuse in the Output window
    if (SUCCEEDED(D3D12GetDebugInterface(IID_PPV_ARGS(&debug)))) debug->EnableDebugLayer();
#endif
    IDXGIFactory6 *f;
    CreateDXGIFactory2(0, IID_PPV_ARGS(&f));
    IDXGIAdapter1 *adapter;
    f->EnumAdapterByGpuPreference(0, DXGI_GPU_PREFERENCE_HIGH_PERFORMANCE, IID_PPV_ARGS(&adapter));
    D3D12CreateDevice(adapter, D3D_FEATURE_LEVEL_12_0, IID_PPV_ARGS(&device));
    D3D12_COMMAND_QUEUE_DESC qd{D3D12_COMMAND_LIST_TYPE_DIRECT};
    device->CreateCommandQueue(&qd, IID_PPV_ARGS(&queue));
    device->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&g_fence));

    // What this adapter can do, for lab 12.
    D3D12_FEATURE_DATA_ARCHITECTURE1 arch{};
    device->CheckFeatureSupport(D3D12_FEATURE_ARCHITECTURE1, &arch, sizeof(arch));
    uma = arch.CacheCoherentUMA;
    D3D12_FEATURE_DATA_D3D12_OPTIONS16 o16{};
    uploadHeaps = SUCCEEDED(device->CheckFeatureSupport(D3D12_FEATURE_D3D12_OPTIONS16, &o16, sizeof(o16))) &&
                  o16.GPUUploadHeapSupported;

    DXGI_ADAPTER_DESC1 desc;
    adapter->GetDesc1(&desc);
    fwprintf(stderr, L"host GPU: %s (coherent UMA %d, GPU upload heaps %d)\n", desc.Description, uma, uploadHeaps);
    return TRUE;
  }, nullptr, nullptr);
  return device != nullptr;
}

uint64_t Run(ID3D12CommandList *const *lists, UINT n) { /* Part 2 */ }
void WaitFence(uint64_t v) { /* Part 2 */ }
uint64_t Completed() { return g_fence->GetCompletedValue(); }

}  // namespace Gpu
```

### Notes

- **Why `InitOnceExecuteOnce`?** `Init` will be called from `XMemVirtualAlloc` (lab 12), from `D3D12XboxCreateDevice`, and from tests, possibly from several threads at once. A plain `if (!device)` check races: two threads could both create a device. The lambda can't capture anything (it must convert to a plain function pointer), which is fine, since it uses globals.
- **The debug layer** checks every D3D12 call and prints problems to the Visual Studio **Output** window, which is invaluable for labs 08–10. It needs the "Graphics Tools" optional Windows feature (**Settings → System → Optional features**). It slows things down, so debug builds only.
- **Feature checks:** `CacheCoherentUMA` and `GPUUploadHeapSupported` are recorded now, used in lab 12. On your RTX 3060 expect `0` and `1`.

---

## Part 5: Prove it: a round trip

The test does everything the memory system will do, by hand: CPU bytes → upload buffer → VRAM → readback buffer → CPU, with a fence telling it when.

```cpp
#include "Gpu.h"

TEST_CLASS(Lab07D3D12) {
 public:
  TEST_METHOD(BytesGoUpAndComeBack) {
    Assert::IsTrue(Gpu::Init());
    const UINT64 N = 1 << 20;
    auto make = [](D3D12_HEAP_TYPE t, D3D12_RESOURCE_STATES s, UINT64 n) {
      D3D12_HEAP_PROPERTIES hp{t};
      D3D12_RESOURCE_DESC d{D3D12_RESOURCE_DIMENSION_BUFFER, 0, n, 1, 1, 1, DXGI_FORMAT_UNKNOWN, {1, 0},
                            D3D12_TEXTURE_LAYOUT_ROW_MAJOR, D3D12_RESOURCE_FLAG_NONE};
      ID3D12Resource *r;
      Gpu::device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &d, s, nullptr, IID_PPV_ARGS(&r));
      return r;
    };
    ID3D12Resource *up = make(D3D12_HEAP_TYPE_UPLOAD, D3D12_RESOURCE_STATE_GENERIC_READ, N);
    ID3D12Resource *vram = make(D3D12_HEAP_TYPE_DEFAULT, D3D12_RESOURCE_STATE_COMMON, N);
    ID3D12Resource *down = make(D3D12_HEAP_TYPE_READBACK, D3D12_RESOURCE_STATE_COPY_DEST, N);
    uint8_t *upCpu, *downCpu;
    up->Map(0, nullptr, (void **)&upCpu);
    down->Map(0, nullptr, (void **)&downCpu);
    for (UINT64 i = 0; i < N; i++) upCpu[i] = uint8_t(i * 7);

    ID3D12CommandAllocator *alloc;
    ID3D12GraphicsCommandList *list;
    Gpu::device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&alloc));
    Gpu::device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, alloc, nullptr, IID_PPV_ARGS(&list));
    list->CopyBufferRegion(vram, 0, up, 0, N);   // up: RAM -> VRAM
    list->Close();
    ID3D12CommandList *l = list;
    Gpu::Run(&l, 1);   // vram decays to COMMON at the end of this ExecuteCommandLists

    // A second list needs an allocator the GPU is done with. Use another
    // one, so we don't have to wait here.
    ID3D12CommandAllocator *alloc2;
    Gpu::device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&alloc2));
    list->Reset(alloc2, nullptr);
    list->CopyBufferRegion(down, 0, vram, 0, N);   // down: VRAM -> RAM
    list->Close();
    uint64_t done = Gpu::Run(&l, 1);
    Gpu::WaitFence(done);   // until here, downCpu may hold anything
    for (UINT64 i = 0; i < N; i++)
      if (downCpu[i] != uint8_t(i * 7)) Assert::Fail(L"byte mismatch");
  }
};
```

Then measure the bus, because lab 09's design rests on that number. Copy 256 MiB up and time it with a fence wait:

```cpp
  TEST_METHOD(MeasureUploadBandwidth) {
    // As above, with N = 256 MiB and only the upload copy. Time from Run to
    // WaitFence returning, divide 256 MiB by it, and Logger::WriteMessage
    // the GB/s. Expect about 12-13 GB/s on PCIe 3.0 x16.
  }
```

Writing that one is your exercise: everything it needs is in the first test.

> **Exercise 5.1:** in `BytesGoUpAndComeBack`, why does the second list use a *second* allocator? What could go wrong if it reset `alloc` instead, without waiting?

---

## Done when

- [ ] `Gpu::Init`, `Run`, `WaitFence` and `Completed` exist;
- [ ] the debug layer is on in debug builds, and the round trip reports nothing in the Output window;
- [ ] `Lab07D3D12` passes, and you've written down your upload bandwidth;
- [ ] you can explain, without looking, what a fence value means and when an allocator may be reset.

---

## Answers

<details>
<summary>Exercise 2.1</summary>

Fence values start at 0, and the fence starts *completed at* 0. A table of "the fence value of the last submission that used this thing" can start all zeros and mean "never used: free". `WaitFence(0)` returns immediately without a special case. Lab 09's ring segments start exactly like that.
</details>

<details>
<summary>Exercise 5.1</summary>

The first list was just submitted and the GPU may not have executed it yet. Its commands live in `alloc`'s memory. Resetting `alloc` immediately would let the second recording overwrite commands the GPU hasn't read. The result is garbage commands, and usually a debug-layer error or a removed device. The two safe options are a second allocator (as here) or waiting for the first submission's fence before resetting. Lab 09 does the first, with a small pool of allocators, each remembering the fence value of its last use.
</details>
