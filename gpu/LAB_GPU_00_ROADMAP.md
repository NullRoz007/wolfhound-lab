# GPU labs: the roadmap

These labs build Wolfhound's **GPU layer**: the console's graphics API, D3D12.X, implemented on the PC's D3D12. It's the third of the four pieces in `RESEARCH.md`'s overview:

| Piece | Job | Where it stands |
|---|---|---|
| Loader | Map the title, bind its imports, start it | done: the loader labs |
| HLE runtime | The console-only APIs: memory, files, DirectStorage, XGame, XUser, XAsync... | partly done: the memory and DirectStorage labs. DS lab 08's census lists what's left |
| **GPU layer** | D3D12.X objects and command lists, on host D3D12 | **these labs** |
| Shader recompiler | The console GPU's shader code, translated to DXIL | later: until then, pipelines are refused by name |

The memory labs already built the part of the GPU layer that's hardest to get right: how title memory reaches the GPU (mirrors, uploads, GPU writes coming back). These labs build the API on top of it.

---

## Why now: your title is waiting for it

After DS lab 09, the title opens its packages, allocates its physical pages, and calls `D3D12XboxCreateDevice`. The memory labs' stub refuses it:

```
[stub] D3D12XboxCreateDevice(adapter 0000000000000000, parameters ..., riid ..., device ...) -> E_NOTIMPL

========== EXCEPTION 0x80000003, thread ... ==========
  at title+0x19f4f58
  rax 0000000000000000 rbx 0000000000000000 rcx 0000000080004001 ...
```

`rcx` still holds `0x80004001`, `E_NOTIMPL`, passed to the title's assert helper (DS lab 08, exercise 8.4). The title can't go on without a device.

---

## D3D12.X, from the title's side

