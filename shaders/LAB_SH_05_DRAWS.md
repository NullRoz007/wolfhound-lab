# Lab SH-05: Draws on the host

**Goal:** run the title's draws. Lists record what draws need; the first draw with a pipeline translates its shaders and builds a host pipeline; every draw makes host views from the descriptor records its program reads, fills the user data, and draws. The console's rectangle lists get a geometry shader.

**Time:** 2 days.

**You'll touch:** `src/HLE/D3D12X.cpp`, `src/Gpu/Translate.cpp`, `include/Shader.h`, `WolfhoundTests/ShaderTests.cpp`.

**Before you start:** lab 04. GPU labs 04 (descriptor records), 07 (pipelines) and 09 (list commands); memory lab 08 (`Gpu::Translate` and `Gpu::Locate`).

---

## Part 0: What a draw needs

| What | Where it comes from |
|---|---|
| The host pipeline | the pipeline's state (lab 03), its translated shaders, a root signature of our own |
| User data | the list's root arguments, placed by the program's root layout (lab 01) |
| Views | the descriptor records in the table slots the program reads (lab 04's bindings) |
| Vertices and indices | the list's vertex and index buffers: title addresses, through `Gpu::Translate` |
| Targets | the list's render target and depth records (GPU lab 09's clears read the same) |
| Viewports, scissors, blend factor, stencil reference, topology | the list |

Title GPU addresses are title memory addresses (GPU lab 03's `GetGPUVirtualAddress` returns the resource's address), so every one of them goes through the memory system's mirrors.

---

## Part 1: Lists record

GPU lab 09 ignored the state calls. Now the list keeps them, in a `DrawState` made on first use:

```cpp
// Root arguments by root parameter: a table's or a view's address, or
// constants.
struct RootArgs {
  uint64_t value[64];
  uint32_t constants[64][32];
};

struct DrawState {
  RootArgs graphics, compute;
  D3D12_INDEX_BUFFER_VIEW indices;
  D3D12_VERTEX_BUFFER_VIEW vertices[32];
  D3D12_PRIMITIVE_TOPOLOGY topology;
  D3D12_VIEWPORT viewports[16];
  UINT viewportCount;
  D3D12_RECT scissors[16];
  UINT scissorCount;
  FLOAT blend[4];
  UINT stencil;
  SIZE_T targets[8];
  UINT targetCount;
  SIZE_T depth;
};
```

with `struct DrawState *draw;` after the list's `pipeline`, deleted with the list. The recording calls:

```cpp
static DrawState &Draws(List *l) {
  if(!l->draw) l->draw = new DrawState();
  return *l->draw;
}

static void STDMETHODCALLTYPE ListTopology(List *self, D3D12_PRIMITIVE_TOPOLOGY t) { Draws(self).topology = t; }

static void STDMETHODCALLTYPE ListViewports(List *self, UINT count, const D3D12_VIEWPORT *v) {
  DrawState &d = Draws(self);
  d.viewportCount = (std::min)(count, 16u);
  if(v) memcpy(d.viewports, v, d.viewportCount * sizeof *v);
}

static void STDMETHODCALLTYPE ListScissors(List *self, UINT count, const D3D12_RECT *r) {
  DrawState &d = Draws(self);
  d.scissorCount = (std::min)(count, 16u);
  if(r) memcpy(d.scissors, r, d.scissorCount * sizeof *r);
}

static void STDMETHODCALLTYPE ListBlendFactor(List *self, const FLOAT *f) {
  if(f) memcpy(Draws(self).blend, f, sizeof(FLOAT) * 4);
}

static void STDMETHODCALLTYPE ListStencilRef(List *self, UINT ref) { Draws(self).stencil = ref; }

static void STDMETHODCALLTYPE ListComputeTable(List *self, UINT slot, D3D12_GPU_DESCRIPTOR_HANDLE h) {
  if(slot < 64) Draws(self).compute.value[slot] = h.ptr;
}
static void STDMETHODCALLTYPE ListGraphicsTable(List *self, UINT slot, D3D12_GPU_DESCRIPTOR_HANDLE h) {
  if(slot < 64) Draws(self).graphics.value[slot] = h.ptr;
}
static void STDMETHODCALLTYPE ListComputeConstant(List *self, UINT slot, UINT value, UINT at) {
  if(slot < 64 && at < 32) Draws(self).compute.constants[slot][at] = value;
}
static void STDMETHODCALLTYPE ListGraphicsConstant(List *self, UINT slot, UINT value, UINT at) {
  if(slot < 64 && at < 32) Draws(self).graphics.constants[slot][at] = value;
}
static void Constants(RootArgs &args, UINT slot, UINT count, const void *data, UINT at) {
  if(slot >= 64 || !data) return;
  for(UINT k = 0; k < count && at + k < 32; k++) args.constants[slot][at + k] = ((const uint32_t *)data)[k];
}
static void STDMETHODCALLTYPE ListComputeConstants(List *self, UINT slot, UINT count, const void *data, UINT at) {
  Constants(Draws(self).compute, slot, count, data, at);
}
static void STDMETHODCALLTYPE ListGraphicsConstants(List *self, UINT slot, UINT count, const void *data, UINT at) {
  Constants(Draws(self).graphics, slot, count, data, at);
}
static void STDMETHODCALLTYPE ListComputeView(List *self, UINT slot, D3D12_GPU_VIRTUAL_ADDRESS address) {
  if(slot < 64) Draws(self).compute.value[slot] = address;
}
static void STDMETHODCALLTYPE ListGraphicsView(List *self, UINT slot, D3D12_GPU_VIRTUAL_ADDRESS address) {
  if(slot < 64) Draws(self).graphics.value[slot] = address;
}

static void STDMETHODCALLTYPE ListIndexBuffer(List *self, const D3D12_INDEX_BUFFER_VIEW *v) {
  Draws(self).indices = v ? *v : D3D12_INDEX_BUFFER_VIEW{};
}

static void STDMETHODCALLTYPE ListVertexBuffers(List *self, UINT first, UINT count, const D3D12_VERTEX_BUFFER_VIEW *v) {
  DrawState &d = Draws(self);
  for(UINT k = 0; k < count && first + k < 32; k++) d.vertices[first + k] = v ? v[k] : D3D12_VERTEX_BUFFER_VIEW{};
}

// Render target views are 128-byte records in our heaps.
static void STDMETHODCALLTYPE ListRenderTargets(List *self, UINT count, const D3D12_CPU_DESCRIPTOR_HANDLE *targets,
                                                BOOL range, const D3D12_CPU_DESCRIPTOR_HANDLE *depth) {
  DrawState &d = Draws(self);
  d.targetCount = (std::min)(count, 8u);
  for(UINT k = 0; k < d.targetCount; k++) d.targets[k] = targets ? (range ? targets[0].ptr + 128 * k : targets[k].ptr) : 0;
  d.depth = depth ? depth->ptr : 0;
}
```

