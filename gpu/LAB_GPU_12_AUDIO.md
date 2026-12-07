# Lab GPU-12: The audio hardware, enough to carry on

**Goal:** the title sets up the console's audio hardware: memory the audio processor can address, the processor's context arrays, and a command channel to its coprocessor. None of it plays sound yet. It has to **exist and answer**, so the title's audio thread gets through its start-up and the frame loop keeps going. That's the last stop before milestone 2.

**Time:** 1 day.

**You'll touch:** new `include/Audio.h` and `src/HLE/Audio.cpp` (add the `.cpp` to both projects), `src/HLE/Hle.cpp`, `WolfhoundTests/GpuTests.cpp`.

**Before you start:** GPU lab 11 is done: the title presents frame after frame, and stops about sixty frames in.

---

## Part 0: The stop

```
=========== EXCEPTION 0xc0000005, thread ... ============
  at 0x...
  access violation: write of 0x0
```

A write to address 0, in a `memset` called from the title. `wtrace.py dis` before the call:

```
 43aec73: call     0x5f40160            ; AcpHal.dll!AcpHalAllocateShapeContexts
 43aec78: test     eax, eax
 43aec7a: js       0x43aee3a
 43aec80: mov      r8d, dword ptr [rip + ...]
 43aec87: mov      rcx, qword ptr [rip + ...]
 43aec8e: xor      edx, edx
 43aec90: shl      r8, 6
 43aec94: call     0x5f40580            ; memset
```

The title asked `AcpHal.dll` to allocate its context arrays, checked the result (success), and cleared the array it was given: a null pointer. Further up the log:

```
[missing] AcpHal.dll!ApuCreateHeap called -> 0
[missing] AcpHal.dll!AcpHalAllocateShapeContexts called -> 0
```

The binder's stubs return 0, which is `S_OK`, so the title believed them. Every `AcpHal.dll` function needs an answer.

---

## Part 1: What `AcpHal.dll` is

The console's audio is its own hardware:

- **The APU heap.** Memory the audio processor (APU) can address with **32-bit device addresses**. The title allocates its audio buffers there and passes device addresses in commands.
- **SHAPE contexts.** Arrays of fixed-size records, one per voice, for each of the audio processor's units: rate conversion, EQ/compression, filter/volume, DMA, XMA decoding, PCM. The title fills them in; the hardware reads them.
- **The audio coprocessor.** A command queue the title submits commands to (load a flowgraph, register for messages, update contexts), and a message queue it reads completions from.

The title imports nine functions:

| Function | What it does |
|---|---|
| `ApuCreateHeap(cached, non-cached)` | size the heap, once |
| `ApuAlloc(out, device address out, size, alignment, flags)` | allocate from it |
| `ApuFree`, `ApuMapVirtualAddress`, `ApuMapApuAddress`, `ApuIsVirtualAddressValid` | free, and translate between host and device addresses |
| `AcpHalAllocateShapeContexts(request)` | the context arrays, by count |
| `AcpHalReleaseShapeContexts()` | free them |
| `AcpHalCreate(out)` | the coprocessor object |

The plan: **real memory and real bookkeeping, commands acknowledged at once, nothing played.** Voices that need decoding or mixing stay silent; the title can't tell yet, because nothing reads its audio output.

---

## Part 2: The title's layouts

`include/Audio.h` holds what the title reads and writes, with `static_assert`s on its sizes, as `DStorage.h` does:

