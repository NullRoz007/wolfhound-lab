# Lab 04: the region table

**Goal:** a table of every GPU-visible reservation the title makes, its **regions**. Given any address, it says quickly which region it's in, or that it's in none. Regions are added when the title allocates, removed when it frees, and carry the per-block state every later lab fills in.

**Time:** half a day to a day.

**You'll touch:** new `include/Memory.h` and `src/Memory/Memory.cpp` (add them to **both** projects), `src/HLE/Xmem.cpp`, `MemoryTests.cpp`.

**Before you start:** labs 02 and 03 are done. `XMemVirtualAlloc` makes ordinary reservations and placeholders.

---

## Part 0: Why regions?

From lab 05 on, the memory system constantly asks one question: **"what is this address?"**
- The title hands the GPU an address (a vertex buffer, a texture): which region, and where in its GPU mirror (lab 08)?
- A trap fires at an address (lab 06): is it one of ours, and which block?
- Before a submission: which memory might the CPU have written since last time (lab 05)?

That question gets asked thousands of times a frame, so it must be fast. And we need a place to keep **state** about memory: what's dirty, what the GPU wrote, what's protected.

### Why per reservation, not per page?

The title's GPU memory runs to gigabytes, which is hundreds of thousands of pages. A table entry per page would be big and slow to update. But the title makes only a few hundred **reservations**, and everything we decide (watched or not, mirrored or not, where its mirror is) is a property of the reservation. So the table has **one entry per reservation**. Finer state lives inside each entry, one byte per 64 KiB **block**.

### Which reservations?

Only the ones the GPU may use. Memory the title keeps to its CPU (game logic, strings, lists) needs no mirror, no tracking and no traps. Leaving it out keeps the table small and keeps our overhead away from code that doesn't need it.

---

## Part 1: Telling GPU memory from CPU memory

Lab 02 showed the console's protection value: `PAGE_*` in the low 9 bits, then `0x200` uncached, `0x400` write-combined, and **`0x800` and up: the GPU may access it**. That's our classifier:

```cpp
enum class Kind : uint8_t {
  CpuOnly,          // no GPU access asked for: never registered
  Shared,           // CPU and GPU: title RAM plus a GPU mirror (labs 05-10)
  CpuWriteGpuRead,  // learned in lab 12: the CPU never reads it; served from VRAM the CPU writes directly
  Direct,           // lab 12: a coherent-UMA adapter, where the GPU uses it in place
};

Kind KindOf(DWORD consoleProtect) { return consoleProtect < 0x800 ? Kind::CpuOnly : Kind::Shared; }
```

### Why not use `0x200`/`0x400` too?

It's tempting: "write-combined for the CPU" *suggests* "the CPU only writes this", which is exactly when lab 12 puts memory straight into VRAM. But it's a **guess**, and a wrong one is very expensive. A CPU read from that kind of VRAM runs at about 0.07 GB/s, 150 times slower than RAM (`MEMORY_ARCHITECTURE.md` §2.1). One unexpected read loop could cost milliseconds a frame. Lab 12 learns the answer from what the title *does* instead. Until then, all GPU memory is `Shared`.

> **Exercise 1.1:** `protect 0x804`, `0x4`, `0xC04`, `0x604`: which kind does each get today?

---

## Part 2: The table

### The region

```cpp
// include/Memory.h
#pragma once
#include <Windows.h>
#include <cstdint>
#include <vector>

namespace Memory {

enum class Kind : uint8_t { CpuOnly, Shared, CpuWriteGpuRead, Direct };

constexpr size_t BLOCK = 64 * 1024;   // our unit of tracking and copying

struct Region {
  uint8_t *base;               // the title's address of its first byte
  size_t size;
  Kind kind;
  bool watched;                // private memory we can write-watch (lab 05); views can't be
  SRWLOCK lock = SRWLOCK_INIT; // guards everything below (labs 05-12)
  std::vector<uint8_t> block;  // per-block flags (lab 06 onwards)

  uint32_t BlockOf(const void *a) const { return uint32_t(((const uint8_t *)a - base) / BLOCK); }
  uint32_t Blocks() const { return uint32_t(block.size()); }
};

Kind KindOf(DWORD consoleProtect);
Region *Add(void *base, size_t size, Kind kind, bool watched);
Region *Remove(void *base);    // unlists it; the Region itself is never freed
Region *Find(const void *address);

}  // namespace Memory
```

