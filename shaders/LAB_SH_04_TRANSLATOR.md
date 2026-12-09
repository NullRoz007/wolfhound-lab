# Lab SH-04: The translator

**Goal:** turn a decoded program into HLSL that computes the same thing, and compile it with DXC. Each console lane becomes one host thread; registers become variables; descriptors are worked out from the code, so the host can bind real views in their place.

**Time:** 2–3 days.

**You'll touch:** new `src/Gpu/Translate.cpp`, `include/Shader.h`, new `tools/shtest/`, `WolfhoundTests/ShaderTests.cpp`, the project files.

**Before you start:** labs 01–03. The Windows SDK's `dxcapi.h`.

---

## Part 0: The model

Run **one host thread per console lane**. Each thread keeps:

- every **VGPR** it uses, as a `uint` variable: `v0`, `v1`, ...;
- every **SGPR**, as a `uint`: `s0`... `s105`. They're per-wave on the console, but every lane of a wave computes the same scalar values from the same inputs, so per-thread copies stay equal;
- **SCC** and **M0**;
- **EXEC** and **VCC**, each as **its own lane's bit only**: all ones or zero, in both halves. A vector compare sets its lane's mask to `~0` or `0`; scalar bit operations on masks then work bit for bit; "is this lane on?" is `(lo | hi) != 0`.

That's exact for code that never looks at another lane, which is every program of the first screen (lab 03). A branch on a whole mask (`s_cbranch_execz`: "skip if no lane is on") asks the host wave with `WaveActiveAnyTrue`, so every thread of a host wave takes it together.

Writing a VGPR happens only where the lane is on: `if(EXEC) v3 = ...;`. DXC removes the test where it can prove EXEC is all ones.

Things the translator can't do yet (cross-lane reads, DPP and SDWA forms, compute stages) fail with the instruction's name, and the draw stays skipped. Each failure says what to add next.

---

## Part 1: Operands

A source operand's field holds a code: SGPRs, special registers, inline constants, a literal, or a VGPR from 256 up:

```cpp
  // A source operand by its 8/9-bit code; `part` 1 is the high dword of a pair.
  std::string Src(uint32_t s, const Instruction &i, uint32_t part = 0) {
    if(s <= 105) return Format("s%u", s + part);
    if(s >= 256) return Format("v%u", s - 256 + part);
    switch(s) {
    case 106: return part ? "vcc_hi" : "vcc_lo";
    case 107: return "vcc_hi";
    case 124: return "m0";
    case 125: return "0u";
    case 126: return part ? "exec_hi" : "exec_lo";
    case 127: return "exec_hi";
    case 251: return "(OWN(vcc_lo, vcc_hi) ? 0u : 1u)";
    case 252: return "(OWN(exec_lo, exec_hi) ? 0u : 1u)";
    case 253: return "scc";
    case 255: return part ? "0u" : Format("0x%08xu", i.literal);
    }
    if(s >= 128 && s <= 192) return part ? "0u" : Format("%uu", s - 128);
    if(s >= 193 && s <= 208) return part ? "0xffffffffu" : Format("0x%08xu", uint32_t(-int32_t(s - 192)));
    static const uint32_t floats[] = {0x3f000000, 0xbf000000, 0x3f800000, 0xbf800000,
                                      0x40000000, 0xc0000000, 0x40800000, 0xc0800000, 0x3e22f983};
    if(s >= 240 && s <= 248) return part ? "0u" : Format("0x%08xu", floats[s - 240]);
    Fail(Format("operand %u of %s", s, i.name.c_str()));
    return "0u";
  }

  // A destination SGPR (or special register) by its code.
  std::string SDst(uint32_t s, uint32_t part = 0) {
    if(s <= 105) return Format("s%u", s + part);
    switch(s) {
    case 106: return part ? "vcc_hi" : "vcc_lo";
    case 107: return "vcc_hi";
    case 124: return "m0";
    case 125: return "null_sink";
    case 126: return part ? "exec_hi" : "exec_lo";
    case 127: return "exec_hi";
    }
    Fail(Format("destination %u", s));
    return "null_sink";
  }
```

64-bit operands are pairs: `part` 1 is the high dword. A float source of a 64-bit VOP3 instruction can carry modifiers, absolute value and negation:

```cpp
  // A float source with VOP3 modifiers.
  std::string FloatSrc(const Instruction &i, uint32_t s, int index) {
    std::string v = Format("asfloat(%s)", Src(s, i).c_str());
    if((i.Get("ABS") >> index) & 1) v = "abs(" + v + ")";
    if((i.Get("NEG") >> index) & 1) v = "(-" + v + ")";
    return v;
  }

  // The sources of a VALU instruction, by encoding.
  std::vector<uint32_t> ValuSources(const Instruction &i) {
    if(i.Has("SRC2")) return {uint32_t(i.Get("SRC0")), uint32_t(i.Get("SRC1")), uint32_t(i.Get("SRC2"))};
    if(i.Has("SRC1")) return {uint32_t(i.Get("SRC0")), uint32_t(i.Get("SRC1"))};
    if(i.Has("VSRC1")) return {uint32_t(i.Get("SRC0")), uint32_t(i.Get("VSRC1")) + 256};
    if(i.Has("SRC0")) return {uint32_t(i.Get("SRC0"))};
    return {};
  }
```

---

## Part 2: Vector ALU, by table

Most vector instructions are an expression of their sources. A table says each one's result type and expression, over `fa fb fc` (float sources, modifiers applied), `ua ub uc` (as uint), `ia ib ic` (as int), `fd ud` (the destination's old value, for the accumulating forms) and `fk uk` (the literal):

```cpp
// ALU operations: the result's type and an expression of the sources.
// fa fb fc: float sources (modifiers applied), ua ub uc: as uint, ia ib ic: as
// int, fd ud: the destination's old value, fk uk: the literal.
struct Op { char type; const char *expr; };

const std::map<std::string, Op> &Ops() {
  static const std::map<std::string, Op> ops = {
      {"V_MOV_B32", {'u', "ua"}},
      {"V_ADD_F32", {'f', "fa + fb"}},
      {"V_SUB_F32", {'f', "fa - fb"}},
      {"V_SUBREV_F32", {'f', "fb - fa"}},
      {"V_MUL_F32", {'f', "fa * fb"}},
      {"V_MUL_LEGACY_F32", {'f', "mul_legacy(fa, fb)"}},
      {"V_FMAC_F32", {'f', "mad(fa, fb, fd)"}},
      {"V_MAC_F32", {'f', "mad(fa, fb, fd)"}},
      {"V_MAC_LEGACY_F32", {'f', "mul_legacy(fa, fb) + fd"}},
      {"V_FMAC_LEGACY_F32", {'f', "mul_legacy(fa, fb) + fd"}},
      {"V_FMA_F32", {'f', "mad(fa, fb, fc)"}},
      {"V_MAD_F32", {'f', "mad(fa, fb, fc)"}},
      {"V_FMA_LEGACY_F32", {'f', "mul_legacy(fa, fb) + fc"}},
      {"V_MAD_LEGACY_F32", {'f', "mul_legacy(fa, fb) + fc"}},
      {"V_FMAMK_F32", {'f', "mad(fa, fk, fb)"}},
      {"V_MADMK_F32", {'f', "mad(fa, fk, fb)"}},
      {"V_FMAAK_F32", {'f', "mad(fa, fb, fk)"}},
      {"V_MADAK_F32", {'f', "mad(fa, fb, fk)"}},
      {"V_MIN_F32", {'f', "min(fa, fb)"}},
      {"V_MAX_F32", {'f', "max(fa, fb)"}},
      {"V_MIN3_F32", {'f', "min(fa, min(fb, fc))"}},
      {"V_MAX3_F32", {'f', "max(fa, max(fb, fc))"}},
      {"V_MED3_F32", {'f', "med3(fa, fb, fc)"}},
      {"V_RCP_F32", {'f', "1.0f / fa"}},
      {"V_RCP_IFLAG_F32", {'f', "1.0f / fa"}},
      {"V_RSQ_F32", {'f', "rsqrt(fa)"}},
      {"V_SQRT_F32", {'f', "sqrt(fa)"}},
      {"V_EXP_F32", {'f', "exp2(fa)"}},
      {"V_LOG_F32", {'f', "log2(fa)"}},
      {"V_SIN_F32", {'f', "sin(fa * 6.28318530718f)"}},
      {"V_COS_F32", {'f', "cos(fa * 6.28318530718f)"}},
      {"V_FRACT_F32", {'f', "frac(fa)"}},
      {"V_TRUNC_F32", {'f', "trunc(fa)"}},
      {"V_CEIL_F32", {'f', "ceil(fa)"}},
      {"V_FLOOR_F32", {'f', "floor(fa)"}},
      {"V_RNDNE_F32", {'f', "round(fa)"}},
      {"V_LDEXP_F32", {'f', "fa * exp2(float(ib))"}},
      {"V_CVT_F32_I32", {'f', "float(ia)"}},
      {"V_CVT_F32_U32", {'f', "float(ua)"}},
      {"V_CVT_U32_F32", {'u', "cvt_u32(fa)"}},
      {"V_CVT_I32_F32", {'i', "cvt_i32(fa)"}},
      {"V_CVT_FLR_I32_F32", {'i', "cvt_i32(floor(fa))"}},
      {"V_CVT_RPI_I32_F32", {'i', "cvt_i32(floor(fa + 0.5f))"}},
      {"V_CVT_F16_F32", {'u', "f32tof16(fa)"}},
      {"V_CVT_F32_F16", {'f', "f16tof32(ua)"}},
      {"V_CVT_PKRTZ_F16_F32", {'u', "f32tof16(fa) | (f32tof16(fb) << 16)"}},
      {"V_CVT_F32_UBYTE0", {'f', "float(ua & 255u)"}},
      {"V_CVT_F32_UBYTE1", {'f', "float((ua >> 8) & 255u)"}},
      {"V_CVT_F32_UBYTE2", {'f', "float((ua >> 16) & 255u)"}},
      {"V_CVT_F32_UBYTE3", {'f', "float(ua >> 24)"}},
      {"V_CVT_PKNORM_I16_F32", {'u', "pknorm_i16(fa) | (pknorm_i16(fb) << 16)"}},
      {"V_CVT_PKNORM_U16_F32", {'u', "pknorm_u16(fa) | (pknorm_u16(fb) << 16)"}},
      {"V_CVT_PK_U16_U32", {'u', "min(ua, 65535u) | (min(ub, 65535u) << 16)"}},
      {"V_CVT_PK_I16_I32", {'u', "(uint(clamp(ia, -32768, 32767)) & 65535u) | (uint(clamp(ib, -32768, 32767)) << 16)"}},
      {"V_PACK_B32_F16", {'u', "(ua & 65535u) | (ub << 16)"}},
      {"V_CVT_PK_U8_F32", {'u', "(uc & ~(255u << ((ub & 3u) * 8u))) | ((uint(clamp(round(fa), 0.0f, 255.0f)) & 255u) << ((ub & 3u) * 8u))"}},
      {"V_ADD_NC_U32", {'u', "ua + ub"}},
      {"V_SUB_NC_U32", {'u', "ua - ub"}},
      {"V_SUBREV_NC_U32", {'u', "ub - ua"}},
      {"V_ADD3_U32", {'u', "ua + ub + uc"}},
      {"V_MUL_LO_U32", {'u', "ua * ub"}},
      {"V_MUL_HI_U32", {'u', "mul_hi_u32(ua, ub)"}},
      {"V_MUL_HI_I32", {'u', "mul_hi_i32(ia, ib)"}},
      {"V_MUL_U32_U24", {'u', "(ua & 0xffffffu) * (ub & 0xffffffu)"}},
      {"V_MUL_I32_I24", {'i', "((ia << 8) >> 8) * ((ib << 8) >> 8)"}},
      {"V_MUL_HI_U32_U24", {'u', "mul_hi_u32(ua & 0xffffffu, ub & 0xffffffu)"}},
      {"V_MAD_U32_U24", {'u', "(ua & 0xffffffu) * (ub & 0xffffffu) + uc"}},
      {"V_MAD_I32_I24", {'i', "((ia << 8) >> 8) * ((ib << 8) >> 8) + ic"}},
      {"V_AND_B32", {'u', "ua & ub"}},
      {"V_OR_B32", {'u', "ua | ub"}},
      {"V_XOR_B32", {'u', "ua ^ ub"}},
      {"V_XNOR_B32", {'u', "~(ua ^ ub)"}},
      {"V_NOT_B32", {'u', "~ua"}},
      {"V_LSHLREV_B32", {'u', "ub << (ua & 31u)"}},
      {"V_LSHRREV_B32", {'u', "ub >> (ua & 31u)"}},
      {"V_ASHRREV_I32", {'i', "ib >> (ua & 31u)"}},
      {"V_LSHL_ADD_U32", {'u', "(ua << (ub & 31u)) + uc"}},
      {"V_ADD_LSHL_U32", {'u', "(ua + ub) << (uc & 31u)"}},
      {"V_LSHL_OR_B32", {'u', "(ua << (ub & 31u)) | uc"}},
      {"V_AND_OR_B32", {'u', "(ua & ub) | uc"}},
      {"V_OR3_B32", {'u', "ua | ub | uc"}},
      {"V_XOR3_B32", {'u', "ua ^ ub ^ uc"}},
      {"V_XAD_U32", {'u', "(ua ^ ub) + uc"}},
      {"V_BFE_U32", {'u', "bfe_u32(ua, ub, uc)"}},
      {"V_BFE_I32", {'i', "bfe_i32(ia, ub, uc)"}},
      {"V_BFI_B32", {'u', "(ua & ub) | (~ua & uc)"}},
      {"V_BFM_B32", {'u', "bfm(ua, ub)"}},
      {"V_ALIGNBIT_B32", {'u', "alignbit(ua, ub, uc)"}},
      {"V_ALIGNBYTE_B32", {'u', "alignbit(ua, ub, (uc & 3u) * 8u)"}},
      {"V_MIN_U32", {'u', "min(ua, ub)"}},
      {"V_MAX_U32", {'u', "max(ua, ub)"}},
      {"V_MIN_I32", {'i', "min(ia, ib)"}},
      {"V_MAX_I32", {'i', "max(ia, ib)"}},
      {"V_MIN3_U32", {'u', "min(ua, min(ub, uc))"}},
      {"V_MAX3_U32", {'u', "max(ua, max(ub, uc))"}},
      {"V_MIN3_I32", {'i', "min(ia, min(ib, ic))"}},
      {"V_MAX3_I32", {'i', "max(ia, max(ib, ic))"}},
      {"V_MED3_U32", {'u', "max(min(ua, ub), min(max(ua, ub), uc))"}},
      {"V_MED3_I32", {'i', "max(min(ia, ib), min(max(ia, ib), ic))"}},
      {"V_BFREV_B32", {'u', "reversebits(ua)"}},
      {"V_FFBH_U32", {'u', "ua == 0u ? 0xffffffffu : 31u - firstbithigh(ua)"}},
      {"V_FFBL_B32", {'u', "firstbitlow(ua)"}},
      {"V_BCNT_U32_B32", {'u', "countbits(ua) + ub"}},
      {"V_SAD_U32", {'u', "(ua > ub ? ua - ub : ub - ua) + uc"}},
      {"V_ADD_F16", {'h', "fa + fb"}},
      {"V_SUB_F16", {'h', "fa - fb"}},
      {"V_MUL_F16", {'h', "fa * fb"}},
      {"V_FMAC_F16", {'h', "mad(fa, fb, fd)"}},
      {"V_FMA_F16", {'h', "mad(fa, fb, fc)"}},
      {"V_MIN_F16", {'h', "min(fa, fb)"}},
      {"V_MAX_F16", {'h', "max(fa, fb)"}},
  };
  return ops;
}
```

