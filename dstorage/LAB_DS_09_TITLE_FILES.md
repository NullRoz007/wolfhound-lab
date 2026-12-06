# Lab DS-09: The title's own file calls

**Goal:** every function the title imports that takes a path translates the title's `G:\` and `T:\` paths to host paths, so the title finds its own files however it asks. Then run the title past the stop lab 08 traced.

**Time:** half a day.

**You'll touch:** `src/HLE/Files.cpp`, `DStorageTests.cpp`.

**Before you start:** lab 08 is done: you know *why* the title stops at `title+0x2237178`. Memory lab 10 gave you `Files.cpp` with `ReadFile`/`WriteFile`. Lab 02 gave you `HleHostPath`.

---

## Part 0: The story so far

Lab 08 ended with one sentence: **the title checks that one of its package files exists by asking Windows about its `G:` path, and nothing translates that path.**

DirectStorage's `OpenFile` already translates (lab 02), and so does everything that goes through it. But a title uses plain Win32 file functions too: to check that files exist, to read settings, to write saves and logs to `T:` (its temporary drive), and to list folders. Each of those goes straight to Windows today.

`HleHostPath` already knows the rules:

| Title path | Host path |
|---|---|
| `G:\...` | the title's folder (`HleSetTitleDir`) |
| `T:\...` | `%LOCALAPPDATA%\Wolfhound\temp\...`, made on first use |
| another drive letter this PC doesn't have | the title's folder |
| anything else (no drive, or a drive the PC has) | unchanged |

What's missing is calling it.

---

## Part 1: Which imports take a path?

From lab 08's census, the title imports these file functions from `api-ms-win-core-file-l1-1-0.dll` and `-l2-1-0.dll` (the API-set names of `kernel32`):

| Takes a path | Takes a handle (nothing to translate) |
|---|---|
| `CreateFileW` | `ReadFile`, `WriteFile` (lab 10 wraps these for the traps) |
| `GetFileAttributesW`, `GetFileAttributesA`, `GetFileAttributesExW` | `GetFileSizeEx`, `SetFilePointerEx`, `SetEndOfFile` |
| `SetFileAttributesW` | `FlushFileBuffers`, `GetFileTime`, `SetFileTime` |
| `FindFirstFileW` | `FindNextFileW`, `FindClose` |
| `CreateDirectoryW`, `RemoveDirectoryW`, `DeleteFileW` | |
| `MoveFileExW` (two paths) | |
| `GetDiskFreeSpaceExW` | |

and two from the C runtime, `api-ms-win-crt-filesystem-l1-1-0.dll`: **`_wstat64`** and **`remove`**. The C runtime calls Windows itself, below your bindings, so its path functions need wrapping too.

The handle column needs nothing: once `CreateFileW` opened the right file, the handle *is* the right file. The same goes for `FindNextFileW` after a translated `FindFirstFileW`.

> **Read your own census.** Another title (or a newer build of this one) may import `CreateFileA`, `FindFirstFileExW`, `CreateFile2` or `SetCurrentDirectoryW`. The rule is: **every** import that takes a path gets a wrapper. Run `wtrace.py imports` after you change the table, and look down the `host` column of the file DLLs for path-takers you missed.

---

## Part 2: The pattern

Every wrapper does three things:

```cpp
static DWORD WINAPI TitleGetFileAttributesW(const wchar_t *path) {
    DWORD a = GetFileAttributesW(HleHostPath(path).c_str());       // 1. translate, 2. call the host
    if (a == INVALID_FILE_ATTRIBUTES) LogMiss("GetFileAttributesW", path);   // 3. log a miss
    return a;
}
```

**1. Translate.** `HleHostPath` returns a `std::wstring`. Its `c_str()` lives until the end of the full expression, which covers the call.

**2. Call the host's function**, the one the import would have been bound to.

**3. Log misses, keeping the error.** A title that can't find a file usually copes: it was checking. But when it *doesn't* cope, the miss is the first thing you want to see. So log "not found" (and only that: "access denied" and friends are for the title to handle):

```cpp
static void LogMiss(const char *call, const wchar_t *path) {
    DWORD e = GetLastError();
    if (e == ERROR_FILE_NOT_FOUND || e == ERROR_PATH_NOT_FOUND)
        fprintf(stderr, "[file] %s(%ls) -> not found\n", call, path ? path : L"(null)");
    SetLastError(e);   // fprintf may change it; the title reads it next
}
```

The `SetLastError` matters. The title's next instruction may well be `GetLastError()` to decide what kind of failure it was. `fprintf` makes its own Windows calls, which can overwrite the last error. Lab 08's rule about HRESULTs applies here too: **titles branch on exact error codes.**

