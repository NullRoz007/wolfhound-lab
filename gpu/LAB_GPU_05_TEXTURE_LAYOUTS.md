# Lab GPU-05: The console's texture layouts

**Goal:** size every texture exactly as the console's GPU lays it out (its tiles, its padding, its mip tails), and be able to find any texel in that memory. The title checks its texture memory against these sizes, and later labs copy texels in and out of the layout.

**Time:** 2 days. This is the densest lab of the milestone: take it a part at a time, and run the tests after each.

**You'll touch:** new `include/Gfx10.h` and `src/Gpu/Gfx10.cpp` (add both to `Wolfhound.vcxproj` and `WolfhoundTests.vcxproj`), `src/HLE/D3D12X.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 04 is done: the title fills its descriptor heaps and stops in its own texture code.

---

## Part 0: Why packed sizes aren't enough

Lab 03 sized a texture by adding up its mips, packed, rounded to 64 KiB. The console's GPU (RDNA2, the "GFX10.3" generation) doesn't store textures packed. It stores them **tiled**: memory is cut into blocks (256 bytes, 4 KiB or 64 KiB), each block holds a small rectangle of texels in an order that keeps neighbours close, and every mip is padded out to whole blocks. Small mips share one block, the **mip tail**.

The title knows all of that. It reads a texture's size from `GetResourceAllocationInfo` (lab 03) and carves its pools by it, and it computes where mips start to stream data into them. When our sizes are smaller than the console's, the title's own checks fail; when they're larger, its pools overflow.

So we need the console's layout rules. They are public: AMD publishes the address library its drivers use (**addrlib**), and it ships with Mesa under `src/amd/addrlib`. This lab ports the part of it that sizes and addresses GFX10 textures. The functions it follows are named in the code, so you can check each step against the original.

---

## Part 1: Vocabulary

**Element.** The unit the layout counts in: one texel, or one 4×4 block of a block-compressed format (BC1–BC7). A 1024×1024 BC1 texture is 256×256 elements of 8 bytes.

**Swizzle mode.** How a texture is tiled. The hardware numbers them; the ones that matter here:

| Mode | Number | Block | Kind |
|---|---|---|---|
| `LINEAR` | 0 | none | rows of elements, pitch aligned to 256 bytes |
| `SW_256B_S`, `_D` | 1, 2 | 256 B | standard, display |
| `SW_4KB_S`, `_D` | 5, 6 | 4 KiB | |
| `SW_64KB_S`, `_D` | 9, 10 | 64 KiB | |
| `SW_64KB_S_T`, `_D_T` | 17, 18 | 64 KiB | with a tiled-resource pattern |
| `SW_4KB_S_X`, `_D_X`, `_R_X` | 21–23 | 4 KiB | with pipe/bank XOR |
| `SW_64KB_Z_X`, `_S_X`, `_D_X`, `_R_X` | 24–27 | 64 KiB | Z for depth, R for render targets, with XOR |

**Standard** (S) and **display** (D) differ in the order texels take inside a block. **Z** order is for depth. **R** is the render-target order. **XOR** modes also mix the address with the pipe and bank bits of the GPU's memory system, which depends on the GPU's configuration: their *size* is known, but finding a texel needs that configuration.

**Block dimensions.** How many elements a block holds per side. A 64 KiB block of 4-byte elements holds 16,384 of them, as 128×128 for a 2D texture. **Thin** blocks are 2D (one depth); **thick** blocks are 3D, for volume textures in S or D modes.

**Mip tail.** Mips smaller than half a block don't each get blocks of their own: they're packed together into **one** block, at fixed offsets.

**Slice.** An array slice of a 2D texture, or a depth slice of a 3D one. Each slice stores its whole mip chain, **smallest first**: the tail block at offset 0, then the mips from small to large, mip 0 last.

---

## Part 2: The header

Create `include/Gfx10.h`:

```cpp
#pragma once
#include <cstdint>
#include <vector>

// Texture layouts of the console's GPU (RDNA2, GFX10.3): a texture's size and
// alignment, and where each mip starts. See Gfx10.cpp for the source.
namespace Gfx10 {

enum class Dimension { Tex1d, Tex2d, Tex3d };

// A swizzle mode, by its hardware number.
enum Swizzle : uint32_t {
  LINEAR = 0, SW_256B_S = 1, SW_256B_D = 2, SW_4KB_S = 5, SW_4KB_D = 6, SW_64KB_S = 9, SW_64KB_D = 10,
  SW_64KB_S_T = 17, SW_64KB_D_T = 18, SW_4KB_S_X = 21, SW_4KB_D_X = 22, SW_4KB_R_X = 23,
  SW_64KB_Z_X = 24, SW_64KB_S_X = 25, SW_64KB_D_X = 26, SW_64KB_R_X = 27,
};

// One plane of a texture.
struct Desc {
  Dimension dimension;
  uint32_t width, height;     // texels
  uint32_t depth;             // depth of a 3D texture, else the array size
  uint32_t mips;
  uint32_t elementBytes;      // 1, 2, 4, 8 or 16
  uint32_t block;             // texels per element side: 1, or 4 for block compression
  uint32_t samples;
  Swizzle swizzle;
};

struct Mip {
  uint32_t width, height, depth;      // elements
  uint32_t pitch, rows, depthPitch;   // padded elements
  uint64_t offset;                    // in the slice (0 in the tail)
  bool inTail;
  uint32_t tailOffset, tailX, tailY;  // in the tail block
};

struct Layout {
  Desc desc;
  uint32_t blockDims[3];      // block dimensions in elements
  bool thick;
  uint32_t slices;
  uint64_t sliceSize;
  uint64_t size;
  uint64_t alignment;
  uint32_t firstTailMip;      // mips.size() without a tail
  std::vector<Mip> mips;
  // Byte offsets inside a block of each element coordinate, per axis (x, y,
  // z); empty for linear layouts and for modes without addressing here.
  std::vector<uint32_t> pattern[3];

  // Linear, and the modes without pipe or bank XOR, single-sampled: the
  // modes Offset and the copies handle.
  bool Addressable() const;
  // Byte offset of element (x, y) of mip `mip` in array slice or depth slice z.
  uint64_t Offset(uint32_t mip, uint32_t x, uint32_t y, uint32_t z) const;
  // One subresource between tiled memory and linear rows: mip `mip` of array
  // slice `slice` (3D: every depth slice of the mip, slice 0). False if the
  // layout can't be addressed or the subresource doesn't exist.
  bool Tile(uint8_t *tiled, uint32_t mip, uint32_t slice, const uint8_t *linear, size_t rowPitch,
            size_t depthPitch) const;
  bool Detile(const uint8_t *tiled, uint32_t mip, uint32_t slice, uint8_t *linear, size_t rowPitch,
              size_t depthPitch) const;
};

// False for a description that makes no texture.
bool MakeLayout(const Desc &desc, Layout *out);

// A whole texture as the console allocates it: its planes (depth, then a
// stencil plane), placed one after the other.
struct Texture {
  uint64_t size;
  uint64_t alignment;
  Layout planes[2];
  uint64_t planeOffset[2];
  uint32_t planeCount;
};

// From a D3D12-style description: `format` is the DXGI number (with the
// console's own), `mips` 0 for the full chain. False for a format or shape
// with no layout here.
bool MakeTexture(Dimension dimension, uint32_t width, uint32_t height, uint32_t depthOrArray, uint32_t mips,
                 uint32_t format, uint32_t samples, Swizzle swizzle, Texture *out);

// The swizzle mode of a D3D12.X description's layout field: 0x100 | mode, 1
// linear, or 0 for the library's pick by dimension and flags. False for a
// layout field this doesn't know.
bool SwizzleOf(uint32_t layout, Dimension dimension, uint32_t flags, Swizzle *out);
}
```

`Layout` describes one plane; `Texture` is what the console allocates, which for a format with stencil is **two planes**: the depth, then the stencil as a separate plane of bytes, placed after it.

---

## Part 3: Linear layouts and the helpers

Create `src/Gpu/Gfx10.cpp`. It starts with addrlib's licence notice, which its terms require you to keep with code derived from it:

```cpp
// Texture layouts of the console's GPU (RDNA2, GFX10.3): size, alignment and
// mip placement.
//
// Units: an element is a texel, or a 4x4 block of a block-compressed format.
// The mips of one array slice are stored together, smallest first: the mip
// tail (the small mips sharing one block) at offset 0, mip 0 last.
//
// The algorithm follows AMD's address library (addrlib), as shipped in Mesa
// under src/amd/addrlib: block dimensions, mip placement and mip tails from
// gfx10addrlib.cpp and addrlib2.cpp (ComputeSurfaceInfoMacroTiled,
// ComputeThinBlockDimension, GetMipTailDim, GetMaxNumMipsInTail,
// HwlComputeSurfaceInfoLinear). addrlib carries this notice:
//
// Copyright (C) 2007-2026 Advanced Micro Devices, Inc. All rights reserved.
// SPDX-License-Identifier: MIT
//
// Permission is hereby granted, free of charge, to any person obtaining a
// copy of this software and associated documentation files (the "Software"),
// to deal in the Software without restriction, including without limitation
// the rights to use, copy, modify, merge, publish, distribute, sublicense,
// and/or sell copies of the Software, and to permit persons to whom the
// Software is furnished to do so, subject to the following conditions: the
// above copyright notice and this permission notice shall be included in all
// copies or substantial portions of the Software. THE SOFTWARE IS PROVIDED
// "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED.

#include "Gfx10.h"
#include <algorithm>
#include <cstring>
#include <utility>

namespace Gfx10 {

static constexpr uint32_t MAX_MIPS = 16;
// GFX10's image descriptors hold at most 16384 texels per side; the bound
// also keeps every size below within 64 bits.
static constexpr uint32_t MAX_EXTENT = 1 << 14;

// 256-byte micro tile dimensions by log2 element size, 2D and 3D.
static const uint32_t BLOCK_256_2D[5][2] = {{16, 16}, {16, 8}, {8, 8}, {8, 4}, {4, 4}};
static const uint32_t BLOCK_256_3D[5][3] = {{8, 4, 8}, {4, 4, 8}, {4, 4, 4}, {4, 2, 4}, {2, 2, 4}};
static const uint32_t BLOCK_1K_3D[5][3] = {{16, 8, 8}, {8, 8, 8}, {8, 8, 4}, {8, 4, 4}, {4, 4, 4}};

// log2 of the block size in bytes (0 for linear); -1 for modes GFX10 lacks.
static int BlockLog2(uint32_t s) {
  switch(s) {
  case 0: return 0;
  case 1: case 2: return 8;
  case 5: case 6: case 21: case 22: case 23: return 12;
  case 9: case 10: case 17: case 18: case 24: case 25: case 26: case 27: return 16;
  default: return -1;
  }
}
static bool Standard(uint32_t s) { return s == 1 || s == 5 || s == 9 || s == 17 || s == 21 || s == 25; }
static bool Display(uint32_t s) { return s == 2 || s == 6 || s == 10 || s == 18 || s == 22 || s == 26; }
static bool ZOrder(uint32_t s) { return s == 24; }

static bool Pow2(uint32_t v) { return v && !(v & (v - 1)); }
static uint32_t Log2(uint32_t v) { uint32_t n = 0; while(v >>= 1) n++; return n; }
static uint32_t CeilDiv(uint32_t a, uint32_t b) { return (a + b - 1) / b; }
static uint32_t RoundUp(uint32_t a, uint32_t b) { return CeilDiv(a, b) * b; }

// Elements along one side of mip `mip`, as data sees it: texels halve
// rounding down (to at least 1), then round up to whole elements.
static uint32_t Dim(uint32_t texels, uint32_t mip, uint32_t block) {
  uint32_t t = texels >> mip;
  return CeilDiv(t ? t : 1, block);
}

// For placement: addrlib halves mip 0's elements rounding up, which can be
// one more than Dim for odd sizes.
static uint32_t PaddedDim(uint32_t texels, uint32_t mip, uint32_t block) {
  return CeilDiv(CeilDiv(texels ? texels : 1, block), 1u << mip);
}

static Layout Linear(const Desc &d) {
  Layout l = {};
  l.desc = d;
  uint64_t bpe = d.elementBytes;
  uint32_t align = 256 / d.elementBytes;
  bool threeD = d.dimension == Dimension::Tex3d;
  uint64_t offset = 0;
  l.mips.resize(d.mips);
  for(uint32_t k = d.mips; k-- > 0;) {
    Mip &m = l.mips[k];
    uint32_t h = PaddedDim(d.height, k, d.block);
    m.width = Dim(d.width, k, d.block);
    m.height = Dim(d.height, k, d.block);
    m.depth = threeD ? Dim(d.depth, k, 1) : 1;
    m.pitch = RoundUp(PaddedDim(d.width, k, d.block), align);
    m.rows = h;
    m.depthPitch = threeD ? d.depth : 1;
    m.offset = offset;
    offset += uint64_t(m.pitch) * h * bpe;
  }
  l.blockDims[0] = align;
  l.blockDims[1] = l.blockDims[2] = 1;
  l.slices = d.depth;
  l.sliceSize = offset;
  l.size = offset * d.depth;
  l.alignment = 256;
  l.firstTailMip = d.mips;
  return l;
}
```

