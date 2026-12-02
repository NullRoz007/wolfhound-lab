# Lab 01: virtual memory, from first principles

**Goal:** understand, by experiment, the four ideas every later lab rests on: **addresses aren't memory**, **reserve vs commit**, **page protection**, and **granularity**. You'll write no Wolfhound code here, only tests that ask Windows questions and check the answers.

**Time:** about one day (3–4 hours). Take your time with Parts 1–3.

**You'll touch:** a new `WolfhoundTests/MemoryTests.cpp`, which every later lab adds to.

**Before you start:** `WolfhoundTests` builds and its tests pass in Test Explorer (**Test → Test Explorer → Run All**).

---

## Part 0: Why a memory system at all?

The title is x64 code. When it runs in your process, every pointer it uses is a plain number: an **address**. The title doesn't know or care what's behind that number. On the console, the kernel and `xmem.dll` decide that; in Wolfhound, **you** do.

Three facts make this interesting:

1. **The console's memory is shared by CPU and GPU.** One chip, one pool of RAM. The title writes a vertex buffer with the CPU and the GPU reads the same bytes, with no copies.
2. **Your PC has two memories:** system RAM for the CPU, VRAM on the graphics card for the GPU, joined by a PCIe bus. Something has to keep them in step. That something is the memory system this series builds.
3. **The title is picky about addresses.** It asks for memory in particular ranges, with particular alignments, sometimes at addresses it chooses. Windows gives you the tools to honour that, but you have to know them.

So before any GPU work, you need to know exactly what Windows lets you do with addresses. That's this lab.

---

## Part 1: Addresses aren't memory

When your code reads `*p`, the CPU doesn't send `p` to the RAM chips. It first **translates** `p`, a *virtual* address, into a *physical* address (a location in a RAM chip) using tables that Windows maintains for your process: the **page tables**.

```
   your pointer p = 0x0000'7FF6'1234'5678
                         │
                         ▼   split into: page number | offset in page
             page 0x7FF612345      offset 0x678
                         │
                         ▼   page tables (one entry per page, kept by Windows)
          entry: physical frame 0x1A2B3, allowed: read+write
                         │
                         ▼
             physical address 0x1A2B3'678 → the RAM chip
```

Key points:
- Translation works in **pages** of 4 KiB (4,096 bytes). The low 12 bits of an address are the offset inside the page and aren't translated. Everything above picks a page-table entry.
- Each entry holds **where** the page is in RAM and **what's allowed**: read, write, execute. The CPU checks those rights on *every* access.
- An address with **no valid entry**, or an access the entry forbids, stops the instruction. The CPU raises a **page fault**, and Windows decides what to do. Usually it raises an **access violation** in your process, which crashes it unless something handles it.
- Two virtual addresses can point at the **same** physical page. Lab 03 uses this heavily.

You never see page tables directly. You change them through Windows functions: `VirtualAlloc`, `VirtualProtect`, `VirtualFree` and friends. Each call changes entries for a range of pages.

> **Exercise 1.1:** a pointer is `0x12345678`. What's its page number and offset, with 4 KiB pages? Which other address in the same page has offset `0`?

---

## Part 2: Reserve, commit, touch

Windows splits "getting memory" into three separate steps. Most programs never notice, because `malloc` and `new` do all three at once. You will rely on each step separately.

### The three states of a page

| State | Means | Touching it |
|---|---|---|
| **Free** | Nobody owns these addresses | Access violation |
| **Reserved** | Your process owns the *addresses*; nothing behind them | Access violation |
| **Committed** | Windows has promised memory for them (counted against RAM plus page file) | Works |

And then a fourth, invisible step:
- **Touched.** Commit is a promise, not RAM. The physical page is found **on the first access**. Windows takes a page fault, finds a zeroed frame, fills in the page-table entry, and re-runs the instruction. This is the **demand-zero fault**: fresh committed memory always reads as zeros, and costs a little the first time you touch it.

Why separate reserve from commit? Because **addresses are cheap and memory isn't**. A program can reserve 1 TB of address space to keep a range free, and commit only the parts it uses. The console title does exactly this: it reserves big ranges and fills them in over time.

### The calls

