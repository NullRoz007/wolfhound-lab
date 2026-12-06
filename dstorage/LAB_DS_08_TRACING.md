# Lab DS-08: Tracing a stop

**Goal:** when the title stops itself, find out **why**: which check failed, what it was checking, and which call gave it the wrong answer. You'll learn a method and three tools, practise them on a stand-in program of your own, then use them on the stop the title reaches after lab 06.

**Time:** about one day.

**You'll touch:** nothing in Wolfhound. You'll install a debugger, add a Python script to your tools, and build one small throw-away program.

**Before you start:** DS lab 06 is done (lab 07 is optional), and the title stops at `title+0x2237178`. You've read memory lab 06 (the traps), because they matter in the debugger.

---

## Part 0: What a stop is

Every lab so far ended the same way: the title runs a while, then the log shows

```
========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x2237178
  rax 0000000000000000 rbx 0000000000000000 rcx 0000000000000000 rdx 0000000000000066
  rsi 0000000d4c739b00 rdi 0000000000000000 ...
  stack:
    title+0x2237178
    title+0x2236dae
    ...
```

`0x80000003` is a **breakpoint exception**, raised by the one-byte instruction `int3` (`cc`). Nobody put a debugger breakpoint there: the title's own code contains it. Programmers write checks like

```cpp
if (!device) __debugbreak();     // "this can't happen"
```

and the compiler turns `__debugbreak()` into `int3`. On a development console, a debugger catches it and shows the programmer the problem. In a retail build the checks often stay in, and with no debugger attached, the process stops.

So a stop is a **failed assumption**. Somewhere just before `int3`, the title tested something it expected to be true. Your job is to find:
1. **the test**: which instruction decided to stop, and what value it looked at;
2. **where that value came from**: the call or the field that should have set it;
3. **why it's wrong**: usually a stub that returned "success" without doing anything, or a host API that answered differently from the console.

The first two you read from the machine code. The third you watch happen in a debugger.

---

## Part 1: The tools

### 1.1 Python and capstone

You need Python 3 and the **capstone** disassembler library:

```
pip install capstone
```

### 1.2 wtrace.py

The labs repository has `tools/trace/wtrace.py`. Copy it somewhere outside your Wolfhound repository. It reads a PE file directly and has five commands:

| Command | What it shows |
|---|---|
| `wtrace.py <exe> func <rva>` | the whole function holding `<rva>`, disassembled |
| `wtrace.py <exe> dis <rva> <end>` | a range, disassembled |
| `wtrace.py <exe> tree <rva> [depth]` | every import reachable by direct calls from that function |
| `wtrace.py <exe> imports [hle-src]` | every import: ours, the host's, or a stub (Part 8) |
| `wtrace.py <exe> bytes <rva> [n]` | raw bytes, and the first 16 read as a GUID |

All addresses are **RVAs** (relative virtual addresses), the offset from the start of the image. That's what Wolfhound prints: `title+0x2237178` is RVA `2237178`.

Two parts of the script are worth understanding, because you'll want them in other tools.

**Finding a function's bounds.** x64 executables carry an exception directory (`.pdata`): one entry per function, giving its first and last byte, so that Windows can unwind the stack through it. Look up which entry holds your address and you have the function:

```python
exc_rva, exc_size = directory(3)          # IMAGE_DIRECTORY_ENTRY_EXCEPTION
funcs = [struct.unpack_from("<II", data, off(exc_rva) + i * 12)
         for i in range(exc_size // 12)]   # (begin, end, unwind info) × n, sorted by begin
i = bisect.bisect_right([f[0] for f in funcs], rva) - 1   # the last function starting at or before rva
```

**Leaf functions**, small ones that call nothing and don't touch the stack, need no unwind information and have no entry. For those, `func` says so, and you use `dis` with a range.

**Naming the imports.** A call to an imported function is `call qword ptr [rip + X]`: an indirect call through the import address table (IAT). The script works out `rip + X` and looks it up in the import table, so instead of an address you see `; api-ms-win-core-file-l1-1-0.dll!GetFileAttributesW`.

> **Don't call your script `dis.py`.** Python has a module called `dis`, which capstone's dependencies import. A `dis.py` in the current folder replaces it, and you'll get a confusing "partially initialized module" error.

> **Watch slicing a 120 MB file.** In Python, `data[o:]` *copies* everything from `o` to the end. Do that once per import name and loading the title takes over a minute. Slice a bounded range first: `data[o:o + 256].split(b"\0")[0]`.

