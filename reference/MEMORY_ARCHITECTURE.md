# Wolfhound: designing the memory system (step 5)

*2 December 2026.*

**Purpose:** a design proposal for Wolfhound's memory system, before any of it is written. It builds on `..\..esearch\RESEARCH.md` step 5 and its "Alternatives" section, and on `..\..esearch\ANYPS5_SHARED_MEMORY.md`. Its evidence comes from three places:
- **Benchmarks on your PC:** an RTX 3060 8 GB and a Ryzen 5 3600 on Windows 11. They're standalone programs, at `A:\Game\victory-scratch\research\archbench\`.
- **What NVictory measured and learned** running the same title.
- **How other emulators and compatibility layers solve the same problem.**

Code is minimal C++ in the style of `RESEARCH.md`: it favours speed over safety and isn't meant to be copied in verbatim.

---

## 1. Where Wolfhound is, and what this decides

Wolfhound maps the title, binds imports, patches TLS and starts it. It has typed stubs for every `xmem.dll` and `d3d12_xs.dll` import, but no memory system and no GPU layer yet.

That's an advantage. VIctory and NVictory grew their memory systems around per-buffer copies. Most of NVictory's frame time now goes to tracking and refreshing those copies, not to moving bytes. Wolfhound can choose a model where that bookkeeping never exists. This document proposes one.

The three questions every byte the title shares must answer:

1. **Where does it live:** system RAM, VRAM, or both?
2. **How are CPU writes found?**
3. **When do GPU writes come back to where the CPU looks?**

---

## 2. Facts to design around

### 2.1 Measured on this PC

| What | Measured | What it means for Wolfhound |
|---|---|---|
| PCIe, each way (GPU copies) | **13.1 GB/s** (PCIe 3.0 x16 class) | 17 MB/frame of uploads, NVictory's real figure, is **1.3 ms**. The bus isn't the problem. |
| Many small GPU copies (4,096 × 64 KiB) | No per-copy penalty | Copying only dirty 64 KiB blocks is fine. |
| GPU reading system RAM in place, working set ≤ 2 MiB | 1.1–1.2× VRAM speed | The GPU's L2 (3 MiB) caches it. Small hot data can stay in RAM. |
| … working set ≥ 8–32 MiB | **12–18× slower than VRAM** | Big or re-read data must live in VRAM. |
| CPU writes into VRAM through the BAR (`D3D12_HEAP_TYPE_GPU_UPLOAD`) | **Supported**, 11.3 GB/s, flat with 1–6 threads | Memory the CPU writes and the GPU reads can go straight to VRAM. |
| CPU **reads** of BAR VRAM | **0.07 GB/s** (about 1 ms per 64 KB) | Never place memory the CPU reads in VRAM. |
| `GetWriteWatch`, clean | 5.4 ns per page (1.4 ms per GiB) | Watching is cheap, but rescanning large clean ranges every submission isn't (§2.2). |
| `GetWriteWatch`, written pages | about 80 ns per page | |
| `GetWriteWatch`, per call | 1.24 µs | Query whole regions, not pieces (4.6× cheaper measured). |
| Protection fault, first write to a page | **2.2 µs** | Faults are fine for *rare* events, wrong for memory written every frame. |
| `VirtualProtect`, 64 MiB at once / per page | 0.82 ms / 0.52 µs | |
| Hash of RAM | 23.6 GB/s (1 thread), 43 GB/s (4 threads) | Only for small, untrackable ranges. |
| `OpenExistingHeapFromAddress` | 28 ms per 256 MiB, and pins the pages | Never per frame. And see §2.2 on why it rarely fits. |
| `UMA` / `CacheCoherentUMA` | 0 / 0 | No zero-copy path on this card. Keep one for APUs (§5.7). |

### 2.2 Learned from NVictory, on the same title

