# Lab GPU-02: Console objects, command lists and the frame clock

**Goal:** the title records into command lists, submits them, signals and reads fences, and paces its frames. On the way, every object stops being "a header and a host pointer" and becomes what the console's are: a header, the console's own fields the title reads straight from memory, and ours after them.

**Time:** 1½–2 days.

**You'll touch:** `include/D3D12X.h`, `src/HLE/D3D12X.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 01 is done: the title makes its queues and stops at **device slot 73**, `CreateCommandListX`. You have memory lab 09's `Gpu::Execute` and lab 10's `Gpu::Wait` and `Gpu::ListReset`.

---

## Part 0: Why the object has to change

Lab 01's object is the header and then two fields of ours:

```cpp
struct Object {
  void **vtable;
  uint32_t bits;
  volatile long refs;

  IUnknown *host;      // +0x10
  const Class *cls;    // +0x18
};
```

That was fine while the title only *called* objects. It isn't any more: the title **reads** some objects' memory directly, with code compiled into it, and what it expects at `+0x10` depends on the class:

| Class | What the title reads past the header |
|---|---|
| command list | `+0x10` the list type, then at `+0x18` a "put" pointer and four limits its inline recording code compares against, and about 2 KiB of state after them |
| fence | `+0x10`, the fence's current value, read without calling `GetCompletedValue` |
| queue, allocator | `+0x10`, the list type |
| device | `+0x10` a GPU address, and at `+0x18` a byte the title tests before inlining a device call |

So the console's own fields come first, **per class**, and ours have to go after them. Two of ours move:

- **The host pointer** goes at an offset that depends on the class. The forwarding thunk reads it from there, so each class's thunks carry their own offset.
- **The class** can't sit in the object at all: there is no offset that's free in every class. It moves into the method table, one slot **before** slot 0. The title never reads `vtable[-1]`: it only indexes from 0.

That gives the whole lab its shape: change the object model (Part 1), then give each class its console layout (Parts 2–5), then the frame clock (Part 6).

---

## Part 1: The class in the table, the host where the class says

### The header

`include/D3D12X.h` keeps only the console's header, and helpers for what used to be fields:

```cpp
#pragma once
#include <d3d12.h>
#include <cstdint>

namespace HLE {
namespace D3D12X {
struct Class;

// The console's object header: what the title's inline code may read.
// Each class's own console fields follow it; ours come after those
// (Class::hostAt), and the class itself is in the slot before the vtable.
struct Object {
  void **vtable;
  uint32_t bits;      // device index in bits 0-2: 0
  volatile long refs;
};
static_assert(sizeof(Object) == 16, "the console's header is 16 bytes");

const Class *ClassOf(const void *object);
IUnknown *HostOf(const void *object);

template <typename T> T *Host(void *object) {
  return object ? (T *)HostOf(object) : nullptr;
}

// A console object for a host object, of the class whose interfaces include
// `riid`; takes the host reference. Null if no class matches.
void *Wrap(REFIID riid, IUnknown *host);

HRESULT CreateDevice(REFIID riid, void **device);
const char *Name(REFIID riid);
}
}
```

`Wrap` now returns `void *`: what it makes is a different structure per class.

### The class

In `D3D12X.cpp`, `Class` grows three fields, and its table gets the extra slot in front:

```cpp
// A console class: its interfaces, its method table, and where our fields
// start in its objects (after the console's own layout).
struct Class {
  const char *name;
  IID iid;
  std::vector<IID> also;
  int desktopSlots;           // slots that carry the desktop interface's names
  size_t hostAt;              // offset of the host object pointer
  size_t size;                // bytes of an object made by Wrap
  void (*destroy)(void *);    // the last Release; null: delete the host and the block
  std::vector<void *> slots;  // [0] the class, then the method table
  void **Table() { return slots.data() + 1; }
};

const Class *ClassOf(const void *object) {
  return object ? (const Class *)(*(void ***)object)[-1] : nullptr;
}

IUnknown *HostOf(const void *object) {
  const Class *c = ClassOf(object);
  return c ? *(IUnknown **)((const uint8_t *)object + c->hostAt) : nullptr;
}
```

An object's `vtable` is `c.Table()`, which is `slots.data() + 1`, so `vtable[-1]` is `slots[0]`, the class. Everywhere lab 01 wrote `c.vtable[i]`, write `c.Table()[i]`, and everywhere it read `self->cls`, call `ClassOf(self)`.

### The thunk reads the class's offset

Lab 01's `Forward` loads the host from `+0x10`. Now each class says where its host is, so the displacement becomes a parameter. The instruction is the same, `mov rcx, [rcx + disp32]`, with a 32-bit displacement:

```cpp
// Forward a slot's console method to the host object's same slot:
// replace `this` (rcx) with the host object, jump to its method.
static void *Forward(int slot, size_t hostAt) {
  uint8_t *p = Code(16);
  const uint8_t code[] = {
    0x48, 0x8B, 0x89,       // mov rcx, [rcx + disp32]
  };
  memcpy(p, code, sizeof(code));
  int32_t at = int32_t(hostAt);
  memcpy(p + 3, &at, 4);
  const uint8_t jump[] = {
    0x48, 0x8B, 0x01,       // mov rax, [rcx]
    0xFF, 0xA0              // jmp qword ptr [rax + disp32]
  };
  memcpy(p + 7, jump, sizeof(jump));
  int32_t offset = slot * 8;
  memcpy(p + 7 + sizeof(jump), &offset, 4);
  return p;
}
```

That's 16 bytes exactly: 7 for the load, 3 for the second load, 6 for the jump.

`Build` fills `slots` instead of `vtable`, puts the class in front, and passes the offset on:

```cpp
static void Build(Class &c, const char *const *names, std::initializer_list<int> forward) {
  c.slots.assign(SLOTS + 1, nullptr);
  c.slots[0] = &c;
  for(int i = 0; i < SLOTS; i++) {
    char label[128];
    if (names && i < c.desktopSlots) snprintf(label, sizeof label, "%s slot %d (desktop: %s)", c.name, i, names[i]);
    else snprintf(label, sizeof label, "%s slot %d (console)", c.name, i);
    c.Table()[i] = Probe(_strdup(label));
  }
  for (int i : forward) c.Table()[i] = Forward(i, c.hostAt);
}
```