### 1.3 cdb, the console debugger

WinDbg includes `cdb.exe`, a command-line debugger that reads commands from a file. That's what you want: repeatable runs whose output you can search. Install WinDbg:

```
winget install --id Microsoft.WinDbg -e
```

It installs as a Store-style package, so `cdb.exe` isn't on your `PATH`. It lives at

```
C:\Program Files\WindowsApps\Microsoft.WinDbg_<version>_x64__8wekyb3d8bbwe\amd64\cdb.exe
```

`dir "C:\Program Files\WindowsApps\Microsoft.WinDbg*"` finds the version. (`Get-AppxPackage Microsoft.WinDbg` also does, in Windows PowerShell, but it fails to load in some PowerShell 7 sessions.)

The commands you'll use:

| Command | Meaning |
|---|---|
| `g` | go (run until something stops it) |
| `gc` | go on from a conditional breakpoint |
| `gu` | go up: run until the current function returns |
| `bp <address> "<commands>"` | breakpoint, running `<commands>` when hit |
| `bp /1 <address>` | a breakpoint that removes itself after one hit |
| `r`, `r rax` | registers, or one register |
| `dd <addr> L<n>` / `dq` | `n` 32-bit / 64-bit values at `addr` |
| `da` / `du <addr>` | an ASCII / UTF-16 string at `addr` |
| `k` | the call stack |
| `? <expr>` | evaluate: `? @rip - 0x140000000` |
| `.echo text` | print a marker you can search the output for |
| `sxd av` | don't stop on first-chance access violations |
| `q` | quit (and end the program) |

Run it as `cdb -g -G -cf script.cdb program.exe`. `-g` and `-G` skip the debugger's own stops at process start and exit. `-cf` runs `script.cdb`, one command per line, **at the first event that stops the program**.

---

## Part 2: A stand-in title

Practise on a program you wrote, so the code you're reading is yours to put in notes. Save this as `StandIn.cpp`, somewhere outside your repository:

```cpp
// A stand-in title: starts up the way a console title does, and stops itself
// when a file it expects on its G: drive isn't there.
#include <windows.h>
#include <cstdio>

struct Mounts {
  char roots[4][256];   // where to look, in order
  int count;
};

struct Startup {
  void *config;    // set once the settings file is found
  int unused;
  int ready;       // non-zero once start-up got that far
};

static Mounts mounts = {{"G:/"}, 1};

// Is `name` under any mounted root?
__declspec(noinline) static bool Exists(const Mounts &m, const char *name) {
  for (int i = 0; i < m.count; i++) {
    char path[256];
    snprintf(path, sizeof path, "%s%s", m.roots[i], name);
    wchar_t wide[256];
    MultiByteToWideChar(CP_ACP, 0, path, -1, wide, 256);
    if (GetFileAttributesW(wide) != INVALID_FILE_ATTRIBUTES) return true;
  }
  return false;
}

__declspec(noinline) static bool Valid(int ready) { return ready != 0; }

__declspec(noinline) static void Start(Startup *s) {
  if (Exists(mounts, "settings.bin")) {
    s->config = &mounts;
    s->ready = 1;
  }
  if (!Valid(s->ready)) __debugbreak();   // "can't happen"
}

int main() {
  static Startup startup;
  printf("stand-in title: starting\n");
  Start(&startup);
  printf("stand-in title: started\n");
  return 0;
}
```

Build it optimised, at the fixed base address the console title uses too. From an **x64 Native Tools Command Prompt**:

```
cl /O2 /EHsc StandIn.cpp /link /DYNAMICBASE:NO
```

Run it. It prints `starting` and stops: the exit code is `-2147483645`, which is `0x80000003`.

From here on, pretend you didn't write it. You have the executable and a stop.

---

## Part 3: Where did it stop?

Run it under cdb and print the registers, the stop's RVA and the stack:

```
cdb -g -G -c "r; ? @rip - 0x140000000; k; q" StandIn.exe
```