and in the list's table (slot numbers from GPU lab 02's notes: older numbering, below 59 the same):

```cpp
  list.Table()[12] = (void *)&ListDrawInstanced;
  list.Table()[13] = (void *)&ListDrawIndexedInstanced;
  list.Table()[25] = (void *)&ListSetPipeline;
  list.Table()[20] = (void *)&ListTopology;
  list.Table()[21] = (void *)&ListViewports;
  list.Table()[22] = (void *)&ListScissors;
  list.Table()[23] = (void *)&ListBlendFactor;
  list.Table()[24] = (void *)&ListStencilRef;
  list.Table()[35] = (void *)&ListComputeTable;
  list.Table()[36] = (void *)&ListGraphicsTable;
  list.Table()[37] = (void *)&ListComputeConstant;
  list.Table()[38] = (void *)&ListGraphicsConstant;
  list.Table()[39] = (void *)&ListComputeConstants;
  list.Table()[40] = (void *)&ListGraphicsConstants;
  for(int i : {41, 43, 45}) list.Table()[i] = (void *)&ListComputeView;
  for(int i : {42, 44, 46}) list.Table()[i] = (void *)&ListGraphicsView;
  list.Table()[47] = (void *)&ListIndexBuffer;
  list.Table()[48] = (void *)&ListVertexBuffers;
  list.Table()[50] = (void *)&ListRenderTargets;
```

Take 20–24, 35–48 and 50 out of the ignored slots. Root signatures (33, 34) stay ignored: the program's root layout already says what each root parameter is.

---

## Part 2: Translations, cached

The decoder's specifications are found next to Wolfhound or in the source tree; a container is read from the pipeline's copy; a translation is cached by its containers' checksums, a pixel shader's together with its vertex shader's:

```cpp
// The decoder's specifications: next to us, or in the source tree.
static bool ShadersReady() {
  static bool ready = [] {
    wchar_t exe[MAX_PATH];
    GetModuleFileNameW(nullptr, exe, MAX_PATH);
    std::wstring dir(exe);
    dir = dir.substr(0, dir.find_last_of(L'\\'));
    for(std::wstring candidate : {dir + L"\\isa_specs", dir + L"\\..\\..\\Wolfhound\\external\\isa_specs"}) {
      std::string folder(candidate.begin(), candidate.end());
      if(GetFileAttributesW((candidate + L"\\amdgpu_isa_rdna2.xml").c_str()) != INVALID_FILE_ATTRIBUTES) {
        bool ok = Shader::Init(folder);
        fprintf(stderr, "[shader] decoder %s (%s)\n", ok ? "loaded" : "failed to load", folder.c_str());
        return ok;
      }
    }
    fprintf(stderr, "[shader] no amdgpu_isa_rdna2.xml found: draws stay skipped\n");
    return false;
  }();
  return ready;
}

// A container, read again from the pipeline's copy.
static bool Container(const ShaderCode &code, Shader::Container *out, std::string *why) {
  if(!code.copy) {
    *why = "no shader container";
    return false;
  }
  return Shader::Parse(code.at, code.bytes, out, why);
}

static std::mutex translationLock;
static std::map<std::string, std::shared_ptr<Shader::Translated>> translations;

// One stage's translation, cached by the containers' checksums.
static std::shared_ptr<Shader::Translated> Translation(const ShaderCode &code, Shader::Stage stage,
                                                       const ShaderCode *vertex) {
  std::string key = Hex(code.checksum, 16) + (vertex ? Hex(vertex->checksum, 16) : "");
  {
    std::lock_guard<std::mutex> hold(translationLock);
    auto it = translations.find(key);
    if(it != translations.end()) return it->second;
  }
  auto t = std::make_shared<Shader::Translated>();
  Shader::Container c, v;
  std::string why;
  if(!Container(code, &c, &why) || (vertex && !Container(*vertex, &v, &why))) {
    t->error = why;
  } else {
    const Shader::Program *program = nullptr;
    for(auto &p : c.programs)
      if(p.stage == stage) program = &p;
    if(!program) t->error = "no program for the stage";
    else Shader::Translate(c, *program, vertex ? &v : nullptr, t.get());
  }
  if(!t->error.empty()) fprintf(stderr, "[shader] %s: %s\n", Hex(code.checksum, 16).c_str(), t->error.c_str());
  else fprintf(stderr, "[shader] %s translated (%zu bytes of DXIL)\n", Hex(code.checksum, 16).c_str(), t->dxil.size());
  char dump[MAX_PATH];
  size_t dumpLength = 0;
  if(!getenv_s(&dumpLength, dump, "WOLFHOUND_SHADER_DUMP") && dumpLength) {
    std::string path = std::string(dump) + "\\" + Hex(code.checksum, 16) + ".hlsl";
    FILE *f = nullptr;
    if(!fopen_s(&f, path.c_str(), "wb") && f) {
      fwrite(t->hlsl.data(), 1, t->hlsl.size(), f);
      fclose(f);
    }
  }
  std::lock_guard<std::mutex> hold(translationLock);
  translations[key] = t;
  return t;
}
```