Two ways of halving a side, and the difference matters:

- `Dim` is the mip's **real** size: halve the texels, round down, at least 1, then whole elements. A 5-texel side's mip 1 is 2 texels.
- `PaddedDim` is what addrlib uses **for placement**: halve the **elements of mip 0**, rounding up. For a BC texture of 5×5 texels (2×2 elements), mip 1 is `ceil(2/2)` = 1 element by both, but for odd element counts the two differ by one, and the padded one decides the memory.

A linear layout pads each row to 256 bytes (`align` elements), stores the mips smallest first, and aligns to 256.

---

## Part 4: Tiled layouts

```cpp
static Layout Tiled(const Desc &d, uint32_t blockLog2) {
  Layout l = {};
  l.desc = d;
  uint32_t elementLog2 = Log2(d.elementBytes);
  uint64_t bpe = d.elementBytes;
  uint64_t blockBytes = 1ull << blockLog2;
  bool thick = d.dimension == Dimension::Tex3d && (Standard(d.swizzle) || Display(d.swizzle));
  uint32_t block[3];
  if(thick) {   // ComputeThickBlockDimension
    uint32_t amp = (blockLog2 - 10) / 3, rest = (blockLog2 - 10) % 3;
    const uint32_t *b = BLOCK_1K_3D[elementLog2];
    block[0] = b[0] << amp;
    block[1] = b[1] << (amp + rest / 2);
    block[2] = b[2] << (amp + (rest != 0));
  } else {      // ComputeThinBlockDimension
    uint32_t samplesLog2 = Log2(d.samples);
    uint32_t elementsLog2 = blockLog2 - elementLog2 - samplesLog2;
    bool wide = (samplesLog2 & 1) == 0 || (blockLog2 & 1) != 0;
    uint32_t w = (elementsLog2 + (wide ? 1 : 0)) / 2;
    block[0] = 1u << w;
    block[1] = 1u << (elementsLog2 - w);
    block[2] = 1;
  }
  uint32_t slices = RoundUp(d.depth, block[2]);
  bool threeD = d.dimension == Dimension::Tex3d;
  auto mipDepth = [&](uint32_t i) { return thick ? PaddedDim(d.depth, i, 1) : 1u; };
  auto depthOf = [&](uint32_t i) { return threeD ? Dim(d.depth, i, 1) : 1u; };
  uint32_t firstTailMip = d.mips;
  uint64_t sliceSize = 0;
  if(d.mips == 1) {
    Mip m = {};
    m.width = Dim(d.width, 0, d.block);
    m.height = Dim(d.height, 0, d.block);
    m.depth = depthOf(0);
    m.pitch = RoundUp(m.width, block[0]);
    m.rows = RoundUp(m.height, block[1]);
    m.depthPitch = threeD ? slices : 1;
    l.mips.push_back(m);
    sliceSize = uint64_t(m.pitch) * m.rows * bpe * d.samples;
  } else {
    // GetMipTailDim: the largest mip the tail takes.
    uint32_t tailMax[3] = {block[0], block[1], block[2]};
    if(thick) {
      switch(blockLog2 % 3) {
      case 0: tailMax[1] >>= 1; break;
      case 1: tailMax[0] >>= 1; break;
      default: tailMax[2] >>= 1; break;
      }
    } else {
      tailMax[0] >>= 1;
    }
    // GetMaxNumMipsInTail; 256-byte blocks have no tail.
    uint32_t effective = thick ? blockLog2 - (blockLog2 - 8) / 3 : blockLog2;
    uint32_t maxInTail = effective == 8 ? 0 : effective <= 11 ? 1 + (1u << (effective - 9)) : effective - 4;
    // dsMipmapHtileFix: 8- and 16-bit depth enter the tail as 32-bit.
    uint32_t fixed[3] = {tailMax[0], tailMax[1], tailMax[2]};
    if(ZOrder(d.swizzle) && elementLog2 <= 1) {
      fixed[0] /= BLOCK_256_2D[elementLog2][0] / BLOCK_256_2D[2][0];
      fixed[1] /= BLOCK_256_2D[elementLog2][1] / BLOCK_256_2D[2][1];
    }
    std::vector<uint64_t> sizes;
    for(uint32_t i = 0; i < d.mips; i++) {
      uint32_t w = PaddedDim(d.width, i, d.block), h = PaddedDim(d.height, i, d.block);
      if(w <= fixed[0] && h <= fixed[1] && d.mips - i <= maxInTail) {
        firstTailMip = i;
        sliceSize += blockBytes / block[2];
        break;
      }
      Mip m = {};
      m.pitch = RoundUp(w, block[0]);
      m.rows = RoundUp(h, block[1]);
      uint32_t depth = RoundUp(mipDepth(i), block[2]);
      uint64_t one = uint64_t(m.pitch) * m.rows * bpe;
      sliceSize += one;
      sizes.push_back(one * block[2]);
      m.width = Dim(d.width, i, d.block);
      m.height = Dim(d.height, i, d.block);
      m.depth = depthOf(i);
      m.depthPitch = threeD ? depth : 1;
      l.mips.push_back(m);
    }
    // Standard mips from the smallest up, after the tail block.
    uint64_t offset = firstTailMip < d.mips ? blockBytes : 0;
    for(uint32_t i = firstTailMip; i-- > 0;) {
      l.mips[i].offset = offset;
      offset += sizes[i];
    }
    uint32_t micro[2] = {thick ? BLOCK_256_3D[elementLog2][0] : BLOCK_256_2D[elementLog2][0],
                         thick ? BLOCK_256_3D[elementLog2][1] : BLOCK_256_2D[elementLog2][1]};
    uint32_t pitch = tailMax[0], rows = tailMax[1];
    for(uint32_t i = firstTailMip; i < d.mips; i++) {
      uint32_t m = maxInTail - 1 - (i - firstTailMip);
      uint32_t at = m > 6 ? 16u << m : m << 8;
      auto bits = [&](uint32_t from) {
        uint32_t v = 0;
        for(uint32_t b = 0; b < 6; b++) v |= ((at >> (from + 2 * b)) & 1) << b;
        return v;
      };
      uint32_t x = bits(9), y = bits(8);
      if(blockLog2 & 1) {
        std::swap(x, y);
        if(elementLog2 & 1) {
          y = (y << 1) | (x & 1);
          x >>= 1;
        }
      }
      Mip mip = {};
      mip.width = Dim(d.width, i, d.block);
      mip.height = Dim(d.height, i, d.block);
      mip.depth = depthOf(i);
      mip.pitch = pitch;
      mip.rows = rows;
      mip.depthPitch = thick ? RoundUp(mipDepth(i), BLOCK_256_3D[elementLog2][2]) : 1;
      mip.inTail = true;
      mip.tailOffset = at;
      mip.tailX = x * micro[0];
      mip.tailY = y * micro[1];
      l.mips.push_back(mip);
      pitch = std::max(pitch >> 1, micro[0]);
      rows = std::max(rows >> 1, micro[1]);
    }
  }
  // Thick layouts store each depth slab's chain together.
  uint64_t slab = thick ? block[2] : 1;
  l.blockDims[0] = block[0];
  l.blockDims[1] = block[1];
  l.blockDims[2] = block[2];
  l.thick = thick;
  l.slices = slices / block[2];
  l.sliceSize = sliceSize * slab;
  l.size = l.sliceSize * l.slices;
  l.alignment = blockBytes;
  l.firstTailMip = firstTailMip;
  return l;
}
```