Field by field:
- **`base`, `size`:** the reservation. The region covers `[base, base + size)`.
- **`watched`:** true for ordinary reservations, false for placeholders (lab 03). Placeholder ranges are filled with *views*, and Windows' write watch (lab 05) only works on private memory, so they need another method (lab 11). Record the difference now.
- **`lock`:** an `SRWLOCK` per region, used from lab 05 on. Two threads (say, a fault on one thread and a GPU submission on another) must not change one region's state at the same time.
- **`block`:** one byte per 64 KiB, sized at creation. A 1 GiB region has 16,384 blocks: 16 KiB of flags, which is fine.

### The list: a sorted vector

```cpp
// src/Memory/Memory.cpp
#define NOMINMAX   // <Windows.h> defines min/max macros that break std::min/std::max
#include "Memory.h"
#include <algorithm>

namespace Memory {

// Sorted by base. Read far more often than changed: an SRW lock lets any
// number of readers in together.
static std::vector<Region *> g_regions;
static SRWLOCK g_lock = SRWLOCK_INIT;

Kind KindOf(DWORD p) { return p < 0x800 ? Kind::CpuOnly : Kind::Shared; }

Region *Add(void *base, size_t size, Kind kind, bool watched) {
  auto *r = new Region{(uint8_t *)base, size, kind, watched};
  r->block.assign((size + BLOCK - 1) / BLOCK, 0);
  AcquireSRWLockExclusive(&g_lock);
  auto at = std::upper_bound(g_regions.begin(), g_regions.end(), r->base,
                             [](uint8_t *b, Region *x) { return b < x->base; });
  g_regions.insert(at, r);
  ReleaseSRWLockExclusive(&g_lock);
  return r;
}

Region *Find(const void *address) {
  auto *a = (const uint8_t *)address;
  AcquireSRWLockShared(&g_lock);
  auto at = std::upper_bound(g_regions.begin(), g_regions.end(), a,
                             [](const uint8_t *b, Region *x) { return b < x->base; });
  Region *r = at == g_regions.begin() ? nullptr : *(at - 1);
  ReleaseSRWLockShared(&g_lock);
  return r && a < r->base + r->size ? r : nullptr;
}

Region *Remove(void *base) {
  Region *r = nullptr;
  AcquireSRWLockExclusive(&g_lock);
  auto at = std::find_if(g_regions.begin(), g_regions.end(), [&](Region *x) { return x->base == base; });
  if (at != g_regions.end()) {
    r = *at;
    g_regions.erase(at);
  }
  ReleaseSRWLockExclusive(&g_lock);
  return r;
}

}  // namespace Memory
```

### How `Find` works

