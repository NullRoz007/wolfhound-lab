# Lab DS 02: the factory, files and title paths

**Goal:** a real factory. It checks the interface the title asks for, accepts the staging-buffer size, opens the title's files from its `G:` drive, and makes status arrays and queues. By the end, the title gets through DirectStorage's setup and stops in a different subsystem.

**Time:** about a day.

**You'll touch:** new `include/DStorage.h`, `src/HLE/DStorage.cpp`, `include/Hle.h`, `src/HLE/Hle.cpp`, `src/Wolfhound.cpp`, `DStorageTests.cpp`.

**Before you start:** lab 01 is done: the title logs `[missing] dstorage factory slot 8`.

---

## Part 0: Which factory?

`DStorageGetFactory(iid, out)` takes an **interface id**. Lab 01 ignored it and always handed back the factory. That works for this title, but it's worth checking. An IID names a *specific* set of slots, and the console's factory interface has had several versions. If a title ever asked for a different one, handing it our object would make it call slots that mean something else. That's a confusing crash much later. Refusing with `E_NOINTERFACE` and a log line makes the problem visible at the point it happens.

The id this title asks for is `{62959D11-D45F-4884-A0A3-F7862EA243AE}`. Start a header for DirectStorage's shapes:

```cpp
// include/DStorage.h
#pragma once
#include <Windows.h>
#include <cstddef>
#include <cstdint>

namespace HLE {
// The console's DirectStorage (XCRDAPI.dll): the shapes the title passes us.
namespace DStorage {

// The interface DStorageGetFactory is asked for.
// {62959D11-D45F-4884-A0A3-F7862EA243AE}
constexpr GUID FactoryId = {0x62959d11, 0xd45f, 0x4884, {0xa0, 0xa3, 0xf7, 0x86, 0x2e, 0xa2, 0x43, 0xae}};

// A queue's description.
struct QueueDesc {
  uint64_t sourceType;   // files or memory
  uint16_t capacity;     // how many requests and statuses it holds
  int8_t priority;       // -1 low, 0 normal, 1 high
  const char *name;
  uint64_t unknown;      // the title sets it to 1
};
static_assert(sizeof(QueueDesc) == 0x20, "the title's layout");

}  // namespace DStorage
}  // namespace HLE
```

Map the GUID's text to the initializer: the first group is `Data1`, the next two are `Data2` and `Data3`, and the last eight bytes are `Data4`, in the order written.

`QueueDesc` is the queue's description. The title fills one in and passes its address to `CreateQueue`. Look at its layout:

| Offset | Field | Size |
|---|---|---|
| 0x00 | `sourceType` | 8 |
| 0x08 | `capacity` | 2 |
| 0x0A | `priority` | 1 |
| 0x0B | *(padding)* | 5 |
| 0x10 | `name` | 8 |
| 0x18 | `unknown` | 8 |

The compiler puts 5 bytes of padding after `priority`, because `name` is a pointer and pointers sit at multiples of 8. The console's compiler follows the same rule, so declaring the fields in the title's order and letting the compiler pad gives the title's layout. The `static_assert` checks that at compile time: if you ever reorder a field, the build fails rather than the title misreading your structure.

---

## Part 1: The title's drives

The title opens its files by console paths: `G:\...` for its own package, `T:\...` for temporary storage. The console mounts the title's package as drive **G:**. Your PC has no such drive, or worse, has a G: that's something else entirely. So every path the title gives you has to be translated to a path on this PC before Windows sees it:

| The title writes | Means | On this PC |
|---|---|---|
| `G:\data\x.rpf` | its own files | the folder the executable is in, `A:\Game\GameDump\data\x.rpf` |
| `T:\cache\y` | temporary storage | `%LOCALAPPDATA%\Wolfhound\temp\cache\y` |
| `Q:\...`, a drive this PC lacks | (other console drives) | the title's folder |
| `C:\Windows`, no drive letter | a real PC path | unchanged |

Paths are **wide strings**: `const wchar_t *`, UTF-16, written `L"G:\\..."` in C++. Windows' `...W` functions (like `CreateFileW`) take them, and so does the console's DirectStorage.

