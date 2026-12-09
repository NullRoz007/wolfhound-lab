# Lab FR-06: Page pools on the GPU's side

**Goal:** the streamed textures appear: the icons, the checkmarks, the menu's background video. They live in memory the title maps for the GPU only, through a queue method nothing implemented. You map those pages as the memory system maps every physical page, and make each texture's memory one resource, so views of it see what the CPU and the GPU wrote.

**Time:** 1 day.

**You'll touch:** `src/HLE/D3D12X.cpp`, `src/HLE/Xmem.cpp`, `include/Memory.h`, `WolfhoundTests/FirstRunTests.cpp`.

**Before you start:** labs 03–05; memory lab 03 (physical pages, placeholders, `XMemMapPhysicalPages`), memory lab 11 (page pools, `RegisterPagePoolX`); GPU lab 04 (placed views, device slots 70 and 71).

---

## Part 0: What's still missing

With lab 05 every draw and dispatch runs, and the screens are close. Look harder at three things:

- the legal terms' checkboxes stay empty when ticked (the title accepts the ticks: "Confirm" lights up);
- the "Next" button has no arrow;
- the menus' background, a slow video behind the colour, isn't there.

And the log says:

```
[shader] a dispatch runs with an image view without a host texture
[shader] a draw runs with an image view without a host texture
```

---

## Part 1: Placed views

GPU lab 04 recorded **placed views** (device slots 70 and 71): a view the title describes over its own memory, with a resource description and the view's description, but no resource object. `MakeView` only made views of resources. A placed view needs one, so make one: a resource over the view's memory, from its description, made the first time the view is used, and kept:

```cpp
// a view the title placed over its own memory (device slots 70, 71): the
// title's resource at that memory, or one of ours
bool placed = (v.kind == View::PLACED_SRV || v.kind == View::PLACED_UAV) && b.dwords == 8;
if(placed) r = PlacedTexture(v);
```

