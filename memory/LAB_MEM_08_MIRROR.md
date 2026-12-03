# Lab 08: the GPU mirror: reserved buffers and tiles

**Goal:** every region gets a **mirror**: one sparse buffer on the GPU, as large as the region, where only the 64 KiB tiles the GPU actually uses are backed by VRAM. A title address `A` in region `R` becomes the GPU address `mirror(R) + (A − R.base)`. That's `Gpu::Translate`, the function the D3D12.X layer will call for every address the title gives the GPU.

**Time:** about one day.

**You'll touch:** `Gpu.h`, `Gpu.cpp`, `Memory.h`, `Memory.cpp`, `MemoryTests.cpp`.

**Before you start:** lab 07 is done, and your round trip works with the debug layer quiet.

---

## Part 0: The problem: two address spaces

The title thinks the GPU sees memory at the **same addresses** the CPU does. On the console that's true, and lab 02's `D3D12ConfigureVirtualMemoryX` keeps the belief alive. When the title says "draw from the vertex buffer at `0x2'0001'0000`", it means the bytes the CPU sees at `0x2'0001'0000`.

Our GPU can't use that address. Its addresses belong to its own address space, handed out by D3D12 (`GetGPUVirtualAddress`), and the bytes it reads must be in a GPU resource. So every title GPU address must be **translated**.

### Three ways to do it

| Approach | How | Problem |
|---|---|---|
| A resource per title buffer | Find "the buffer" around each address; make and track a host copy of it | The title's buffers overlap, nest, and live in memory with holes. NVictory did this; its per-buffer bookkeeping cost ~14 ms a frame (`MEMORY_ARCHITECTURE.md` §4) |
| A committed buffer per region | One VRAM buffer the size of each region | Regions add up to more than your 8 GB of VRAM, and most of their bytes never reach the GPU |
| **A reserved buffer per region** | One buffer the size of the region, **with VRAM only where used** | — this is the design |

A **reserved** (also "tiled" or "sparse") resource is to a committed one what a reservation is to a commit (lab 01). It has a full range of **GPU addresses** but no memory. You map 64 KiB **tiles** of it to real VRAM one at a time, whenever you like. That gives us the best of both:
- **address translation is one subtraction:** a region's mirror is laid out byte for byte like the region;
- **VRAM is spent only on what the GPU touches:** a 4 GB region of which the GPU reads 100 MB costs 100 MB;
- **holes cost nothing:** an unmapped tile is just unmapped. The "buffer over memory with holes" problem that stopped NVictory's in-place attempts (§2.2.1) can't arise.

This is how the Xbox 360 emulator Xenia mirrors its shared memory on D3D12 (§2.3).

> **Exercise 0.1:** a title address is `0x5'0012'3456`, in a region starting at `0x5'0000'0000` whose mirror's GPU address is `0x1'2340'0000'0000`. What's the GPU address? Which tile of the mirror is it in?

---

## Part 1: Reserved resources and tile mappings

### Creating one

```cpp
D3D12_RESOURCE_DESC d{D3D12_RESOURCE_DIMENSION_BUFFER, 0, size /* a multiple of 64 KiB */, 1, 1, 1,
                      DXGI_FORMAT_UNKNOWN, {1, 0}, D3D12_TEXTURE_LAYOUT_ROW_MAJOR,
                      D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
ID3D12Resource *mirror;
device->CreateReservedResource(&d, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&mirror));
uint64_t gpu = mirror->GetGPUVirtualAddress();
```

The description is lab 07's buffer with one change: `ALLOW_UNORDERED_ACCESS`, so shaders may **write** it (UAVs). The title's shaders write GPU memory, and they'll write the mirror. No heap type is given, because a reserved resource has no memory of its own.

### Where tiles come from: heaps

VRAM for tiles comes from an `ID3D12Heap`: a block of memory with no resource in it, which resources (or tiles of resources) are placed into.

```cpp
D3D12_HEAP_DESC hd{256ull << 20,                       // 256 MiB: 4,096 tiles
                   {D3D12_HEAP_TYPE_DEFAULT},          // VRAM
                   D3D12_DEFAULT_RESOURCE_PLACEMENT_ALIGNMENT,   // 64 KiB
                   D3D12_HEAP_FLAG_ALLOW_ONLY_BUFFERS};