`names` may now be null: some classes in later labs have no desktop name table worth keeping.

> **Two things that look harmless and aren't.** `Code` is called from many threads once lists exist (every class is built on first use). Give it a `std::mutex`. And the probe of a frame loop says the same thing sixty times a second: in `ProbeHit`, keep a count per label and say each one at most three times. The full versions are in this lab's listing at the end of Part 5.

### Making and releasing objects

Every object is now `size` bytes of zeroes with the header set:

```cpp
// A zeroed object of class `c`: the header, the console's fields, ours.
static void *New(Class &c) {
  void *o = ::operator new(c.size);
  memset(o, 0, c.size);
  Object *h = (Object *)o;
  h->vtable = c.Table();
  h->refs = 1;
  return o;
}

static Class *ClassFor(REFIID riid) {
  for(Class *c : classes) {
    bool match = riid == c->iid;
    for(const IID &base : c->also) match = match || riid == base;
    if(match) return c;
  }
  return nullptr;
}

void *Wrap(REFIID riid, IUnknown *host) {
  std::call_once(built, BuildAll);
  Class *c = ClassFor(riid);
  if(!c || c == &device || c == &list || c == &fence) {
    fprintf(stderr, "[probe] no class to wrap ");
    PrintGuid(riid);
    fprintf(stderr, "\n");
    host->Release();
    return nullptr;
  }
  IUnknown *as = nullptr;
  HRESULT hr = host->QueryInterface(c->iid, (void **)&as);
  host->Release();
  if(FAILED(hr)) {
    fprintf(stderr, "[fail] the host object is no %s\n", c->name);
    return nullptr;
  }
  void *o = New(*c);
  *(IUnknown **)((uint8_t *)o + c->hostAt) = as;
  return o;
}
```

`Wrap` refuses the device, lists and fences: those aren't wrappers around a host object of the same interface, and each is made by its own creator below. Later labs add their own classes to that list.

**Where `ClassFor` and `Wrap` go:** at the end of `D3D12X.cpp`, after `BuildAll` and `classes[]`. They name the classes (`device`, `list`, `fence`) that Parts 2, 4 and 5 define further down, and C++ needs a name declared before it's used: written here, before those parts, the compiler stops with `'list': undeclared identifier`. Until a part has made its class, leave that comparison out, and add it with the class.

`Release` asks the class how to destroy, since only it knows what its fields own:

```cpp
static ULONG STDMETHODCALLTYPE Release(Object *self) {
  ULONG n = InterlockedDecrement(&self->refs);
  if(n == 0) {
    const Class *c = ClassOf(self);
    if(c->destroy) {
      c->destroy(self);
    } else {
      if(IUnknown *host = HostOf(self)) host->Release();
      ::operator delete(self);
    }
  }
  return n;
}
```

`QueryInterface` changes only in where it finds the class: `const Class *c = ClassOf(self);` at the top, and `c->` for every `self->cls->`.

---

## Part 2: The device's 0x58 bytes

The device is the one object the title reads most: at `+0x18` there is a byte it tests **before every device call it could inline**. Non-zero means "this device wants its methods called", and the title calls. Zero means "write the packet yourself", and it does, into memory we never see. In lab 01 that byte was the low byte of `cls`, a pointer, non-zero by luck. Make it non-zero on purpose:

```cpp
// The console's device: 0x58 bytes the title reads, then ours.
struct Device {
  Object header;
  uint64_t nullConstantBuffer;  // +0x10: the GPU address of a null constant buffer (none yet)
  uint32_t outOfLine[16];       // +0x18: byte 0 non-zero, so the title calls what it would inline
  ID3D12Device *host;           // +0x58: ours
};
static_assert(offsetof(Device, outOfLine) == 0x18 && offsetof(Device, host) == 0x58, "the console's device");

static Device theDevice;

static void *TheDevice() { return &theDevice; }

static ID3D12Device *HostDevice() { return theDevice.host; }
```

There's one device for the process, so it's a static, never freed:

```cpp
static void Kept(void *) {}   // the one device lives as long as the process

HRESULT CreateDevice(REFIID riid, void **out) {
  std::call_once(built, BuildAll);
  if(!Gpu::device && !Gpu::Init()) return E_FAIL;
  if(!theDevice.host) {
    theDevice.header.vtable = device.Table();
    theDevice.header.refs = 1;
    theDevice.outOfLine[0] = 1;
    theDevice.host = Gpu::device;
    Gpu::device->AddRef();
  }
  return QueryInterface(&theDevice.header, riid, out);
}
```

Every device method that used `self->host` now uses `HostDevice()`, and can take `void *` for `self`. For example:

```cpp
static HRESULT STDMETHODCALLTYPE CreateCommandAllocator(void *, D3D12_COMMAND_LIST_TYPE type, REFIID riid,
                                                        void **out) {
  HRESULT hr = HostDevice()->CreateCommandAllocator(type, riid, out);
  hr = Out(hr, riid, out);
  if(SUCCEEDED(hr)) ((Allocator *)*out)->kind = type;
  return hr;
}
```

The device's class says where its host is:

```cpp
static Class device{"ID3D12Device", __uuidof(ID3D12Device11),
                    {/* lab 01's twelve base interfaces */},
                    44, offsetof(Device, host), sizeof(Device), Kept, {}};
```

And **every child's slot 7, `GetDevice`**, returns this device. The host's `GetDevice` would hand the title the host device (lab 01, exercise 1.1):

```cpp
// A child's GetDevice (slot 7): (riid, out), the one device.
static HRESULT STDMETHODCALLTYPE GetDevice(void *, REFIID riid, void **out) {
  return QueryInterface(&theDevice.header, riid, out);
}
```

---

## Part 3: Queues and allocators

Both carry their list type right after the header, where the title reads it:

```cpp
// The title reads the queue's list type right after the header.
struct Queue {
  Object header;
  uint32_t kind;                // +0x10
  uint32_t pad;
  ID3D12CommandQueue *host;     // +0x18: ours
  D3D12_COMMAND_QUEUE_DESC desc;
};

struct Allocator {
  Object header;
  uint32_t kind;                    // +0x10
  uint32_t pad;
  ID3D12CommandAllocator *host;     // +0x18: ours
};
```

