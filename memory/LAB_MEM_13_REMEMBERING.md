# Lab 13: Remembering what placement learned

**Goal:** lab 12's learned table survives restarts. What one run learns about the title's allocations is saved to a file as it's learned, and loaded before the next run allocates anything. A kind that was settled write-only goes straight to BAR VRAM from its first allocation, with no probations. Three safeguards come with it: a file per title build, a save that can't leave a half-written file, and spot checks that catch a wrong verdict before it becomes permanent.

**Time:** about half a day.

**You'll touch:** `Memory.h`, `Memory.cpp`, `Wolfhound.cpp`, `MemoryTests.cpp`.

**Before you start:** lab 12 is done and its tests pass.

---

## Part 0: Why remember?

Lab 12 learns from scratch on every run. Each kind of allocation the title makes has to pass two clean probations of 256 submissions before it's trusted. For those two probations, its memory takes the mirror path: write watch, uploads and all. And only the *third* allocation of that kind gets BAR VRAM. A title that makes most of its GPU allocations once, at start-up, may never make a third, so in practice it would never benefit.

The answers don't change between runs. `Signature` hashes the four values of the title's request: size, type, attributes and protection. It never includes an address, a time or a counter, so the same request in the same build gets the same signature on every run. If a run learned that signature `0x9e3c…` is write-only, the next run can start from that.

Keeping the table brings three risks that a table in memory doesn't have:

| Risk | What could happen | The safeguard |
|---|---|---|
| A wrong verdict lasts | One unlucky pair of clean probations puts a read kind in BAR VRAM on every run, forever | Spot checks: one in 16 allocations of a write-only kind goes on probation again (Part 4) |
| A half-written file | Wolfhound is killed mid-save, and the next run reads garbage | Write to a temporary file, then rename it over the old one, plus a checksum (Parts 1–2) |
| The file outlives its meaning | A different title build uses the same request for something else; or you change `Signature`, and old signatures mean nothing | One file per title build (Part 3), and a format version you bump (Part 1) |

---

## Part 1: The file

The file is small: one fixed-size record per signature, after a header.

```cpp
// Memory.cpp
// The learned table on disk: a header, then one record per signature.
struct LearnedHeader {
  uint32_t magic;     // kLearnedMagic
  uint32_t version;   // kLearnedVersion
  uint32_t count;     // records that follow
  uint32_t reserved;  // 0
  uint64_t check;     // a hash of the records' bytes
};
struct LearnedRecord {
  uint64_t signature;
  uint8_t clean;
  uint8_t reads;
  uint8_t reserved[6];   // 0
};
static_assert(sizeof(LearnedHeader) == 24 && sizeof(LearnedRecord) == 16, "the file's layout");

constexpr uint32_t kLearnedMagic = 'PLHW';   // "WHLP" in the file
// Bump when Signature, Learned or this layout changes: files of
// another version are ignored, so old signatures can't mislead.
constexpr uint32_t kLearnedVersion = 1;

// FNV-1a over the records: finds a torn or damaged file. It isn't
// protection against someone editing it on purpose; nothing here is.
static uint64_t Checksum(const LearnedRecord *records, size_t count) {
  uint64_t h = 1469598103934665603ull;
  const uint8_t *p = (const uint8_t *)records;
  for (size_t i = 0; i < count * sizeof(LearnedRecord); i++) h = (h ^ p[i]) * 1099511628211ull;
  return h;
}
```

- **`'PLHW'` is a multi-character constant.** MSVC stores its characters so that the four bytes in the file read `W H L P`. Any value works, as long as a file that isn't ours fails the check. A hex editor showing `WHLP` at offset 0 is a nice side effect.
- **Fixed sizes, and `reserved` bytes written as 0.** A struct with padding the compiler fills with whatever was in memory would change the checksum from run to run for the same table. `reserved` makes the padding explicit, and the code always writes zeros there.
- **The version is what you bump** when you change `Signature`, for example lab 12's FNV-1a for another hash. Every signature changes value, so an old file would hold numbers that match nothing, or worse, match by accident. A version mismatch empties the table cleanly.
- **The record keeps `clean`, not just a verdict.** A kind with one clean probation is half way. Keeping the count carries that progress into the next run.

---

## Part 2: Saving

