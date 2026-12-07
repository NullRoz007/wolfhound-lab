# Lab GPU-04: Descriptor heaps are memory

**Goal:** the title creates views of its resources (render targets, depth buffers, shader views, samplers) into descriptor heaps, copies them around, and later binds them. On the console a descriptor heap is plain memory and a handle is an address in it, so the title does much of that work itself, with stores and `memcpy`. This lab makes our heaps the same.

**Time:** 1 day.

**You'll touch:** `src/HLE/D3D12X.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 03 is done: the title creates its resources and stops at the **view creators**, device slots 17–22.

---

## Part 0: Why a host heap can't work

Lab 01 made the descriptor heap a wrapped host heap and lab 02 kept it that way. Its `GetCPUDescriptorHandleForHeapStart` returns the host's handle, and the host's handles are opaque: on most drivers they're indices into a table the driver keeps, not memory you may write.

The console's handles are addresses. The title relies on that in three ways:

- it **computes** handles itself: start plus index times the increment size, as on PC, but then also uses the result as a pointer;
- it **copies descriptors with its own code**, not only with `CopyDescriptors`;
- it gives a heap **memory of its own** to live in, on newer titles.

So a heap must be memory. What goes in a slot? On the console, the GPU's own descriptor: 32 bytes for a view, 16 for a sampler. We can't write those (no shaders run yet, and the host's descriptors are the host's). Instead each slot holds a **record of what was made there**, and host descriptors are made from records when something needs them (lab 09's clears do).

---

## Part 1: Increment sizes

The slot sizes are the console's, because the title copies whole descriptors by size:

```cpp
// A descriptor heap is zeroed memory, and a handle is an address in it, the
// same for the CPU and the GPU, as on the console. A slot holds a record of
// what was made there; host views are made from records where they're used.
// Slot sizes: views 32 bytes and samplers 16 (the GPU's own descriptor
// sizes, so a title copying descriptors itself moves whole ones); render
// target and depth views are ours alone, 128 bytes.
static UINT IncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE type) {
  switch(type) {
  case D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV: return 32;
  case D3D12_DESCRIPTOR_HEAP_TYPE_SAMPLER: return 16;
  default: return 128;
  }
}

// Device slot 15.
static UINT STDMETHODCALLTYPE GetDescriptorIncrementSize(void *, D3D12_DESCRIPTOR_HEAP_TYPE type) {
  return IncrementSize(type);
}
```

Render target and depth views aren't GPU descriptors on the console (they program registers when bound), so their size is ours to choose: 128 bytes, enough for the whole record.

Lab 01 forwarded slot 15 to the host. That has to stop now: the host's increment for views is 32 on some drivers and 64 on others, and every handle the title computes would land in the wrong slot.

---

## Part 2: The heap

```cpp
struct DescriptorHeap {
  Object header;
  D3D12_DESCRIPTOR_HEAP_DESC desc;  // +0x10
  uint64_t start;                   // +0x20: the first slot's address
  IUnknown *host;                   // none
  size_t bytes;
  bool owned;                       // we allocated the slots (no placement)
};

static void DescriptorHeapDestroy(void *o) {
  if(((DescriptorHeap *)o)->owned) VirtualFree((void *)((DescriptorHeap *)o)->start, 0, MEM_RELEASE);
  ::operator delete(o);
}

static D3D12_DESCRIPTOR_HEAP_DESC *HeapGetDesc(DescriptorHeap *self, D3D12_DESCRIPTOR_HEAP_DESC *ret) {
  *ret = self->desc;
  return ret;
}

// Slots 9 and 10: 8-byte handles come back in rax, with no hidden pointer.
static SIZE_T STDMETHODCALLTYPE HeapCpuStart(DescriptorHeap *self) {
  return SIZE_T(self->start);
}

static UINT64 STDMETHODCALLTYPE HeapGpuStart(DescriptorHeap *self) {
  return self->start;
}
```

**The CPU and GPU handles are the same number.** On the console both are the slot's address. The title passes GPU handles into root tables (lab 09 reads them back as addresses), so they must point at the records.

### Where the slots live

Newer titles follow the description with **memory for the slots**: an address and its size. Older ones pass a plain description, with whatever happens to follow it on the stack. Telling them apart:

```cpp
static HRESULT STDMETHODCALLTYPE CreateDescriptorHeap(void *, const D3D12_DESCRIPTOR_HEAP_DESC *desc,
                                                      REFIID riid, void **out) {
  if(out) *out = nullptr;
  if(!desc) return E_INVALIDARG;
  if(ClassFor(riid) != &descriptorHeap) return E_NOINTERFACE;
  size_t bytes = size_t(desc->NumDescriptors) * IncrementSize(desc->Type);
  // Newer titles follow the description with memory of their own for the
  // slots: an address and its size, or a null address to have us allocate.
  // A plain description has whatever follows it, so a placement counts only
  // when its size is the heap's.
  struct Placement { uint64_t address, size; } placement;
  memcpy(&placement, desc + 1, sizeof placement);
  bool placed = placement.address && placement.size == bytes;
  void *memory = placed ? (void *)placement.address
                        : VirtualAlloc(nullptr, bytes ? bytes : 1, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
  fprintf(stderr, "[d3d12x] CreateDescriptorHeap(type %d, count %u, flags 0x%x%s) -> %p\n", desc->Type,
          desc->NumDescriptors, desc->Flags, placed ? ", in the title's memory" : "", memory);
  if(!memory) return E_OUTOFMEMORY;
  DescriptorHeap *h = (DescriptorHeap *)New(descriptorHeap);
  h->desc = *desc;
  h->start = (uint64_t)memory;
  h->bytes = bytes;
  h->owned = !placed;
  *out = h;
  return S_OK;
}
```

The test `placement.size == bytes` is what makes reading past the description safe: a random stack value is vanishingly unlikely to equal the exact size of this heap's slots. Our own slots come from `VirtualAlloc`, not the title's memory system: a heap of records is never the GPU's to read, so it needs no region and no mirror. They are zeroed, and a zeroed slot means "nothing made here".

Replace lab 02's `WrappedHeap` with this, and its class:

```cpp
static Class descriptorHeap{"ID3D12DescriptorHeap", __uuidof(ID3D12DescriptorHeap), pageable, 11,
                            offsetof(DescriptorHeap, host), sizeof(DescriptorHeap), DescriptorHeapDestroy, {}};
```

and refuse it in `Wrap`.

---

## Part 3: Records

### Render targets and depth views: in the slot

A render target or depth view record fits in its 128-byte slot whole:

```cpp
// What a slot records. Render target and depth views fit in their 128 bytes;
// other views record an index into `views`, which holds the whole description.
enum : uint32_t { RECORD_RTV = 0x56545252, RECORD_DSV = 0x56534452, RECORD_VIEW = 0x57454956 };

struct TargetRecord {
  uint32_t tag;                     // RECORD_RTV or RECORD_DSV
  uint32_t described;               // the desc below is the title's (not null)
  void *resource;                   // a Resource
  union {
    D3D12_RENDER_TARGET_VIEW_DESC rtv;
    D3D12_DEPTH_STENCIL_VIEW_DESC dsv;
  };
};
static_assert(sizeof(TargetRecord) <= 128, "fits a target slot");

static void STDMETHODCALLTYPE CreateRtv(void *, void *resource, const D3D12_RENDER_TARGET_VIEW_DESC *desc,
                                        D3D12_CPU_DESCRIPTOR_HANDLE at) {
  TargetRecord r = {RECORD_RTV, desc != nullptr, resource};
  if(desc) r.rtv = *desc;
  memcpy((void *)at.ptr, &r, sizeof r);
}

static void STDMETHODCALLTYPE CreateDsv(void *, void *resource, const D3D12_DEPTH_STENCIL_VIEW_DESC *desc,
                                        D3D12_CPU_DESCRIPTOR_HANDLE at) {
  TargetRecord r = {RECORD_DSV, desc != nullptr, resource};
  if(desc) r.dsv = *desc;
  memcpy((void *)at.ptr, &r, sizeof r);
}
```

The tags are four ASCII characters (`RRTV`, `RDSV`, `VIEW` read backwards in memory), so a record is easy to spot in a memory dump. `described` keeps the difference between "the title gave a description" and "the default view of the resource", which D3D12 treats differently (a null description means "the whole resource, in its own format").

### Other views: an index in the slot

A shader view's description is bigger than its 32-byte slot, and a sampler's slot is only 16. So those slots hold a tag and an index, and the whole view lives in a table:

```cpp
struct View {
  enum Kind : uint32_t { CBV, SRV, UAV, SAMPLER, PLACED_SRV, PLACED_UAV, CONSOLE_SAMPLER } kind;
  void *resource;                   // a Resource, or null
  void *counter;                    // a UAV's counter resource
  union {
    D3D12_CONSTANT_BUFFER_VIEW_DESC cbv;
    D3D12_SHADER_RESOURCE_VIEW_DESC srv;
    D3D12_UNORDERED_ACCESS_VIEW_DESC uav;
    D3D12_SAMPLER_DESC sampler;
  };
  bool described;
  // Views of memory the title placed itself (device slots 70 and 71): the
  // resource's description, and the view's: the desktop's view description,
  // then the memory's GPU address at words 10-11.
  D3D12_RESOURCE_DESC placedResource;
  uint32_t placedView[16];
  uint32_t consoleSampler[27];      // device slot 61's description
};

struct ViewRecord {
  uint32_t tag;                     // RECORD_VIEW
  uint32_t index;                   // in `views`
};

static std::mutex viewLock;
static std::vector<View> views;

static void WriteView(SIZE_T slot, const View &v) {
  std::lock_guard<std::mutex> hold(viewLock);
  views.push_back(v);
  ViewRecord r{RECORD_VIEW, uint32_t(views.size() - 1)};
  memcpy((void *)slot, &r, sizeof r);
}
```

The record is 8 bytes, so it fits a sampler's 16-byte slot too. Because the slot holds only an index, a slot the title copies with `memcpy` still means the same view: the copy carries the index.

The table only grows. A view the title overwrites leaves its old entry behind. That's a leak of a few hundred bytes per view, and this title makes its views once per resource: it's fine for now, and an exercise asks what reusing entries would need.

### The view creators

```cpp
// Device slots 17-22: the view creators, each writing its slot's record.
static void STDMETHODCALLTYPE CreateCbv(void *, const D3D12_CONSTANT_BUFFER_VIEW_DESC *desc,
                                        D3D12_CPU_DESCRIPTOR_HANDLE at) {
  View v{View::CBV};
  if(desc) { v.cbv = *desc; v.described = true; }
  WriteView(at.ptr, v);
}

static void STDMETHODCALLTYPE CreateSrv(void *, void *resource, const D3D12_SHADER_RESOURCE_VIEW_DESC *desc,
                                        D3D12_CPU_DESCRIPTOR_HANDLE at) {
  View v{View::SRV, resource};
  if(desc) { v.srv = *desc; v.described = true; }
  WriteView(at.ptr, v);
}

static void STDMETHODCALLTYPE CreateUav(void *, void *resource, void *counter,
                                        const D3D12_UNORDERED_ACCESS_VIEW_DESC *desc, D3D12_CPU_DESCRIPTOR_HANDLE at) {
  View v{View::UAV, resource, counter};
  if(desc) { v.uav = *desc; v.described = true; }
  WriteView(at.ptr, v);
}

static void STDMETHODCALLTYPE CreateSampler(void *, const D3D12_SAMPLER_DESC *desc, D3D12_CPU_DESCRIPTOR_HANDLE at) {
  // A sampler's slot is 16 bytes: the description lives in `views`.
  View v{View::SAMPLER};
  if(desc) { v.sampler = *desc; v.described = true; }
  WriteView(at.ptr, v);
}
```

A constant buffer view has no resource: its description holds a GPU address, which is a title address (lab 03), so the view already says where the memory is.

---

## Part 4: Copies are memory moves

`CopyDescriptors` and `CopyDescriptorsSimple` copy slots. Slots are bytes:

```cpp
// Device slot 24: CopyDescriptorsSimple(count, destination, source, type):
// slots are plain bytes.
static void STDMETHODCALLTYPE CopyDescriptorsSimple(void *, UINT count, D3D12_CPU_DESCRIPTOR_HANDLE to,
                                                    D3D12_CPU_DESCRIPTOR_HANDLE from,
                                                    D3D12_DESCRIPTOR_HEAP_TYPE type) {
  memmove((void *)to.ptr, (const void *)from.ptr, size_t(count) * IncrementSize(type));
}

// Device slot 23: CopyDescriptors, ranges to ranges.
static void STDMETHODCALLTYPE CopyDescriptors(void *, UINT toRanges, const D3D12_CPU_DESCRIPTOR_HANDLE *toStarts,
                                              const UINT *toSizes, UINT fromRanges,
                                              const D3D12_CPU_DESCRIPTOR_HANDLE *fromStarts, const UINT *fromSizes,
                                              D3D12_DESCRIPTOR_HEAP_TYPE type) {
  UINT inc = IncrementSize(type);
  UINT ti = 0, tAt = 0;
  for(UINT fi = 0; fi < fromRanges; fi++) {
    UINT n = fromSizes ? fromSizes[fi] : 1;
    for(UINT k = 0; k < n && ti < toRanges; k++) {
      memmove((void *)(toStarts[ti].ptr + SIZE_T(tAt) * inc), (const void *)(fromStarts[fi].ptr + SIZE_T(k) * inc), inc);
      if(++tAt >= (toSizes ? toSizes[ti] : 1)) {
        ti++;
        tAt = 0;
      }
    }
  }
}
```

`CopyDescriptors` walks the source ranges and the destination ranges independently: D3D12 allows any split, as long as the totals match. A null size array means "every range is one descriptor".

---

## Part 5: The console's own view creators

Run it with Parts 1–4 in place, and three more device slots appear, each with no result:

| Slot | Arguments | What it is |
|---|---|---|
| 61 | a 27-word record, then an address in a sampler heap | the console's sampler description |
| 70 | a resource description, a 16-word record, a slot address | a shader resource view of memory with no resource object |
| 71 | the same | the unordered access version |

Slots 70 and 71 are how the title describes **memory it placed itself**: there's no resource to pass, so it passes the resource's description, and the view's description with the memory's GPU address in it (words 10–11 of the record). Record them all the same way:

```cpp
// Device slots 70 and 71: (resource desc, view desc, slot), no result.
static void Placed(View::Kind kind, const D3D12_RESOURCE_DESC *resource, const uint32_t *desc, UINT64 slot) {
  if(!slot || !resource || !desc) return;
  View v{kind};
  v.placedResource = *resource;
  memcpy(v.placedView, desc, sizeof v.placedView);
  v.described = true;
  WriteView(SIZE_T(slot), v);
}

static void STDMETHODCALLTYPE CreatePlacedSrv(void *, const D3D12_RESOURCE_DESC *resource, const uint32_t *desc,
                                              UINT64 slot) {
  Placed(View::PLACED_SRV, resource, desc, slot);
}

static void STDMETHODCALLTYPE CreatePlacedUav(void *, const D3D12_RESOURCE_DESC *resource, const uint32_t *desc,
                                              UINT64 slot) {
  Placed(View::PLACED_UAV, resource, desc, slot);
}

// Device slot 61: CreateSamplerX(desc, slot), a 27-word console description.
static void STDMETHODCALLTYPE CreateSamplerX(void *, const uint32_t *desc, UINT64 slot) {
  if(!desc || !slot) return;
  View v{View::CONSOLE_SAMPLER};
  memcpy(v.consoleSampler, desc, sizeof v.consoleSampler);
  v.described = true;
  WriteView(SIZE_T(slot), v);
}
```

The console's sampler record is 27 words long (`0x6C` bytes). You don't need their meanings to keep them: copy them whole, and when samplers start to matter (drawing), the words get names.

In `BuildAll`:

```cpp
  device.Table()[14] = (void *)&CreateDescriptorHeap;
  device.Table()[15] = (void *)&GetDescriptorIncrementSize;
  device.Table()[17] = (void *)&CreateCbv;
  device.Table()[18] = (void *)&CreateSrv;
  device.Table()[19] = (void *)&CreateUav;
  device.Table()[20] = (void *)&CreateRtv;
  device.Table()[21] = (void *)&CreateDsv;
  device.Table()[22] = (void *)&CreateSampler;
  device.Table()[23] = (void *)&CopyDescriptors;
  device.Table()[24] = (void *)&CopyDescriptorsSimple;
  device.Table()[61] = (void *)&CreateSamplerX;
  device.Table()[70] = (void *)&CreatePlacedSrv;
  device.Table()[71] = (void *)&CreatePlacedUav;

  Build(descriptorHeap, D3D12DescriptorHeapNames, {});
  for(int i : {3, 4, 5, 6}) descriptorHeap.Table()[i] = (void *)&Ignored;
  descriptorHeap.Table()[7] = (void *)&GetDevice;
  descriptorHeap.Table()[8] = (void *)&HeapGetDesc;
  descriptorHeap.Table()[9] = (void *)&HeapCpuStart;
  descriptorHeap.Table()[10] = (void *)&HeapGpuStart;
```

The heap's slots 3–6 (private data and names) are ignored now that there's no host heap to forward them to.

---

## Part 6: Run it

```
[d3d12x] CreateDescriptorHeap(type 0, count 3128, flags 0x0) -> 0000019F900A0000
```

Heaps of 3,128 views come one after another, each made by a recording thread. The title fills them, copies between them, and moves on. Its next stop is inside its own texture code, which sizes textures the console's way: the packed sizes of lab 03 aren't what it expects. That's lab 05.

---

## Part 7: Tests

```cpp
// GPU lab 04: descriptor heaps are memory.
TEST_CLASS(LabGpu04Descriptors) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  static void *Device() {
    using Create = HRESULT(WINAPI *)(void *, const void *, REFIID, void **);
    auto create = (Create)HLE::HleFind("d3d12_xs.dll", "D3D12XboxCreateDevice");
    void *device = nullptr;
    Assert::AreEqual(S_OK, create(nullptr, nullptr, __uuidof(ID3D12Device11), &device));
    return device;
  }

  static void Release(void *object) { Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(object, 2)(object); }

  static void *Heap(void *device, D3D12_DESCRIPTOR_HEAP_TYPE type, UINT count, const void *placement = nullptr) {
    struct { D3D12_DESCRIPTOR_HEAP_DESC desc; uint64_t address, size; } d = {{type, count}};
    if(placement) memcpy(&d.address, placement, 16);
    using Create = HRESULT(STDMETHODCALLTYPE *)(void *, const D3D12_DESCRIPTOR_HEAP_DESC *, REFIID, void **);
    void *heap = nullptr;
    Assert::AreEqual(S_OK, Slot<Create>(device, 14)(device, &d.desc, __uuidof(ID3D12DescriptorHeap), &heap));
    return heap;
  }

  using Start = SIZE_T(STDMETHODCALLTYPE *)(void *);

 public:
  TEST_METHOD(HandlesAreAddresses) {
    void *device = Device();
    void *heap = Heap(device, D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV, 4);
    SIZE_T cpu = Slot<Start>(heap, 9)(heap);
    Assert::AreEqual(cpu, Slot<Start>(heap, 10)(heap), L"the CPU and GPU handles are the same");
    Assert::AreEqual(0, int(*(uint8_t *)cpu), L"zeroed slots");
    using Increment = UINT(STDMETHODCALLTYPE *)(void *, D3D12_DESCRIPTOR_HEAP_TYPE);
    Assert::AreEqual(32u, Slot<Increment>(device, 15)(device, D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV));
    Assert::AreEqual(16u, Slot<Increment>(device, 15)(device, D3D12_DESCRIPTOR_HEAP_TYPE_SAMPLER));
    Release(heap);
    Release(device);
  }

  TEST_METHOD(APlacedHeapLivesInTheTitlesMemory) {
    void *device = Device();
    static uint8_t memory[8 * 32];
    uint64_t placement[2] = {(uint64_t)memory, sizeof memory};
    void *heap = Heap(device, D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV, 8, placement);
    Assert::AreEqual((SIZE_T)memory, Slot<Start>(heap, 9)(heap));
    Release(heap);
    Release(device);
  }

  TEST_METHOD(ATargetViewIsRecordedInItsSlot) {
    void *device = Device();
    void *heap = Heap(device, D3D12_DESCRIPTOR_HEAP_TYPE_RTV, 2);
    SIZE_T slot = Slot<Start>(heap, 9)(heap) + 128;
    using CreateRtv = void(STDMETHODCALLTYPE *)(void *, void *, const D3D12_RENDER_TARGET_VIEW_DESC *,
                                                D3D12_CPU_DESCRIPTOR_HANDLE);
    void *resource = (void *)0x1234;
    Slot<CreateRtv>(device, 20)(device, resource, nullptr, {slot});
    Assert::AreEqual(0x56545252u, *(uint32_t *)slot, L"RRTV");
    Assert::AreEqual((uint64_t)resource, *(uint64_t *)(slot + 8));
    Release(heap);
    Release(device);
  }

  TEST_METHOD(ACopiedSlotIsTheSameView) {
    void *device = Device();
    void *heap = Heap(device, D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV, 4);
    SIZE_T start = Slot<Start>(heap, 9)(heap);
    using CreateCbv = void(STDMETHODCALLTYPE *)(void *, const D3D12_CONSTANT_BUFFER_VIEW_DESC *,
                                                D3D12_CPU_DESCRIPTOR_HANDLE);
    D3D12_CONSTANT_BUFFER_VIEW_DESC cbv = {0x10000, 256};
    Slot<CreateCbv>(device, 17)(device, &cbv, {start});
    using Copy = void(STDMETHODCALLTYPE *)(void *, UINT, D3D12_CPU_DESCRIPTOR_HANDLE, D3D12_CPU_DESCRIPTOR_HANDLE,
                                           D3D12_DESCRIPTOR_HEAP_TYPE);
    Slot<Copy>(device, 24)(device, 1, {start + 64}, {start}, D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
    Assert::AreEqual(0, memcmp((void *)start, (void *)(start + 64), 32), L"the same record, so the same view");
    Release(heap);
    Release(device);
  }
};
```

---

## Exercises

**4.1** The title computes a handle as `start + index * 32` and writes a 32-byte descriptor there with its own code, without calling any of ours. What does a later bind of that slot find?

**4.2** Why can't `HeapGpuStart` return a host GPU descriptor handle, even if a later lab binds host descriptor heaps for real draws?

**4.3** `views` only grows. What would reusing an entry require? (When is an entry no longer referenced by any slot?)

**4.4** A placement whose size isn't the heap's is ignored, and we allocate. Construct the case where that check gives the wrong answer, and say why it's still the right trade.

---

## Done when

- [ ] descriptor heaps are memory, with the CPU and GPU handles the same address;
- [ ] increments are 32, 16 and 128;
- [ ] every view creator writes a record its slot can be read back from;
- [ ] copies move slots as bytes;
- [ ] the title fills its heaps and stops in its texture code;
- [ ] all `LabGpu04` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 4.1</summary>

Whatever the title wrote: 32 bytes that aren't one of our records (no `RECORD_VIEW` tag). On the console those bytes are the GPU's descriptor, which the title built itself. A bind has to recognise that the slot holds no record and treat the bytes as the console's own descriptor format, which means decoding it. This title creates its views through the device, so the case doesn't arise yet; the tag is what lets a later lab tell the two apart.
</details>

<details>
<summary>Exercise 4.2</summary>

The title stores GPU handles and later reads them back as addresses: in root tables, in its own descriptor tables, and as offsets from `start`. A host GPU handle is a number the host's driver gave, with no records behind it. Binding host heaps for draws is a translation done at bind time, from our records into host descriptors; the handles the title holds stay ours.
</details>

<details>
<summary>Exercise 4.3</summary>

Knowing that no slot holds its index any more. A slot can be overwritten by the title's own stores, copied by its `memcpy`, or freed with its heap, all without telling us. A reference count per entry can't see any of those. The options are a scan of every live heap's slots (a mark-and-sweep), or entries recycled per heap when the heap is destroyed. Neither is worth it while views are made once per resource.
</details>

<details>
<summary>Exercise 4.4</summary>

An older title whose description happens to be followed on its stack by two 64-bit values equal to a valid address and to exactly `count * increment`. We'd use the stack as the heap's slots, and the first write after the function returns corrupts it. The odds are tiny: the second value has to match the exact byte size of this heap. And the other way round (always allocating) would break every newer title, which expects its slots where it put them, so it reads them back from there.
</details>