1. **Title buffers sit over memory with holes.** These are page-pool views the title hasn't fully mapped, or private memory committed piecemeal. A D3D12 buffer over memory opened in place needs it committed end to end, so **none of 1,690 title buffers could be opened in place** (runs 313–315). Tile-mapping into such a heap removes the device. *So: don't build Wolfhound around opening title memory in place.*
2. **Most GPU-written memory is never read by the CPU.** Of the pages NVictory copied back after GPU writes ("landed"):
   - 82% were untouched 2 s later;
   - 14% were touched only by NVictory itself;
   - **1.8% were touched by the title** (run 296).

   *So: don't copy GPU results back by default.*
3. **Copying back lazily gained nothing measurable in NVictory** (runs 318–321), because NVictory's copy-back was already off the critical path. In a fresh design it's still the right default, because it removes work rather than reordering it.
4. **Rescanning clean ranges is where write watch time goes.** In run 338's log, a 90 MB range was asked about 4.9 times a frame and found **0** written pages, costing 0.67 ms. 135 queries a frame cost 1.35 ms in total. *So: watch per region with a "clean for a while → protect instead" fallback (§5.3).*
5. **GPU writes into memory shared in place are invisible to write watch.** NVictory's earlier in-place attempt rendered characters' faces black, most likely because textures over GPU-written memory were never told to refresh. *So: every GPU write must be recorded explicitly as a write by us (§5.4).*
6. **The title's own page mapping is on the critical path.** `XMemMapPhysicalPages` waited up to 91 ms behind NVictory's own background mapping thread, until that thread was made to give way (+5%, commit `5f06d0f`). *So: never let a background thread hold the mapping lock in long stretches.*
7. **The title sets thread affinities sensibly for the PC** (mostly `0xfff` and `0xff`). Ignoring them changed nothing (runs 335–338).

### 2.3 How others do it

| Project | Where it lives | CPU writes | GPU writes back |
|---|---|---|---|
| **Xenia** (Xbox 360) | One **tiled (sparse) GPU buffer** mirroring all 512 MB of shared memory, pages mapped as used | Page tracking | Resolved to RAM when the game reads |
| **shadPS4** (PS4) | GPU memory **mapped at the guest's addresses** (`VK_EXT_map_memory_placed`, Vulkan) | "Almost entirely" no tracking needed | n/a |
| **yuzu / Ryujinx** (Switch) | Buffer cache, one bit per 4 KiB page | Fault-based | Flushed on demand; "GPU wins" races |
| **RPCS3** (PS3) | Texture/buffer caches | Read-only / no-access page locks | On fault |
| **Dolphin** (GameCube/Wii) | Texture cache | **Hashing** ("safe texture cache") | Copies to RAM, optional |
| **AnyPS5** (PS5) | Host imports + copies (NVIDIA rule) | Write watch, block generations, epochs | **Lazy**: at sync points, or read traps |

The two closest to Wolfhound's situation, a huge sparse console address space on D3D12, are **Xenia's sparse mirror** for the GPU side and **AnyPS5's tracking and lazy write-back** for the CPU side.

---

## 3. The proposal in one picture

```
title CPU ──writes──► title memory (system RAM, MEM_WRITE_WATCH)
                          │
                          │ dirty 64 KiB blocks, once per submission per region
                          ▼
              ┌─────────────────────────────────┐
              │ GPU MIRROR: one reserved buffer │  GPU address = mirror base + (title address − region base)
              │ per title region, VRAM tiles    │  holes = unmapped tiles (no "buffer over holes" problem)
              │ mapped on first use             │
              └─────────────────────────────────┘
                          │ shaders read and write the mirror
                          ▼
GPU writes stay in the mirror ── copied back to title memory only when
                                 (a) the title waits on a fence or label for that work, and the range is
                                     marked "CPU reads it", or
                                 (b) the title touches the page (no-access trap, about 2 µs), or
                                 (c) our own code needs the bytes (texture detile, CPU-side copy)

Classification at allocation (XMemAlloc / XMemVirtualAlloc attributes):
  GPU-only (render targets, scratch)        → mirror only; never tracked, never copied back
  CPU-writes, GPU-reads, CPU never reads    → BAR VRAM (GPU_UPLOAD) at an address we choose, no tracking
  everything else                           → title RAM + mirror, as above
On a CacheCoherentUMA adapter: title memory *is* GPU memory; skip all of it.
```

