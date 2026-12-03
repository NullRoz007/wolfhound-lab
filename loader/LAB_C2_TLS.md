# Lab: point the title at its own thread-local storage (C2)

**Goal:** when title code reads its thread-local variables, it gets the TLS block Windows made for `wolfhound_tls.dll`, not Wolfhound.exe's.

**Time:** about 2–3 hours.

**You'll touch:** `PEMapper.cpp` and `PEMapper.h`, plus a small self-test.

**Before you start:**
- C1 is fixed: `LoadLibraryA(wolfhound_tls.dll)` succeeds, and `PrepareTLS` reads `tlsIndex` without crashing.
- You can open the Disassembly window in Visual Studio (Debug → Windows → Disassembly, while stopped at a breakpoint).

When you're done:
- every TLS read in the title's code is redirected;
- a self-test proves the redirect returns the right address on your machine;
- `PrepareTLS` prints how many reads it patched.

---

## Part 0: Background

### How a thread finds its TLS

Every thread has a **TEB** (Thread Environment Block). On x64 the `gs` segment register points at it. At offset `0x58` the TEB holds `ThreadLocalStoragePointer`, which is an array of pointers with one entry per module that has static TLS:

```
gs:[0x58] ──► ThreadLocalStoragePointer
              ┌──────────────┐
   index 0 ──►│ block ptr    │──► Wolfhound.exe's thread_local variables
   index 1 ──►│ block ptr    │──► some DLL's
   index N ──►│ block ptr    │──► wolfhound_tls.dll's  ◄── the title's data should live here
              └──────────────┘
```

A module learns its index from a variable the loader fills in, `_tls_index`; the TLS directory's `AddressOfIndex` points at it. So the "normal" code for reading a `thread_local int x` is:

```asm
mov   ecx, dword ptr [_tls_index]   ; which slot is mine?
mov   rax, qword ptr gs:[58h]       ; the array
mov   rax, qword ptr [rax+rcx*8]    ; my block
mov   eax, dword ptr [rax+x_offset] ; the variable
```

### Why setting `_tls_index` isn't enough

An **exe** always gets index 0. MSVC has a switch, `/GA` ("optimise for Windows application"), that uses this fact: it drops the `_tls_index` read and loads slot 0 directly.

```asm
mov   rax, qword ptr gs:[58h]       ; the array
mov   rax, qword ptr [rax]          ; slot 0, hard-coded
mov   eax, dword ptr [rax+x_offset]
```

The title is an exe, so its code looks like the second listing. Your current `PrepareTLS` writes `tlsIndex` into the title's `_tls_index`, but nothing in that code reads it. Every title TLS read therefore lands in **Wolfhound.exe's** block (slot 0). At best that's the wrong data; more likely it's a block far too small, so the title reads past its end and corrupts or crashes.

> **Exercise 0.1:** see it yourself.
>
> 1. Add a `thread_local int g_probe = 42;` to `Wolfhound.cpp` and read it from `main`.
> 2. Put a breakpoint on the read and look at the Disassembly window. Do you see a `_tls_index` load?
> 3. Add `/GA` (Project → Properties → C/C++ → Command Line → Additional Options), rebuild and look again.
> 4. Write down the bytes of the `mov rax, gs:[58h]` line. Turn on "Show code bytes" in the Disassembly window's right-click menu.
>
> Remove the probe afterwards, because Part 6 explains why Wolfhound.exe's own TLS matters.

### The fix in one sentence

Find every `mov r64, gs:[58h]` in the title's code and replace it with something that loads `&array[tlsIndex]` instead of `array`. The `[rax]` that follows then reads slot `tlsIndex` without being changed.

---

## Part 1: Recognise the instruction

You'll be searching raw bytes, so you need to know exactly what the instruction looks like. `mov rax, qword ptr gs:[58h]` is 9 bytes:

```
65  48  8B  04  25  58 00 00 00
│   │   │   │   │   └──────────── disp32 = 0x58
│   │   │   │   └──────────────── SIB: no base, no index → "absolute disp32"
│   │   │   └──────────────────── ModRM: mod=00, reg=dest, rm=100 (→ SIB follows)
│   │   └──────────────────────── opcode: MOV r64, r/m64
│   └──────────────────────────── REX.W (64-bit operand). 0x4C = REX.W + REX.R (dest is r8–r15)
└──────────────────────────────── gs segment prefix
```