```cpp
// Reserve 1 MiB of addresses: no memory yet.
void *p = VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE, PAGE_NOACCESS);

// Commit the first 64 KiB of it, readable and writable.
VirtualAlloc(p, 64 * 1024, MEM_COMMIT, PAGE_READWRITE);

// Both at once (what most code does).
void *q = VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);

// Give everything back: the whole reservation, from its start, size 0.
VirtualFree(p, 0, MEM_RELEASE);

// Or keep the addresses and drop the memory (back to reserved).
VirtualFree(q, 64 * 1024, MEM_DECOMMIT);
```

Read each argument once:
- **First argument, `address`:** `nullptr` means "you choose". Otherwise Windows tries that exact address and fails if it's taken.
- **`size`** is in bytes, rounded up to whole pages.
- **`flAllocationType`** says which step: `MEM_RESERVE`, `MEM_COMMIT`, or both.
- **`flProtect`** sets the rights of the committed pages. For a pure reservation it's ignored in practice; pass `PAGE_NOACCESS`.

### Seeing the state: `VirtualQuery`

`VirtualQuery(address, &info, sizeof(info))` describes the run of pages starting at `address` that all have the same state and protection:

```cpp
MEMORY_BASIC_INFORMATION mi;
VirtualQuery(p, &mi, sizeof(mi));
// mi.State:          MEM_FREE, MEM_RESERVE or MEM_COMMIT
// mi.Protect:        PAGE_* of these pages (0 if not committed)
// mi.BaseAddress:    start of this run
// mi.RegionSize:     bytes in this run
// mi.AllocationBase: start of the reservation the run belongs to
```

A run never crosses into another reservation. That will matter in lab 06.

### Experiment: put it in a test

Create `WolfhoundTests/MemoryTests.cpp` and add it to `WolfhoundTests.vcxproj` (`<ClCompile Include="MemoryTests.cpp" />`):

```cpp
#include "CppUnitTest.h"
#include <Windows.h>
#include <psapi.h>
#include <cstdint>
#include <string>

using namespace Microsoft::VisualStudio::CppUnitTestFramework;

namespace WolfhoundTests {

// True if touching `p` (read, or write) raises an access violation.
// __try/__except is Windows' structured exception handling (SEH): the
// __except filter decides whether this exception is one we handle here.
// Lab 06 explains it properly; for now it's "catch the access violation".
static bool Faults(volatile uint8_t *p, bool write) {
  __try {
    if (write)
      *p = 1;
    else
      (void)*p;   // volatile: the compiler must really read it
    return false;
  } __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? EXCEPTION_EXECUTE_HANDLER
                                                                 : EXCEPTION_CONTINUE_SEARCH) {
    return true;
  }
}

static MEMORY_BASIC_INFORMATION Query(const void *p) {
  MEMORY_BASIC_INFORMATION mi;
  VirtualQuery(p, &mi, sizeof(mi));
  return mi;
}

TEST_CLASS(Lab01VirtualMemory) {
 public:
  TEST_METHOD(ReservedAddressesHaveNoMemory) {
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE, PAGE_NOACCESS);
    Assert::IsNotNull(p);
    Assert::AreEqual(DWORD(MEM_RESERVE), Query(p).State);
    Assert::IsTrue(Faults(p, false), L"reading reserved memory faults");

    VirtualAlloc(p, 64 * 1024, MEM_COMMIT, PAGE_READWRITE);
    Assert::AreEqual(DWORD(MEM_COMMIT), Query(p).State);
    Assert::AreEqual(SIZE_T(64 * 1024), Query(p).RegionSize, L"only what we committed");
    Assert::AreEqual(DWORD(MEM_RESERVE), Query(p + 64 * 1024).State, L"the rest stays reserved");
    Assert::IsFalse(Faults(p, true));
    Assert::AreEqual(1, int(p[0]));
    Assert::AreEqual(0, int(p[1]), L"fresh memory is zero");

    VirtualFree(p, 0, MEM_RELEASE);
    Assert::AreEqual(DWORD(MEM_FREE), Query(p).State);
  }
};

}  // namespace WolfhoundTests
```

Run it. Then step through it in the debugger (**right-click the test → Debug**) and watch the `VirtualQuery` results change.

