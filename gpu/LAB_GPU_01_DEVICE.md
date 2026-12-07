# Lab GPU-01: The device

**Goal:** `D3D12XboxCreateDevice` hands the title a device it can use: our own object, laid out as the console's, standing for the host's D3D12 device. On the way, you'll find out what the title wants from it with a **probe**, learn why some struct-returning methods arrive with their arguments swapped, and meet the first method the desktop doesn't have.

**Time:** 1–1½ days.

**You'll touch:** `src/HLE/D3D12.cpp`, new `include/D3D12X.h` and `include/D3D12XNames.h`, new `WolfhoundTests/GpuTests.cpp`.

**Before you start:** DS lab 09 is done, and the title stops in `D3D12XboxCreateDevice` (roadmap). You have DS lab 08's `wtrace.py`, and memory lab 07's `Gpu::Init` and `Gpu::device`. Your Windows SDK is 10.0.22000 or newer, so `d3d12.h` declares `ID3D12Device11`.

---

## Part 0: What the title asks for

The memory labs' stub logged:

```
[stub] D3D12XboxCreateDevice(adapter 0000000000000000, parameters ..., riid ..., device ...) -> E_NOTIMPL
```

The signature is the familiar COM creation shape: an adapter (null: "the GPU"), a parameters record, the interface ID the title wants, and where to put the object. The question is **what the title will do with the object**. Nobody publishes D3D12.X's method table, so you can't simply write it. You ask the title.

---

## Part 1: A probe

A **probe** is an object that answers every method by logging which one was called, and with what, and then refusing. Give one to the title and run it: the log shows which method the title needs first.

Put this in `src/HLE/D3D12.cpp`, in place of the stub, for **one run**. It's a throw-away experiment: you delete it at the start of Part 5, and Part 6 writes the real `D3D12XboxCreateDevice`.

```cpp
#include <array>
#include <utility>

static void PrintGuid(const GUID &g) {
  fprintf(stderr, "{%08lx-%04x-%04x-%02x%02x-%02x%02x%02x%02x%02x%02x}", g.Data1, g.Data2, g.Data3,
          g.Data4[0], g.Data4[1], g.Data4[2], g.Data4[3], g.Data4[4], g.Data4[5], g.Data4[6], g.Data4[7]);
}

// Slot N: log N and the first three arguments, refuse.
template <int N>
static HRESULT STDMETHODCALLTYPE ProbeSlot(void *self, void *a, void *b, void *c) {
  fprintf(stderr, "[probe] %p slot %d (0x%x): args %p %p %p -> E_NOTIMPL\n", self, N, N * 8, a, b, c);
  return E_NOTIMPL;
}

// 160 slots, one function each, made by the compiler.
template <int... I>
static constexpr auto ProbeTable(std::integer_sequence<int, I...>) {
  return std::array<void *, sizeof...(I)>{(void *)&ProbeSlot<I>...};
}
static auto probeVtable = ProbeTable(std::make_integer_sequence<int, 160>{});
struct ProbeObject { void **vtable; uint8_t room[0x400]; };   // room: titles read fields too

static HRESULT WINAPI D3D12XboxCreateDevice(void *adapter, const void *parameters, REFIID riid,
                                            void **device) {
  fprintf(stderr, "[probe] D3D12XboxCreateDevice(riid ");
  PrintGuid(riid);
  fprintf(stderr, ")\n");
  static ProbeObject probe{probeVtable.data(), {}};
  *device = &probe;
  return S_OK;
}
```

`std::make_integer_sequence<int, 160>` gives the template the numbers 0 to 159, so the compiler writes 160 functions, each knowing its own slot number. The `room` after the vtable pointer is there because a title may read an object's fields directly, not only call its methods. Zeros are the safest thing for it to find.

Run the title:

```
[probe] D3D12XboxCreateDevice(riid {5405c344-d457-444e-b4dd-2366e45aee39})
[probe] 0000000F2ACFF620 slot 26 (0xd0): args 00007FF6F8FC2590 0000000000000001 0000000000000001 -> E_NOTIMPL
[probe] 0000000F2ACFF620 slot 26 (0xd0): args 00007FF6F8FC2590 0000000000000001 0000000000000002 -> E_NOTIMPL
[probe] 0000000F2ACFF620 slot 26 (0xd0): args 00007FF6F8FC2590 0000000000000001 0000000000000003 -> E_NOTIMPL
[probe] 00007FF6F8FC2590 slot 8 (0x40): args 0000000F2ACFF620 00000001461E0648 0000000148759FF8 -> E_NOTIMPL

========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x19f4f58
```

Three things to work out.

**Which interface?** Search the SDK's `d3d12.h` for the IID:

```
MIDL_INTERFACE("5405c344-d457-444e-b4dd-2366e45aee39") ID3D12Device11 : public ID3D12Device10
```

The console asks for the **desktop's** `ID3D12Device11`. That's a strong hint that the slot order starts out as the desktop's too.

**Which methods?** On the desktop `ID3D12Device`, slot 8 is `CreateCommandQueue(desc, riid, out)`. The slot 8 call's arguments fit: a stack pointer (a description the title filled in), a pointer into the title's data, and an out pointer. And `wtrace.py bytes 61e0648 16` on the second argument reads, as a GUID, `0ec870a6-5d7e-4c22-8cfc-5baae07616ed`, which is `ID3D12CommandQueue` in `d3d12.h`. Slot 26 is `GetCustomHeapProperties(nodeMask, heapType)`, and the title asks with node mask 1 for heap types 1, 2 and 3: `DEFAULT`, `UPLOAD` and `READBACK`. Both match.

**But look at slot 26's arguments.** In the slot 8 call, `self` (`rcx`) is `00007FF6F8FC2590`: your probe, a static in Wolfhound's image. In the slot 26 calls, `self` is a **stack** address, and your probe is the *second* argument. Part 2 explains why.

