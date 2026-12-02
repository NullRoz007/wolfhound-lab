# Sub-lab: thunks and patching, one step at a time

This goes with `LAB_C2_TLS.md`, Parts 3 and 4. Those parts give you finished code. This lab builds the same code in seven small steps. Each step runs on its own and prints something you can check, so you never have to trust code you haven't seen work.

**You need:** Part 1 done (you can find the 9-byte `mov r64, gs:[58h]`), and Bloodhound building.

**Time:** about an hour.

**Where the code goes:** a new file, `TlsLab.cpp`, called from `main`. Nothing touches the title until Step 7. Everything before that runs on bytes you write yourself.

---

## The big picture first

The title has thousands of copies of one instruction:

```
mov rax, qword ptr gs:[58h]      ; "give me the TLS array"   (9 bytes)
```

We want each of them to give back `array + tlsIndex*8` instead of `array`. The instruction is exactly 9 bytes and we can't make it longer, because the next instruction starts right after it. So we overwrite those 9 bytes with a **jump to a helper and back**:

```
BEFORE (in the title's code)             AFTER
─────────────────────────────            ─────────────────────────────
...                                       ...
mov rax, gs:[58h]     (9 bytes)   ──►     call helper_rax   (5 bytes)
                                          nop               (4 bytes)
mov rax, [rax]        (unchanged)         mov rax, [rax]    (unchanged)
...                                       ...

                                          helper_rax:   (somewhere else, written by us)
                                            mov rax, gs:[58h]
                                            lea rax, [rax + tlsIndex*8]
                                            ret
```

`call` jumps to the helper and remembers where it came from; `ret` jumps back to the instruction after the `call`, which is the `nop`. The net effect is "load the array, then step forward to my slot", all within the original 9 bytes.

That helper is what Part 3 calls a **thunk**. There are 16 of them, one per register, because the original instruction might load `rcx` or `r8` instead of `rax`.

So the work is:

1. learn to write machine code into memory and run it (Step 1);
2. write one thunk by hand (Step 2);
3. generate a thunk for any register (Step 3);
4. write a `call` instruction (Step 4);
5. patch one instruction (Step 5);
6. patch all of them (Step 6);
7. hook it into `PrepareTLS` (Step 7).

---

## Setup

Create `Bloodhound/TlsLab.cpp`, add it to the project (right-click the project → Add → Existing Item), and start with:

```cpp
#include <Windows.h>
#include <intrin.h>
#include <cstdint>
#include <cstdio>
#include <cstring>

// Prints n bytes as hex, e.g. "label: 65 48 8B 04 ..."
static void Dump(const char *label, const uint8_t *p, size_t n) {
  printf("%-10s", label);
  for (size_t i = 0; i < n; i++) printf(" %02X", p[i]);
  printf("\n");
}

// Memory we're allowed to write code into and then run.
static uint8_t *ExecMemory() {
  return static_cast<uint8_t *>(
      VirtualAlloc(nullptr, 4096, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE));
}

void TlsLab() {
  // steps go here
}
```

In `Bloodhound.cpp`, declare it and call it first thing in `main`:

```cpp
void TlsLab();

int main() {
  TlsLab();
  // ... the rest as before ...
```

---

## Step 1: machine code is just bytes

The CPU runs whatever bytes the instruction pointer points at. If you put bytes in memory that is allowed to execute, cast the pointer to a function pointer and call it, the CPU runs your bytes.

The smallest useful function is "return 42":

```
B8 2A 00 00 00     mov eax, 42        (B8 = "mov eax, imm32"; 2A 00 00 00 = 42, little-endian)
C3                 ret
```

Add to `TlsLab()`:

```cpp
  // Step 1
  uint8_t *code = ExecMemory();
  const uint8_t ret42[] = {0xB8, 0x2A, 0x00, 0x00, 0x00, 0xC3};
  memcpy(code, ret42, sizeof(ret42));
  using IntFn = int (*)();
  printf("step 1: %d (expect 42)\n", reinterpret_cast<IntFn>(code)());
```

**Run. Expect:** `step 1: 42 (expect 42)`.

Things to notice:
- **Little-endian:** the number 42 (`0x0000002A`) is stored lowest byte first, as `2A 00 00 00`. Every multi-byte number from here on is written this way.
- **Return values:** functions return their result in `rax` (or `eax`, its low half). That's how our hand-written code hands a value back to C++.

> **Try it:** change `0x2A` to `0x07` and run again. Then change `0xC3` to `0x90` (a `nop`) and run. The CPU runs off the end of your function into zeros and crashes. That's what "the instruction after" means in practice.

