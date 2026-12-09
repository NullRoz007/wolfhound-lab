# Wolfhound labs

Step-by-step labs for building Wolfhound: a loader that maps a console title on Windows, the memory system that shares its memory with a PC GPU, the console's DirectStorage, which the title loads its data through, the GPU layer, which turns the console's D3D12.X into the PC's D3D12, the shader translator, which runs the console GPU's programs on the PC's, and the runtime, input and rendering that take the title through its first-run screens. Each lab explains the idea, gives the code with the reasoning behind it, and ends with tests and a "Done when" list.

Work through the sections in order: loader, memory, DirectStorage, GPU, shaders, then first run.

## 1. Loader

Start here: these labs get the title mapped, bound and running.

| Lab | Time |
|---|---|
| [Point the title at its own thread-local storage](loader/LAB_C2_TLS.md) | 2–3 hours |
| [Sub-lab: thunks and patching, one step at a time](loader/LAB_C2_PARTS_3_4.md) | about an hour |
| [Give the mapped image its real page protections](loader/LAB_PROTECT.md) | 1–1½ hours |
| [A crash reporter, then start the title](loader/LAB_CRASH_START.md) | about 2 hours |
| [Step 2: the HLE runtime](loader/LAB_STEP2_HLE.md) | 2–3 hours |

## 2. Memory system

Each lab builds on the last. Start with the [roadmap](memory/LAB_MEM_00_ROADMAP.md), which explains how the pieces fit together and has a glossary.

| # | Lab | Time |
|---|---|---|
| 00 | [Roadmap and glossary](memory/LAB_MEM_00_ROADMAP.md) | — |
| 01 | [Virtual memory, from first principles](memory/LAB_MEM_01_VIRTUAL_MEMORY.md) | about a day |
| 02 | [`XMemVirtualAlloc` and `XMemAlloc` for real](memory/LAB_MEM_02_XMEM.md) | about a day |
| 03 | [Physical pages and placeholders](memory/LAB_MEM_03_PHYSICAL_PAGES.md) | 1–1½ days |
| 04 | [The region table](memory/LAB_MEM_04_REGIONS.md) | ½–1 day |
| 05 | [Finding CPU writes with write watch](memory/LAB_MEM_05_WRITE_WATCH.md) | ½–1 day |
| 06 | [Exceptions, traps and block flags](memory/LAB_MEM_06_TRAPS.md) | 1½ days |
| 07 | [D3D12 for a memory system](memory/LAB_MEM_07_D3D12.md) | 1–1½ days |
| 08 | [The GPU mirror: reserved buffers and tiles](memory/LAB_MEM_08_MIRROR.md) | about a day |
| 09 | [Uploads, the ring and fences](memory/LAB_MEM_09_UPLOADS.md) | about a day |
| 10 | [GPU writes come back when the CPU looks](memory/LAB_MEM_10_GPU_WRITES.md) | 1½–2 days |
| 11 | [Page pools and DirectStorage](memory/LAB_MEM_11_PAGE_POOLS.md) | about a day |
| 12 | [Learned placement, UMA and counters](memory/LAB_MEM_12_PLACEMENT.md) | about a day |
| 13 | [Remembering what placement learned](memory/LAB_MEM_13_REMEMBERING.md) | about half a day |

## 3. DirectStorage

The title's next blocker once memory labs 01–06 are done. Start with the [roadmap](dstorage/LAB_DS_00_ROADMAP.md).