The queue keeps its description: `GetDesc` answers from it, and a queue made by `CreateCommandQueueX` has no desktop description of its own to forward to.

```cpp
static D3D12_COMMAND_QUEUE_DESC *QueueGetDesc(Queue *self, D3D12_COMMAND_QUEUE_DESC *ret) {
  *ret = self->desc;
  return ret;
}
```

Both creators set the fields after `Out` has wrapped the host queue:

```cpp
static HRESULT STDMETHODCALLTYPE CreateCommandQueue(void *, const D3D12_COMMAND_QUEUE_DESC *desc,
                                                    REFIID riid, void **out) {
  HRESULT hr = HostDevice()->CreateCommandQueue(desc, riid, out);
  fprintf(stderr, "[d3d12x] CreateCommandQueue(type %d, priority %d, flags 0x%x) -> 0x%08lx\n", desc->Type,
          desc->Priority, desc->Flags, hr);
  hr = Out(hr, riid, out);
  if(SUCCEEDED(hr)) {
    ((Queue *)*out)->kind = desc->Type;
    ((Queue *)*out)->desc = *desc;
  }
  return hr;
}

// Device slot 48: the host picks engines itself, so the queue is made as on PC.
static HRESULT STDMETHODCALLTYPE CreateCommandQueueX(void *, const QueueDescX *desc, REFIID riid, void **out) {
  D3D12_COMMAND_QUEUE_DESC host = {desc->type, 0, desc->flags, 0};
  HRESULT hr = HostDevice()->CreateCommandQueue(&host, riid, out);
  fprintf(stderr, "[d3d12x] CreateCommandQueueX(type %d, flags 0x%x, engine/pipe %u, queue %u) -> 0x%08lx\n",
    desc->type, desc->flags, desc->engineOrPipe, desc->queue, hr);
  hr = Out(hr, riid, out);
  if(SUCCEEDED(hr)) {
    ((Queue *)*out)->kind = desc->type;
    ((Queue *)*out)->desc = host;
  }
  return hr;
}
```

The classes:

```cpp
static Class queue{"ID3D12CommandQueue", __uuidof(ID3D12CommandQueue), pageable, 14, offsetof(Queue, host),
                   sizeof(Queue), nullptr, {}};
static Class allocator{"ID3D12CommandAllocator", __uuidof(ID3D12CommandAllocator), pageable, 9,
                       offsetof(Allocator, host), sizeof(Allocator), nullptr, {}};
```

The descriptor heap still wraps a host heap until lab 04 makes it title memory. Give it the plainest layout, the host right after the header, and have its lab 01 methods find the host with `HostOf(self)`:

```cpp
// Until lab 04: a host descriptor heap behind the header.
struct WrappedHeap {
  Object header;
  IUnknown *host;   // +0x10
};

static Class descriptorHeap{"ID3D12DescriptorHeap", __uuidof(ID3D12DescriptorHeap), pageable, 11,
                            offsetof(WrappedHeap, host), sizeof(WrappedHeap), nullptr, {}};
```

The same goes for lab 01's `GetResourceAllocationInfo`: it reads the host device with `HostDevice()` now (lab 03 replaces it).

The queue's `desktopSlots` drops from 19 to **14**. This title is built against the newer console headers (lab 01's queue slots already showed it), where every queue slot from 14 on sits two later than the desktop's. Labelling slots 14 and up with desktop names would only mislead.

---

## Part 4: Fences the title can read

A console fence's value lives at `+0x10`, and the title reads it there to see whether work has finished, without calling anything. A host fence can't give it that: its value is in the driver. So a fence is **ours entirely**, a 64-bit value in memory:

```cpp
// A fence is a 64-bit value the title also reads straight from memory, at
// +0x10. Queues finish their work before they return (ExecuteCommandLists
// waits), so a queue's Signal completes at once, as the title's own do.
struct Fence {
  Object header;
  std::atomic<uint64_t> value;      // +0x10: the title reads it here
  uint32_t flags;
  uint32_t pad;
  IUnknown *host;                   // +0x20: none
  std::mutex lock;
  std::vector<std::pair<uint64_t, HANDLE>> waiters;   // events waiting for a value
};
static_assert(offsetof(Fence, value) == 0x10, "the title reads a fence's value at +0x10");
```

Why can a software fence work at all? Because of Part 5's submission rule: **a queue's `ExecuteCommandLists` waits for its work before it returns**. So by the time the title signals a fence on a queue, everything before the signal has finished, and the signal can complete at once. A fence becomes a value and a list of events to set:

```cpp
static void FenceSet(Fence *f, uint64_t value) {
  std::lock_guard<std::mutex> hold(f->lock);
  f->value.store(value, std::memory_order_release);
  for(size_t i = 0; i < f->waiters.size();) {
    if(f->waiters[i].first <= value) {
      SetEvent(f->waiters[i].second);
      f->waiters.erase(f->waiters.begin() + i);
    } else {
      i++;
    }
  }
}

static UINT64 STDMETHODCALLTYPE FenceCompleted(Fence *self) {
  return self->value.load(std::memory_order_acquire);
}

static HRESULT STDMETHODCALLTYPE FenceSetEvent(Fence *self, UINT64 value, HANDLE event) {
  std::lock_guard<std::mutex> hold(self->lock);
  if(self->value.load() >= value) {
    if(event) SetEvent(event);
    return S_OK;
  }
  if(!event) {
    // A null event means "block until then": nothing on our side signals
    // later except the title, so wait on a private event.
    HANDLE e = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    self->waiters.push_back({value, e});
    self->lock.unlock();
    WaitForSingleObject(e, INFINITE);
    CloseHandle(e);
    self->lock.lock();
    return S_OK;
  }
  self->waiters.push_back({value, event});
  return S_OK;
}

static HRESULT STDMETHODCALLTYPE FenceSignal(Fence *self, UINT64 value) {
  FenceSet(self, value);
  return S_OK;
}

static D3D12_FENCE_FLAGS STDMETHODCALLTYPE FenceFlags(Fence *self) {
  return (D3D12_FENCE_FLAGS)self->flags;
}

// Fence slot 12: the GPU address of the value (lists write it there).
static UINT64 STDMETHODCALLTYPE FenceGpuAddress(void *fence) {
  return (UINT64) & ((Fence *)fence)->value;
}

static void FenceDestroy(void *o) {
  ((Fence *)o)->~Fence();
  ::operator delete(o);
}
```