```
StandIn+0x111d:
rax=00000000ffffff00 rbx=0000000140022f28 rcx=0000000000000000
...
Evaluate expression: 4381 = 00000000`0000111d
Child-SP          RetAddr               Call Site
00000000`0014fec0 00000001`4000116c     StandIn+0x111d
00000000`0014fef0 00000001`4000167f     StandIn+0x116c
00000000`0014ff20 00007ffd`d49ce8d7     StandIn+0x167f
```

The stop is at RVA `111d`, and the stack shows who called whom: `116c` (in `main`) called the function that stopped.

**On the title** you already have all of this, because Wolfhound's crash reporter prints it. One thing to confirm: the RVA is only useful if the title is where it wants to be. `PEMapper::Allocate` maps the image at its preferred base, `0x140000000`, and prints `0x... is taken; relocating` if it can't. Without that line, `title+X` is always `0x140000000 + X`, run after run, so breakpoints at fixed addresses work.

---

## Part 4: Read the function

```
python wtrace.py StandIn.exe func 111d
```

```
; function 10e0-1129
    10e0: mov      qword ptr [rsp + 8], rbx
    10e5: push     rdi
    10e6: sub      rsp, 0x20
    10ea: mov      rbx, rcx                         ; rbx = the first argument
    10ed: lea      rdi, [rip + 0x20f0c]  ; rva 22000
    10f4: mov      rcx, rdi
    10f7: lea      rdx, [rip + 0x1621a]  ; rva 17318 (text, 12 chars)
    10fe: call     0x1000
    1103: test     al, al
    1105: je       0x1111                           ; returned false: skip the next two
    1107: mov      qword ptr [rbx], rdi
    110a: mov      dword ptr [rbx + 0xc], 1
    1111: mov      ecx, dword ptr [rbx + 0xc]
    1114: call     0x1130
    1119: test     al, al
    111b: jne      0x111e                           ; true: carry on
    111d: int3                                      ; false: stop
    111e: mov      rbx, qword ptr [rsp + 0x30]
    ...
    1128: ret
```

Read it **backwards from the `int3`**:

1. `111b: jne 111e` jumps over the `int3` when `al` is non-zero. So the stop happens when the call at `1114` returns false.
2. `1114: call 0x1130` was passed `ecx`, loaded at `1111` from `[rbx + 0xc]`: a 32-bit field at offset `0xc` of the structure `rbx` points at.
3. `rbx` is the function's first argument (`10ea: mov rbx, rcx`). x64 Windows passes the first four arguments in `rcx`, `rdx`, `r8`, `r9`.
4. Who writes `[rbx + 0xc]`? Only `110a`, and only if the call at `10fe` returned true (`1105: je 1111` skips it otherwise).

`0x1130` is a leaf: `func 1130` says it has no entry. Read it with a range:

```
python wtrace.py StandIn.exe dis 1130 1140
    1130: test     ecx, ecx
    1132: setne    al
    1135: ret
```

"Is it non-zero?". So the test is: **field `+0xc` of the first argument must be non-zero, and it's set only when the call at `10fe` succeeds.** The question moves to `0x1000`: it was given `rva 22000` (a global, in `rcx`) and a 12-character string (in `rdx`). What does it do?

```
python wtrace.py StandIn.exe tree 1000 2
```

The list includes `KERNEL32.dll!GetFileAttributesW` and `MultiByteToWideChar`. So `0x1000` turns the text into a wide path and asks Windows about a file. That's a strong guess. The debugger turns it into a fact.

> **The habit:** from the `int3`, find the branch that decides it, then the value that branch tests, then who writes that value. Each step is one question you can answer by reading a few lines. **Every early `je`/`jne` to the same tail is another way to fail.** On a real title there are often five or six, so list them all before guessing which one ran.

---

## Part 5: Watch it in the debugger

Write `standin.cdb`:

```
$$ Watch the stand-in's start-up decide to stop.
sxd av
sxd gp
bp 140001103 ".echo == Exists returned; r al; gc"
bp 140001111 ".echo == the field the check reads; dd @rbx L4; gc"
bp KERNELBASE!GetFileAttributesW ".echo == GetFileAttributesW; du @rcx; k 3; gu; r eax; gc"
g
.echo == stopped
q
```

The first breakpoint is just after the call at `10fe` returns, the second just before the field is read, and the third on the Windows function the tree pointed at. `gu` runs that function to its end, so `r eax` shows what it returned. Run it with `-G`, but without `-g`, so the script starts at the initial stop, before any of the program runs:

```
cdb -G -cf standin.cdb StandIn.exe
```

```
== GetFileAttributesW
00000000`0014fca0  "G:/settings.bin"
00000000`0014fb68 00000001`4000109d     KERNELBASE!GetFileAttributesW
00000000`0014fb70 00000001`40001103     StandIn+0x109d
00000000`0014fec0 00000001`4000116c     StandIn+0x1103
eax=ffffffff
== Exists returned
al=0
== the field the check reads
00000001`40022f28  00000000 00000000 00000000 00000000
StandIn+0x111d:
00000001`4000111d cc              int     3
== stopped
```

