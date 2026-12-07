# Lab 02: `XMemVirtualAlloc` and `XMemAlloc` for real

**Goal:** first, answer the title's question about where GPU addresses live (`D3D12ConfigureVirtualMemoryX`), which it asks before it allocates anything. Then turn the `xmem.dll` stubs that hand out memory into real implementations:
- `XMemVirtualAlloc`, the console's `VirtualAlloc`;
- `XMemAlloc`, `XMemAllocDefault`, `XMemFree` and `XMemFreeDefault`, its general allocator.

The console's extra rules (address ranges, alignment, page sizes) are honoured with Windows' `VirtualAlloc2`.

**Time:** about one day.

**You'll touch:** `src/HLE/D3D12.cpp`, `src/HLE/Xmem.cpp`, `WolfhoundTests/MemoryTests.cpp`.

**Before you start:** lab 01 is done; you're comfortable with reserve, commit and the 64 KiB granularity.

---

## Part 0: Before any memory: the GPU's address range

### What happens today

Run Wolfhound as it is and redirect the output to a file (`..\x64\Debug\Wolfhound.exe > run.txt 2>&1`, from the project folder). Search it for `[stub]`. You'll find no `XMemVirtualAlloc` at all, only this, just before the title stops:

```
[stub] D3D12ConfigureVirtualMemoryX(flags 0x0, page table pages 4, preserved 0x0) -> E_NOTIMPL
===== Exception 0x80000003 on thread … at title+0x1e1cfe9
  rax 0000000080004001 …
```

Read the crash the way the step-2 HLE lab taught:
- **`0x80000003`** is a breakpoint instruction (`int3`). It's not a bug in our mapper but the title's own check failing on purpose.
- **`rax` is `0x80004001`**, which is `E_NOTIMPL`, the value our stub returned a few instructions earlier. The title looked at the result, didn't like it, and stopped.

So the title's very first question in this area isn't "give me memory" but "**which addresses will the GPU use?**" Until that has an answer, nothing else in this lab can even be observed.

### Why the title asks first

On the console, the CPU and GPU share one memory, but they **don't share page tables**. The GPU has its own memory-management unit, with its own tables translating GPU virtual addresses to physical memory. The console's design makes a GPU-visible allocation appear at the **same** virtual address on both sides. That's what lets the title put a CPU pointer straight into a GPU command, with no translation, no handles and no copies.

To make that work, the graphics driver needs two things settled before the title allocates GPU memory:
1. **How big the GPU's page tables are.** The title says so in `pageTablePages`: 4, in units of 4 MiB pages of page table, in your log.
2. **Which range of virtual addresses GPU-visible memory will live in.** The driver answers in `lowest` and `highest`.

That's `D3D12ConfigureVirtualMemoryX`. It's part of D3D12, not `xmem.dll`, because the GPU driver owns the GPU's tables. And it has to come before the first GPU-visible allocation, because that allocation must land in the agreed range. A title can't sensibly continue without the answer, so this one checks the result and stops when it fails. That's exactly the crash above.

What the title does with `lowest` and `highest` afterwards, we haven't traced. What we know for certain is that it needs an answer, and that the answer must contain every address our GPU-visible allocations will be given.

### The structure

```cpp
struct D3D12VirtualMemoryConfig {   // 0x20 bytes, already in your D3D12.cpp
  UINT32 flags;            // in
  UINT32 pageTablePages;   // in: GPU page table size, in 4 MiB pages
  UINT32 preservedBytes;   // in: memory kept across title processes (the frame buffer)
  UINT64 lowest;           // out: the range GPU addresses fall in
  UINT64 highest;          // out
};
```

`lowest` sits at offset `0x10`, not `0xC`: a `UINT64` is aligned to 8 bytes, so the compiler leaves 4 bytes of padding after `preservedBytes`. The `static_assert` on the size, already in your file, would catch a layout mistake at compile time.

### Our answer: all of user space

In Wolfhound, the title's addresses *are* its GPU addresses, from its point of view. There's no separate GPU window to report. Behind the scenes, lab 08 gives every GPU-visible region a **mirror** in the host GPU's own address space and translates each title address with one subtraction. The title never sees that. So the honest answer is "anywhere a user-mode address can be":

