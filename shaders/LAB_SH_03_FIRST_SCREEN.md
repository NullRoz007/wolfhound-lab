# Lab SH-03: What the first screen needs

**Goal:** 25,516 programs is a lot to start with. Find the handful the title's first screen uses: make pipelines keep their state and their shaders, have lists remember which pipeline is set, log each pipeline's first draw by its shaders' checksums, and find those containers in the title's files.

**Time:** ½–1 day.

**You'll touch:** `src/HLE/D3D12X.cpp`, new `tools/shaders/startup.py`.

**Before you start:** lab 02. GPU lab 07's pipelines are accepted and not run; GPU lab 09's draws are counted and skipped.

---

## Part 0: Where the containers come from

A pipeline is made from a description that points at shader containers: `D3D12_GRAPHICS_PIPELINE_STATE_DESC`'s `VS` and `PS` (device slot 10), `D3D12_COMPUTE_PIPELINE_STATE_DESC`'s `CS` (slots 11 and 62), or a subobject stream (slot 86). Each is a `D3D12_SHADER_BYTECODE`: a pointer and a length.

Two facts decide how to keep them:

- **The title frees its containers.** A run that kept only the pointers found, by the time some pipelines were first drawn, other bytes at those addresses. Copy each container when its pipeline is made.
- **Pipelines share containers.** The title makes about 60,000 pipelines from about 28,000 containers. Keep one copy per container, by its checksum (bytes 4–19 of the DXBC header), shared between pipelines.

---

## Part 1: Pipelines keep their state

