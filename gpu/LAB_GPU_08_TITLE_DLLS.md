# Lab GPU-08: The title's own DLLs

**Goal:** the title ships DLLs beside its executable: its own copies of the C++ runtime, a ray-tracing helper, an upscaler loader, an HTTP client. Some import console libraries, which Windows' loader can't find. Map them with **our** loader, so their imports bind through HLE exactly as the title's do, give them their thread-local storage, and start them.

**Time:** 1 day.

**You'll touch:** `include/PEMapper.h`, `src/PE/PEMapper.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 07 is done. You have the loader labs' `PEMapper` (mapping, binding, protection, TLS through a stand-in DLL) and `HleHostPath` from DirectStorage lab 02.

---

## Part 0: The stop

The log before the stop is full of lines like these, for functions of DLLs the title imports:

```
[missing] XboxBvhBuilder.dll!... called -> 0
[missing] amd_fidelityfx_loader_xbox.dll!... called -> 0
```

The binder's last resort, `LoadLibraryA`, failed for them, so every import became a stub that returns 0. The files are right there, in the title's folder. Two reasons Windows can't use them:

1. **They aren't on its search path.** Windows looks beside *our* executable, not the title's.
2. **They import console libraries.** `XboxBvhBuilder.dll` imports `d3d12_xs.dll`, which exists only as our HLE table. Even found, Windows' loader would fail to bind it.

The fix is the one the loader labs used for the executable itself: **map them ourselves**, and bind their imports through `ResolveImport`, so HLE answers first. Their own imports of the title's other DLLs come back here too, so a whole tree of DLLs maps itself.

The title ships its C++ runtime too (`MSVCP140.dll`, `VCRUNTIME140.dll`, `VCRUNTIME140_1.dll`). Map those as well: the title's code and its runtime were built together, and the host's newer runtime isn't guaranteed to match it.

---

## Part 1: Exports

To bind an import from a DLL we mapped, we need its exports, and `GetProcAddress` can't read them: Windows never loaded the image, so it doesn't know it's there (the same reason as memory lab 02's `HleTitleExport`). Read the export directory:

```cpp
// An export of this mapped image, by name or ordinal; null if it has none
// (or forwards it elsewhere).
void *PEMapper::Export(const char *name, WORD ordinal, bool isOrdinal) const {
  uint8_t *base = static_cast<uint8_t *>(mappedBase);
  IMAGE_DATA_DIRECTORY dir = image.directories[IMAGE_DIRECTORY_ENTRY_EXPORT];
  if (!dir.VirtualAddress) return nullptr;
  auto *exports = reinterpret_cast<IMAGE_EXPORT_DIRECTORY *>(base + dir.VirtualAddress);
  auto *names = reinterpret_cast<uint32_t *>(base + exports->AddressOfNames);
  auto *ordinals = reinterpret_cast<uint16_t *>(base + exports->AddressOfNameOrdinals);
  auto *functions = reinterpret_cast<uint32_t *>(base + exports->AddressOfFunctions);
  uint32_t index = UINT32_MAX;
  if (isOrdinal) {
    index = ordinal - exports->Base;
  } else {
    for (uint32_t i = 0; i < exports->NumberOfNames && index == UINT32_MAX; i++)
      if (strcmp(reinterpret_cast<const char *>(base + names[i]), name) == 0) index = ordinals[i];
  }
  if (index >= exports->NumberOfFunctions) return nullptr;
  uint32_t rva = functions[index];
  if (rva >= dir.VirtualAddress && rva < dir.VirtualAddress + dir.Size) return nullptr;   // forwarded
  return base + rva;
}
```

An import names its function or gives an **ordinal**, a number. Ordinals count from the directory's `Base`, so ordinal `Base` is function 0. A name is looked up in the sorted name table, which maps to an index into the function table through the name-ordinal table.

**Forwarded exports** are the trap: an export whose address points *inside the export directory itself* isn't code. It's a string like `"NTDLL.RtlAllocateHeap"`, naming the real function in another DLL. Return null for those, and the import falls back to a stub; jumping to the string would execute text.

