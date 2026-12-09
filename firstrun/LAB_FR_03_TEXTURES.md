# Lab FR-03: Textures from title memory

**Goal:** textures the title fills from the CPU (loaded art, gradient ramps, the font atlas it draws glyphs into as it needs them) reach the host textures its draws sample. The title's memory holds them in the console's layout; you compare, detile and copy them when a list that reads them is submitted, and never copy over what the GPU wrote.

**Time:** 1–1½ days.

**You'll touch:** `src/HLE/D3D12X.cpp`, `WolfhoundTests/FirstRunTests.cpp`.

**Before you start:** lab 02; GPU lab 03 (resources over title memory, host textures), GPU lab 05 (layouts and `Detile`), the shader labs' `MakeView`; the Changes chapter's *Linear layouts are copied a row at a time*.

---

## Part 0: What's missing

Press through to the brightness screen and save a frame (lab 07 has the tools; shader lab 06's `WOLFHOUND_FRAME_DUMP` will do). The layout is right, and the colours aren't: the backgrounds are flat where they should be gradients, and the text is blocks or nothing.

Since GPU lab 03, a texture is two things: the title's memory, where the title's CPU code writes it in the console's layout, and a **host texture** of the same shape, which host draws sample. Nothing has ever copied one into the other. For render targets that's right: the GPU writes them, and the host texture is the truth. For everything the CPU writes, the host texture is still zeros.

List what the screens sample (lab 07's `WOLFHOUND_DRAWS_AT` does it; for now, log the resource behind each image view in `MakeView`):

| Texture | Format | Layout | What it is |
|---|---|---|---|
| 256×1 | R32G32B32A32_FLOAT (2) | linear | colour ramps: the gradients |
| 2048×2048 | A8_UNORM (65) | linear | the font atlas: glyphs are drawn into it as text needs them |
| 2048×1024, 32×64, 64×64 | BC7 (98), BC3 (77) | tiled | button prompts and icons |
| 3840×2160 | various | tiled | render targets: the GPU's |

---

## Part 1: Who writes a texture

A copy from title memory is only right for a texture the GPU doesn't write. Give each resource three fields:

```cpp
  bool gpuWritten;                  // a target or UAV: the host texture is the truth
  uint64_t contentHash;             // the title memory as last copied to the host texture
  uint64_t checkedFrame;            // the frame it was last compared in
```

and set `gpuWritten` wherever the GPU writes one: when a draw binds it as a render target (in `HostDraw`'s target loop), when a list clears it (`ListClearRtv`, `ListClearDsv`), and when a program writes it as a UAV (lab 05). Once set, it stays: a texture that was ever a target is the GPU's.

---

## Part 2: One copy

`Refresh` brings one resource's host texture up to date, recording the copy into a list it's given:

```cpp
static void Refresh(ID3D12GraphicsCommandList *l, Resource *r) {
  static const bool say = Saying("WOLFHOUND_TEXTURES");
  if(r->gpuWritten || !r->address || !r->host || !r->bytes || r->bytes > (256ull << 20)) return;   // (and say why)
  uint64_t frame = FrameNow();
  // compared at each submission that reads them; big ones (video frames) once a frame
  if(r->bytes > (1ull << 20) && r->checkedFrame == frame + 1) return;
  r->checkedFrame = frame + 1;
  // read as the title would: memory the GPU wrote comes back to the CPU
  // through the memory system's faults
  uint64_t hash;
  if(!HashTitleMemory(r->address, size_t(r->bytes), &hash)) return;   // (and say so, once)
  if(hash == r->contentHash) return;
```

A hash of every byte decides whether anything changed. It's cheap next to the copy (one pass over the bytes, no allocation), and it's exact: nothing the title can do to its memory gets past it. Any 64-bit mix will do:

```cpp
static uint64_t Hash(const uint8_t *p, size_t n) {
  uint64_t h = 0x9E3779B97F4A7C15ull ^ n;
  size_t k = 0;
  for(; k + 8 <= n; k += 8) {
    uint64_t w;
    memcpy(&w, p + k, 8);
    h = (h ^ w) * 0x100000001B3ull;
    h ^= h >> 29;
  }
  for(; k < n; k++) h = (h ^ p[k]) * 0x100000001B3ull;
  return h;
}
```

Then the layout, from the resource's description, exactly as GPU lab 05's `XGTextureAddressComputer` makes it:

```cpp
  const D3D12_RESOURCE_DESC &d = r->desc;
  Gfx10::Dimension dim = d.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE1D   ? Gfx10::Dimension::Tex1d
                         : d.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE2D ? Gfx10::Dimension::Tex2d
                                                                             : Gfx10::Dimension::Tex3d;
  Gfx10::Swizzle swizzle;
  Gfx10::Texture t;
  if(!Gfx10::SwizzleOf(uint32_t(d.Layout), dim, uint32_t(d.Flags), &swizzle) ||
     !Gfx10::MakeTexture(dim, uint32_t(d.Width), d.Height, d.DepthOrArraySize, d.MipLevels, uint32_t(d.Format),
                         d.SampleDesc.Count, swizzle, &t) ||
     !t.planes[0].Addressable()) {
    // say "format F in swizzle mode S: not copied from title memory yet", once per pair
    r->contentHash = hash;
    return;
  }
```

and the copy: the host texture's own footprints (`GetCopyableFootprints`) size an upload buffer; every subresource is detiled into its footprint; then one `CopyTextureRegion` per subresource, with the host texture in `COPY_DEST` around them:

```cpp
  D3D12_RESOURCE_DESC host = r->host->GetDesc();
  UINT subresources = host.MipLevels * (host.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE3D ? 1 : host.DepthOrArraySize);
  std::vector<D3D12_PLACED_SUBRESOURCE_FOOTPRINT> feet(subresources);
  std::vector<UINT> rows(subresources);
  UINT64 total = 0;
  HostDevice()->GetCopyableFootprints(&host, 0, subresources, 0, feet.data(), rows.data(), nullptr, &total);
  D3D12_HEAP_PROPERTIES heap = {D3D12_HEAP_TYPE_UPLOAD};
  D3D12_RESOURCE_DESC b = {D3D12_RESOURCE_DIMENSION_BUFFER, 0, total, 1, 1, 1, DXGI_FORMAT_UNKNOWN, {1, 0},
                           D3D12_TEXTURE_LAYOUT_ROW_MAJOR, D3D12_RESOURCE_FLAG_NONE};
  ID3D12Resource *upload = nullptr;
  if(FAILED(HostDevice()->CreateCommittedResource(&heap, D3D12_HEAP_FLAG_NONE, &b, D3D12_RESOURCE_STATE_GENERIC_READ,
                                                  nullptr, IID_PPV_ARGS(&upload))))
    return;
  uint8_t *at = nullptr;
  upload->Map(0, nullptr, (void **)&at);
  const Gfx10::Layout &layout = t.planes[0];
  for(UINT s = 0; s < subresources; s++) {
    UINT mip = s % host.MipLevels, slice = s / host.MipLevels;
    layout.Detile(r->address + t.planeOffset[0], mip, slice, at + feet[s].Offset, feet[s].Footprint.RowPitch,
                  size_t(feet[s].Footprint.RowPitch) * rows[s]);
  }
  upload->Unmap(0, nullptr);
  Around(l, r->host, D3D12_RESOURCE_STATE_COPY_DEST, true);
  for(UINT s = 0; s < subresources; s++) {
    D3D12_TEXTURE_COPY_LOCATION to = {r->host, D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX, {}};
    to.SubresourceIndex = s;
    D3D12_TEXTURE_COPY_LOCATION from = {upload, D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT, {}};
    from.PlacedFootprint = feet[s];
    l->CopyTextureRegion(&to, 0, 0, 0, &from, nullptr);
  }
  Around(l, r->host, D3D12_RESOURCE_STATE_COPY_DEST, false);
  r->contentHash = hash;
  std::lock_guard<std::mutex> hold(uploadLock);
  uploads.push_back({frame, upload});
  while(!uploads.empty() && uploads.front().first + 8 < frame) {
    uploads.front().second->Release();
    uploads.pop_front();
  }
}
```

Block-compressed formats detile by blocks (GPU lab 05's element is a 4×4 block), and the host's footprint is in blocks too, so they need nothing extra. An upload buffer must outlive the GPU's copy from it; the queues wait for their work (GPU lab 10), so eight frames is far more than enough, and simpler than tracking each one's fence.

---

## Part 3: When to compare

The obvious place is the draw: `MakeView` knows which resource an image view is, so compare and copy there, into the draw's own list. That gets the ramps and the icons right, and half the text: the screens' body text comes out with most letters missing, and the ones that show are always the same ones.

The atlas tells you why. Dump it (lab 07, `WOLFHOUND_TEXTURE_DUMP`) at each change: glyphs appear in it a few at a time, as text needs them. The title records a frame's text draws, *then* rasterises the glyphs that frame needs into the atlas, *then* submits. On the console the GPU reads the atlas when the list runs, after the glyphs are there. A copy recorded at the draw reads the atlas before them.

So a draw only notes what it reads, and the copies happen when the list is submitted. The list keeps a set of resources:

```cpp
struct Ours {
  std::vector<PendingWrite> writes;
  // Textures the list reads from title memory: copied to the host when the
  // list runs, as the console's GPU reads them then.
  std::vector<struct Resource *> reads;
  ...
};
```

cleared in `ListReset`; a draw (and a dispatch, lab 05) adds its sources after binding its views:

```cpp
static void ReadAtRun(List *self, const Bound &bound) {
  if(!self->ours) return;
  std::vector<Resource *> &reads = self->ours->reads;
  for(Resource *r : bound.sources)
    if(std::find(reads.begin(), reads.end(), r) == reads.end()) reads.push_back(r);
}
```

where `Bound::sources` is filled by `MakeView` beside `textures`, with the resource of each image view it makes:

```cpp
    if(std::find(bound->textures.begin(), bound->textures.end(), r->host) == bound->textures.end()) {
      bound->textures.push_back(r->host);
      bound->sources.push_back(r);
    }
```

At submission, the copies go in a list of their own that runs first:

```cpp
// The copies of what the lists read from title memory, as a list run first;
// null if none is needed. One at a time: the queues wait for their work.
static std::mutex refreshLock;

static ID3D12CommandList *Refreshes(UINT count, List *const *lists) {
  static ID3D12CommandAllocator *allocator;
  static ID3D12GraphicsCommandList *list;
  if(!allocator) {
    if(FAILED(HostDevice()->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&allocator))) ||
       FAILED(HostDevice()->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, allocator, nullptr, IID_PPV_ARGS(&list))))
      return nullptr;
    list->Close();
  }
  std::vector<Resource *> reads;
  for(UINT i = 0; i < count; i++)
    if(lists[i] && lists[i]->ours)
      for(Resource *r : lists[i]->ours->reads)
        if(std::find(reads.begin(), reads.end(), r) == reads.end()) reads.push_back(r);
  if(reads.empty()) return nullptr;
  allocator->Reset();
  list->Reset(allocator, nullptr);
  for(Resource *r : reads) Refresh(list, r);
  list->Close();
  return list;
}
```

and in `QueueExecute`, before the memory system's `Execute`:

```cpp
  std::lock_guard<std::mutex> hold(refreshLock);
  if(ID3D12CommandList *first = Refreshes(count, lists)) host.insert(host.begin(), first);
  uint64_t done = Gpu::Execute(host.data(), uint32_t(host.size()));
```

One allocator does, because `QueueExecute` waits for its work before it returns, and the lock keeps two queues from sharing it at once. Textures move to `COPY_DEST` and back to `COMMON` inside the copies list, so the lists after it find them as they left them.

(The text is now complete wherever its glyphs reach the atlas. The legal screens' body text still drops letters for a different reason; lab 07 finds it.)

---

## Part 4: Reading memory the GPU wrote

Some textures the CPU never writes and the GPU does, without being a target: a copy or a DirectStorage request puts them in title memory through the GPU, or through physical pages. Memory lab 10's rule holds here as everywhere: **GPU writes come back when the CPU looks**. A block the GPU wrote is no-access until a CPU read faults it back; so `Refresh` reads title memory exactly as the title would, and lets the fault handler do its job. What it mustn't do is ask `VirtualQuery` whether the page is readable first: a block the memory system holds back says `PAGE_NOACCESS`, and the texture would never be copied.

What it does check is that the memory is there at all: a texture can sit in a reservation with nothing committed (lab 06 is where such memory gets its pages). A read of that would fault with nobody to fix it:

```cpp
// Hash of title memory, false if it can't be read at all.
static bool HashTitleMemory(const uint8_t *p, size_t n, uint64_t *out) {
  if((uintptr_t)p < 0x10000) return false;
  // committed throughout; no access is fine (the memory system's)
  for(const uint8_t *at = p; at < p + n;) {
    MEMORY_BASIC_INFORMATION mbi;
    if(!VirtualQuery(at, &mbi, sizeof mbi) || mbi.State != MEM_COMMIT || (mbi.Protect & PAGE_GUARD)) return false;
    at = (const uint8_t *)mbi.BaseAddress + mbi.RegionSize;
  }
  __try {
    *out = Hash(p, n);
    return true;
  } __except(GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) {
    return false;
  }
}
```

The walk covers the whole texture, region by region: a texture can span regions with different states. The `__try` is a last guard for memory freed between the walk and the hash; the memory system's vectored handler runs before it, so a fault it can fix never reaches the `__except`. (`__try` can't share a function with C++ objects that have destructors, which is why it's in a function of its own.)

---

## Part 5: How often

Most textures change rarely, and a hash at every submission that reads them costs little. Big ones are another matter: lab 06 brings in the menu's background video, three linear R8 planes (3840×2160 and two of 1920×1080, 12 MB) that change every frame, read by several submissions a frame. Those are compared once a frame (`checkedFrame`), which is all a video needs; anything over 1 MiB gets that treatment. And their copy is a detile of linear memory, which GPU lab 05's `Walk` did a texel at a time: the Changes chapter's *Linear layouts are copied a row at a time* makes it a `memcpy` a row.

Run the title to the brightness screen: the gradients are there, the text is the title's font, and the button prompts are the console's buttons.

---

## Part 6: Tests

```cpp
// First-run lab 03: textures from title memory.
TEST_CLASS(LabFr03Textures) {
 public:
  TEST_METHOD(LinearRowsComeBackWhole) {
    Gfx10::Texture t;
    Assert::IsTrue(Gfx10::MakeTexture(Gfx10::Dimension::Tex2d, 100, 3, 1, 1, 61, 1, Gfx10::LINEAR, &t));
    const Gfx10::Layout &l = t.planes[0];
    std::vector<uint8_t> memory(size_t(l.size)), rows(100 * 3);
    for(size_t i = 0; i < memory.size(); i++) memory[i] = uint8_t(i * 13 + 1);
    Assert::IsTrue(l.Detile(memory.data(), 0, 0, rows.data(), 100, 0));
    for(uint32_t y = 0; y < 3; y++)
      for(uint32_t x = 0; x < 100; x++)
        Assert::AreEqual(int(memory[size_t(l.Offset(0, x, y, 0))]), int(rows[y * 100 + x]));
  }
};
```

---

## Exercises

**3.1** Why does a texture that was once a render target never get copied from title memory again, even if the CPU writes it later?

**3.2** The copies list runs before the title's lists in the same `Execute`. What if a list in that submission writes a texture (a target) that an earlier copy also wrote?

**3.3** Why is a whole-texture hash safe to use as "unchanged", where a sample of a few bytes wouldn't be?

---

## Done when

- [ ] resources know whether the GPU writes them;
- [ ] a texture the CPU writes is detiled and copied when a list that reads it is submitted, if it changed;
- [ ] title memory is read through the memory system's faults, and memory with no pages is skipped;
- [ ] the brightness screen's gradients, text and button prompts are right;
- [ ] the `LabFr03` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 3.1</summary>

Because its host texture holds what the GPU drew, and title memory doesn't: the GPU's writes to a render target go to the host texture, never back to title memory (that would need a readback every frame). A copy from title memory would overwrite the GPU's work with stale bytes. A texture used both ways would need the GPU's writes to come back to title memory first, which no screen here does.
</details>

<details>
<summary>Exercise 3.2</summary>

It can't: `Refresh` never copies a texture with `gpuWritten` set, and a texture becomes `gpuWritten` when it's recorded as a target, before any submission that draws to it. The copies list only touches textures no list writes.
</details>

<details>
<summary>Exercise 3.3</summary>

Because the title changes textures in small pieces: a glyph is a few hundred bytes of a 4 MB atlas. A sample of a few bytes would miss most glyphs, and a missed change shows as a missing letter until the sampled bytes happen to change too. A hash over every byte misses a change only on a 64-bit collision.
</details>