```cpp
static HRESULT WINAPI D3D12XConfigureVirtualMemoryX(D3D12VirtualMemoryConfig *config) {
  SYSTEM_INFO si;
  GetSystemInfo(&si);
  config->lowest = (UINT64)si.lpMinimumApplicationAddress;    // 0x10000 on x64 Windows
  config->highest = (UINT64)si.lpMaximumApplicationAddress;   // just under 128 TiB
  return S_OK;
}
```

These four lines are the whole design of the mirror in miniature. The title keeps believing what its console told it, that CPU and GPU addresses are the same, and we pay for that belief later with one subtraction per address (lab 08).

> **Exercise 0.1:** suppose we answered a narrow range instead, say 4 GiB to 1 TiB, to match where Part 3 puts ordinary allocations. What could go wrong once 32-bit GPU allocations (below 4 GiB, Part 1) exist? Why is "too wide" the safer mistake here?

### Run again

Implement it and run Wolfhound again. The `D3D12ConfigureVirtualMemoryX` line is gone, and the title moves on to allocating: now every call reaches your `xmem` stubs. That's what the rest of this lab is built on.

---

## Part 1: What the title is really asking for

### Watch the title first

Before implementing anything, look at what the title actually passes. Copy the `[stub] XMemVirtualAlloc(...)` and `[stub] XMemAlloc...` lines from the new run into a scratch file. You'll decode them in the exercises below.

Two tips for reading the output:
- It's thousands of lines, mostly the mapper's import and relocation listings. Search the file for `[stub]`.
- A stub line can appear glued to the end of another line (`Pa[stub] …`). The mapper prints with `printf` (stdout, buffered) and the stubs with `fprintf(stderr, …)` (unbuffered), so their text interleaves at odd places. Nothing is lost.

A real implementation is only as good as your understanding of its inputs. Fifteen minutes reading logs saves a day of chasing a crash caused by one misread bit.

### The signature

```cpp
void *XMemVirtualAlloc(void *address, SIZE_T size, DWORD allocationType, ULONG64 attributes, DWORD protect);
```

It's `VirtualAlloc` plus one extra argument, `attributes`, slotted in before `protect`. Each argument carries console additions on top of what Windows knows:

| Argument | Windows part | Console additions |
|---|---|---|
| `allocationType` | `MEM_RESERVE`, `MEM_COMMIT`, … | `0x20000000`: 2 MiB pages. With `0x00400000` also set: 64 KiB pages |
| `protect` | `PAGE_*` in the low 9 bits (`0x1FF`) | `0x200` uncached, `0x400` write-combined for the CPU; `0x800` and up: GPU access |
| `attributes` | — | bit 2: the address must be below 4 GiB; bits 12–14: an address-width field |

**Where these meanings come from:** they're not in any public header. They were worked out from the title's calls and from what the title does with the results. Treat them as **working knowledge**. They're right for every call this title makes, and the code logs anything it doesn't recognise, so a surprise shows up in the log instead of as a crash.

### Why each matters

- **Page sizes.** The console has 4 KiB, 64 KiB and 2 MiB pages. Windows can't give you 64 KiB pages at all, and 2 MiB "large pages" need a special privilege (`SeLockMemoryPrivilege`) and pinned RAM. Luckily the title doesn't depend on the page *size*, only on the **alignment** that comes with it. A 2 MiB-page allocation starts on a 2 MiB boundary, and the title may rely on that. So we keep the alignment and drop the page size.
- **Protection bits above `0x1FF`.** Windows rejects unknown protection bits, so they must be stripped before calling Windows. But they're also the **most valuable information we get**: "this memory is GPU-visible" (`≥ 0x800`) is what the region table in lab 04 is built on. Strip them for Windows, keep them for us.
- **The address rules.** The console keeps title memory in a known part of the 64-bit address space. Some titles pack pointers into fewer than 64 bits (storing flags in the high bits, for instance), which only works if the addresses really are small. If we hand out an address above the expected limit, the title corrupts its own pointers, and the crash comes much later, somewhere unrelated. So we must honour the limit.

> **Exercise 1.1:** decode these two calls: `type 0x20003000, protect 0x804, attributes 0x0`, and `type 0x20402000, protect 0x4, attributes 0x0`. What does each ask for? Then open `winnt.h`, search for `0x20000000` and `0x00400000`, and say why the code below *must* strip those two bits before calling Windows.

---

## Part 2: `VirtualAlloc2` and address requirements

`VirtualAlloc` can't say "somewhere between 4 GiB and 1 TiB, aligned to 2 MiB". Its newer sibling `VirtualAlloc2` (Windows 10 1803 and later) can, through **extended parameters**:

```cpp
PVOID VirtualAlloc2(
    HANDLE process,                       // GetCurrentProcess()
    PVOID baseAddress,                    // as VirtualAlloc: null = you choose
    SIZE_T size,
    ULONG allocationType,                 // MEM_RESERVE | MEM_COMMIT | ...
    ULONG pageProtection,                 // PAGE_*
    MEM_EXTENDED_PARAMETER *parameters,   // an array of optional extras
    ULONG parameterCount);
```

An extended parameter is a tagged union: a `Type` saying what it is, and a value. The one we need is `MemExtendedParameterAddressRequirements`, which points at:

```cpp
typedef struct _MEM_ADDRESS_REQUIREMENTS {
  PVOID LowestStartingAddress;   // the result starts at or above this
  PVOID HighestEndingAddress;    // and ends at or below this (an address ending in ...FFF)
  SIZE_T Alignment;              // a power of two, at least 64 KiB; 0 = the usual 64 KiB
} MEM_ADDRESS_REQUIREMENTS;
```

Three details trip people up:
- `HighestEndingAddress` is the **last byte** allowed, so it ends in `FFF`: `0xFFFFFFFF` for "below 4 GiB", not `0x100000000`.
- Address requirements only make sense when **you let Windows choose** (`baseAddress == nullptr`). Passing both is an error.
- `VirtualAlloc2` lives in `onecore.lib`, not `kernel32.lib`. Add it once at the top of `Xmem.cpp`:

```cpp
#pragma comment(lib, "onecore.lib")   // VirtualAlloc2 (and lab 03's MapViewOfFile3)
```

`#pragma comment(lib, ...)` tells the linker to add a library without touching the project settings. It's handy for a dependency that belongs to one file.

---

## Part 3: `XMemVirtualAlloc`

Here's the implementation for this lab. It deliberately leaves out two things that come later: placeholders (64 KiB pages without commit, lab 03), and registering GPU-visible memory (lab 04). Read it once whole, then the explanation below.

```cpp
#include "Hle.h"
#include <cstdio>
#include <malloc.h>

#pragma comment(lib, "onecore.lib")

// Console additions to VirtualAlloc's allocation type.
constexpr DWORD PAGES_2M = 0x20000000;        // 2 MiB pages
constexpr DWORD PAGES_64K_BIT = 0x00400000;   // with PAGES_2M: 64 KiB pages instead
constexpr DWORD PAGES_64K = PAGES_2M | PAGES_64K_BIT;
// XMemVirtualAlloc attributes.
constexpr ULONG64 ADDRESS_32BIT = 4;          // bit 2: below 4 GiB

// The highest byte an allocation with these attributes may use.
static uint64_t AddressLimit(ULONG64 attributes) {
  if (attributes & ADDRESS_32BIT) return 0xFFFFFFFFull;
  unsigned field = unsigned(attributes >> 12) & 7;   // bits 12-14
  unsigned bits = field ? 47 - field : 40;           // 0 means the default, 2^40
  return (1ull << bits) - 1;
}

static void *WINAPI XMemVirtualAlloc(void *address, SIZE_T size, DWORD type, ULONG64 attributes,
                                     DWORD protect) {
  // 1. Protection: Windows' part only. The rest is ours to keep (lab 04).
  DWORD host = protect & 0x1FF;
  if (!host) host = PAGE_NOACCESS;

  // 2. Allocation type: drop the console's page-size bits.
  DWORD kind = type & ~(PAGES_2M | PAGES_64K_BIT);

  // 3. Where it may go, if we choose.
  MEM_ADDRESS_REQUIREMENTS req{};
  MEM_EXTENDED_PARAMETER param{};
  ULONG params = 0;
  if (!address) {
    kind |= MEM_RESERVE;   // a fresh allocation always reserves
    req.HighestEndingAddress = (void *)AddressLimit(attributes);
    if (!(attributes & ADDRESS_32BIT)) req.LowestStartingAddress = (void *)(1ull << 32);
    if ((type & PAGES_64K) == PAGES_2M) req.Alignment = 2 * 1024 * 1024;
    param.Type = MemExtendedParameterAddressRequirements;
    param.Pointer = &req;
    params = 1;
  }

  void *at = VirtualAlloc2(GetCurrentProcess(), address, size, kind, host, params ? &param : nullptr, params);
  if (!at)
    fprintf(stderr, "XMemVirtualAlloc(%p, 0x%zx, 0x%lx, 0x%llx, 0x%lx) failed: %lu\n", address, size, type,
            (unsigned long long)attributes, protect, GetLastError());
  return at;
}
```