`FenceSetEvent` with a null event blocks, and it has to give up the lock while it does, or the signal that would wake it could never take the lock. Slot 12 is console-only: it hands out the value's address so a list can write a value there (lab 09 makes those writes happen).

The fence is made by its own creator, not `Wrap` (it has a mutex and a vector to construct):

```cpp
static HRESULT STDMETHODCALLTYPE CreateFence(void *, UINT64 initial, D3D12_FENCE_FLAGS flags, REFIID riid,
                                             void **out) {
  std::call_once(built, BuildAll);
  if(!ClassFor(riid) || ClassFor(riid) != &fence) {
    *out = nullptr;
    return E_NOINTERFACE;
  }
  Fence *f = new (::operator new(sizeof(Fence))) Fence();
  f->header.vtable = fence.Table();
  f->header.bits = 0;
  f->header.refs = 1;
  f->value.store(initial);
  f->flags = flags;
  f->host = nullptr;
  *out = f;
  return S_OK;
}
```

and the queue signals and waits on it directly:

```cpp
// Slot 16: Signal(fence, value).
static HRESULT STDMETHODCALLTYPE QueueSignal(Queue *, Fence *fence, UINT64 value) {
  if(fence) FenceSet(fence, value);
  return S_OK;
}

// Slot 17: Wait(fence, value): the queue waits on the GPU. Our queues have
// finished all earlier work already; a value no one has reached yet would
// mean waiting for a later signal, which we don't hold back for yet.
static HRESULT STDMETHODCALLTYPE QueueWait(Queue *, Fence *fence, UINT64 value) {
  if(fence && fence->value.load() < value) {
    static std::atomic<int> said;
    if(said++ < 8) {
      fprintf(stderr, "[d3d12x] queue Wait(fence %p, %llu) before it's reached (at %llu): not held back\n",
              (void *)fence, (unsigned long long)value, (unsigned long long)fence->value.load());
    }
  }
  return S_OK;
}

// Slot 18: GetTimestampFrequency.
static HRESULT STDMETHODCALLTYPE QueueTimestampFrequency(Queue *self, UINT64 *out) {
  return self->host->GetTimestampFrequency(out);
}
```

> **The memory architecture still holds.** A software fence changes *when the title learns* that work is done, not *where data lives*. Submissions still go through memory lab 09's `Gpu::Execute`, and the wait still happens per submission (lab 10). Nothing here copies a title buffer.

---

## Part 5: The command list

### What the title's recording code reads

The console's command list is recorded with code compiled into the title: to record a draw, it writes the GPU's packet straight into the list's memory at the **put** pointer, as long as the put pointer is below a **limit**. Past the limit, it calls the list's method instead, which on the console makes room and returns. So:

> Keep the put pointer and every limit at **zero**. Every inline check fails, and every command comes to the table as a call that you can translate. You never parse a packet.

The layout, as far as the inline code reads it:

```cpp
// What the title's inline recording code reads. The put pointer and every
// limit stay zero, so each inline check fails and every command comes to the
// table as a call.
struct List {
  Object header;
  uint32_t kind;                    // +0x10
  uint32_t pad;
  uint64_t put[5];                  // +0x18: put, plain, draw, API and unbiased API limits
  uint32_t reserved[64];
  uint32_t graphicsRoot[128];       // the inline code's packet state; unused by us
  uint32_t computeRoot[128];
  uint32_t pipelineShadow[8];
  uint32_t newer[256];              // newer titles write past 0x544
  ID3D12GraphicsCommandList *host;  // ours, after the console's layout
  Allocator *allocator;
  bool open;
  struct Ours *ours;                // what the list keeps until it's reset
};
static_assert(offsetof(List, put) == 0x18, "put pointer");
static_assert(offsetof(List, host) == 0x960, "our fields follow the console's");
```

The arrays after the limits are state the inline code keeps for itself: root-argument headers per root parameter, a copy of the bound pipeline's packet, and on newer titles more past `+0x544`. We never read them, but the title writes into them, so they have to be there: put `host` any earlier and the title overwrites it. `0x960` leaves room past everything this title writes.

`Ours` holds what later labs keep per list (memory writes in lab 09, upload memory). Start it empty:

```cpp
struct Ours {
};
```

### Making lists