Log the **title's** path, not the host path. The title's path is what you'll search for in your notes, and what you'll compare with the next run.

---

## Part 3: The code

Add to `src/HLE/Files.cpp`, in `namespace HLE::Files`, after the lab 10 wrappers. Add `#include <cstdio>` and `#include <sys/stat.h>` at the top.

```cpp
// --- paths: the title names its files by console drive (G:\, T:\). Translate
// every path before Windows sees it, and log the ones that fail, which is how
// the next missing file shows up in the log.

static std::wstring Widen(const char *s) {
    if (!s) return L"";
    return std::wstring(s, s + strlen(s));   // the title's narrow paths are ASCII
}

static void LogMiss(const char *call, const wchar_t *path) {
    DWORD e = GetLastError();
    if (e == ERROR_FILE_NOT_FOUND || e == ERROR_PATH_NOT_FOUND)
        fprintf(stderr, "[file] %s(%ls) -> not found\n", call, path ? path : L"(null)");
    SetLastError(e);   // fprintf may change it; the title reads it next
}

static HANDLE WINAPI TitleCreateFileW(const wchar_t *path, DWORD access, DWORD share,
                                      SECURITY_ATTRIBUTES *sa, DWORD disposition,
                                      DWORD flags, HANDLE templ) {
    std::wstring host = HleHostPath(path);
    HANDLE h = CreateFileW(host.c_str(), access, share, sa, disposition, flags, templ);
    if (h == INVALID_HANDLE_VALUE) LogMiss("CreateFileW", path);
    return h;
}

static DWORD WINAPI TitleGetFileAttributesW(const wchar_t *path) {
    DWORD a = GetFileAttributesW(HleHostPath(path).c_str());
    if (a == INVALID_FILE_ATTRIBUTES) LogMiss("GetFileAttributesW", path);
    return a;
}

static DWORD WINAPI TitleGetFileAttributesA(const char *path) {
    std::wstring wide = Widen(path);
    DWORD a = GetFileAttributesW(HleHostPath(wide.c_str()).c_str());
    if (a == INVALID_FILE_ATTRIBUTES) LogMiss("GetFileAttributesA", wide.c_str());
    return a;
}

static BOOL WINAPI TitleGetFileAttributesExW(const wchar_t *path, GET_FILEEX_INFO_LEVELS level, void *info) {
    BOOL ok = GetFileAttributesExW(HleHostPath(path).c_str(), level, info);
    if (!ok) LogMiss("GetFileAttributesExW", path);
    return ok;
}

static BOOL WINAPI TitleSetFileAttributesW(const wchar_t *path, DWORD attributes) {
    return SetFileAttributesW(HleHostPath(path).c_str(), attributes);
}

static HANDLE WINAPI TitleFindFirstFileW(const wchar_t *pattern, WIN32_FIND_DATAW *data) {
    HANDLE h = FindFirstFileW(HleHostPath(pattern).c_str(), data);
    if (h == INVALID_HANDLE_VALUE) LogMiss("FindFirstFileW", pattern);
    return h;
}

static BOOL WINAPI TitleCreateDirectoryW(const wchar_t *path, SECURITY_ATTRIBUTES *sa) {
    return CreateDirectoryW(HleHostPath(path).c_str(), sa);
}

static BOOL WINAPI TitleRemoveDirectoryW(const wchar_t *path) {
    return RemoveDirectoryW(HleHostPath(path).c_str());
}

static BOOL WINAPI TitleDeleteFileW(const wchar_t *path) {
    return DeleteFileW(HleHostPath(path).c_str());
}

static BOOL WINAPI TitleMoveFileExW(const wchar_t *from, const wchar_t *to, DWORD flags) {
    return MoveFileExW(HleHostPath(from).c_str(), HleHostPath(to).c_str(), flags);
}

static BOOL WINAPI TitleGetDiskFreeSpaceExW(const wchar_t *dir, ULARGE_INTEGER *callerFree,
                                            ULARGE_INTEGER *total, ULARGE_INTEGER *totalFree) {
    std::wstring host = dir ? HleHostPath(dir) : std::wstring();
    return GetDiskFreeSpaceExW(dir ? host.c_str() : nullptr, callerFree, total, totalFree);
}

// the C runtime's own path calls go straight to the kernel too
static int __cdecl TitleWStat64(const wchar_t *path, struct _stat64 *st) {
    return _wstat64(HleHostPath(path).c_str(), st);
}

static int __cdecl TitleRemove(const char *path) {
    return _wremove(HleHostPath(Widen(path).c_str()).c_str());
}
```

