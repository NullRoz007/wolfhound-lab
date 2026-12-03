# Lab 10: GPU writes come back when the CPU looks

**Goal:** when the GPU writes title memory (render targets, compute results, copies), the memory system:
1. **records** which ranges each command list writes;
2. **stops uploads from overwriting** those ranges with stale CPU bytes;
3. **blocks the CPU** from those pages (no access);
4. **copies the GPU's bytes back** only when the CPU touches them, or at a fence for ranges the CPU is known to read, or when *our* code or the kernel needs them.

**Time:** one and a half to two days. This is the heart of the design (`MEMORY_ARCHITECTURE.md` §5.4–5.5).

**You'll touch:** `Gpu.h`, `Gpu.cpp`, `Memory.h`, `Memory.cpp`, a file wrapper in `Xmem.cpp` (or a new `Files.cpp`), `MemoryTests.cpp`.

**Before you start:** labs 06 and 09 must be solid. You'll extend `TouchBlock` and `DirtyBlocks`, and use `Run`/`WaitFence` from inside the fault handler.

---

## Part 0: The problem, and the lesson

After lab 09, bytes flow **up**: CPU memory → mirror. But the GPU also **writes**: it renders into a target, a compute shader fills a buffer, a copy moves data. Those writes land in the **mirror**. Title RAM still holds the old bytes. Three things can now go wrong:

1. **The CPU reads stale data.** The title reads back a GPU result (a query, an occlusion buffer, a downsampled image for exposure) and gets old bytes.
2. **An upload overwrites the GPU's result.** If the CPU ever wrote that block, write watch reports it, and the next `Execute` copies the **old** CPU bytes over the GPU's new ones in the mirror.
3. **Our own code reads stale data.** Anything we do with title bytes on the CPU (lab 11's DirectStorage, a future texture detiler) sees the old values.

A layer that gets (2) and (3) wrong shows it plainly: characters rendered with **black faces**. The most likely cause was textures over GPU-written memory never being told they'd changed (§2.2.5). The lesson in the design: **every GPU write must be recorded explicitly.** No later mechanism can infer it. Write watch only sees the CPU, and the GPU writes VRAM, which Windows knows nothing about.

### Copy back always, or only when needed?

| Strategy | Cost | Evidence |
|---|---|---|
| Copy every GPU write back after every submission | Huge: render targets are written every frame, and the bus is ~13 GB/s | Measured on this title: **98%** of copied-back pages were never read by the title (82% untouched 2 s later, 14% touched only by the layer itself) |
| **Copy back only when the CPU looks** | A fault (~2 µs) the first time the CPU touches a written range | 1.8% of written pages were ever touched by the title |

We do the second. The tool is lab 06's trap, with **no access** instead of read-only: after the GPU writes a range, the CPU can neither read nor write it without faulting, and the fault is our cue to bring the bytes back.

---

## Part 1: Recording writes, per command list

The D3D12.X layer (later work) knows what each command it records writes: a render target, a UAV, a copy destination. It tells us with `Wrote`, naming the **list** being recorded:

```cpp
// Gpu.h
// The list being recorded writes [a, a + bytes) of title memory.
void Wrote(ID3D12CommandList *list, const void *a, size_t bytes);
// The list was reset for a new recording: forget what it wrote before.
void ListReset(ID3D12CommandList *list);
```

### Why per list?

The writes become real when the **list** runs, not when it's recorded. Lists are recorded on several threads and submitted later, in any combination. A single global "writes since the last `Execute`" would hand a list's writes to whichever submission came first, possibly one that doesn't contain the list. Then we'd block and later "copy back" memory the GPU hasn't written yet, and get the old bytes. Lab 09's Exercise 4.1 showed how such races hide. Here, keying by list removes the question: `Execute(lists)` applies exactly the writes of the lists it submits.

```cpp
// Gpu.cpp
struct Write {
  Memory::Region *r;
  uint32_t first, last;   // blocks
  uint64_t fence;         // the submission that ran it (set in Execute)
};
static SRWLOCK g_writesLock = SRWLOCK_INIT;
static std::unordered_map<ID3D12CommandList *, std::vector<Write>> g_listWrites;
static std::deque<Write> g_inflight;   // submitted writes, oldest first (Part 5)

void Wrote(ID3D12CommandList *list, const void *a, size_t bytes) {
  Memory::Region *r = Memory::Find(a);
  if (!r) return;
  uint32_t first = r->BlockOf(a), last = r->BlockOf((const uint8_t *)a + (bytes ? bytes : 1) - 1);
  stats.gpuWrittenBytes += bytes;
  AcquireSRWLockExclusive(&g_writesLock);
  g_listWrites[list].push_back({r, first, last, 0});
  ReleaseSRWLockExclusive(&g_writesLock);
}

void ListReset(ID3D12CommandList *list) {
  AcquireSRWLockExclusive(&g_writesLock);
  g_listWrites.erase(list);
  ReleaseSRWLockExclusive(&g_writesLock);
}
```

Why keep the writes until `ListReset`, rather than dropping them at `Execute`? D3D12 lets a closed list be **executed again** without re-recording. Each execution writes the same ranges again, so each must record them again.

### Applying them in `Execute`

```cpp
// Execute, after `uint64_t v = Run(lists, n);` and releasing g_executeLock:
  std::vector<Write> writes;
  AcquireSRWLockShared(&g_writesLock);
  for (UINT i = 0; i < n; i++) {
    auto it = g_listWrites.find(lists[i]);
    if (it != g_listWrites.end()) writes.insert(writes.end(), it->second.begin(), it->second.end());
  }
  ReleaseSRWLockShared(&g_writesLock);
  for (Write &w : writes) {
    AcquireSRWLockExclusive(&w.r->lock);
    Memory::GpuWrote(*w.r, w.first, w.last, v);
    ReleaseSRWLockExclusive(&w.r->lock);
    w.fence = v;
  }
  AcquireSRWLockExclusive(&g_writesLock);
  g_inflight.insert(g_inflight.end(), writes.begin(), writes.end());
  ReleaseSRWLockExclusive(&g_writesLock);
```

```cpp
// Memory.h: in Region
  std::unordered_map<uint32_t, uint64_t> fence;   // B_GPU blocks: the submission that wrote them
void GpuWrote(Region &r, uint32_t first, uint32_t last, uint64_t fence);

// Memory.cpp
void GpuWrote(Region &r, uint32_t first, uint32_t last, uint64_t fence) {
  for (uint32_t b = first; b <= last; b++) {
    r.block[b] |= B_GPU;
    r.fence[b] = fence;
  }
  Apply(r, first, last);   // B_GPU wants no access (lab 06's Want)
}
```

### Three details that make this correct

1. **Marked *after* `Run`.** The fence value must be the submission that really contains the write. And because the submission has already been handed to the queue, anyone waiting on that fence later (a trap, Part 4) is waiting for work that will certainly finish. Mark before `Run`, and a trap could wait for a fence nobody will ever signal: a hang.
2. **Between `Run` and marking, the CPU can still read stale bytes.** That's fine: on the console too, a title that reads a GPU result before waiting for the GPU gets whatever is there. A correct title waits first (Part 5).
3. **A GPU write to part of a block marks the whole block.** The copy-down (Part 3) then copies the whole block back, including bytes the GPU *didn't* write. That's safe only because the mirror's copy of those other bytes is current: this same `Execute` uploaded any CPU changes to the block **before** the title's lists ran (lab 09). Keep that ordering in mind if you ever reorder `Execute`.

**Fence per block** is a map rather than a vector because only GPU-written blocks need one. A vector of 64-bit values per block would cost 8 bytes × 16,384 blocks per GiB, for nothing.

---

## Part 2: Uploads must skip GPU-written blocks

In `DirtyBlocks`, a block with `B_GPU` is newer **in the mirror**. Copying title RAM over it would destroy the GPU's result (problem 2). Skip it, both in the write-watch loop and in the marked list:

```cpp
      if (!(r.block[b] & (B_GPU | B_DIRTY))) blocks.push_back(b);   // write-watch part
  // ...
  for (uint32_t b : r.marked) {
    r.block[b] &= ~B_DIRTY;
    if (!(r.block[b] & B_GPU)) blocks.push_back(b);                  // marked part
  }
```

This also keeps lab 06's rule 1 intact: `Refresh`'s `memcpy` (lab 09) never reads a `B_GPU` block, whose pages are no-access and would fault inside a region lock.

Can a `B_GPU` block have a write-watch record? Only from our own copy-down, and Part 3 clears that. A title write would fault first, and the fault copies the block down before the write happens.

---

## Part 3: `CopyDown`: mirror → title memory

```cpp
// Gpu.h
// [first, last] of `r` from the mirror into title memory, once the
// submissions that wrote them have finished. Region locked by the caller.
void CopyDown(Memory::Region &r, uint32_t first, uint32_t last);
```

It needs a **readback** buffer (lab 07: system RAM the CPU reads fast) and its own recorder. Make them in `Init`:

```cpp
constexpr UINT64 READBACK = 64ull << 20;
static SRWLOCK g_readLock = SRWLOCK_INIT;   // the readback buffer and its recorder
static ID3D12Resource *g_readback;
static uint8_t *g_readbackCpu;
static Recorder g_down;

// in Init:
    g_readback = MakeBuffer(D3D12_HEAP_TYPE_READBACK, READBACK, D3D12_RESOURCE_STATE_COPY_DEST);
    g_readback->Map(0, nullptr, (void **)&g_readbackCpu);
    g_down = MakeRecorder();
```

```cpp
void CopyDown(Memory::Region &r, uint32_t first, uint32_t last) {
  auto &m = *(Mirror *)r.mirror;
  // 1. The GPU must have finished writing them.
  uint64_t need = 0;
  for (uint32_t b = first; b <= last; b++)
    if (r.block[b] & Memory::B_GPU) need = std::max(need, r.fence[b]);
  WaitFence(need);
  AcquireSRWLockExclusive(&g_readLock);
  constexpr uint32_t PER = uint32_t(READBACK / TILE);   // blocks per readback batch
  for (uint32_t c = first; c <= last; c += PER) {
    uint32_t e = std::min(last, c + PER - 1);
    // 2. Copy them mirror -> readback, and wait.
    g_down.alloc->Reset();   // safe: we waited for its last use below, every time
    g_down.list->Reset(g_down.alloc, nullptr);
    for (uint32_t b = c; b <= e; b++)
      if (r.block[b] & Memory::B_GPU)
        g_down.list->CopyBufferRegion(g_readback, UINT64(b - c) * TILE, m.buffer, UINT64(b) * TILE,
                                      std::min<UINT64>(TILE, r.size - UINT64(b) * TILE));
    g_down.list->Close();
    ID3D12CommandList *l = g_down.list;
    WaitFence(Run(&l, 1));
    // 3. Into title memory.
    for (uint32_t b = c; b <= e; b++) {
      if (!(r.block[b] & Memory::B_GPU)) continue;
      uint8_t *at = r.base + UINT64(b) * TILE;
      UINT64 bytes = std::min<UINT64>(TILE, r.size - UINT64(b) * TILE);
      DWORD old;
      VirtualProtect(at, bytes, PAGE_READWRITE, &old);   // it was no-access
      memcpy(at, g_readbackCpu + UINT64(b - c) * TILE, bytes);
      if (r.watched) ResetWriteWatch(at, bytes);         // our copy isn't a CPU write
      r.block[b] &= ~Memory::B_GPU;
      r.fence.erase(b);
      stats.downBytes += bytes;
    }
    Memory::Apply(r, c, e);   // whatever the blocks want now
  }
  ReleaseSRWLockExclusive(&g_readLock);
}
```

### Step by step

- **Wait for the writer.** A block's fence says which submission wrote it. Copying before that finishes would read the mirror *before* the GPU's write.
- **The readback copy is a GPU command** like any other: record, `Run`, wait. The wait is synchronous because the CPU is, by definition, waiting for these bytes right now.
- **`VirtualProtect` to read/write, temporarily:** the block is no-access (`B_GPU`) and our `memcpy` must write it. Then `Apply` sets whatever the flags want: read/write normally, read-only if the region is trapped.
- **`ResetWriteWatch` on exactly that block:** our `memcpy` is a write, and write watch would report it, so the next `Execute` would copy these bytes straight back up. That's harmless but wasteful. Resetting the record is correct because the block was no-access, so **no one else could have written it** since the GPU did. Reset only the block, never a wider range: a neighbouring block might hold a real CPU write that hasn't been uploaded yet.
- **In batches of 64 MiB**, the readback buffer's size.

### Called from inside a fault

`CopyDown` runs inside lab 06's handler (Part 4), so check it against the rules:
- **Rule 1 (never fault on managed memory with a region lock held):** it touches title memory only after making it read/write itself.
- **Locks:** region (held by the caller) → `g_readLock` → `g_signalLock` (inside `Run`). That's consistent with lab 09's order. And `WaitFence` waits for work **already submitted** (Part 1, detail 1), so it can't wait for something stuck behind a lock this thread holds.
- **Allocation:** none on the normal path.

---

## Part 4: The trap: the CPU touches a GPU-written block

Add the `B_GPU` case at the top of `TouchBlock` (lab 06):

```cpp
constexpr uint32_t kDownRun = 16;   // a trap copies down up to 1 MiB of neighbouring results

static void TouchBlock(Region &r, uint32_t b, bool write) {
  uint8_t &s = r.block[b];
  if (s & B_GPU) {
    // The run of GPU-written blocks around b, up to kDownRun: reads are
    // mostly sequential, and one copy is far cheaper than a trap per block.
    uint32_t first = b, last = b;
    while (first > 0 && b - first < kDownRun / 2 && (r.block[first - 1] & B_GPU)) first--;
    while (last + 1 < r.Blocks() && last - first + 1 < kDownRun && (r.block[last + 1] & B_GPU)) last++;
    Gpu::CopyDown(r, first, last);
    for (uint32_t x = first; x <= last; x++) r.block[x] |= B_READS;
    stats.gpuTraps++;
  }
  // ... lab 06's trapped case, then Apply(r, b, b) ...
}
```

- **Why a run?** A title reading back a 4 MiB result reads it front to back. Block by block, that's 64 traps, 64 GPU round trips and 64 waits. With runs of 16, it's 4. Why not the whole range? Because it might be a 100 MB render target of which the CPU reads one pixel. 1 MiB is a middle ground; the `gpuTraps` and `downBytes` counters tell you if it's wrong for this title.
- **`B_READS`:** "the CPU has read GPU results here". Part 5 uses it to copy these blocks *before* the CPU asks next time.
- **Read or write, same treatment.** A CPU *write* to a `B_GPU` block also needs the GPU's bytes first: the write may change only part of the block, and the rest must be the GPU's data, not stale RAM.

---

## Part 5: At fences: copy down what the CPU will read anyway

A trap costs ~2 µs plus a GPU round trip, and the round trip is the expensive part: submitting a copy and waiting for it. If the title is about to wait for a submission and *always* reads part of what it wrote, we can copy those parts down as part of the wait the title is already doing. The D3D12.X layer calls `Wait` when the title waits on a fence:

```cpp
// Gpu.h
// Until submission `value` has finished on the GPU; then the ranges it
// wrote that the CPU is known to read are copied down.
void Wait(uint64_t value);

// Gpu.cpp
void Wait(uint64_t value) {
  WaitFence(value);
  std::vector<Write> done;
  AcquireSRWLockExclusive(&g_writesLock);
  while (!g_inflight.empty() && g_inflight.front().fence <= value) {
    done.push_back(g_inflight.front());
    g_inflight.pop_front();
  }
  ReleaseSRWLockExclusive(&g_writesLock);
  for (Write &w : done) {
    Memory::Region &r = *w.r;
    AcquireSRWLockExclusive(&r.lock);
    if (r.released) {   // freed since it was written: nothing to copy into
      ReleaseSRWLockExclusive(&r.lock);
      continue;
    }
    for (uint32_t b = w.first; b <= w.last;) {
      auto wanted = [&](uint32_t x) {
        uint8_t s = r.block[x];
        return (s & Memory::B_GPU) && (s & Memory::B_READS) && r.fence[x] <= value;
      };
      if (!wanted(b)) {
        b++;
        continue;
      }
      uint32_t e = b;
      while (e + 1 <= w.last && wanted(e + 1)) e++;
      Gpu::CopyDown(r, b, e);   // in runs
      b = e + 1;
    }
    ReleaseSRWLockExclusive(&r.lock);
  }
}
```

**Released regions:** a write in `g_inflight` can outlive its region. The title may free the memory while the GPU is still writing it. `CopyDown` would then `VirtualProtect` and `memcpy` into freed memory, so `Wait` skips released regions, as `Execute` does (lab 09). The check is under the region's lock, and `Remove` sets `released` under that lock *before* the memory is freed, so either we see the flag or the memory is still there until we unlock.

The design doc says "known to read" could start as *every* range, to be safe. We can start from *none* instead, because the trap makes it safe: a range we don't copy at the fence still comes back correctly at the first touch. `B_READS` only makes it faster. It's learned, block by block, from real touches.

> **Exercise 5.1:** the title waits for submission 10, then 12. Submission 11 wrote a `B_READS` block. When is it copied down, and by whom?

---

## Part 6: When the kernel or our code needs the bytes

Lab 06 warned: **the kernel doesn't raise exceptions for its own accesses.** `ReadFile` into a no-access buffer fails with `ERROR_NOACCESS`; our handler never runs. The title reads files into buffers constantly, and some of those buffers could be GPU memory.

So, one more function: **prepare a range** the way a touch would, explicitly:

```cpp
// Memory.h
// The CPU (the title, or a host API on its behalf) is about to touch
// [a, a + bytes): GPU results there are copied down, traps lifted. Locks
// the region itself; any address.
void Touch(const void *a, size_t bytes, bool write);

// Memory.cpp
void Touch(const void *a, size_t bytes, bool write) {
  auto *p = (const uint8_t *)a, *end = p + bytes;
  while (p < end) {
    Region *r = Find(p);
    if (!r) {   // not ours: skip to the next 64 KiB boundary and look again
      p += BLOCK - ((uintptr_t)p & (BLOCK - 1));
      continue;
    }
    const uint8_t *stop = std::min<const uint8_t *>(end, r->base + r->size);
    AcquireSRWLockExclusive(&r->lock);
    uint32_t last = r->BlockOf(stop - 1);
    for (uint32_t b = r->BlockOf(p); b <= last; b++) {
      uint8_t s = r->block[b];
      if ((s & (B_GPU | B_PROBE)) || (write && ((s & B_RO) || r->trapped))) TouchBlock(*r, b, write);
    }
    ReleaseSRWLockExclusive(&r->lock);
    p = stop;
  }
}
```

And wrap the file functions the title imports:

```cpp
static BOOL WINAPI TitleReadFile(HANDLE h, void *buffer, DWORD n, DWORD *read, OVERLAPPED *o) {
  Memory::Touch(buffer, n, true);    // the kernel will write it
  return ReadFile(h, buffer, n, read, o);
}
static BOOL WINAPI TitleWriteFile(HANDLE h, const void *buffer, DWORD n, DWORD *written, OVERLAPPED *o) {
  Memory::Touch(buffer, n, false);   // the kernel will read it
  return WriteFile(h, buffer, n, written, o);
}
```

Put them in a new `src/HLE/Files.cpp`, inside `namespace HLE { namespace Files {` like every file in `src/HLE`, with a table of their own and its count:

```cpp
extern const HleExport filesExports[] = {
    {"kernel32.dll",                    "ReadFile",  (void *)&TitleReadFile},
    {"kernel32.dll",                    "WriteFile", (void *)&TitleWriteFile},
    {"api-ms-win-core-file-l1-1-0.dll", "ReadFile",  (void *)&TitleReadFile},   // the name the title imports them by
    {"api-ms-win-core-file-l1-1-0.dll", "WriteFile", (void *)&TitleWriteFile},
};
extern const size_t filesExportsCount = sizeof(filesExports) / sizeof(filesExports[0]);
```

Register it in `Hle.cpp` as lab 2 did for xmem, inside `namespace HLE`:

```cpp
namespace Files { extern const HleExport filesExports[]; extern const size_t filesExportsCount; }
// ... and one more line in modules[]:
    {Files::filesExports, Files::filesExportsCount},
```

Add `Files.cpp` to **both** projects. `Hle.cpp` names `filesExports` and `filesExportsCount`, so a project that doesn't compile `Files.cpp`, or a `Files.cpp` without the count, fails to link with `unresolved external symbol HLE::Files::...`. And check that both `WriteFile` rows point at `TitleWriteFile`: pointing one at `TitleReadFile` by a copy-paste slip compiles fine, and turns the title's writes into reads. Part 7's `WriteFileFromGpuWrittenMemory` catches it.

- **`Touch` only calls `TouchBlock` where something needs doing**, so for ordinary memory it costs one `Find` per region it crosses.
- **The `B_PROBE` and `B_RO` conditions** are for labs 11 and 12; they're harmless now.
- **Other APIs:** any Windows function that reads or writes title memory in the kernel has the same issue: overlapped I/O, `WSARecv`, `CryptGenRandom` and others. Add a wrapper when a title run shows such a call failing with `ERROR_NOACCESS` (998). Log it in the wrappers you add, so you see it.

---

## Part 7: Prove it

A helper that has the GPU copy one title range to another, the way a title's copy command would, using `Locate`, `Wrote`, `Execute`:

```cpp
static uint64_t GpuCopy(void *dst, const void *src, size_t bytes) {
  static ID3D12CommandAllocator *alloc;
  static ID3D12GraphicsCommandList *list;
  if (!alloc) {
    Gpu::device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&alloc));
    Gpu::device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, alloc, nullptr, IID_PPV_ARGS(&list));
    list->Close();
  }
  alloc->Reset();   // free: the previous call waited for its submission
  list->Reset(alloc, nullptr);
  Gpu::ListReset(list);
  ID3D12Resource *s, *d;
  uint64_t so, dof;
  Gpu::Locate(src, bytes, &s, &so);
  Gpu::Locate(dst, bytes, &d, &dof);
  list->CopyBufferRegion(d, dof, s, so, bytes);
  Gpu::Wrote(list, dst, bytes);
  list->Close();
  ID3D12CommandList *l = list;
  uint64_t v = Gpu::Execute(&l, 1);
  while (Gpu::Completed() < v) SwitchToThread();   // the allocator must be free next time;
  return v;                                         // the copy-down is still the trap's job
}
```

(Waiting with `Completed()` in a loop, rather than `Wait`, keeps the test honest: `Wait` would copy down `B_READS` blocks, and some tests check that the *trap* does it.)

Each test frees its regions at the end. A region left mirrored is refreshed by every later `Execute`, so it would show up in other tests' upload counts (lab 09's "Prove it" explains how). A small helper:

```cpp
// Unlists and frees a region a test made (lab 09: Execute then skips and drops it).
static void Release(void *p) {
  Memory::Remove(p);
  VirtualFree(p, 0, MEM_RELEASE);
}
```

```cpp
  TEST_METHOD(GpuWritesComeBackOnFirstTouch) {
    InstallOnce();
    Gpu::Init();
    Memory::Region *a = Watched(1 << 20), *b = Watched(1 << 20);
    memset(a->base, 0x5A, 256 * 1024);
    uint64_t traps = Memory::stats.gpuTraps;
    GpuCopy(b->base, a->base, 256 * 1024);
    Assert::IsTrue((b->block[0] & Memory::B_GPU) != 0, L"marked newer on the GPU");
    Assert::AreEqual(0x5A, int(((volatile uint8_t *)b->base)[1000]), L"read through the trap");
    Assert::AreEqual(traps + 1, uint64_t(Memory::stats.gpuTraps), L"one trap for the run");
    Assert::AreEqual(0x5A, int(b->base[256 * 1024 - 1]), L"its neighbours came with it");
    Release(a->base);
    Release(b->base);
  }

  TEST_METHOD(KnownReadRangesComeBackAtTheFence) {
    InstallOnce();
    Gpu::Init();
    Memory::Region *a = Watched(1 << 20), *b = Watched(1 << 20);
    memset(a->base, 1, 64 * 1024);
    GpuCopy(b->base, a->base, 64 * 1024);
    Assert::AreEqual(1, int(((volatile uint8_t *)b->base)[0]));   // a trap: now B_READS
    memset(a->base, 2, 64 * 1024);
    uint64_t v = GpuCopy(b->base, a->base, 64 * 1024);
    uint64_t traps = Memory::stats.gpuTraps;
    Gpu::Wait(v);
    Assert::IsTrue((b->block[0] & Memory::B_GPU) == 0, L"copied at the fence");
    Assert::AreEqual(2, int(((volatile uint8_t *)b->base)[0]));
    Assert::AreEqual(traps, uint64_t(Memory::stats.gpuTraps), L"no trap needed");
    Release(a->base);
    Release(b->base);
  }

  TEST_METHOD(UploadsSkipBlocksTheGpuWrote) {
    InstallOnce();
    Gpu::Init();
    Memory::Region *a = Watched(1 << 20), *b = Watched(1 << 20);
    memset(a->base, 7, 64 * 1024);
    GpuCopy(b->base, a->base, 64 * 1024);
    uint64_t up = Memory::stats.uploadBlocks;
    Gpu::Execute(nullptr, 0);
    Assert::AreEqual(up, uint64_t(Memory::stats.uploadBlocks), L"b's block wasn't overwritten with stale RAM");
    Assert::AreEqual(7, int(((volatile uint8_t *)b->base)[5]));
    Release(a->base);
    Release(b->base);
  }

  TEST_METHOD(ReadFileIntoGpuWrittenMemory) {
    InstallOnce();
    Gpu::Init();
    Memory::Region *a = Watched(1 << 20), *b = Watched(1 << 20);
    GpuCopy(b->base, a->base, 64 * 1024);   // b's block 0: no access
    wchar_t path[MAX_PATH];
    GetTempPathW(MAX_PATH, path);
    wcscat_s(path, L"wolfhound_lab10.bin");
    HANDLE f = CreateFileW(path, GENERIC_READ | GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, 0, nullptr);
    DWORD n;
    WriteFile(f, "hello", 5, &n, nullptr);
    SetFilePointer(f, 0, nullptr, FILE_BEGIN);
    using ReadFn = BOOL(WINAPI *)(HANDLE, void *, DWORD, DWORD *, OVERLAPPED *);
    auto read = (ReadFn)HleFind("api-ms-win-core-file-l1-1-0.dll", "ReadFile");
    BOOL ok = read(f, b->base, 5, &n, nullptr);
    DWORD error = GetLastError();
    CloseHandle(f);
    DeleteFileW(path);
    Assert::IsTrue(ok != FALSE, (L"the buffer was prepared, error " + std::to_wstring(error)).c_str());
    Assert::AreEqual(0, memcmp(b->base, "hello", 5));
    Release(a->base);
    Release(b->base);
  }

  // The other direction: WriteFile from GPU-written memory must write the
  // GPU's bytes, not stale RAM.
  TEST_METHOD(WriteFileFromGpuWrittenMemory) {
    InstallOnce();
    Gpu::Init();
    Memory::Region *a = Watched(1 << 20), *b = Watched(1 << 20);
    memcpy(a->base, "world", 5);
    GpuCopy(b->base, a->base, 64 * 1024);   // b's block 0: no access, "world" in the mirror
    wchar_t path[MAX_PATH];
    GetTempPathW(MAX_PATH, path);
    wcscat_s(path, L"wolfhound_lab10w.bin");
    HANDLE f = CreateFileW(path, GENERIC_READ | GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, 0, nullptr);
    using WriteFn = BOOL(WINAPI *)(HANDLE, const void *, DWORD, DWORD *, OVERLAPPED *);
    auto write = (WriteFn)HleFind("api-ms-win-core-file-l1-1-0.dll", "WriteFile");
    DWORD n;
    BOOL ok = write(f, b->base, 5, &n, nullptr);
    char back[5] = {};
    SetFilePointer(f, 0, nullptr, FILE_BEGIN);
    ReadFile(f, back, 5, &n, nullptr);
    CloseHandle(f);
    DeleteFileW(path);
    Assert::IsTrue(ok != FALSE, L"the buffer was prepared");
    Assert::AreEqual(0, memcmp(back, "world", 5), L"the GPU's bytes were written");
    Release(a->base);
    Release(b->base);
  }
```

