# Lab 09: uploads, the ring and fences

**Goal:** `Gpu::Execute`, the function the D3D12.X layer calls instead of `ExecuteCommandLists`. Before the title's command lists run, it copies every dirty block of every mirrored region into the mirror. It uses a ring of upload memory that's reused only when the GPU is finished with it, and command allocators recycled by fence.

**Time:** about one day.

**You'll touch:** `Gpu.h`, `Gpu.cpp`, `Memory.cpp` (a small change), `MemoryTests.cpp`.

**Before you start:** labs 05–08 are done. Re-read lab 07's Part 1 (allocators) and Part 2 (fences); this lab is those two rules applied carefully.

---

## Part 0: What `Execute` has to do

The title's work for one submission comes as command lists. By the time they're submitted, `Translate` (lab 08) has been called for every address they use, so every region they touch has a mirror. Then:

```
Execute(title's lists):
  1. for each region with a mirror (lab 08's g_mirrored):
       find its dirty blocks (lab 05 + lab 08's marks)
       for each dirty block with a mapped tile:
         memcpy the title's 64 KiB into upload memory
         record "copy upload memory → mirror at the block's offset"
       count a pass (lab 06: quiet regions get trapped)
  2. submit the copies                     ─┐ in this order on one queue:
  3. submit the title's lists              ─┘ the copies finish first
  4. signal the fence; return the value
```

### Why go through upload memory?

The GPU's copy engine can only read **GPU resources**. Title memory is ordinary process memory, and the GPU can't see it. There *is* a way to wrap existing process memory as a GPU heap (`OpenExistingHeapFromAddress`), but it costs 28 ms per 256 MiB and pins the pages, and NVictory found that title memory's holes make it unusable anyway (§2.2.1). So: CPU `memcpy` into an upload buffer at ~10 GB/s, then a GPU copy over PCIe at ~13 GB/s. NVictory's real figure is about 17 MB of uploads a frame, about 1.3 ms of bus time. That's fine.

---

## Part 1: The ring

Upload memory is one big **upload-heap buffer**, 256 MiB, mapped once. We hand out space in it in order, like a tape:

```
ring:   [ used by submission 41 ][ used by 42 ][ 43 (being recorded) → at       free ...  ]
                                                                    ^ g_ringAt
when `at` reaches the end, it wraps to the start, where submission 41's staging was.
```

**The danger:** at the wrap, the start of the ring holds submission 41's staging bytes. If the GPU **hasn't executed** 41's copies yet, overwriting them corrupts what 41 copies into the mirror. Silently: no error, just wrong bytes in some texture.

**The fix:** remember, for each part of the ring, the fence value of the last submission that used it, and **wait for it** before reuse. Doing that per byte is absurd, so the ring is split into **segments** of 16 MiB:

```cpp
constexpr UINT64 RING = 256ull << 20;
constexpr UINT64 SEG = 16ull << 20;
constexpr UINT SEGS = UINT(RING / SEG);   // 16
constexpr uint64_t PENDING = ~0ull;       // "used by the list being recorded right now"

static ID3D12Resource *g_ring;
static uint8_t *g_ringCpu;                // mapped once
static UINT64 g_ringAt;                   // the next free byte
static uint64_t g_segFence[SEGS];         // per segment: the fence value of its last user (0: never used)
static std::vector<UINT> g_upSegs;        // segments the open upload list uses
```

### `RingAlloc`, step by step