```cpp
// include/Hle.h: add #include <string> at the top, and these inside namespace HLE

// The folder the title's executable is in: what its G: drive means.
void HleSetTitleDir(const char *exePath);

// A path as the title wrote it (G:\..., T:\...), as a path on this PC.
std::wstring HleHostPath(const wchar_t *path);
```

```cpp
// src/HLE/Hle.cpp: add #include <cwctype> (for towupper), and these at the
// end, inside namespace HLE

// --- title paths
static std::wstring titleDir;

void HleSetTitleDir(const char *exePath) {
  std::string dir(exePath);
  dir.resize(dir.find_last_of("\\/"));    // drop "\game.exe"
  titleDir.assign(dir.begin(), dir.end()); // the path is plain ASCII
}

// The title's temporary drive, T:, is a folder of ours, made on first use.
static const std::wstring &TempDir() {
  static std::wstring dir = [] {
    wchar_t local[MAX_PATH];
    GetEnvironmentVariableW(L"LOCALAPPDATA", local, MAX_PATH);
    std::wstring d = std::wstring(local) + L"\\Wolfhound";
    CreateDirectoryW(d.c_str(), nullptr);   // fails harmlessly if it exists
    d += L"\\temp";
    CreateDirectoryW(d.c_str(), nullptr);
    return d;
  }();
  return dir;
}

std::wstring HleHostPath(const wchar_t *path) {
  if (!path) return L"";
  if (!path[0] || path[1] != L':') return path;    // no drive letter: as it is
  wchar_t drive = towupper(path[0]);
  const wchar_t *rest = path + 2;                  // "\folder\file", after "G:"
  if (drive == L'G') return titleDir + rest;       // the title's own files
  if (drive == L'T') return TempDir() + rest;      // its temporary storage
  wchar_t root[] = {path[0], L':', L'\\', 0};
  if (GetDriveTypeW(root) == DRIVE_NO_ROOT_DIR) return titleDir + rest;   // a drive this PC lacks
  return path;
}
```

Notes:
- **`titleDir.assign(dir.begin(), dir.end())`** converts `char` to `wchar_t` one character at a time. That's only correct for plain ASCII, which your path is. A path with accented letters would need `MultiByteToWideChar`.
- **G: always maps**, even if your PC has a G: drive. The fork only mapped drives the PC lacked, so on a PC with a real G:, the title's reads would have gone to the wrong disk.
- **`GetDriveTypeW` with `DRIVE_NO_ROOT_DIR`** means "no such drive here". It's how other console drive letters are caught.
- **The `static` local with a lambda** builds the temp folder path once, on first use, thread-safely: the same "magic static" as lab 01's factory.

Tell Hle where the title lives, in `main`, before anything binds:

```cpp
// src/Wolfhound.cpp
#include "Hle.h"
...
  const char *title = "A:\\Game\\GameDump\\game_scarlett_master.exe";
  HLE::HleSetTitleDir(title);   // the title's G: drive is this folder
  PEImage image = PELoader::Resolve(title);
```

> **Exercise 1.1:** what does `HleHostPath(L"g:\\Data\\x.rpf")` return? And `HleHostPath(L"data\\x.rpf")`?

---

## Part 2: Your objects' shape

Each DirectStorage object you make is a struct that **starts with** an `Objects::Object`. The title only ever reads the first 8 bytes (the table pointer), and the rest is yours:

```cpp
struct File {
  Objects::Object base;   // must be first
  HANDLE handle;
};
```

Why `Objects::Object base;` as the first *member*, and not `struct File : Objects::Object` (inheritance)? Both put the table pointer at offset 0 in practice. But a struct whose first member is a plain struct is "standard layout", and C++ *guarantees* that a pointer to it and a pointer to its first member are the same address. So the title's object pointer, a `File *`, and an `Objects::Object *` are all the same number. Your methods can take a `File *self` directly. With inheritance and more fields, the language promises less.

From here on, `DStorage.cpp` grows. Replace lab 01's version with this start:

```cpp
// src/HLE/DStorage.cpp
#define NOMINMAX   // <Windows.h>'s min/max macros would break std::min/std::max
#include "DStorage.h"
#include "Hle.h"
#include "Memory.h"
#include "Objects.h"
#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <deque>
#include <mutex>
#include <vector>

namespace HLE {
namespace DStorage {

struct File {
  Objects::Object base;
  HANDLE handle;
};

struct StatusArray {
  Objects::Object base;
  std::atomic<HRESULT> *entries;
  uint32_t count;
};

struct Queue {
  Objects::Object base;
  uint16_t capacity = 0;
};

static void **g_fileTable, **g_statusTable, **g_queueTable;
```

Everything from here to the export table goes inside the two namespaces, and the file ends with lab 01's `dstorageExports` and two closing braces. The labs' snippets leave the namespace lines out.

`NOMINMAX` comes first, before any include, for the same reason as in `Memory.cpp`. Later labs use `std::min`, which `<Windows.h>`'s `min` macro would otherwise break.

---

## Part 3: Files

Factory slot 4 is `OpenFile(path, iid, &out)`. Open the file with Windows and wrap the handle in a file object:

```cpp
// Factory slot 4: (path, interface, out).
static HRESULT WINAPI OpenTitleFile(void *, const wchar_t *path, REFIID, void **out) {
  std::wstring host = HleHostPath(path);
  HANDLE h = CreateFileW(host.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_FLAG_RANDOM_ACCESS,
                         nullptr);
  if (h == INVALID_HANDLE_VALUE) {
    DWORD error = GetLastError();
    fwprintf(stderr, L"[fail] dstorage OpenTitleFile(%s) -> error %lu (%s)\n", path, error, host.c_str());
    *out = nullptr;
    return HRESULT_FROM_WIN32(error);
  }
  fwprintf(stderr, L"[pass] dstorage OpenTitleFile(%s) -> S_OK\n", path);
  *out = new File{{g_fileTable, 1, "dstorage file"}, h};
  return S_OK;
}
```

- **Why `OpenTitleFile` and not `OpenFile`?** Windows already has a function called `OpenFile`, a relic from 16-bit Windows. Name yours the same and `(void *)&OpenFile` becomes ambiguous: the compiler can't tell which one you mean ("cannot convert from 'overloaded-function'").
- **The flags.** `GENERIC_READ`: we only read. `FILE_SHARE_READ`: others (and our own second handle, if any) can read it at the same time. `OPEN_EXISTING`: fail rather than create. `FILE_FLAG_RANDOM_ACCESS` is a hint to Windows' file cache that reads jump around, so it shouldn't read far ahead. DirectStorage reads are scattered.
- **Errors become HRESULTs.** `HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND)` is `0x80070002`. The title gets a real failure, and your log says which file and where you looked for it.
- **`fwprintf` with `%s`** prints a wide string, because the format string itself is wide (`L"..."`). With `fprintf` you'd write `%ls`.

The unnamed `void *` first parameter is the factory (`this`). There's one factory, so the methods don't need it.

---

## Part 4: Status arrays

A status array is how the title learns that a batch has finished. It's an array of HRESULTs. In lab 03 you'll see each entry set to `E_PENDING` while its batch runs and to the batch's result when it's done. The title polls entries, typically in a `Sleep(1)` loop on a loading thread.

```cpp
// Factory slot 5: (capacity, name, interface, out).
static HRESULT WINAPI CreateStatusArray(void *, uint32_t capacity, const char *name, REFIID, void **out) {
  fprintf(stderr, "[pass] dstorage CreateStatusArray(capacity %u, name %s) -> S_OK\n", capacity, name ? name : "-");
  auto *a = new StatusArray{{g_statusTable, 1, "dstorage status array"}, new std::atomic<HRESULT>[capacity], capacity};
  for (uint32_t i = 0; i < capacity; i++) a->entries[i] = S_OK;
  *out = a;
  return S_OK;
}

// Status array slot 3: the title polls this.
static bool WINAPI IsComplete(StatusArray *a, uint32_t index) {
  return index >= a->count || a->entries[index].load(std::memory_order_acquire) != E_PENDING;
}

// Status array slot 4.
static HRESULT WINAPI StatusResult(StatusArray *a, uint32_t index) {
  return index < a->count ? a->entries[index].load(std::memory_order_acquire) : E_INVALIDARG;
}
```