---

## 4. Why this shape (and not the alternatives)

| Option | Verdict for Wolfhound | Evidence |
|---|---|---|
| A copy per title buffer (VIctory/NVictory) | **No**: bookkeeping per buffer dominates (NVictory: about 14.5 ms/frame refreshes, 7–9 ms write watch) | NVictory frame lines, runs 297–338 |
| GPU reads title RAM in place | **No as the main path**: title buffers have holes; big data 18× slower | §2.1, §2.2.1 |
| Small hot ranges in place | **Yes, as a special case** (constants ≤ about 2 MiB working set) | L2 measurements, §2.1 |
| Sparse mirror (Xenia-style) | **Yes**: one GPU address range per region, holes are free, copies only for dirty blocks | Xenia's `d3d12_tiled_shared_memory`; D3D12 reserved buffers |
| BAR VRAM for CPU-write-only data | **Yes**: no tracking, no copy, GPU reads at VRAM speed | §2.1: 11.3 GB/s writes, GPU_UPLOAD supported |
| Faults for CPU-write tracking | **No** (2.2 µs per page per frame) | §2.1 |
| Faults for GPU-result read traps | **Yes** (rare) | §2.2.2: 1.8% touched |
| Hashing | **Only** for small untrackable ranges | §2.1 |
| Eager copy-back of GPU writes | **No** | §2.2.2 |

---

## 5. Components, in build order

Each component lists what it replaces in `RESEARCH.md` step 5 and gives a minimal sketch.

### 5.1 Region table: everything starts at allocation

Every title allocation goes through your typed stubs, and that's where it gets classified. `XMemAlloc` and `XMemVirtualAlloc` receive attributes that say whether the memory is for the GPU and with what access. Keep one table of title regions:

```cpp
enum class Kind : uint8_t { CpuOnly, Shared, GpuOnly, CpuWriteGpuRead };

struct Region {
  uint8_t *base;        // title address
  size_t size;
  Kind kind;
  ID3D12Resource *mirror = nullptr;   // §5.2, null for CpuOnly
  uint64_t gpuBase = 0;               // mirror's GPU VA (title address + (gpuBase - base))
  std::vector<uint8_t> tileMapped;    // one flag per 64 KiB tile of the mirror
  uint32_t cleanSubmissions = 0;      // §5.3
  bool trapped = false;               // §5.3
};

static std::map<uintptr_t, Region> g_regions;   // by base; looked up with upper_bound
static SRWLOCK g_regionsLock = SRWLOCK_INIT;

Region *RegionOf(const void *p) {
  auto it = g_regions.upper_bound((uintptr_t)p);
  if (it == g_regions.begin()) return nullptr;
  --it;
  Region &r = it->second;
  return (uint8_t *)p < r.base + r.size ? &r : nullptr;
}
```

A first, coarse classification from the attributes is enough to start:
- GPU-visible memory → `Shared`;
- everything else → `CpuOnly`.

Refine it from observation (§5.5): a region whose pages the CPU never reads becomes `CpuWriteGpuRead`, and one the CPU never writes becomes `GpuOnly`.

**Reserve title memory with `MEM_WRITE_WATCH`** wherever Windows allows it: private allocations (`XMemVirtualAlloc`, `XMemAlloc`). Physical-page views (the page pool) can't be watched; §5.3 covers those.

```cpp
// In XMemVirtualAlloc, for GPU-visible kinds:
void *p = VirtualAlloc(address, size, (type & (MEM_COMMIT | MEM_RESERVE)) | MEM_WRITE_WATCH,
                       protect & 0x1FF);
```

### 5.2 The GPU mirror: one sparse buffer per region

