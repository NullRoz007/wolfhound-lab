## Milestone 2: the title presents frames

The labs up to here take Wolfhound from the title's first D3D12 device to its frame loop: the title records and submits its frames, paces them with the console's frame clock, and presents them to its own window through a host swap chain, thousands of frames with no stop. Every draw and dispatch is answered: counted and skipped, until the next milestone runs its shaders.

**What the book covers**

- **Loader, memory, DirectStorage:** as in milestone 1, with the fixes listed in the Changes chapter.
- **GPU layer, labs 01–12:**
  - 01 the device, probes and struct returns;
  - 02 the console's object layouts, command lists with every limit at zero, software fences, the frame clock;
  - 03 resources over title memory, through the title's own allocator;
  - 04 descriptor heaps as memory;
  - 05 the console GPU's texture layouts (tiling, mip tails, addressing);
  - 06 the XG texture library;
  - 07 root signatures, pipelines accepted but not run, the console's feature answers, query heaps, command signatures, page pools;
  - 08 the title's own DLLs, mapped by our loader;
  - 09 list commands: clears on the host GPU, memory writes, upload memory, skipped work;
  - 10 PresentX, the display and the title's window;
  - 11 the shader hunt: tracing a stop to its cause with the debugger;
  - 12 the audio hardware, enough to carry on.
- **Changes:** every fix to an earlier lab, with the code before and after.

**Changes since the last release**

- GPU labs 02–12 (new).
- The GPU roadmap's lab list and slot table.

**Next:** milestone 3, the title's shaders: the console GPU's shader code translated for the host, so its draws run.
