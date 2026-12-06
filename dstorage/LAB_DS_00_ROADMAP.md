# DirectStorage labs: the roadmap

These labs implement the console's **DirectStorage**, the API the title loads its game data through, in Wolfhound. You'll build it in eight steps, from "what is a COM object" up to a pool of worker threads that reads, decompresses and writes data into the title's memory, with a disk cache in front of the source files.

Every piece of code here was built and tested against Wolfhound as it stands after **all twelve memory labs**, with its namespaces (`HLE::XMem`, `PE`, ...). The finished implementation passes all 28 tests in these labs alongside the memory labs' tests, and on the title it does exactly what the labs say it will.

---

## Why now: your title is waiting for it

Run Wolfhound on the title today and the end of the log reads:

```
[pass] XMemVirtualAlloc(address 0000000000000000, size 0x1400000, type 0x20403000, attributes 0x181, protect 0x4) -> 0000000123300000
[missing] XCRDAPI.dll!DStorageGetFactory called -> 0

========== EXCEPTION 0x80000003, thread 9212 ==========
  at title+0x1d8e505
```

Here's what happened, step by step:
1. The title imports `DStorageGetFactory` from `XCRDAPI.dll`, the console's DirectStorage library. Nothing in your HLE tables provides it, so the binder gave it a `[missing]` stub (loader lab: step 2, the HLE runtime).
2. The title called it. The stub logged and returned 0.
3. 0 is `S_OK`, "success". But the function was supposed to hand back a **factory object** through its second argument, and the stub never wrote one.
4. The title checked what it got, found nothing usable, and stopped itself with an `int3` breakpoint (exception `0x80000003`). Titles do this deliberately when something "can't happen" happens.

So DirectStorage is the title's next blocker. Once labs 01–07 are done, the title gets past DirectStorage's setup and stops in another subsystem's start-up check, at `title+0x2237178`. Lab 08 teaches you to trace a stop like that one, and lab 09 fixes it. The title then opens its packages through your DirectStorage, and stops when it creates its D3D12 device, where the GPU labs begin.

---

## What DirectStorage is

A game loads a lot of data: models, textures, sounds, level geometry. Usually that means thousands of small pieces, many of them compressed. Loading them one `ReadFile` at a time is slow, for two reasons:
- **Each read waits.** The thread asks for 64 KiB, waits for the disk, then asks for the next piece. The disk sits idle between requests.
- **Decompression costs CPU.** Inflating gigabytes of compressed data keeps several cores busy.

DirectStorage fixes both. The title describes many reads up front, hands them over in one batch, and gets on with something else while they run. On the console, a hardware block decompresses the data on its way from the SSD to memory, so the CPU doesn't have to.

On the PC, Microsoft ships its own DirectStorage (`dstorage.dll`). The console's version, `XCRDAPI.dll`, comes from the same design, but its interfaces have grown since 2020: new interface ids, and methods at different positions. So you can't forward the title's calls to the PC's DirectStorage. You implement the console's interface yourself, with Windows file reads and CPU decompression underneath.

### The title's side of it

This is the whole conversation, in the order the title has it:

```
DStorageGetFactory(interface id) ──► factory
factory.SetStagingBufferSize(32 MiB)
factory.OpenFile(L"G:\\...")      ──► file           (one per package file)
factory.CreateQueue(description)  ──► queue          (a few, by priority)
factory.CreateStatusArray(n)      ──► status array   (n entries the title polls)

loop, for each batch:
    queue.EnqueueRequest(request) × many   "read these bytes of that file, inflate, write here"
    queue.EnqueueStatus(array, i)          "set entry i when everything before it is done"
    queue.Submit()                         "start"
    ... later: array.IsComplete(i)?        polled until true
```

Your job is the other side of each call.

---

## The labs

