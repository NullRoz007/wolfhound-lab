# Lab GPU-03: Resources over title memory

**Goal:** the title creates its buffers and textures, and each one *is* title memory: memory the title can write with the CPU, and that the memory system mirrors to the GPU like any other region. The title's own allocator places some of it; heaps and placed resources share it; the title can even point a resource at memory it mapped itself.

**Time:** 1½ days.

**You'll touch:** `src/HLE/D3D12X.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 02 is done: the title records, submits and paces, and stops at **device slot 27 or 76**, resource creation. Memory lab 02's `XMemAlloc` calls the title's allocation hooks (see the Changes chapter if you followed it before that was added).

---

## Part 0: What a console resource is

On PC, `CreateCommittedResource` returns memory the driver owns. The CPU reaches it only through `Map`, and only for upload and readback heaps.

On the console there is one memory. A resource is **an address**: its GPU address and its CPU address are the same number, and the title writes into a default-heap texture's memory with ordinary stores when it wants to (it streams textures that way). It also passes resource addresses around as plain integers: in root arguments, in descriptors, in its own structures.

So a resource has to be title memory. Where does that memory come from? It can't be a host D3D12 allocation: the CPU can't see most of those, and the memory system's whole design (memory labs 07–10) is that **title memory is the truth and the GPU sees it through a mirror**. So:

- a committed resource's memory is allocated **the way the title allocates GPU memory itself**, through the XMem functions, so it becomes a region with a mirror;
- a resource's GPU address is that title address (the memory system translates it to the mirror's GPU address where the GPU uses it);
- a texture also gets a **host texture** of the same shape, which the GPU draws into and samples from. A texture's title memory is laid out the console's way (tiled), the host texture the host's: lab 05 converts between them when it matters.

> **Nothing here copies a buffer.** A buffer is its title memory, through its region's mirror. That's the rule from `MEMORY_ARCHITECTURE.md`: a mirror per region, never a host copy per title buffer.

---

## Part 1: How big?

Every creation starts with a size. For a buffer it's the width. For a texture it's every mip of every slice and sample. The console's real layouts are tiled and padded (lab 05 computes them exactly); for now, size textures **packed** and round to 64 KiB. That's never smaller than what the GPU needs for a linear copy, and it's enough to make the creation work.

Bytes per element come from the format. Include the console's own formats, which the PC's `DXGI_FORMAT` doesn't have:

```cpp
// Bytes per element and block size of a format, including the console's own
// (116/117 10-bit float color, 118-120 16-bit depth with 8-bit stencil,
// 189 signed 10-bit color, 190 two 4-bit channels, 191 24/8 color).
static bool Element(uint32_t format, uint64_t *bytes, uint64_t *block) {
  *block = 1;
  if(format >= 1 && format <= 4) *bytes = 16;
  else if(format >= 5 && format <= 8) *bytes = 12;
  else if(format >= 9 && format <= 22) *bytes = 8;
  else if((format >= 23 && format <= 47) || format == 67 || (format >= 87 && format <= 93) || format == 116 ||
          format == 117 || format == 189 || format == 191) *bytes = 4;
  else if(format >= 118 && format <= 120) *bytes = 3;
  else if((format >= 48 && format <= 59) || format == 68 || format == 69 || format == 85 || format == 86 ||
          format == 115) *bytes = 2;
  else if((format >= 60 && format <= 65) || format == 190) *bytes = 1;
  else if((format >= 70 && format <= 72) || (format >= 79 && format <= 81)) { *bytes = 8; *block = 4; }
  else if((format >= 73 && format <= 78) || (format >= 82 && format <= 84) || (format >= 94 && format <= 99)) {
    *bytes = 16; *block = 4;
  } else return false;
  return true;
}
```

The block-compressed formats (BC1–BC7) store a 4×4 block in 8 or 16 bytes, so their width and height count blocks.

