# Lab SH-06: The first picture

**Goal:** get from "the draws run" to a frame you can look at. Running real draws for the first time finds problems nothing before could: in the draws, in the memory system, and in how a stop is reported. Hunt them, build the tools to see a frame without the window, and reach **milestone 3**.

**Time:** 1 day.

**You'll touch:** `src/Gpu/Gpu.cpp`, `src/Wolfhound.cpp`, `src/HLE/D3D12X.cpp`, `src/Memory/Memory.cpp` (the fix to memory lab 11).

**Before you start:** lab 05. `cdb.exe`, configured as in GPU lab 11.

---

## Part 0: Make Debug builds say what's wrong

Two things go wrong silently in a Debug build, and both are needed for this hunt.

**The debug layer talks to the debugger.** Memory lab 07 switched it on, but its messages go to `OutputDebugString`, which nobody reads in a normal run. `ID3D12InfoQueue1` takes a callback; send the errors to stderr:

```cpp
#ifdef _DEBUG
      // the debug layer's errors, as they happen
      ID3D12InfoQueue1 *info = nullptr;
      if(device && SUCCEEDED(device->QueryInterface(IID_PPV_ARGS(&info)))) {
        DWORD cookie = 0;
        info->RegisterMessageCallback(
            [](D3D12_MESSAGE_CATEGORY, D3D12_MESSAGE_SEVERITY severity, D3D12_MESSAGE_ID, LPCSTR text, void *) {
              static std::atomic<int> said;
              if(severity <= D3D12_MESSAGE_SEVERITY_ERROR && said++ < 40) fprintf(stderr, "[d3d12] %s\n", text);
            },
            D3D12_MESSAGE_CALLBACK_FLAG_NONE, nullptr, &cookie);
        info->Release();
      }
#endif
```

right after `D3D12CreateDevice` in `Gpu::Init`.

**A failed assertion opens a dialog.** The Debug C++ runtime checks things like vector indexes, and on a failure shows "Debug assertion failed" with Abort, Retry and Ignore. The thread that hit it waits for a click. The title has a **watchdog** thread that crashes the title on purpose if the frame loop stalls, so what you see is the title's own crash, or a dialog nobody's watching, not the assertion. Send assertions to stderr instead, and hit a breakpoint when a debugger is attached, so `cdb` shows the stack:

```cpp
  // Debug builds: a failed assertion goes to the log, not to a dialog that
  // stops a thread while the title's watchdog runs out
  _CrtSetReportMode(_CRT_ASSERT, _CRTDBG_MODE_FILE);
  _CrtSetReportFile(_CRT_ASSERT, _CRTDBG_FILE_STDERR);
  _CrtSetReportMode(_CRT_ERROR, _CRTDBG_MODE_FILE);
  _CrtSetReportFile(_CRT_ERROR, _CRTDBG_FILE_STDERR);
  _CrtSetReportHook2(_CRT_RPTHOOK_INSTALL, [](int, char *, int *) -> int {
    if(IsDebuggerPresent()) __debugbreak();   // a debugger sees where
    return FALSE;
  });
```

at the start of `main`, with `#include <crtdbg.h>`.

---

## Part 1: The hunt

In the order they showed up.

### 1. The device hangs

```
[d3d12] ID3D12CommandList::DrawInstanced: The primitive topology does not belong to the appropriate group specified by the current pipeline state.
[d3d12] ID3D12Device::RemoveDevice: Device removal has been triggered for the following reason (DXGI_ERROR_DEVICE_HUNG: ...)
```

Rectangle lists drawn with a triangle pipeline: lab 05, Part 4.

### 2. The process ends, code 3, with nothing in the log

Exit code 3 is the Debug runtime's `abort`. Under `cdb` (GPU lab 11's script, with `sxe` on breakpoints so Part 0's hook stops it), the stack:

```
Wolfhound!std::vector<unsigned char>::operator[]
Wolfhound!Gpu::Translate+0x173
Wolfhound!Gpu::Locate+0x42
Wolfhound!HLE::D3D12X::RawView+0xdc
Wolfhound!HLE::D3D12X::MakeView+0x9d
Wolfhound!HLE::D3D12X::HostDraw+0x416
```

