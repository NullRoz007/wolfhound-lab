## Milestone 3: the title's shaders run

The labs up to here take Wolfhound from skipped draws to the title's start-up screen, drawn by its own shaders: the console GPU's programs, decoded with AMD's published specification, translated to HLSL, compiled by DXC, and drawn on the host GPU through the title's own pipelines, views and buffers.

**What the book covers**

- **Loader, memory, DirectStorage, GPU layer:** as in milestone 2, with the fixes listed in the Changes chapter.
- **Shaders, labs 01–06 (new):**
  - 01 the console's shader containers, and a survey of every program;
  - 02 decoding with AMD's decoder, and what it needs help with on this title;
  - 03 pipelines that keep their state and shaders; finding what the first screen uses;
  - 04 the translator: one thread per lane, tables for the ALU, descriptors read from the code, DXC;
  - 05 draws on the host: list state, host pipelines, views made from descriptor records, rectangle lists;
  - 06 the hunt to the first picture, and the tools to look at a frame.
- **Changes:** every fix to an earlier lab, with the code before and after.

**Changes since the last release**

- Shader labs 00–06 (new).
- Memory lab 11: the fault handler tries again when a submission re-protects the block (in the Changes chapter).
- The README and GPU roadmap point on to the shader labs.

**Next:** compute and mesh pipelines, textures filled from title memory, and the programs that read other lanes.
