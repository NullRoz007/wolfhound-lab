# Lab GPU-11: The shader hunt

**Goal:** follow a stop from a null pointer in the title's render loop back to its cause, three systems away, with the tools you have: the probe, the trace scripts, a debugger with hardware breakpoints, and a log line in the right place. The cause turns out to be a one-line mistake in an earlier lab (memory lab 03's page numbers), which is listed in the Changes chapter: if your Wolfhound has that fix, the title won't stop here. Read this lab anyway, and run its check: the next stop you hunt won't come with its answer attached.

**Time:** ½ day to read and check; the hunt itself took longer.

**You'll touch:** `WolfhoundTests/GpuTests.cpp`. Nothing else, unless the check fails.

**Before you start:** GPU lab 10 is done. You have DS lab 08's `wtrace.py`, and `cdb.exe` from WinDbg (it's in the WinDbg package: `...\amd64\cdb.exe`).

---

## Part 0: The stop

With lab 10's DXGI in place, the title presents its first frame, and stops on the second:

```
=========== EXCEPTION 0xc0000005, thread ... ============
  at title+0xb5a5f8
  access violation: read of 0x68
```

A read of `0x68` is a read of field `+0x68` through a null pointer. `wtrace.py dis b5a5d0 b5a600`:

```
 b5a5e0: mov      rax, qword ptr [rcx]
 ...
 b5a5f8: mov      r14, qword ptr [rax + 0x68]
```

`rcx` points at a pair of pointers, and the first is null. The hunt is: **which pointer, and why is it null?**

---

## Part 1: The debugger, configured for Wolfhound

Wolfhound raises first-chance access violations all the time: they're the memory system's traps (memory lab 06). A debugger that stops on each one is useless, so tell it not to, and to stop only on the second chance:

```
sxd -c2 ".echo ===SECOND===; r; k 12; qd" av
sxd ch
sxd eh
sxd 80000003
sxd sse
g
```

Save that as a script and run `cdb -G -cf script.txt -logo out.log Wolfhound.exe` from the build folder. `-G` skips the stop at process exit; `-logo` keeps everything in a file.

