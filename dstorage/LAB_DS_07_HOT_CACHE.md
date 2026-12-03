# Lab DS 07: the hot cache

**Goal:** a **hot cache**: a copy of every block the title reads through DirectStorage, kept on a fast drive, checked on every read, and refilled from the source file whenever a copy is missing or wrong. Then wire it in, and finish the series with what the title does now and what's left.

**Time:** one to one and a half days.

**You'll touch:** new `include/HotCache.h` and `src/DStorage/HotCache.cpp` (add them to **both** projects), `src/HLE/DStorage.cpp`, `src/Wolfhound.cpp`, `DStorageTests.cpp`.

**Before you start:** lab 06 is done. This lab ports the fork's `src/DStorage/HotCache.cpp`, which was itself ported from NVictory's `hot_cache.rs`. Keep the fork's copy open alongside.

---

## Part 0: Why a cache?

The title's packages are large (tens of gigabytes), and your dump may live on a slow disk: a hard drive, a network share, or an external drive. Loading reads the same blocks of the same files every time you run the title: the same start-up data, the same first level. Windows' own file cache helps within one run, but it's limited by RAM and empties when the process ends.

So keep your own copy of the blocks the title reads, on the fast system drive, across runs. The second run reads from the copy.

Two promises shape the design:
1. **A read never waits for the cache.** The title asked for bytes: get them (from the cache or the file) and return. Storing a copy happens later, on another thread.
2. **The cache can only be slower, never wrong.** Every block carries a hash, checked on every read. A block that fails the check, from disk corruption, a half-written slab or a bug, is dropped and read from the file. The worst a broken cache can do is not help.

---

## Part 1: The design

```
%LOCALAPPDATA%\Wolfhound\hot\
  slab-0000.bin    1 GiB: 16,384 slots of 64 KiB
  slab-0001.bin    ...   (up to 20 slabs: 20 GiB)
  index.bin        which block of which file is in which slot, its length and hash

in memory:
  g_blocks   (file, block number) → {slot, length, hash}      the index
  g_slots    slot → {which block, used?, read recently?}      for eviction
  g_queue    blocks waiting for the writer thread
```

- **Blocks** are 64 KiB pieces of a source file, numbered from 0: bytes 0–65,535 are block 0. A read of any range touches whole blocks.
- **Slabs** are big files holding many blocks in fixed **slots**. Slot *s* is in slab *s* / 16,384, at offset (*s* mod 16,384) × 64 KiB. Fewer, bigger files are kinder to the file system than a million small ones.
- **The index** maps (file key, block number) to a slot. It's kept in memory, and saved to `index.bin` every 20 seconds.
- **The writer** is one background thread that takes blocks from a queue and writes them into slots. Readers only add to the queue (promise 1).
- **Eviction** happens once the cache is full (20 GiB, or less if the drive would drop below 10 GiB free). The **clock algorithm** then picks a slot to reuse (Part 4).

---

## Part 2: The header, identities and checks

```cpp
// include/HotCache.h
#pragma once
#include <Windows.h>
#include <cstdint>
#include <string>

// A copy, on a fast drive, of the blocks the title reads through
// DirectStorage (the "hot cache"): 64 KiB blocks in 1 GiB slab files, an
// index, a writer thread so a read never waits for a store, and a hash
// checked on every read from the cache. A wrong block is dropped and read
// from the file: the cache can only be slower, never wrong.
namespace HotCache {

// %LOCALAPPDATA%\Wolfhound\hot
std::wstring DefaultDir();

// Once, before the title runs. Until then, Read reads the file.
void Open(const std::wstring &dir);

// A source file's identity: its path as the title opened it, its size and
// its last write time. A changed file gets a new key, so stale blocks are
// never found.
uint64_t KeyOf(const wchar_t *path, HANDLE file);

// Fills `out` with `bytes` of `file` (key `key`) from `offset`; false if
// the file ends first or a read fails.
bool Read(uint64_t key, HANDLE file, uint64_t offset, void *out, size_t bytes);

// Totals since Open, for tests and the log.
struct Totals {
  uint64_t fromCache, fromFiles;   // bytes
  uint64_t stored, dropped;        // blocks
};
Totals Count();

}  // namespace HotCache
```

Three changes from the fork, all for testing:
- **`Open` takes the folder.** The tests open a cache in their own temporary folder, so they never touch your real one.
- **`Read` works before `Open`:** it just reads the file. Labs 03–06's tests run without a cache, as before.
- **`Count` exposes totals**, so a test can check that a read really came from the cache.