With `WOLFHOUND_SHADER_DUMP` set to a folder, each translation's HLSL is written there.

---

## Part 3: A host pipeline

**The root signature is ours.** Per stage: the user data and strides as root constants in `b0`, and a table of SRVs for its views. Per sampler the code builds: a static sampler, decoded from its four words:

```cpp
// A sampler the code builds (an S#), as a host static sampler.
static D3D12_STATIC_SAMPLER_DESC StaticSampler(const Shader::Sampler &s, UINT reg, D3D12_SHADER_VISIBILITY vis) {
  static const D3D12_TEXTURE_ADDRESS_MODE modes[] = {
      D3D12_TEXTURE_ADDRESS_MODE_WRAP,   D3D12_TEXTURE_ADDRESS_MODE_MIRROR,      D3D12_TEXTURE_ADDRESS_MODE_CLAMP,
      D3D12_TEXTURE_ADDRESS_MODE_MIRROR_ONCE, D3D12_TEXTURE_ADDRESS_MODE_BORDER, D3D12_TEXTURE_ADDRESS_MODE_MIRROR_ONCE,
      D3D12_TEXTURE_ADDRESS_MODE_BORDER, D3D12_TEXTURE_ADDRESS_MODE_MIRROR_ONCE};
  uint32_t w0 = s.words[0], w1 = s.words[1], w2 = s.words[2], w3 = s.words[3];
  D3D12_STATIC_SAMPLER_DESC d = {};
  d.AddressU = modes[w0 & 7];
  d.AddressV = modes[(w0 >> 3) & 7];
  d.AddressW = modes[(w0 >> 6) & 7];
  uint32_t ratio = (w0 >> 9) & 7, compare = (w0 >> 12) & 7;
  uint32_t mag = (w2 >> 20) & 3, min = (w2 >> 22) & 3, mip = (w2 >> 26) & 3;
  bool linearMag = mag == 1 || mag == 3, linearMin = min == 1 || min == 3, linearMip = mip == 2;
  int f = (linearMip ? 1 : 0) | (linearMag ? 4 : 0) | (linearMin ? 0x10 : 0);
  if((mag >= 2 || min >= 2) && ratio) {
    f = D3D12_FILTER_ANISOTROPIC;
    d.MaxAnisotropy = 1u << ratio;
  }
  if(s.compare) f |= 0x80;
  d.Filter = D3D12_FILTER(f);
  d.ComparisonFunc = D3D12_COMPARISON_FUNC(compare + 1);
  d.MinLOD = float(w1 & 0xfff) / 256.0f;
  d.MaxLOD = float((w1 >> 12) & 0xfff) / 256.0f;
  d.MipLODBias = float(int32_t((w2 & 0x3fff) << 18) >> 18) / 256.0f;
  uint32_t border = w3 >> 30;
  d.BorderColor = border == 1 ? D3D12_STATIC_BORDER_COLOR_OPAQUE_BLACK
                  : border == 2 ? D3D12_STATIC_BORDER_COLOR_OPAQUE_WHITE
                                : D3D12_STATIC_BORDER_COLOR_TRANSPARENT_BLACK;
  d.ShaderRegister = reg;
  d.ShaderVisibility = vis;
  return d;
}

// The dwords of a stage's b0: its user data, then the views' strides.
static uint32_t ConstantDwords(const Shader::Translated &t) {
  return 4 * (std::max)(1u, (t.userDwords + 3) / 4) + 4 * (std::max)(1u, uint32_t(t.views.size() + 3) / 4);
}
```

The first screen's sampler, `00000400 00c00000 18f00000 00000000`: wrap on all three axes, anisotropic filtering (both filters 3, mip filter linear) with ratio 2, so 4×, levels 0 to 12.

**The pipeline** is the title's state with our shaders and root signature, and host formats:

```cpp
// The console's topologies the host lacks: rectangle lists, and the type a
// pipeline drawing them has.
static const D3D12_PRIMITIVE_TOPOLOGY RECT_LIST = D3D12_PRIMITIVE_TOPOLOGY(17);
static const D3D12_PRIMITIVE_TOPOLOGY_TYPE RECT_TYPE = D3D12_PRIMITIVE_TOPOLOGY_TYPE(19);

// Builds the host's root signature and pipeline from a pipeline's state the
// first time a draw uses it (with topology `topology`); false (and said
// once) if it can't be.
static bool HostPipeline(PipelineState &s, D3D12_PRIMITIVE_TOPOLOGY topology) {
  std::lock_guard<std::mutex> hold(s.lock);
  if(s.tried) return s.host != nullptr;
  s.tried = true;
  if(!ShadersReady() || !s.vs.at || !s.ps.at) return false;
  s.vsCode = Translation(s.vs, Shader::Stage::Vs, nullptr);
  s.psCode = Translation(s.ps, Shader::Stage::Ps, &s.vs);
  if(!s.vsCode->error.empty() || !s.psCode->error.empty()) return false;
  std::vector<D3D12_ROOT_PARAMETER> params;
  std::vector<D3D12_DESCRIPTOR_RANGE> ranges;
  ranges.reserve(2);
  std::vector<D3D12_STATIC_SAMPLER_DESC> samplers;
  const Shader::Translated *stages[2] = {s.vsCode.get(), s.psCode.get()};
  D3D12_SHADER_VISIBILITY vis[2] = {D3D12_SHADER_VISIBILITY_VERTEX, D3D12_SHADER_VISIBILITY_PIXEL};
  for(int k = 0; k < 2; k++) {
    D3D12_ROOT_PARAMETER p = {};
    p.ParameterType = D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
    p.Constants = {0, 0, ConstantDwords(*stages[k])};
    p.ShaderVisibility = vis[k];
    s.constants[k] = uint32_t(params.size());
    params.push_back(p);
  }
  for(int k = 0; k < 2; k++) {
    if(stages[k]->views.empty()) continue;
    ranges.push_back({D3D12_DESCRIPTOR_RANGE_TYPE_SRV, UINT(stages[k]->views.size()), 0, 0, 0});
    D3D12_ROOT_PARAMETER p = {};
    p.ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
    p.DescriptorTable = {1, &ranges.back()};
    p.ShaderVisibility = vis[k];
    s.tables[k] = int(params.size());
    params.push_back(p);
  }
  for(int k = 0; k < 2; k++)
    for(UINT r = 0; r < stages[k]->samplers.size(); r++) samplers.push_back(StaticSampler(stages[k]->samplers[r], r, vis[k]));
  D3D12_ROOT_SIGNATURE_DESC rd = {UINT(params.size()), params.data(), UINT(samplers.size()), samplers.data(),
                                  D3D12_ROOT_SIGNATURE_FLAG_ALLOW_INPUT_ASSEMBLER_INPUT_LAYOUT};
  ID3DBlob *blob = nullptr, *errors = nullptr;
  HRESULT hr = D3D12SerializeRootSignature(&rd, D3D_ROOT_SIGNATURE_VERSION_1, &blob, &errors);
  if(SUCCEEDED(hr)) hr = HostDevice()->CreateRootSignature(0, blob->GetBufferPointer(), blob->GetBufferSize(),
                                                          IID_PPV_ARGS(&s.rootSignature));
  if(blob) blob->Release();
  if(FAILED(hr)) {
    fprintf(stderr, "[shader] root signature -> 0x%08lx %s\n", hr, errors ? (const char *)errors->GetBufferPointer() : "");
    if(errors) errors->Release();
    return false;
  }
  if(errors) errors->Release();
  D3D12_GRAPHICS_PIPELINE_STATE_DESC d = s.graphics;
  d.pRootSignature = s.rootSignature;
  d.VS = {s.vsCode->dxil.data(), s.vsCode->dxil.size()};
  d.PS = {s.psCode->dxil.data(), s.psCode->dxil.size()};
  d.DS = d.HS = d.GS = {};
  d.StreamOutput = {};
  d.CachedPSO = {};
  d.Flags = D3D12_PIPELINE_STATE_FLAG_NONE;
  d.NodeMask = 0;
  for(UINT k = 0; k < 8; k++) d.RTVFormats[k] = HostFormat(d.RTVFormats[k]);
  d.DSVFormat = HostFormat(d.DSVFormat);
  if(!d.SampleDesc.Count) d.SampleDesc.Count = 1;
  s.rect = d.PrimitiveTopologyType == RECT_TYPE || topology == RECT_LIST;
  if(s.rect) {
    Shader::Container v;
    std::string why;
    if(!Container(s.vs, &v, &why) || !Shader::RectList(v, &s.rectList, &why)) {
      fprintf(stderr, "[shader] rectangle list geometry shader: %s\n", why.c_str());
      return false;
    }
    d.GS = {s.rectList.data(), s.rectList.size()};
    d.PrimitiveTopologyType = D3D12_PRIMITIVE_TOPOLOGY_TYPE_TRIANGLE;
    d.RasterizerState.CullMode = D3D12_CULL_MODE_NONE;
  }
  if(d.PrimitiveTopologyType < D3D12_PRIMITIVE_TOPOLOGY_TYPE_POINT ||
     d.PrimitiveTopologyType > D3D12_PRIMITIVE_TOPOLOGY_TYPE_PATCH) {
    static std::atomic<int> said;
    if(said++ < 3) fprintf(stderr, "[shader] pipeline topology type %d: drawn as triangles\n", d.PrimitiveTopologyType);
    d.PrimitiveTopologyType = D3D12_PRIMITIVE_TOPOLOGY_TYPE_TRIANGLE;
  }
  hr = HostDevice()->CreateGraphicsPipelineState(&d, IID_PPV_ARGS(&s.host));
  if(FAILED(hr)) {
    fprintf(stderr, "[shader] host pipeline (%s + %s) -> 0x%08lx\n", Hex(s.vs.checksum, 16).c_str(),
            Hex(s.ps.checksum, 16).c_str(), hr);
    // the debug layer says why (Debug builds)
    ID3D12InfoQueue *info = nullptr;
    if(SUCCEEDED(HostDevice()->QueryInterface(IID_PPV_ARGS(&info)))) {
      UINT64 count = info->GetNumStoredMessages();
      for(UINT64 k = count > 4 ? count - 4 : 0; k < count; k++) {
        SIZE_T size = 0;
        info->GetMessage(k, nullptr, &size);
        std::vector<uint8_t> m(size);
        if(SUCCEEDED(info->GetMessage(k, (D3D12_MESSAGE *)m.data(), &size)))
          fprintf(stderr, "  %s\n", ((D3D12_MESSAGE *)m.data())->pDescription);
      }
      info->Release();
    }
    return false;
  }
  fprintf(stderr, "[shader] host pipeline ready (%s + %s)\n", Hex(s.vs.checksum, 16).c_str(), Hex(s.ps.checksum, 16).c_str());
  return true;
}
```

It's built once, the first time a draw uses the pipeline; a failure is said once, with the debug layer's reason (in Debug builds), and that pipeline's draws stay skipped.

---

## Part 4: Rectangle lists

Two of the first screen's pipelines failed with "invalid primitive topology type": their description says type **19**, and the list sets topology **17**, neither of which D3D12 has. They're the console's **rectangle list**: three vertices make a rectangle, and the GPU makes the fourth. Full-screen passes use it: one rectangle, no seam to worry about.

D3D12 has no such topology, so a geometry shader makes it: for each triangle of three, find the corner whose edges meet at a right angle, add the vertex across from it, and output two triangles. Every output (position and parameters alike) of the new vertex is made the same way, `a + b - corner`, which is what linear interpolation across a rectangle gives:

```cpp
// The console's rectangle lists: three vertices a rectangle, the fourth made
// by the GPU. Here a geometry shader finds the corner whose edges meet at a
// right angle and adds the vertex across from it, every output made the
// same way (a + b - corner), then two triangles.
bool RectList(const Container &vertex, std::vector<uint8_t> *dxil, std::string *error) {
  std::string fields = "  float4 pos : SV_Position;\n", make = "  f.pos = a.pos + b.pos - m.pos;\n";
  for(size_t k = 0; k < vertex.outputs.size(); k++) {
    const Element &e = vertex.outputs[k];
    if(e.systemValue) continue;
    uint32_t lo = 4, hi = 0;
    for(uint32_t c = 0; c < 4; c++)
      if((e.mask >> c) & 1) { lo = std::min(lo, c); hi = c; }
    uint32_t width = lo > hi ? 1 : hi - lo + 1;
    const char *t = e.componentType == 1 ? "uint" : e.componentType == 2 ? "int" : "float";
    std::string type = width == 1 ? t : std::string(t) + std::to_string(width);
    fields += Format("  %s out%zu : %s%u;\n", type.c_str(), k, e.name.c_str(), e.index);
    make += e.componentType == 3 ? Format("  f.out%zu = a.out%zu + b.out%zu - m.out%zu;\n", k, k, k, k)
                                 : Format("  f.out%zu = m.out%zu;\n", k, k);
  }
  std::string hlsl = "struct V {\n" + fields + "};\n" + R"([maxvertexcount(4)]
void main(triangle V i[3], inout TriangleStream<V> o) {
  uint c = 0;
  float best = 3.402823e38f;
  for(uint k = 0; k < 3; k++) {
    float2 p = i[k].pos.xy / i[k].pos.w;
    float2 x = i[(k + 1) % 3].pos.xy / i[(k + 1) % 3].pos.w - p;
    float2 y = i[(k + 2) % 3].pos.xy / i[(k + 2) % 3].pos.w - p;
    float d = abs(dot(normalize(x), normalize(y)));
    if(d < best) { best = d; c = k; }
  }
  V m = i[c], a = i[(c + 1) % 3], b = i[(c + 2) % 3], f;
)" + make + R"(  o.Append(m);
  o.Append(a);
  o.Append(b);
  o.Append(f);
}
```

declared in `Shader.h` beside `Translate`. `Compile` takes `Stage::Gs` as `gs_6_0`. The pipeline gets the geometry shader, triangle topology, and no culling (a rectangle's two triangles mustn't be culled for facing); draws with topology 17 use a triangle list.

---

## Part 5: Views from records

The views live in a host **shader-visible** heap, used as a ring: a submission waits for its work (GPU lab 02), so a slot is free again long before the ring comes round. Render target and depth views get rings of their own:

```cpp
// The host's shader-visible view heap, used as a ring: a submission waits
// for its work, so a slot is free again long before the ring comes round.
static const UINT VIEW_RING = 1 << 18, TARGET_RING = 4096;
static ID3D12DescriptorHeap *viewRing, *targetRing, *depthRing;
static std::atomic<uint64_t> viewNext, targetNext, depthNext;
static UINT viewStep, targetStep, depthStep;

static bool Rings() {
  static bool ok = [] {
    D3D12_DESCRIPTOR_HEAP_DESC d = {D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV, VIEW_RING,
                                    D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE, 0};
    if(FAILED(HostDevice()->CreateDescriptorHeap(&d, IID_PPV_ARGS(&viewRing)))) return false;
    d = {D3D12_DESCRIPTOR_HEAP_TYPE_RTV, TARGET_RING, D3D12_DESCRIPTOR_HEAP_FLAG_NONE, 0};
    if(FAILED(HostDevice()->CreateDescriptorHeap(&d, IID_PPV_ARGS(&targetRing)))) return false;
    d = {D3D12_DESCRIPTOR_HEAP_TYPE_DSV, TARGET_RING, D3D12_DESCRIPTOR_HEAP_FLAG_NONE, 0};
    if(FAILED(HostDevice()->CreateDescriptorHeap(&d, IID_PPV_ARGS(&depthRing)))) return false;
    viewStep = HostDevice()->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
    targetStep = HostDevice()->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_RTV);
    depthStep = HostDevice()->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_DSV);
    return true;
  }();
  return ok;
}

// `count` consecutive slots of the view ring.
static UINT ViewSlots(UINT count) {
  for(;;) {
    uint64_t at = viewNext.fetch_add(count) % VIEW_RING;
    if(at + count <= VIEW_RING) return UINT(at);
  }
}

static D3D12_CPU_DESCRIPTOR_HANDLE RingCpu(ID3D12DescriptorHeap *h, UINT step, UINT at) {
  D3D12_CPU_DESCRIPTOR_HANDLE c = h->GetCPUDescriptorHandleForHeapStart();
  c.ptr += SIZE_T(at) * step;
  return c;
}
```

**Buffers are raw views of the mirror.** Whatever the record says (a constant buffer, a typed or structured buffer, a placed view), the program reads dwords at byte addresses, so a raw view (`R32_TYPELESS`, `D3D12_BUFFER_SRV_FLAG_RAW`) of the right range of the region's mirror is all it needs. `Gpu::Locate` gives the mirror and the offset, mapping its tiles; a view goes no further than its region:

```cpp
// A raw view of title memory, through its region's mirror.
static bool RawView(uint64_t address, uint64_t bytes, D3D12_CPU_DESCRIPTOR_HANDLE at) {
  D3D12_SHADER_RESOURCE_VIEW_DESC d = {};
  d.Format = DXGI_FORMAT_R32_TYPELESS;
  d.ViewDimension = D3D12_SRV_DIMENSION_BUFFER;
  d.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
  d.Buffer.Flags = D3D12_BUFFER_SRV_FLAG_RAW;
  ID3D12Resource *mirror = nullptr;
  uint64_t offset = 0;
  // no further than its region goes
  if(const Memory::Region *region = address ? Memory::Find((const void *)address) : nullptr)
    bytes = (std::min)(bytes, uint64_t(region->base + region->size - (const uint8_t *)address));
  bytes &= ~3ull;
  if(!address || !bytes || !Gpu::Locate((const void *)(address & ~3ull), size_t(bytes), &mirror, &offset)) {
    d.Buffer.NumElements = 1;
    HostDevice()->CreateShaderResourceView(nullptr, &d, at);
    return false;
  }
  d.Buffer.FirstElement = offset / 4;
  d.Buffer.NumElements = UINT(bytes / 4);
  HostDevice()->CreateShaderResourceView(mirror, &d, at);
  return true;
}
```