```cpp
// Ring space for one block. Holds g_executeLock (Part 4).
static UINT64 RingAlloc(UINT64 bytes) {
  // 1. A block never straddles two segments: skip to the next one if it won't fit.
  if (g_ringAt % SEG + bytes > SEG) g_ringAt = (g_ringAt / SEG + 1) % SEGS * SEG;
  UINT seg = UINT(g_ringAt / SEG);
  // 2. Entering a segment the OPEN list already uses: we've gone all the way
  //    round within one submission. Submit what we have so far, so the
  //    segment gets a real fence value we can wait for.
  if (g_segFence[seg] == PENDING && g_ringAt % SEG == 0) {
    FlushUploads();
    stats.ringStalls++;
  }
  // 3. First use of this segment by the open list: wait until its last user
  //    has finished on the GPU, then claim it.
  if (g_segFence[seg] != PENDING) {
    WaitFence(g_segFence[seg]);   // 0 (never used) returns at once
    g_segFence[seg] = PENDING;
    g_upSegs.push_back(seg);
  }
  UINT64 at = g_ringAt;
  g_ringAt += bytes;
  // 4. The end of the ring is its start. Without this, a block that ends
  //    exactly at RING leaves g_ringAt == RING: step 1 sees offset 0 in a
  //    segment ("it fits"), and the next block gets segment 16, past the end
  //    of g_segFence.
  if (g_ringAt == RING) g_ringAt = 0;
  return at;
}
```

- **Step 1** keeps each block in one segment, so one segment's fence covers it entirely. Blocks are 64 KiB and segments 16 MiB, so the waste is at most 64 KiB per wrap.
- **Step 2** is the rare case: one submission uploads more than 256 MiB (a level load, say). The open list can't wait for its *own* fence, because it hasn't been submitted, so we submit it early (`FlushUploads`) and carry on with a new list. Order is still right: the flushed copies run before everything submitted after them.
- **Step 3** is the normal case. Usually the segment's last user finished long ago, and `WaitFence` returns without a system call. When it doesn't, we wait: correct, merely slow, and counted in `waitMicros` (lab 12).
- **`PENDING` is a marker, not a fence value:** "the list I'm recording uses this; it gets its real value when submitted".
- **Step 4** matters because blocks are exactly 64 KiB, so the ring often fills *exactly*. Step 1 only wraps when a block doesn't fit, and at `RING` it "fits" (offset 0). Then `g_segFence[16]` is read out of bounds; whatever is there becomes a fence value to wait for, usually one the GPU never reaches, and the thread hangs. After step 4, the next block lands at the start of segment 0, which the open list may already use: that's step 2's case, as it should be.

> **Exercise 1.1:** why does step 2 check `g_ringAt % SEG == 0`? What would go wrong without it?

---

## Part 2: Upload lists and their allocators

The copy commands go into an **upload list**. Its allocator can be reset only after the GPU has run the last list recorded with it (lab 07). Rather than wait, keep **four** allocator-and-list pairs, each remembering the fence value of its last use, and take the next in turn:

```cpp
struct Recorder {
  ID3D12CommandAllocator *alloc;
  ID3D12GraphicsCommandList *list;
  uint64_t fence;   // the submission that last used it (0: never)
};
static Recorder MakeRecorder() {
  Recorder r{};
  device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&r.alloc));
  device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, r.alloc, nullptr, IID_PPV_ARGS(&r.list));
  r.list->Close();   // created open; closed so the first Reset is like every other
  return r;
}

static Recorder g_up[4];
static UINT g_upAt;
static ID3D12GraphicsCommandList *g_upList;   // the open upload list, or null

// The open upload list, opening the next recorder if none is open.
static ID3D12GraphicsCommandList *UpList() {
  if (g_upList) return g_upList;
  Recorder &rc = g_up[g_upAt];
  WaitFence(rc.fence);   // almost always long finished
  rc.alloc->Reset();
  rc.list->Reset(rc.alloc, nullptr);
  return g_upList = rc.list;
}

// Submits the open upload list (if any) in its own ExecuteCommandLists,
// and gives its segments their real fence value.
static void FlushUploads() {
  if (!g_upList) return;
  g_upList->Close();
  ID3D12CommandList *l = g_upList;
  uint64_t v = Run(&l, 1);
  g_up[g_upAt].fence = v;
  g_upAt = (g_upAt + 1) % 4;
  for (UINT s : g_upSegs) g_segFence[s] = v;
  g_upSegs.clear();
  g_upList = nullptr;
}
```