```cpp
#pragma once
#include <Windows.h>
#include <chrono>
#include <cstdint>
#include <deque>
#include <mutex>
#include "Objects.h"

namespace HLE {
namespace Audio {

// AcpHalAllocateShapeContexts: six counts (rate conversion, EQ/compression,
// filter/volume, DMA, XMA, PCM) the title fills in, then the six arrays and
// their device addresses we fill in.
#pragma pack(push, 1)
struct ShapeContexts {
  uint32_t counts[6];
  void *arrays[6];
  uint32_t apu[6];
};
#pragma pack(pop)
static_assert(sizeof(ShapeContexts) == 0x60, "title's layout");

// what the coprocessor tells the title
constexpr uint32_t FLOWGRAPH_COMPLETED = 0x02;
constexpr uint32_t COMMAND_COMPLETED = 0x10;
constexpr uint32_t DISCONNECTED = 0x80;

// coprocessor commands we act on
constexpr uint32_t LOAD_FLOWGRAPH = 1;
constexpr uint32_t REGISTER_MESSAGES = 2;
constexpr uint32_t UNREGISTER_MESSAGES = 3;

constexpr uint64_t FRAMES_PER_SECOND = 375;   // the coprocessor's audio frames

#pragma pack(push, 1)
struct Message {
  uint32_t kind;
  uint32_t dropped;   // messages lost to a full queue before this one
  uint32_t usec;
  uint8_t data[16];
};
#pragma pack(pop)
static_assert(sizeof(Message) == 28, "title's layout");

// the audio coprocessor AcpHalCreate hands out
struct Coprocessor {
  Objects::Object base;
  std::mutex lock;
  bool connected = false;
  uint32_t mask = 0;                // message kinds the title registered for
  std::deque<Message> messages;
  size_t capacity = 0;
  uint32_t dropped = 0;
  std::chrono::steady_clock::time_point since = std::chrono::steady_clock::now();
};
}
}
```

The context request is packed: six 32-bit counts, then six pointers at offset 24 (not 8-aligned), then six device addresses. The message record is 28 bytes, also packed.

The coprocessor object follows Wolfhound's object pattern: an `Objects::Object` header first, then its state.

---

## Part 3: The APU heap

```cpp
#include "Hle.h"
#include "Audio.h"
#include <cstdio>
#include <cstring>
#include <map>

namespace HLE {
namespace Audio {

// The console's audio hardware (AcpHal.dll), as much as the title needs to
// carry on: the APU heap, the SHAPE context arrays allocated from it, and the
// audio coprocessor, whose commands all complete at once. Nothing is played.

// --- the APU heap
// memory the audio hardware addresses with 32-bit device addresses
// each block is its own zeroed host allocation; device addresses are handed
// out in order and never reused (the title allocates its audio memory once)

struct Block {
  size_t size;
  uint32_t apu;
};

static std::mutex heapLock;
static std::map<uintptr_t, Block> blocks;     // by host address
static std::map<uint32_t, uintptr_t> byApu;   // host address by device address
static uint32_t nextApu = 0x10000;
static bool heapCreated = false;

static void *Allocate(size_t size, size_t align, uint32_t *apu) {
  if(align < 16) align = 16;
  std::lock_guard<std::mutex> hold(heapLock);
  uint64_t at = (uint64_t(nextApu) + align - 1) & ~uint64_t(align - 1);
  if(at + size > 0xFFFFFFFFull) return nullptr;
  void *p = _aligned_malloc(size ? size : 1, align);
  if(!p) return nullptr;
  memset(p, 0, size);
  blocks[(uintptr_t)p] = {size, uint32_t(at)};
  byApu[uint32_t(at)] = (uintptr_t)p;
  nextApu = uint32_t(at + size);
  heapCreated = true;
  *apu = uint32_t(at);
  return p;
}

static uint32_t ToApu(const void *p) {
  std::lock_guard<std::mutex> hold(heapLock);
  auto it = blocks.upper_bound((uintptr_t)p);
  if(it == blocks.begin()) return 0;
  --it;
  uintptr_t offset = (uintptr_t)p - it->first;
  return offset < (it->second.size ? it->second.size : 1) ? it->second.apu + uint32_t(offset) : 0;
}

static void *FromApu(uint32_t apu) {
  std::lock_guard<std::mutex> hold(heapLock);
  auto it = byApu.upper_bound(apu);
  if(it == byApu.begin()) return nullptr;
  --it;
  const Block &block = blocks[it->second];
  uint32_t offset = apu - it->first;
  return offset < (block.size ? block.size : 1) ? (void *)(it->second + offset) : nullptr;
}

// sizes the heap once; blocks are allocated one by one, so the sizes only
// decide whether the call is valid
static HRESULT WINAPI ApuCreateHeap(uint32_t cached, uint32_t nonCached) {
  if(!cached) return E_INVALIDARG;
  std::lock_guard<std::mutex> hold(heapLock);
  if(heapCreated) return HRESULT(0x8ACA0001);   // already allocated
  heapCreated = true;
  fprintf(stderr, "[pass] audio ApuCreateHeap(cached 0x%x, non-cached 0x%x) -> S_OK\n", cached, nonCached);
  return S_OK;
}

static HRESULT WINAPI ApuAlloc(void **out, uint32_t *apu, uint32_t size, uint32_t align, uint32_t) {
  if(!out || !size || align < 4 || (align & (align - 1))) return E_INVALIDARG;
  uint32_t address = 0;
  void *p = Allocate(size, align, &address);
  if(!p) {
    fprintf(stderr, "[fail] audio ApuAlloc(size 0x%x, align 0x%x) -> E_OUTOFMEMORY\n", size, align);
    return E_OUTOFMEMORY;
  }
  *out = p;
  if(apu) *apu = address;
  return S_OK;
}

static void WINAPI ApuFree(void *p) {
  std::lock_guard<std::mutex> hold(heapLock);
  auto it = blocks.find((uintptr_t)p);
  if(it == blocks.end()) return;
  byApu.erase(it->second.apu);
  blocks.erase(it);
  _aligned_free(p);
}

static uint32_t WINAPI ApuMapVirtualAddress(const void *p) {
  return ToApu(p);
}

static void *WINAPI ApuMapApuAddress(uint32_t apu) {
  return FromApu(apu);
}

static BOOL WINAPI ApuIsVirtualAddressValid(const void *p, uint32_t align) {
  uint32_t apu = ToApu(p);
  return apu && (!align || apu % align == 0);
}
```

