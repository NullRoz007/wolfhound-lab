# Lab DS 04: zlib with libdeflate

**Goal:** compressed requests. Most of the title's data is stored compressed with **zlib**. You'll add a decompression library to Wolfhound, inflate requests marked `ZLIB` from a file or from memory, and refuse **BCPack** (the console's texture compression) clearly.

**Time:** half a day to a day.

**You'll touch:** new `third_party/libdeflate/` (copied), both project files, `src/HLE/DStorage.cpp`, `DStorageTests.cpp`.

**Test file:** add `#include "libdeflate.h"` to the top of `DStorageTests.cpp` (lab 01's table).

**Before you start:** lab 03 is done.

---

## Part 0: What zlib is

Compression finds repetition in data and describes it more briefly. **DEFLATE**, the algorithm inside zip files, PNG images and zlib, does it in two layers:
1. **LZ77: "copy from earlier".** As it walks the data, it looks for byte sequences that already appeared. Instead of storing `the cat sat on the mat` in full, it stores `the cat sat on` and then "copy 4 bytes from 11 back" (` the`), then `mat`. In game data (repeated vertex formats, padding, similar records), long copies are common.
2. **Huffman coding: "short codes for common symbols".** The literal bytes and copy instructions left over are written with variable-length codes, so frequent ones take fewer bits.

**zlib** is DEFLATE with a small wrapper:

```
┌────────┬──────────────────────────────┬───────────┐
│ 2 bytes│ DEFLATE data                 │ 4 bytes   │
│ header │ (LZ77 + Huffman)             │ Adler-32  │
└────────┴──────────────────────────────┴───────────┘
  78 9C    ...                            checksum of the uncompressed bytes
```

The header says "this is DEFLATE, with this window size". The Adler-32 checksum at the end lets the decompressor confirm it produced the right bytes. A request's `sourceSize` covers all of it; its `destinationSize` is the room for the uncompressed result.

**Decompressing** ("inflating") is the CPU-heavy part of loading. The console has a hardware block that does it on the way from the SSD. You'll do it on CPU threads, which is why lab 06 runs requests in parallel.

---

## Part 1: libdeflate

You could write an inflater; it's a classic exercise. But speed matters here, since the title inflates gigabytes per load. **libdeflate** is a small C library built for exactly this case: whole-buffer compression and decompression (the input and output are both fully in memory, which is what a request is), and among the fastest DEFLATE decoders available. It's MIT-licensed, so you can include its source in your repository.

### Vendoring it

"Vendoring" means copying a library's source into your project rather than installing it. Download a release of libdeflate's source (`github.com/ebiggers/libdeflate`; these labs used 1.27) and copy these into a new `third_party\libdeflate` folder at the top of your repository, next to `Wolfhound.sln`:
- `libdeflate.h`: the public header, the only one you include;
- `common_defs.h`: shared definitions the library's sources use;
- `COPYING`: the licence. Keep it with the code. The MIT licence asks that its text travel with copies.
- `lib\`: the whole folder (sources and their private headers).

You don't need the rest (build scripts, tests, programs).

### Building it

libdeflate is **C**, not C++. Visual Studio compiles `.c` files as C automatically. Add these to **Wolfhound.vcxproj**, the decompression side only:

```xml
    <ClCompile Include="..\third_party\libdeflate\lib\deflate_decompress.c" />
    <ClCompile Include="..\third_party\libdeflate\lib\zlib_decompress.c" />
    <ClCompile Include="..\third_party\libdeflate\lib\adler32.c" />
    <ClCompile Include="..\third_party\libdeflate\lib\utils.c" />
    <ClCompile Include="..\third_party\libdeflate\lib\x86\cpu_features.c" />
```

| File | What it is |
|---|---|
| `deflate_decompress.c` | the DEFLATE decoder: the real work |
| `zlib_decompress.c` | the zlib wrapper: header and checksum |
| `adler32.c` | the checksum |
| `utils.c` | memory allocation helpers |
| `x86\cpu_features.c` | detects your CPU's instruction sets (AVX2, and so on), so libdeflate can pick its fastest code |

Add the same five to **WolfhoundTests.vcxproj**, plus the **compression** side. The tests need to make zlib data to feed your code:

```xml
    <ClCompile Include="..\third_party\libdeflate\lib\deflate_compress.c" />
    <ClCompile Include="..\third_party\libdeflate\lib\zlib_compress.c" />
```

And two settings in each project:
- **Include directory**, so `#include "libdeflate.h"` is found. In Wolfhound, add `$(ProjectDir)..\third_party\libdeflate;` to `AdditionalIncludeDirectories`. In the tests, add `..\third_party\libdeflate;`. (In Visual Studio: Project → Properties → C/C++ → General → Additional Include Directories.)
- **C language standard: C17.** libdeflate uses modern C. Add `<LanguageStandard_C>stdc17</LanguageStandard_C>` next to the existing `<LanguageStandard>stdcpp20</LanguageStandard>`. (Properties → C/C++ → Language → C Language Standard.) Without it, MSVC compiles C in an old mode and stops at libdeflate's code.

---

## Part 2: Inflating

```cpp
// src/HLE/DStorage.cpp: add the include
#include "libdeflate.h"

// Inflates a zlib stream. A stream that ends short of `room` is fine:
// `*written` says how much it made.
static bool Inflate(const uint8_t *in, size_t inBytes, uint8_t *out, size_t room, size_t *written) {
  thread_local libdeflate_decompressor *inflater = libdeflate_alloc_decompressor();
  return libdeflate_zlib_decompress(inflater, in, inBytes, out, room, written) == LIBDEFLATE_SUCCESS;
}
```

- **One decompressor per thread.** A `libdeflate_decompressor` holds working tables while it decodes, so two threads can't share one at the same time. Allocating one per request would work but costs about 10 KB of allocation each time. `thread_local` gives each thread its own, made on first use and kept.
- **`written` (libdeflate calls it `actual_out_nbytes_ret`)** turns on "the output may be shorter than `room`". Without it, libdeflate insists on filling `room` exactly. The console doesn't require that, and the title's streams fill their destinations exactly anyway. Accepting short streams costs nothing.
- **Failure** is `LIBDEFLATE_BAD_DATA` (a corrupt stream or a wrong checksum) or `LIBDEFLATE_INSUFFICIENT_SPACE` (the data inflates past `room`). Both mean the title's data or request is wrong: report `INVALID_DATA`.

---

## Part 3: Run, with zlib

Split "where the bytes go" out of `Run` into `Put`. Lab 05 gives it a second kind of destination.

```cpp
// Writes `n` bytes to the request's destination.
static HRESULT Put(const Request &r, const uint8_t *bytes, size_t n) {
  memcpy(r.destination, bytes, n);
  return S_OK;
}

static HRESULT Run(const Request &r) {
  constexpr uint64_t KNOWN = ZLIB | BCPACK | PAGE_DESTINATION | MEMORY_SOURCE;
  if (r.options & ~KNOWN) return Fail(r, E_NOTIMPL, "options we don't know");
  if (r.options & BCPACK) return Fail(r, E_NOTIMPL, "BCPack isn't unpacked yet");
  if (r.options & PAGE_DESTINATION) return Fail(r, E_NOTIMPL, "not yet (lab 05)");
  if (!r.source || !r.destination) return Fail(r, E_INVALIDARG, "no source or destination");

  // 1. The source bytes: the title's memory, or the file read into a buffer of ours.
  thread_local std::vector<uint8_t> source, out;
  const uint8_t *src = (const uint8_t *)r.source;
  if (!(r.options & MEMORY_SOURCE)) {
    if (source.size() < r.sourceSize) source.resize(r.sourceSize);
    if (FAILED(ReadSource(r, source.data()))) return Fail(r, END_OF_FILE, "the file ends first");
    src = source.data();
  }
  // 2. Uncompressed: the source is the data.
  if (!(r.options & ZLIB)) {
    if (r.sourceSize > r.destinationSize) return Fail(r, E_INVALIDARG, "source larger than destination");
    return Put(r, src, r.sourceSize);
  }
  // 3. zlib: inflated into a buffer of ours, then written.
  if (out.size() < r.destinationSize) out.resize(r.destinationSize);
  size_t n;
  if (!Inflate(src, r.sourceSize, out.data(), r.destinationSize, &n)) return Fail(r, INVALID_DATA, "a bad zlib stream");
  return Put(r, out.data(), n);
}
```

The shape is now three steps: **get the source bytes, decode them, put them**. Every kind of request is a choice at each step: file or memory, plain or zlib, address or pages.

**Why inflate into `out` and then copy, instead of inflating straight into the destination?** For an address destination you *could* inflate in place, which saves a copy. It would even be safe with trapped title memory: libdeflate writes with ordinary CPU instructions, so a trapped page faults and your handler deals with it, unlike lab 03's `ReadFile`. But lab 05's page destinations aren't one contiguous block of memory, so they'd need the buffer anyway. One path for both is simpler to get right. Once everything works, inflating address destinations in place is an easy speed-up; the roadmap's "What these labs leave out" lists it.

---

## Part 4: BCPack, refused

Bits 1–4 of `options` name a **BC format** (BC1 to BC7). They're the block-compressed texture formats GPUs read directly. **BCPack** is the console's extra compression on top: it re-encodes BC blocks so they compress far better, and the console's hardware undoes it on the way in. When both `ZLIB` and a BC format are set, the order is zlib first, then BCPack, with `intermediateSize` the size between the two.

Unpacking BCPack is a substantial project of its own. A decoder is about 1,500 lines with its tables. These labs refuse it, with `E_NOTIMPL` and a log line naming the request. If the title's textures turn out to need it, the log will show it.

---

## Part 5: Prove it

A helper that makes zlib data, using libdeflate's compressor (the test project builds it):

```cpp
static std::vector<uint8_t> Zlib(const std::vector<uint8_t> &plain) {
  libdeflate_compressor *c = libdeflate_alloc_compressor(6);
  std::vector<uint8_t> out(libdeflate_zlib_compress_bound(c, plain.size()));
  out.resize(libdeflate_zlib_compress(c, plain.data(), plain.size(), out.data(), out.size()));
  libdeflate_free_compressor(c);
  return out;
}
```

Level 6 is zlib's usual default. `compress_bound` is the most the output could be, so the buffer is always big enough. The result is then trimmed to the real size.

```cpp
TEST_CLASS(LabDs04Zlib) {
 public:
  TEST_METHOD(ZlibFromAFileInflates) {
    auto plain = Pattern(300000, 3);
    auto packed = Zlib(plain);
    std::vector<uint8_t> file(5000, 0xEE);   // something before it, so the offset matters
    file.insert(file.end(), packed.begin(), packed.end());
    void *f = Open(TitleFile("ds04.bin", file));
    std::vector<uint8_t> to(plain.size());
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Enqueue(q, FileRead(f, 5000, uint32_t(packed.size()), to.data(), uint32_t(to.size()), DStorage::ZLIB));
    EnqueueStatus(q, a, 0);
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
    Assert::IsTrue(to == plain);
  }

  TEST_METHOD(ZlibFromMemoryInflates) {
    auto plain = Pattern(70000, 5);
    auto packed = Zlib(plain);
    std::vector<uint8_t> to(plain.size());
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Enqueue(q, FileRead(packed.data(), 0, uint32_t(packed.size()), to.data(), uint32_t(to.size()),
                        DStorage::ZLIB | DStorage::MEMORY_SOURCE));
    EnqueueStatus(q, a, 0);
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
    Assert::IsTrue(to == plain);
  }

  TEST_METHOD(BadStreamsAndBCPackFail) {
    auto junk = Pattern(1000, 11);
    std::vector<uint8_t> to(4096);
    void *a = NewStatusArray(2);
    void *q = NewQueue();
    Enqueue(q, FileRead(junk.data(), 0, 1000, to.data(), 4096, DStorage::ZLIB | DStorage::MEMORY_SOURCE));
    EnqueueStatus(q, a, 0);
    Enqueue(q, FileRead(junk.data(), 0, 1000, to.data(), 4096, (1 << 1) | DStorage::MEMORY_SOURCE));   // BC1
    EnqueueStatus(q, a, 1);
    Submit(q);
    Assert::AreEqual(DStorage::INVALID_DATA, Wait(a, 0));
    Assert::AreEqual(E_NOTIMPL, Wait(a, 1));
  }
};
```

`Pattern` data compresses well. It's a slowly shifting arithmetic sequence, which is exactly the repetition LZ77 finds. That's fine: the tests check that the bytes come back right, not the compression ratio.

> **Exercise 5.1:** in `BadStreamsAndBCPackFail`, why can each request have its own status entry instead of sharing one?

---

## Done when

- [ ] libdeflate is vendored with its licence, and builds in both projects;
- [ ] zlib requests inflate from files and from memory;
- [ ] bad streams fail with `INVALID_DATA`, and BCPack with `E_NOTIMPL`, each logged;
- [ ] `LabDs04Zlib` passes.

---

## Answers

<details>
<summary>Exercise 5.1</summary>

With one status after both requests, it would carry only the **first** failure (Rule 3 from lab 03): `INVALID_DATA`. The `E_NOTIMPL` from the BCPack request would never be seen. A status after each request gives each failure its own report. That's also how you'd find out which request in a title's batch failed: the log line, rather than the status.
</details>