The title imports exactly three functions from `d3d12_xs.dll` (DS lab 08's census):

| Export | What it does |
|---|---|
| `D3D12ConfigureVirtualMemoryX` | Sets up the GPU's address range. The memory labs answer it |
| `D3D12XboxCreateDevice` | Makes **the device**: the object everything else comes from |
| `D3D12SerializeVersionedRootSignature` | Turns a root-signature description into bytes |

Everything else is a **method**: of the device, or of an object the device made. So the whole API arrives through vtable slots, as DirectStorage did (DS lab 01). The conversation, in the order a title has it:

```
D3D12XboxCreateDevice ──► device
device: queues, command allocators, command lists, fences      (lab 01, 02)
device: heaps and resources over title memory                  (lab 03)
device: descriptor heaps, and views written into them          (lab 04)
device: root signatures, pipelines                             (lab 05)

every frame:
  list.Reset(allocator); record: barriers, copies, draws, dispatches
  list.Close(); queue.ExecuteCommandLists(lists); queue.Signal(fence, n)
  frame pacing and present                                     (lab 06)
```

### What's known about it

Nobody publishes D3D12.X's layout. Everything below was worked out from the title: probe objects (lab 01), call sites read with DS lab 08's tools, and the public desktop header `d3d12.h` for comparison.

**The objects.** Every object starts with a 16-byte header the title's inline code can read: the vtable, then 32 bits of bookkeeping (a device index in bits 0–2, all zero for us), then a 32-bit reference count. Your own fields go after it.

**The interface IDs** are the desktop's for the device (`ID3D12Device11`), queues, allocators, descriptor heaps and fences. Command lists have the console's own IDs: the title asks for a graphics command list whose ID differs from the desktop's `ID3D12GraphicsCommandList6` in all but the first eight hex digits.

**The device's methods.** IUnknown (slots 0–2), the four object methods (3–6), then **76 device methods** (slots 7–82), then the methods of the newer device interfaces. The desktop's `ID3D12Device` has only 37 device methods (7–43). The first ones match the desktop's slot for slot. After that, the console's own methods sit where the desktop's newer ones would be:

| Slots | Methods | Seen |
|---|---|---|
| 7–29 | the desktop's, `GetNodeCount` to `CreatePlacedResource` | 8, 9, 26 in lab 01 |
| 36–39, 41 | the desktop's `CreateFence`, `GetDeviceRemovedReason`, `GetCopyableFootprints`, `CreateQueryHeap`, `CreateCommandSignature` | 36 tested in lab 01 |
| 48 | `CreateCommandQueueX`: a queue on a named engine | lab 01 |
| 73 | `CreateCommandListX`: a list from a description | lab 01 (refused) |
| 61, 62 | console sampler and compute-pipeline creation | not yet |
| 70, 71 | console SRV and UAV creation "placed" in a heap | not yet |
| 74, 75 | register and unregister a **page pool** (memory lab 11's pools) with the GPU | not yet |
| 76 | committed-resource creation with console options | not yet |
| 78–81 | frame pacing: interval, schedule, wait, statistics | not yet |

The "not yet" rows are where to look first when a probe reports those slots, and what to confirm before you trust them. Lab 01's probe will tell you when the title gets there.

**Struct-returning methods** come two ways (lab 01, Part 2): the device's (`GetCustomHeapProperties`, `GetResourceAllocationInfo`) take the result pointer **first** and the object second; the objects' own `GetDesc` take the object first and the result pointer second.

**Command recording is inlined.** The title records commands with code compiled into it: it writes the GPU's packets straight into the list's memory while the list's "put" pointer is below a limit, and calls the list's method only past it. Keep every limit at zero, and every command arrives as a method call that you translate. You never parse a packet. Lab 02 builds that.

---

## The design

Each console object is **our own object**, laid out as the console's (the header, then the slot order), holding the **host** D3D12 object it stands for:

```
title ──calls slot n──► our object ──► host D3D12 object
                         │
                         ├─ slot n is the desktop's too, unchanged  → forward to the host's slot n
                         ├─ slot n needs translating                 → our method
                         └─ slot n nobody has written yet            → a probe: log name and arguments, refuse
```

Forwarding is a shortcut for slots whose console method is the desktop's, exactly, with no title memory or objects in its arguments. Everything that touches title memory, other objects, or console-only shapes is written out. As the labs go on, more slots move from "forward" to "ours".

---

## The labs

| # | Lab | What you build | Time |
|---|---|---|---|
| 00 | This roadmap | — | — |
| 01 | [The device](LAB_GPU_01_DEVICE.md) | Probing an unknown object; the device, queues, allocators, fences and descriptor heaps as our objects; struct returns; the console's queue creation | 1–1½ days |
| 02 | Command lists *(next)* | The console list's layout, with limits at zero; `CreateCommandListX`, `Close`, `Reset`, `ExecuteCommandLists`; fences; submit and wait | — |
| 03 | Resources over title memory *(planned)* | Committed and placed resources at title addresses, page pools, through the memory labs' mirrors | — |
| 04 | Descriptors *(planned)* | The console's raw descriptor records, rebuilt into host views on use | — |
| 05 | Root signatures and pipelines *(planned)* | Root signatures; pipelines refused by name until the shader recompiler exists | — |
| 06 | Frame pacing and present *(planned)* | The console's frame calls, a window and a swap chain | — |

Each lab ends with the title's next stop, as DS labs 08 and 09 did. The planned labs will be written in the order the title asks for them.

---

## Before you start

- **The memory labs**, all of them. `Gpu::Init` and `Gpu::device` (memory lab 07) are the host device this layer stands on. Labs 03 on use the mirrors (labs 08–12).
- **DirectStorage lab 01**: vtables, slots, IUnknown, HRESULTs.
- **DirectStorage lab 08**: tracing a stop. Every lab here starts from a probe line or a stop.

### Namespaces and files

The console's D3D12 is HLE code, like `XMem` and `DStorage`: it all goes in `src/HLE/D3D12.cpp`, in `namespace HLE::D3D12`, next to the three exports the memory labs started. A small header, `include/D3D12X.h`, declares what the tests need.

> **Don't call the header `D3D12.h`.** Windows file names ignore case, so `#include "D3D12.h"` and the SDK's `#include <d3d12.h>` would find the same file: yours, wherever your include path puts it first. Every file that wanted the real D3D12 would get your header.

---

## Glossary

| Term | Meaning |
|---|---|
| **D3D12.X** | The console's Direct3D 12: the desktop API plus console methods, inline command recording, and unified memory. |
| **Host** | The PC: its D3D12 device, queues and lists. |
| **Our object** | What the title holds: the console's header and slot order, with the host object inside. |
| **Forwarding** | A slot that jumps straight to the host object's same slot. |
| **Probe** | A slot (or a whole object) that logs what the title asked for, then refuses. |
| **Struct return** | A method that returns a structure. The title passes a pointer for the result: first for the device's methods, second (after the object) for `GetDesc`. |
| **Put pointer, limit** | The inline recording state in a command list: packets are written while put < limit. |
| **Engine, pipe** | The console GPU's hardware queues. `CreateCommandQueueX` names one; the host picks its own. |
| **Page pool** | Memory lab 11's physical pages, registered with the GPU so resources can live in them. |