For each `Shared` or `GpuOnly` region, create one **reserved** buffer of the region's size. Map 64 KiB VRAM tiles into it only where the GPU actually uses memory. The title's GPU address `A` becomes `mirror.gpuBase + (A - region.base)`. Holes in the title's mapping are simply unmapped tiles, so the "buffer over holes" problem NVictory hit can't arise.

```cpp
ID3D12Resource *MakeMirror(ID3D12Device *dev, size_t size) {
  D3D12_RESOURCE_DESC d{};
  d.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
  d.Width = (size + 0xFFFF) & ~0xFFFFull;           // whole 64 KiB tiles
  d.Height = d.DepthOrArraySize = d.MipLevels = 1;
  d.SampleDesc.Count = 1;
  d.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;                // buffers, reserved or not
  d.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
  ID3D12Resource *r = nullptr;
  dev->CreateReservedResource(&d, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&r));
  return r;
}

// Back tiles [first, first + n) of a mirror with VRAM from a pool heap.
void MapTiles(ID3D12CommandQueue *q, ID3D12Resource *mirror, ID3D12Heap *pool,
              UINT first, UINT n, UINT poolTile) {
  D3D12_TILED_RESOURCE_COORDINATE at{first, 0, 0, 0};
  D3D12_TILE_REGION_SIZE size{n, FALSE, 0, 0, 0};
  D3D12_TILE_RANGE_FLAGS flags = D3D12_TILE_RANGE_FLAG_NONE;
  q->UpdateTileMappings(mirror, 1, &at, &size, pool, 1, &flags, &poolTile, &n,
                        D3D12_TILE_MAPPING_FLAG_NONE);
}
```

Notes:
- **Tiles come from heaps D3D12 allocated in VRAM** (`CreateHeap`, `D3D12_HEAP_TYPE_DEFAULT`). Never use a heap opened over title memory: NVictory's probe found that tiling into one removes the device.
- **A reserved buffer can be many GB.** D3D12 reserves virtual address space, not memory. One mirror per title region keeps the address math to one subtraction.
- **Descriptors (CBVs, SRVs, UAVs, root descriptors) point into the mirror** at the translated address. That's what your GPU layer's address translation does in one place.
- **`UpdateTileMappings` is a queue operation.** Batch new tiles per submission, before the lists that need them.

### 5.3 Finding CPU writes: watch per region, trap the long-clean ones

Before each submission, find what the CPU wrote in every region the submission's lists read, and copy those 64 KiB blocks into the mirror (§5.4).

```cpp
// Dirty 64 KiB blocks of a watched region since the last call, cleared.
void DirtyBlocks(Region &r, std::vector<uint32_t> &blocks) {
  static thread_local std::vector<void *> pages(1 << 20);
  ULONG_PTR n = pages.size();
  ULONG gran;
  GetWriteWatch(WRITE_WATCH_FLAG_RESET, r.base, r.size, pages.data(), &n, &gran);  // ONE call per region
  uint32_t last = UINT32_MAX;
  for (ULONG_PTR i = 0; i < n; i++) {
    uint32_t b = uint32_t(((uint8_t *)pages[i] - r.base) >> 16);
    if (b != last) blocks.push_back(last = b);   // pages come back in address order
  }
}
```

The measured costs set three rules:
1. **One `GetWriteWatch` per region per submission,** never per buffer or per piece. Per-call overhead is 1.24 µs, and 64 KiB pieces measured 4.6× slower than one call.
2. **Clean regions stop being scanned.** NVictory's costliest query rescanned 90 MB with nothing written, 4.9 times a frame. After a region is clean for N submissions (say 64), protect it read-only and stop calling `GetWriteWatch` on it. The first write faults once (about 2 µs), and the handler puts it back on the watched list:

```cpp
void Trap(Region &r) {                 // r has been clean for 64 submissions
  DWORD old;
  VirtualProtect(r.base, r.size, PAGE_READONLY, &old);   // ~0.8 ms per 64 MiB, once
  r.trapped = true;
}

// In the vectored handler, for an access violation (write) inside a trapped region:
LONG OnTrappedWrite(Region &r) {
  DWORD old;
  VirtualProtect(r.base, r.size, PAGE_READWRITE, &old);  // watch takes over again
  r.trapped = false;
  r.cleanSubmissions = 0;
  // The faulting write hasn't happened yet; write watch will see it when it retries.
  return EXCEPTION_CONTINUE_EXECUTION;
}
```

3. **Page-pool views can't be write-watched.** Use the same read-only trap there per 64 KiB block, which is what VIctory does. They're mapped by the title's `XMemMapPhysicalPages`, which you implement, so you know exactly when their contents change identity. Remap = everything dirty.

### 5.4 Moving bytes: dirty blocks into the mirror, GPU writes recorded

**Up (CPU → GPU):** write dirty blocks into a ring of upload memory, then record a `CopyBufferRegion` into the mirror at the same offset. At 13 GB/s and no per-copy penalty, 17 MB a frame is about 1.3 ms of bus time on the GPU's own clock.

```cpp
void Upload(ID3D12GraphicsCommandList *list, Region &r, uint32_t block,
            ID3D12Resource *ring, uint8_t *ringCpu, UINT64 &ringAt) {
  const UINT64 B = 64 * 1024;
  memcpy(ringCpu + ringAt, r.base + block * B, B);      // the title's bytes, as of now
  list->CopyBufferRegion(r.mirror, block * B, ring, ringAt, B);
  ringAt += B;
}
```

**Down (GPU → CPU): nothing by default.** Keep a per-region list of *GPU-written ranges* from every UAV binding, copy destination and render target. Record it, but copy nothing back yet. Every GPU write must be recorded; this is NVictory's black-faces lesson. A range the GPU wrote is newer in the mirror than in title RAM, so:
- **the next upload must not overwrite it with stale title bytes.** Skip those blocks until they've been copied down;
- **anything of ours that reads title RAM there** (texture detile, CPU copies) must first fetch it down.

### 5.5 Bringing GPU writes back only when the CPU looks

A GPU-written range comes back to title RAM in three cases, the AnyPS5 model:

1. **The title waits for the work and is known to read the range.** Copy it down at the fence or label the title waits on, before telling the title the work is done. "Known to read" starts as *every range* (safe). It becomes *only ranges with a recent CPU touch* once the trap below has data.
2. **The title touches a page we haven't copied down:** a no-access trap. After the GPU writes a range, protect it `PAGE_NOACCESS`. On the first touch, copy it down (wait for the GPU if it's still running), unprotect, and continue. At about 2 µs per trap and 1.8% of landed pages ever touched (NVictory, run 296), this costs almost nothing.
3. **Our own code needs the bytes:** call the same "copy down" first.

```cpp
LONG OnGpuOwnedTouch(Region &r, uint8_t *at) {
  uint8_t *page = (uint8_t *)((uintptr_t)at & ~0xFFFFull);
  CopyDownNow(r, page, 64 * 1024);    // wait for the writing submission, copy mirror -> RAM
  DWORD old;
  VirtualProtect(page, 64 * 1024, PAGE_READWRITE, &old);
  MarkCpuReads(r, page);              // this range is read by the CPU: copy it at fences from now on
  return EXCEPTION_CONTINUE_EXECUTION;
}
```

The same statistics drive the classification from §5.1:
- **A `Shared` region whose GPU-written pages the CPU never touches** becomes `GpuOnly`: no copy-down, no trap.
- **A `Shared` region the CPU writes but never reads** is a candidate for §5.6.

### 5.6 CPU-write-only memory straight to VRAM (GPU_UPLOAD)

