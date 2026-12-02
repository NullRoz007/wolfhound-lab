# Lab: a crash reporter, then start the title

**Goal:**
- **Part A:** every fault prints *what* happened, *where* (as `title+0x…` or `module+0x…`) and *how it got there* (a stack).
- **Part B:** the title's TLS callbacks run, then its entry point runs on a thread of its own, and Wolfhound waits for it.

That's the step 1 milestone from `RESEARCH.md`: the entry point runs, and the first unknown API names itself, or the first crash names its place.

**Time:** about 2 hours.

**You'll touch:** a new `CrashReporter.cpp` and `CrashReporter.h`, plus `PEMapper.h`, `PEMapper.cpp` and `PELoader.cpp`.

**Before you start:**
- `Protect()` runs after `PrepareTLS()`.
- `PrintProtections()` shows `.text` as `0x20`.

---

# Part A: the crash reporter

## A0. Background: how a fault reaches you

When an instruction faults (a bad address, a write to a read-only page, a divide by zero), the CPU traps into Windows. Windows builds two records:
- an `EXCEPTION_RECORD`: *what* happened (the code, the address, extra details);
- a `CONTEXT`: the *registers* at that moment (`Rip`, `Rsp` and all the rest).

It then offers the exception to handlers, in this order:

```
1. vectored exception handlers (VEH)     ← AddVectoredExceptionHandler: process-wide, first in line
2. frame-based handlers (SEH)            ← __try/__except, C++ catch: per function, found by unwinding
3. the unhandled-exception filter        ← SetUnhandledExceptionFilter: last chance
4. the process dies
```

We use a **VEH**:
- It sees every exception on every thread, before anyone else, including exceptions in title code that has no handler for them.
- It runs even when the stack is too damaged for SEH to find handlers.
- It can *report and pass on*: it returns `EXCEPTION_CONTINUE_SEARCH`, and everything after it behaves as if it wasn't there.

The catch with "sees everything" is that a VEH also sees exceptions that are **normal**, the ones someone catches on purpose:

| Code | What it is | Report it? |
|---|---|---|
| `0xC0000005` | access violation | yes |
| `0xC000001D` | illegal instruction | yes |
| `0xC0000094` | integer divide by zero | yes |
| `0xC00000FD` | stack overflow | yes (carefully, see A5) |
| `0x80000003` | breakpoint (`int3`) | yes |
| `0xE06D7363` | a C++ `throw` (`'msc'`) | **no**: someone catches it |
| `0x406D1388` | "set thread name" (debuggers) | **no** |
| `0x40010006`, `0x4001000A` | `OutputDebugString` | **no** |
| anything below `0x80000000` | informational or success codes | **no** |

> **Exercise A0.1:** the top two bits of an exception code are its severity: `11` error, `10` warning, `01` informational. Which severity is the C++ throw code `0xE06D7363`? Why does that alone not tell you whether to report it? (Answer at the end.)

---

## A1. Naming an address

`0x00007FF6A1234567` means nothing to you. `title+0x1234567` you can look up in a disassembler, and `ntdll.dll+0x9F2E3` tells you the crash is *inside* Windows, called from somewhere else. So every address the reporter prints goes through one function:

```cpp
// CrashReporter.cpp
#include <Windows.h>
#include <cstdio>
#include <cstdint>
#include <cstring>

static uint8_t *g_titleBase;
static size_t g_titleSize;

// "title+0x…" inside the mapped image, "module.dll+0x…" inside a loaded
// module, else the raw address (stubs, TLS thunks, heap, nonsense).
static void PrintAddress(const char *prefix, DWORD64 address) {
  auto p = reinterpret_cast<uint8_t *>(address);
  if (p >= g_titleBase && p < g_titleBase + g_titleSize) {
    fprintf(stderr, "%stitle+0x%llx\n", prefix, (unsigned long long)(p - g_titleBase));
    return;
  }
  HMODULE module;
  if (GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                             GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                         reinterpret_cast<LPCSTR>(p), &module)) {
    char path[MAX_PATH] = "?";
    GetModuleFileNameA(module, path, MAX_PATH);
    const char *name = strrchr(path, '\\') ? strrchr(path, '\\') + 1 : path;
    fprintf(stderr, "%s%s+0x%llx\n", prefix, name,
            (unsigned long long)(p - reinterpret_cast<uint8_t *>(module)));
    return;
  }
  fprintf(stderr, "%s0x%llx\n", prefix, (unsigned long long)address);
}
```