The whole story, in order:
- the program asked Windows for the attributes of `G:/settings.bin`;
- Windows answered `0xffffffff` (`INVALID_FILE_ATTRIBUTES`), because this PC has no `G:` drive;
- so the lookup returned false, the field stayed 0, and the check stopped the program.

The fix isn't in the program: it's whatever answers that `GetFileAttributesW`.

**Why `sxd av`.** Under a debugger, Windows offers every exception to the debugger **first**, before the program's own handlers. Wolfhound's memory traps (memory lab 06) work by taking access violations on purpose, thousands of them. Without `sxd av` the debugger stops at the first one. With it, cdb stays out of the way and lets the vectored handler deal with each one. `int3` is still caught, because `sxd av` covers only access violations.

---

## Part 6: The title's stop

Now do the same on the title, with Wolfhound as the program. The breakpoints use the title's addresses (`0x140000000 + RVA`), which are fixed (Part 3).

```
cdb -g -G -cf title.cdb Wolfhound.exe
```

Run it from Wolfhound's output folder, so it finds the title the way `main` does.

### 6.1 Read the function

`wtrace func 2237178` gives a function of about 900 bytes, `2236e00` to `22371bd`. Working back from the `int3` as in Part 4:

- The `int3` is reached when a tiny check (a leaf near the start of the image) returns false for **field `+0xc` of the function's first argument**, which `rsi` holds.
- Three branches jump straight to the tail that holds that check. The **first** comes right after a call to `title+0x56eb10`, made with a global object and two pointers into the title's data: if it returns false, the whole function is skipped.

In the crash report, `rsi` points at a structure. Is any of it filled in? Ask the debugger at the stop:

```
sxd av
sxd gp
g
.echo ==OBJ==
dq @rsi L6
q
```

It's all zero. So start-up didn't get far, and the first branch is the prime suspect. A breakpoint on each early exit settles it:

```
bp 142236e00 ".echo ENTER; gc"
bp 142236e73 ".echo AFTER-56eb10; r al; gc"
bp 142236f3b ".echo SECOND-CHECK; gc"
bp 14223716c ".echo TAIL; gc"
```

```
ENTER
AFTER-56eb10
al=0
TAIL
```

The first call returned false, and nothing between it and the tail ran.

### 6.2 Down one level

`title+0x56eb10` passes everything on to `title+0x56eb30`. That function is easy to read once you see its shape:
- a loop over a table of fixed-size records (256 bytes each, with the count kept at `+0xc04` of the global object);
- for each record, it formats a path into a buffer (the record, then a name);
- it hands the path to a function that returns an object, and calls one method of that object;
- it returns true as soon as the method's answer isn't `-1`.

That's a **mount table**: the same shape as the stand-in's `Exists`. A breakpoint at the loop's start, plus one after the path is built and one after the method call, show the record (`da` on it), the finished path and the answer. They show **one** record, `G:/`, a path to one of the title's own package files on `G:`, and an answer of `0xffffffff`.

### 6.3 The Win32 call underneath

Which host function produced that `-1`? Set breakpoints on the candidates the moment the lookup starts, so you catch the title's call and not the thousands of others:

```
bp 142236e6e "bp KERNELBASE!GetFileAttributesW \".echo GFAW; du @rcx; k 4; gc\"; bp KERNELBASE!GetFileAttributesA \".echo GFAA; da @rcx; k 4; gc\"; gc"
```

The outer breakpoint is at the call to `title+0x56eb10`. When it's hit, it sets the inner ones, which print the path and the stack. Only `GetFileAttributesW` fires: the title called the **host's** `GetFileAttributesW` directly, through its import, with a `G:\` path. The file is in your title folder, but Windows has never heard of `G:`.

> **Quoting.** Commands inside a breakpoint's command string need their quotes escaped (`\"`), and commands inside *those* need `\\\"`. Write them in a `.cdb` file rather than on the PowerShell command line, where a third layer of quoting gets in the way.

### 6.4 What's wrong, in one sentence