```cpp
// src/DStorage/HotCache.cpp
#include "HotCache.h"
#include <atomic>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <cwctype>
#include <deque>
#include <mutex>
#include <shared_mutex>
#include <unordered_map>
#include <vector>
#include <shlobj.h>

#pragma comment(lib, "shell32.lib")

namespace HotCache {

constexpr uint64_t BLOCK = 64 * 1024;
constexpr uint64_t SLAB_BLOCKS = 16 * 1024;           // 1 GiB slab files
constexpr uint64_t CAPACITY = (20ull << 30) / BLOCK;  // 20 GiB in all
constexpr uint64_t KEEP_FREE = 10ull << 30;           // never fill the drive past this
constexpr size_t QUEUE = 4096;                        // blocks waiting for the writer
constexpr uint64_t MAGIC = 0x3148434F48464C57ull;     // "WLFHOCH1": the index file's first 8 bytes

// --- Part 2: identities and checks

// A fast 64-bit hash: a multiply-xor fold. It checks a block, it doesn't
// protect against anyone.
static uint64_t Hash(const void *p, size_t n) {
  auto *q = (const uint64_t *)p;
  uint64_t h = 0x9E3779B97F4A7C15ull ^ n;
  size_t i = 0;
  for (; i + 4 <= n / 8; i += 4) h = (h ^ q[i] ^ (q[i + 1] << 1) ^ (q[i + 2] << 2) ^ (q[i + 3] << 3)) * 0xFF51AFD7ED558CCDull;
  for (; i < n / 8; i++) h = (h ^ q[i]) * 0xC4CEB9FE1A85EC53ull;
  for (size_t b = n & ~size_t(7); b < n; b++) h = (h ^ ((const uint8_t *)p)[b]) * 0x100000001B3ull;
  return h ^ (h >> 29);
}

uint64_t KeyOf(const wchar_t *path, HANDLE file) {
  BY_HANDLE_FILE_INFORMATION info;
  GetFileInformationByHandle(file, &info);
  std::wstring lower(path);
  for (auto &c : lower) c = towlower(c);
  uint64_t h = Hash(lower.data(), lower.size() * 2);
  uint64_t meta[2] = {(uint64_t(info.nFileSizeHigh) << 32) | info.nFileSizeLow,
                      (uint64_t(info.ftLastWriteTime.dwHighDateTime) << 32) | info.ftLastWriteTime.dwLowDateTime};
  return h ^ Hash(meta, sizeof(meta)) * 31;
}
```

### The hash

This is a **checksum**, not a cryptographic hash. It has to notice accidental damage (a torn write, a flipped bit, a slot reused while its index entry still pointed at it), and it has to be fast enough to run on every block read: tens of gigabytes per second. It reads the block 8 bytes at a time, folding four words per step with XORs and a multiply by a large odd constant. The multiply spreads each bit across the whole result. It's not secure against someone *constructing* a collision, but nothing here is adversarial: these are your files on your disk.

### The file key

A block is identified by (file key, block number). The key must change whenever the file's **contents** might have, or the cache would serve old blocks for a new file. Hashing the contents would mean reading the whole file. Instead the key combines:
- **the path as the title wrote it**, lower-cased (`G:\data\x.rpf`), so the same file under different capitalisation gets the same key;
- **the file's size and last-write time**, from `GetFileInformationByHandle`. Replace the dump or patch a file, and one of them changes: a new key, a cold cache for that file, and nothing stale.

The key uses the *title's* path, not the host path, so moving the dump to another folder doesn't throw the cache away. Size and time still catch a different file.

---

## Part 3: The index, and reading and writing slabs

