# Lab DS 01: COM objects from first principles

**Goal:** understand how the title calls a console interface, the COM calling pattern, well enough to read slot numbers out of its machine code. Then build **scaffold objects**: method tables where the slots you haven't written yet log their number instead of crashing. Finish by handing the title a scaffold factory and watching it ask for its first DirectStorage method.

**Time:** half a day to a day.

**You'll touch:** new `include/Objects.h` and `src/HLE/Objects.cpp` (add them to **both** projects), new `src/HLE/DStorage.cpp`, `src/HLE/Hle.cpp`, new `WolfhoundTests/DStorageTests.cpp`.

**Before you start:** read the [roadmap](LAB_DS_00_ROADMAP.md). The loader's TLS sub-lab ("thunks and patching") is useful background for Part 4.

---

## Part 0: Why objects?

Most of what the title imports is plain functions: `XMemVirtualAlloc(address, size, ...)` is called by name through the import table, and you replaced it with a function of yours. DirectStorage exports **one** function, `DStorageGetFactory`. Everything else the title does with DirectStorage goes through **objects** that function hands back.

That's how Microsoft builds most of its system APIs (Direct3D, DirectStorage, XAudio, GameInput): as **COM interfaces**. COM ("Component Object Model") is an old, very simple convention for calling methods on an object across a library boundary. You need to understand it at the level of bytes and registers, because the title's compiled code speaks it directly.

---

## Part 1: What an object looks like in memory

A COM object is a pointer to a structure whose **first field is a pointer to a table of functions**:

```
title's variable          the object              the method table (vtable)
┌──────────┐             ┌──────────────┐         ┌───────────────────────┐
│ factory ─┼───────────► │ vtable ──────┼───────► │ slot 0  QueryInterface │  +0x00
└──────────┘             │ (our fields) │         │ slot 1  AddRef         │  +0x08
                         └──────────────┘         │ slot 2  Release        │  +0x10
                                                  │ slot 3  ...            │  +0x18
                                                  │ slot 4  OpenFile       │  +0x20
                                                  │ ...                    │
                                                  └───────────────────────┘
```

- The table is an array of 8-byte function pointers. Slot *n* is at byte offset *n* × 8.
- Only the **first 8 bytes** of the object are fixed (the table pointer). What comes after belongs to whoever made the object, which will be you. The title never looks past them.
- Many objects of the same kind share **one** table. Each object has its own data, but the functions are the same.

### Calling a method

C++ compiles `factory->SetStagingBufferSize(0x2000000)` into roughly this:

```
mov  rcx, [factory]        ; rcx = the object ("this")
mov  rax, [rcx]            ; rax = its table
mov  edx, 2000000h         ; the first real argument
call qword ptr [rax+40h]   ; slot 0x40 / 8 = 8
```

