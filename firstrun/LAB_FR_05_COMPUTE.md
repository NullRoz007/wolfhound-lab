# Lab FR-05: Compute

**Goal:** the title's dispatches run. The translator learns compute programs (the group's size, the group and thread IDs the hardware hands a program), image stores, and images with 16-bit addresses and data; the GPU layer makes UAVs, host compute pipelines and dispatches.

**Time:** 1½ days.

**You'll touch:** `src/Gpu/Translate.cpp`, `include/Shader.h`, `src/HLE/D3D12X.cpp`, `WolfhoundTests/FirstRunTests.cpp`.

**Before you start:** labs 03 and 04; shader labs 04 and 05.

---

## Part 0: The skipped dispatches

The frame line has counted them since GPU lab 09:

```
[frame] 7200 presented (shown); since the last line: 0 draws, 60 dispatches, 0 copies skipped; ...
```

One a frame, from three compute programs, which shader lab 03's tools find by their checksums (`0543...`, `343a...`, `c6f9...`). Read them: each writes a small image with `image_store`, reading constants with `s_load` and `s_buffer_load` and, in one, an image with `image_load` using 16-bit addresses. None uses LDS or reads another lane, so shader lab 04's one-thread-per-lane translation fits them as it is.

---

## Part 1: What a compute program starts with

A vertex program starts with its vertex index in `v0`; a compute program with its **thread's position in the group** in `v0`, `v1`, `v2` (x, y, z). Its SGPRs start with its user data, as every stage's do, and after them the **group's ID**, the components the program asked for, and then a word of information about the group, if asked for. The asking is in the program's `COMPUTE_PGM_RSRC2` register, which the container's compute record carries (shader lab 01 reads it into `Program::rsrc2`, beside the group size in `Program::threads`):

| Bits of RSRC2 | What |
|---|---|
| 1–5 | how many user-data SGPRs |
| 7, 8, 9 | the group's ID x, y, z, each in the next SGPR if set |
| 10 | the group's information, in the next SGPR if set |

In `Run`, the compute stage is now allowed:

```cpp
    if(p.stage != Stage::Vs && p.stage != Stage::Ps && p.stage != Stage::Cs)
      return Fail("a stage other than vertex, pixel and compute");
```

and the entry point declares the group size and takes the host's IDs:

```cpp
    if(p.stage == Stage::Cs) {
      h += Format("[numthreads(%u, %u, %u)]\nvoid main(uint3 thread : SV_GroupThreadID, uint3 group : SV_GroupID) {\n",
                  std::max(1u, p.threads[0]), std::max(1u, p.threads[1]), std::max(1u, p.threads[2]));
    } else if(p.stage == Stage::Vs) {
```

The SGPRs start with the user data, then the IDs in RSRC2's order:

```cpp
    std::string sInit[106];
    for(uint32_t s = 0; s < 106 && s < userDwords; s++) sInit[s] = Format("user[%u][%u]", s / 4, s % 4);
    if(p.stage == Stage::Cs) {
      // after the user SGPRs (COMPUTE_PGM_RSRC2 bits 1-5): the group id's
      // components it enables (bits 7-9), then the group's information (bit 10)
      uint32_t next = (p.rsrc2 >> 1) & 31;
      const char *ids[] = {"group.x", "group.y", "group.z"};
      for(uint32_t k = 0; k < 3; k++)
        if((p.rsrc2 >> (7 + k)) & 1 && next < 106) sInit[next++] = ids[k];
      if((p.rsrc2 >> 10) & 1 && next < 106) sInit[next++] = "0u";
    }
    for(uint32_t s = 0; s < 106; s++) h += Format("  uint s%u = %s;\n", s, sInit[s].empty() ? "0u" : sInit[s].c_str());
```

and the VGPRs:

```cpp
    if(p.stage == Stage::Cs) {
      vInit[0] = "thread.x";
      vInit[1] = "thread.y";
      vInit[2] = "thread.z";
    } else if(p.stage == Stage::Vs) {
```

`Compile` takes `cs_6_0` (or `cs_6_6`, lab 04) for the compute stage.

The group's ID in the host is the same thing as the console's: the dispatch's (x, y, z) groups, numbered from 0. The thread's position in the group, the same. A program that reads `v0` as a lane's thread ID gets the right one, whatever host wave the thread lands in.

---

## Part 2: Images the program writes

An image a program **stores** to is a UAV on the host, and a `RWTexture`. `Binding` gets a flag:

```cpp
  bool uav = false;            // the code writes it: a UAV on the host
```

set by `image_store`. The coordinates are integers, the data the dmask's channels in order:

```cpp
    } else if(n == "IMAGE_STORE" || n == "IMAGE_STORE_MIP") {
      // a store: the view is a UAV; the data VGPRs hold the dmask's channels in order
      if(!a16 && addr.size() < nc + 1) return Fail(n + " with too few address registers");
      out->views[view].uav = true;
      std::string coord = "int4(" + ci(0) + ", " + (nc > 1 ? ci(1) : "0") + ", " + (nc > 2 ? ci(2) : "0") + ", 0)";
      std::string value = "float4(";
      uint32_t channel = 0;
      for(uint32_t k = 0; k < 4; k++) {
        std::string c = "0.0f";
        if((dmask >> k) & 1) {
          c = d16 ? Format("f16tof32(v%u >> %uu)", vdata + channel / 2, (channel & 1) * 16) : Format("asfloat(v%u)", vdata + channel);
          channel++;
        }
        value += (k ? ", " : "") + c;
      }
      value += ")";
      Line(Format("if(EXEC) img_store%u(%s, %s);", view, coord.c_str(), value.c_str()));
      return true;
```

A view's type isn't known until the whole program is read (a load may come before the store that makes it a UAV), so loads and stores go through **helpers** the declarations write at the end, for the view's final type:

```cpp
      if(b.dwords == 8 && b.dimension <= 7) {
        static const char *types[] = {"Texture1D", "Texture2D", "Texture3D", "TextureCube", "Texture1DArray",
                                      "Texture2DArray", "Texture2DMS<float4>", "Texture2DMSArray<float4>"};
        static const char *rw[] = {"RWTexture1D<float4>", "RWTexture2D<float4>", "RWTexture3D<float4>",
                                   "RWTexture2DArray<float4>", "RWTexture1DArray<float4>", "RWTexture2DArray<float4>",
                                   "RWTexture2D<float4>", "RWTexture2DArray<float4>"};
        // how many coordinates, and the helpers loads and stores go through
        static const char *at[] = {"c.x", "c.xy", "c.xyz", "c.xyz", "c.xy", "c.xyz", "c.xy", "c.xyz"};
        static const char *withMip[] = {"c.xw", "c.xyw", "c.xyzw", "c.xyzw", "c.xyw", "c.xyzw", "c.xyw", "c.xyzw"};
        uint32_t dim = b.dimension;
        if(b.uav) {
          h += Format("%s t%u : register(u%u);\n", rw[dim], k, k);
          h += Format("float4 img_load%u(int4 c) { return t%u[%s]; }\n", k, k, at[dim]);
          h += Format("void img_store%u(int4 c, float4 v) { t%u[%s] = v; }\n", k, k, at[dim]);
        } else {
          h += Format("%s t%u : register(t%u);\n", types[dim], k, k);
          h += Format("float4 img_load%u(int4 c) { return t%u.Load(%s); }\n", k, k, withMip[dim]);
        }
```

`image_load` makes an `int4(x, y, z, mip)` and calls `img_load<n>`: the read-only form takes the mip, the UAV form can't (a UAV is one mip):

```cpp
    } else if(n == "IMAGE_LOAD" || n == "IMAGE_LOAD_MIP") {
      if(!a16 && addr.size() < nc + 1) return Fail(n + " with too few address registers");
      // as int4(x, y, z, mip): the declarations say how this view loads
      std::string c4 = "int4(" + ci(0) + ", " + (nc > 1 ? ci(1) : "0") + ", " + (nc > 2 ? ci(2) : "0") + ", " +
                       (n == "IMAGE_LOAD_MIP" ? ci(nc) : "0") + ")";
      result = Format("img_load%u(%s)", view, c4.c_str());
```

A cube or a cube array as a UAV is a 2D array: the host has no `RWTextureCube`, and the console's cube *is* six array slices.

### 16-bit addresses and data

Two of `MIMG`'s bits halve its registers: **A16**, address components are 16 bits, two to a VGPR (x in the low half of the first, y in the high half); **D16**, data channels are 16-bit floats, two to a VGPR. Shader lab 04 refused both; replace that with:

```cpp
    // A16: address components are 16 bits, two to a VGPR; D16: data channels
    // are 16-bit floats, two to a VGPR
    bool a16 = i.Get("A16") != 0, d16 = i.Get("D16") != 0;
```