```cpp
// --- Part 3: the index

struct Key {          // which block: a file and a block number in it
  uint64_t file, block;
  bool operator==(const Key &o) const { return file == o.file && block == o.block; }
};
struct KeyHash {
  size_t operator()(const Key &k) const { return k.file ^ (k.block * 0x9E3779B97F4A7C15ull); }
};
struct Entry {        // where a block is held, how long it is, its check
  uint64_t slot;
  uint32_t len;
  uint64_t hash;
};
struct Slot {         // what a slot holds, for eviction
  Key key;
  bool used, read;
};

static std::wstring g_dir;
static std::vector<HANDLE> g_slabs;
static std::shared_mutex g_slabsLock;   // g_slabs grows while others read it
static std::mutex g_lock;               // the index: g_blocks, g_slots, g_free, g_hand, g_dirty
static std::unordered_map<Key, Entry, KeyHash> g_blocks;
static std::vector<Slot> g_slots;
static std::vector<uint64_t> g_free;
static uint64_t g_hand;
static bool g_dirty;
static std::atomic<bool> g_open;

struct Pending {      // a block on its way to the writer
  Key key;
  std::vector<uint8_t> bytes;
};
static std::deque<Pending> g_queue;
static std::mutex g_queueLock;
static std::condition_variable g_queued;
static std::atomic<uint64_t> g_fromCache, g_fromFiles, g_stored, g_dropped;

Totals Count() { return {g_fromCache, g_fromFiles, g_stored, g_dropped}; }

std::wstring DefaultDir() {
  wchar_t *local;
  SHGetKnownFolderPath(FOLDERID_LocalAppData, 0, nullptr, &local);
  std::wstring dir = std::wstring(local) + L"\\Wolfhound";
  CoTaskMemFree(local);
  CreateDirectoryW(dir.c_str(), nullptr);
  return dir + L"\\hot";
}

static HANDLE OpenSlab(size_t n) {
  wchar_t name[32];
  swprintf(name, 32, L"\\slab-%04zu.bin", n);
  return CreateFileW((g_dir + name).c_str(), GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                     nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
}

// Positional reads and writes: an offset in an OVERLAPPED, so threads can
// share a handle without a shared file position.
static bool ReadAt(HANDLE f, void *out, uint64_t offset, size_t bytes, size_t *got) {
  OVERLAPPED o{};
  o.Offset = DWORD(offset), o.OffsetHigh = DWORD(offset >> 32);
  DWORD n = 0;
  BOOL ok = ReadFile(f, out, DWORD(bytes), &n, &o);
  *got = n;
  return ok || GetLastError() == ERROR_HANDLE_EOF;   // a short read at the end is not an error
}

static void WriteAt(HANDLE f, const void *in, uint64_t offset, size_t bytes) {
  OVERLAPPED o{};
  o.Offset = DWORD(offset), o.OffsetHigh = DWORD(offset >> 32);
  DWORD n;
  WriteFile(f, in, DWORD(bytes), &n, &o);
}

// The index on disk: MAGIC, then 36 bytes per block. Written to a new
// file, then renamed over the old one, so a crash leaves one or the other.
static void Save() {
  std::vector<uint8_t> out;
  {
    std::lock_guard<std::mutex> hold(g_lock);
    if (!g_dirty) return;
    g_dirty = false;
    out.resize(8 + g_blocks.size() * 36);
    memcpy(out.data(), &MAGIC, 8);
    uint8_t *p = out.data() + 8;
    for (auto &[k, e] : g_blocks) {
      memcpy(p, &k.file, 8), memcpy(p + 8, &k.block, 8), memcpy(p + 16, &e.slot, 8);
      memcpy(p + 24, &e.len, 4), memcpy(p + 28, &e.hash, 8);
      p += 36;
    }
  }
  HANDLE f = CreateFileW((g_dir + L"\\index.new").c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, 0, nullptr);
  DWORD n;
  WriteFile(f, out.data(), DWORD(out.size()), &n, nullptr);
  CloseHandle(f);
  MoveFileExW((g_dir + L"\\index.new").c_str(), (g_dir + L"\\index.bin").c_str(), MOVEFILE_REPLACE_EXISTING);
}
```

Points worth understanding:
- **`std::unordered_map` with a custom key** needs two things: `==` to compare keys, and a hash function object (`KeyHash`) to pick a bucket. Multiplying the block number by a large odd constant spreads consecutive blocks across buckets.
- **Two kinds of lock.** `g_lock` is an ordinary mutex for the index. `g_slabsLock` is a **`std::shared_mutex`**, a reader-writer lock like your SRW locks. Many readers can look up a slab handle at once (`shared_lock`), and only adding a slab takes it exclusively (`unique_lock`). It's separate from `g_lock` so a slow slab write never holds up index lookups.
- **The index format**, 36 bytes per block: file key (8), block (8), slot (8), length (4), hash (8). `memcpy` into a byte buffer rather than writing a struct, so the layout is exactly what's written, with no compiler padding. `MAGIC` at the front lets `Open` reject a file that isn't an index (or is an old format).
- **Write a new file, then rename** (`MoveFileExW` with `MOVEFILE_REPLACE_EXISTING`). A rename on the same drive is atomic. If the process dies mid-save, `index.bin` is still the old complete index, never half of a new one. This is the standard way to update a file safely.
- **A stale index is harmless.** The index is saved every 20 seconds, so after a crash it may name blocks whose slots were reused since. The hash catches those on read (Part 5).