```cpp
// The bytes and alignment of one resource in title memory. Buffers: their
// width. Textures: every mip of every slice and sample, packed, rounded to
// 64 KiB. False for a description nothing can size.
static bool Footprint(const D3D12_RESOURCE_DESC &d, uint64_t *size, uint64_t *alignment) {
  uint64_t bytes;
  if(d.Dimension == D3D12_RESOURCE_DIMENSION_BUFFER) {
    bytes = d.Width;
  } else {
    uint64_t element, block;
    if(!Element(d.Format, &element, &block)) return false;
    bool volume = d.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE3D;
    uint64_t depth = volume ? d.DepthOrArraySize : 1, slices = volume ? 1 : d.DepthOrArraySize;
    uint64_t largest = d.Width > d.Height ? d.Width : d.Height;
    largest = largest > depth ? largest : depth;
    uint32_t mips = d.MipLevels;
    if(!mips) while(largest >> mips) mips++;
    bytes = 0;
    for(uint32_t m = 0; m < mips && m < 64; m++) {
      uint64_t w = ((d.Width >> m ? d.Width >> m : 1) + block - 1) / block;
      uint64_t h = (((uint64_t)d.Height >> m ? (uint64_t)d.Height >> m : 1) + block - 1) / block;
      uint64_t z = depth >> m ? depth >> m : 1;
      bytes += w * h * z * element;
    }
    bytes *= slices * (d.SampleDesc.Count ? d.SampleDesc.Count : 1);
  }
  if(!bytes) return false;
  uint64_t minimum = d.SampleDesc.Count > 1 ? 4ull << 20 : 64 << 10;
  uint64_t align = d.Alignment > minimum ? d.Alignment : minimum;
  if(align & (align - 1)) return false;
  *size = (bytes + 0xFFFF) & ~0xFFFFull;
  *alignment = align;
  return true;
}

// The bytes a committed resource needs.
static uint64_t BytesOf(const D3D12_RESOURCE_DESC *desc) {
  uint64_t size, alignment;
  return Footprint(*desc, &size, &alignment) ? size : 0;
}
```

`MipLevels` 0 means "all of them", down to 1×1. Multisampled textures align to 4 MiB, everything else to 64 KiB, unless the title asks for more.

### GetResourceAllocationInfo answers from it

Lab 01 forwarded device slot 25 to the host. The title uses the answer to carve its own heaps, so the answer has to be **the size we will allocate**, not the host's:

```cpp
// Device slot 25: resources placed one after another. Invalid input gives
// the documented size UINT64_MAX.
static D3D12_RESOURCE_ALLOCATION_INFO *GetResourceAllocationInfo(
    D3D12_RESOURCE_ALLOCATION_INFO *ret, void *, UINT, UINT count, const D3D12_RESOURCE_DESC *descs) {
  uint64_t total = 0, alignment = 64 << 10;
  for(UINT i = 0; i < count; i++) {
    uint64_t size, align;
    if(!Footprint(descs[i], &size, &align)) {
      fprintf(stderr, "[d3d12x] GetResourceAllocationInfo: no size for (dimension %d, %llux%u, format %d)\n",
              descs[i].Dimension, (unsigned long long)descs[i].Width, descs[i].Height, descs[i].Format);
      *ret = {UINT64_MAX, 0};
      return ret;
    }
    total = (total + align - 1) / align * align + size;
    alignment = align > alignment ? align : alignment;
  }
  *ret = {total, alignment};
  return ret;
}
```

It's still a device method, so the result pointer comes first (lab 01, Part 2).

The newer version, device slot **108**, takes the 72-byte `D3D12_RESOURCE_DESC1` and also says where each resource goes:

```cpp
// Device slot 108: GetResourceAllocationInfo2(ret, self, visible, count,
// descs, infos): the newer 72-byte descriptions (the plain one, then a
// sampler feedback region), and where each resource goes.
static D3D12_RESOURCE_ALLOCATION_INFO *GetResourceAllocationInfo2(
    D3D12_RESOURCE_ALLOCATION_INFO *ret, void *, UINT, UINT count, const D3D12_RESOURCE_DESC1 *descs,
    D3D12_RESOURCE_ALLOCATION_INFO1 *infos) {
  uint64_t total = 0, alignment = 64 << 10;
  for(UINT i = 0; i < count; i++) {
    uint64_t size, align;
    if(!Footprint(*(const D3D12_RESOURCE_DESC *)&descs[i], &size, &align)) {
      fprintf(stderr, "[d3d12x] GetResourceAllocationInfo2: no size for (dimension %d, %llux%u, format %d)\n",
              descs[i].Dimension, (unsigned long long)descs[i].Width, descs[i].Height, descs[i].Format);
      if(infos) infos[i] = {UINT64_MAX, 0, UINT64_MAX};
      *ret = {UINT64_MAX, 0};
      return ret;
    }
    uint64_t offset = (total + align - 1) / align * align;
    if(infos) infos[i] = {offset, align, size};
    total = offset + size;
    alignment = align > alignment ? align : alignment;
  }
  *ret = {total, alignment};
  return ret;
}
```

`D3D12_RESOURCE_DESC1` starts with exactly the fields of `D3D12_RESOURCE_DESC` (the sampler-feedback region follows them), which is why the cast is safe.

---

## Part 2: Where the memory comes from

### Committed resources: the title's own allocator

The console's D3D allocates a committed resource's memory through **the title's general allocator**, `XMemAlloc`. That matters, because the title hooks that allocator (memory lab 02): it places its render targets in a pool of its own, and checks afterwards that they fill it. If we allocated behind its back, its pool would stay empty and its check would fail.