Walk it with an example: a 256×256 texture of 4-byte texels, `SW_64KB_S`, full mip chain (9 mips).

1. **Block dimensions** (`ComputeThinBlockDimension`): the block holds `2^(16 - 2)` = 16,384 elements. Split the exponent 14 between x and y, x taking the extra bit when there is one: 2^7 × 2^7 = **128×128**.
2. **The tail's largest mip** (`GetMipTailDim`): half a block wide, a whole block tall: 64×128.
3. **How many mips the tail can hold** (`GetMaxNumMipsInTail`): for 64 KiB blocks, `16 - 4` = 12.
4. **Mips**: mip 0 is 256×256 (two blocks each way); mip 1 is 128×128 (one block); mip 2 is 64×64, which fits the tail and has at most 7 mips after it, so **mips 2–8 go in the tail**. `firstTailMip` = 2.
5. **Offsets**: the tail block at 0, then mip 1 at 64 KiB, then mip 0 at 128 KiB. The slice is 64 KiB + 64 KiB + 256 KiB = 384 KiB.

Inside the tail each mip has a fixed offset, from addrlib's table of `16 << m` or `m << 8` bytes; its x and y position in the block come from the offset's bits, which is what the `bits` lambda decodes.

Thick blocks (volume textures in S or D modes) do the same in three dimensions, and store each **slab** of `block[2]` depth slices with its whole chain.