A few need the console's exact rules, in small HLSL helpers: `v_mul_legacy_f32` treats `0 × anything` as 0, even infinity or NaN (DirectX 9's rule, which the console keeps for old shaders); conversions to integers clamp and send NaN to 0; `v_ffbh_u32` counts from the top bit. They're in Part 7's preamble.

Each generic instruction becomes a block that declares its sources, computes, and writes under EXEC; output modifiers (`omod` ×2, ×4, ×0.5) and `clamp` apply to float results:

```cpp
  bool Valu(const Instruction &i) {
    const std::string &n = i.name;
    if(i.encoding.find("SDWA") != std::string::npos || i.encoding.find("DPP") != std::string::npos)
      return Fail(n + " in " + i.encoding);
    auto srcs = ValuSources(i);
    // compares
    if(n.rfind("V_CMP", 0) == 0) return Compare(i, srcs);
    if(n == "V_CNDMASK_B32") {
      std::string mask = IsVop3(i) ? Format("OWN(%s, %s)", Src(srcs[2], i).c_str(), Src(srcs[2], i, 1).c_str())
                                   : "OWN(vcc_lo, vcc_hi)";
      std::string a = Src(srcs[0], i), b = Src(srcs[1], i);
      if(i.Get("ABS") || i.Get("NEG")) {
        a = Format("asuint(%s)", FloatSrc(i, srcs[0], 0).c_str());
        b = Format("asuint(%s)", FloatSrc(i, srcs[1], 1).c_str());
      }
      Line(Format("if(EXEC) v%u = %s ? %s : %s;", uint32_t(i.Get("VDST")), mask.c_str(), b.c_str(), a.c_str()));
      return true;
    }
    if(n == "V_NOP") return true;
    if(n == "V_READFIRSTLANE_B32") {
      Line(Format("%s = WaveReadLaneFirst(%s);", SDst(uint32_t(i.Get("VDST"))).c_str(), Src(srcs[0], i).c_str()));
      return true;
    }
    // carries: d = a + b (+ carry in), carry out to VCC or SDST
    if(n == "V_ADD_CO_U32" || n == "V_SUB_CO_U32" || n == "V_SUBREV_CO_U32" || n == "V_ADD_CO_CI_U32" ||
       n == "V_SUB_CO_CI_U32" || n == "V_SUBREV_CO_CI_U32") {
      std::string a = Src(srcs[0], i), b = Src(srcs[1], i);
      if(n.find("SUBREV") != std::string::npos) std::swap(a, b);
      bool sub = n.find("SUB") != std::string::npos;
      std::string cin = "0u";
      if(n.find("_CI_") != std::string::npos)
        cin = IsVop3(i) ? Format("(OWN(%s, %s) ? 1u : 0u)", Src(srcs[2], i).c_str(), Src(srcs[2], i, 1).c_str())
                        : "(OWN(vcc_lo, vcc_hi) ? 1u : 0u)";
      std::string sd = IsVop3(i) && i.Has("SDST") ? SDst(uint32_t(i.Get("SDST"))) : "vcc_lo";
      std::string sdHi = IsVop3(i) && i.Has("SDST") ? SDst(uint32_t(i.Get("SDST")), 1) : "vcc_hi";
      Line(Format("{ uint a = %s, b = %s, c = %s; uint r = %s; bool o = %s;", a.c_str(), b.c_str(), cin.c_str(),
                  sub ? "a - b - c" : "a + b + c",
                  sub ? "(uint64_t(a) < uint64_t(b) + c)" : "(uint64_t(a) + b + c > 0xffffffffull)"));
      Line(Format("  if(EXEC) v%u = r; %s = (EXEC && o) ? ~0u : 0u; %s = %s; }", uint32_t(i.Get("VDST")), sd.c_str(),
                  sdHi.c_str(), sd.c_str()));
      return true;
    }
    if(n == "V_MAD_U64_U32" || n == "V_MAD_I64_I32") {
      uint32_t d = uint32_t(i.Get("VDST"));
      bool s = n == "V_MAD_I64_I32";
      Line(Format("{ uint64_t r = %s * %s + (uint64_t(%s) | (uint64_t(%s) << 32));", s ? Format("uint64_t(int64_t(asint(%s)))", Src(srcs[0], i).c_str()).c_str() : Format("uint64_t(%s)", Src(srcs[0], i).c_str()).c_str(),
                  s ? Format("uint64_t(int64_t(asint(%s)))", Src(srcs[1], i).c_str()).c_str() : Format("uint64_t(%s)", Src(srcs[1], i).c_str()).c_str(),
                  Src(srcs[2], i).c_str(), Src(srcs[2], i, 1).c_str()));
      Line(Format("  if(EXEC) { v%u = uint(r); v%u = uint(r >> 32); } }", d, d + 1));
      return true;
    }
    if(n == "V_FMA_MIX_F32" || n == "V_FMA_MIXLO_F16" || n == "V_FMA_MIXHI_F16") {
      uint64_t opsel = i.Get("OP_SEL"), opselHi = i.Get("OP_SEL_HI"), neg = i.Get("NEG"), abs = i.Get("NEG_HI");
      std::string f[3];
      for(int k = 0; k < 3; k++) {
        std::string u = Src(srcs[k], i);
        std::string v = (opselHi >> k) & 1 ? Format("f16tof32(%s >> %u)", u.c_str(), uint32_t((opsel >> k) & 1) * 16)
                                           : Format("asfloat(%s)", u.c_str());
        if((abs >> k) & 1) v = "abs(" + v + ")";
        if((neg >> k) & 1) v = "(-" + v + ")";
        f[k] = v;
      }
      std::string r = Format("mad(%s, %s, %s)", f[0].c_str(), f[1].c_str(), f[2].c_str());
      if(i.Get("CLAMP")) r = "saturate(" + r + ")";
      uint32_t d = uint32_t(i.Get("VDST"));
      if(n == "V_FMA_MIX_F32") Line(Format("if(EXEC) v%u = asuint(%s);", d, r.c_str()));
      else if(n == "V_FMA_MIXLO_F16") Line(Format("if(EXEC) v%u = (v%u & 0xffff0000u) | f32tof16(%s);", d, d, r.c_str()));
      else Line(Format("if(EXEC) v%u = (v%u & 0xffffu) | (f32tof16(%s) << 16);", d, d, r.c_str()));
      return true;
    }
    auto it = Ops().find(n);
    if(it == Ops().end()) return Fail(n);
    const Op &op = it->second;
    uint32_t d = uint32_t(i.Get("VDST"));
    std::string decl = "{ ";
    const char *names[] = {"a", "b", "c"};
    for(size_t k = 0; k < srcs.size() && k < 3; k++) {
      std::string u = Src(srcs[k], i);
      std::string f = FloatSrc(i, srcs[k], int(k));
      if(op.type == 'h') f = Format("f16tof32(%s)", u.c_str());
      decl += Format("uint u%s = %s; int i%s = asint(u%s); float f%s = %s; ", names[k], u.c_str(), names[k], names[k],
                     names[k], f.c_str());
    }
    decl += Format("uint ud = v%u; float fd = asfloat(ud); ", d);
    if(op.type == 'h') decl += "fd = f16tof32(ud); ";
    if(i.hasLiteral) decl += Format("uint uk = 0x%08xu; float fk = asfloat(uk); ", i.literal);
    std::string r = op.expr;
    if(op.type == 'f' || op.type == 'h') {
      uint64_t omod = i.Get("OMOD");
      if(omod == 1) r = "(" + r + ") * 2.0f";
      else if(omod == 2) r = "(" + r + ") * 4.0f";
      else if(omod == 3) r = "(" + r + ") * 0.5f";
      if(i.Get("CLAMP")) r = "saturate(" + r + ")";
      r = op.type == 'f' ? "asuint(" + r + ")" : "f32tof16(" + r + ")";
    } else if(op.type == 'i') {
      r = "asuint(" + r + ")";
    }
    Line(decl + Format("if(EXEC) v%u = %s; }", d, r.c_str()));
    return true;
  }
```