```cpp
// Memory.cpp
static std::wstring g_learnedPath;                 // where the table is saved; empty: nowhere
static std::atomic<bool> g_learnedChanged{false};  // since the last save

// Writes the table to g_learnedPath: to a temporary file first, then
// renamed over the old one. False if there's nowhere to save, or it failed.
bool SaveLearned() {
  if (g_learnedPath.empty()) return false;

  std::vector<LearnedRecord> records;
  AcquireSRWLockShared(&g_learnLock);
  for (const auto &[signature, l] : g_learned) records.push_back({signature, l.clean, uint8_t(l.reads), {}});
  g_learnedChanged = false;   // cleared under the lock: a Learn after this sets it again
  ReleaseSRWLockShared(&g_learnLock);
  std::sort(records.begin(), records.end(),
            [](const LearnedRecord &a, const LearnedRecord &b) { return a.signature < b.signature; });

  LearnedHeader header{kLearnedMagic, kLearnedVersion, uint32_t(records.size()), 0,
                       Checksum(records.data(), records.size())};
  std::wstring temp = g_learnedPath + L".tmp";
  HANDLE f = CreateFileW(temp.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
  if (f == INVALID_HANDLE_VALUE) {
    g_learnedChanged = true;   // try again at the next chance
    return false;
  }
  DWORD bytes = DWORD(records.size() * sizeof(LearnedRecord)), n = 0;
  bool ok = WriteFile(f, &header, sizeof header, &n, nullptr) && n == sizeof header;
  ok = ok && WriteFile(f, records.data(), bytes, &n, nullptr) && n == bytes;
  ok = ok && FlushFileBuffers(f);
  CloseHandle(f);
  ok = ok && MoveFileExW(temp.c_str(), g_learnedPath.c_str(), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH);
  if (!ok) {
    DeleteFileW(temp.c_str());
    g_learnedChanged = true;
  }
  return ok;
}

// Saves if anything was learned since the last save. Called by Report,
// once a second: never by Learn itself (below).
void SaveLearnedIfChanged() {
  if (g_learnedChanged) SaveLearned();
}
```

Add `#include <atomic>`, `<string>` and `<algorithm>` (for `std::sort`) to `Memory.cpp` if they aren't there yet.

**Write, flush, rename.** This is the standard way to replace a file safely:
1. Write the whole new table to `learned.bin.tmp`. If Wolfhound dies here, `learned.bin` is untouched, and the next save simply overwrites the leftover `.tmp`.
2. `FlushFileBuffers`: the new bytes are on the disk, not just in Windows' cache. Without it, a power cut just after step 3 could leave a renamed file whose bytes were never written.
3. `MoveFileExW` with `MOVEFILE_REPLACE_EXISTING` swaps the name over in one step. On NTFS a reader sees the old file or the new one, never a mixture. `MOVEFILE_WRITE_THROUGH` makes the call return only once the rename itself is on disk.

**Why sort?** The same table then always makes the same file, byte for byte. Two runs that learned the same things leave identical files, which makes a change easy to spot.

**When to save.** Not in `Learn`. `Learn` runs from `EndProbation`, often inside the exception handler, on a title thread, holding a region lock. File I/O there would stall that thread for a millisecond or more, while it holds a lock other threads may need. Instead `Learn` sets a flag, and the once-a-second `Report` saves. End `Report` with:

```cpp
void Report() {
  // ... the counters line, as in lab 12 ...
  SaveLearnedIfChanged();
}
```

**Why not only at exit?** Because the title rarely exits through `main`. It ends with `ExitProcess`, a crash, or you closing the window, and none of those run `atexit` handlers reliably. Saving within a second of learning means a run that's killed loses at most a second of learning. Save at a normal exit too (Part 3), for the last second.

`Learn` now sets the flag, and becomes public so the tests can teach directly:

```cpp
// Memory.cpp: no longer static
void Learn(uint64_t signature, bool read) {
  AcquireSRWLockExclusive(&g_learnLock);
  Learned &l = g_learned[signature];
  if (read) {
    if (!l.reads) g_learnedChanged = true;
    l.reads = true;
  } else if (l.clean < 255) {
    l.clean++;
    if (l.clean <= kCleanProbations) g_learnedChanged = true;   // still deciding
  }
  ReleaseSRWLockExclusive(&g_learnLock);
}
```

