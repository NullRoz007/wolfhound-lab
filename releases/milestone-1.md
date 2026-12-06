## Milestone 1: the title gets a GPU device

The labs up to here take Wolfhound from loading the title's executable to the title creating its D3D12 device. Following them, the title opens every file of its package through DirectStorage, allocates its physical memory, and gets a real device from the host GPU.

**What the book covers**

- **Loader:** mapping the executable, imports, TLS, the HLE table and its stubs.
- **Memory, labs 01–13:** `XMemVirtualAlloc` and physical pages; the region table; write watch and traps; a sparse VRAM mirror per region; uploads through a ring with fences; GPU writes copied back when the CPU looks; page pools; learned placement in BAR VRAM, the coherent-UMA path and the counters line; and (new) keeping what placement learned between runs.
- **DirectStorage, labs 01–09:** COM objects from first principles; the factory and the title's `G:`/`T:` paths; requests and statuses; zlib with libdeflate; physical-page destinations; worker threads with in-order completion; the hot cache (optional); tracing a stop; the title's own file calls.
- **GPU layer, lab 01:** probing an unknown device, struct returns, forwarding and probing thunks, the console's queue creation.

**Changes since the last release**

- Memory lab 13, *Remembering what placement learned*: the learned table saved per title build by write-then-rename, checked on load, and spot checks that correct a wrong verdict.
- GPU lab 01: Part 1's throw-away probe no longer shares its name with Part 5's `Probe`, and the lab says when to delete it.

**Next:** milestone 2, the title presenting frames: command lists, resources over title memory, descriptors, pipelines and present (GPU labs 02–06).