The special cases before the table: `v_cndmask_b32` (select by a lane mask: VCC, or a third operand in the 64-bit form), the carry forms (`v_add_co_u32` writes a carry mask), `v_mad_u64_u32`, and `v_fma_mix_f32`, where each source is a 32-bit float or one half of a pair of 16-bit floats.

### Compares

`V_CMP_<op>_<type>` and `V_CMPX_` (which also writes EXEC): the name says the operation and the type:

```cpp
  bool Compare(const Instruction &i, const std::vector<uint32_t> &srcs) {
    std::string n = i.name;
    bool x = n.rfind("V_CMPX_", 0) == 0;
    std::string rest = n.substr(x ? 7 : 6);   // OP_TYPE
    size_t us = rest.rfind('_');
    std::string op = rest.substr(0, us), type = rest.substr(us + 1);
    std::string cond;
    if(op == "CLASS") {
      cond = Format("cmp_class(asfloat(%s), %s)", Src(srcs[0], i).c_str(), Src(srcs[1], i).c_str());
    } else {
      std::string a, b;
      if(type == "F32") {
        a = FloatSrc(i, srcs[0], 0);
        b = FloatSrc(i, srcs[1], 1);
      } else if(type == "F16") {
        a = Format("f16tof32(%s)", Src(srcs[0], i).c_str());
        b = Format("f16tof32(%s)", Src(srcs[1], i).c_str());
      } else if(type == "I32") {
        a = Format("asint(%s)", Src(srcs[0], i).c_str());
        b = Format("asint(%s)", Src(srcs[1], i).c_str());
      } else if(type == "U32") {
        a = Src(srcs[0], i);
        b = Src(srcs[1], i);
      } else if(type == "U16" || type == "I16") {
        a = Format("(%s & 65535u)", Src(srcs[0], i).c_str());
        b = Format("(%s & 65535u)", Src(srcs[1], i).c_str());
        if(type == "I16") { a = "((asint(" + a + ") << 16) >> 16)"; b = "((asint(" + b + ") << 16) >> 16)"; }
      } else {
        return Fail(n);
      }
      static const std::map<std::string, const char *> ops = {
          {"F", "false"}, {"LT", "(A < B)"}, {"EQ", "(A == B)"}, {"LE", "(A <= B)"}, {"GT", "(A > B)"},
          {"LG", "(A < B || A > B)"}, {"NE", "(A != B)"}, {"GE", "(A >= B)"}, {"O", "(!isnan(A) && !isnan(B))"},
          {"U", "(isnan(A) || isnan(B))"}, {"NGE", "!(A >= B)"}, {"NLG", "!(A < B || A > B)"}, {"NGT", "!(A > B)"},
          {"NLE", "!(A <= B)"}, {"NEQ", "!(A == B)"}, {"NLT", "!(A < B)"}, {"TRU", "true"}, {"T", "true"}};
      auto it = ops.find(op);
      if(it == ops.end()) return Fail(n);
      cond = it->second;
      for(size_t at; (at = cond.find('A')) != std::string::npos;) cond.replace(at, 1, "(" + a + ")");
      for(size_t at; (at = cond.find('B')) != std::string::npos;) cond.replace(at, 1, "(" + b + ")");
    }
    std::string lo = "vcc_lo", hi = "vcc_hi";
    if(IsVop3(i)) {
      uint32_t d = uint32_t(i.Get("SDST", i.Get("VDST")));
      lo = SDst(d);
      hi = SDst(d, 1);
    }
    Line(Format("{ uint m = (EXEC && %s) ? ~0u : 0u;", cond.c_str()));
    if(!x || IsVop3(i)) Line(Format("  %s = m; %s = m;", lo.c_str(), hi.c_str()));
    if(x) Line("  exec_lo = m; exec_hi = m;");
    Line("}");
    if(x) usesExecMasks = true;
    return true;
  }
```

A lane that's off writes 0 to its mask, as the hardware does.

---

## Part 3: Scalar ALU

Scalar instructions are per-wave, so here simply per-thread. The bitwise ones come in 32- and 64-bit forms and set SCC when the result isn't zero; `*_SAVEEXEC` saves EXEC and combines it with a source, the compiler's way of entering an `if`:

```cpp
  // SALU: 32-bit and 64-bit forms; SCC as the ISA sets it.
  bool Salu(const Instruction &i) {
    const std::string &n = i.name;
    bool is64 = Is64(i, "SDST") || Is64(i, "SSRC0");
    auto src = [&](const char *f, uint32_t part = 0) {
      if(i.Has("SIMM16") && !i.Has(f)) return Format("0x%08xu", uint32_t(int32_t(int16_t(i.Get("SIMM16")))));
      return Src(uint32_t(i.Get(f)), i, part);
    };
    uint32_t d = uint32_t(i.Get("SDST"));
    auto dst = [&](uint32_t part) { return SDst(d, part); };
    if(d == 126 || d == 127) usesExecMasks = true;
    // two-operand 32/64-bit bitwise and arithmetic
    static const std::map<std::string, const char *> bit = {
        {"S_AND", "A & B"}, {"S_OR", "A | B"}, {"S_XOR", "A ^ B"}, {"S_ANDN2", "A & ~B"}, {"S_ORN2", "A | ~B"},
        {"S_NAND", "~(A & B)"}, {"S_NOR", "~(A | B)"}, {"S_XNOR", "~(A ^ B)"}};
    std::string base = n.substr(0, n.rfind('_'));
    if(bit.count(base) && (n.find("SAVEEXEC") == std::string::npos)) {
      uint32_t parts = is64 ? 2 : 1;
      std::string line = "{ ";
      for(uint32_t k = 0; k < parts; k++)
        line += Format("uint a%u = %s, b%u = %s; ", k, src("SSRC0", k).c_str(), k, src("SSRC1", k).c_str());
      std::string expr = bit.at(base);
      std::string nz;
      for(uint32_t k = 0; k < parts; k++) {
        std::string e;
        for(char ch : expr) e += ch == 'A' ? Format("a%u", k) : ch == 'B' ? Format("b%u", k) : std::string(1, ch);
        line += Format("uint r%u = %s; ", k, e.c_str());
        nz += k ? Format(" | r%u", k) : Format("r%u", k);
      }
      for(uint32_t k = 0; k < parts; k++) line += Format("%s = r%u; ", dst(k).c_str(), k);
      line += Format("scc = (%s) != 0u ? 1u : 0u; }", nz.c_str());
      Line(line);
      return true;
    }
    // saveexec: d = exec; exec = op(s0, exec)
    if(n.find("SAVEEXEC") != std::string::npos) {
      usesExecMasks = true;
      std::string op = n.substr(0, n.find("_SAVEEXEC"));
      static const std::map<std::string, const char *> se = {
          {"S_AND", "s & e"}, {"S_OR", "s | e"}, {"S_XOR", "s ^ e"}, {"S_ANDN2", "s & ~e"}, {"S_ORN2", "s | ~e"},
          {"S_NAND", "~(s & e)"}, {"S_NOR", "~(s | e)"}, {"S_XNOR", "~(s ^ e)"}, {"S_ANDN1", "~s & e"},
          {"S_ORN1", "~s | e"}};
      auto it = se.find(op);
      if(it == se.end()) return Fail(n);
      std::string e = it->second;
      std::string lo = e, hi = e;
      auto rep = [](std::string x, const std::string &s, const std::string &ex) {
        std::string r;
        for(char ch : x) r += ch == 's' ? s : ch == 'e' ? ex : std::string(1, ch);
        return r;
      };
      Line(Format("{ uint s0_ = %s, s1_ = %s, e0 = exec_lo, e1 = exec_hi;", src("SSRC0").c_str(),
                  is64 ? src("SSRC0", 1).c_str() : "0u"));
      Line(Format("  exec_lo = %s; %s", rep(lo, "s0_", "e0").c_str(),
                  is64 ? Format("exec_hi = %s;", rep(hi, "s1_", "e1").c_str()).c_str() : "exec_hi = exec_lo;"));
      Line(Format("  %s = e0; %s scc = OWN(exec_lo, exec_hi) ? 1u : 0u; }", dst(0).c_str(),
                  is64 ? Format("%s = e1;", dst(1).c_str()).c_str() : ""));
      return true;
    }
    if(n == "S_MOV_B32" || n == "S_MOV_B64" || n == "S_WQM_B64" || n == "S_WQM_B32") {
      Line(Format("%s = %s;", dst(0).c_str(), src("SSRC0").c_str()));
      if(is64) Line(Format("%s = %s;", dst(1).c_str(), src("SSRC0", 1).c_str()));
      if(n.rfind("S_WQM", 0) == 0) Line(Format("scc = OWN(%s, %s) ? 1u : 0u;", dst(0).c_str(), is64 ? dst(1).c_str() : "0u"));
      return true;
    }
    if(n == "S_CMOV_B32" || n == "S_CMOV_B64") {
      Line(Format("if(scc != 0u) { %s = %s; %s }", dst(0).c_str(), src("SSRC0").c_str(),
                  is64 ? Format("%s = %s;", dst(1).c_str(), src("SSRC0", 1).c_str()).c_str() : ""));
      return true;
    }
    if(n == "S_MOVK_I32") { Line(Format("%s = %s;", dst(0).c_str(), src("").c_str())); return true; }
    if(n == "S_CMOVK_I32") { Line(Format("if(scc != 0u) %s = %s;", dst(0).c_str(), src("").c_str())); return true; }
    if(n == "S_NOT_B32" || n == "S_NOT_B64") {
      Line(Format("%s = ~%s;", dst(0).c_str(), src("SSRC0").c_str()));
      if(is64) Line(Format("%s = ~%s;", dst(1).c_str(), src("SSRC0", 1).c_str()));
      Line(Format("scc = (%s%s) != 0u ? 1u : 0u;", dst(0).c_str(), is64 ? (" | " + dst(1)).c_str() : ""));
      return true;
    }
    if(n == "S_CSELECT_B32" || n == "S_CSELECT_B64") {
      Line(Format("%s = scc != 0u ? %s : %s;", dst(0).c_str(), src("SSRC0").c_str(), src("SSRC1").c_str()));
      if(is64) Line(Format("%s = scc != 0u ? %s : %s;", dst(1).c_str(), src("SSRC0", 1).c_str(), src("SSRC1", 1).c_str()));
      return true;
    }
    static const std::map<std::string, const char *> ar = {
        {"S_ADD_U32", "r = a + b; scc = r < a ? 1u : 0u;"},
        {"S_SUB_U32", "r = a - b; scc = b > a ? 1u : 0u;"},
        {"S_ADDC_U32", "r = a + b + scc; scc = (uint64_t(a) + b + scc) > 0xffffffffull ? 1u : 0u;"},
        {"S_SUBB_U32", "r = a - b - scc; scc = (uint64_t(b) + scc) > a ? 1u : 0u;"},
        {"S_ADD_I32", "r = a + b; scc = ((~(a ^ b)) & (a ^ r)) >> 31;"},
        {"S_SUB_I32", "r = a - b; scc = ((a ^ b) & (a ^ r)) >> 31;"},
        {"S_MUL_I32", "r = a * b;"},
        {"S_MUL_HI_U32", "r = mul_hi_u32(a, b);"},
        {"S_LSHL_B32", "r = a << (b & 31u); scc = r != 0u ? 1u : 0u;"},
        {"S_LSHR_B32", "r = a >> (b & 31u); scc = r != 0u ? 1u : 0u;"},
        {"S_ASHR_I32", "r = asuint(asint(a) >> (b & 31u)); scc = r != 0u ? 1u : 0u;"},
        {"S_LSHL1_ADD_U32", "r = (a << 1) + b; scc = (uint64_t(a) * 2 + b) > 0xffffffffull ? 1u : 0u;"},
        {"S_LSHL2_ADD_U32", "r = (a << 2) + b; scc = (uint64_t(a) * 4 + b) > 0xffffffffull ? 1u : 0u;"},
        {"S_LSHL3_ADD_U32", "r = (a << 3) + b; scc = (uint64_t(a) * 8 + b) > 0xffffffffull ? 1u : 0u;"},
        {"S_LSHL4_ADD_U32", "r = (a << 4) + b; scc = (uint64_t(a) * 16 + b) > 0xffffffffull ? 1u : 0u;"},
        {"S_MIN_U32", "r = min(a, b); scc = a < b ? 1u : 0u;"},
        {"S_MAX_U32", "r = max(a, b); scc = a > b ? 1u : 0u;"},
        {"S_MIN_I32", "r = asuint(min(asint(a), asint(b))); scc = asint(a) < asint(b) ? 1u : 0u;"},
        {"S_MAX_I32", "r = asuint(max(asint(a), asint(b))); scc = asint(a) > asint(b) ? 1u : 0u;"},
        {"S_BFE_U32", "r = bfe_u32(a, b & 31u, (b >> 16) & 127u); scc = r != 0u ? 1u : 0u;"},
        {"S_BFE_I32", "r = asuint(bfe_i32(asint(a), b & 31u, (b >> 16) & 127u)); scc = r != 0u ? 1u : 0u;"},
        {"S_BFM_B32", "r = bfm(a, b);"},
        {"S_ABSDIFF_I32", "r = asuint(abs(asint(a) - asint(b))); scc = r != 0u ? 1u : 0u;"},
        {"S_ADDK_I32", "r = a + b; scc = ((~(a ^ b)) & (a ^ r)) >> 31;"},
        {"S_MULK_I32", "r = a * b;"},
        {"S_PACK_LL_B32_B16", "r = (a & 65535u) | (b << 16);"},
        {"S_PACK_LH_B32_B16", "r = (a & 65535u) | (b & 0xffff0000u);"},
        {"S_PACK_HH_B32_B16", "r = (a >> 16) | (b & 0xffff0000u);"},
        {"S_BREV_B32", "r = reversebits(a);"},
        {"S_BCNT1_I32_B32", "r = countbits(a); scc = r != 0u ? 1u : 0u;"},
        {"S_FF1_I32_B32", "r = firstbitlow(a);"},
        {"S_FLBIT_I32_B32", "r = a == 0u ? 0xffffffffu : 31u - firstbithigh(a);"},
        {"S_SEXT_I32_I8", "r = asuint((asint(a) << 24) >> 24);"},
        {"S_SEXT_I32_I16", "r = asuint((asint(a) << 16) >> 16);"},
        {"S_ABS_I32", "r = asuint(abs(asint(a))); scc = r != 0u ? 1u : 0u;"},
    };
    auto it = ar.find(n);
    if(it != ar.end()) {
      std::string a = i.Has("SSRC0") ? src("SSRC0") : (n == "S_ADDK_I32" || n == "S_MULK_I32") ? dst(0) : "0u";
      std::string b = i.Has("SSRC1") ? src("SSRC1") : i.Has("SIMM16") ? src("") : "0u";
      Line(Format("{ uint a = %s, b = %s, r; %s %s = r; }", a.c_str(), b.c_str(), it->second, dst(0).c_str()));
      return true;
    }
    if(n == "S_LSHL_B64" || n == "S_LSHR_B64") {
      Line(Format("{ uint64_t a = uint64_t(%s) | (uint64_t(%s) << 32); uint64_t r = a %s (%s & 63u); %s = uint(r); "
                  "%s = uint(r >> 32); scc = r != 0 ? 1u : 0u; }",
                  src("SSRC0").c_str(), src("SSRC0", 1).c_str(), n == "S_LSHL_B64" ? "<<" : ">>", src("SSRC1").c_str(),
                  dst(0).c_str(), dst(1).c_str()));
      return true;
    }
    if(n == "S_BCNT1_I32_B64") {
      Line(Format("%s = countbits(%s) + countbits(%s); scc = %s != 0u ? 1u : 0u;", dst(0).c_str(), src("SSRC0").c_str(),
                  src("SSRC0", 1).c_str(), dst(0).c_str()));
      return true;
    }
    if(n == "S_GETPC_B64") {
      uint32_t pc = (i.at + i.words) * 4;
      Line(Format("%s = 0x%08xu; %s = 0u;", dst(0).c_str(), pc, dst(1).c_str()));
      return true;
    }
    return Fail(n);
  }

  bool Compare32(const Instruction &i) {
    const std::string &n = i.name;
    std::string a = Src(uint32_t(i.Get("SSRC0")), i);
    std::string b = i.Has("SSRC1") ? Src(uint32_t(i.Get("SSRC1")), i)
                                   : Format("0x%08xu", n.find("_I32") != std::string::npos
                                                           ? uint32_t(int32_t(int16_t(i.Get("SIMM16"))))
                                                           : uint32_t(i.Get("SIMM16")));
    if(n.rfind("S_CMPK_", 0) == 0) { a = SDst(uint32_t(i.Get("SDST"))); }
    static const std::map<std::string, const char *> ops = {{"EQ", "=="}, {"LG", "!="}, {"GT", ">"},
                                                            {"GE", ">="}, {"LT", "<"}, {"LE", "<="}};
    if(n.rfind("S_BITCMP", 0) == 0) {
      bool one = n[8] == '1';
      Line(Format("scc = ((%s >> (%s & 31u)) & 1u) == %du ? 1u : 0u;", a.c_str(), b.c_str(), one ? 1 : 0));
      return true;
    }
    size_t k = n.find('_', 6);
    std::string op = n.substr(k + 1, 2), type = n.substr(k + 4);
    if(n.rfind("S_CMPK_", 0) == 0) { op = n.substr(7, 2); type = n.substr(10); }
    if(n.rfind("S_CMP_", 0) == 0) { op = n.substr(6, 2); type = n.substr(9); }
    auto it = ops.find(op);
    if(it == ops.end()) return Fail(n);
    if(type == "I32") Line(Format("scc = asint(%s) %s asint(%s) ? 1u : 0u;", a.c_str(), it->second, b.c_str()));
    else if(type == "U32") Line(Format("scc = %s %s %s ? 1u : 0u;", a.c_str(), it->second, b.c_str()));
    else if(type == "U64") Line(Format("scc = (%s == %s && %s == %s) %s ? 1u : 0u;", a.c_str(), b.c_str(),
                                       Src(uint32_t(i.Get("SSRC0")), i, 1).c_str(),
                                       Src(uint32_t(i.Get("SSRC1")), i, 1).c_str(), op == "EQ" ? "" : "== false"));
    else return Fail(n);
    return true;
  }
```

---

## Part 4: Descriptors from the code

On the console, a descriptor is data the program loads: `s_load_dwordx4 s[4:7], s[8:9], 0x0` reads 16 bytes at the address in `s[8:9]` into four SGPRs, and a later `s_buffer_load_dword s0, s[4:7], 0x20` reads through them. In Wolfhound, a descriptor heap's slots hold **records** (GPU lab 04), not descriptors, so loading them as data would give nonsense. But the program says where each descriptor comes from, and that's all the host needs.

So the translator follows what each SGPR holds, in program order:

```cpp
// What the code knows an SGPR holds, read in program order.
struct Sym {
  enum Kind : uint8_t { NOTHING, USERDATA, KNOWN, DESCRIPTOR } kind = NOTHING;
  uint32_t a = 0;     // USER: dword; CONST: value; DESC: binding
  uint32_t b = 0;     // USER: bits or'd in; DESC: dword within the descriptor
};

  void Track(const Instruction &i) {
    auto set = [&](uint32_t s, Sym v) { if(s <= 105) sym[s] = v; };
    const std::string &n = i.name;
    if(i.encoding.find("SOP1") != std::string::npos && n == "S_MOV_B32") {
      Sym v = i.Get("SSRC0") == 255 ? Sym{Sym::KNOWN, i.literal} : SymOf(uint32_t(i.Get("SSRC0")));
      set(uint32_t(i.Get("SDST")), v);
      return;
    }
    if(n == "S_MOV_B64") {
      uint32_t d = uint32_t(i.Get("SDST")), s = uint32_t(i.Get("SSRC0"));
      set(d, SymOf(s));
      set(d + 1, s <= 105 ? SymOf(s + 1) : Sym{Sym::KNOWN, 0});
      return;
    }
    if(n == "S_MOVK_I32") {
      set(uint32_t(i.Get("SDST")), Sym{Sym::KNOWN, uint32_t(int32_t(int16_t(i.Get("SIMM16"))))});
      return;
    }
    if(n == "S_OR_B32") {
      Sym a = i.Get("SSRC0") == 255 ? Sym{Sym::KNOWN, i.literal} : SymOf(uint32_t(i.Get("SSRC0")));
      Sym b = i.Get("SSRC1") == 255 ? Sym{Sym::KNOWN, i.literal} : SymOf(uint32_t(i.Get("SSRC1")));
      if(a.kind == Sym::KNOWN) std::swap(a, b);
      if(a.kind == Sym::USERDATA && b.kind == Sym::KNOWN) {
        a.b |= b.a;
        set(uint32_t(i.Get("SDST")), a);
        return;
      }
    }
    // anything else written is unknown
    for(auto &o : i.operands) {
      if(!o.out || i.encoding == "ENC_SMEM") continue;
      // SGPR destinations: SDST, and VDST of a compare in its 64-bit form
      bool sgpr = o.field == "SDST" || (o.field == "VDST" && n.rfind("V_CMP", 0) == 0 && IsVop3(i));
      if(sgpr) {
        uint32_t d = uint32_t(i.Get(o.field.c_str()));
        for(uint32_t k = 0; k < (o.bits + 31) / 32; k++) set(d + k, Sym{});
      }
    }
    if(n == "V_READFIRSTLANE_B32" || n == "V_READLANE_B32") set(uint32_t(i.Get("VDST")), Sym{});
  }
```