Each block is its own host allocation, zeroed, and gets the next device address in order. Device addresses start at `0x10000`, so 0 never means a valid address. A host address maps to its device address by finding the block that holds it, and back the same way: two ordered maps.

`ApuCreateHeap`'s sizes aren't limits here: the console reserves the whole heap up front, while we allocate per block, so they only decide whether the call is valid. A second call gets the console's "already allocated" error.

> **Memory architecture.** The APU heap isn't title memory in a region: the GPU never reads it, so it needs no mirror. It's host memory the title and "the audio hardware" (our coprocessor) share, which is what it is on the console too.

---

## Part 4: The context arrays

```cpp
// --- SHAPE context arrays

static const size_t contextBytes[6] = {32, 256, 256, 16, 64, 256};   // per context, of each kind
static bool contextsAllocated = false;

static HRESULT WINAPI AcpHalAllocateShapeContexts(ShapeContexts *contexts) {
  if(!contexts) return E_INVALIDARG;
  if(contextsAllocated) return E_FAIL;
  for(int i = 0; i < 6; i++) {
    contexts->arrays[i] = nullptr;
    contexts->apu[i] = 0;
    if(!contexts->counts[i]) continue;
    void *p = Allocate(contexts->counts[i] * contextBytes[i], 256, &contexts->apu[i]);
    if(!p) return E_OUTOFMEMORY;
    contexts->arrays[i] = p;
  }
  contextsAllocated = true;
  fprintf(stderr, "[pass] audio AcpHalAllocateShapeContexts(counts %u %u %u %u %u %u) -> S_OK\n",
          contexts->counts[0], contexts->counts[1], contexts->counts[2], contexts->counts[3], contexts->counts[4],
          contexts->counts[5]);
  return S_OK;
}

static HRESULT WINAPI AcpHalReleaseShapeContexts() {
  if(!contextsAllocated) return E_FAIL;
  contextsAllocated = false;
  return S_OK;
}
```

