# First-run labs: the roadmap

At milestone 3 the title draws its start-up screen with its own shaders, and waits there: "ACCOUNT PICKER" in the corner, and nothing anyone can press. These labs take it from there to **milestone 4**: the title signs in a local user and reads a controller without the PC's gaming services, leaves the start-up screen, and goes through its first-run screens (brightness, text size, subtitles, navigation, the finish-setup page, the legal notices and the legal terms) with every one of them drawn correctly: text, icons, textures loaded from title memory, the menu's background video, and the compute work behind them.

| Piece | Job | Where it stands |
|---|---|---|
| Loader, memory, DirectStorage | Map the title, share its memory with the GPU, load its data | done |
| GPU layer, shaders | D3D12.X on host D3D12; the console GPU's programs as host shaders | done to milestone 3 |
| **Runtime and input** | A user, a controller | **labs 01–02** |
| **The rest of what the screens draw with** | Textures from title memory, samplers from the heap, compute, streamed memory | **labs 03–06** |
| **Milestone 4** | The hunts on the way, and the screens | **lab 07** |

---

## What the title is waiting for

Two things keep the title on its start-up screen, and neither is a GPU problem.

- **A user.** The title asks the game runtime for a user before anything else, and on a PC the game runtime is Windows' own: `xgameruntime.dll`, which the title loads itself. Windows' runtime has no user for a program that isn't an installed package with an identity, so the title's request never finishes. Lab 01 answers the user API with one local, signed-in user of our own, and leaves the rest of Windows' runtime as it is.
- **A controller.** The title reads gamepads through GameInput, which it imports by ordinal from `GameInput.dll`. Windows has a `GameInput.dll` too, but its interface isn't the console's. Lab 02 gives the title one gamepad, always connected, fed by an XInput pad, the keyboard, or a script of presses for runs nobody watches.

With both, the title moves. Then the screens show what milestone 3 didn't need: textures it loaded or draws into itself (lab 03), samplers it picks from a heap by index (lab 04), compute dispatches that make the gradients and ramps the menus use (lab 05), and memory that only the GPU's view of the title's address space has (lab 06). Lab 07 is the hunt through the screens, with the tools that find what's still wrong.

---

## The rule, again

**Do as little yourself as possible.** These labs write a few hundred lines of runtime and input, and reuse the rest: Windows' game runtime for everything but the user, XInput for the pad, GPU lab 05's layouts for textures, the shader labs' translator for compute, memory lab 03's physical pages for streamed memory. Where the title's behaviour had to be found out, the labs say how, and what was measured.

---

## The labs

| # | Lab | What you build | Time |
|---|---|---|---|
| 00 | This roadmap | — | — |
| 01 | [A user without the gaming services](LAB_FR_01_RUNTIME.md) | The title's view of the game runtime; seeing which APIs it asks for; a user object of our own; async calls through Windows' runtime | 1 day |
| 02 | [GameInput](LAB_FR_02_GAMEINPUT.md) | Imports by ordinal; the console's GameInput objects; readings and their history; XInput, the keyboard and a press script | 1 day |
| 03 | [Textures from title memory](LAB_FR_03_TEXTURES.md) | Copying what the CPU wrote into host textures: detiling, when to compare, at submission, through the memory system's faults | 1–1½ days |
| 04 | [Samplers from the heap](LAB_FR_04_SAMPLERS.md) | Samplers a program indexes; the console's sampler description; a host sampler heap that mirrors the title's; Shader Model 6.6 | ½–1 day |
| 05 | [Compute](LAB_FR_05_COMPUTE.md) | Compute programs in the translator; image stores and 16-bit image forms; UAVs; host compute pipelines and dispatches | 1½ days |
| 06 | [Page pools on the GPU's side](LAB_FR_06_PAGE_POOLS.md) | The GPU window of streamed memory; `CopyPageMappingsBatchX`; one resource per texture memory | 1 day |
| 07 | [The first-run screens](LAB_FR_07_FIRST_RUN.md) | Tools for a frame, a draw and a texture; three hunts; milestone 4 | 1 day |

---

## Before you start

- **The shader labs, all of them**, and the Changes chapter's entries since milestone 3: they correct the stage interface and image addresses that these screens depend on.
- **GPU lab 05** (texture layouts) for lab 03, **memory labs 03 and 11** (physical pages, page pools) for lab 06.
- **A controller** is optional: the keyboard and the press script do everything the labs need.

### Files

| File | What's in it |
|---|---|
| `src/HLE/Runtime.cpp` | The game runtime's entry points and the user API (lab 01) |
| `src/HLE/Input.cpp` | GameInput (lab 02) |
| `src/HLE/D3D12X.cpp` | Textures from title memory, the sampler heap, dispatches, page mappings, placed views, the tools (labs 03–07) |
| `src/Gpu/Translate.cpp` | Compute, image stores, 16-bit images, the sampler heap (labs 04, 05) |
| `src/HLE/Xmem.cpp`, `include/Memory.h` | Mapping pages for D3D12X (lab 06) |
| `WolfhoundTests/FirstRunTests.cpp` | The tests |

---

## Glossary

| Term | Meaning |
|---|---|
| **Game runtime** | The library that serves the title's platform APIs (users, input, the task queue...). On the PC, Windows' `xgameruntime.dll`. |
| **`QueryApiImpl`** | The runtime's one door: the title asks it for an API object by provider ID and interface ID. |
| **Async block** | The title's handle on an asynchronous call; the runtime's async object starts, completes and answers it. |
| **Reading** | GameInput's snapshot of a device at a moment, with a sequence number and a timestamp. |
| **Detile** | Turn a texture in the console's layout into plain rows (GPU lab 05). |
| **Sampler heap** | A descriptor heap of samplers that a program indexes at run time, instead of naming one. |
| **UAV** | A view the program writes: an image store's target. |
| **Page pool** | Physical pages the title registers with the device and maps into address ranges for streamed resources. |
| **CPU window, GPU window** | Two address ranges the title's pager maps the same pool pages into: one it reads and writes, one the GPU's views name. |
| **Placed view** | A view the title describes over its own memory, with a resource description but no resource object. |
