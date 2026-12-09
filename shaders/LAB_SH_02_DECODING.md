# Lab SH-02: Decoding with AMD's specification

**Goal:** turn a program's words into instructions with AMD's own decoder: build it, find the four things it needs help with on this title, and wrap it in a decoder for Wolfhound. Then count every instruction the title uses.

**Time:** 1 day.

**You'll touch:** `include/Shader.h`, `src/Gpu/Shader.cpp`, `Wolfhound.vcxproj` and the test project, new `tools/isahist/`, `WolfhoundTests/ShaderTests.cpp`, `.gitignore`.

**Before you start:** lab 01. CMake 3.20 or newer.

---

## Part 0: AMD's decoder

AMD publishes the instruction sets of its GPUs as XML: every encoding, every field's bits, every instruction's opcodes and operands. With them comes `isa_spec_manager`, a C++ library that loads a specification and decodes machine words. Both are MIT-licensed.

1. Clone `https://github.com/GPUOpen-Tools/isa_spec_manager` into `Wolfhound\external\isa_spec_manager`. These labs used commit `7207365`.
2. Download the machine-readable specifications (the zip on AMD's GPUOpen "machine-readable ISA" page) and unzip them into `Wolfhound\external\isa_specs`. You need `amdgpu_isa_rdna2.xml` and `amdgpu_isa_rdna1.xml`.
3. Build the library, both configurations, so it matches Wolfhound's runtime in each:

```
cmake -S Wolfhound\external\isa_spec_manager -B Wolfhound\external\isa_spec_manager\build\vs "-DCMAKE_CXX_FLAGS_DEBUG=/MDd /Zi /Ob0 /Od /RTC1 /DNDEBUG"
cmake --build Wolfhound\external\isa_spec_manager\build\vs --config Debug --target isa_decoder
cmake --build Wolfhound\external\isa_spec_manager\build\vs --config Release --target isa_decoder
```

The libraries land in `build\vs\output\Debug` and `...\Release`. Both folders are third-party code, and the specifications are 11 MB each: add them to `.gitignore` rather than committing them:

```
Wolfhound/external/isa_spec_manager/
Wolfhound/external/isa_specs/
```

> **Why `/DNDEBUG` in the Debug build?** The library `assert`s on its own "not found" paths, so every word RDNA2's specification doesn't know (Part 1's fourth finding) would stop a Debug build at an assertion. With `NDEBUG` its assertions are off, and the Debug runtime stays.

> **Why build both?** Wolfhound's Debug build uses the Debug C++ runtime, and the decoder's interface passes `std::string` and `std::vector` across. Mixing a Release library into a Debug program links, then corrupts memory, because the two runtimes lay those types out differently.

---

## Part 1: What it needs help with

The library's `DecodeInstructionStream` takes a program's words and returns its instructions. On the first 300 programs from lab 01's survey it decodes 88 and fails on the rest, mostly on an early word. There are four reasons.

### 1. The compiler's markers

Every program starts with one or two triples like `d580ff35 03ff7782 a97fc771`. Decoded, that's `v_nop` in its 64-bit form with a literal: a no-op, carrying a hash in its literal. The stream decoder doesn't take the literal, and reads it as the next instruction. The markers do nothing, so **skip them**: while the next word's top 16 bits are `d580`, step over three words. After them, 5,822 of the first 6,000 programs start with `s_inst_prefetch`, as compiled code does.

### 2. The stream decoder's matching

Even past the markers, decoding the whole stream at once fails in the middle of good code: the encoding match looks at more words than one instruction has, and a following word can mislead it. Decode **one instruction at a time** instead: give the decoder the 32-bit word alone first, and the 64-bit window only if the encoding found is longer. An instruction's length comes from its encoding's size, which the specification gives as `<Encoding><EncodingName>...</EncodingName><BitCount>...</BitCount>`.

### 3. Literals

A 32-bit constant can follow an instruction: a **literal**. The specification has encodings for it (`VOP3_INST_LITERAL`, `SOP1_INST_LITERAL` and others, 32 bits longer than the plain ones), and the literal is the instruction's last dword. A 64-bit VOP3 whose source field is 255 also takes the next dword as its literal.

### 4. RDNA1, and two instructions in neither specification

With 1–3 done, what's left fails on three opcodes: `VOP2 31`, `VOP3 287` and `VOP3 321`. The RDNA2 specification doesn't have them; RDNA1's does: `v_mac_f32` (two encodings) and `v_mad_f32`. The console's GPU kept them. So load **both** specifications, and try RDNA1's when RDNA2's doesn't know a word.

Last, `VOP2 32` and `33` are in neither: `v_madmk_f32` and `v_madak_f32`, multiply-adds whose constant K follows as a literal (`d = s0 * K + v1` and `d = s0 * v1 + K`). They're filled in by hand.

With all four, every program decodes.

---

## Part 2: A decoder for Wolfhound

`Shader.h` from lab 01 already declares the decoded instruction, `Decode` and `Init`. The instruction keeps what the translator needs: the name, the encoding, the fields by name, and the operands with their fields, sizes and directions.

```cpp
uint64_t Instruction::Get(const char *field, uint64_t otherwise) const {
  for(auto &f : fields)
    if(f.name == field) return f.value;
  return otherwise;
}

bool Instruction::Has(const char *field) const {
  for(auto &f : fields)
    if(f.name == field) return true;
  return false;
}
```

The two specifications, each with its encodings' sizes read from the XML:

```cpp
// The console's GPU is RDNA2 with some RDNA1 instructions kept (V_MAC_F32,
// V_MAD_F32), so a word RDNA2's specification doesn't know is tried with
// RDNA1's; V_MADMK_F32 and V_MADAK_F32 are in neither.
struct Spec {
  amdisa::IsaDecoder decoder;
  std::map<std::string, uint32_t> bits;   // each encoding's size
};
static std::unique_ptr<Spec> rdna2, rdna1;

static bool Load(const std::string &path, std::unique_ptr<Spec> *out) {
  auto spec = std::make_unique<Spec>();
  std::string error;
  if(!spec->decoder.Initialize(path, error)) {
    fprintf(stderr, "[shader] %s: %s\n", path.c_str(), error.c_str());
    return false;
  }
  std::ifstream f(path, std::ios::binary);
  std::string xml((std::istreambuf_iterator<char>(f)), {});
  for(size_t at = xml.find("<Encoding "); at != std::string::npos; at = xml.find("<Encoding ", at + 1)) {
    size_t n0 = xml.find("<EncodingName>", at), n1 = xml.find("</EncodingName>", n0);
    size_t b0 = xml.find("<BitCount>", n1), b1 = xml.find("</BitCount>", b0);
    if(n0 == std::string::npos || b0 == std::string::npos) break;
    spec->bits[xml.substr(n0 + 14, n1 - n0 - 14)] = uint32_t(std::stoul(xml.substr(b0 + 10, b1 - b0 - 10)));
  }
  *out = std::move(spec);
  return true;
}

bool Init(const std::string &folder) {
  static std::once_flag once;
  static bool ok;
  std::call_once(once, [&] {
    ok = Load(folder + "\\amdgpu_isa_rdna2.xml", &rdna2) && Load(folder + "\\amdgpu_isa_rdna1.xml", &rdna1);
  });
  return ok;
}
```

One instruction at a time, then the program:

```cpp
// One instruction at `at` with one specification: the 32 bits alone first (a
// following word can mislead the encoding match), then 64 if the encoding is
// longer.
static bool DecodeOne(const Spec &spec, const std::vector<uint32_t> &code, size_t at, amdisa::InstructionInfo *out) {
  std::string e;
  amdisa::InstructionInfoBundle one;
  bool ok = spec.decoder.DecodeInstruction(code[at], one, e) && !one.bundle.empty();
  if(ok) {
    auto b = spec.bits.find(one.bundle[0].encoding_name);
    if(b != spec.bits.end() && b->second > 32 && at + 1 < code.size()) {
      amdisa::InstructionInfoBundle wide;
      if(spec.decoder.DecodeInstruction(code[at] | uint64_t(code[at + 1]) << 32, wide, e) && !wide.bundle.empty())
        one = wide;
    }
  } else if(at + 1 < code.size()) {
    one = {};
    ok = spec.decoder.DecodeInstruction(code[at] | uint64_t(code[at + 1]) << 32, one, e) && !one.bundle.empty();
  }
  if(!ok || !spec.bits.count(one.bundle[0].encoding_name)) return false;
  *out = one.bundle[0];
  return true;
}

bool Decode(const std::vector<uint32_t> &code, std::vector<Instruction> *out, std::string *error) {
  if(!rdna2) {
    *error = "the decoder isn't loaded";
    return false;
  }
  size_t at = 0;
  // The compiler's markers at the start: V_NOP in its 64-bit form with a literal.
  while(at + 3 <= code.size() && (code[at] >> 16) == 0xd580) at += 3;
  while(at < code.size()) {
    amdisa::InstructionInfo info;
    const Spec *spec = rdna2.get();
    bool ok = DecodeOne(*rdna2, code, at, &info);
    if(!ok && DecodeOne(*rdna1, code, at, &info)) {
      ok = true;
      spec = rdna1.get();
    }
    Instruction ins;
    ins.at = uint32_t(at);
    uint32_t w = code[at];
    uint32_t op = (w >> 25) & 0x3f;
    if(!ok && !(w >> 31) && (op == 32 || op == 33) && at + 1 < code.size()) {
      // V_MADMK_F32 d = s0 * K + v1; V_MADAK_F32 d = s0 * v1 + K
      ins.name = op == 32 ? "V_MADMK_F32" : "V_MADAK_F32";
      ins.encoding = "VOP2_INST_LITERAL";
      ins.fields = {{"SRC0", w & 0x1ff}, {"VSRC1", (w >> 9) & 0xff}, {"VDST", (w >> 17) & 0xff}, {"OP", op}};
      ins.words = 2;
      ins.hasLiteral = true;
      ins.literal = code[at + 1];
    } else if(!ok) {
      // Past an S_ENDPGM the words can be data.
      for(auto &i : *out)
        if(i.name == "S_ENDPGM") return true;
      char text[96];
      snprintf(text, sizeof text, "no instruction at word %zu (%08x)", at, w);
      *error = text;
      return false;
    } else {
      ins.name = info.instruction_name;
      ins.encoding = info.encoding_name;
      ins.words = spec->bits.at(info.encoding_name) / 32;
      for(auto &f : info.encoding_fields) ins.fields.push_back({f.field_name, f.field_value});
      for(auto &o : info.instruction_operands)
        ins.operands.push_back({o.encoding_field_name, o.operand_size, o.is_input, o.is_output});
      // A literal encoding carries it in its last dword; a VOP3/VOP3P whose
      // source is 255 takes the next one.
      if(ins.encoding.find("LITERAL") != std::string::npos) {
        ins.hasLiteral = true;
        ins.literal = code[at + ins.words - 1];
      } else if(ins.encoding.find("VOP3") != std::string::npos &&
                (ins.Get("SRC0") == 255 || ins.Get("SRC1") == 255 || ins.Get("SRC2") == 255)) {
        if(at + ins.words >= code.size()) {
          *error = "a literal past the end";
          return false;
        }
        ins.hasLiteral = true;
        ins.literal = code[at + ins.words];
        ins.words++;
      }
    }
    if(at + ins.words > code.size()) {
      *error = "an instruction past the end";
      return false;
    }
    ins.raw.assign(code.begin() + at, code.begin() + at + ins.words);
    at += ins.words;
    bool end = ins.name == "S_ENDPGM" || ins.name == "S_CODE_END";
    out->push_back(std::move(ins));
    if(end && out->back().name == "S_CODE_END") break;
  }
  return true;
}
```

Decoding goes on past `s_endpgm` (a program can branch around one) and stops at `s_code_end`, the padding after the code. A word that won't decode after an `s_endpgm` is data, not an error.

`Shader.cpp` links the decoder with `#pragma comment(lib, "isa_decoder.lib")`. In `Wolfhound.vcxproj`, add `$(ProjectDir)external\isa_spec_manager\include` to the include directories and this to the shared `ItemDefinitionGroup`:

```xml
    <Link>
      <AdditionalLibraryDirectories>$(ProjectDir)external\isa_spec_manager\build\vs\output\$(Configuration);%(AdditionalLibraryDirectories)</AdditionalLibraryDirectories>
    </Link>
```

The test project needs the same include and library folders (with `..\Wolfhound\` in front).

> **The fields are register numbers.** The decoder gives a field's meaning, not its raw bits: `SBASE=8` is `s[8:9]` and `SRSRC=4` is `s[4:11]`, though the hardware stores those fields divided by 2 and 4. Don't multiply them again.

---

## Part 3: What the title uses

`tools/isahist` is a CMake project that links the decoder and counts instructions over a folder of programs (lab 01's `sh/code`). It has the same decoding loop as `Decode`, standalone so it builds without Wolfhound:

```
isahist <amdgpu_isa_rdna2.xml> <folder>        a histogram: count, programs using it, name
isahist <amdgpu_isa_rdna2.xml> -f <file>        a listing
isahist <amdgpu_isa_rdna2.xml> -w <hex words>   decode words
```

With `ISAHIST_VERBOSE` set, a listing shows every field and operand. Over all 25,516 programs (about 19 minutes):

```
programs decoded 25516, failed 0, 60466096 words, 392 distinct instructions
   4670487    23144 V_MUL_LEGACY_F32
   3423736    22560 V_FMAC_F32
   1996969    24961 S_WAITCNT
   1848488    21408 V_FMA_F32
   1750652    23833 V_MOV_B32
   1202481    21404 V_CNDMASK_B32
   ...
```

392 instructions, and a long tail: the first hundred cover nearly everything. Lab 04 translates by tables, so adding one is a line. The instructions that read other lanes, by the number of programs that use them:

| Instruction | Programs |
|---|---|
| `V_MBCNT_LO/HI` | about 9,000 |
| `DS_SWIZZLE_B32` | 5,918 |
| `V_READLANE_B32` | 2,653 |
| `V_PERMLANEX16_B32` | 1,698 |
| `V_WRITELANE_B32` | 1,079 |
| `DS_BPERMUTE_B32` | 5 |

(DPP, the other way to read neighbouring lanes, is an encoding rather than an instruction, so it isn't in these counts.) These are the programs the roadmap's wave plan is for.

---

## Part 4: Tests

```cpp
// Shader lab 02: decoding.
TEST_CLASS(LabSh02Decoding) {
  static std::vector<Shader::Instruction> Decoded(const std::vector<uint32_t> &code) {
    std::vector<Shader::Instruction> out;
    std::string error;
    Assert::IsTrue(Shader::Decode(code, &out, &error), std::wstring(error.begin(), error.end()).c_str());
    return out;
  }

 public:
  TEST_CLASS_INITIALIZE(Load) { Assert::IsTrue(ShaderLab::Specs()); }

  TEST_METHOD(SkipsTheMarkers) {
    auto out = Decoded(ShaderLab::Code());
    Assert::AreEqual(std::string("V_MOV_B32"), out[0].name);
    Assert::AreEqual(3u, out[0].at);
    Assert::AreEqual(std::string("S_ENDPGM"), out[3].name);
  }

  TEST_METHOD(TakesALiteral) {
    auto out = Decoded({0xd54b0000, 0x03fc090a, 0x40066666, 0xbf810000});
    Assert::AreEqual(std::string("V_FMA_F32"), out[0].name);
    Assert::AreEqual(3u, out[0].words);
    Assert::IsTrue(out[0].hasLiteral);
    Assert::AreEqual(0x40066666u, out[0].literal);
    Assert::AreEqual(std::string("S_ENDPGM"), out[1].name);
  }

  TEST_METHOD(KnowsRdna1AndTheTwoByHand) {
    auto out = Decoded({0x3e020702, 0x42020702, 0x3f800000, 0xbf810000});
    Assert::AreEqual(std::string("V_MAC_F32"), out[0].name);
    Assert::AreEqual(std::string("V_MADAK_F32"), out[1].name);
    Assert::AreEqual(0x3f800000u, out[1].literal);
    Assert::AreEqual(uint64_t(1), out[1].Get("VDST"));
    Assert::AreEqual(std::string("S_ENDPGM"), out[2].name);
  }
};
```

---

## Exercises

**2.1** Why does the 32-bit word go to the decoder alone first, and not always the 64-bit window?

**2.2** `v_madmk_f32` is filled in by hand from its fields. What would go wrong if it were decoded as RDNA2's `v_fmamk_f32` instead, which has the same shape?

---

## Done when

- [ ] AMD's decoder is built in Debug and Release, and its folders are ignored by git;
- [ ] `Shader::Decode` decodes every program in the survey, and `isahist` gives the histogram;
- [ ] the `LabSh02` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 2.1</summary>

Because a 32-bit instruction followed by some unrelated word can match a 64-bit encoding as a whole: the decoder sees 64 bits that look like one longer instruction. Decoding the single word first answers "what is this word?"; only an encoding that says it's longer gets its second word.
</details>

<details>
<summary>Exercise 2.2</summary>

The opcode numbers differ: on RDNA2, `v_fmamk_f32` is VOP2 opcode 44, not 32. If the opcode were reused as-is, the RDNA2 table would give whatever instruction lives at 32 there, and the program would compute something else entirely. Semantically the two are near enough (fused against unfused multiply-add) for the translator to treat them alike, which is what lab 04 does; the decoding still has to name the right one.
</details>