Notes:
- **Why the title is checked first.** The title isn't a module Windows knows about, because you mapped it yourself, so `GetModuleHandleExA` wouldn't find it.
- **`UNCHANGED_REFCOUNT`** means "just tell me, don't keep the module loaded". Without it, every report would leak a reference.
- **The `bloodhound_tls.dll` copy is a real module.** An address in it prints as `bloodhound_tls.dll+0x…`. Normally nothing runs there, so if you see it, something jumped into the copy instead of the mapped image.

---

## A2. The handler

```cpp
// Codes that are part of normal operation (A0's table).
static bool Expected(DWORD code) {
  return code < 0x80000000 ||                 // informational / success
         code == 0xE06D7363 ||                // C++ throw
         code == 0x406D1388 ||                // thread name
         code == 0x40010006 || code == 0x4001000A; // OutputDebugString
}

static LONG CALLBACK OnException(EXCEPTION_POINTERS *e) {
  EXCEPTION_RECORD *r = e->ExceptionRecord;
  CONTEXT *c = e->ContextRecord;
  if (Expected(r->ExceptionCode))
    return EXCEPTION_CONTINUE_SEARCH;

  fprintf(stderr, "\n===== exception 0x%08lX on thread %lu =====\n", r->ExceptionCode,
          GetCurrentThreadId());
  PrintAddress("  at ", c->Rip);

  // An access violation says which access and where.
  if (r->ExceptionCode == EXCEPTION_ACCESS_VIOLATION && r->NumberParameters >= 2) {
    ULONG_PTR kind = r->ExceptionInformation[0];   // 0 read, 1 write, 8 execute
    fprintf(stderr, "  %s of 0x%llx\n",
            kind == 0 ? "read" : kind == 1 ? "write" : kind == 8 ? "execute" : "access",
            (unsigned long long)r->ExceptionInformation[1]);
  }

  fprintf(stderr, "  rax %016llx rbx %016llx rcx %016llx rdx %016llx\n", c->Rax, c->Rbx, c->Rcx, c->Rdx);
  fprintf(stderr, "  rsi %016llx rdi %016llx rbp %016llx rsp %016llx\n", c->Rsi, c->Rdi, c->Rbp, c->Rsp);
  fprintf(stderr, "  r8  %016llx r9  %016llx r10 %016llx r11 %016llx\n", c->R8, c->R9, c->R10, c->R11);

  PrintStack(c);          // A3
  return EXCEPTION_CONTINUE_SEARCH;   // report only: the title's own handlers still run
}

void InstallCrashReporter(void *titleBase, size_t titleSize) {
  g_titleBase = static_cast<uint8_t *>(titleBase);
  g_titleSize = titleSize;
  AddVectoredExceptionHandler(1, OnException);   // 1: first in line
}
```

Notes:
- **Why `fprintf(stderr, …)`.** `stderr` isn't buffered, so the report is on screen even if the process dies a microsecond later. A `printf` report can vanish in the stdout buffer.
- **`ExceptionInformation[1]`** is the address the bad access *tried* to touch, which isn't `Rip`. Address 0 or close to it is a null pointer, often a stub's `return 0` coming back to haunt you.

> **Exercise A2.1:** why `CONTINUE_SEARCH` rather than `EXCEPTION_CONTINUE_EXECUTION`? What would happen if you returned `CONTINUE_EXECUTION` from an access violation without fixing anything? (Answer at the end.)

---

## A3. The stack: unwinding by hand

