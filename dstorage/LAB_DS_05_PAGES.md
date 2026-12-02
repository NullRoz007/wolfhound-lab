# Lab DS 05: physical page destinations

**Goal:** requests that write into **physical pages** by number, memory lab 03's pages, instead of into an address. You'll fix two things in `Xmem.cpp` that page numbers depend on, give the memory system a way to hand out your own view of any page, and write requests into pages from any offset.

**Time:** about a day.

**You'll touch:** `src/HLE/Xmem.cpp`, `include/Memory.h`, `src/HLE/DStorage.cpp`, `DStorageTests.cpp`.

**Before you start:** lab 04 is done, and you're comfortable with memory lab 03 (sections, views, placeholders and your `pageMap`).

---

## Part 0: Why write pages, not addresses?

Memory lab 03 explained physical pages. The title allocates 64 KiB pages, gets back **page numbers**, and maps them at addresses of its choosing. The same page can sit at different addresses over time, or at two at once. Titles use this for **streaming pools**. Take a texture pool: a large address range, filled with pages as textures stream in, rearranged as the camera moves.

DirectStorage fits right in. The title says "read this texture **into these pages**", and maps the pages wherever it needs them, before or after. Writing pages by number means the data lands in the right memory whatever is mapped where at that moment.

Your `Xmem.cpp` already keeps what this needs. When `XMemAllocatePhysicalPages` makes pages, it maps the whole section once **for itself**, and `pageMap` records each page's place in that view:

```cpp
struct Slice {
  HANDLE section;
  uint64_t offset;   // offset into the section
  uint8_t *view;     // page through our view of the section
};
static std::unordered_map<uint64_t, Slice> pageMap;
```

`pageMap[page].view` is a pointer to that page's bytes, valid as long as the page exists, mapped by the title or not. Writing through it changes what the title sees at every address where the page is mapped, because they're all views of the same memory.

---

## Part 1: Page lists

With `PAGE_DESTINATION` set, two request fields change meaning:

```
r.destination ──► ┌─────────┬─────────┬─────────┐   a list of page numbers,
                  │ page 17 │ page 4  │ page 90 │   one per 64 KiB of destination
                  └─────────┴─────────┴─────────┘
r.pageOffset & 0xFFFF = 0x8000                       where in the FIRST page to start

the bytes land:   page 17           page 4            page 90
                  [....XXXX]        [XXXXXXXX]        [XXX.....]
                       ▲ 0x8000
```

- **`destination`** points at an array of page numbers (`ULONG_PTR`, 8 bytes each), not at memory to write.
- **`pageOffset`**: its low 16 bits say where in the *first* page the data starts. 16 bits is enough, because an offset within a 64 KiB page is at most 0xFFFF. The other pages are written from their start.
- The list has one entry per 64 KiB the destination touches, so `destinationSize` bytes starting at `pageOffset` cover `(pageOffset + destinationSize)` rounded up to 64 KiB, divided by 64 KiB, pages.

This is Rule 1 from lab 03 at work. **The title fills these lists in during its own submit**, just before it calls yours. Read the list when the request *runs*, never when it's enqueued.

> **Exercise 1.1:** a request writes 100,000 bytes at `pageOffset` 0x8000. How many pages does its list hold, and how many bytes go in each?

---

## Part 2: Two fixes in `Xmem.cpp` first

Page numbers get a new reader: DirectStorage. Two things in your memory lab 03 code that never mattered before matter now.

### Page 0 must mean "no page"

```cpp
static uint64_t nextPage;   // starts at 0
```

Your first page is number 0. But in the title's page lists, and in its page tables, **0 means "nothing here"**: an address never mapped, a list entry not filled in yet. NVictory relies on that to notice a list the title hasn't finished writing. If 0 is also a real page, a missing entry would silently write into your first page, which belongs to someone else. Start at 1:

```cpp
static uint64_t nextPage = 1;   // 0 is never a page: it means "none"
```

Nothing else changes. Page numbers are opaque to the title, which stores and passes back whatever you gave it.

### Free the pages you were asked to free

```cpp
static BOOL WINAPI XMemFreePhysicalPages(SIZE_T count, const ULONG_PTR *pages) {
  ...
  for (size_t i = 0; i < count; i++) pageMap.erase(i);
```

`erase(i)` erases by **loop index**: pages 0, 1, 2... whatever was asked. The title freeing pages 731 and 732 actually removes pages 0 and 1 from your map, and 731 and 732 stay listed. From this lab on, that matters: a request naming page 0 or 1 would fail, and one naming freed page 731 would "succeed" into memory the title considers gone. Erase the page numbers:

