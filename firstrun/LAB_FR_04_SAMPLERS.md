# Lab FR-04: Samplers from the heap

**Goal:** programs that pick their sampler at run time, by index into the title's sampler heap, translate and draw. The translator indexes a host sampler heap (Shader Model 6.6's `SamplerDescriptorHeap`); the host heap mirrors each of the title's sampler heaps slot for slot, made from the title's own sampler descriptions, including the console's 27-word kind.

**Time:** ½–1 day.

**You'll touch:** `src/Gpu/Translate.cpp`, `include/Shader.h`, `src/HLE/D3D12X.cpp`, `include/D3D12X.h`, `WolfhoundTests/FirstRunTests.cpp`.

**Before you start:** lab 03; shader lab 04 (descriptors read from the code, `Sym`), shader lab 05 (host root signatures, `b0`); GPU lab 04 (descriptor records).

---

## Part 0: The failure

Past the start-up screen, a few pipelines don't build, and the log names the reason:

```
[shader] <checksum>: an S_LOAD from an address this can't place
```

Read the program (shader lab 03's tools): its sampler comes from user data whose root parameter is of type 6, the **sampler heap**: not a table or a descriptor, but the base of the heap the list set, and the program adds an offset it computes (16 bytes a sampler) before its `s_load_dwordx4`. Shader lab 04 only placed loads at offsets it knew. This one it can't know: it's data.

The host has the same idea. With Shader Model 6.6, a program can index the bound sampler heap directly: `SamplerDescriptorHeap[i]`, with the root signature's `SAMPLER_HEAP_DIRECTLY_INDEXED` flag. So the translation is an index, and the host heap must have the title's samplers at the same indices.

---

## Part 1: The translator

A symbol kind for "a sampler from the heap, at index `hs<d>`":

```cpp
struct Sym {
  enum Kind : uint8_t { NOTHING, USERDATA, KNOWN, DESCRIPTOR, SAMPLERHEAP } kind = NOTHING;
  ...
};
```

and in `Smem`, a 4-dword load from a sampler-heap parameter, at whatever offset, computes the index (16 bytes a sampler) and marks the four SGPRs:

```cpp
      if(r && r->root == ROOT_SAMPLER_HEAP && count == 4) {
        // A sampler from the sampler heap at an offset the code computes:
        // the host indexes its own copy of the heap (SM 6.6).
        Line(Format("hs%u = (%du + %s) >> 4;", d, imm, dyn.c_str()));
        heapIndexes.insert(d);
        for(uint32_t w = 0; w < 4; w++) if(d + w <= 105) sym[d + w] = Sym{Sym::SAMPLERHEAP, d, w};
        out->samplerHeap = true;
        return true;
      }
```

(`heapIndexes` is a `std::set<uint32_t>` in the emitter; each `hs<n>` is declared `uint hs<n> = 0u;` beside the registers.) In `Mimg`, a sampler is either known (shader lab 04's static samplers) or from the heap:

```cpp
      } else if(w[0].kind == Sym::SAMPLERHEAP && w[0].b == 0) {
        heapSampler = int(w[0].a);
      } else {
```

The call then names `hsmp` instead of `smp<n>`, and the sample is wrapped in a block that fetches it, comparison or not as the call needs:

```cpp
    if(heapSampler >= 0)
      Line(Format("{ %s hsmp = SamplerDescriptorHeap[NonUniformResourceIndex(heap.x + hs%d)];",
                  heapCompare ? "SamplerComparisonState" : "SamplerState", heapSampler));
    Line(Format("{ float4 r = %s; uint4 u = asuint(r);", result.c_str()));
    ... the results ...
    Line("}");
    if(heapSampler >= 0) Line("}");
```

`heap.x` is the title heap's first slot in the host's heap (part 2), a new constant after the strides in `b0`:

```cpp
    h += Format("cbuffer User : register(b0) { uint4 user[%u]; uint4 strides[%u]; uint4 heap; };\n", ...);
```

`NonUniformResourceIndex` because the index is per lane (one thread per lane, shader lab 04): two lanes of a host wave may pick different samplers. `Translated` gets `bool samplerHeap`, and `Compile` takes a flag that switches the profile to 6.6 (`vs_6_6`, `ps_6_6`, `cs_6_6`) for programs that use it: the rest stay at 6.0.

---

## Part 2: The title's sampler heaps

### Which heap

A list sets its shader-visible heaps with `SetDescriptorHeaps`, list slot 32, which GPU lab 09 ignored. Now it records the sampler heap:

```cpp
// Slot 32: SetDescriptorHeaps(count, heaps). Programs that index the
// sampler heap read the one set here.
static void STDMETHODCALLTYPE ListDescriptorHeaps(List *self, UINT count, DescriptorHeap *const *heaps) {
  for(UINT k = 0; heaps && k < count; k++)
    if(heaps[k] && heaps[k]->desc.Type == D3D12_DESCRIPTOR_HEAP_TYPE_SAMPLER) Draws(self).samplers = heaps[k];
}
```

with `struct DescriptorHeap *samplers;` in `DrawState`, and slot 32 out of the ignored list.

### What's in a slot

GPU lab 04 made sampler slots 16-byte records naming an entry in `views`. A slot holds either a PC sampler (`CreateSampler`, a `D3D12_SAMPLER_DESC`) or, from device slot 61, `CreateSamplerX`, the console's own description: 27 words. Comparing the words the title writes with the samplers its programs expect gives their meaning:

| Words | What |
|---|---|
| 0 | flags |
| 1, 2, 3 | magnification, minification and mip filters: 0 point, 1 linear, 2 anisotropic (mip: 0 none, 1 point, 2 linear) |
| 4 | the depth filter |
| 5 | the filter mode: 0 plain, 1 minimum, 2 maximum |
| 6, 7, 8 | address modes U, V, W: the host's values |
| 9, 10 | minimum and maximum LOD (floats) |
| 11, 12 | LOD bias, a second bias |
| 13, 14, 15 | maximum anisotropy, its bias, its threshold |
| 16 | comparison: the host's values (0 none) |
| 17–20 | border colour (floats) |
| 21–26 | tuning |

```cpp
D3D12_SAMPLER_DESC FromConsoleSampler(const uint32_t *w) {
  auto f = [&](int k) {
    float x;
    memcpy(&x, &w[k], 4);
    return x;
  };
  uint32_t mag = w[1], min = w[2], mip = w[3], mode = w[5], compare = w[16];
  bool aniso = mag >= 2 || min >= 2, compares = compare >= 2 && compare <= 7;
  uint32_t reduction = mode == 1 ? 2 : mode == 2 ? 3 : compares ? 1 : 0;
  auto linear = [](uint32_t x) { return x == 1 || x == 3 ? 1u : 0u; };
  uint32_t filter = aniso ? 0x55 : (linear(min) << 4 | linear(mag) << 2 | (mip == 2 ? 1u : 0u));
  D3D12_SAMPLER_DESC d = {};
  d.Filter = D3D12_FILTER(reduction << 7 | filter);
  d.AddressU = D3D12_TEXTURE_ADDRESS_MODE(w[6]);
  d.AddressV = D3D12_TEXTURE_ADDRESS_MODE(w[7]);
  d.AddressW = D3D12_TEXTURE_ADDRESS_MODE(w[8]);
  d.MipLODBias = f(11);
  d.MaxAnisotropy = aniso ? (std::max)(1u, (std::min)(w[13], 16u)) : 1;
  d.ComparisonFunc = D3D12_COMPARISON_FUNC((std::max)(compare, 1u));
  for(int k = 0; k < 4; k++) d.BorderColor[k] = f(17 + k);
  d.MinLOD = f(9);
  d.MaxLOD = mip == 0 ? f(9) : f(10);
  return d;
}
```

The host's filter is bits: mip (bit 0), magnification (bit 2), minification (bit 4), anisotropic (`0x55`), and the reduction (comparison, minimum, maximum) in bits 7–8. With no mip filter the console samples the first level only, which the host says with `MaxLOD = MinLOD`. Declare it in `D3D12X.h`, so the tests can reach it. A slot's record becomes a host description:

```cpp
static D3D12_SAMPLER_DESC SamplerFromRecord(const uint8_t *slot) {
  D3D12_SAMPLER_DESC d = {D3D12_FILTER_MIN_MAG_MIP_LINEAR, D3D12_TEXTURE_ADDRESS_MODE_WRAP, D3D12_TEXTURE_ADDRESS_MODE_WRAP,
                          D3D12_TEXTURE_ADDRESS_MODE_WRAP, 0, 1, D3D12_COMPARISON_FUNC_NEVER, {}, 0, D3D12_FLOAT32_MAX};
  const ViewRecord *r = (const ViewRecord *)slot;
  if(r->tag != RECORD_VIEW) return d;
  std::lock_guard<std::mutex> hold(viewLock);
  if(r->index >= views.size()) return d;
  const View &v = views[r->index];
  if(v.kind == View::SAMPLER && v.described) return v.sampler;
  if(v.kind == View::CONSOLE_SAMPLER) return FromConsoleSampler(v.consoleSampler);
  return d;
}
```

### The host's heap

One shader-visible host sampler heap of 2,048 slots (the host's limit for a sampler heap). Each title sampler heap a draw indexes gets a range of it, as many slots as the title's has (the title's shader-visible sampler heap has 128), and a copy of its records as last made:

```cpp
static const UINT SAMPLER_SLOTS = 2048;
static ID3D12DescriptorHeap *samplerHeap;
static UINT samplerStep;
struct SamplerRange {
  UINT base;
  std::vector<uint8_t> records;   // the slots as they were last made
};
static std::mutex samplerLock;
static std::map<const DescriptorHeap *, SamplerRange> samplerRanges;
static UINT samplerNext;

// The host slot of the title heap's first sampler, its range brought up to date.
static UINT SamplerBase(const DescriptorHeap *h) {
  static bool made = [] {
    D3D12_DESCRIPTOR_HEAP_DESC d = {D3D12_DESCRIPTOR_HEAP_TYPE_SAMPLER, SAMPLER_SLOTS,
                                    D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE, 0};
    samplerStep = HostDevice()->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_SAMPLER);
    return SUCCEEDED(HostDevice()->CreateDescriptorHeap(&d, IID_PPV_ARGS(&samplerHeap)));
  }();
  if(!made || !h) return 0;
  std::lock_guard<std::mutex> hold(samplerLock);
  auto it = samplerRanges.find(h);
  if(it == samplerRanges.end()) {
    UINT count = h->desc.NumDescriptors;
    if(samplerNext + count > SAMPLER_SLOTS) return 0;   // (and say so, once)
    it = samplerRanges.emplace(h, SamplerRange{samplerNext}).first;
    samplerNext += count;
  }
  SamplerRange &range = it->second;
  const uint8_t *slots = (const uint8_t *)h->start;
  size_t bytes = h->bytes;
  range.records.resize(bytes, 0xff);
  for(size_t k = 0; k < bytes / 16; k++) {
    if(!memcmp(&range.records[k * 16], slots + k * 16, 16)) continue;
    memcpy(&range.records[k * 16], slots + k * 16, 16);
    D3D12_SAMPLER_DESC desc = SamplerFromRecord(slots + k * 16);
    D3D12_CPU_DESCRIPTOR_HANDLE at = samplerHeap->GetCPUDescriptorHandleForHeapStart();
    at.ptr += SIZE_T(range.base + k) * samplerStep;
    HostDevice()->CreateSampler(&desc, at);
  }
  return range.base;
}
```

Only slots whose record changed are made again: a slot's record is the title's memory (GPU lab 04), so comparing 16 bytes says whether the title wrote it. (The records start as `0xff`, which no record is, so every slot is made the first time.)

The host can't index a sampler *table*: only the whole heap. That's why it's one heap with ranges, and `heap.x` is the range's base.

---

## Part 3: Draws

The pipeline knows whether a stage indexes the heap (`samplerHeap` in `PipelineState`, from the translations), and says so in its root signature:

```cpp
  s.samplerHeap = s.vsCode->samplerHeap || s.psCode->samplerHeap;
  if(s.samplerHeap) rd.Flags |= D3D12_ROOT_SIGNATURE_FLAG_SAMPLER_HEAP_DIRECTLY_INDEXED;
```

`b0` grows by four dwords, so the offsets get names:

```cpp
// The dwords of a stage's b0: its user data, the views' strides, then the
// sampler heap's first slot in the host's heap.
static uint32_t StrideDwords(const Shader::Translated &t) { return 4 * (std::max)(1u, (t.userDwords + 3) / 4); }
static uint32_t HeapDword(const Shader::Translated &t) {
  return StrideDwords(t) + 4 * (std::max)(1u, uint32_t(t.views.size() + 3) / 4);
}
static uint32_t ConstantDwords(const Shader::Translated &t) { return HeapDword(t) + 4; }
```

and in `HostDraw`, the heap is set beside the view ring, and each stage's constants carry the base:

```cpp
  UINT samplerBase = 0;
  if(s.samplerHeap) samplerBase = SamplerBase(d.samplers);
  ID3D12DescriptorHeap *heaps[] = {viewRing, samplerHeap};
  l->SetDescriptorHeaps(s.samplerHeap ? 2 : 1, heaps);
  ...
    uint32_t strides = StrideDwords(t);
    constants[HeapDword(t)] = samplerBase;
```

Run the title: every pipeline of the first-run screens builds.

---

## Part 4: Tests

```cpp
// First-run lab 04: samplers from the heap.
TEST_CLASS(LabFr04Samplers) {
  static std::vector<uint32_t> Words(uint32_t mag, uint32_t min, uint32_t mip, uint32_t compare) {
    std::vector<uint32_t> w(27, 0);
    w[1] = mag;
    w[2] = min;
    w[3] = mip;
    w[6] = w[7] = w[8] = 3;   // clamp
    float lo = 0.0f, hi = 13.0f;
    memcpy(&w[9], &lo, 4);
    memcpy(&w[10], &hi, 4);
    w[13] = 8;
    w[16] = compare;
    return w;
  }

 public:
  TEST_METHOD(LinearEverywhere) {
    D3D12_SAMPLER_DESC d = HLE::D3D12X::FromConsoleSampler(Words(1, 1, 2, 0).data());
    Assert::AreEqual(int(D3D12_FILTER_MIN_MAG_MIP_LINEAR), int(d.Filter));
    Assert::AreEqual(int(D3D12_TEXTURE_ADDRESS_MODE_CLAMP), int(d.AddressU));
    Assert::AreEqual(13.0f, d.MaxLOD);
  }

  TEST_METHOD(AnisotropicWhenEitherFilterIs) {
    D3D12_SAMPLER_DESC d = HLE::D3D12X::FromConsoleSampler(Words(2, 1, 2, 0).data());
    Assert::AreEqual(int(D3D12_FILTER_ANISOTROPIC), int(d.Filter));
    Assert::AreEqual(8u, d.MaxAnisotropy);
  }

  TEST_METHOD(ComparisonAndNoMips) {
    D3D12_SAMPLER_DESC d = HLE::D3D12X::FromConsoleSampler(Words(1, 1, 0, 2).data());
    Assert::AreEqual(int(D3D12_FILTER_COMPARISON_MIN_MAG_LINEAR_MIP_POINT), int(d.Filter));
    Assert::AreEqual(int(D3D12_COMPARISON_FUNC_LESS), int(d.ComparisonFunc));
    Assert::AreEqual(0.0f, d.MaxLOD, L"no mip filter: the first level only");
  }
};
```

---

## Exercises

**4.1** Why does the host heap mirror the title's heap slot for slot, instead of making only the samplers a draw actually uses?

**4.2** Two title sampler heaps, used by different lists in one frame, get two ranges. Could they share one?

**4.3** What would you see if `NonUniformResourceIndex` were left out?

---

## Done when

- [ ] the translator turns a sampler loaded from the heap into an index into `SamplerDescriptorHeap`, compiled for 6.6;
- [ ] lists record their sampler heap; console sampler descriptions become host samplers;
- [ ] the host heap has a range per title heap, made again where a record changed;
- [ ] every pipeline of the first-run screens builds;
- [ ] the `LabFr04` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 4.1</summary>

Because the index is data: the program computes it per lane, on the GPU. Nothing on the CPU knows which slots a draw will read, so every slot must be where the program will look. Mirroring the whole heap (128 slots) is cheap, and a changed slot costs one `CreateSampler`.
</details>

<details>
<summary>Exercise 4.2</summary>

Only if they held the same samplers at the same slots. A range is the copy of one heap's slots; a list setting the other heap expects its own samplers at the same indices. Two ranges, each `heap.x` pointing at its own, keep both right; the 2,048 slots hold sixteen of the title's heaps.
</details>

<details>
<summary>Exercise 4.3</summary>

Wrong samplers where neighbouring pixels use different materials: without it the compiler may assume the index is the same across a host wave and fetch one lane's sampler for all of them. Since a host wave holds lanes of several console pixels, a draw mixing materials would sample some with another's filter or address mode, at the edges between them.
</details>