This title asks for 350 XMA contexts and nothing else. The bytes per context for the other kinds are generous upper bounds: they're only allocated if the title asks, and zeroed memory is a valid "inactive" context of every kind.

---

## Part 5: The coprocessor

The coprocessor isn't a COM object: its table starts with its own methods at slot 0, with no `QueryInterface`. Build it as XG's texture computer is (lab 06): an `Objects::Table`, the slots set by hand, every slot not written logging itself as `[missing]`.

| Slot | Method |
|---|---|
| 0 | `Connect(command queue size, message queue size)` |
| 1 | `Disconnect()` |
| 2 | `Submit(command, id, frame, data, notification)` |
| 3 | `PopMessage(out)` |
| 4 | `MessageCount()` |
| 5 | `Release()` |

```cpp
// --- the coprocessor

static void **coprocessorTable;

static uint64_t Usec(const Coprocessor *c) {
  auto elapsed = std::chrono::steady_clock::now() - c->since;
  return std::chrono::duration_cast<std::chrono::microseconds>(elapsed).count();
}

// queues a message of a kind the title registered for; a full queue drops
// it and counts it in the next one that fits
static void Post(Coprocessor *c, uint32_t kind, const void *data, size_t bytes) {
  if(!(c->mask & kind)) return;
  if(c->messages.size() >= c->capacity) {
    c->dropped++;
    return;
  }
  Message message{kind, c->dropped, uint32_t(Usec(c)), {}};
  c->dropped = 0;
  if(bytes) memcpy(message.data, data, bytes);
  c->messages.push_back(message);
}

static void DestroyCoprocessor(Objects::Object *object) {
  delete (Coprocessor *)object;
}

// coprocessor slot 0
// command queue size, message queue size
static HRESULT WINAPI Connect(Coprocessor *c, uint32_t commands, uint32_t messages) {
  if(!commands) return E_INVALIDARG;
  std::lock_guard<std::mutex> hold(c->lock);
  c->connected = true;
  c->capacity = messages;
  fprintf(stderr, "[pass] audio Connect(commands %u, messages %u) -> S_OK\n", commands, messages);
  return S_OK;
}

// coprocessor slot 1
static HRESULT WINAPI Disconnect(Coprocessor *c) {
  std::lock_guard<std::mutex> hold(c->lock);
  if(!c->connected) return E_FAIL;
  Post(c, DISCONNECTED, nullptr, 0);
  c->connected = false;
  return S_OK;
}

// coprocessor slot 2
// every command is done at once: message registrations take effect, a
// flowgraph completes unprocessed, a command with an id is acknowledged and
// its notification word is set
static HRESULT WINAPI Submit(Coprocessor *c, uint32_t command, uint64_t id, uint32_t, const void *data,
                             uint32_t notification) {
  std::lock_guard<std::mutex> hold(c->lock);
  const uint32_t *word = (const uint32_t *)data;
  if(command == REGISTER_MESSAGES && word) c->mask |= word[0];
  if(command == UNREGISTER_MESSAGES && word) c->mask &= ~word[0];
  if(command == LOAD_FLOWGRAPH) {
    uint32_t flowgraph = word ? word[1] : 0;
    Post(c, FLOWGRAPH_COMPLETED, &flowgraph, sizeof(flowgraph));
  }

  if(id) {
    uint8_t done[16];
    uint32_t frame = uint32_t(Usec(c) * FRAMES_PER_SECOND / 1000000);
    memcpy(done, &command, 4);
    memcpy(done + 4, &id, 8);
    memcpy(done + 12, &frame, 4);
    Post(c, COMMAND_COMPLETED, done, sizeof(done));
  }

  if(notification) {
    if(volatile uint32_t *n = (volatile uint32_t *)FromApu(notification)) *n = 1;
  }
  return S_OK;
}

// coprocessor slot 3
static BOOL WINAPI PopMessage(Coprocessor *c, Message *out) {
  std::lock_guard<std::mutex> hold(c->lock);
  if(c->messages.empty()) return FALSE;
  if(out) *out = c->messages.front();
  c->messages.pop_front();
  return TRUE;
}

// coprocessor slot 4
static uint32_t WINAPI MessageCount(Coprocessor *c) {
  std::lock_guard<std::mutex> hold(c->lock);
  return uint32_t(c->messages.size());
}

// coprocessor slot 5
static void WINAPI ReleaseCoprocessor(Coprocessor *c) {
  Objects::Drop(&c->base);
}

static HRESULT WINAPI AcpHalCreate(Coprocessor **out) {
  if(!out) return E_INVALIDARG;
  if(!coprocessorTable) {
    // not an IUnknown: its own six methods from slot 0
    coprocessorTable = Objects::Table("audio coprocessor", 14, &DestroyCoprocessor);
    Objects::SetSlot(coprocessorTable, 0, (void *)&Connect);
    Objects::SetSlot(coprocessorTable, 1, (void *)&Disconnect);
    Objects::SetSlot(coprocessorTable, 2, (void *)&Submit);
    Objects::SetSlot(coprocessorTable, 3, (void *)&PopMessage);
    Objects::SetSlot(coprocessorTable, 4, (void *)&MessageCount);
    Objects::SetSlot(coprocessorTable, 5, (void *)&ReleaseCoprocessor);
  }

  Coprocessor *c = new Coprocessor{};
  c->base = {coprocessorTable, 1, "audio coprocessor"};
  *out = c;
  fprintf(stderr, "[pass] audio AcpHalCreate -> S_OK\n");
  return S_OK;
}
```