`vector subscript out of range` in `Gpu::Translate`: a root view asked for 1 MiB from its address, past the end of its region, and `Translate` looked up mirror tiles past its table. A root view has no size of its own; it can't go past its region. That's the clamp in lab 05's `RawView`.

### 3. A write the fault handler can't fix

With that fixed, the title runs about 180 frames and stops on a write:

```
=========== EXCEPTION 0xc0000005 ...
  access violation: write of 0x191affe8
```

A log line in `OnFault` (memory lab 06) for the case it gives up on shows the address is ours, in a page view, and its block's flags are `B_RO | B_VIEW` both **before and after** the handler fixed it:

```
[mem] unfixed write at 00000000191AFFE8: region 0000000018AB0000+0x1b00000 watched 0, block flags 0x30 -> 0x30, protect 0x2 ...
```

`TouchBlock` clears `B_RO` and makes the page writable. Then, before `OnFault` checks the page, `Gpu::Execute` on another thread uploads the block (the write marked it dirty), and memory lab 11's `Passed` marks it read-only again. The check sees a read-only page, decides the fault wasn't its to fix, and the title's write crashes.

It never showed before because nothing put page views in mirrors: draws are the first thing that does. The fix is to the handler, in memory lab 11, and in the Changes chapter: touch and check again, a few times, while the page is ours and committed:

```cpp
static LONG CALLBACK OnFault(EXCEPTION_POINTERS *e) {
  EXCEPTION_RECORD *ex = e->ExceptionRecord;

  // only access violations,and not execution (DEP) faults
  if(ex->ExceptionCode != EXCEPTION_ACCESS_VIOLATION || 
    ex->ExceptionInformation[0] == 8) {
    return EXCEPTION_CONTINUE_SEARCH;
  }

  bool write = ex->ExceptionInformation[0] == 1;
  void *address = (void*)ex->ExceptionInformation[1];

  Region *region = Find(address); // is it our memory?
  if(!region) return EXCEPTION_CONTINUE_SEARCH; // no, return

  for(int attempt = 0; attempt < 4; attempt++) {
    // "fix" by touching the block the address lives in
    AcquireSRWLockExclusive(&region->lock);
    uint8_t before = region->block[region->BlockOf(address)];
    TouchBlock(*region, region->BlockOf(address), write);
    ReleaseSRWLockExclusive(&region->lock);

    // after releasing
    // AliasWritten takes physicalLock
    // so taking physicalLock before releasing the region lock
    // can cause a deadlock
    if(write && (before & B_VIEW)) AliasesWritten(address);

    // check if the access is allowed now
    // if not, it probably wasn't ours to fix
    MEMORY_BASIC_INFORMATION mi;
    VirtualQuery(address, &mi, sizeof(mi));

    if(mi.State != MEM_COMMIT) return EXCEPTION_CONTINUE_SEARCH;
    if(mi.Protect == PAGE_READWRITE || (!write && mi.Protect == PAGE_READONLY)) return EXCEPTION_CONTINUE_EXECUTION;
  }
  return EXCEPTION_CONTINUE_SEARCH;
}
```

Four tries is plenty: each try makes the page writable again, and an upload of the same block can't come round four times while one instruction waits.

### 4. "The shader's container is gone"

Two pipelines first drawn later in the run failed to translate: the bytes their shader pointers led to weren't containers any more. The title frees its containers once its pipelines are made; lab 03 copies them.

---

## Part 2: Seeing a frame

The window doesn't help much here: a screen capture of a window that isn't in front gets whatever is. Save the frame from Wolfhound instead. `WOLFHOUND_FRAME_DUMP` names a `.bmp`, and the frame presented at `WOLFHOUND_FRAME_AT` (default 600) is read back and written there:

```cpp
// WOLFHOUND_FRAME_DUMP=<file.bmp>: the frame shown at WOLFHOUND_FRAME_AT
// (default 600) is saved there, for looking at without the window.
static void DumpFrame(ID3D12Resource *texture) {
  static uint64_t shown;
  static const uint64_t at = [] {
    char v[32];
    size_t n = 0;
    return !getenv_s(&n, v, "WOLFHOUND_FRAME_AT") && n ? strtoull(v, nullptr, 10) : 600ull;
  }();
  if(++shown != at) return;
  if(frameSource) texture = frameSource;
  char path[MAX_PATH];
  size_t n = 0;
  if(getenv_s(&n, path, "WOLFHOUND_FRAME_DUMP") || !n) return;
  D3D12_RESOURCE_DESC d = texture->GetDesc();
  D3D12_PLACED_SUBRESOURCE_FOOTPRINT f;
  UINT64 total = 0;
  HostDevice()->GetCopyableFootprints(&d, 0, 1, 0, &f, nullptr, nullptr, &total);
  D3D12_HEAP_PROPERTIES heap = {D3D12_HEAP_TYPE_READBACK};
  D3D12_RESOURCE_DESC b = {D3D12_RESOURCE_DIMENSION_BUFFER, 0, total, 1, 1, 1, DXGI_FORMAT_UNKNOWN, {1, 0},
                           D3D12_TEXTURE_LAYOUT_ROW_MAJOR, D3D12_RESOURCE_FLAG_NONE};
  ID3D12Resource *readback = nullptr;
  if(FAILED(HostDevice()->CreateCommittedResource(&heap, D3D12_HEAP_FLAG_NONE, &b, D3D12_RESOURCE_STATE_COPY_DEST,
                                                  nullptr, IID_PPV_ARGS(&readback))))
    return;
  presentAllocator->Reset();
  presentList->Reset(presentAllocator, nullptr);
  Around(presentList, texture, D3D12_RESOURCE_STATE_COPY_SOURCE, true);
  D3D12_TEXTURE_COPY_LOCATION to = {readback, D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT, {}};
  to.PlacedFootprint = f;
  D3D12_TEXTURE_COPY_LOCATION from = {texture, D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX, {}};
  presentList->CopyTextureRegion(&to, 0, 0, 0, &from, nullptr);
  Around(presentList, texture, D3D12_RESOURCE_STATE_COPY_SOURCE, false);
  presentList->Close();
  ID3D12CommandList *lists[] = {presentList};
  Gpu::Wait(Gpu::Execute(lists, 1));
  uint8_t *bytes = nullptr;
  readback->Map(0, nullptr, (void **)&bytes);
  UINT w = UINT(d.Width), h = d.Height;
  bool bgr = ChainFormat(d.Format) == DXGI_FORMAT_B8G8R8A8_UNORM;
  std::vector<uint8_t> file(54 + size_t(w) * h * 4);
  uint32_t header[13] = {uint32_t(file.size()), 0, 54, 40, w, uint32_t(-int32_t(h)), 1 | (32 << 16), 0,
                         uint32_t(size_t(w) * h * 4), 2835, 2835, 0, 0};
  file[0] = 'B';
  file[1] = 'M';
  memcpy(file.data() + 2, header, sizeof header);
  for(UINT y = 0; y < h; y++)
    for(UINT x = 0; x < w; x++) {
      const uint8_t *p = bytes + f.Footprint.RowPitch * y + 4 * x;
      uint8_t *q = file.data() + 54 + (size_t(y) * w + x) * 4;
      q[0] = bgr ? p[0] : p[2];
      q[1] = p[1];
      q[2] = bgr ? p[2] : p[0];
      q[3] = 255;
    }
  readback->Unmap(0, nullptr);
  readback->Release();
  FILE *out = nullptr;
  if(!fopen_s(&out, path, "wb") && out) {
    fwrite(file.data(), 1, file.size(), out);
    fclose(out);
    fprintf(stderr, "[d3d12x] frame %llu saved to %s\n", (unsigned long long)at, path);
  }
}
```

called after `Present` in `ShowTexture`. Then three switches for looking at one pipeline's part:

