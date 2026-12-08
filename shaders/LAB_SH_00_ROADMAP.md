# Shader labs: the roadmap

These labs build the fourth piece of Wolfhound: the **shader translator**. At milestone 2 the title runs its frame loop and presents, but every draw is counted and skipped (GPU lab 09), because its shaders are programs for the console's GPU, not for yours. Here you read those programs, turn them into HLSL, compile them with DXC, and run the title's draws on the host. The labs end at **milestone 3**: the title's start-up screen, drawn by its own shaders.

| Piece | Job | Where it stands |
|---|---|---|
| Loader | Map the title, bind its imports, start it | done |
| HLE runtime | The console-only APIs | done as far as the title needs |
| GPU layer | D3D12.X on host D3D12 | done to milestone 2 |
| **Shader translator** | The console GPU's programs, as host shaders | **these labs** |

---

## The plan, and the rule behind it

**Do as little yourself as possible: where a library can do a job, use it.** Two can:

- **AMD's machine-readable ISA specification and its decoder** (`isa_spec_manager`, MIT licence, on GitHub under GPUOpen-Tools). AMD publishes every instruction of its GPUs as XML, with a C++ library that decodes machine words into instructions, operands and encoding fields. You won't write a disassembler.
- **DXC**, the DirectX shader compiler, which ships with the Windows SDK. You write HLSL; DXC makes validated, signed DXIL, which any D3D12 driver takes.

What's left for you is the middle: deciding what each instruction means in HLSL, and connecting the program's inputs (registers the console fills before a program starts) to what the host's draw binds.

```
title's pipeline ──► shader container (DXBC) ──► native RDNA2 program   (lab 01)
                                                    │ AMD's decoder       (lab 02)
                                                    ▼
                                         instructions, fields, operands
                                                    │ our translator      (lab 04)
                                                    ▼
                                                  HLSL ──DXC──► DXIL
                                                                  │
title's draw ──► list state + views from descriptor records ──► host pipeline, host draw   (lab 05)
```

Lab 03 decides which programs to start with: only the ones the start-up screen uses.

---

## What the console runs

The console's GPU is AMD RDNA2 (GFX10.3), with a few instructions kept from RDNA1. A program runs as a **wave** of 32 or 64 lanes in lockstep:

- **VGPRs** (`v0`, `v1`, ...): one value per lane.
- **SGPRs** (`s0`, ...): one value for the whole wave. The first few arrive filled: **user data**, which the driver puts there from the root signature's arguments (a table's address, a root view's address, root constants).
- **EXEC**: a 64-bit mask of which lanes are on. **VCC**: a lane mask written by vector compares. **SCC**: one bit, written by scalar compares.
- **Descriptors** are data, not bindings: a buffer descriptor (4 dwords, a "V#"), an image descriptor (8 dwords, a "T#"), a sampler (4 dwords, an "S#"). The program loads them from memory into SGPRs with scalar loads, then names them in its memory instructions.
- **Exports** send results out: positions and parameters from a vertex shader, colours from a pixel shader.

### Waves on a host GPU

The title's programs are mostly compiled for 64 lanes (22,866 of the 25,516); an NVIDIA GPU runs 32. Whether that matters depends on whether a program ever looks at another lane:

- **Most don't.** Each lane computes its own vertex or pixel from its own inputs. Run one host thread per console lane, keep each thread's own bit of each mask, and the wave size never shows. Lab 04's translator does exactly this, and it covers every program of the start-up screen.
- **Some do** (lab 02's histogram counts them: about a third of the programs use `v_mbcnt`, `ds_swizzle`, `v_readlane` and similar). For those, the plan is: declare `[WaveSize(64)]` on a GPU with 64-lane waves; on a 32-lane GPU, run code whose cross-lane reads stay within each 32-lane half as waves of 32 (each host wave one half of a console wave); exchange values between the two halves through group shared memory where they don't; and turn the compiler's whole-wave reductions and prefix sums back into HLSL wave operations. That's the next milestone's work.

---

## The labs

| # | Lab | What you build | Time |
|---|---|---|---|
| 00 | This roadmap | — | — |
| 01 | [Where the shaders are](LAB_SH_01_CONTAINERS.md) | The console's shader container: the native program inside a DXIL part; a survey of every program; reading containers in C++ | 1 day |
| 02 | [Decoding with AMD's specification](LAB_SH_02_DECODING.md) | Building AMD's decoder; the four things it needs help with; a decoder for Wolfhound; the instruction histogram | 1 day |
| 03 | [What the first screen needs](LAB_SH_03_FIRST_SCREEN.md) | Pipelines keep their state and shaders; first uses logged by checksum; finding the containers; reading the programs | ½–1 day |
| 04 | [The translator](LAB_SH_04_TRANSLATOR.md) | One thread per lane; operands, ALU, scalar ops, compares, branches; descriptors from the code; memory, images, interpolation, exports; DXC | 2–3 days |
| 05 | [Draws on the host](LAB_SH_05_DRAWS.md) | List state; host root signatures and pipelines; views made from descriptor records; rectangle lists | 2 days |
| 06 | [The first picture](LAB_SH_06_FIRST_PICTURE.md) | Hunting what only shows when it runs: the debug layer, a race in the memory system, a stride; milestone 3 | 1 day |

---

## Before you start

- **The GPU labs, all of them.** Lab 05 here builds on GPU lab 04's descriptor records, lab 07's pipelines and lab 09's list commands.
- **The memory labs.** Views of title memory are raw views of a region's mirror (memory lab 08), and draws are the first thing to put many regions in mirrors at once.
- **The Windows SDK** (for DXC, `dxcompiler.dll` and `dxil.dll`, and `dxcapi.h`), **CMake**, and **Python 3** with Pillow for looking at frames.
- **Licences.** AMD's decoder and specifications are MIT. Nothing here copies another emulator's code; where these labs state a fact about the console's formats, it was read from the title's own files.

### Files

| File | What's in it |
|---|---|
| `include/Shader.h`, `src/Gpu/Shader.cpp` | Containers and decoding (labs 01–02) |
| `src/Gpu/Translate.cpp` | The translator and DXC (lab 04) |
| `src/HLE/D3D12X.cpp` | Pipelines' state, list state, host pipelines, views, draws (labs 03, 05, 06) |
| `tools/shaders/` | The survey and first-screen scripts (labs 01, 03) |
| `tools/isahist/`, `tools/shtest/` | The histogram tool (lab 02) and the translation tool (lab 04) |
| `WolfhoundTests/ShaderTests.cpp` | The tests |

---

## Glossary

| Term | Meaning |
|---|---|
| **GFX10, RDNA2** | The console GPU's instruction set. |
| **Wave, lane** | A program runs as a wave of 32 or 64 lanes; each lane has its own VGPRs. |
| **SGPR, VGPR** | Scalar (per wave) and vector (per lane) registers. |
| **User data** | The first SGPRs, filled from the root signature's arguments before a program starts. |
| **V#, T#, S#** | Buffer, image and sampler descriptors: 4, 8 and 4 dwords of data in SGPRs. |
| **EXEC, VCC, SCC** | The lanes that are on; a vector compare's lane mask; a scalar compare's bit. |
| **Export** | How a program sends results out: `exp pos0`, `exp param3`, `exp mrt0`. |
| **Container** | The DXBC file a pipeline is created from. The title's hold no DXIL bitcode, only native programs. |
| **FSSM** | The block inside a container that holds the native programs and their tables. |
| **Fetch routine** | The code a vertex shader calls first to load its vertex attributes. |
| **Rectangle list** | A console topology: three vertices a rectangle, the fourth made by the GPU. |
| **DXC** | The DirectX shader compiler: HLSL to DXIL. |