Notes:
- **Narrow paths go to the wide host function.** `GetFileAttributesA` widens and calls `GetFileAttributesW`; `remove` calls `_wremove`. Then a host folder whose name isn't in the ANSI code page still works.
- **`GetDiskFreeSpaceExW` accepts null**, meaning "the current drive". Keep that: don't translate a null into `L""`.
- **The CRT wrappers are `__cdecl`**, not `WINAPI`. On x64 the two are the same convention, but writing the right one documents what the import is.

### The table

Replace the table at the bottom of `Files.cpp`:

```cpp
// The title imports these from the API-set names. ReadFile and WriteFile keep
// their kernel32 entries from memory lab 10.
extern const HleExport filesExports[] = {
    {"kernel32.dll",                         "ReadFile",             (void *)&TitleReadFile},
    {"kernel32.dll",                         "WriteFile",            (void *)&TitleWriteFile},
    {"api-ms-win-core-file-l1-1-0.dll",      "ReadFile",             (void *)&TitleReadFile},
    {"api-ms-win-core-file-l1-1-0.dll",      "WriteFile",            (void *)&TitleWriteFile},
    {"api-ms-win-core-file-l1-1-0.dll",      "CreateFileW",          (void *)&TitleCreateFileW},
    {"api-ms-win-core-file-l1-1-0.dll",      "GetFileAttributesW",   (void *)&TitleGetFileAttributesW},
    {"api-ms-win-core-file-l1-1-0.dll",      "GetFileAttributesA",   (void *)&TitleGetFileAttributesA},
    {"api-ms-win-core-file-l1-1-0.dll",      "GetFileAttributesExW", (void *)&TitleGetFileAttributesExW},
    {"api-ms-win-core-file-l1-1-0.dll",      "SetFileAttributesW",   (void *)&TitleSetFileAttributesW},
    {"api-ms-win-core-file-l1-1-0.dll",      "FindFirstFileW",       (void *)&TitleFindFirstFileW},
    {"api-ms-win-core-file-l1-1-0.dll",      "CreateDirectoryW",     (void *)&TitleCreateDirectoryW},
    {"api-ms-win-core-file-l1-1-0.dll",      "RemoveDirectoryW",     (void *)&TitleRemoveDirectoryW},
    {"api-ms-win-core-file-l1-1-0.dll",      "DeleteFileW",          (void *)&TitleDeleteFileW},
    {"api-ms-win-core-file-l1-1-0.dll",      "GetDiskFreeSpaceExW",  (void *)&TitleGetDiskFreeSpaceExW},
    {"api-ms-win-core-file-l2-1-0.dll",      "MoveFileExW",          (void *)&TitleMoveFileExW},
    {"api-ms-win-crt-filesystem-l1-1-0.dll", "_wstat64",             (void *)&TitleWStat64},
    {"api-ms-win-crt-filesystem-l1-1-0.dll", "remove",               (void *)&TitleRemove},
};
extern const size_t filesExportsCount = sizeof(filesExports) / sizeof(filesExports[0]);
```

The DLL name must be the one the **title** imports from, because `HleFind` compares it (case-insensitively) with the import's. Write each entry out: `wtrace.py imports` finds your tables by searching for `{"dll", "function"` pairs, and a macro hides them from it.

---

## Part 4: Cases this title doesn't need yet

The wrappers above cover what this title calls. A complete file layer also handles cases this title hasn't needed yet, and you'll want them when it does:

- **More path forms.** `G:/x` and `G:\x` both work with `HleHostPath` (Windows accepts `/`), but `G:` alone (the drive's current folder) and `\\?\G:\x` (the "verbatim" prefix that lifts the 260-character limit) don't. A complete layer recognises all four.
- **Long paths.** A title folder deep in your file system, plus the title's own long relative paths, can pass 260 characters. A complete layer switches to the `\\?\` form past that length, and then has to tidy `/`, `.` and `..` itself, because the verbatim form turns off Windows' own tidying.
- **Narrow functions with no wide twin:** `CreateFileA` (Bink, the video library, opens files this way), `DeleteFileA`, `SetCurrentDirectoryA`.
- **`FindFirstFileExW`**, **`GetDiskFreeSpaceW`** (which wants a volume root: a drive letter's folder answers for the host volume it's on), and **`SetCurrentDirectoryW`**.
- **Drive letters chosen to avoid the host's.** If your PC has a `G:` drive, a path the title builds on `G:` must still mean the title's folder. `HleHostPath` already does that for `G:` and `T:`, and a complete layer can also mount extra folders at free letters.

None of these are in this lab because this title doesn't call them yet. When a `[missing]` line or a lab 08 trace says otherwise, start from this list.

---

## Part 5: Tests

The tests call the functions the way the title does: through the address the **binder** would give it, from `HleFind`. Add this class to `DStorageTests.cpp`, after `LabDs07HotCache`, or `LabDs06Workers` if you skipped lab 07. It uses the file's `TitleFile`, `Pattern` and `TestDir` helpers. `TestDir` also points `HleSetTitleDir` at the test folder, so `G:` means that folder. Add `#include <sys/stat.h>` at the top.

```cpp
// Lab 09: the title's own file calls, through the functions the loader binds.
TEST_CLASS(LabDs09TitleFiles) {
  // What the title's import of `function` is bound to.
  template <typename Fn> static Fn Bound(const char *dll, const char *function) {
    void *p = HleFind(dll, function);
    Assert::IsNotNull(p, L"the import is ours");
    return (Fn)p;
  }
  static constexpr const char *FILE_L1 = "api-ms-win-core-file-l1-1-0.dll";

 public:
  TEST_METHOD(AttributesOfAGDriveFile) {
    TitleFile("lab09.bin", Pattern(100));
    auto attributes = Bound<DWORD(WINAPI *)(const wchar_t *)>(FILE_L1, "GetFileAttributesW");
    Assert::AreNotEqual(INVALID_FILE_ATTRIBUTES, attributes(L"G:\\lab09.bin"));
    Assert::AreNotEqual(INVALID_FILE_ATTRIBUTES, attributes(L"G:/lab09.bin"), L"forward slashes too");
    Assert::AreEqual(INVALID_FILE_ATTRIBUTES, attributes(L"G:\\no-such-file.bin"));
    Assert::AreEqual(DWORD(ERROR_FILE_NOT_FOUND), GetLastError(), L"the error survives our logging");
  }

  TEST_METHOD(NarrowPathsToo) {
    TitleFile("lab09.bin", Pattern(100));
    auto attributes = Bound<DWORD(WINAPI *)(const char *)>(FILE_L1, "GetFileAttributesA");
    Assert::AreNotEqual(INVALID_FILE_ATTRIBUTES, attributes("G:\\lab09.bin"));
  }

  TEST_METHOD(CreateFileReadsAGDriveFile) {
    auto bytes = Pattern(5000, 9);
    std::wstring path = TitleFile("lab09-read.bin", bytes);
    auto create = Bound<HANDLE(WINAPI *)(const wchar_t *, DWORD, DWORD, SECURITY_ATTRIBUTES *, DWORD, DWORD,
                                         HANDLE)>(FILE_L1, "CreateFileW");
    HANDLE f = create(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, 0, nullptr);
    Assert::IsTrue(f != INVALID_HANDLE_VALUE);
    std::vector<uint8_t> back(bytes.size());
    DWORD n = 0;
    ReadFile(f, back.data(), DWORD(back.size()), &n, nullptr);
    CloseHandle(f);
    Assert::IsTrue(back == bytes);
  }

  TEST_METHOD(FindSeesTheTitleFolder) {
    TitleFile("lab09-find.bin", Pattern(10));
    auto find = Bound<HANDLE(WINAPI *)(const wchar_t *, WIN32_FIND_DATAW *)>(FILE_L1, "FindFirstFileW");
    WIN32_FIND_DATAW data;
    HANDLE h = find(L"G:\\lab09-find.*", &data);
    Assert::IsTrue(h != INVALID_HANDLE_VALUE);
    FindClose(h);
    Assert::AreEqual(L"lab09-find.bin", data.cFileName);
  }

  TEST_METHOD(TheTempDriveIsAFolderOfOurs) {
    auto makeDir = Bound<BOOL(WINAPI *)(const wchar_t *, SECURITY_ATTRIBUTES *)>(FILE_L1, "CreateDirectoryW");
    auto removeDir = Bound<BOOL(WINAPI *)(const wchar_t *)>(FILE_L1, "RemoveDirectoryW");
    auto attributes = Bound<DWORD(WINAPI *)(const wchar_t *)>(FILE_L1, "GetFileAttributesW");
    removeDir(L"T:\\lab09");   // left over from an earlier run, or not
    Assert::IsTrue(makeDir(L"T:\\lab09", nullptr) != FALSE);
    Assert::IsTrue((attributes(L"T:\\lab09") & FILE_ATTRIBUTE_DIRECTORY) != 0);
    Assert::IsTrue(removeDir(L"T:\\lab09") != FALSE);
  }

  TEST_METHOD(TheRuntimesStatToo) {
    TitleFile("lab09.bin", Pattern(100));
    auto stat = Bound<int(__cdecl *)(const wchar_t *, struct _stat64 *)>("api-ms-win-crt-filesystem-l1-1-0.dll",
                                                                          "_wstat64");
    struct _stat64 st = {};
    Assert::AreEqual(0, stat(L"G:\\lab09.bin", &st));
    Assert::AreEqual(100LL, (long long)st.st_size);
  }
};
```

`AttributesOfAGDriveFile` checks the last error **after** a miss, which `LogMiss` printed about. Remove the `SetLastError` line and watch whether it still passes on your machine. It may: whether `fprintf` disturbs the last error depends on the C runtime's buffering. The line is there for the time it does.

---

## Part 6: The title

Run the title. The end of the log now reads:

```
[file] GetFileAttributesW(<Wolfhound's folder>\xgameruntime.dll) -> not found
[pass] DStorageGetFactory -> S_OK
[pass] dstorage SetStagingBufferSize(0x2000000) -> S_OK
[pass] dstorage OpenTitleFile(G:\...) -> S_OK
... twelve OpenTitleFile lines in all, one per package file ...
[pass] XMemAllocatePhysicalPages(flags 0x280, count 11360, pages ...) -> TRUE
[stub] D3D12XboxCreateDevice(adapter 0000000000000000, parameters ..., riid ..., device ...) -> E_NOTIMPL

========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x19f4f58
  rax 0000000000000000 rbx 0000000000000000 rcx 0000000080004001 ...
```

Read it line by line:
- **The first `[file]` line** is the GDK runtime's loader stub checking for `xgameruntime.dll` next to the executable. That's a path with no drive letter: the folder Wolfhound runs from. It's a harmless miss, because the stub then loads the system's copy (lab 08, Part 8.2).
- **The old stop is gone.** The package check passed, and the title went on to the start-up work it was guarding.
- **DirectStorage opens files for real:** one `OpenTitleFile` per package. Labs 02–07 now run against the title, not just against tests.
- **Physical pages** (memory lab 03) are allocated, 11,360 of them: 710 MiB.
- **`D3D12XboxCreateDevice`** is called, and the memory-lab stub refuses it with `E_NOTIMPL`. The title stops, with `E_NOTIMPL` still in `rcx` (lab 08, exercise 8.4).

The title wants its GPU. That's the **GPU layer**, the third of RESEARCH.md's four pieces, and the GPU labs start there.

---

## Exercises

**9.1** Why does `TitleMoveFileExW` translate both paths, when a title would surely only move files within one drive?

**9.2** `FindNextFileW` isn't wrapped. How does it still return files from the title's folder?

**9.3** A title calls `CreateFileW(L"G:\\save\\slot0.dat", GENERIC_WRITE, ...)`. Where does the file go, and why might that be a problem on a real install?

---

## Done when

- [ ] every path-taking import the title has goes through `HleHostPath`;
- [ ] misses are logged with the title's path, and the last error survives;
- [ ] all 6 `LabDs09` tests pass, along with the earlier ones;
- [ ] the title gets past `title+0x2237178`, opens its packages through DirectStorage, and stops in `D3D12XboxCreateDevice`.

---

## Answers

<details>
<summary>Exercise 9.1</summary>

Because "within one drive" is the title's view, not the host's. `MoveFileExW(L"T:\\tmp.dat", L"T:\\save.dat", ...)` is a rename on the title's temporary drive. If you translated only the first path, Windows would be asked to move a file from your temp folder to a file called `T:\save.dat`, on a drive that doesn't exist (or worse, does). Every path argument of every call gets translated, with no exceptions.
</details>

<details>
<summary>Exercise 9.2</summary>

`FindFirstFileW` returns a **search handle** for the translated folder, and `FindNextFileW` only takes that handle. The handle already knows which host folder it's searching. Paths are translated once, where they enter. The same reasoning covers `ReadFile` after `CreateFileW`.
</details>

<details>
<summary>Exercise 9.3</summary>

`G:` is the title's folder, so the file goes next to the game's executable. On the console, `G:` is the installed package and **read-only**: titles write saves through XGameSave and temporary files to `T:`, not to `G:`. So a title writing to `G:` is unusual, and it's a hint that it expects the write to fail (and branches on that). On a PC, the folder may be writable, and the title then sees success where the console would have refused. If a trace ever leads here, the fix is to make writes to `G:` fail with `ERROR_ACCESS_DENIED`, as the console does, not to make them work.
</details>