- `WOLFHOUND_DRAWS=1` describes the first three draws of each pipeline: counts, topology, viewport, targets, textures, and its blend and rasterizer state;
- `WOLFHOUND_SKIP=<prefix>,...` skips the draws whose vertex shader's checksum starts with one of them;
- `WOLFHOUND_FRAME_SOURCE=<prefix>` makes the frame dump save the first texture that pipeline's draws read, instead of the frame.

```cpp
// WOLFHOUND_DRAWS=1: the first draws of each pipeline, described.
static void Describe(List *self, const Bound &bound, UINT count, UINT instances) {
  static const bool on = [] {
    char v[8];
    size_t n = 0;
    return !getenv_s(&n, v, "WOLFHOUND_DRAWS") && n;
  }();
  if(!on) return;
  static std::mutex lock;
  static std::map<Pipeline *, int> seen;
  std::lock_guard<std::mutex> hold(lock);
  if(seen[self->pipeline]++ >= 3) return;
  DrawState &d = *self->draw;
  fprintf(stderr, "[draw] vs %s: %u x %u, topology %d, viewport %.0f,%.0f %.0fx%.0f depth %.2f-%.2f, %zu targets",
          Hex(self->pipeline->state->vs.checksum, 4).c_str(), count, instances, d.topology, d.viewports[0].TopLeftX,
          d.viewports[0].TopLeftY, d.viewports[0].Width, d.viewports[0].Height, d.viewports[0].MinDepth,
          d.viewports[0].MaxDepth, bound.targets.size());
  for(ID3D12Resource *t : bound.targets) {
    D3D12_RESOURCE_DESC r = t->GetDesc();
    fprintf(stderr, " [%p %llux%u f%d]", (void *)t, (unsigned long long)r.Width, r.Height, r.Format);
  }
  fprintf(stderr, ", %zu textures%s%s\n", bound.textures.size(), bound.missing.empty() ? "" : ", missing ",
          bound.missing.c_str());
  // its state
  PipelineState &s = *self->pipeline->state;
  const D3D12_RENDER_TARGET_BLEND_DESC &bl = s.graphics.BlendState.RenderTarget[0];
  fprintf(stderr, "  blend %d: src %d dst %d op %d, alpha src %d dst %d op %d, mask 0x%x; cull %d fill %d conservative %d, "
                  "samples %u, depth %d\n",
          bl.BlendEnable, bl.SrcBlend, bl.DestBlend, bl.BlendOp, bl.SrcBlendAlpha, bl.DestBlendAlpha, bl.BlendOpAlpha,
          bl.RenderTargetWriteMask, s.graphics.RasterizerState.CullMode, s.graphics.RasterizerState.FillMode,
          s.graphics.RasterizerState.ConservativeRaster, s.graphics.SampleDesc.Count, s.graphics.DepthStencilState.DepthEnable);
}
```

`WOLFHOUND_SKIP` is at the start of `HostDraw` (lab 05), and `WOLFHOUND_FRAME_SOURCE` at the end of `AfterDraw`.

---

## Part 3: The line

Frame 900 is black, with one thin white line from the top-right corner to the bottom-left. Black is right: lab 03's reading says the first pass clears to black. The line isn't.

`WOLFHOUND_DRAWS` shows the frame's structure:

```
[draw] vs 1f201561: 3 x 1, topology 4, ... 1 targets [...4D0 3840x2160 f28], 0 textures
[draw] vs 57e533df: 3 x 1, topology 17, ... 1 targets [...4D0 3840x2160 f28], 0 textures
[draw] vs b8cf136b: 3 x 1, topology 17, ... 1 targets [...CC0 3840x2160 f28], 1 textures
[draw] vs b7addc4c: 30 x 1, topology 4, ... 1 targets [...D90 3840x2160 f28], 0 textures
[draw] vs 2b7b9c62: 60 x 1, topology 4, ... 1 targets [...D90 3840x2160 f28], 0 textures
[draw] vs 2b7b9c62: 3231 x 1, topology 4, ... 1 targets [...D90 3840x2160 f28], 0 textures
```

