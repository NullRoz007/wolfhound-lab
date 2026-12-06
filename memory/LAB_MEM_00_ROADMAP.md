# Memory labs: the roadmap

**What this series builds:** Wolfhound's memory system, as designed in `MEMORY_ARCHITECTURE.md`, from the ground up. You start with the `xmem.dll` stubs you have today, and end with:
- title memory served by real Windows memory;
- every byte the GPU uses mirrored into VRAM;
- CPU writes found cheaply and copied up;
- GPU writes brought back only when the CPU looks;
- memory placement that learns from what the title does.

**Who it's for:** you know C++ and roughly what "virtual memory" and "a GPU" are, but haven't worked with page tables, exception handlers or D3D12 below the level of a tutorial. Every lab starts with the background it needs, explains each piece of code, and proves it with a test before the next lab depends on it.

**How long:** about ten working days at a few hours a day. Don't rush the early labs. Labs 06 and 10 are only hard if 01 and 05 feel shaky.

---

## The labs

| # | Lab | What you'll have at the end | Day |
|---|---|---|---|
| 01 | [Virtual memory, from first principles](LAB_MEM_01_VIRTUAL_MEMORY.md) | Experiments proving what reserve, commit, protection and granularity mean on Windows | 1 |
| 02 | [`XMemVirtualAlloc` and `XMemAlloc` for real](LAB_MEM_02_XMEM.md) | The title's ordinary allocations work, with the console's address rules | 2 |
| 03 | [Physical pages and placeholders](LAB_MEM_03_PHYSICAL_PAGES.md) | `XMemAllocatePhysicalPages` and `XMemMapPhysicalPages`: one page, many addresses | 2–3 |
| 04 | [The region table](LAB_MEM_04_REGIONS.md) | Every GPU-visible reservation registered, found by address, freed correctly | 3 |
| 05 | [Finding CPU writes with write watch](LAB_MEM_05_WRITE_WATCH.md) | One `GetWriteWatch` per region gives the dirty 64 KiB blocks | 4 |
| 06 | [Exceptions, traps and block flags](LAB_MEM_06_TRAPS.md) | A vectored handler, read-only traps for quiet regions, one protection per block from its flags | 4–5 |
| 07 | [D3D12 for a memory system](LAB_MEM_07_D3D12.md) | A host device, queue, fence and a CPU → GPU → CPU round trip | 5–6 |
| 08 | [The GPU mirror: reserved buffers and tiles](LAB_MEM_08_MIRROR.md) | One sparse VRAM buffer per region, tiles mapped on first use, `Translate` | 6–7 |
| 09 | [Uploads, the ring and fences](LAB_MEM_09_UPLOADS.md) | `Execute`: dirty blocks copied up before the title's lists, safely reusing upload memory | 7 |
| 10 | [GPU writes come back when the CPU looks](LAB_MEM_10_GPU_WRITES.md) | Recorded GPU writes, no-access traps, copy-down on touch and at fences | 8–9 |
| 11 | [Page pools and DirectStorage](LAB_MEM_11_PAGE_POOLS.md) | Mapped views tracked per block; remaps and DirectStorage writes marked | 9 |
| 12 | [Learned placement, UMA and counters](LAB_MEM_12_PLACEMENT.md) | Probation, BAR VRAM for write-only memory, the coherent-UMA path, the counters line | 10 |
| 13 | [Remembering what placement learned](LAB_MEM_13_REMEMBERING.md) | The learned table saved per title build, safely, and spot checks that correct a wrong verdict | 10 |

Each lab has:
- **Part 0, background:** the concepts, explained before any code;
- **parts that build,** with every code block explained line by line where it matters;
- **exercises,** small questions that check you understood *why*, with answers at the end;
- **a "Prove it" part:** unit tests in `WolfhoundTests`. Each one fails before the lab and passes after it;
- **"Done when":** a checklist.

---

## Where the code goes

| File | Holds | First lab |
|---|---|---|
| `Wolfhound/src/HLE/Xmem.cpp` | The `xmem.dll` functions (your stubs today) | 02 |
| `Wolfhound/include/Memory.h`, `src/Memory/Memory.cpp` | Regions, block flags, write watch, traps, learning | 04 |
| `Wolfhound/include/Gpu.h`, `src/Gpu/Gpu.cpp` | The host device, mirrors, uploads, copy-down | 07 |
| `WolfhoundTests/MemoryTests.cpp` | The tests every lab adds to | 01 |