**Only a change that matters asks for a save.** Spot checks (Part 4) keep adding clean probations to settled kinds. Those don't change any decision, so they don't trigger a save. The higher count is still written with the next save that happens for another reason.

---

## Part 3: Loading, one file per title build

```cpp
// Memory.cpp
// The table's file for the title at `titlePath`:
// %LOCALAPPDATA%\Wolfhound\learned\<build>.bin, where <build> identifies the
// executable by its size and last-write time.
std::wstring LearnedPath(const char *titlePath) {
  WIN32_FILE_ATTRIBUTE_DATA a{};
  GetFileAttributesExA(titlePath, GetFileExInfoStandard, &a);
  uint64_t build = Signature(a.nFileSizeLow | uint64_t(a.nFileSizeHigh) << 32, a.ftLastWriteTime.dwLowDateTime,
                             a.ftLastWriteTime.dwHighDateTime, 0);
  wchar_t local[MAX_PATH] = {};
  GetEnvironmentVariableW(L"LOCALAPPDATA", local, MAX_PATH);
  std::wstring dir = std::wstring(local) + L"\\Wolfhound";
  CreateDirectoryW(dir.c_str(), nullptr);   // fails harmlessly if it exists
  dir += L"\\learned";
  CreateDirectoryW(dir.c_str(), nullptr);
  wchar_t name[32];
  swprintf(name, 32, L"\\%016llx.bin", (unsigned long long)build);
  return dir + name;
}
```

**Why per build?** A title update can keep a request exactly as it was (same size, type, attributes and protection) but use the memory differently. What one build learned is evidence about that build only. Size plus last-write time identifies the file cheaply: an update changes at least one of them, and copying the game folder keeps both (Windows copies preserve the write time). Any 64-bit hash would do here; `Signature` is one you already have.

```cpp
// Memory.cpp
// Loads the table saved at `path`, and saves there from now on. Call once,
// before the title's threads start. False if there was no usable file:
// the table then starts empty, and the reason is logged.
bool OpenLearned(const std::wstring &path) {
  g_learnedPath = path;
  HANDLE f = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, 0, nullptr);
  if (f == INVALID_HANDLE_VALUE) {
    fwprintf(stderr, L"[memory] learned: no file yet (%s)\n", path.c_str());
    return false;
  }
  LARGE_INTEGER size{};
  GetFileSizeEx(f, &size);
  std::vector<uint8_t> bytes(size_t(size.QuadPart));
  DWORD n = 0;
  bool read = ReadFile(f, bytes.data(), DWORD(bytes.size()), &n, nullptr) && n == bytes.size();
  CloseHandle(f);

  const char *why = nullptr;
  LearnedHeader header{};
  if (!read || bytes.size() < sizeof header) why = "too short";
  if (!why) memcpy(&header, bytes.data(), sizeof header);
  if (!why && header.magic != kLearnedMagic) why = "not a learned table";
  if (!why && header.version != kLearnedVersion) why = "another version";
  if (!why && bytes.size() != sizeof header + size_t(header.count) * sizeof(LearnedRecord)) why = "the wrong size";
  const LearnedRecord *records = (const LearnedRecord *)(bytes.data() + sizeof header);
  if (!why && Checksum(records, header.count) != header.check) why = "damaged";
  if (why) {
    fwprintf(stderr, L"[memory] learned: ignoring %s: %S\n", path.c_str(), why);
    return false;
  }

  uint32_t writeOnly = 0;
  AcquireSRWLockExclusive(&g_learnLock);
  for (uint32_t i = 0; i < header.count; i++) {
    Learned &l = g_learned[records[i].signature];
    l.reads = l.reads || records[i].reads;
    l.clean = std::max(l.clean, records[i].clean);
    if (!l.reads && l.clean >= kCleanProbations) writeOnly++;
  }
  ReleaseSRWLockExclusive(&g_learnLock);
  fwprintf(stderr, L"[memory] learned: %u kinds (%u write-only) from %s\n", header.count, writeOnly, path.c_str());
  return true;
}
```