Three things to take from it:
1. **`this` travels in `rcx`**, as an ordinary first argument. The method's real arguments shift along: first in `rdx`, then `r8`, then `r9`, then the stack. That's just the Windows x64 calling convention, with the object as argument zero.
2. **The slot number is the offset divided by 8.** `[rax+40h]` is slot 8. You'll read slot numbers out of the title's code this way.
3. **Your method is a normal function** whose first parameter is the object: `HRESULT WINAPI SetStagingBufferSize(void *self, uint32_t size)`. (`WINAPI` is the standard Windows calling convention. On x64 there's only one, so it's documentation, but it matches the console's headers.)

> **Exercise 1.1:** the title runs `mov rax, [rcx]` then `call qword ptr [rax+18h]`. Which slot is that? And `call qword ptr [rax+50h]`?

---

## Part 2: IUnknown, GUIDs and HRESULTs

Every COM object, whatever else it does, has the same three methods in slots 0 to 2. Together they're called **IUnknown**:

| Slot | Method | What it does |
|---|---|---|
| 0 | `QueryInterface(iid, &out)` | "Do you also speak interface *iid*? If so, give me that view of yourself." |
| 1 | `AddRef()` | One more holder. Returns the new count. |
| 2 | `Release()` | One fewer holder. Returns the new count; at 0 the object may free itself. |

### GUIDs and IIDs

An **interface id** (IID) is a **GUID**: a 16-byte number, written `{62959D11-D45F-4884-A0A3-F7862EA243AE}`. In memory it's a struct:

```cpp
struct GUID {
  unsigned long  Data1;      // 62959D11
  unsigned short Data2;      // D45F
  unsigned short Data3;      // 4884
  unsigned char  Data4[8];   // A0 A3 F7 86 2E A2 43 AE
};
```

Functions take them as `REFIID`, which is `const IID &`. At the machine level a reference is a pointer, so the title passes the GUID's address. Compare two with `IsEqualGUID(a, b)`.

### HRESULTs

Almost every method returns an **HRESULT**: a 32-bit code where **bit 31 set means failure**. So, read as a signed number, a failure is negative. The ones you'll meet:

| Value | Name | Meaning |
|---|---|---|
| `0x00000000` | `S_OK` | success |
| `0x80004001` | `E_NOTIMPL` | not implemented |
| `0x80004002` | `E_NOINTERFACE` | I don't speak that interface |
| `0x80070057` | `E_INVALIDARG` | bad argument |
| `0x8000000A` | `E_PENDING` | not finished yet (status entries, lab 03) |
| `0x8007xxxx` | `HRESULT_FROM_WIN32(error)` | a Windows error code, wrapped |

The last row is worth understanding. The `7` is the "facility": Win32. The low 16 bits are the Windows error code. So `0x80070002` is `ERROR_FILE_NOT_FOUND` (2) as an HRESULT, and `0x80070026` is `ERROR_HANDLE_EOF` (38). The `FAILED(hr)` and `SUCCEEDED(hr)` macros test bit 31.

---

## Part 3: Reading slot numbers from the title

You'll rarely have documentation for a console interface. What you do have is the title's code, and every method call in it looks like Part 1's. In the debugger's disassembly, or any disassembler, find the call and read the offset:

```
title+0x...:  mov   rax, qword ptr [rbx]
title+0x...:  mov   edx, 2000000h
title+0x...:  mov   rcx, rbx
title+0x...:  call  qword ptr [rax+40h]
```

`rbx` holds the factory, `[rbx]` is its table, `+40h` is slot 8, and `edx` (the first real argument) is 0x2000000 = 32 MiB. That's how every slot these labs use was found, and how you'll find any new one the title needs later.

The scaffold in the next part makes this much easier. Instead of finding the call in the disassembly, you'll have the title **tell you** the slot it called, with its first arguments.

---

## Part 4: Scaffold objects

When you implement an interface, you won't know every slot the title will call. What should the slots you haven't written hold?
- **Nothing (null)**: the title calls address 0 and crashes with no hint of which slot.
- **One shared "not implemented" function**: it can't tell which slot it was called through, because the call doesn't pass that.

What you want is the same thing the binder does for missing imports. Your loader's `MakeStub` writes a tiny piece of code per missing import:

```
mov rcx, "XCRDAPI.dll!DStorageGetFactory"   ; which import this is
mov rax, missing                            ; the shared function
jmp rax
```

Do the same per slot: a small **thunk** that loads "which object, which slot" into a register and jumps to one shared function. One difference matters. For a method, `rcx` already holds something important: the object, `this`. So before loading our info into `rcx`, the thunk **shifts every argument one register along**:

```
mov r9, r8      ; 2nd real argument → 4th parameter
mov r8, rdx     ; 1st real argument → 3rd parameter
mov rdx, rcx    ; this              → 2nd parameter
mov rcx, info   ; our SlotInfo      → 1st parameter
mov rax, ObjectSlotMissing
jmp rax
```

So `ObjectSlotMissing(info, this, a1, a2)` sees which slot was called, on which object, with the method's first two arguments. (The original `r9`, the third real argument, is dropped. Two arguments are plenty for a log line.)

### Why `jmp` and not `call`?

`jmp` leaves the stack exactly as the title's `call` left it. The title's return address is on top, so when `ObjectSlotMissing` returns, it returns **straight to the title**, as if the title had called it directly. A `call` would push a second return address and land back in the thunk, which would then need its own `ret` and stack-alignment care. The loader's import stubs use `jmp` for the same reason.

### The code

```cpp
// include/Objects.h
#pragma once
#include <Windows.h>

namespace HLE {
// Console interfaces are COM objects: the title holds a pointer to an
// object whose first field points at a table of functions (its "slots"),
// and calls slot N to use it. These build such tables. Slots 0-2 are
// IUnknown and work; every other slot logs "[missing] <name> slot N" and
// returns E_NOTIMPL until a function of ours is put in it.
namespace Objects {

// Every object we hand the title starts with these fields.
struct Object {
  void **vtable;        // the title calls through this
  volatile LONG refs;   // AddRef/Release count; we never free (see lab 01)
  const char *name;     // for the log
};

// A new table of `slots` functions for objects called `name`.
void **Table(const char *name, int slots);

// Put a function of ours in `slot`.
void SetSlot(void **table, int slot, void *function);

}  // namespace Objects
}  // namespace HLE
```

```cpp
// src/HLE/Objects.cpp
#include "Objects.h"
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstring>

namespace HLE {
namespace Objects {

// What one unimplemented slot knows about itself.
struct SlotInfo {
  const char *name;
  int slot;
};

// Every unimplemented slot ends up here. Its thunk moved the title's
// arguments up one register, so `self` and the first two arguments arrive
// after the SlotInfo.
extern "C" uint64_t ObjectSlotMissing(const SlotInfo *s, void *self, uint64_t a1, uint64_t a2) {
  fprintf(stderr, "[missing] %s slot %d (this %p, 0x%llx, 0x%llx, ...) -> E_NOTIMPL\n", s->name, s->slot, self,
          (unsigned long long)a1, (unsigned long long)a2);
  // the raw value, not E_NOTIMPL: that's a negative 32-bit HRESULT, and
  // returning it as uint64_t sign-extends it to 0xFFFFFFFF80004001
  return 0x80004001;
}

// IUnknown. QueryInterface answers "yes, me" to any interface id: the
// console's objects answer for interfaces we don't model separately.
static HRESULT WINAPI QueryInterface(Object *self, REFIID iid, void **out) {
  fprintf(stderr, "[pass] %s QueryInterface({%08lx-%04x-%04x-...}) -> S_OK, itself\n", self->name, iid.Data1,
          iid.Data2, iid.Data3);
  InterlockedIncrement(&self->refs);
  *out = self;
  return S_OK;
}
static ULONG WINAPI AddRef(Object *self) { return InterlockedIncrement(&self->refs); }
static ULONG WINAPI Release(Object *self) { return InterlockedDecrement(&self->refs); }

// 32 bytes of executable memory for one thunk. One 1 MiB pool is room for
// 32,768 of them.
static uint8_t *ThunkMemory() {
  static uint8_t *pool =
      (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE);
  static std::atomic<size_t> used;
  return pool + used.fetch_add(32);
}

void **Table(const char *name, int slots) {
  void **table = new void *[slots];
  table[0] = (void *)&QueryInterface;
  table[1] = (void *)&AddRef;
  table[2] = (void *)&Release;
  void *target = (void *)&ObjectSlotMissing;
  for (int i = 3; i < slots; i++) {
    SlotInfo *info = new SlotInfo{name, i};
    uint8_t *p = ThunkMemory();
    // Make room for one more first argument: r9 <- r8, r8 <- rdx, rdx <- rcx.
    const uint8_t shift[] = {0x4D, 0x89, 0xC1,    // mov r9, r8
                             0x49, 0x89, 0xD0,    // mov r8, rdx
                             0x48, 0x89, 0xCA};   // mov rdx, rcx
    memcpy(p, shift, sizeof(shift));
    p[9] = 0x48, p[10] = 0xB9;    // mov rcx, info
    memcpy(p + 11, &info, 8);
    p[19] = 0x48, p[20] = 0xB8;   // mov rax, ObjectSlotMissing
    memcpy(p + 21, &target, 8);
    p[29] = 0xFF, p[30] = 0xE0;   // jmp rax
    table[i] = p;
  }
  return table;
}

void SetSlot(void **table, int slot, void *function) { table[slot] = function; }

}  // namespace Objects
}  // namespace HLE
```

`Objects` sits inside `HLE`, like every module in `src/HLE` (the roadmap's "Namespaces").

Line by line, the parts that aren't obvious:
- **The byte encodings.** `48 B9 imm64` is `mov rcx, imm64` and `48 B8 imm64` is `mov rax, imm64`, the same two your `MakeStub` writes. `4D 89 C1` is `mov r9, r8`: `89` is "move register to register", `C1` picks the two registers, and the `4D` prefix makes it 64-bit and selects the extended registers r8–r15. The TLS sub-lab takes this encoding apart in detail.
- **`PAGE_EXECUTE_READWRITE`.** The thunks are code we write and then run, so the memory has to be both writable and executable. One 1 MiB pool is far more than DirectStorage needs (it's 27 thunks).
- **`std::atomic<size_t> used`.** Two threads making tables at once would otherwise get the same 32 bytes. `fetch_add` hands each caller its own slice.
- **`extern "C"` on `ObjectSlotMissing`.** It isn't required, since we take its address in C++. But it marks the function as "called from generated code", which is worth saying.
- **QueryInterface answers "yes, itself" for any id.** That's a deliberate shortcut. It logs the id, so if the title ever asks for an interface whose slots differ, you'll see which one.

### Who frees objects? Nobody.

`Release` counts down and stops there; it never deletes. That's the same choice as memory lab 04's regions that are never freed, for the same reason. In lab 03, a request the title has enqueued points at a **file object**, and a status entry points at a **status array**. If the title releases a file while a request that reads it is still queued, freeing it would leave the request pointing at freed memory. Making that safe needs the queue to hold its own references. A file object is 48 bytes, and the title makes a handful, so leaking them costs nothing that matters.

---

## Part 5: The first DirectStorage file

Now give the title a factory: a scaffold one, with every slot after 2 still missing. Create `src/HLE/DStorage.cpp`:

```cpp
// src/HLE/DStorage.cpp
#include "Hle.h"
#include "Objects.h"

namespace HLE {
namespace DStorage {
// XCRDAPI.dll's one export: (interface id, out) -> the factory.
static HRESULT WINAPI DStorageGetFactory(REFIID iid, void **out) {
  static Objects::Object factory{Objects::Table("dstorage factory", 16), 1, "dstorage factory"};
  *out = &factory;
  return S_OK;
}

extern const HleExport dstorageExports[] = {
    {"XCRDAPI.dll", "DStorageGetFactory", (void *)&DStorageGetFactory},
};
extern const size_t dstorageExportCount = sizeof(dstorageExports) / sizeof(dstorageExports[0]);
}  // namespace DStorage
}  // namespace HLE
```

Two details:
- **`static Objects::Object factory{...}`** inside the function is created the first time the function runs, and C++ guarantees that happens exactly once, even if two threads call it at the same moment (a "magic static"). There's one factory for the whole process, as on the console.
- **16 slots.** The factory interface has grown to about 16 methods. A table that's too long costs nothing. A table that's too short would make the title read past its end, into whatever memory follows.

Register the table in `Hle.cpp`, inside `namespace HLE`, as you did for xmem, D3D12 and files:

```cpp
namespace DStorage { extern const HleExport dstorageExports[]; extern const size_t dstorageExportCount; }

static const std::span<const HleExport> modules[] = {
    {XMem::xmemExports, XMem::xmemExportCount},
    {D3D12::d3d12xExports, D3D12::d3d12xExportCount},
    {Files::filesExports, Files::filesExportsCount},
    {DStorage::dstorageExports, DStorage::dstorageExportCount},
};
```

The `extern` declaration must be in the same namespace as the definition. Declared at global scope, it names a different `dstorageExports` that nobody defines, and the link fails with `unresolved external symbol`.

Add `Objects.cpp` and `DStorage.cpp` to **both** projects (Wolfhound and WolfhoundTests), and `Objects.h` to Wolfhound's header files.

### Run the title

```
[missing] dstorage factory slot 8 (this 00007FF6..., 0x2000000, 0x...) -> E_NOTIMPL
```

The title got its factory and called **slot 8** with 0x2000000: 32 MiB. That's `SetStagingBufferSize`, from Part 3's disassembly. It got `E_NOTIMPL` back and, as with the missing factory before, stopped itself. (The third number is whatever happened to be in `r8`: this method has only one real argument.) Lab 02 fills in slot 8 and the others.

> **Exercise 5.1:** before you implemented `DStorageGetFactory`, the title crashed right after the call. Now it crashes after slot 8. What does that tell you about the order the title does things in? Which slot does it *not* call before slot 8?

---

## Part 6: Prove it

Create `WolfhoundTests/DStorageTests.cpp` and add it to the test project. It starts with a helper you'll use in every DirectStorage lab: calling slot *n* of an object, exactly as the title does.

```cpp
#include "CppUnitTest.h"
#include "Hle.h"
#include "Objects.h"
#include <Windows.h>
#include <cstdint>
#include <string>
#include <vector>

using namespace Microsoft::VisualStudio::CppUnitTestFramework;
using namespace HLE;

namespace WolfhoundTests {

// Slot `slot` of a COM object, as a function of type Fn.
template <typename Fn> static Fn SlotOf(void *object, int slot) { return (Fn)(*(void ***)object)[slot]; }

static uint64_t WINAPI ReturnsSeven(void *, uint64_t a) { return 7 + a; }

TEST_CLASS(LabDs01Objects) {
 public:
  TEST_METHOD(MissingSlotsRefuseAndSlotsCanBeFilled) {
    void **table = Objects::Table("test thing", 6);
    Objects::Object thing{table, 1, "test thing"};
    using Fn = uint64_t(WINAPI *)(void *, uint64_t);
    Assert::AreEqual(uint64_t(0x80004001), SlotOf<Fn>(&thing, 4)(&thing, 99), L"E_NOTIMPL");
    Objects::SetSlot(table, 3, (void *)&ReturnsSeven);
    Assert::AreEqual(uint64_t(12), SlotOf<Fn>(&thing, 3)(&thing, 5));
  }

  TEST_METHOD(IUnknownCountsAndAnswersItself) {
    Objects::Object thing{Objects::Table("test thing", 4), 1, "test thing"};
    using AddRefFn = ULONG(WINAPI *)(void *);
    using QueryFn = HRESULT(WINAPI *)(void *, REFIID, void **);
    Assert::AreEqual(ULONG(2), SlotOf<AddRefFn>(&thing, 1)(&thing));
    Assert::AreEqual(ULONG(1), SlotOf<AddRefFn>(&thing, 2)(&thing), L"Release");
    void *out = nullptr;
    Assert::AreEqual(S_OK, SlotOf<QueryFn>(&thing, 0)(&thing, IID_IUnknown, &out));
    Assert::IsTrue(out == &thing);
  }
};

}  // namespace WolfhoundTests
```

`*(void ***)object` reads the object's first 8 bytes, its table pointer; `[slot]` picks the function. It's Part 1's `mov rax, [rcx]` / `call [rax+slot*8]` written in C++.

The test file grows lab by lab. Each later lab gives you the helpers and test class to add, and four of them also add a line at the top:

| Lab | Adds |
|---|---|
| 02 | `#include "DStorage.h"` |
| 03 | `using DStorage::Request;` (after the `using namespace` lines) |
| 04 | `#include "libdeflate.h"` |
| 07 (optional) | `#include "HotCache.h"`, only if you do lab 07 |

Don't add them earlier: each names a file or type that doesn't exist until its lab, and the test project stops compiling.

Run the tests. The first one prints a `[missing] test thing slot 4 (... 0x63 ...)` line: 0x63 is the 99 the test passed.

---

## Done when

- [ ] `Objects::Table` builds tables whose slots 0–2 work and whose other slots log and return `E_NOTIMPL`;
- [ ] `DStorageGetFactory` hands the title a scaffold factory;
- [ ] the title's log shows `[missing] dstorage factory slot 8 (..., 0x2000000, ...)`;
- [ ] `LabDs01Objects` passes.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

0x18 / 8 = **slot 3**, and 0x50 / 8 = **slot 10**. On the queue object, slot 3 is `EnqueueRequest`. On the factory, slot 10 is `CreateQueue`.
</details>

<details>
<summary>Exercise 5.1</summary>

The title asks for the factory, then sets the staging buffer size **before anything else**. It doesn't call `QueryInterface` (that would log a `[pass] ... QueryInterface` line), and it doesn't open a file (slot 4) or create a queue (slot 10) before slot 8. If it had, those calls would have logged as `[missing]` first. Scaffold objects turn "what does the title do next?" into reading the log.
</details>