Add each new `.cpp` to **both** `Wolfhound.vcxproj` and `WolfhoundTests.vcxproj`, and its filter in `Wolfhound.vcxproj.filters`. A test project that doesn't compile a source file can't link against its functions.

---

## The picture you're building towards

Keep this in mind; every lab fills in one box.

```
            the title (x64 code, running in our process)
                │                         │
     XMemVirtualAlloc, XMemAlloc    XMemMapPhysicalPages
                │ (02)                    │ (03)
                ▼                         ▼
   ┌───────────────────────────────────────────────────┐
   │ title memory, in system RAM                       │
   │  regions (04) ── 64 KiB blocks, each with flags   │
   │  CPU writes found by write watch (05) / traps (06)│
   └───────────────────────────────────────────────────┘
          │ dirty blocks, before each submission (09)
          ▼                     ▲ GPU results, only when the CPU looks (10)
   ┌───────────────────────────────────────────────────┐
   │ GPU mirror in VRAM (08): one sparse buffer per    │
   │ region; title address A → mirror + (A − base)     │
   └───────────────────────────────────────────────────┘
          host D3D12: device, queue, fence (07)
```

Labs 11 and 12 then handle the special cases: page-pool views, DirectStorage, memory the GPU can use in place, and measurement.

---

## Glossary

Come back to this whenever a word is unclear. Each lab explains its terms properly; these are reminders.

| Term | Meaning |
|---|---|
| **Page** | The unit the CPU's memory hardware protects and maps: 4 KiB on x64 Windows. |
| **Allocation granularity** | The unit Windows hands out address space in: 64 KiB. Reservations start on 64 KiB boundaries. |
| **Block** | Our unit for tracking and copying: 64 KiB (16 pages). Also the GPU's tile size. |
| **Reserve** | Claim a range of addresses. No memory behind it yet; touching it faults. |
| **Commit** | Back reserved addresses with memory, which Windows charges to the process. Commit is lazy: the RAM itself is found on first touch. |
| **Protection** | What a page allows: none, read, read/write, execute. Checked by the CPU on every access. |
| **Fault / access violation** | What happens when an access isn't allowed: the CPU stops the instruction and Windows raises an exception. |
| **VEH** | Vectored exception handler: a function Windows calls on every exception in the process, before anything else. |
| **Write watch** | A Windows feature that remembers which pages of a reservation were written. |
| **Region** | One title reservation we track. |
| **Placeholder** | A reservation that can later be *replaced* by a mapped view, piece by piece. |
| **Section / view** | Shareable memory (`CreateFileMapping`) and a window onto it (`MapViewOfFile`). Two views of one section are the same bytes at two addresses. |
| **Physical page (console)** | 64 KiB of memory with a number, which the title maps wherever it likes. |
| **Mirror** | Our copy of a region in VRAM, at a fixed offset from the title's addresses. |
| **Tile** | 64 KiB of a reserved (sparse) GPU resource, mapped to real VRAM on demand. |
| **Fence** | A counter the GPU writes when it reaches a point; how the CPU knows GPU work has finished. |
| **Submission** | One batch of command lists given to the GPU. |
| **Copy up / copy down** | CPU memory → mirror / mirror → CPU memory. |
| **BAR / GPU upload heap** | VRAM the CPU can write directly over PCIe (resizable BAR). Fast to write, very slow to read. |
| **UMA** | Unified memory architecture: the CPU and GPU share one memory, as on the console. |

---

## Ground rules for the whole series

1. **Prove each step before building on it.** Every lab ends with tests. If one fails, fix it before moving on. A bug in lab 05 shows up as a baffling hang in lab 10.
2. **Keep the title out of your tests.** Tests build their own memory and their own GPU work. They never need the game files, so they run in seconds and say exactly what broke.
3. **Measure, don't guess.** The design rests on numbers measured on your PC (`MEMORY_ARCHITECTURE.md` §2.1). Lab 01 shows you how to get such numbers yourself.
4. **Read the "why" before the code.** The code is short. What makes it right is the reasoning around it.