---

## Part 4: Storing, and the clock

```cpp
// --- Part 4: storing, and the clock

// A slot to store into: a free one; else a new slab's, while there's room;
// else the clock hand's next slot not read since the hand last passed it.
// Index locked by the caller.
static bool TakeSlot(uint64_t &slot) {
  if (!g_free.empty()) {
    slot = g_free.back();
    g_free.pop_back();
    return true;
  }
  uint64_t slots = g_slots.size();
  ULARGE_INTEGER freeBytes;
  GetDiskFreeSpaceExW(g_dir.c_str(), &freeBytes, nullptr, nullptr);
  if (slots + SLAB_BLOCKS <= CAPACITY && freeBytes.QuadPart > KEEP_FREE + SLAB_BLOCKS * BLOCK) {
    std::unique_lock<std::shared_mutex> slabs(g_slabsLock);
    g_slabs.push_back(OpenSlab(g_slabs.size()));
    g_slots.resize(slots + SLAB_BLOCKS);
    for (uint64_t s = slots + SLAB_BLOCKS - 1; s > slots; s--) g_free.push_back(s);
    slot = slots;
    return true;
  }
  if (!slots) return false;
  for (uint64_t i = 0; i < 2 * slots; i++) {   // twice round at most: the first pass clears `read`
    uint64_t s = g_hand;
    g_hand = (g_hand + 1) % slots;
    Slot &x = g_slots[s];
    if (x.used && x.read) {
      x.read = false;   // a second chance
      continue;
    }
    if (x.used) g_blocks.erase(x.key);   // evicted
    x.used = false;
    slot = s;
    return true;
  }
  return false;
}

static void Store(const Pending &p) {
  uint64_t slot;
  {
    std::lock_guard<std::mutex> hold(g_lock);
    if (g_blocks.count(p.key) || !TakeSlot(slot)) return;
  }
  HANDLE slab;
  {
    std::shared_lock<std::shared_mutex> slabs(g_slabsLock);
    slab = g_slabs[slot / SLAB_BLOCKS];
  }
  WriteAt(slab, p.bytes.data(), (slot % SLAB_BLOCKS) * BLOCK, p.bytes.size());
  std::lock_guard<std::mutex> hold(g_lock);   // listed only once its bytes are on disk
  g_slots[slot] = {p.key, true, false};
  g_blocks[p.key] = {slot, uint32_t(p.bytes.size()), Hash(p.bytes.data(), p.bytes.size())};
  g_dirty = true;
  g_stored++;
}

static DWORD WINAPI Writer(void *) {
  ULONGLONG lastSave = GetTickCount64(), lastLog = lastSave;
  Totals logged{};
  for (;;) {
    Pending p;
    bool got = false;
    {
      std::unique_lock<std::mutex> q(g_queueLock);
      g_queued.wait_for(q, std::chrono::seconds(5), [] { return !g_queue.empty(); });
      if (!g_queue.empty()) {
        p = std::move(g_queue.front());
        g_queue.pop_front();
        got = true;
      }
    }
    if (got) Store(p);
    ULONGLONG now = GetTickCount64();
    if (now - lastSave > 20000) Save(), lastSave = now;
    if (now - lastLog > 30000) {
      Totals t = Count();
      fprintf(stderr, "hot cache, last 30 s: %llu MB from the cache, %llu MB from files, %llu blocks stored, %llu dropped\n",
              (unsigned long long)((t.fromCache - logged.fromCache) >> 20),
              (unsigned long long)((t.fromFiles - logged.fromFiles) >> 20),
              (unsigned long long)(t.stored - logged.stored), (unsigned long long)(t.dropped - logged.dropped));
      logged = t, lastLog = now;
    }
  }
}
```

### Where a new block goes