`CreateCommandListX` (device slot 73, lab 01's stop) and the desktop's `CreateCommandList` (slot 12) both come here. The host list is real: commands are translated into it.

```cpp
struct ListDescX {
  uint32_t type;
  uint32_t flags;
  uint32_t nodeMask;
  uint32_t barrierBatch;
};

static HRESULT NewList(uint32_t kind, Allocator *alloc, REFIID riid, void **out) {
  std::call_once(built, BuildAll);
  *out = nullptr;
  if(!alloc || ClassOf(alloc) != &allocator) return E_INVALIDARG;
  if(ClassFor(riid) != &list) {
    fprintf(stderr, "[probe] CreateCommandList for ");
    PrintGuid(riid);
    fprintf(stderr, " -> E_NOINTERFACE\n");
    return E_NOINTERFACE;
  }
  ID3D12GraphicsCommandList *host = nullptr;
  HRESULT hr = HostDevice()->CreateCommandList(0, (D3D12_COMMAND_LIST_TYPE)kind, alloc->host, nullptr,
                                               IID_PPV_ARGS(&host));
  if(FAILED(hr)) return hr;
  List *l = (List *)New(list);
  l->kind = kind;
  l->host = host;
  l->allocator = alloc;
  l->open = true;   // made recording, as on PC
  l->ours = new Ours();
  *out = l;
  return S_OK;
}

// Device slot 12: the desktop's CreateCommandList.
static HRESULT STDMETHODCALLTYPE CreateCommandList(void *, UINT, D3D12_COMMAND_LIST_TYPE type,
                                                   Allocator *allocator, void *, REFIID riid, void **out) {
  return NewList(type, allocator, riid, out);
}

// Device slot 73: CreateCommandListX, the type in a description.
static HRESULT STDMETHODCALLTYPE CreateCommandListX(void *, const ListDescX *desc, Allocator *allocator, void *,
                                                    REFIID riid, void **out) {
  if(!desc) return E_INVALIDARG;
  HRESULT hr = NewList(desc->type, allocator, riid, out);
  fprintf(stderr, "[d3d12x] CreateCommandListX(type %u, flags 0x%x, nodes 0x%x, batch %u) -> 0x%08lx\n",
          desc->type, desc->flags, desc->nodeMask, desc->barrierBatch, hr);
  return hr;
}

static void ListDestroy(void *o) {
  List *l = (List *)o;
  if(l->host) l->host->Release();
  delete l->ours;
  ::operator delete(o);
}
```

The `New` zeroes the put pointer and limits, which is all "every command is a call" needs.

### The list's interfaces

The title asks for the console's own list interface, `c3827890-4024-474c-98cf-645b51dc4874`, and its list answers for the desktop's list interfaces up to the third, and two more console ones:

```cpp
static constexpr IID consoleList6 = {0xc3827890, 0x4024, 0x474c, {0x98, 0xcf, 0x64, 0x5b, 0x51, 0xdc, 0x48, 0x74}};
static constexpr IID consoleList5 = {0x55050859, 0x4024, 0x474c, {0x98, 0xcf, 0x64, 0x5b, 0x51, 0xdc, 0x48, 0x74}};
static constexpr IID consoleList4 = {0x8754318e, 0xd3a9, 0x4541, {0x98, 0xcf, 0x64, 0x5b, 0x50, 0xdc, 0x48, 0x74}};

static Class list{"ID3D12GraphicsCommandList", consoleList6,
                  {__uuidof(ID3D12Object), __uuidof(ID3D12DeviceChild), __uuidof(ID3D12CommandList),
                   __uuidof(ID3D12GraphicsCommandList), __uuidof(ID3D12GraphicsCommandList1),
                   __uuidof(ID3D12GraphicsCommandList2), __uuidof(ID3D12GraphicsCommandList3), consoleList4,
                   consoleList5},
                  59, offsetof(List, host), sizeof(List), ListDestroy, {}};
```

### Newer slots

The list has the same "newer title" shift as the queue, at a different place: **every list slot from 59 on is two later** than in older titles. Number list methods the way the desktop and older titles do, and let one function shift them:

```cpp
// This title's lists and queues are the newer layout: list slots from 59 on
// and queue slots from 14 on are two later than in older titles.
static int ListSlot(int older) { return older >= 59 ? older + 2 : older; }
```

### Close, Reset, and the first commands

```cpp
static D3D12_COMMAND_LIST_TYPE STDMETHODCALLTYPE ListType(List *self) {
  return (D3D12_COMMAND_LIST_TYPE)self->kind;
}

static HRESULT STDMETHODCALLTYPE ListClose(List *self) {
  if(!self->open) return S_OK;
  self->open = false;
  HRESULT hr = self->host->Close();
  if(FAILED(hr)) fprintf(stderr, "[fail] list Close -> 0x%08lx\n", hr);
  return hr;
}

static HRESULT STDMETHODCALLTYPE ListReset(List *self, Allocator *allocator, void *) {
  if(allocator) self->allocator = allocator;
  Gpu::ListReset(self->host);
  HRESULT hr = self->host->Reset(self->allocator->host, nullptr);
  self->open = SUCCEEDED(hr);
  if(FAILED(hr)) fprintf(stderr, "[fail] list Reset -> 0x%08lx\n", hr);
  return hr;
}

// ResetX: (allocator, pipeline, flags); the flags tune console command memory.
static HRESULT STDMETHODCALLTYPE ListResetX(List *self, Allocator *allocator, void *pipeline, UINT) {
  return ListReset(self, allocator, pipeline);
}

// Pipeline syncs at the top and bottom of the pipe: (flags, control, address,
// size). The host orders nothing between dispatches by itself, so a sync is
// a UAV barrier on everything.
static void STDMETHODCALLTYPE ListSync(List *self, UINT, UINT, UINT64, UINT64) {
  if(!self->open) return;
  D3D12_RESOURCE_BARRIER b = {};
  b.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
  self->host->ResourceBarrier(1, &b);
}

// Accepted and ignored; S_OK for callers that check.
static HRESULT STDMETHODCALLTYPE Ignored(void *) { return S_OK; }
```

`Close` is idempotent: the submission (below) closes every list it's given, and a list the title closed already stays closed. `Reset` tells memory lab 10's `Gpu::ListReset` the host list is being reused, so the copy-back bookkeeping for its last submission is dropped.

The **syncs** are the first list calls this title makes: two console commands that order the GPU's work (older slots 129 and 130, so 131 and 132 here). The console GPU runs dispatches back to back unless told to wait; the host's D3D12 orders work the same way and is told with barriers. A UAV barrier on every resource is the safe translation.

### Submitting

```cpp
// The host lists of the title's lists.
static std::vector<ID3D12CommandList *> HostLists(UINT count, List *const *lists) {
  std::vector<ID3D12CommandList *> host;
  for(UINT i = 0; i < count; i++) {
    if(!lists[i]) continue;
    ListClose(lists[i]);   // a list the title closed already stays closed
    host.push_back(lists[i]->host);
  }
  return host;
}

// Slot 10: ExecuteCommandLists. Through the memory system's Execute (it
// uploads what the lists read first), then waited for: the work is done
// when this returns, so a Signal after it completes at once.
static void STDMETHODCALLTYPE QueueExecute(Queue *self, UINT count, List *const *lists) {
  std::vector<ID3D12CommandList *> host = HostLists(count, lists);
  if(host.empty()) return;
  uint64_t done = Gpu::Execute(host.data(), uint32_t(host.size()));
  Gpu::Wait(done);
  (void)self;
}

// Slot 35: the frame-token submission (count, lists, token, flags).
static void STDMETHODCALLTYPE QueueExecuteX(Queue *self, UINT count, List *const *lists, UINT64, UINT) {
  QueueExecute(self, count, lists);
}

// Markers (slots 11-13): nothing to do.
static void STDMETHODCALLTYPE QueueMarker(Queue *, UINT, const void *, UINT) {}
```

Every submission goes to `Gpu::queue` through `Gpu::Execute`, whichever title queue it came from: the memory system has one host queue and one fence, and refreshes the mirrors of every region before each submission (memory lab 09). Waiting at once costs overlap between the CPU and GPU. It buys simplicity everywhere else: fences, memory writes (lab 09) and present (lab 10) can all assume the work before them is done. That trade can be revisited once frames are drawn; until then, nothing needs the overlap.

### The table

Write each class's table in `BuildAll`. The device's slots so far:

```cpp
  Build(device, D3D12Device11Names, {});
  device.Table()[7] = Forward(7, device.hostAt);   // GetNodeCount
  device.Table()[8] = (void *)&CreateCommandQueue;
  device.Table()[9] = (void *)&CreateCommandAllocator;
  device.Table()[12] = (void *)&CreateCommandList;
  device.Table()[14] = (void *)&CreateDescriptorHeap;
  device.Table()[25] = (void *)&GetResourceAllocationInfo;
  device.Table()[26] = (void *)&GetCustomHeapProperties;
  device.Table()[36] = (void *)&CreateFence;
  device.Table()[48] = (void *)&CreateCommandQueueX;
  device.Table()[73] = (void *)&CreateCommandListX;
```

Lab 01 forwarded 3, 4, 6 (private data, `SetName`), 13 (`CheckFeatureSupport`) and 15 (descriptor sizes) to the host device. Leave them probing for now: lab 04 makes descriptors ours and lab 07 answers features as the console. With no forwards, nothing passes a title argument to the host by mistake.

The queue's, the allocator's and the fence's:

```cpp
  Build(queue, D3D12CommandQueueNames, {});
  queue.Table()[7] = (void *)&GetDevice;
  queue.Table()[10] = (void *)&QueueExecute;
  for(int i : {11, 12, 13}) queue.Table()[i] = (void *)&QueueMarker;
  queue.Table()[16] = (void *)&QueueSignal;
  queue.Table()[17] = (void *)&QueueWait;
  queue.Table()[18] = (void *)&QueueTimestampFrequency;
  queue.Table()[28] = (void *)&QueueGetDesc;
  queue.Table()[35] = (void *)&QueueExecuteX;

  Build(allocator, D3D12CommandAllocatorNames, {3, 4, 6, 8});
  allocator.Table()[7] = (void *)&GetDevice;
  allocator.Table()[9] = (void *)&Ignored;   // an allocation callback

  fence.also.push_back(__uuidof(ID3D12Fence));
  Build(fence, D3D12Fence1Names, {});
  fence.Table()[7] = (void *)&GetDevice;
  fence.Table()[8] = (void *)&FenceCompleted;
  fence.Table()[9] = (void *)&FenceSetEvent;
  fence.Table()[10] = (void *)&FenceSignal;
  fence.Table()[11] = (void *)&FenceFlags;
  fence.Table()[12] = (void *)&FenceGpuAddress;
  for(int i : {3, 4, 5, 6}) fence.Table()[i] = (void *)&Ignored;   // private data, names
```

The allocator still forwards slot 8, `Reset`: it takes no title arguments, and resetting the host allocator is exactly what the title means.

And the list's:

```cpp
  Build(list, D3D12GraphicsCommandList7Names, {});
  list.Table()[7] = (void *)&GetDevice;
  list.Table()[8] = (void *)&ListType;
  list.Table()[9] = (void *)&ListClose;
  list.Table()[10] = (void *)&ListReset;
  list.Table()[ListSlot(129)] = (void *)&ListSync;   // top of pipe
  list.Table()[ListSlot(130)] = (void *)&ListSync;   // bottom of pipe
  list.Table()[ListSlot(137)] = (void *)&ListResetX;
  for(int i : {3, 4, 5, 6}) list.Table()[i] = (void *)&Ignored;
```

`D3D12GraphicsCommandList7Names` comes from lab 01's name generator: add `ID3D12GraphicsCommandList7` to the interfaces it emits and rerun it. Its names are only labels for the probe, and past slot 59 they are two off for this title; the probe line says the slot number, which is what you trust.

Finish `BuildAll` as in lab 01, with `QueryInterface`, `AddRef` and `Release` in slots 0–2 of every class, and add the list to `classes[]`.

---

## Part 6: The frame clock

Run it. The title makes its lists, records syncs, submits, and then calls four device slots it has never called: **78, 79, 80 and 81**. They come as a set, each with a small integer first:

```
[probe] ID3D12Device slot 78 (console)( ... ) -> E_NOTIMPL
```

These are the console's **frame pacing** calls. A console title doesn't spin on present: it asks the system to wake it at the right moment of each frame.

| Slot | Call | Arguments |
|---|---|---|
| 78 | `SetFrameIntervalX` | output, interval in microseconds, period, flags |
| 79 | `ScheduleFrameEventX` | event kind, offset, list, flags |
| 80 | `WaitFrameEventX` | event kind, timeout in ms, list, flags, token out |
| 81 | frame statistics | token, kinds, count, out |

The event kinds are 0, the frame's **origin** (the moment a new frame starts), 1 vertical blank, and 2 flip. The title waits for an origin, and the origin hands it a **token**, the frame's number, which it later presents with.

### A clock that ticks once per interval

What the title needs is simple to say: *waits for an event end once per interval, never twice on the same tick, and the origin gives out a new token each frame.* So keep one clock, started by the interval:

```cpp
// A clock that ticks once per frame interval, started by the first interval
// the title sets. Each event kind (0 frame origin, 1 vblank, 2 flip) happens
// once per tick, so two waits for one kind never end on the same tick. The
// origin's waits hand out the frame's token, its number.
static std::mutex frameLock;
static LARGE_INTEGER frameStart, frameFrequency;
static uint64_t frameIntervalUs = 16667;
static uint64_t frameFirstTick;
static uint64_t frameLastTick[3];
static std::atomic<uint64_t> frameNumber;

static uint64_t NowUs() {
  LARGE_INTEGER now;
  QueryPerformanceCounter(&now);
  return uint64_t((now.QuadPart - frameStart.QuadPart) * 1000000 / frameFrequency.QuadPart);
}

static void FrameClockStart() {
  if(!frameFrequency.QuadPart) QueryPerformanceFrequency(&frameFrequency);
  QueryPerformanceCounter(&frameStart);
}

// Slot 78, SetFrameIntervalX(output, interval in us, period, flags).
static HRESULT STDMETHODCALLTYPE SetFrameIntervalX(void *, void *, UINT intervalUs, UINT, UINT) {
  std::lock_guard<std::mutex> hold(frameLock);
  uint64_t first = 0;
  for(uint64_t t : frameLastTick) first = t > first ? t : first;
  frameFirstTick = first;
  frameIntervalUs = intervalUs ? intervalUs : 16667;
  FrameClockStart();
  fprintf(stderr, "[d3d12x] SetFrameIntervalX(%u us) -> S_OK\n", intervalUs);
  return S_OK;
}

// Slot 79, ScheduleFrameEventX(kind, offset, list, flags): every event is at the tick.
static HRESULT STDMETHODCALLTYPE ScheduleFrameEventX(void *, UINT, UINT, const void *, UINT) {
  return S_OK;
}
```

A new interval restarts the clock **after** the last tick any kind has reached, so a change of interval never makes a tick come round again.

### Waiting for an event

```cpp
// Slot 80, WaitFrameEventX(kind, timeout in ms, list, flags, token out).
// S_FALSE when the timeout comes first; flag 2 asks for a token anyway.
static HRESULT STDMETHODCALLTYPE WaitFrameEventX(void *, UINT kind, UINT timeoutMs, const void *, UINT flags,
                                                 UINT64 *token) {
  uint64_t tick, waitUs;
  {
    std::lock_guard<std::mutex> hold(frameLock);
    if(!frameFrequency.QuadPart) FrameClockStart();
    uint64_t &last = frameLastTick[kind < 3 ? kind : 2];
    uint64_t now = NowUs();
    tick = frameFirstTick + now / frameIntervalUs + 1;
    if(tick <= last) tick = last + 1;
    uint64_t at = (tick - frameFirstTick) * frameIntervalUs;
    waitUs = at > now ? at - now : 0;
  }
  HRESULT hr = S_OK;
  uint64_t limitUs = uint64_t(timeoutMs) * 1000;
  if(waitUs > limitUs) {
    Sleep(timeoutMs);
    hr = S_FALSE;
  } else {
    if(waitUs) Sleep(DWORD((waitUs + 999) / 1000));
    std::lock_guard<std::mutex> hold(frameLock);
    uint64_t &last = frameLastTick[kind < 3 ? kind : 2];
    if(tick > last) last = tick;
  }
  if(kind == 0 && (hr == S_OK || (flags & 2))) {
    uint64_t frame = ++frameNumber;
    if(token) *token = frame;
  }
  return hr;
}

// Slot 81, frame statistics (token, kinds, count, out): none to give.
static HRESULT STDMETHODCALLTYPE FrameStatisticsX(void *, UINT64, UINT, UINT *count, void *) {
  if(count) *count = 0;
  return S_OK;
}
```

The next tick is the first one after now, but never one this kind has already reached: two threads waiting on the origin get consecutive frames, not the same one twice. A timeout of 0 is a poll: it returns `S_FALSE` at once unless the tick is now. The title polls the origin like that, with flag 2, to take a token without waiting; that's why the token is handed out on `S_FALSE` when flag 2 is set.

Statistics have nothing to report: no frame has been shown yet (lab 10 shows them), and an empty answer is valid.

```cpp
  device.Table()[78] = (void *)&SetFrameIntervalX;
  device.Table()[79] = (void *)&ScheduleFrameEventX;
  device.Table()[80] = (void *)&WaitFrameEventX;
  device.Table()[81] = (void *)&FrameStatisticsX;
```

---

## Part 7: Run it

```
[d3d12x] CreateCommandListX(type 0, flags 0x6, nodes 0x1, batch 0) -> 0x00000000
[d3d12x] CreateCommandListX(type 2, flags 0x6, nodes 0x1, batch 0) -> 0x00000000
...
[d3d12x] SetFrameIntervalX(33333 us) -> S_OK
```

The title makes its lists, a pair per recording thread, and sets a 30 Hz interval. It records, submits and paces. Then it reaches for the first thing a frame needs that we don't have yet: **memory for its resources**. The probe names device slot 27 (`CreateCommittedResource`) or 76, the console's own committed creation. That's lab 03.

---

## Part 8: Tests

Add a class to `WolfhoundTests/GpuTests.cpp`. It reuses lab 01's way of calling: `HleFind` for the export, then slots.

```cpp
// GPU lab 02: console layouts, lists, fences, the frame clock.
TEST_CLASS(LabGpu02Lists) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  static void *Device() {
    using Create = HRESULT(WINAPI *)(void *, const void *, REFIID, void **);
    auto create = (Create)HLE::HleFind("d3d12_xs.dll", "D3D12XboxCreateDevice");
    void *device = nullptr;
    Assert::AreEqual(S_OK, create(nullptr, nullptr, __uuidof(ID3D12Device11), &device));
    return device;
  }

  static void Release(void *object) { Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(object, 2)(object); }

  static void *Allocator(void *device) {
    using Create = HRESULT(STDMETHODCALLTYPE *)(void *, D3D12_COMMAND_LIST_TYPE, REFIID, void **);
    void *allocator = nullptr;
    Assert::AreEqual(S_OK, Slot<Create>(device, 9)(device, D3D12_COMMAND_LIST_TYPE_DIRECT,
                                                   __uuidof(ID3D12CommandAllocator), &allocator));
    return allocator;
  }

 public:
  TEST_METHOD(TheDeviceAsksForCalls) {
    void *device = Device();
    Assert::AreNotEqual(0, int(((uint8_t *)device)[0x18]), L"byte 0x18 non-zero: the title calls, not inlines");
    Release(device);
  }

  TEST_METHOD(TheClassIsBeforeSlotZero) {
    void *device = Device();
    Assert::IsNotNull(HLE::D3D12X::ClassOf(device));
    Assert::IsTrue(HLE::D3D12X::HostOf(device) != nullptr, L"the host device, where the class says");
    Release(device);
  }

  TEST_METHOD(ListsComeWithEveryLimitAtZero) {
    void *device = Device();
    void *allocator = Allocator(device);
    struct ListDescX { UINT type, flags, nodeMask, batch; } desc{0, 6, 1, 0};
    using CreateX = HRESULT(STDMETHODCALLTYPE *)(void *, const ListDescX *, void *, void *, REFIID, void **);
    static constexpr IID consoleList6 = {0xc3827890, 0x4024, 0x474c,
                                         {0x98, 0xcf, 0x64, 0x5b, 0x51, 0xdc, 0x48, 0x74}};
    void *list = nullptr;
    Assert::AreEqual(S_OK, Slot<CreateX>(device, 73)(device, &desc, allocator, nullptr, consoleList6, &list));
    Assert::AreEqual(0u, *(uint32_t *)((uint8_t *)list + 0x10), L"the list type at +0x10");
    for(int i = 0; i < 5; i++) Assert::AreEqual(0ull, ((uint64_t *)((uint8_t *)list + 0x18))[i]);
    using Close = HRESULT(STDMETHODCALLTYPE *)(void *);
    Assert::AreEqual(S_OK, Slot<Close>(list, 9)(list));
    Release(list);
    Release(allocator);
    Release(device);
  }

  TEST_METHOD(AFenceIsAValueInMemory) {
    void *device = Device();
    using Create = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64, D3D12_FENCE_FLAGS, REFIID, void **);
    void *fence = nullptr;
    Assert::AreEqual(S_OK, Slot<Create>(device, 36)(device, 5, D3D12_FENCE_FLAG_NONE, __uuidof(ID3D12Fence), &fence));
    Assert::AreEqual(5ull, *(uint64_t *)((uint8_t *)fence + 0x10), L"the title reads +0x10");
    using Signal = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64);
    Slot<Signal>(fence, 10)(fence, 9);
    using Completed = UINT64(STDMETHODCALLTYPE *)(void *);
    Assert::AreEqual(9ull, Slot<Completed>(fence, 8)(fence));
    HANDLE e = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    using SetEventOn = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64, HANDLE);
    Slot<SetEventOn>(fence, 9)(fence, 12, e);
    Assert::AreEqual(DWORD(WAIT_TIMEOUT), WaitForSingleObject(e, 0), L"not reached yet");
    Slot<Signal>(fence, 10)(fence, 12);
    Assert::AreEqual(DWORD(WAIT_OBJECT_0), WaitForSingleObject(e, 0), L"set when reached");
    CloseHandle(e);
    Release(fence);
    Release(device);
  }

  TEST_METHOD(OriginWaitsHandOutNewTokens) {
    void *device = Device();
    using Interval = HRESULT(STDMETHODCALLTYPE *)(void *, void *, UINT, UINT, UINT);
    using Wait = HRESULT(STDMETHODCALLTYPE *)(void *, UINT, UINT, const void *, UINT, UINT64 *);
    Assert::AreEqual(S_OK, Slot<Interval>(device, 78)(device, nullptr, 1000, 0, 0));
    UINT64 a = 0, b = 0;
    Assert::AreEqual(S_OK, Slot<Wait>(device, 80)(device, 0, 100, nullptr, 0, &a));
    Assert::AreEqual(S_OK, Slot<Wait>(device, 80)(device, 0, 100, nullptr, 0, &b));
    Assert::IsTrue(b > a, L"two waits, two frames");
    Release(device);
  }
};
```

---

## Exercises

**2.1** `Wrap` refuses fences. What would go wrong if it wrapped a host fence the way it wraps a queue, and the title then read `+0x10`?

**2.2** The list's `host` sits at `+0x960`. You move it to `+0x40` to save memory. Nothing crashes at once. What happens, and when?

**2.3** `QueueExecute` waits for its work before it returns. Name two things in this lab that would be wrong if it didn't.

**2.4** Two threads call `WaitFrameEventX(0, ...)` at the same moment, between two ticks. What tokens do they get?

---

## Done when

- [ ] objects keep the console's layout per class, the class in `vtable[-1]`, the host where the class says;
- [ ] the device's byte `0x18` is set on purpose;
- [ ] lists are made with every limit at zero, recorded, closed and submitted;
- [ ] fences are values at `+0x10` the title can read;
- [ ] the frame clock hands out a token per frame, and the title stops at resource creation;
- [ ] all `LabGpu02` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 2.1</summary>

The object's `+0x10` would be our pointer to the host fence (or, with this lab's layout, whatever the fence class put there), not the value. The title reads `+0x10` as "the last value the GPU reached", sees an address, a huge number, and concludes every frame's work finished long ago. It frees or reuses memory the GPU may still be reading. Nothing fails where the bug is.
</details>

<details>
<summary>Exercise 2.2</summary>

The title's inline recording code writes its root-argument headers and pipeline shadow into the array after the limits. The first time it records a root argument it writes over `host`, and the next call of ours through `self->host` jumps through a root argument. The crash comes at a list method, far from the write that caused it: the kind of bug a `static_assert` on the offset prevents.
</details>

<details>
<summary>Exercise 2.3</summary>

`QueueSignal` would complete fences before the work before them finished, so the title would reuse memory too early (the same failure as 2.1). And `Gpu::ListReset` in `ListReset` assumes the list's last submission has finished; reusing a host list the GPU is still executing is an error the debug layer reports and the driver may crash on.
</details>

<details>
<summary>Exercise 2.4</summary>

Different tokens, one interval apart at most. Each wait takes the next tick its kind hasn't reached, and records it once it has slept; the token comes from `frameNumber`, which is atomic, so two origin waits can never hand out the same number. If both compute the same tick before either records it, both wake on that tick, and still get tokens `n` and `n + 1`.
</details>