Create the ring and the four recorders in `Init`:

```cpp
    g_ring = MakeBuffer(D3D12_HEAP_TYPE_UPLOAD, RING, D3D12_RESOURCE_STATE_GENERIC_READ);
    g_ring->Map(0, nullptr, (void **)&g_ringCpu);
    for (Recorder &r : g_up) r = MakeRecorder();
```

**Why four?** One would wait for the previous submission's uploads every time, which stalls whenever the GPU is a frame behind. Four lets us be up to three submissions ahead, which is plenty: the title itself waits for the GPU long before that.

**Why its own `ExecuteCommandLists`?** Lab 07's state decay. Mirrors are buffers in `COMMON`. Inside the upload list they're implicitly promoted to `COPY_DEST`, and at the end of *that* `ExecuteCommandLists` they decay back to `COMMON`, ready for the title's lists to read as anything they like. Put the copies in the same call as the title's lists, and the mirror would still be `COPY_DEST` when a shader wants to read it.

---

## Part 3: `Refresh`: one region's dirty blocks

```cpp
// Copies `r`'s dirty blocks up. Holds r.lock and g_executeLock.
static void Refresh(Memory::Region &r) {
  static std::vector<uint32_t> blocks;   // reused (only one Execute at a time: g_executeLock)
  blocks.clear();
  Memory::DirtyBlocks(r, blocks);
  auto &m = *(Mirror *)r.mirror;
  for (uint32_t b : blocks) {
    if (!m.mapped[b]) continue;   // never used by the GPU: its first use marks it (lab 08)
    UINT64 bytes = std::min<UINT64>(TILE, r.size - UINT64(b) * TILE);
    UINT64 at = RingAlloc(TILE);
    memcpy(g_ringCpu + at, r.base + UINT64(b) * TILE, bytes);
    UpList()->CopyBufferRegion(m.buffer, UINT64(b) * TILE, g_ring, at, bytes);
    stats.uploadBytes += bytes;
    stats.uploadBlocks++;
  }
  Memory::Passed(r, !blocks.empty());
}
```

- **`memcpy` from title memory, under the region's lock:** remember lab 06's rule 1. If this `memcpy` touches a page our handler manages, the handler tries to take `r.lock`, which this thread already holds, and the thread deadlocks itself. Today that can't happen: a trapped region is read-only, and reading is allowed. Labs 10 and 12 add **no-access** blocks, and each one adds a line here to avoid reading them. Watch for it.
- **Skipping unmapped tiles is safe** *because* of lab 08's marks. The write watch record is used up here, but when the tile is first mapped, the whole block is marked and uploaded.
- **The last block** of a region whose size isn't a multiple of 64 KiB is shorter; `bytes` copies only what exists.
- **Many small copies are fine:** the reference PC measured 4,096 separate 64 KiB copies with no per-copy penalty (§2.1).

---

## Part 4: `Execute`

```cpp
static SRWLOCK g_executeLock = SRWLOCK_INIT;   // one Execute at a time: the ring and upload lists

uint64_t Execute(ID3D12CommandList *const *lists, UINT n) {
  AcquireSRWLockExclusive(&g_executeLock);
  // A copy of the mirrored regions, taken and released before any region
  // lock (lab 08's lock order).
  static std::vector<Memory::Region *> regions;
  AcquireSRWLockShared(&g_mirroredLock);
  regions = g_mirrored;
  ReleaseSRWLockShared(&g_mirroredLock);
  for (Memory::Region *r : regions) {
    AcquireSRWLockExclusive(&r->lock);
    if (!r->released) Refresh(*r);
    ReleaseSRWLockExclusive(&r->lock);
  }
  FlushUploads();               // the copies, in their own ExecuteCommandLists
  uint64_t v = Run(lists, n);   // then the title's work
  ReleaseSRWLockExclusive(&g_executeLock);
  stats.submissions++;
  return v;
}
```