x64 Windows code doesn't keep a frame-pointer chain you can follow. Instead, every non-leaf function has **unwind data** in `.pdata`/`.xdata`, saying how much stack it allocated and which registers it saved. `RtlVirtualUnwind` uses that data to turn "registers in this function" into "registers in its caller". Do that in a loop and you have the stack.

It works for the title's code only because `Bind()` called `RtlAddFunctionTable`. That's the second reason that call matters.

```cpp
static void PrintStack(const CONTEXT *start) {
  CONTEXT c = *start;                       // our own copy: unwinding changes it
  fprintf(stderr, "  stack:\n");
  for (int depth = 0; depth < 32 && c.Rip; depth++) {
    PrintAddress("    ", c.Rip);
    DWORD64 imageBase;
    PRUNTIME_FUNCTION function = RtlLookupFunctionEntry(c.Rip, &imageBase, nullptr);
    if (!function) {
      // No unwind data: a leaf function (it calls nothing and moves no
      // stack), or code with no .pdata (stubs, thunks). Its return
      // address is the top of the stack.
      c.Rip = *reinterpret_cast<DWORD64 *>(c.Rsp);
      c.Rsp += 8;
      continue;
    }
    void *handlerData;
    DWORD64 establisherFrame;
    RtlVirtualUnwind(UNW_FLAG_NHANDLER, imageBase, c.Rip, function, &c, &handlerData,
                     &establisherFrame, nullptr);
  }
}
```

(`PrintStack` has to be defined above `OnException` in the file, or declared before it.)

Notes:
- **The leaf rule is a guess.** It's exact for real leaf functions. For code that moved the stack without unwind data it reads garbage, and the next lines are nonsense. That's why there's a depth limit of 32.
- **Wolfhound's stubs don't show up as frames.** They `jmp` to `missing`, so a crash right after a stub returned shows the *caller* of the stub, which is the useful frame anyway.

> **Exercise A3.1:** in a frame list, what does `title+0x1234567` mean for frames after the first: the instruction that faulted, or something else? (Answer at the end.)

---

## A4. Wire it in, and test it on purpose

`CrashReporter.h`:

```cpp
#pragma once
#include <cstddef>
void InstallCrashReporter(void *titleBase, size_t titleSize);
```

`PEMapper` needs to hand out the image's range. Add to `public:` in `PEMapper.h`:

```cpp
  void *Base() const { return mappedBase; }
  size_t Size() const { return image.sizeOfImage; }
```

`PELoader::Resolve`, after `Protect()`:

```cpp
InstallCrashReporter(peMapper.Base(), peMapper.Size());
```

**Test it before trusting it.** Put a deliberate crash in `main`, temporarily, *before* `Resolve`. The reporter isn't installed yet then, so install it with any range, for example `InstallCrashReporter(nullptr, 0)`:

```cpp
#include <thread>

static void Inner() { *reinterpret_cast<volatile int *>(16) = 1; }   // write to address 16
static void Outer() { Inner(); }

// in main, temporarily:
InstallCrashReporter(nullptr, 0);
std::thread([] { Outer(); }).join();
```

**Expect** something like:

```
===== exception 0xC0000005 on thread 1234 =====
  at Wolfhound.exe+0x1a2b3
  write of 0x10
  rax ...
  stack:
    Wolfhound.exe+0x1a2b3        ← Inner
    Wolfhound.exe+0x1a2d0        ← Outer
    Wolfhound.exe+0x...          ← the lambda
    ucrtbase.dll+0x...           ← the thread start (Wolfhound.exe+… with a static CRT)
    KERNEL32.DLL+0x...
    ntdll.dll+0x...
```

Then the process dies, because nobody handles it. To check the offsets, open Wolfhound.exe's map or PDB in the debugger: Debug → Windows → Disassembly, then type `Wolfhound.exe+0x1a2b3` into the address box while stopped.

In a **Debug** build `Inner` may not be a leaf and the offsets differ. In **Release** the compiler may merge `Inner` into `Outer`. Both are fine: the point is that each line is a real function.