In `PEMapper.h`, add to the public members:

```cpp
  bool isDll = false;   // a DLL the title ships: its TLS index is written, not patched
  void *Export(const char *name, WORD ordinal, bool isOrdinal) const;
  void Start();
```

---

## Part 2: Mapping a DLL

```cpp
// A DLL the title ships beside its executable: mapped like the executable,
// so its own imports bind through HLE as the title's do (Windows' loader
// can't: some import console DLLs). Mapped once, the first time it's needed.
// Null if the title has no such file.
static PEMapper *TitleDll(const char *name) {
  static std::map<std::string, PEMapper *> mapped;
  std::string key(name);
  std::transform(key.begin(), key.end(), key.begin(), [](char c) { return char(tolower(c)); });
  auto it = mapped.find(key);
  if (it != mapped.end()) return it->second;
  mapped[key] = nullptr;   // a DLL importing one being mapped gets Windows' loader instead
  std::wstring title(L"G:\\");
  for (const char *c = name; *c; c++) title += wchar_t(*c);
  std::wstring host = HLE::HleHostPath(title.c_str());
  std::string path(host.begin(), host.end());
  if (GetFileAttributesA(path.c_str()) == INVALID_FILE_ATTRIBUTES) return nullptr;
  printf("\n[loader] mapping the title's %s\n", name);
  auto *dll = new PEMapper(PELoader::Resolve(path.c_str()));
  dll->isDll = true;
  dll->tlsDllName = _strdup(("wolfhound_tls_" + key).c_str());
  dll->Allocate();
  dll->MapImage();
  dll->Bind();
  dll->PrepareTLS();
  dll->Protect();
  dll->RunTlsCallbacks();
  dll->Start();
  mapped[key] = dll;
  return dll;
}
```

`#include "PELoader.h"`, `<algorithm>` and `<map>` at the top of `PEMapper.cpp`.

The steps are the executable's, in the same order, except the last:

| Step | The executable | A DLL |
|---|---|---|
| `Allocate`, `MapImage` | at its preferred base or anywhere | the same |
| `Bind` | imports through `ResolveImport` | the same: this is the point |
| `PrepareTLS` | patches the code's TLS loads | writes the slot into its index variable (Part 3) |
| `Protect`, `RunTlsCallbacks` | | the same |
| start | `StartImage`: the entry point, never returns | `Start`: `DllMain(DLL_PROCESS_ATTACH)`, returns |

A DLL is mapped **once**, the first time any image imports from it, and the map is keyed by its lower-cased name: imports spell DLL names in any case.

**Cycles.** Before mapping a DLL, its entry is set to null. If something the DLL imports imports it back while it's being mapped, the lookup finds null, and that import goes to `LoadLibraryA` instead of recursing forever. The title's DLLs don't import each other in a cycle, but its runtime DLLs import each other, and order matters.