```cpp
  for (size_t i = 0; i < count; i++) pageMap.erase(pages[i]);
```

---

## Part 3: The memory system's side

DirectStorage shouldn't reach into `Xmem.cpp`'s private map. Give it two functions in `Memory.h`:

```cpp
// include/Memory.h, inside namespace Memory, at the end

// Physical pages (Xmem.cpp). DirectStorage writes pages through our own view.
uint8_t *PageBytes(ULONG_PTR page);   // null: no such page
void PageWritten(ULONG_PTR page);     // a page's bytes changed behind the title's back
```

Implement both in `Xmem.cpp`, where `pageMap` lives, just before `xmemExports`:

```cpp
// --- DirectStorage (lab DS 05): our own view of a page, and the hook that
// tells the memory system it changed.
uint8_t *Memory::PageBytes(ULONG_PTR page) {
  std::lock_guard<std::mutex> hold(physicalLock);
  auto it = pageMap.find(page);
  return it == pageMap.end() ? nullptr : it->second.view;
}

void Memory::PageWritten(ULONG_PTR page) {
  // Memory lab 11, Part 4, fills this in: every place the title maps the
  // page is marked changed. Until the GPU mirror exists, nothing reads it.
  (void)page;
}
```

- **`find`, not `pageMap[page]`.** `operator[]` would *insert* an empty entry for an unknown page and return its null `view`. That's the right answer, but it grows the map every time a bad page number arrives. `find` only looks.
- **The lock.** `physicalLock` already guards `pageMap` against the title's own allocate, free and map calls. A worker (lab 06) looking a page up while the title's thread frees pages must not see the map mid-change.
- **`PageWritten` does nothing yet, on purpose.** The title's views of a page aren't write-watched (memory lab 05: views can't be), and a write through *your* view doesn't trip the title's protections either. So the memory system can't see this write by itself. Once the GPU mirror exists (memory labs 08–11), a page's new contents must be uploaded, and this hook is how DirectStorage says "these changed". Memory lab 11, Part 4, gives it a body. It calls this function `PageWritten`, and its `PageBytes` is the one you just wrote. Calling the hook now means DirectStorage needs no change later.

---

## Part 4: Putting bytes into pages

`Put` gets its second kind of destination:

```cpp
constexpr size_t PAGE = 64 * 1024;

// Writes `n` bytes to the request's destination: an address, or physical
// pages through our own view of each.
static HRESULT Put(const Request &r, const uint8_t *bytes, size_t n) {
  if (!(r.options & PAGE_DESTINATION)) {
    memcpy(r.destination, bytes, n);
    return S_OK;
  }
  auto *pages = (const ULONG_PTR *)r.destination;
  size_t at = r.pageOffset & 0xFFFF;   // where in the first page
  for (size_t i = 0, done = 0; done < n; i++) {
    uint8_t *page = Memory::PageBytes(pages[i]);
    if (!page) return Fail(r, E_INVALIDARG, "a destination page that doesn't exist");
    size_t take = std::min(PAGE - at, n - done);
    memcpy(page + at, bytes + done, take);
    Memory::PageWritten(pages[i]);   // the title's views of it aren't watched (lab 11)
    done += take;
    at = 0;
  }
  return S_OK;
}
```

Walk it with Exercise 1.1's request (100,000 bytes at 0x8000):
- **Page 0 of the list:** `at` = 0x8000, so room is 0x10000 − 0x8000 = 32,768 bytes. Take 32,768. `done` = 32,768, and `at` becomes 0.
- **Page 1:** take min(65,536, 67,232) = 65,536. `done` = 98,304.
- **Page 2:** take min(65,536, 1,696) = 1,696. `done` = 100,000, and the loop ends.

`take` is "what fits in this page" capped by "what's left", which is the whole idea. The `std::min` here is why `DStorage.cpp` starts with `#define NOMINMAX`.

**An unknown page fails the request** (`E_INVALIDARG`). The bytes before it are already written, so a request isn't all-or-nothing. The failure reaches the title through the next status, and your log names the request.

Finally, remove the "not yet" line from `Run`:

```cpp
  if (r.options & PAGE_DESTINATION) return Fail(r, E_NOTIMPL, "not yet (lab 05)");   // delete this line
```

Nothing else in `Run` changes. A zlib request into pages inflates into `out`, then `Put` scatters it, which is why lab 04 inflated into a buffer.

### What NVictory learned about page lists

Two of the title's habits, which you may meet once it's loading:
- **A list can change while a request runs**, if the title remaps the destination at the same moment. NVictory re-reads the list after writing, and writes again to any new pages. By the title's protocol that shouldn't happen, and it's rare.
- **A list entry can be 0 for a moment** when the title hasn't finished filling it. NVictory waits up to 1.5 s for it to fill. With page 0 now meaning "none", your log will show these as "a destination page that doesn't exist", and you'll know where to look.

Neither is in these labs. Add them if the log shows a need.

---

## Part 5: Prove it

```cpp
using VAllocFn = void *(WINAPI *)(void *, SIZE_T, DWORD, ULONG64, DWORD);
using AllocPagesFn = BOOL(WINAPI *)(ULONG64, SIZE_T *, ULONG_PTR *);
using MapPagesFn = void *(WINAPI *)(void *, SIZE_T, const ULONG_PTR *);

TEST_CLASS(LabDs05Pages) {
  // Three pages, mapped in order at a fresh page-pool range.
  static uint8_t *ThreePages(ULONG_PTR pages[3]) {
    auto valloc = (VAllocFn)HleFind("xmem.dll", "XMemVirtualAlloc");
    auto alloc = (AllocPagesFn)HleFind("xmem.dll", "XMemAllocatePhysicalPages");
    auto map = (MapPagesFn)HleFind("xmem.dll", "XMemMapPhysicalPages");
    auto *v = (uint8_t *)valloc(nullptr, 4 << 16, MEM_RESERVE | 0x20400000, 0, PAGE_READWRITE);
    SIZE_T n = 3;
    alloc(0, &n, pages);
    map(v, 3, pages);
    return v;
  }

 public:
  TEST_METHOD(PageZeroIsNeverAPage) {
    ULONG_PTR pages[3];
    ThreePages(pages);
    for (ULONG_PTR p : pages) Assert::AreNotEqual(ULONG_PTR(0), p);
  }

  TEST_METHOD(ARequestSpansPagesFromAnOffset) {
    ULONG_PTR pages[3];
    uint8_t *v = ThreePages(pages);
    auto data = Pattern(100000, 7);
    void *file = Open(TitleFile("ds05.bin", data));
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Request r = FileRead(file, 0, 100000, pages, 100000, DStorage::PAGE_DESTINATION);
    r.pageOffset = 0x8000;   // starts half way into the first page: needs all three
    Enqueue(q, r);
    EnqueueStatus(q, a, 0);
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
    Assert::IsTrue(memcmp(v + 0x8000, data.data(), data.size()) == 0, L"seen through the title's mapping");
  }

  TEST_METHOD(ZlibIntoPages) {
    ULONG_PTR pages[3];
    uint8_t *v = ThreePages(pages);
    auto plain = Pattern(3 << 16, 2);
    auto packed = Zlib(plain);
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Enqueue(q, FileRead(packed.data(), 0, uint32_t(packed.size()), pages, uint32_t(plain.size()),
                        DStorage::ZLIB | DStorage::MEMORY_SOURCE | DStorage::PAGE_DESTINATION));
    EnqueueStatus(q, a, 0);
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
    Assert::IsTrue(memcmp(v, plain.data(), plain.size()) == 0);
  }

  TEST_METHOD(AnUnknownPageFails) {
    ULONG_PTR pages[1] = {0};   // no page
    auto data = Pattern(100);
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Enqueue(q, FileRead(data.data(), 0, 100, pages, 100, DStorage::MEMORY_SOURCE | DStorage::PAGE_DESTINATION));
    EnqueueStatus(q, a, 0);
    Submit(q);
    Assert::AreEqual(E_INVALIDARG, Wait(a, 0));
  }
};
```

`ThreePages` does what the title does: it reserves a page-pool range (type `0x20400000`, memory lab 02's 64 KiB-page placeholder), allocates three pages and maps them in order. `ARequestSpansPagesFromAnOffset` then checks the data **through the title's mapping** (`v`), not through `PageBytes`. That's the real claim: the title sees what DirectStorage wrote.

`AnUnknownPageFails` uses page 0, which is only "unknown" because of Part 2's fix. Before it, page 0 was usually your first real page, and the test would have written into it.

---

## Done when

- [ ] page numbers start at 1, and freeing removes the pages named;
- [ ] `Memory::PageBytes` returns your view of a page, or null;
- [ ] `Memory::PageWritten` exists and is called after each page is written;
- [ ] requests write page lists from any offset, plain or zlib;
- [ ] `LabDs05Pages` passes.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

0x8000 + 100,000 = 132,768 bytes, which covers 3 pages (132,768 / 65,536 = 2.03, rounded up). The first page takes 32,768 bytes (from 0x8000 to its end), the second a full 65,536, and the third the remaining 1,696. Part 4's walk-through computes exactly that.
</details>