The title stopped because slot 8 refused: no queue, so the assert. That's the probe doing its job: you know the first two methods to write.

---

## Part 2: Struct returns come first

`GetCustomHeapProperties` returns a `D3D12_HEAP_PROPERTIES`: a 20-byte structure, too big for a register. On x64, a function returning such a value takes a hidden extra argument: a pointer to where the caller wants the result. **Where** that pointer goes depends on what kind of function it is:

| Declared as | `rcx` | `rdx` | then |
|---|---|---|---|
| a C++ member function: `this->GetCustomHeapProperties(node, type)` | `this` | result pointer | `node`, `type` |
| a plain function: `GetCustomHeapProperties(This, node, type)` | **result pointer** | `This` | `node`, `type` |

The desktop's `ID3D12Device` is a C++ class, so the host's method wants the first row. But the console's headers call through a table of **plain function pointers**, `D3D12_HEAP_PROPERTIES (*)(ID3D12Device *This, UINT, D3D12_HEAP_TYPE)`, so the title passes the second row. You can see both spellings in the SDK's own `d3d12.h`: its C interface lists each struct-returning method twice, one for each convention, under `#if`/`#else`.

Not every one, though. The objects' own `GetDesc` methods (the queue's, the descriptor heap's, later the resource's and the heap's) are declared the other way in the console's headers: the object first, the result pointer second, the member-function row. You can see it in the title's code, which calls `ID3D12Resource::GetDesc` with the resource in `rcx` and its buffer in `rdx`. Get this one backwards and `GetDesc` copies the title's buffer over your object's header; nothing fails until the title calls a method through the header it wrote over.

So every struct-returning method needs a hand-written adapter. For the device's, take the result pointer first and the object second, call the host's member function, and store the value:

```cpp
static D3D12_HEAP_PROPERTIES *GetCustomHeapProperties(D3D12_HEAP_PROPERTIES *ret, Object *self, UINT node,
                                                      D3D12_HEAP_TYPE type) {
  *ret = ((ID3D12Device *)self->host)->GetCustomHeapProperties(node, type);
  return ret;
}
```

For `GetDesc`, the object comes first:

```cpp
static D3D12_COMMAND_QUEUE_DESC *QueueGetDesc(Object *self, D3D12_COMMAND_QUEUE_DESC *ret) {
  *ret = ((ID3D12CommandQueue *)self->host)->GetDesc();
  return ret;
}
```

Either way the function returns `ret` too, because the convention says the hidden pointer comes back in `rax`.

A structure of 8 bytes or less is different: it fits a register, so it comes back in `rax` like any value, with no hidden pointer, and `This` stays in `rcx`. The descriptor heap's `GetCPUDescriptorHandleForHeapStart` and `GetGPUDescriptorHandleForHeapStart` return 8-byte handles, so their adapters return the handle's value.

> **This is why a probe on a struct-returning slot is dangerous.** The probe returns `E_NOTIMPL` in `rax`, which the title takes as the address of its result, and the result buffer stays unwritten. In Part 1 the title carried on regardless, with garbage heap properties. Write struct-returning slots **before** the title relies on them: Part 6 does every one of the device, queue and descriptor heap.

---

## Part 3: The object

Every console object starts with a 16-byte header, which the title's inline code may read:

| Offset | Size | Field |
|---|---|---|
| 0 | 8 | vtable |
| 8 | 4 | bits: a device index in bits 0–2, and bookkeeping. All zero for us |
| 12 | 4 | reference count |

Your own fields go **after** it, never inside: put the host pointer at offset 8 and the title reads a device index of garbage. Create `include/D3D12X.h`:

```cpp
#pragma once
#include <d3d12.h>
#include <cstdint>

// The console's D3D12.X objects, as our own objects that each hold the host
// D3D12 object they stand for.
//
// The title calls every method through the object's vtable, by slot, and its
// inlined code reads some of the object's fields directly. So each object
// starts with the console's header, and the vtable is laid out in the
// console's slot order. Slots whose console method is the same as the
// desktop's at that slot forward to the host object; slots we have written
// replace those; every other slot is a probe that logs its name, its
// arguments and refuses.
namespace HLE {
namespace D3D12 {

struct Class;

struct Object {
  // the console's header: what the title's inline code may read
  void **vtable;      // the console's slot order
  uint32_t bits;      // device index (bits 0-2) and bookkeeping: all zero
  volatile long refs; // reference count
  // ours, after the header
  IUnknown *host;     // the host object it stands for, or null
  const Class *cls;
};
static_assert(offsetof(Object, host) == 16, "the console header is 16 bytes");

// Make the object for a host object of the interface `riid`. Takes over the
// caller's reference to `host`. Returns null, and logs, for an interface we
// don't have a class for yet.
Object *Wrap(REFIID riid, IUnknown *host);

// The host object behind an object the title hands back to us.
template <typename T> T *Host(void *object) {
  return object ? (T *)((Object *)object)->host : nullptr;
}

// D3D12XboxCreateDevice's result: the host device, as `riid`.
HRESULT CreateDevice(REFIID riid, void **device);

const char *Name(REFIID riid);   // "ID3D12CommandQueue", or null
}
}
```

`Host<T>` is for later labs: when the title passes one of our objects as an argument (an allocator to `CreateCommandList`, a fence to `Signal`), you hand the host its own object.

---

## Part 4: Names for every slot

A probe that says "slot 36" sends you to `d3d12.h` to count. One that says "slot 36 (desktop: CreateFence)" doesn't. The labs repository has `tools/gen_d3d12_names.py`, which reads each interface's C vtable from the SDK's `d3d12.h` and writes the method names in slot order:

```
python tools/gen_d3d12_names.py "C:\Program Files (x86)\Windows Kits\10\Include\<version>\um\d3d12.h" Wolfhound\include\D3D12XNames.h
```

It writes arrays like this one, inside `namespace HLE::D3D12`:

```cpp
static const char *const D3D12Device11Names[] = {
    "QueryInterface", "AddRef", "Release", "GetPrivateData",
    "SetPrivateData", "SetPrivateDataInterface", "SetName", "GetNodeCount",
    "CreateCommandQueue", "CreateCommandAllocator", "CreateGraphicsPipelineState", "CreateComputePipelineState",
    ...
};  // 80 slots
```

The script drops the `#else` spelling of each struct-returning method (Part 2), or every name after the first one would be off by one. The file comes from the public SDK, so it can go in your repository.

---

## Part 5: Two kinds of thunk

Each slot of a vtable needs a function. You'll write the translated ones in C++. The other two kinds are tiny, all alike but for one number, and written as machine code at run time, as the loader labs did for stubs.

All go in `src/HLE/D3D12.cpp`, in `namespace HLE::D3D12`, after the memory labs' `D3D12XConfigureVirtualMemoryX`. Add these includes at the top:

```cpp
#include "D3D12X.h"
#include "D3D12XNames.h"
#include "Gpu.h"
#include <cstring>
#include <mutex>
#include <vector>
```

### The code pool

```cpp
static void PrintGuid(const GUID &g) {
  fprintf(stderr, "{%08lx-%04x-%04x-%02x%02x-%02x%02x%02x%02x%02x%02x}", g.Data1, g.Data2, g.Data3,
          g.Data4[0], g.Data4[1], g.Data4[2], g.Data4[3], g.Data4[4], g.Data4[5], g.Data4[6], g.Data4[7]);
}

// --- thunks: small pieces of machine code made at run time --------------------

static uint8_t *Code(size_t bytes) {
  static uint8_t *pool;
  static size_t used;
  if (!pool) pool = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE);
  uint8_t *p = pool + used;
  used += (bytes + 15) & ~size_t(15);
  return p;
}
```

One megabyte holds tens of thousands of thunks. Each class builds its 192 once, so a few hundred are made in all.

### Forward: the host's slot N

A slot whose console method is the desktop's, unchanged, needs only `this` replaced: the title passed our object, and the host wants its own. Every other argument is already where the host expects it, so the thunk swaps `rcx` and **jumps** (not calls) to the host's method, which then returns straight to the title:

```cpp
// Slot N: call slot N of the host object, with the host object as `this`.
// Every other argument is already where the host method wants it.
//   mov rcx, [rcx+16]    ; this = object->host
//   mov rax, [rcx]       ; the host's vtable
//   jmp [rax + N*8]      ; its slot N, which returns straight to the title
static void *Forward(int slot) {
  uint8_t *p = Code(16);
  const uint8_t code[] = {0x48, 0x8B, 0x49, 0x10, 0x48, 0x8B, 0x01, 0xFF, 0xA0};
  memcpy(p, code, sizeof code);
  int32_t offset = slot * 8;
  memcpy(p + sizeof code, &offset, 4);
  return p;
}
```

`48 8B 49 10` is `mov rcx, [rcx+0x10]`: the `0x10` is `offsetof(Object, host)`, which is why the header's `static_assert` matters. `FF A0` plus a 32-bit offset is `jmp qword ptr [rax + offset]`.

### Probe: name it, show its arguments, refuse

First delete Part 1's experiment: `ProbeSlot`, `ProbeTable`, `probeVtable`, `ProbeObject` and the probing `D3D12XboxCreateDevice`. Put the stub back until Part 6 replaces it. The probe below logs each slot by name, which Part 1's numbered slots can't.

```cpp
static bool Readable(const void *p, size_t bytes) {
  MEMORY_BASIC_INFORMATION mbi;
  if ((uintptr_t)p < 0x10000 || !VirtualQuery(p, &mbi, sizeof mbi)) return false;
  if (mbi.State != MEM_COMMIT || (mbi.Protect & (PAGE_NOACCESS | PAGE_GUARD))) return false;
  return (const uint8_t *)p + bytes <= (const uint8_t *)mbi.BaseAddress + mbi.RegionSize;
}

// A slot we haven't written: log it by name, with what its first two
// arguments look like, and refuse. A pointer argument is shown with the start
// of what it points at; one that points at an interface ID shows the IID.
static HRESULT ProbeHit(const char *label, void *self, void *a, void *b) {
  fprintf(stderr, "[probe] %s(", label);
  for (void *arg : {a, b}) {
    fprintf(stderr, " %p", arg);
    if (!Readable(arg, 16)) continue;
    if (const char *iface = Name(*(const IID *)arg)) {
      fprintf(stderr, " =IID %s", iface);
    } else {
      const uint32_t *d = (const uint32_t *)arg;
      fprintf(stderr, " ->[%x %x %x %x]", d[0], d[1], d[2], d[3]);
    }
  }
  fprintf(stderr, " ) -> E_NOTIMPL\n");
  return E_NOTIMPL;
}

// Shift the title's arguments right by one and put the label first:
//   mov r9, r8 ; mov r8, rdx ; mov rdx, rcx ; mov rcx, label ; mov rax, ProbeHit ; jmp rax
static void *Probe(const char *label) {
  uint8_t *p = Code(40);
  void *target = (void *)&ProbeHit;
  const uint8_t shift[] = {0x4D, 0x89, 0xC1, 0x49, 0x89, 0xD0, 0x48, 0x89, 0xCA};
  memcpy(p, shift, sizeof shift);
  p[9] = 0x48; p[10] = 0xB9; memcpy(p + 11, &label, 8);
  p[19] = 0x48; p[20] = 0xB8; memcpy(p + 21, &target, 8);
  p[29] = 0xFF; p[30] = 0xE0;
  return p;
}
```

The thunk moves `r8` to `r9`, `rdx` to `r8` and `rcx` to `rdx`, in that order (each move frees the register the next one writes), and puts the label in `rcx`. So `ProbeHit` receives `(label, self, a, b)`. The title's fourth argument is dropped. The log doesn't need it, and the probe refuses anyway.

