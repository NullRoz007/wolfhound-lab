# Lab FR-01: A user without the gaming services

**Goal:** the title signs in a user. It loads Windows' game runtime itself and asks it for every platform API; you put yourself between the two, see what it asks for, and answer the user API with one local user of your own, leaving everything else to Windows.

**Time:** 1 day.

**You'll touch:** `src/HLE/Runtime.cpp` (new), `src/HLE/Hle.cpp`, `Wolfhound.vcxproj`, `WolfhoundTests/FirstRunTests.cpp`.

**Before you start:** the loader's HLE lab (export tables, `HleFind`); milestone 3.

---

## Part 0: Where the title stands

Run the title to milestone 3 and leave it: the start-up screen stays, and the log goes quiet. Nothing in it says what the title waits for, because nothing failed. A call is simply still running.

The title is an ordinary PC-style program in one respect: it doesn't import the game runtime. It calls `LoadLibraryExW(L"xgameruntime.dll")` and `GetProcAddress` for the runtime's few entry points, and everything after that goes through one of them, `QueryApiImpl`, which hands out API objects (users, the task queue, networking, storage...) by two GUIDs: a **provider** and an **interface**. On a PC, `xgameruntime.dll` is Windows' own, so the title already runs on a real runtime. The question is what that runtime does for it.

---

## Part 1: Seeing the runtime

The title imports `GetProcAddress` (and the library loaders) from the API sets `api-ms-win-core-libraryloader-l1-2-0.dll` and `-l1-2-1.dll`. Claim them in a new HLE table, and the title's lookups in the runtime come to you:

```cpp
// The title's GetProcAddress: the runtime's entry points come back wrapped.
static FARPROC WINAPI TitleGetProcAddress(HMODULE module, LPCSTR name) {
  FARPROC p = GetProcAddress(module, name);
  if(!p || (uintptr_t)name < 0x10000 || module != GetModuleHandleW(L"xgameruntime.dll")) return p;
  struct { const char *name; Fn6 *real; void *ours; } wrapped[] = {
      {"QueryApiImpl", &queryApi, (void *)&QueryApi},
      {"InitializeApiImpl", &initialize, (void *)&Initialize},
      {"InitializeApiImplEx", &initializeEx, (void *)&InitializeEx},
      {"InitializeApiImplEx2", &initializeEx2, (void *)&InitializeEx2},
  };
  for(auto &w : wrapped)
    if(!strcmp(name, w.name)) {
      *w.real = (Fn6)p;
      return (FARPROC)w.ours;
    }
  return p;
}
```

`Fn6` is `uint64_t(WINAPI *)(uint64_t x6)`: six arguments covers every entry point, and a wrapper that passes all six on unchanged is right whatever the real count is (the extra ones are whatever the caller left in registers and on its stack, and the callee ignores them). The wrappers log and forward; `QueryApi` logs the two GUIDs of each new question, and its answer:

```
[runtime] QueryApiImpl(01acd177-91f9-4763-a38e-ccbb55ce32e0, eb9bf948-18dc-4d82-bbcc-40e0a809c4c0) -> 0x00000000, ...
```

and the library loads, so you can see the title load the runtime in the first place:

```cpp
static HMODULE WINAPI TitleLoadLibraryExW(LPCWSTR name, HANDLE file, DWORD flags) {
  HMODULE m = LoadLibraryExW(name, file, flags);
  fwprintf(stderr, L"[runtime] LoadLibraryExW(%s) -> %p\n", name ? name : L"", (void *)m);
  return m;
}

extern const HleExport runtimeExports[] = {
    {"api-ms-win-core-libraryloader-l1-2-0.dll", "LoadLibraryExW", (void *)&TitleLoadLibraryExW},
    {"api-ms-win-core-libraryloader-l1-2-0.dll", "LoadLibraryExA", (void *)&TitleLoadLibraryExA},
    {"api-ms-win-core-libraryloader-l1-2-1.dll", "LoadLibraryW", (void *)&TitleLoadLibraryW},
    {"api-ms-win-core-libraryloader-l1-2-0.dll", "GetProcAddress", (void *)&TitleGetProcAddress},
};
extern const size_t runtimeExportsCount = sizeof(runtimeExports) / sizeof(runtimeExports[0]);
```