- **Every check before any use.** The size check comes before the checksum because the checksum reads `count` records: a damaged `count` must not make it read past the buffer. Only a file that passes everything changes the table.
- **A bad file is ignored, not fatal.** The worst case of ignoring it is one run of re-learning, which is what happened on every run before this lab. The next save replaces it.
- **Merging, not replacing.** At start-up the table is empty, so the two are the same. Merging (a read is permanent, the higher clean count wins) is still right if `OpenLearned` is ever called later.
- **`%S` (capital S) in `fwprintf`** prints a narrow `char *` string inside a wide format. Lab DS 02 explained the opposite case.
- **`g_learnedPath` has no lock.** It's written once, here, before the title's threads exist, and only read after. The tests call it from their single thread.

Open the table in `main`, after the traps are in and before the title runs a line:

```cpp
// src/Wolfhound.cpp
  Memory::InstallTraps();
  Memory::OpenLearned(Memory::LearnedPath(title));   // before the title allocates
  ...
  std::atexit([] { Memory::SaveLearned(); });         // the last second, at a normal exit
  peMapper.StartImage();
```

`atexit` takes a `void (*)()`. `SaveLearned` returns a `bool`, so it's wrapped in a lambda with no captures, which converts to a plain function pointer. If you started a save function of your own registered with `atexit`, this replaces it.

> **Exercise 3.1:** you copy the game folder to another drive and run Wolfhound from there. Does it find the table the first folder's runs learned? What if you then install a title update into the copy?

---

## Part 4: Spot checks

A saved verdict is only as good as the two probations behind it. If both happened to miss the title's reads, lab 12 placed later allocations of that kind in BAR VRAM for the rest of that run. Now it would do so on every future run too. The cost of that mistake is high: the CPU reads BAR memory uncached, across PCIe, about 100 times slower than RAM.

So keep checking. One allocation in 16 of a settled write-only kind goes on probation anyway, as if the kind were new. If that probation sees a read, `Learn` marks the kind as a read kind, the next save writes that, and from then on its allocations go to RAM, in this run and all later ones.

```cpp
// Memory.h
constexpr uint32_t kSpotCheck = 16;   // 1 in 16 allocations of a write-only kind is probed again
```

```cpp
// Memory.h: Learned gains a counter, which isn't saved
struct Learned {
  uint8_t clean;
  bool reads;
  uint32_t asked = 0;   // allocations of a settled write-only kind (spot checks)
};
```

```cpp
// Memory.cpp
bool LearnedWriteOnly(uint64_t signature, bool *probe) {
  AcquireSRWLockExclusive(&g_learnLock);   // exclusive now: it counts
  auto it = g_learned.find(signature);
  if (it == g_learned.end()) {             // a kind never seen: probe it
    ReleaseSRWLockExclusive(&g_learnLock);
    *probe = true;
    return false;
  }
  Learned &l = it->second;
  *probe = !l.reads && l.clean < kCleanProbations;
  bool writeOnly = !l.reads && l.clean >= kCleanProbations;
  if (writeOnly && ++l.asked % kSpotCheck == 0) {   // a spot check: mirror path, on probation
    writeOnly = false;
    *probe = true;
  }
  ReleaseSRWLockExclusive(&g_learnLock);
  return writeOnly;
}
```

- **The lock is exclusive now,** because the function writes `asked`. It's called once per GPU allocation, not per access, so the extra contention doesn't matter.
- **`find`, not `operator[]`.** `g_learned[signature]` would insert an empty entry for every signature merely asked about, and those would be saved as records that say nothing.
- **The first allocation after settling isn't checked:** `asked` reaches 16 on the 16th. So lab 12's `WriteOnlyKindsGoToVram`, whose third allocation is the first after settling, still gets BAR VRAM.
- **What a spot check costs:** one allocation in 16 of a write-only kind takes the mirror path. That's about 6% of what learning saves, in exchange for a wrong verdict being corrected within 16 allocations.
- **What it can't fix:** allocations of that kind already placed in BAR VRAM stay there until the title frees them. A spot check corrects the future, not the past.

> **Exercise 4.1:** why is it fine that `asked` isn't saved in the file?

---

## Part 5: Prove it

The tests need one more function, to start each one with an empty table and nowhere to save:

```cpp
// Memory.h
// Lab 13: what placement learned, kept between runs.
void Learn(uint64_t signature, bool read);     // a probation's verdict (public for tests)
std::wstring LearnedPath(const char *titlePath);
bool OpenLearned(const std::wstring &path);
bool SaveLearned();
void SaveLearnedIfChanged();
void ForgetLearned();                          // tests: an empty table, saved nowhere
```

