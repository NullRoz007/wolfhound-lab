## Milestone 4: the first-run screens

The labs up to here take Wolfhound from the title's start-up screen through its first-run screens: a user signed in without the PC's gaming services, a gamepad from an XInput pad, the keyboard or a script, and every screen (brightness, text size, subtitles, navigation, finish setup, the legal notices and terms) drawn correctly by the title's own shaders, with its textures, samplers, compute, menu video and streamed memory.

**What the book covers**

- **Loader, memory, DirectStorage, GPU layer, shaders:** as in milestone 3, with the fixes listed in the Changes chapter.
- **First run, labs 01–07 (new):**
  - 01 the game runtime: seeing what the title asks for, and a user of our own;
  - 02 GameInput: one pad, its readings, XInput, the keyboard and a press script;
  - 03 textures from title memory: detiled and copied when a list that reads them is submitted;
  - 04 samplers the programs index in the sampler heap, and the console's sampler description;
  - 05 compute: the translator's compute stage, image stores, 16-bit images, dispatches;
  - 06 page pools on the GPU's side: `CopyPageMappingsBatchX`, and one resource per texture memory;
  - 07 the tools for a frame, a draw, a texture and a stage link; three hunts; milestone 4.
- **Changes:** every fix to an earlier lab, with the code before and after.

**Changes since the last release**

- First-run labs 00–07 (new).
- Shader labs 01, 02, 04, 05: the stage interface (four wide, the hardware's channels, packed rows), image addresses from the instruction's words, `v_nop`.
- Loader step 2 and GPU lab 08: imports by ordinal reach the HLE tables.
- GPU lab 03: depth textures don't ask the host for render targets or UAVs. GPU lab 05: linear layouts are copied a row at a time.
- The README points on to the first-run labs.

**Next:** the game itself: the DirectStorage requests it loads with, and its own rendering.
