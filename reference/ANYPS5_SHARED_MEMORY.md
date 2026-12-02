# How AnyPS5 handles CPU/GPU shared memory, and what NVictory can take from it

*Investigated 2026-12-01.*

**Source:** [boykopovar/AnyPS5](https://github.com/boykopovar/AnyPS5) at commit `483b81fb` (1 Dec 2026), a shallow clone read in a scratch folder.

**Method:** I read the design documentation (`docs/dev/ARCHITECTURE.md`, `docs/dev/debt/libSceAgcDriver.md`) and the interface comments of the memory code:
- `Execution/include/GuestMemory.hpp`
- `Graphics/include/GuestBufferMemory.hpp`, `Graphics/src/GuestBufferMemory.cpp` (design comments)
- `libc/include/GuestArena.hpp`, `libc/src/GuestWriteWatch.cpp`
- `BdaResources.hpp`

I didn't read all of the roughly 33,000 lines of implementation, and I didn't build or run AnyPS5. The figures quoted below are AnyPS5's own, measured on their hardware.

**Licence:** AnyPS5 is **GPL-2.0**. Take ideas, not code: nothing below should be copied into NVictory.

---

## 1. Summary

AnyPS5 has the same problem as NVictory: console code assumes one memory for the CPU and GPU, and a PC has two. Its answer isn't one trick but a layered design. The core rule is **never move or compare bytes without first asking a cheap tracker whether anything could have changed**, with the tracker's answers remembered between hardware ordering points.

The parts, in the order they matter for NVictory:

1. **Write tracking in 64 KiB blocks, stamped with generations.** A CPU write found by the OS write watch stamps its block with a new generation number. A snapshot is then current while `UnchangedSince(range, generation)` holds, which is a check over block stamps with no `GetWriteWatch` call.
2. **The collect memo ("collect epochs").** Within one epoch, between two hardware ordering points, each range is walked by the write watch **at most once**. Later askers in the same epoch get the remembered answer. This targets the cost NVictory measured directly: the same 90 MB range asked six times a frame.
3. **Proofs.** A resource proven current keeps the proof until something global breaks proofs: a CPU write, a write-back or a recorded GPU write. That skips per-draw revalidation entirely.
4. **GPU results stay on the GPU until someone reads them.** Storage-image results are written back to guest memory only when the driver reads the range (a flush hook on every read path), at a label or idle point, or on the title's first touch of the pages (read traps). NVictory's run 296 found 82% of landed pages untouched for 2 s, which is the waste this avoids.
5. **Diff-based write-back.** Only bytes the GPU changed are stored, compared in 256-byte blocks. A variant keeps any CPU store made meanwhile.
6. **Host imports, with exceptions.** `VK_EXT_external_memory_host` lets the GPU read guest memory in place. AnyPS5 measured that **NVIDIA's Windows driver reads such memory far slower** than its own buffers, so on NVIDIA it copies vertex and index data after all. The exceptions are small ranges, or ranges read only a few times.
7. **Mirrors and device-local staging** for memory that can't be imported, or that the GPU writes heavily: persistent GPU copies refreshed per 64 KiB block that differs.

Points 1–5 don't move graphics data between RAM and VRAM. They change **when** and **how often** NVictory checks and copies, so they fit the current rule against placement changes. Point 6 is a placement change and would need your go-ahead first. AnyPS5's own measurements suggest it would *lose* on an RTX 3060 for most draw data anyway.

---

## 2. The shape of AnyPS5's memory system

```
 guest (title) code ──writes──► guest arena (one reserved range, MEM_WRITE_WATCH on Windows)
                                     │
            ┌────────────────────────┼──────────────────────────────┐
            │ write tracker          │ GPU access paths             │ GPU results
            │ (GuestMemory)          │ (GuestBufferMemory)          │ (Texture / StorageTexture)
            │                        │                              │
            │ GetWriteWatch walk ──► │ host import (in place)       │ kept on GPU ("pending")
            │ 64 KiB block stamps    │ image mirror (persistent)    │ stored on: driver read
            │ collect epochs (memo)  │ per-build copy               │   (flush hook), label,
            │ proofs / ProofSerial   │ device-local staging         │   idle, read trap
            │ write subscriptions    │ BDA page table (pointers)    │ diff write-back
            └────────────────────────┴──────────────────────────────┘
```

All guest memory lives in **one reserved arena** (`GuestArena`) whose address range the tracker knows. On Windows it is reserved with page write watching (`GuestArenaWriteWatched`), so dirty pages come from `GetWriteWatch` rather than from protection faults.

On Linux, AnyPS5 uses `userfaultfd` asynchronous write-protect together with the `PAGEMAP_SCAN` ioctl (`UFFD_FEATURE_WP_ASYNC`, kernel 6.7+). That gives dirty tracking without a fault per write, which is the Linux counterpart of `MEM_WRITE_WATCH`. macOS has its own path.

---

## 3. CPU-write tracking

### 3.1 Block stamps and generations

`GuestMemory.hpp`:

> The guest arena is reserved with page write watching, so CollectWrites learns which pages of a range the CPU wrote since they were last collected, stamps their 64 KiB blocks with a new generation and returns it; a snapshot of the range taken after that call is current while UnchangedSince(range, that generation) holds. Every validation collects its own range first, so resources sharing pages see each other's writes.

How it works:
- A global counter, the **generation**, goes up on every collect and every driver store.
- Each 64 KiB block stores the generation of its last known write.
- A cached object (a texture, a buffer snapshot, a descriptor capture) remembers the generation it was built at.
- Validating it means checking that every block of its range has a stamp ≤ that generation. That's a lookup in an array, with no system call and no memcmp.

The **driver's own stores** are tracked too, through `MarkWritten`, `StoreOwnBytes` and `MarkPossiblyWritten`. They stamp blocks so they're never invisible, but they're kept apart from CPU stores (`UnchangedSinceCollected`, `CpuWroteSince`). The question "did the *title* write this?" has its own answer that the driver's housekeeping doesn't pollute.

For NVictory, that is the 14% of landed pages that only `victory_safe_copy_at` and `victory_safe_merge_at` touched. In AnyPS5 those writes would be driver stores and wouldn't count as title activity.

### 3.2 The collect memo (collect epochs)

This is the part most directly aimed at NVictory's measured `GetWriteWatch` cost. From `GuestMemory.hpp`:

> Collect epoch: within one epoch a range already collected is not walked again, CollectWrites returns the current generation instead. A guest write landing between two collects of the same epoch is seen by the next epoch, which is the ordering real hardware gives a CPU write made while a submission runs.

> The epoch is per queue worker … The calling thread's epoch advances at the hardware ordering points of its queue: the start of a submission, a WAIT_REG_MEM the CPU may have satisfied …, a device drain, and before reaping completions outside a submission.

The argument for why this is correct: on the console, a CPU write made *while* a submission runs has no guaranteed ordering against that submission. Seeing it at the next ordering point is legal. So the tracker only needs to be exact **at ordering points**, and in between, one walk per range is enough.

The mechanics:
- Each 64 KiB block records the counter value read before its last complete walk.
- A request at epoch `e` is answered by any walk of that block made at or after `e`, by any thread.
- Mapping or unwatch changes invalidate every recorded walk.
- A thread that never bumps an epoch (the presenter, or a game thread inside the flush hook) gets a fresh epoch for every collect, so nothing is reused without an ordering point.

Two escape hatches are documented:
- `APS5_NO_COLLECT_MEMO=1` turns the memo off.
- `CollectWritesUncached` always walks. It's used for decisions where a stale answer would corrupt data, such as whether the CPU wrote a block while a GPU result for it was pending.

### 3.3 Proofs

`ARCHITECTURE.md`:

> a resource or storage image proved current keeps its proof for the rest of the collect epoch until `GuestMemory::BreakProofs` (a CPU write, a write-back, a recorded write) moves `ProofSerial`.

A draw that reuses resources checks one number, `ProofSerial`, instead of revalidating each resource. A later draw in the same render pass with the same targets even reuses the previous draw's attachment lookups. That only happens while the epoch, `ProofSerial`, the storage pending serial and the image versions are all unchanged.

### 3.4 Write subscriptions

`SubscribeWrites(ranges)` registers a set of ranges and gets a subscription. When blocks in those ranges are stamped, the subscription is bumped (`SubscriptionBumpsSince`). This turns "ask N ranges every frame" into "be told which of my ranges changed". It pays off when many objects sit over the same blocks.

### 3.5 Memory the watch can't cover

Some memory can't be write-watched, because a host import drops the watch or the memory is shared views. For that, AnyPS5 **compares bytes**, but memoised under a stamp made of:
- the collect epoch;
- the newest stamp of the range;
- a serial that moves when memory is remapped (`ForgetSerial`).

An unchanged comparison isn't repeated until one of those moves. Driver stores into unwatched memory are recorded per 64 KiB block in a fixed 65,536-slot table. A collision can only make a comparison happen; it can never skip one.

---

## 4. Getting guest memory to the GPU

### 4.1 Host imports, and why NVIDIA is the exception

`ARCHITECTURE.md`:

> Guest memory reaches the GPU through host imports (`VK_EXT_external_memory_host`) where the driver accepts them, and through copies otherwise. A registered range larger than the import window (64 MiB) is imported per window … Live imports stay under a budget, with the least recently used import retired first.

The import budget is the larger of 6 GiB and half of physical memory, capped by the largest host heap less a reserve.

**The NVIDIA finding**, which matters for an RTX 3060:

> A draw binds its vertex and index ranges in place from a host import, except with NVIDIA's Windows driver, which reads a host import of guest memory far slower than a buffer it allocated (Astro Bot at Crash Site on an RTX 5070 Ti: 164 against 45 ms of draws per frame), so they are copied there.

The rule that follows:
- Vertex and index data are **copied** on NVIDIA.
- The exceptions stay in place: a vertex range the draw reads at most `DrawInputsInPlaceBelow` bytes of, read at most 512 times (`InPlaceDrawInputMaxReads`). Many reads across PCIe cost more than one copy. They measured Astroneer's GPU time at 41 ms per frame copied, 68 ms in place, and 42 ms with the limit.
- Indirect draws are always copied, because their counts aren't known when the inputs are bound.

**Two more Windows/NVIDIA details:**
- `MEM_IMAGE` memory, meaning the title's executable image, can't be imported. AnyPS5 keeps **image mirrors** for it instead (§4.2).
- **Settle reads.** On NVIDIA (driver 617.42, as measured), importing private `MEM_WRITE_WATCH` memory makes the driver mark *every* page of it written, asynchronously, until a GPU use completes. That would make every import look like a CPU write. AnyPS5's fix:
  - For imports of 1 MiB or more, it records a 4-byte GPU read of the new import on a **second queue** and waits for it. Once that read completes, the marks stop.
  - Smaller imports are compared instead of watched until a deferred batch of such reads completes. Then their pages go back to the watch.

**The D3D12 counterpart** of a host import is `ID3D12Device3::OpenExistingHeapFromAddress`, which makes a heap out of a `VirtualAlloc`'d range. The same caveat would apply: on NVIDIA, reads through such a heap cross PCIe on every access.

### 4.2 Image mirrors

From the `GuestBufferMemory.cpp` design comment:

> The main guest image … is MEM_IMAGE memory, which VK_EXT_external_memory_host refuses, and address-based shaders map every registered range, so each of their builds copied the whole image (~55 MiB …). Instead one host-cached device buffer per registered image range persists here. Read-only ranges are filled once … Writable ranges keep a shadow of the guest bytes and copy the 64 KiB blocks that differ on each use.

Two lessons:
- Read-only data is copied **once** for the life of its mapping.
- Writable data is refreshed **per 64 KiB block that differs**, not per resource.

### 4.3 Device-local staging for memory the GPU writes

> a written or atomic buffer element inside a host import … is copied to device memory before the dispatch or recorded draw and back after it. The copy-back stores only the bytes the shader changed and the import still holds at their copy-in value, so a CPU store in between survives.

Both copies are **GPU copies** recorded into the batch, so nothing goes through the CPU. The changed-bytes test is also done on the GPU.

They record a known cost: several draws per frame that write one large buffer move all of it across the bus each time. One of their titles binds 8 MiB and 12 MiB buffers in six draws per frame. Keeping "one device-local copy across consecutive GPU users" is on their list of things not yet done.

### 4.4 Caching the address space

Some shaders reach memory through pointers. For those, AnyPS5 builds a **BDA page table** mapping guest addresses to device addresses. Building it per draw repeated the same work (about 1,200 ranges, an import lookup per range, a sort, a merge and an upload), so it is cached per device. The cache is a pure function of the registry generation, the import epoch and the device, and is reused while none of them changes.

The NVictory counterpart is rebuilding descriptor-heap state that hasn't changed.

---

## 5. Getting GPU results back to the CPU

This is the counterpart of NVictory's **landing**.

### 5.1 Results stay on the GPU until something reads them

`GuestMemory.hpp`:

> Deferred GPU writes. The graphics layer keeps the results of storage images on the GPU until guest memory is read; it registers a hook that stores every pending result overlapping a range, which every read and store through this interface calls first.

Results are written to guest memory when one of three things happens:
1. **The driver reads the range.** Every driver read goes through `GuestMemory::Read` and its variants, which call the flush hook (`FlushGpuWrites`) first. Code that reads guest memory directly calls the hook itself. `Unsynced` variants exist for callers that have proved a wait isn't needed.
2. **A label, an idle point or a flip.** This is the point where the console would make results visible to the CPU anyway.
3. **The title touches the pages (read traps).** A pending image's pages are made inaccessible. The first access stores the image whole, through the host-read hook, and then lets the access continue. `GuestWriteWatch.cpp` defines read traps for Linux (userfaultfd) and Windows (`APS5_WINDOWS_READ_TRAPS`). The documented "label read traps" feature is described for macOS.

Rules for tricky cases:
- **The driver itself touches a trapped page while holding the GPU lock.** The trap comes off that page without storing the image, so the driver doesn't deadlock against its own lock.
- **The CPU stores to a trapped page.** The traps on that page are released first.

### 5.2 Diff write-back

`GuestMemory.hpp`:

> Stores the parts of `current` that differ from `original` (the guest bytes the GPU started from), so guest writes made meanwhile to untouched bytes survive. Compares in 256-byte blocks.

There are two policies:
- `WriteChanged` stores every byte the GPU changed.
- `WriteChangedKeepingGuest` also keeps a CPU byte the CPU changed after the upload, if both changed the same byte.

### 5.3 Labels

GPU labels and stores into memory the device can't import make the queue worker wait for all recorded work, after which the CPU writes them. AnyPS5 lists this as debt: the console does it in stream order without stalling. Labels of 8 bytes or less recorded behind a copied writer are stored when their batch is reaped. That makes them visible up to one reap later than on the console.

---

## 6. Mapping to NVictory's measured costs

These are the NVictory measurements from this session's runs on an RTX 3060 and Ryzen 5 3600, in the opening cutscene:

| NVictory cost (per frame or share) | Where measured | What AnyPS5 does instead | Placement change? |
|---|---|---|---|
| Write watch about 7–9 ms; `GetWriteWatch` 7.1% of the submit thread | runs 288, 297–300 | **Collect memo** (§3.2): each range walked once per ordering point; generations answer later askers | No |
| One 90 MB range asked 6 times a frame, never written: 0.94 ms | ask analysis | the same, **collect memo**: 5 of the 6 walks disappear | No |
| About 338 refused kernel askings per frame: 1.15 ms | ask analysis | One arena known to the tracker, so ranges outside it are rejected by an address test, never asked | No |
| Refreshes about 14.5 ms; `Batch::flush` refreshes 10.8%, `Batch::update` 6.9%, `refresh_textures` 5.4% | runs 288, 297–300 | **Block generations** (§3.1) instead of per-resource checks; **proofs** (§3.3) so a resource proven current isn't checked again until `ProofSerial` moves; **subscriptions** (§3.4) for many resources over the same blocks | No |
| Landing: 82% of landed pages untouched for 2 s, 1.8% touched by the title | run 296 (`VICTORY_LAND_READS`) | **Results stay on the GPU** until a driver read, a label or idle point, or a read trap (§5.1) | No (when results move, not where they live), but it can affect the picture |
| 14% of landed pages touched only by `victory_safe_copy_at` / `victory_safe_merge_at` | run 296 | Driver reads go through one interface with a flush hook and `Unsynced` variants; driver stores are stamped apart from CPU stores (§3.1) | No |
| Heap-sync round wait 7.7%, about 2–5 ms | runs 288, 297–300 | **Address-space and table caches** keyed by generations (§4.4), rebuilt only when the registry changes | No |
| Protections about 5 ms | runs 297–300 | Write watching instead of protection faults wherever possible; protection only for read traps on pending results | No |
| Bytes copied each frame | general | Host imports (§4.1), mirrors (§4.2), device-local staging (§4.3) | **Yes** |

### What NVictory already has

Checked against `crates/victory-gpu/src/watch.rs` after the first draft of this document.

NVictory already has the core of §3.1–3.2:
- **`ask_once`, on by default since run 81,** asks the kernel once per submission for every range that submission's lists refresh. That asking then stands until `ask_once_end`.
- **The journal** records, per page, the number of the asking that last found it written. That's the same thing as AnyPS5's block generations, at a different granularity.
- **The ordering argument is the same as AnyPS5's:** a CPU write made while a submission is prepared is seen by the next submission.

So steps 1 and 2 below are mostly **done already**, and AnyPS5 would also walk the 90 MB range once per submission. What NVictory doesn't have:
- **Lazy collection.** AnyPS5 walks a range only when something asks about it in that epoch. NVictory asks ahead for every range the submission will refresh.
- **Results kept on the GPU until read** (§5.1).
- **Our own touches separated from title writes** (§3.1).

### Recommended order of work

Each step is new code at a measured cost. None of them trials an existing `VICTORY_*` switch.

1. **A collect memo for the write watch.** Record, per 64 KiB block, the epoch of its last complete `GetWriteWatch` walk. Bump the epoch at NVictory's ordering points: submission start, a CPU-satisfied wait, a drain. Answer repeat askers in the same epoch from block stamps.
   - *Expected:* most of the 7–9 ms write-watch time and the 0.94 ms repeated range.
   - *Risk:* low, as long as epochs bump at every point where the console orders CPU writes. Keep an uncached path for "did the CPU write this while a GPU result was pending?".
2. **Generation-based validation for refreshes.** Give each cached resource the generation it was built at, and replace its per-resource re-check with a block-stamp test. Add a global proof serial, bumped by any CPU write, write-back or recorded GPU write, so unchanged resources skip even that test.
   - *Expected:* a large part of the roughly 14.5 ms of refreshes.
   - *Risk:* low to medium. A missed bump shows up as stale textures, so build it with a verify mode that runs the full check next to the fast one, like AnyPS5's `APS5_VERIFY_*` switches.
3. **Count NVictory's own touches as driver stores.** Route `victory_safe_copy_at` and `victory_safe_merge_at` through a path that is aware of pending GPU results and doesn't trigger or count as landing.
   - *Expected:* removes the 14% of landed pages only our own code touched, from the landing decision.
4. **Lazy landing at labels, with read traps for the title.** This is the AnyPS5 design for the 82% of untouched pages. I rejected it earlier as too risky. AnyPS5 shows the safer shape: results still become visible at the console's ordering points (labels and idle points), and traps only make them visible *earlier* if the title touches them sooner.
   - It can affect the picture, so it needs your confirmation before it becomes the default.
5. **Not now: host imports.** They move data's placement, which you've ruled out. On NVIDIA, AnyPS5's own numbers show in-place reads losing badly for draw inputs, at 164 ms against 45 ms. If you ever revisit it, the parts worth taking are their rule: import only small or rarely-read ranges, copy the rest. Expect the settle-read workaround for `MEM_WRITE_WATCH` marks.

---

## 7. Caveats

- AnyPS5 is young. Public trackers disagree on how many titles run, and its README calls it experimental. The design is detailed and heavily instrumented, but I found no frame-rate figures for its memory paths beyond the ones quoted in §4.1.
- The NVIDIA findings are for one driver version (617.42) and one GPU (an RTX 5070 Ti). AnyPS5 marks other drivers as unverified.
- AnyPS5 runs on Vulkan; NVictory runs on D3D12. The tracking and timing ideas (§3, §5) are API-independent. The import details (§4.1) are Vulkan-specific, and their D3D12 counterpart (`OpenExistingHeapFromAddress`) is officially documented for diagnostic heaps, so its performance and limits on NVIDIA would have to be measured.
- GPL-2.0: ideas only. NVictory code should be written from this description, not from AnyPS5's source.