| # | Lab | What you build | Time |
|---|---|---|---|
| 00 | This roadmap | — | — |
| 01 | [COM objects from first principles](LAB_DS_01_OBJECTS.md) | Method tables, slots, IUnknown, HRESULTs; scaffold objects that log the slots nobody has written yet | ½–1 day |
| 02 | [The factory, files and title paths](LAB_DS_02_FACTORY.md) | `DStorageGetFactory`, the title's `G:` drive, files, status arrays, queues | about 1 day |
| 03 | [Requests and statuses](LAB_DS_03_REQUESTS.md) | The 0x48-byte request, enqueue/submit, completion in order with the first failure | about 1 day |
| 04 | [zlib with libdeflate](LAB_DS_04_ZLIB.md) | Compressed requests | ½–1 day |
| 05 | [Physical page destinations](LAB_DS_05_PAGES.md) | Writing into pages by number, through your own view of each | about 1 day |
| 06 | [Workers and completion order](LAB_DS_06_WORKERS.md) | Requests run in parallel on a thread pool, statuses still in order; full queues; `Close` | 1–1½ days |
| 07 | [The hot cache](LAB_DS_07_HOT_CACHE.md) (**optional**) | A verified copy of read blocks on a fast drive | 1–1½ days |
| 08 | [Tracing a stop](LAB_DS_08_TRACING.md) | Disassembly, a debugger and an import census: find why the title stopped | about 1 day |
| 09 | [The title's own file calls](LAB_DS_09_TITLE_FILES.md) | Every path-taking import translates `G:` and `T:` paths | ½ day |

Plan on about a week and a half, or a little over a week without the optional lab 07. Nothing later depends on lab 07: skip it, and lab 08 follows lab 06.

### What you can check on the title, and what only tests can check

Until lab 09, the title calls `DStorageGetFactory` and the factory's staging-buffer method, then stops in another subsystem before it opens a single file. After lab 09 it opens every package file, then stops before reading any. So:
- **Labs 01 and 02** change what the title does, and you'll see it in the log.
- **Labs 03 to 06 (and 07, if you do it)** are proved by tests that play the title's part: they open files, build requests and poll statuses exactly as the title does. The title's real reads start once Wolfhound gets it further (its loading screens). When that happens, your implementation will already be tested.

## What these labs leave out

Each of these is a self-contained piece of work, for when the title's log asks for it:

| Missing | When you'd need it | Where to look |
|---|---|---|
| **BCPack** unpacking | requests failing with "BCPack isn't unpacked yet" | lab 04, Part 4 |
| **Priorities**: high-priority queues served first, by weighted round robin, about 10× per level, counted in bytes | streaming stutters behind bulk loading | lab 06's workers: pick the next request by priority |
| **A staging limit**: at most 32 MiB of compressed data in flight | memory use spikes during loads | lab 02's `SetStagingBufferSize` value |
| **Inflating in place** for address destinations, saving a copy | profiling says copies matter | lab 04, Part 3 |
| **A handle per worker**: Windows serialises reads on one synchronous handle | file reads load slowly with idle workers | lab 02's `OpenFile`: open one handle per worker |
| **The title's own file calls** (`CreateFileW` and friends) through `HleHostPath` | `[missing]`/failed opens of `G:\` paths outside DirectStorage | labs 08 and 09: the title needs this next |
| **The hot cache**, if you skipped it | loads are slow because the source files are on a slow drive | lab 07 |

---

## Before you start

- **The loader labs**, all of them. You'll reuse the HLE table (`HleExport`, `HleFind`), the `[missing]` stubs, and the thunk-writing from the TLS sub-lab.
- **Memory labs 01 to 03**: virtual memory, `XMemVirtualAlloc`, and especially **physical pages** (lab 03). Lab 05 here writes into those pages.
- **Memory labs 04 to 06** are strongly recommended. Lab 03 here makes one design choice (read files into a buffer of yours, never straight into title memory) whose reason is lab 06's traps.
- **Memory lab 11** gave you `Memory::PageBytes` (your own view of a page) and `Memory::PageWritten` (mark every place the title maps it). Lab 05 here writes pages through them.

### Namespaces

Everything in `src/HLE` lives in `namespace HLE { namespace <Module> {`: `HLE::XMem`, `HLE::D3D12`, `HLE::Files`. These labs follow it:
- `Objects` (lab 01) is `HLE::Objects`;
- DirectStorage's shapes and code (labs 02–06) are `HLE::DStorage`;
- `HleSetTitleDir` and `HleHostPath` (lab 02) go in `Hle.h`'s `namespace HLE`;
- the hot cache (optional lab 07) lives in `src/DStorage`, outside `HLE`, as `HotCache`, like `Memory` and `Gpu`.

The tests say `using namespace HLE;`, so they write `DStorage::Request` and `Objects::Table` as before.

---

## Where this knowledge comes from

Nobody publishes the console's `XCRDAPI.dll` interface. Everything here was worked out from the title:
- **slot numbers** from the title's call sites (`call qword ptr [rax+40h]` is slot 8, as lab 01 shows);
- **structure layouts** from how the title fills them in;
- **behaviour** from running the title against an implementation and watching what it needs.

These labs give you the results. Lab 08 teaches the method, so that you can find the next ones yourself.

---

## Glossary

| Term | Meaning |
|---|---|
| **COM object** | A pointer to a structure whose first field points at a table of functions. The calling convention behind every console interface (lab 01). |
| **Method table, vtable** | That table of functions. |
| **Slot** | A position in the table. Slot *n* is at byte offset *n* × 8. |
| **IUnknown** | Slots 0 to 2 of every COM object: QueryInterface, AddRef, Release. |
| **GUID, IID** | A 16-byte identifier. An IID is a GUID naming an interface. |
| **HRESULT** | A 32-bit result code. Negative means failure. |
| **Factory** | The object `DStorageGetFactory` returns. It makes the other objects. |
| **Queue** | Where the title puts requests and status entries, in order. |
| **Request** | One read: source (file or memory), how to decompress, destination (address or pages). 0x48 bytes. |
| **Status array, status entry** | An array of HRESULTs the title polls. An entry becomes "complete" once every request before it has finished. |
| **Submit** | "Start what I've enqueued." Nothing runs before it. |
| **zlib** | A common compression format (lab 04). |
| **BCPack** | The console's compression for GPU texture blocks. Not implemented in these labs. |
| **Physical page, page number** | Lab 03's 64 KiB pages of memory, which can be mapped at several addresses. A request can write pages by number. |
| **Staging buffer** | On the console: memory between the SSD and the decompressor. |
| **Hot cache** | Your copy of read blocks on a fast drive (lab 07). |
