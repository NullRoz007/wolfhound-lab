# Building a console compatibility layer from scratch

Dec 1, 2026 · @ben

## Overview

A compatibility layer runs a console title's own x86-64 code directly on a PC's CPU. It replaces only what the console's platform provides: the OS APIs, the graphics API and the GPU's shader code. An emulator interprets or recompiles the CPU. A compatibility layer does not, because an Xbox Series and a PC share the instruction set (Zen 2, x86-64) and a Windows-like ABI.

That leaves four jobs, and each is a crate in VIctory:

| Piece | Job | VIctory crate |
| --- | --- | --- |
| Loader | Map the console PE image into our process, bind its imports, start it | `victory-loader` (+ `victory-pe`) |
| HLE runtime | Reimplement console-only APIs (memory, threads, files, XGame\*, XUser, XAsync) | `victory-hle` |
| GPU layer | Map D3D12.X objects and command lists onto host D3D12 | `victory-gpu` |
| Shader recompiler | Turn RDNA2 (GFX10) machine code into DXIL when a pipeline is created | `victory-shader` |

The hard part is not any single piece. It is that console code assumes **one memory shared by CPU and GPU**, and a PC has two (Step 5 and the alternatives section).

This guide builds a barebones layer in the same shape. Each step ends with a milestone you can check, so the layer comes up one stage at a time: process starts, title reaches its main loop, first clear colour on screen, first textured draw.

Code examples are **minimal C++** (Windows SDK, D3D12, `d3dx12.h`) and favour **speed over safety**. They skip error checks, validation and locking wherever a mistake would only crash. Add those back where a bug would corrupt quietly. VIctory itself is Rust, but the calls are the same Win32 and D3D12 ones.

One rule runs through it all: **nothing from the game goes in your repository**. That covers bytes, strings, shader dumps, logs and screenshots. Test with synthetic programs you write by hand, and keep captures in a scratch folder outside the repository.

## Step 1: the loader

The loader puts the title's executable into our process exactly as Windows would, with every import pointing at something we choose. Milestone: the title's entry point runs and the first call it makes into an unknown API stops with that API's name.

Why not just call `LoadLibrary`? The console executable is a PE32+ file, but it imports DLLs a PC lacks (`xgameruntime.dll`, `xmem.dll`, `d3d12_xs.dll`). Windows' loader fails on the first one. So you write a small loader of your own.

