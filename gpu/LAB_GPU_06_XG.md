# Lab GPU-06: The XG texture library

**Goal:** the title asks `xg_xs.dll`, the console's texture library, how to lay out its textures and to copy texels in and out of those layouts. Answer it from lab 05's layouts.

**Time:** ½–1 day.

**You'll touch:** new `src/HLE/Xg.cpp` (add it to both projects), `src/HLE/Hle.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 05 is done: `Gfx10` sizes and addresses textures, and the title stops at an import from `xg_xs.dll`.

---

## Part 0: What XG is for

D3D12.X creates textures. **XG** is the library that *describes* them without creating anything: given a resource description, it says which swizzle mode the console would pick, how big the texture is, where each mip and slice lies, and it copies a subresource between linear rows and the tiled layout. Titles use it in their tools and their streaming code: to size the files they write, and to place data into textures they map themselves (lab 03's resources at an address).

This title imports two functions:

| Function | What it does |
|---|---|
| `XGSuggestSwizzleMode(desc, flags, out)` | the layout field the library would choose |
| `XGCreateTextureComputer(desc, out)` | an object that answers everything else about one texture |

The binder logs both as missing (`[missing] xg_xs.dll!...`), and the title stops the first time it uses the computer it never got.

---

## Part 1: Suggesting a mode

The layout field is lab 05's encoding: `0x100 | mode`. When asked, the library picks the way `SwizzleOf` does with a zero layout:

```cpp
// xg_xs.dll: the console's texture layout library. The title asks it which
// swizzle mode a texture should use, how large it is, and where each mip and
// slice lies. Answered from Gfx10's layouts.
#include "Gfx10.h"
#include "Hle.h"
#include "Objects.h"
#include <Windows.h>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <d3d12.h>

namespace HLE {
namespace XG {

static constexpr uint32_t SWIZZLED = 0x100;
static constexpr uint32_t ROW_MAJOR = 1;
static constexpr uint32_t ALLOW_DEPTH_STENCIL = 2;
static constexpr uint32_t MIPS = 15;   // the layout record has room for 15

static Gfx10::Dimension DimensionOf(const D3D12_RESOURCE_DESC &d) {
  return d.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE1D   ? Gfx10::Dimension::Tex1d
         : d.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE3D ? Gfx10::Dimension::Tex3d
                                                             : Gfx10::Dimension::Tex2d;
}

// XGSuggestSwizzleMode(desc, flags, out layout): the mode the library picks,
// as a layout field (0x100 | mode).
static HRESULT WINAPI XGSuggestSwizzleMode(const D3D12_RESOURCE_DESC *desc, UINT, UINT *out) {
  if(!desc || !out) return E_INVALIDARG;
  Gfx10::Swizzle s;
  Gfx10::SwizzleOf(0, DimensionOf(*desc), uint32_t(desc->Flags), &s);
  *out = SWIZZLED | s;
  return S_OK;
}
```

---

## Part 2: The layout record

The computer's main method fills a record of `0x1b40` bytes that the title reads directly: the whole texture, then up to four planes, each with up to 15 mips. Its layout comes from the title's reads of it: every field below is one the title's code takes from a fixed offset.

```cpp

// The layout record the title reads (0x1b40 bytes).
struct MipOut {
  uint64_t size, offset, sliceSize;
  uint32_t pitchTexels, pitchBytes, alignment;
  uint32_t padded[3];       // width, height in elements, depth or array size
  uint32_t elements[2];
  uint32_t texels[2];
  uint32_t depthOrArray, samples, swizzle;
  uint64_t bankRotation[2];
  uint32_t sliceDepth, inTail;
  uint32_t tailPosition;    // a thick tail mip's start: x bits 0-10, y 11-21
};
struct PlaneOut {
  uint32_t usage;           // 1 data, 7 depth, 8 stencil
  uint64_t size, sliceSize, offset, alignment;
  uint32_t elementBytes, standardMips, tailMips;
  MipOut mips[MIPS];
};
struct LayoutOut {
  uint64_t size, alignment;
  uint32_t mips, planes;
  PlaneOut plane[4];
  uint32_t dimension;
};
```

The `static_assert` pins the three sizes; a field in the wrong place shows up as the wrong size before it shows up as a wrong texture.

A few fields need explaining:

- **`usage`** names a plane: 1 for colour data, 7 for depth, 8 for stencil. The library calls a depth plane "depth" only when there's stencil beside it or the texture has one mip; otherwise it's data.
- **`standardMips` and `tailMips`** split the chain at lab 05's `firstTailMip`.
- **A tail mip** is reported at 256-byte alignment, with the 256-byte swizzle mode of its kind (`TailSwizzle`), and its offset in the tail block. The render-target kind has no 256-byte mode on GFX10; the library reports 3 for it.
- **`tailPosition`** is for thick layouts, whose tail mips are placed by coordinate rather than offset: x in bits 0–10, y in bits 11–21.

Filling a mip:

```cpp

struct Computer {
  Objects::Object base;
  D3D12_RESOURCE_DESC desc;
  uint32_t mips;
  Gfx10::Texture texture;
};

// The mode a tail mip is reported in: the 256-byte one of its kind (3 for
// the render kind, which GFX10 lacks), the depth mode itself.
static uint32_t TailSwizzle(uint32_t s) {
  switch(s) {
  case 2: case 6: case 10: case 18: case 22: case 26: return Gfx10::SW_256B_D;
  case 23: case 27: return 3;
  case 24: return s;
  default: return Gfx10::SW_256B_S;
  }
}

static MipOut MipOf(const D3D12_RESOURCE_DESC &desc, const Gfx10::Layout &l, uint32_t i) {
  const Gfx10::Mip &m = l.mips[i];
  uint64_t bpe = l.desc.elementBytes;
  bool threeD = desc.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE3D;
  uint32_t array = desc.DepthOrArraySize ? desc.DepthOrArraySize : 1;
  MipOut out = {};
  out.pitchTexels = m.pitch * l.desc.block;
  out.pitchBytes = m.pitch * l.desc.elementBytes;
  out.padded[0] = m.pitch;
  out.padded[1] = m.rows;
  out.padded[2] = threeD ? m.depthPitch : array;
  out.elements[0] = m.width;
  out.elements[1] = m.height;
  uint64_t w = desc.Width >> i;
  uint32_t h = desc.Height >> i;
  out.texels[0] = w ? uint32_t(w) : 1;
  out.texels[1] = h ? h : 1;
  out.depthOrArray = threeD ? m.depth : array;
  out.samples = l.desc.samples;
  out.sliceDepth = l.blockDims[2];
  uint64_t slice = uint64_t(m.pitch) * m.rows * bpe;
  uint64_t depth = threeD ? m.depthPitch : 1;
  if(!m.inTail) {
    out.offset = m.offset;
    out.sliceSize = slice * l.desc.samples;
    out.size = out.sliceSize * depth;
    out.alignment = uint32_t(l.alignment);
    out.swizzle = l.desc.swizzle;
  } else {
    out.inTail = 1;
    out.alignment = 256;
    out.swizzle = TailSwizzle(l.desc.swizzle);
    if(l.thick) {
      out.sliceSize = l.alignment / l.blockDims[2];
      out.tailPosition = m.tailX | m.tailY << 11;
    } else {
      out.offset = m.tailOffset;
      out.sliceSize = slice;
    }
    out.size = out.sliceSize * depth;
  }
  return out;
}
```

`texels` are the mip's real size in texels (halved, at least 1), `elements` its size in elements, `padded` its size padded to whole blocks: three different numbers the title uses for three different things (copy sizes, element counts, and memory).

---

## Part 3: The computer object

The computer is an object with a method table, but not a COM object: its table starts with `AddRef` and `Release` at slots 0 and 1, with no `QueryInterface`. Build it the Wolfhound way, as DirectStorage's objects are: an `Objects::Table`, slots set by hand, and every slot not written logging itself as `[missing]`:

```cpp
static void **computerTable;

static void DestroyComputer(Objects::Object *object) {
  delete (Computer *)object;
}

// computer slot 0
static ULONG WINAPI ComputerAddRef(Computer *self) {
  Objects::Hold(&self->base);
  return ULONG(self->base.refs);
}

// computer slot 1
static ULONG WINAPI ComputerRelease(Computer *self) {
  ULONG left = ULONG(self->base.refs - 1);
  Objects::Drop(&self->base);
  return left;
}

// computer slot 2: the layout record.
static HRESULT WINAPI GetLayout(Computer *self, LayoutOut *out) {
  if(!out) return E_INVALIDARG;
  memset(out, 0, sizeof *out);
  const Gfx10::Texture &t = self->texture;
  out->size = t.size;
  out->alignment = t.alignment;
  out->mips = self->mips;
  out->planes = t.planeCount;
  out->dimension = self->desc.Dimension;
  // The library calls a depth plane "depth" only beside stencil or without mips.
  bool depth = (self->desc.Flags & ALLOW_DEPTH_STENCIL) && (t.planeCount > 1 || self->mips == 1);
  for(uint32_t p = 0; p < t.planeCount; p++) {
    const Gfx10::Layout &l = t.planes[p];
    PlaneOut &plane = out->plane[p];
    plane.usage = p == 1 ? 8 : depth ? 7 : 1;
    plane.size = l.size;
    plane.sliceSize = l.sliceSize;
    plane.offset = t.planeOffset[p];
    plane.alignment = l.alignment;
    plane.elementBytes = l.desc.elementBytes;
    plane.standardMips = l.firstTailMip;
    plane.tailMips = self->mips - l.firstTailMip;
    for(uint32_t i = 0; i < l.mips.size() && i < MIPS; i++) plane.mips[i] = MipOf(self->desc, l, i);
  }
  return S_OK;
}
```

`Objects::Table` puts `QueryInterface`, `AddRef` and `Release` in slots 0–2, because DirectStorage's objects are COM objects. The computer isn't, so slots 0 and 1 are replaced by its own `AddRef` and `Release`, which keep the count in the same `Objects::Object` header and free through `Objects::Drop`. Slot 2 is `GetLayout`, and the table's other slots stay as `Objects::Table` made them: each logs `[missing] XG texture computer slot N` and returns `E_NOTIMPL`.

What the other slots are, from how the title calls them, for when it asks:

| Slot | Method |
|---|---|
| 3, 4, 5 | a subresource's size, alignment, offset |
| 6, 7 | an element's offset; a coordinate's |
| 8, 9 | copy into / out of a subresource |
| 10, 11, 12 | 64 KiB tiling, a view's layout, the tiled layout |

---

## Part 4: Copies

The copies are lab 05's `Tile` and `Detile`, on the plane and subresource the title names:

```cpp
// computer slots 8 and 9: copies between linear rows and the tiled texture.
// (tiled base, plane, subresource, linear, row pitch, depth pitch) and
// (linear, plane, subresource, sample, tiled base, row pitch, depth pitch).
static const Gfx10::Layout *Subresource(Computer *self, UINT plane, UINT subresource, uint32_t *mip,
                                        uint32_t *slice) {
  if(plane >= self->texture.planeCount || !self->mips) return nullptr;
  *mip = subresource % self->mips;
  *slice = subresource / self->mips;
  return &self->texture.planes[plane];
}

static HRESULT WINAPI CopyIntoSubresource(Computer *self, uint8_t *tiled, UINT plane, UINT subresource,
                                          const uint8_t *linear, UINT rowPitch, UINT depthPitch) {
  uint32_t mip, slice;
  const Gfx10::Layout *l = Subresource(self, plane, subresource, &mip, &slice);
  if(!l || !tiled || !linear) return E_INVALIDARG;
  if(!l->Addressable()) return E_NOTIMPL;
  return l->Tile(tiled + self->texture.planeOffset[plane], mip, slice, linear, rowPitch, depthPitch)
             ? S_OK : E_INVALIDARG;
}

static HRESULT WINAPI CopyFromSubresource(Computer *self, uint8_t *linear, UINT plane, UINT subresource, UINT,
                                          const uint8_t *tiled, UINT rowPitch, UINT depthPitch) {
  uint32_t mip, slice;
  const Gfx10::Layout *l = Subresource(self, plane, subresource, &mip, &slice);
  if(!l || !tiled || !linear) return E_INVALIDARG;
  if(!l->Addressable()) return E_NOTIMPL;
  return l->Detile(tiled + self->texture.planeOffset[plane], mip, slice, linear, rowPitch, depthPitch)
             ? S_OK : E_INVALIDARG;
}
```

A subresource number counts mips first: `subresource = mip + slice * mips`, as in D3D12. `CopyFromSubresource` has a sample index the others don't; only single-sampled layouts are addressable, so it's always 0 here. A layout that can't be addressed (an XOR mode) refuses with `E_NOTIMPL` rather than writing texels to the wrong places.

---

## Part 5: Creating a computer, and the exports

```cpp
// XGCreateTextureComputer(desc, out).
static HRESULT WINAPI XGCreateTextureComputer(const D3D12_RESOURCE_DESC *desc, Computer **out) {
  if(!desc || !out) return E_INVALIDARG;
  if(desc->Dimension < D3D12_RESOURCE_DIMENSION_TEXTURE1D || desc->Width > 0xFFFFFFFFull) return E_INVALIDARG;
  Gfx10::Swizzle swizzle;
  Gfx10::Texture texture;
  if(!Gfx10::SwizzleOf(uint32_t(desc->Layout), DimensionOf(*desc), uint32_t(desc->Flags), &swizzle) ||
     !Gfx10::MakeTexture(DimensionOf(*desc), uint32_t(desc->Width), desc->Height, desc->DepthOrArraySize,
                         desc->MipLevels, uint32_t(desc->Format), desc->SampleDesc.Count, swizzle, &texture) ||
     texture.planes[0].mips.size() > MIPS) {
    fprintf(stderr, "[fail] XGCreateTextureComputer(%llux%u, format %d, layout 0x%x): no layout\n",
            (unsigned long long)desc->Width, desc->Height, desc->Format, desc->Layout);
    return E_INVALIDARG;
  }
  if(!computerTable) {
    // not an IUnknown: AddRef and Release from slot 0, then its own methods
    computerTable = Objects::Table("XG texture computer", 13, &DestroyComputer);
    Objects::SetSlot(computerTable, 0, (void *)&ComputerAddRef);
    Objects::SetSlot(computerTable, 1, (void *)&ComputerRelease);
    Objects::SetSlot(computerTable, 2, (void *)&GetLayout);
    Objects::SetSlot(computerTable, 8, (void *)&CopyIntoSubresource);
    Objects::SetSlot(computerTable, 9, (void *)&CopyFromSubresource);
  }
  Computer *c = new Computer{{computerTable, 1, "XG texture computer"}, *desc,
                             uint32_t(texture.planes[0].mips.size()), texture};
  *out = c;
  return S_OK;
}

extern const HleExport xgExports[] = {
  {"xg_xs.dll", "XGSuggestSwizzleMode", (void *)&XGSuggestSwizzleMode},
  {"xg_xs.dll", "XGCreateTextureComputer", (void *)&XGCreateTextureComputer},
};
extern const size_t xgExportCount = sizeof(xgExports) / sizeof(xgExports[0]);
}
}
```

The record has room for 15 mips; a texture with more (a 16,384-texel side has 15 mips, so only an invalid one has more) is refused.

Register the exports in `Hle.cpp`, next to the others:

```cpp
namespace XG { extern const HleExport xgExports[]; extern const size_t xgExportCount; }
...
  {XG::xgExports, XG::xgExportCount},
```

---

## Part 6: Run it

The title creates its texture computers, reads their layouts and moves on. Once in a while a slot it uses that we haven't written logs itself:

```
[missing] XG texture computer slot 10 (this ..., ...) -> E_NOTIMPL
```

Slot 10 asks for a 64 KiB-tiling variant of the layout. The title takes the refusal and uses the plain layout instead, so it can wait.

The next stop is back in the device: the title builds its **root signatures and pipelines**, the objects that describe how shaders are bound and run. That's lab 07.

---

## Part 7: Tests

```cpp
// GPU lab 06: the XG texture library.
TEST_CLASS(LabGpu06Xg) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

  static void *Computer(const D3D12_RESOURCE_DESC &d) {
    using Create = HRESULT(WINAPI *)(const D3D12_RESOURCE_DESC *, void **);
    auto create = (Create)HLE::HleFind("xg_xs.dll", "XGCreateTextureComputer");
    Assert::IsNotNull((void *)create);
    void *c = nullptr;
    Assert::AreEqual(S_OK, create(&d, &c));
    return c;
  }

  static D3D12_RESOURCE_DESC Texture(UINT width, UINT height, UINT16 mips, UINT64 layout) {
    D3D12_RESOURCE_DESC d = {};
    d.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
    d.Width = width;
    d.Height = height;
    d.DepthOrArraySize = 1;
    d.MipLevels = mips;
    d.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    d.SampleDesc.Count = 1;
    d.Layout = (D3D12_TEXTURE_LAYOUT)layout;
    return d;
  }

 public:
  TEST_METHOD(SuggestsTheLibrarysMode) {
    using Suggest = HRESULT(WINAPI *)(const D3D12_RESOURCE_DESC *, UINT, UINT *);
    auto suggest = (Suggest)HLE::HleFind("xg_xs.dll", "XGSuggestSwizzleMode");
    D3D12_RESOURCE_DESC d = Texture(256, 256, 1, 0);
    d.Flags = D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET;
    UINT layout = 0;
    Assert::AreEqual(S_OK, suggest(&d, 0, &layout));
    Assert::AreEqual(0x100u | 27u, layout, L"SW_64KB_R_X for a render target");
  }

  TEST_METHOD(TheLayoutRecordMatchesGfx10) {
    void *c = Computer(Texture(256, 256, 0, 0x109));
    std::vector<uint8_t> record(0x1b40);
    using GetLayout = HRESULT(WINAPI *)(void *, void *);
    Assert::AreEqual(S_OK, Slot<GetLayout>(c, 2)(c, record.data()));
    Assert::AreEqual(393216ull, *(uint64_t *)&record[0], L"lab 05's 256x256 chain");
    Assert::AreEqual(9u, *(uint32_t *)&record[16], L"mips");
    Assert::AreEqual(1u, *(uint32_t *)&record[20], L"planes");
    using Release = ULONG(WINAPI *)(void *);
    Assert::AreEqual(0ul, Slot<Release>(c, 1)(c));
  }

  TEST_METHOD(CopiesGoThroughTheTiledLayout) {
    void *c = Computer(Texture(64, 64, 1, 0x105));
    std::vector<uint8_t> rows(64 * 64 * 4), tiled(64 * 64 * 4), back(rows.size());
    for(size_t i = 0; i < rows.size(); i++) rows[i] = uint8_t(i * 13);
    using Into = HRESULT(WINAPI *)(void *, uint8_t *, UINT, UINT, const uint8_t *, UINT, UINT);
    using From = HRESULT(WINAPI *)(void *, uint8_t *, UINT, UINT, UINT, const uint8_t *, UINT, UINT);
    Assert::AreEqual(S_OK, Slot<Into>(c, 8)(c, tiled.data(), 0, 0, rows.data(), 64 * 4, 0));
    Assert::AreEqual(S_OK, Slot<From>(c, 9)(c, back.data(), 0, 0, 0, tiled.data(), 64 * 4, 0));
    Assert::IsTrue(rows == back);
    using Release = ULONG(WINAPI *)(void *);
    Slot<Release>(c, 1)(c);
  }

  TEST_METHOD(UnwrittenSlotsRefuse) {
    void *c = Computer(Texture(64, 64, 1, 0x105));
    using Any = HRESULT(WINAPI *)(void *);
    Assert::AreEqual(E_NOTIMPL, Slot<Any>(c, 10)(c));
    using Release = ULONG(WINAPI *)(void *);
    Slot<Release>(c, 1)(c);
  }
};
```

---

## Exercises

**6.1** Why can't the computer be one of lab 02's `D3D12X` objects, with a class in `vtable[-1]`?

**6.2** `GetLayout` reports a tail mip's `offset` as its offset **in the tail block**, while a standard mip's is from the slice's start. How would the title find a tail mip's address?

**6.3** The title calls slot 8 with a layout in an XOR mode and gets `E_NOTIMPL`. What does that tell you about what it was doing, and why is refusing better than copying with the non-XOR pattern?

---

## Done when

- [ ] `XGSuggestSwizzleMode` and `XGCreateTextureComputer` answer from `Gfx10`;
- [ ] the layout record is `0x1b40` bytes, filled per plane and mip;
- [ ] the computer is an `Objects::Table` object, and its unwritten slots log themselves;
- [ ] the title stops at root signatures and pipelines;
- [ ] all `LabGpu06` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 6.1</summary>

It could be, but nothing about it is D3D12: no console fields the title reads, no host object, no interfaces to answer. The `D3D12X` model exists for objects whose layout the title reads and which stand for host objects. XG's computer is a plain library object, the same kind as DirectStorage's, so it uses the same machinery, and its missing slots log the same way.
</details>

<details>
<summary>Exercise 6.2</summary>

The tail is the first block of each slice (lab 05: smallest first, tail at offset 0), so a tail mip's address is the slice's start plus its offset in the tail. The title knows it's a tail mip from `inTail`, and the slice's start from the plane's `sliceSize`.
</details>

<details>
<summary>Exercise 6.3</summary>

That it was copying texels into a render target or a depth buffer through the CPU, which is unusual (they're normally only written by the GPU). Copying with the non-XOR pattern would put every texel somewhere: the title's data would be scrambled with no error, which is far harder to find than a refusal in the log.
</details>