(`LoadLibraryExA` and `LoadLibraryW` are the same three lines.) Register the table in `Hle.cpp`'s `modules`, as every HLE file does.

### Which slots does it call?

A GUID says which API; it doesn't say which of the object's methods the title then calls, and the user API has thirty-odd. To see that without knowing the interface, put a **proxy** in front of each object the runtime hands out: an object whose table is all thunks, each of which notes "slot n called" and jumps to the real object's slot n with every register untouched:

```cpp
static const int SLOTS = 96;
struct Proxy {
  void **table;
  void *real;
  GUID api;
  std::atomic<uint32_t> calls[SLOTS];
};

// The thunk for slot n: save the argument registers (and xmm0-3), call
// Called(this, n), restore them, then jump to the real object's slot n.
static void *Thunks() {
  static uint8_t *code = [] {
    uint8_t *c = (uint8_t *)VirtualAlloc(nullptr, SLOTS * 128, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE);
    for(int n = 0; n < SLOTS; n++) {
      uint8_t *t = c + n * 128;
      size_t k = 0;
      auto put = [&](std::initializer_list<uint8_t> b) { for(uint8_t x : b) t[k++] = x; };
      put({0x51, 0x52, 0x41, 0x50, 0x41, 0x51});                    // push rcx, rdx, r8, r9
      put({0x48, 0x83, 0xec, 0x68});                                // sub rsp, 0x68
      put({0xf3, 0x0f, 0x7f, 0x44, 0x24, 0x20});                    // movdqu [rsp+0x20], xmm0
      put({0xf3, 0x0f, 0x7f, 0x4c, 0x24, 0x30});                    // movdqu [rsp+0x30], xmm1
      put({0xf3, 0x0f, 0x7f, 0x54, 0x24, 0x40});                    // movdqu [rsp+0x40], xmm2
      put({0xf3, 0x0f, 0x7f, 0x5c, 0x24, 0x50});                    // movdqu [rsp+0x50], xmm3
      put({0x48, 0xc7, 0xc2});                                      // mov rdx, n
      for(int b = 0; b < 4; b++) t[k++] = uint8_t(n >> (8 * b));
      put({0x48, 0xb8});                                            // mov rax, Called
      uint64_t f = (uint64_t)&Called;
      for(int b = 0; b < 8; b++) t[k++] = uint8_t(f >> (8 * b));
      put({0xff, 0xd0});                                            // call rax
      put({0xf3, 0x0f, 0x6f, 0x44, 0x24, 0x20});                    // movdqu xmm0, [rsp+0x20]
      put({0xf3, 0x0f, 0x6f, 0x4c, 0x24, 0x30});
      put({0xf3, 0x0f, 0x6f, 0x54, 0x24, 0x40});
      put({0xf3, 0x0f, 0x6f, 0x5c, 0x24, 0x50});
      put({0x48, 0x83, 0xc4, 0x68});                                // add rsp, 0x68
      put({0x41, 0x59, 0x41, 0x58, 0x5a, 0x59});                    // pop r9, r8, rdx, rcx
      put({0x48, 0x8b, 0x49, 0x08});                                // mov rcx, [rcx+8]: the real object
      put({0x48, 0x8b, 0x01});                                      // mov rax, [rcx]
      put({0xff, 0xa0});                                            // jmp [rax + n*8]
      uint32_t off = uint32_t(n * 8);
      for(int b = 0; b < 4; b++) t[k++] = uint8_t(off >> (8 * b));
    }
    return c;
  }();
  return code;
}
```