**Every command is done at once.** On the console, the coprocessor runs commands at its own audio frame rate (375 frames a second) and reports completions. Here:

- `REGISTER_MESSAGES` and `UNREGISTER_MESSAGES` change which kinds of message the title wants;
- `LOAD_FLOWGRAPH` (a graph of audio processing) completes unprocessed;
- a command with an **id** is acknowledged with a `COMMAND_COMPLETED` message carrying the command, the id, and the current audio frame;
- a **notification** word (a device address the title polls) is set to 1.

The title waits for some of those acknowledgements during start-up. Without them it would wait forever; with them, it carries on as if the hardware were very fast.

Messages are queued only if the title registered for their kind, and a full queue drops them and counts the drop in the next message that fits, as the hardware does.

Register the exports in `Hle.cpp`:

```cpp
namespace Audio { extern const HleExport audioExports[]; extern const size_t audioExportsCount; }
...
  {Audio::audioExports, Audio::audioExportsCount},
```

```cpp
extern const HleExport audioExports[] = {
  {"AcpHal.dll", "ApuCreateHeap",               (void *)&ApuCreateHeap},
  {"AcpHal.dll", "ApuAlloc",                    (void *)&ApuAlloc},
  {"AcpHal.dll", "ApuFree",                     (void *)&ApuFree},
  {"AcpHal.dll", "ApuMapVirtualAddress",        (void *)&ApuMapVirtualAddress},
  {"AcpHal.dll", "ApuMapApuAddress",            (void *)&ApuMapApuAddress},
  {"AcpHal.dll", "ApuIsVirtualAddressValid",    (void *)&ApuIsVirtualAddressValid},
  {"AcpHal.dll", "AcpHalAllocateShapeContexts", (void *)&AcpHalAllocateShapeContexts},
  {"AcpHal.dll", "AcpHalReleaseShapeContexts",  (void *)&AcpHalReleaseShapeContexts},
  {"AcpHal.dll", "AcpHalCreate",                (void *)&AcpHalCreate},
};

extern const size_t audioExportsCount = sizeof(audioExports) / sizeof(audioExports[0]);
}
}
```

---

## Part 6: Run it

```
[pass] audio ApuCreateHeap(cached 0x1c700000, non-cached 0x226e00) -> S_OK
[pass] audio AcpHalAllocateShapeContexts(counts 0 0 0 0 350 0) -> S_OK
[pass] audio AcpHalCreate -> S_OK
[pass] audio Connect(commands 4096, messages 4096) -> S_OK
[missing] xapu.dll!XApuConnect called -> 0
[missing] chad.dll!XDspConnectWithMaximumStreamLimit called -> 0
[missing] xapu.dll!XApuGetResultCount called -> 0
```