`XMemAlloc` takes the same attributes word the title passes for its own graphics allocations:

```cpp
// A committed resource's memory, from the title's general allocator, as on
// the console: titles hook it to place graphics memory themselves (this one
// places its render targets in a pool of its own and checks they fill it).
// Attributes: allocator 128 (graphics), page size (bits 14-15: 2 MiB pages
// from 2 MiB up, else 64 KiB), alignment as log2 (bits 24-28), memory type
// (bits 29-32: 1 for the default heap, 3 for the CPU-visible ones).
static uint64_t ResourceAttributes(uint64_t size, uint64_t alignment, D3D12_HEAP_TYPE type) {
  uint64_t log2 = 0;
  while((2ull << log2) <= alignment) log2++;
  uint64_t pages = size >= (2ull << 20) ? 2 : 1;
  uint64_t memory = type == D3D12_HEAP_TYPE_DEFAULT ? 1 : 3;
  return (128ull << 16) | pages << 14 | log2 << 24 | memory << 29;
}

static uint8_t *ResourceMemory(uint64_t size, uint64_t attributes) {
  using Alloc = void *(WINAPI *)(SIZE_T, ULONG64);
  static Alloc alloc = (Alloc)HleFind("xmem.dll", "XMemAlloc");
  uint8_t *p = (uint8_t *)alloc(SIZE_T(size), attributes);
  if(p) memset(p, 0, SIZE_T(size));
  return p;
}

static void FreeResourceMemory(void *at, uint64_t attributes) {
  using Free = void(WINAPI *)(void *, ULONG64);
  static Free free = (Free)HleFind("xmem.dll", "XMemFree");
  if(at) free(at, attributes);
}
```

Call them **through `HleFind`**, the binder's own table, not directly: that's the same function the title's import was bound to, hooks and all.

Why zero the memory? A freshly committed D3D12 resource reads as zeroes on the console, and titles rely on it (a cleared depth buffer they never clear, an empty counter).

### Heaps: plain title memory

A heap isn't the title's to place: it's ours to give, in one piece, and resources are placed inside it at offsets the title chooses. So it's allocated the way the title allocates GPU memory, which makes it a region:

```cpp
// Memory the console's D3D gives a resource or heap: title memory, made the
// way the title's own GPU memory is (XMemVirtualAlloc), so it's a region
// with a mirror like any other. A 64 TiB address limit; GPU read-write.
static uint8_t *TitleMemory(uint64_t size) {
  using Alloc = void *(WINAPI *)(void *, SIZE_T, DWORD, ULONG64, DWORD);
  static Alloc alloc = (Alloc)HleFind("xmem.dll", "XMemVirtualAlloc");
  size = (size + 0xFFFF) & ~0xFFFFull;
  return (uint8_t *)alloc(nullptr, SIZE_T(size), MEM_RESERVE | MEM_COMMIT, 0x1000, 0x2004);
}

static void FreeTitleMemory(void *at) {
  using Free = BOOL(WINAPI *)(void *, SIZE_T, DWORD);
  static Free free = (Free)HleFind("kernel32.dll", "VirtualFree");
  if(at) free(at, 0, MEM_RELEASE);
}
```