GPU lab 07's `Pipeline` gets a pointer to a `PipelineState` holding what the host will need: the description (blend, rasterizer, depth, input layout, formats) and the shaders. A plain struct can't hold vectors (lab 02's `New` makes objects with `memset`), so the state lives behind a pointer, freed with the pipeline:

```cpp
struct PipelineState;
struct Pipeline {
  Object header;
  uint32_t packet[8];               // +0x10
  IUnknown *host;                   // the host's, once a draw has used it
  uint32_t kind;                    // 0 graphics, 1 compute
  PipelineState *state;             // what the host builds its own from
  std::atomic<bool> drawn;          // said once, the first time it's used
};

// A shader container the title passed, copied: the title can free its own
// before a draw first uses the pipeline. Pipelines share copies by checksum.
struct ShaderCode {
  std::shared_ptr<const std::vector<uint8_t>> copy;
  const uint8_t *at;
  size_t bytes;
  uint8_t checksum[16];
};

// A pipeline's description, kept: the host builds its own pipeline from it
// the first time a draw uses it, with translated shaders and its own root
// signature.
struct PipelineState {
  D3D12_GRAPHICS_PIPELINE_STATE_DESC graphics = {};
  std::vector<D3D12_INPUT_ELEMENT_DESC> elements;
  std::vector<std::string> names;
  ShaderCode vs = {}, ps = {}, cs = {}, ms = {};
  bool tried = false;               // the host's was built, or failed
  std::mutex lock;
  ID3D12RootSignature *rootSignature = nullptr;
  ID3D12PipelineState *host = nullptr;
  std::shared_ptr<Shader::Translated> vsCode, psCode;
  bool rect = false;                // drawn as the console's rectangle lists
  std::vector<uint8_t> rectList;    // the geometry shader that makes them triangles
  uint32_t constants[2] = {};       // root parameters: user data for VS and PS
  int tables[2] = {-1, -1};         // root parameters: the views' tables
};

static void PipelineDestroy(void *o) {
  Pipeline *p = (Pipeline *)o;
  if(p->state) {
    if(p->state->host) p->state->host->Release();
    if(p->state->rootSignature) p->state->rootSignature->Release();
    delete p->state;
  }
  ::operator delete(o);
}
```

and the class's destroy function becomes `PipelineDestroy`. The rest of `PipelineState` is for lab 05.

Copies, shared by checksum:

```cpp
static std::mutex containerLock;
static std::map<std::string, std::shared_ptr<const std::vector<uint8_t>>> containers;

static void Capture(ShaderCode *code, const D3D12_SHADER_BYTECODE &b) {
  const uint8_t *at = (const uint8_t *)b.pShaderBytecode;
  if(!at || b.BytecodeLength < 32 || !Readable(at, b.BytecodeLength) || memcmp(at, "DXBC", 4)) return;
  std::string key((const char *)at + 4, 16);
  {
    std::lock_guard<std::mutex> hold(containerLock);
    auto &kept = containers[key];
    if(!kept) kept = std::make_shared<const std::vector<uint8_t>>(at, at + b.BytecodeLength);
    code->copy = kept;
  }
  code->at = code->copy->data();
  code->bytes = code->copy->size();
  memcpy(code->checksum, at + 4, 16);
}
```

The input layout's elements point at semantic-name strings in the title's memory; those are copied too:

```cpp
static void KeepLayout(PipelineState *s, const D3D12_INPUT_LAYOUT_DESC &layout) {
  s->elements.assign(layout.pInputElementDescs, layout.pInputElementDescs + layout.NumElements);
  s->names.resize(layout.NumElements);
  for(UINT k = 0; k < layout.NumElements; k++) s->names[k] = layout.pInputElementDescs[k].SemanticName;
  for(UINT k = 0; k < layout.NumElements; k++) s->elements[k].SemanticName = s->names[k].c_str();
  s->graphics.InputLayout = {s->elements.data(), layout.NumElements};
}

static PipelineState *FromGraphics(const D3D12_GRAPHICS_PIPELINE_STATE_DESC *d) {
  PipelineState *s = new PipelineState;
  if(!d || !Readable(d, sizeof(*d))) return s;
  s->graphics = *d;
  Capture(&s->vs, d->VS);
  Capture(&s->ps, d->PS);
  KeepLayout(s, d->InputLayout);
  s->graphics.StreamOutput = {};
  s->graphics.CachedPSO = {};
  return s;
}

static PipelineState *FromCompute(const D3D12_COMPUTE_PIPELINE_STATE_DESC *d) {
  PipelineState *s = new PipelineState;
  if(d && Readable(d, sizeof(*d))) Capture(&s->cs, d->CS);
  return s;
}
```

A subobject stream is a sequence of `{type, value}` pairs, each aligned to a pointer. The desktop's `d3dx12.h` builds them with a template whose layout is exactly this; reading uses the same:

```cpp
// A subobject stream: each subobject is its type, then its value, aligned
// to a pointer.
template <class T> struct alignas(void *) Sub {
  D3D12_PIPELINE_STATE_SUBOBJECT_TYPE type;
  T value;
};

static PipelineState *FromStream(const D3D12_PIPELINE_STATE_STREAM_DESC *d) {
  PipelineState *s = new PipelineState;
  if(!d || !Readable(d, sizeof(*d)) || !d->SizeInBytes || d->SizeInBytes > 65536 ||
     !Readable(d->pPipelineStateSubobjectStream, d->SizeInBytes))
    return s;
  const uint8_t *at = (const uint8_t *)d->pPipelineStateSubobjectStream, *end = at + d->SizeInBytes;
  D3D12_GRAPHICS_PIPELINE_STATE_DESC &g = s->graphics;
  g.SampleMask = UINT_MAX;
  g.SampleDesc.Count = 1;
  g.RasterizerState = {D3D12_FILL_MODE_SOLID, D3D12_CULL_MODE_BACK, FALSE, 0, 0, 0, TRUE};
  g.BlendState.RenderTarget[0].RenderTargetWriteMask = D3D12_COLOR_WRITE_ENABLE_ALL;
  g.DepthStencilState.DepthEnable = TRUE;
  g.DepthStencilState.DepthWriteMask = D3D12_DEPTH_WRITE_MASK_ALL;
  g.DepthStencilState.DepthFunc = D3D12_COMPARISON_FUNC_LESS;
  while(at + 8 <= end) {
    D3D12_PIPELINE_STATE_SUBOBJECT_TYPE type;
    memcpy(&type, at, 4);
    size_t size = 0;
#define TAKE(T, field)                                     \
  {                                                        \
    Sub<T> sub;                                            \
    if(at + sizeof(sub) > end) return s;                   \
    memcpy(&sub, at, sizeof(sub));                         \
    field;                                                 \
    size = sizeof(sub);                                    \
  }
    switch(type) {
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_ROOT_SIGNATURE: TAKE(void *, (void)sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_VS: TAKE(D3D12_SHADER_BYTECODE, Capture(&s->vs, sub.value)) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_PS: TAKE(D3D12_SHADER_BYTECODE, Capture(&s->ps, sub.value)) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_CS: TAKE(D3D12_SHADER_BYTECODE, Capture(&s->cs, sub.value)) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_MS: TAKE(D3D12_SHADER_BYTECODE, Capture(&s->ms, sub.value)) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_DS:
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_HS:
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_GS:
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_AS: TAKE(D3D12_SHADER_BYTECODE, (void)sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_STREAM_OUTPUT: TAKE(D3D12_STREAM_OUTPUT_DESC, (void)sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_BLEND: TAKE(D3D12_BLEND_DESC, g.BlendState = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_SAMPLE_MASK: TAKE(UINT, g.SampleMask = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_RASTERIZER: TAKE(D3D12_RASTERIZER_DESC, g.RasterizerState = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_DEPTH_STENCIL:
      TAKE(D3D12_DEPTH_STENCIL_DESC, g.DepthStencilState = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_INPUT_LAYOUT: TAKE(D3D12_INPUT_LAYOUT_DESC, KeepLayout(s, sub.value)) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_IB_STRIP_CUT_VALUE:
      TAKE(D3D12_INDEX_BUFFER_STRIP_CUT_VALUE, g.IBStripCutValue = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_PRIMITIVE_TOPOLOGY:
      TAKE(D3D12_PRIMITIVE_TOPOLOGY_TYPE, g.PrimitiveTopologyType = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_RENDER_TARGET_FORMATS:
      TAKE(D3D12_RT_FORMAT_ARRAY, {
        g.NumRenderTargets = sub.value.NumRenderTargets;
        memcpy(g.RTVFormats, sub.value.RTFormats, sizeof g.RTVFormats);
      }) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_DEPTH_STENCIL_FORMAT: TAKE(DXGI_FORMAT, g.DSVFormat = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_SAMPLE_DESC: TAKE(DXGI_SAMPLE_DESC, g.SampleDesc = sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_NODE_MASK: TAKE(UINT, (void)sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_CACHED_PSO: TAKE(D3D12_CACHED_PIPELINE_STATE, (void)sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_FLAGS: TAKE(D3D12_PIPELINE_STATE_FLAGS, (void)sub.value) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_DEPTH_STENCIL1:
      TAKE(D3D12_DEPTH_STENCIL_DESC1, {
        memcpy(&g.DepthStencilState, &sub.value, sizeof g.DepthStencilState);
      }) break;
    case D3D12_PIPELINE_STATE_SUBOBJECT_TYPE_VIEW_INSTANCING: TAKE(D3D12_VIEW_INSTANCING_DESC, (void)sub.value) break;
    default: {
      static std::atomic<bool> said;
      if(!said.exchange(true)) fprintf(stderr, "[d3d12x] pipeline stream: subobject type %d not known\n", type);
      return s;
    }
    }
#undef TAKE
    at += size;
  }
  return s;
}
```

An unknown subobject type stops the walk (its size is unknown, so nothing after it can be found) and says so once. This title's streams hold only the desktop's types.

The creators pass their descriptions through:

```cpp
static HRESULT NewPipeline(uint32_t kind, REFIID riid, void **out, PipelineState *state) {
  if(out) *out = nullptr;
  if(ClassFor(riid) != &pipeline) {
    delete state;
    return E_NOINTERFACE;
  }
  Pipeline *p = (Pipeline *)New(pipeline);
  p->kind = kind;
  p->state = state;
  *out = p;
  uint64_t n = ++pipelinesAccepted;
  if(n == 1 || n % 1000 == 0) fprintf(stderr, "[d3d12x] %llu pipelines accepted (not run: no shaders yet)\n",
                                      (unsigned long long)n);
  return S_OK;
}

// Device slots 10 and 11: Create{Graphics,Compute}PipelineState(desc, riid, out).
static HRESULT STDMETHODCALLTYPE CreateGraphicsPipeline(void *, const void *desc, REFIID riid, void **out) {
  return NewPipeline(0, riid, out, FromGraphics((const D3D12_GRAPHICS_PIPELINE_STATE_DESC *)desc));
}
```

with slot 62 and slot 86 the same way:

```cpp
static HRESULT STDMETHODCALLTYPE CreatePipelineStream(void *, const void *desc, REFIID riid, void **out) {
  PipelineState *state = FromStream((const D3D12_PIPELINE_STATE_STREAM_DESC *)desc);
  return NewPipeline(state->cs.at ? 1 : 0, riid, out, state);
}
```

---

## Part 2: Lists remember their pipeline

`SetPipelineState` is list slot 25 (GPU lab 09 ignored it). The list keeps the pipeline:

```cpp
static void STDMETHODCALLTYPE ListSetPipeline(List *self, Pipeline *pipeline) { self->pipeline = pipeline; }
```

with `struct Pipeline *pipeline;` after the list's other fields, `ListReset` setting it from its own pipeline argument, and slot 25 taken out of the ignored list. Then the first draw or dispatch with each pipeline names its shaders:

```cpp
// The first use of each pipeline names its shaders, by their containers'
// checksums.
static void FirstUse(List *list, const char *what) {
  Pipeline *p = list->pipeline;
  if(!p || p->drawn.exchange(true) || !p->state) return;
  char line[256];
  int n = snprintf(line, sizeof line, "[shader] %s uses", p->kind ? "dispatch" : "draw");
  for(const ShaderCode *c : {&p->state->vs, &p->state->ps, &p->state->cs, &p->state->ms}) {
    if(!c->at) continue;
    n += snprintf(line + n, sizeof line - n, " ");
    for(int b = 0; b < 16; b++) n += snprintf(line + n, sizeof line - n, "%02x", c->checksum[b]);
  }
  fprintf(stderr, "%s%s\n", line, what);
}
```

`drawn` is an `std::atomic<bool>` in the pipeline: lists record on several threads.

Run the title to its black screen:

```
[shader] draw uses 1f20156114655c9b2e129770b311d31d ea3d73fafa27615769658a6e640efc62 (skipped)
[shader] draw uses 57e533dfb4e0c582014bc80f982b7f4d c7cfa5934f3e30c49c651171ddafcafe (skipped)
[shader] draw uses b8cf136be7f6aa5e66843a8238568adf 7a4b51ea55018b5a3bdde581e25f0c71 (skipped)
[shader] dispatch uses 0543986b9bea9ec78b3cf7bf30817111 (skipped)
[shader] draw uses b7addc4c157eb0d8dfc854c952bdd0fd 6bfff6430f147cd3dca39d0bb8278338 (skipped)
[shader] draw uses 2b7b9c6206dc81b8b2478b8bd875567f 7d5354bddf177c5d2007354f1fdadb59 (skipped)
```

**Six pipelines** in two minutes: five draws and one dispatch, eleven containers. That's the first target.

---

## Part 3: Finding them

`tools/shaders/startup.py` takes a run's log, collects the checksums from its `[shader]` lines, and finds those containers in `shaders.rpf`, writing each one's programs and FSSM to `sh/startup/`:

```python
"""startup: find the containers whose DXBC checksums a run logged ([shader] lines) in shaders.rpf
and write their native programs to sh/startup/<checksum>_<stage>.bin, plus the container's chunks."""
import mmap, re, struct, sys, zlib, os

STAGES = {0x08: 'LS', 0x10: 'HS', 0x18: 'ES', 0x20: 'GS', 0x28: 'VS', 0x30: 'PS', 0x48: 'MS', 0x60: 'CS'}
log = open(sys.argv[1], encoding='utf-8', errors='replace').read()
want = set(re.findall(r'\b[0-9a-f]{32}\b', '\n'.join(l for l in log.splitlines() if l.startswith('[shader]'))))
print('wanted', len(want))
os.makedirs('sh/startup', exist_ok=True)
f = open('A:/Game/GameDump/shaders.rpf', 'rb')
m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
marker = b'\xe7\xdc\x0d\x00'
found = {}
j = m.find(marker)
while j >= 0 and len(found) < len(want):
    total = struct.unpack_from('<I', m, j + 4)[0]
    try:
        d = zlib.decompress(m[j + 12:j + total], -15)
    except Exception:
        d = b''
    j = m.find(marker, j + 4)
    if d[:4] != b'DXBC':
        continue
    c = d[4:20].hex()
    if c not in want or c in found:
        continue
    count = struct.unpack_from('<I', d, 28)[0]
    offs = struct.unpack_from('<%dI' % count, d, 32)
    chunks = [d[o:o + 4].decode('latin1') for o in offs]
    open('sh/startup/%s.dxbc' % c, 'wb').write(d)
    stages = []
    dx = [o for o in offs if d[o:o + 4] == b'DXIL']
    if dx:
        part = dx[0] + 8
        if d[part + 0x18:part + 0x1c] == b'XDAT':
            for e in range(struct.unpack_from('<I', d, part + 0x1c)[0]):
                kind, off, size = struct.unpack_from('<III', d, part + 0x24 + 12 * e)
                blob = d[part + off:part + off + size]
                if kind != 0x0d or blob[:4] != b'XBCH':
                    continue
                packed = struct.unpack_from('<Q', blob, 8)[0]
                fssm = zlib.decompress(blob[24:24 + packed])
                payload = fssm[16:]
                open('sh/startup/%s.fssm' % c, 'wb').write(fssm)
                for at, name in STAGES.items():
                    rec = struct.unpack_from('<Q', payload, at)[0]
                    if rec == 0xDEADBEEFDEADBEEF or rec + 0x54 > len(payload):
                        continue
                    code_off, code_size = struct.unpack_from('<QQ', payload, rec)
                    flags = struct.unpack_from('<I', payload, rec + 0x14)[0]
                    open('sh/startup/%s_%s.bin' % (c, name), 'wb').write(payload[code_off:code_off + code_size])
                    stages.append('%s %d bytes %s' % (name, code_size, 'wave32' if flags & 0x20 else 'wave64'))
    found[c] = stages
    print(c, ' '.join(chunks), '|', '; '.join(stages))
print('found', len(found), 'missing', sorted(want - set(found)))
```

Nine of the eleven are there. The other two aren't in any package: searching the game's files for `DXBC` followed by their checksums finds them **in the executable**, uncompressed (the title builds a few shaders into itself). Lab 01's `Parse` reads them the same way.

---

## Part 4: Reading the first screen

`isahist -f` lists them. Five vertex shaders, five pixel shaders, one compute shader:

- **`1f20` + `ea3d`**: the vertex shader reads its vertices itself, from a root view: a small header of formats, then positions and colours at a stride. The pixel shader outputs a flat colour (`v_interp_mov_f32`).
- **`57e5`, `b7ad`, `b8cf`, `2b7b`** start with `s_swappc_b64 s[4:5], s[4:5]`: a call to the **fetch routine**, code the console's runtime generates from the pipeline's input layout, which loads the vertex attributes into `v4` and up. Then constants: a table address in `s8` (`s_mov_b32 s9, 0` makes it a 64-bit address), a buffer descriptor loaded from the table, and `s_buffer_load` of the constants through it.
- **The pixel shaders** interpolate their inputs (`v_interp_p1_f32` / `v_interp_p2_f32`), multiply, saturate (`v_med3_f32 x, 0, 1.0`), and export one colour. `7a4b` samples a texture: `s_wqm_b64 exec, exec` first (whole-quad mode, so neighbouring pixels compute for the derivatives), then `image_sample` with an image descriptor from the table and a **sampler built from constants** (`s_movk_i32 s0, 0x400; s_mov_b32 s1, 0xc00000; ...`).
- **`0543`**, the dispatch, is 12.9 KB of compute. It waits for a later milestone.

None of them reads another lane. Lab 04 translates exactly what's here.

---

## Exercises

**3.1** The checksum identifies a container, not a program. Could two different containers share a checksum? What would happen if they did?

**3.2** Why log the first draw of each **pipeline**, rather than each pair of shaders?

---

## Done when

- [ ] pipelines keep their state and a copy of each container, shared by checksum;
- [ ] lists remember their pipeline, and the first draw or dispatch of each logs its checksums;
- [ ] `startup.py` finds the start-up screen's containers, and you've read their programs.

---

## Answers

<details>
<summary>Exercise 3.1</summary>

The DXBC checksum is a hash of the container's contents (an MD5 variant), so a collision is very unlikely but not impossible. If two did collide, the second pipeline would get the first container's copy, and draw with the wrong shaders. Comparing the bytes on a checksum match would rule it out, at the cost of reading each container twice.
</details>

<details>
<summary>Exercise 3.2</summary>

The pipeline is what a draw uses, and the same pair of shaders can come in pipelines with different state (blend, formats, topology). Logging per pipeline shows how many distinct host pipelines the screen needs, which is what lab 05 will build; per pair would hide that.
</details>