**What each assertion teaches:**
- `RegionSize` of the first query is 64 KiB, not 1 MiB: `VirtualQuery` describes a run of *identical* pages, and the commit split the reservation into two runs.
- The `p[1] == 0` check is the demand-zero promise. You never wrote it, yet reading it is safe and gives zero.

> **Exercise 2.1:** commit only 4 KiB in the middle of the reservation, at `p + 100000`. Which address range does `VirtualQuery(p + 100000)` report, and why doesn't it start at `p + 100000`?

### Commit charge vs RAM used

Two different numbers describe "how much memory a process uses":
- **Private bytes (commit charge):** what Windows has promised you. `PROCESS_MEMORY_COUNTERS_EX::PrivateUsage`.
- **Working set:** pages actually present in RAM right now. `WorkingSetSize`.

Add this test, and look at the numbers it writes in the **test output** pane:

```cpp
  TEST_METHOD(CommitIsAPromiseTouchIsRam) {
    auto usage = [] {
      PROCESS_MEMORY_COUNTERS_EX m{};
      GetProcessMemoryInfo(GetCurrentProcess(), (PPROCESS_MEMORY_COUNTERS)&m, sizeof(m));
      return std::pair<SIZE_T, SIZE_T>(m.PrivateUsage, m.WorkingSetSize);
    };
    auto before = usage();
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 256 << 20, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    auto committed = usage();
    for (size_t i = 0; i < (256u << 20); i += 4096) p[i] = 1;   // touch every page
    auto touched = usage();
    auto mb = [](SIZE_T a, SIZE_T b) { return std::to_wstring((long long)(b - a) >> 20); };
    Logger::WriteMessage((L"commit: private +" + mb(before.first, committed.first) + L" MB, working set +" +
                          mb(before.second, committed.second) + L" MB\n").c_str());
    Logger::WriteMessage((L"touch:  private +" + mb(committed.first, touched.first) + L" MB, working set +" +
                          mb(committed.second, touched.second) + L" MB\n").c_str());
    Assert::IsTrue(touched.second - committed.second > (200u << 20), L"touching brought in the RAM");
    VirtualFree(p, 0, MEM_RELEASE);
  }
```

You should see private bytes jump by 256 MB at commit, and the working set jump by about 256 MB only at the touch loop.

**Why it matters for Wolfhound:** the title commits a lot of memory it never touches. Commit is cheap; don't fight it. But anything *you* do that touches every page, like copying a whole region "just in case", turns promises into real RAM. That's one reason the design copies only blocks that changed.

---

## Part 3: Granularity: two different "sizes"

Windows has **two** sizes that matter, and mixing them up causes confusing bugs:

| Size | Value | Governs |
|---|---|---|
| **Page size** | 4 KiB | Protection, commit, write watch: everything per page |
| **Allocation granularity** | 64 KiB | Where a *reservation* may start |

A reservation always starts on a 64 KiB boundary. Ask for `0x10001000` and Windows rounds down to `0x10000000`. Within a reservation, you can commit and protect individual 4 KiB pages.

Why 64 KiB? History: Alpha CPUs, and keeping the system's internal bookkeeping small. The useful consequence for us: **64 KiB is the unit in which address space can be handed out**. The console's physical pages are 64 KiB too, and the GPU's tiles are 64 KiB. That's why our **block** is 64 KiB: it lines up with all three.

```cpp
  TEST_METHOD(ReservationsStartOn64KiB) {
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    Assert::AreEqual(DWORD(4096), si.dwPageSize);
    Assert::AreEqual(DWORD(65536), si.dwAllocationGranularity);

    // Find a free spot, release it, then ask for an address 4 KiB into it.
    auto *spot = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE, PAGE_NOACCESS);
    VirtualFree(spot, 0, MEM_RELEASE);
    auto *got = (uint8_t *)VirtualAlloc(spot + 4096, 64 * 1024, MEM_RESERVE, PAGE_NOACCESS);
    Assert::IsTrue(got == spot, L"rounded down to the 64 KiB boundary");
    VirtualFree(got, 0, MEM_RELEASE);
  }
```

> **Exercise 3.1:** reserve 5,000 bytes. How many bytes does `VirtualQuery` say the reservation holds? How much address space is *unusable* after it, before the next 64 KiB boundary?