---

## Part 5: Finding a texel

Sizes are enough for the title's checks. Copying texels in and out of a texture (lab 06) also needs **where each one is**. Inside a block, the address bits of the element come from its x, y and z bits in a fixed order:

```cpp
// 256-byte micro tile patterns by log2 of the element size: for each address
// bit, the element coordinate bit it takes (x0, y1, z0...), "--" for bits
// inside an element. Thin S, thin D, thick S (also the D 3D modes). From
// addrlib's GFX10_SW_256_S_RBPLUS, GFX10_SW_256_D_RBPLUS and
// GFX10_SW_4K_S3_RBPLUS patterns; larger blocks add bits Y, X (thin) or
// Y, X, Z (thick) in turn.
static const char *const MICRO[3][5] = {
  {"x0x1x2x3y0y1y2y3", "--x0x1x2y0y1y2x3", "----x0x1y0y1y2x2", "------x0y0y1x1x2", "--------y0y1x0x1"},
  {"x0x1x2y1y0y2x3y3", "--x0x1x2y0y1y2x3", "----x0x1y0y1x2y2", "------x0y0x1x2y1", "--------x0y0x1y1"},
  {"x0x1z0y0z1y1x2z2", "--x0z0y0z1y1x1z2", "----x0y0z0y1x1z1", "------x0z0y0x1z1", "--------z0y0x0z1"},
};

// For each axis, the byte offsets inside a block of coordinates 0..2^bits.
static void MakePattern(int kind, uint32_t elementLog2, uint32_t blockLog2, std::vector<uint32_t> out[3]) {
  std::vector<uint32_t> bits[3];
  const char *micro = MICRO[kind][elementLog2];
  for(uint32_t bit = 0; bit < 8; bit++) {
    char axis = micro[2 * bit];
    if(axis != 'x' && axis != 'y' && axis != 'z') continue;
    std::vector<uint32_t> &to = bits[axis == 'x' ? 0 : axis == 'y' ? 1 : 2];
    uint32_t index = uint32_t(micro[2 * bit + 1] - '0');
    if(to.size() <= index) to.resize(index + 1, 0);
    to[index] = bit;
  }
  static const int thin[] = {1, 0}, thick[] = {1, 0, 2};
  const int *order = kind == 2 ? thick : thin;
  int count = kind == 2 ? 3 : 2;
  for(uint32_t bit = 8, i = 0; bit < blockLog2; bit++, i++) bits[order[i % count]].push_back(bit);
  for(int a = 0; a < 3; a++) {
    out[a].assign(size_t(1) << bits[a].size(), 0);
    for(uint32_t c = 0; c < out[a].size(); c++) {
      uint32_t v = 0;
      for(size_t i = 0; i < bits[a].size(); i++) v |= ((c >> i) & 1) << bits[a][i];
      out[a][c] = v;
    }
  }
}

bool Layout::Addressable() const {
  return desc.swizzle == LINEAR || !pattern[0].empty();
}

uint64_t Layout::Offset(uint32_t mip, uint32_t x, uint32_t y, uint32_t z) const {
  const Mip &m = mips[mip];
  uint32_t slice = thick ? z / blockDims[2] : z, inner = thick ? z % blockDims[2] : 0;
  uint64_t base = uint64_t(slice) * sliceSize + m.offset;
  if(desc.swizzle == LINEAR) return base + (uint64_t(y) * m.pitch + x) * desc.elementBytes;
  uint32_t log2 = Log2(uint32_t(alignment));
  if(m.inTail) {
    x += m.tailX;
    y += m.tailY;
  }
  uint64_t rows = uint64_t(y / blockDims[1]) * (m.pitch / blockDims[0]);
  return base + (rows << log2) + pattern[1][y % blockDims[1]] + pattern[2][inner] +
         (uint64_t(x / blockDims[0]) << log2) + pattern[0][x % blockDims[0]];
}
```

Read the pattern strings as address bits from the lowest: `"x0x1x2x3y0y1y2y3"` (1-byte elements, standard) says address bit 0 is x bit 0, bit 4 is y bit 0, and so on. `--` marks the bits inside a multi-byte element. Blocks larger than 256 bytes add bits in turn: y, then x, for thin blocks. `MakePattern` turns that into three tables, one per axis, of the byte offset each coordinate contributes. `Offset` then adds them up: which block row, which block in the row, and the offsets inside the block.

Only modes without pipe/bank XOR are addressed here (numbers below 16), and only single-sampled textures: the XOR modes need the console GPU's own configuration, and multisampled textures interleave samples. `Addressable` says whether a layout can be addressed, and nothing tries the others.