At the start, the user-data SGPRs hold user data (Part 9). A scalar load from a **table**'s address with a constant offset names a table slot: that becomes a **binding**, a view the draw will make from that slot's record, and the loaded SGPRs hold "dword k of view n". A buffer descriptor built in the code from a **root view**'s address (the `1f20` vertex shader does this: `s0 = s8`, `s1 = s9 | 0x10000`, ...) names that root view.

```cpp
  // The root parameter whose user-data dwords include `dword`.
  const RootParam *ParamOf(uint32_t dword) {
    for(auto &r : p.layout)
      if(dword >= r.userData && dword < r.userData + std::max(r.sgprs, 1u)) return &r;
    return nullptr;
  }

  uint32_t View(const Binding &b) {
    std::string key = Format("%d.%u.%u.%u", b.kind, b.slot, b.offset, b.dwords);
    auto it = viewIndex.find(key);
    if(it != viewIndex.end()) {
      if(b.dimension != 0xff) out->views[it->second].dimension = b.dimension;
      return it->second;
    }
    out->views.push_back(b);
    return viewIndex[key] = uint32_t(out->views.size() - 1);
  }

  // A buffer descriptor in s[q..q+3]: the view it is, or -1.
  int BufferView(uint32_t q) {
    Sym a = SymOf(q), b = SymOf(q + 1);
    if(a.kind == Sym::DESCRIPTOR && a.b == 0) return int(a.a);
    if(a.kind == Sym::USERDATA && b.kind == Sym::USERDATA && b.a == a.a + 1) {
      const RootParam *r = ParamOf(a.a);
      if(r && r->root == ROOT_DESCRIPTOR) return int(View({Binding::ROOT, r->slot, 0, 4, 0xff, 0}));
    }
    return -1;
  }
```

Bindings are declared `Binding` in `Shader.h` (lab 01): a table slot (root parameter, byte offset, 4 or 8 dwords) or a root view, with the image dimension once an instruction uses it. They become `t0`, `t1`, ... in the HLSL.

### Scalar memory

```cpp
  // Scalar memory: descriptor loads become bindings, data loads read a view.
  bool Smem(const Instruction &i) {
    const std::string &n = i.name;
    uint32_t base = uint32_t(i.Get("SBASE")), d = uint32_t(i.Get("SDATA"));
    uint32_t count = 1;
    if(n.find("X16") != std::string::npos) count = 16;
    else if(n.find("X8") != std::string::npos) count = 8;
    else if(n.find("X4") != std::string::npos) count = 4;
    else if(n.find("X2") != std::string::npos) count = 2;
    int32_t imm = int32_t(uint32_t(i.Get("OFFSET")) << 11) >> 11;
    uint32_t soff = uint32_t(i.Get("SOFFSET", 125));
    std::string dyn = soff == 125 ? "0u" : Src(soff, i);
    if(n.rfind("S_BUFFER_LOAD", 0) == 0) {
      int view = BufferView(base);
      if(view < 0) return Fail("an S_BUFFER_LOAD from a descriptor this can't place");
      for(uint32_t k = 0; k < count; k++)
        Line(Format("%s = t%d.Load((%du + %s + %uu) & ~3u);", SDst(d + k).c_str(), view, imm, dyn.c_str(), 4 * k));
      for(uint32_t k = 0; k < count; k++) if(d + k <= 105) sym[d + k] = Sym{};
      return true;
    }
    if(n.rfind("S_LOAD", 0) == 0) {
      Sym a = SymOf(base);
      const RootParam *r = a.kind == Sym::USERDATA ? ParamOf(a.a) : nullptr;
      if(r && r->root == ROOT_TABLE && soff == 125) {
        // A descriptor (or several) from the table: names table slots.
        uint32_t offset = uint32_t(imm) + 4 * (a.a - r->userData);
        for(uint32_t k = 0; k < count;) {
          uint32_t dwords = count - k >= 8 ? 8 : 4;
          uint32_t view = View({Binding::TABLE, r->slot, offset + 4 * k, uint8_t(dwords), 0xff, r->tableOffset});
          for(uint32_t w = 0; w < dwords; w++) sym[d + k + w] = Sym{Sym::DESCRIPTOR, view, w};
          k += dwords;
        }
        return true;
      }
      if(r && r->root == ROOT_DESCRIPTOR) {
        uint32_t view = View({Binding::ROOT, r->slot, 0, 4, 0xff, 0});
        for(uint32_t k = 0; k < count; k++)
          Line(Format("%s = t%u.Load((%du + %s + %uu) & ~3u);", SDst(d + k).c_str(), view, imm, dyn.c_str(), 4 * k));
        for(uint32_t k = 0; k < count; k++) if(d + k <= 105) sym[d + k] = Sym{};
        return true;
      }
      return Fail("an S_LOAD from an address this can't place");
    }
    if(n == "S_DCACHE_INV" || n == "S_GL1_INV") return true;
    return Fail(n);
  }
```

Buffers are bound as `ByteAddressBuffer`, so every read is a dword at a byte address, whatever the view's type.

---

## Part 5: Vector memory, images

Buffer loads through a descriptor: the address is the instruction's offset, the scalar offset, a VGPR offset (`offen`), and an index times the buffer's stride (`idxen`). The stride is in the descriptor; here it comes from the draw, in a constant per view (Part 9):

```cpp
  // Buffer memory through a descriptor.
  bool Mubuf(const Instruction &i) {
    const std::string &n = i.name;
    int view = BufferView(uint32_t(i.Get("SRSRC")));
    if(view < 0) return Fail(n + " through a descriptor this can't place");
    uint32_t vaddr = uint32_t(i.Get("VADDR")), vdata = uint32_t(i.Get("VDATA"));
    bool idxen = i.Get("IDXEN") != 0, offen = i.Get("OFFEN") != 0;
    uint32_t soff = uint32_t(i.Get("SOFFSET", 128));
    std::string address = Format("%uu + %s", uint32_t(i.Get("OFFSET")), Src(soff, i).c_str());
    if(offen) address += Format(" + v%u", vaddr + (idxen ? 1 : 0));
    if(idxen) address += Format(" + v%u * stride%d", vaddr, view);
    out->views[view].dimension = 0xfe;   // a buffer
    uint32_t count = 1;
    if(n.find("X4") != std::string::npos || n.find("XYZW") != std::string::npos) count = 4;
    else if(n.find("X3") != std::string::npos || n.find("XYZ") != std::string::npos) count = 3;
    else if(n.find("X2") != std::string::npos || n.find("_XY") != std::string::npos) count = 2;
    if(n.rfind("BUFFER_LOAD_DWORD", 0) == 0 || n.rfind("BUFFER_LOAD_FORMAT", 0) == 0 ||
       n.rfind("TBUFFER_LOAD_FORMAT", 0) == 0) {
      Line(Format("{ uint at = %s;", address.c_str()));
      for(uint32_t k = 0; k < count; k++) Line(Format("  if(EXEC) v%u = t%d.Load(at + %uu);", vdata + k, view, 4 * k));
      Line("}");
      return true;
    }
    if(n == "BUFFER_LOAD_UBYTE" || n == "BUFFER_LOAD_SBYTE" || n == "BUFFER_LOAD_USHORT" || n == "BUFFER_LOAD_SSHORT") {
      bool byte = n.find("BYTE") != std::string::npos, sign = n[12] == 'S';
      Line(Format("{ uint at = %s; uint w = t%d.Load(at & ~3u) >> ((at & 3u) * 8u);", address.c_str(), view));
      Line(Format("  if(EXEC) v%u = %s; }", vdata,
                  byte ? (sign ? "asuint((asint(w) << 24) >> 24)" : "w & 255u")
                       : (sign ? "asuint((asint(w) << 16) >> 16)" : "w & 65535u")));
      return true;
    }
    return Fail(n);
  }
```

Image instructions take an image descriptor (8 dwords) and, to sample, a sampler. The first screen's sampler is built from constants in the code, so its four words are known: it becomes a host **static sampler** (lab 05). The `image_sample` variants differ in their extra address VGPRs (bias, compare value, explicit level), which come first, then the coordinates:

```cpp
  bool Mimg(const Instruction &i) {
    const std::string &n = i.name;
    uint32_t vdata = uint32_t(i.Get("VDATA")), dmask = uint32_t(i.Get("DMASK")), dim = uint32_t(i.Get("DIM"));
    Sym t = SymOf(uint32_t(i.Get("SRSRC")));
    if(t.kind != Sym::DESCRIPTOR || t.b != 0) return Fail(n + " with a descriptor this can't place");
    uint32_t view = t.a;
    if(out->views[view].dwords != 8) return Fail(n + " with a 4-dword descriptor");
    out->views[view].dimension = uint8_t(dim);
    if(i.Get("A16") || i.Get("D16")) return Fail(n + " with 16-bit addresses or data");
    // the address VGPRs, in order (NSA: listed one by one)
    std::vector<uint32_t> addr;
    uint32_t first = uint32_t(i.Get("VADDR"));
    addr.push_back(first);
    // NSA ("non-sequential address"): the address VGPRs after the first are
    // listed one byte each in the dwords after the first two.
    bool nsa = i.encoding.find("NSA") != std::string::npos;
    if(nsa) {
      for(size_t w = 2; w < i.raw.size(); w++)
        for(uint32_t b = 0; b < 4; b++) addr.push_back((i.raw[w] >> (8 * b)) & 0xff);
    } else {
      for(uint32_t k = 1; k < 13; k++) addr.push_back(first + k);
    }
    static const uint32_t coords[] = {1, 2, 3, 3, 2, 3, 2, 3};
    static const char *types[] = {"Texture1D", "Texture2D", "Texture3D", "TextureCube", "Texture1DArray",
                                  "Texture2DArray", "Texture2DMS", "Texture2DMSArray"};
    (void)types;
    uint32_t nc = coords[dim & 7];
    auto a = [&](uint32_t k) {
      if(k >= addr.size()) {
        Fail(Format("%s with only %zu address registers", n.c_str(), addr.size()));
        return std::string("0.0f");
      }
      return Format("asfloat(v%u)", addr[k]);
    };
    auto vec = [&](uint32_t from, uint32_t count) {
      std::string s = count == 1 ? "" : Format("float%u(", count);
      for(uint32_t k = 0; k < count; k++) s += (k ? ", " : "") + a(from + k);
      return s + (count == 1 ? "" : ")");
    };
    std::string result;
    if(n.rfind("IMAGE_SAMPLE", 0) == 0 || n.rfind("IMAGE_GATHER4", 0) == 0) {
      Sym s = SymOf(uint32_t(i.Get("SSAMP")));
      uint32_t sampler = 0;
      Sym w[4] = {SymOf(uint32_t(i.Get("SSAMP"))), SymOf(uint32_t(i.Get("SSAMP")) + 1),
                  SymOf(uint32_t(i.Get("SSAMP")) + 2), SymOf(uint32_t(i.Get("SSAMP")) + 3)};
      if(w[0].kind == Sym::KNOWN && w[1].kind == Sym::KNOWN && w[2].kind == Sym::KNOWN && w[3].kind == Sym::KNOWN) {
        Sampler sm{{w[0].a, w[1].a, w[2].a, w[3].a}};
        std::string key = Format("%08x%08x%08x%08x", sm.words[0], sm.words[1], sm.words[2], sm.words[3]);
        auto it = samplerIndex.find(key);
        if(it == samplerIndex.end()) {
          out->samplers.push_back(sm);
          it = samplerIndex.emplace(key, uint32_t(out->samplers.size() - 1)).first;
        }
        sampler = it->second;
      } else {
        (void)s;
        return Fail(n + " with a sampler from memory");
      }
      std::string suffix = n.substr(n.rfind("IMAGE_SAMPLE", 0) == 0 ? 12 : 13);
      bool offset = suffix.find("_O") != std::string::npos && suffix.find("_O") + 2 == suffix.size();
      bool compare = suffix.find("_C") == 0;
      bool bias = suffix.find("_B") != std::string::npos, lod = suffix.find("_L") != std::string::npos &&
                                                               suffix.find("_LZ") == std::string::npos;
      bool lz = suffix.find("_LZ") != std::string::npos, grad = suffix.find("_D") != std::string::npos;
      bool clampLod = suffix.find("_CL") != std::string::npos;
      if(offset || grad || clampLod || dim == 3) return Fail(n + " (this form)");
      uint32_t k = 0;
      std::string b, c;
      if(bias) b = a(k++);
      if(compare) c = a(k++);
      std::string coord = vec(k, nc);
      k += nc;
      std::string l = lod ? a(k++) : "";
      std::string call;
      std::string tex = Format("t%u", view), smp = Format("smp%u", sampler);
      if(n.rfind("IMAGE_GATHER4", 0) == 0) {
        static const char *g[] = {"GatherRed", "GatherRed", "GatherGreen", "GatherGreen", "GatherBlue", "GatherBlue",
                                  "GatherBlue", "GatherBlue", "GatherAlpha"};
        call = Format("%s.%s(%s, %s)", tex.c_str(), g[dmask & 8 ? 8 : dmask & 4 ? 4 : dmask & 2 ? 2 : 0], smp.c_str(),
                      coord.c_str());
      } else if(compare) {
        call = Format("%s.SampleCmp%s(%sc, %s, %s).xxxx", tex.c_str(), lz ? "LevelZero" : "", smp.c_str(), coord.c_str(),
                      c.c_str());
        out->samplers[sampler].compare = true;
      } else if(lz) call = Format("%s.SampleLevel(%s, %s, 0)", tex.c_str(), smp.c_str(), coord.c_str());
      else if(lod) call = Format("%s.SampleLevel(%s, %s, %s)", tex.c_str(), smp.c_str(), coord.c_str(), l.c_str());
      else if(bias) call = Format("%s.SampleBias(%s, %s, %s)", tex.c_str(), smp.c_str(), coord.c_str(), b.c_str());
      else if(p.stage == Stage::Ps) call = Format("%s.Sample(%s, %s)", tex.c_str(), smp.c_str(), coord.c_str());
      else call = Format("%s.SampleLevel(%s, %s, 0)", tex.c_str(), smp.c_str(), coord.c_str());
      result = call;
    } else if(n == "IMAGE_LOAD" || n == "IMAGE_LOAD_MIP") {
      std::string coord = "int" + std::to_string(nc + 1) + "(";
      for(uint32_t k = 0; k < nc; k++) coord += Format("asint(v%u), ", addr[k]);
      coord += n == "IMAGE_LOAD_MIP" ? Format("asint(v%u))", addr[nc]) : "0)";
      result = Format("asfloat(asuint(t%u.Load(%s)))", view, coord.c_str());
    } else {
      return Fail(n);
    }
    Line(Format("{ float4 r = %s; uint4 u = asuint(r);", result.c_str()));
    uint32_t reg = vdata;
    for(uint32_t k = 0; k < 4; k++)
      if((dmask >> k) & 1) Line(Format("  if(EXEC) v%u = u[%u];", reg++, k));
    Line("}");
    return true;
  }
```

In a pixel shader, plain `image_sample` becomes `Sample`, which uses derivatives: DXC computes them across each 2×2 quad, as the console does in whole-quad mode.

---

## Part 6: Inputs, outputs, and the fetch routine

**Vertex inputs.** The fetch routine the vertex shader calls first (`s_swappc_b64` near the start) is generated by the console's runtime from the input layout. Its job is to fill VGPRs with attributes; the stage data (lab 01) says which: input row `r` goes to VGPRs `v` to `v+3`. So the call becomes vertex inputs, named from `ISG1`:

```cpp
  // The fetch routine the vertex shader calls first loads its attributes:
  // here they come in as vertex inputs.
  bool Fetch() {
    for(auto &in : p.vsInputs) {
      const Element *e = InputRow(in.row);
      if(!e) return Fail(Format("a vertex input in row %u, not in the signature", in.row));
      int at = int(e - c.inputs.data());
      uint32_t width = Width(e->mask), firstBit = FirstBit(e->mask);
      for(uint32_t k = 0; k < 4; k++) {
        if(!((in.mask >> k) & 1)) continue;
        uint32_t comp = k >= firstBit ? k - firstBit : 0;
        std::string v = width == 1 ? Format("i.in%d", at) : Format("i.in%d[%u]", at, std::min(comp, width - 1));
        Line(Format("v%u = asuint(%s);", in.vgpr + k, v.c_str()));
      }
    }
    return true;
  }
```

**Pixel inputs.** `v_interp_p1_f32` and `v_interp_p2_f32` compute an attribute from barycentrics in two steps; the host's rasterizer has done all that, so both become a read of the interpolated input, and `v_interp_mov_f32` (a vertex's value) the same with `nointerpolation`:

```cpp
  // The element of a signature row that holds `channel`: rows can pack
  // several elements (TEXCOORD0 in .xy, TEXCOORD1 in .zw).
  static int RowElement(const std::vector<Element> &sig, uint32_t row, uint32_t channel) {
    int any = -1;
    for(size_t k = 0; k < sig.size(); k++) {
      if(sig[k].row != row || sig[k].systemValue != 0) continue;
      if((sig[k].mask >> channel) & 1) return int(k);
      if(any < 0) any = int(k);
    }
    return any;
  }

  bool Interp(const Instruction &i) {
    uint32_t attr = uint32_t(i.Get("ATTR")), chan = uint32_t(i.Get("ATTRCHAN")), d = uint32_t(i.Get("VDST"));
    const PsInput *in = nullptr;
    for(auto &x : p.psInputs) if(x.attr == attr) in = &x;
    if(!in) return Fail(Format("v_interp of attribute %u, which no input names", attr));
    int row = RowElement(c.inputs, in->row, chan & 3);
    const Element *e = row >= 0 ? &c.inputs[row] : nullptr;
    if(!e) return Fail(Format("v_interp of row %u, not in the input signature", in->row));
    int at = -1;
    auto &iface = Interface();
    for(size_t k = 0; k < iface.size(); k++)
      if(iface[k].name == e->name && iface[k].index == e->index) at = int(k);
    if(at < 0) return Fail("a pixel input " + Semantic(*e) + " the vertex shader doesn't write");
    // channels as the hardware has them: channel n of the parameter the
    // vertex shader exported, whatever its signature declares
    Line(Format("if(EXEC) v%u = asuint(i.in%d[%u]);", d, at, chan & 3));
    return true;
  }
```

A pixel shader's inputs must match the vertex shader's outputs exactly for the host to link them, so a pixel shader is translated **with its vertex shader's container**, and declares the vertex shader's outputs as its inputs.

Three things about that interface are easy to get wrong, and the title gets all three:

- **Width.** The host links a signature by register, and packs elements into registers by their declared width and their interpolation mode. A vertex shader that declares `TEXCOORD3` as `float2` and a pixel shader that reads it `noperspective` can pack differently, and the pipeline fails to link. So every element is declared `float4` on both sides (part 7), which packs one to a register whatever the mode.
- **Channels.** The hardware moves parameters, not elements: `exp param3` writes channels x, y, z, w of parameter 3, and `v_interp` reads channel n of an attribute. A pixel shader may read a channel the vertex shader's *signature* doesn't declare but its code writes. So both sides use the hardware's channel number, not a position within the element.
- **Packed rows.** Two elements can share a row: `TEXCOORD0` in .xy and `TEXCOORD1` in .zw of row 0. A row then names two elements, and which one a channel belongs to depends on the channel: that's `RowElement`.

**Exports.** `exp pos0` is `SV_Position`; `exp param<n>` is the output the stage data names; `exp mrt<n>` is `SV_Target<n>`, after lab 01's patch has made it full 32-bit floats; a pixel whose lane is off is discarded:

```cpp
  bool Export(const Instruction &i) {
    uint32_t target = uint32_t(i.Get("TGT")), en = uint32_t(i.Get("EN"));
    bool compr = i.Get("COMPR") != 0;
    uint32_t src[4] = {uint32_t(i.Get("VSRC0")), uint32_t(i.Get("VSRC1")), uint32_t(i.Get("VSRC2")),
                       uint32_t(i.Get("VSRC3"))};
    std::string value[4];
    for(uint32_t k = 0; k < 4; k++) {
      if(compr) {
        uint32_t reg = src[k / 2];
        value[k] = Format("f16tof32(v%u >> %u)", reg, (k & 1) * 16);
      } else {
        value[k] = Format("asfloat(v%u)", src[k]);
      }
    }
    std::string to;
    if(p.stage == Stage::Ps) {
      if(target < 8) {
        to = Format("o.target%u", target);
      } else if(target == 8) {
        Line(Format("if(EXEC) o.depth = %s;", value[0].c_str()));
        return true;
      } else if(target == 9) {
        return true;
      } else {
        return Fail(Format("a pixel export to target %u", target));
      }
      Line("if(!EXEC) discard;");
      for(uint32_t k = 0; k < 4; k++)
        if((en >> (compr ? (k / 2) * 2 : k)) & 1 || compr) Line(Format("%s[%u] = %s;", to.c_str(), k, value[k].c_str()));
      targets.insert(target);
      return true;
    }
    if(target >= 12 && target <= 15) {
      if(target != 12) return true;   // clip and cull distances later
      for(uint32_t k = 0; k < 4; k++) if((en >> k) & 1) Line(Format("o.pos[%u] = %s;", k, value[k].c_str()));
      return true;
    }
    if(target >= 32 && target < 64) {
      uint32_t param = target - 32;
      const VsOutput *vo = nullptr;
      for(auto &x : p.vsOutputs) if(x.param == param) vo = &x;
      if(!vo) return true;   // nothing reads it
      for(uint32_t channel = 0; channel < 4; channel++) {
        int at = RowElement(c.outputs, vo->row, channel);
        if(at >= 0 && (en >> channel) & 1) Line(Format("o.out%d[%u] = %s;", at, channel, value[channel].c_str()));
      }
      return true;
    }
    return Fail(Format("an export to target %u", target));
  }
```