This is the memory architecture's path: one mirror per region, no copy per buffer.

**Images are host textures** (GPU lab 03): the record's resource and view description, with the host format. Everything a draw reads or writes moves to the right state around the draw and back to `COMMON`, as every command leaves resources (GPU lab 09):

```cpp
static uint32_t FormatBytes(DXGI_FORMAT f) {
  switch(f) {
  case DXGI_FORMAT_R32G32B32A32_FLOAT: case DXGI_FORMAT_R32G32B32A32_UINT: case DXGI_FORMAT_R32G32B32A32_SINT: return 16;
  case DXGI_FORMAT_R32G32B32_FLOAT: case DXGI_FORMAT_R32G32B32_UINT: case DXGI_FORMAT_R32G32B32_SINT: return 12;
  case DXGI_FORMAT_R32G32_FLOAT: case DXGI_FORMAT_R32G32_UINT: case DXGI_FORMAT_R16G16B16A16_FLOAT:
  case DXGI_FORMAT_R16G16B16A16_UINT: case DXGI_FORMAT_R16G16B16A16_UNORM: return 8;
  case DXGI_FORMAT_R16G16_FLOAT: case DXGI_FORMAT_R16G16_UINT: case DXGI_FORMAT_R16G16_UNORM: return 4;
  case DXGI_FORMAT_R16_FLOAT: case DXGI_FORMAT_R16_UINT: case DXGI_FORMAT_R16_UNORM: return 2;
  case DXGI_FORMAT_R8_UINT: case DXGI_FORMAT_R8_UNORM: return 1;
  default: return 4;
  }
}

struct Bound {
  std::vector<ID3D12Resource *> textures;   // to move to a shader resource state around the draw
  std::vector<ID3D12Resource *> targets;
  ID3D12Resource *depth = nullptr;
  std::string missing;                      // the first view that couldn't be made
};

// One view a translated program reads, made from what the list bound.
static void MakeView(const Shader::Binding &b, const RootArgs &args, D3D12_CPU_DESCRIPTOR_HANDLE at, uint32_t *stride,
                     Bound *bound) {
  *stride = 0;
  if(b.kind == Shader::Binding::ROOT) {
    if(!RawView(args.value[b.slot], 1 << 20, at) && bound->missing.empty()) bound->missing = "a root view";
    return;
  }
  const ViewRecord *record = (const ViewRecord *)(args.value[b.slot] + b.offset);
  View v{};
  bool found = false;
  if(args.value[b.slot] && Readable(record, sizeof *record) && record->tag == RECORD_VIEW) {
    std::lock_guard<std::mutex> hold(viewLock);
    if(record->index < views.size()) {
      v = views[record->index];
      found = true;
    }
  }
  if(!found) {
    if(bound->missing.empty()) bound->missing = "a table slot without a view record";
    RawView(0, 0, at);
    return;
  }
  Resource *r = (Resource *)v.resource;
  if(b.dwords == 8) {
    // an image: the resource's host texture
    if(v.kind != View::SRV || !r || !r->host) {
      if(bound->missing.empty()) bound->missing = "an image view without a host texture";
      D3D12_SHADER_RESOURCE_VIEW_DESC d = {};
      d.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
      d.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
      d.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
      d.Texture2D.MipLevels = 1;
      HostDevice()->CreateShaderResourceView(nullptr, &d, at);
      return;
    }
    D3D12_SHADER_RESOURCE_VIEW_DESC d = v.srv;
    d.Format = HostFormat(d.Format);
    HostDevice()->CreateShaderResourceView(r->host, v.described ? &d : nullptr, at);
    if(std::find(bound->textures.begin(), bound->textures.end(), r->host) == bound->textures.end())
      bound->textures.push_back(r->host);
    return;
  }
  // a buffer: a raw view of its memory
  uint64_t address = 0, bytes = 0;
  if(v.kind == View::CBV) {
    address = v.cbv.BufferLocation;
    bytes = v.cbv.SizeInBytes;
    *stride = 16;   // a constant buffer's elements are float4s
  } else if(v.kind == View::SRV && r && r->address) {
    uint32_t elem = v.described ? (v.srv.Buffer.StructureByteStride ? v.srv.Buffer.StructureByteStride
                                                                    : (v.srv.Buffer.Flags & D3D12_BUFFER_SRV_FLAG_RAW) ? 4
                                                                                                                         : FormatBytes(v.srv.Format))
                                : 4;
    address = uint64_t(r->address) + (v.described ? v.srv.Buffer.FirstElement * elem : 0);
    bytes = v.described ? uint64_t(v.srv.Buffer.NumElements) * elem : r->bytes;
    *stride = elem;
  } else if(v.kind == View::PLACED_SRV) {
    address = uint64_t(v.placedView[10]) | uint64_t(v.placedView[11]) << 32;
    bytes = v.placedResource.Width;
  }
  if(!RawView(address, bytes, at) && bound->missing.empty()) bound->missing = "a buffer view this can't place";
}
```

The stride a view reports is what lab 04's `idxen` loads multiply an index by. Lab 06 is about getting one of them right.

**User data** comes from the root arguments, by the root layout:

```cpp
// The user-data dwords a stage's program expects, from the root arguments.
static void UserData(const Shader::Translated &t, const RootArgs &args, uint32_t *out) {
  for(auto &r : t.layout) {
    if(r.userData >= t.userDwords) continue;
    switch(r.root) {
    case Shader::ROOT_CONSTANTS:
      for(uint32_t k = 0; k < r.sgprs && r.userData + k < t.userDwords; k++) out[r.userData + k] = args.constants[r.slot][k];
      break;
    case Shader::ROOT_DESCRIPTOR:
    case Shader::ROOT_TABLE:
      out[r.userData] = uint32_t(args.value[r.slot]);
      if(r.sgprs > 1 && r.userData + 1u < t.userDwords) out[r.userData + 1] = uint32_t(args.value[r.slot] >> 32);
      break;
    }
  }
}
```

