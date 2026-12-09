# Lab: step 2, the HLE runtime (your first console APIs)

**Goal:** a repeatable way to turn `unimplemented: dll!Function` into a function of yours that the title calls instead. You'll work through the two Wolfhound printed first:

```
unimplemented: d3d12_xs.dll!D3D12ConfigureVirtualMemoryX
unimplemented: xmem.dll!XMemVirtualAlloc
```

They stay **stubs** in this lab: functions of yours that log what they were given and hand back a deliberate answer. They don't do the real work yet. The point is the machinery and the method; real implementations slot into the same places later.

**Time:** 2–3 hours.

**You'll touch:** a new `Hle.h` and `Hle.cpp`, a new `XMem.cpp` and `D3D12X.cpp`, and `PEMapper.cpp` (`ResolveImport`, `MakeStub`).

**Before you start:**
- `Start()` runs the entry point.
- The crash reporter prints `title+0x…` addresses.

---

## Part 0: What "HLE" means here

**High-level emulation** means reimplementing an API by what it *does*, not by emulating the hardware under it. The title calls `XMemVirtualAlloc`; you don't care how the console's kernel does that, only what the title expects back.

Two things make this easy compared with a "real" emulator:
- **Same CPU, same calling convention.** The title is x64 code using the Windows x64 ABI: arguments in `rcx`, `rdx`, `r8`, `r9`, then the stack; the result in `rax`. A plain C++ function with the right signature *is* a valid implementation. No thunks, no translation.
- **You bind the imports.** `ResolveImport` decides what each IAT slot points at, so "replacing" an API is one table entry.

The loop for the rest of the project:

```
run → first `unimplemented:` before the crash → find out what it takes and returns
    → write a function → add it to the table → run again
```

---

## Part 1: The binder's first route, "yours wins"

`ResolveImport` today tries the host DLL, then falls back to a stub. Add a table that's checked **first**, so your functions win even over a host DLL with the same name.

`Hle.h`:

```cpp
#pragma once
#include <Windows.h>
#include <cstdint>

// One of our implementations of a console import.
struct HleExport {
  const char *dll;        // lower case, e.g. "xmem.dll"
  const char *function;   // as the title imports it
  void *address;
};

// Each module file (XMem.cpp, D3D12X.cpp, ...) has a table of its own;
// Hle.cpp lists the tables. Looked up by ResolveImport.
void *HleFind(const char *dll, const char *function);
```

`Hle.cpp`:

```cpp
#include "Hle.h"
#include <cctype>
#include <cstring>
#include <span>

// The modules' tables (defined in their own files).
extern const HleExport g_xmemExports[];
extern const size_t g_xmemExportCount;
extern const HleExport g_d3d12xExports[];
extern const size_t g_d3d12xExportCount;

static const std::span<const HleExport> g_modules[] = {
    {g_xmemExports, g_xmemExportCount},
    {g_d3d12xExports, g_d3d12xExportCount},
};

// DLL names come in any case ("XMEM.dll", "xmem.dll"); function names are exact.
static bool SameDll(const char *a, const char *b) { return _stricmp(a, b) == 0; }

void *HleFind(const char *dll, const char *function) {
  if (!function) return nullptr;            // by ordinal: none of ours yet
  for (auto module : g_modules)
    for (const HleExport &e : module)
      if (SameDll(e.dll, dll) && strcmp(e.function, function) == 0)
        return e.address;
  return nullptr;
}
```

`PEMapper.cpp`: first thing in `ResolveImport`:

```cpp
#include "Hle.h"
// ...
uintptr_t PEMapper::ResolveImport(const char *dllName, const char *functionName, WORD ordinal, bool isOrdinal) {
  std::string byOrdinal = "#" + std::to_string(ordinal);
  if (void *ours = HleFind(dllName, isOrdinal ? byOrdinal.c_str() : functionName)) {
    ownCount++;                                      // add `size_t ownCount = 0;` to PEMapper.h
    return reinterpret_cast<uintptr_t>(ours);
  }
  // ... the host DLL, then the stub, as before
```

An import by ordinal has no name, so a table entry claims it as `"#<ordinal>"`: `{"GameInput.dll", "#1", ...}` is ordinal 1 of `GameInput.dll`.

And in `Bind`'s summary: `printf("Imports bound; %zu ours, %zu stubbed.\n", ownCount, stubCount);`