---

## Part 7: The whole program

Branches use the console's code offsets as labels. Without branches the program is straight-line HLSL. With them, it's a loop around a `switch` on a program counter, each block ending by setting the counter:

```cpp
  bool Run() {
    std::string err;
    if(!Decode(p.code, &code, &err)) return Fail(err);
    if(p.stage != Stage::Vs && p.stage != Stage::Ps) return Fail("a stage other than vertex and pixel");
    // the user-data dwords arrive in the first SGPRs
    for(auto &r : p.layout)
      for(uint32_t k = 0; k < r.sgprs && r.userData + k < 106; k++) sym[r.userData + k] = Sym{Sym::USERDATA, r.userData + k};
    // blocks: starts at branch targets and after branches
    std::set<uint32_t> leaders = {0};
    std::map<uint32_t, size_t> byWord;
    for(size_t k = 0; k < code.size(); k++) byWord[code[k].at] = k;
    for(auto &i : code) {
      if(i.encoding == "ENC_SOPP" && i.name.find("BRANCH") != std::string::npos) {
        int32_t simm = int16_t(i.Get("SIMM16"));
        leaders.insert(uint32_t(int32_t(i.at + 1) + simm));
        leaders.insert(i.at + 1);
      }
    }
    bool flow = leaders.size() > 1;
    if(flow) {
      Line("uint pc = 0u;");
      Line("[loop] while(pc != 0xffffffffu) {");
      Line("switch(pc) {");
    }
    bool open = false;
    for(size_t k = 0; k < code.size(); k++) {
      const Instruction &i = code[k];
      if(flow && leaders.count(i.at)) {
        if(open) Line(Format("pc = %uu; break;", i.at));
        Line(Format("case %uu:", i.at));
        open = true;
      }
      if(!Instr(i, flow)) return false;
      Track(i);
    }
    if(flow) {
      if(open) Line("pc = 0xffffffffu; break;");
      Line("default: pc = 0xffffffffu; break;");
      Line("}");
      Line("}");
    }
    return error.empty();
  }

  bool Instr(const Instruction &i, bool flow) {
    const std::string &n = i.name;
    const std::string &e = i.encoding;
    if(e == "ENC_SOPP") {
      if(n == "S_ENDPGM") {
        Line(flow ? "pc = 0xffffffffu; break;" : "return;");
        return true;
      }
      if(n.find("BRANCH") != std::string::npos) {
        uint32_t target = uint32_t(int32_t(i.at + 1) + int16_t(i.Get("SIMM16")));
        std::string cond;
        if(n == "S_BRANCH") cond = "true";
        else if(n == "S_CBRANCH_SCC0") cond = "scc == 0u";
        else if(n == "S_CBRANCH_SCC1") cond = "scc != 0u";
        else if(n == "S_CBRANCH_VCCZ") cond = "!WaveActiveAnyTrue(OWN(vcc_lo, vcc_hi))";
        else if(n == "S_CBRANCH_VCCNZ") cond = "WaveActiveAnyTrue(OWN(vcc_lo, vcc_hi))";
        else if(n == "S_CBRANCH_EXECZ") cond = "!WaveActiveAnyTrue(EXEC)";
        else if(n == "S_CBRANCH_EXECNZ") cond = "WaveActiveAnyTrue(EXEC)";
        else return Fail(n);
        Line(Format("pc = (%s) ? %uu : %uu; break;", cond.c_str(), target, i.at + 1));
        return true;
      }
      static const std::set<std::string> ignore = {
          "S_NOP", "S_WAITCNT", "S_INST_PREFETCH", "S_SETPRIO", "S_SLEEP", "S_CLAUSE", "S_CODE_END",
          "S_TTRACEDATA", "S_ROUND_MODE", "S_DENORM_MODE", "S_WAITCNT_DEPCTR", "S_SENDMSG", "S_ICACHE_INV"};
      if(ignore.count(n)) return true;
      return Fail(n);
    }
    if(e.find("SOPC") != std::string::npos || n.rfind("S_CMPK_", 0) == 0) return Compare32(i);
    if(n == "S_SWAPPC_B64" && i.at <= 8 && p.stage == Stage::Vs) return Fetch();
    if(n == "S_WAITCNT_VSCNT" || n == "S_WAITCNT_VMCNT" || n == "S_WAITCNT_EXPCNT" || n == "S_WAITCNT_LGKMCNT")
      return true;
    if(e.find("SOP") != std::string::npos) return Salu(i);
    if(e == "ENC_SMEM") return Smem(i);
    if(e.find("VOP") != std::string::npos) return Valu(i);
    if(e == "ENC_VINTRP") return Interp(i);
    if(e == "ENC_EXP") return Export(i);
    if(e == "ENC_MUBUF" || e == "ENC_MTBUF") return Mubuf(i);
    if(e.find("MIMG") != std::string::npos) return Mimg(i);
    return Fail(n + " (" + e + ")");
  }
```

A loop around a `switch` handles any branching the compiler did, including loops and branches into the middle of a structure, at some cost in speed: DXC can't see the structure. That's fine for now; the start-up screen has one forward branch.