`TakeSlot` tries three things, in order:
1. **A free slot** from `g_free`.
2. **A new slab**, if the cache is under 20 GiB *and* the drive would keep more than 10 GiB free afterwards. A new slab's slots all go on the free list, and the first is used now. The slab file starts empty and grows as slots are written. Windows doesn't allocate the whole gigabyte up front, so a cache with a few blocks in it is a few small files.
3. **Eviction**, when there's no room for more.

### The clock algorithm

When the cache is full, which block do you throw away? The ideal is the one needed furthest in the future, which nobody can know. A good approximation is **least recently used**, but tracking exact recency for 300,000 slots costs a lot on every read. The **clock** gets most of the benefit cheaply:
- Each slot has a **`read`** bit, set whenever the block is read from the cache (Part 5).
- A **hand** sweeps round the slots like a clock hand. At each slot: if `read` is set, clear it and move on (a "second chance"); if it's clear, evict that slot's block.

A block read since the hand last passed survives one more sweep. A block nobody has read since goes. Blocks the title loads every run keep their bit set and stay. That's what you want for a cache across runs: start-up data stays, data from a level you visited once ages out. Two full turns is the most a search can take: the first turn clears every bit, so the second must find a slot.

### Promises in the code

- **The block is listed only after its bytes are written** (`Store`'s last lock). A reader can never find an index entry whose slot is still being written. A crash between the write and the listing just loses that copy.
- **The writer waits with `wait_for` (5 seconds)**, not plain `wait`, so it wakes regularly even with nothing to store, to save the index and log.
- **The log line shows differences** since the last line (`t - logged`), so each line says what the last 30 seconds did.

---

## Part 5: Opening, and reading

```cpp
void Open(const std::wstring &dir) {
  if (g_open) return;
  g_dir = dir;
  CreateDirectoryW(g_dir.c_str(), nullptr);
  // The slabs on disk, then the index entries that fit them.
  for (;;) {
    wchar_t name[32];
    swprintf(name, 32, L"\\slab-%04zu.bin", g_slabs.size());
    if (GetFileAttributesW((g_dir + name).c_str()) == INVALID_FILE_ATTRIBUTES) break;
    g_slabs.push_back(OpenSlab(g_slabs.size()));
  }
  g_slots.resize(g_slabs.size() * SLAB_BLOCKS);
  HANDLE f = CreateFileW((g_dir + L"\\index.bin").c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, 0, nullptr);
  if (f != INVALID_HANDLE_VALUE) {
    LARGE_INTEGER size;
    GetFileSizeEx(f, &size);
    std::vector<uint8_t> in(size_t(size.QuadPart));
    DWORD n;
    ReadFile(f, in.data(), DWORD(in.size()), &n, nullptr);
    CloseHandle(f);
    if (in.size() >= 8 && !memcmp(in.data(), &MAGIC, 8))
      for (size_t at = 8; at + 36 <= in.size(); at += 36) {
        Key k;
        Entry e;
        memcpy(&k.file, &in[at], 8), memcpy(&k.block, &in[at + 8], 8), memcpy(&e.slot, &in[at + 16], 8);
        memcpy(&e.len, &in[at + 24], 4), memcpy(&e.hash, &in[at + 28], 8);
        if (e.slot >= g_slots.size() || e.len > BLOCK || g_slots[e.slot].used) continue;   // doesn't fit: skipped
        g_slots[e.slot] = {k, true, false};
        g_blocks[k] = e;
      }
  }
  for (uint64_t s = g_slots.size(); s-- > 0;)
    if (!g_slots[s].used) g_free.push_back(s);
  CreateThread(nullptr, 0, Writer, nullptr, 0, nullptr);
  g_open = true;
  fprintf(stderr, "hot cache: open, %zu blocks (%llu MB)\n", g_blocks.size(),
          (unsigned long long)(g_blocks.size() * BLOCK >> 20));
}
```

`Open` trusts nothing it reads. Slabs are counted from the files actually present. Index entries are kept only if they fit: a slot that exists, a length no larger than a block, and a slot not claimed twice. Everything else is skipped, not fatal. Then every slot not in use goes on the free list. The loop runs from the top down so that `g_free.back()`, the next one taken, is the lowest slot. `g_open` is set **last**, after the writer has started, so no reader uses the cache half-built.

```cpp
// --- Part 5: reading

// Block `block` of `file` from the cache into `out` (BLOCK bytes of room):
// its length, or -1 if it isn't held or its check fails (then dropped).
static long long Cached(uint64_t file, uint64_t block, uint8_t *out) {
  Entry e;
  {
    std::lock_guard<std::mutex> hold(g_lock);
    auto it = g_blocks.find({file, block});
    if (it == g_blocks.end()) return -1;
    e = it->second;
    g_slots[e.slot].read = true;   // the clock spares it once
  }
  HANDLE slab;
  {
    std::shared_lock<std::shared_mutex> slabs(g_slabsLock);
    slab = g_slabs[e.slot / SLAB_BLOCKS];
  }
  size_t got;
  ReadAt(slab, out, (e.slot % SLAB_BLOCKS) * BLOCK, e.len, &got);
  if (got == e.len && Hash(out, e.len) == e.hash) return e.len;
  std::lock_guard<std::mutex> hold(g_lock);   // wrong: forget it, so it's stored again
  auto it = g_blocks.find({file, block});
  if (it != g_blocks.end() && it->second.slot == e.slot) {
    g_blocks.erase(it);
    g_slots[e.slot].used = false;
    g_free.push_back(e.slot);
    g_dirty = true;
  }
  g_dropped++;
  return -1;
}

bool Read(uint64_t key, HANDLE file, uint64_t offset, void *out, size_t bytes) {
  auto *dst = (uint8_t *)out;
  if (!g_open) {   // no cache: the file, as before
    size_t got;
    return ReadAt(file, dst, offset, bytes, &got) && got == bytes;
  }
  uint64_t end = offset + bytes;
  static thread_local std::vector<uint8_t> buf;
  for (uint64_t block = offset / BLOCK; block * BLOCK < end;) {
    if (buf.size() < BLOCK) buf.resize(BLOCK);
    long long len = Cached(key, block, buf.data());
    if (len >= 0) {
      uint64_t from = block * BLOCK > offset ? block * BLOCK : offset;
      uint64_t to = block * BLOCK + len < end ? block * BLOCK + len : end;
      if (from < to) memcpy(dst + (from - offset), buf.data() + (from - block * BLOCK), to - from);
      g_fromCache += to - from;
      if (block * BLOCK + len < end && len < (long long)BLOCK) return false;   // the file ends
      block++;
      continue;
    }
    // The run of blocks the cache doesn't hold, read at once, whole blocks.
    uint64_t stop = block + 1;
    {
      std::lock_guard<std::mutex> hold(g_lock);
      while (stop * BLOCK < end && !g_blocks.count({key, stop})) stop++;
    }
    size_t want = size_t((stop - block) * BLOCK);
    if (buf.size() < want) buf.resize(want);
    size_t got;
    if (!ReadAt(file, buf.data(), block * BLOCK, want, &got)) return false;
    uint64_t from = block * BLOCK > offset ? block * BLOCK : offset;
    uint64_t to = block * BLOCK + got < end ? block * BLOCK + got : end;
    if (from < to) memcpy(dst + (from - offset), buf.data() + (from - block * BLOCK), to - from);
    g_fromFiles += to > from ? to - from : 0;
    // Hand the blocks to the writer; never wait for it.
    {
      std::lock_guard<std::mutex> q(g_queueLock);
      for (uint64_t b = block; b < stop && (b - block) * BLOCK < got && g_queue.size() < QUEUE; b++) {
        size_t n = size_t(got - (b - block) * BLOCK < BLOCK ? got - (b - block) * BLOCK : BLOCK);
        const uint8_t *first = buf.data() + (b - block) * BLOCK;
        g_queue.push_back({{key, b}, std::vector<uint8_t>(first, first + n)});
      }
    }
    g_queued.notify_one();
    if (to < end) return false;   // the file ends
    block = stop;
  }
  return true;
}
} // namespace HotCache
```

### Reading a range, block by block

A request asks for `bytes` at `offset`, say 200,000 bytes from offset 100,000. That touches blocks 1 to 4 (block 1 starts at 65,536). `Read` walks those blocks:
- **A held block** comes from its slot. Then the part inside the request (`from`–`to`) is copied out. The first and last blocks are usually only partly wanted.
- **A run of missing blocks** is read from the file **in one go**: from the first missing block up to the next block the cache holds (`stop`), as whole blocks. One large read is much faster than several small ones, especially on a hard drive. Reading whole blocks, even beyond the request's range, is what lets them be stored as cache blocks.
- **The writer gets copies** of the blocks just read, unless its queue is full (4,096 blocks, 256 MiB). Then they're simply not stored this time: promise 1 says never wait.

**The file's last block** is usually short. Its length (`len`, or `got`) is less than 64 KiB, which is why entries store a length. When a request reaches past it, `Read` returns `false`, and the request fails with `END_OF_FILE`, exactly as a plain read would.

**A bad block** fails `Cached`'s hash check. It's removed from the index (only if the index still points at that slot: another thread may have replaced it meanwhile), counted as dropped, and treated as missing, so it's read from the file and queued to be stored again. That's promise 2 in action.

> **Exercise 5.1:** a request reads 100 bytes at offset 65,500. Which blocks does `Read` touch, and how many bytes come from each?

---

## Part 6: Wiring it in

The file object gets its key:

```cpp
// src/HLE/DStorage.cpp
#include "HotCache.h"

struct File {
  Objects::Object base;
  HANDLE handle;
  uint64_t key;   // its identity in the hot cache (lab 07)
};
```

In `OpenTitleFile`, with the title's path (not the host path):

```cpp
  *out = new File{{g_fileTable, 1, "dstorage file"}, h, HotCache::KeyOf(path, h)};
```

`ReadSource` becomes one line:

```cpp
// `size` bytes of the request's file from its offset, into our own buffer.
static HRESULT ReadSource(const Request &r, uint8_t *out) {
  auto *file = (const File *)r.source;
  return HotCache::Read(file->key, file->handle, r.offset, out, r.sourceSize) ? S_OK : END_OF_FILE;
}
```

Notice what *doesn't* change. `HotCache::Read` writes into `out`, your own buffer (lab 03's rule), and the hot cache never sees title memory at all.