Why one file per console DLL: you'll end up with hundreds of functions. `XMem.cpp`, `D3D12X.cpp`, `XGameRuntime.cpp`, `XUser.cpp` and so on keep them findable, and each file's table sits next to its functions.

> **Exercise 1.1:** before writing any function, make both tables empty (`const HleExport g_xmemExports[] = {{"", "", nullptr}}; const size_t g_xmemExportCount = 0;`) and run. Nothing should change. If the counts in `Bind`'s line move, the lookup is matching something it shouldn't.

---

## Part 2: Make the generic stub tell you more

Today an unknown call prints its name and returns 0. Two cheap improvements make each `unimplemented:` line twice as useful:
1. **Its arguments.** The first four are in `rcx`, `rdx`, `r8` and `r9`, and a call through a stub still has them there.
2. **Where it was called from.** The return address at `[rsp]` when the stub is entered.

The stub's `mov rcx, name` overwrites the title's first argument, so the stub must move the arguments out of the way first. The simplest way: shift them up by one register and put `name` first, so `missing` receives `(name, title's 1st, 2nd, 3rd)` as an ordinary C++ function would:

```
mov  r9, r8            ; 4D 89 C1      title's 3rd  -> our 4th
mov  r8, rdx           ; 49 89 D0      title's 2nd  -> our 3rd
mov  rdx, rcx          ; 48 89 CA      title's 1st  -> our 2nd
mov  rcx, <name>       ; 48 B9 imm64                 name       -> our 1st
mov  rax, <missing>    ; 48 B8 imm64
jmp  rax               ; FF E0
```

The title's 4th argument (`r9`) is lost, which is fine for a log: three arguments are plenty to recognise a call. The return address is still at `[rsp]` because the stub `jmp`s and doesn't `call`, so `_ReturnAddress()` inside `missing` is the **title's call site**.

```cpp
#include <intrin.h>
#pragma intrinsic(_ReturnAddress)

extern "C" uint64_t missing(const char *name, uint64_t a1, uint64_t a2, uint64_t a3) {
  fprintf(stderr, "unimplemented: %s(0x%llx, 0x%llx, 0x%llx, ...) from %p\n", name,
          (unsigned long long)a1, (unsigned long long)a2, (unsigned long long)a3,
          _ReturnAddress());
  return 0;
}

void *PEMapper::MakeStub(const char *dllName, const char *functionName, WORD ordinal) {
  // ... pool and name as before ...
  uint8_t *p = pool + used;
  used += 32;
  const uint8_t shift[] = {0x4D, 0x89, 0xC1,    // mov r9, r8
                           0x49, 0x89, 0xD0,    // mov r8, rdx
                           0x48, 0x89, 0xCA};   // mov rdx, rcx
  memcpy(p, shift, 9);
  p[9] = 0x48;  p[10] = 0xB9; memcpy(p + 11, &name, 8);    // mov rcx, name
  p[19] = 0x48; p[20] = 0xB8; memcpy(p + 21, &target, 8);  // mov rax, missing
  p[29] = 0xFF; p[30] = 0xE0;                              // jmp rax
  return p;                                                 // 31 bytes: still fits in 32
}
```

With the crash reporter's `title+` naming you can't easily name `_ReturnAddress()` from `missing`, so print it raw and subtract the title's base by eye, or expose `CrashReporter::PrintAddress` and use it.

**Run. Expect** lines like:

```
unimplemented: d3d12_xs.dll!D3D12ConfigureVirtualMemoryX(0x60c3cff7a0, 0x..., 0x..., ...) from 00000001456A2F31
unimplemented: xmem.dll!XMemVirtualAlloc(0x0, 0x40000000, 0x2000, ...) from 0000000141E0A370
```