**Do the "fails without the change" check for this lab.** Comment out the `Memory::Touch` line in `TitleReadFile` and run `ReadFileIntoGpuWrittenMemory`: `ReadFile` returns `FALSE`, and `GetLastError()` gives 998. That's the failure a title would have hit, with nothing in any log.

---

## Done when

- [ ] writes are recorded per list, applied in `Execute` after `Run`, and kept until `ListReset`;
- [ ] uploads skip `B_GPU` blocks;
- [ ] `CopyDown` works in batches, resets write watch per block, and re-applies protection;
- [ ] the trap copies down runs, and `Wait` copies down `B_READS` blocks;
- [ ] `Touch` exists, and `ReadFile`/`WriteFile` use it;
- [ ] `Lab10` tests pass (five), and you've seen `ReadFileIntoGpuWrittenMemory` fail without `Touch`.

---

## Answers

<details>
<summary>Exercise 5.1</summary>

`Wait(10)` pops submissions up to 10 only; submission 11's write stays in `g_inflight`. `Wait(12)` waits for 12, which means 11 has finished too (one queue, in order), and pops both 11's and 12's writes. The `B_READS` block from 11 is copied down inside `Wait(12)`, by the thread that called it. If the CPU touched that block *between* the two waits, the trap copies it down first (waiting for fence 11 itself), and `Wait(12)` finds it no longer `B_GPU` and skips it.
</details>