ID3D12Heap *pool;
device->CreateHeap(&hd, IID_PPV_ARGS(&pool));
```

We hand tiles out of such a heap one after another (a **bump allocator**), and create a new heap when one runs out. Why 256 MiB? Big enough that creating heaps is rare, small enough that the last, partly used heap wastes little.

### Mapping tiles: `UpdateTileMappings`

```cpp
void ID3D12CommandQueue::UpdateTileMappings(
    ID3D12Resource *resource,                       // the mirror
    UINT regionCount,                               // how many ranges of the RESOURCE
    const D3D12_TILED_RESOURCE_COORDINATE *starts,  // each range's first tile ({tile, 0, 0, 0} for buffers)
    const D3D12_TILE_REGION_SIZE *sizes,            // each range's length ({count, FALSE, 0, 0, 0})
    ID3D12Heap *heap,                               // where the memory comes from
    UINT rangeCount,                                // how many ranges of the HEAP
    const D3D12_TILE_RANGE_FLAGS *flags,            // NONE = map; NULL = unmap
    const UINT *heapStarts,                         // each heap range's first tile
    const UINT *counts,                             // each heap range's length
    D3D12_TILE_MAPPING_FLAGS mappingFlags);
```

It looks scary, but for us it's always "map tiles `[t, t + n)` of the mirror to tiles `[h, h + n)` of the heap": one range on each side.

Two facts to keep in mind:
- **It's a queue operation.** The mapping takes effect *in queue order*: after everything submitted before it, before everything submitted after it. Since tiles are mapped while the title's work is being recorded, and that work is submitted later, the mapping is always in place when the work runs.
- **Unmapped tiles are harmless** with tiled resources tier 2 or higher: reads give zeros, writes go nowhere. Your RTX 3060 is tier 3. Check the tier in `Init` and refuse to run below 2:

```cpp
    D3D12_FEATURE_DATA_D3D12_OPTIONS o{};
    device->CheckFeatureSupport(D3D12_FEATURE_D3D12_OPTIONS, &o, sizeof(o));
    if (o.TiledResourcesTier < D3D12_TILED_RESOURCES_TIER_2)
      fprintf(stderr, "host GPU: tiled resources tier %d, need 2\n", o.TiledResourcesTier);
```

### Experiment

Put a sparse 1 GiB buffer on the GPU, map one tile in the middle, write through it, and read back both the mapped and an unmapped tile:

```cpp
  TEST_METHOD(OneTileOfAGigabyte) {
    Gpu::Init();
    // ... CreateReservedResource of 1 GiB, a 256 MiB heap, as above ...
    D3D12_TILED_RESOURCE_COORDINATE at{5000, 0, 0, 0};
    D3D12_TILE_REGION_SIZE n{1, FALSE, 0, 0, 0};
    D3D12_TILE_RANGE_FLAGS flags = D3D12_TILE_RANGE_FLAG_NONE;
    UINT start = 0, one = 1;
    Gpu::queue->UpdateTileMappings(mirror, 1, &at, &n, pool, 1, &flags, &start, &one, D3D12_TILE_MAPPING_FLAG_NONE);
    // Then, with lab 07's buffers: copy 64 KiB of a pattern from an upload buffer
    // into the mirror at 5000 * 64 KiB, copy tile 5000 and tile 7 back to a
    // readback buffer, wait, and check: tile 5000 holds the pattern, tile 7 zeros.
  }
```

Finishing it is the exercise. It's lab 07's round trip with a different destination. When it passes, look at the GPU memory use in Task Manager (**Performance → GPU → Dedicated GPU memory**): the 1 GiB buffer costs 256 MiB, the heap, not 1 GiB.

---

## Part 2: A mirror per region

```cpp
// Gpu.cpp
constexpr UINT64 TILE = Memory::BLOCK;   // 64 KiB: one tile = one block
constexpr UINT POOL_TILES = 4096;        // 256 MiB per pool heap

struct Mirror {
  ID3D12Resource *buffer;
  uint64_t gpu;                   // its GPU address
  std::vector<uint8_t> mapped;    // one per tile: has VRAM?
};

