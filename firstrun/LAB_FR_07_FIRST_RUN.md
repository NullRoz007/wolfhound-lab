# Lab FR-07: The first-run screens

**Goal:** the title goes through its first-run screens, every one drawn as it should be. You build the tools that make a wrong pixel findable (frames at chosen moments, every draw of a frame with what it reads, the textures as the title wrote them, the records that link two shader stages), follow three hunts with them, and reach milestone 4.

**Time:** 1 day.

**You'll touch:** `src/HLE/D3D12X.cpp`, `src/HLE/Input.cpp`, `src/Gpu/Translate.cpp`, `WolfhoundTests/FirstRunTests.cpp`.

**Before you start:** labs 01–06; shader lab 06's frame dump.

---

## Part 0: The screens

Pressing A (Enter) moves through them, about one press a screen:

1. **Brightness**: a slider over a logo.
2. **UI text size**, **subtitles**, **navigation**: lists of options.
3. **Finish setup**: a page of text with button prompts inline.
4. **Legal notices**: two entries (copyright, a photosensitivity warning) with their text beside them, and "Next".
5. **Legal terms**: two checkboxes (a privacy policy, the terms of service) beside long scrolling text, and "Confirm".

"Confirm" says "Confirm setup and start the game". Past it the title starts loading the game itself, which is the next milestone's.

---

## Part 1: Tools

### Frames, several, by number

Shader lab 06's `WOLFHOUND_FRAME_DUMP` saves one frame. Going through screens you want several in one run: `WOLFHOUND_FRAME_AT` takes a list, and a `%u` in the file name takes the frame's number:

```cpp
  // WOLFHOUND_FRAME_AT may list several frames ("3000,4000"); a "%u" in the
  // file name takes the frame's number.
  static uint64_t shown;
  static const std::vector<uint64_t> frames = [] {
    char v[256];
    size_t n = 0;
    std::vector<uint64_t> out;
    if(getenv_s(&n, v, "WOLFHOUND_FRAME_AT") || !n) return std::vector<uint64_t>{600};
    for(char *p = v; *p;) {
      out.push_back(strtoull(p, &p, 10));
      while(*p == ',' || *p == ' ') p++;
    }
    return out;
  }();
  uint64_t at = ++shown;
  if(std::find(frames.begin(), frames.end(), at) == frames.end()) return;
  if(frameSource) texture = frameSource;
  char pattern[MAX_PATH], path[MAX_PATH];
  size_t n = 0;
  if(getenv_s(&n, pattern, "WOLFHOUND_FRAME_DUMP") || !n) return;
  snprintf(path, sizeof path, pattern, unsigned(at));
```

`WOLFHOUND_FRAME_SOURCE` (shader lab 06) learns one more form, `f<format>`: save the first texture a draw reads in that DXGI format instead of the frame (`f65`, the font atlas). The dump writes one-channel formats (`A8_UNORM`, `R8_UNORM`) as grey.

The frame line gets the time, so frames and presses can be lined up:

```
[frame] 6600 presented (shown) at 248.5 s; since the last line: 0 draws, 0 dispatches, 0 copies skipped; ...
[input] press 0x80 at 250.0 s
```

A run is then: set the script, the frames, the dump pattern; start; wait; stop; turn the BMPs into small PNGs and lay them out in a sheet (Pillow, a few lines). Frames every 150 at 30 frames a second is a picture every five seconds: a timeline of a run in one image.

### Every draw of a frame

`WOLFHOUND_DRAWS_AT=<frame>` prints every draw of one frame, with its targets and what it reads, each texture marked as the CPU's or the GPU's (lab 03) with its address:

```cpp
static void DescribeAt(List *self, const Bound &bound, UINT count) {
  static const uint64_t at = [] {
    char v[32];
    size_t n = 0;
    return !getenv_s(&n, v, "WOLFHOUND_DRAWS_AT") && n ? strtoull(v, nullptr, 10) : 0ull;
  }();
  if(!at || FrameNow() + 1 != at) return;
  std::string line = "[draw@] vs " + Hex(self->pipeline->state->vs.checksum, 4) + " ps " +
                     Hex(self->pipeline->state->ps.checksum, 4) + " " + std::to_string(count) + " verts ->";
  for(ID3D12Resource *t : bound.targets) {
    D3D12_RESOURCE_DESC d = t->GetDesc();
    line += " " + std::to_string(d.Width) + "x" + std::to_string(d.Height) + "/f" + std::to_string(d.Format);
  }
  line += " reads";
  for(Resource *r : bound.sources)
    line += " " + std::to_string(r->desc.Width) + "x" + std::to_string(r->desc.Height) + "/f" +
            std::to_string(r->desc.Format) + (r->gpuWritten ? "/gpu" : "/cpu") + "@" + Hex((const uint8_t *)&r->address, 6);
  fprintf(stderr, "%s\n", line.c_str());
}
```

called beside `Describe` in both draw calls. Grouped and counted, it's a frame's recipe:

```
1 x [draw@] vs 3ffc582f ps cf8b4f2b 180 verts -> 3840x2160/f28 reads 2048x2048/f65/cpu@...
1 x [draw@] vs 64939b35 ps e8cb8246 2136 verts -> 3840x2160/f28 reads 3840x2160/f65/gpu@... 2048x2048/f65/cpu@...
1 x [draw@] vs 737ca85e ps 3aca9b36 4236 verts -> 3840x2160/f28 reads 3840x2160/f65/gpu@...
```

### Textures as the title wrote them

`WOLFHOUND_TEXTURES` makes `Refresh` say what it does: each first copy and change (size, format, layout mode, address), each texture it won't copy and why (the GPU writes it; no memory; unreadable, with the page's state), and each placed view's resource. `WOLFHOUND_TEXTURE_DUMP=<folder>` writes a texture's raw bytes from title memory at each change, named by address and count: a linear texture is then an image in two lines of Python (`Image.frombytes('L', (2048, 2048), bytes)`).

### How two stages link

`WOLFHOUND_LINKS` prints, for each `v_interp` a pixel shader is translated with, the records that link it to its vertex shader: the pixel shader's input records and signature, the vertex shader's output records and signature, each element with its row and mask:

```cpp
    // WOLFHOUND_LINKS: the records that link the two stages, for each input read
    static const bool links = [] { ... getenv_s ... }();
    if(links && vertex) {
      std::string line = Format("[link] ps attr %u chan %u -> %s; inputs:", attr, chan, Semantic(*e).c_str());
      for(auto &x : p.psInputs)
        line += Format(" {u%u r%u m%x a%u d%u r2 %u p%u f%x}", x.usage, x.row, x.mask, x.attr, x.defaultValue, x.row2,
                       x.param, x.flags);
      line += "; ps sig:";
      for(auto &x : c.inputs) line += Format(" %s@r%u/m%x", Semantic(x).c_str(), x.row, x.mask);
      line += "; vs outputs:";
      for(auto &prog : vertex->programs)
        if(prog.stage == Stage::Vs)
          for(auto &vo : prog.vsOutputs) line += Format(" {u%u r%u p%u s%u f%x}", vo.usage, vo.row, vo.param, vo.slot, vo.flags);
      line += "; vs sig:";
      for(auto &x : vertex->outputs) line += Format(" %s@r%u/m%x", Semantic(x).c_str(), x.row, x.mask);
      fprintf(stderr, "%s\n", line.c_str());
    }
```

And shader lab 06's `WOLFHOUND_SHADER_DUMP=<folder>` writes each translation's HLSL, which is where a wrong value usually shows first.

---

## Part 2: Hunt one, the missing letters

With labs 01–05 the legal notices show their headings and buttons, and their body text with most of its letters gone: `R k t G` for a name, the same letters missing everywhere, the same ones showing. Lab 03's move to copying at submission doesn't change it.

**Is the glyph there?** `WOLFHOUND_TEXTURE_DUMP` at the legal screen: the atlas has `n m a s c o r e` and the rest, just the letters that don't show. So the copy is right, and the draw samples the wrong place.

**Which draw?** `WOLFHOUND_DRAWS_AT` at that frame: the body text is `64939b35`/`e8cb8246`, which reads a GPU texture (a mask for the scrolling panel) and the atlas.