and read components through two helpers, as integers (loads and stores) or as floats (samples):

```cpp
    // component k of the address, as a uint (A16: its 16 bits)
    auto ui = [&](uint32_t k) {
      if(!a16) return k < addr.size() ? Format("v%u", addr[k]) : std::string("0u");
      if(k / 2 >= addr.size()) return std::string("0u");
      return Format("((v%u >> %uu) & 65535u)", addr[k / 2], (k & 1) * 16);
    };
    auto ci = [&](uint32_t k) { return a16 ? "int(" + ui(k) + ")" : "asint(" + ui(k) + ")"; };
    auto vec = [&](uint32_t from, uint32_t count) {
      std::string s = count == 1 ? "" : Format("float%u(", count);
      for(uint32_t k = 0; k < count; k++) s += (k ? ", " : "") + (a16 ? "f16tof32(" + ui(from + k) + ")" : a(from + k));
      return s + (count == 1 ? "" : ")");
    };
```

Results with D16 pack two channels a register, low half first:

```cpp
    uint32_t reg = vdata, channel = 0;
    for(uint32_t k = 0; k < 4; k++) {
      if(!((dmask >> k) & 1)) continue;
      if(!d16) Line(Format("  if(EXEC) v%u = u[%u];", reg++, k));
      else if(channel++ & 1) Line(Format("  if(EXEC) v%u = (v%u & 65535u) | (f32tof16(r[%u]) << 16);", reg, reg, k)), reg++;
      else Line(Format("  if(EXEC) v%u = f32tof16(r[%u]);", reg, k));
    }
```

An A16 address with 16-bit integer coordinates is an unsigned 16-bit value; a 16-bit *float* coordinate (a sample) is a half, which `f16tof32` reads. Which one a component is follows from the instruction: loads and stores take integers, samples floats.

---

## Part 3: Views a program writes

Shader lab 05 gave each stage one SRV range. With UAVs, a table is a range per view, each of its own type, at the view's own register and the view's own slot:

```cpp
// A stage's views as one table: view n is register t<n> (or u<n>, written by
// the code), at slot n of the table.
static D3D12_ROOT_DESCRIPTOR_TABLE ViewTable(const Shader::Translated &t, std::vector<D3D12_DESCRIPTOR_RANGE> &ranges) {
  size_t first = ranges.size();
  for(UINT v = 0; v < t.views.size(); v++)
    ranges.push_back({t.views[v].uav ? D3D12_DESCRIPTOR_RANGE_TYPE_UAV : D3D12_DESCRIPTOR_RANGE_TYPE_SRV, 1, v, 0, v});
  return {UINT(t.views.size()), &ranges[first]};
}
```

`HostPipeline` uses it for each stage's table (`p.DescriptorTable = ViewTable(*stages[k], ranges);`). The tables point into `ranges`, so reserve it big enough first (`ranges.reserve(256)`): a vector that grows moves its elements, and the pointers already taken would dangle.

`MakeView` makes a UAV for an image the code writes, of the resource's host texture, and marks the resource as the GPU's (lab 03):

```cpp
  if(b.dwords == 8 && b.uav) {
    // an image the code writes: a UAV of the resource's host texture
    if(!r || !r->host) {
      if(bound->missing.empty()) bound->missing = "a written image without a host texture";
      D3D12_UNORDERED_ACCESS_VIEW_DESC d = {};
      d.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
      d.ViewDimension = D3D12_UAV_DIMENSION_TEXTURE2D;
      HostDevice()->CreateUnorderedAccessView(nullptr, nullptr, &d, at);
      return;
    }
    D3D12_UNORDERED_ACCESS_VIEW_DESC d = v.uav;
    d.Format = HostFormat(d.Format);
    HostDevice()->CreateUnorderedAccessView(r->host, nullptr, v.kind == View::UAV && v.described ? &d : nullptr, at);
    r->gpuWritten = true;
    if(std::find(bound->written.begin(), bound->written.end(), r->host) == bound->written.end())
      bound->written.push_back(r->host);
    return;
  }
```

(`Bound::written` is the textures to move to `UNORDERED_ACCESS` around the dispatch; lab 06 adds placed views to this branch.)

---

## Part 4: Dispatches