The destination register is in the ModRM byte's `reg` field (bits 3–5), plus one extra bit from REX.R:

```cpp
int reg = ((modrm >> 3) & 7) | ((rex & 0x04) ? 8 : 0);   // 0=rax, 1=rcx, ... 8=r8, ... 15=r15
```

The ModRM test is `(modrm & 0xC7) == 0x04`, because the mask keeps `mod` (bits 6–7) and `rm` (bits 0–2) and ignores `reg`.

> **Exercise 1.1:** count them.
>
> Write `CountTlsLoads(uint8_t *code, size_t len)`. It scans for that pattern (prefix `65`; REX `48` or `4C`; `8B`; ModRM with `& 0xC7 == 0x04`; then `25 58 00 00 00`) and returns the count.
>
> Call it on each section of the **mapped** image that has `IMAGE_SCN_MEM_EXECUTE`, after `MapImage`, and print the total. Expect thousands to tens of thousands for a large game.
>
> **Checkpoint:** a non-zero count confirms that the title reads slot 0 directly. If you get 0, stop. Either your pattern is wrong, or this title reads `_tls_index` and doesn't need this lab.

**A warning about byte matching.** This is a pattern search, not a disassembly. The same 9 bytes could in theory turn up inside another instruction or inside data placed in `.text`, such as jump tables or constants. Nine specific bytes with a `gs` prefix are very unlikely by chance, but "unlikely" isn't "never". Exercise 5.2 shows how to spot-check your hits.

---

## Part 2: Design the replacement

You have 9 bytes to work with. The new code must:

1. leave `&array[tlsIndex]` in **the same register** the original wrote;
2. change **no other register**;
3. leave **the flags** unchanged (`mov` doesn't touch them, and the code after it may rely on that);
4. fit in 9 bytes.

That's too much to do inline, so call a small helper, a **thunk**:

```
original (9 bytes):  mov r, gs:[58h]
patched  (9 bytes):  call thunk_for_r      ; E8 rel32   (5 bytes)
                     nop                   ; 0F 1F 40 00 (4 bytes, one instruction)

thunk_for_r:         mov r, gs:[58h]
                     lea r, [r + tlsIndex*8]
                     ret
```

Questions to answer before you write code (the answers are at the end):

- **Q1.** Why one thunk **per register** (16 of them), instead of one thunk that returns in `rax`?
- **Q2.** Why `lea` and not `add`?
- **Q3.** `call` pushes a return address below `rsp`. Why can't that overwrite anything the function was keeping there?
- **Q4.** `E8 rel32` can only reach ±2 GB. What does that mean for where you allocate the thunks?
- **Q5.** Why is the padding one 4-byte `nop` rather than four 1-byte `nop`s?

---

## Part 3: Generate the thunks

Every thunk is the original load, re-encoded for register `r`, followed by a `lea` and a `ret`.

The `lea r, [r + disp32]` is encoded as:
- REX.W, plus REX.R (r is r8–r15, as the destination) and REX.B (r is r8–r15, as the base);
- `8D`;
- ModRM with `mod=10` (disp32 follows) and `reg = rm = r & 7`.

There's one irregular case. When `r & 7 == 4` (rsp or r12), `rm=100` means "a SIB byte follows", so emit SIB `0x24`, which means "base = that register, no index".

Add to `PEMapper.cpp`:

```cpp
// One page within ±1 GB of `around`, so a `call rel32` from anywhere in the
// image can reach it. Windows hands out memory in 64 KB steps.
// (Not `near`: windows.h defines `near` as a macro.)
static uint8_t *AllocNear(void *around, size_t size) {
  const uintptr_t step = 0x10000;
  uintptr_t below = reinterpret_cast<uintptr_t>(around);
  uintptr_t above = (below + size + step - 1) & ~(step - 1);
  for (uintptr_t k = 1; k < (1u << 14); k++) {
    if (void *p = VirtualAlloc(reinterpret_cast<void *>(below - k * step), 4096,
                               MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE))
      return static_cast<uint8_t *>(p);
    if (void *p = VirtualAlloc(reinterpret_cast<void *>(above + k * step), 4096,
                               MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE))
      return static_cast<uint8_t *>(p);
  }
  return nullptr;
}

// 16 thunks, 32 bytes apart, one per register r:
//   mov r, gs:[58h] ; lea r, [r + index*8] ; ret
static uint8_t *MakeTlsThunks(uint8_t *page, DWORD index) {
  for (uint8_t reg = 0; reg < 16; reg++) {
    uint8_t high = reg >> 3, low = reg & 7;
    uint8_t *p = page + reg * 32;

    // mov r, gs:[58h]
    *p++ = 0x65;
    *p++ = 0x48 | (high << 2);          // REX.W, REX.R
    *p++ = 0x8B;
    *p++ = (low << 3) | 0x04;           // mod=00 reg=r rm=100 (SIB)
    *p++ = 0x25;                        // SIB: absolute disp32
    *p++ = 0x58; *p++ = 0; *p++ = 0; *p++ = 0;

    // lea r, [r + disp32]
    *p++ = 0x48 | (high << 2) | high;   // REX.W, REX.R, REX.B
    *p++ = 0x8D;
    *p++ = 0x80 | (low << 3) | low;     // mod=10 reg=r rm=r
    if (low == 4) *p++ = 0x24;          // rsp/r12 as base need a SIB byte
    DWORD disp = index * 8;
    memcpy(p, &disp, 4); p += 4;

    *p = 0xC3;                          // ret
  }
  DWORD old;
  VirtualProtect(page, 4096, PAGE_EXECUTE_READ, &old);
  return page;
}
```

> **Exercise 3.1:** check one thunk by eye. Call `MakeTlsThunks` on a scratch page with index 3, then look at `page + 8 * 32` (the r8 thunk) in the Memory window. Use the encoding notes above to decode it by hand. You should get `mov r8, gs:[58h]`, then `lea r8, [r8+18h]`, then `ret`.

---

## Part 4: Patch the loads

This uses the matcher from Exercise 1.1, but now it writes as well as counts:

```cpp
// Rewrites each `mov r64, gs:[58h]` in [code, code+len) as `call thunk[r]; nop4`.
// `thunks` must be within ±2 GB of `code`. Returns how many it patched.
static size_t PatchTlsLoads(uint8_t *code, size_t len, uint8_t *thunks) {
  static const uint8_t tail[] = {0x25, 0x58, 0x00, 0x00, 0x00};
  static const uint8_t nop4[] = {0x0F, 0x1F, 0x40, 0x00};
  size_t patched = 0;

  for (size_t i = 0; i + 9 <= len; ) {
    uint8_t *c = code + i;
    uint8_t rex = c[1], modrm = c[3];
    int reg = ((modrm >> 3) & 7) | ((rex & 0x04) ? 8 : 0);

    bool match = c[0] == 0x65 && (rex == 0x48 || rex == 0x4C) && c[2] == 0x8B &&
                 (modrm & 0xC7) == 0x04 && memcmp(c + 4, tail, 5) == 0 &&
                 reg != 4;                         // never rsp

    if (!match) { i++; continue; }

    int32_t rel = static_cast<int32_t>((thunks + reg * 32) - (c + 5));   // relative to the next instruction
    c[0] = 0xE8;
    memcpy(c + 1, &rel, 4);
    memcpy(c + 5, nop4, 4);
    patched++;
    i += 9;
  }
  return patched;
}
```

Now wire it into the end of `PrepareTLS`, replacing `*originalIndexAddress = tlsIndex;`:

```cpp
  // Redirect the title's slot-0 loads to slot tlsIndex.
  uint8_t *code = static_cast<uint8_t *>(mappedBase);
  size_t patched = 0;
  if (tlsIndex != 0) {
    uint8_t *thunks = MakeTlsThunks(AllocNear(code, image.sizeOfImage), tlsIndex);
    for (const auto &section : image.sections)
      if (section.Characteristics & IMAGE_SCN_MEM_EXECUTE)
        patched += PatchTlsLoads(code + section.VirtualAddress, section.Misc.VirtualSize, thunks);
    FlushInstructionCache(GetCurrentProcess(), code, image.sizeOfImage);
  }
  printf("TLS: slot %lu, %zu loads patched\n", tlsIndex, patched);

  // 0, not tlsIndex: see Part 5.
  *originalIndexAddress = 0;
```

The image is still `PAGE_READWRITE` at this point because `Protect()` hasn't run, so you can write `.text` without a `VirtualProtect`. Keep that order: `PrepareTLS` before `Protect`.

---

## Part 5: Why `_tls_index` must become 0

Some code in the title still reads `_tls_index`, mostly CRT code that wasn't built with `/GA`:

```asm
mov   ecx, [_tls_index]
mov   rax, gs:[58h]          ; ← this instruction matched the pattern and was patched
mov   rax, [rax+rcx*8]
```

After patching, `rax` already points at `&array[tlsIndex]`. If `_tls_index` also held `tlsIndex`, the next line would add it a second time and read `array[2 * tlsIndex]`. Setting it to 0 makes both kinds of code agree:

| Code style | Before the patch | After the patch, `_tls_index = 0` |
|---|---|---|
| `/GA`, slot 0 hard-coded | `array[0]` ✗ | `array[tlsIndex]` ✓ |
| reads `_tls_index` | `array[_tls_index]` | `array[tlsIndex + 0]` ✓ |

> **Exercise 5.1:** in the table, what would the second row read if you left `_tls_index = tlsIndex`? Why is this bug nasty to find? (Hint: what's usually in that slot?)

> **Exercise 5.2:** spot-check the patch.
>
> 1. Before patching, record the address of the first, the 100th and the last match.
> 2. After patching, open each address in the Disassembly window. It should read `call <address in the thunk page>` followed by `nop dword ptr [rax]`.
> 3. Scroll up a few instructions to make sure it's in the middle of ordinary code, and that the instruction just before it ends exactly where the `call` begins.
>
> If the window shows nonsense around a hit, the hit was data, and you've found a false positive. Tell me if that happens.

---

## Part 6: Self-test without the game

Don't wait for the title to show you whether the thunks are correct. Instead, build three tiny functions by hand, patch them with the code you just wrote, call them, and compare the results against the TEB directly.

```cpp
#include <intrin.h>

// Each function loads gs:[58h] into one register and returns that register.
// Patched, it should return &array[index] instead of array.
void TlsPatchSelfTest() {
  static const uint8_t viaRax[] = {
      0x65, 0x48, 0x8B, 0x04, 0x25, 0x58, 0, 0, 0,   // mov rax, gs:[58h]
      0xC3};                                          // ret
  static const uint8_t viaR8[] = {
      0x65, 0x4C, 0x8B, 0x04, 0x25, 0x58, 0, 0, 0,   // mov r8, gs:[58h]
      0x4C, 0x89, 0xC0,                               // mov rax, r8
      0xC3};
  static const uint8_t viaR12[] = {
      0x41, 0x54,                                     // push r12 (callee-saved)
      0x65, 0x4C, 0x8B, 0x24, 0x25, 0x58, 0, 0, 0,   // mov r12, gs:[58h]
      0x4C, 0x89, 0xE0,                               // mov rax, r12
      0x41, 0x5C,                                     // pop r12
      0xC3};

  auto *code = static_cast<uint8_t *>(VirtualAlloc(nullptr, 4096, MEM_COMMIT | MEM_RESERVE,
                                                   PAGE_EXECUTE_READWRITE));
  memcpy(code + 0, viaRax, sizeof(viaRax));
  memcpy(code + 64, viaR8, sizeof(viaR8));
  memcpy(code + 128, viaR12, sizeof(viaR12));

  const DWORD index = 3;
  uint8_t *thunks = MakeTlsThunks(AllocNear(code, 4096), index);
  size_t patched = PatchTlsLoads(code, 4096, thunks);
  FlushInstructionCache(GetCurrentProcess(), code, 4096);

  auto array = reinterpret_cast<uint8_t *>(__readgsqword(0x58));
  auto expected = array + index * 8;
  using Fn = uint8_t *(*)();
  printf("self-test: %zu patched (expect 3); rax %s, r8 %s, r12 %s\n", patched,
         reinterpret_cast<Fn>(code + 0)() == expected ? "ok" : "WRONG",
         reinterpret_cast<Fn>(code + 64)() == expected ? "ok" : "WRONG",
         reinterpret_cast<Fn>(code + 128)() == expected ? "ok" : "WRONG");
}
```

Call it at the top of `main`.

**Checkpoint:** `self-test: 3 patched (expect 3); rax ok, r8 ok, r12 ok`.

The three cases cover the encoding's corners: a plain register, one that needs REX.R/REX.B (r8), and the one that needs the extra SIB byte (r12). If r12 fails while the others pass, look at the `low == 4` line in `MakeTlsThunks`.

> **Exercise 6.1:** add `viaRbp` (`65 48 8B 2C 25 58 00 00 00`) and `viaR13` (`65 4C 8B 2C 25 58 00 00 00`). Push and pop them like r12, since both are callee-saved. They're the *other* irregular ModRM case, but only with `mod=00`. Does your `lea` (with `mod=10`) need special handling for them? Run it and confirm.

---

## Part 7: Run it on the title

1. Remove the `/GA` probe from Exercise 0.1, if you left it in. It doesn't matter for correctness, but keep Wolfhound.exe's TLS small and boring.
2. Run. You should see `TLS: slot N, M loads patched`, where N ≠ 0 and M matches your count from Exercise 1.1.
   - If **N is 0**, Wolfhound.exe has no static TLS of its own, so the copy got slot 0. Nothing needs patching (the `if (tlsIndex != 0)` skips it), and the title's hard-coded reads are already correct.
3. With `Protect()`, the crash reporter and `Start()` in place (see [the crash-reporter lab](LAB_CRASH_START.md)):
   - **Before this lab:** faults at an address right after a `gs:[58h]` load, or deep inside CRT startup.
   - **After it:** the title gets further, ideally to `unimplemented: …`.

**Done when:**
- [ ] the self-test prints `ok` for every register;
- [ ] the patch count at run time equals your Exercise 1.1 count;
- [ ] five spot-checked hits disassemble as `call` + `nop` in ordinary code;
- [ ] the title no longer faults on a TLS access.

---

## Known limits (read once, then move on)

- **Threads that existed before `LoadLibrary`.** Windows gives existing threads a block for a newly loaded DLL's TLS slot too (since Vista). Threads the title creates later are fine as well. Nothing to do.
- **Pointers in the TLS template.** Windows fills each new thread's block from the **copy's** template. If the template holds an absolute pointer, Windows relocated it for the copy's base, not `mappedBase`. Rare. Suspect it if a thread-local pointer points into `wolfhound_tls.dll`.
- **TLS callbacks.** The real image's callbacks still have to be run by you (`RunTlsCallbacks`, in [the crash-reporter lab](LAB_CRASH_START.md)). They're a separate job from this lab.
- **Byte matching.** See Part 1 and Exercise 5.2. If a title ever produces a false positive, the fix is to disassemble `.text` properly (for example with Zydis) and patch only real instruction starts.

---

## Answers

<details>
<summary>Q1: why one thunk per register?</summary>

The original instruction wrote one specific register and touched nothing else. A shared thunk returning in `rax` would overwrite `rax`, which the surrounding code may still be using. It would also need extra code at each call site to move the value, and you only have 9 bytes. With one thunk per register, each one writes exactly the register the original did.
</details>

<details>
<summary>Q2: why <code>lea</code> and not <code>add</code>?</summary>

`add` changes the flags (ZF, CF, …) and `lea` doesn't. The original `mov` didn't change them either, and compiled code may test a flag set *before* the load and branch on it *after*.
</details>

<details>
<summary>Q3: why is the pushed return address safe?</summary>

The Windows x64 ABI has no red zone: a function may not keep data below `rsp`, because interrupts and exception dispatch can overwrite that area at any time. The memory the `call` writes is therefore free by definition.
</details>

<details>
<summary>Q4: what does ±2 GB mean for allocation?</summary>

`rel32` is a signed 32-bit offset from the end of the `call`. The thunks must be within ±2 GB of **every** call site. `AllocNear` searches 64 KB steps up to 1 GB either side of the image. For an image under 1 GB, that leaves every site in the image within 2 GB of the page.
</details>

<details>
<summary>Q5: why one 4-byte <code>nop</code>?</summary>

One instruction is faster to execute than four, but the real reason is safety. If anything ever jumps to `call_site + 5` (it shouldn't), it lands on a whole instruction. More importantly, the disassembler and the unwinder see a clean instruction boundary at `+9`, where the next original instruction starts.
</details>

<details>
<summary>Exercise 5.1</summary>

It would read `array[2 × tlsIndex]`. That slot is usually some other DLL's TLS block, or past the end of the array. Either way the read returns a *valid-looking pointer* into the wrong data, so instead of crashing, the program misbehaves somewhere far from the cause.
</details>

<details>
<summary>Exercise 6.1</summary>

No special handling. With `mod=00`, `rm=101` means "RIP-relative" (or disp32 only), which is why rbp/r13 are odd with `mod=00`. With `mod=10`, which the `lea` uses, `rm=101` is plain `[rbp + disp32]` / `[r13 + disp32]`. The `mov` in the thunk never uses the register as a base; its source is the `gs:` absolute address, so the oddity never comes up there either.
</details>