---

## Step 2: one thunk, by hand

Now the real thing, for `rax` only, with a made-up `tlsIndex` of 3 (so 3 × 8 = 24 = `0x18` bytes into the array):

```
65 48 8B 04 25 58 00 00 00      mov rax, qword ptr gs:[58h]     (the original instruction, copied)
48 8D 80 18 00 00 00            lea rax, [rax + 18h]            (step forward 3 slots)
C3                              ret
```

`lea` means "load effective address". It does the address arithmetic `rax + 0x18` and puts the result in `rax`, without reading memory and without changing the flags. That's the "step forward" part.

Decoding the `lea`:

| Byte | Meaning |
|---|---|
| `48` | REX.W: 64-bit registers |
| `8D` | the `lea` opcode |
| `80` | ModRM = `10 000 000`: mod `10` = "a 4-byte offset follows", reg `000` = rax (destination), rm `000` = rax (base) |
| `18 00 00 00` | the offset, 24 |

Add:

```cpp
  // Step 2
  uint8_t *thunk = code + 64;            // a fresh spot in the same page
  const uint8_t thunkRax[] = {
      0x65, 0x48, 0x8B, 0x04, 0x25, 0x58, 0x00, 0x00, 0x00,   // mov rax, gs:[58h]
      0x48, 0x8D, 0x80, 0x18, 0x00, 0x00, 0x00,               // lea rax, [rax+18h]
      0xC3};                                                   // ret
  memcpy(thunk, thunkRax, sizeof(thunkRax));

  using PtrFn = uint8_t *(*)();
  uint8_t *array = reinterpret_cast<uint8_t *>(__readgsqword(0x58));   // what gs:[58h] holds
  uint8_t *got = reinterpret_cast<PtrFn>(thunk)();
  printf("step 2: array %p, thunk returned %p, difference %lld (expect 24)\n",
         array, got, (long long)(got - array));
```

`__readgsqword(0x58)` is the C++ way to read `gs:[58h]`, so you can compare against the true answer.

**Run. Expect:** `difference 24`.

The thunk works, so this is the whole idea. The rest is generating these bytes for other registers and getting the title's code to call them.

---

## Step 3: a thunk for any register

The original instruction might load any of 16 registers. Here are the thunks for four of them, with index 3. Look at which bytes change:

```
rax:  65 48 8B 04 25 58 00 00 00 | 48 8D 80 18 00 00 00 | C3
rcx:  65 48 8B 0C 25 58 00 00 00 | 48 8D 89 18 00 00 00 | C3
r8:   65 4C 8B 04 25 58 00 00 00 | 4D 8D 80 18 00 00 00 | C3
r12:  65 4C 8B 24 25 58 00 00 00 | 4D 8D A4 24 18 00 00 00 | C3
          ^^    ^^                  ^^    ^^ ^^
```

The register number (0–15) is split in two:
- **low 3 bits** (`reg & 7`, 0–7): stored in the ModRM byte;
- **high bit** (`reg >> 3`, 0 or 1): stored in the REX byte. It says "add 8", which is how r8–r15 are reached.

| Register | Number | high | low |
|---|---|---|---|
| rax | 0 | 0 | 0 |
| rcx | 1 | 0 | 1 |
| rsp | 4 | 0 | 4 |
| rbp | 5 | 0 | 5 |
| r8 | 8 | 1 | 0 |
| r12 | 12 | 1 | 4 |

The bytes that change:

| Byte | rax | Formula | Why |
|---|---|---|---|
| mov REX | `48` | `0x48 \| (high << 2)` | bit 2 (REX.R) = "the *destination* is r8+" |
| mov ModRM | `04` | `(low << 3) \| 0x04` | bits 3–5 hold the destination |
| lea REX | `48` | `0x48 \| (high << 2) \| high` | REX.R for the destination **and** REX.B (bit 0) for the base, which is the same register |
| lea ModRM | `80` | `0x80 \| (low << 3) \| low` | destination in bits 3–5, base in bits 0–2 |

**The one odd case:** when `low` is 4 (rsp or r12), base value `100` in a ModRM means "a SIB byte follows" instead of "this register". So an extra `24` byte, meaning "base = that register, nothing else", is needed. That's why the r12 line above is one byte longer.

Now turn the table into code. Add **above** `TlsLab()`:

```cpp
// Writes one thunk for register `reg` (0 = rax ... 15 = r15) at p:
//   mov reg, gs:[58h] ; lea reg, [reg + index*8] ; ret
static void MakeThunk(uint8_t *p, int reg, DWORD index) {
  uint8_t high = reg >> 3;      // 1 for r8..r15
  uint8_t low = reg & 7;        // the other 3 bits

  // mov reg, gs:[58h]
  *p++ = 0x65;                       // gs:
  *p++ = 0x48 | (high << 2);         // REX.W (+ REX.R)
  *p++ = 0x8B;                       // mov r64, r/m64
  *p++ = (low << 3) | 0x04;          // ModRM: dest = reg, "SIB follows"
  *p++ = 0x25;                       // SIB: "just a 4-byte address"
  *p++ = 0x58; *p++ = 0x00; *p++ = 0x00; *p++ = 0x00;   // the address, 0x58

  // lea reg, [reg + index*8]
  *p++ = 0x48 | (high << 2) | high;  // REX.W (+ REX.R + REX.B)
  *p++ = 0x8D;                       // lea
  *p++ = 0x80 | (low << 3) | low;    // ModRM: 4-byte offset, dest = reg, base = reg
  if (low == 4) *p++ = 0x24;         // rsp/r12 as base: extra SIB byte
  DWORD offset = index * 8;
  memcpy(p, &offset, 4); p += 4;     // the offset, little-endian

  *p = 0xC3;                         // ret
}
```

And in `TlsLab()`:

```cpp
  // Step 3
  uint8_t scratch[32];
  const char *names[] = {"rax", "rcx", "r8", "r12"};
  const int regs[] = {0, 1, 8, 12};
  for (int i = 0; i < 4; i++) {
    memset(scratch, 0, sizeof(scratch));
    MakeThunk(scratch, regs[i], 3);
    Dump(names[i], scratch, 18);
  }
```

**Run. Expect** four lines that match the table at the top of this step byte for byte. (The first three end in `C3 00`, because they're one byte shorter than r12's.)

You can only *call* the rax thunk from C++, because C++ expects the answer in rax. Step 5 tests the others properly.

**Making all 16:** put them 32 bytes apart in one page, so thunk number `reg` lives at `page + reg * 32`. 32 is just a round number bigger than the longest thunk, which is 18 bytes.

```cpp
static uint8_t *MakeTlsThunks(uint8_t *page, DWORD index) {
  for (int reg = 0; reg < 16; reg++)
    MakeThunk(page + reg * 32, reg, index);
  return page;
}
```

---

## Step 4: writing a `call`

A `call` to a fixed place is 5 bytes: `E8`, then a 4-byte **distance**. It isn't an address. The distance is measured from the end of the `call` instruction to the target:

```
distance = target - (where_the_call_is + 5)
```

A worked example, with made-up addresses:

```
call at     0x1000
target      0x3000
distance =  0x3000 - 0x1005 = 0x1FFB   →   bytes: E8 FB 1F 00 00
```

The distance can be negative, when the target is before the call. Being a signed 4-byte number, it can reach about ±2 GB. That's why the thunks must sit **near** the title's code; more on that in Step 6.

Add above `TlsLab()`:

```cpp
// Writes `call target` (5 bytes) at `at`.
static void WriteCall(uint8_t *at, uint8_t *target) {
  int32_t distance = static_cast<int32_t>(target - (at + 5));
  at[0] = 0xE8;
  memcpy(at + 1, &distance, 4);
}
```

Test it by building a tiny function that calls the Step 2 thunk and returns whatever the thunk left in rax:

```cpp
  // Step 4
  uint8_t *caller = code + 128;
  WriteCall(caller, thunk);       // call thunk   (thunk is from Step 2, at code + 64)
  caller[5] = 0xC3;               // ret
  Dump("caller", caller, 6);
  got = reinterpret_cast<PtrFn>(caller)();
  printf("step 4: difference %lld (expect 24)\n", (long long)(got - array));
```

**Run. Expect:**
- `caller  E8 BB FF FF FF C3`. The distance is `64 - (128 + 5) = -69`, which is `0xFFFFFFBB` as a signed 4-byte value.
- `difference 24`.

---

## Step 5: patch one instruction

Now we play the title. Write a function the way the title's code looks: load the array into some register, then return it:

```
65 4C 8B 04 25 58 00 00 00     mov r8, gs:[58h]     ← the instruction we'll patch
4C 89 C0                       mov rax, r8          (so C++ can see the result)
C3                             ret
```