The heap is 455 MiB of audio memory, the contexts are allocated, and the coprocessor connects. Two more audio libraries remain stubs: `xapu.dll` (the audio decoder for compressed streams) and `chad.dll`. Their stubs return 0, which the title takes as "connected, nothing to report", and it carries on: they can wait until sound matters. (`XApuGetResultCount` is polled every frame, so its `[missing]` line repeats; it's harmless.)

And then the frame loop runs:

```
[frame] 60 presented (shown); since the last line: 178 draws, 0 dispatches, 0 copies skipped; 50563 pipelines so far
[frame] 120 presented (shown); since the last line: 180 draws, 0 dispatches, 0 copies skipped; 53213 pipelines so far
...
[frame] 4560 presented (shown); since the last line: 660 draws, 60 dispatches, 0 copies skipped; 60753 pipelines so far
```

**That's milestone 2**: the title runs its frame loop and presents to its window through a host swap chain, thousands of frames with no stop, every draw and dispatch answered. The window is black at this stage, which is what the title draws there: nothing is wrong with present. The draws are waiting for shaders, the next milestone.

> **If the title stops early, in `XMemAllocatePhysicalPages`.** At start-up the title allocates 99,776 physical pages, a 6.1 GiB section, committed in one piece (memory lab 03). If your machine's free commit (RAM plus page file, less what's in use) is below what the title needs in all, that allocation fails and the title stops on its own check soon after. Close what you can, or grow the page file.

---

## Part 7: Tests

```cpp
// GPU lab 12: the audio hardware.
TEST_CLASS(LabGpu12Audio) {
  template <typename Fn> static Fn Slot(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }
  template <typename Fn> static Fn Export(const char *name) { return (Fn)HLE::HleFind("AcpHal.dll", name); }

 public:
  TEST_METHOD(DeviceAddressesMapBothWays) {
    void *p = nullptr;
    uint32_t apu = 0;
    auto alloc = Export<HRESULT(WINAPI *)(void **, uint32_t *, uint32_t, uint32_t, uint32_t)>("ApuAlloc");
    Assert::AreEqual(S_OK, alloc(&p, &apu, 4096, 256, 0));
    Assert::IsTrue(apu >= 0x10000 && apu % 256 == 0);
    auto toApu = Export<uint32_t(WINAPI *)(const void *)>("ApuMapVirtualAddress");
    auto fromApu = Export<void *(WINAPI *)(uint32_t)>("ApuMapApuAddress");
    Assert::AreEqual(apu + 100, toApu((uint8_t *)p + 100), L"any byte of the block");
    Assert::IsTrue(fromApu(apu + 100) == (uint8_t *)p + 100);
    Assert::AreEqual(0u, toApu(&apu), L"not in the heap");
    Export<void(WINAPI *)(void *)>("ApuFree")(p);
  }

  TEST_METHOD(ContextArraysAreAllocatedByCount) {
    #pragma pack(push, 1)
    struct Packed { uint32_t counts[6]; void *arrays[6]; uint32_t apu[6]; } r = {{0, 0, 0, 0, 350, 0}};
    #pragma pack(pop)
    static_assert(sizeof(Packed) == 0x60, "the title's layout");
    auto allocate = Export<HRESULT(WINAPI *)(void *)>("AcpHalAllocateShapeContexts");
    auto release = Export<HRESULT(WINAPI *)()>("AcpHalReleaseShapeContexts");
    Assert::AreEqual(S_OK, allocate(&r));
    Assert::IsNotNull(r.arrays[4], L"the XMA contexts");
    Assert::IsNull(r.arrays[0], L"none asked for");
    Assert::AreEqual(0, int(((uint8_t *)r.arrays[4])[349 * 64]), L"zeroed: every context inactive");
    Assert::AreEqual(E_FAIL, allocate(&r), L"once");
    Assert::AreEqual(S_OK, release());
  }

  TEST_METHOD(CommandsAreAcknowledgedAtOnce) {
    void *c = nullptr;
    Assert::AreEqual(S_OK, Export<HRESULT(WINAPI *)(void **)>("AcpHalCreate")(&c));
    using Connect = HRESULT(WINAPI *)(void *, uint32_t, uint32_t);
    using Submit = HRESULT(WINAPI *)(void *, uint32_t, uint64_t, uint32_t, const void *, uint32_t);
    using Count = uint32_t(WINAPI *)(void *);
    #pragma pack(push, 1)
    struct Message { uint32_t kind, dropped, usec; uint8_t data[16]; };
    #pragma pack(pop)
    using Pop = BOOL(WINAPI *)(void *, Message *);
    Assert::AreEqual(S_OK, Slot<Connect>(c, 0)(c, 64, 64));
    uint32_t completed = 0x10;
    Assert::AreEqual(S_OK, Slot<Submit>(c, 2)(c, 2, 0, 0, &completed, 0));   // register for completions
    void *word = nullptr;
    uint32_t apu = 0;
    Export<HRESULT(WINAPI *)(void **, uint32_t *, uint32_t, uint32_t, uint32_t)>("ApuAlloc")(&word, &apu, 4, 4, 0);
    Assert::AreEqual(S_OK, Slot<Submit>(c, 2)(c, 7, 42, 0, nullptr, apu));
    Assert::AreEqual(1u, Slot<Count>(c, 4)(c));
    Message m = {};
    Assert::IsTrue(Slot<Pop>(c, 3)(c, &m));
    Assert::AreEqual(0x10u, m.kind);
    Assert::AreEqual(42ull, *(uint64_t *)(m.data + 4), L"the command's id");
    Assert::AreEqual(1u, *(uint32_t *)word, L"the notification word is set");
    using Release = void(WINAPI *)(void *);
    Slot<Release>(c, 5)(c);
  }
};
```

