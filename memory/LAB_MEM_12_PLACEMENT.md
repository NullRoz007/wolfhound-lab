# Lab 12: learned placement, UMA and counters

**Goal:** three finishing pieces:
1. **Learned placement (§5.6):** watch new allocations for a while. If allocations of a kind are never read by the CPU, serve later ones from VRAM the CPU writes directly (a `GPU_UPLOAD` heap). Then there's no watch, no upload and no mirror for that memory at all.
2. **The unified-memory path (§5.7):** on an adapter where CPU and GPU share coherent memory, title GPU memory *is* GPU memory from the start.
3. **The counters line (§6):** one line a second that says whether each mechanism is earning its keep.

**Time:** about one day, plus however long you spend reading the counters on a title run.

**You'll touch:** `Memory.h`, `Memory.cpp`, `Gpu.h`, `Gpu.cpp`, `Xmem.cpp`, `MemoryTests.cpp`.

**Before you start:** labs 01–11 are done. Re-read lab 07's heap-type table, especially the `GPU_UPLOAD` row.

---

## Part 0: Why place memory at all?

Everything so far *copies*: CPU writes go to RAM, then up to the mirror. For memory the CPU writes every frame and the GPU reads every frame (constant buffers, per-frame vertex data), that copy is pure overhead: write watch finds it, `memcpy` stages it, the GPU copies it.

Lab 07 listed a better home for that kind of memory: a **`GPU_UPLOAD` heap**, VRAM the CPU can write directly through the PCIe BAR (Resizable BAR). Your PC measured 11.3 GB/s for CPU writes, and the GPU reads it at full VRAM speed. No mirror, no tracking, no copy.

The catch, measured on the same PC: **CPU reads from it run at 0.07 GB/s**, about 1 ms per 64 KB. One read loop over such memory by the title costs more than all the copying it saved. So this placement is only for memory we **know** the CPU never reads.