Unpatched, it returns `array`. After patching it should return `array + 24`. Because it uses r8, this also tests a thunk that C++ couldn't call directly in Step 3.

Patching means:
1. read the register number out of the instruction (the same formula as Part 1);
2. overwrite its first 5 bytes with `call thunk_for_that_register`;
3. overwrite the remaining 4 bytes with a 4-byte `nop` (`0F 1F 40 00`), so the CPU steps over them cleanly to the next instruction.

Add above `TlsLab()`:

```cpp
// Replaces the 9-byte `mov reg, gs:[58h]` at `c` with `call thunk[reg]; nop`.
static void PatchOne(uint8_t *c, uint8_t *thunks) {
  int reg = ((c[3] >> 3) & 7) | ((c[1] & 0x04) ? 8 : 0);   // which register it loads
  WriteCall(c, thunks + reg * 32);
  const uint8_t nop4[] = {0x0F, 0x1F, 0x40, 0x00};
  memcpy(c + 5, nop4, 4);
}
```

And in `TlsLab()`:

```cpp
  // Step 5
  uint8_t *thunks = MakeTlsThunks(code + 1024, 3);      // all 16, index 3
  uint8_t *fake = code + 192;
  const uint8_t viaR8[] = {0x65, 0x4C, 0x8B, 0x04, 0x25, 0x58, 0x00, 0x00, 0x00,
                           0x4C, 0x89, 0xC0, 0xC3};
  memcpy(fake, viaR8, sizeof(viaR8));

  got = reinterpret_cast<PtrFn>(fake)();
  printf("step 5: before patch, difference %lld (expect 0)\n", (long long)(got - array));
  Dump("before", fake, 13);

  PatchOne(fake, thunks);

  Dump("after", fake, 13);
  got = reinterpret_cast<PtrFn>(fake)();
  printf("step 5: after patch,  difference %lld (expect 24)\n", (long long)(got - array));
```

**Run. Expect:**

```
step 5: before patch, difference 0 (expect 0)
before     65 4C 8B 04 25 58 00 00 00 4C 89 C0 C3
after      E8 xx xx xx xx 0F 1F 40 00 4C 89 C0 C3
step 5: after patch,  difference 24 (expect 24)
```

Only the first 9 bytes changed; `4C 89 C0 C3` after them is untouched. The title's own instruction after the patch site will look the same.

If you got here, you've done Part 3 and most of Part 4. What's left is doing it for every match, and in the right place in memory.

---

## Step 6: patch every match, and keep the thunks in reach

**Every match** is the Part 1 counter with `PatchOne` in place of `count++`:

```cpp
static size_t PatchTlsLoads(uint8_t *code, size_t len, uint8_t *thunks) {
  static const uint8_t tail[] = {0x25, 0x58, 0x00, 0x00, 0x00};
  size_t patched = 0;
  for (size_t i = 0; i + 9 <= len; i++) {
    uint8_t *c = code + i;
    if (c[0] != 0x65) continue;
    if (c[1] != 0x48 && c[1] != 0x4C) continue;
    if (c[2] != 0x8B) continue;
    if ((c[3] & 0xC7) != 0x04) continue;
    if (memcmp(c + 4, tail, 5) != 0) continue;
    if (((c[3] >> 3) & 7) == 4 && c[1] == 0x48) continue;   // rsp: never a real TLS load
    PatchOne(c, thunks);
    patched++;
    i += 8;          // skip the rest of what we just patched (the loop adds 1 more)
  }
  return patched;
}
```

The new lines:
- **The rsp check.** Loading the TLS array into the stack pointer would wreck the stack, so no compiler does it. Skipping it keeps a freak byte match from becoming a disaster.
- **`i += 8`.** After patching, jump past the 9 bytes, so the scan doesn't look inside the bytes it just wrote.

**In reach.** In Steps 4–5, the thunks and the calling code sat in the same 4 KB page, so the distance was tiny. In the title, the calls are spread over a 100+ MB image. A `call` reaches ±2 GB, so the thunks' page must be within 2 GB of *every* call site. `VirtualAlloc(nullptr, ...)` might put it anywhere in 128 TB, so we ask for addresses next to the image instead, trying 64 KB steps outwards until Windows says yes:

```cpp
// A 4 KB page within ±1 GB of [around, around + size). Windows only hands out
// memory at 64 KB boundaries, hence the steps. (Not called `near`: windows.h
// defines `near` as a macro.)
static uint8_t *AllocNear(void *around, size_t size) {
  const uintptr_t step = 0x10000;                                   // 64 KB
  uintptr_t below = reinterpret_cast<uintptr_t>(around);            // just under the image
  uintptr_t above = (below + size + step - 1) & ~(step - 1);        // just past its end, rounded up
  for (uintptr_t k = 1; k < (1u << 14); k++) {                      // 16384 steps × 64 KB = 1 GB
    if (void *p = VirtualAlloc(reinterpret_cast<void *>(below - k * step), 4096,
                               MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE))
      return static_cast<uint8_t *>(p);
    if (void *p = VirtualAlloc(reinterpret_cast<void *>(above + k * step), 4096,
                               MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE))
      return static_cast<uint8_t *>(p);
  }
  return nullptr;
}
```

Asking for a specific address is just passing it as `VirtualAlloc`'s first argument. If something is already there, you get `nullptr` and try the next step. (The parent lab sets the page to read+execute once the thunks are written, which is tidier. `PAGE_EXECUTE_READWRITE` here keeps the sub-lab simple.)

Test both together on a page that holds several fake functions:

```cpp
  // Step 6
  uint8_t *many = ExecMemory();
  const uint8_t viaRax[] = {0x65, 0x48, 0x8B, 0x04, 0x25, 0x58, 0x00, 0x00, 0x00, 0xC3};
  memcpy(many + 0, viaRax, sizeof(viaRax));
  memcpy(many + 64, viaR8, sizeof(viaR8));
  memcpy(many + 128, viaRax, sizeof(viaRax));

  uint8_t *nearThunks = MakeTlsThunks(AllocNear(many, 4096), 3);
  printf("step 6: code at %p, thunks at %p\n", many, nearThunks);
  size_t n = PatchTlsLoads(many, 4096, nearThunks);
  printf("step 6: patched %zu (expect 3); results %lld %lld %lld (expect 24 24 24)\n", n,
         (long long)(reinterpret_cast<PtrFn>(many + 0)() - array),
         (long long)(reinterpret_cast<PtrFn>(many + 64)() - array),
         (long long)(reinterpret_cast<PtrFn>(many + 128)() - array));
```

**Run. Expect:** `patched 3`, then `24 24 24`. The two printed addresses should be within a few MB of each other.

---

## Step 7: move it into `PEMapper` and point it at the title

Everything above is now tested. To use it for real:

1. **Move the helpers.** Cut `MakeThunk`, `MakeTlsThunks`, `WriteCall`, `PatchOne`, `PatchTlsLoads` and `AllocNear` from `TlsLab.cpp`. Paste them into `PEMapper.cpp` above `PrepareTLS`. Keep `static` on each.
2. **Wire it into `PrepareTLS`.** At the end, replace `*originalIndexAddress = tlsIndex;` with:

   ```cpp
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
   *originalIndexAddress = 0;   // LAB_C2_TLS.md Part 5 explains why 0
   ```

   This is Step 6's test with the title's code sections in place of `many`, and the real `tlsIndex` in place of 3. The `FlushInstructionCache` tells the CPU that code bytes changed. It isn't strictly needed for code that hasn't run yet, but it's the rule for self-modifying code.
3. **Tidy up.** Remove `TlsLab()` from `main`, or keep it as a self-test. Its checks still pass once the helpers move, if you declare them in a header.
4. **Run.** You should see `TLS: slot N, M loads patched`, where M is the count from Part 1. Then go back to `LAB_C2_TLS.md` Part 5.

---

## If something goes wrong

| Symptom | Likely cause |
|---|---|
| Step 1 crashes | The memory isn't executable. Check `PAGE_EXECUTE_READWRITE` in `ExecMemory`. |
| Step 2 `difference` is 0 | The `lea` bytes are wrong, or its offset isn't `18 00 00 00`. |
| Step 3 bytes differ from the table | Compare byte by byte. A wrong REX usually means a missing `<< 2`; a missing `24` means the `low == 4` line. |
| Step 4 crashes | The distance is measured from the wrong place: it must be `target - (at + 5)`, not `target - at`. |
| Step 5 crashes after patching | The register was decoded wrong, so the call went to the wrong thunk. Print `reg` in `PatchOne`: it should be 8 for `viaR8`. |
| Step 6 `AllocNear` returns null | Very rare. Something reserved all the space around the test page. Run again. |
| Step 6 patched more than 3 | The scan matched inside bytes it had already patched. Check the `i += 8`. |
| The title crashes right after patching | Spot-check hits (Exercise 5.2 in the parent lab). A crash at a patched site with a sensible-looking `call` means `_tls_index` isn't 0. |