Four pushes and `sub rsp, 0x68` move the stack by 0x88, which keeps it 16-byte aligned for the call (it arrived 8 off, after the caller's `call`), and leaves the 32 bytes of shadow space `Called` may use below the saved `xmm` registers. The jump at the end leaves the caller's stack arguments where the real method expects them. `Called(Proxy *, uint64_t slot)` counts and prints a slot's first call:

```
[runtime] api 01acd177-... slot 7 first called
```

Wrap every object `QueryApi` returns while `WOLFHOUND_RUNTIME_CALLS` is set. That's the map you need: which APIs, which slots. For the user API, `WOLFHOUND_RUNTIME_RESULTS=01acd177` swaps the thunks for C++ forwarders that print each call's arguments and result as well (`Logged<N>`, one template instance per slot: possible because these methods take no floating-point arguments).

What the log shows, at the start-up screen: the title calls slot 7 of the user API once, and then only slot 10, over and over. Slot 7 begins an asynchronous add-user call; slot 10 is the async API's status query; the status is always "pending".

---

## Part 2: The user API, ours

Windows' runtime won't make a user for an unpackaged program, so the user API is the part to replace. Everything else (the task queue, the async API, storage, networking) stays Windows', which keeps the title's async machinery exactly as the runtime runs it.

### The async object

An asynchronous call in this runtime is three things: the title's **async block** (its memory, its queue, its callback), a **provider** function the runtime calls to do the work, and the runtime's **async object**, which runs the provider and answers the title's status and result queries. Ask Windows' runtime for its async object (provider `073b7dcb-1fcf-4030-94be-e3c9eb623428`, the same GUID as the interface) once, and use three of its slots:

```cpp
// Windows' async object: slots 7 begin, 10 complete, 11 get result.
struct AsyncBlock;
struct ProviderData {
  AsyncBlock *block;
  size_t bufferSize;
  void *buffer;
  void *context;
};
using Provider = HRESULT(CALLBACK *)(uint32_t op, const ProviderData *data);
static void **asyncObject;

static HRESULT AsyncBegin(AsyncBlock *b, void *context, const void *identity, Provider provider) {
  using Fn = HRESULT(STDMETHODCALLTYPE *)(void *, AsyncBlock *, void *, const void *, const char *, Provider);
  return ((Fn)(*(void ***)asyncObject)[7])(asyncObject, b, context, identity, nullptr, provider);
}
static void AsyncComplete(AsyncBlock *b, HRESULT hr, size_t size) {
  using Fn = void(STDMETHODCALLTYPE *)(void *, AsyncBlock *, HRESULT, size_t);
  ((Fn)(*(void ***)asyncObject)[10])(asyncObject, b, hr, size);
}
static HRESULT AsyncResult(AsyncBlock *b, const void *identity, size_t size, void *buffer, size_t *used) {
  using Fn = HRESULT(STDMETHODCALLTYPE *)(void *, AsyncBlock *, const void *, size_t, void *, size_t *);
  return ((Fn)(*(void ***)asyncObject)[11])(asyncObject, b, identity, size, buffer, used);
}
```

The provider is called with an operation: 0 *begin* (do the work, or start it, and complete when done), 2 *get result* (copy the result into the buffer). The **identity** is any address unique to a kind of call: the runtime checks that a result is asked for with the identity its call began with. A static byte per kind does.

### One user

The user is a handle the title passes back; ours is the address of a static byte. Its answers:

| Question | Answer |
|---|---|
| Add a user (async) | the one user, at once |
| Local ID, ID (XUID) | 1, `0x0009000000000001` |
| Is a guest | no |
| State | 0: signed in |
| Gamertag | `"Player"`; the modern suffix: empty |
| Age group | 3: adult |
| Check a privilege | granted |
| Resolve a privilege (async) | done |
| Token and signature (async) | `0x89245111`: no token (there's no service) |
| Register for changes | a token; the user never changes, so no callback |

```cpp
static const uint8_t ADD = 0;   // identifies our add calls
static HRESULT CALLBACK AddProvider(uint32_t op, const ProviderData *d) {
  if(op == 0) AsyncComplete(d->block, S_OK, sizeof(void *));
  if(op == 2) {
    if(d->bufferSize < sizeof(void *)) return E_INVALIDARG;
    *(const void **)d->buffer = User();
  }
  return S_OK;
}
static HRESULT STDMETHODCALLTYPE AddAsync(This, uint32_t options, AsyncBlock *b) {
  fprintf(stderr, "[runtime] XUserAddAsync(options 0x%x): the local user\n", options);
  return AsyncBegin(b, nullptr, &ADD, AddProvider);
}
static HRESULT STDMETHODCALLTYPE AddResult(This, AsyncBlock *b, const void **out) {
  return AsyncResult(b, &ADD, sizeof(void *), (void *)out, nullptr);
}
```

Calls with no result share one provider, which completes with the `HRESULT` it was given as its context:

```cpp
static HRESULT CALLBACK Finished(uint32_t op, const ProviderData *d) {
  if(op == 0) AsyncComplete(d->block, HRESULT(intptr_t(d->context)), 0);
  return S_OK;
}
```

The table, in the slots the title calls (part 1's log, and the order of the documented functions: slot 7 is the add, 0x38 in the title's calls):

```cpp
static void *userTable[35] = {
    (void *)&UserQuery, (void *)&UserAddRef, (void *)&UserAddRef, (void *)&Duplicate, (void *)&Close,
    (void *)&Compare, (void *)&MaxUsers, (void *)&AddAsync, (void *)&AddResult, (void *)&LocalId,
    (void *)&FindByLocalId, (void *)&Id, (void *)&FindById, (void *)&IsGuest, (void *)&State,
    (void *)&Gamertag, (void *)&Missing, (void *)&Missing, (void *)&Missing, (void *)&AgeGroup,
    (void *)&CheckPrivilege, (void *)&ResolvePrivilege, (void *)&ResolvePrivilegeResult, (void *)&TokenAsync,
    (void *)&TokenSize, (void *)&TokenResult, (void *)&Missing, (void *)&Missing, (void *)&Missing,
    (void *)&Missing, (void *)&Missing, (void *)&Missing, (void *)&Missing, (void *)&Register,
    (void *)&Unregister,
};
static void *userObject[] = {userTable};
```

`Missing` returns `E_NOTIMPL`: the slots the title never called. The gamertag interface (`cef4fac0-7676-4a94-a119-4c43f9eb5b74`) is a small object of its own, with the gamertag call at slot 3.

### Answering the query

```cpp
static void *OurApi(const GUID &provider, const GUID &iid) {
  if(provider != USER_PROVIDER) return nullptr;
  if(iid == USER_PROVIDER || iid == USER_IID) return userObject;
  if(iid == GAMERTAG_IID) return gamertagObject;
  return nullptr;
}

static uint64_t WINAPI QueryApi(uint64_t a, uint64_t b, uint64_t c, uint64_t d, uint64_t e, uint64_t f) {
  if(!asyncObject) {
    void *async = nullptr;
    queryApi((uint64_t)&ASYNC_PROVIDER, (uint64_t)&ASYNC_PROVIDER, (uint64_t)&async, 0, 0, 0);
    asyncObject = (void **)async;
  }
  if(a && b && c && asyncObject) {
    if(void *ours = OurApi(*(const GUID *)a, *(const GUID *)b)) {
      *(void **)c = ours;
      return S_OK;
    }
  }
  uint64_t hr = queryApi(a, b, c, d, e, f);
  // ... the log line, and the proxy when WOLFHOUND_RUNTIME_CALLS is set
  return hr;
}
```

The title asks for the user API both with the provider's own GUID as the interface and with `eb9bf948-18dc-4d82-bbcc-40e0a809c4c0`; both get the same object. Without the async object (a runtime that can't give one), ours stays out of the way, since we'd have no way to complete a call.

Run the title. Early in the log:

```
[runtime] users: ours (one local user, offline)
[runtime] XUserAddAsync(options 0x1): the local user
```

and the start-up screen's corner changes: "ACCOUNT PICKER" and "SCREEN NARRATION (OFF)", and a new one, "PLAYER", beside an A button. The title has a user. Pressing A is lab 02.

---

## Part 3: What isn't ours

The log still has failures, and they're fine:

- `QueryApiImpl(f4faf4d4-..., ...) -> 0x80004005`: persistent storage, which Windows' runtime can't give an unpackaged program either. The title carries on without it (settings then don't survive a restart).
- The token calls answer "no token"; the title treats the user as offline.

Leave them. A later milestone may need storage; the pattern for it is the same as the user's.

---

## Part 4: Tests

```cpp
// First-run lab 01: the game runtime.
TEST_CLASS(LabFr01Runtime) {
 public:
  TEST_METHOD(GetProcAddressPassesOthersThrough) {
    using GetProc = FARPROC(WINAPI *)(HMODULE, LPCSTR);
    auto get = (GetProc)HLE::HleFind("api-ms-win-core-libraryloader-l1-2-0.dll", "GetProcAddress");
    Assert::IsNotNull((void *)get);
    HMODULE kernel = GetModuleHandleW(L"kernel32.dll");
    Assert::IsTrue(get(kernel, "GetTickCount64") == GetProcAddress(kernel, "GetTickCount64"));
  }

  TEST_METHOD(TheRuntimesQueryIsWrapped) {
    HMODULE runtime = LoadLibraryW(L"xgameruntime.dll");
    if(!runtime) {
      Logger::WriteMessage("no xgameruntime.dll on this machine: nothing to wrap");
      return;
    }
    using GetProc = FARPROC(WINAPI *)(HMODULE, LPCSTR);
    auto get = (GetProc)HLE::HleFind("api-ms-win-core-libraryloader-l1-2-0.dll", "GetProcAddress");
    FARPROC real = GetProcAddress(runtime, "QueryApiImpl");
    Assert::IsNotNull((void *)real);
    Assert::IsTrue(get(runtime, "QueryApiImpl") != real, L"the title gets ours");
  }
};
```

---

## Exercises

**1.1** The proxy's thunk saves `xmm0`–`xmm3` around `Called`. What would go wrong without that, and why didn't the user API's methods need it to be safe?

**1.2** Why go through Windows' async object at all, instead of completing the title's async block yourself?

**1.3** The add-user call completes before `AddAsync` returns. Is that allowed?

---

## Done when

- [ ] the runtime's entry points come back wrapped, and the log shows the APIs the title asks for;
- [ ] `WOLFHOUND_RUNTIME_CALLS` shows which slots it calls;
- [ ] the user API is ours, and the start-up screen offers "PLAYER";
- [ ] the `LabFr01` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 1.1</summary>

`Called` is ordinary C++, and the calling convention lets it change `xmm0`–`xmm5`. A method that takes a `float` or `double` in its first four arguments gets it in `xmm0`–`xmm3`; without the save, the real method would receive whatever `Called` left there. The user API takes none, but the proxy wraps every API the title asks for, and some of those may.
</details>

<details>
<summary>Exercise 1.2</summary>

The async block belongs to the runtime's machinery: the title's queue, its completion callback, the state its status calls read and the way a result is copied out are all the async object's. Using it means the title's waits, polls and callbacks work exactly as they do for every other API, and nothing of ours has to imitate them.
</details>

<details>
<summary>Exercise 1.3</summary>

Yes: a provider may complete during its begin operation, and the runtime then delivers the completion through the title's queue as usual. The title can't tell a call that finished at once from one that took a while.
</details>