We can't know that from the title's request (lab 04 explains why the write-combined bit isn't proof). So we **learn** it.

---

## Part 1: Probation: learning whether the CPU reads

### The idea

A new GPU-visible allocation starts on **probation**: every block is `B_PROBE`, which `Want` makes **no access** (lab 06). The first touch of each block faults, and the fault says *read* or *write* (`ExceptionInformation[0]`):
- **a write:** clear that block's probe. The write runs again and write watch records it. One fault per block, once.
- **a read:** this kind of allocation is read by the CPU. Record that, end the probation for the whole region (no more faults needed), and never consider this kind for `GPU_UPLOAD` again.

After enough submissions (`kProbation = 256`, about four seconds at 60 a second) with no read, the probation ends **clean**. Two clean probations of the same kind make it **write-only**, and from then on new allocations of that kind go to `GPU_UPLOAD`.

```cpp
// in TouchBlock, after the B_GPU case:
  if (s & B_PROBE) {
    stats.probeFaults++;
    if (!write) {
      r.probeRead = true;
      EndProbation(r);   // settled: this kind is read by the CPU
    } else {
      s &= ~B_PROBE;
    }
  }
```

```cpp
static void EndProbation(Region &r) {
  for (uint8_t &b : r.block) b &= ~B_PROBE;
  r.probing = false;
  Apply(r, 0, r.Blocks() - 1);
  Learn(r.signature, r.probeRead);
}

void StartProbation(Region &r) {   // region locked
  r.probing = true;
  for (uint8_t &b : r.block) b |= B_PROBE;
  Apply(r, 0, r.Blocks() - 1);
}

// in Passed, at the end:
  if (r.probing && r.passes >= kProbation) EndProbation(r);
```

Add to `Region` everything this lab uses (Part 3 uses the last two):

```cpp
  bool probing = false, probeRead = false;   // on probation; a probe fault was a read
  uint64_t signature = 0;                     // the allocation request's fingerprint (Part 2)
  void *resource = nullptr;                   // GPU-heap memory: its ID3D12Resource (Part 3), else null
  uint64_t gpu = 0;                           // and its GPU address
```

And to `Stats`, as you meet them: `probeFaults` here, `direct` in Part 3, `waitMicros` in Part 5.

### Probation reaches back into earlier labs' tests

From Part 3 on, **every** new committed GPU-visible allocation through `XMemVirtualAlloc` starts with its blocks no-access. Wolfhound's `main` installs the trap handler before the title runs, so the title is fine. The test DLL is different: lab 02's `VirtualAllocHonoursTheAddressRules` writes to such an allocation, and if no test class has installed the handler yet, it dies with an access violation (`C0000005`). Install the handler once for the whole test DLL, before any class runs, next to lab 06's `InstallOnce`:

```cpp
TEST_MODULE_INITIALIZE(InstallTrapsForEveryTest) { InstallOnce(); }
```

### A subtlety: `Refresh` must not read probe blocks

`Refresh` (lab 09) `memcpy`s dirty blocks from title memory while holding the region's lock. A `B_PROBE` block is no-access, so reading it would fault inside the lock: lab 06's rule 1, and a self-deadlock. But can a probe block even be dirty? Through write watch, no: writing it clears the probe first. Through a mark, yes: a freshly mapped tile marks its block (lab 08).

What's in it, then? Probation starts **only on fresh allocations**, and fresh memory is zero (lab 01). A probe block has never been touched, so it's still zero:

```cpp
// in Refresh's loop:
    if (r.block[b] & Memory::B_PROBE)
      memset(g_ringCpu + at, 0, bytes);   // never touched since it was allocated zeroed
    else
      memcpy(g_ringCpu + at, r.base + UINT64(b) * TILE, bytes);
```

### A known blind spot

x86 reports a **read-modify-write** instruction (`add [mem], 1`, `inc dword ptr [mem]`) as a *write* fault, though it also reads. A kind of allocation the title only ever updates in place could be wrongly learned as write-only. The cost is speed, not correctness: the title would read slowly from BAR memory. If `direct` grows and frame times fall off a cliff, this is the first suspect.

---

## Part 2: Learning by signature

The decision applies to **future** allocations, so we need to recognise "the same kind of allocation" when it comes again. The title's request itself is a good fingerprint: size, type, attributes and protection together.

```cpp
// Memory.h
uint64_t Signature(size_t size, DWORD type, ULONG64 attributes, DWORD protect);
// Whether allocations with this signature are learned write-only; *probe
// says whether a new one should go on probation (still undecided).
bool LearnedWriteOnly(uint64_t signature, bool *probe);
void StartProbation(Region &r);
constexpr uint32_t kProbation = 256;
```

```cpp
// Memory.cpp
struct Learned {
  uint8_t clean;   // probations that ended without a CPU read
  bool reads;      // one saw a read: settled for good
};
static std::unordered_map<uint64_t, Learned> g_learned;
static SRWLOCK g_learnLock = SRWLOCK_INIT;
constexpr uint8_t kCleanProbations = 2;

uint64_t Signature(size_t size, DWORD type, ULONG64 attributes, DWORD protect) {
  uint64_t h = 1469598103934665603ull;   // FNV-1a over the four values
  for (uint64_t v : {uint64_t(size), uint64_t(type), uint64_t(attributes), uint64_t(protect)})
    h = (h ^ v) * 1099511628211ull;
  return h;
}

bool LearnedWriteOnly(uint64_t signature, bool *probe) {
  AcquireSRWLockShared(&g_learnLock);
  auto it = g_learned.find(signature);
  Learned l = it == g_learned.end() ? Learned{} : it->second;
  ReleaseSRWLockShared(&g_learnLock);
  *probe = !l.reads && l.clean < kCleanProbations;
  return !l.reads && l.clean >= kCleanProbations;
}

static void Learn(uint64_t signature, bool read) {
  AcquireSRWLockExclusive(&g_learnLock);
  Learned &l = g_learned[signature];
  if (read) l.reads = true;
  else if (l.clean < 255) l.clean++;
  ReleaseSRWLockExclusive(&g_learnLock);
}
```

- **Why two clean probations?** One could be luck: an allocation that happened not to be read in its first four seconds. Two of the same kind, independently, is much better evidence. It's a dial; turn it up if you see misplacements.
- **Why does one read settle it forever?** The cost of being wrong is asymmetric. Missing a write-only kind costs some copying, which is what we did anyway. Misplacing a read kind costs milliseconds a frame.
- **Lock order:** `Learn` runs inside a region lock (from `EndProbation`) and takes `g_learnLock`, so the order is region → `g_learnLock`. Nothing takes them the other way.

---

## Part 3: Placing the memory

In `XMemVirtualAlloc`, for a fresh, committed, GPU-visible, non-placeholder allocation:

```cpp
  uint64_t signature = 0;
  bool probe = false;
  if (!address && k == Memory::Kind::Shared && !placeholder && (type & MEM_COMMIT)) {
    Gpu::Init();   // the device may not exist yet: the title allocates before it creates one
    signature = Memory::Signature(size, type, attributes, protect);
    bool writeOnly = Memory::LearnedWriteOnly(signature, &probe);
    if (Gpu::uma || (writeOnly && Gpu::uploadHeaps)) {
      void *resource;
      uint64_t gpu;
      void *p = Gpu::AllocDirect(size, Gpu::uma, &resource, &gpu);
      if (p && (uint64_t)p + size - 1 <= AddressLimit(attributes)) {
        Memory::Region *r = Memory::Add(p, size, Gpu::uma ? Memory::Kind::Direct : Memory::Kind::CpuWriteGpuRead, false);
        r->resource = resource;
        r->gpu = gpu;
        r->signature = signature;
        return p;
      }
      if (p) Gpu::FreeDirect(resource);   // landed above the title's limit: back to RAM
    }
  }
  // ... the ordinary path; after Memory::Add, set r->signature, and
  // if (probe) StartProbation under the region's lock
```

`XMemVirtualAlloc` now calls into `Gpu`, so `Xmem.cpp` includes `Gpu.h`. Declare the two new functions there:

```cpp
// Gpu.h
// Title memory that is a GPU heap (GPU_UPLOAD, or CUSTOM write-back on
// coherent UMA). Returns the CPU pointer; *resource is the ID3D12Resource.
void *AllocDirect(size_t size, bool coherent, void **resource, uint64_t *gpu);
void FreeDirect(void *resource);
```

```cpp
// Gpu.cpp
void *AllocDirect(size_t size, bool coherent, void **resource, uint64_t *gpu) {
  D3D12_HEAP_PROPERTIES hp{};
  if (coherent) {   // Part 4
    hp.Type = D3D12_HEAP_TYPE_CUSTOM;
    hp.CPUPageProperty = D3D12_CPU_PAGE_PROPERTY_WRITE_BACK;
    hp.MemoryPoolPreference = D3D12_MEMORY_POOL_L0;
  } else {
    hp.Type = D3D12_HEAP_TYPE_GPU_UPLOAD;
  }
  D3D12_RESOURCE_DESC d{D3D12_RESOURCE_DIMENSION_BUFFER, 0, (size + TILE - 1) & ~(TILE - 1), 1, 1, 1,
                        DXGI_FORMAT_UNKNOWN, {1, 0}, D3D12_TEXTURE_LAYOUT_ROW_MAJOR,
                        D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
  ID3D12Resource *r = nullptr;
  if (FAILED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &d, D3D12_RESOURCE_STATE_COMMON, nullptr,
                                             IID_PPV_ARGS(&r))))
    return nullptr;
  void *p = nullptr;
  if (FAILED(r->Map(0, nullptr, &p))) {   // this pointer IS the title's memory
    r->Release();
    return nullptr;
  }
  *resource = r;
  *gpu = r->GetGPUVirtualAddress();
  Memory::stats.direct += d.Width;
  return p;
}

void FreeDirect(void *resource) {
  auto *r = (ID3D12Resource *)resource;
  r->Unmap(0, nullptr);
  r->Release();   // `direct` counts bytes placed, not bytes live: Report shows its increase
}
```

Don't subtract from `direct` in `FreeDirect`. `Report` prints the *change* in each counter since the last line, as an unsigned number, and a counter that goes down would print as about 18 quintillion.

### What changes for such a region

It's registered (so `Find` knows it), but with `r->gpu` set and no mirror:
- **`Translate`** returns `r->gpu + offset` straight away, before any mirror code: `if (r->gpu) return r->gpu + off;`. The same goes for `Locate`, with `r->resource`.
- **`Wrote`** ignores it: the GPU writes the memory the CPU sees.
- **It's never refreshed:** it never gets a mirror, so it's never on `g_mirrored`.
- **`VirtualFree`** (lab 04's hook) must release the *resource*, not call `VirtualFree` on driver memory. Releasing frees it, and decommits are ignored:

```cpp
static BOOL WINAPI TitleVirtualFree(void *address, SIZE_T size, DWORD type) {
  if (Memory::Region *r = Memory::Find(address)) {
    if ((type & MEM_RELEASE) && r->base == address) {
      Memory::Remove(address);
      if (r->resource) {
        Gpu::FreeDirect(r->resource);
        return TRUE;
      }
    } else if (r->resource) {
      return TRUE;   // decommitting GPU-heap memory: nothing to do
    }
  }
  return VirtualFree(address, size, type);
}
```

- **A commit inside it** (lab 06's "commit inside a region" path) returns the address: it's already committed.

### Why only committed allocations?

`Map` gives the whole resource, committed, at once. A title reserving 4 GB and committing pieces over time would get 4 GB of VRAM up front, on an 8 GB card. Allocations made committed are the ones where the title has already decided it wants all of it.

### Why the address check?

`Map` chooses the address; we can't pass address requirements. If the driver puts it above the title's limit (lab 02), the title may corrupt pointers to it. So: if it doesn't fit, release it and take the ordinary path. Correct, just not faster.

**On the reference PC (RTX 3060) this is the usual case, not the rare one.** The driver maps `GPU_UPLOAD` resources at addresses like `0x196'7AC5'0000`, about 1.6 TiB. An allocation with attributes 0 has the limit 2^40 (1 TiB), so it's always refused and goes to RAM. Only allocations whose attributes allow addresses up to 64 TiB (the field at bit 12, lab 02) can be placed. Log the refusal, so you can see how often it happens on a title run:

```cpp
      if (p) {
        fprintf(stderr, "[fail] XMemVirtualAlloc: GPU heap at %p is above the limit 0x%llx, using RAM\n", p,
                (unsigned long long)AddressLimit(attributes));
        Gpu::FreeDirect(resource);
      }
```

If the title's write-only kinds turn out to use the 1 TiB limit, placement buys nothing on this PC until the mapping can be put lower. That would need reserving low address space and asking the driver to map there, which D3D12 doesn't offer for committed resources.

---

## Part 4: The unified-memory path

On a **cache-coherent UMA** adapter (some APUs; lab 07's `Init` records `uma`), the GPU reads ordinary cached system memory coherently, at full speed. That's the console's own model. A `CUSTOM` heap with `WRITE_BACK` CPU pages in pool `L0` (system memory) is exactly that, and the CPU reads it as fast as any RAM. So on such an adapter, **every** committed GPU allocation takes the `AllocDirect` path from day one, with no probation, no mirror and no copies.

Your RTX 3060 reports `uma = 0`, so this path can't run on your PC. Keep it anyway: it's a dozen lines, and it's the path that makes an APU-based handheld run this design with almost no overhead.

---

## Part 5: The counters line

Collect everything the labs counted into one line, printed once a second from `Execute`:

```cpp
// Memory.h: the full set
struct Stats {
  std::atomic<uint64_t> submissions, watchCalls, watchBytes, watchPages, trapped, untrapped;
  std::atomic<uint64_t> uploadBytes, uploadBlocks, gpuWrittenBytes, downBytes, gpuTraps, probeFaults;
  std::atomic<uint64_t> poolTraps, aliases, tilesMapped, tileCalls, waitMicros, ringStalls, direct;
};
void Report();   // one line to stderr: the change since the last report

// Gpu.cpp, at the end of Execute:
  static ULONGLONG lastReport = GetTickCount64();
  if (GetTickCount64() - lastReport >= 1000) {
    lastReport = GetTickCount64();
    Memory::Report();
  }
```

`Report` prints **differences** from the previous report, keeping the last values in a small static table. Don't zero the counters: tests read them, and a report zeroing them mid-test makes tests fail at random.

```cpp
void Report() {
  static const char *names[] = {"watch calls", "watch MB", "trap+", "trap-", "up MB", "gpu wrote MB", "down MB",
                                "traps gpu", "pool", "aliases", "probe", "tiles", "ring stalls", "wait ms", "direct MB"};
  std::atomic<uint64_t> *values[] = {&stats.watchCalls, &stats.watchBytes, &stats.trapped, &stats.untrapped,
                                     &stats.uploadBytes, &stats.gpuWrittenBytes, &stats.downBytes, &stats.gpuTraps,
                                     &stats.poolTraps, &stats.aliases, &stats.probeFaults, &stats.tilesMapped,
                                     &stats.ringStalls, &stats.waitMicros, &stats.direct};
  constexpr size_t n = sizeof(values) / sizeof(values[0]);
  static uint64_t last[n];
  char line[1024];
  int at = snprintf(line, sizeof(line), "[mem]");
  for (size_t i = 0; i < n; i++) {
    uint64_t now = values[i]->load(), d = now - last[i];
    last[i] = now;
    if (strstr(names[i], " MB")) d >>= 20;              // bytes -> MiB
    else if (!strcmp(names[i], "wait ms")) d /= 1000;   // microseconds -> ms
    at += snprintf(line + at, sizeof(line) - at, " %s %llu,", names[i], (unsigned long long)d);
  }
  line[at - 1] = 0;   // the last comma
  fprintf(stderr, "%s\n", line);
}
```

Nothing calls `Execute` until the D3D12.X layer exists (Part 7), so a title run shows no `[mem]` lines yet. The tests call `Execute` many times a second, so you'll see the line in their output.

Add `waitMicros` in `WaitFence`, timing the blocking part with `std::chrono::steady_clock`.

### Reading it

| Counter | Healthy | If not |
|---|---|---|
| `watch calls` | about (untrapped mirrored regions) × submissions | many more: someone is scanning per buffer |
| `watch MB` scanned | falls over the first seconds as regions trap | stays high: `kTrapAfter` too high, or regions written constantly |
| `trap +/-` | a burst at start, then few | `-` every second: regions trap and wake; raise `kTrapAfter` |
| `up MB` | tracks the title's real CPU writes (about 17 MB a frame on this title) | far more: something is re-uploading unchanged blocks |
| `gpu wrote` vs `down` | `down` a small fraction | `down` close to `gpu wrote`: the CPU really reads it all, or copy-down runs are too long |
| `traps gpu` | low | high: raise `kDownRun`, or the fence copy isn't catching `B_READS` blocks |
| `pool` | tens a second | thousands: a pool block written every frame |
| `probe` | a burst after loads, then zero | steady: allocations churn |
| `tiles` | settles to ~0 after warm-up | keeps growing: mirrors leak, or regions churn |
| `ring stalls` | 0 except during loads | steady: the ring is too small for this title |
| `wait ms` | small | large: the ring or recorders are waiting on the GPU |
| `direct MB` | grows as kinds are learned | 0 with `uploadHeaps` 1: nothing was ever learned write-only |

---

## Part 6: Prove it

```cpp
  TEST_METHOD(ProbationLearnsWhatTheCpuReads) {
    InstallOnce();
    Gpu::Init();
    uint64_t readSig = Memory::Signature(1 << 20, 1, 2, 0x804), writeSig = Memory::Signature(1 << 20, 1, 3, 0x804);
    bool probe;
    Memory::Region *r = Watched(1 << 20);
    r->signature = readSig;
    AcquireSRWLockExclusive(&r->lock);
    Memory::StartProbation(*r);
    ReleaseSRWLockExclusive(&r->lock);
    r->base[0] = 1;   // a write: block 0 opens
    Assert::IsTrue(r->probing && (r->block[0] & Memory::B_PROBE) == 0);
    Assert::AreEqual(0, int(((volatile uint8_t *)r->base)[Memory::BLOCK]));   // a read: settled
    Assert::IsFalse(r->probing);
    Assert::IsFalse(Memory::LearnedWriteOnly(readSig, &probe));
    Assert::IsFalse(probe, L"no more probations for this kind");

    for (int n = 0; n < 2; n++) {   // two clean probations
      Memory::Region *w = Watched(1 << 20);
      w->signature = writeSig;
      AcquireSRWLockExclusive(&w->lock);
      Memory::StartProbation(*w);
      ReleaseSRWLockExclusive(&w->lock);
      for (uint32_t i = 0; i < Memory::kProbation; i++) {
        w->base[(i % 16) * Memory::BLOCK] = uint8_t(i);   // writes only
        Gpu::Translate(w->base, 1 << 20);
        Gpu::Execute(nullptr, 0);
      }
      Assert::IsFalse(w->probing);
    }
    Assert::IsTrue(Memory::LearnedWriteOnly(writeSig, &probe));
  }

  TEST_METHOD(WriteOnlyKindsGoToVram) {
    Gpu::Init();
    if (!Gpu::uploadHeaps) return;   // nothing to test without resizable BAR
    // Teach a signature, then allocate through XMemVirtualAlloc with it.
    // ... two clean probations as above, with the signature of
    //     XMemVirtualAlloc(nullptr, 1 MiB, MEM_RESERVE | MEM_COMMIT, 0x1000, 0x804) ...
    // Then: the third allocation's region has kind CpuWriteGpuRead and r->gpu set,
    // Translate returns r->gpu + offset, and a write through the pointer is
    // visible on the GPU with no Execute in between (copy it with the GPU and read back).
  }
```

Finishing `WriteOnlyKindsGoToVram` is the last big exercise of the series. It uses something from almost every lab. (Lab 13 is a short one after it: it keeps what this lab learns between runs.) Three things to know before you start:
- **Use attributes `0x1000`** (a 64 TiB limit), not 0. With 0, Part 3's address check refuses the GPU heap on a PC whose driver maps it above 1 TiB, and the test fails with the allocation in RAM.
- **Free through the HLE `VirtualFree`** (`HleFind("kernel32.dll", "VirtualFree")`), never with `VirtualFree` directly: the third allocation is driver memory, and only Part 3's hook knows to release the resource instead.
- **Use a size no other test uses** (1 MiB + 64 KiB, say). The learned table lives for the whole test run, and another test's allocations of the same signature would change what's been learned.

<details>
<summary>One way to write it</summary>

```cpp
  // One probation run of `w` with writes only, through to its end.
  static void CleanProbation(Memory::Region *w) {
    for (uint32_t i = 0; i < Memory::kProbation && w->probing; i++) {
      w->base[(i % 16) * Memory::BLOCK] = uint8_t(i);
      Gpu::Translate(w->base, 1 << 20);
      Gpu::Execute(nullptr, 0);
    }
  }

  TEST_METHOD(WriteOnlyKindsGoToVram) {
    Gpu::Init();
    if (!Gpu::uploadHeaps) return;
    auto valloc = (XMemVirtualAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    using FreeFn = BOOL(WINAPI *)(void *, SIZE_T, DWORD);
    auto vfree = (FreeFn)HleFind("kernel32.dll", "VirtualFree");
    const SIZE_T size = (1 << 20) + Memory::BLOCK;
    const ULONG64 attributes = 0x1000;
    for (int n = 0; n < 2; n++) {   // two clean probations of this kind
      void *p = valloc(nullptr, size, MEM_RESERVE | MEM_COMMIT, attributes, 0x804);
      Memory::Region *w = Memory::Find(p);
      Assert::IsTrue(w && w->probing, L"a new kind starts on probation");
      CleanProbation(w);
      vfree(p, 0, MEM_RELEASE);
    }
    auto *p = (uint8_t *)valloc(nullptr, size, MEM_RESERVE | MEM_COMMIT, attributes, 0x804);
    Memory::Region *r = Memory::Find(p);
    Assert::IsTrue(r->kind == Memory::Kind::CpuWriteGpuRead && r->gpu != 0, L"placed in a GPU heap");
    Assert::AreEqual(r->gpu + 12345, Gpu::Translate(p + 12345, 1), L"no mirror: the heap's own address");
    Memory::Region *dst = Watched(1 << 20);
    p[100] = 0x3C;                       // a CPU write, then straight to the GPU
    GpuCopy(dst->base, p, 64 * 1024);    // lab 10's helper: Locate gives the heap's resource
    Assert::AreEqual(0x3C, int(((volatile uint8_t *)dst->base)[100]), L"the GPU read the CPU's write");
    Release(dst->base);
    Assert::IsTrue(vfree(p, 0, MEM_RELEASE) != FALSE);
    Assert::IsNull(Memory::Find(p), L"released");
  }
```

`Locate` must return `r->resource` for such a region, as Part 3 says for `Translate`.
</details>

---

## Part 7: What you've built, and what's next

You now have the whole of `MEMORY_ARCHITECTURE.md` §8:

| Question | Your answer, and the lab |
|---|---|
| Where does shared data live? | Title RAM plus a sparse VRAM mirror per region (08); learned write-only kinds in BAR VRAM (12); everything in one heap on coherent UMA (12) |
| How are CPU writes found? | One `GetWriteWatch` per region per submission (05); quiet regions trapped (06); page-pool blocks trapped per block (11) |
| When do GPU writes come back? | Only when the CPU looks: a trap (10), a fence for known-read ranges (10), or `Touch` for our code and the kernel (10) |

### What the D3D12.X layer must do

None of this does anything until the title's GPU work flows through it. When you implement the console's device and command lists, they must call:
- `Translate` / `Locate` for **every** title address handed to the GPU (descriptors, root arguments, copy sources and destinations, index and vertex buffers);
- `Wrote(list, …)` for **every** range a list writes (render targets, depth, UAVs, copy destinations, resolves), and `ListReset` when a list is reset;
- `Execute` instead of `ExecuteCommandLists`;
- `Wait` whenever the title waits on a fence or label.

Miss a `Translate` and the GPU reads a region that's never refreshed. Miss a `Wrote` and the CPU reads stale bytes: lab 10's black faces again.

### Known limits, written down

- Mirrors, pool tiles and regions of freed memory aren't reclaimed (labs 04, 08).
- GPU writes to a page mapped at several addresses aren't seen by the other mirrors (lab 11).
- Read-modify-write instructions look like writes to probation (this lab, Part 1).
- Only `ReadFile`/`WriteFile` prepare buffers for the kernel (lab 10).
- Addresses stored *inside* memory that shaders follow as pointers aren't translated. That's the D3D12.X layer's and the shader recompiler's job (`MEMORY_ARCHITECTURE.md` §7).

Each is in a comment where it lives. Each one is a small, separate lab, when a title run shows it matters.