A full-screen triangle and a rectangle into one target; the user interface (30, 60 and 3,231 vertices) into another; and a full-screen rectangle (`b8cf`) that samples a texture into the presented one. So no pipeline can be looked at alone (skip everything but one, and the presented texture never gets its pass), but each can be **taken away**:

```
WOLFHOUND_SKIP=1f20           the line stays
WOLFHOUND_SKIP=57e533         the line stays, on the clear colour
WOLFHOUND_SKIP=2b7b           no line
```

The line is the interface's, drawn by `2b7b`. Its vertex shader (lab 03) places each vertex through a table: `index = COLOR1.z × 1020.04`, then `buffer_load_dwordx4 v[0:3], v0, s[0:3] idxen`: an indexed load, at `index × stride`. Its view is a **constant buffer**, and lab 05's `MakeView` gave constant buffers no stride, so every index read element 0, every vertex got the same transform row, and the interface's quads collapsed onto one line.

A constant buffer is an array of `float4`s, and its buffer descriptor's stride is 16 (the index, a byte times 4, steps through four `float4`s per entry). In `MakeView`:

```cpp
  if(v.kind == View::CBV) {
    address = v.cbv.BufferLocation;
    bytes = v.cbv.SizeInBytes;
    *stride = 16;   // a constant buffer's elements are float4s
  } else if(v.kind == View::SRV && r && r->address) {
```

---

## Part 4: Milestone 3

Frame 900, again:

**A dark blue-grey screen (32, 32, 44), and in its bottom-right corner, "ACCOUNT PICKER" beside a round Y button**, in the title's own font, crisp at 3840×2160.

That's the title's start-up screen, every pixel of it drawn by the title's own shaders: decoded with AMD's decoder, translated to HLSL, compiled by DXC, and drawn on the host GPU, through its own pipelines, views and buffers. Every draw of the screen runs on the host (the frame line's draw count is 0); the one dispatch is still skipped. The title runs as long as you let it.

**Milestone 3.**

What comes next: the dispatch and compute stages; textures filled from title memory (detiling, GPU lab 05) for the screens that sample loaded art; mesh pipelines, which most of the title's geometry uses; and the wave plan from the roadmap, for the third of the programs that read other lanes.

---

## Exercises

**6.1** The title's watchdog turned an assertion into the title's own crash. What does that say about stopping the title in a debugger at a breakpoint for a long time?

**6.2** The fault-handler race needs a write to a page view while a submission uploads the same block. Why did it take about 180 frames to show, and not the first one?

**6.3** The constant buffer's stride was wrong, and the result was a line, not garbage. Why a line?

---

## Done when

- [ ] the debug layer's errors and the runtime's assertions reach the log in Debug builds;
- [ ] `OnFault` tries again when a submission re-protects the block (memory lab 11 and the Changes chapter);
- [ ] a frame can be saved and looked at, and one pipeline's draws taken away;
- [ ] the title's start-up screen appears: milestone 3.

---

## Answers

<details>
<summary>Exercise 6.1</summary>

That the title will crash itself if its frame loop stops for long enough: a breakpoint in a frame-loop thread looks exactly like a hang. Keep breakpoints short (print and continue, or stop and quit, as the `cdb` scripts do), or expect the watchdog's crash after a long stop and don't mistake it for the bug.
</details>

<details>
<summary>Exercise 6.2</summary>

Both sides have to meet in a window of a few microseconds: a title write faulting on a page-view block, and the submission thread uploading that block and protecting it again between the handler's fix and its check. The title writes such blocks a few dozen times a second and submits a few times a frame, so the window is hit by chance, after some thousands of tries: a few seconds in.
</details>

<details>
<summary>Exercise 6.3</summary>

The shader computes the position's x from one table element and its y from another, each `POSITION.x × a + POSITION.y × b + c` with that element's values. With the stride at 0, both loads read element 0, so x and y came out equal for every vertex: every point of the interface landed on the line x = y, which in clip space runs from the bottom-left corner to the top-right.
</details>