A table's user data is its address: the program loads descriptors from it, which lab 04 turned into bindings, so the value only matters if a program does arithmetic with it.

---

## Part 6: The draw

```cpp
// A draw on the host: false if the pipeline isn't one this can run yet.
static bool HostDraw(List *self, Bound &bound) {
  static const bool off = [] {
    size_t n = 0;
    char v[8];
    return !getenv_s(&n, v, "WOLFHOUND_NO_DRAWS") && n;
  }();
  if(off) return false;
  Pipeline *p = self->pipeline;
  if(!self->open || !p || p->kind != 0 || !p->state || !self->draw) return false;
  PipelineState &s = *p->state;
  // WOLFHOUND_SKIP=<prefix>,<prefix>...: draws whose vertex shader's checksum
  // starts with one of them don't run, for looking at the others' work
  static const std::vector<std::string> skip = [] {
    char v[256];
    size_t n = 0;
    std::vector<std::string> out;
    if(getenv_s(&n, v, "WOLFHOUND_SKIP") || !n) return out;
    std::string all(v);
    for(size_t at = 0; at < all.size();) {
      size_t comma = all.find(',', at);
      out.push_back(all.substr(at, comma == std::string::npos ? std::string::npos : comma - at));
      at = comma == std::string::npos ? all.size() : comma + 1;
    }
    return out;
  }();
  for(auto &k : skip)
    if(Hex(s.vs.checksum, 16).rfind(k, 0) == 0) return false;
  if(!HostPipeline(s, self->draw->topology) || !Rings()) return false;
  DrawState &d = *self->draw;
  ID3D12GraphicsCommandList *l = self->host;
  ID3D12DescriptorHeap *heaps[] = {viewRing};
  l->SetDescriptorHeaps(1, heaps);
  l->SetGraphicsRootSignature(s.rootSignature);
  l->SetPipelineState(s.host);
  const Shader::Translated *stages[2] = {s.vsCode.get(), s.psCode.get()};
  for(int k = 0; k < 2; k++) {
    const Shader::Translated &t = *stages[k];
    uint32_t constants[128] = {};
    UserData(t, d.graphics, constants);
    uint32_t strides = 4 * (std::max)(1u, (t.userDwords + 3) / 4);
    if(!t.views.empty()) {
      UINT first = ViewSlots(UINT(t.views.size()));
      for(UINT v = 0; v < t.views.size(); v++)
        MakeView(t.views[v], d.graphics, RingCpu(viewRing, viewStep, first + v), &constants[strides + v], &bound);
      D3D12_GPU_DESCRIPTOR_HANDLE g = viewRing->GetGPUDescriptorHandleForHeapStart();
      g.ptr += uint64_t(first) * viewStep;
      l->SetGraphicsRootDescriptorTable(s.tables[k], g);
    }
    l->SetGraphicsRoot32BitConstants(s.constants[k], ConstantDwords(t), constants, 0);
  }
  if(!bound.missing.empty()) {
    static std::atomic<int> said;
    if(said++ < 10) fprintf(stderr, "[shader] a draw runs with %s\n", bound.missing.c_str());
  }
  // input assembly
  l->IASetPrimitiveTopology(s.rect ? D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST : d.topology);
  D3D12_VERTEX_BUFFER_VIEW vb[32];
  for(UINT k = 0; k < 32; k++) {
    vb[k] = d.vertices[k];
    if(vb[k].BufferLocation) vb[k].BufferLocation = Gpu::Translate((const void *)vb[k].BufferLocation, vb[k].SizeInBytes);
  }
  l->IASetVertexBuffers(0, 32, vb);
  // targets
  D3D12_CPU_DESCRIPTOR_HANDLE rtv[8];
  std::vector<ID3D12Resource *> &targets = bound.targets;
  UINT n = 0;
  for(UINT k = 0; k < d.targetCount; k++) {
    const TargetRecord *r = (const TargetRecord *)d.targets[k];
    if(!r || !Readable(r, sizeof *r) || r->tag != RECORD_RTV || !r->resource || !((Resource *)r->resource)->host) continue;
    ID3D12Resource *texture = ((Resource *)r->resource)->host;
    D3D12_RENDER_TARGET_VIEW_DESC desc = r->rtv;
    desc.Format = HostFormat(desc.Format);
    rtv[n] = RingCpu(targetRing, targetStep, UINT(targetNext++ % TARGET_RING));
    HostDevice()->CreateRenderTargetView(texture, r->described ? &desc : nullptr, rtv[n]);
    targets.push_back(texture);
    n++;
  }
  D3D12_CPU_DESCRIPTOR_HANDLE dsv = {};
  ID3D12Resource *&depth = bound.depth;
  if(d.depth) {
    const TargetRecord *r = (const TargetRecord *)d.depth;
    if(Readable(r, sizeof *r) && r->tag == RECORD_DSV && r->resource && ((Resource *)r->resource)->host) {
      depth = ((Resource *)r->resource)->host;
      D3D12_DEPTH_STENCIL_VIEW_DESC desc = r->dsv;
      desc.Format = HostFormat(desc.Format);
      dsv = RingCpu(depthRing, depthStep, UINT(depthNext++ % TARGET_RING));
      HostDevice()->CreateDepthStencilView(depth, r->described ? &desc : nullptr, dsv);
    }
  }
  l->OMSetRenderTargets(n, rtv, FALSE, depth ? &dsv : nullptr);
  l->RSSetViewports(d.viewportCount, d.viewports);
  l->RSSetScissorRects(d.scissorCount, d.scissors);
  l->OMSetBlendFactor(d.blend);
  l->OMSetStencilRef(d.stencil);
  for(ID3D12Resource *t : targets) Around(l, t, D3D12_RESOURCE_STATE_RENDER_TARGET, true);
  if(depth) Around(l, depth, D3D12_RESOURCE_STATE_DEPTH_WRITE, true);
  for(ID3D12Resource *t : bound.textures)
    Around(l, t, D3D12_RESOURCE_STATE_PIXEL_SHADER_RESOURCE | D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, true);
  return true;
}

// After the draw call: every texture back to COMMON, as each command leaves them.
static ID3D12Resource *frameSource;   // see WOLFHOUND_FRAME_SOURCE

static void AfterDraw(List *self, const Bound &bound) {
  ID3D12GraphicsCommandList *l = self->host;
  for(ID3D12Resource *t : bound.textures)
    Around(l, t, D3D12_RESOURCE_STATE_PIXEL_SHADER_RESOURCE | D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, false);
  for(ID3D12Resource *t : bound.targets) Around(l, t, D3D12_RESOURCE_STATE_RENDER_TARGET, false);
  if(bound.depth) Around(l, bound.depth, D3D12_RESOURCE_STATE_DEPTH_WRITE, false);
  drawsRun++;
  // WOLFHOUND_FRAME_SOURCE=<prefix>: the frame dump saves the first texture
  // that pipeline's draws read, not the frame
  static const std::string source = [] {
    char v[40];
    size_t n = 0;
    return !getenv_s(&n, v, "WOLFHOUND_FRAME_SOURCE") && n ? std::string(v) : std::string();
  }();
  if(!source.empty() && !bound.textures.empty() && Hex(self->pipeline->state->vs.checksum, 16).rfind(source, 0) == 0)
    frameSource = bound.textures[0];
}

static void STDMETHODCALLTYPE ListDrawInstanced(List *self, UINT vertices, UINT instances, UINT firstVertex,
                                                UINT firstInstance) {
  Bound bound;
  if(!HostDraw(self, bound)) {
    SkipDraw(self);
    return;
  }
  FirstUse(self, "");
  Describe(self, bound, vertices, instances);
  self->host->DrawInstanced(vertices, instances, firstVertex, firstInstance);
  AfterDraw(self, bound);
}

static void STDMETHODCALLTYPE ListDrawIndexedInstanced(List *self, UINT indices, UINT instances, UINT firstIndex,
                                                       INT baseVertex, UINT firstInstance) {
  Bound bound;
  if(!HostDraw(self, bound)) {
    SkipDraw(self);
    return;
  }
  FirstUse(self, "");
  D3D12_INDEX_BUFFER_VIEW ib = self->draw->indices;
  if(ib.BufferLocation) ib.BufferLocation = Gpu::Translate((const void *)ib.BufferLocation, ib.SizeInBytes);
  self->host->IASetIndexBuffer(&ib);
  Describe(self, bound, indices, instances);
  self->host->DrawIndexedInstanced(indices, instances, firstIndex, baseVertex, firstInstance);
  AfterDraw(self, bound);
}
```