### Line by line

- **`protect & 0x1FF`:** the low 9 bits hold `PAGE_*` and the standard modifiers. Everything above is console-only. A console call can pass only GPU bits (`0x800`) with no CPU protection; Windows needs *some* valid value, so `PAGE_NOACCESS` stands in.
- **`type & ~(PAGES_2M | PAGES_64K_BIT)`:** what's left is `MEM_RESERVE`, `MEM_COMMIT` and friends, which Windows understands.
- **`kind |= MEM_RESERVE`:** with no address, the title is asking for new memory. A call with only `MEM_COMMIT` and no address means "reserve and commit" on Windows too, but saying so explicitly keeps `VirtualAlloc2` happy with the address requirements.
- **`LowestStartingAddress = 4 GiB` for ordinary memory:** keeping the bottom 4 GiB free leaves room for the allocations that *must* be there (`ADDRESS_32BIT`). If ordinary allocations ate the low range first, a later 32-bit request could fail.
- **2 MiB alignment only for 2 MiB pages:** `(type & PAGES_64K) == PAGES_2M` is true when the 2 MiB bit is set and the 64 KiB modifier isn't. For 64 KiB pages the default 64 KiB granularity already gives the alignment.
- **With an address** (the title committing inside a range it reserved earlier), there are no requirements: the address *is* the requirement.
- **The failure line** prints everything, including the raw console bits. When this fires during a title run, those numbers are all you need to find out why.

Every address this can return, from 4 GiB to 2^40 for ordinary memory and below 4 GiB for 32-bit memory, is inside the range Part 0 reported. That's why Part 0 answers with all of user space.

> **Exercise 3.1:** why does `Alignment = 2 MiB` with `size = 1 MiB` still make sense? What does the title gain?

---

## Part 4: The general allocator

```cpp
void *XMemAlloc(SIZE_T size, ULONG64 attributes);
void  XMemFree(void *address, ULONG64 attributes);
```

This is the title's `malloc`, and it's called *very* often. `attributes` packs:
- **bits 24–28:** log2 of the alignment (12 means 4,096 bytes);
- **bit 33:** the address must be below 4 GiB.

The console lets a title install its own allocator: its executable exports `__XMemAllocationHooks__`, two routine pointers (allocate, free). `XMemAlloc` and `XMemFree` call them when the title has them, for the title's own calls and its middleware's; without them, `XMemAlloc` *is* `XMemAllocDefault`. The `...Default` functions never call the hooks.

```cpp
constexpr ULONG64 ALLOC_32BIT = 1ull << 33;

static void *WINAPI XMemAllocDefault(SIZE_T size, ULONG64 attributes) {
  if (attributes & ALLOC_32BIT)
    return XMemVirtualAlloc(nullptr, size, MEM_RESERVE | MEM_COMMIT, ADDRESS_32BIT, PAGE_READWRITE);
  unsigned log2 = unsigned(attributes >> 24) & 0x1F;
  return _aligned_malloc(size, size_t(1) << (log2 < 4 ? 4 : log2));
}

static void WINAPI XMemFreeDefault(void *address, ULONG64 attributes) {
  if (!address) return;
  if (attributes & ALLOC_32BIT) {
    VirtualFree(address, 0, MEM_RELEASE);
    return;
  }
  _aligned_free(address);
}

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

### Why these choices

- **`_aligned_malloc` for ordinary blocks:** the CRT heap is fast for small allocations, and `_aligned_malloc` handles any power-of-two alignment. It must be freed with `_aligned_free`, never `free`: it stores a hidden header before the block.
- **Minimum alignment 16:** x64 code assumes heap blocks are 16-byte aligned (SSE loads of `__m128`). Even if the title asks for less, give 16.
- **32-bit blocks through `XMemVirtualAlloc`:** the CRT heap can't promise low addresses, but `XMemVirtualAlloc` can. That costs a whole 64 KiB reservation per block, even for a small one. That's fine because the title makes few of them. If a run shows thousands, a small sub-allocator becomes worth writing.
- **The hooks are found by name in the mapped title's export table.** `GetProcAddress` can't do it: Windows' loader never loaded the title, so it doesn't know the image. Read the export directory yourself. Save the base in `main` right after `MapImage`, and look the name up on the first `XMemAlloc`:

```cpp
// Hle.h: void HleSetTitleImage(void *base); void *HleTitleImage(); void *HleTitleExport(const char *name);
// Hle.cpp
static void *titleImage;

