# Lab SH-01: Where the shaders are

**Goal:** find the title's GPU programs and read them: the shader container a pipeline is made from, the native program inside it, and the tables that say where the program's inputs come from. Survey every program the title has, then read containers in Wolfhound.

**Time:** 1 day.

**You'll touch:** new `include/Shader.h` and `src/Gpu/Shader.cpp`, new `tools/shaders/survey.py`, new `WolfhoundTests/ShaderTests.cpp`, `Wolfhound.vcxproj`.

**Before you start:** milestone 2. GPU lab 11 found the title's shader files (`SGD5` records in `shaders.rpf`) and its container format (it starts `DXBC`).

---

## Part 0: A container with no shader in it

A desktop pipeline is made from DXIL: LLVM bitcode in a `DXIL` part of a DXBC container. Open one of the title's containers and list its parts:

```
SFI0 ISG1 OSG1 PSV0 HASH DXIL PRIV
```

The names are the desktop's: feature flags, input and output signatures, pipeline state validation, a hash, the program, and private data. But the `DXIL` part's bitcode is four bytes: `NOBC`. Every container checked (1,699 of them) is the same: **no bitcode at all**. The console's compiler ran ahead of time and kept only its output, the GPU's own machine code, in a table after the program header.

So there's nothing to compile. There's a program to read, for a GPU you don't have.

---

## Part 1: The layout

Inside the `DXIL` part's data:

```
+0x18  "XDAT"  u32 entry count, u32 (0x24)
+0x24  entries of 12 bytes: u32 kind, u32 offset, u32 size   (offsets from the part's data)
       kind 0x0d: "XBCH"  u32 version (3), u64 packed size, u64 unpacked size, a zlib stream
                  unpacked: "FSSM" u32 version (0x101), u64 payload size, the payload
```

The payload holds up to eight programs, one per hardware stage, found through a table of offsets:

```
payload +0x00  u64 6
        +0x08  LS   +0x10 HS   +0x18 ES   +0x20 GS   +0x28 VS   +0x30 PS   +0x48 MS   +0x60 CS
               each a u64 offset of that stage's record, or 0xDEADBEEF_DEADBEEF
```

A stage's **record**:

| Offset | What |
|---|---|
| +0x00, +0x08 | u64 code offset, u64 code size (bytes, from the payload's start) |
| +0x14 | u32 flags: bit 5 set = wave32, clear = wave64 |
| +0x28, +0x30 | u64 offsets of the **root layout** and **used-resource** tables (or 0xDEADBEEF...) |
| +0x38, +0x3c | u32 counts of each |
| +0x54 on | the stage's own data (below) |

**The root layout** says where each root parameter arrives: 20-byte entries of `u32 root type, u32 table offset (dwords), u32 user SGPRs, u32 base register, u8 first user-data dword, u8 root slot`. Root types: 0 constants, 1 a root view (a 64-bit address), 3 a descriptor table (its address), 4 a static sampler, 5 and 6 the descriptor heaps themselves.

**The used-resource table** lists what the program reads: 20-byte entries of `u8 kind (0 SRV, 1 sampler, 2 CBV, 3 UAV), u8 root type, u16, u32 table offset, u32 lower bound, u32 stride, u8 descriptor dwords, u8 user-data dword, u8 root slot`.

**Stage data**, from E = record + 0x54:

| Stage | Where | What |
|---|---|---|
| VS | E+0x24, count at E+0xc4 | 32 inputs of 5 bytes: usage, signature row, channel mask, VGPR of channel 0 |
| VS | E+0xc8, count at E+0x188 | 32 outputs of 6 bytes: usage, row, the `exp param` number, row, slot, flags |
| PS | E+0x24, count at E+0x124 | 32 inputs of 8 bytes: usage, row, mask, the `v_interp` attribute, default, second row, slot, flags (bit 0 flat, bit 1 linear) |
| PS | E+0x134 | `SPI_PS_INPUT_ADDR`: which system values arrive in VGPRs |
| PS | E+0x148, E+0x14c | export patch size, then 8 patches (Part 4) |
| CS | E+0x24, E+0x28 | `COMPUTE_PGM_RSRC2`; the group size |

"Row" is a register of the container's `ISG1` or `OSG1`, which give each its semantic name.

> **How this was found.** From the title's own files, with a hex dump and patience: the `DEADBEEF` table gives itself away, the code offset and size point at something that decodes as RDNA2 (lab 02), and each field was checked across thousands of programs in Part 2's survey.

---

## Part 2: A survey of every program

Before writing C++, look at all of them. `shaders.rpf` holds `SGD5` records, each with containers compressed as raw deflate after the marker `e7 dc 0d 00`. `tools/shaders/survey.py` walks them, unpacks each program, and writes each distinct one to `sh/code/`:

```python
"""survey: the title's native GPU programs, from the SGD5 shader files in shaders.rpf.
Writes each program's code to sh/code/<n>_<stage>.bin and prints counts."""
import mmap, struct, zlib, os
from collections import Counter

STAGES = {0x08: 'LS', 0x10: 'HS', 0x18: 'ES', 0x20: 'GS', 0x28: 'VS', 0x30: 'PS', 0x48: 'MS', 0x60: 'CS'}
os.makedirs('sh/code', exist_ok=True)
f = open('A:/Game/GameDump/shaders.rpf', 'rb')
m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
marker = b'\xe7\xdc\x0d\x00'
starts = []
i = m.find(b'SGD5')
while i >= 0:
    starts.append(i)
    i = m.find(b'SGD5', i + 1)

shaders = 0
stages = Counter()
waves = Counter()
code_bytes = 0
sizes = []
seen = set()
problems = Counter()
for s in starts:
    j = m.find(marker, s)
    while j >= 0:
        total, unpacked = struct.unpack_from('<II', m, j + 4)
        try:
            d = zlib.decompress(m[j + 12:j + total], -15)
        except Exception:
            problems['inflate'] += 1
            j = m.find(marker, j + 4)
            continue
        j = m.find(marker, j + 4)
        if d[:4] != b'DXBC':
            problems['not dxbc'] += 1
            continue
        shaders += 1
        count = struct.unpack_from('<I', d, 28)[0]
        offs = struct.unpack_from('<%dI' % count, d, 32)
        dx = [o for o in offs if d[o:o + 4] == b'DXIL']
        if not dx:
            problems['no DXIL'] += 1
            continue
        part = dx[0] + 8
        if d[part + 0x18:part + 0x1c] != b'XDAT':
            problems['no XDAT'] += 1
            continue
        entries = struct.unpack_from('<I', d, part + 0x1c)[0]
        for e in range(entries):
            kind, off, size = struct.unpack_from('<III', d, part + 0x24 + 12 * e)
            if kind != 0x0d:
                continue
            blob = d[part + off:part + off + size]
            if blob[:4] != b'XBCH':
                problems['no XBCH'] += 1
                continue
            packed, unpacked = struct.unpack_from('<QQ', blob, 8)
            fssm = zlib.decompress(blob[24:24 + packed])
            if fssm[:4] != b'FSSM':
                problems['no FSSM'] += 1
                continue
            payload = fssm[16:]
            for at, name in STAGES.items():
                rec = struct.unpack_from('<Q', payload, at)[0]
                if rec == 0xDEADBEEFDEADBEEF or rec + 0x54 > len(payload):
                    continue
                code_off, code_size = struct.unpack_from('<QQ', payload, rec)
                flags = struct.unpack_from('<I', payload, rec + 0x14)[0]
                code = payload[code_off:code_off + code_size]
                key = hash(code)
                if key in seen:
                    continue
                seen.add(key)
                stages[name] += 1
                waves['wave32' if flags & 0x20 else 'wave64'] += 1
                code_bytes += len(code)
                sizes.append(len(code))
                open('sh/code/%05d_%s.bin' % (len(seen), name), 'wb').write(code)

print('SGD5 files', len(starts), 'shaders', shaders, 'problems', dict(problems))
print('distinct programs', len(seen), dict(stages), dict(waves))
sizes.sort()
print('code bytes', code_bytes, 'median', sizes[len(sizes) // 2] if sizes else 0, 'largest', sizes[-5:] if sizes else [])
```

Change the path to your own game folder. On this title:

```
SGD5 files ... shaders 28202 ...
distinct programs 25516 {'VS': 2118, 'MS': 8291, 'ES': 195, 'GS': 195, 'PS': 12037, 'CS': 2680} {'wave64': 22866, 'wave32': 2650}
code bytes 242... median 3.4 KB
```

Mesh shaders outnumber vertex shaders four to one: most of the title's geometry goes through mesh pipelines. And most programs are wave64.

---

## Part 3: Reading containers in Wolfhound

Everything about shaders goes in one header:

```cpp
namespace Shader {

enum class Stage : uint8_t { Ls, Hs, Es, Gs, Vs, Ps, Ms, Cs };

// Where a root parameter arrives: user-data dwords (SGPRs) from `userData`.
enum RootType : uint32_t {
  ROOT_CONSTANTS = 0, ROOT_DESCRIPTOR = 1, ROOT_TABLE = 3, ROOT_SAMPLER = 4, ROOT_RESOURCE_HEAP = 5,
  ROOT_SAMPLER_HEAP = 6
};

struct RootParam {
  uint32_t root;              // a RootType
  uint32_t tableOffset;       // dwords: where the range starts in its table
  uint32_t sgprs;             // how many user-data dwords it takes
  uint32_t baseRegister;      // b/t/u/s number of its first descriptor
  uint8_t userData;           // the first user-data dword
  uint8_t slot;               // the parameter's index in the root signature
};

// A descriptor range the program reads.
struct Used {
  uint8_t kind;               // 0 SRV, 1 sampler, 2 CBV, 3 UAV
  uint8_t root;               // a RootType
  uint32_t tableOffset;       // dwords
  uint32_t lowerBound;
  uint32_t stride;
  uint8_t dwords;             // 4 for buffers and samplers, 8 for images
  uint8_t userData;
  uint8_t slot;
};

// A vertex attribute the fetch routine loads: channel k into VGPR vgpr + k.
struct VsInput { uint8_t usage, row, mask, vgpr; };
// What `exp param<param>` writes: signature row `row`.
struct VsOutput { uint8_t usage, row, param, slot, flags; };
// What `v_interp` of attribute `attr` reads: signature row `row`.
struct PsInput { uint8_t usage, row, mask, attr, defaultValue, row2, param, flags; };
// A render target's export, as the console patches it for the target's
// format; `code` is the one for a full 32-bit format.
struct ExportPatch { uint8_t mrt; uint32_t offset; std::vector<uint32_t> code; };

struct Program {
  Stage stage;
  bool wave64;
  std::vector<RootParam> layout;
  std::vector<Used> used;
  std::vector<VsInput> vsInputs;
  std::vector<VsOutput> vsOutputs;
  std::vector<PsInput> psInputs;
  std::vector<ExportPatch> patches;
  uint32_t psInputAddr = 0;    // SPI_PS_INPUT_ADDR: which system values arrive in VGPRs
  uint32_t rsrc2 = 0;          // compute: COMPUTE_PGM_RSRC2
  uint32_t threads[3] = {};    // compute: the group size
  std::vector<uint32_t> code;  // as stored, with the full-format exports patched in
};

// One element of an ISG1 or OSG1 part.
struct Element {
  std::string name;
  uint32_t index;
  uint32_t systemValue;
  uint32_t componentType;      // 1 uint, 2 int, 3 float
  uint32_t row;                // the register
  uint8_t mask;
};

struct Container {
  uint8_t checksum[16];
  std::vector<Element> inputs, outputs;
  std::vector<Program> programs;
};

// False for a container that isn't one of the console's.
bool Parse(const uint8_t *dxbc, size_t bytes, Container *out, std::string *error);

// One decoded instruction.
struct Instruction {
  std::string name;            // as AMD's specification names it
  std::string encoding;
  uint32_t at = 0, words = 0;  // in dwords from the start of the code
  std::vector<uint32_t> raw;   // its words
  bool hasLiteral = false;
  uint32_t literal = 0;
  struct Field { std::string name; uint64_t value; };
  std::vector<Field> fields;
  struct Operand { std::string field; uint32_t bits; bool in, out; };
  std::vector<Operand> operands;
  uint64_t Get(const char *field, uint64_t otherwise = 0) const;
  bool Has(const char *field) const;
};

// Decodes up to S_ENDPGM or S_CODE_END. Needs Init.
bool Decode(const std::vector<uint32_t> &code, std::vector<Instruction> *out, std::string *error);
// Loads the specifications from `folder` (amdgpu_isa_rdna2.xml, amdgpu_isa_rdna1.xml).
bool Init(const std::string &folder);

// What a translated program needs from the draw.
struct Binding {
  enum Kind : uint8_t { TABLE, ROOT } kind;
  uint8_t slot;                // root parameter
  uint32_t offset;             // TABLE: bytes into the table range; ROOT: unused
  uint8_t dwords;              // TABLE: 4 a buffer, 8 an image
  uint8_t dimension;           // images: MIMG DIM (0 1D, 1 2D, 2 3D, 3 cube, 4 1D array, 5 2D array)
  uint32_t tableOffset;        // TABLE: the range's start in its table, dwords
};

// A sampler the code builds from constants.
struct Sampler { uint32_t words[4]; bool compare = false; };

struct Translated {
  Stage stage;
  std::string hlsl;
  std::vector<uint8_t> dxil;
  std::vector<Binding> views;      // t0, t1, ... in this order
  std::vector<Sampler> samplers;   // s0, s1, ...
  std::vector<RootParam> layout;   // where the user-data dwords come from
  uint32_t userDwords = 0;         // b0's first dwords: the user data
  std::string error;               // why it couldn't be translated
};

// Translates `program` of `container`; for a pixel shader `vertex` is the
// vertex shader's container (its outputs are this shader's inputs).
bool Translate(const Container &container, const Program &program, const Container *vertex, Translated *out);

// A geometry shader that draws the console's rectangle lists (three vertices
// a rectangle) as triangles, for a vertex shader with `vertex`'s outputs.
bool RectList(const Container &vertex, std::vector<uint8_t> *dxil, std::string *error);
}
```

`Shader.cpp` reads a container. A bounds-checked read first, since all of this is untrusted bytes:

```cpp
template <class T> static bool At(const uint8_t *p, size_t bytes, size_t at, T *out) {
  if(at > bytes || bytes - at < sizeof(T)) return false;
  memcpy(out, p + at, sizeof(T));
  return true;
}
```

The signature parts:

```cpp
// An ISG1/OSG1 part: count, offset, then 32-byte elements; names are
// offsets from the part's start.
static bool Signature(const uint8_t *part, size_t bytes, std::vector<Element> *out) {
  uint32_t count = 0, first = 0;
  if(!At(part, bytes, 0, &count) || !At(part, bytes, 4, &first)) return false;
  for(uint32_t i = 0; i < count; i++) {
    size_t e = first + size_t(i) * 32;
    uint32_t words[6];
    uint8_t mask;
    if(!At(part, bytes, e, &words) || !At(part, bytes, e + 24, &mask)) return false;
    Element el;
    if(words[1] >= bytes) return false;
    el.name.assign((const char *)part + words[1], strnlen((const char *)part + words[1], bytes - words[1]));
    el.index = words[2];
    el.systemValue = words[3];
    el.componentType = words[4];
    el.row = words[5];
    el.mask = mask;
    out->push_back(el);
  }
  return true;
}
```

A stage's record and its tables:

```cpp
static const struct { Stage stage; size_t at; } SLOTS[] = {
    {Stage::Ls, 0x08}, {Stage::Hs, 0x10}, {Stage::Es, 0x18}, {Stage::Gs, 0x20},
    {Stage::Vs, 0x28}, {Stage::Ps, 0x30}, {Stage::Ms, 0x48}, {Stage::Cs, 0x60},
};
static const uint64_t ABSENT = 0xDEADBEEFDEADBEEFull;

// One stage's record in an FSSM payload, and the stage data after it.
static bool Record(const uint8_t *p, size_t bytes, Stage stage, uint64_t r, Program *out, std::string *error) {
  uint64_t codeAt, codeSize, layoutAt, usedAt;
  uint32_t flags, layouts, useds;
  if(!At(p, bytes, r, &codeAt) || !At(p, bytes, r + 8, &codeSize) || !At(p, bytes, r + 0x14, &flags) ||
     !At(p, bytes, r + 0x28, &layoutAt) || !At(p, bytes, r + 0x30, &usedAt) || !At(p, bytes, r + 0x38, &layouts) ||
     !At(p, bytes, r + 0x3c, &useds) || codeAt > bytes || codeSize > bytes - codeAt || codeSize % 4) {
    *error = "a stage record out of bounds";
    return false;
  }
  out->stage = stage;
  out->wave64 = !(flags & 0x20);
  out->code.resize(size_t(codeSize / 4));
  memcpy(out->code.data(), p + codeAt, size_t(codeSize));
  for(uint32_t i = 0; layoutAt != ABSENT && i < layouts; i++) {
    uint32_t w[4];
    uint8_t b[2];
    if(!At(p, bytes, layoutAt + 20 * i, &w) || !At(p, bytes, layoutAt + 20 * i + 16, &b)) return false;
    out->layout.push_back({w[0], w[1], w[2], w[3], b[0], b[1]});
  }
  for(uint32_t i = 0; usedAt != ABSENT && i < useds; i++) {
    uint8_t b[2], c[3];
    uint32_t w[3];
    if(!At(p, bytes, usedAt + 20 * i, &b) || !At(p, bytes, usedAt + 20 * i + 4, &w) ||
       !At(p, bytes, usedAt + 20 * i + 16, &c))
      return false;
    out->used.push_back({b[0], b[1], w[0], w[1], w[2], c[0], c[1], c[2]});
  }
  uint64_t e = r + 0x54;
  if(stage == Stage::Vs) {
    uint32_t inputs = 0, outputs = 0;
    At(p, bytes, e + 0xc4, &inputs);
    At(p, bytes, e + 0x188, &outputs);
    for(uint32_t i = 0; i < inputs && i < 32; i++) {
      uint8_t b[5];
      if(At(p, bytes, e + 0x24 + 5 * i, &b)) out->vsInputs.push_back({b[0], b[1], b[2], b[3]});
    }
    for(uint32_t i = 0; i < outputs && i < 32; i++) {
      uint8_t b[6];
      if(At(p, bytes, e + 0xc8 + 6 * i, &b)) out->vsOutputs.push_back({b[0], b[1], b[2], b[4], b[5]});
    }
  } else if(stage == Stage::Ps) {
    uint32_t inputs = 0, patchDwords = 0;
    At(p, bytes, e + 0x124, &inputs);
    At(p, bytes, e + 0x134, &out->psInputAddr);
    At(p, bytes, e + 0x148, &patchDwords);
    for(uint32_t i = 0; i < inputs && i < 32; i++) {
      uint8_t b[8];
      if(At(p, bytes, e + 0x24 + 8 * i, &b)) out->psInputs.push_back({b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]});
    }
    // Each render target: where its export sits, then the code for each of
    // ten format classes; the tenth exports every channel as 32 bits.
    const size_t PATCH = 4 + 10 * 10 * 4;
    for(uint8_t mrt = 0; mrt < 8 && patchDwords && patchDwords <= 10; mrt++) {
      uint32_t offset;
      if(!At(p, bytes, e + 0x14c + PATCH * mrt, &offset) || offset == 0xFFFFFFFF) continue;
      ExportPatch patch{mrt, offset};
      patch.code.resize(patchDwords);
      for(uint32_t k = 0; k < patchDwords; k++) At(p, bytes, e + 0x14c + PATCH * mrt + 4 + 9 * 40 + 4 * k, &patch.code[k]);
      if(size_t(offset) + patchDwords <= out->code.size()) {
        memcpy(out->code.data() + offset, patch.code.data(), patchDwords * 4);
        out->patches.push_back(patch);
      }
    }
  } else if(stage == Stage::Cs) {
    At(p, bytes, e + 0x24, &out->rsrc2);
    At(p, bytes, e + 0x28, &out->threads);
  }
  return true;
}
```

The payload, and the container around it. The zlib stream is unpacked with libdeflate, which DirectStorage lab 04 already brought in:

```cpp
static bool Fssm(const uint8_t *f, size_t bytes, Container *out, std::string *error) {
  uint32_t version;
  uint64_t size;
  if(bytes < 16 || memcmp(f, "FSSM", 4) || !At(f, bytes, 4, &version) || version != 0x101 || !At(f, bytes, 8, &size) ||
     size != bytes - 16) {
    *error = "not an FSSM blob this reads";
    return false;
  }
  const uint8_t *p = f + 16;
  for(auto &s : SLOTS) {
    uint64_t r;
    if(!At(p, size_t(size), s.at, &r) || r == ABSENT) continue;
    Program program;
    if(!Record(p, size_t(size), s.stage, r, &program, error)) return false;
    out->programs.push_back(std::move(program));
  }
  return true;
}

bool Parse(const uint8_t *d, size_t bytes, Container *out, std::string *error) {
  uint32_t total, count;
  if(bytes < 32 || memcmp(d, "DXBC", 4) || !At(d, bytes, 24, &total) || total > bytes || !At(d, bytes, 28, &count)) {
    *error = "not a DXBC container";
    return false;
  }
  memcpy(out->checksum, d + 4, 16);
  for(uint32_t i = 0; i < count; i++) {
    uint32_t at, partSize;
    if(!At(d, total, 32 + 4 * size_t(i), &at) || !At(d, total, at + 4, &partSize) || at + 8 + uint64_t(partSize) > total) {
      *error = "a part out of bounds";
      return false;
    }
    const uint8_t *part = d + at + 8;
    if(!memcmp(d + at, "ISG1", 4)) Signature(part, partSize, &out->inputs);
    else if(!memcmp(d + at, "OSG1", 4)) Signature(part, partSize, &out->outputs);
    else if(!memcmp(d + at, "DXIL", 4)) {
      uint32_t entries;
      if(partSize < 0x24 || memcmp(part + 0x18, "XDAT", 4) || !At(part, partSize, 0x1c, &entries)) {
        *error = "a DXIL part without native programs";
        return false;
      }
      for(uint32_t e = 0; e < entries && e < 64; e++) {
        uint32_t w[3];
        if(!At(part, partSize, 0x24 + 12 * size_t(e), &w)) return false;
        if(w[0] != 0x0d || w[1] > partSize || w[2] > partSize - w[1] || w[2] < 24) continue;
        const uint8_t *blob = part + w[1];
        uint64_t packed, unpacked;
        if(memcmp(blob, "XBCH", 4) || !At(blob, w[2], 8, &packed) || !At(blob, w[2], 16, &unpacked) ||
           packed > w[2] - 24 || unpacked > (16u << 20)) {
          *error = "an XBCH blob this doesn't read";
          return false;
        }
        std::vector<uint8_t> fssm(static_cast<size_t>(unpacked), 0);
        static thread_local libdeflate_decompressor *inflator = libdeflate_alloc_decompressor();
        size_t written = 0;
        if(libdeflate_zlib_decompress(inflator, blob + 24, size_t(packed), fssm.data(), fssm.size(), &written) !=
               LIBDEFLATE_SUCCESS ||
           written != fssm.size()) {
          *error = "an XBCH blob that doesn't inflate";
          return false;
        }
        if(!Fssm(fssm.data(), fssm.size(), out, error)) return false;
      }
    }
  }
  if(out->programs.empty()) {
    *error = "no native program";
    return false;
  }
  return true;
}
```

Add `src\Gpu\Shader.cpp` to `Wolfhound.vcxproj` and to the test project, and `include\Shader.h` to the headers.

> **`std::vector<uint8_t> fssm(size_t(unpacked));` doesn't compile.** C++ reads it as the declaration of a function named `fssm` taking a `size_t`: the "most vexing parse". Write `fssm(static_cast<size_t>(unpacked), 0)`.

---

## Part 4: Exports are patched at pipeline creation

A pixel shader doesn't know its render targets' formats when it's compiled; the console's runtime patches its exports when a pipeline is made. The record keeps the patches: for each of 8 render targets, the dword offset of its export in the code (or `0xFFFFFFFF`), then the export code for each of ten format classes (ten dwords each).

The tenth class exports every channel as a full 32-bit value. Translated to HLSL, a pixel shader writes floats to `SV_Target` and the host converts them to the target's format, so the full form is the one wanted. `Record` copies it into the code before anything else reads it.

On the start-up screen's pixel shaders, the stored code exports half floats packed in pairs (`v_cvt_pkrtz_f16_f32` then `exp mrt0 v0 v1 ... compr`). After the patch, the same export takes the four 32-bit values directly.

---

## Part 5: Tests

The tests can't use the title's files, so they build a container by hand: a vertex program in an FSSM payload, in a zlib stream with one **stored** block (no compression, which zlib allows), in a DXIL part, in a DXBC container. This helper is shared by all the shader labs' tests. Put it first in `ShaderTests.cpp`:

```cpp
// Shader labs: a container built by hand, as the console's compiler lays it
// out, around a program given as code words.
namespace ShaderLab {
inline void Put32(std::vector<uint8_t> &b, size_t at, uint32_t v) {
  if(b.size() < at + 4) b.resize(at + 4);
  memcpy(b.data() + at, &v, 4);
}
inline void Put64(std::vector<uint8_t> &b, size_t at, uint64_t v) {
  if(b.size() < at + 8) b.resize(at + 8);
  memcpy(b.data() + at, &v, 8);
}

// A vertex program: the compiler's marker, v7 = 1.0, v2 = 0, export
// position (v4, v5, v6, v7), end.
inline std::vector<uint32_t> Code() {
  return {0xd5803b90, 0x03feaf71, 0x71f73522, 0x7e0e02f2, 0x7e040280, 0xf80008cf, 0x07060504, 0xbf810000, 0xbf9f0000};
}

// zlib with one stored block: no compression, which zlib allows.
inline std::vector<uint8_t> Stored(const std::vector<uint8_t> &d) {
  std::vector<uint8_t> z = {0x78, 0x01, 0x01};
  uint16_t n = uint16_t(d.size()), notN = uint16_t(~n);
  z.insert(z.end(), {uint8_t(n), uint8_t(n >> 8), uint8_t(notN), uint8_t(notN >> 8)});
  z.insert(z.end(), d.begin(), d.end());
  uint32_t a = 1, b = 0;
  for(uint8_t c : d) {
    a = (a + c) % 65521;
    b = (b + a) % 65521;
  }
  uint32_t adler = (b << 16) | a;
  for(int k = 3; k >= 0; k--) z.push_back(uint8_t(adler >> (8 * k)));
  return z;
}

// FSSM: the stage table with a vertex record, one root parameter (a table
// at user-data dword 8, root slot 0), the code.
inline std::vector<uint8_t> Fssm(const std::vector<uint32_t> &code) {
  const uint64_t ABSENT = 0xDEADBEEFDEADBEEFull, record = 0x80, layout = 0x300, at = 0x340;
  std::vector<uint8_t> p(at, 0);
  Put64(p, 0, 6);
  for(size_t slot : {0x08, 0x10, 0x18, 0x20, 0x28, 0x30, 0x48, 0x60}) Put64(p, slot, ABSENT);
  Put64(p, 0x28, record);
  Put64(p, record, at);
  Put64(p, record + 8, code.size() * 4);
  Put64(p, record + 0x28, layout);
  Put64(p, record + 0x30, ABSENT);
  Put32(p, record + 0x38, 1);
  Put32(p, layout, Shader::ROOT_TABLE);
  Put32(p, layout + 8, 1);
  p[layout + 16] = 8;
  for(uint32_t w : code) Put32(p, p.size(), w);
  std::vector<uint8_t> f(16);
  memcpy(f.data(), "FSSM", 4);
  Put32(f, 4, 0x101);
  Put64(f, 8, p.size());
  f.insert(f.end(), p.begin(), p.end());
  return f;
}

// DXBC: empty signatures, and a DXIL part whose XDAT table holds the FSSM.
inline std::vector<uint8_t> Container(const std::vector<uint32_t> &code) {
  std::vector<uint8_t> fssm = Fssm(code), z = Stored(fssm);
  std::vector<uint8_t> blob(24);
  memcpy(blob.data(), "XBCH", 4);
  Put32(blob, 4, 3);
  Put64(blob, 8, z.size());
  Put64(blob, 16, fssm.size());
  blob.insert(blob.end(), z.begin(), z.end());
  std::vector<uint8_t> dxil(0x30, 0);
  memcpy(dxil.data() + 0x18, "XDAT", 4);
  Put32(dxil, 0x1c, 1);
  Put32(dxil, 0x20, 0x24);
  Put32(dxil, 0x24, 0x0d);
  Put32(dxil, 0x28, 0x30);
  Put32(dxil, 0x2c, uint32_t(blob.size()));
  dxil.insert(dxil.end(), blob.begin(), blob.end());
  std::vector<uint8_t> signature(8, 0);
  Put32(signature, 4, 8);
  const std::pair<const char *, std::vector<uint8_t>> parts[] = {{"ISG1", signature}, {"OSG1", signature}, {"DXIL", dxil}};
  std::vector<uint8_t> c(32 + 4 * 3, 0);
  memcpy(c.data(), "DXBC", 4);
  for(int k = 0; k < 16; k++) c[4 + k] = uint8_t(0x11 * (k + 1));
  Put32(c, 20, 1);
  Put32(c, 28, 3);
  for(int k = 0; k < 3; k++) {
    Put32(c, 32 + 4 * k, uint32_t(c.size()));
    c.insert(c.end(), parts[k].first, parts[k].first + 4);
    size_t size = c.size();
    Put32(c, size, uint32_t(parts[k].second.size()));
    c.insert(c.end(), parts[k].second.begin(), parts[k].second.end());
  }
  Put32(c, 24, uint32_t(c.size()));
  return c;
}

// AMD's specifications, from the source tree.
inline bool Specs() {
  std::string here = __FILE__;
  return Shader::Init(here.substr(0, here.find_last_of('\\')) + "\\..\\Wolfhound\\external\\isa_specs");
}
}  // namespace ShaderLab
```

```cpp
// Shader lab 01: containers.
TEST_CLASS(LabSh01Containers) {
 public:
  TEST_METHOD(ReadsTheVertexProgram) {
    std::vector<uint8_t> bytes = ShaderLab::Container(ShaderLab::Code());
    Shader::Container c;
    std::string error;
    Assert::IsTrue(Shader::Parse(bytes.data(), bytes.size(), &c, &error), std::wstring(error.begin(), error.end()).c_str());
    Assert::AreEqual(size_t(1), c.programs.size());
    const Shader::Program &p = c.programs[0];
    Assert::IsTrue(p.stage == Shader::Stage::Vs);
    Assert::IsTrue(p.wave64);
    Assert::AreEqual(ShaderLab::Code().size(), p.code.size());
    Assert::AreEqual(size_t(1), p.layout.size());
    Assert::AreEqual(uint32_t(Shader::ROOT_TABLE), p.layout[0].root);
    Assert::AreEqual(uint8_t(8), p.layout[0].userData);
    Assert::AreEqual(uint8_t(0x11), c.checksum[0]);
  }

  TEST_METHOD(RefusesWhatIsntOne) {
    std::vector<uint8_t> bytes = ShaderLab::Container(ShaderLab::Code());
    memcpy(bytes.data(), "DXBX", 4);
    Shader::Container c;
    std::string error;
    Assert::IsFalse(Shader::Parse(bytes.data(), bytes.size(), &c, &error));
    bytes = ShaderLab::Container(ShaderLab::Code());
    bytes.resize(bytes.size() / 2);
    Assert::IsFalse(Shader::Parse(bytes.data(), bytes.size(), &c, &error));
  }
};
```

---

## Exercises

**1.1** The survey keeps programs by a hash of their code, and finds 25,516 distinct programs in 28,202 containers. Why would two containers hold the same program?

**1.2** `Parse` refuses a container whose part runs past its stated size. Why check against the container's own size (offset 24) and not just the buffer's?

**1.3** The record's flags say wave32 or wave64. Lab 04's translator runs both the same way. When would it matter?

---

## Done when

- [ ] `survey.py` writes every distinct program, and its counts match yours;
- [ ] `Shader::Parse` reads a container's signatures, its programs, their layout, used resources and stage data, with the full-format export patched in;
- [ ] the `LabSh01` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

A pipeline is made from a vertex and a pixel shader, and the same vertex program is often paired with many pixel programs (and the reverse), each pairing its own container set. The compiler also emits identical code for shaders that differ only in things that don't reach the machine code: names, unused resources, reflection data.
</details>

<details>
<summary>Exercise 1.2</summary>

A container can sit inside a larger buffer (a file, or the title's memory), so the buffer can be longer than the container. The stated size is what the container claims; a part past it is malformed even if the bytes happen to be readable.
</details>

<details>
<summary>Exercise 1.3</summary>

Only for code that reads other lanes: a lane mask read as a number, a lane index (`v_mbcnt`), a read of another lane's register. For per-lane code, a wave is just a batch of independent lanes, and its size doesn't change any lane's result. The roadmap's "Waves on a host GPU" has the plan for the rest.
</details>