// The mirror of `r`, made on first use. Region locked by the caller.
static Mirror &MirrorOf(Memory::Region &r) {
  if (r.mirror) return *(Mirror *)r.mirror;
  auto *m = new Mirror{};
  D3D12_RESOURCE_DESC d{D3D12_RESOURCE_DIMENSION_BUFFER, 0, (r.size + TILE - 1) & ~(TILE - 1), 1, 1, 1,
                        DXGI_FORMAT_UNKNOWN, {1, 0}, D3D12_TEXTURE_LAYOUT_ROW_MAJOR,
                        D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS};
  device->CreateReservedResource(&d, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&m->buffer));
  m->gpu = m->buffer->GetGPUVirtualAddress();
  m->mapped.assign(d.Width / TILE, 0);
  r.mirror = m;
  return *m;
}
```

Add `void *mirror = nullptr;` to `Memory::Region`. It's a `void *` so `Memory.h` doesn't need to know about D3D12: the memory side and the GPU side stay separate, and only `Gpu.cpp` knows what a mirror is.

**Made on first use:** many regions never reach the GPU at all. Creating mirrors lazily means they cost nothing, not even GPU address space.

**Size rounded up to whole tiles:** a region of 100 KiB gets a mirror of 128 KiB. The extra 28 KiB is never addressed.

### Mapping tiles in runs

```cpp
static SRWLOCK g_tileLock = SRWLOCK_INIT;   // guards the pool
static ID3D12Heap *g_pool;
static UINT g_poolNext = POOL_TILES;        // "full": the first use makes a heap

// Gives tiles [first, last] of `m` VRAM: one UpdateTileMappings per run of
// unmapped tiles (split where a pool heap runs out). Region locked.
static void MapTiles(Memory::Region &r, Mirror &m, UINT first, UINT last) {
  for (UINT t = first; t <= last;) {
    if (m.mapped[t]) {
      t++;
      continue;
    }
    UINT end = t;   // the run of unmapped tiles starting at t
    while (end + 1 <= last && !m.mapped[end + 1]) end++;
    AcquireSRWLockExclusive(&g_tileLock);
    while (t <= end) {
      if (g_poolNext == POOL_TILES) {   // this heap is used up: a new one
        D3D12_HEAP_DESC hd{UINT64(POOL_TILES) * TILE, {D3D12_HEAP_TYPE_DEFAULT},
                           D3D12_DEFAULT_RESOURCE_PLACEMENT_ALIGNMENT, D3D12_HEAP_FLAG_ALLOW_ONLY_BUFFERS};
        device->CreateHeap(&hd, IID_PPV_ARGS(&g_pool));
        g_poolNext = 0;
      }
      UINT n = std::min(end - t + 1, POOL_TILES - g_poolNext), start = g_poolNext;
      g_poolNext += n;
      D3D12_TILED_RESOURCE_COORDINATE at{t, 0, 0, 0};
      D3D12_TILE_REGION_SIZE size{n, FALSE, 0, 0, 0};
      D3D12_TILE_RANGE_FLAGS flags = D3D12_TILE_RANGE_FLAG_NONE;
      queue->UpdateTileMappings(m.buffer, 1, &at, &size, g_pool, 1, &flags, &start, &n,
                                D3D12_TILE_MAPPING_FLAG_NONE);
      for (UINT x = t; x < t + n; x++) {
        m.mapped[x] = 1;
        Memory::Mark(r, x);   // fresh VRAM holds garbage: fill it from title memory (Part 3)
      }
      t += n;
    }
    ReleaseSRWLockExclusive(&g_tileLock);
  }
}
```

- **Runs, again:** a vertex buffer of 4 MiB needs 64 tiles. One `UpdateTileMappings` for all of them is far cheaper than 64 calls, each of which costs a trip into the driver.
- **The inner loop** handles a run that doesn't fit in the current heap: map what fits, start a new heap, map the rest.
- **`g_tileLock`:** two regions on two threads can map tiles at once; the pool is shared, so it needs its own lock. It's held only around pool bookkeeping and the call.

---

## Part 3: Fresh tiles must be filled

A freshly mapped tile contains **whatever was in that VRAM before**, but the title's bytes at those addresses might have been written long ago. And there's a subtler trap. If the region was **scanned while the tile wasn't mapped** (lab 09 skips unmapped blocks, since there's nowhere to copy them), write watch was **reset** for those pages. The scan "used up" the record of the write, so write watch will never report it again.

So write watch can't be what fills new tiles. Instead, **a fresh tile marks its block**, and the next upload copies every marked block whatever write watch says. That's the `B_DIRTY` flag from lab 06's table, and a list of marked blocks so we don't have to scan the whole flag array:

```cpp
// Memory.h, in Region:
  std::vector<uint32_t> marked;   // blocks with B_DIRTY, each once