**What does it sample?** `WOLFHOUND_SHADER_DUMP`, the pixel shader:

```hlsl
  if(EXEC) v6 = asuint(0.0f);
  if(EXEC) v7 = asuint(0.0f);
  ...
  { float4 r = t1.Sample(hsmp, float2(asfloat(v6), asfloat(v7))); ...
```

The atlas coordinates are constant zeros: every pixel of every glyph this draw makes samples one texel, the atlas's corner, which is empty. (The letters that do show come from other draws; exercise 7.1.) The zeros came from the interface's old rule, "a channel the vertex shader doesn't declare reads 0". The pixel shader reads `TEXCOORD0.zw`.

**What does the vertex shader write?** Its HLSL writes `out1[0..3]` (all of `TEXCOORD1`) and never `out0`. And `WOLFHOUND_LINKS`:

```
ps sig: TEXCOORD0@r0/m3 TEXCOORD1@r0/mc COLOR0@r1/mf; vs outputs: {u6 r0 p0 ...} {u6 r1 p1 ...};
vs sig: TEXCOORD0@r0/m3 TEXCOORD1@r0/mc COLOR0@r1/mf ...
```

Row 0 holds two elements, `TEXCOORD0` in .xy and `TEXCOORD1` in .zw. The vertex shader's `exp param0` writes four channels; the translation gave all four to the last element on row 0. The pixel shader's `v_interp` of attribute 0, channel 2, looked up "row 0", found the first element, and read its channel 2, which it doesn't have. Both halves were wrong in opposite directions. The fix is the Changes chapter's *The stage interface*: a channel's element is the one on its row whose mask holds it, on both sides, and channels are the hardware's.

**A wrong turn worth knowing.** Before the links log, the input record's `param` field looked like the vertex shader's parameter number, and linking through it was tried. Every colour on every screen went wrong (`COLOR0` read `TEXCOORD0`). The field means something else. A guessed meaning of a field gets checked against a log of the records before it gets trusted.

---

## Part 3: Hunt two, the icons and the video

With hunt one done the text is complete, and the checkboxes stay empty, "Next" has no arrow, and the menus have no video behind them. `WOLFHOUND_TEXTURES` says the placed textures behind them are unreadable, in memory nobody mapped. Lab 06 is that hunt: the pager's two windows, `CopyPageMappingsBatchX`, and one resource per memory.

---

## Part 4: Hunt three, presses that do nothing

A script that worked one day stops on the legal notices the next: DOWN moves to the photosensitivity warning, and the next DOWN, and the A after it, do nothing. The press log says every press reached the pad, and the frame line says the title runs at a steady 30 frames a second, so the title is receiving input and choosing to ignore it.

A timeline of the run (a frame every 150) shows why: selecting the photosensitivity warning starts a **countdown**, a spinner with a number in the corner, while "Copyright" shows a lock and "Next" is greyed. For those seconds the title ignores input. It's the warning doing its job, not a bug. And the screens don't arrive at the same second every run: loading and a Debug build's frame times move them by tens of seconds.

So a script for these screens leaves gaps, and repeats what's harmless to repeat (an extra DOWN at the bottom of a list does nothing):

```
A@120,A@140,A@160,A@180,A@200,A@220,DOWN@250,DOWN@270,DOWN@290,A@310,A@335,DOWN@350,A@365
```

Six A's through the setup screens; three DOWNs on the legal notices, at least one after the countdown; A on "Next"; A to tick the privacy policy, DOWN, A to tick the terms. A press is held 0.4 seconds (lab 02).

---

## Part 5: Milestone 4

Run the script, with frames every 500 from 5,000.

**The brightness screen**, its slider over the logo. **Text size, subtitles, navigation.** **Finish setup**, its text in the title's fonts, bold where it's bold, button prompts inline, over the menu's video. **The legal notices**, every word of them, the photosensitivity warning with its countdown, and "Next ›". **The legal terms**: two ticked checkboxes, "Confirm ›", and the terms of service in full beside them, scrolling. Every draw and dispatch runs on the host; nothing is skipped.