```cpp
// Memory.cpp
void ForgetLearned() {
  AcquireSRWLockExclusive(&g_learnLock);
  g_learned.clear();
  g_learnedChanged = false;
  ReleaseSRWLockExclusive(&g_learnLock);
  g_learnedPath.clear();
}
```

`Memory.h` needs `#include <string>` for `std::wstring`.

```cpp
// MemoryTests.cpp
TEST_CLASS(Lab13Remembering) {
  static constexpr uint64_t A = 0x13A, B = 0x13B, C = 0x13C;

  // A file in the temp folder, with nothing left from an earlier run.
  static std::wstring TestPath() {
    wchar_t tmp[MAX_PATH];
    GetTempPathW(MAX_PATH, tmp);
    std::wstring path = std::wstring(tmp) + L"WolfhoundLearnedTest.bin";
    DeleteFileW(path.c_str());
    DeleteFileW((path + L".tmp").c_str());
    return path;
  }

  // A: write-only (two clean probations). B: read. C: half way (one clean).
  static void Teach() {
    Memory::Learn(A, false);
    Memory::Learn(A, false);
    Memory::Learn(B, true);
    Memory::Learn(C, false);
  }

  static bool WriteOnly(uint64_t s) { bool probe; return Memory::LearnedWriteOnly(s, &probe); }
  static bool Probes(uint64_t s) { bool probe; Memory::LearnedWriteOnly(s, &probe); return probe; }

  // Flips the bits of the file's byte at `at`.
  static void Damage(const std::wstring &path, LONG at) {
    HANDLE f = CreateFileW(path.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr, OPEN_EXISTING, 0, nullptr);
    uint8_t b = 0;
    DWORD n = 0;
    SetFilePointer(f, at, nullptr, FILE_BEGIN);
    ReadFile(f, &b, 1, &n, nullptr);
    b ^= 0xFF;
    SetFilePointer(f, at, nullptr, FILE_BEGIN);
    WriteFile(f, &b, 1, &n, nullptr);
    CloseHandle(f);
  }

  // One saved table at `path`, then a "restart": the table forgotten.
  static void SavedThenRestarted(const std::wstring &path) {
    Memory::ForgetLearned();
    Memory::OpenLearned(path);
    Teach();
    Assert::IsTrue(Memory::SaveLearned());
    Memory::ForgetLearned();
  }

 public:
  TEST_METHOD_CLEANUP(Forget) { Memory::ForgetLearned(); }

  TEST_METHOD(VerdictsSurviveARestart) {
    std::wstring path = TestPath();
    Memory::ForgetLearned();
    Assert::IsFalse(Memory::OpenLearned(path), L"no file yet: start empty");
    Teach();
    Assert::IsTrue(Memory::SaveLearned());
    Memory::ForgetLearned();
    Assert::IsFalse(WriteOnly(A), L"forgotten");
    Assert::IsTrue(Memory::OpenLearned(path));
    Assert::IsTrue(WriteOnly(A), L"write-only, from the file: no probations");
    Assert::IsFalse(WriteOnly(B) || Probes(B), L"a read kind stays settled");
    Assert::IsTrue(Probes(C), L"one clean probation kept: one to go");
  }

  TEST_METHOD(ADamagedFileIsIgnored) {
    std::wstring path = TestPath();
    SavedThenRestarted(path);
    Damage(path, 24 + 8);   // the first record's clean count
    Assert::IsFalse(Memory::OpenLearned(path), L"the checksum disagrees");
    Assert::IsFalse(WriteOnly(A), L"nothing taken from it");
  }

  TEST_METHOD(AnotherVersionIsIgnored) {
    std::wstring path = TestPath();
    SavedThenRestarted(path);
    Damage(path, 4);   // the version
    Assert::IsFalse(Memory::OpenLearned(path));
    Assert::IsFalse(WriteOnly(A));
  }

  TEST_METHOD(AnInterruptedSaveLeavesTheLastOne) {
    std::wstring path = TestPath();
    SavedThenRestarted(path);
    // A run killed during its next save leaves a partial .tmp, never a partial table.
    HANDLE f = CreateFileW((path + L".tmp").c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, 0, nullptr);
    DWORD n = 0;
    WriteFile(f, "WHL", 3, &n, nullptr);
    CloseHandle(f);
    Assert::IsTrue(Memory::OpenLearned(path), L"the last complete save");
    Assert::IsTrue(WriteOnly(A));
    Memory::Learn(C, false);   // C settles too
    Assert::IsTrue(Memory::SaveLearned(), L"the leftover is overwritten");
    Assert::AreEqual(INVALID_FILE_ATTRIBUTES, GetFileAttributesW((path + L".tmp").c_str()), L"and renamed away");
  }

  TEST_METHOD(LearningIsSavedWithoutAnExit) {
    std::wstring path = TestPath();
    Memory::ForgetLearned();
    Memory::OpenLearned(path);
    Memory::Learn(A, false);
    Memory::Report();   // once a second, during a run
    Assert::AreNotEqual(INVALID_FILE_ATTRIBUTES, GetFileAttributesW(path.c_str()), L"saved by Report");
    Memory::ForgetLearned();
    Assert::IsTrue(Memory::OpenLearned(path));
    Assert::IsTrue(Probes(A), L"its one clean probation came back");
  }

  TEST_METHOD(WriteOnlyKindsAreSpotChecked) {
    Memory::ForgetLearned();
    Memory::Learn(A, false);
    Memory::Learn(A, false);
    int placed = 0, probed = 0;
    for (uint32_t i = 0; i < 2 * Memory::kSpotCheck; i++) {
      bool probe;
      if (Memory::LearnedWriteOnly(A, &probe)) placed++;
      else if (probe) probed++;
    }
    Assert::AreEqual(2, probed, L"one in kSpotCheck goes on probation again");
    Assert::AreEqual(int(2 * Memory::kSpotCheck) - 2, placed);
    Memory::Learn(A, true);   // a spot check that saw a read
    Assert::IsFalse(WriteOnly(A) || Probes(A), L"settled as read: RAM from now on");
  }
};
```