---

## Part 4: Protection

### The values

| Constant | Read | Write | Execute |
|---|---|---|---|
| `PAGE_NOACCESS` | | | |
| `PAGE_READONLY` | ✔ | | |
| `PAGE_READWRITE` | ✔ | ✔ | |
| `PAGE_EXECUTE_READ` | ✔ | | ✔ |
| `PAGE_EXECUTE_READWRITE` | ✔ | ✔ | ✔ |

They aren't bit flags: you can't OR `PAGE_READONLY | PAGE_EXECUTE`. Pick exactly one. A few *modifier* bits may be added (`PAGE_GUARD`, `PAGE_NOCACHE`, `PAGE_WRITECOMBINE`), but that's it.

### Changing it: `VirtualProtect`

```cpp
DWORD old;
BOOL ok = VirtualProtect(p, 4096, PAGE_READONLY, &old);
// old receives the previous protection of the FIRST page.
```

Three rules, and lab 06 depends on all of them:
1. **It works per page.** Protecting 10 bytes protects the whole 4 KiB page they're in.
2. **Every page in the range must be committed.** One reserved page inside the range makes the *whole call fail* (`ERROR_INVALID_ADDRESS`, 487), and nothing changes.
3. **The range must stay inside one reservation.** You can't protect across two `VirtualAlloc` blocks in one call.

```cpp
  TEST_METHOD(ProtectionIsPerPageAndNeedsCommit) {
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 16 * 4096, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    DWORD old;
    Assert::IsTrue(VirtualProtect(p + 4096 + 10, 1, PAGE_READONLY, &old) != FALSE);
    Assert::IsFalse(Faults(p + 4096, false), L"read-only can be read");
    Assert::IsTrue(Faults(p + 4096, true), L"but not written");
    Assert::IsTrue(Faults(p + 8191, true), L"the whole page, not just the byte we named");
    Assert::IsFalse(Faults(p + 8192, true), L"the next page is untouched");

    // Decommit one page in the middle; a protect across it now fails entirely.
    VirtualFree(p + 3 * 4096, 4096, MEM_DECOMMIT);
    Assert::IsFalse(VirtualProtect(p, 16 * 4096, PAGE_NOACCESS, &old) != FALSE);
    Assert::AreEqual(DWORD(ERROR_INVALID_ADDRESS), GetLastError());
    Assert::IsFalse(Faults(p, true), L"nothing changed: the call is all or nothing");
    VirtualFree(p, 0, MEM_RELEASE);
  }
```

**Why rule 2 will bite you:** the title reserves large ranges and commits pieces. A naive "protect this whole region read-only" fails on the first hole and silently changes nothing. In lab 06 you'll write a helper that walks the region with `VirtualQuery` and protects only the committed runs.

### What protection costs

Changing protection isn't free. Windows edits page-table entries, and the CPU's cache of translations (the **TLB**) must be flushed on every core that might hold them. Measure it:

```cpp
  TEST_METHOD(MeasureProtectCost) {
    const size_t N = 64 << 20;   // 64 MiB
    auto *p = (uint8_t *)VirtualAlloc(nullptr, N, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    for (size_t i = 0; i < N; i += 4096) p[i] = 1;
    LARGE_INTEGER f, a, b, c;
    QueryPerformanceFrequency(&f);
    DWORD old;
    QueryPerformanceCounter(&a);
    VirtualProtect(p, N, PAGE_READONLY, &old);              // one call, 16,384 pages
    QueryPerformanceCounter(&b);
    for (size_t i = 0; i < N; i += 4096) VirtualProtect(p + i, 4096, PAGE_READWRITE, &old);   // one per page
    QueryPerformanceCounter(&c);
    double one = (b.QuadPart - a.QuadPart) * 1e3 / f.QuadPart;
    double each = (c.QuadPart - b.QuadPart) * 1e6 / f.QuadPart / (N / 4096);
    Logger::WriteMessage((L"64 MiB in one call: " + std::to_wstring(one) + L" ms; per page: " +
                          std::to_wstring(each) + L" us\n").c_str());
    VirtualFree(p, 0, MEM_RELEASE);
  }
```