**The title checks that one of its package files exists by asking Windows about its `G:` path, and nothing translates that path.** Memory lab 10 wrapped `ReadFile`/`WriteFile`, and DS lab 02 translated DirectStorage's own `OpenFile`. But every other path-taking function the title imports goes straight to Windows. DS lab 09 fixes that.

---

## Part 7: When the stop is in an object you returned

Not every stop is a failed Win32 call. Often the title is holding an object **you** gave it, calls a method on it by slot, and the method isn't there. The DirectStorage labs met this already: lab 01's scaffold objects log every slot nobody has written yet.

GPU lab 01 uses the same idea for an object you don't understand at all yet: a **probe**. An object whose every slot logs its number, its arguments, and what those arguments point at, then refuses. Hand it to the title in place of the real thing, and the log tells you which method the title wants first. On the device, the first run of a probe printed:

```
[probe] slot 26 (0xd0): args ... 1 1 -> E_NOTIMPL
[probe] slot 26 (0xd0): args ... 1 2 -> E_NOTIMPL
[probe] slot 26 (0xd0): args ... 1 3 -> E_NOTIMPL
[probe] slot 8 (0x40): args ... -> E_NOTIMPL
```

Those arguments identify the methods (GPU lab 01, Part 1).

---

## Part 8: Two wider views

A single stop tells you the next thing to fix. Two other views tell you how much is left.

### 8.1 The import census

```
python wtrace.py <title.exe> imports <your Wolfhound>\Wolfhound\src\HLE
```

For every import, this asks three questions: is it in one of your HLE tables, can the host's DLL provide it, or will it be a stub? It answers the host question the way the loader would, by loading the DLL **without running it** (`LoadLibraryEx` with `DONT_RESOLVE_DLL_REFERENCES`) and calling `GetProcAddress`. After lab 09 it reads, in part:

```
libHttpClient.GDK.dll                        ours    0  host    0  stub   38
Bink2Scarlett.dll                            ours    0  host    0  stub   23
WS2_32.dll                                   ours    0  host    2  stub   23
AcpHal.dll                                   ours    0  host    0  stub    9
XboxBvhBuilder.dll                           ours    0  host    0  stub    7
chad.dll                                     ours    0  host    0  stub    5
xapu.dll                                     ours    0  host    0  stub    5
amd_fidelityfx_loader_xbox.dll               ours    0  host    0  stub    4
xg_xs.dll                                    ours    0  host    0  stub    2
GameInput.dll                                ours    0  host    0  stub    1
api-ms-win-core-file-l1-1-0.dll              ours   12  host   10  stub    0
xmem.dll                                     ours   12  host    0  stub    0
d3d12_xs.dll                                 ours    3  host    0  stub    0
...
total: ours 32, host 438, stub 117
```

117 imports still go to stubs: HTTP, video (Bink), the console's audio hardware (`AcpHal`, `xapu`, `chad`), sockets by ordinal, ray-tracing acceleration structures, FidelityFX, texture tiling (`xg_xs`) and input. Each stub logs `[missing]` the first time it's called, so the title will tell you their order.

Two numbers mislead at first sight:
- **`d3d12_xs.dll`: 3.** The whole of D3D12.X is three exports. Everything else is a **method of the device** those exports hand out. That's what the GPU labs are about.
- **No XGame, XUser or XAsync imports at all.** RESEARCH.md lists them as core HLE work. Where are they? See 8.2.

### 8.2 What the title loads at run time

Imports aren't the only way in. A program can load a DLL itself (`LoadLibraryExW`) and look up functions by name (`GetProcAddress`). Log every such call **made by the title**, as opposed to the thousands Windows makes for itself. The return address is on top of the stack at a function's first instruction, so `poi(@rsp)` is the caller:

```
sxd av
sxd gp
sxd ld
bp KERNELBASE!LoadLibraryExW ".if (poi(@rsp) >= 0x140000000 & poi(@rsp) < 0x150000000) {.echo LoadLibraryExW; du @rcx}; gc"
bp KERNELBASE!GetProcAddress ".if (poi(@rsp) >= 0x140000000 & poi(@rsp) < 0x150000000) {.echo GetProcAddress; .if (@rdx > 0xffff) {da @rdx} .else {r rdx}}; gc"
g
q
```

(`sxd ld` stops cdb pausing on every DLL load. `@rdx > 0xffff` tells a name from an ordinal: `GetProcAddress` takes either.)