Remove the test crash afterwards.

> **Exercise A4.1:** run the test under the Visual Studio debugger. The debugger stops on the first-chance exception *before* your handler prints. Press F5: does your report appear? Then try with "Access violation" unticked in Exception Settings.

---

## A5. Known limits

- **Stack overflow (`0xC00000FD`).** The handler runs on the overflowed thread's stack, with only a few KB of guard space left. `fprintf` can fail or overflow again. If you ever see half a report, call `SetThreadStackGuarantee(&size)` with 64 KB on each thread first, so Windows reserves room for the handler.
- **Faults inside the handler** (a bad `Rsp` in `PrintStack`). They re-enter the VEH. Add a `thread_local bool inside` flag and return `CONTINUE_SEARCH` straight away if it's set. A dozen lines; worth it once you've seen one recursive report.
- **The title's own handled exceptions are reported too.** If the title deliberately probes memory and catches the fault, you'll see a report and then the program carries on. Read reports in order: the *last* one before the process dies is the crash.

---

# Part B: start the title

## B0. What has to happen before the entry point

Windows' loader, after mapping and binding an exe, does two more things before `main`:
1. it runs the image's **TLS callbacks** with `DLL_PROCESS_ATTACH`;
2. it calls the **entry point** (`AddressOfEntryPoint`) on the main thread, whose stack size comes from `SizeOfStackReserve`.

`PrepareTLS` stopped Windows from running the callbacks on the DLL copy, so you run the **real image's** callbacks yourself.

## B1. Run the TLS callbacks

```cpp
// PEMapper.cpp; declare `void RunTlsCallbacks();` in PEMapper.h
void PEMapper::RunTlsCallbacks() {
  printf("\n========== TLS CALLBACKS ==========\n");
  auto dir = image.directories[IMAGE_DIRECTORY_ENTRY_TLS];
  if (!dir.VirtualAddress) return;
  uint8_t *base = static_cast<uint8_t *>(mappedBase);
  auto *tls = reinterpret_cast<IMAGE_TLS_DIRECTORY64 *>(base + dir.VirtualAddress);
  // A VA, already relocated by MapImage: a pointer into the mapped image.
  auto *callback = reinterpret_cast<PIMAGE_TLS_CALLBACK *>(tls->AddressOfCallBacks);
  for (; callback && *callback; ++callback) {
    printf("callback title+0x%llx\n",
           (unsigned long long)(reinterpret_cast<uint8_t *>(*callback) - base));
    (*callback)(base, DLL_PROCESS_ATTACH, nullptr);
  }
}
```

Notes:
- **The relocated pointers.** `AddressOfCallBacks` and the entries in the array are VAs that `MapImage` relocated, so they point into the mapped image.
- **The first argument** is the module's base: callbacks use it as their `HINSTANCE`.
- **Callbacks are title code.** They may call imports, so you may see `unimplemented:` lines here already. That's fine, and it's why the crash reporter goes in first.

> **Exercise B1.1:** your `ParseTLS` printout from much earlier lists the callbacks. Does the count printed here match? If `ParseTLS` showed none, this prints only the heading. That's correct; move on.

## B2. Start the entry point

```cpp
// PEMapper.cpp; declare `void Start();` in PEMapper.h
void PEMapper::Start() {
  printf("\n========== START ==========\n");
  uint8_t *base = static_cast<uint8_t *>(mappedBase);
  auto *nt = reinterpret_cast<IMAGE_NT_HEADERS64 *>(
      base + reinterpret_cast<IMAGE_DOS_HEADER *>(base)->e_lfanew);
  auto &oh = nt->OptionalHeader;
  auto entry = reinterpret_cast<LPTHREAD_START_ROUTINE>(base + oh.AddressOfEntryPoint);
  printf("entry title+0x%x, stack 0x%llx\n", oh.AddressOfEntryPoint,
         (unsigned long long)oh.SizeOfStackReserve);
  fflush(stdout);   // everything so far is on screen before title code runs

  HANDLE thread = CreateThread(nullptr, oh.SizeOfStackReserve, entry, nullptr,
                               STACK_SIZE_PARAM_IS_A_RESERVATION, nullptr);
  WaitForSingleObject(thread, INFINITE);

  DWORD code = 0;
  GetExitCodeThread(thread, &code);
  printf("title's main thread returned 0x%lX\n", code);
}
```

