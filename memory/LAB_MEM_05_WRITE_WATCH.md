# Lab 05: finding CPU writes with write watch

**Goal:** for any registered region, find which 64 KiB blocks the CPU wrote since the last time you asked, with **one** Windows call per region. This is how the memory system knows what to copy up to the GPU before each submission (lab 09).

**Time:** half a day to a day.

**You'll touch:** `Memory.h`, `Memory.cpp`, `Xmem.cpp`, `MemoryTests.cpp`.

**Before you start:** lab 04 is done; GPU-visible reservations are regions.

---

## Part 0: The problem

The title writes GPU memory with the CPU all the time: vertex data, constants, animation matrices. Our GPU reads a **copy** of that memory in VRAM (the mirror, lab 08). Before each GPU submission, the copy must be brought up to date.

Copying everything every time is out. The title has gigabytes of GPU memory, and the bus moves about 13 GB/s, so a full copy of 4 GB would take 300 ms, every submission. We must copy **only what changed**. That needs an answer to: **which bytes did the CPU write since last time?**

Four ways to find out:

| Method | How | Cost | Verdict |
|---|---|---|---|
| Compare | Keep a copy, compare (or hash) before each submission | Reads all memory every time: ~43 GB/s at best | Only for small ranges |
| Trap every write | Make pages read-only, catch the fault on each first write | ~2 µs per page *per submission* | Too slow for memory written every frame |
| Ask the title | — | — | It doesn't tell us |
| **Ask Windows** | **Write watch**: Windows remembers which pages were written | ~5 ns per clean page, ~80 ns per dirty one | **Yes** |

---

## Part 1: How write watch works

The CPU's page-table entries have a **dirty bit**, which the hardware sets automatically the first time a page is written. Windows uses it for its own purposes (knowing which pages need saving to the page file). For a reservation made with `MEM_WRITE_WATCH`, Windows also keeps that information for you, and lets you read and clear it.

```cpp
// Watched memory: MEM_WRITE_WATCH must be given when RESERVING.
void *p = VirtualAlloc(nullptr, size, MEM_RESERVE | MEM_COMMIT | MEM_WRITE_WATCH, PAGE_READWRITE);

// Which pages were written since the reservation or the last reset?
std::vector<void *> pages(size / 4096);
ULONG_PTR count = pages.size();   // in: room in the array; out: pages returned
ULONG granularity;                // out: the page size, 4096
UINT failed = GetWriteWatch(WRITE_WATCH_FLAG_RESET,   // and forget them, so next time is fresh
                            p, size, pages.data(), &count, &granularity);
// failed == 0 on success. pages[0 .. count) are the written pages' addresses, lowest first.
```