`ADamagedFileIsIgnored` flips byte 32: the header is 24 bytes, and the first record's `clean` sits 8 bytes into it. Any flipped byte after the header should fail the checksum. The test picks the one that would otherwise change a verdict.

`TEST_METHOD_CLEANUP` runs after each test of the class, so a test that fails half way still leaves an empty table, saved nowhere, for the tests after it. Lab 12's tests learn within a single test method, so clearing the table between methods doesn't affect them.

---

## Part 6: On the title

Run the title:

```
[memory] learned: no file yet (C:\Users\...\AppData\Local\Wolfhound\learned\....bin)
```

Today that's all you'll see. A probation ends after 256 *submissions*, and the title doesn't submit any GPU work yet: it stops at `D3D12XboxCreateDevice` (DS lab 09). So nothing is learned yet, and no file is written. Nothing is wrong: your tests prove the mechanism. Once the GPU labs run the title's command lists, probations start ending. The first run then writes the file within a second of each verdict. From the second run on, its first line reads like this, with counts that depend on how far the title gets:

```
[memory] learned: <N> kinds (<M> write-only) from C:\Users\...\learned\....bin
```

To start learning over, delete the file. To start over for everyone after changing `Signature`, bump `kLearnedVersion`.

---

## Done when

- [ ] the learned table is saved to `%LOCALAPPDATA%\Wolfhound\learned\<build>.bin` by write, flush and rename;
- [ ] `Report` saves within a second of anything being learned, and a normal exit saves too;
- [ ] `main` loads the table before the title runs, and logs what it loaded or why it ignored the file;
- [ ] a damaged file, or one of another version, is ignored;
- [ ] one in 16 allocations of a write-only kind goes on probation again;
- [ ] `Lab13Remembering` passes, along with lab 12's tests.

---

## Answers

<details>
<summary>Exercise 3.1</summary>

Yes. The file is named after the executable's size and last-write time, not its path, and copying a folder keeps both. A title update changes the executable, so its size or write time changes, and the copy gets a new, empty table. That's right: it's a different build, and the old build's verdicts aren't evidence about it. The old table stays on disk, unused. Delete it if you won't run that build again.
</details>

<details>
<summary>Exercise 4.1</summary>

`asked` only decides *which* allocation in 16 is checked. It carries no evidence about the kind. Starting it at 0 on each run means the 16th allocation of the run is checked rather than, say, the 9th. Either way, one in 16 is checked. Saving it would add a field, and a version bump, for nothing.
</details>