Notes:
- **Reading headers from `base`.** This reads the headers from the *mapped* image. They're read-only after `Protect()`, and reading is fine.
- **`STACK_SIZE_PARAM_IS_A_RESERVATION`** makes the size a reservation (that's what `SizeOfStackReserve` means). Without it, Windows commits all of it up front.
- **The entry point of an exe** is the CRT's startup routine (`mainCRTStartup`, or the console's equivalent). It takes no arguments that matter here, so `nullptr` is fine.
- **`fflush(stdout)`.** If the title crashes, buffered `printf` output that wasn't flushed is lost, and you'd think it died earlier than it did.

## B3. The final order

`PELoader::Resolve`:

```cpp
PEMapper peMapper(std::move(image));
peMapper.Allocate();
peMapper.MapImage();
peMapper.CountTlsLoads();
peMapper.Bind();
peMapper.PrepareTLS();
peMapper.Protect();
peMapper.PrintProtections();
InstallCrashReporter(peMapper.Base(), peMapper.Size());
peMapper.RunTlsCallbacks();
peMapper.Start();
```

## B4. Run it, and read what comes out

You'll get one of these. All three mean you're done with step 1:

| You see | It means | Next |
|---|---|---|
| `unimplemented: something.dll!SomeFunction` (one or many) | The title runs and is calling APIs that only have stubs | Step 2: implement them, starting with the first one printed |
| `===== exception …` with `at title+0x…` | Title code crashed; often on a value a stub returned as 0 | Look at the `unimplemented:` lines just before it: the last one is usually the cause |
| `===== exception …` with `at` something other than the title | A Windows or CRT function crashed, called from the title (see the stack) | The first `title+…` frame in the stack is the call site |

A crash with `read of 0x0` (or a small number) right after an `unimplemented:` line is the classic one: the title asked for an object, the stub gave 0, and the title used it.

> **Exercise B4.1:** count the distinct `unimplemented:` names you get before the first crash. That's the length of your first to-do list for step 2. Compare it with `Bind`'s "N stubbed": how many of the stubs did the title actually reach?

---

## Done when

- [ ] the deliberate test crash prints a report with a stack of real function names, then is removed;
- [ ] `InstallCrashReporter` runs after `Protect()`, before the callbacks;
- [ ] the TLS callbacks run (or there are none) without a report;
- [ ] `Start()` runs, and the output ends in `unimplemented:` lines, a crash report naming `title+0x…`, or "title's main thread returned".

That last line is the step 1 milestone.

---

## Answers

<details>
<summary>A0.1</summary>

`0xE` is `1110` in binary: severity `11`, "error". By severity alone it looks like a real failure. But it's the code every C++ `throw` raises, and the C++ runtime catches it on purpose (SEH, step 2). The VEH sees it first, *before* the `catch` has had its chance, so severity can't tell a thrown-and-caught exception from a crash. Hence the explicit list.
</details>

<details>
<summary>A2.1</summary>

`CONTINUE_EXECUTION` tells Windows "fixed, retry the instruction". Nothing was fixed, so the same instruction faults again, the handler runs again, and so on forever: a hang with a flood of identical reports. `CONTINUE_SEARCH` passes it on, so SEH handlers get their chance, and if there are none the process dies with the report already on screen.
</details>

<details>
<summary>A3.1</summary>

For the first frame, `Rip` is the faulting instruction. For every later frame, it's the **return address**: the instruction *after* the `call` in that function. To find the call itself, look at the instruction just before that address in the disassembler.
</details>