1. **Parse the PE.** Read the DOS and NT headers, the section table, and the data directories: imports, base relocations, TLS, exceptions (`.pdata`) and the load config. Keep this read-only and pure (VIctory's `victory-pe`), so it can be unit-tested on PE files you build yourself.
2. **Reserve and map.** `VirtualAlloc` `SizeOfImage` at the preferred `ImageBase` (console titles usually expect it), then copy each section to its RVA. If the base is taken, apply the base relocations. Set each section's protection from its characteristics only after binding.
3. **Bind imports.** For each `dll!function`, resolve it in a fixed order, as `docs/architecture.md` describes:
   1. your implementation, which always wins;
   2. the host's own function, if a policy allows that DLL (much of `kernel32` and the C runtime pass straight through);
   3. an export of a DLL the title ships beside itself, mapped the same way;
   4. a **generated stub** that logs the import's name when called and then traps or returns 0.
4. **Register exception data.** Call `RtlAddFunctionTable` with the image's `.pdata`. Without it, C++ exceptions and stack unwinding in title code crash the process.
5. **Set up TLS.** The title reads its static TLS through `gs:[0x58]` at slot 0, the exe's slot. If you load it as a DLL it gets another slot, so either patch those loads (`victory-loader::tls`) or host it as the process's exe. Run its TLS callbacks.
6. **Start it.** Create the title's main thread at the entry point, with the stack size from the PE header.

The stub generator in step 3 is the most useful tool you will build. Run the title, find the first stub it hits, implement that API, and repeat. A **census** mode lists every import and which of the four routes serves it, without running anything (`victory census --missing`). It turns "what's left" into a number.

Also install a crash reporter early. A vectored exception handler should name faults as `module+rva` and unwind the faulting thread. You will read hundreds of these reports.

Steps 1–4 and 6 in about 50 lines. Relocations are DIR64 only and there are no bounds checks:

```cpp
#include <windows.h>
#include <cstdint>
#include <cstring>

using Resolver = void* (*)(const char* dll, const char* fn);

uint8_t* map_image(const uint8_t* file, Resolver resolve) {
    auto nt = (IMAGE_NT_HEADERS64*)(file + ((IMAGE_DOS_HEADER*)file)->e_lfanew);
    auto& oh = nt->OptionalHeader;
    auto base = (uint8_t*)VirtualAlloc((void*)oh.ImageBase, oh.SizeOfImage,
                                       MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE);
    if (!base) base = (uint8_t*)VirtualAlloc(nullptr, oh.SizeOfImage,
                                       MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE);
    memcpy(base, file, oh.SizeOfHeaders);
    auto s = IMAGE_FIRST_SECTION(nt);
    for (int i = 0; i < nt->FileHeader.NumberOfSections; ++i, ++s)
        memcpy(base + s->VirtualAddress, file + s->PointerToRawData, s->SizeOfRawData);

    // Relocate when the preferred base was taken.
    int64_t delta = (int64_t)base - (int64_t)oh.ImageBase;
    auto& rd = oh.DataDirectory[IMAGE_DIRECTORY_ENTRY_BASERELOC];
    for (auto b = (IMAGE_BASE_RELOCATION*)(base + rd.VirtualAddress);
         delta && rd.Size && b->SizeOfBlock;
         b = (IMAGE_BASE_RELOCATION*)((uint8_t*)b + b->SizeOfBlock)) {
        auto e = (uint16_t*)(b + 1);
        for (DWORD n = (b->SizeOfBlock - sizeof(*b)) / 2; n--; ++e)
            if ((*e >> 12) == IMAGE_REL_BASED_DIR64)
                *(int64_t*)(base + b->VirtualAddress + (*e & 0xfff)) += delta;
    }

    // Bind every import through our resolver.
    auto& id = oh.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    for (auto d = (IMAGE_IMPORT_DESCRIPTOR*)(base + id.VirtualAddress); d->Name; ++d) {
        auto iat = (IMAGE_THUNK_DATA64*)(base + d->FirstThunk);
        auto ilt = (IMAGE_THUNK_DATA64*)(base + (d->OriginalFirstThunk ? d->OriginalFirstThunk : d->FirstThunk));
        for (; ilt->u1.AddressOfData; ++iat, ++ilt) {
            const char* fn = IMAGE_SNAP_BY_ORDINAL64(ilt->u1.Ordinal) ? nullptr
                : ((IMAGE_IMPORT_BY_NAME*)(base + ilt->u1.AddressOfData))->Name;
            iat->u1.Function = (ULONGLONG)resolve((const char*)(base + d->Name), fn);
        }
    }

    // Unwind data: without it a C++ throw in title code ends the process.
    auto& ex = oh.DataDirectory[IMAGE_DIRECTORY_ENTRY_EXCEPTION];
    RtlAddFunctionTable((PRUNTIME_FUNCTION)(base + ex.VirtualAddress),
                        ex.Size / sizeof(RUNTIME_FUNCTION), (DWORD64)base);
    return base;
}

// Start: the exe's entry point on a thread with the stack it asks for.
void start(uint8_t* base) {
    auto& oh = ((IMAGE_NT_HEADERS64*)(base + ((IMAGE_DOS_HEADER*)base)->e_lfanew))->OptionalHeader;
    CreateThread(nullptr, oh.SizeOfStackReserve,
                 (LPTHREAD_START_ROUTINE)(base + oh.AddressOfEntryPoint), nullptr, 0, nullptr);
}
```

The stub generator writes 22 bytes of x64 per import: `mov rcx, name; mov rax, missing; jmp rax`. Every unknown call then prints its own name and returns 0:

```cpp
#include <cstdio>
#include <string>

extern "C" uint64_t missing(const char* name) {
    fprintf(stderr, "unimplemented: %s\n", name);
    return 0;
}

void* make_stub(const char* dll, const char* fn) {
    static auto pool = (uint8_t*)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_COMMIT,
                                              PAGE_EXECUTE_READWRITE);
    static size_t used;
    auto name = _strdup((std::string(dll) + "!" + (fn ? fn : "#ordinal")).c_str());
    void* target = (void*)&missing;
    uint8_t* p = pool + used; used += 32;
    p[0] = 0x48; p[1] = 0xB9; memcpy(p + 2, &name, 8);     // mov rcx, imm64
    p[10] = 0x48; p[11] = 0xB8; memcpy(p + 12, &target, 8); // mov rax, imm64
    p[20] = 0xFF; p[21] = 0xE0;                             // jmp rax
    return p;
}
```

## Step 2: the HLE runtime

High-level emulation (HLE) means implementing each console API's documented behaviour on the host, not emulating the hardware under it. Milestone: the title gets past its startup checks and reaches its main loop, still with no picture.

Work in the order the stubs fire. A typical first ten, roughly in the order a title needs them:

| Area | What to implement first | Watch out for |
| --- | --- | --- |
| Memory (`xmem`) | Allocations with the console's alignment, 2 MiB pages, 40-bit GPU-visible addresses | GPU addresses are CPU addresses, so shaders will later read this memory at these exact numbers |
| Threads and sync | Affinity masks, priorities, console thread names | A 7-core console mask mapped onto your core count |
| Runtime discovery | `QueryApiImpl` handing out runtime objects by provider and interface id | Return a clean "not available" for online areas, as an offline console would |
| XAsync | The async block, completion callbacks, task queues | Many APIs complete through it; get its threading right once |
| XUser / XGameSave | One signed-in local user; saves as files under a data folder | Exact HRESULTs: titles branch on them |
| Files | Rewrite the console's drive paths to host folders in every path-taking import (kernel32 and the CRT) | Titles build paths on drive letters the PC lacks |
| XPackage / XStore | An installed, owned, fully downloaded package | — |
| GameInput | Map a pad or the keyboard to the console's input reports | Add a scripted-key mode for repeatable test runs |
| Audio | Accept and drop buffers at first, then a real backend | Titles often block on audio callbacks |
| DirectStorage | File reads into title memory, with decompression on worker threads | Its worker count becomes a CPU cost later |

Three habits save weeks:

- **Refuse by name.** When something is not handled, log exactly what (`"XUserGetGamertag with a modern gamertag size"`) and return an error. Never silently return success with zeroed buffers. Silent zeros turn into crashes ten minutes later, far from the cause.
- **Match HRESULTs and buffer semantics exactly**, from the public documentation. Titles test `E_GAMEUSER_*` and size-query patterns precisely.
- **Test without the game.** Build a stand-in "title" of your own (VIctory's `tests/fixtures/hle-probe`) that imports the APIs and checks their answers. Unit tests then run in CI with no game data.

The resolver from Step 1: our table first, then allowed host DLLs, then a stub:

```cpp
#include <unordered_map>

// Two real GDK signatures, answered as a retail console with one user would.
HRESULT XGameGetXboxTitleId_hle(uint32_t* id) { *id = 0x12345678; return S_OK; }
HRESULT XUserGetMaxUsers_hle(uint32_t* n)      { *n = 1;          return S_OK; }

static const std::unordered_map<std::string, void*> hle = {
    {"XGameGetXboxTitleId", (void*)&XGameGetXboxTitleId_hle},
    {"XUserGetMaxUsers",    (void*)&XUserGetMaxUsers_hle},
};

void* resolve(const char* dll, const char* fn) {
    if (fn) {
        if (auto it = hle.find(fn); it != hle.end()) return it->second;   // 1. ours
        if (_stricmp(dll, "kernel32.dll") == 0)                          // 2. host, by policy
            if (auto p = GetProcAddress(GetModuleHandleA(dll), fn)) return p;
    }
    return make_stub(dll, fn);                                          // 4. named stub
}
```

Title GPU memory must sit below 2^40, because the console's GPU addresses have 40 bits. Reserve it with write watch now. Step 5 relies on it:

```cpp
#include <atomic>

void* alloc_gpu_visible(size_t size) {
    static std::atomic<uintptr_t> next = 4ull << 30;               // 4 GiB .. 1 TiB
    size = (size + 0xFFFF) & ~0xFFFFull;
    for (;;)
        if (void* p = VirtualAlloc((void*)next.fetch_add(size), size,
                                   MEM_RESERVE | MEM_COMMIT | MEM_WRITE_WATCH, PAGE_READWRITE))
            return p;
}
```

## Step 3: the GPU layer

D3D12.X, the console's API, is close to desktop D3D12, so most objects map one to one. What differs is how commands are recorded and where memory lives. Milestone: the title's first clear colour and present show in a host window.

**Objects.** Give each console object your own struct behind the console's vtable layout: device, queue, allocator, command list, heap, resource, fence, root signature, pipeline, query heap, descriptor heap. Each struct holds the host D3D12 object it stands for, or creates it lazily. Get the vtable order exactly right, because the title calls methods by slot.

**Command recording.** The title records commands with code inlined into it, not only by calling methods. It writes PM4-style packets into the list's buffer while a put pointer is below a limit, and calls the method only past that limit. Set every list's limit to zero. Then every command arrives as a method call that you translate to the host list. This is the single most important trick in the layer, and it is why VIctory never parses packets.

**Descriptors.** Console descriptors are raw 32-byte records the title writes straight into heap memory, often without calling `CreateShaderResourceView`. So host descriptor heaps must be rebuilt from those records. Decode each record into a view description, create the host view, and do it only for slots draws actually use. In VIctory, leaving records to the draws took a frame from 280 ms to about 124.

**Resources.** Every title resource lives at a title address (unified memory). A buffer gets a host buffer of the same size, and the same offset means the same byte. A texture lives in title memory in the console's tiled layout, so you detile it (`victory-formats`) into a staging buffer and copy that into a host texture. Step 5 covers when to copy.

**Queues and fences.** In the barebones version, submit each list and wait for it. Fence signals then complete at once, and correctness is easy. Overlap of CPU and GPU comes later.

**Presentation.** Hook the console's frame-pacing and present calls to a DXGI swap chain on a window. Scale the console's fixed output resolution to the window.

Keep a debug toolkit from day one: the D3D12 debug layer, GPU-based validation, DRED for device removals, a frame-capture switch, and a switch to run on WARP, the software adapter. A wrong root parameter on real hardware often shows up as a TDR, not as an error message.

A console command list as a stand-in object. The field names and slot order here are illustrative; take the real layout from the console headers' inline code:

```cpp
#include <d3d12.h>

struct XList {
    void** vtable;                     // the console's method order, slot for slot
    uint32_t* put;                     // the title writes packets here while put < limit
    uint32_t* limit;                   // kept == put: every command becomes a call
    ID3D12GraphicsCommandList* host;
};

void prepare_draw(XList*);             // root arguments, descriptors, Step 5's refresh

void __stdcall XList_DrawIndexedInstanced(XList* l, UINT count, UINT instances,
                                          UINT first, INT base, UINT firstInstance) {
    prepare_draw(l);
    l->host->DrawIndexedInstanced(count, instances, first, base, firstInstance);
}
```

The barebones queue submits and waits, so every console fence is already signalled when the title looks:

```cpp
void submit_and_wait(ID3D12Device* dev, ID3D12CommandQueue* q, ID3D12GraphicsCommandList* l) {
    static ID3D12Fence* fence; static UINT64 value; static HANDLE ev = CreateEventW(nullptr, 0, 0, nullptr);
    if (!fence) dev->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&fence));
    l->Close();
    ID3D12CommandList* lists[] = {l};
    q->ExecuteCommandLists(1, lists);
    q->Signal(fence, ++value);
    fence->SetEventOnCompletion(value, ev);
    WaitForSingleObject(ev, INFINITE);
}
```

Descriptors, made on first use from the title's raw record. `decode_srv` is your table of the console's descriptor bits:

```cpp
void sync_slot(ID3D12Device* dev, const uint8_t* record, D3D12_CPU_DESCRIPTOR_HANDLE dst,
               uint64_t& lastHash) {
    uint64_t h = *(const uint64_t*)record ^ *(const uint64_t*)(record + 8) * 31
               ^ *(const uint64_t*)(record + 16) * 131 ^ *(const uint64_t*)(record + 24) * 1031;
    if (h == lastHash) return;                         // unchanged: skip the create
    lastHash = h;
    ID3D12Resource* res; D3D12_SHADER_RESOURCE_VIEW_DESC desc;
    decode_srv(record, &res, &desc);
    dev->CreateShaderResourceView(res, &desc, dst);
}
```

## Step 4: the shader recompiler

Console shaders arrive as finished RDNA2 (GFX10) machine code inside the pipeline description, so they must be recompiled to DXIL when the title creates a pipeline. Milestone: a first textured draw, checked against the same synthetic shader run on WARP.

The pipeline, as `victory-shader` builds it:

1. **Decode.** Parse the container and decode GFX10 instructions: SOP\*/VOP\*/SMEM/MUBUF/MIMG/DS/EXP encodings. Use AMD's public RDNA2 ISA manual. Every encoding you do not handle yet is a named refusal, not a crash.
2. **Build SSA.** One IR instruction per machine instruction. Scalar registers (SGPRs) are uniform values and vector registers (VGPRs) are per lane.
3. **Remove EXEC.** GFX10 masks lanes with the EXEC register, and DXIL has structured control flow per lane. Turn lane masks into per-lane booleans and wave-wide mask tests into per-lane branches. Keep a guard only where a lane can arrive with its EXEC bit clear. This is the hardest pass and deserves the most tests.
4. **Trace resources.** Console shaders load descriptors from memory with scalar loads. Trace each one back to the root parameter it came from (table, heap, root descriptor or constant) so it becomes a DXIL resource handle. Descriptors a waterfall loop reads with `v_readfirstlane_b32` become a non-uniform heap index.
5. **Lower to DXIL.** Emit LLVM bitcode in DXIL's dialect, wrap it in a container, then validate and sign it with `dxil.dll`. Use wave intrinsics for cross-lane operations (`WaveReadLaneFirst`, `WaveActiveBallot`). Use raw buffer access where the shader reads by address.
6. **Cache.** Key translations by the hash of the input bytes plus a translator version, and keep them in a cache folder outside the repository. Bump the version whenever output changes, as the mouth fix did (`TRANSLATOR_VERSION 4`).

Build a **census** early: `victory translate <dir> --validate` runs every shader it finds and counts what is refused and why. Then pick work by count. Test each lowering with a hand-assembled synthetic program of the same shape (`emit/valu_tests.rs`), run on the GPU and on WARP, never with the title's instruction words.

Later, you will also need a place for state the console reads that DXIL cannot see. VIctory binds extra root SRVs for that, such as a table of view strides and integer kinds (`SLOT_STRIDES`). Plan root-signature room for it from the start.

**Fastest way to a first draw:** emit HLSL text and compile it with DXC, instead of writing DXIL bitcode yourself. Compiles are slower, from milliseconds to hundreds of milliseconds per shader, but the cache hides that after the first run. Move to direct DXIL emission, as VIctory does, once the census is high.

Two GFX10 VOP2 instructions lowered to HLSL. Registers are untyped bits, so they live as `uint`. This version ignores EXEC, so it is only right while every lane is active:

```cpp
#include <string>
#include <format>

// VOP2: [31]=0  [30:25] op  [24:17] vdst  [16:9] vsrc1  [8:0] src0
std::string operand(uint32_t s) {
    if (s >= 256) return std::format("v[{}]", s - 256);  // VGPR
    if (s < 106)  return std::format("s[{}]", s);        // SGPR
    throw std::runtime_error(std::format("VOP2 source {}", s));  // refuse by name
}

void vop2(uint32_t w, std::string& hlsl) {
    uint32_t op = (w >> 25) & 63, d = (w >> 17) & 255, b = (w >> 9) & 255, a = w & 511;
    switch (op) {
    case 3: hlsl += std::format("v[{}] = asuint(asfloat({}) + asfloat(v[{}]));\n", d, operand(a), b); break; // v_add_f32
    case 8: hlsl += std::format("v[{}] = asuint(asfloat({}) * asfloat(v[{}]));\n", d, operand(a), b); break; // v_mul_f32
    default: throw std::runtime_error(std::format("VOP2 opcode {}", op));
    }
}
```

Compile at pipeline creation, keyed by a hash of the console bytes:

```cpp
#include <dxcapi.h>

IDxcBlob* compile(const std::string& hlsl, const wchar_t* profile /* L"ps_6_6" */) {
    static IDxcCompiler3* dxc;
    if (!dxc) DxcCreateInstance(CLSID_DxcCompiler, IID_PPV_ARGS(&dxc));
    DxcBuffer src{hlsl.data(), hlsl.size(), DXC_CP_UTF8};
    const wchar_t* args[] = {L"-T", profile, L"-E", L"main", L"-O3", L"-HV", L"2021"};
    IDxcResult* r; IDxcBlob* obj;
    dxc->Compile(&src, args, _countof(args), nullptr, IID_PPV_ARGS(&r));
    r->GetOutput(DXC_OUT_OBJECT, IID_PPV_ARGS(&obj), nullptr);
    return obj;   // write it to cache_dir/<hash>.dxil; next run, load and skip all of this
}
```

## Step 5: one memory on a PC that has two

On the console, CPU and GPU read and write the same GDDR6 at the same addresses. A pointer the CPU writes into a constant buffer is the GPU's pointer too. On a PC the GPU mostly reads its own VRAM, across a PCIe bus from system RAM. So everything one side writes and the other reads must be **noticed, moved, and ordered**. Milestone: draws that use title-written vertex and constant data render correctly frame after frame.

The barebones scheme, which is what VIctory does today:

1. **Host copies.** Each title buffer a draw uses gets a persistent host buffer of the same size on first use (`shadow.rs`). A title address inside the buffer is the same offset in its copy.
2. **Noticing CPU writes.** Reserve the title's GPU memory with `MEM_WRITE_WATCH`, so the kernel keeps a dirty bit per 4 KiB page. `GetWriteWatch` with reset lists and clears the pages written since the last look (`watch.rs`). Physical-page views cannot be write-watched. There, leave each 64 KiB block read-only after a copy, and let a vectored handler note the first write and give write access back.
3. **Refreshing before a submission.** Before a list runs, copy the dirty pages of every range it reads (vertex, index and constant data, buffer views) into the host copies. Detile changed textures into staging and copy them over (`texture.rs`).
4. **Noticing GPU writes.** After the submission, ranges shaders may have written must come back to title memory, because the title's CPU may read them (an ocean height map that physics samples, for example). Compare what the card holds with what it held before, and store only the dwords that changed (`land.rs`).
5. **Ordering.** Wait for the submission before the title's next CPU access could see stale data. The simplest correct version waits for every submission.

Point 2 and 3 together: ask the kernel which pages the title wrote, and copy just those into the host copy (mapped, CPU-visible):

```cpp
void refresh(uint8_t* title, size_t size, uint8_t* hostCopy) {
    static void* pages[1 << 16];
    ULONG_PTR n = _countof(pages); ULONG page;
    GetWriteWatch(WRITE_WATCH_FLAG_RESET, title, size, pages, &n, &page);  // lists and clears
    for (ULONG_PTR i = 0; i < n; ++i)
        memcpy(hostCopy + ((uint8_t*)pages[i] - title), pages[i], page);
}
```

Point 4: put back only the dwords the GPU changed. The title may have written the same page meanwhile, and its writes must survive:

```cpp
void land(uint32_t* title, const uint32_t* now, const uint32_t* before, size_t dwords) {
    for (size_t i = 0; i < dwords; ++i)
        if (now[i] != before[i]) title[i] = now[i];
}
```

This works, and it is where the frame time goes. On the RX 7900 XTX, the thread preparing submissions took 48 ms of a 55 ms frame. Most of that was refreshes, write-watch queries and descriptor records. Landing shader writes moved about 98 MB a frame before it was narrowed. On the RTX 3060 today, submission preparation is still about 50 ms a frame, with refreshes 14, write watch 8, guard lock waits 5–7 and protection changes 5–6.

Every large cost is one of four kinds: **noticing** title writes, **noticing** shader writes, **moving** bytes, and **waiting** for a safe order. The alternatives section is organised the same way.

## Testing and debugging

A layer like this is only as good as its ability to say exactly what went wrong. Build these tools alongside the features, not after.

| Need | Tool | VIctory switch |
| --- | --- | --- |
| What's missing | Import census, shader census | `victory census --missing`, `victory translate --validate` |
| Unit tests with no game | Stand-in title; hand-assembled shaders run on GPU and WARP | `hle-probe`, `emit/*_tests.rs` |
| Device removed | DRED, debug layer, GPU-based validation | `VICTORY_D3D12_DRED`, `_DEBUG`, `_GBV` |
| Wrong or missing draw | Frame capture, render-target dumps, skip one pipeline to bisect | `VICTORY_CAPTURE`, `VICTORY_SKIP_PIPELINES` |
| Hang | Every thread's stack at set times | `VICTORY_STACKS=20,60` |
| Repeatable runs | Scripted input at fixed seconds | `VICTORY_KEYS=30:Enter` (diagnostics build only) |
| Where CPU time goes | Sampling profiler, Chrome-trace timeline of the submission chain, per-lane timers | `VICTORY_PROFILE`, `VICTORY_TIMELINE` |
| Safe first runs | The software adapter, so a bad command can't reset the display driver | `VICTORY_D3D12_WARP=1` |

The first tool to write is a crash reporter that names faults as `module+rva`:

```cpp
#include <psapi.h>

LONG CALLBACK report(EXCEPTION_POINTERS* e) {
    if (e->ExceptionRecord->ExceptionCode < 0xC0000000) return EXCEPTION_CONTINUE_SEARCH;
    auto pc = (uintptr_t)e->ExceptionRecord->ExceptionAddress;
    HMODULE m = nullptr; char name[MAX_PATH] = "?";
    GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                       (LPCSTR)pc, &m);
    if (m) GetModuleBaseNameA(GetCurrentProcess(), m, name, sizeof name);
    fprintf(stderr, "%08lx at %s+0x%llx\n", e->ExceptionRecord->ExceptionCode, name,
            (unsigned long long)(pc - (uintptr_t)m));
    return EXCEPTION_CONTINUE_SEARCH;   // the guard handlers in Step 5 run first; this one last
}
// AddVectoredExceptionHandler(0, report);
```

The title's image was mapped by hand, not by `LoadLibrary`, so `GetModuleHandleEx` won't find it. Check the title's base and `SizeOfImage` first.

Ground rules that keep the project healthy:

- Every switch is read in one place, with a comment saying what it does and why it exists.
- Compare performance only between equal-length runs from the same exe, back to back. Scenes vary, so treat differences under about 5% as nothing.
- A pre-commit hook enforces the asset policy. Never bypass it.
- Picture-affecting changes get a screenshot check by a human before they are kept.

## Alternatives to copying everything across the bus

The fastest copy is the one you never make. Today most of the cost is not raw PCIe bandwidth. It is the CPU noticing, copying and comparing bytes on the submission's critical path. So the biggest wins come from removing work from that path, and only then from moving bytes faster.

Scale, approximate: the RTX 3060's VRAM runs at 360 GB/s. PCIe 4.0 x16 gives about 25 GB/s of usable bandwidth, and PCIe 3.0 about 12. A single CPU core's `memcpy` runs at 10–20 GB/s. Anything the GPU reads many times a frame belongs in VRAM. Anything read once a frame can stay in RAM and be read across the bus.

Ranked by expected speed gain:

| # | Option | Cost it removes | Gain | Risk | Changes placement? |
| --- | --- | --- | --- | --- | --- |
| 1 | Title memory as a GPU heap (zero-copy for buffers) | Noticing, moving, landing of buffers | Largest | High: GPU reads cross the bus every time | Yes |
| 2 | Copy back only what the CPU reads (lazy landing) | Most of landing | Large | Medium: fault cost if guessed wrong | No |
| 3 | Copy engine moves the bytes (DMA, not `memcpy`) | CPU copy time; overlaps graphics | Large | Low | No |
| 4 | ReBAR: CPU writes straight into VRAM | The second hop (RAM copy then GPU read) | Medium | Low: never read it back on the CPU | Host copies only |
| 5 | Refresh ahead, off the critical path | Refresh latency at submit | Medium | Low: some pages copied twice | No |
| 6 | Know fresh data from the title's allocators | Write-watch queries for upload memory | Medium | Low | No |
| 7 | Hash instead of guard pages | Protection changes, faults, guard lock waits | Medium | Medium: costs scale with watched size | No |
| 8 | Detile on the GPU, changed pages only | CPU detiling, whole-texture re-uploads | Medium | Low | No |
| 9 | Per-submission fences, wait only on conflict | Waiting | Medium | Medium | No |
| 10 | Unified-memory hardware (APU/iGPU) | All of it | Total, on that hardware | — | Yes |

### 1. Title memory as a GPU heap

Make the title's GPU memory a committed section and open it as a D3D12 heap. Shaders then read the title's own bytes. No host copy, no write watch, no landing: the console's model, exactly. NVictory already has the probe and the rules (`inplace.rs`):

- the section must be `SEC_COMMIT` (xmem uses `SEC_RESERVE` today);
- buffers need `ALLOW_CROSS_ADAPTER`;
- textures must be row-major with one mip, so tiled textures still need copies;
- tile mappings into such a heap remove the device.

The catch is that every GPU read crosses the bus. Use it for data the CPU writes and the GPU reads about once a frame: constants, dynamic vertices, upload memory. Keep VRAM copies for big static buffers.

```cpp
HANDLE sec = CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE | SEC_COMMIT,
                                (DWORD)(size >> 32), (DWORD)size, nullptr);
auto title = (uint8_t*)MapViewOfFileEx(sec, FILE_MAP_ALL_ACCESS, 0, 0, size, wantAddr);

ID3D12Device3* dev3; dev->QueryInterface(IID_PPV_ARGS(&dev3));
ID3D12Heap* heap;    dev3->OpenExistingHeapFromFileMapping(sec, IID_PPV_ARGS(&heap));
auto desc = CD3DX12_RESOURCE_DESC::Buffer(size, D3D12_RESOURCE_FLAG_ALLOW_CROSS_ADAPTER |
                                                D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
ID3D12Resource* buf;
dev->CreatePlacedResource(heap, 0, &desc, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&buf));
// title address a  ->  GPU address buf->GetGPUVirtualAddress() + (a - (uintptr_t)title)
```

Placement changes caused corruption in NVictory before, so roll this out one buffer class at a time, with a switch, starting with upload memory.

### 2. Copy back only what the CPU reads

Most of what shaders write (render targets, scratch, culling output) the CPU never reads. Instead of landing every shader write after every submission, leave the pages on the card and protect them. Land a page only when the title's CPU touches it. While a page is protected the title cannot write it, so a whole-page copy replaces the dword compare.

```cpp
// At submit: pages this list may write become no-access until landed.
void defer(uint8_t* p, size_t n) { DWORD o; VirtualProtect(p, n, PAGE_NOACCESS, &o); mark_pending(p, n); }

LONG CALLBACK land_on_touch(EXCEPTION_POINTERS* e) {
    auto a = (uint8_t*)(e->ExceptionRecord->ExceptionInformation[1] & ~0xFFFull);
    if (e->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION || !pending(a))
        return EXCEPTION_CONTINUE_SEARCH;
    wait_for_writer(a);                              // fence of the submission that wrote it
    DWORD o; VirtualProtect(a, 4096, PAGE_READWRITE, &o);
    memcpy(a, readback_of(a), 4096);
    clear_pending(a);
    return EXCEPTION_CONTINUE_EXECUTION;
}
```

Protection changes cost about 5 µs each and are serialised in the process. Protect whole contiguous ranges in one call, not page by page. Combine with `VICTORY_READ_WATCH`-style data: ranges the title is known to read (the ocean maps) can be landed eagerly, and the rest lazily.

### 3. Let the copy engine move the bytes

With title memory opened as a heap (option 1) but VRAM copies kept, the CPU only lists dirty ranges. The GPU's copy engine pulls them across the bus while the graphics queue keeps working. This does not change where any draw reads from, so it fits a no-placement-change rule.

```cpp
for (auto [off, len] : dirty)
    copyList->CopyBufferRegion(vramCopy, off, titleHeapBuf, off, len);
copyList->Close();
copyQueue->ExecuteCommandLists(1, (ID3D12CommandList**)&copyList);
copyQueue->Signal(copyFence, ++copyValue);
gfxQueue->Wait(copyFence, copyValue);              // a GPU-side wait: the CPU never blocks
```

The copy reads title memory when it runs, not when you record it. A later title write can slip in. That is the console's own race, so it is usually harmless.

### 4. ReBAR: write straight into VRAM

Put host copies in a `D3D12_HEAP_TYPE_GPU_UPLOAD` heap: VRAM the CPU can map, thanks to resizable BAR. The refresh `memcpy` then writes across the bus once, and the GPU reads at VRAM speed. NVictory has this for windows outside buffers (`VICTORY_WINDOWS_BAR_MB`). In one captured frame, card time fell from 29 to 26 ms. **Never read that memory on the CPU**: it is uncached and very slow, so keep a RAM-side snapshot for compares.

```cpp
D3D12_HEAP_PROPERTIES hp{D3D12_HEAP_TYPE_GPU_UPLOAD};   // Agility SDK 1.613+, ReBAR on
dev->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &desc, D3D12_RESOURCE_STATE_COMMON,
                             nullptr, IID_PPV_ARGS(&copy));
copy->Map(0, nullptr, (void**)&mapped);
// write-combined: stream full lines, never read back
for (size_t i = 0; i < len; i += 32)
    _mm256_stream_si256((__m256i*)(mapped + off + i), _mm256_loadu_si256((const __m256i*)(title + off + i)));
_mm_sfence();
```

### 5. Refresh ahead, off the critical path

The timeline shows each frame's chain held up by single long stalls, while the list threads sit idle 61% of the time. A background thread can poll write watch every millisecond or so and push dirty pages early. Then submit only copies the last small delta.

```cpp
void refresher() {                                    // one thread, below the submit thread's priority
    for (;;) { for (auto& r : watchedRanges) refresh(r.title, r.size, r.copy); Sleep(1); }
}
```

Pages the title writes every frame get copied more than once. That trades bandwidth, which is spare, for latency, which is not.

### 6. Know fresh data from the title's own allocators

Upload memory the title takes from its list (`allocate_upload`) is new by definition. Record each range when it is handed out and copy it at submit, with no write-watch query and no guard.

```cpp
void* XList_AllocateUpload(XList* l, size_t size, size_t align) {
    void* p = ring_alloc(size, align);
    l->fresh.push_back({p, size});                    // copied at submit, never watched
    return p;
}
```

### 7. Hash instead of guard pages

Physical-page views can't be write-watched, so they are guarded with protection changes. On the 3060 that costs 5–7 ms a frame in guard-lock waits and 5–6 ms in protection changes. Hashing a 64 KiB block with XXH3 takes about 3 µs on one core, with no faults and no locks, and it spreads across idle cores. It only pays off while the ranges a submission reads stay small, so measure the hashed bytes per frame first.

```cpp
bool changed(const uint8_t* block, uint64_t& last) {
    uint64_t h = XXH3_64bits(block, 64 << 10);
    return h != last ? (last = h, true) : false;
}
```

### 8. Detile on the GPU, changed pages only

Today a change re-detiles the whole texture on the CPU (`texture.rs`'s shortcut). Upload only the changed 64 KiB pages in their tiled form, or read them in place with option 1. Then let a compute shader scatter them into the host texture: one thread group per page, each looking up its tile's position.

```cpp
list->SetComputeRootShaderResourceView(0, tiledPagesGpu);       // changed pages, as uploaded
list->SetComputeRootUnorderedAccessView(1, texelsGpu);          // or a UAV of the texture
list->SetComputeRoot32BitConstants(2, 4, &layout, 0);           // tile mode, pitch, bpp, page base
list->Dispatch(changedPages, 1, 1);
```

### 9. Per-submission fences, wait only on conflict

The barebones layer waits for every submission. Instead, give each submission a fence value and let the CPU run ahead. Block only when the title touches a page that a submission still in flight will write, which is option 2's fault handler. NVictory's `VICTORY_LATE_WAIT` stages go part of the way.

### 10. Unified-memory hardware

On an APU or integrated GPU, `CacheCoherentUMA` means the GPU reads system RAM natively. Option 1 then becomes free everywhere, and nothing is copied at all. That suits a low-end target, but not the RTX 3060.

```cpp
D3D12_FEATURE_DATA_ARCHITECTURE1 a{};
dev->CheckFeatureSupport(D3D12_FEATURE_ARCHITECTURE1, &a, sizeof a);
bool zeroCopy = a.UMA && a.CacheCoherentUMA;
```

## Recommended path for NVictory

With speed first, start where the most CPU work disappears for the least code. Put each step behind its own switch and keep the old path as the fallback. Measure each with an equal-length A/B on the opening cutscene, watching the lane timers it should shrink.

1. **Upload memory in place (options 6 + 1).** `allocate_upload` memory is CPU-written, read about once and already in its own arenas (`upload.rs`), so it is the safest first zero-copy target. Watch: refreshes and write-watch ms per frame.
2. **Lazy landing (option 2).** It removes most of the landing jobs (22 ms spikes in run 281) and the dword compares. Start with the ranges `VICTORY_READ_WATCH` shows the title never reads. Watch: landing ms and the `land` threads' busy time.
3. **Copy-engine refresh for the remaining buffers (option 3).** No placement change, and it lifts the CPU `memcpy` off the submit thread. Watch: preparing ms per frame, currently about 50.
4. **Refresh ahead and hash instead of guard (options 5 + 7).** They target the long stalls the timeline shows, and guard waits plus protections, about 10–13 ms per frame together. Watch: guard lock waits, protections, heaps wait.
5. **GPU detiling by changed page (option 8)**, once texture refreshes rank among the top costs again.

Not worth it on this PC: option 10 needs different hardware. Option 4 is already available for windows, and widening it to all host copies only helps once the copies themselves, not noticing them, are the bottleneck.

Open questions to answer with a run before building:

- How many bytes a frame do submissions read from upload memory? That sizes option 1's bus traffic.
- What share of landed bytes does the title's CPU ever read? That sizes option 2's gain.
- Is this board PCIe 3.0 or 4.0? That halves or doubles every bus cost above.