void HleSetTitleImage(void *base) { titleImage = base; }
void *HleTitleImage() { return titleImage; }

void *HleTitleExport(const char *name) {
  uint8_t *base = (uint8_t *)titleImage;
  if(!base) return nullptr;
  IMAGE_NT_HEADERS64 *nt = (IMAGE_NT_HEADERS64 *)(base + ((IMAGE_DOS_HEADER *)base)->e_lfanew);
  IMAGE_DATA_DIRECTORY dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_EXPORT];
  if(!dir.VirtualAddress) return nullptr;
  IMAGE_EXPORT_DIRECTORY *exports = (IMAGE_EXPORT_DIRECTORY *)(base + dir.VirtualAddress);
  uint32_t *names = (uint32_t *)(base + exports->AddressOfNames);
  uint16_t *ordinals = (uint16_t *)(base + exports->AddressOfNameOrdinals);
  uint32_t *functions = (uint32_t *)(base + exports->AddressOfFunctions);
  for(uint32_t i = 0; i < exports->NumberOfNames; i++) {
    if(strcmp((const char *)(base + names[i]), name) == 0) return base + functions[ordinals[i]];
  }
  return nullptr;
}

// Wolfhound.cpp, in main, after peMapper.MapImage():
  HLE::HleSetTitleImage(peMapper.mappedBase);
```
- **`XMemFree` gets the same attributes:** that's how the free side knows which allocator a pointer came from. The console API requires the title to pass the same attributes back, so we can rely on it.

> **Exercise 4.1:** a title calls `XMemAlloc(100, 0x0C000000)`. What alignment does it get? What if it frees with attributes `0`?

---

## Part 5: Prove it

The tests reach your static functions the way the title does: through `HleFind`. (`Xmem.cpp` and `D3D12.cpp` are already compiled into `WolfhoundTests`.) Add to `MemoryTests.cpp`:

```cpp
#include "Hle.h"

using ConfigureFn = HRESULT(WINAPI *)(void *);
using XMemVirtualAllocFn = void *(WINAPI *)(void *, SIZE_T, DWORD, ULONG64, DWORD);
using XMemAllocFn = void *(WINAPI *)(SIZE_T, ULONG64);
using XMemFreeFn = void(WINAPI *)(void *, ULONG64);

