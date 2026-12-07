# Lab 03: physical pages and placeholders

**Goal:** implement the console's physical-page API:
- `XMemAllocatePhysicalPages` and `XMemFreePhysicalPages`;
- `XMemMapPhysicalPages` and `XMemMapPhysicalPagesScatter`.

The title can then allocate numbered 64 KiB pages and map each of them wherever it wants, at one address or several, and move them around without copying a byte.

**Time:** one to one and a half days. Part 2 (placeholders) is the hardest idea in the first half of the series; do its experiment slowly.

**You'll touch:** `src/HLE/Xmem.cpp`, `MemoryTests.cpp`.

**Before you start:** labs 01 and 02 are done. You can explain reserve vs commit, and why reservations start on 64 KiB boundaries.

---

## Part 0: What the console gives the title

On the console, a title can work one level below ordinary allocation:

1. **Allocate physical pages:** "give me 1,000 pages of 64 KiB". It gets back 1,000 **page numbers**.
2. **Reserve address space** for them, with `XMemVirtualAlloc` and the 64 KiB-page bit, **without** committing (lab 02, Exercise 1.1).
3. **Map:** "put pages 17, 18, 400 at addresses A, A + 64 KiB, A + 128 KiB". From then on, those addresses *are* those pages.

Then the powerful part:
- **The same page can be mapped at several addresses.** All of them show the same bytes; a write through one is visible through the others.
- **Mapping is cheap and copies nothing.** To "move" 100 MB of texture data to another address, the title remaps the pages: only page-table entries change.
- **Unmapping keeps the page.** Its contents survive, and it can be mapped again elsewhere.

Titles use this for **streaming pools**: a big address range for, say, the texture pool, filled with pages as data streams in, rearranged as the camera moves, and compacted without copying. It's also how DirectStorage on the console delivers data straight into pages (lab 11).

> **Exercise 0.1:** why can't you implement this with `VirtualAlloc` and `memcpy`? Name two things that would break or become slow.

---

## Part 1: Shared memory on Windows: sections and views

Windows has the same idea under different names:

| Console | Windows |
|---|---|
| Physical pages | A **section** (`CreateFileMapping`): a chunk of memory that exists independently of any address |
| Mapping pages at an address | A **view** (`MapViewOfFile`): a window onto part of a section, at some address |
| Same page at two addresses | Two views of the same part of one section |

A section backed by the **page file** (pass `INVALID_HANDLE_VALUE` instead of a file) is just shareable memory:

```cpp
// 1 MiB of shareable memory, committed now (SEC_COMMIT), read/write.
HANDLE section = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_COMMIT,
                                    0, 1 << 20,     // size, high and low 32 bits
                                    nullptr);       // no name: private to us

// Two views of its first 64 KiB, at addresses Windows picks.
auto *a = (uint8_t *)MapViewOfFile(section, FILE_MAP_WRITE, 0, 0, 64 * 1024);
auto *b = (uint8_t *)MapViewOfFile(section, FILE_MAP_WRITE, 0, 0, 64 * 1024);
a[5] = 42;
// b[5] is now 42: same physical pages, two addresses.
```

**The rule that shapes everything:** a view's offset into the section must be a multiple of the **allocation granularity**, 64 KiB. Lucky us: console pages are 64 KiB, so every console page starts on a legal offset.

The problem: `MapViewOfFile` picks the address, or takes one you give it **only if nothing is there**. But the title has already **reserved** the address range (step 2 above), so the addresses aren't free, and `MapViewOfFile` refuses. You can't release the reservation first and map into the hole either: another thread could take the addresses in between. We need a reservation that a view is *allowed* to replace.

---

## Part 2: Placeholders

Windows 10 (1803) added exactly that: a **placeholder** is a reservation that can be **replaced** by a view, and can come back when the view is unmapped. Four calls manage them:

| Call | What it does |
|---|---|
| `VirtualAlloc2(…, MEM_RESERVE \| MEM_RESERVE_PLACEHOLDER, PAGE_NOACCESS, …)` | Reserve a range as one placeholder |
| `VirtualFree(at, size, MEM_RELEASE \| MEM_PRESERVE_PLACEHOLDER)` | **Split:** make `[at, at + size)` a placeholder of its own, out of a bigger one |
| `MapViewOfFile3(section, …, at, offset, size, MEM_REPLACE_PLACEHOLDER, …)` | **Map:** replace the placeholder at `at` with a view. The placeholder must be **exactly** `size` bytes |
| `UnmapViewOfFile2(process, at, MEM_PRESERVE_PLACEHOLDER)` | **Unmap:** the view goes, a placeholder of its size comes back |