**Why `std::atomic<HRESULT>`?** In lab 06, a worker thread writes an entry while the title's thread reads it. A plain `HRESULT` written on one thread and read on another is a data race: C++ promises nothing about what the reader sees. `std::atomic` makes each read and write indivisible, and the **memory order** says what else becomes visible along with it:
- the writer stores with `memory_order_release`: "everything I wrote before this store is published with it";
- the reader loads with `memory_order_acquire`: "if I see that store, I also see everything before it".

Together they guarantee the one thing the title relies on. **If an entry says complete, the request's bytes are already in memory.** Without that pairing, a CPU could make the "complete" visible before the data. On x86 it happens not to (its loads and stores are strongly ordered), but the compiler could still reorder, and the atomic stops it.

New entries start as `S_OK`, so an entry nobody has enqueued counts as complete. An index past the end also reports complete, with `E_INVALIDARG` as its result, so a title bug can't spin forever.

---

## Part 5: Staging buffer and queues

```cpp
// Factory slot 8: the title asks for 32 MiB, and stops if this fails.
static HRESULT WINAPI SetStagingBufferSize(void *, uint32_t size) {
  fprintf(stderr, "[pass] dstorage SetStagingBufferSize(0x%x) -> S_OK\n", size);
  return S_OK;
}

// Factory slot 10: (description, interface, out).
static HRESULT WINAPI CreateQueue(void *, const QueueDesc *desc, REFIID, void **out) {
  fprintf(stderr, "[pass] dstorage CreateQueue(capacity %u, priority %d, name %s) -> S_OK\n", desc->capacity,
          desc->priority, desc->name ? desc->name : "-");
  auto *q = new Queue{};
  q->base = {g_queueTable, 1, "dstorage queue"};
  q->capacity = desc->capacity;
  *out = q;
  return S_OK;
}
```

**The staging buffer.** On the console it's the memory where compressed data waits between the SSD and the decompressor, and its size limits how much is in flight at once. You don't need one: each of your requests reads into its own buffer (lab 03). So accept the size and log it. NVictory uses the value to cap how many compressed bytes its workers hold at once, which is one of the refinements lab 07 lists.

**Queues** get their methods in lab 03. For now a queue is just its table and capacity. `new Queue{}` with empty braces zeroes the struct first; then the base is filled in.

---

## Part 6: The factory

Replace lab 01's `DStorageGetFactory`:

```cpp
static HRESULT WINAPI DStorageGetFactory(REFIID iid, void **out) {
  static Objects::Object factory = [] {
    void **table = Objects::Table("dstorage factory", 16);
    Objects::SetSlot(table, 4, (void *)&OpenTitleFile);
    Objects::SetSlot(table, 5, (void *)&CreateStatusArray);
    Objects::SetSlot(table, 8, (void *)&SetStagingBufferSize);
    Objects::SetSlot(table, 10, (void *)&CreateQueue);
    g_fileTable = Objects::Table("dstorage file", 8);
    g_statusTable = Objects::Table("dstorage status array", 5);
    Objects::SetSlot(g_statusTable, 3, (void *)&IsComplete);
    Objects::SetSlot(g_statusTable, 4, (void *)&StatusResult);
    g_queueTable = Objects::Table("dstorage queue", 12);
    return Objects::Object{table, 1, "dstorage factory"};
  }();
  if (!IsEqualGUID(iid, FactoryId)) {
    fprintf(stderr, "[fail] DStorageGetFactory({%08lx-%04x-%04x-...}) -> E_NOINTERFACE\n", iid.Data1, iid.Data2, iid.Data3);
    *out = nullptr;
    return E_NOINTERFACE;
  }
  fprintf(stderr, "[pass] DStorageGetFactory -> S_OK\n");
  *out = &factory;
  return S_OK;
}
```