void Mark(Region &r, uint32_t b);   // B_DIRTY, listed once. Region locked.

// Memory.cpp
void Mark(Region &r, uint32_t b) {
  if (r.block[b] & B_DIRTY) return;
  r.block[b] |= B_DIRTY;
  r.marked.push_back(b);
}
```

And `DirtyBlocks` (lab 05) now returns write watch's blocks **plus** the marked ones, sorted, each once, and clears the marks:

```cpp
void DirtyBlocks(Region &r, std::vector<uint32_t> &blocks) {
  if (r.watched && !r.trapped) {
    // ... the GetWriteWatch part from lab 05, unchanged, except:
    //     skip blocks already marked, they're added below:
    //     if (!(r.block[b] & B_DIRTY)) blocks.push_back(b);
  }
  if (r.marked.empty()) return;
  for (uint32_t b : r.marked) {
    r.block[b] &= ~B_DIRTY;
    blocks.push_back(b);
  }
  r.marked.clear();
  std::sort(blocks.begin(), blocks.end());
  blocks.erase(std::unique(blocks.begin(), blocks.end()), blocks.end());
}
```

Why a list *and* a flag? The flag makes `Mark` idempotent: marking twice lists once. The list makes `DirtyBlocks` cost proportional to the marks, not to the region's size. A 1 GiB region has 16,384 blocks, and scanning them every submission to find three marks would undo lab 06's savings.

This was the worst bug in the fork's first version: fresh tiles weren't filled, so the GPU read garbage wherever it touched memory the CPU had written before the GPU first looked.

---

## Part 4: `Translate`

```cpp
// Gpu.h
// The GPU address of title address `a`, with tiles mapped for [a, a + bytes);
// 0 if `a` is in no region.
uint64_t Translate(const void *a, size_t bytes);
// The same as a resource and offset, for copy commands.
bool Locate(const void *a, size_t bytes, ID3D12Resource **resource, uint64_t *offset);
```

```cpp
uint64_t Translate(const void *a, size_t bytes) {
  Memory::Region *r = Memory::Find(a);
  if (!r) return 0;
  size_t off = (const uint8_t *)a - r->base;
  UINT first = UINT(off / TILE), last = UINT((off + (bytes ? bytes : 1) - 1) / TILE);
  // The common case: mirror made, tiles mapped. A shared look is enough,
  // and lets every recording thread through at once.
  AcquireSRWLockShared(&r->lock);
  auto *m = (Mirror *)r->mirror;
  bool ready = m != nullptr;
  for (UINT t = first; ready && t <= last; t++) ready = m->mapped[t];
  ReleaseSRWLockShared(&r->lock);
  if (ready) return m->gpu + off;
  // Otherwise: exclusively, make what's missing.
  AcquireSRWLockExclusive(&r->lock);
  Mirror &mm = MirrorOf(*r);
  MapTiles(*r, mm, first, last);
  ReleaseSRWLockExclusive(&r->lock);
  return mm.gpu + off;
}

bool Locate(const void *a, size_t bytes, ID3D12Resource **resource, uint64_t *offset) {
  if (!Translate(a, bytes)) return false;
  Memory::Region *r = Memory::Find(a);
  *resource = ((Mirror *)r->mirror)->buffer;
  *offset = (const uint8_t *)a - r->base;
  return true;
}
```

And one more job for `MirrorOf`: every region with a mirror goes on a list, which lab 09 refreshes before **every** submission:

```cpp
// Every region with a mirror: what Execute refreshes (lab 09).
static SRWLOCK g_mirroredLock = SRWLOCK_INIT;
static std::vector<Memory::Region *> g_mirrored;

// at the end of MirrorOf, after r.mirror = m:
  AcquireSRWLockExclusive(&g_mirroredLock);
  g_mirrored.push_back(&r);
  ReleaseSRWLockExclusive(&g_mirroredLock);