`GPUUploadHeapSupported` is TRUE on this PC, so Resizable BAR is on. For `CpuWriteGpuRead` allocations, serve the title memory itself from a `D3D12_HEAP_TYPE_GPU_UPLOAD` buffer. That means allocations where *your stub* returns the address, like `XMemAlloc` and `XMemVirtualAlloc` without a fixed address, not page-pool views. The title then writes into VRAM through the BAR at 11.3 GB/s, and the GPU reads at full VRAM speed. There's no watch, no upload and no mirror for that range.

```cpp
void *AllocCpuWriteGpuRead(ID3D12Device *dev, size_t size, ID3D12Resource **keep) {
  D3D12_HEAP_PROPERTIES hp{D3D12_HEAP_TYPE_GPU_UPLOAD};
  D3D12_RESOURCE_DESC d{};
  d.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
  d.Width = size;
  d.Height = d.DepthOrArraySize = d.MipLevels = 1;
  d.SampleDesc.Count = 1;
  d.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
  dev->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &d, D3D12_RESOURCE_STATE_COMMON,
                               nullptr, IID_PPV_ARGS(keep));
  void *p = nullptr;
  (*keep)->Map(0, nullptr, &p);      // this pointer IS the title's memory
  return p;
}
```

**The hard rule is never to let the CPU read it.** A CPU read runs at 0.07 GB/s, about 1 ms per 64 KB. So:
- only move a region here after §5.5's trap data shows **zero** CPU reads over a long window;
- keep a fallback: if a read ever arrives (detected with a no-access trap during a probation period), move the region back to RAM.
- `Map` chooses the address, so this only works where the title takes the address we give it.

### 5.7 A path for unified-memory adapters