(`HostDraw` begins with lab 06's switches for looking at one pipeline's work; leave them out for now.) A draw the host can't run is still counted as skipped, so the frame line shows what's left.

Run the title. All five pipelines build:

```
[shader] 1f20156114655c9b2e129770b311d31d translated (3000 bytes of DXIL)
[shader] ea3d73fafa27615769658a6e640efc62 translated (3244 bytes of DXIL)
[shader] host pipeline ready (1f20156114655c9b2e129770b311d31d + ea3d73fafa27615769658a6e640efc62)
[shader] draw uses 1f20156114655c9b2e129770b311d31d ea3d73fafa27615769658a6e640efc62
...
```

and a little later, the title stops. Lab 06 is the hunt.

---

## Part 7: Tests

```cpp
// Shader lab 05: rectangle lists.
TEST_CLASS(LabSh05Draws) {
 public:
  TEST_METHOD(TheRectangleShaderCompiles) {
    Shader::Container c;
    Shader::Element position = {"POSITION", 0, 0, 3, 0, 0xf}, colour = {"COLOR", 0, 0, 3, 1, 0xf}, id = {"ID", 0, 0, 1, 2, 0x1};
    c.outputs = {position, colour, id};
    std::vector<uint8_t> dxil;
    std::string error;
    Assert::IsTrue(Shader::RectList(c, &dxil, &error), std::wstring(error.begin(), error.end()).c_str());
    Assert::IsTrue(dxil.size() > 0);
  }
};
```

---

## Exercises

**5.1** Why does the host pipeline wait for the first draw, instead of being built when the title creates the pipeline?

**5.2** A rectangle's fourth vertex is `a + b - corner` for every output. When is that the right value for a texture coordinate, and when isn't it?

**5.3** The view ring is 262,144 slots. What decides whether that's enough, and what would you see if it weren't?

---

## Done when

- [ ] lists record their root arguments, buffers, viewports, scissors, blend factor, stencil reference and targets;
- [ ] the first draw with a pipeline translates its shaders and builds a host pipeline, rectangle lists with a geometry shader;
- [ ] draws make their views from records, fill their user data, and run;
- [ ] the `LabSh05` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 5.1</summary>

The title makes about 60,000 pipelines and the first screen draws with six. Translating and compiling every one at creation would cost minutes before the first frame, and most would never be drawn in a session. Building on first use costs a stall the first time each pipeline is drawn, which a cache on disk can remove later.
</details>

<details>
<summary>Exercise 5.2</summary>

It's right whenever the coordinate is an affine function of position across the rectangle, which is what a rectangle with linear texture coordinates has: interpolation is linear, so the opposite corner's value is the sum of its neighbours' less the corner's. It's wrong for values that aren't linear over the rectangle, such as perspective-divided coordinates on a rectangle that isn't screen-aligned; the console's rectangle lists are screen-aligned by design.
</details>

<details>
<summary>Exercise 5.3</summary>

How many views the frames between two waits use: the ring only has to hold one submission's worth before the queue waits. Here a frame uses a few dozen. Too small a ring would hand out slots the GPU is still reading, and draws would read other draws' views: flickering, wrong textures, or a device removal from a view of the wrong kind.
</details>