And one more for tidying up:

| Call | What it does |
|---|---|
| `VirtualFree(at, size, MEM_RELEASE \| MEM_COALESCE_PLACEHOLDERS)` | **Merge:** adjacent placeholders covering exactly `[at, at + size)` become one |

### The rule that causes all the trouble

`MapViewOfFile3` replaces **exactly one placeholder of exactly the view's size**. Not part of one, and not two side by side. Picture a 16-page reservation:

```
start:            [ placeholder, 16 pages                                   ]
map 2 pages at 2: [ ph 2 ][ view 2 ][ ph 12                                  ]   (split first, then map)
unmap it:         [ ph 2 ][ ph 2  ][ ph 12                                   ]   three placeholders now
map 4 pages at 1: needs [1, 5) to be ONE placeholder, but it touches all three → error 487
```

So before every map you must **carve the exact range**: split off the parts of placeholders that stick out of it, then merge the pieces inside it. This was tested on your PC. Without carving, the map fails with error 487 (`ERROR_INVALID_ADDRESS`); with it, it succeeds.

### `ExactPlaceholder`, explained

```cpp
// Makes [at, at + bytes) exactly one placeholder. All of it must be
// placeholder now (nothing mapped there).
static void ExactPlaceholder(uint8_t *at, SIZE_T bytes) {
  int pieces = 0;
  for (uint8_t *p = at; p < at + bytes;) {
    MEMORY_BASIC_INFORMATION mi;
    VirtualQuery(p, &mi, sizeof(mi));
    // Each placeholder is its own allocation: it starts at AllocationBase.
    // (BaseAddress is just the page we asked about, rounded down.)
    uint8_t *start = (uint8_t *)mi.AllocationBase;
    uint8_t *end = (uint8_t *)mi.BaseAddress + mi.RegionSize;
    // The part of this placeholder inside our range.
    uint8_t *s = start < at ? at : start;
    uint8_t *e = end > at + bytes ? at + bytes : end;
    if (s != start || e != end)   // it sticks out: split our part off
      VirtualFree(s, e - s, MEM_RELEASE | MEM_PRESERVE_PLACEHOLDER);
    pieces++;
    p = e;
  }
  if (pieces > 1)   // several placeholders now tile the range exactly: merge them
    VirtualFree(at, bytes, MEM_RELEASE | MEM_COALESCE_PLACEHOLDERS);
}
```

How it works:
- **The loop visits each placeholder the range touches.** `VirtualQuery(p)` describes the run starting at `p`. Because every placeholder is a separate allocation, a run never crosses from one placeholder into the next, and `RegionSize` takes you to the end of the current one.
- **`AllocationBase` vs `BaseAddress`:** this is the subtle line. `BaseAddress` is *the page you asked about*, not the start of the placeholder. For the first piece, `p` is in the middle of a placeholder, and only `AllocationBase` says where it really starts. Using `BaseAddress` here was the bug the experiment caught: the helper thought nothing stuck out and skipped the split.
- **Splitting** keeps the outside parts as placeholders and makes our part its own placeholder.
- **Merging** needs the range to be covered *exactly* by whole placeholders, which the loop just arranged.
- **Already one placeholder of the right size** (the common case): no split, one piece, no merge. Nothing happens.

### Experiment

Put this in `MemoryTests.cpp` and step through it, watching `VirtualQuery` in the debugger after each line:

```cpp
#pragma comment(lib, "onecore.lib")

TEST_CLASS(Lab03Placeholders) {
 public:
  TEST_METHOD(AViewReplacesExactlyOnePlaceholder) {
    const SIZE_T P = 64 * 1024;
    auto *r = (uint8_t *)VirtualAlloc2(GetCurrentProcess(), nullptr, 16 * P,
                                       MEM_RESERVE | MEM_RESERVE_PLACEHOLDER, PAGE_NOACCESS, nullptr, 0);
    HANDLE s = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_COMMIT, 0, 16 * P, nullptr);

    ExactPlaceholder(r + 2 * P, 2 * P);
    void *v = MapViewOfFile3(s, GetCurrentProcess(), r + 2 * P, 0, 2 * P, MEM_REPLACE_PLACEHOLDER,
                             PAGE_READWRITE, nullptr, 0);
    Assert::IsTrue(v == r + 2 * P);
    UnmapViewOfFile2(GetCurrentProcess(), v, MEM_PRESERVE_PLACEHOLDER);

    // [1, 5) now spans three placeholders: a plain map fails...
    Assert::IsNull(MapViewOfFile3(s, GetCurrentProcess(), r + P, 0, 4 * P, MEM_REPLACE_PLACEHOLDER,
                                  PAGE_READWRITE, nullptr, 0));
    // ...and succeeds once the range is carved.
    ExactPlaceholder(r + P, 4 * P);
    Assert::IsTrue(MapViewOfFile3(s, GetCurrentProcess(), r + P, 0, 4 * P, MEM_REPLACE_PLACEHOLDER,
                                  PAGE_READWRITE, nullptr, 0) == r + P);
  }

  TEST_METHOD(TwoViewsAreTheSameBytes) {
    const SIZE_T P = 64 * 1024;
    HANDLE s = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_COMMIT, 0, P, nullptr);
    auto *a = (volatile uint8_t *)MapViewOfFile(s, FILE_MAP_WRITE, 0, 0, P);
    auto *b = (volatile uint8_t *)MapViewOfFile(s, FILE_MAP_WRITE, 0, 0, P);
    Assert::IsTrue(a != b);
    a[5] = 42;
    Assert::AreEqual(42, int(b[5]));
  }
};
```