Open the cache in `main`, before the title starts:

```cpp
// src/Wolfhound.cpp
#include "HotCache.h"
...
  ExceptionHandler::CrashReporter::InstallCrashReporter(peMapper.mappedBase, peMapper.mappedSize);
  Memory::InstallTraps();
  HotCache::Open(HotCache::DefaultDir());
```

Add `HotCache.cpp` to both projects (create the `src\DStorage` folder) and `HotCache.h` to Wolfhound's headers.

---

## Part 7: Prove it

```cpp
TEST_CLASS(LabDs07HotCache) {
  static std::wstring CacheDir() {
    std::string d = TestDir() + "\\hot";
    return std::wstring(d.begin(), d.end());
  }

  // Waits (up to 5 s) until the writer has stored `n` more blocks.
  static void WaitStored(uint64_t before, uint64_t n) {
    for (int ms = 0; ms < 5000 && HotCache::Count().stored < before + n; ms++) Sleep(1);
  }

 public:
  TEST_CLASS_INITIALIZE(OpenACacheOfOurOwn) {
    // A fresh cache for each run: clear what an earlier run left.
    std::wstring dir = CacheDir();
    WIN32_FIND_DATAW f;
    HANDLE h = FindFirstFileW((dir + L"\\*").c_str(), &f);
    if (h != INVALID_HANDLE_VALUE) {
      do DeleteFileW((dir + L"\\" + f.cFileName).c_str());
      while (FindNextFileW(h, &f));
      FindClose(h);
    }
    HotCache::Open(dir);
  }

  TEST_METHOD(TheSecondReadComesFromTheCache) {
    auto data = Pattern(5 << 16, 6);
    TitleFile("ds07.bin", data);
    std::string path = TestDir() + "\\ds07.bin";
    HANDLE file = CreateFileA(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, 0, nullptr);
    uint64_t key = HotCache::KeyOf(L"G:\\ds07.bin", file);
    std::vector<uint8_t> out(data.size());
    HotCache::Totals before = HotCache::Count();
    Assert::IsTrue(HotCache::Read(key, file, 0, out.data(), out.size()));
    Assert::IsTrue(out == data);
    WaitStored(before.stored, 5);
    std::fill(out.begin(), out.end(), 0);
    HotCache::Totals middle = HotCache::Count();
    Assert::IsTrue(HotCache::Read(key, file, 0, out.data(), out.size()));
    Assert::IsTrue(out == data);
    Assert::AreEqual(middle.fromCache + data.size(), HotCache::Count().fromCache, L"all of it from the cache");
    CloseHandle(file);
  }

  TEST_METHOD(ACorruptBlockIsDroppedNotReturned) {
    auto data = Pattern(1 << 16, 8);
    TitleFile("ds07b.bin", data);
    std::string path = TestDir() + "\\ds07b.bin";
    HANDLE file = CreateFileA(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, 0, nullptr);
    uint64_t key = HotCache::KeyOf(L"G:\\ds07b.bin", file);
    std::vector<uint8_t> out(data.size());
    HotCache::Totals before = HotCache::Count();
    HotCache::Read(key, file, 0, out.data(), out.size());
    WaitStored(before.stored, 1);
    // Spoil every stored block on disk: the slab is shared for writing.
    HANDLE slab = CreateFileW((CacheDir() + L"\\slab-0000.bin").c_str(), GENERIC_WRITE,
                              FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr, OPEN_EXISTING, 0, nullptr);
    LARGE_INTEGER size;
    GetFileSizeEx(slab, &size);
    std::vector<uint8_t> junk(size_t(size.QuadPart), 0x5A);
    DWORD n;
    WriteFile(slab, junk.data(), DWORD(junk.size()), &n, nullptr);
    CloseHandle(slab);
    std::fill(out.begin(), out.end(), 0);
    Assert::IsTrue(HotCache::Read(key, file, 0, out.data(), out.size()));
    Assert::IsTrue(out == data, L"the file's bytes, not the spoiled ones");
    Assert::IsTrue(HotCache::Count().dropped > before.dropped);
    CloseHandle(file);
  }
};
```