The title loads three DLLs this way. One of them is **`xgameruntime.dll`**, and it looks up `InitializeApiImpl`, `InitializeApiImplEx`, `InitializeApiImplEx2`, `QueryApiImpl` and `UninitializeApiImpl`. That's the GDK's runtime. A small stub linked into the title loads it, then asks `QueryApiImpl` for an object per API area (XGame, XUser, XTaskQueue and so on) and calls methods on those objects. That's why the census can't see any of them.

On your PC, that `LoadLibraryExW` **succeeds**: Windows has its own `C:\Windows\System32\xgameruntime.dll`, the PC GDK runtime that Gaming Services installs. So right now, every XGame, XUser and XAsync call the title makes goes to the PC's runtime, which was built for PC games, not to anything you wrote. Some of it will behave well enough. Some won't, and it will fail far from the cause. The way out is to answer that load yourself, with a handle that stands for your own runtime, and implement each area's `QueryApiImpl` object. That's the HLE runtime's next big piece of work, alongside the stubs above.

---

## Part 9: Rules

- **Nothing from the game goes into a repository**: no bytes, strings, disassembly, logs or screenshots. Keep cdb output in a scratch folder. Write down what you learn **in words and numbers**: "a 256-byte record per mount point, count at `+0xc04`", not the listing. That's why this lab teaches on a stand-in.
- **Write the stop's story down before fixing it.** One sentence, as in 6.4. If you can't, you don't know the cause yet.
- **Check the fix against the story.** After lab 09, the breakpoint on `GetFileAttributesW` sees a host path, and the stop moves.

---

## Exercises

**8.1** In Part 4, why is `rbx` used to hold the first argument instead of just using `rcx` throughout?

**8.2** The stand-in's `Valid` is a leaf. Why does `wtrace func 1130` find no function, and why is that safe for Windows?

**8.3** Your breakpoint on `KERNELBASE!GetFileAttributesW` fires 40 times before the title's call. Give two ways to see only the title's.

**8.4** A stop's crash report shows `rcx 0000000080004001` at the `int3`. What does that suggest, before you read any code?

---

## Done when

- [ ] `wtrace.py` and `cdb` work on your machine;
- [ ] you traced the stand-in from its exit code to `GetFileAttributesW`, by reading and then by breakpoints;
- [ ] you traced the title's stop at `title+0x2237178` to the host's `GetFileAttributesW` and a `G:` path, and wrote the one-sentence story;
- [ ] you ran the census and the run-time lookup log, and know what still goes to stubs and what goes to the PC's runtime.

---

## Answers

<details>
<summary>Exercise 8.1</summary>

`rcx` is a **volatile** register: any call may change it. The function calls `0x1000` before it needs the argument again, so it keeps the argument in `rbx`, which is **non-volatile** (a callee must restore it). That's why the function saves `rbx` on entry (`mov [rsp+8], rbx`) and restores it before `ret`. Expect this everywhere: an argument you need to trace is often in `rbx`, `rsi`, `rdi` or `r12`–`r15` after the first few instructions.
</details>

<details>
<summary>Exercise 8.2</summary>

`.pdata` holds unwind information, which Windows needs only to walk the stack *through* a function: to find where its caller's frame is. A leaf calls nothing, so no exception can be raised in a callee while it runs. And if one is raised in the leaf itself, its frame is trivial: the return address sits right at `rsp`, because the leaf never moved the stack pointer or saved a register. The compiler leaves such functions out of `.pdata`. So `func` falls back to the nearest function *before* the address, sees that the address is past that function's end, and tells you to use `dis`.
</details>

<details>
<summary>Exercise 8.3</summary>

1. **Arm it late:** set it from a breakpoint just before the title's call (6.3 does this at the call to `title+0x56eb10`), with `bp /1` if you want only the first hit.
2. **Filter on the caller:** `.if (poi(@rsp) >= 0x140000000 & poi(@rsp) < 0x150000000) {...}; gc`, as in 8.2. Only calls whose return address is inside the title print. This catches every call from the title, including ones you didn't predict.
</details>

<details>
<summary>Exercise 8.4</summary>

`0x80004001` is `E_NOTIMPL`. Titles often pass the failed `HRESULT` to their assert helper, so it's still in `rcx`. Look in the log just above the stop for a `[stub]`, `[probe]` or `[missing]` line that returned `E_NOTIMPL`. After GPU lab 01's probe, the title stopped with exactly this, right after the probe refused device slot 48.
</details>