```

### Reading it

- **`bytes ? bytes : 1`:** a zero-length request still names one address, so it needs the tile under it.
- **Two-step locking, shared then exclusive:** `Translate` is called for every address the title gives the GPU, thousands per frame, mostly for memory already mapped. A shared lock lets all recording threads through together. Only the rare first use takes the exclusive path.
- **Why refresh *every* mirrored region, not just the ones translated since the last submission?** That sounds cheaper, and it was the fork's first design. But it has a race. The title records command lists on several threads and submits on another. A list recorded *while* a submission is being prepared can translate a region just after that submission took its list, and be submitted only with the *next* one. If that region isn't translated again in between, it's never refreshed for that list, and CPU writes to it are silently missed. Refreshing all mirrored regions removes the question entirely. It's cheap, because quiet regions get trapped (lab 06), and a trapped region costs nothing to "refresh".
- **Lock order:** `MirrorOf` runs with the region's lock held and then takes `g_mirroredLock`. So anyone who holds `g_mirroredLock` must **not** take a region lock while holding it, or two threads could each hold the lock the other wants. Lab 09 copies the list and releases `g_mirroredLock` before touching any region. **Decide the order of your locks once, and never take them the other way round.**

> **Exercise 4.1:** two threads call `Translate` for the same never-used region at the same time. Walk through it: how many mirrors get created, and how many times is the region put on `g_mirrored`?

---

## Part 5: Prove it

```cpp
  TEST_METHOD(TranslateIsOneSubtraction) {
    Gpu::Init();
    Memory::Region *r = Watched(4 << 20);
    uint64_t a = Gpu::Translate(r->base, 1);
    uint64_t b = Gpu::Translate(r->base + 123456, 1);
    Assert::AreNotEqual(0ull, a);
    Assert::AreEqual(a + 123456, b, L"same layout as the region");
    Assert::AreEqual(0ull, Gpu::Translate((void *)0x1000, 1), L"not ours");
    Memory::Remove(r->base);   // freed, or lab 09's Execute refreshes it in every later test
    VirtualFree(r->base, 0, MEM_RELEASE);
  }

  TEST_METHOD(TilesAreMappedOnceAndMarked) {
    Gpu::Init();
    Memory::Region *r = Watched(4 << 20);
    uint64_t before = Memory::stats.tilesMapped;
    Gpu::Translate(r->base + 10 * Memory::BLOCK, 3 * Memory::BLOCK);   // tiles 10-12
    Assert::AreEqual(before + 3, uint64_t(Memory::stats.tilesMapped));
    Gpu::Translate(r->base + 11 * Memory::BLOCK, 10);                   // already mapped
    Assert::AreEqual(before + 3, uint64_t(Memory::stats.tilesMapped));
    std::vector<uint32_t> blocks;
    AcquireSRWLockExclusive(&r->lock);
    Memory::DirtyBlocks(*r, blocks);
    ReleaseSRWLockExclusive(&r->lock);
    Assert::AreEqual(size_t(3), blocks.size(), L"fresh tiles are filled even though nothing was written");
    Memory::Remove(r->base);
    VirtualFree(r->base, 0, MEM_RELEASE);
  }
```

Add `tilesMapped` and `tileCalls` to `Memory::Stats`, and count them in `MapTiles`. Data actually arriving in the mirror is tested in lab 09, once `Execute` exists.

---

## Done when

- [ ] `Init` checks the tiled-resources tier;
- [ ] mirrors are made on first use, tiles mapped in runs from 256 MiB pool heaps;
- [ ] fresh tiles mark their blocks, and `DirtyBlocks` returns marked blocks;
- [ ] `Translate` and `Locate` work, with a shared-lock fast path;
- [ ] `Lab08` tests pass, including your one-tile-of-a-gigabyte experiment.

---

## Answers

<details>
<summary>Exercise 0.1</summary>

The offset is `0x5'0012'3456 − 0x5'0000'0000 = 0x12'3456`, so the GPU address is `0x1'2340'0000'0000 + 0x12'3456 = 0x1'2340'0012'3456`. The tile is `0x123456 / 0x10000 = 0x12`, tile 18.
</details>

<details>
<summary>Exercise 4.1</summary>

Both find the region and fail the fast path (no mirror). Both try to take the lock exclusively, and one gets it first: it creates the mirror (listing the region on `g_mirrored`), maps the tiles and releases. The second then gets the lock and finds everything in place: `MirrorOf` returns the existing mirror without listing it again, and `MapTiles` skips mapped tiles. So one mirror, listed once. The exclusive lock makes "check, then create" one step. Without it, both threads could create a mirror, and one would leak, with tiles the other never knew about.
</details>