The rules:
1. **Only at reservation time.** You can't add watching to existing memory. That's why it goes into `XMemVirtualAlloc` (Part 4).
2. **Private memory only.** Views of sections (lab 03's physical pages) can't be watched. Those regions get a different method in lab 11.
3. **Writes only.** Reading a page never marks it.
4. **Per page.** One byte written marks its whole 4 KiB page.
5. **`WRITE_WATCH_FLAG_RESET`** reads and clears in one step, so a write racing with the call is reported either now or next time, never lost.
6. **Give room for every page.** If the array is too small, you get only the first pages. Whether the rest are still reset isn't something you want to depend on. Size it for the whole range.

### Experiment

```cpp
TEST_CLASS(Lab05WriteWatch) {
 public:
  TEST_METHOD(WriteWatchSeesWritesOnly) {
    const size_t N = 1 << 20;
    auto *p = (uint8_t *)VirtualAlloc(nullptr, N, MEM_RESERVE | MEM_COMMIT | MEM_WRITE_WATCH, PAGE_READWRITE);
    std::vector<void *> pages(N / 4096);
    auto dirty = [&] {
      ULONG_PTR n = pages.size();
      ULONG g;
      GetWriteWatch(WRITE_WATCH_FLAG_RESET, p, N, pages.data(), &n, &g);
      return n;
    };
    Assert::AreEqual(ULONG_PTR(0), dirty(), L"nothing written yet");
    p[10] = 1;
    p[20] = 1;              // same page
    p[5 * 4096] = 1;        // another page
    volatile uint8_t x = p[9 * 4096];   // a read
    (void)x;
    Assert::AreEqual(ULONG_PTR(2), dirty(), L"two pages written, the read doesn't count");
    Assert::IsTrue(pages[0] == p && pages[1] == p + 5 * 4096, L"lowest address first");
    Assert::AreEqual(ULONG_PTR(0), dirty(), L"the reset cleared them");
  }
};
```

> **Exercise 1.1:** a thread writes a page *during* the `GetWriteWatch(RESET)` call. Can the write be lost? Think about what "reads and clears in one step" protects against.

---

## Part 2: What it costs

The design rests on three measured numbers. Measure them yourself:

```cpp
  TEST_METHOD(MeasureWriteWatch) {
    const size_t N = 256 << 20;   // 256 MiB, 65,536 pages
    auto *p = (uint8_t *)VirtualAlloc(nullptr, N, MEM_RESERVE | MEM_COMMIT | MEM_WRITE_WATCH, PAGE_READWRITE);
    std::vector<void *> pages(N / 4096);
    for (size_t i = 0; i < N; i += 4096) p[i] = 1;   // bring every page in
    auto query = [&](size_t bytes) {
      ULONG_PTR n = pages.size();
      ULONG g;
      GetWriteWatch(WRITE_WATCH_FLAG_RESET, p, bytes, pages.data(), &n, &g);
      return n;
    };
    query(N);   // start clean
    LARGE_INTEGER f, a, b, c, d;
    QueryPerformanceFrequency(&f);
    QueryPerformanceCounter(&a);
    query(N);                                        // all clean
    QueryPerformanceCounter(&b);
    for (size_t i = 0; i < N; i += 4096 * 16) p[i] = 2;   // 4,096 pages dirty
    QueryPerformanceCounter(&c);
    ULONG_PTR found = query(N);
    QueryPerformanceCounter(&d);
    auto us = [&](LARGE_INTEGER x, LARGE_INTEGER y) { return (y.QuadPart - x.QuadPart) * 1e6 / f.QuadPart; };
    Logger::WriteMessage((L"clean scan: " + std::to_wstring(us(a, b) * 1000 / (N / 4096)) + L" ns/page; " +
                          L"with 4096 dirty: " + std::to_wstring((us(c, d) - us(a, b)) * 1000 / found) +
                          L" ns per dirty page extra\n").c_str());
  }
```

The reference PC measured **5.4 ns per clean page**, about **80 ns per dirty page**, and **1.24 µs per call**. What they mean:

- **A clean scan isn't free.** 256 MiB of untouched memory costs ~350 µs to scan. NVictory's logs showed a 90 MB range scanned five times a frame with nothing written: 0.67 ms a frame wasted. Lab 06 fixes this with traps: regions clean for a long time stop being scanned.
- **Per-call overhead dominates small queries.** Scanning sixteen 64 KiB pieces separately costs sixteen times 1.24 µs; one query over the whole range costs one. NVictory measured "pieces" as 4.6× slower. Hence the rule: **one call per region, never per buffer**.
- **Dirty pages are cheap enough.** Even 10,000 written pages are under 1 ms to find.

> **Exercise 2.1:** a region of 512 MiB has 100 dirty pages. Estimate the cost of one scan. Now split it into 512 scans of 1 MiB each: estimate again.

---

## Part 3: From pages to blocks

The GPU side copies in **64 KiB blocks** (it maps 64 KiB tiles, and many small copies have no penalty, §2.1). So `DirtyBlocks` turns page addresses into block numbers:

```cpp
// Memory.h
// The 64 KiB blocks of `r` the CPU wrote since the last call: block
// numbers from the region's start, in order, each once. One GetWriteWatch
// for the region. Region locked by the caller.
void DirtyBlocks(Region &r, std::vector<uint32_t> &blocks);
```

```cpp
// Memory.cpp
void DirtyBlocks(Region &r, std::vector<uint32_t> &blocks) {
  if (!r.watched) return;
  // Room for every page of the region (rule 6). Kept per thread and grown
  // as needed, so a scan allocates nothing after the first.
  static thread_local std::vector<void *> pages;
  ULONG_PTR n = (r.size + 4095) / 4096;
  if (pages.size() < n) pages.resize(n);
  ULONG granularity;
  if (GetWriteWatch(WRITE_WATCH_FLAG_RESET, r.base, r.size, pages.data(), &n, &granularity)) n = 0;
  uint32_t last = UINT32_MAX;
  for (ULONG_PTR i = 0; i < n; i++) {
    uint32_t b = r.BlockOf(pages[i]);
    if (b != last) blocks.push_back(last = b);   // pages come lowest first: a block's pages are together
  }
}
```

The details that matter:
- **`thread_local`:** a 1 GiB region needs a 262,144-entry array, 2 MiB. Allocating that on every call would cost more than the scan. One buffer per thread, reused, costs nothing after the first call, and threads can scan different regions at once without sharing it.
- **Failure means "nothing found".** If `GetWriteWatch` fails (it shouldn't, for a watched region), `n` isn't trustworthy. Set it to 0 rather than reading garbage addresses. An earlier version of the fork didn't, and an unwatched region produced thousands of bogus block numbers.
- **Deduplication is one comparison.** Pages come sorted, so all pages of one block are adjacent, and comparing with the previous block number is enough. No set, no sort.
- **The caller holds the region's lock.** Two threads scanning one region at once would each get half the dirty pages; one would copy them, and the other would think the region was clean. Holding `r.lock` exclusively makes the scan-and-copy one step.

---

## Part 4: Watching the title's memory

Add `MEM_WRITE_WATCH` to fresh GPU-visible reservations in `XMemVirtualAlloc`. Placeholders can't have it.

```cpp
  Memory::Kind k = Memory::KindOf(protect);
  // ...
  if (!address) {
    kind |= MEM_RESERVE;
    if (!placeholder && k != Memory::Kind::CpuOnly) kind |= MEM_WRITE_WATCH;
    // ... address requirements as before
  }
```

Why not watch CPU-only memory too? Nothing ever asks about it. Watching costs Windows a little bookkeeping on every first write to a page, and that's wasted on memory we never scan.

### Counters

Add the first counters now; lab 12 turns them into a report line, and they'll tell you whether each later lab paid off.

```cpp
// Memory.h
#include <atomic>
struct Stats {
  std::atomic<uint64_t> watchCalls, watchBytes, watchPages;
};
extern Stats stats;

// Memory.cpp
Stats stats;
// in DirtyBlocks, after the call:
  stats.watchCalls++;
  stats.watchBytes += r.size;
  stats.watchPages += n;
```

`std::atomic` because many threads add to them. A `++` on a plain integer from two threads can lose counts. Atomic increments cost a few nanoseconds, far below the scan itself.

---

## Part 5: Prove it

```cpp
  TEST_METHOD(DirtyBlocksGivesEachWrittenBlockOnce) {
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT | MEM_WRITE_WATCH, PAGE_READWRITE);
    Memory::Region *r = Memory::Add(p, 1 << 20, Memory::Kind::Shared, true);
    p[0] = 1;
    p[4096] = 1;                       // block 0 again (another page of it)
    p[3 * Memory::BLOCK + 10] = 1;     // block 3
    p[15 * Memory::BLOCK] = 1;         // the last block
    std::vector<uint32_t> blocks;
    AcquireSRWLockExclusive(&r->lock);
    Memory::DirtyBlocks(*r, blocks);
    ReleaseSRWLockExclusive(&r->lock);
    Assert::AreEqual(size_t(3), blocks.size());
    Assert::AreEqual(0u, blocks[0]);
    Assert::AreEqual(3u, blocks[1]);
    Assert::AreEqual(15u, blocks[2]);
    blocks.clear();
    AcquireSRWLockExclusive(&r->lock);
    Memory::DirtyBlocks(*r, blocks);
    ReleaseSRWLockExclusive(&r->lock);
    Assert::IsTrue(blocks.empty(), L"the reset cleared them");
  }

  TEST_METHOD(UnwatchedRegionsFindNothing) {
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);   // not watched
    Memory::Region *r = Memory::Add(p, 1 << 20, Memory::Kind::Shared, false);
    p[0] = 1;
    std::vector<uint32_t> blocks;
    Memory::DirtyBlocks(*r, blocks);
    Assert::IsTrue(blocks.empty());
  }

  TEST_METHOD(XMemWatchesGpuMemory) {
    auto valloc = (XMemVirtualAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    auto *g = (uint8_t *)valloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, 0, PAGE_READWRITE | 0x800);
    Memory::Region *r = Memory::Find(g);
    g[2 * Memory::BLOCK] = 5;
    std::vector<uint32_t> blocks;
    Memory::DirtyBlocks(*r, blocks);
    Assert::AreEqual(size_t(1), blocks.size());
    Assert::AreEqual(2u, blocks[0]);
  }
```

---

## Done when

- [ ] fresh GPU-visible, non-placeholder reservations are made with `MEM_WRITE_WATCH`;
- [ ] `DirtyBlocks` returns each written block once, in order, with one `GetWriteWatch`;
- [ ] the first three counters exist;
- [ ] `Lab05WriteWatch` passes, and you've written down your own three costs.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

No. Windows reads and clears each page's state in one step. A write that lands before the clear is reported now; one that lands after sets the state again and is reported next time. What *can* happen is that the write is reported now while the bytes we copy are partly old and partly new. That's fine: the page will be dirty again next time if the write wasn't complete, because a write to a cleared page marks it again. The pattern that *loses* writes is "read the dirty list, copy, then reset separately". A write between the copy and the reset is cleared without ever being copied.
</details>

<details>
<summary>Exercise 2.1</summary>

One scan: 131,072 pages × 5.4 ns ≈ 0.71 ms, plus 100 × 80 ns = 8 µs, plus one 1.24 µs call: about 0.72 ms. In 512 pieces, the per-page cost is the same 0.71 ms, plus 512 × 1.24 µs = 0.63 ms of call overhead, so about 1.35 ms, nearly double. And both are expensive for 100 dirty pages. That's the real lesson, and lab 06's traps answer it.
</details>
