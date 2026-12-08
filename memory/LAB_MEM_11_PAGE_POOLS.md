# Lab 11: page pools and DirectStorage

**Goal:** regions filled with physical pages (lab 03's placeholders and views) are tracked as well as ordinary ones:
- mapping or remapping pages marks their blocks for upload;
- blocks the mirror matches are trapped read-only, so the next CPU write is seen;
- a write through one mapping of a page marks every other place that page is mapped;
- DirectStorage-style writes through *our* view of a page mark wherever the title has it.

**Time:** about one day.

**You'll touch:** `Memory.h`, `Memory.cpp`, `Xmem.cpp`, `Gpu.cpp` (`Refresh`), `MemoryTests.cpp`.

**Before you start:** labs 03, 06 and 09 are done.

---

## Part 0: Why views need their own method

Lab 05's write watch works only on **private** memory, and views of sections aren't private. A page-pool region (`watched == false`) gets nothing from `GetWriteWatch`. Three other things also change its contents without the title's CPU writing it:

| Event | What changed | Who knows |
|---|---|---|
| `XMemMapPhysicalPages` maps pages into a range | The range now shows **different bytes** | `Xmem.cpp` (we implement it) |
| A page mapped at two addresses is written through one | The other address shows new bytes too | nobody, yet |
| DirectStorage writes a page through our own view (lab 03's `ours` pointer) | Every address the page is mapped at | `Xmem.cpp`, if told |

The design's answer for views (§5.3 rule 3) is **"remap = everything dirty", plus read-only traps per 64 KiB block**. We implement the mapping calls, so we know exactly when contents change identity. And a block whose mirror is up to date can be trapped read-only, so the CPU's next write to it faults once and marks it.

Per block, not per region as in lab 06: a pool region is often hundreds of MiB where a few blocks change each frame. A region-wide trap would wake on the first write and then leave the rest unwatched.

---

## Part 1: Read-only traps after upload

After `Refresh` uploads a view block, the mirror matches it, so trap it. `Passed` needs to know which blocks were uploaded:

```cpp
// Memory.h
void Passed(Region &r, const std::vector<uint32_t> &uploaded, bool anyWritten);

// Memory.cpp
void Passed(Region &r, const std::vector<uint32_t> &uploaded, bool anyWritten) {
  r.passes++;
  if (!r.watched) {
    // Page-pool views: what the mirror now holds is trapped, so the next
    // write is seen. Uploaded blocks come sorted: protect them in runs.
    for (size_t i = 0; i < uploaded.size();) {
      size_t j = i;
      while (j + 1 < uploaded.size() && uploaded[j + 1] == uploaded[j] + 1) j++;
      for (size_t k = i; k <= j; k++)
        if (r.block[uploaded[k]] & B_VIEW) r.block[uploaded[k]] |= B_RO;
      Apply(r, uploaded[i], uploaded[j]);
      i = j + 1;
    }
  } else if (anyWritten) {
    // ... lab 06's region trap, unchanged
  }
}
```

Keep the old two-argument form as an inline overload in `Memory.h`. Lab 06's `Pass` test helper and anything else that calls `Passed(r, anyWritten)` then compile unchanged:

```cpp
inline void Passed(Region &r, bool anyWritten) { Passed(r, {}, anyWritten); }
```

In `Refresh` (lab 09), collect the uploaded block numbers in a second reused vector and pass it. And add the line lab 09 warned about ("each one adds a line here"): a page-pool block with **no pages mapped** is still a placeholder, and reading it faults.

```cpp
  static std::vector<uint32_t> blocks, uploaded;
  blocks.clear();
  uploaded.clear();
  Memory::DirtyBlocks(r, blocks);
  auto &m = *(Mirror *)r.mirror;
  for (uint32_t b : blocks) {
    if (!m.mapped[b]) continue;
    if (!r.watched && !(r.block[b] & Memory::B_VIEW)) continue;   // a placeholder: no pages, nothing to read
    uploaded.push_back(b);
    // ... lab 09's copy, unchanged
  }
  Memory::Passed(r, uploaded, !blocks.empty());
```

Why it's needed: `Translate` maps tiles for the whole range it's given, and lab 08 marks every freshly mapped tile's block. For a pool, most of that range may be placeholders with no pages yet. Without the check, `Refresh`'s `memcpy` reads a placeholder **while holding the region's lock**. That faults, the handler runs on the same thread and tries to take the same lock, and the thread deadlocks (lab 06's rule 1). Part 5's `AWriteMarksEveryMappingOfThePage` maps 2 blocks of 16 and translates all 16. Without the line, it hangs. The mark isn't lost: when pages are mapped there later, `ViewsChanged` marks the blocks again.

Add the counters this lab uses to `Stats` as you go: `poolTraps` and `aliases` (lab 12 lists the full set).

**Only blocks that were uploaded get trapped.** A view block whose tile isn't mapped yet stays read/write: nothing on the GPU needs to stay in step with it, and when its tile is first mapped, lab 08's mark uploads it whole. Trapping it would cost a fault for nothing.

### The trap side

In `TouchBlock`, before the region-trap case:

```cpp
  if (write && (s & B_RO)) {
    s &= ~B_RO;
    Mark(r, b);   // upload it next time; Passed traps it again after
    stats.poolTraps++;
  }
```

One fault per written block per submission at most, about 2 µs. A block written every frame costs ~2 µs a frame. That's fine for the tens of blocks a pool changes; if `poolTraps` ever shows thousands a second, that region wants a different strategy (say, never trapping blocks that were written last time).

---

## Part 2: Mapping changes mark blocks

### Knowing which blocks have pages

Add a helper in `Xmem.cpp` that `XMemMapPhysicalPages` calls for every run it maps, and `UnmapRange` for every view it removes:

```cpp
// The region blocks of [at, at + bytes) got pages (`mapped`), or lost them
// (placeholders again: nothing to protect, nothing to upload).
static void ViewsChanged(uint8_t *at, SIZE_T bytes, bool mapped) {
  Memory::Region *r = Memory::Find(at);
  if (!r) return;   // a CPU-only pool: not ours to track
  uint32_t first = r->BlockOf(at), last = r->BlockOf(at + bytes - 1);
  AcquireSRWLockExclusive(&r->lock);
  for (uint32_t b = first; b <= last; b++) {
    if (mapped) {
      r->block[b] |= Memory::B_VIEW;
    } else {
      r->block[b] &= ~(Memory::B_VIEW | Memory::B_RO | Memory::B_GPU);
      r->fence.erase(b);
    }
  }
  if (mapped) Memory::Changed(*r, first, last);   // remap: everything there is new
  ReleaseSRWLockExclusive(&r->lock);
}
```

```cpp
// Memory.h
// Content of [first, last] changed outside write watch: it's newer than
// any GPU result there. Region locked.
void Changed(Region &r, uint32_t first, uint32_t last);

// Memory.cpp
void Changed(Region &r, uint32_t first, uint32_t last) {
  for (uint32_t b = first; b <= last; b++) {
    if (r.block[b] & B_GPU) {   // a GPU result the new content replaces
      r.block[b] &= ~B_GPU;
      r.fence.erase(b);
    }
    Mark(r, b);
  }
  Apply(r, first, last);
}
```

- **Lock order:** `ViewsChanged` is called with `g_physical` held (inside `XMemMapPhysicalPages`), and takes a region lock. So the order is **`g_physical` → region**. The trap handler never takes `g_physical` while holding a region lock (Part 3 is careful about this).
- **Unmapping clears `B_GPU` without copying it down.** Is that a lost GPU result? The GPU's bytes were written to the mirror *at that address*, but the **page** that was there is what the title cares about, and it now lives elsewhere (or nowhere). That's an honest limitation: a GPU write to a page, followed by an unmap before any CPU touch, isn't carried to the page's other or later addresses. The `aliases` counter in Part 3 tells you whether this title moves GPU-written pages around at all.
- **`ExactPlaceholder` and views:** remember lab 03. `Apply` → `ProtectCommitted` walks `VirtualQuery` runs, and a run never crosses a view, so protecting a range of several views works.

---

## Part 3: One page, several addresses

Lab 03 made aliasing possible: the same page mapped at A and at B. A CPU write through A changes what B shows too. B's block must be uploaded again, but no trap fired at B.

### Keep every address a page is mapped at

```cpp
struct Slice {
  HANDLE section;
  ULONG64 offset;
  uint8_t *ours;
  bool committed;
  std::vector<uint8_t *> at;   // where the title has it mapped (usually one place, or none)
};
```

- In `XMemMapPhysicalPages`, for each page of a run: `g_pages[p].at.push_back(address)`. If `at` wasn't empty before, count `stats.aliases++`.
- In `UnmapRange`, for each page of a view: remove that address from its `at`, and call `ViewsChanged(..., false)` (Part 2) for the view.

That needs each view to remember its pages. Store them with the view, and make `g_views` a `std::map` (sorted) so Part 3 can find the view *containing* an address:

```cpp
struct View {
  SIZE_T bytes;
  std::vector<ULONG_PTR> pages;
};
static std::map<uintptr_t, View> g_views;   // view start -> its pages; sorted for lookups
```

`UnmapRange` then becomes:

```cpp
static void UnmapRange(uintptr_t a, SIZE_T bytes) {
  for (uintptr_t at = a; at < a + bytes;) {
    auto v = g_views.find(at);
    if (v == g_views.end()) {
      at += PAGE;
      continue;
    }
    for (size_t k = 0; k < v->second.pages.size(); k++) {   // these pages aren't mapped here any more
      auto page = g_pages.find(v->second.pages[k]);
      if (page != g_pages.end()) std::erase(page->second.at, (uint8_t *)(at + k * PAGE));
    }
    UnmapViewOfFile2(GetCurrentProcess(), (void *)at, MEM_PRESERVE_PLACEHOLDER);
    ViewsChanged((uint8_t *)at, v->second.bytes, false);
    at += v->second.bytes;
    g_views.erase(v);
  }
}
```

And in `XMemMapPhysicalPages`, after each run's `MapViewOfFile3`:

```cpp
    View &view = g_views[(uintptr_t)at];
    view.bytes = run * PAGE;
    view.pages.assign(pages + i, pages + i + run);
    for (size_t k = 0; k < run; k++) {
      Slice &slice = g_pages[pages[i + k]];
      if (!slice.at.empty()) stats.aliases++;   // a second address: an alias
      slice.at.push_back(at + k * PAGE);
    }
    ViewsChanged(at, run * PAGE, true);
```

### Marking the other mappings

```cpp
// Memory.h (implemented in Xmem.cpp, which owns the pages)
// The CPU wrote the page-pool block at `a`: every other place the same
// pages are mapped shows new bytes too. Locks what it needs; call it with
// no region lock held.
void AliasesWritten(const void *a);
```

**Where these go in `Xmem.cpp`.** `Xmem.cpp`'s code is inside `namespace HLE { namespace XMem {`. A definition of `Memory::AliasesWritten` can't be inside that: C++ only allows a qualified definition in a namespace that encloses the declaration's, and `HLE::XMem` doesn't enclose `Memory`. The compiler stops with "definition of 'Memory::AliasesWritten' is not in namespace enclosing 'Memory'". Put them at the end of the file, after the two namespaces close, with `using namespace HLE::XMem;` so `g_pages` and the rest are found. The same goes for Part 4's `PageBytes` and `PageWritten`.

```cpp
// Xmem.cpp, at the end, outside HLE::XMem
using namespace HLE::XMem;

void Memory::AliasesWritten(const void *a) {
  std::vector<uint8_t *> others;
  {
    std::lock_guard<std::mutex> hold(g_physical);
    auto v = g_views.upper_bound((uintptr_t)a);   // the view starting after a...
    if (v == g_views.begin()) return;
    --v;                                          // ...so this one starts at or before it
    if ((uintptr_t)a >= v->first + v->second.bytes) return;
    ULONG_PTR page = v->second.pages[((uintptr_t)a - v->first) / PAGE];
    uint8_t *here = (uint8_t *)(((uintptr_t)a) & ~(uintptr_t)(PAGE - 1));
    for (uint8_t *at : g_pages[page].at)
      if (at != here) others.push_back(at);
  }
  for (uint8_t *at : others)   // physical lock released: region locks in any order are safe
    if (Region *r = Find(at)) {
      AcquireSRWLockExclusive(&r->lock);
      uint32_t b = r->BlockOf(at);
      Changed(*r, b, b);
      ReleaseSRWLockExclusive(&r->lock);
    }
}
```

And in the fault handler (lab 06's `OnFault`), **after** releasing the region's lock. The handler now touches and checks in a loop: a submission can upload the block and protect it again (`B_RO`, Part 3) between the touch and the check, and a few tries get past that:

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

**Why after releasing?** `AliasesWritten` takes `g_physical`, and the order is `g_physical` → region. Taking `g_physical` while holding a region lock would be the reverse, and could deadlock against `XMemMapPhysicalPages` on another thread. It also takes *other* regions' locks, and holding two region locks at once in an arbitrary order is a deadlock waiting to happen too.

**What this doesn't cover:** GPU writes. If the GPU writes the mirror at A, B's mirror doesn't see it: two mirrors, two copies. Making aliases share one mirror copy would need one mirror per *page*, not per region, which is a different design. Measure first: if `stats.aliases` stays at zero for this title, there's nothing to solve.

---

## Part 4: DirectStorage writes through our view

DirectStorage (when you implement it) decompresses data straight into physical pages through `PageBytes(page)`, our own view of the section. The title's view of the same page is a different address, with its own protection, so no trap fires, and write watch doesn't apply to views anyway. The pages' contents changed without anyone noticing. So DirectStorage must say so, after writing each page:

```cpp
// Memory.h
uint8_t *PageBytes(ULONG_PTR page);   // implemented in Xmem.cpp (lab 03's `ours`)
void PageWritten(ULONG_PTR page);     // every place the title maps it is marked

// Xmem.cpp
// Our own view of a page, committed (lab 03); null: no such page, or no commit for it.
uint8_t *Memory::PageBytes(ULONG_PTR page) {
  std::lock_guard<std::mutex> hold(g_physical);
  auto it = g_pages.find(page);
  if (it == g_pages.end() || !Commit(it->second)) return nullptr;
  return it->second.ours;
}

void Memory::PageWritten(ULONG_PTR page) {
  std::vector<uint8_t *> at;
  {
    std::lock_guard<std::mutex> hold(g_physical);
    auto it = g_pages.find(page);
    if (it == g_pages.end()) return;
    at = it->second.at;
  }
  for (uint8_t *a : at)
    if (Region *r = Find(a)) {
      AcquireSRWLockExclusive(&r->lock);
      uint32_t b = r->BlockOf(a);
      Changed(*r, b, b);
      ReleaseSRWLockExclusive(&r->lock);
    }
}
```

The DirectStorage side is one line after its `memcpy` into a page:

```cpp
    memcpy(Memory::PageBytes(pages[i]) + at, bytes + done, take);
    Memory::PageWritten(pages[i]);   // the title's views of it aren't watched
```

**`find`, not `g_pages[page]`.** `operator[]` would *insert* an empty entry for an unknown page number. For `PageBytes` that returns the right answer (a null view) but grows the map with every bad number; DirectStorage relies on null meaning "no such page" (DS lab 05).

`Changed` also clears `B_GPU`. New file data replaces a GPU result, and that's the right call: DirectStorage writes come after whatever the GPU did earlier.

---

## Part 5: Prove it

```cpp
using VAllocFn = void *(WINAPI *)(void *, SIZE_T, DWORD, ULONG64, DWORD);
using AllocPagesFn = BOOL(WINAPI *)(ULONG64, SIZE_T *, ULONG_PTR *);
using MapPagesFn = void *(WINAPI *)(void *, SIZE_T, const ULONG_PTR *);

  TEST_METHOD(PoolBlocksAreTrackedPerBlock) {
    InstallOnce();
    Gpu::Init();
    auto valloc = (VAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    auto alloc = (AllocPagesFn)HleFind("xmem.dll", "XMemAllocatePhysicalPages");
    auto map = (MapPagesFn)HleFind("xmem.dll", "XMemMapPhysicalPages");
    auto *v = (uint8_t *)valloc(nullptr, 16 * Memory::BLOCK, MEM_RESERVE | 0x20400000, 0, 0x804);
    Memory::Region *r = Memory::Find(v);
    ULONG_PTR pages[16];
    SIZE_T n = 16;
    alloc(0, &n, pages);
    map(v, 16, pages);
    Assert::IsTrue((r->block[0] & (Memory::B_VIEW | Memory::B_DIRTY)) == (Memory::B_VIEW | Memory::B_DIRTY));
    uint64_t up = Memory::stats.uploadBlocks;
    Gpu::Translate(v, 16 * Memory::BLOCK);
    Gpu::Execute(nullptr, 0);
    Assert::AreEqual(up + 16, uint64_t(Memory::stats.uploadBlocks), L"every new block, once");
    Assert::IsTrue((r->block[0] & Memory::B_RO) != 0, L"trapped once the mirror matches");
    v[Memory::BLOCK + 1] = 4;   // one trap
    Assert::IsTrue((r->block[1] & (Memory::B_RO | Memory::B_DIRTY)) == Memory::B_DIRTY);
    Memory::PageBytes(pages[5])[0] = 5;   // DirectStorage's path
    Memory::PageWritten(pages[5]);
    up = Memory::stats.uploadBlocks;
    Gpu::Execute(nullptr, 0);
    Assert::AreEqual(up + 2, uint64_t(Memory::stats.uploadBlocks), L"just blocks 1 and 5");
    Assert::AreEqual(5, int(ReadMirror(v + 5 * Memory::BLOCK, 1)[0]));
    map(v, 16, nullptr);   // unmapped and unlisted: later tests' counts don't see it
    Memory::Remove(v);
  }

  TEST_METHOD(AWriteMarksEveryMappingOfThePage) {
    InstallOnce();
    Gpu::Init();
    auto valloc = (VAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    auto alloc = (AllocPagesFn)HleFind("xmem.dll", "XMemAllocatePhysicalPages");
    auto map = (MapPagesFn)HleFind("xmem.dll", "XMemMapPhysicalPages");
    auto *v = (uint8_t *)valloc(nullptr, 16 * Memory::BLOCK, MEM_RESERVE | 0x20400000, 0, 0x804);
    ULONG_PTR page;
    SIZE_T n = 1;
    alloc(0, &n, &page);
    map(v, 1, &page);                         // block 0...
    map(v + 8 * Memory::BLOCK, 1, &page);     // ...and block 8: the same page
    Gpu::Translate(v, 16 * Memory::BLOCK);
    Gpu::Execute(nullptr, 0);                 // both uploaded, both trapped
    v[10] = 77;                               // a write through block 0
    Gpu::Execute(nullptr, 0);
    Assert::AreEqual(77, int(ReadMirror(v + 8 * Memory::BLOCK + 10, 1)[0]), L"block 8's mirror saw it");
    map(v, 1, nullptr);
    map(v + 8 * Memory::BLOCK, 1, nullptr);
    Memory::Remove(v);
  }
```

---

## Done when

- [ ] uploaded view blocks are trapped read-only, and a write marks just that block;
- [ ] mapping marks blocks, and unmapping clears them;
- [ ] every page knows all its addresses; writes and `PageWritten` mark all of them;
- [ ] `stats.aliases` and `stats.poolTraps` count;
- [ ] `Lab11` tests pass;
- [ ] once the title gets as far as its menu, write down `aliases`. It decides whether Part 3's limitation matters. (Today the title stops at start-up, before it maps any pages: see DS lab 02. Come back to this when it gets further.)