TEST_CLASS(Lab02Xmem) {
 public:
  TEST_METHOD(GpuAddressesAreAllOfUserSpace) {
    auto configure = (ConfigureFn)HleFind("d3d12_xs.dll", "D3D12ConfigureVirtualMemoryX");
    struct {
      UINT32 flags, pageTablePages, preservedBytes;
      UINT64 lowest, highest;
    } config{0, 4, 0, 0, 0};   // as the title passes it
    Assert::AreEqual(S_OK, configure(&config));
    // Every address XMemVirtualAlloc can return must be inside the range.
    Assert::IsTrue(config.lowest <= 0x10000);
    Assert::IsTrue(config.highest >= (1ull << 40));
  }

  TEST_METHOD(VirtualAllocHonoursTheAddressRules) {
    auto alloc = (XMemVirtualAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    // Ordinary: above 4 GiB, below 2^40.
    auto a = (uint64_t)alloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, 0, PAGE_READWRITE | 0x800);
    Assert::IsTrue(a >= (1ull << 32) && a + (1 << 20) <= (1ull << 40));
    // 32-bit.
    auto b = (uint64_t)alloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, 4, PAGE_READWRITE);
    Assert::IsTrue(b != 0 && b + (1 << 20) <= (1ull << 32));
    // 2 MiB pages: 2 MiB aligned.
    auto c = (uint64_t)alloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT | 0x20000000, 0, PAGE_READWRITE);
    Assert::AreEqual(0ull, c & ((2ull << 20) - 1));
    // The GPU bits were stripped for Windows, so the memory works.
    *(volatile int *)a = 1;
  }

  TEST_METHOD(CommitInsideAnEarlierReservation) {
    auto alloc = (XMemVirtualAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    auto *r = (uint8_t *)alloc(nullptr, 1 << 20, MEM_RESERVE, 0, PAGE_NOACCESS);
    Assert::IsTrue(alloc(r + 65536, 65536, MEM_COMMIT, 0, PAGE_READWRITE) == r + 65536);
    r[65536] = 7;
    Assert::AreEqual(7, int(r[65536]));
  }

  TEST_METHOD(AllocAlignsAndFreesBySameAttributes) {
    auto alloc = (XMemAllocFn)HleFind("xmem.dll", "XMemAlloc");
    auto free = (XMemFreeFn)HleFind("xmem.dll", "XMemFree");
    void *p = alloc(100, 12ull << 24);   // log2 alignment 12: 4 KiB
    Assert::AreEqual(0ull, (uint64_t)p & 4095);
    free(p, 12ull << 24);
    void *q = alloc(100, 1ull << 33);    // 32-bit
    Assert::IsTrue((uint64_t)q < (1ull << 32));
    free(q, 1ull << 33);
  }
};
```

`GpuAddressesAreAllOfUserSpace` declares its own copy of the structure, because `D3D12VirtualMemoryConfig` lives inside `D3D12.cpp`. The layout is the same: three `UINT32`s, then two `UINT64`s, each aligned to 8.

Then run the title. The `XMemVirtualAlloc ... failed` line should never appear, and the title should get further than before. Lab 03 handles the `[stub] XMemAllocatePhysicalPages` you'll meet next.

---

## Done when

- [ ] `D3D12ConfigureVirtualMemoryX` returns all of user space and `S_OK`, and the title gets past it;
- [ ] `XMemVirtualAlloc`, `XMemAlloc`, `XMemAllocDefault`, `XMemFree` and `XMemFreeDefault` are implemented;
- [ ] `Lab02Xmem` passes;
- [ ] a title run shows no failed `XMemVirtualAlloc`;
- [ ] you've decoded at least five real calls from the log (Exercise 1.1).

---

## Answers

<details>
<summary>Exercise 0.1</summary>

A narrow range of 4 GiB to 1 TiB would exclude every 32-bit allocation, which lives below 4 GiB, and some of those are GPU-visible. The title would then hold GPU memory at addresses its driver said the GPU doesn't use. Depending on what it does with the range, that means anything from a failed check at startup to memory treated as CPU-only, with symptoms appearing far from the cause.

"Too wide" is safer because the range is only a promise about where GPU addresses *can* be. A wider promise is still true. A narrower one is broken the first time an allocation falls outside it.
</details>

<details>
<summary>Exercise 1.1</summary>

- `type 0x20003000, protect 0x804, attributes 0`: `0x3000` is `MEM_RESERVE | MEM_COMMIT`, and `0x20000000` is 2 MiB pages. `0x804` is `PAGE_READWRITE` (4) plus GPU access (`0x800`). So: GPU-visible read/write memory, 2 MiB aligned, anywhere in the default range (below 2^40).
- `type 0x20402000, protect 4`: `0x2000` is `MEM_RESERVE` only, and `0x20000000 | 0x00400000` is 64 KiB pages. It's read/write but CPU-only, and **not committed**: a range the title will later map physical pages into. Lab 03 is about exactly this.
- In `winnt.h`, `0x20000000` is `MEM_LARGE_PAGES` and `0x00400000` is `MEM_PHYSICAL`; together they're `MEM_64K_PAGES`. The console reuses Windows' own names. Passed to the PC's `VirtualAlloc2`, though, they'd ask for real large pages (which need a privilege and fail without it) or for AWE physical memory (a different API altogether). Either way the call fails or does something else entirely, so they must go.
</details>

<details>
<summary>Exercise 3.1</summary>

The title gets the 2 MiB alignment it would have had on the console: data in that allocation that the title (or the GPU) expects to sit at a 2 MiB-aligned address does. On the console, 2 MiB pages also make GPU address translation cheaper, which doesn't matter here. The cost is only address space: up to 2 MiB skipped to reach the boundary, which is nothing in a 47-bit space.
</details>

<details>
<summary>Exercise 4.1</summary>

`0x0C000000 >> 24` is 12, so 4,096-byte alignment. Freeing with attributes `0` sends it to `_aligned_free`, which is correct, because the 32-bit bit is clear either way. Freeing a **32-bit** block with attributes `0`, though, would call `_aligned_free` on a `VirtualAlloc` pointer and corrupt the heap. That's why the console API requires the same attributes for the free.
</details>