The cache lives in the test folder (`%TEMP%\WolfhoundDStorageTests\hot`) and is cleared when the class starts, so every run begins cold. The second test proves promise 2: the bytes on disk are deliberately wrong, and `Read` still returns the file's.

**Order between test classes.** Once `LabDs07HotCache` has opened the cache, other DirectStorage tests in the same run read through it. That's harmless: they get the same bytes either way. That's promise 2 again.

---

## Part 8: The title, and what's left

Run the title:

```
hot cache: open, 0 blocks (0 MB)
[pass] DStorageGetFactory -> S_OK
[pass] dstorage SetStagingBufferSize(0x2000000) -> S_OK

========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x2237178
```

The same stop as lab 02: the title hasn't reached its loading yet. The cache folder now exists in `%LOCALAPPDATA%\Wolfhound\hot`, empty. The first time the title loads through DirectStorage, the log will show `OpenTitleFile` and `CreateQueue` lines, then every 30 seconds a hot-cache line. On the second run, its "MB from the cache" is the number to watch.

### What these labs leave out

Each of these is a self-contained piece of work, for when the title's log asks for it:

| Missing | When you'd need it | Where to look |
|---|---|---|
| **BCPack** unpacking | requests failing with "BCPack isn't unpacked yet" | NVictory `bcpack.rs` |
| **Priorities**: high-priority queues served first, by weighted round robin, about 10× per level, counted in bytes | streaming stutters behind bulk loading | NVictory `dstorage.rs`, `Lanes::start` |
| **A staging limit**: at most 32 MiB of compressed data in flight | memory use spikes during loads | NVictory `staging_bytes` |
| **Inflating in place** for address destinations, saving a copy | profiling says copies matter | lab 04, Part 3 |
| **A handle per worker**: Windows serialises reads on one synchronous handle | a cold cache loads slowly with idle workers | NVictory's `Io::Handles` |
| **The title's own file calls** (`CreateFileW` and friends) through `HleHostPath` | `[missing]`/failed opens of `G:\` paths outside DirectStorage | your `src/HLE/Files.cpp` (memory lab 10 wraps `ReadFile`/`WriteFile`); the fork's has more |

---

## Done when

- [ ] blocks are stored by a writer thread and never waited for;
- [ ] every block read from the cache is hash-checked, and bad ones are dropped and re-read;
- [ ] the index survives restarts, and is saved by write-then-rename;
- [ ] a full cache evicts by the clock;
- [ ] DirectStorage reads go through `HotCache::Read`, and `main` opens the cache;
- [ ] all 22 `LabDs` tests pass.

---

## Answers

<details>
<summary>Exercise 5.1</summary>

Bytes 65,500 to 65,599. Block 0 covers 0–65,535 and block 1 starts at 65,536, so the request touches **both**: 36 bytes from block 0 (65,500 to 65,535) and 64 bytes from block 1 (65,536 to 65,599). If neither is held, `Read` reads both whole blocks in one 128 KiB read, copies out the 100 bytes, and queues both blocks for storing. A tiny request near a block boundary costs two blocks. On a cold cache that's the price of being able to serve the next request from the cache.
</details>