On the reference PC the design doc lists 0.82 ms for 64 MiB at once and 0.52 µs per page. Your numbers will differ a little; what matters is the shape: **one big call is far cheaper per page than many small ones**. That's why lab 06 protects in *runs*.

> **Exercise 4.1:** a region of 1 GiB has 300 dirty-looking pages scattered through it. Would you rather protect it with one call or 300 calls? What if only 3 pages needed changing?

---

## Part 5: Measuring the first touch

The demand-zero fault from Part 2 has a cost, and so will the faults you'll cause on purpose in lab 06. Get a feel for it:

```cpp
  TEST_METHOD(MeasureFirstTouch) {
    const size_t N = 64 << 20;
    auto *p = (uint8_t *)VirtualAlloc(nullptr, N, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    LARGE_INTEGER f, a, b, c;
    QueryPerformanceFrequency(&f);
    QueryPerformanceCounter(&a);
    for (size_t i = 0; i < N; i += 4096) p[i] = 1;   // first touch: a fault per page
    QueryPerformanceCounter(&b);
    for (size_t i = 0; i < N; i += 4096) p[i] = 2;   // second touch: no faults
    QueryPerformanceCounter(&c);
    double first = (b.QuadPart - a.QuadPart) * 1e6 / f.QuadPart / (N / 4096);
    double second = (c.QuadPart - b.QuadPart) * 1e6 / f.QuadPart / (N / 4096);
    Logger::WriteMessage((L"first touch " + std::to_wstring(first) + L" us/page, second " +
                          std::to_wstring(second) + L" us/page\n").c_str());
    VirtualFree(p, 0, MEM_RELEASE);
  }
```

Expect the first loop to cost around a microsecond per page, and the second only nanoseconds. The fault path, where the CPU traps into Windows and Windows fixes the page and resumes, is roughly a thousand times slower than a normal write. Remember that ratio. It's the reason the design never uses faults for things that happen every frame (§2.1: "faults are fine for *rare* events").

---

## Part 6: What you now know, and where it goes

| Fact | Used in |
|---|---|
| Reserve and commit are separate; fresh memory is zero | 02 (`XMemVirtualAlloc`), 12 (probation's zero-fill) |
| Reservations start on 64 KiB boundaries | 02 (alignment), 03 (placeholders) |
| Protection is per page, all-or-nothing, committed pages only | 06 (traps), 10 (no-access for GPU results) |
| A run from `VirtualQuery` never crosses a reservation | 06 (`ProtectCommitted`) |
| A fault costs about a microsecond; a protect is cheaper in runs | 06, 10 (when to trap, how to protect) |

---

## Done when

- [ ] `Lab01VirtualMemory` has the five tests above, and they pass;
- [ ] you've noted your own numbers for protect (one call and per page) and for the first touch;
- [ ] you can explain, without looking, why a `VirtualProtect` over a half-committed range changes nothing.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

4 KiB is `0x1000`, so the low 12 bits (`0x678`) are the offset and the rest (`0x12345`) is the page number. The page starts at `0x12345000`.
</details>

<details>
<summary>Exercise 2.1</summary>

`VirtualQuery` rounds the address down to its page: `100000` is `0x186A0`, so the page starts at `0x18000`. It reports the committed run `p + 0x18000` to `p + 0x19000`, one page, because commit works in whole pages. Note that the range only starts on a page boundary if `p` does, and it does: reservations start on 64 KiB boundaries.
</details>

<details>
<summary>Exercise 3.1</summary>

8,192 bytes: two pages, because sizes are rounded up to whole pages. The next reservation can only start at the next 64 KiB boundary, so the 56 KiB after it is address space nobody can use. This is why many tiny reservations waste address space. The title doesn't make many tiny reservations; its small allocations go through `XMemAlloc` (lab 02), which uses a heap.
</details>

<details>
<summary>Exercise 4.1</summary>

For 300 pages, one call over the whole 1 GiB costs about 13 ms (0.82 ms per 64 MiB × 16), and 300 calls cost about 0.16 ms (300 × 0.52 µs). The scattered calls win, because each call's cost grows with the pages it covers. For 3 pages the per-page calls win by even more. The rule: **protect exactly the runs that need changing**, and merge neighbours into one call. That's what `Apply` in lab 06 does.
</details>