A compute pipeline is one stage, so its root signature is short: `b0` (user data, strides, the sampler heap's base) and the view table, visible to all, and its static samplers:

```cpp
static bool HostComputePipeline(PipelineState &s) {
  std::lock_guard<std::mutex> hold(s.lock);
  if(s.tried) return s.host != nullptr;
  s.tried = true;
  if(!ShadersReady() || !s.cs.at) return false;
  s.csCode = Translation(s.cs, Shader::Stage::Cs, nullptr);
  if(!s.csCode->error.empty()) return false;
  const Shader::Translated &t = *s.csCode;
  std::vector<D3D12_ROOT_PARAMETER> params;
  std::vector<D3D12_DESCRIPTOR_RANGE> ranges;
  ranges.reserve(256);
  D3D12_ROOT_PARAMETER c = {};
  c.ParameterType = D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
  c.Constants = {0, 0, ConstantDwords(t)};
  c.ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
  s.constants[0] = uint32_t(params.size());
  params.push_back(c);
  if(!t.views.empty()) {
    D3D12_ROOT_PARAMETER v = {};
    v.ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
    v.DescriptorTable = ViewTable(t, ranges);
    v.ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
    s.tables[0] = int(params.size());
    params.push_back(v);
  }
  std::vector<D3D12_STATIC_SAMPLER_DESC> samplers;
  for(UINT r = 0; r < t.samplers.size(); r++) samplers.push_back(StaticSampler(t.samplers[r], r, D3D12_SHADER_VISIBILITY_ALL));
  D3D12_ROOT_SIGNATURE_DESC rd = {UINT(params.size()), params.data(), UINT(samplers.size()), samplers.data(),
                                  D3D12_ROOT_SIGNATURE_FLAG_NONE};
  s.samplerHeap = t.samplerHeap;
  if(s.samplerHeap) rd.Flags |= D3D12_ROOT_SIGNATURE_FLAG_SAMPLER_HEAP_DIRECTLY_INDEXED;
  // serialize, create the root signature (say why, if it fails)...
  D3D12_COMPUTE_PIPELINE_STATE_DESC d = {};
  d.pRootSignature = s.rootSignature;
  d.CS = {t.dxil.data(), t.dxil.size()};
  HRESULT hr = HostDevice()->CreateComputePipelineState(&d, IID_PPV_ARGS(&s.host));
  // say so either way
  return SUCCEEDED(hr);
}
```

`PipelineState` gets `csCode` beside `vsCode` and `psCode`; a pipeline's compute program is `s.cs`, from GPU lab 07's compute pipeline creation. The dispatch is `HostDraw`'s pattern with the compute root arguments (`d.compute`) and the compute calls:

```cpp
static bool HostDispatch(List *self, UINT x, UINT y, UINT z) {
  Pipeline *p = self->pipeline;
  if(!self->open || !p || p->kind != 1 || !p->state || !self->draw) return false;
  PipelineState &s = *p->state;
  if(!HostComputePipeline(s) || !Rings()) return false;
  DrawState &d = *self->draw;
  ID3D12GraphicsCommandList *l = self->host;
  const Shader::Translated &t = *s.csCode;
  Bound bound;
  UINT samplerBase = s.samplerHeap ? SamplerBase(d.samplers) : 0;
  ID3D12DescriptorHeap *heaps[] = {viewRing, samplerHeap};
  l->SetDescriptorHeaps(s.samplerHeap ? 2 : 1, heaps);
  l->SetComputeRootSignature(s.rootSignature);
  l->SetPipelineState(s.host);
  uint32_t constants[128] = {};
  UserData(t, d.compute, constants);
  constants[HeapDword(t)] = samplerBase;
  if(!t.views.empty()) {
    UINT first = ViewSlots(UINT(t.views.size()));
    for(UINT v = 0; v < t.views.size(); v++)
      MakeView(t.views[v], d.compute, RingCpu(viewRing, viewStep, first + v), &constants[StrideDwords(t) + v], &bound);
    D3D12_GPU_DESCRIPTOR_HANDLE g = viewRing->GetGPUDescriptorHandleForHeapStart();
    g.ptr += uint64_t(first) * viewStep;
    l->SetComputeRootDescriptorTable(s.tables[0], g);
  }
  l->SetComputeRoot32BitConstants(s.constants[0], ConstantDwords(t), constants, 0);
  ReadAtRun(self, bound);
  for(ID3D12Resource *tex : bound.textures) Around(l, tex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, true);
  for(ID3D12Resource *tex : bound.written) Around(l, tex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, true);
  l->Dispatch(x, y, z);
  for(ID3D12Resource *tex : bound.written) Around(l, tex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, false);
  for(ID3D12Resource *tex : bound.textures) Around(l, tex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, false);
  return true;
}

// Slot 14 and the console's DispatchX: (x, y, z) groups.
static void STDMETHODCALLTYPE ListDispatch(List *self, UINT x, UINT y, UINT z) {
  if(!HostDispatch(self, x, y, z)) {
    SkipDispatch(self);
    return;
  }
  FirstUse(self, "");
}
```

and in the list's table, both dispatch slots:

```cpp
  list.Table()[14] = (void *)&ListDispatch;
  list.Table()[ListSlot(78)] = (void *)&ListDispatch;                                     // DispatchX
```

A buffer the program writes would be a raw UAV of the region's mirror, reported with `Gpu::Wrote(list, address, bytes)` so the memory system brings it back when the CPU looks (memory lab 10). These programs write images only, so that's for when one needs it.

Run the title:

```
[shader] compute pipeline ready (0543986b9bea9ec78b3cf7bf30817111)
[shader] compute pipeline ready (343a779880d74665d80de0abc4b3fca6)
[shader] compute pipeline ready (c6f987896f34119eb5698998de965b65)
[frame] 7200 presented (shown); since the last line: 0 draws, 0 dispatches, 0 copies skipped; ...
```

Nothing skipped: every draw and dispatch of the first-run screens runs on the host.

---

## Part 5: Tests

```cpp
// First-run lab 05: compute.
TEST_CLASS(LabFr05Compute) {
 public:
  TEST_CLASS_INITIALIZE(Load) {
    std::string here = __FILE__;
    Assert::IsTrue(Shader::Init(here.substr(0, here.find_last_of('\\')) + "\\..\\Wolfhound\\external\\isa_specs"));
  }

  TEST_METHOD(TheGroupIdFollowsTheUserData) {
    Shader::Container c = FirstRun::Parsed({0x7e000000, 0xbf810000});   // v_nop, the end
    Shader::Program p = c.programs[0];
    p.stage = Shader::Stage::Cs;
    p.rsrc2 = (9u << 1) | (1u << 7);   // nine user-data SGPRs, then the group's x
    p.threads[0] = 64;
    p.threads[1] = p.threads[2] = 1;
    Shader::Translated t;
    bool ok = Shader::Translate(c, p, nullptr, &t);
    Assert::IsTrue(ok, std::wstring(t.error.begin(), t.error.end()).c_str());
    Assert::IsTrue(t.hlsl.find("[numthreads(64, 1, 1)]") != std::string::npos);
    Assert::IsTrue(t.hlsl.find("uint s9 = group.x;") != std::string::npos);
    Assert::IsTrue(t.hlsl.find("v0 = thread.x") != std::string::npos);
    Assert::IsTrue(t.dxil.size() > 0);
  }
};
```

`FirstRun::Parsed(code)` is the shader labs' test container (one vertex program, a table at user-data dword 8) around `code`, parsed; the test makes its program a compute program. It's in `FirstRunTests.cpp`.

---

## Exercises

**5.1** Why must loads and stores go through helpers written after the program is read, rather than calls on the view written as each instruction is met?

**5.2** A program's group is 64 threads, and the host GPU runs waves of 32. Does anything here change?

**5.3** Why does a UAV make its resource `gpuWritten` for good?

---

## Done when

- [ ] compute programs translate: group size, IDs in RSRC2's order, thread IDs;
- [ ] image stores, image loads through helpers, A16 and D16;
- [ ] tables are a range per view, SRV or UAV; written images are UAVs;
- [ ] host compute pipelines and dispatches; the frame line skips none;
- [ ] the `LabFr05` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 5.1</summary>

Because the view's HLSL type depends on the whole program: a `Texture2D` can be loaded but not stored to, and an `RWTexture2D` is loaded without a mip and with `[]`. An `image_load` met before the `image_store` that makes its view a UAV would otherwise be written for the wrong type. Helpers are declared with the view's final type, and every use calls them.
</details>

<details>
<summary>Exercise 5.2</summary>

Not for these programs: one host thread per console lane, each with its own thread ID and group ID, and nothing that reads another lane. `[numthreads(64, 1, 1)]` asks the host for 64-thread groups, which it runs as two waves; that only matters to programs that read across lanes or use LDS, which the shader roadmap's wave plan is for.
</details>

<details>
<summary>Exercise 5.3</summary>

Its host texture now holds what the GPU wrote, which title memory doesn't (lab 03): a copy from title memory would overwrite it. The flag stops `Refresh` from ever doing that.
</details>