`Readable` keeps the probe from crashing on an argument that isn't a pointer (a count, a flag, a heap type). `VirtualQuery` says whether the address is committed and readable. An argument that *is* a readable pointer is shown with its first 16 bytes. If those are an IID you have a class for, the probe names it.

---

## Part 6: The classes

```cpp
// --- classes ----------------------------------------------------------------

struct Class {
  const char *name;
  IID iid;                    // the interface the title asks for
  std::vector<IID> also;      // its bases: QueryInterface answers these with itself
  int desktopSlots;           // slots that carry the desktop interface's names
  std::vector<void *> vtable; // what Object::vtable points at
};

static constexpr int SLOTS = 192;   // room for the console's own slots

// A class's vtable: probes everywhere, then forwards for the slots in `forward`.
static void Build(Class &c, const char *const *names, std::initializer_list<int> forward) {
  c.vtable.resize(SLOTS);
  for (int i = 0; i < SLOTS; i++) {
    char label[128];
    if (i < c.desktopSlots) snprintf(label, sizeof label, "%s slot %d (desktop: %s)", c.name, i, names[i]);
    else snprintf(label, sizeof label, "%s slot %d (console)", c.name, i);
    c.vtable[i] = Probe(_strdup(label));
  }
  for (int i : forward) c.vtable[i] = Forward(i);
}
```

`desktopSlots` is how far a class's desktop names can be trusted. For the device it's **44**: slots 0–43 are `ID3D12Device`'s, and the console's device carries on with its *own* methods after that, not the desktop's `ID3D12Device1` and later (Part 8 shows how you find out). Labelling slot 48 with its desktop name would send you looking for the wrong method.

### IUnknown

```cpp
// IUnknown, the same for every object
static HRESULT STDMETHODCALLTYPE QueryInterface(Object *self, REFIID riid, void **out) {
  bool mine = riid == __uuidof(IUnknown) || riid == self->cls->iid;
  for (const IID &base : self->cls->also) mine = mine || riid == base;
  if (mine) {
    InterlockedIncrement(&self->refs);
    *out = self;
    return S_OK;
  }
  fprintf(stderr, "[probe] %s QueryInterface ", self->cls->name);
  PrintGuid(riid);
  fprintf(stderr, " -> E_NOINTERFACE\n");
  *out = nullptr;
  return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE AddRef(Object *self) { return InterlockedIncrement(&self->refs); }
static ULONG STDMETHODCALLTYPE Release(Object *self) {
  ULONG n = InterlockedDecrement(&self->refs);
  if (n == 0) {
    if (self->host) self->host->Release();
    delete self;
  }
  return n;
}

// Hand a host object the title asked for back as our object.
static HRESULT Out(HRESULT hr, REFIID riid, void **out) {
  if (FAILED(hr) || !out || !*out) return hr;
  Object *o = Wrap(riid, (IUnknown *)*out);
  *out = o;
  return o ? S_OK : E_NOINTERFACE;
}
```

`QueryInterface` must **never** forward to the host: the host would hand back a host pointer, and the title would then call it with console slot numbers. One object answers for its whole family of interfaces (`ID3D12Device` up to `ID3D12Device11`), because its vtable is laid out as the newest. Anything else is logged and refused: refuse by name, never guess.

`Out` is what every creating method ends with: the host made an object, so wrap it before the title sees it.

### The struct-returning methods

```cpp
// --- struct-returning methods ---------------------------------------------------
// The device's: the result pointer comes first (rcx) and the object second
// (rdx). The objects' GetDesc: the object first, the result pointer second.

static D3D12_RESOURCE_ALLOCATION_INFO *GetResourceAllocationInfo(
    D3D12_RESOURCE_ALLOCATION_INFO *ret, Object *self, UINT mask, UINT count, const D3D12_RESOURCE_DESC *descs) {
  *ret = ((ID3D12Device *)self->host)->GetResourceAllocationInfo(mask, count, descs);
  return ret;
}
static D3D12_HEAP_PROPERTIES *GetCustomHeapProperties(D3D12_HEAP_PROPERTIES *ret, Object *self, UINT node,
                                                      D3D12_HEAP_TYPE type) {
  *ret = ((ID3D12Device *)self->host)->GetCustomHeapProperties(node, type);
  return ret;
}
static D3D12_COMMAND_QUEUE_DESC *QueueGetDesc(Object *self, D3D12_COMMAND_QUEUE_DESC *ret) {
  *ret = ((ID3D12CommandQueue *)self->host)->GetDesc();
  return ret;
}
static HRESULT STDMETHODCALLTYPE QueueSignal(Object *self, Object *fence, UINT64 value) {
  return ((ID3D12CommandQueue *)self->host)->Signal((ID3D12Fence *)fence->host, value);
}
static HRESULT STDMETHODCALLTYPE QueueWait(Object *self, Object *fence, UINT64 value) {
  return ((ID3D12CommandQueue *)self->host)->Wait((ID3D12Fence *)fence->host, value);
}
static HRESULT STDMETHODCALLTYPE QueueTimestampFrequency(Object *self, UINT64 *out) {
  return ((ID3D12CommandQueue *)self->host)->GetTimestampFrequency(out);
}
static D3D12_DESCRIPTOR_HEAP_DESC *HeapGetDesc(Object *self, D3D12_DESCRIPTOR_HEAP_DESC *ret) {
  *ret = ((ID3D12DescriptorHeap *)self->host)->GetDesc();
  return ret;
}
static SIZE_T STDMETHODCALLTYPE HeapCpuStart(Object *self) {
  return ((ID3D12DescriptorHeap *)self->host)->GetCPUDescriptorHandleForHeapStart().ptr;
}
static UINT64 STDMETHODCALLTYPE HeapGpuStart(Object *self) {
  return ((ID3D12DescriptorHeap *)self->host)->GetGPUDescriptorHandleForHeapStart().ptr;
}
```

