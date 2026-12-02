# Bloodhound review: Step 1 (the loader)

Reviewed 2026-12-01 against `RESEARCH.md` § Step 1. The code was read but not built or run.

**Milestone:** the title's entry point runs, and its first call into an unknown API stops with that API's name.

**Where it stands:** about two-thirds done. Parsing, mapping, relocations, binding and unwind data are written. Three things still stop the entry point from running:

- nothing starts it;
- the image is never made executable;
- the TLS code doesn't compile, and its approach wouldn't work as written.

## Each sub-step

| Sub-step | State | Notes |
|---|---|---|
| 1. Parse the PE | ✅ Done | `PELoader::LoadPE` and `Parse*` cover the headers, sections, imports, relocations, TLS, `.pdata` and load config, with bounds checks. They only print, though; the import list isn't kept. |
| 2. Reserve and map | 🟡 Mostly | `Allocate` tries the preferred base, then falls back. `MapImage` copies the sections and applies the relocations. **Missing:** the image stays `PAGE_READWRITE`, so nothing is executable. |
| 3. Bind imports | 🟡 Partial | Only two of the four routes exist: the host DLL and the stub. There's no route 1 (your own implementations) and no route 3 (DLLs the title ships beside itself). See bug A. |
| 4. Unwind data | ✅ Done | `RtlAddFunctionTable` is called at the end of `Bind`. |
| 5. TLS | 🔴 Doesn't compile | See bugs B and C. TLS callbacks are cleared rather than run. |
| 6. Start | ❌ Not started | No thread is created at `AddressOfEntryPoint`. |
| Crash reporter | ❌ Not started | |
| Census | 🟡 | `ParseImports` lists every import, but not the route that serves it. |

The order everything should run in, after these fixes:

```cpp
// PELoader::Resolve
PEMapper peMapper(std::move(image));
peMapper.Allocate();
peMapper.MapImage();
peMapper.Bind();          // writes the IAT: must come before Protect
peMapper.PrepareTLS();    // writes .text (TLS patches) and .data (_tls_index)
peMapper.Protect();       // only now make sections read-only or executable
InstallCrashReporter(peMapper.Base(), peMapper.Size());
peMapper.RunTlsCallbacks();
peMapper.Start();
```

---

## Bug A: missing DLLs get a null pointer instead of a stub

`ResolveImport` returns `0` when `LoadLibraryA` fails, and only stubs a function that is missing from a DLL that did load. That is the wrong way round for this milestone. Every console-only DLL (`xgameruntime.dll`, `xmem.dll`, `d3d12_xs.dll`…) fails to load, so all of its imports become null. The first call into one then jumps to address 0 without naming the function.

The import loop has two more problems:

- **No null-descriptor check.** `Bind` stops only on `block < end`. It never checks for the all-zero descriptor that ends the table, so it would read the headers as a DLL name and thunk list.
- **One name for every ordinal.** Each ordinal import gets the same stub name, `#ordinal`, so you can't tell which one was called.

### Fix: all four routes in order, and a stub as the fallback

`PEMapper.h`:

```cpp
#include <string>
#include <unordered_map>

class PEMapper {
  PEImage image;
  uint8_t *mappedBase = nullptr;
  // ...
  enum class Route { Own, Host, Beside, Stub };
  std::vector<std::pair<std::string, Route>> census;   // one entry per import

  uintptr_t ResolveImport(const char *dllName, const char *functionName,
                          WORD ordinal, bool isOrdinal);
  void *MakeStub(const std::string &name);
public:
  void PrintCensus() const;
  // ...
};
```

`PEMapper.cpp`:

```cpp
#include <algorithm>
#include <cctype>
#include <string>

// Route 1: your implementations. They always win. Key: "dll!function", lower-case DLL.
static const std::unordered_map<std::string, void *> g_own = {
    // { "xmem.dll!XMemAlloc", (void *)&Hle_XMemAlloc },
};

// Route 2: host DLLs you allow to pass straight through.
static bool HostAllowed(const std::string &dll) {
  static const char *allowed[] = {"kernel32.dll", "ntdll.dll", "ucrtbase.dll",
                                  "vcruntime140.dll", "msvcp140.dll", "user32.dll"};
  for (auto a : allowed)
    if (dll == a) return true;
  return dll.rfind("api-ms-win-", 0) == 0;   // API sets resolve to the same host DLLs
}

static std::string Lower(std::string s) {
  std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) { return (char)std::tolower(c); });
  return s;
}

uintptr_t PEMapper::ResolveImport(const char *dllName, const char *functionName,
                                  WORD ordinal, bool isOrdinal) {
  std::string dll = Lower(dllName);
  std::string name = dll + "!" + (isOrdinal ? "#" + std::to_string(ordinal) : std::string(functionName));

  if (auto it = g_own.find(name); it != g_own.end()) {               // 1. ours
    census.emplace_back(name, Route::Own);
    return (uintptr_t)it->second;
  }
  if (HostAllowed(dll)) {                                            // 2. host
    if (HMODULE m = LoadLibraryA(dllName)) {
      if (auto f = GetProcAddress(m, isOrdinal ? MAKEINTRESOURCEA(ordinal) : functionName)) {
        census.emplace_back(name, Route::Host);
        return (uintptr_t)f;
      }
    }
  }
  // 3. a DLL the title ships beside itself: map it with another PEMapper and look up
  //    its export table. Leave it out until a census shows one.
  census.emplace_back(name, Route::Stub);                            // 4. stub
  return (uintptr_t)MakeStub(name);
}

void *PEMapper::MakeStub(const std::string &fullName) {
  static auto pool = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT,
                                             PAGE_EXECUTE_READWRITE);
  static size_t used;
  const char *name = _strdup(fullName.c_str());     // lives forever: the stub points at it
  void *target = (void *)&missing;
  uint8_t *p = pool + used;
  used += 32;
  p[0] = 0x48; p[1] = 0xB9; memcpy(p + 2, &name, 8);     // mov rcx, name
  p[10] = 0x48; p[11] = 0xB8; memcpy(p + 12, &target, 8); // mov rax, missing
  p[20] = 0xFF; p[21] = 0xE0;                             // jmp rax
  return p;
}

void PEMapper::PrintCensus() const {
  size_t n[4]{};
  for (auto &[name, route] : census) n[(int)route]++;
  printf("imports: %zu ours, %zu host, %zu beside, %zu stubbed\n", n[0], n[1], n[2], n[3]);
  for (auto &[name, route] : census)
    if (route == Route::Stub) printf("  missing %s\n", name.c_str());
}
```

In `Bind`, stop at the terminating descriptor:

```cpp
while (reinterpret_cast<uint8_t *>(block) < end && block->Name) {
```

Calling `PrintCensus()` after `Bind` gives you "what's left" as a number before anything runs. Later you can hide it behind a `--census` flag that exits before `Start`.

---

## Bug B: `PrepareTLS` doesn't compile

`IMAGE_DATA_DIRECTORY tlsDir` is declared twice in the same scope, which MSVC rejects with C2374. Rename the second one:

```cpp
IMAGE_DATA_DIRECTORY loadedTlsDir =
    tlsNtHeaders->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_TLS];
IMAGE_TLS_DIRECTORY *tls =
    reinterpret_cast<IMAGE_TLS_DIRECTORY *>(tlsBase + loadedTlsDir.VirtualAddress);
```

---

## Bug C: the TLS approach

The idea is sound in outline. `LoadLibrary` an exe-as-DLL copy so Windows allocates an implicit-TLS slot, then point the title at that slot. It has two problems.

### C1. `LoadLibrary` on the copy fails

The copy keeps the title's import table. Windows' loader then fails on the same console DLLs you wrote Bloodhound to get around, `hTls` comes back null, and the next line dereferences it. Strip everything from the copy that Windows would try to process, and check the result:

```cpp
auto &dd = ntHeaders->OptionalHeader.DataDirectory;
dd[IMAGE_DIRECTORY_ENTRY_IMPORT]       = {};
dd[IMAGE_DIRECTORY_ENTRY_IAT]          = {};
dd[IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT] = {};
dd[IMAGE_DIRECTORY_ENTRY_EXCEPTION]    = {};   // the real image's .pdata is already registered
dd[IMAGE_DIRECTORY_ENTRY_LOAD_CONFIG]  = {};   // no CFG or cookie checks on the copy
// keep BASERELOC: the copy can't load at ImageBase, because the real image is already there
// ...
HMODULE hTls = LoadLibraryA(this->tlsDllName);
if (!hTls)
  throw std::runtime_error("TLS copy failed to load, error " + std::to_string(GetLastError()));
```

One thing to watch for: Windows fills the slot from the **copy's** TLS template. If the template holds absolute pointers, they were relocated for the copy's base and not for `mappedBase`. Usually it holds none. If a TLS value ever points into the wrong image, this is why.

### C2. Setting `_tls_index` isn't enough