The attributes `0x1000` set the address limit to 64 TiB (memory lab 02's `AddressLimit`), and the protection `0x2004` is read-write with the GPU's read-write bit, so `Memory::KindOf` makes it a GPU-visible region with a mirror. `VirtualFree` goes through `HleFind` too: memory lab 12's `TitleVirtualFree` takes the region out of the table.

---

## Part 3: The heap and the resource

### The heap

```cpp
struct Heap {
  Object header;
  D3D12_HEAP_DESC desc;             // +0x10
  IUnknown *host;                   // none: a heap is title memory
  uint8_t *memory;
};

static void HeapDestroy(void *o) {
  FreeTitleMemory(((Heap *)o)->memory);
  ::operator delete(o);
}

static D3D12_HEAP_DESC *HeapDesc(Heap *self, D3D12_HEAP_DESC *ret) {
  *ret = self->desc;
  return ret;
}

// Device slot 28: CreateHeap(desc, riid, out). A heap is title memory.
static HRESULT STDMETHODCALLTYPE CreateHeap(void *, const D3D12_HEAP_DESC *desc, REFIID riid, void **out) {
  if(out) *out = nullptr;
  if(!desc) return E_INVALIDARG;
  if(ClassFor(riid) != &heap) return E_NOINTERFACE;
  uint8_t *memory = TitleMemory(desc->SizeInBytes);
  if(!memory) return E_OUTOFMEMORY;
  Heap *h = (Heap *)New(heap);
  h->desc = *desc;
  h->memory = memory;
  *out = h;
  return S_OK;
}
```

`hostAt` points at a null `host`: a heap has no host object, and nothing forwards from it. `HeapDesc` is an object's `GetDesc`, so the object comes first (lab 01, Part 2).

### The resource

```cpp
// A resource is title memory: its own (committed), its heap's (placed), or
// the title's (at an address). Its GPU address is that title address; the
// layer translates it to the region's mirror where the GPU uses it.
// Textures also have a host texture, which the GPU draws into and reads.
struct Resource {
  Object header;
  D3D12_RESOURCE_DESC desc;         // +0x10
  D3D12_HEAP_PROPERTIES heap;
  D3D12_HEAP_FLAGS heapFlags;
  ID3D12Resource *host;             // ours: the host texture; null for buffers
  uint8_t *address;                 // the title memory
  uint64_t bytes;
  uint8_t *owned;                   // memory freed with the resource (committed)
  uint64_t ownedAttributes;         // its XMemAlloc attributes
  Heap *placedIn;                   // a placed resource holds its heap
  D3D12_RESOURCE_STATES state;      // the host texture's state
};

static void ResourceDestroy(void *o) {
  Resource *r = (Resource *)o;
  if(r->host) r->host->Release();
  FreeResourceMemory(r->owned, r->ownedAttributes);
  if(r->placedIn) InterlockedDecrement(&r->placedIn->header.refs);
  ::operator delete(o);
}
```

A placed resource holds a reference on its heap, so the heap's memory outlives every resource in it, as D3D12 promises. (It drops it with a plain decrement: the heap's last reference is the title's, and the title releases the heap through its own `Release`.)

Its methods:

```cpp
static HRESULT STDMETHODCALLTYPE ResourceMap(Resource *self, UINT, const D3D12_RANGE *, void **out) {
  if(out) *out = self->address;
  return self->address ? S_OK : E_FAIL;
}

static void STDMETHODCALLTYPE ResourceUnmap(Resource *, UINT, const D3D12_RANGE *) {}

static D3D12_RESOURCE_DESC *ResourceGetDesc(Resource *self, D3D12_RESOURCE_DESC *ret) {
  *ret = self->desc;
  return ret;
}

static D3D12_GPU_VIRTUAL_ADDRESS STDMETHODCALLTYPE ResourceGpuAddress(Resource *self) {
  return (D3D12_GPU_VIRTUAL_ADDRESS)self->address;
}

static HRESULT STDMETHODCALLTYPE ResourceHeapProperties(Resource *self, D3D12_HEAP_PROPERTIES *props,
                                                        D3D12_HEAP_FLAGS *flags) {
  if(props) *props = self->heap;
  if(flags) *flags = self->heapFlags;
  return S_OK;
}
```

`Map` is the address: every heap type's memory is CPU-visible on the console. `Unmap` has nothing to undo. **`GetDesc` takes the object first**: get it backwards and it copies the title's buffer over this object, starting at its method table. Nothing fails until the title next calls a method of this resource. (This is the case the Changes chapter describes; the title's code shows the order.)

### Making one

Every creation path ends in one function. A texture gets its host texture there, in the host's own layout, with the console's format replaced where the host has no such format:

```cpp
// The format the host has for a console format: its 16-bit depth with
// stencil has no PC format, so the 24-bit ones stand in.
static DXGI_FORMAT HostFormat(DXGI_FORMAT format) {
  switch(int(format)) {
  case 118: return DXGI_FORMAT_R24G8_TYPELESS;
  case 119: return DXGI_FORMAT_D24_UNORM_S8_UINT;
  case 120: return DXGI_FORMAT_R24_UNORM_X8_TYPELESS;
  default: return format;
  }
}

// A resource over `address`. Textures get a host texture of the same shape
// (in the host's own layout), which the GPU uses.
static HRESULT NewResource(const D3D12_RESOURCE_DESC *desc, const D3D12_HEAP_PROPERTIES *props,
                           D3D12_HEAP_FLAGS flags, uint8_t *address, uint8_t *owned, Heap *placedIn,
                           REFIID riid, void **out) {
  if(out) *out = nullptr;
  if(ClassFor(riid) != &resource) {
    fprintf(stderr, "[probe] resource creation for ");
    PrintGuid(riid);
    fprintf(stderr, " -> E_NOINTERFACE\n");
    return E_NOINTERFACE;
  }
  Resource *r = (Resource *)New(resource);
  r->desc = *desc;
  if(props) r->heap = *props;
  r->heapFlags = flags;
  r->address = address;
  r->owned = owned;
  r->placedIn = placedIn;
  if(placedIn) InterlockedIncrement(&placedIn->header.refs);
  r->state = D3D12_RESOURCE_STATE_COMMON;
  if(desc->Dimension == D3D12_RESOURCE_DIMENSION_BUFFER) {
    r->bytes = desc->Width;
  } else {
    D3D12_RESOURCE_DESC host = *desc;
    host.Alignment = 0;
    host.Layout = D3D12_TEXTURE_LAYOUT_UNKNOWN;
    host.Format = HostFormat(desc->Format);
    host.Flags &= D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET | D3D12_RESOURCE_FLAG_ALLOW_DEPTH_STENCIL |
                  D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS | D3D12_RESOURCE_FLAG_DENY_SHADER_RESOURCE;
    // The console lets a depth buffer be a render target or a UAV too; the
    // host doesn't, and depth is what it's for.
    if(host.Flags & D3D12_RESOURCE_FLAG_ALLOW_DEPTH_STENCIL)
      host.Flags &= ~(D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET | D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
    D3D12_HEAP_PROPERTIES def = {D3D12_HEAP_TYPE_DEFAULT};
    HRESULT hr = HostDevice()->CreateCommittedResource(&def, D3D12_HEAP_FLAG_NONE, &host,
                                                       D3D12_RESOURCE_STATE_COMMON, nullptr,
                                                       IID_PPV_ARGS(&r->host));
    if(FAILED(hr)) {
      fprintf(stderr, "[fail] host texture (dimension %d, %llux%u, format %d, flags 0x%x) -> 0x%08lx\n",
              desc->Dimension, (unsigned long long)desc->Width, desc->Height, desc->Format, desc->Flags, hr);
    }
    r->bytes = BytesOf(desc);
  }
  *out = r;
  return S_OK;
}
```

What the host texture drops from the console's description:

- **`Alignment` and `Layout`**: the console's say how its memory is tiled. The host texture is in the host's layout, which only the host's driver knows.
- **Flags the host can't take**: the console has flags of its own in the high bits. Keep the four the host understands.

The host texture lives in the `COMMON` state between commands, and every command that uses it moves it out and back (lab 09). `state` records it for later labs.

A texture whose host texture fails still becomes a resource: its title memory works, and the log says which texture has no GPU side. Nothing that draws exists yet to need it.

---

## Part 4: Four ways to create

```cpp
static HRESULT Committed(const D3D12_HEAP_PROPERTIES *props, D3D12_HEAP_FLAGS flags,
                         const D3D12_RESOURCE_DESC *desc, REFIID riid, void **out) {
  if(!desc) return E_INVALIDARG;
  if(ClassFor(riid) != &resource) return NewResource(desc, props, flags, nullptr, nullptr, nullptr, riid, out);
  uint64_t size, alignment;
  if(!Footprint(*desc, &size, &alignment)) return E_INVALIDARG;
  uint64_t attributes = ResourceAttributes(size, alignment, props ? props->Type : D3D12_HEAP_TYPE_DEFAULT);
  uint8_t *memory = ResourceMemory(size, attributes);
  if(!memory) return E_OUTOFMEMORY;
  HRESULT hr = NewResource(desc, props, flags, memory, memory, nullptr, riid, out);
  if(SUCCEEDED(hr)) ((Resource *)*out)->ownedAttributes = attributes;
  return hr;
}

// Device slots 27 and 76: CreateCommittedResource(X): (heap properties,
// heap flags, desc, state, clear value, riid, out).
static HRESULT STDMETHODCALLTYPE CreateCommittedResource(void *, const D3D12_HEAP_PROPERTIES *props,
                                                         D3D12_HEAP_FLAGS flags, const D3D12_RESOURCE_DESC *desc,
                                                         D3D12_RESOURCE_STATES, const void *, REFIID riid,
                                                         void **out) {
  return Committed(props, flags, desc, riid, out);
}

// Device slot 127: CreateCommittedResource3: (heap properties, heap flags,
// desc, layout, clear value, protected session, castable count, castable
// formats, riid, out).
static HRESULT STDMETHODCALLTYPE CreateCommittedResource3(void *, const D3D12_HEAP_PROPERTIES *props,
                                                          D3D12_HEAP_FLAGS flags, const D3D12_RESOURCE_DESC *desc,
                                                          UINT, const void *, void *, UINT, const void *,
                                                          REFIID riid, void **out) {
  return Committed(props, flags, desc, riid, out);
}

// Device slot 29: CreatePlacedResource(heap, offset, desc, state, clear, riid, out).
static HRESULT STDMETHODCALLTYPE CreatePlacedResource(void *, Heap *in, UINT64 offset,
                                                      const D3D12_RESOURCE_DESC *desc, D3D12_RESOURCE_STATES,
                                                      const void *, REFIID riid, void **out) {
  if(!desc || !in || ClassOf(in) != &heap) return E_INVALIDARG;
  return NewResource(desc, &in->desc.Properties, in->desc.Flags, in->memory + offset, nullptr, in, riid, out);
}

// Device slot 133: a resource over title memory the title mapped itself:
// (address, desc, layout, clear value, riid, out).
static HRESULT STDMETHODCALLTYPE CreateResourceAtAddress(void *, UINT64 address, const D3D12_RESOURCE_DESC *desc,
                                                         UINT, const void *, REFIID riid, void **out) {
  if(!desc || !address) return E_INVALIDARG;
  D3D12_HEAP_PROPERTIES def = {D3D12_HEAP_TYPE_DEFAULT, D3D12_CPU_PAGE_PROPERTY_UNKNOWN,
                               D3D12_MEMORY_POOL_UNKNOWN, 1, 1};
  return NewResource(desc, &def, D3D12_HEAP_FLAG_NONE, (uint8_t *)address, nullptr, nullptr, riid, out);
}
```

The four, and how each was found:

| Slot | Call | What tells you |
|---|---|---|
| 27 | `CreateCommittedResource` | the desktop's slot, and the probe's label |
| 76 | the console's committed creation | the same seven arguments as slot 27 in the probe line: heap properties first, an IID sixth |
| 127 | `CreateCommittedResource3` | the newer desktop one: a layout where 27 has a state, then castable formats |
| 133 | a resource at an address | the first argument isn't a pointer to a structure but a 64 KiB-aligned address **in a region**: memory the title mapped from its own physical pages (memory lab 03) |

Slot 133 is how the title builds its streaming textures and render targets out of its own page pools: it maps pages where it wants them, then asks for a resource there. The memory is the title's, so the resource owns none of it.

A committed resource only allocates when the title asks for a resource interface (the creation can also be asked for "just checking", with a null out pointer or another interface, and `NewResource` refuses those by name).

Add them, the class and the `Wrap` refusal:

```cpp
static Class heap{"ID3D12Heap", __uuidof(ID3D12Heap), pageable, 9, offsetof(Heap, host), sizeof(Heap),
                  HeapDestroy, {}};
static Class resource{"ID3D12Resource", __uuidof(ID3D12Resource), pageable, 15, offsetof(Resource, host),
                      sizeof(Resource), ResourceDestroy, {}};
```

In `BuildAll`:

```cpp
  device.Table()[25] = (void *)&GetResourceAllocationInfo;
  device.Table()[27] = (void *)&CreateCommittedResource;
  device.Table()[28] = (void *)&CreateHeap;
  device.Table()[29] = (void *)&CreatePlacedResource;
  device.Table()[38] = Forward(38, device.hostAt);   // GetCopyableFootprints
  device.Table()[76] = (void *)&CreateCommittedResource;
  device.Table()[108] = (void *)&GetResourceAllocationInfo2;
  device.Table()[127] = (void *)&CreateCommittedResource3;
  device.Table()[133] = (void *)&CreateResourceAtAddress;

  heap.also.push_back(__uuidof(ID3D12Heap1));
  Build(heap, nullptr, {});
  heap.Table()[7] = (void *)&GetDevice;
  heap.Table()[8] = (void *)&HeapDesc;
  for(int i : {3, 4, 5, 6}) heap.Table()[i] = (void *)&Ignored;

  resource.also.push_back(__uuidof(ID3D12Resource1));
  resource.also.push_back(__uuidof(ID3D12Resource2));
  Build(resource, nullptr, {});
  resource.Table()[7] = (void *)&GetDevice;
  resource.Table()[8] = (void *)&ResourceMap;
  resource.Table()[9] = (void *)&ResourceUnmap;
  resource.Table()[10] = (void *)&ResourceGetDesc;
  resource.Table()[11] = (void *)&ResourceGpuAddress;
  resource.Table()[14] = (void *)&ResourceHeapProperties;
  for(int i : {3, 4, 5, 6}) resource.Table()[i] = (void *)&Ignored;
```

Device slot 38, `GetCopyableFootprints`, forwards to the host: it takes a description and output arrays, nothing of the title's that the host could misread, and the host's answer is what a copy into a host texture needs.

Add `&heap, &resource` to `classes[]`, and to `Wrap`'s refusals: neither wraps a host object.

---

## Part 5: Run it

```
[pass] XMemAllocDefault(size 0x..., attributes 0x...) -> ...
```

The title's allocation hook takes the render targets: the attributes have `128` in bits 16–23, the graphics allocator. Buffers and textures come and go; heaps are made and carved. The probe's next lines are the **view creators**, device slots 17 to 22: the title describes its resources in descriptor heaps. Lab 02 left descriptor heaps as host heaps, which the title can't write into. That's lab 04.

---

## Part 6: Tests

```cpp
// GPU lab 03: resources over title memory.
TEST_CLASS(LabGpu03Resources) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  static void *Device() {
    using Create = HRESULT(WINAPI *)(void *, const void *, REFIID, void **);
    auto create = (Create)HLE::HleFind("d3d12_xs.dll", "D3D12XboxCreateDevice");
    void *device = nullptr;
    Assert::AreEqual(S_OK, create(nullptr, nullptr, __uuidof(ID3D12Device11), &device));
    return device;
  }

  static void Release(void *object) { Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(object, 2)(object); }

  static D3D12_RESOURCE_DESC Buffer(UINT64 width) {
    D3D12_RESOURCE_DESC d = {};
    d.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
    d.Width = width;
    d.Height = 1;
    d.DepthOrArraySize = 1;
    d.MipLevels = 1;
    d.SampleDesc.Count = 1;
    d.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
    return d;
  }

  using Committed = HRESULT(STDMETHODCALLTYPE *)(void *, const D3D12_HEAP_PROPERTIES *, D3D12_HEAP_FLAGS,
                                                 const D3D12_RESOURCE_DESC *, D3D12_RESOURCE_STATES, const void *,
                                                 REFIID, void **);

 public:
  TEST_METHOD(ABufferIsTitleMemory) {
    void *device = Device();
    D3D12_HEAP_PROPERTIES props = {D3D12_HEAP_TYPE_DEFAULT};
    D3D12_RESOURCE_DESC d = Buffer(4096);
    void *buffer = nullptr;
    Assert::AreEqual(S_OK, Slot<Committed>(device, 27)(device, &props, D3D12_HEAP_FLAG_NONE, &d,
                                                       D3D12_RESOURCE_STATE_COMMON, nullptr,
                                                       __uuidof(ID3D12Resource), &buffer));
    using Map = HRESULT(STDMETHODCALLTYPE *)(void *, UINT, const D3D12_RANGE *, void **);
    void *cpu = nullptr;
    Assert::AreEqual(S_OK, Slot<Map>(buffer, 8)(buffer, 0, nullptr, &cpu));
    using Address = UINT64(STDMETHODCALLTYPE *)(void *);
    Assert::AreEqual((UINT64)cpu, Slot<Address>(buffer, 11)(buffer), L"one address for the CPU and the GPU");
    Assert::AreEqual(0, int(((uint8_t *)cpu)[100]), L"zeroed");
    ((uint8_t *)cpu)[100] = 7;   // the CPU writes it like any memory
    Release(buffer);
    Release(device);
  }

  TEST_METHOD(GetDescTakesTheObjectFirst) {
    void *device = Device();
    D3D12_HEAP_PROPERTIES props = {D3D12_HEAP_TYPE_UPLOAD};
    D3D12_RESOURCE_DESC d = Buffer(65536);
    void *buffer = nullptr;
    Assert::AreEqual(S_OK, Slot<Committed>(device, 27)(device, &props, D3D12_HEAP_FLAG_NONE, &d,
                                                       D3D12_RESOURCE_STATE_GENERIC_READ, nullptr,
                                                       __uuidof(ID3D12Resource), &buffer));
    using GetDesc = D3D12_RESOURCE_DESC *(STDMETHODCALLTYPE *)(void *, D3D12_RESOURCE_DESC *);
    D3D12_RESOURCE_DESC back = {};
    Slot<GetDesc>(buffer, 10)(buffer, &back);
    Assert::AreEqual(65536ull, back.Width);
    Assert::IsNotNull(HLE::D3D12X::ClassOf(buffer), L"the header is untouched");
    Release(buffer);
    Release(device);
  }

  TEST_METHOD(PlacedResourcesShareTheHeap) {
    void *device = Device();
    D3D12_HEAP_DESC hd = {1 << 20, {D3D12_HEAP_TYPE_DEFAULT}, 65536, D3D12_HEAP_FLAG_NONE};
    using CreateHeap = HRESULT(STDMETHODCALLTYPE *)(void *, const D3D12_HEAP_DESC *, REFIID, void **);
    void *heap = nullptr;
    Assert::AreEqual(S_OK, Slot<CreateHeap>(device, 28)(device, &hd, __uuidof(ID3D12Heap), &heap));
    using Placed = HRESULT(STDMETHODCALLTYPE *)(void *, void *, UINT64, const D3D12_RESOURCE_DESC *,
                                                D3D12_RESOURCE_STATES, const void *, REFIID, void **);
    D3D12_RESOURCE_DESC d = Buffer(65536);
    void *a = nullptr, *b = nullptr;
    Assert::AreEqual(S_OK, Slot<Placed>(device, 29)(device, heap, 0, &d, D3D12_RESOURCE_STATE_COMMON, nullptr,
                                                    __uuidof(ID3D12Resource), &a));
    Assert::AreEqual(S_OK, Slot<Placed>(device, 29)(device, heap, 65536, &d, D3D12_RESOURCE_STATE_COMMON, nullptr,
                                                    __uuidof(ID3D12Resource), &b));
    using Address = UINT64(STDMETHODCALLTYPE *)(void *);
    Assert::AreEqual(65536ull, Slot<Address>(b, 11)(b) - Slot<Address>(a, 11)(a), L"at the offsets asked for");
    Release(heap);   // the resources hold it
    Release(a);
    Release(b);
    Release(device);
  }

  TEST_METHOD(AllocationInfoIsWhatWeAllocate) {
    void *device = Device();
    using Info = D3D12_RESOURCE_ALLOCATION_INFO *(STDMETHODCALLTYPE *)(D3D12_RESOURCE_ALLOCATION_INFO *, void *,
                                                                        UINT, UINT, const D3D12_RESOURCE_DESC *);
    D3D12_RESOURCE_DESC two[2] = {Buffer(100), Buffer(70000)};
    D3D12_RESOURCE_ALLOCATION_INFO info = {};
    Slot<Info>(device, 25)(&info, device, 0, 2, two);
    Assert::AreEqual(65536ull + 131072ull, info.SizeInBytes, L"each rounded to 64 KiB, one after the other");
    Assert::AreEqual(65536ull, info.Alignment);
    Release(device);
  }
};
```

Each slot is called the way the title calls it: `GetResourceAllocationInfo` is a device method, result first; `GetDesc` is an object's, object first.

---

## Exercises

**3.1** Why does a committed resource's memory come from `XMemAlloc`, and a heap's from `XMemVirtualAlloc`? What would go wrong if both came from `XMemVirtualAlloc`?

**3.2** `GetResourceAllocationInfo` used to forward to the host. The host's answer for a 4096-byte buffer is 64 KiB, the same as ours. For which resources would the host's answer have been wrong, and what would the title do with a wrong one?

**3.3** A placed resource's `Release` decrements its heap's count without calling the heap's `Release`. When does the heap's memory go?

**3.4** The title writes a texture's mip 0 with the CPU, straight into its title memory. Does the host texture see it? (What would have to happen, and which lab does it?)

---

## Done when

- [ ] resources are title memory: `Map` and the GPU address are the same address;
- [ ] committed resources come through the title's hooked allocator, heaps from `XMemVirtualAlloc`;
- [ ] textures get a host texture of the same shape;
- [ ] `GetDesc` takes the object first;
- [ ] the title creates its resources and stops at the view creators;
- [ ] all `LabGpu03` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 3.1</summary>

A committed resource is what the console's D3D allocates **on the title's behalf**, and it does that through the title's general allocator, which this title hooks to keep render targets in its own pool. A heap is one block the title then carves itself, which the console allocates as plain GPU memory. If committed resources bypassed `XMemAlloc`, the title's hook would never see its render targets: its pool would stay empty, its own accounting would say "render targets missing", and it stops.
</details>

<details>
<summary>Exercise 3.2</summary>

Textures. The host sizes them in the host's layout, the console in its own tiled one (lab 05), and the two differ, sometimes a lot (mip tails, padding to tiles). The title carves its heaps with the answer: offsets computed from a size that isn't the size we allocate at creation either way. With the host's sizes, the title would place resources overlapping each other in its heaps, or fail its own check that a pool is big enough.
</details>

<details>
<summary>Exercise 3.3</summary>

When both are gone: the title's own reference (released through `Release`, which only frees at zero) and every placed resource's (dropped in `ResourceDestroy`). If the title releases the heap first, its count is still the number of resources in it; the last resource's destroy takes it to zero. But that decrement doesn't run `HeapDestroy`! The memory leaks, harmlessly, until the process ends. A full fix calls the heap's class `Release`; nothing in this title releases a heap before its resources, so the simple version stands.
</details>

<details>
<summary>Exercise 3.4</summary>

No. The host texture is separate memory in the host's layout. For the GPU to see the title's write, someone has to notice the write (the memory system's write watch does: memory lab 05), then convert the console's layout to the host's and copy it in. Lab 05 gives the layouts and the code that converts between them; using it to fill host textures comes with drawing, in the next milestone. Until something draws, nothing reads the host texture, so nothing is wrong yet.
</details>