`GetResourceAllocationInfo` forwards the title's resource descriptions unchanged for now. The console's descriptions have extra layouts and flags, which lab 03 deals with when resources arrive.

### Methods that make objects

```cpp
// --- device methods that make objects: create on the host, hand back ours ---------

static HRESULT STDMETHODCALLTYPE CreateCommandQueue(Object *self, const D3D12_COMMAND_QUEUE_DESC *desc,
                                                    REFIID riid, void **out) {
  HRESULT hr = ((ID3D12Device *)self->host)->CreateCommandQueue(desc, riid, out);
  fprintf(stderr, "[d3d12x] CreateCommandQueue(type %d, priority %d, flags 0x%x) -> 0x%08lx\n", desc->Type,
          desc->Priority, desc->Flags, hr);
  return Out(hr, riid, out);
}

static HRESULT STDMETHODCALLTYPE CreateCommandAllocator(Object *self, D3D12_COMMAND_LIST_TYPE type, REFIID riid,
                                                        void **out) {
  HRESULT hr = ((ID3D12Device *)self->host)->CreateCommandAllocator(type, riid, out);
  return Out(hr, riid, out);
}

static HRESULT STDMETHODCALLTYPE CreateDescriptorHeap(Object *self, const D3D12_DESCRIPTOR_HEAP_DESC *desc,
                                                      REFIID riid, void **out) {
  HRESULT hr = ((ID3D12Device *)self->host)->CreateDescriptorHeap(desc, riid, out);
  fprintf(stderr, "[d3d12x] CreateDescriptorHeap(type %d, count %u, flags 0x%x) -> 0x%08lx\n", desc->Type,
          desc->NumDescriptors, desc->Flags, hr);
  return Out(hr, riid, out);
}

static HRESULT STDMETHODCALLTYPE CreateFence(Object *self, UINT64 initial, D3D12_FENCE_FLAGS flags, REFIID riid,
                                             void **out) {
  HRESULT hr = ((ID3D12Device *)self->host)->CreateFence(initial, flags, riid, out);
  return Out(hr, riid, out);
}
```

Leave space here: Part 8 adds `CreateCommandQueueX`.

### The classes, and which slots forward

```cpp
// --- the classes --------------------------------------------------------------------

static const std::vector<IID> pageable = {__uuidof(ID3D12Object), __uuidof(ID3D12DeviceChild),
                                          __uuidof(ID3D12Pageable)};

// The console's device: IUnknown, the four object methods, then 76 device
// methods (slots 7-82). Only the first ones are the desktop's; from slot 44
// on, the desktop's ID3D12Device1+ methods are not where the console's are.
static Class device{"ID3D12Device", __uuidof(ID3D12Device11),
                    {__uuidof(ID3D12Object), __uuidof(ID3D12Device), __uuidof(ID3D12Device1),
                     __uuidof(ID3D12Device2), __uuidof(ID3D12Device3), __uuidof(ID3D12Device4),
                     __uuidof(ID3D12Device5), __uuidof(ID3D12Device6), __uuidof(ID3D12Device7),
                     __uuidof(ID3D12Device8), __uuidof(ID3D12Device9), __uuidof(ID3D12Device10)},
                    44, {}};
static Class queue{"ID3D12CommandQueue", __uuidof(ID3D12CommandQueue), pageable, 19, {}};
static Class allocator{"ID3D12CommandAllocator", __uuidof(ID3D12CommandAllocator), pageable, 9, {}};
static Class descriptorHeap{"ID3D12DescriptorHeap", __uuidof(ID3D12DescriptorHeap), pageable, 11, {}};
static Class fence{"ID3D12Fence", __uuidof(ID3D12Fence1), pageable, 12, {}};

static Class *classes[] = {&device, &queue, &allocator, &descriptorHeap, &fence};

static void BuildAll() {
  fence.also.push_back(__uuidof(ID3D12Fence));

  // Forwarded: slots that take no objects and need no translating.
  //   3-6 Get/SetPrivateData, SetPrivateDataInterface, SetName
  //   7 GetNodeCount, 13 CheckFeatureSupport, 15 GetDescriptorHandleIncrementSize
  Build(device, D3D12Device11Names, {3, 4, 6, 7, 13, 15});
  device.vtable[8] = (void *)&CreateCommandQueue;
  device.vtable[9] = (void *)&CreateCommandAllocator;
  device.vtable[14] = (void *)&CreateDescriptorHeap;
  device.vtable[25] = (void *)&GetResourceAllocationInfo;
  device.vtable[26] = (void *)&GetCustomHeapProperties;
  device.vtable[36] = (void *)&CreateFence;

  Build(queue, D3D12CommandQueueNames, {3, 4, 6});
  queue.vtable[16] = (void *)&QueueSignal;
  queue.vtable[17] = (void *)&QueueWait;
  queue.vtable[18] = (void *)&QueueTimestampFrequency;
  queue.vtable[28] = (void *)&QueueGetDesc;

  Build(allocator, D3D12CommandAllocatorNames, {3, 4, 6, 8});   // + Reset

  Build(descriptorHeap, D3D12DescriptorHeapNames, {3, 4, 6});
  descriptorHeap.vtable[8] = (void *)&HeapGetDesc;
  descriptorHeap.vtable[9] = (void *)&HeapCpuStart;
  descriptorHeap.vtable[10] = (void *)&HeapGpuStart;

  // GetCompletedValue, SetEventOnCompletion, Signal, GetCreationFlags
  Build(fence, D3D12Fence1Names, {3, 4, 6, 8, 9, 10, 11});

  for (Class *c : classes) {
    c->vtable[0] = (void *)&QueryInterface;
    c->vtable[1] = (void *)&AddRef;
    c->vtable[2] = (void *)&Release;
  }
}
```