### Regions the title has freed

Lab 04's `Remove` unlists a region but never frees it, and `g_mirrored` still points at it. Its memory is gone, so `Refresh` must never touch it again. Give `Region` a `bool released = false;`, set it in `Remove` under the region's lock, and skip released regions here. (Dropping them from `g_mirrored` is a small exercise: do it in `Execute`, under `g_mirroredLock`, *after* the refresh loop.)

```cpp
// Memory::Remove, after unlisting:
  if (r) {
    AcquireSRWLockExclusive(&r->lock);
    r->released = true;
    ReleaseSRWLockExclusive(&r->lock);
  }
```

### The locks, all together

Four locks now exist. Deadlock-freedom comes from a **fixed order**: every thread takes them in the same order, so no two threads can each hold one the other wants.

```
g_executeLock  →  a region's lock  →  g_tileLock, g_mirroredLock, g_signalLock
```

- `Execute` copies `g_mirrored` and **releases** `g_mirroredLock` before taking region locks (lab 08's rule).
- `Translate` and `MirrorOf` hold a region lock, then `g_tileLock` or `g_mirroredLock`. That's consistent with the order.
- The fault handler (lab 06) takes only a region lock. Lab 10 extends it to region → `g_signalLock`, which is also consistent.

Write this order as a comment at the top of `Gpu.cpp`. When you add a lock later, decide its place in the order first.

> **Exercise 4.1:** a region was mirrored long ago, has been quiet, and is trapped. What does `Execute` spend on it per submission? And what happens, step by step, when the title writes to it and then submits a list that reads it?

---

## Part 5: Prove it

A helper that reads mirror bytes back, for checking:

```cpp
// The `n` bytes of the mirror at title address `a`, read back through the GPU.
static std::vector<uint8_t> ReadMirror(const void *a, size_t n) {
  ID3D12Resource *mirror;
  uint64_t off;
  Gpu::Locate(a, n, &mirror, &off);
  // ... lab 07: a READBACK buffer of n bytes, a list copying (mirror, off) to it,
  // Gpu::Run, Gpu::WaitFence, copy the mapped bytes into a vector ...
}

  TEST_METHOD(CpuWritesArriveInTheMirror) {
    InstallOnce();
    Gpu::Init();
    Memory::Region *r = Watched(1 << 20);
    memset(r->base, 0, 1 << 20);     // first touch of every page (see below)
    memset(r->base, 0x5A, 200000);   // written before the GPU ever saw it
    Gpu::Translate(r->base, 1 << 20);
    Gpu::Execute(nullptr, 0);
    Assert::AreEqual(0x5A, int(ReadMirror(r->base + 199999, 1)[0]), L"fresh tiles were filled");
    Gpu::Execute(nullptr, 0);        // settle: other tests' regions may still have uploads due (below)
    r->base[70000] = 0x11;           // a later write
    Gpu::Translate(r->base, 1 << 20);
    uint64_t up = Memory::stats.uploadBlocks;
    Gpu::Execute(nullptr, 0);
    Assert::AreEqual(up + 1, uint64_t(Memory::stats.uploadBlocks), L"just the one block");
    Assert::AreEqual(0x11, int(ReadMirror(r->base + 70000, 1)[0]));
  }

  TEST_METHOD(TrappedRegionsWakeAndUpload) {
    InstallOnce();
    Gpu::Init();
    Memory::Region *c = Watched(1 << 20);
    for (uint32_t i = 0; i < Memory::kTrapAfter + 4 && !c->trapped; i++) {
      Gpu::Translate(c->base, 1 << 20);
      Gpu::Execute(nullptr, 0);
    }
    Assert::IsTrue(c->trapped);
    c->base[70000] = 9;   // faults once, un-traps
    Gpu::Translate(c->base, 1 << 20);
    Gpu::Execute(nullptr, 0);
    Assert::AreEqual(9, int(ReadMirror(c->base + 70000, 1)[0]));
  }

  TEST_METHOD(MoreThanTheRingInOneSubmission) {
    Gpu::Init();
    const size_t N = 320 << 20;   // more than the 256 MiB ring
    Memory::Region *r = Watched(N);
    for (size_t i = 0; i < N; i += Memory::BLOCK) r->base[i] = uint8_t(i >> 16);
    uint64_t stalls = Memory::stats.ringStalls;
    Gpu::Translate(r->base, N);
    Gpu::Execute(nullptr, 0);
    Assert::IsTrue(Memory::stats.ringStalls > stalls, L"the ring went round within one submission");
    for (size_t i = 0; i < N; i += 37 * Memory::BLOCK)
      Assert::AreEqual(int(uint8_t(i >> 16)), int(ReadMirror(r->base + i, 1)[0]));
  }
```

**Why the first `memset` of the whole region?** A committed page nobody has touched has no memory yet. Its first access, *even a read*, makes the kernel give it a zero-filled page, and write watch reports that page as written. Without the `memset`, the first `Execute`'s `memcpy` is the first read of blocks 3–15: write watch records them, and the second `Execute` uploads 14 blocks instead of 1. That's harmless in Wolfhound (each untouched block is uploaded one extra time, as zeros), but it breaks the test's "just the one block".

**Why the extra `Execute` before the write?** `uploadBlocks` counts every region's uploads, and `Execute` refreshes *every* mirrored region, including those of tests that ran before this one. A region with tiles mapped but never written (lab 08's tests, if they don't free theirs) has the same first-read effect: its blocks are uploaded by the first `Execute` and again by the second. One `Execute` with nothing written settles them, so the counted one sees only this test's write. Tests that leave regions mirrored should free them (`Memory::Remove`, then `VirtualFree`); `Execute` then skips and drops them.

`MoreThanTheRingInOneSubmission` is the one that proves Part 1. It uploads 320 MiB in one submission, so it also fills the ring exactly, which is step 4's case: without step 4 it hangs. Comment out step 2 of `RingAlloc` and run it: with luck it fails with wrong bytes, without luck it passes anyway. That's exactly why the step can't be left to luck.

---

## Done when

- [ ] the ring, its segments and the four recorders exist, made in `Init`;
- [ ] `Refresh` and `Execute` copy dirty blocks up before the title's lists, in their own `ExecuteCommandLists`;
- [ ] the lock order is written at the top of `Gpu.cpp`;
- [ ] `Lab09` tests pass;
- [ ] you can explain why a ring segment is never overwritten while the GPU still needs it.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

`PENDING` is also the state of the segment we're *currently filling*: after its first block, every later block in the same segment finds `g_segFence[seg] == PENDING`. That's normal, not a wrap-around. Only arriving at a segment's **start** while it's `PENDING` means we left it and came all the way back. Without the check, every second block would trigger a flush: thousands of tiny submissions, and the count of ring stalls would be meaningless.
</details>

<details>
<summary>Exercise 4.1</summary>

Per submission: one exclusive lock and unlock, `DirtyBlocks` returning at once (trapped: no `GetWriteWatch`, no marks), and `Passed` adding one to `passes`. That's well under a microsecond.

When the title writes:
1. The write faults (the region is read-only). The handler un-traps the region, making it writable, and the write runs again; write watch records it (lab 06).
2. The title records a list using the region: `Translate` takes the fast path, since the mirror and tiles exist.
3. `Execute` refreshes the region: no longer trapped, so `GetWriteWatch` finds the written page, and its block is copied into the ring, then into the mirror, in the upload list.
4. The upload list runs, then the title's list, in that order on the queue, so the list reads the new bytes.

Nothing in that chain depends on which thread recorded what, or when. That's what refreshing every mirrored region buys.
</details>