**Paths.** The title's DLLs are at `G:\` (its own drive), which `HleHostPath` turns into the host folder. The path goes narrow for `PELoader::Resolve`; the title's file names are ASCII. (The compiler warns about the narrowing `std::string(host.begin(), host.end())`; for these names it's exact.)

Then `ResolveImport` tries title DLLs after HLE and before Windows:

```cpp
uintptr_t PEMapper::ResolveImport(const char *dllName, const char *functionName, WORD ordinal, bool isOrdinal) {
  std::string byOrdinal = "#" + std::to_string(ordinal);
  if (void *ours = HleFind(dllName, isOrdinal ? byOrdinal.c_str() : functionName)) {
    ownCount++; // add `size_t ownCount = 0;` to PEMapper.h
    return reinterpret_cast<uintptr_t>(ours);
  }

  if (PEMapper *dll = TitleDll(dllName)) {
    if (void *function = dll->Export(functionName, ordinal, isOrdinal)) return reinterpret_cast<uintptr_t>(function);
    stubCount++;
    return reinterpret_cast<uintptr_t>(MakeStub(dllName, functionName, ordinal));
  }

  HMODULE module = LoadLibraryA(dllName);
```

An import of a function the DLL doesn't export (or forwards) gets a stub, so it shows up in the log as `[missing]` like any other.

---

## Part 3: Thread-local storage for a DLL

The loader labs gave the executable thread-local storage with a trick: build a stand-in DLL from the image's TLS template, let Windows load it so Windows allocates a TLS slot and initializes every thread's copy, and then **patch** every TLS load in the executable's code to use that slot.

A DLL reads its slot differently. Its code doesn't hard-code slot 0 the way an executable's does; it reads the slot number from its **index variable** (`_tls_index`, the address in the TLS directory's `AddressOfIndex`), which the loader writes. So for a DLL there's nothing to patch: write the slot Windows gave the stand-in into the DLL's own index variable.

`PrepareTLS` gets two changes. At the top, a DLL with no TLS has nothing to prepare:

```cpp
  if (isDll && !image.directories[IMAGE_DIRECTORY_ENTRY_TLS].VirtualAddress) return;
```

and after the stand-in is loaded and its slot read:

```cpp
  // A DLL's code reads its slot from its index variable: write the slot there.
  if (isDll) {
    *originalIndexAddress = tlsIndex;
    printf("TLS: slot %lu\n", tlsIndex);
    return;
  }
```

Each DLL gets a stand-in of its own: `tlsDllName` is set per DLL in `TitleDll` (`wolfhound_tls_<name>`). Windows gives each loaded module its own slot, so two DLLs never share one.

---

## Part 4: Starting a DLL

```cpp
// A DLL's entry point, as Windows' loader would call it after mapping.
void PEMapper::Start() {
  uint8_t *base = static_cast<uint8_t *>(mappedBase);
  auto *nt = reinterpret_cast<IMAGE_NT_HEADERS *>(base + reinterpret_cast<IMAGE_DOS_HEADER *>(base)->e_lfanew);
  if (!nt->OptionalHeader.AddressOfEntryPoint) return;
  auto entry = reinterpret_cast<BOOL(WINAPI *)(HINSTANCE, DWORD, void *)>(base + nt->OptionalHeader.AddressOfEntryPoint);
  BOOL ok = entry(reinterpret_cast<HINSTANCE>(base), DLL_PROCESS_ATTACH, nullptr);
  printf("DLL entry -> %d\n", ok);
}
```

`DllMain` runs the DLL's C runtime start-up (its global constructors) and the DLL's own initialization. It's called once, with the image's base as its module handle. A DLL that returns `FALSE` failed to initialize; the log shows it, and its exports would misbehave.

---

## Part 5: Run it

```
[loader] mapping the title's VCRUNTIME140.dll
TLS: slot 12
DLL entry -> 1
[loader] mapping the title's MSVCP140.dll
TLS: slot 14
DLL entry -> 1
[loader] mapping the title's XboxBvhBuilder.dll
DLL entry -> 1
[loader] mapping the title's amd_fidelityfx_loader_xbox.dll
DLL entry -> 1
[loader] mapping the title's libHttpClient.GDK.dll
DLL entry -> 1
```

Every DLL maps, binds, gets its TLS slot where it has thread-local data, and starts. The `[missing]` lines for their imports are gone.

The title goes on to record its first real frame's work: clears, memory writes, upload memory, and draws. Lab 02's list answers only a handful of slots. That's lab 09.

---

## Part 6: Tests

These map real DLLs from `System32` with the mapper, without binding or starting them, and check the export lookup.

```cpp
// GPU lab 08: the title's own DLLs.
TEST_CLASS(LabGpu08TitleDlls) {
  static PE::PEMapper *Mapped(const char *path) {
    auto *m = new PE::PEMapper(PE::PELoader::Resolve(path));
    m->Allocate();
    m->MapImage();
    return m;
  }

 public:
  TEST_METHOD(ExportsAreFoundByName) {
    PE::PEMapper *m = Mapped("C:\\Windows\\System32\\version.dll");
    void *f = m->Export("GetFileVersionInfoW", 0, false);
    Assert::IsNotNull(f);
    uint8_t *base = (uint8_t *)m->mappedBase;
    Assert::IsTrue((uint8_t *)f > base && (uint8_t *)f < base + m->mappedSize, L"inside the mapped image");
    Assert::IsNull(m->Export("NoSuchFunction", 0, false));
  }

  TEST_METHOD(OrdinalsCountFromTheBase) {
    PE::PEMapper *m = Mapped("C:\\Windows\\System32\\version.dll");
    uint8_t *base = (uint8_t *)m->mappedBase;
    auto *nt = (IMAGE_NT_HEADERS *)(base + ((IMAGE_DOS_HEADER *)base)->e_lfanew);
    auto *exports = (IMAGE_EXPORT_DIRECTORY *)(base +
                    nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_EXPORT].VirtualAddress);
    auto *names = (uint32_t *)(base + exports->AddressOfNames);
    auto *ordinals = (uint16_t *)(base + exports->AddressOfNameOrdinals);
    const char *first = (const char *)(base + names[0]);
    WORD ordinal = WORD(exports->Base + ordinals[0]);
    Assert::IsTrue(m->Export(first, 0, false) == m->Export(nullptr, ordinal, true));
  }

  TEST_METHOD(ForwardedExportsAreRefused) {
    PE::PEMapper *m = Mapped("C:\\Windows\\System32\\kernel32.dll");
    Assert::IsNull(m->Export("HeapAlloc", 0, false), L"kernel32 forwards it to ntdll: a string, not code");
    Assert::IsNotNull(m->Export("CreateFileW", 0, false));
  }
};
```

The mapped images are never freed: a test process maps them once. Add `#include "PEMapper.h"` and `#include "PELoader.h"` to `GpuTests.cpp`.

---

## Exercises

**8.1** `TitleDll` is tried *after* `HleFind`. What would go wrong if it were tried first, for the title's own `MSVCP140.dll`?

**8.2** A title DLL imports `kernel32.dll!HeapAlloc`. Follow it through `ResolveImport`. Does it ever reach `Export`'s forwarding check?

**8.3** Why can't a DLL's TLS loads be patched the way the executable's are?

**8.4** `DllMain` of a title DLL creates a thread. When does that thread run, relative to the title's own start?

---

## Done when

- [ ] imports from the title's own DLLs bind to those DLLs, mapped by our loader;
- [ ] forwarded exports fall back to stubs instead of jumping into text;
- [ ] each DLL with TLS gets its own slot in its index variable;
- [ ] each DLL's entry point runs once and returns 1;
- [ ] the title stops at list commands;
- [ ] all `LabGpu08` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 8.1</summary>

Nothing different for `MSVCP140.dll` itself (HLE doesn't answer its functions), but for any library both HLE and a title DLL provide, the title DLL would win: its code would run instead of ours. Where we answer a function, it's because the title's own implementation can't work on the host (a console library underneath). HLE first keeps that true everywhere.
</details>

<details>
<summary>Exercise 8.2</summary>

No. `kernel32.dll` isn't a title DLL (there's no such file in the title's folder), so `TitleDll` returns null and the import goes to `LoadLibraryA` and `GetProcAddress`, which follow forwards themselves. The forwarding check matters for the title's own DLLs, some of which forward exports to each other or to the runtime.
</details>

<details>
<summary>Exercise 8.3</summary>

An executable's compiler knows its TLS slot is 0 (the executable's is always first), so its TLS loads use slot 0 directly, and the loader labs patch those loads to use the slot Windows actually gave. A DLL's slot is only known at load time, so its compiler emits code that reads `_tls_index` every time. There's no constant to patch; there's a variable to fill.
</details>

<details>
<summary>Exercise 8.4</summary>

At once, in parallel with the rest of the mapping: Windows doesn't hold new threads back for our loader the way it holds them for its own loader lock. Mapping happens during the executable's binding, before `StartImage`, so the DLL's thread can run before the title's own code has started. A well-behaved `DllMain` doesn't rely on its caller; the title's DLLs only start helper threads that wait for work.
</details>