**Choosing what forwards.** A slot may forward only if *nothing* about it needs translating:
- **no object arguments**: the host can't take our objects;
- **no object results**: the title mustn't get host objects;
- **no title memory**, and no console-only shapes, in or out;
- **no struct return** (Part 2).

`SetPrivateDataInterface` (slot 5) takes an object, so it stays a probe. `GetDevice` (slot 7 of every child) returns one, so it stays a probe too: the title would get the host device. Everything not listed is a probe until the title asks for it, and then it gets written.

### Wrapping, and creating the device

```cpp
static std::once_flag built;

const char *Name(REFIID riid) {
  for (Class *c : classes)
    if (riid == c->iid) return c->name;
  return nullptr;
}

Object *Wrap(REFIID riid, IUnknown *host) {
  std::call_once(built, BuildAll);
  for (Class *c : classes) {
    bool match = riid == c->iid;
    for (const IID &base : c->also) match = match || riid == base;
    if (!match) continue;
    // Hold the host object as the interface the class forwards to, so every
    // forwarded slot exists on it.
    IUnknown *as = nullptr;
    HRESULT hr = host->QueryInterface(c->iid, (void **)&as);
    host->Release();
    if (FAILED(hr)) {
      fprintf(stderr, "[fail] the host object is no %s\n", c->name);
      return nullptr;
    }
    return new Object{c->vtable.data(), 0, 1, as, c};
  }
  fprintf(stderr, "[probe] no class for ");
  PrintGuid(riid);
  fprintf(stderr, "\n");
  host->Release();
  return nullptr;
}

HRESULT CreateDevice(REFIID riid, void **out) {
  if (!Gpu::device && !Gpu::Init()) return E_FAIL;
  Gpu::device->AddRef();
  *out = Gpu::device;
  return Out(S_OK, riid, out);
}
```

**Why `Wrap` asks the host for the class's own interface.** The title may ask for `ID3D12Fence` while the class forwards to `ID3D12Fence1`'s slots. A forwarded slot jumps into the host object's vtable at that slot. If the host pointer were only an `ID3D12Fence`, the vtable might be shorter than the slots you forward. Holding the newest interface makes every forwarded slot exist. For the device, it's also the check that this PC's D3D12 has `ID3D12Device11` at all: if not, the title's device fails with a clear `[fail]` line.

The device is the host device memory lab 07 made (`Gpu::device`), so the GPU layer and the memory system share one device. The memory labs' mirrors and the title's resources must be on the same device, or they can't be used together.

### The export

Replace the stub `D3D12XboxCreateDevice`:

```cpp
// --- the exports ------------------------------------------------------------------

// The console's device is the host device, as our object.
// `parameters` is the console's creation record (debug layer, process-wide
// memory limits); a host device needs none of it.
static HRESULT WINAPI D3D12XboxCreateDevice(void *adapter, const void *parameters, REFIID riid, void **out) {
  HRESULT hr = CreateDevice(riid, out);
  const char *name = Name(riid);
  fprintf(stderr, "[%s] D3D12XboxCreateDevice(%s) -> 0x%08lx\n", SUCCEEDED(hr) ? "pass" : "fail",
          name ? name : "unknown interface", hr);
  return hr;
}
```

The export table stays as the memory labs wrote it, and so does `Hle.cpp`.

---

## Part 7: Run it

```
[pass] D3D12XboxCreateDevice(ID3D12Device) -> 0x00000000
[pass] XMemVirtualAlloc(address 0000000000000000, size 0x10000, type 0x20401000, attributes 0x283, protect 0x42404) -> ...
[d3d12x] CreateCommandQueue(type 0, priority 0, flags 0x0) -> 0x00000000
[probe] ID3D12Device slot 48 (console)( 00000074CC1FF270 ->[2 0 1 0] 00000001461E0648 =IID ID3D12CommandQueue ) -> E_NOTIMPL

========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x2478826
  rax 0000000080004001 ... rcx 0000000080004001 ...
```

The device works: `GetCustomHeapProperties` answered (the title went on to the next step), and a direct queue was made. The title then calls **device slot 48**, which `desktopSlots` labels "console".

---

## Part 8: The first console method

Read the probe line like an exhibit:
- the first argument points at a 16-byte record on the stack: `2 0 1 0`;
- the second is `IID_ID3D12CommandQueue`;
- the (unlogged) third is an out pointer, as you'd expect after an IID.

`(description, IID of a queue, out)` is a queue-creation method. But it isn't the desktop's slot 48. That's `OpenExistingHeapFromAddress(address, riid, out)`, and a stack record makes no sense as the address of title memory. This is the evidence that the console's device stops matching the desktop's after slot 43. If the label had said "OpenExistingHeapFromAddress", you might have spent a day implementing the wrong method.

What's in the record? Compare it with the desktop's queue description, `{Type, Priority, Flags, NodeMask}`. `Type` 2 is `COMPUTE`, and the next field is 0. Implement it and log every field, and the title's calls show more:

```
CreateCommandQueueX(type 2, flags 0x0, engine/pipe 1, queue 0)
CreateCommandQueueX(type 2, flags 0x0, engine/pipe 2, queue 0)
CreateCommandQueueX(type 2, flags 0x0, engine/pipe 3, queue 0)
CreateCommandQueueX(type 2, flags 0x0, engine/pipe 0, queue 1)
```

The third field walks through 1, 2, 3, 0, and the fourth is 1 only once that has wrapped round. These aren't flags or a node mask: they name **which hardware queue**, a compute pipe and a queue on it. The console lets a title choose its engines. The PC's driver chooses for itself, so the host queue is made as a plain compute queue:

```cpp
// Device slot 48, CreateCommandQueueX: console-only (the desktop's slot 48 is
// OpenExistingHeapFromAddress). Its description names an engine (or compute
// pipe) and a queue on it where PC has a priority and node mask.
struct QueueDescX {
  D3D12_COMMAND_LIST_TYPE type;
  D3D12_COMMAND_QUEUE_FLAGS flags;
  UINT engineOrPipe;
  UINT queue;
};

static HRESULT STDMETHODCALLTYPE CreateCommandQueueX(Object *self, const QueueDescX *desc, REFIID riid,
                                                     void **out) {
  // The host picks its own engines: make the queue as on PC.
  D3D12_COMMAND_QUEUE_DESC host = {desc->type, 0, desc->flags, 0};
  HRESULT hr = ((ID3D12Device *)self->host)->CreateCommandQueue(&host, riid, out);
  fprintf(stderr, "[d3d12x] CreateCommandQueueX(type %d, flags 0x%x, engine/pipe %u, queue %u) -> 0x%08lx\n",
          desc->type, desc->flags, desc->engineOrPipe, desc->queue, hr);
  return Out(hr, riid, out);
}
```

Put it after `CreateFence`, and add to `BuildAll`, after the `CreateFence` line:

```cpp
  device.vtable[48] = (void *)&CreateCommandQueueX;
```

### Run it again

```
[d3d12x] CreateCommandQueue(type 0, priority 0, flags 0x0) -> 0x00000000
[d3d12x] CreateCommandQueueX(type 2, flags 0x0, engine/pipe 1, queue 0) -> 0x00000000
[d3d12x] CreateCommandQueueX(type 2, flags 0x0, engine/pipe 2, queue 0) -> 0x00000000
[d3d12x] CreateCommandQueueX(type 2, flags 0x0, engine/pipe 3, queue 0) -> 0x00000000
[d3d12x] CreateCommandQueueX(type 2, flags 0x0, engine/pipe 0, queue 1) -> 0x00000000
[probe] ID3D12Device slot 73 (console)( 000000396CBFF8E0 ->[0 2 1 0] 0000022A7AAD9020 ->[7b0ba320 22a 0 1] ) -> E_NOTIMPL

========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x2478b7b
```

One direct queue and four compute queues. Then **device slot 73**. Its second argument points at something whose first eight bytes are a pointer, followed by `0` and `1`: that's an object header (vtable, bits 0, one reference). It's one of yours. To see the whole call, read the call site with DS lab 08's tools: `wtrace.py func 2478b7b`, then back from the `int3`. Just before slot 73 (`call qword ptr [rax+248h]`), the title calls slot 9, `CreateCommandAllocator`, and keeps the result. Then it calls slot 73 with:

| Register | Value |
|---|---|
| `rdx` | a 16-byte description: `0 2 1 0` |
| `r8` | the allocator it just made |
| `r9` | 0 |
| stack `+20h` | a pointer to an IID: a graphics command list, the console's own ID |
| stack `+28h` | an out pointer |

That's the desktop's `CreateCommandList(nodeMask, type, allocator, initialState, riid, out)`, with the first two scalars replaced by a description: **`CreateCommandListX`**. The description starts with the list type (0, `DIRECT`, matching the allocator). The rest are flags, a node mask, and a batch size for barriers.

The object it returns is the **console command list**: the one the title records into with inline code (roadmap). It can't be a wrapped host list: its layout past the header is something the title reads and writes directly. That's lab 02.

---

## Part 9: Tests

The tests call the device exactly as the title does: through the export `HleFind` gives the binder, and then by slot. The device's struct-returning slots are called through a **plain function pointer** type, and `GetDesc` with the object then the result pointer: the title's two conventions (Part 2).

Create `WolfhoundTests/GpuTests.cpp` and add it to `WolfhoundTests.vcxproj`:

```cpp
#include "CppUnitTest.h"
#include "D3D12X.h"
#include "Hle.h"
#include <Windows.h>
#include <d3d12.h>

using namespace Microsoft::VisualStudio::CppUnitTestFramework;

namespace WolfhoundTests {

// GPU lab 01: the console's device, called the way the title calls it.
TEST_CLASS(LabGpu01Device) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  // The device, as the title gets it: through its import of D3D12XboxCreateDevice.
  static void *Device() {
    using Create = HRESULT(WINAPI *)(void *, const void *, REFIID, void **);
    auto create = (Create)HLE::HleFind("d3d12_xs.dll", "D3D12XboxCreateDevice");
    Assert::IsNotNull((void *)create);
    void *device = nullptr;
    Assert::AreEqual(S_OK, create(nullptr, nullptr, __uuidof(ID3D12Device11), &device));
    return device;
  }

  static void Release(void *object) { Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(object, 2)(object); }

 public:
  TEST_METHOD(TheHeaderIsTheConsoles) {
    void *device = Device();
    auto *o = (HLE::D3D12::Object *)device;
    Assert::AreEqual(0u, o->bits, L"device index 0: the title's inline code reads it");
    Assert::IsTrue(o->refs >= 1);
    Release(device);
  }

  TEST_METHOD(StructsComeBackThroughTheFirstArgument) {
    void *device = Device();
    // The title's call: a plain function returning a struct, the object second.
    using Props = D3D12_HEAP_PROPERTIES(STDMETHODCALLTYPE *)(void *, UINT, D3D12_HEAP_TYPE);
    D3D12_HEAP_PROPERTIES p = Slot<Props>(device, 26)(device, 1, D3D12_HEAP_TYPE_UPLOAD);
    Assert::AreEqual(int(D3D12_HEAP_TYPE_CUSTOM), int(p.Type));
    Assert::AreNotEqual(int(D3D12_CPU_PAGE_PROPERTY_NOT_AVAILABLE), int(p.CPUPageProperty),
                        L"an upload heap is CPU-visible");
    Release(device);
  }

  TEST_METHOD(TheConsolesQueueCreation) {
    void *device = Device();
    struct QueueDescX { D3D12_COMMAND_LIST_TYPE type; UINT flags, engineOrPipe, queue; };
    QueueDescX desc{D3D12_COMMAND_LIST_TYPE_COMPUTE, 0, 1, 0};
    using CreateX = HRESULT(STDMETHODCALLTYPE *)(void *, const QueueDescX *, REFIID, void **);
    void *queue = nullptr;
    Assert::AreEqual(S_OK, Slot<CreateX>(device, 48)(device, &desc, __uuidof(ID3D12CommandQueue), &queue));
    using GetDesc = D3D12_COMMAND_QUEUE_DESC *(STDMETHODCALLTYPE *)(void *, D3D12_COMMAND_QUEUE_DESC *);
    D3D12_COMMAND_QUEUE_DESC back = {};
    Slot<GetDesc>(queue, 28)(queue, &back);
    Assert::AreEqual(int(D3D12_COMMAND_LIST_TYPE_COMPUTE), int(back.Type));
    Release(queue);
    Release(device);
  }

  TEST_METHOD(FencesForwardToTheHost) {
    void *device = Device();
    using Create = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64, D3D12_FENCE_FLAGS, REFIID, void **);
    void *fence = nullptr;
    Assert::AreEqual(S_OK, Slot<Create>(device, 36)(device, 5, D3D12_FENCE_FLAG_NONE, __uuidof(ID3D12Fence), &fence));
    using Completed = UINT64(STDMETHODCALLTYPE *)(void *);
    using Signal = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64);
    Assert::AreEqual(5ull, Slot<Completed>(fence, 8)(fence));
    Assert::AreEqual(S_OK, Slot<Signal>(fence, 10)(fence, 9));
    Assert::AreEqual(9ull, Slot<Completed>(fence, 8)(fence));
    Release(fence);
    Release(device);
  }

  TEST_METHOD(QueryInterfaceAnswersBasesOnly) {
    void *device = Device();
    using Query = HRESULT(STDMETHODCALLTYPE *)(void *, REFIID, void **);
    void *same = nullptr;
    Assert::AreEqual(S_OK, Slot<Query>(device, 0)(device, __uuidof(ID3D12Device), &same));
    Assert::IsTrue(same == device, L"one object answers its base interfaces");
    Release(same);
    void *other = (void *)1;
    Assert::AreEqual(E_NOINTERFACE, Slot<Query>(device, 0)(device, __uuidof(ID3D12Resource), &other));
    Assert::IsNull(other);
    Release(device);
  }

  TEST_METHOD(UnwrittenSlotsRefuse) {
    void *device = Device();
    using Any = HRESULT(STDMETHODCALLTYPE *)(void *, void *, void *, void *);
    // slot 73, the console's CreateCommandList: GPU lab 02
    Assert::AreEqual(E_NOTIMPL, Slot<Any>(device, 73)(device, nullptr, nullptr, nullptr));
    Release(device);
  }
};

}  // namespace WolfhoundTests
```

`StructsComeBackThroughTheFirstArgument` is the one that would catch a mistake in Part 2. Declared as a plain function returning `D3D12_HEAP_PROPERTIES`, the compiler passes the result pointer in `rcx`, exactly as the title's code does. If your adapter took `self` first, the test would crash or read garbage. `TheConsolesQueueCreation` checks the other shape: `GetDesc` gets the queue first and the buffer second.

`FencesForwardToTheHost` is the forwarding thunk's test: `GetCompletedValue` and `Signal` go straight to the host fence.

---

## Exercises

**1.1** Why can't `GetDevice` (slot 7 of a queue) forward, when it takes no title memory and isn't a struct return?

**1.2** The probe drops the title's fourth argument. Why is it safe to drop it here, when it wouldn't be in a slot you forward?

**1.3** You forward slot 5, `SetPrivateDataInterface(guid, IUnknown *object)`, on the device. What can go wrong, and when?

**1.4** A later probe line reads `[probe] ID3D12CommandQueue slot 10 (desktop: ExecuteCommandLists)( 1 ... )`. Why will that slot never forward?

---

## Done when

- [ ] the title gets its device from `D3D12XboxCreateDevice`, and the log shows `[pass] D3D12XboxCreateDevice(ID3D12Device)`;
- [ ] unwritten slots log their name and arguments and refuse;
- [ ] the device's struct-returning methods take the result pointer first, `GetDesc` takes the object first;
- [ ] the title makes its direct queue and four compute queues, and stops at device slot 73;
- [ ] all 6 `LabGpu01` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

It *returns an object*: the host's `GetDevice` would hand back the host device, and the title would call it by console slot numbers, through the host's vtable. Slots up to 43 might even work by accident, and then slot 48 would call the host's `OpenExistingHeapFromAddress` with a queue description. Write it as "return our device object" (lab 02 needs it for lists). Until then, the probe refuses it by name.
</details>

<details>
<summary>Exercise 1.2</summary>

The probe calls nobody: it logs and returns `E_NOTIMPL`, so nothing needs the fourth argument. Arguments five onwards are on the stack and are untouched either way. A *forwarded* slot must pass every argument through unchanged, which is why `Forward` changes only `rcx` and jumps, instead of calling a C++ function with a fixed number of parameters.
</details>

<details>
<summary>Exercise 1.3</summary>

The host stores the title's object pointer and calls `AddRef` and `Release` on it through **slots 1 and 2**, which is fine, because IUnknown is the same everywhere. But if the title passes one of *our* objects, the host keeps a pointer to our object, and if the host ever calls `QueryInterface` on it to get a D3D12 interface, it gets our object and then calls host slot numbers on it. It works until it doesn't. That's why the rule is "no object arguments" rather than "no object arguments that look dangerous".
</details>

<details>
<summary>Exercise 1.4</summary>

`ExecuteCommandLists(count, lists)` takes an array of **our** command lists. The host needs its own lists, after each console list's recorded commands have been translated, and the title memory they read has been refreshed (memory lab 09's `Execute`). That's the submission path: lab 02 writes it.
</details>
