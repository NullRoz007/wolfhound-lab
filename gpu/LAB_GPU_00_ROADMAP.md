# GPU labs: the roadmap

These labs build Wolfhound's **GPU layer**: the console's graphics API, D3D12.X, implemented on the PC's D3D12. It's the third of the four pieces in `RESEARCH.md`'s overview:

| Piece | Job | Where it stands |
|---|---|---|
| Loader | Map the title, bind its imports, start it | done: the loader labs |
| HLE runtime | The console-only APIs: memory, files, DirectStorage, XGame, XUser, XAsync... | partly done: the memory and DirectStorage labs. DS lab 08's census lists what's left |
| **GPU layer** | D3D12.X objects and command lists, on host D3D12 | **these labs** |
| Shader recompiler | The console GPU's shader code, translated to DXIL | the shader labs, after these: until then, pipelines are accepted and not run, and draws are counted and skipped (labs 07 and 09) |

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
| 7–29 | the desktop's, `GetNodeCount` to `CreatePlacedResource` | labs 01–07 |
| 36–39, 41 | the desktop's `CreateFence`, `GetDeviceRemovedReason`, `GetCopyableFootprints`, `CreateQueryHeap`, `CreateCommandSignature` | labs 01–07 |
| 48 | `CreateCommandQueueX`: a queue on a named engine | lab 01 |
| 73 | `CreateCommandListX`: a list from a description | labs 01 and 02 |
| 61, 62 | console sampler and compute-pipeline creation | labs 04 and 07 |
| 70, 71 | console SRV and UAV creation "placed" in a heap | lab 04 |
| 74, 75 | register and unregister a **page pool** (memory lab 11's pools) with the GPU | lab 07 |
| 76 | committed-resource creation with console options | lab 03 |
| 78–81 | frame pacing: interval, schedule, wait, statistics | lab 02 |

The last column says which lab answers each slot.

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
| 02 | [Console objects, command lists and the frame clock](LAB_GPU_02_LISTS.md) | Per-class console layouts (the class before slot 0, the host where the class says); the device's 0x58 bytes; software fences; the console list with limits at zero; submit and wait; frame pacing | 1½–2 days |
| 03 | [Resources over title memory](LAB_GPU_03_RESOURCES.md) | Committed resources through the title's hooked allocator, heaps, placed resources and resources at an address; host textures; allocation info | 1½ days |
| 04 | [Descriptor heaps are memory](LAB_GPU_04_DESCRIPTORS.md) | Heaps as memory with handles as addresses; records per slot; copies as memory moves; the console's own view creators | 1 day |
| 05 | [The console's texture layouts](LAB_GPU_05_TEXTURE_LAYOUTS.md) | GFX10 tiling: block sizes, mip chains and tails, stencil planes, texel addressing; tile and detile | 2 days |
| 06 | [The XG texture library](LAB_GPU_06_XG.md) | XGSuggestSwizzleMode and the texture computer: the layout record and copies | ½–1 day |
| 07 | [Root signatures, pipelines and the device's answers](LAB_GPU_07_PIPELINE_OBJECTS.md) | Root signatures and the serializer; pipelines accepted, not run; the console's feature answers; query heaps, command signatures, page pools | 1 day |
| 08 | [The title's own DLLs](LAB_GPU_08_TITLE_DLLS.md) | Mapping the DLLs the title ships with our loader: exports, TLS slots, DllMain | 1 day |
| 09 | [List commands](LAB_GPU_09_LIST_COMMANDS.md) | Clears on the host GPU; memory writes and waits; upload memory; draws, dispatches and copies counted and skipped | 1½ days |
| 10 | [Present, the display, and the frame loop](LAB_GPU_10_PRESENT.md) | PresentX through a host swap chain, in the title's own window; DXGI's adapter, output and display mode | 1 day |
| 11 | [The shader hunt](LAB_GPU_11_SHADER_HUNT.md) | A stop traced through the debugger to its cause in an earlier lab; the page-number check | ½ day |
| 12 | [The audio hardware, enough to carry on](LAB_GPU_12_AUDIO.md) | The APU heap, context arrays and the coprocessor; milestone 2 | 1 day |

Each lab ends with the title's next stop, as DS labs 08 and 09 did. Lab 12 ends at **milestone 2**: the title runs its frame loop and presents to its window, thousands of frames with no stop. The shader labs run its shaders, to milestone 3.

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