The view's description is the first words of the console's (GPU lab 04: the host's `D3D12_SHADER_RESOURCE_VIEW_DESC` or `..._UNORDERED_ACCESS_VIEW_DESC`), and the memory's address is words 10 and 11. In both of `MakeView`'s image branches, a placed view's own description is the one to use:

```cpp
    D3D12_SHADER_RESOURCE_VIEW_DESC d = v.srv;
    if(placed) memcpy(&d, v.placedView, sizeof d);
    d.Format = HostFormat(d.Format);
    HostDevice()->CreateShaderResourceView(r->host, v.described || placed ? &d : nullptr, at);
```

(and the same for the UAV branch, and `(v.kind != View::SRV && !placed)` in the SRV branch's check). Part 4 writes `PlacedTexture`. Its first version is just "make a resource with `NewResource` over that address, once per address and description".

The "without a host texture" lines go. The icons don't come. With `WOLFHOUND_TEXTURES` (lab 07), the placed textures say why:

```
[texture] ... unreadable: 4096 bytes at 0000000BC327A000 (state 0x2000, protect 0x0, type 0x20000, ...)
```

`MEM_RESERVE`: nothing is mapped there. The icons live in memory nobody has mapped.

---

## Part 2: Two windows

Find what that address is. It's inside the title's largest reservation, made at start-up:

```
[pass] XMemVirtualAlloc(address 0000000000000000, size 0x600000000, type 0x20402000, ...) -> 0000000780090000
```

24 GiB of 64 KiB placeholders (memory lab 03): an address range the title maps physical pages into itself. Log `XMemMapPhysicalPages` for an icon's address: nothing ever maps it. Log the scatter calls instead (`XMemMapPhysicalPagesScatter`, the title's way of mapping many single pages), and the pattern shows: pages mapped at `0x5C0090000`, `0x5C00A0000`... Each icon's address is one of those plus `0x600000000`.

That's the title's **pager**, the code that streams resources: it hands a streamed resource address ranges in two **windows**, one the CPU uses (DirectStorage writes there, the title reads there), and one the GPU's views name, `0x600000000` above. It maps the pages in the CPU window with `XMemMapPhysicalPagesScatter`, and in the GPU window with something else. On the console the GPU's page tables are the CPU's, so a GPU window is ordinary address space with the same pages under it.

The something else is in the log too, from GPU lab 02's probes:

```
[probe] ID3D12CommandQueue slot 31 (console)( 0000000000000001 000000B8AA8FB3A0 ->[c0130000 b 1 d] ) -> E_NOTIMPL
```

Queue slot 31 (29 in the older numbering, GPU lab 02): **`CopyPageMappingsBatchX`**. Its first argument is a count; its second points at records, and the first record starts with `0x0000000BC0130000`, an address in the GPU window.

---

## Part 3: The records

Stub the slot to print a couple of records whole, and the scatter calls beside it:

```
[maps] scatter 1: first 00000005C0090000 page 162580
[d3d12x] CopyPageMappingsBatchX(1): c0090000 b 1 d 919fb480 ea ...
```

A record is 24 bytes: the address (`0xBC0090000`, the scatter's address plus `0x600000000`), a page count (1), a word that changes from call to call and means nothing to us, and a pointer. Follow the pointer (as dwords):

```
[d3d12x] page batch 0000000BC00B0000 x1: 1 2a8b 1 | 1 2a8f 1 | ...
```

Records of three words: a **pool handle** (1, the handle `RegisterPagePoolX` gave the title's one pool, memory lab 11), a **page of the pool** (`0x2a8b`), and a **count**. A batch's pages are covered by as many of these as it takes. So "copy page mappings" is the name for what it does: the destination gets the same physical pages as those pages of the pool.

```cpp
struct PageRange {
  uint32_t pool;    // RegisterPagePoolX's handle; 2 with no such pool: no pages (unmapped)
  uint32_t first;   // the pool's page
  uint32_t count;
};
struct PageMappingBatch {
  uint64_t address;
  uint32_t pages;
  uint32_t unused;
  const PageRange *ranges;   // as many as cover `pages`
};
static_assert(sizeof(PageRange) == 12 && sizeof(PageMappingBatch) == 24, "the console's layouts");
```

Some ranges say pool 2, page 0, and there is no pool 2: those unmap their pages. Ranges like that come when the title gives a block back.

---

## Part 4: Mapping them

The memory system already knows how to put a physical page at an address: `XMemMapPhysicalPages` maps a section's view into a placeholder and tells the regions (memory lab 03 and 11: views, aliases, `B_VIEW`). So `CopyPageMappingsBatchX` doesn't map anything itself. It asks which physical page is under each pool page, and maps those at the destination through the same function. `Xmem.cpp` owns the views, so it gets two functions for D3D12X, in `Memory.h` beside `PageBytes`:

```cpp
// Maps `count` 64 KiB physical pages at `address`, as XMemMapPhysicalPages
// (null pages: unmaps).
void MapPages(void *address, size_t count, const uintptr_t *pages);
// The physical page mapped at `address`, 0 if none is.
uintptr_t PageAt(const void *address);
```

```cpp
void Memory::MapPages(void *address, size_t count, const uintptr_t *pages) {
  XMemMapPhysicalPages(address, count, (const ULONG_PTR *)pages);
}

uintptr_t Memory::PageAt(const void *address) {
  std::lock_guard<std::mutex> hold(physicalLock);
  auto it = viewMap.upper_bound((uintptr_t)address);
  if(it == viewMap.begin()) return 0;
  --it;
  size_t k = ((uintptr_t)address - it->first) / PAGE;
  return k < it->second.pages.size() ? it->second.pages[k] : 0;
}
```

`viewMap` is ordered by address, so the view holding an address is the last one that starts at or before it. The queue method:

```cpp
static HRESULT STDMETHODCALLTYPE QueueCopyPageMappingsBatch(Queue *, UINT count, const PageMappingBatch *batches) {
  if(!batches) return E_INVALIDARG;
  constexpr uint64_t PAGE = 64 << 10;
  std::vector<uintptr_t> frames;
  for(UINT i = 0; i < count; i++) {
    const PageMappingBatch &b = batches[i];
    if(!b.address || !b.pages || !b.ranges) continue;
    frames.clear();
    for(const PageRange *r = b.ranges; frames.size() < b.pages; r++) {
      uint64_t pool = 0;
      {
        std::lock_guard<std::mutex> hold(poolLock);
        if(r->pool && r->pool <= pagePools.size() && r->first + uint64_t(r->count) <= pagePools[r->pool - 1].second)
          pool = pagePools[r->pool - 1].first;
      }
      uint32_t n = r->count ? r->count : 1u;
      for(uint32_t k = 0; k < n && frames.size() < b.pages; k++)
        frames.push_back(pool ? Memory::PageAt((const void *)(pool + (r->first + uint64_t(k)) * PAGE)) : 0);
    }
    // runs of pages, and runs of none (unmapped)
    for(size_t k = 0; k < frames.size();) {
      size_t end = k;
      while(end < frames.size() && (frames[end] != 0) == (frames[k] != 0)) end++;
      Memory::MapPages((void *)(b.address + k * PAGE), end - k, frames[k] ? &frames[k] : nullptr);
      k = end;
    }
  }
  return S_OK;
}
```

`queue.Table()[31] = (void *)&QueueCopyPageMappingsBatch;`. It runs at once: the queues finish their work as it's submitted (GPU lab 10), and the title waits on the queue's fence before using the pages anyway.

This is the memory architecture's own answer: the GPU window is title memory like any other, with the same physical pages as the CPU window, so a CPU write in one shows in the other, the regions track both as views, and the mirrors upload them like any page-pool block. There are no copies of pages and nothing special for the GPU's side.

Run the title. The icons are there: the arrow on "Next", the checkmarks. And the background video starts, behind the menus... and the frame rate falls through the floor.

---

## Part 5: One resource per memory

A stack dump of the slow title (attach a debugger and take every thread's stack: `cdb -p <pid> -c "~*k 30; qd"`) shows the submission thread in `Detile`, under `Refresh`, for textures of 3840×2160 and 1920×1080, `R8_UNORM`, linear: the video's planes, which the title decodes into the window every frame, and which lab 03 now copies every frame. Two things make that cost what it should.

The copy itself: GPU lab 05's `Walk` detiled linear memory a texel at a time. The Changes chapter's *Linear layouts are copied a row at a time* makes it a `memcpy` a row.

And the number of copies. Those planes are the title's resources: it created them at those addresses (`CreatePlacedResource` in its heaps), and its decoder writes them. But its draws name them through placed views, and part 1's `PlacedTexture` made each placed view a resource of its own: a second host texture over the same memory, compared and copied on its own. That breaks the rule the memory design states for buffers, and it holds for textures too: **one object per memory, no per-view copies**. A second resource doubles the copies, and worse, it can't see what the GPU writes: a target the title draws into and later samples through a placed view would be sampled from our copy, which only ever has title memory's bytes.

So textures are kept by their memory:

```cpp
static std::recursive_mutex placedLock;
static std::map<std::string, Resource *> placedTextures;   // ours, by address and description
static std::multimap<const uint8_t *, Resource *> texturesAt;

static void TextureMemory(Resource *r, bool add) {
  std::lock_guard<std::recursive_mutex> hold(placedLock);
  if(add) {
    texturesAt.insert({r->address, r});
    return;
  }
  auto range = texturesAt.equal_range(r->address);
  for(auto it = range.first; it != range.second; ++it)
    if(it->second == r) {
      texturesAt.erase(it);
      break;
    }
}
```

`NewResource` adds every texture it makes over title memory (`if(r->host && address) TextureMemory(r, true);`), and `ResourceDestroy` removes it. `PlacedTexture` looks there first, for a resource of the title's at that address with the view's shape, and only makes its own if there's none:

```cpp
static Resource *PlacedTexture(const View &v) {
  uint64_t address = uint64_t(v.placedView[10]) | uint64_t(v.placedView[11]) << 32;
  if(!address) return nullptr;
  const D3D12_RESOURCE_DESC &want = v.placedResource;
  std::lock_guard<std::recursive_mutex> hold(placedLock);
  // the title's resource at that memory, of that size
  auto range = texturesAt.equal_range((const uint8_t *)address);
  for(auto at = range.first; at != range.second; ++at) {
    const D3D12_RESOURCE_DESC &d = at->second->desc;
    if(!at->second->viewOnly && d.Width == want.Width && d.Height == want.Height &&
       d.DepthOrArraySize == want.DepthOrArraySize && d.Dimension == want.Dimension)
      return at->second;
  }
  std::string key((const char *)&address, 8);
  key.append((const char *)&v.placedResource, sizeof v.placedResource);
  auto it = placedTextures.find(key);
  if(it != placedTextures.end()) return it->second;
  D3D12_RESOURCE_DESC desc = v.placedResource;
  D3D12_HEAP_PROPERTIES props = {D3D12_HEAP_TYPE_DEFAULT};
  void *out = nullptr;
  Resource *r = nullptr;
  if(SUCCEEDED(NewResource(&desc, &props, D3D12_HEAP_FLAG_NONE, (uint8_t *)address, nullptr, nullptr,
                           __uuidof(ID3D12Resource), &out))) {
    r = (Resource *)out;
    r->viewOnly = true;
  }
  placedTextures[key] = r;
  return r;
}
```

`viewOnly` (a new `Resource` field) marks ours, so a later lookup prefers the title's. The lock is recursive because `NewResource`, called under it, registers the new resource under it too. The shape check matters: a pool page can hold two textures in turn, and a 64×64 view of memory where a 1920×1080 target used to be isn't a view of that target.

Run the title: the video plays behind the menus, the frame rate is back where it was, and the checkboxes tick.

---

## Part 6: Tests

```cpp
// First-run lab 06: page pools on the GPU's side.
TEST_CLASS(LabFr06PagePools) {
  using VirtualAlloc = void *(WINAPI *)(void *, SIZE_T, DWORD, ULONG64, DWORD);
  using Allocate = BOOL(WINAPI *)(ULONG64, SIZE_T *, ULONG_PTR *);
  using Map = void *(WINAPI *)(void *, SIZE_T, const ULONG_PTR *);

 public:
  TEST_METHOD(ABatchMapsThePoolsPages) {
    auto valloc = (VirtualAlloc)HLE::HleFind("xmem.dll", "XMemVirtualAlloc");
    auto allocate = (Allocate)HLE::HleFind("xmem.dll", "XMemAllocatePhysicalPages");
    auto map = (Map)HLE::HleFind("xmem.dll", "XMemMapPhysicalPages");
    const size_t PAGE = 64 << 10;
    auto *pool = (uint8_t *)valloc(nullptr, 2 * PAGE, MEM_RESERVE | 0x20400000, 0, PAGE_READWRITE);
    auto *window = (uint8_t *)valloc(nullptr, 2 * PAGE, MEM_RESERVE | 0x20400000, 0, PAGE_READWRITE);
    ULONG_PTR pages[2];
    SIZE_T n = 2;
    Assert::IsTrue(allocate(0, &n, pages) != FALSE);
    map(pool, 2, pages);
    pool[PAGE + 5] = 0x5A;
    Assert::AreEqual(uintptr_t(pages[1]), Memory::PageAt(pool + PAGE + 5), L"the page under the pool's second page");

    void *device = nullptr;
    Assert::AreEqual(S_OK, HLE::D3D12X::CreateDevice(__uuidof(ID3D12Device), &device));
    using RegisterPool = HRESULT(STDMETHODCALLTYPE *)(void *, UINT64, UINT, UINT64 *);
    UINT64 handle = 0;
    Assert::AreEqual(S_OK, FirstRun::Slot<RegisterPool>(device, 74)(device, (UINT64)pool, 2, &handle));
    D3D12_COMMAND_QUEUE_DESC qd = {D3D12_COMMAND_LIST_TYPE_DIRECT};
    using CreateQueue = HRESULT(STDMETHODCALLTYPE *)(void *, const D3D12_COMMAND_QUEUE_DESC *, REFIID, void **);
    void *queue = nullptr;
    Assert::AreEqual(S_OK, FirstRun::Slot<CreateQueue>(device, 8)(device, &qd, __uuidof(ID3D12CommandQueue), &queue));

    struct Range { uint32_t pool, first, count; } range = {uint32_t(handle), 1, 1};
    struct Batch { uint64_t address; uint32_t pages, unused; const Range *ranges; } batch = {(uint64_t)window, 1, 0, &range};
    using Copy = HRESULT(STDMETHODCALLTYPE *)(void *, UINT, const Batch *);
    Assert::AreEqual(S_OK, FirstRun::Slot<Copy>(queue, 31)(queue, 1, &batch));
    Assert::AreEqual(0x5A, int(((volatile uint8_t *)window)[5]), L"the window shows the pool's second page");

    map(window, 2, nullptr);
    map(pool, 2, nullptr);
    Memory::Remove(window);
    Memory::Remove(pool);
    FirstRun::Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(queue, 2)(queue);
    FirstRun::Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(device, 2)(device);
  }
};
```

---

## Exercises

**6.1** Why map the GPU window's pages, rather than have `PlacedTexture` translate a GPU-window address to the CPU window by subtracting `0x600000000`?

**6.2** A CPU write to a page in the CPU window: what makes the GPU window's view of it, and the mirror, see it?

**6.3** The pager's block goes back, and a later batch maps another resource's pages at the same GPU-window address. What happens to the placed view's resource made for the old one?

---

## Done when

- [ ] placed views get a resource: the title's at that memory, or one of ours;
- [ ] `CopyPageMappingsBatchX` maps the pool's physical pages at the batch's addresses, through `XMemMapPhysicalPages`, and unmaps where a range has no pool;
- [ ] textures are kept by their memory, one resource per memory;
- [ ] the icons, the checkmarks and the background video appear, without slowing the frames;
- [ ] the `LabFr06` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 6.1</summary>

Because the offset is the pager's choice, not a rule: it's one title's layout of its windows, and a different title, or a later version, would place them differently. The batches say exactly which pages go where; mapping them makes the GPU window real memory, which every other part (views, mirrors, `Refresh`, buffer views) handles without knowing windows exist.
</details>

<details>
<summary>Exercise 6.2</summary>

The page itself: both windows map the same section offset, so the write is in the GPU window too, at once. The memory system sees the write through the CPU window's region (a write watch or a trap), and marks the page's other addresses through its alias list (`AliasesWritten`, memory lab 11), so the GPU window's blocks are uploaded to their mirror too.
</details>

<details>
<summary>Exercise 6.3</summary>

It stays, a view-only resource over memory that now holds something else, and a view with the old resource's description finds it by address and description. A view of the new resource has a different description and gets its own. The stale one costs memory and, if a view with the old shape were ever used again, would show the new bytes read as the old format, which is also what the console would show. A real cleanup would drop view-only resources when their pages are unmapped; nothing here needs it yet.
</details>