The title is an **exe**, and an exe's TLS index is always 0. Compiled title code therefore reaches its thread-local block with `mov r64, gs:[0x58]` followed by `mov r64, [r64]`. It reads slot 0 directly and never reads `_tls_index`. Writing the copy's index into the image changes nothing for those loads, which still read slot 0: Bloodhound.exe's own TLS block. Only CRT code reads `_tls_index` and adds it to the array pointer.

VIctory solves this in `victory-loader/src/tls.rs`. It rewrites every 9-byte `mov r64, gs:[0x58]` as a 5-byte `call` to a per-register thunk plus a 4-byte `nop`. The thunk returns `&array[index]` instead of `array`, so the `[r64]` that follows reads the right slot. It then sets `_tls_index` to **0**, because the thunk has already added the index, and a CRT read that adds it again would land in the wrong slot.

Here's the same in C++, for `PEMapper`:

```cpp
// One page within ±2 GB of the image, so `call rel32` can reach it.
static uint8_t *AllocNear(uint8_t *base, size_t size) {
  const size_t granule = 0x10000;
  uintptr_t above = ((uintptr_t)base + size + granule - 1) & ~(granule - 1);
  for (size_t k = 0; k < (1u << 14); ++k) {
    uintptr_t below = (uintptr_t)base - (k + 1) * granule;
    for (uintptr_t hint : {below, above + k * granule})
      if (auto p = VirtualAlloc((void *)hint, 4096, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE))
        return (uint8_t *)p;
  }
  return nullptr;
}

// 16 thunks, one per register r: mov r, gs:[0x58]; lea r, [r + index*8]; ret.
// lea leaves the flags alone, as the mov it replaces did.
static uint8_t *MakeTlsThunks(uint8_t *page, DWORD index) {
  for (uint8_t reg = 0; reg < 16; ++reg) {
    uint8_t r = reg >> 3, low = reg & 7, *p = page + reg * 32;
    uint8_t mov[] = {0x65, uint8_t(0x48 | r << 2), 0x8B, uint8_t(low << 3 | 4),
                     0x25, 0x58, 0, 0, 0};
    memcpy(p, mov, 9); p += 9;
    *p++ = uint8_t(0x48 | r << 2 | r); *p++ = 0x8D; *p++ = uint8_t(0x80 | low << 3 | low);
    if (low == 4) *p++ = 0x24;                      // rsp/r12 need a SIB byte
    DWORD disp = index * 8; memcpy(p, &disp, 4); p += 4;
    *p = 0xC3;                                      // ret
  }
  DWORD old;
  VirtualProtect(page, 4096, PAGE_EXECUTE_READ, &old);
  return page;
}

// Rewrites each `mov r64, gs:[0x58]` in executable sections as `call thunk[r]; nop4`.
// A byte match, not a decode. VIctory found it exact on this title (every hit
// was an instruction start, none missed); decode .text if a title ever disagrees.
size_t PEMapper::PatchTlsLoads(DWORD index) {
  uint8_t *thunks = MakeTlsThunks(AllocNear(mappedBase, image.sizeOfImage), index);
  size_t patched = 0;
  for (auto &s : image.sections) {
    if (!(s.Characteristics & IMAGE_SCN_MEM_EXECUTE)) continue;
    uint8_t *c = mappedBase + s.VirtualAddress;
    size_t len = s.Misc.VirtualSize;
    for (size_t i = 0; i + 9 <= len; ) {
      uint8_t rex = c[i + 1];
      int reg = ((c[i + 3] >> 3) & 7) | ((rex & 4) ? 8 : 0);
      if (c[i] == 0x65 && (rex == 0x48 || rex == 0x4C) && c[i + 2] == 0x8B &&
          (c[i + 3] & 0xC7) == 0x04 && !memcmp(c + i + 4, "\x25\x58\0\0\0", 5) && reg != 4) {
        int32_t rel = (int32_t)((thunks + reg * 32) - (c + i + 5));
        c[i] = 0xE8; memcpy(c + i + 1, &rel, 4);           // call thunk[reg]
        memcpy(c + i + 5, "\x0F\x1F\x40\x00", 4);          // nop dword [rax]
        i += 9; ++patched;
      } else {
        ++i;
      }
    }
  }
  return patched;
}
```

The end of `PrepareTLS` then becomes:

```cpp
DWORD tlsIndex = *reinterpret_cast<DWORD *>(static_cast<uintptr_t>(tls->AddressOfIndex));
size_t patched = tlsIndex ? PatchTlsLoads(tlsIndex) : 0;
*originalIndexAddress = 0;   // 0, not tlsIndex: the thunks already add the index
printf("TLS: slot %lu, %zu loads patched\n", tlsIndex, patched);
```

This runs while the image is still `PAGE_READWRITE`, before `Protect`, so `.text` can be written without a `VirtualProtect`.

### Run the title's TLS callbacks

`PrepareTLS` clears the copy's callbacks, which is right, because they belong to the real image. The real image's callbacks still have to run once, before the entry point:

```cpp
void PEMapper::RunTlsCallbacks() {
  auto dir = image.directories[IMAGE_DIRECTORY_ENTRY_TLS];
  if (!dir.VirtualAddress) return;
  auto tls = (IMAGE_TLS_DIRECTORY64 *)(mappedBase + dir.VirtualAddress);
  auto cb = (PIMAGE_TLS_CALLBACK *)tls->AddressOfCallBacks;   // a VA, already relocated
  for (; cb && *cb; ++cb) (*cb)(mappedBase, DLL_PROCESS_ATTACH, nullptr);
}
```

Calling them with `DLL_THREAD_ATTACH` on threads the title creates can wait until a callback turns out to need it.

---

## Missing: section protections

`Allocate` maps everything `PAGE_READWRITE`. With DEP on, jumping to the entry point raises an access violation at the first instruction. Once binding and patching are done, give each section the protection its flags ask for:

```cpp
void PEMapper::Protect() {
  DWORD old;
  VirtualProtect(mappedBase, image.sizeOfHeaders, PAGE_READONLY, &old);
  for (auto &s : image.sections) {
    DWORD c = s.Characteristics;
    bool x = c & IMAGE_SCN_MEM_EXECUTE, r = c & IMAGE_SCN_MEM_READ, w = c & IMAGE_SCN_MEM_WRITE;
    DWORD p = x ? (w ? PAGE_EXECUTE_READWRITE : r ? PAGE_EXECUTE_READ : PAGE_EXECUTE)
                : (w ? PAGE_READWRITE : r ? PAGE_READONLY : PAGE_NOACCESS);
    size_t size = (std::max)(s.Misc.VirtualSize, s.SizeOfRawData);
    if (size) VirtualProtect(mappedBase + s.VirtualAddress, size, p, &old);
  }
  FlushInstructionCache(GetCurrentProcess(), mappedBase, image.sizeOfImage);
}
```

The IAT usually lives in `.rdata`, which ends up read-only. That's why `Bind` has to run before this.

---

## Missing: start the title

```cpp
void PEMapper::Start() {
  auto nt = (IMAGE_NT_HEADERS64 *)(mappedBase + ((IMAGE_DOS_HEADER *)mappedBase)->e_lfanew);
  auto &oh = nt->OptionalHeader;
  HANDLE t = CreateThread(nullptr, oh.SizeOfStackReserve,
                          (LPTHREAD_START_ROUTINE)(mappedBase + oh.AddressOfEntryPoint),
                          nullptr, STACK_SIZE_PARAM_IS_A_RESERVATION, nullptr);
  WaitForSingleObject(t, INFINITE);
  DWORD code = 0;
  GetExitCodeThread(t, &code);
  printf("title main thread exited: 0x%lX\n", code);
}
```

`STACK_SIZE_PARAM_IS_A_RESERVATION` makes the size a reservation, which is what `SizeOfStackReserve` means. Without it, Windows commits the whole stack up front.

---

## Missing: a crash reporter

Install it before `Start`. You'll read hundreds of these reports, so make every fault name `module+rva` and print the stack. The unwind works through title frames because `Bind` registered `.pdata`.