| # | Lab | Time |
|---|---|---|
| 00 | [Roadmap and glossary](dstorage/LAB_DS_00_ROADMAP.md) | — |
| 01 | [COM objects from first principles](dstorage/LAB_DS_01_OBJECTS.md) | ½–1 day |
| 02 | [The factory, files and title paths](dstorage/LAB_DS_02_FACTORY.md) | about a day |
| 03 | [Requests and statuses](dstorage/LAB_DS_03_REQUESTS.md) | about a day |
| 04 | [zlib with libdeflate](dstorage/LAB_DS_04_ZLIB.md) | ½–1 day |
| 05 | [Physical page destinations](dstorage/LAB_DS_05_PAGES.md) | about a day |
| 06 | [Workers and completion order](dstorage/LAB_DS_06_WORKERS.md) | 1–1½ days |
| 07 | [The hot cache](dstorage/LAB_DS_07_HOT_CACHE.md) (optional) | 1–1½ days |
| 08 | [Tracing a stop](dstorage/LAB_DS_08_TRACING.md) | about a day |
| 09 | [The title's own file calls](dstorage/LAB_DS_09_TITLE_FILES.md) | ½ day |

## 4. GPU layer

The title's next blocker once DirectStorage lab 09 is done: it creates its D3D12 device. Start with the [roadmap](gpu/LAB_GPU_00_ROADMAP.md).

| # | Lab | Time |
|---|---|---|
| 00 | [Roadmap and glossary](gpu/LAB_GPU_00_ROADMAP.md) | — |
| 01 | [The device](gpu/LAB_GPU_01_DEVICE.md) | 1–1½ days |
| 02 | [Console objects, command lists and the frame clock](gpu/LAB_GPU_02_LISTS.md) | 1½–2 days |
| 03 | [Resources over title memory](gpu/LAB_GPU_03_RESOURCES.md) | 1½ days |
| 04 | [Descriptor heaps are memory](gpu/LAB_GPU_04_DESCRIPTORS.md) | 1 day |
| 05 | [The console's texture layouts](gpu/LAB_GPU_05_TEXTURE_LAYOUTS.md) | 2 days |
| 06 | [The XG texture library](gpu/LAB_GPU_06_XG.md) | ½–1 day |
| 07 | [Root signatures, pipelines and the device's answers](gpu/LAB_GPU_07_PIPELINE_OBJECTS.md) | 1 day |
| 08 | [The title's own DLLs](gpu/LAB_GPU_08_TITLE_DLLS.md) | 1 day |
| 09 | [List commands](gpu/LAB_GPU_09_LIST_COMMANDS.md) | 1½ days |
| 10 | [Present, the display, and the frame loop](gpu/LAB_GPU_10_PRESENT.md) | 1 day |
| 11 | [The shader hunt](gpu/LAB_GPU_11_SHADER_HUNT.md) | ½ day |
| 12 | [The audio hardware, enough to carry on](gpu/LAB_GPU_12_AUDIO.md) | 1 day |

## 5. Shaders

The title's next step once GPU lab 12 is done: its draws are counted and skipped until its shaders run. Start with the [roadmap](shaders/LAB_SH_00_ROADMAP.md).

| # | Lab | Time |
|---|---|---|
| 00 | [Roadmap and glossary](shaders/LAB_SH_00_ROADMAP.md) | — |
| 01 | [Where the shaders are](shaders/LAB_SH_01_CONTAINERS.md) | 1 day |
| 02 | [Decoding with AMD's specification](shaders/LAB_SH_02_DECODING.md) | 1 day |
| 03 | [What the first screen needs](shaders/LAB_SH_03_FIRST_SCREEN.md) | ½–1 day |
| 04 | [The translator](shaders/LAB_SH_04_TRANSLATOR.md) | 2–3 days |
| 05 | [Draws on the host](shaders/LAB_SH_05_DRAWS.md) | 2 days |
| 06 | [The first picture](shaders/LAB_SH_06_FIRST_PICTURE.md) | 1 day |

## 6. First run

The title's next step once shader lab 06 is done: it waits at its start-up screen for a user and a controller. Start with the [roadmap](firstrun/LAB_FR_00_ROADMAP.md).

| # | Lab | Time |
|---|---|---|
| 00 | [Roadmap and glossary](firstrun/LAB_FR_00_ROADMAP.md) | — |
| 01 | [A user without the gaming services](firstrun/LAB_FR_01_RUNTIME.md) | 1 day |
| 02 | [GameInput](firstrun/LAB_FR_02_GAMEINPUT.md) | 1 day |
| 03 | [Textures from title memory](firstrun/LAB_FR_03_TEXTURES.md) | 1–1½ days |
| 04 | [Samplers from the heap](firstrun/LAB_FR_04_SAMPLERS.md) | ½–1 day |
| 05 | [Compute](firstrun/LAB_FR_05_COMPUTE.md) | 1½ days |
| 06 | [Page pools on the GPU's side](firstrun/LAB_FR_06_PAGE_POOLS.md) | 1 day |
| 07 | [The first-run screens](firstrun/LAB_FR_07_FIRST_RUN.md) | 1 day |

## Reference

| Document | What it is |
|---|---|
| [Building a console compatibility layer from scratch](reference/RESEARCH.md) | The overall plan, step by step |
| [Designing the memory system](reference/MEMORY_ARCHITECTURE.md) | The design the memory labs implement, with measurements; the labs cite its sections (§) |
| [How AnyPS5 handles CPU/GPU shared memory](reference/ANYPS5_SHARED_MEMORY.md) | Background reading on another project's approach |

## E-book

All of the above as one e-book for phone readers: **[download the latest wolfhound-labs.epub](https://github.com/NullRoz007/wolfhound-lab/releases/latest/download/wolfhound-labs.epub)**. Older versions are under [Releases](https://github.com/NullRoz007/wolfhound-lab/releases).

A GitHub Action builds a new release whenever a push to `main` changes a lab. Add `[no release]` to the commit message to skip one. To build it yourself: `pip install markdown-it-py mdit-py-plugins`, then `python tools/build_epub.py`.