A user signed in without the gaming services; a gamepad from an XInput pad, a keyboard or a script; the first-run screens, all of them, drawn by the title's own shaders, with its own textures, samplers, compute, video and streamed memory.

**Milestone 4.**

What comes next: "Confirm" starts the game, which loads through DirectStorage requests with options this layer doesn't do yet; and then the game's own rendering, mesh pipelines and the programs that read other lanes.

---

## Part 6: Tests

```cpp
// First-run lab 07: the first-run screens.
TEST_CLASS(LabFr07FirstRun) {
 public:
  TEST_CLASS_INITIALIZE(Load) {
    std::string here = __FILE__;
    Assert::IsTrue(Shader::Init(here.substr(0, here.find_last_of('\\')) + "\\..\\Wolfhound\\external\\isa_specs"));
  }

  TEST_METHOD(APackedRowIsWrittenChannelByChannel) {
    // v7 = 1.0, v2 = 0, exp param0 v[4:7], exp pos0 v[4:7] done, the end
    Shader::Container c = FirstRun::Parsed({0x7e0e02f2, 0x7e040280, 0xf800020f, 0x07060504, 0xf80008cf, 0x07060504,
                                            0xbf810000});
    c.outputs = {{"TEXCOORD", 0, 0, 3, 0, 0x3}, {"TEXCOORD", 1, 0, 3, 0, 0xc}};
    c.programs[0].vsOutputs = {{6, 0, 0, 0, 0}};
    Shader::Translated t;
    bool ok = Shader::Translate(c, c.programs[0], nullptr, &t);
    Assert::IsTrue(ok, std::wstring(t.error.begin(), t.error.end()).c_str());
    for(const char *line : {"o.out0[0] = asfloat(v4);", "o.out0[1] = asfloat(v5);", "o.out1[2] = asfloat(v6);",
                            "o.out1[3] = asfloat(v7);", "float4 out0 : TEXCOORD0;", "float4 out1 : TEXCOORD1;"})
      Assert::IsTrue(t.hlsl.find(line) != std::string::npos, std::wstring(line, line + strlen(line)).c_str());
  }
};
```

`0xf800020f 0x07060504` is `exp param0 v4, v5, v6, v7` (target 32, all four channels enabled); `0xf80008cf` the same to `pos0`, done.

---

## Exercises

**7.1** The broken draw sampled one texel for every pixel, yet some letters showed, always the same ones. What does that tell you, and how would you confirm it?

**7.2** Why does a script repeat DOWN, rather than wait long enough for the countdown and press once?

**7.3** Every hunt here ended in the title's own data: a dumped texture, a dumped shader, a log of records. Why look there before reading code?

---

## Done when

- [ ] several frames can be saved in one run; the frame line has the time; presses are logged;
- [ ] one frame's draws can be listed with their textures; textures can be logged and dumped; stage links can be logged;
- [ ] the legal screens' text is complete (the Changes chapter's interface fix);
- [ ] a script goes through every first-run screen to the ticked legal terms: milestone 4;
- [ ] the `LabFr07` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 7.1</summary>

That those letters weren't drawn by the broken draw at all: a constant coordinate gives every pixel of a quad the same colour, so no letter shape can come from it. They come from another pipeline, one whose interface didn't pack two elements in a row (a different font, or glyphs kept elsewhere), and they're the same on every screen because the same text style draws them. To confirm, list the frame's draws with `WOLFHOUND_DRAWS_AT`, then take pipelines away one at a time with shader lab 06's `WOLFHOUND_SKIP`: the letters that stay belong to the others.
</details>

<details>
<summary>Exercise 7.2</summary>

Because when the countdown starts isn't known: the screen arrives at a different time each run. A single press timed for one run lands in the countdown in another. Repeated presses, spaced wider than the countdown, make sure one lands after it, and extra ones are harmless at the bottom of a list.
</details>

<details>
<summary>Exercise 7.3</summary>

Because they say what the GPU actually got, which code only says what it should get. A dumped atlas split "the copy is wrong" from "the sample is wrong" in one look; the dumped HLSL showed constant zeros where coordinates belonged; the link records showed two elements on a row. Each narrowed the search to a few lines before any code was read.
</details>