Check `D3D12_FEATURE_DATA_ARCHITECTURE1` at device creation. If `CacheCoherentUMA` is TRUE (APUs such as AMD's Strix Halo), a custom heap with `D3D12_CPU_PAGE_PROPERTY_WRITE_BACK` in `D3D12_MEMORY_POOL_L0` is ordinary cached memory that the GPU reads coherently. Allocate title GPU memory there, and drop §5.2–§5.5 entirely: no mirror, no tracking, no copies. That's the console's own model. This RTX 3060 reports `UMA 0`, so the path can't be tested here, but it's cheap to keep the switch from day one.

### 5.8 Ordering, kept simple first

Start like `RESEARCH.md` step 5, point 5: **wait for each submission** before the next one is prepared. It's correct, and it makes §5.4 and §5.5 trivial: copy-downs happen right after the wait. NVictory later gained about 2× on GPU waiting by letting submissions overlap ("late wait", runs 28–37). The price was a complex ruleset for when a read must wait for in-flight work. Add that only after the rest is measured. With the mirror, the rule reduces to one check: "does this submission read a range an in-flight submission writes?"

---

## 6. What to measure as you build it

Keep counters from the start. NVictory's progress came from its frame lines, and the same numbers tell you here whether each component pays off:

| Counter | Why |
|---|---|
| `GetWriteWatch` calls per frame, bytes scanned, pages found | §5.3: calls should be about one per region per submission, scanned bytes should fall as regions get trapped |
| Regions trapped / un-trapped per frame | §5.3: un-traps every frame means the threshold is too low |
| Bytes uploaded per frame, blocks per frame | §5.4: should track the title's real CPU writes (NVictory: about 17 MB) |
| GPU-written bytes, bytes copied down, traps taken | §5.5: copy-down should be a small fraction (NVictory: 1.8% touched) |
| Tiles mapped, `UpdateTileMappings` calls per frame | §5.2: should settle to about 0 after warm-up |
| Time from present to present, split into CPU prepare / waits / GPU | the frame chain NVictory's timeline tool shows |

---

## 7. Risks and open questions

- **Address translation everywhere.** Every GPU address the title gives (root descriptors, descriptors in heaps, indirect arguments, addresses *inside* buffers that shaders follow) must become a mirror address. Most of this lives in your GPU layer (step 3) and shader recompiler (step 4). Addresses stored inside memory that shaders read as pointers are the hard case. If regions are mapped so that `mirror GPU VA − title VA` is one constant per region, shaders need one add per pointer load. NVictory's experience with the title's "address-based" shaders shows this matters.
- **Reserved-resource limits.** Check `D3D12_FEATURE_DATA_D3D12_OPTIONS.TiledResourcesTier` (Tier 2 or above on this card) and the virtual address budget (`D3D12_FEATURE_GPU_VIRTUAL_ADDRESS_SUPPORT`) before reserving very large mirrors.
- **Textures.** This document covers buffers and raw memory. Textures in title memory are tiled in the console's swizzle and need detiling. The mirror holds the raw bytes, and a detile pass (on the GPU, from the mirror) produces host textures. Track which mirror blocks feed which texture, so only changed blocks re-detile.
- **NVIDIA's Resizable BAR profiles.** NVIDIA historically enabled BAR per game. The API reports GPU upload heaps as supported here, but check at run time and fall back to §5.4 when it isn't.

---

## 8. Summary of the decision

| Question | Wolfhound's answer |
|---|---|
| Where does shared data live? | Title RAM plus a **sparse VRAM mirror per region**. CPU-write-only data in **BAR VRAM**. GPU-only data **only in the mirror**. Everything in one cached heap on **coherent UMA**. |
| How are CPU writes found? | **One `GetWriteWatch` per region per submission.** Regions clean for a while are **trapped read-only** instead. Page-pool views are trapped per 64 KiB block. |
| When do GPU writes come back? | **Only when the CPU looks:** at a fence the title waits on, for ranges known to be CPU-read; on a no-access trap; or when our own code needs them. |
| What's ruled out, and why? | Copies per buffer (bookkeeping cost), opening title memory in place (holes, 18× reads), faults for CPU writes (2.2 µs per page), eager copy-back (98% wasted). |

---

## Sources

Measured: `A:\Game\victory-scratch\research\archbench\` (`bench.cpp`, `bench2.cpp`, `run1.txt`, `run2.txt`). NVictory figures are from its run logs 296–338 and commits `b665551` and `5f06d0f`. The general survey with all external sources is `A:\Game\victory-scratch\research\ARCHITECTURE_ALTERNATIVES.md`. The key external ones:
- [Microsoft: D3D12 GPU Upload Heaps](https://microsoft.github.io/DirectX-Specs/d3d/D3D12GPUUploadHeaps.html)
- [AMD GPUOpen: Using D3D12_HEAP_TYPE_GPU_UPLOAD](https://gpuopen.com/learn/using-d3d12-heap-type-gpu-upload/)
- [NVIDIA: CPU-visible VRAM uploads](https://developer.nvidia.com/blog/optimizing-dx12-resource-uploads-to-the-gpu-using-cpu-visible-vram)
- [Microsoft: GetWriteWatch](https://learn.microsoft.com/en-us/windows/win32/api/memoryapi/nf-memoryapi-getwritewatch)
- [Microsoft: D3D12_FEATURE_DATA_ARCHITECTURE](https://learn.microsoft.com/en-us/windows/desktop/api/d3d12/ns-d3d12-d3d12_feature_data_architecture)
- [Xenia config: d3d12_tiled_shared_memory](https://retro.aurora7795.duckdns.org/Emulation/roms/xbox360/xenia.config.toml)
- [Xenia: render target cache post](https://xenia.jp/updates/2021/04/27/leaving-no-pixel-behind-new-render-target-cache-3x3-resolution-scaling.html)
- [shadPS4: guest buffer manager](https://shadps4.net/?p=180)
- [yuzu: Buffer Cache Rewrite](https://yuzu-mirror.github.io/entry/yuzu-bcr)
- [Ryujinx PR #2971](https://github.com/Ryujinx/Ryujinx/pull/2971)
- [RPCS3: page locks](https://rpcs3.net/blog/?p=1495)
- [Dolphin: safe texture cache](https://bugs.dolphin-emu.org/issues/7750)