```cpp
static bool Walk(const Layout &l, const uint8_t *from, uint8_t *to, bool detile, uint32_t mip, uint32_t slice,
                 size_t rowPitch, size_t depthPitch) {
  if(mip >= l.mips.size() || !l.Addressable()) return false;
  const Mip &m = l.mips[mip];
  bool threeD = l.desc.dimension == Dimension::Tex3d;
  if(threeD ? slice != 0 : slice >= l.slices) return false;
  uint32_t n = l.desc.elementBytes;
  // linear: a row's elements are together, so a row at a time
  bool linear = l.pattern[0].empty();
  for(uint32_t z = 0; z < m.depth; z++) {
    for(uint32_t y = 0; y < m.height; y++) {
      size_t row = z * depthPitch + y * rowPitch;
      if(linear) {
        uint64_t t = l.Offset(mip, 0, y, threeD ? z : slice);
        if(detile) memcpy(to + row, from + t, size_t(m.width) * n);
        else memcpy(to + t, from + row, size_t(m.width) * n);
        continue;
      }
      for(uint32_t x = 0; x < m.width; x++) {
        uint64_t t = l.Offset(mip, x, y, threeD ? z : slice);
        if(detile) memcpy(to + row + size_t(x) * n, from + t, n);
        else memcpy(to + t, from + row + size_t(x) * n, n);
      }
    }
  }
  return true;
}

bool Layout::Tile(uint8_t *tiled, uint32_t mip, uint32_t slice, const uint8_t *linear, size_t rowPitch,
                  size_t depthPitch) const {
  return Walk(*this, linear, tiled, false, mip, slice, rowPitch, depthPitch);
}

bool Layout::Detile(const uint8_t *tiled, uint32_t mip, uint32_t slice, uint8_t *linear, size_t rowPitch,
                    size_t depthPitch) const {
  return Walk(*this, tiled, linear, true, mip, slice, rowPitch, depthPitch);
}
```

`Tile` and `Detile` copy one subresource between the tiled layout and linear rows, one element at a time. It's slow and simple, and simple is what you want the first time you trust a layout: the tests compare it against itself in both directions.

---

## Part 6: From a description

```cpp
bool MakeLayout(const Desc &d, Layout *out) {
  int blockLog2 = BlockLog2(d.swizzle);
  bool threeDMode = d.swizzle == 0 || d.swizzle == 5 || d.swizzle == 9 || d.swizzle == 17 || d.swizzle == 21 ||
                    (d.swizzle >= 24 && d.swizzle <= 27);
  bool valid = blockLog2 >= 0 && d.width >= 1 && d.width <= MAX_EXTENT && d.height >= 1 &&
               d.height <= MAX_EXTENT && d.depth >= 1 && d.depth <= MAX_EXTENT && d.mips >= 1 &&
               d.mips <= MAX_MIPS && Pow2(d.elementBytes) && d.elementBytes <= 16 && (d.block == 1 || d.block == 4) &&
               Pow2(d.samples) && d.samples <= 8 &&
               (d.samples == 1 || (d.dimension == Dimension::Tex2d && d.mips == 1)) &&
               (d.dimension != Dimension::Tex1d || d.height == 1) && (d.dimension != Dimension::Tex3d || threeDMode);
  if(!valid) return false;
  *out = blockLog2 == 0 ? Linear(d) : Tiled(d, uint32_t(blockLog2));
  // Addressing: no pipe or bank XOR modes, single-sampled.
  if(blockLog2 && d.swizzle < 16 && d.samples == 1) {
    int kind = out->thick ? 2 : Display(d.swizzle) ? 1 : 0;
    MakePattern(kind, Log2(d.elementBytes), uint32_t(blockLog2), out->pattern);
  }
  return true;
}

// Bytes per element, texels per element side, and whether stencil is a
// second plane, by DXGI format number (with the console's 116-120).
static bool FormatOf(uint32_t f, uint32_t *bytes, uint32_t *block, bool *stencil) {
  *block = 1;
  *stencil = false;
  if(f >= 1 && f <= 4) *bytes = 16;
  else if(f >= 9 && f <= 18) *bytes = 8;
  else if((f >= 19 && f <= 22) || (f >= 44 && f <= 47)) { *bytes = 4; *stencil = true; }
  else if((f >= 23 && f <= 43) || f == 67 || (f >= 87 && f <= 93) || f == 116 || f == 117) *bytes = 4;
  else if((f >= 48 && f <= 59) || f == 85 || f == 86 || f == 115) *bytes = 2;
  else if(f >= 118 && f <= 120) { *bytes = 2; *stencil = true; }
  else if(f >= 60 && f <= 65) *bytes = 1;
  else if((f >= 70 && f <= 72) || (f >= 79 && f <= 81)) { *bytes = 8; *block = 4; }
  else if((f >= 73 && f <= 78) || (f >= 82 && f <= 84) || (f >= 94 && f <= 99)) { *bytes = 16; *block = 4; }
  else return false;
  return true;
}

bool MakeTexture(Dimension dimension, uint32_t width, uint32_t height, uint32_t depthOrArray, uint32_t mips,
                 uint32_t format, uint32_t samples, Swizzle swizzle, Texture *out) {
  uint32_t bytes, block;
  bool stencil;
  if(!FormatOf(format, &bytes, &block, &stencil)) return false;
  uint32_t depth3d = dimension == Dimension::Tex3d ? depthOrArray : 1;
  if(!mips) {
    uint32_t largest = std::max({width, height, depth3d, 1u});
    mips = Log2(largest) + 1;
  }
  Desc plane = {dimension, width, height, depthOrArray, mips, bytes, block, samples ? samples : 1, swizzle};
  *out = Texture{};
  if(!MakeLayout(plane, &out->planes[0])) return false;
  out->planeCount = 1;
  if(stencil) {
    plane.elementBytes = 1;
    if(!MakeLayout(plane, &out->planes[1])) return false;
    uint64_t a = out->planes[1].alignment;
    out->planeOffset[1] = (out->planes[0].size + a - 1) / a * a;
    out->planeCount = 2;
  }
  const Layout &last = out->planes[out->planeCount - 1];
  out->size = out->planeOffset[out->planeCount - 1] + last.size;
  out->alignment = std::max(out->planes[0].alignment, out->planeCount > 1 ? out->planes[1].alignment : 0);
  return true;
}

bool SwizzleOf(uint32_t layout, Dimension dimension, uint32_t flags, Swizzle *out) {
  const uint32_t RENDER_TARGET = 1, DEPTH = 2;
  if(layout == 0) {
    if(dimension == Dimension::Tex1d) *out = LINEAR;
    else if(flags & DEPTH) *out = SW_64KB_Z_X;
    else if(flags & RENDER_TARGET) *out = SW_64KB_R_X;
    else *out = SW_4KB_S;
    return true;
  }
  if(layout == 1) {
    *out = LINEAR;
    return true;
  }
  if((layout & ~0xffu) == 0x100) {
    *out = Swizzle(layout & 0xff);
    return true;
  }
  return false;
}
}
```