The regions are sorted by `base`, and they never overlap (they're separate reservations). For an address `a`:

```
regions:   [base 0x1000 ... ]   [base 0x5000 ...]   [base 0x9000 ...]
a = 0x5800:                       ▲ the last region whose base ≤ a
```

- `std::upper_bound` finds the first region whose `base` is **greater than** `a`, by binary search: about 9 comparisons for 400 regions.
- The one **before** it is the last region starting at or below `a`: the only one that could contain it.
- Then one check: is `a` before that region's end? Addresses in a gap between regions return null.

The lambda's argument order (`b, x`) is what `upper_bound` expects: it compares the *value* (`b`, our address) against *elements* (`x`, regions).

### Why a sorted vector and not `std::map`?

Both give O(log n) lookups. But a vector of pointers is one contiguous array that fits in a few cache lines, while a `std::map` is a tree of separately allocated nodes, each a likely cache miss. With a few hundred entries, the vector wins comfortably. Its weakness, slow inserts in the middle, doesn't matter: the title allocates GPU memory rarely compared with how often we look things up.

### Why an SRW lock?

`Find` runs on many threads at once: render threads, streaming threads, fault handlers. `AcquireSRWLockShared` lets them all in together. Only `Add`/`Remove` take it exclusively, and they're rare. An SRW lock is also tiny (one pointer) and very cheap when uncontended.

**One caution you'll meet again in lab 06:** SRW locks aren't **re-entrant**. A thread holding one exclusively that tries to take it again deadlocks itself, silently and forever. Keep the time you hold a lock short, and never call anything that might take the same lock while holding it.

### Why are regions never freed?

`Remove` takes a region out of the list but doesn't `delete` it. Here's the race it avoids:
1. Thread A faults, calls `Find`, and gets region R.
2. Thread B frees that memory: `Remove(R)`, `delete R`.
3. Thread A locks `R->lock`, and R is freed memory. Undefined behaviour, a random crash.

Making that safe needs reference counts or deferred freeing. Leaking a region costs a few dozen bytes plus its block vector, and the title frees GPU reservations rarely. Take the leak now, and note it in a comment.

> **Exercise 2.1:** what does `Find` return for the address *exactly* at `r->base + r->size`? Why is that right?

---

## Part 3: Registering from `XMemVirtualAlloc`

Only **fresh** reservations become regions: calls with `address == nullptr`, and the pieces the title carves out of its own placeholders. Any other call with an address commits inside a reservation that already exists (and is already registered, if it's GPU-visible).

```cpp
// Xmem.cpp, at the end of XMemVirtualAlloc:
  void *at = VirtualAlloc2(GetCurrentProcess(), address, size, kind, host, params ? &param : nullptr, params);
  if (at && !address) {
    Memory::Kind k = Memory::KindOf(protect);   // the console's protect: GPU bits included
    if (k != Memory::Kind::CpuOnly) Memory::Add(at, size, k, !placeholder);
  }
```

```cpp
// Xmem.cpp, lab 03's placeholder branch: a carved piece of a CPU-only
// placeholder can be GPU-visible itself.
    if (type & MEM_REPLACE_PLACEHOLDER) {
      Memory::Kind k = Memory::KindOf(protect);
      if (k != Memory::Kind::CpuOnly && !Memory::Find(address)) Memory::Add(address, size, k, false);
      return address;
    }
```

Note which value goes to `KindOf`: the console's `protect`, **not** `host`. `host` has had the GPU bits stripped for Windows (lab 02), and those bits are what we're classifying on.

---

## Part 4: Removing on free

The title frees reservations with the PC's own `VirtualFree`, imported from `api-ms-win-core-memory-l1-1-0.dll`. To keep the table honest, put a function of ours in front of it. Your binder checks `HleFind` first, so a table entry is enough:

```cpp
// The title releases through the host's VirtualFree: a released region
// leaves the table first.
static BOOL WINAPI TitleVirtualFree(void *address, SIZE_T size, DWORD type) {
  if (type & MEM_RELEASE) Memory::Remove(address);
  return VirtualFree(address, size, type);
}

// in xmemExports[]:
    {"api-ms-win-core-memory-l1-1-0.dll", "VirtualFree", (void *)&TitleVirtualFree},
    {"kernel32.dll", "VirtualFree", (void *)&TitleVirtualFree},
```

And the 32-bit path in `XMemFreeDefault` releases its own reservation, so it removes too:

```cpp
  if (attributes & ALLOC_32BIT) {
    Memory::Remove(address);
    VirtualFree(address, 0, MEM_RELEASE);
    return;
  }
```

**Why remove *before* releasing?** Once released, the addresses are free, and another thread's allocation could get them immediately. If our stale region still covered them, `Find` would claim the new allocation belongs to the old region. Unlist first, then release.

> **Exercise 4.1:** `VirtualFree(p, 0, MEM_RELEASE)` where `p` isn't the start of any region (CPU-only memory, say). What does `Remove` do, and is that a problem?

---

## Part 5: Prove it

```cpp
#include "Memory.h"
#include <thread>

TEST_CLASS(Lab04Regions) {
 public:
  TEST_METHOD(FindKnowsInsideEdgesAndGaps) {
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 3 << 20, MEM_RESERVE, PAGE_NOACCESS);
    // Two regions with a 1 MiB gap between them.
    Memory::Region *a = Memory::Add(p, 1 << 20, Memory::Kind::Shared, true);
    Memory::Region *b = Memory::Add(p + (2 << 20), 1 << 20, Memory::Kind::Shared, true);
    Assert::IsTrue(Memory::Find(p) == a, L"first byte");
    Assert::IsTrue(Memory::Find(p + (1 << 20) - 1) == a, L"last byte");
    Assert::IsNull(Memory::Find(p + (1 << 20)), L"one past the end: the gap");
    Assert::IsTrue(Memory::Find(p + (2 << 20) + 5) == b);
    Assert::AreEqual(16u, a->Blocks());
    Assert::AreEqual(3u, b->BlockOf(p + (2 << 20) + 3 * Memory::BLOCK + 1));
    Memory::Remove(p);
    Assert::IsNull(Memory::Find(p));
    Assert::IsTrue(Memory::Find(p + (2 << 20)) == b, L"the other stays");
    Memory::Remove(p + (2 << 20));
  }

  TEST_METHOD(XMemRegistersOnlyGpuMemory) {
    auto valloc = (XMemVirtualAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    void *gpu = valloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, 0, PAGE_READWRITE | 0x800);
    void *cpu = valloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, 0, PAGE_READWRITE);
    void *pool = valloc(nullptr, 1 << 20, MEM_RESERVE | 0x20400000, 0, PAGE_READWRITE | 0x800);
    Assert::IsNotNull(Memory::Find(gpu));
    Assert::IsNull(Memory::Find(cpu));
    Assert::IsFalse(Memory::Find(pool)->watched, L"a placeholder range can't be write-watched");
  }

  TEST_METHOD(ManyThreadsAtOnce) {
    // Four threads add, find and remove their own regions concurrently.
    auto work = [] {
      for (int i = 0; i < 2000; i++) {
        auto *p = (uint8_t *)VirtualAlloc(nullptr, 1 << 16, MEM_RESERVE, PAGE_NOACCESS);
        Memory::Region *r = Memory::Add(p, 1 << 16, Memory::Kind::Shared, true);
        if (Memory::Find(p + 100) != r) throw 1;
        Memory::Remove(p);
        VirtualFree(p, 0, MEM_RELEASE);
      }
    };
    std::thread t[4] = {std::thread(work), std::thread(work), std::thread(work), std::thread(work)};
    for (auto &x : t) x.join();
  }
};
```

If `ManyThreadsAtOnce` crashes or hangs, the lock is missing from one of the three functions.

---

## Done when

- [ ] `Memory.h`/`Memory.cpp` exist and are in both projects;
- [ ] fresh GPU-visible reservations are registered; placeholders are registered unwatched;
- [ ] `VirtualFree` and the 32-bit free remove regions before releasing;
- [ ] `Lab04Regions` passes;
- [ ] a title run still gets as far as before. Count how many regions it registers, with a temporary `printf` in `Add`; you'll compare the number in lab 05.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

`0x804`: Shared. `0x4`: CpuOnly. `0xC04` (GPU bits `0xC00`): Shared. `0x604` is `PAGE_READWRITE` plus uncached plus write-combined, but **no GPU bit** (below `0x800`), so CpuOnly. Odd for a title, but the rule is the rule; log it if you ever see it.
</details>

<details>
<summary>Exercise 2.1</summary>

Null: `a < r->base + r->size` is false. A region `[base, base + size)` is half-open; its end is the first byte **not** in it. Getting this wrong by one is how a region "owns" the first page of the next allocation, and a trap meant for one region lands in another.
</details>

<details>
<summary>Exercise 4.1</summary>

`Remove` finds no region with that base, does nothing and returns null; then the real `VirtualFree` runs. That's correct: CPU-only memory was never ours to track. The cost is one exclusive lock and a scan of a few hundred pointers, per free of a reservation, which is rare.
</details>
