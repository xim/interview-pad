# interview-pad

Real-time collaborative code editor for interviews. Code runs **in the browser** (WASM) of whoever clicks Run,
and the output is shared. Python backend, in-memory only. Open items: [TODO.md](TODO.md).

![interview-pad: a C++ program compiled and run, with a remote cursor and Vim mode](docs/screenshot.png)

## Features

- Interviewer logs in with a password; candidates join with a name and wait to be admitted. "End interview"
  disconnects all candidates; the interviewer's "Leave" then deletes the room. The same happens automatically once
  nobody has been in the room for 15 minutes, or after 3 hours without edits or cursor moves (so a forgotten tab
  doesn't keep the server busy).
- "Try it alone": a private sandbox without a password, entirely in the browser (no room or session on the server;
  reloading starts over).
- Shared Monaco editor with live cursors/selections; per-person Vim bindings, completion toggle and theme.
- C, C++ (clang 23, C++26 by default, exceptions), Python 3.14 (Pyodide, numpy/pandas/pytest/… on import) and
  TypeScript. Shared compiler flags, program arguments and stdin.
- C/C++ threads (pthreads, `std::thread`/`async`/`jthread`): each thread runs in its own Web Worker on shared memory.
- Programs can write and read back files: an in-memory filesystem, empty at the start of each run.
- C/C++ catch UB at run time (UBSan, libc++ hardening) with source locations and backtraces.
- Completion/hover: TypeScript (Monaco), Python (Jedi), C/C++ (clangd, optional build).
- Colored, terminal-style output.

## Prerequisites

- To build and run the image: podman (rootless is fine), plus what `tools/clang/build.sh` needs: git, cmake, make,
  ccache, python3 and a C++ compiler. `tools/clangd/build.sh` (optional) needs the same minus ccache.
- For development: Node.js 24, Python 3.13 with [uv](https://docs.astral.sh/uv/), and Google Chrome for the
  end-to-end test (`CHROME=/path/to/chrome` to use another binary).
- The install scripts download Pyodide packages and LLVM sources; if `npm install` fails on a flaky network, rerun it.

## Build and run (podman, rootless)

```sh
tools/clang/build.sh              # required: the C/C++ compiler, see below
tools/clangd/build.sh             # optional, for C/C++ language server; see below
podman build -t interview-pad .
podman run --rm --read-only --cap-drop=all --security-opt=no-new-privileges \
    -p 127.0.0.1:8080:8000 -e INTERVIEWER_PASSWORD=secret interview-pad
```

- `-p` sets the host port; `-e PORT=9000` changes the internal one.
- Without `INTERVIEWER_PASSWORD`, a random password is generated and logged.
- "Copy invite link" copies the room URL. With `-e INVITE_URL=https://short.link/pad` it copies
  `https://short.link/pad#<room>` instead, for a short link that redirects to the app (browsers keep the `#<room>`
  across the redirect).
- Serve over HTTPS (session cookies are `Secure`; browsers make an exception for `localhost`).
- Each interviewer login opens a room with its own link (`/<random id>`) to send to the candidate.

### C/C++ compiler (clang)

`tools/clang/build.sh` builds the in-browser Clang/LLD (LLVM 23.1.5) into `tools/clang/dist/package/`, which
`web/package.json` depends on, so run it before `npm install` or `podman build`. It uses
[YoWASP](https://github.com/YoWASP/clang)'s recipe with their WASI patch, ported to LLVM 23, plus a fix
(`tools/clang/wasi.patch`); the published `@yowasp/clang` package is LLVM 22. The bundled C/C++ sysroot (wasi-libc,
libc++ with exceptions) is [wasi-sdk](https://github.com/WebAssembly/wasi-sdk) 34's `wasm32-wasip1-threads` one.
~20 min on 32 cores, ~6 GB in `~/.cache/interview-pad-yowasp` (reruns are incremental).

### C/C++ language server (clangd)

`tools/clangd/build.sh` builds clangd for the browser into `web/public/clangd/`, which `podman build` then
includes. It takes ~10 min on 32 cores and keeps ~6 GB of sources and build files in `~/.cache/interview-pad-clangd`
(reruns are incremental). Without it, C/C++ still compile and run.

Per participant, on first selecting C or C++: 58 MB download (16 MB gzipped), ~0.5 GB RAM, ~3 s to the first
completion (~1.6 s once cached).

## Behind Apache

```apache
# mod_proxy, mod_proxy_http (2.4.47+ for upgrade=websocket)
ProxyPass        /pad/ http://127.0.0.1:8080/ upgrade=websocket
ProxyPassReverse /pad/ http://127.0.0.1:8080/
# the app sets its cookie on /; scope it to the prefix so instances on one host don't clash
ProxyPassReverseCookiePath / /pad/
```

All app URLs are relative, so any prefix works; the trailing slash on `/pad/` matters. No compression or caching
config is needed: the image serves brotli/gzip-precompressed files (~190 MB of compilers and runtimes become ~33 MB)
and sets `Cache-Control` itself (hashed `assets/` immutable, the rest revalidated). Leave `mod_deflate` on if you
like; it doesn't re-compress responses that already have a `Content-Encoding`. Worth having on the virtual host
anyway: HTTP/2 (`Protocols h2 http/1.1`, mod_http2) for parallel downloads, and HSTS.

## Development

```sh
cd server && uv sync && INTERVIEWER_PASSWORD=pw uv run uvicorn app:create_app --factory --reload
tools/clang/build.sh                    # once, see above
cd web && npm install && npm run dev    # http://localhost:5173, proxies api/ and ws/ to :8000

cd server && uv run pytest
cd web && npm run check                 # type-check
cd web && npm run build && npm run e2e  # fresh server + headless Chrome sessions
cd web && npm run e2e:full              # also C/C++: compiler, clangd, flags (slow)
```

## License

MIT, see [LICENSE](LICENSE). Third-party notices are generated into `licenses.txt` (About dialog).

## Limitations

- stdin and arguments are given up front (Input tab); no interactive stdin. TS gets `process.argv` and `prompt()`.
- Runs are killed after 10 s of execution (`RUN_TIME_LIMIT`; download and compile time don't count); output is capped
  at 64 KB.
- C++ needs WebAssembly exception handling with `exnref` (current Chrome, Firefox and Safari).
- No ASan. Null/out-of-bounds accesses that UBSan and hardening don't catch silently succeed (WASM memory).
- C/C++ threads: at most 16 at once (more fail with `EAGAIN`); `hardware_concurrency()` is 1; no `pthread_exit`
  or C11 `thrd_*` (wasi-libc lacks them). File I/O works on the main thread only; elsewhere it fails with `ENOTSUP`
  (and a notice).
- C/C++ `mmap` is wasi-libc's emulation (a copy): writes through `MAP_SHARED` don't reach the file; no `msync`,
  `MAP_FIXED` or partial `munmap`.
- C/C++ `clock()` measures wall time, `getpid()` is a placeholder, and signals come only from `raise()` (wasi-libc's
  emulations).
- TS: as in Node, the program runs until no timers are pending; `process` has only `argv`, an empty `env`,
  `exit`/`exitCode` and `stdout`/`stderr.write`.
- TS: `fs`/`node:fs` is an in-memory subset (`readFileSync`, `writeFileSync`, `appendFileSync`, `existsSync`, `mkdirSync`,
  `readdirSync`, `rmSync`, `unlinkSync`); no other Node modules.
- Python: stdlib plus the packages listed in `web/scripts/pyodide.mjs`.