`MakeLayout` validates first. Each condition is a limit of the hardware or of this port: 16,384 texels per side, 16 mips, power-of-two element sizes, multisampling only for single-mip 2D textures, 3D textures only in modes that have 3D patterns.

`MakeTexture` reads the format: bytes per element, block size, and whether it has stencil. Depth formats with stencil get the stencil plane after the depth plane, aligned to its own block.

`SwizzleOf` reads D3D12.X's `Layout` field, which on the console carries the swizzle mode:

| `Layout` | Meaning |
|---|---|
| `0x100 \| mode` | that swizzle mode |
| 1 | linear (row major) |
| 0 | the library chooses: linear for 1D, Z for depth, R for render targets, else `SW_4KB_S` |

---

## Part 7: The footprint uses it

In `D3D12X.cpp`, `#include "Gfx10.h"`, and put the console's layout first in `Footprint`, keeping lab 03's packed size as the fallback for anything it can't lay out:

```cpp
static bool Footprint(const D3D12_RESOURCE_DESC &d, uint64_t *size, uint64_t *alignment) {
  // Textures: the console's own layout, where it has one. The title keeps
  // these sizes and checks its pools against them.
  if(d.Dimension != D3D12_RESOURCE_DIMENSION_BUFFER && d.Width <= 0xFFFFFFFFull) {
    Gfx10::Dimension dim = d.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE1D   ? Gfx10::Dimension::Tex1d
                           : d.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE2D ? Gfx10::Dimension::Tex2d
                                                                               : Gfx10::Dimension::Tex3d;
    Gfx10::Swizzle swizzle;
    Gfx10::Texture t;
    if(Gfx10::SwizzleOf(uint32_t(d.Layout), dim, uint32_t(d.Flags), &swizzle) &&
       Gfx10::MakeTexture(dim, uint32_t(d.Width), d.Height, d.DepthOrArraySize, d.MipLevels, uint32_t(d.Format),
                          d.SampleDesc.Count, swizzle, &t)) {
      uint64_t align = d.Alignment > t.alignment ? d.Alignment : t.alignment;
      if(align & (align - 1)) return false;
      *size = (t.size + align - 1) / align * align;
      *alignment = align;
      return true;
    }
  }
  // ... lab 03's packed size, unchanged ...
```

The flags passed to `SwizzleOf` are D3D12's, where render target is 1 and depth is 2, the same bits `SwizzleOf` tests.

---

## Part 8: Run it

The title's texture code takes our sizes and moves on. Its next stop is a library it imports and we don't have: **`xg_xs.dll`**, the console's texture library, which the title asks for the same layouts in its own form (and which can copy texels for it). That's lab 06.

---

## Part 9: Tests

These check the example of Part 4 and the other rules, and that `Tile` and `Detile` undo each other.