The first argument of `D3D12ConfigureVirtualMemoryX` looks like a stack address (a pointer to a struct on the caller's stack). `XMemVirtualAlloc`'s look like "no address, this many bytes, reserve". You can already guess a lot.

> **Exercise 2.1:** why is it safe for the stub to overwrite `r8`, `r9` and `rdx`, which the title passed in? Who's allowed to change them? (Answer at the end.)

---

## Part 3: Find out what a function takes and returns

For each name you need its **signature** (arguments and return type) and its **contract** (what callers expect it to do). In order of preference:

1. **Public documentation.** Many console APIs are documented publicly (Microsoft's GDK pages for `XMem*`, `XGame*`, `XUser*`, `XAsync*` and more). Read the page, not a leaked header.
2. **The desktop equivalent.** Lots of console APIs are a desktop API plus a parameter. `XMemVirtualAlloc` is `VirtualAlloc` with one extra 64-bit argument.
3. **The call site.** Disassemble the title around the `from` address. You'll see what it loads into `rcx`/`rdx`/`r8`/`r9` before the call, and what it does with `rax` afterwards: compares it with 0 (a pointer or `BOOL`), tests the sign bit (`HRESULT`: negative is failure), or reads through it.
4. **The arguments you logged.** Sizes, flags and pointers are usually recognisable.

Write down what you found in a comment above the function. You'll need it again when something goes wrong.

### Worked example A: `xmem.dll!XMemVirtualAlloc`

What you can find out:
- **Signature:** `void *XMemVirtualAlloc(void *address, SIZE_T size, DWORD allocationType, ULONG64 attributes, DWORD protect)`. It's `VirtualAlloc` with `attributes` inserted before `protect`. That's 5 arguments, so `protect` is on the stack.
- **Returns** the base of the region, or null on failure.
- **`allocationType`** uses `VirtualAlloc`'s `MEM_*` flags, plus console-only bits for large-page sizes.
- **`protect`** uses `PAGE_*`, plus console bits above `0x100` for GPU access.
- **`attributes`** says what kind of memory: CPU-only or shared with the GPU, and address-range limits.

What the title does with a failure: you've seen it already. A null return led straight to the `int3` in a global constructor.

### Worked example B: `d3d12_xs.dll!D3D12ConfigureVirtualMemoryX`

What you can find out:
- **Signature:** `HRESULT D3D12ConfigureVirtualMemoryX(Config *config)`, one pointer to a small struct (the logged first argument is a stack address).
- **Returns** an `HRESULT`. `S_OK` (0) means success.
- **The struct** carries a few 32-bit inputs (flags, page-table size, a preserved size), then two 64-bit **outputs**: the lowest and highest address graphics memory may use. The title reads those back after the call.

So the generic stub "succeeded" (0 is `S_OK`) without filling in the outputs, and the title carried on with whatever garbage was in its stack struct. That's the trap with `return 0`: for an `HRESULT` it means *success*.

| Return type | What 0 means | Is the stub's `return 0` safe? |
|---|---|---|
| pointer | failure (null) | yes: the title notices |
| `BOOL` | failure (`FALSE`) | yes |
| `HRESULT` | **success** (`S_OK`) | **no**: the title trusts outputs that were never written |
| count or size | "none" | it depends |

---

## Part 4: Typed stubs for the two examples

A **typed stub** has the real signature, logs its arguments properly, and returns a deliberate "not done" answer: null for a pointer, `E_NOTIMPL` for an `HRESULT`. It's the safe first step for any import. You get a readable log line, and the title gets an honest failure instead of a fake success.

`XMem.cpp`:

```cpp
#include "Hle.h"
#include <cstdio>

// xmem.dll!XMemVirtualAlloc: VirtualAlloc with a 64-bit attributes argument
// before protect. Returns the region or null. (Public GDK documentation.)
// Stub: logs and fails, as the generic stub did, but readably.
static void *WINAPI XMemVirtualAlloc(void *address, SIZE_T size, DWORD type,
                                     ULONG64 attributes, DWORD protect) {
  fprintf(stderr, "[stub] XMemVirtualAlloc(address %p, size 0x%zx, type 0x%lx, attributes 0x%llx, protect 0x%lx) -> null\n",
          address, size, type, (unsigned long long)attributes, protect);
  return nullptr;
}

extern const HleExport g_xmemExports[] = {
    {"xmem.dll", "XMemVirtualAlloc", (void *)&XMemVirtualAlloc},
};
extern const size_t g_xmemExportCount = sizeof(g_xmemExports) / sizeof(g_xmemExports[0]);
```

`D3D12X.cpp`:

```cpp
#include "Hle.h"
#include <cstdio>

// d3d12_xs.dll!D3D12ConfigureVirtualMemoryX(config): inputs in the struct's
// first words, outputs (the graphics address range) in its last two.
struct D3D12VirtualMemoryConfig {   // 0x20 bytes
  UINT32 flags;
  UINT32 pageTablePages;
  UINT32 preservedBytes;
  UINT64 lowest;    // out
  UINT64 highest;   // out
};
static_assert(sizeof(D3D12VirtualMemoryConfig) == 0x20, "layout");

// Stub: logs the inputs and refuses, so the title does not read outputs we
// never wrote.
static HRESULT WINAPI D3D12ConfigureVirtualMemoryX(D3D12VirtualMemoryConfig *config) {
  if (config)
    fprintf(stderr, "[stub] D3D12ConfigureVirtualMemoryX(flags 0x%x, page table pages %u, preserved 0x%x) -> E_NOTIMPL\n",
            config->flags, config->pageTablePages, config->preservedBytes);
  return E_NOTIMPL;
}

extern const HleExport g_d3d12xExports[] = {
    {"d3d12_xs.dll", "D3D12ConfigureVirtualMemoryX", (void *)&D3D12ConfigureVirtualMemoryX},
};
extern const size_t g_d3d12xExportCount = sizeof(g_d3d12xExports) / sizeof(g_d3d12xExports[0]);
```

Notes:
- **`WINAPI`** is `__stdcall`, which on x64 is the same as the default convention. It's written anyway, so the declaration matches what Windows headers say for API functions, and so the code stays right if it's ever built for something else.
- **`static`** keeps each function private to its file. Only the table exports it.
- **`static_assert` on the struct size** is cheap insurance. If you get a field wrong, the build fails instead of the title reading the wrong bytes.

**Run. Expect:**

```
========== BIND ==========
Imports bound; 2 ours, 107 stubbed.
...
[stub] D3D12ConfigureVirtualMemoryX(flags 0x..., page table pages ..., preserved 0x...) -> E_NOTIMPL
```

…and probably an earlier stop than before. The title now sees a *failure* from `D3D12ConfigureVirtualMemoryX`, where before it saw a fake success, and may give up right there (an `int3`, or a message). That's progress: it's failing at the right place, for the right reason.

> **Exercise 4.1:** temporarily make the `D3D12ConfigureVirtualMemoryX` stub return `S_OK` again, without filling the outputs. Does the title get as far as `XMemVirtualAlloc` again? Now you've *seen* the HRESULT trap. Put `E_NOTIMPL` back.

> **Exercise 4.2:** in the crash report after the run, find the first `title+` frame. Disassemble a few instructions before that return address. Can you see the `call` to the import, and the test on `eax` or `rax` right after it?

---

## Part 5: From stub to implementation (for later)

When you implement one of these for real, the stub's shape stays: same signature, same table entry, same comment. Only the body changes:
- **`XMemVirtualAlloc`:** mask `type` down to the `MEM_*` bits Windows knows, mask `protect` with `0x1FF`, then call `VirtualAlloc`.
- **`D3D12ConfigureVirtualMemoryX`:** fill `lowest` and `highest` with the range of user space (`GetSystemInfo`'s `lpMinimumApplicationAddress` and `lpMaximumApplicationAddress`), then return `S_OK`.

Keep the log line, but behind a switch (an environment variable such as `WOLFHOUND_TRACE=xmem`). You'll want it back the first time a title misuses an API.

---

## Part 6: Habits that pay off

- **Implement the first `unimplemented:` before the crash, not the most common one.** Earlier calls decide what later ones see.
- **Prefer an honest failure to a fake success.** A typed stub returning `E_NOTIMPL` or null makes the title fail *at* the gap. A fake `S_OK` makes it fail somewhere unrelated, much later.
- **One function, one commit.** When something breaks three APIs later, you can find which one did it.
- **Log arguments as they are.** Don't decode flags until you know what they mean; raw hex is never wrong.
- **Watch the `Bind` line.** "ours" going up and "stubbed" going down is your progress bar for step 2.

---

## Done when

- [ ] `HleFind` is the first route in `ResolveImport`, and `Bind` prints "N ours, M stubbed";
- [ ] the generic stub prints three arguments and the call site;
- [ ] `XMemVirtualAlloc` and `D3D12ConfigureVirtualMemoryX` are typed stubs in their own files, with a comment saying what they take and return;
- [ ] you've seen (Exercise 4.1) why `return 0` is a lie for an `HRESULT`.

---

## Answers

<details>
<summary>Exercise 2.1</summary>

`rcx`, `rdx`, `r8`, `r9`, `r10`, `r11` and `rax` are **volatile** (caller-saved) in the x64 ABI. A called function may change them freely, and a caller can't expect them to survive a call. The stub is, from the title's point of view, the start of the called function, so overwriting them is exactly what any function is allowed to do. (`rbx`, `rbp`, `rdi`, `rsi`, `r12`–`r15` are non-volatile: the stub must not touch them, and it doesn't.)
</details>