The lambda runs once, the first time anyone calls `DStorageGetFactory`. It builds all four method tables, so every later object of a kind shares its table. The slot numbers are the title's (lab 01, Part 3):

| Object | Slots | Implemented so far |
|---|---|---|
| factory | 16 | 4 OpenFile, 5 CreateStatusArray, 8 SetStagingBufferSize, 10 CreateQueue |
| file | 8 | (IUnknown only: the title passes files to requests, it doesn't call them) |
| status array | 5 | 3 IsComplete, 4 result |
| queue | 12 | lab 03 |

### Run the title

```
[pass] DStorageGetFactory -> S_OK
[pass] dstorage SetStagingBufferSize(0x2000000) -> S_OK

========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x2237178
```

DirectStorage's setup is done, and the title now stops at `title+0x2237178`. That's **not** DirectStorage. The call stack has no XCRDAPI calls in it, and it's the next subsystem's start-up, which reads a count that comes back 0. (The fork stopped at exactly this address after its DirectStorage work.) Finding out what that count is belongs to the HLE work after these labs.

The title doesn't open a file or create a queue yet. It will when it gets to loading. From here on, the tests play the title's part.

---

## Part 7: Prove it

Add these helpers to `DStorageTests.cpp`, after `SlotOf`. Later labs use them too.

```cpp
// A folder for test files, which is also the title's folder (its G: drive).
static std::string TestDir() {
  static std::string dir = [] {
    char tmp[MAX_PATH];
    GetTempPathA(MAX_PATH, tmp);
    std::string d = std::string(tmp) + "WolfhoundDStorageTests";
    CreateDirectoryA(d.c_str(), nullptr);
    HleSetTitleDir((d + "\\title.exe").c_str());
    return d;
  }();
  return dir;
}

// Bytes that differ everywhere, so a misplaced copy shows.
static std::vector<uint8_t> Pattern(size_t n, uint8_t seed = 1) {
  std::vector<uint8_t> v(n);
  for (size_t i = 0; i < n; i++) v[i] = uint8_t(i * 7 + seed + (i >> 9));
  return v;
}

// Writes `bytes` to TestDir()\name; returns the title's path for it.
static std::wstring TitleFile(const char *name, const std::vector<uint8_t> &bytes) {
  std::string path = TestDir() + "\\" + name;
  HANDLE f = CreateFileA(path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, 0, nullptr);
  DWORD n;
  WriteFile(f, bytes.data(), DWORD(bytes.size()), &n, nullptr);
  CloseHandle(f);
  std::wstring w = L"G:\\";
  for (const char *c = name; *c; c++) w += wchar_t(*c);
  return w;
}

using GetFactoryFn = HRESULT(WINAPI *)(REFIID, void **);
using OpenFileFn = HRESULT(WINAPI *)(void *, const wchar_t *, REFIID, void **);
using CreateStatusArrayFn = HRESULT(WINAPI *)(void *, uint32_t, const char *, REFIID, void **);
using CreateQueueFn = HRESULT(WINAPI *)(void *, const DStorage::QueueDesc *, REFIID, void **);
using IsCompleteFn = bool(WINAPI *)(void *, uint32_t);
using StatusResultFn = HRESULT(WINAPI *)(void *, uint32_t);

static void *Factory() {
  auto get = (GetFactoryFn)HleFind("XCRDAPI.dll", "DStorageGetFactory");
  void *factory = nullptr;
  get(DStorage::FactoryId, &factory);
  return factory;
}
static void *Open(const std::wstring &path) {
  void *file = nullptr;
  SlotOf<OpenFileFn>(Factory(), 4)(Factory(), path.c_str(), IID_IUnknown, &file);
  return file;
}
static void *NewStatusArray(uint32_t capacity) {
  void *a = nullptr;
  SlotOf<CreateStatusArrayFn>(Factory(), 5)(Factory(), capacity, "test", IID_IUnknown, &a);
  return a;
}
static bool IsComplete(void *a, uint32_t i) { return SlotOf<IsCompleteFn>(a, 3)(a, i); }

// As the title does: polls until the entry is complete (up to 10 s), then
// its result.
static HRESULT Wait(void *a, uint32_t i) {
  for (int ms = 0; ms < 10000 && !IsComplete(a, i); ms++) Sleep(1);
  return SlotOf<StatusResultFn>(a, 4)(a, i);
}
```

Every call goes through `HleFind` and the slot numbers, never through your functions by name. The tests use DirectStorage exactly as the title does, so a wrong slot number fails here first.

```cpp
TEST_CLASS(LabDs02Factory) {
 public:
  TEST_METHOD(TheFactoryAnswersOnlyItsInterface) {
    auto get = (GetFactoryFn)HleFind("XCRDAPI.dll", "DStorageGetFactory");
    Assert::IsNotNull((void *)get, L"in the HLE table");
    void *f = (void *)1;
    Assert::AreEqual(E_NOINTERFACE, get(IID_IUnknown, &f));
    Assert::IsNull(f);
    void *a = nullptr, *b = nullptr;
    Assert::AreEqual(S_OK, get(DStorage::FactoryId, &a));
    get(DStorage::FactoryId, &b);
    Assert::IsNotNull(a);
    Assert::IsTrue(a == b, L"one factory");
  }

  TEST_METHOD(TitlePathsMapToThisPC) {
    std::string d = TestDir();
    std::wstring dir(d.begin(), d.end());
    Assert::AreEqual(dir + L"\\data\\x.rpf", HleHostPath(L"G:\\data\\x.rpf"));
    Assert::AreEqual(dir + L"\\x", HleHostPath(L"g:\\x"), L"any case");
    Assert::IsTrue(HleHostPath(L"T:\\save").ends_with(L"\\Wolfhound\\temp\\save"));
    Assert::AreEqual(std::wstring(L"C:\\Windows"), HleHostPath(L"C:\\Windows"), L"a drive this PC has");
    Assert::AreEqual(std::wstring(L"relative\\path"), HleHostPath(L"relative\\path"));
  }

  TEST_METHOD(OpenFileReadsTheTitlesDrive) {
    Assert::IsNotNull(Open(TitleFile("ds02.bin", Pattern(100))));
    void *file = (void *)1;
    HRESULT hr = SlotOf<OpenFileFn>(Factory(), 4)(Factory(), L"G:\\not-there.bin", IID_IUnknown, &file);
    Assert::AreEqual(HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND), hr);
    Assert::IsNull(file);
  }

  TEST_METHOD(NewStatusEntriesAreComplete) {
    void *a = NewStatusArray(4);
    Assert::IsTrue(IsComplete(a, 0));
    Assert::AreEqual(S_OK, Wait(a, 3));
  }
};
```

One trap in `TitlePathsMapToThisPC`, kept in on purpose: `std::string d = TestDir();` comes first. `TestDir()` returns a **copy** each call, so `std::wstring dir(TestDir().begin(), TestDir().end())` would take `begin` from one temporary string and `end` from another. The Debug runtime catches it ("string iterators in range are from different containers"). A Release build would read random memory.

---

## Done when

- [ ] `DStorageGetFactory` checks the interface id;
- [ ] `G:` and `T:` paths map to the title's folder and to `%LOCALAPPDATA%\Wolfhound\temp`;
- [ ] files open, status arrays poll, queues are created, and the staging size is accepted;
- [ ] the title logs `SetStagingBufferSize(0x2000000)` and stops at `title+0x2237178`;
- [ ] `LabDs02Factory` passes.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

`g:\Data\x.rpf` becomes `A:\Game\GameDump\Data\x.rpf`: the drive letter is compared case-insensitively (`towupper`), and the rest is kept as written. Windows paths are case-insensitive anyway. `data\x.rpf` has no drive letter (`path[1]` isn't `:`), so it's returned unchanged. As a relative path, Windows resolves it against the current directory, which is Wolfhound's working folder, not the title's. The title doesn't use relative paths, so that's acceptable.
</details>