```cpp
// GPU lab 05: the console's texture layouts.
TEST_CLASS(LabGpu05TextureLayouts) {
 public:
  TEST_METHOD(OneBlockIs128By128FourByteTexels) {
    Gfx10::Texture t;
    Assert::IsTrue(Gfx10::MakeTexture(Gfx10::Dimension::Tex2d, 256, 256, 1, 1, 28, 1, Gfx10::SW_64KB_S, &t));
    Assert::AreEqual(128u, t.planes[0].blockDims[0]);
    Assert::AreEqual(128u, t.planes[0].blockDims[1]);
    Assert::AreEqual(262144ull, t.size, L"256x256x4, no padding: a whole number of blocks");
    Assert::AreEqual(65536ull, t.alignment);
  }

  TEST_METHOD(SmallMipsShareTheTail) {
    Gfx10::Texture t;
    Assert::IsTrue(Gfx10::MakeTexture(Gfx10::Dimension::Tex2d, 256, 256, 1, 0, 28, 1, Gfx10::SW_64KB_S, &t));
    const Gfx10::Layout &l = t.planes[0];
    Assert::AreEqual(size_t(9), l.mips.size(), L"the full chain");
    Assert::AreEqual(2u, l.firstTailMip, L"mips 2 to 8 in the tail");
    Assert::AreEqual(65536ull, l.mips[1].offset, L"after the tail block");
    Assert::AreEqual(131072ull, l.mips[0].offset, L"mip 0 last");
    Assert::AreEqual(393216ull, l.size);
  }

  TEST_METHOD(LinearRowsAreAlignedTo256Bytes) {
    Gfx10::Texture t;
    Assert::IsTrue(Gfx10::MakeTexture(Gfx10::Dimension::Tex2d, 100, 100, 1, 1, 28, 1, Gfx10::LINEAR, &t));
    Assert::AreEqual(128u, t.planes[0].mips[0].pitch, L"100 texels padded to 64-texel (256-byte) steps");
    Assert::AreEqual(51200ull, t.size);
  }

  TEST_METHOD(StencilIsASecondPlane) {
    Gfx10::Texture t;
    Assert::IsTrue(Gfx10::MakeTexture(Gfx10::Dimension::Tex2d, 64, 64, 1, 1, 45, 1, Gfx10::SW_64KB_Z_X, &t));
    Assert::AreEqual(2u, t.planeCount);
    Assert::AreEqual(1u, t.planes[1].desc.elementBytes);
    Assert::IsTrue(t.planeOffset[1] >= t.planes[0].size);
  }

  TEST_METHOD(TheLayoutFieldCarriesTheMode) {
    Gfx10::Swizzle s;
    Assert::IsTrue(Gfx10::SwizzleOf(0x109, Gfx10::Dimension::Tex2d, 0, &s));
    Assert::AreEqual(uint32_t(Gfx10::SW_64KB_S), uint32_t(s));
    Assert::IsTrue(Gfx10::SwizzleOf(0, Gfx10::Dimension::Tex2d, 1, &s));
    Assert::AreEqual(uint32_t(Gfx10::SW_64KB_R_X), uint32_t(s), L"render targets, when the library picks");
    Assert::IsTrue(Gfx10::SwizzleOf(1, Gfx10::Dimension::Tex2d, 0, &s));
    Assert::AreEqual(uint32_t(Gfx10::LINEAR), uint32_t(s));
  }

  TEST_METHOD(TileThenDetileGivesTheTexelsBack) {
    Gfx10::Layout l;
    Gfx10::Desc d = {Gfx10::Dimension::Tex2d, 64, 64, 1, 1, 4, 1, 1, Gfx10::SW_4KB_S};
    Assert::IsTrue(Gfx10::MakeLayout(d, &l));
    Assert::IsTrue(l.Addressable());
    std::vector<uint8_t> rows(64 * 64 * 4), tiled(size_t(l.size)), back(rows.size());
    for(size_t i = 0; i < rows.size(); i++) rows[i] = uint8_t(i * 7 + (i >> 8));
    Assert::IsTrue(l.Tile(tiled.data(), 0, 0, rows.data(), 64 * 4, 0));
    Assert::IsTrue(memcmp(tiled.data(), rows.data(), 64 * 4) != 0, L"tiled isn't rows");
    Assert::IsTrue(l.Detile(tiled.data(), 0, 0, back.data(), 64 * 4, 0));
    Assert::IsTrue(rows == back);
  }
};
```

Add `#include "Gfx10.h"` and `#include <vector>` at the top of `GpuTests.cpp`.

---

## Exercises

**5.1** A 2D texture of 8-byte elements in `SW_4KB_D`. What are its block dimensions?

**5.2** Why are a slice's mips stored smallest first? (Think about a texture whose large mips are streamed in later.)

**5.3** `SW_64KB_R_X` textures get a correct size but `Addressable()` says false. What would you need to address them, and why doesn't a render target need it yet?

**5.4** The title asks for a 3D texture in `SW_64KB_R_X`. `MakeLayout` refuses it. What does `Footprint` do then?

---

## Done when

- [ ] `Gfx10` sizes textures as addrlib does, with mip tails and stencil planes;
- [ ] `Footprint` uses it first, and falls back to the packed size;
- [ ] `Tile` and `Detile` undo each other for the addressable modes;
- [ ] the title stops at `xg_xs.dll`;
- [ ] all `LabGpu05` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 5.1</summary>

A 4 KiB block holds `2^(12 - 3)` = 512 elements. The exponent 9 is odd, so x takes the extra bit: `w = (9 + 1) / 2 = 5`, so **32×16**.
</details>

<details>
<summary>Exercise 5.2</summary>

The small mips (and the tail) are at fixed, small offsets from the slice's start whatever the texture's size, so a texture can be made usable with only its small mips present: the start of its memory is valid, and the large mips are appended later at offsets that don't move the small ones. Streaming engines rely on it: they map the start first and the rest as it arrives.
</details>

<details>
<summary>Exercise 5.3</summary>

The XOR modes mix the address with pipe and bank bits computed from the GPU's memory configuration (number of pipes, banks, and the texture's own swizzle seed), which addrlib takes as inputs. You'd need the console GPU's values, and each texture's seed. A render target is only ever read and written by the GPU, which on our side is the host texture in the host's layout: nothing copies it through title memory, so its addressing doesn't matter yet.
</details>

<details>
<summary>Exercise 5.4</summary>

`SwizzleOf` succeeds (the mode is a number it knows), `MakeTexture` fails in `MakeLayout`'s validity check (no 3D pattern for R modes), so `Footprint` falls through to lab 03's packed size. That's never smaller than the data, so creation works; the title would only notice if it computed the same size itself.
</details>