Assembly declares everything: helpers, the user-data constants, the views and samplers, the input and output structs, the registers with their starting values (user data in the first SGPRs; vertex id and instance id; a pixel's position and facing in the VGPRs `SPI_PS_INPUT_ADDR` says), then the body:

```cpp
  std::string Assemble() {
    std::string h;
    h += "#define OWN(lo, hi) (((lo) | (hi)) != 0u)\n";
    h += "#define EXEC OWN(exec_lo, exec_hi)\n";
    h += R"(float mul_legacy(float a, float b) { return (a == 0.0f || b == 0.0f) ? 0.0f : a * b; }
float med3(float a, float b, float c) { return max(min(a, b), min(max(a, b), c)); }
uint cvt_u32(float f) { return isnan(f) ? 0u : f >= 4294967295.0f ? 0xffffffffu : f <= 0.0f ? 0u : uint(f); }
int cvt_i32(float f) { return isnan(f) ? 0 : f >= 2147483647.0f ? 2147483647 : f <= -2147483648.0f ? (-2147483647 - 1) : int(f); }
uint mul_hi_u32(uint a, uint b) { return uint((uint64_t(a) * b) >> 32); }
uint mul_hi_i32(int a, int b) { return uint(uint64_t(int64_t(a) * b) >> 32); }
uint bfe_u32(uint v, uint o, uint w) { o &= 31u; w &= 31u; return w == 0u ? 0u : (v >> o) & ((1u << w) - 1u); }
int bfe_i32(int v, uint o, uint w) { o &= 31u; w &= 31u; return w == 0u ? 0 : (v << (32u - w - o)) >> (32u - w); }
uint bfm(uint w, uint o) { w &= 31u; o &= 31u; return ((1u << w) - 1u) << o; }
uint alignbit(uint a, uint b, uint s) { return uint(((uint64_t(a) << 32) | b) >> (s & 31u)); }
uint pknorm_i16(float f) { return uint(int(round(clamp(f, -1.0f, 1.0f) * 32767.0f))) & 65535u; }
uint pknorm_u16(float f) { return uint(round(saturate(f) * 65535.0f)); }
bool cmp_class(float f, uint m) {
  uint u = asuint(f); bool neg = (u >> 31) != 0u; uint e = (u >> 23) & 255u, man = u & 0x7fffffu;
  uint c = e == 255u ? (man == 0u ? (neg ? 4u : 512u) : ((man >> 22) != 0u ? 2u : 1u))
         : e == 0u ? (man == 0u ? (neg ? 32u : 64u) : (neg ? 16u : 128u)) : (neg ? 8u : 256u);
  return (m & c) != 0u;
}
)";
    uint32_t userDwords = 0;
    for(auto &r : p.layout) userDwords = std::max(userDwords, uint32_t(r.userData) + std::max(r.sgprs, 1u));
    out->userDwords = userDwords;
    uint32_t viewCount = uint32_t(out->views.size());
    h += Format("cbuffer User : register(b0) { uint4 user[%u]; uint4 strides[%u]; };\n", std::max(1u, (userDwords + 3) / 4),
                std::max(1u, (viewCount + 3) / 4));
    for(uint32_t k = 0; k < viewCount; k++) {
      const Binding &b = out->views[k];
      if(b.dwords == 8 && b.dimension <= 7) {
        static const char *types[] = {"Texture1D", "Texture2D", "Texture3D", "TextureCube", "Texture1DArray",
                                      "Texture2DArray", "Texture2DMS<float4>", "Texture2DMSArray<float4>"};
        h += Format("%s t%u : register(t%u);\n", types[b.dimension], k, k);
      } else {
        h += Format("ByteAddressBuffer t%u : register(t%u);\n", k, k);
      }
      h += Format("#define stride%u strides[%u][%u]\n", k, k / 4, k % 4);
    }
    for(uint32_t k = 0; k < out->samplers.size(); k++)
      h += Format("%s smp%u : register(s%u);\n", out->samplers[k].compare ? "SamplerComparisonState" : "SamplerState", k, k);
    if(p.stage == Stage::Vs) {
      h += "struct In {\n";
      for(size_t k = 0; k < c.inputs.size(); k++) {
        const Element &e = c.inputs[k];
        if(e.systemValue) continue;
        h += Format("  %s in%zu : %s;\n", Type(e, Width(e.mask)).c_str(), k, Semantic(e).c_str());
      }
      h += "  uint vertex : SV_VertexID;\n  uint instance : SV_InstanceID;\n};\n";
      h += "struct Out {\n  float4 pos : SV_Position;\n";
      for(size_t k = 0; k < c.outputs.size(); k++) {
        const Element &e = c.outputs[k];
        if(e.systemValue) continue;
        h += Format("  %s out%zu : %s;\n", Type(e, 4).c_str(), k, Semantic(e).c_str());
      }
      h += "};\nvoid main(In i, out Out o) {\n  o = (Out)0;\n";
    } else {
      auto &iface = Interface();
      h += "struct In {\n  float4 pos : SV_Position;\n";
      for(size_t k = 0; k < iface.size(); k++) {
        const Element &e = iface[k];
        if(e.systemValue) continue;
        const char *mode = "";
        for(auto &x : p.psInputs) {
          const Element *pe = InputRow(x.row);
          if(pe && pe->name == e.name && pe->index == e.index) mode = (x.flags & 1) ? "nointerpolation " : (x.flags & 2) ? "noperspective " : "";
        }
        if(e.componentType != 3) mode = "nointerpolation ";
        h += Format("  %s%s in%zu : %s;\n", mode, Type(e, 4).c_str(), k, Semantic(e).c_str());
      }
      h += "  bool front : SV_IsFrontFace;\n};\nstruct Out {\n";
      for(uint32_t t : targets) h += Format("  float4 target%u : SV_Target%u;\n", t, t);
      if(body.find("o.depth") != std::string::npos) h += "  float depth : SV_Depth;\n";
      if(targets.empty() && body.find("o.depth") == std::string::npos) h += "  float4 target0 : SV_Target0;\n";
      h += "};\nvoid main(In i, out Out o) {\n  o = (Out)0;\n";
    }
    // registers
    h += "  uint scc = 0u, m0 = 0u, vcc_lo = 0u, vcc_hi = 0u, exec_lo = ~0u, exec_hi = ~0u, null_sink = 0u;\n";
    for(uint32_t s = 0; s < 106; s++)
      h += Format("  uint s%u = %s;\n", s, s < userDwords ? Format("user[%u][%u]", s / 4, s % 4).c_str() : "0u");
    std::string vInit[256];
    if(p.stage == Stage::Vs) {
      vInit[0] = "i.vertex";
      vInit[1] = vInit[2] = vInit[3] = "i.instance";
    } else {
      // system values in VGPRs, in SPI_PS_INPUT_ADDR order
      static const uint32_t sizes[] = {2, 2, 2, 3, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1};
      uint32_t v = 0;
      for(uint32_t bit = 0; bit < 16; bit++) {
        if(!((p.psInputAddr >> bit) & 1)) continue;
        for(uint32_t k = 0; k < sizes[bit]; k++, v++) {
          if(v >= 256) break;
          if(bit >= 8 && bit <= 11) vInit[v] = Format("asuint(i.pos[%u])", bit - 8);
          else if(bit == 12) vInit[v] = "(i.front ? 0x3f800000u : 0xbf800000u)";
          else vInit[v] = "0u";
        }
      }
    }
    for(uint32_t v = 0; v < 256; v++)
      h += Format("  uint v%u = %s;\n", v, vInit[v].empty() ? "0u" : vInit[v].c_str());
    h += body;
    h += "}\n";
    return h;
  }
```

> **Names clash.** SGPR `s0` and sampler `s0` can't both be called `s0`: samplers are `smp0`, `smp1`, ... And Windows headers define `CONST`, `min` and `max` as macros: `#define NOMINMAX` before `<Windows.h>`, and pick other names than `CONST`.

---

## Part 8: DXC

DXC comes with the Windows SDK: `dxcompiler.dll`, and `dxil.dll`, which signs what it makes (an unsigned shader is refused by D3D12). Load it at run time, from next to Wolfhound or from the SDK:

```cpp
// DXC, from the Windows SDK or next to us.
IDxcCompiler3 *Compiler() {
  static IDxcCompiler3 *compiler = [] {
    HMODULE dll = LoadLibraryW(L"dxcompiler.dll");
    if(!dll) {
      dll = LoadLibraryExW(L"C:\\Program Files (x86)\\Windows Kits\\10\\bin\\10.0.26100.0\\x64\\dxcompiler.dll", nullptr,
                           LOAD_WITH_ALTERED_SEARCH_PATH);
    }
    if(!dll) {
      fprintf(stderr, "[shader] no dxcompiler.dll\n");
      return (IDxcCompiler3 *)nullptr;
    }
    auto create = (DxcCreateInstanceProc)GetProcAddress(dll, "DxcCreateInstance");
    IDxcCompiler3 *c = nullptr;
    if(!create || FAILED(create(CLSID_DxcCompiler, IID_PPV_ARGS(&c)))) return (IDxcCompiler3 *)nullptr;
    return c;
  }();
  return compiler;
}

bool Compile(const std::string &hlsl, Stage stage, std::vector<uint8_t> *dxil, std::string *error) {
  IDxcCompiler3 *compiler = Compiler();
  if(!compiler) {
    *error = "no DXC";
    return false;
  }
  DxcBuffer source{hlsl.data(), hlsl.size(), DXC_CP_UTF8};
  const wchar_t *args[] = {L"-E", L"main", L"-T", stage == Stage::Vs ? L"vs_6_0" : stage == Stage::Gs ? L"gs_6_0" : L"ps_6_0", L"-Gis", L"-HV", L"2021",
                           L"-O3"};
  IDxcResult *result = nullptr;
  if(FAILED(compiler->Compile(&source, args, _countof(args), nullptr, IID_PPV_ARGS(&result)))) {
    *error = "DXC failed to run";
    return false;
  }
  HRESULT status = E_FAIL;
  result->GetStatus(&status);
  if(FAILED(status)) {
    IDxcBlobUtf8 *errors = nullptr;
    result->GetOutput(DXC_OUT_ERRORS, IID_PPV_ARGS(&errors), nullptr);
    *error = errors && errors->GetStringLength() ? std::string(errors->GetStringPointer(), errors->GetStringLength())
                                                 : "DXC failed";
    if(errors) errors->Release();
    result->Release();
    return false;
  }
  IDxcBlob *object = nullptr;
  result->GetOutput(DXC_OUT_OBJECT, IID_PPV_ARGS(&object), nullptr);
  dxil->assign((const uint8_t *)object->GetBufferPointer(),
               (const uint8_t *)object->GetBufferPointer() + object->GetBufferSize());
  object->Release();
  result->Release();
  return true;
}
```

`-Gis` asks for strict IEEE floating point, so DXC doesn't reorder the program's arithmetic. Copy both DLLs next to Wolfhound after each build, in `Wolfhound.vcxproj`'s shared `ItemDefinitionGroup`:

```xml
    <PostBuildEvent>
      <Command>copy /Y "$(WindowsSdkDir)bin\$(TargetPlatformVersion)\x64\dxcompiler.dll" "$(OutDir)" &gt;nul
copy /Y "$(WindowsSdkDir)bin\$(TargetPlatformVersion)\x64\dxil.dll" "$(OutDir)" &gt;nul</Command>
    </PostBuildEvent>
```

And the entry point:

```cpp
bool Translate(const Container &container, const Program &program, const Container *vertex, Translated *out) {
  out->stage = program.stage;
  out->layout = program.layout;
  Emitter e{container, program, vertex, out};
  bool ok = e.Run();
  out->hlsl = e.Assemble();
  if(!ok) {
    out->error = e.error;
    return false;
  }
  if(!Compile(out->hlsl, program.stage, &out->dxil, &out->error)) return false;
  return true;
}
```

Add `src\Gpu\Translate.cpp` to both projects.

---

## Part 9: User data and strides

The translated program reads its user data from a constant buffer, `b0`: `uint4 user[]`, then `uint4 strides[]`, one stride per view. `s0` up to the last user-data dword start from `user[]`. Lab 05 fills it from the list's root arguments, by the root layout.

---

## Part 10: A tool to try it

`tools/shtest` builds `Shader.cpp` and `Translate.cpp` alone (a CMake project, like `isahist`) and translates containers outside the title, writing the HLSL:

```
shtest <spec folder> <vertex.dxbc> [pixel.dxbc] [out folder]
```

On the first screen's five pairs (lab 03's `sh/startup/*.dxbc`):

```
vertex stage 4: ok, 1 views, 0 samplers, 10 user dwords, 3000 bytes of DXIL
  view: root slot 0 offset 0 dwords 4 dimension 254
pixel stage 5: ok, 0 views, 0 samplers, 10 user dwords, 3244 bytes of DXIL
...
vertex stage 4: ok, 2 views, 0 samplers, 9 user dwords, 5764 bytes of DXIL
pixel stage 5: ok, 1 views, 1 samplers, 9 user dwords, 4412 bytes of DXIL
  view: table slot 0 offset 32 dwords 8 dimension 1
  sampler 00000400 00c00000 18f00000 00000000
```

All ten translate. A pixel shader's HLSL reads much like its listing:

```hlsl
  { float4 r = t0.Sample(smp0, float2(asfloat(v2), asfloat(v3))); uint4 u = asuint(r);
    if(EXEC) v11 = u[0];
    ...
  { uint ua = v11; ... float fa = asfloat(v11); ... float fb = asfloat(v6); ... if(EXEC) v2 = asuint(mul_legacy(fa, fb)); }
  ...
  if(!EXEC) discard;
  o.target0[0] = asfloat(v2);
```

---

## Part 11: Tests

```cpp
// Shader lab 04: the translator.
TEST_CLASS(LabSh04Translator) {
 public:
  TEST_CLASS_INITIALIZE(Load) { Assert::IsTrue(ShaderLab::Specs()); }

  TEST_METHOD(TranslatesAndCompiles) {
    std::vector<uint8_t> bytes = ShaderLab::Container(ShaderLab::Code());
    Shader::Container c;
    std::string error;
    Assert::IsTrue(Shader::Parse(bytes.data(), bytes.size(), &c, &error));
    Shader::Translated t;
    bool ok = Shader::Translate(c, c.programs[0], nullptr, &t);
    Assert::IsTrue(ok, std::wstring(t.error.begin(), t.error.end()).c_str());
    Assert::IsTrue(t.dxil.size() > 0);
    Assert::AreEqual(9u, t.userDwords);
    Assert::IsTrue(t.hlsl.find("o.pos[3] = asfloat(v7);") != std::string::npos);
    Assert::IsTrue(t.hlsl.find("uint s8 = user[2][0];") != std::string::npos);
  }

  TEST_METHOD(NamesWhatItCantDo) {
    std::vector<uint32_t> code = {0xbe802004, 0xbf810000};   // s_setpc_b64 s[4:5], then the end
    std::vector<uint8_t> bytes = ShaderLab::Container(code);
    Shader::Container c;
    std::string error;
    Assert::IsTrue(Shader::Parse(bytes.data(), bytes.size(), &c, &error));
    Shader::Translated t;
    Assert::IsFalse(Shader::Translate(c, c.programs[0], nullptr, &t));
    Assert::IsTrue(t.error.find("S_SETPC_B64") != std::string::npos);
  }
};
```

---

## Exercises

**4.1** `s_cbranch_execz` is translated with `WaveActiveAnyTrue`, not with this thread's own EXEC. What would go wrong if each thread branched on its own bit?

**4.2** The pixel shader `7a4b` saves EXEC, sets whole-quad mode, and restores EXEC after sampling. In the translation, EXEC is always all ones there. Why is that still right?

**4.3** Why can't the translator load descriptors as data, the way the console program does?

---

## Done when

- [ ] the translator turns the first screen's ten programs into HLSL that DXC compiles;
- [ ] an instruction it doesn't know fails the program with that instruction's name;
- [ ] `shtest` writes the HLSL for a pair of containers;
- [ ] the `LabSh04` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 4.1</summary>

The scalar code skipped by the branch would run in some threads and not in others. Scalar registers are per wave on the console, and the code after the branch can depend on what the skipped block computed into them; threads that took different paths would then disagree on values the program assumes are shared. Asking the wave keeps every thread on the console's path. (It also keeps the host wave's threads together, which helps derivatives.)
</details>

<details>
<summary>Exercise 4.2</summary>

On the console, whole-quad mode switches on the **helper** lanes, pixels outside the triangle that compute only so their neighbours can take derivatives; restoring EXEC switches them off again before anything is written. On the host, helper pixels are the rasterizer's business: they always run, never write, and DXC's `Sample` takes derivatives with them. So the translation can leave EXEC alone, and get the same result.
</details>

<details>
<summary>Exercise 4.3</summary>

Because a descriptor heap's slot holds a Wolfhound record (an index into our list of views), not the GPU's descriptor bits; the host GPU's descriptors are opaque and live in host heaps. And even with real bits, D3D12 has no way to use a descriptor read from memory: a shader can only use views the host bound. So the program's loads are read for **where** they load from, and the host binds views made from what's there.
</details>
