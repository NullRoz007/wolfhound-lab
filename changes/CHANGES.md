# Changes to earlier labs

Labs get things wrong, and sometimes a later lab is what finds out. When that happens the earlier lab is corrected in place, and the correction is listed here, newest first, with the code before and after. If you followed a lab before it changed, this chapter is what to bring your Wolfhound up to date with.

Each entry says which lab changed, what was wrong, how it shows, and what to change. The tests the labs give are updated with them: if one of yours still asserts the old behaviour, change it too.

---

## Since milestone 4

### Where `ClassFor` and `Wrap` go

**Lab:** GPU lab 02 (*Console objects, command lists and the frame clock*), Part 1.

**What was wrong:** Part 1 gives `ClassFor` and `Wrap`, and `Wrap` compares the class it finds with `&device`, `&list` and `&fence`, which Parts 2, 4 and 5 define. The lab didn't say where in the file the two functions go, and in the order the lab gives them they come before those classes.

**How it shows:** `error C2065: 'list': undeclared identifier` (and the same for `fence`, or `device`) on the line `if(!c || c == &device || c == &list || c == &fence) {`.

**Change:** put `ClassFor` and `Wrap` at the end of `D3D12X.cpp`, after `BuildAll` and `classes[]`. The code itself doesn't change. Until a part has made its class, leave that class's comparison out, and add it with the class.

---

## Since milestone 3

### The stage interface: four wide, the hardware's channels, packed rows

**Labs:** Shader lab 04 (*The translator*), parts 6 and 7; shader lab 05 (*Draws on the host*), the rectangle-list shader.

**What was wrong:** the vertex shader's outputs and the pixel shader's inputs were declared as wide as their signatures said, and a channel was placed by its position inside its element. Three things break that, and the title's interface does all three:

- the host packs elements into registers by width *and* interpolation mode, so a `float2` read `noperspective` on one side and declared plainly on the other can pack differently;
- a pixel shader can read a channel of a parameter that the vertex shader writes but its signature doesn't declare;
- two elements can share a signature row (`TEXCOORD0` in .xy, `TEXCOORD1` in .zw), and the export picked one element for the whole row.

**How it shows:** pipelines that fail to link (`D3D12 ERROR: ... Signature ... linkage`); HLSL that doesn't compile (`vector element index out of bounds`); and, the quiet one, text drawn with most of its letters missing. The glyph shader reads its atlas coordinates from `TEXCOORD0.zw`, which the old code never wrote: every glyph sampled the atlas's corner.

**Change:** declare every interface element `float4` (`Type(e, 4)`) on both sides and in the rectangle-list shader; read and write the hardware's channel; find a channel's element with `RowElement`.

Before (`Interp`):

```cpp
    const Element *e = InputRow(in->row);
    ...
    uint32_t comp = chan - FirstBit(e->mask);
    uint32_t width = Width(iface[at].mask);
    std::string value = width == 1 ? Format("i.in%d", at) : Format("i.in%d[%u]", at, comp);
    Line(Format("if(EXEC) v%u = asuint(%s);", d, value.c_str()));
```

After:

```cpp
    int row = RowElement(c.inputs, in->row, chan & 3);
    const Element *e = row >= 0 ? &c.inputs[row] : nullptr;
    ...
    Line(Format("if(EXEC) v%u = asuint(i.in%d[%u]);", d, at, chan & 3));
```

Before (`Export`, a parameter):

```cpp
      int at = -1;
      for(size_t k = 0; k < c.outputs.size(); k++)
        if(c.outputs[k].row == vo->row && c.outputs[k].systemValue == 0) at = int(k);
      if(at < 0) return true;
      const Element &e = c.outputs[at];
      uint32_t width = Width(e.mask), firstBit = FirstBit(e.mask);
      for(uint32_t k = 0; k < width; k++) {
        uint32_t channel = firstBit + k;
        if(!((en >> channel) & 1)) continue;
        if(width == 1) Line(Format("o.out%d = %s;", at, value[channel].c_str()));
        else Line(Format("o.out%d[%u] = %s;", at, k, value[channel].c_str()));
      }
```

After:

```cpp
      for(uint32_t channel = 0; channel < 4; channel++) {
        int at = RowElement(c.outputs, vo->row, channel);
        if(at >= 0 && (en >> channel) & 1) Line(Format("o.out%d[%u] = %s;", at, channel, value[channel].c_str()));
      }
```

with `RowElement` beside `Interp`:

```cpp
  static int RowElement(const std::vector<Element> &sig, uint32_t row, uint32_t channel) {
    int any = -1;
    for(size_t k = 0; k < sig.size(); k++) {
      if(sig[k].row != row || sig[k].systemValue != 0) continue;
      if((sig[k].mask >> channel) & 1) return int(k);
      if(any < 0) any = int(k);
    }
    return any;
  }
```

In the declarations, the vertex shader's `Out` and the pixel shader's `In` use `Type(e, 4)` (the vertex shader's `In`, its vertex inputs, keeps its width). In `RectList`, `std::string type = std::string(t) + "4";`. First-run lab 07's test `APackedRowIsWrittenChannelByChannel` checks it.

### Image addresses listed one by one come from the instruction's words

**Labs:** Shader lab 01 (*Where the shaders are*), `Instruction`; shader lab 02 (*Decoding*), `Decode`; shader lab 04, `Mimg`.

**What was wrong:** an NSA ("non-sequential address") image instruction lists each address VGPR after the first in its own byte, in the dwords after the first two. Lab 04 asked the decoder for fields `ADDR1`, `ADDR2`...; AMD's decoder decodes only the first 64 bits of an instruction, so those fields are never there, and the coordinates came from registers the instruction never named.

**How it shows:** a debug assertion, *vector subscript out of range*, in `Mimg`, or in Release, images sampled at nonsense coordinates.

**Change:** keep every instruction's words, and read the NSA bytes from them; and check an address index before using it.

In `Instruction`: `std::vector<uint32_t> raw;   // its words`. In `Decode`, before `at += ins.words;`:

```cpp
    ins.raw.assign(code.begin() + at, code.begin() + at + ins.words);
```

Before (`Mimg`):

```cpp
    bool nsa = i.encoding.find("NSA") != std::string::npos;
    for(uint32_t k = 1; k < 13; k++) {
      std::string f = Format("ADDR%u", k);
      if(nsa && i.Has(f.c_str())) addr.push_back(uint32_t(i.Get(f.c_str())));
      else if(!nsa) addr.push_back(first + k);
    }
    ...
    auto a = [&](uint32_t k) { return Format("asfloat(v%u)", addr[k]); };
```

After:

```cpp
    bool nsa = i.encoding.find("NSA") != std::string::npos;
    if(nsa) {
      for(size_t w = 2; w < i.raw.size(); w++)
        for(uint32_t b = 0; b < 4; b++) addr.push_back((i.raw[w] >> (8 * b)) & 0xff);
    } else {
      for(uint32_t k = 1; k < 13; k++) addr.push_back(first + k);
    }
    ...
    auto a = [&](uint32_t k) {
      if(k >= addr.size()) {
        Fail(Format("%s with only %zu address registers", n.c_str(), addr.size()));
        return std::string("0.0f");
      }
      return Format("asfloat(v%u)", addr[k]);
    };
```

### `v_nop`

**Lab:** Shader lab 04, the vector instructions.

**What was wrong:** `V_NOP` had no case, so a program with one failed to translate (`V_NOP`).

**Change:** first in the vector instructions, `if(n == "V_NOP") return true;`.

### Imports by ordinal reach the HLE tables

**Labs:** Loader *Step 2: the HLE runtime*; GPU lab 08 (*The title's own DLLs*).

**What was wrong:** `ResolveImport` asked `HleFind` for the function's name, and an import by ordinal has none (`functionName` is null), so no table entry could ever claim one. The title imports `GameInputCreate` from `GameInput.dll` by ordinal 1.

**How it shows:** `[missing] GameInput.dll!#1` in the log, from the stub, and a title that never sees a controller.

**Change:** look an ordinal import up as `"#<ordinal>"`.

Before:

```cpp
  if (void *ours = HleFind(dllName, functionName)) {
```

After:

```cpp
  std::string byOrdinal = "#" + std::to_string(ordinal);
  if (void *ours = HleFind(dllName, isOrdinal ? byOrdinal.c_str() : functionName)) {
```

### Depth textures don't ask the host for render targets or UAVs

**Lab:** GPU lab 03 (*Resources over title memory*), `NewResource`.

**What was wrong:** the console allows a texture to be a depth buffer and a render target or UAV at once; the host doesn't, and creating the host texture failed with `E_INVALIDARG`.

**How it shows:** `[fail] host texture (dimension 3, ..., flags 0x...)` for depth formats, and later `a draw runs with an image view without a host texture`.

**Change:** after masking the flags:

```cpp
    if(host.Flags & D3D12_RESOURCE_FLAG_ALLOW_DEPTH_STENCIL)
      host.Flags &= ~(D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET | D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
```

### Linear layouts are copied a row at a time

**Lab:** GPU lab 05 (*The console's texture layouts*), `Walk`.

**What was wrong:** nothing incorrect, but `Walk` asked `Offset` for every texel, even in a linear layout, where a row's texels are together. First-run lab 03 copies textures from title memory every time they change, and the title's menu video changes three linear planes (12 MB) every frame: at a few nanoseconds a texel in a Debug build, that stalls the frame.

**How it shows:** with first-run lab 06 done, the menus slow to a crawl when the video starts; a stack dump shows the submission thread in `Gfx10::Layout::Offset` under `Refresh`.

**Change:** in `Walk`, before the texel loop:

```cpp
  bool linear = l.pattern[0].empty();
  ...
      if(linear) {
        uint64_t t = l.Offset(mip, 0, y, threeD ? z : slice);
        if(detile) memcpy(to + row, from + t, size_t(m.width) * n);
        else memcpy(to + t, from + row, size_t(m.width) * n);
        continue;
      }
```

---

## Since milestone 2

### The fault handler tries again when a submission re-protects the block

**Lab:** Memory lab 11 (*Page pools*), the fault handler's alias step.

**What was wrong:** `OnFault` touched the faulting block, released the region's lock, then checked the page's protection, and gave up if the access still wasn't allowed. In between, a submission on another thread could upload the block (the write had marked it dirty) and protect it read-only again (`B_RO` on a page view). The check then saw a read-only page, decided the fault wasn't its to fix, and passed it on.

**How it shows:** only once something puts page views in mirrors, which the shader labs' draws are the first to do. The title stops a few seconds in on a write in a page view, `access violation: write of ...`; a log line in `OnFault` shows the block's flags as `B_RO | B_VIEW` before and after the touch.

**Change:** touch and check in a loop, up to four times, while the page is committed.

Before:

```cpp
  AcquireSRWLockExclusive(&r->lock);
  uint8_t before = r->block[r->BlockOf(a)];
  TouchBlock(*r, r->BlockOf(a), write);
  ReleaseSRWLockExclusive(&r->lock);
  if (write && (before & B_VIEW)) AliasesWritten(a);
  MEMORY_BASIC_INFORMATION mi;
  VirtualQuery(a, &mi, sizeof(mi));
  bool allowed = mi.State == MEM_COMMIT && (mi.Protect == PAGE_READWRITE || (!write && mi.Protect == PAGE_READONLY));
  return allowed ? EXCEPTION_CONTINUE_EXECUTION : EXCEPTION_CONTINUE_SEARCH;
```

After:

```cpp
  for (int attempt = 0; attempt < 4; attempt++) {
    AcquireSRWLockExclusive(&r->lock);
    uint8_t before = r->block[r->BlockOf(a)];
    TouchBlock(*r, r->BlockOf(a), write);
    ReleaseSRWLockExclusive(&r->lock);
    if (write && (before & B_VIEW)) AliasesWritten(a);
    MEMORY_BASIC_INFORMATION mi;
    VirtualQuery(a, &mi, sizeof(mi));
    if (mi.State != MEM_COMMIT) return EXCEPTION_CONTINUE_SEARCH;
    if (mi.Protect == PAGE_READWRITE || (!write && mi.Protect == PAGE_READONLY)) return EXCEPTION_CONTINUE_EXECUTION;
  }
  return EXCEPTION_CONTINUE_SEARCH;
```

### Physical pages are committed when they're mapped, if they can't be committed at once

**Labs:** Memory lab 03 (*Physical pages*), Part 3; memory lab 11 (*Page pools*), Part 4.

**What was wrong:** `XMemAllocatePhysicalPages` committed each allocation as one section (`SEC_COMMIT`), and failed when the host couldn't commit it all at once. This title allocates 99,776 pages, 6.1 GiB, in one call; on a machine with less free commit than that (RAM plus page file, less what's in use), the allocation failed.

**How it shows:** `[fail] XMemAllocatePhysicalPages(flags 0x380, count 99776, ...)`, and the title stops on its own check soon after. Whether it happens depends on what else the machine is running.

**Change:** if the section can't be committed whole, reserve it (`SEC_RESERVE`) and commit each page the first time it's mapped, or its bytes are asked for through `PageBytes`. Each page remembers whether it's committed.

Before:

```cpp
  HANDLE s = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_COMMIT,
                                DWORD(bytes >> 32), DWORD(bytes), nullptr);
  if (!s) {
    *count = 0;
    return FALSE;
  }
  ...
    g_pages[pages[i]] = {s, ULONG64(i) * PAGE, ours + i * PAGE};
```

After:

```cpp
  HANDLE s = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_COMMIT,
                                DWORD(bytes >> 32), DWORD(bytes), nullptr);
  bool whole = s != nullptr;
  if (!s) {
    // the host's commit can't take the whole section at once: reserve it,
    // and commit each page when it's first mapped or written
    s = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_RESERVE,
                           DWORD(bytes >> 32), DWORD(bytes), nullptr);
    ...
  }
  ...
    Slice &slice = g_pages[pages[i]];
    slice = {s, ULONG64(i) * PAGE, ours + i * PAGE};
    slice.committed = whole;
```

with a `bool committed` at the end of `Slice`, a `Commit(slice)` helper (lab 03 gives it), and a commit before every way into a page:

```cpp
    // XMemMapPhysicalPages, before mapping a run
    for (SIZE_T k = 0; k < run; k++) Commit(g_pages[pages[i + k]]);

    // PageBytes
  if (it == g_pages.end() || !Commit(it->second)) return nullptr;
```

A page committed through one view of a section is committed for every view, so committing through our own view is enough.

---

## Since milestone 1

### Physical page numbers count 4 KiB frames

**Labs:** Memory lab 03 (*Physical pages*), Part 3; DirectStorage lab 05 (*Pages*).

**What was wrong:** page numbers were handed out one apart (`0x100000`, `0x100001`, ...), on the grounds that they are opaque to the title. They aren't. A page number counts 4 KiB frames, so a 64 KiB page's number is a multiple of 16, and the title relies on that: it keeps a page number in a 21-bit field as `number >> 4` and rebuilds it with `<< 4`.

**How it shows:** with numbers one apart, every 16 pages come back from the title as the same number. Sixteen different allocations get mapped onto one page, and each overwrites the others. Nothing fails when it happens. The data turns up wrong later: for this title, the shaders it streams into physical memory are overwritten by unrelated data, its root signatures fail to build, and the first draw that needs one of those programs reads a null pointer.

**Change:** step the numbers by 16.

Before:

```cpp
static ULONG_PTR g_nextPage = 0x100000;                // numbers we hand out; 0 means "none"
...
  for (SIZE_T i = 0; i < *count; i++) {
    pages[i] = g_nextPage++;
    g_pages[pages[i]] = {s, ULONG64(i) * PAGE, ours + i * PAGE};
  }
```

After:

```cpp
static ULONG_PTR g_nextPage = 0x100000;                // numbers we hand out; 0 means "none"
constexpr ULONG_PTR FRAMES = 16;                       // 4 KiB frames in a 64 KiB page
...
  for (SIZE_T i = 0; i < *count; i++) {
    pages[i] = g_nextPage;
    g_nextPage += FRAMES;
    g_pages[pages[i]] = {s, ULONG64(i) * PAGE, ours + i * PAGE};
  }
```

Nothing else changes: the map is keyed by whatever number you hand out, and 0 still means "no page".

### `GetDesc` takes the object first

**Labs:** GPU lab 01 (*The device*), Part 2 and Part 6; the GPU roadmap.

**What was wrong:** Part 2 said every struct-returning method takes the result pointer first and the object second. That holds for the device's methods (`GetCustomHeapProperties`, `GetResourceAllocationInfo`). The objects' own `GetDesc` methods are declared the other way in the console's headers: the object first, the result pointer second. The title's own calls show it: it calls `ID3D12Resource::GetDesc` with the resource in `rcx` and its buffer in `rdx`.

**How it shows:** with the arguments swapped, `GetDesc` copies the title's buffer over your object, starting at its method table. Nothing fails at the call. The title fails later, the next time it calls a method of that object: it jumps through whatever its own buffer held.

**Change:** swap the parameters of the queue's and the descriptor heap's `GetDesc` (and, when you write them in the later GPU labs, the resource's and the heap's).

Before:

```cpp
static D3D12_COMMAND_QUEUE_DESC *QueueGetDesc(D3D12_COMMAND_QUEUE_DESC *ret, Object *self) {
  *ret = ((ID3D12CommandQueue *)self->host)->GetDesc();
  return ret;
}
static D3D12_DESCRIPTOR_HEAP_DESC *HeapGetDesc(D3D12_DESCRIPTOR_HEAP_DESC *ret, Object *self) {
  *ret = ((ID3D12DescriptorHeap *)self->host)->GetDesc();
  return ret;
}
```

After:

```cpp
static D3D12_COMMAND_QUEUE_DESC *QueueGetDesc(Object *self, D3D12_COMMAND_QUEUE_DESC *ret) {
  *ret = ((ID3D12CommandQueue *)self->host)->GetDesc();
  return ret;
}
static D3D12_DESCRIPTOR_HEAP_DESC *HeapGetDesc(Object *self, D3D12_DESCRIPTOR_HEAP_DESC *ret) {
  *ret = ((ID3D12DescriptorHeap *)self->host)->GetDesc();
  return ret;
}
```

The device's adapters stay as they were. The test that calls the queue's `GetDesc` changes with it:

```cpp
    using GetDesc = D3D12_COMMAND_QUEUE_DESC *(STDMETHODCALLTYPE *)(void *, D3D12_COMMAND_QUEUE_DESC *);
    D3D12_COMMAND_QUEUE_DESC back = {};
    Slot<GetDesc>(queue, 28)(queue, &back);
```

### The queue's slots, and the descriptor heap's handles

**Lab:** GPU lab 01, Part 6.

**What was wrong:** two things. The queue's table was built from the desktop's slot order, but this title is built against newer console headers, where every queue slot from 14 on sits two later: `Signal` is 16, `Wait` 17, `GetTimestampFrequency` 18 and `GetDesc` 28. And the descriptor heap's `GetCPUDescriptorHandleForHeapStart` and `GetGPUDescriptorHandleForHeapStart` were written as struct returns with a result pointer, but their handles are 8 bytes, which come back in `rax`.

**How it shows:** a fence signal that lands in the wrong method, a queue description read from a timestamp call; and heap start handles that are the address of the title's own buffer rather than the heap's start.

**Change:** set the queue's slots by hand, and return the handles by value.

Before:

```cpp
  Build(queue, D3D12CommandQueueNames, {3, 4, 6, 16, 17});   // + GetTimestampFrequency, GetClockCalibration
  queue.vtable[18] = (void *)&QueueGetDesc;
...
static D3D12_CPU_DESCRIPTOR_HANDLE *HeapCpuStart(D3D12_CPU_DESCRIPTOR_HANDLE *ret, Object *self) {
  *ret = ((ID3D12DescriptorHeap *)self->host)->GetCPUDescriptorHandleForHeapStart();
  return ret;
}
```

After:

```cpp
  Build(queue, D3D12CommandQueueNames, {3, 4, 6});
  queue.vtable[16] = (void *)&QueueSignal;
  queue.vtable[17] = (void *)&QueueWait;
  queue.vtable[18] = (void *)&QueueTimestampFrequency;
  queue.vtable[28] = (void *)&QueueGetDesc;
...
static SIZE_T STDMETHODCALLTYPE HeapCpuStart(Object *self) {
  return ((ID3D12DescriptorHeap *)self->host)->GetCPUDescriptorHandleForHeapStart().ptr;
}
static UINT64 STDMETHODCALLTYPE HeapGpuStart(Object *self) {
  return ((ID3D12DescriptorHeap *)self->host)->GetGPUDescriptorHandleForHeapStart().ptr;
}
```

`QueueSignal`, `QueueWait` and `QueueTimestampFrequency` forward to the host queue, with the fence's host object for the first two.

### The title's allocation hooks

**Lab:** Memory lab 02 (*XMem*).

**What was wrong:** `XMemAlloc` and `XMemFree` always went to the default allocator, on the grounds that the title installs no hooks. It does: its executable exports `__XMemAllocationHooks__`, two routine pointers, and `XMemAlloc` must call them when they are there.

**How it shows:** the title's own allocator never sees the allocations it expects to manage, so its bookkeeping and ours disagree about who owns what.

**Change:** find the export once and call through it. The title's image was mapped by our loader, not Windows', so `GetProcAddress` can't find it: read the export directory yourself (the lab gives `HleTitleExport`).

Before:

```cpp
static void *WINAPI XMemAlloc(SIZE_T size, ULONG64 attributes) { return XMemAllocDefault(size, attributes); }
static void WINAPI XMemFree(void *address, ULONG64 attributes) { XMemFreeDefault(address, attributes); }
```

After:

```cpp
struct AllocationHooks {
  void *(WINAPI *alloc)(SIZE_T size, ULONG64 attributes);
  void (WINAPI *free)(void *address, ULONG64 attributes);
};

static const AllocationHooks *Hooks() {
  static const AllocationHooks *hooks;
  if(!hooks) hooks = (const AllocationHooks *)HLE::HleTitleExport("__XMemAllocationHooks__");
  return hooks;
}

static void *WINAPI XMemAlloc(SIZE_T size, ULONG64 attributes) {
  const AllocationHooks *h = Hooks();
  return h && h->alloc ? h->alloc(size, attributes) : XMemAllocDefault(size, attributes);
}

static void WINAPI XMemFree(void *address, ULONG64 attributes) {
  const AllocationHooks *h = Hooks();
  if(h && h->free) h->free(address, attributes);
  else XMemFreeDefault(address, attributes);
}
```

and, in `main`, right after `peMapper.MapImage()`:

```cpp
  HLE::HleSetTitleImage(peMapper.mappedBase);
```

### Carved placeholders

**Labs:** Memory lab 03 (*Physical pages*) and lab 04 (*Regions*).

**What was wrong:** a `XMemVirtualAlloc` call with `MEM_REPLACE_PLACEHOLDER` was treated like any other call with an address: as a commit inside a reservation we already know. It isn't. The title is carving a piece out of a placeholder it reserved itself, and the piece stays a placeholder (mapping pages into it splits it later). It can also be GPU-visible when the placeholder around it wasn't.

**How it shows:** the commit fails on a placeholder, and the carved piece never becomes a region, so the GPU side never mirrors memory the title then uses for resources.

**Change:** in lab 03's placeholder branch, return the address as it is; in lab 04, register the piece as a region when it is GPU-visible and not one already.

```cpp
    if (type & MEM_REPLACE_PLACEHOLDER) {
      Memory::Kind k = Memory::KindOf(protect);
      if (k != Memory::Kind::CpuOnly && !Memory::Find(address)) Memory::Add(address, size, k, false);
      return address;
    }
```

### Remembering what placement learned: the ways out

**Lab:** Memory lab 13 (*Remembering what placement learned*).

**What changed:** not a fix but a rewrite of the saving. The first version saved from an `atexit` handler, which the title never reaches: it leaves through the C runtime's `exit` or `_exit`, or `TerminateProcess`, and none of those run our handler. Part 4 now wraps the title's three ways out (`Process.cpp`), Part 5 adds spot checks that correct a wrong verdict, and the table is also saved from the counters line whenever it changed, so a crash loses at most a second of learning. If you followed the first version, replace your `atexit` call with Part 4.