---

## Exercises

**12.1** The binder's stub returned 0 for `AcpHalAllocateShapeContexts`, and the title crashed in `memset`. Why do the stubs return 0 at all, and what would returning `E_NOTIMPL` from every stub have done here?

**12.2** A command is acknowledged before the "hardware" has done anything. Name a command for which that's a lie the title could notice, and how.

**12.3** Why must device addresses start above 0, when the heap's first block could perfectly well be at device address 0?

---

## Done when

- [ ] the APU heap gives zeroed memory with 32-bit device addresses that map both ways;
- [ ] the context arrays are allocated by count, once;
- [ ] the coprocessor acknowledges commands at once, queues messages the title registered for, and sets notification words;
- [ ] the title runs its frame loop: thousands of frames presented to its window, with no stop;
- [ ] all `LabGpu12` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 12.1</summary>

A stub has to return something, and most imports either return nothing the caller checks, or a count, or an `HRESULT`, for which 0 means success. Returning 0 lets a title get past libraries it barely uses. `E_NOTIMPL` everywhere would have made the title take its error path at `AcpHalAllocateShapeContexts`, and a title can't run without its audio system: most likely it would have stopped there, deliberately, with less to go on. The 0 led to a crash in `memset` instead, closer to the cause: the `[missing]` line right before it said which function.
</details>

<details>
<summary>Exercise 12.2</summary>

A flowgraph load: the title gets `FLOWGRAPH_COMPLETED` at once, but the graph's output buffers (in the APU heap) are never written. If the title checks the audio it mixed (a level meter, or an output it records), it would see silence. It could also notice the audio frame numbers in completions: they advance with real time, not with work done.
</details>

<details>
<summary>Exercise 12.3</summary>

Because 0 means "none" in the title's own structures: a context with device address 0 has no buffer, and a notification of 0 means "don't notify" (`Submit` skips it). A real block at 0 would be indistinguishable from no block.
</details>
