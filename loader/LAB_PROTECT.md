# Lab: give the mapped image its real page protections (`Protect()`)

**Goal:** after `Bind()` and `PrepareTLS()`, every part of the mapped title has the access Windows would have given it: code executable, constants read-only, data writable. Nothing is left as one big `PAGE_READWRITE` block.

**Time:** 1–1.5 hours.

**You'll touch:** `PEMapper.h`, `PEMapper.cpp`, `Wolfhound.cpp`.

**Before you start:**
- `Allocate`, `MapImage`, `Bind` and `PrepareTLS` run.
- The TLS self-test passes.

When you're done:
- `Protect()` sets each section's protection from its flags;
- `PrintProtections()` shows the result, region by region;
- a probe proves that `.text` executes but can't be written, `.rdata` can be read but not written, and `.data` can't be executed.

---

## Part 0: Background

### Why `Allocate` isn't enough

`Allocate` asks for the whole image as `PAGE_READWRITE`. That was right while you were copying sections in and patching them. But the CPU checks every instruction fetch against the page's protection. With **DEP** (Data Execution Prevention), which is always on for 64-bit processes, executing from a page without an execute right raises an access violation. So the moment `Start()` jumps to the entry point, the title crashes on its first instruction.

Real protections help a second way too: they make bugs loud. A title (or Wolfhound) that writes into code or constants by mistake faults at the exact instruction, instead of silently corrupting something you'd find hours later.

### Where the protections come from

Each section header has a `Characteristics` field. Three of its bits are what we need:

| Flag | Value | Meaning |
|---|---|---|
| `IMAGE_SCN_MEM_EXECUTE` | `0x20000000` | can be executed |
| `IMAGE_SCN_MEM_READ` | `0x40000000` | can be read |
| `IMAGE_SCN_MEM_WRITE` | `0x80000000` | can be written |

`VirtualProtect` doesn't take bits, though. It takes one `PAGE_*` constant per call, so you turn the three bits into a constant:

| X | R | W | `PAGE_*` |
|---|---|---|---|
| ✓ | ✓ | ✓ | `PAGE_EXECUTE_READWRITE` |
| ✓ | ✓ |  | `PAGE_EXECUTE_READ` |
| ✓ |  | ✓ | `PAGE_EXECUTE_READWRITE` (there's no execute+write without read) |
| ✓ |  |  | `PAGE_EXECUTE` |
|  | ✓ | ✓ | `PAGE_READWRITE` |
|  | ✓ |  | `PAGE_READONLY` |
|  |  | ✓ | `PAGE_READWRITE` (no write-only either) |
|  |  |  | `PAGE_NOACCESS` |

> **Exercise 0.1:** look at the title's flags. Your `PrintSections()` already prints `Characteristics`. For each section, write down X/R/W from the top byte (`0x60000020` is `.text`-like: `0x40000000` read + `0x20000000` execute). Which section holds the **IAT**? Hint: compare `directories[IMAGE_DIRECTORY_ENTRY_IAT].VirtualAddress` with each section's range. Is that section writable?

---

## Part 1: The order matters

Three earlier steps write into the image:

| Step | Writes into | Usually which section |
|---|---|---|
| `MapImage` (relocations) | every pointer the image holds | all of them |
| `Bind` | the IAT | `.rdata`, **read-only** |
| `PrepareTLS` | `call` patches; `_tls_index` | `.text` (**not writable**); `.data` |

If `Protect()` ran before any of these, they'd write into read-only pages and fault. So the order in `PELoader::Resolve` is:

```cpp
peMapper.Allocate();
peMapper.MapImage();
peMapper.Bind();
peMapper.PrepareTLS();
peMapper.Protect();        // new: last write into the image is done
peMapper.PrintProtections(); // new: see the result
```

The Windows loader does it in the same order. It binds the IAT while the page is writable, then makes it read-only.

> **Question 1.1:** `PrepareTLS` patches `.text` and calls `FlushInstructionCache`. If `Protect()` were moved before `PrepareTLS`, what would happen at the first patch? (Answer at the end.)

---

## Part 2: Sizes and page rounding

Each section has two sizes:
- `SizeOfRawData`: the bytes in the file, rounded up to `FileAlignment` (usually 0x200).
- `Misc.VirtualSize`: the bytes in memory. It can be **larger** (e.g. `.bss`-style data that's zero-filled, with no bytes in the file) or **smaller** (the raw size was padded up).

Protect the larger of the two, so zero-filled tails are covered as well:

```cpp
size_t size = (std::max)(section.Misc.VirtualSize, section.SizeOfRawData);
```

(`(std::max)` in brackets: `windows.h` defines a `max` macro, unless `NOMINMAX` is defined before it is included.)

`VirtualProtect` works on whole **4 KiB pages**. It rounds the start down and the end up. That's safe here because the PE's `SectionAlignment` (usually 0x1000) puts each section on a page of its own, so no page is shared by two sections with different protections.

> **Exercise 2.1:** print `SectionAlignment` from the optional header (add it to `PEImage` in `LoadPE`, next to `sizeOfImage`). If it's **smaller** than 0x1000, sections can share a page, and the later `VirtualProtect` call wins for that page. Write down what you find. Expect 0x1000.

---

## Part 3: Write `Protect()`

`PEMapper.h`, in the `public:` section:

```cpp
  void Protect();
  void PrintProtections();
```

`PEMapper.cpp`:

```cpp
// The PAGE_* constant for a section's IMAGE_SCN_MEM_* bits (Part 0's table).
static DWORD PageProtection(DWORD characteristics) {
  bool x = characteristics & IMAGE_SCN_MEM_EXECUTE;
  bool r = characteristics & IMAGE_SCN_MEM_READ;
  bool w = characteristics & IMAGE_SCN_MEM_WRITE;
  if (x) return w ? PAGE_EXECUTE_READWRITE : r ? PAGE_EXECUTE_READ : PAGE_EXECUTE;
  return w ? PAGE_READWRITE : r ? PAGE_READONLY : PAGE_NOACCESS;
}

void PEMapper::Protect() {
  printf("\n========== PROTECT ==========\n");
  uint8_t *base = static_cast<uint8_t *>(mappedBase);
  DWORD old;

  // The headers: read-only, as Windows leaves them.
  VirtualProtect(base, image.sizeOfHeaders, PAGE_READONLY, &old);

  for (const IMAGE_SECTION_HEADER &section : image.sections) {
    size_t size = (std::max)(section.Misc.VirtualSize, section.SizeOfRawData);
    if (size == 0) continue;
    DWORD protection = PageProtection(section.Characteristics);
    VirtualProtect(base + section.VirtualAddress, size, protection, &old);
    printf("%-8.8s rva 0x%08X size 0x%08zX -> 0x%02lX\n", section.Name,
           section.VirtualAddress, size, protection);
  }

  // Code bytes were written (sections copied in, TLS loads patched):
  // the CPU must not run stale copies of them.
  FlushInstructionCache(GetCurrentProcess(), base, image.sizeOfImage);
}
```

The value printed is the `PAGE_*` constant in hex: `0x20` is `PAGE_EXECUTE_READ`, `0x02` is `PAGE_READONLY` and `0x04` is `PAGE_READWRITE`. The full list is in `winnt.h`.

**Run. Expect** one line per section. `.text` should be `0x20`, `.rdata` `0x02`, `.data` `0x04`.

> **Exercise 3.1:** `VirtualProtect` returns `FALSE` on failure. Temporarily wrap the call: `if (!VirtualProtect(...)) printf("  failed: %lu\n", GetLastError());`. Do any fail? Error 487 (`ERROR_INVALID_ADDRESS`) means the range runs past the allocation, so check your size against `sizeOfImage`. Remove the check again when every section succeeds.

---

## Part 4: See it with `VirtualQuery`

The printout above says what you *asked* for. `VirtualQuery` says what Windows actually *did*. It walks the allocation and reports runs of pages with equal protection (regions):

```cpp
void PEMapper::PrintProtections() {
  uint8_t *base = static_cast<uint8_t *>(mappedBase);
  uint8_t *end = base + image.sizeOfImage;
  printf("\n---------- regions ----------\n");
  for (uint8_t *at = base; at < end;) {
    MEMORY_BASIC_INFORMATION info;
    VirtualQuery(at, &info, sizeof(info));
    printf("rva 0x%08llX size 0x%08zX protect 0x%02lX\n",
           (unsigned long long)(at - base), info.RegionSize, info.Protect);
    at += info.RegionSize;
  }
}
```

**Run. Expect** one region per section (adjacent sections with the same protection merge into one region), with RVAs that line up with your section table.

> **Exercise 4.1:** compare the regions with your Part 3 printout.
>
> - Is there a region with protection `0x04` (read/write) where you expected `0x02` (read-only)? That's a section with the write bit. Find out which one; on many images it's `.data`, or a section holding both data and the IAT.
> - Is the last region's end exactly `sizeOfImage`?

---

## Part 5: Prove it with a probe

This is the real test: try each kind of access and see which ones fault. Windows' structured exceptions (`__try`/`__except`) catch an access violation and let you keep going. MSVC doesn't allow `__try` in a function that has C++ objects needing destructors, so the probe sits in a small function of its own:

```cpp
// 0: the access worked. 1: it faulted.
static int TryRead(volatile uint8_t *p) {
  __try { (void)*p; return 0; }
  __except (EXCEPTION_EXECUTE_HANDLER) { return 1; }
}

static int TryWrite(volatile uint8_t *p) {
  __try { uint8_t v = *p; *p = v; return 0; }   // writes back the same byte
  __except (EXCEPTION_EXECUTE_HANDLER) { return 1; }
}

static int TryExecute(uint8_t *p) {
  __try { reinterpret_cast<void (*)()>(p)(); return 0; }
  __except (EXCEPTION_EXECUTE_HANDLER) {
    // An execute fault, not some other crash inside whatever ran there.
    return GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? 1 : 2;
  }
}
```

**Careful with `TryExecute`.** If a page *is* executable, it really runs whatever bytes are there. So only call it on a page you've first filled with a `ret` (`0xC3`), or on pages you expect to fault. For `.text`, the read test plus the region printout is enough; don't execute random title code.

Now probe the sections. Add this to `PEMapper` (declare it in the header):

```cpp
void PEMapper::ProbeProtections() {
  uint8_t *base = static_cast<uint8_t *>(mappedBase);
  printf("\n---------- probe ----------\n");
  for (const IMAGE_SECTION_HEADER &section : image.sections) {
    if (!(section.Characteristics & (IMAGE_SCN_MEM_READ | IMAGE_SCN_MEM_EXECUTE)))
      continue;                                // NOACCESS: nothing to probe
    uint8_t *p = base + section.VirtualAddress;
    bool x = section.Characteristics & IMAGE_SCN_MEM_EXECUTE;
    printf("%-8.8s read %s  write %s  execute %s\n", section.Name,
           TryRead(p) ? "FAULT" : "ok   ",
           TryWrite(p) ? "FAULT" : "ok   ",
           x ? "(not run)" : (TryExecute(p) ? "FAULT" : "ok - WRONG"));
  }
}
```

The execute probe only runs on **non-executable** sections, where the right answer is a fault, so no title code is run by accident.

Call it after `PrintProtections()`. **Expect:**

```
.text    read ok     write FAULT  execute (not run)
.rdata   read ok     write FAULT  execute FAULT
.data    read ok     write ok     execute FAULT
```

> **Exercise 5.1:** run it under the debugger. Visual Studio stops on the first-chance access violation inside `TryWrite`, even though `__except` will handle it. Press F5 to continue. To stop it breaking, open Exception Settings (Debug → Windows → Exception Settings), find "Access violation" under Win32 Exceptions and untick it. Remember to tick it again afterwards, because you'll want it for the crash reporter lab.

> **Exercise 5.2:** comment out the `Protect()` call and run the probe again. What do the `.text` and `.rdata` lines say for `write`? Why is that worse than a crash? (Answer at the end.)

---

## Part 6: Things that will bite later

- **`Protect()` must stay the last write.** Anything you add later that writes into the mapped image before `Start()` has to come *before* `Protect()`, for example running the TLS callbacks' setup or hot-patching a function. Otherwise make that range writable again around the write with `VirtualProtect`, and restore it after.
- **Writable code sections (`PAGE_EXECUTE_READWRITE`).** Some images have them. That's legal; leave them as the flags say.
- **Imports into Wolfhound's stubs** live in your stub pool, which is already `PAGE_EXECUTE_READWRITE`. `Protect()` doesn't touch it.
- **TLS thunks** (from `AllocNear`) are in their own allocation too. Nothing here changes them.
- **The title may call `VirtualProtect` itself** on its own image later, through an import, e.g. to unprotect a table. That's fine: it's the same API on the same pages.

---

## Done when

- [ ] `Protect()` runs after `PrepareTLS()` in `Resolve`;
- [ ] `PrintProtections()` shows one region per section (or merged neighbours), ending at `sizeOfImage`;
- [ ] the probe shows `.text` read-only, `.rdata` read-only, and `.data` writable and not executable;
- [ ] with the debugger's access-violation break turned back on, the program reaches the end of `Resolve`.

Next: [the crash reporter, then `Start()`](LAB_CRASH_START.md).

---

## Answers

<details>
<summary>Question 1.1</summary>

The first patch (`c[0] = 0xE8` in `WriteCall`) writes into `.text`, which `Protect()` has just made `PAGE_EXECUTE_READ`. That's an access violation inside Wolfhound itself, before the title has run a single instruction.
</details>

<details>
<summary>Exercise 5.2</summary>

Both say `ok`: every page is still `PAGE_READWRITE` from `Allocate`, so writes into code and constants succeed silently. A stray write by the title, or a Wolfhound bug, would then corrupt code or constants without any fault, and the symptom would show up somewhere unrelated, much later. (`.data`'s execute probe still faults, because `PAGE_READWRITE` isn't executable either; the title's `.text` would fault the same way at `Start()`.)
</details>