The title maps at `0x140000000` (the loader's preferred base), so `title+X` is `0x140000000 + X`. For breakpoints in the title, use **hardware** ones (`ba e1 address`): the title's code isn't mapped yet when the script runs, and a hardware breakpoint doesn't need the code to be there. There are four of them; spend them carefully.

A conditional breakpoint stops only when it matters:

```
ba e1 0x1400326ae "j (poi(@rdi+0x12328)==0) '.echo ===NULL===; k 10; qd'; 'gc'"
```

stops at `title+0x326ae` only when the field at `rdi + 0x12328` is null, prints the stack, and quits.

---

## Part 2: Up from the null

Walking back from the faulting function with breakpoints on its callers (each run takes a minute):

1. The pair is a **key** built from two fields of a graphics context: `+0x12328` and `+0x12320`. They're the context's bound **vertex** and **pixel** programs. The vertex program is null.
2. The vertex program was set when the draw started, then replaced by null inside the draw: a write breakpoint relative to the context (`ba w8 @rsi+0x12328` set from another breakpoint's command, once the context's address is known) catches the writer, a function that reads the program from an **effect**'s table of programs, indexed by pass.
3. The effect's whole program table is **zeros**. A write breakpoint on one entry shows it written once, with zero: the program creation returned null.
4. Program creation fails because the **root signature** can't be built: the title's parser of shader containers (it looks for the console's private part, `PRIV`) returns `E_NOINTERFACE`.
5. Breaking on that failure and dumping the blob: it isn't a shader container. **Every** shader the title loads fails, about 1,200 a run.

Each step is a question the previous one raised, answered by one breakpoint. Write each answer down as you go: by step 5 the stack is ten functions deep, in code with no names.

> **When a breakpoint run behaves differently.** A debugger changes timing. Twice in this hunt, a run under `cdb` stopped somewhere else first (a different thread racing the same missing data). Repeat a run a few times before trusting that "it didn't happen".

---

## Part 3: The data, not the code

The blobs are wrong. Where do shaders come from? The title's shader files are `SGD5` files inside `shaders.rpf`, each record a name, a kind, and a shader container compressed with the console's own format (it starts `e7 dc 0d 00`). The title decompresses them itself.

Search `shaders.rpf` for the bad blob's first 48 bytes: they **are** in the file, at an offset 0x20 past the start of a *different* record. So the title isn't decompressing garbage; it's reading valid file data, from the wrong place.

Is the title reading from the wrong offset? Log every `ReadFile` the title makes (memory lab 05's wrapper in `Files.cpp` is the place): the reads are right, 64 KiB at a time, in order, through one bounce buffer. And none of them goes into the bad blob's memory.

Then a write watch **on the blob's own address**, from the start of the run, catches the writer:

```
ba w4 0x580090000 ".echo ===W===; r rip; dd 0x580090000 L2; k 10; gc"
```

```
===W===
00000005`80090000  000ddce7 000003f9
```

**The title wrote the right shader there.** Marker `0x000DDCE7`, size `0x3f9`: exactly the record it wanted. And then, with no further write the debugger can see, the memory changed.

---

## Part 4: Writes the debugger can't see

A hardware write breakpoint watches an **address**. Memory can change without a write to that address in three ways: the kernel writes it (a `ReadFile` into it), or another **view** of the same memory is written, or the address is **remapped** to other memory.

The blob is at `0x580090000`, in a range the title maps its physical pages into (memory lab 03). Log every `XMemMapPhysicalPages` call that touches that address, with the page number it maps there, and then every mapping of **that page**:

```cpp
// in XMemMapPhysicalPages, for the hunt only
  if(pages) for(size_t k = 0; k < count; k++) if(pages[k] == 0x1037f0)
    fprintf(stderr, "[debug] page 0x1037f0 mapped at %p (count %zu)\n", (void *)(base + k * PAGE), count);
```

```
[debug] page 0x1037f0 mapped at 0000000E52D00000 (count 99776)
[debug] page 0x1037f0 mapped at 0000000580090000 (count 1)
[debug] page 0x1037f0 mapped at 00000005800A0000 (count 1)
[debug] page 0x1037f0 mapped at 00000005800B0000 (count 1)
...
```

**The same physical page, at sixteen consecutive 64 KiB addresses.** Sixteen different allocations share one page, and whichever wrote last wins. The shader was written, and then another allocation's data was written over it, through another address.

Why would the title map one page sixteen times? It wouldn't. It asked for sixteen different pages, and got sixteen equal numbers.

---

## Part 5: The cause

Memory lab 03 handed out page numbers one apart, on the grounds that they're opaque to the title. They aren't. On the console, a page number counts **4 KiB frames**, so a 64 KiB page's number is a multiple of 16, and the title relies on it: it keeps page numbers in a 21-bit field as `number >> 4`, and rebuilds them with `<< 4`. Numbers one apart collapse: `0x1037f0` to `0x1037ff` all come back as `0x1037f0`.

The fix is memory lab 03's, and it's in the Changes chapter: step the numbers by 16.

```cpp
    pages[i] = g_nextPage;
    g_nextPage += FRAMES;   // 16: 4 KiB frames in a 64 KiB page
```

With it, the shaders load, the root signatures build, and the title presents frame after frame. About sixty frames in, it stops again, somewhere new: the next lab.

---

## Part 6: What to take from it

- **Follow the data, not only the code.** Steps 1–5 followed code. The answer came from asking where the data came from, and whether it was right when it got there.
- **"Written correctly, then wrong" means a second writer**, and if the debugger can't see it, look for the ways memory changes without a write to its address: the kernel, another view, a remap.
- **Log at the boundary you own.** The decisive line was a log in *our* `XMemMapPhysicalPages`, filtered to one address and then one page. You can't break inside the title's mapping logic, but every one of its decisions comes through your code.
- **"Opaque" is a claim.** A value the title only passes back is opaque; a value it does arithmetic on isn't. When the console hands out numbers, check how the title stores them.

---

## Part 7: The check

Make sure your Wolfhound has the fix, and keeps it:

```cpp
// GPU lab 11: the shader hunt's check.
TEST_CLASS(LabGpu11ShaderHunt) {
 public:
  TEST_METHOD(PageNumbersCountFourKiBFrames) {
    using Allocate = BOOL(WINAPI *)(ULONG64, SIZE_T *, ULONG_PTR *);
    using Free = BOOL(WINAPI *)(SIZE_T, const ULONG_PTR *);
    auto allocate = (Allocate)HLE::HleFind("xmem.dll", "XMemAllocatePhysicalPages");
    auto free = (Free)HLE::HleFind("xmem.dll", "XMemFreePhysicalPages");
    SIZE_T count = 32;
    ULONG_PTR pages[32] = {};
    Assert::IsTrue(allocate(0, &count, pages));
    for(SIZE_T i = 0; i < count; i++) {
      Assert::AreEqual(ULONG_PTR(0), pages[i] % 16, L"a 64 KiB page is 16 frames");
      for(SIZE_T j = 0; j < i; j++)
        Assert::AreNotEqual(pages[i] >> 4, pages[j] >> 4, L"distinct after the title's >> 4");
    }
    free(count, pages);
  }
};
```

---

## Exercises

**11.1** In Part 3, the bad blob's bytes were found in the file 0x20 past the start of a different record. With the cause known, why that record, and why at that offset?

**11.2** Why did a write breakpoint on the blob catch the title's correct write, but not the write that overwrote it?

**11.3** Before the fix, why did the title get as far as presenting its first frame?

---

## Done when

- [ ] you can configure `cdb` to ignore the memory system's first-chance faults, and set conditional hardware breakpoints in the title;
- [ ] your page numbers step by 16, and `PageNumbersCountFourKiBFrames` passes;
- [ ] the title presents frames past the second, and stops about sixty frames in;
- [ ] all `LabGpu11` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 11.1</summary>

No particular reason. The page held whatever the last of the sixteen allocations sharing it wrote there; that it was `SGD5` data says one of them held part of the shader file (the title keeps file data in memory of its own while it parses). The offset is only where that allocation's data fell inside the shared page. It says nothing about the file, which is why reading it as a wrong file offset was a dead end.
</details>

<details>
<summary>Exercise 11.2</summary>

A hardware breakpoint watches a virtual address on each thread. The title's correct write went through `0x580090000`. The overwrite went through another address mapped to the same physical page (`0x5800A0000`, say), which the breakpoint doesn't watch. Same memory, different address.
</details>

<details>
<summary>Exercise 11.3</summary>

Not every shader comes from shared pages. The title has shaders compiled into its executable too (the hunt met one, a container right in the image), and the image is never remapped. Whatever the first frame drew used programs that were built successfully; the second frame was the first to need a program from a failed effect. Which draws use which programs is the title's business; the evidence is only that frame 1 got through and frame 2 didn't.
</details>
