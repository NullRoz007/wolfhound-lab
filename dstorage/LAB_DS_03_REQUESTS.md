# Lab DS 03: requests and statuses

**Goal:** queues that work. The title enqueues **requests** ("read these bytes of that file and write them here") and **status entries** ("tell me when everything before this is done"), then submits. You'll run the requests and complete the statuses **in order**, each carrying the first failure since the one before it. In this lab requests run right inside `Submit`, on the title's thread; lab 06 moves them to workers without changing these rules.

**Time:** about a day.

**You'll touch:** `include/DStorage.h`, `src/HLE/DStorage.cpp`, `DStorageTests.cpp`.

**Test file:** add `using DStorage::Request;` to the top of `DStorageTests.cpp` (lab 01's table).

**Before you start:** lab 02 is done.

---

## Part 0: A request, byte by byte

The title builds each request as a 0x48-byte structure and passes its address to `EnqueueRequest`. Add it to `DStorage.h`, with the option bits and the two results only DirectStorage produces:

```cpp
// include/DStorage.h, inside namespace HLE::DStorage

// Request options.
constexpr uint64_t ZLIB = 1;                     // inflate zlib data
constexpr uint64_t BCPACK = 0xFull << 1;         // bits 1-4: a BC format to unpack (0: none)
constexpr uint64_t PAGE_DESTINATION = 1ull << 21; // destination: a list of physical pages
constexpr uint64_t MEMORY_SOURCE = 1ull << 22;    // source: an address, not a file

// Results the title can see.
constexpr HRESULT END_OF_FILE = HRESULT(0x80070026);    // HRESULT_FROM_WIN32(ERROR_HANDLE_EOF)
constexpr HRESULT INVALID_DATA = HRESULT(0x8007000D);   // HRESULT_FROM_WIN32(ERROR_INVALID_DATA)

// One read, as the title builds it: 0x48 bytes.
struct Request {
  uint64_t options;
  void *destination;          // an address, or with PAGE_DESTINATION a list of page numbers
  uint64_t pageOffset;        // with PAGE_DESTINATION: low 16 bits, where in the first page
  uint32_t destinationSize;
  const void *source;         // our file object, or with MEMORY_SOURCE an address
  uint64_t offset;            // where in the file
  uint32_t sourceSize;
  uint32_t intermediateSize;  // between zlib and BCPack
  uint64_t tag;               // for cancelling; the title leaves it 0
  const char *name;           // for debugging; may be null
};
static_assert(sizeof(Request) == 0x48, "the title's layout");
static_assert(offsetof(Request, source) == 0x20, "the title's layout");
static_assert(offsetof(Request, name) == 0x40, "the title's layout");
```

| Offset | Field | What it says |
|---|---|---|
| 0x00 | `options` | how to read, decompress and write (bits below) |
| 0x08 | `destination` | where the result goes: an address, or (lab 05) a list of page numbers |
| 0x10 | `pageOffset` | lab 05 |
| 0x18 | `destinationSize` | room at the destination; the *uncompressed* size |
| 0x1C | *(padding)* | 4 bytes, so `source` sits on a multiple of 8 |
| 0x20 | `source` | **one of your file objects**, or with `MEMORY_SOURCE` an address in title memory |
| 0x28 | `offset` | where in the file to start |
| 0x30 | `sourceSize` | how many bytes to read; the *compressed* size |
| 0x34 | `intermediateSize` | the size between two decompression stages (zlib, then BCPack) |
| 0x38 | `tag` | for cancelling requests by tag; the title leaves it 0 |
| 0x40 | `name` | a debugging name, often null |

Notice `source`. When the title opens a file (lab 02), it gets back **your** `File` object, and it puts that same pointer in its requests. So `(const File *)r.source` gives you your handle back. The title never needs to know what's inside.

The options this lab handles: none (a plain copy from a file) and `MEMORY_SOURCE` (a plain copy from memory). `ZLIB` comes in lab 04, `PAGE_DESTINATION` in lab 05. `BCPACK` gets refused (lab 04 explains it). Any other bit is something this title doesn't use, so you refuse it too.

---

## Part 1: The rules of a queue

Here's what the title does with a queue, with one status array `A`:

```
EnqueueRequest(r0)          numbered 0
EnqueueRequest(r1)          numbered 1
EnqueueStatus(A, 0)         "A[0]: when 0 and 1 are done"       A[0] = E_PENDING now
EnqueueRequest(r2)          numbered 2
EnqueueStatus(A, 1)         "A[1]: when 0, 1 and 2 are done"    A[1] = E_PENDING now
Submit()                    everything above starts
... later: IsComplete(A, 1)?
```

Three rules govern it.

**Rule 1: nothing starts before `Submit`.** Enqueued requests wait. This isn't just politeness. The title often fills in parts of a request *after* enqueueing it: for page destinations (lab 05), it writes the page numbers into the list during its own submit step, just before calling yours. Start requests early, when a queue is half full, and about 2,000 requests per load read their page lists before the title has filled them in. Their data lands in whatever pages the lists held from earlier: wrong textures and corrupted models, with no error anywhere.

**Rule 2: a status entry completes once every request enqueued before it has finished.** Not just the ones since the previous status: *every* earlier one. So statuses complete in order. `A[1]` can't complete before `A[0]`.

**Rule 3: a status carries the first failure since the previous status.** If `r1` fails, `A[0]` gets `r1`'s error. If `r2` then succeeds, `A[1]` gets `S_OK`. Each failure is reported once, at the first status after it. If two requests fail between statuses, the earlier one (in queue order) is reported.

An entry is set to `E_PENDING` **when it's enqueued**, not when submitted. The title may poll it any time after enqueueing, and it must not look complete before its requests have even started.

> **Exercise 1.1:** a queue gets `r0` (succeeds), `S(A,0)`, `r1` (fails, E_INVALIDARG), `r2` (fails, END_OF_FILE), `r3` (succeeds), `S(A,1)`, `r4` (succeeds), `S(A,2)`. What does each entry end up holding?

---

## Part 2: Keeping order

Lab 06 will run requests in parallel, so they'll *finish* in any order. Design for that now, even though this lab runs them one at a time.

Number each request as it's submitted: 0, 1, 2, and so on. The queue keeps:
- **`enqueued`**: how many requests have been submitted;
- **`done`**: every request numbered below this has finished;
- **`results`**: one entry per request from `done` upward, holding `RUNNING` or that request's result;
- **`firstError`**: the first failure seen since the last status was written;
- **`statuses`**: submitted status entries not written yet, each with **`before`**, the number of requests enqueued before it.

A status can be written once `done >= before`.

```cpp
// src/HLE/DStorage.cpp

constexpr HRESULT RUNNING = E_PENDING;   // a result not in yet (Run never returns it)

// A status entry waiting to be written: once every request enqueued before
// it has finished.
struct Status {
  uint64_t before;   // how many requests were enqueued before it
  StatusArray *array;
  uint32_t index;
};

struct Queue {
  Objects::Object base;
  std::mutex lock;                     // everything below
  uint16_t capacity = 0;
  bool closed = false;
  // Enqueued, not yet submitted.
  std::vector<DStorage::Request> unsubmitted;
  std::vector<Status> unsubmittedStatuses;
  // Submitted. Requests are numbered 0, 1, 2... in the order enqueued.
  uint64_t enqueued = 0;               // requests submitted so far
  uint64_t done = 0;                   // every request below this has finished
  std::deque<HRESULT> results;         // from `done` on: RUNNING, or the result
  HRESULT firstError = S_OK;           // the first failure since the last status written
  std::deque<Status> statuses;         // submitted, not yet written
};
```

Then one function moves the queue forward as far as it can:

```cpp
// Writes every status whose requests have all finished, in order, each
// with the first failure since the one before it. Queue locked by the caller.
static void Advance(Queue *q) {
  for (;;) {
    while (!q->statuses.empty() && q->statuses.front().before <= q->done) {
      Status s = q->statuses.front();
      q->statuses.pop_front();
      s.array->entries[s.index].store(q->firstError, std::memory_order_release);
      q->firstError = S_OK;
    }
    if (q->results.empty() || q->results.front() == RUNNING) return;
    if (FAILED(q->results.front()) && q->firstError == S_OK) q->firstError = q->results.front();
    q->results.pop_front();
    q->done++;
  }
}
```

Read the loop carefully, because its **order** is the point. Each time round, it first writes every status that's now satisfied, and only then takes **one** more finished result. That keeps each failure attached to the right status.

Here's what goes wrong if you take all the finished results first and write the statuses after. It's an easy mistake to make. Take `r0` (ok), `S(A,0)` (before = 1), `r1` (fails), `S(A,1)` (before = 2), with both requests already finished:
- **Results first:** pop `r0` (ok), pop `r1` (fail → `firstError`), and `done` = 2. Now write statuses: `A[0]` gets... the failure. But `A[0]` only covers `r0`, which succeeded.
- **Interleaved, as above:** `done` = 0, nothing to write; pop `r0`, `done` = 1; write `A[0]` = `S_OK`; pop `r1` (fail), `done` = 2; write `A[1]` = the failure. Correct.

`Advance` only ever moves forward from `results.front()`. If request 5 finishes before request 4, its result sits at `results[1]` until request 4's arrives. That's what keeps completion in order however the requests finish.

---

## Part 3: Running one request

```cpp
static HRESULT Fail(const Request &r, HRESULT hr, const char *why) {
  fprintf(stderr,
          "[fail] dstorage request (options 0x%llx, offset 0x%llx, source 0x%x, destination 0x%x, name %s) -> 0x%08lx: %s\n",
          (unsigned long long)r.options, (unsigned long long)r.offset, r.sourceSize, r.destinationSize,
          r.name ? r.name : "-", (unsigned long)hr, why);
  return hr;
}

// `size` bytes of the request's file from its offset, into our own buffer.
static HRESULT ReadSource(const Request &r, uint8_t *out) {
  auto *file = (const File *)r.source;
  OVERLAPPED o{};   // a positional read: the offset travels with the call
  o.Offset = DWORD(r.offset);
  o.OffsetHigh = DWORD(r.offset >> 32);
  DWORD got = 0;
  if (!ReadFile(file->handle, out, r.sourceSize, &got, &o) && GetLastError() != ERROR_HANDLE_EOF)
    return HRESULT_FROM_WIN32(GetLastError());
  return got == r.sourceSize ? S_OK : END_OF_FILE;
}

static HRESULT Run(const Request &r) {
  constexpr uint64_t KNOWN = ZLIB | BCPACK | PAGE_DESTINATION | MEMORY_SOURCE;
  if (r.options & ~KNOWN) return Fail(r, E_NOTIMPL, "options we don't know");
  if (r.options & (ZLIB | BCPACK | PAGE_DESTINATION)) return Fail(r, E_NOTIMPL, "not yet (labs 04-05)");
  if (!r.source || !r.destination) return Fail(r, E_INVALIDARG, "no source or destination");

  // The source bytes: the title's memory, or the file read into a buffer of ours.
  thread_local std::vector<uint8_t> source;
  const uint8_t *src = (const uint8_t *)r.source;
  if (!(r.options & MEMORY_SOURCE)) {
    if (source.size() < r.sourceSize) source.resize(r.sourceSize);
    if (FAILED(ReadSource(r, source.data()))) return Fail(r, END_OF_FILE, "the file ends first");
    src = source.data();
  }
  if (r.sourceSize > r.destinationSize) return Fail(r, E_INVALIDARG, "source larger than destination");
  memcpy(r.destination, src, r.sourceSize);
  return S_OK;
}
```

### Positional reads

A file handle normally has a **current position**: `ReadFile` reads from there and moves it along. Two threads sharing one handle would fight over it. Thread A seeks to 1000, thread B seeks to 5000, thread A reads... from 5000. Putting the offset in an `OVERLAPPED` structure makes the read **positional**: the offset travels with this one call, and the shared position doesn't matter. Lab 06's workers depend on it.

(`OVERLAPPED` is normally for asynchronous I/O. On a handle opened *without* `FILE_FLAG_OVERLAPPED`, like ours, the read is still synchronous: `ReadFile` returns when the bytes are there. We're only borrowing its offset fields.)

A read that runs off the end of the file either fails with `ERROR_HANDLE_EOF` or succeeds with fewer bytes than asked. Both mean the same thing here: the title asked for bytes the file doesn't have, which is `END_OF_FILE`.

### Why read into your own buffer, not straight into the destination?

It would save a copy to `ReadFile` straight into `r.destination`. Don't. Memory lab 06 explains why: the destination is title memory, and it may be **trapped** (read-only until written) or, later, no-access (lab 10). When *your code* writes a trapped page, the CPU faults, your handler un-traps the region, and the write goes ahead. When the **kernel** writes it, inside `ReadFile`, there's no fault for your handler to see. The kernel checks the page, finds it read-only, and fails the read with `ERROR_NOACCESS` (998). The title's data would silently not arrive.

So the file goes into `source`, a buffer only you use, and a `memcpy` (ordinary CPU writes, which your handler understands) moves it to the destination. The extra copy runs at around 10 GB/s, so it's small next to reading the file.

`thread_local` gives each thread its own buffer, grown as needed and reused. That will matter in lab 06, when several workers run requests at once.

> **Exercise 3.1:** why is the size check (`sourceSize > destinationSize`) only for plain copies? What would it mean for a zlib request (lab 04)?

---

## Part 4: The queue's methods

```cpp
// Queue slot 3.
static void WINAPI EnqueueRequest(Queue *q, const Request *r) {
  std::lock_guard<std::mutex> hold(q->lock);
  if (!q->closed) q->unsubmitted.push_back(*r);
}

// Queue slot 4: pending from now; written once the requests before it finish.
static void WINAPI EnqueueStatus(Queue *q, StatusArray *a, uint32_t index) {
  if (index >= a->count) {
    fprintf(stderr, "[fail] dstorage EnqueueStatus(index %u of %u): out of range\n", index, a->count);
    return;
  }
  std::lock_guard<std::mutex> hold(q->lock);
  if (q->closed) return;
  a->entries[index].store(E_PENDING, std::memory_order_release);
  q->unsubmittedStatuses.push_back({q->enqueued + q->unsubmitted.size(), a, index});
}

// Queue slot 6: what was enqueued starts now.
static void WINAPI Submit(Queue *q) {
  std::lock_guard<std::mutex> hold(q->lock);
  for (const Request &r : q->unsubmitted) {
    q->enqueued++;
    q->results.push_back(Run(r));   // runs here, on the title's thread, for now
  }
  q->unsubmitted.clear();
  q->statuses.insert(q->statuses.end(), q->unsubmittedStatuses.begin(), q->unsubmittedStatuses.end());
  q->unsubmittedStatuses.clear();
  Advance(q);
}

// Queue slot 8: the end of the queue. What hasn't started never will.
static void WINAPI Close(Queue *q) {
  std::lock_guard<std::mutex> hold(q->lock);
  q->closed = true;
  q->unsubmitted.clear();
  q->unsubmittedStatuses.clear();
}
```

How the pieces fit:
- **`EnqueueRequest` copies the request** (`push_back(*r)`). The title may reuse its structure for the next request as soon as the call returns.
- **`before` for a status** is `enqueued + unsubmitted.size()`: every request submitted earlier plus every request waiting in front of it. Those are exactly the requests the status covers, because submitting numbers the waiting requests `enqueued`, `enqueued + 1`, ... in order.
- **Statuses wait in their own list** until `Submit`, so `Advance` can never write one early (Rule 1). Once lab 06's workers run requests in the background, a worker finishing an earlier request calls `Advance`. If a status were already in `statuses` before its submit, that worker could write it before the title had said "start".
- **`Submit` copies the request into `results` as a finished result straight away**, because here it runs on the spot. In lab 06 it'll push `RUNNING` and hand the request to a worker instead.
- **`Close`**: the title calls it when it's finished with a queue, typically at exit. Lab 06 makes it wait for running requests. For now nothing runs in the background.

The queue lock (`std::mutex`) keeps two title threads that share a queue from corrupting its lists. `std::lock_guard` takes it in its constructor and releases it when it goes out of scope, so an early `return` can't leave it locked.

Register the slots in the factory's set-up lambda:

```cpp
    g_queueTable = Objects::Table("dstorage queue", 12);
    Objects::SetSlot(g_queueTable, 3, (void *)&EnqueueRequest);
    Objects::SetSlot(g_queueTable, 4, (void *)&EnqueueStatus);
    Objects::SetSlot(g_queueTable, 6, (void *)&Submit);
    Objects::SetSlot(g_queueTable, 8, (void *)&Close);
```

The slots the title doesn't use stay as scaffold:
- slot 5 (in 2020's interface: signal a fence);
- slot 7 (cancel by tag);
- slots 9–11 (error events, error records and queue information).

If the title ever calls one, the log will say so.

---

## Part 5: Prove it

Add helpers for queues:

```cpp
using EnqueueRequestFn = void(WINAPI *)(void *, const Request *);
using EnqueueStatusFn = void(WINAPI *)(void *, void *, uint32_t);
using VoidFn = void(WINAPI *)(void *);

static void *NewQueue(uint16_t capacity = 64) {
  DStorage::QueueDesc desc{0, capacity, 0, "test", 1};
  void *q = nullptr;
  SlotOf<CreateQueueFn>(Factory(), 10)(Factory(), &desc, IID_IUnknown, &q);
  return q;
}
static void Enqueue(void *q, const Request &r) { SlotOf<EnqueueRequestFn>(q, 3)(q, &r); }
static void EnqueueStatus(void *q, void *a, uint32_t i) { SlotOf<EnqueueStatusFn>(q, 4)(q, a, i); }
static void Submit(void *q) { SlotOf<VoidFn>(q, 6)(q); }

static Request FileRead(void *file, uint64_t offset, uint32_t size, void *to, uint32_t room, uint64_t options = 0) {
  Request r{};
  r.options = options;
  r.destination = to;
  r.destinationSize = room;
  r.source = file;
  r.offset = offset;
  r.sourceSize = size;
  return r;
}
```

(`FileRead` also builds memory-source requests: pass an address as `file` and `MEMORY_SOURCE` as `options`.)

```cpp
TEST_CLASS(LabDs03Requests) {
 public:
  TEST_METHOD(ARawReadLandsAndCompletesAfterSubmit) {
    auto data = Pattern(100000);
    void *file = Open(TitleFile("ds03.bin", data));
    void *a = NewStatusArray(2);
    void *q = NewQueue();
    std::vector<uint8_t> to(50000);
    Enqueue(q, FileRead(file, 1000, 50000, to.data(), 50000));
    EnqueueStatus(q, a, 0);
    Sleep(20);
    Assert::IsFalse(IsComplete(a, 0), L"nothing starts before Submit");
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
    Assert::IsTrue(memcmp(to.data(), data.data() + 1000, 50000) == 0);
  }

  TEST_METHOD(AMemorySourceIsCopied) {
    auto data = Pattern(4096, 9);
    std::vector<uint8_t> to(4096);
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Request r = FileRead((void *)data.data(), 0, 4096, to.data(), 4096, DStorage::MEMORY_SOURCE);
    Enqueue(q, r);
    EnqueueStatus(q, a, 0);
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
    Assert::IsTrue(to == data);
  }

  TEST_METHOD(EachStatusGetsTheFirstFailureBeforeIt) {
    void *file = Open(TitleFile("ds03b.bin", Pattern(8192)));
    std::vector<uint8_t> to(8192);
    void *a = NewStatusArray(3);
    void *q = NewQueue();
    Request good = FileRead(file, 0, 4096, to.data(), 4096);
    Request tooBig = FileRead(file, 0, 4096, to.data(), 100);   // source larger than destination
    Request pastEnd = FileRead(file, 8000, 4096, to.data(), 4096);
    Enqueue(q, good);
    EnqueueStatus(q, a, 0);   // after: good
    Enqueue(q, tooBig);
    Enqueue(q, pastEnd);
    Enqueue(q, good);
    EnqueueStatus(q, a, 1);   // after: tooBig, pastEnd, good
    Enqueue(q, good);
    EnqueueStatus(q, a, 2);   // after: good
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
    Assert::AreEqual(E_INVALIDARG, Wait(a, 1), L"the first of two failures");
    Assert::AreEqual(S_OK, Wait(a, 2), L"failures are reported once");
  }

  TEST_METHOD(ReadsPastTheEndFail) {
    void *file = Open(TitleFile("ds03c.bin", Pattern(1000)));
    std::vector<uint8_t> to(4096);
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Enqueue(q, FileRead(file, 0, 4096, to.data(), 4096));
    EnqueueStatus(q, a, 0);
    Submit(q);
    Assert::AreEqual(DStorage::END_OF_FILE, Wait(a, 0));
  }
};
```

The tests wait with `Wait`, which polls `IsComplete` as the title does. That's why they'll keep passing in lab 06, when statuses complete on another thread a little later.

---

## Done when

- [ ] `Request` matches the title's 0x48-byte layout, checked by `static_assert`s;
- [ ] nothing runs before `Submit`;
- [ ] statuses complete in order, each with the first failure since the previous one;
- [ ] files are read with positional reads into your own buffer;
- [ ] `LabDs03Requests` passes.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

`A[0]` = `S_OK` (only `r0` is before it). `A[1]` = `E_INVALIDARG`: `r1`'s failure is the first since `A[0]`, and `r2`'s `END_OF_FILE` comes later, so it isn't reported. `A[2]` = `S_OK`: the failures were reported at `A[1]`, and `r4` succeeded. Note that `r2`'s failure is never reported at all, which matches the console: a status says "something went wrong in this stretch", not "here's everything that went wrong".
</details>

<details>
<summary>Exercise 3.1</summary>

For a plain copy, the source bytes *are* the result, so more source than destination room can only overflow the destination. For zlib, `sourceSize` is the *compressed* size and `destinationSize` the *uncompressed* one. Compressed data is usually smaller, but for incompressible data it can be slightly larger. The real check there is whether the inflated output fits in `destinationSize`, and the decompressor enforces that itself (lab 04).
</details>