```cpp
static uint8_t *g_titleBase;
static size_t g_titleSize;

static void PrintAddress(DWORD64 pc) {
  auto p = (uint8_t *)pc;
  if (p >= g_titleBase && p < g_titleBase + g_titleSize) {
    fprintf(stderr, "  title+0x%llx\n", (unsigned long long)(p - g_titleBase));
    return;
  }
  HMODULE m;
  char name[MAX_PATH] = "?";
  if (GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                         GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT, (LPCSTR)p, &m)) {
    GetModuleFileNameA(m, name, MAX_PATH);
    fprintf(stderr, "  %s+0x%llx\n", strrchr(name, '\\') ? strrchr(name, '\\') + 1 : name,
            (unsigned long long)(p - (uint8_t *)m));
  } else {
    fprintf(stderr, "  %p\n", p);
  }
}

static LONG CALLBACK OnFault(EXCEPTION_POINTERS *e) {
  DWORD code = e->ExceptionRecord->ExceptionCode;
  if (code < 0x80000000 || code == 0xE06D7363 /* C++ throw */ || code == 0x406D1388 /* thread name */)
    return EXCEPTION_CONTINUE_SEARCH;
  fprintf(stderr, "fault 0x%08lX", code);
  if (code == EXCEPTION_ACCESS_VIOLATION)
    fprintf(stderr, " (%s 0x%llx)",
            e->ExceptionRecord->ExceptionInformation[0] == 8 ? "execute"
            : e->ExceptionRecord->ExceptionInformation[0] ? "write" : "read",
            (unsigned long long)e->ExceptionRecord->ExceptionInformation[1]);
  fprintf(stderr, " on thread %lu\n", GetCurrentThreadId());

  CONTEXT c = *e->ContextRecord;
  for (int i = 0; i < 24 && c.Rip; ++i) {
    PrintAddress(c.Rip);
    DWORD64 imageBase;
    auto f = RtlLookupFunctionEntry(c.Rip, &imageBase, nullptr);
    if (!f) {                       // leaf function: the return address is at [rsp]
      c.Rip = *(DWORD64 *)c.Rsp;
      c.Rsp += 8;
      continue;
    }
    void *handlerData;
    DWORD64 establisher;
    RtlVirtualUnwind(UNW_FLAG_NHANDLER, imageBase, c.Rip, f, &c, &handlerData, &establisher, nullptr);
  }
  return EXCEPTION_CONTINUE_SEARCH;   // report only; let the title's own handlers run
}

void InstallCrashReporter(uint8_t *base, size_t size) {
  g_titleBase = base;
  g_titleSize = size;
  AddVectoredExceptionHandler(1, OnFault);
}
```

Add `uint8_t *Base() const { return mappedBase; }` and `size_t Size() const { return image.sizeOfImage; }` to `PEMapper`.

Some faults are normal: a title can probe memory and catch the exception itself. Treat a report as a crash only if the process actually dies after it.

---

## Smaller problems

**`throw new`.** `throw new std::runtime_error(...)` in `Allocate` and `PrepareTLS` throws a pointer. `catch (const std::exception&)` in `main` won't catch it, so the program calls `terminate` and your message never prints. Throw by value:

```cpp
throw std::runtime_error("failed to reserve the image, error " + std::to_string(error));
```

**Copying 120 MB twice.** `PEMapper(PEImage image)` copies the file by value, and `PrepareTLS` copies it again. Move it in:

```cpp
PEMapper(PEImage &&image) : image(std::move(image)) {}
```

The copy in `PrepareTLS` is needed, because it edits the bytes. If it ever becomes slow, it can be a stripped-down copy: headers, the TLS section and relocations only.

**`static class PELoader`.** The `static` doesn't mean anything here; MSVC warns and ignores it. Remove it, or make `PELoader` a `namespace`.

**Format strings.**
- `printf("%zu", image.sizeOfImage)` is given a `uint32_t`; use `%u`.
- The message in `Allocate`, `"... 0x%llX ..."`, is passed to `runtime_error` as is, so the placeholder is never filled in.

**Bloodhound's own base address.** By default Bloodhound.exe links at 0x140000000. If the title wants the same base, Bloodhound is in the way unless ASLR moved it. Keep ASLR on (`/DYNAMICBASE`, the default) or give Bloodhound a different base:

```xml
<!-- Collie.vcxproj, each configuration's <Link> -->
<BaseAddress>0x7FF600000000</BaseAddress>
```

To check, print `GetModuleHandleA(nullptr)` next to `image.imageBase`. When `Allocate` falls back, the title is relocated, which works but isn't what the title expects.

**`bloodhound_tls.dll` holds the game's code.** It's written to the working directory, currently next to the source. Write it to a scratch folder instead, for example `%TEMP%\bloodhound`. Keep it out of any repository you push.

---

## Shortest route to the milestone

1. **Bugs A and B.** Fix the stub fallback, the null descriptor and the duplicate `tlsDir`. Print the census.
2. **`Protect()`, `InstallCrashReporter()` and `Start()`.** You should then see `unimplemented: ...!...` lines, or a crash report.
3. **TLS (C1, C2 and the callbacks).** The first TLS problem will show up in step 2's output as a fault right after a `gs:[58h]` load. That's the cue to do this step.
4. **Work through the stub list.** Implement each import the title hits, through `g_own`, and run again.