(`ExactPlaceholder` is `static` in `Xmem.cpp`. For this experiment, paste a copy above the test class; Part 5's tests go through the real API instead.)

> **Exercise 2.1:** after `UnmapViewOfFile2(…, MEM_PRESERVE_PLACEHOLDER)`, what's at the view's addresses: free, reserved, or committed? What would happen if you forgot `MEM_PRESERVE_PLACEHOLDER`?

---

## Part 3: Page numbers: our bookkeeping

The title only ever sees page **numbers**. Behind each number, we need to know where its bytes live. The plan:

- **One section per `XMemAllocatePhysicalPages` call,** big enough for all the pages asked for. Page *i* of the call is the 64 KiB at offset `i × 64 KiB` in that section.
- **A map from page number to slice:** which section, and at what offset.
- **Our own view of every section, kept forever.** That gives us a pointer to every page's bytes, wherever (or whether) the title has it mapped. We'll need it: DirectStorage (lab 11) writes data into pages the title may not have mapped yet, and the GPU side reads pages by number.

```cpp
#include <mutex>
#include <unordered_map>

struct Slice {
  HANDLE section;
  ULONG64 offset;   // in the section, a multiple of 64 KiB
  uint8_t *ours;    // the page through our own view of the section
  bool committed;   // false until first mapped or written, in a section that couldn't be committed whole
};
static std::unordered_map<ULONG_PTR, Slice> g_pages;   // page number -> slice
static ULONG_PTR g_nextPage = 0x100000;                // numbers we hand out; 0 means "none"
constexpr ULONG_PTR FRAMES = 16;                       // 4 KiB frames in a 64 KiB page
static std::mutex g_physical;                          // guards everything in this part
constexpr SIZE_T PAGE = 64 * 1024;
```

**Why start at `0x100000`?** Page number 0 means "unmap" in the scatter call (Part 5). Starting high also makes page numbers easy to tell apart from addresses and counts in logs.

**Why step by 16?** A page number counts **4 KiB frames**, not pages: a 64 KiB page is 16 frames, so every number the console hands out is a multiple of 16. The title relies on it. It keeps a page number in a 21-bit field as `number >> 4` and rebuilds it with `<< 4`. Hand out consecutive numbers instead and every 16 of them come back as the same number: 16 different allocations end up sharing one page, and each overwrites the others. Nothing fails at the time; data just turns up wrong later (the GPU labs track one such case down to the title's shaders).

**Why a mutex?** The title calls these from many threads at once, streaming threads especially. `std::unordered_map` isn't safe to change from two threads at the same time. One lock around the bookkeeping is simple and cheap; these calls aren't per-frame-hot.

### Allocate and free

A title can ask for a lot at once: this one allocates 99,776 pages, 6.1 GiB, in one call. Committing that in one piece needs that much free commit (RAM plus page file, less what's in use) on the host, and a busy machine may not have it. So try to commit the section whole, and if Windows refuses, **reserve** it instead and commit each page the first time it's mapped or written. A page committed through one view of a section is committed for every view, so commit through our own view, once per page:

```cpp
// A page of a section that couldn't be committed whole is committed the
// first time it's mapped or written, through our view: a page committed
// through one view is committed for all of them. Caller holds g_physical.
static bool Commit(Slice &slice) {
  if (slice.committed) return true;
  if (VirtualAlloc(slice.ours, PAGE, MEM_COMMIT, PAGE_READWRITE)) {
    slice.committed = true;
    return true;
  }
  DWORD error = GetLastError();
  static bool said;
  if (!said) {
    said = true;
    MEMORYSTATUSEX m = {sizeof m};
    GlobalMemoryStatusEx(&m);
    fprintf(stderr,
            "[fail] committing physical pages -> error %lu: %llu MiB of %llu MiB of commit in use. "
            "Close other applications or grow the page file.\n",
            error, (m.ullTotalPageFile - m.ullAvailPageFile) >> 20, m.ullTotalPageFile >> 20);
  }
  return false;
}

// XMemAllocatePhysicalPages(flags, count, pages): *count in and out.
static BOOL WINAPI XMemAllocatePhysicalPages(ULONG64 flags, SIZE_T *count, ULONG_PTR *pages) {
  ULONG64 bytes = ULONG64(*count) * PAGE;
  HANDLE s = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_COMMIT,
                                DWORD(bytes >> 32), DWORD(bytes), nullptr);
  bool whole = s != nullptr;
  if (!s) {
    // the host's commit can't take the whole section at once: reserve it,
    // and commit each page when it's first mapped or written
    s = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_RESERVE,
                           DWORD(bytes >> 32), DWORD(bytes), nullptr);
    if (s) {
      fprintf(stderr, "[warn] XMemAllocatePhysicalPages(count %zu): %llu MiB can't be committed at once; "
              "pages are committed as they're mapped\n", *count, (unsigned long long)(bytes >> 20));
    }
  }
  if (!s) {
    *count = 0;
    return FALSE;
  }
  auto *ours = (uint8_t *)MapViewOfFile(s, FILE_MAP_WRITE, 0, 0, SIZE_T(bytes));
  std::lock_guard<std::mutex> hold(g_physical);
  for (SIZE_T i = 0; i < *count; i++) {
    pages[i] = g_nextPage;
    g_nextPage += FRAMES;
    Slice &slice = g_pages[pages[i]];
    slice = {s, ULONG64(i) * PAGE, ours + i * PAGE};
    slice.committed = whole;
  }
  return TRUE;
}

// Pages are forgotten; their section stays (a page still mapped somewhere
// keeps its bytes, as on the console).
static BOOL WINAPI XMemFreePhysicalPages(SIZE_T count, const ULONG_PTR *pages) {
  std::lock_guard<std::mutex> hold(g_physical);
  for (SIZE_T i = 0; i < count; i++) g_pages.erase(pages[i]);
  return TRUE;
}
```

Notes:
- **`SEC_COMMIT`** charges the commit up front, like the console, where allocated physical pages are real memory. It's still lazily backed by RAM (lab 01, Part 2). **`SEC_RESERVE`** charges nothing until a page is committed; a reserved page that's touched before it's committed is an access violation, which is why every way into a page (`XMemMapPhysicalPages` here, `PageBytes` in lab 11) commits it first.
- **All or nothing:** if the section can't be created, report zero pages. A partial allocation the title didn't expect is worse than a clean failure.
- **Freeing doesn't release the section.** A section can only go when all of its pages are free *and* unmapped. Tracking that adds a reference count per section. Leave it as a known shortcut, written down in a comment so you find it again when memory use matters.

---

## Part 4: Reservations that will hold pages

The title reserves the range with `XMemVirtualAlloc` and the 64 KiB-page bits, **without** `MEM_COMMIT`. In lab 02 that became a plain reservation, which a view can't replace. Make it a placeholder instead:

```cpp
// in XMemVirtualAlloc, after computing `host` and `kind`:
  bool placeholder = (type & PAGES_64K) == PAGES_64K && !(type & MEM_COMMIT);
  if (placeholder) {
    if (type & MEM_REPLACE_PLACEHOLDER) return address;
    kind = MEM_RESERVE | MEM_RESERVE_PLACEHOLDER;
    host = PAGE_NOACCESS;   // placeholders take no protection
  }
```

- **Both bits must be set** (`== PAGES_64K`): 2 MiB-page reservations are ordinary memory.
- **Not committed:** a 64 KiB-page reservation the title commits itself is ordinary memory too.
- **`MEM_REPLACE_PLACEHOLDER`:** the title carves a piece out of a placeholder it reserved itself. The piece stays a placeholder; mapping pages into it splits it (Part 5).

> **Exercise 4.1:** the title reserves 1 GiB this way and maps 100 pages into it. How much commit charge does the reservation cost? How much do the pages cost?

---

## Part 5: Mapping

### `XMemMapPhysicalPages`

```cpp
void *XMemMapPhysicalPages(void *address, SIZE_T count, const ULONG_PTR *pages);
```

Map `count` pages, in order, starting at `address`, replacing whatever was mapped there. A null `pages` means **unmap** that range. We keep a table of our views, so we know what's mapped where:

```cpp
static std::unordered_map<uintptr_t, SIZE_T> g_views;   // view start -> its size

// Whatever views are in [at, at + bytes) go, leaving placeholders.
static void UnmapRange(uintptr_t at, SIZE_T bytes) {
  for (uintptr_t a = at; a < at + bytes;) {
    auto v = g_views.find(a);
    if (v == g_views.end()) {
      a += PAGE;
      continue;
    }
    UnmapViewOfFile2(GetCurrentProcess(), (void *)a, MEM_PRESERVE_PLACEHOLDER);
    a += v->second;
    g_views.erase(v);
  }
}

static void *WINAPI XMemMapPhysicalPages(void *address, SIZE_T n, const ULONG_PTR *pages) {
  uintptr_t base = (uintptr_t)address;
  std::lock_guard<std::mutex> hold(g_physical);
  UnmapRange(base, n * PAGE);
  if (!pages) return address;
  for (SIZE_T i = 0; i < n;) {
    // A run: consecutive pages that are consecutive slices of one section
    // can share one view.
    Slice first = g_pages[pages[i]];
    SIZE_T run = 1;
    while (i + run < n) {
      Slice next = g_pages[pages[i + run]];
      if (next.section != first.section || next.offset != first.offset + run * PAGE) break;
      run++;
    }
    for (SIZE_T k = 0; k < run; k++) Commit(g_pages[pages[i + k]]);
    auto *at = (uint8_t *)(base + i * PAGE);
    ExactPlaceholder(at, run * PAGE);
    MapViewOfFile3(first.section, GetCurrentProcess(), at, first.offset, run * PAGE,
                   MEM_REPLACE_PLACEHOLDER, PAGE_READWRITE, nullptr, 0);
    g_views[(uintptr_t)at] = run * PAGE;
    i += run;
  }
  return address;
}
```

### Why runs?

The obvious version maps one view per page. That works, but views aren't free. Each costs kernel bookkeeping and a `VirtualQuery` run of its own, and the title often maps hundreds of pages from one allocation in order. A run of 100 consecutive slices becomes **one** view instead of 100. That's fewer calls now, and in lab 06 fewer runs to protect.

### Why unmap first?

The console's semantics are "replace whatever was there". The title remaps freely, and a view can't replace a view. Mapped addresses must go back to being placeholders first.

### Why does `UnmapRange` only find views at their *start*?

`g_views` is keyed by start address. Walking the range in 64 KiB steps meets every view's start, *if the title unmaps whole views*. If it unmapped half a view, the view's start would be outside the range and we'd miss it. The console allows that, but this title maps and unmaps whole runs. Note the assumption in a comment. If a title ever breaks it, the symptom is a failed `MapViewOfFile3` (error 487) on the next map. That's easy to spot if you log failures; add the log line now.

### Scatter

```cpp
// One page at each address; a page number of 0 (or null `pages`) unmaps.
static BOOL WINAPI XMemMapPhysicalPagesScatter(void *const *addresses, SIZE_T n, const ULONG_PTR *pages) {
  for (SIZE_T i = 0; i < n; i++)
    XMemMapPhysicalPages(addresses[i], 1, pages && pages[i] ? &pages[i] : nullptr);
  return TRUE;
}
```

---

## Part 6: Prove it

```cpp
using AllocPagesFn = BOOL(WINAPI *)(ULONG64, SIZE_T *, ULONG_PTR *);
using MapPagesFn = void *(WINAPI *)(void *, SIZE_T, const ULONG_PTR *);

TEST_CLASS(Lab03PhysicalPages) {
 public:
  TEST_METHOD(OnePageAtTwoAddresses) {
    auto valloc = (XMemVirtualAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    auto alloc = (AllocPagesFn)HleFind("xmem.dll", "XMemAllocatePhysicalPages");
    auto map = (MapPagesFn)HleFind("xmem.dll", "XMemMapPhysicalPages");
    const SIZE_T P = 64 * 1024;
    auto *v = (uint8_t *)valloc(nullptr, 16 * P, MEM_RESERVE | 0x20400000, 0, PAGE_READWRITE);
    ULONG_PTR pages[4];
    SIZE_T n = 4;
    Assert::IsTrue(alloc(0, &n, pages) != FALSE);
    map(v, 4, pages);                      // pages 0-3 at 0-3
    map(v + 8 * P, 1, &pages[2]);          // page 2 again, at 8
    v[2 * P + 7] = 9;
    Assert::AreEqual(9, int(((volatile uint8_t *)v)[8 * P + 7]), L"same page, two addresses");
  }

  TEST_METHOD(RemapReplacesAndKeepsBytes) {
    auto valloc = (XMemVirtualAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    auto alloc = (AllocPagesFn)HleFind("xmem.dll", "XMemAllocatePhysicalPages");
    auto map = (MapPagesFn)HleFind("xmem.dll", "XMemMapPhysicalPages");
    const SIZE_T P = 64 * 1024;
    auto *v = (uint8_t *)valloc(nullptr, 16 * P, MEM_RESERVE | 0x20400000, 0, PAGE_READWRITE);
    ULONG_PTR pages[4];
    SIZE_T n = 4;
    alloc(0, &n, pages);
    map(v + 2 * P, 2, pages);              // two pages at 2
    v[2 * P] = 1;
    map(v + 2 * P, 2, nullptr);            // unmap
    ULONG_PTR order[4] = {pages[3], pages[0], pages[1], pages[2]};
    map(v + P, 4, order);                  // four at 1: spans three placeholders
    Assert::AreEqual(1, int(((volatile uint8_t *)v)[2 * P]), L"page 0, now at 2, kept its byte");
  }
};
```

The second test is the one the placeholder experiment was about. Without `ExactPlaceholder`, its last map fails and the read faults.

---

## Done when

- [ ] 64 KiB-page reservations without commit become placeholders;
- [ ] all four physical-page functions are implemented, with `ExactPlaceholder` before every map;
- [ ] `Lab03Placeholders` and `Lab03PhysicalPages` pass;
- [ ] a title run shows no `[stub] XMem…PhysicalPages` lines.

---

## Answers

<details>
<summary>Exercise 0.1</summary>

1. **Aliasing:** a page mapped at two addresses must show one set of bytes. With copies, a write through one address wouldn't appear at the other unless you copied on every write, which you can't even detect cheaply.
2. **Speed:** a remap of 100 MB would become a 100 MB copy. Titles remap constantly while streaming; copying would cost milliseconds each time.

Bonus: unmapping would have to save the bytes somewhere, and mapping restore them. That's more copies again.
</details>

<details>
<summary>Exercise 2.1</summary>

Reserved: a placeholder is a kind of reservation (`MEM_RESERVE` in `VirtualQuery`). Without `MEM_PRESERVE_PLACEHOLDER`, the view's addresses become **free**. Another allocation could take them, and the title's next map there would fail because the placeholder is gone. That's the race placeholders exist to prevent.
</details>

<details>
<summary>Exercise 4.1</summary>

The reservation costs no commit, because placeholders are reservations. The pages cost 100 × 64 KiB = 6.25 MiB of commit, charged once, at `XMemAllocatePhysicalPages`, whether or not they're mapped. Mapping costs no extra commit.
</details>
