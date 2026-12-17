// Two-browser smoke test: [FULL=1] node e2e/smoke.mjs [url]
// Without a url, starts a fresh server from ../server (serving ./dist, so build first).
import { spawn } from 'node:child_process';
import puppeteer from 'puppeteer-core';

const password = process.env.PASSWORD ?? 'pw';
const full = !!process.env.FULL; // C/C++ (compiler, clangd, flags) too: slow
// every C++ case after the template starts with this, so they share one precompiled header
const CPP = '#include <atomic>\n#include <cstdio>\n#include <stdexcept>\n#include <string>\n#include <thread>\n#include <vector>\n';
const port = 20000 + Math.floor(Math.random() * 10000);
let server;

async function startServer() {
  server = spawn('uv', ['run', 'uvicorn', 'app:create_app', '--factory', '--port', String(port)], {
    cwd: new URL('../../server', import.meta.url),
    env: { ...process.env, INTERVIEWER_PASSWORD: password, RUN_TIME_LIMIT: '3' }, // the time-limit case waits it out
    stdio: ['ignore', 'ignore', 'pipe'],
    detached: true, // own process group, so the restart step can kill uvicorn and not just uv
  });
  server.stderr.on('data', (d) => /Traceback|ERROR/.test(d) && process.stderr.write(`[server] ${d}`));
  await new Promise((resolve, reject) => {
    server.stderr.on('data', (d) => d.includes('Application startup complete') && resolve());
    server.on('exit', reject);
  });
}

const url = process.argv[2] ?? `http://localhost:${port}/`;
if (!process.argv[2]) await startServer();
const browser = await puppeteer.launch({
  executablePath: process.env.CHROME ?? '/usr/bin/google-chrome',
  headless: !process.env.HEADFUL,
  defaultViewport: { width: 1280, height: 720 },
});

async function open(label, userAgent, target = url) {
  const page = await (await browser.createBrowserContext()).newPage();
  if (userAgent) await page.setUserAgent(userAgent);
  page.on('pageerror', (e) => console.log(`[${label}] pageerror:`, e.message));
  page.compilerFetches = 0;
  page.on('request', (r) => /llvm\.core-[^/]*\.wasm$/.test(r.url()) && page.compilerFetches++);
  page.on('console', (m) => !m.text().includes('401') && !m.text().includes('[vite]') && console.log(`[${label}] console.${m.type()}:`, m.text()));
  await page.evaluateOnNewDocument(() => {
    window.editorText = () => document.querySelector('.view-lines')?.textContent.replace(/\u00a0/g, ' ') ?? '';
  });
  await page.goto(target);
  pages.push([label, page]);
  return page;
}

async function setCode(page, code) {
  // not a click: .view-lines is as wide as the longest line (its center can be off a narrowed editor), and remote
  // cursor labels cover its corner
  await page.focus('.monaco-editor .native-edit-context, .monaco-editor textarea');
  await page.keyboard.down('Control');
  await page.keyboard.press('a');
  await page.keyboard.up('Control');
  await page.keyboard.sendCharacter(code);
}

// Sets code and waits until clangd has parsed exactly it (it'd otherwise answer from the previous #includes).
async function setCodeAnalyzed(page, code, timeout = 30000) {
  const analyzed = () => document.documentElement.dataset.clangdAnalyzed;
  await page.waitForFunction(analyzed, { timeout });
  const before = await page.evaluate(analyzed);
  await setCode(page, code);
  await page.waitForFunction((b) => (document.documentElement.dataset.clangdAnalyzed ?? b) !== b, { timeout }, before);
}

// Runs `code` in `lang` from `runner`, expects `expected` in both pages' output.
async function runCase(runner, other, lang, code, expected, timeout = 30000) {
  await runner.select('#lang', lang);
  await other.waitForFunction((l) => document.querySelector('#lang').value === l, {}, lang);
  if (code) await setCode(runner, code);
  await runner.waitForSelector('#run:not([disabled])');
  await runner.click('#run');
  for (const page of [runner, other]) {
    await page.waitForFunction(
      (e) => document.querySelector('#output').textContent.includes(e) && !document.querySelector('#run').disabled,
      { timeout },
      expected,
    );
  }
  step(`${lang} run: ${JSON.stringify(expected)}`);
}

function step(name) {
  console.log('✓', name);
}

const pages = [];
try {
  const iv = await open('interviewer');
  await iv.click('#about-corner');
  await iv.waitForSelector('#about-dialog[open]');
  await iv.click('#about-dialog button');
  if (!(await fetch(new URL('licenses.txt', url))).ok) throw new Error('licenses.txt not served');
  step('about dialog and license texts');
  if (await iv.$eval('#join-form', (e) => e.offsetParent !== null)) throw new Error('front page shows the join form');
  await iv.click('summary');
  await iv.type('#login-form input[name=name]', 'Grace');
  await iv.type('#login-form input[name=password]', password);
  await iv.click('#login-form button');
  await iv.waitForSelector('#pad:not([hidden])');
  const room = iv.url();
  if (!/\/[A-Za-z0-9_-]{22}$/.test(room)) throw new Error(`no room in ${room}`);
  step('interviewer logged in, in a room');

  await iv.evaluate(() => (navigator.clipboard.writeText = async (t) => void (window.copied = t)));
  await iv.waitForSelector('#invite:not([hidden])');
  await iv.click('#invite');
  if ((await iv.evaluate(() => window.copied)) !== room) throw new Error('invite link is not the room URL');
  step('invite link copied');

  // Firefox on Android's UA: Monaco treated it as Windows (\r\n line endings), which desynced the editors
  const cand = await open('candidate', 'Mozilla/5.0 (Android 14; Mobile; rv:144.0) Gecko/144.0 Firefox/144.0', room);
  await cand.type('#join-form input', 'Ada');
  await cand.click('#join-form button');
  await cand.waitForSelector('#waiting:not([hidden])');
  step('candidate waiting');

  await iv.waitForSelector('#requests-dialog[open] .request button');
  if (process.env.SCREENSHOT) await iv.screenshot({ path: process.env.SCREENSHOT.replace('.png', '-admit.png') });
  await iv.click('.request button');
  await cand.waitForSelector('#pad:not([hidden])');
  await iv.waitForSelector('#requests-dialog:not([open])');
  step('candidate admitted');

  const late = await open('late joiner', undefined, `${url}#${room.split('/').pop()}`); // as via a short link
  if (late.url() !== room) throw new Error(`#room not turned into the room URL: ${late.url()}`);
  await late.type('#join-form input', 'Late');
  await late.click('#join-form button');
  await iv.waitForSelector('#request-banners .request');
  if (await iv.$('#requests-dialog[open]')) throw new Error('second request should be a banner, not a modal');
  await iv.click('#request-banners .request button.secondary');
  await late.waitForFunction(() => document.querySelector('#waiting-text').textContent.includes('did not let you in'));
  await iv.waitForFunction(() => document.title === 'interview-pad');
  step('later join requests are banners');
  await Promise.all([late.waitForNavigation(), late.click('#front-page')]);
  await late.waitForSelector('#front:not([hidden])');
  if (late.url() !== url) throw new Error(`back to front page went to ${late.url()}`);
  if (await late.$eval('#landing-error', (e) => e.textContent)) throw new Error('back to front page showed a notice');
  step('denied joiner can go back to the front page');

  await iv.waitForFunction(() => document.querySelectorAll('.participant').length === 2);
  step('participants: 2');
  await iv.click('#about-pad');
  await iv.waitForSelector('#about-dialog[open]');
  await iv.click('#about-dialog button');

  await cand.select('#lang', 'python');
  await iv.waitForFunction(() => document.querySelector('#lang').value === 'python');
  await iv.waitForFunction(() => editorText().includes('Hello from'));
  step('language switch synced');

  const marker = `marker_${Date.now()}`;
  await cand.click('.view-lines');
  await cand.keyboard.press('End');
  await cand.keyboard.type(` # ${marker}`);
  await iv.waitForFunction((m) => editorText().includes(m), {}, marker);
  step('edit synced');

  // a multi-line paste plus concurrent typing must leave both editors identical
  const lines = (page) => page.evaluate(() => document.querySelector('.view-lines').innerText.replace(/\u00a0/g, ' '));
  await cand.keyboard.down('Control'); await cand.keyboard.press('End'); await cand.keyboard.up('Control');
  await cand.keyboard.sendCharacter('\ndef add(a, b):\n    return a + b\n');
  await iv.click('.view-lines');
  await iv.keyboard.down('Control'); await iv.keyboard.press('Home'); await iv.keyboard.up('Control');
  await iv.keyboard.type('# top\n');
  await cand.keyboard.type('# tail');
  const settled = async () => (await lines(iv)) === (await lines(cand)) && (await lines(iv)).includes('# top') && (await lines(iv)).includes('# tail');
  for (const deadline = Date.now() + 10000; !(await settled()); ) {
    if (Date.now() > deadline) throw new Error(`editors diverged:\n${await lines(iv)}\n---\n${await lines(cand)}`);
    await new Promise((r) => setTimeout(r, 100));
  }
  step('paste and concurrent typing converge');

  const toggleSetting = async (page, id) => {
    await page.click('#settings');
    await page.click(`#${id}`);
    await page.click('#settings-dialog button');
  };
  await toggleSetting(iv, 'vim');
  await iv.click('.view-lines');
  await iv.keyboard.press('Escape');
  await iv.keyboard.type('ggOvim_ok');
  await iv.keyboard.press('Escape');
  await cand.waitForFunction(() => editorText().startsWith('vim_ok'));
  // % from before a bracket scans forward to it (monaco-vim only handled the cursor being on one); human typing speed
  await iv.keyboard.type('ccx = f(a, g(b))', { delay: 30 });
  await iv.keyboard.press('Escape');
  await iv.keyboard.type('0c%Z', { delay: 80 });
  await iv.keyboard.press('Escape');
  await cand.waitForFunction(() => editorText().startsWith('Z\n') || editorText().startsWith('Z'));
  if (!(await iv.evaluate(() => window.onbeforeunload !== null))) throw new Error('no close guard in the pad');
  await toggleSetting(iv, 'vim');
  step('vim mode edit synced');
  await iv.click('#settings');
  await iv.select('#theme', 'vs');
  await iv.click('#settings-dialog button');
  await iv.waitForSelector('.monaco-editor.vs');
  if (process.env.SCREENSHOT) await iv.screenshot({ path: process.env.SCREENSHOT.replace('.png', '-light.png') });
  await iv.click('#settings');
  await iv.select('#theme', 'vs-dark');
  await iv.click('#settings-dialog button');
  step('theme setting');
  await runCase(cand, iv, 'ts', 'console.log([1, 2, 3].map((x: number) => x * 2), new Map([[1, "a"]]))', '[2,4,6] Map([[1,"a"]])');
  await runCase(iv, cand, 'ts', 'throw new Error("boom")', 'Uncaught Error: boom');
  await runCase(iv, cand, 'ts', 'import { existsSync, readFileSync, writeFileSync } from "node:fs";\nconsole.log(existsSync("f.txt") ? "stale" : "fresh"); writeFileSync("f.txt", "filed"); console.log(readFileSync("f.txt", "utf8"));', 'fresh\nfiled');
  await runCase(iv, cand, 'ts', null, 'fresh\nfiled'); // a second run starts fresh
  await runCase(iv, cand, 'ts', '(async () => { await new Promise((r) => setTimeout(r, 20)); console.log("after a timer"); process.exit(4); })(); console.table([{ a: 1 }]);', '(index) │ a\n0       │ 1\nafter a timer');
  await iv.waitForFunction(() => document.querySelector('#run-status').textContent.startsWith('Exit 4'));
  await runCase(iv, cand, 'ts', '(async () => { throw new Error("rejected"); })(); setTimeout(() => console.log("unreached"), 50);', 'Uncaught (in promise) Error: rejected');
  await iv.waitForFunction(() => document.querySelector('#run-status').textContent.startsWith('Exit 1'));
  await new Promise((r) => setTimeout(r, 200));
  if ((await iv.$eval('#output', (e) => e.textContent)).includes('unreached')) throw new Error('ran on after an unhandled rejection');
  step('unhandled rejection ends the run');
  // code the interviewer runs gets their cookie, but must not be able to act as them
  await runCase(iv, cand, 'ts', 'const r = await fetch(location.origin + "/api/pending"); const d = await fetch(location.origin + "/api/login", { method: "POST", body: "{}" }); console.log("api status", r.status, d.status, typeof (self as any).cookieStore, typeof (self as any).document)', 'api status 403 403 undefined undefined');

  await setCode(cand, 'while (true) {}');
  await cand.click('#run');
  await cand.waitForSelector('#stop:not([hidden])');
  await iv.waitForSelector('#run[disabled]');
  await cand.click('#stop');
  await iv.waitForFunction(() => document.querySelector('#output').textContent.includes('[Killed: stopped]'));
  step('stop kills a hung run');

  await runCase(iv, cand, 'python', 'import sys; print("py", sum(range(10)), __name__); print("err", file=sys.stderr); sys.exit(3)', 'py 45 __main__\nerr\n');
  await iv.waitForFunction(() => document.querySelector('#run-status').textContent.startsWith('Exit 3'));
  step('python exit code shared');
  await runCase(cand, iv, 'python', 'x = 1 / 0', 'File "main.py", line 1, in <module>\n    x = 1 / 0\n');
  await runCase(cand, iv, 'python', 'import numpy as np, yaml, tomllib; print(np.arange(4).sum(), yaml.safe_load("a: 1"), tomllib.loads("b = 2"))', "6 {'a': 1} {'b': 2}");
  await runCase(cand, iv, 'python', 'import scipy', "ModuleNotFoundError: No module named 'scipy'");
  await runCase(cand, iv, 'python', 'import os; print("files", os.listdir("."), open("f.txt", "a").write("x")); os.chdir("/")', "files ['main.py'] 1");
  await runCase(cand, iv, 'python', null, "files ['main.py'] 1"); // a second run starts fresh, in the same directory
  await runCase(cand, iv, 'python', 'import pandas as pd; print(pd.DataFrame({"a": [1, 2]}).a.sum())', '3');
  await runCase(cand, iv, 'python', 'import pytest\ndef test_x(): assert 1 + 1 == 3\nif __name__ == "__main__": pytest.main(["-q", "main.py"])', '1 failed');
  await runCase(cand, iv, 'python', 'import asyncio\nasync def f(i): await asyncio.sleep(0.1); return i\nasync def main(): return await asyncio.gather(f(1), f(2))\nprint("async", asyncio.run(main()))', 'async [1, 2]');
  await runCase(cand, iv, 'python', 'while True: pass', `[Killed: ran longer than the ${server ? 3 : 10} s time limit]`);
  await runCase(cand, iv, 'python', 'print("recovered")', 'recovered');
  await setCode(cand, 'import collections\ncollections.Coun');
  await cand.keyboard.down('Control');
  await cand.keyboard.press('Space');
  await cand.keyboard.up('Control');
  await cand.waitForFunction(
    () => [...document.querySelectorAll('.suggest-widget .monaco-list-row')].some((r) => r.textContent.includes('Counter')),
    { timeout: 60000 },
  );
  await cand.keyboard.press('Escape');
  step('python completion (jedi)');
  await toggleSetting(cand, 'completion');
  await cand.click('.view-lines');
  await cand.keyboard.press('End');
  await cand.keyboard.down('Control');
  await cand.keyboard.press('Space');
  await cand.keyboard.up('Control');
  await new Promise((r) => setTimeout(r, 2000));
  if (await cand.$('.suggest-widget.visible .monaco-list-row')) throw new Error('suggestions shown with completion off');
  await toggleSetting(cand, 'completion');
  step('completion can be turned off');

  if (full) {
    await runCase(iv, cand, 'cpp', null, 'built precompiled headers', 120000);
    await runCase(iv, cand, 'cpp', null, 's, precompiled headers');
    await runCase(cand, iv, 'cpp', `${CPP}int main() { std::vector<int> v; return v.at(1); }`, "terminate called after throwing an instance of 'std::out_of_range'\n  what():  vector\n");
    await runCase(cand, iv, 'cpp', `${CPP}int main() { try { throw std::runtime_error("boom"); } catch (const std::exception& e) { std::puts(e.what()); } }`, 'boom');
    await runCase(cand, iv, 'cpp', `${CPP}int main() { try { (void)std::stoi("x"); } catch (const std::invalid_argument& e) { std::puts("caught from libc++"); } }`, 'caught from libc++');
    await runCase(cand, iv, 'cpp', `${CPP}int main() { std::atomic<int> n = 0; { std::vector<std::jthread> ts; for (int i = 0; i < 4; i++) ts.emplace_back([&] { for (int j = 0; j < 100000; j++) n++; }); } std::printf("threads %d\\n", n.load()); }`, 'threads 400000');
    await runCase(cand, iv, 'cpp', `${CPP}int main() { std::printf("buffered "); throw 42; }`, "buffered terminate called after throwing an instance of 'int'");
    for (const [label, page] of pages) if (page.compilerFetches > 1) throw new Error(`${label} downloaded the compiler ${page.compilerFetches} times`);
    step('compiler downloaded once per browser');

    const hasClangd = (await fetch(new URL('clangd/clangd.wasm', url), { method: 'HEAD' })).ok;
    if (hasClangd) {
      await setCodeAnalyzed(cand, '#include <limits>\nint main() { std::numeric_li', 120000);
      await cand.keyboard.down('Control');
      await cand.keyboard.press('Space');
      await cand.keyboard.up('Control');
      await cand.waitForFunction(
        () => [...document.querySelectorAll('.suggest-widget .monaco-list-row')].some((r) => r.textContent.includes('numeric_limits')),
        { timeout: 60000 },
      );
      await cand.keyboard.press('Escape');
      step('cpp completion (clangd)');
      await setCodeAnalyzed(cand, '#include <limits>\nint main() {  }');
      await cand.keyboard.press('ArrowLeft');
      await cand.keyboard.press('ArrowLeft');
      await cand.keyboard.type('cout', { delay: 100 });
      await cand.waitForFunction(
        () => document.querySelector('.suggest-widget .monaco-list-row.focused')?.textContent.includes('std::cout'),
        { timeout: 30000 },
      );
      await cand.keyboard.press('Escape');
      step('cpp completion while typing (clangd)');
      await setCodeAnalyzed(cand, 'int main() { undeclared_fn(); }');
      await cand.waitForSelector('.squiggly-error', { timeout: 30000 });
      step('cpp diagnostics (clangd)');
      await setCodeAnalyzed(cand, 'int main() { fpri');
      await cand.keyboard.down('Control');
      await cand.keyboard.press('Space');
      await cand.keyboard.up('Control');
      await cand.waitForFunction(
        () => document.querySelector('.suggest-widget .monaco-list-row.focused')?.textContent.includes('fprintf'),
        { timeout: 30000 },
      );
      await cand.keyboard.press('Enter');
      await iv.waitForFunction(() => editorText().includes('#include <cstdio>') || editorText().includes('#include <stdio.h>'));
      step('cpp header insertion (clangd)');
      await setCodeAnalyzed(cand, '#include <vector>\nint main() { std::vector<int> v{1, 2, 3}; }');
      if (await cand.evaluate(() => editorText().includes('[0]='))) throw new Error('inlay hints shown by default');
      await toggleSetting(cand, 'inlay-hints');
      await cand.waitForFunction(() => editorText().includes('[0]='), { timeout: 30000 });
      await toggleSetting(cand, 'inlay-hints');
      step('inlay hints off by default, on via settings');
    } else {
      console.log('- clangd not built, skipping its checks');
    }
    await runCase(cand, iv, 'cpp', `${CPP}int main() { std::vector<int> v(3); return v[1000]; }`, 'vector[] index out of bounds');
    // comments (even commented-out includes) and spacing among the includes keep the same precompiled header
    const spaced = CPP.replace('#include <stdexcept>\n', '\n// #include <map>\n#  include<stdexcept>  // runtime_error\n');
    await runCase(cand, iv, 'cpp', `${spaced}\nint main() { std::puts("same"); }`, 's, precompiled headers');

    await cand.click('#flags', { count: 3 });
    await cand.keyboard.type('-std=c++26 -Wall -Werror');
    await cand.keyboard.press('Enter');
    await iv.waitForFunction(() => document.querySelector('#flags').value.includes('-Werror'));
    step('flags synced');
    await runCase(iv, cand, 'cpp', 'int main() { int unused; }', '> clang++ -std=c++26 -Wall -Werror main.cpp\n');
    await iv.waitForFunction(() => document.querySelector('#output').textContent.includes('[compilation failed]'));
    step('flags applied');
    await runCase(cand, iv, 'c', null, 'Hello from C\n');
    // after C++'s clangd ran, so its stdlib index would have leaked
    if (hasClangd) {
      await setCodeAnalyzed(cand, 'int main(void) { mallo', 120000);
      await cand.keyboard.down('Control');
      await cand.keyboard.press('Space');
      await cand.keyboard.up('Control');
      await cand.waitForFunction(
        () => document.querySelector('.suggest-widget .monaco-list-row.focused')?.textContent.includes('malloc'),
        { timeout: 30000 },
      );
      if (await cand.evaluate(() => document.querySelector('.suggest-widget').textContent.includes('std::'))) throw new Error('C++ symbols offered in C');
      await cand.keyboard.press('Enter');
      await iv.waitForFunction(() => editorText().includes('#include <stdlib.h>'));
      step('c header insertion (clangd), no C++ symbols');
    }
    await runCase(cand, iv, 'c', 'int main(void) { return x; }', '[compilation failed]');
    await runCase(cand, iv, 'c', '#include <stdio.h>\nint main(void) { puts("bye"); return 7; }', 'bye');
    await iv.waitForFunction(() => document.querySelector('#run-status').textContent.startsWith('Exit 7'));
    step('exit code shared');
    await runCase(cand, iv, 'c', '#include <stdlib.h>\n__attribute__((noinline)) void f(void) { abort(); }\nint main(void) { f(); }', '[Aborted]\n    at f\n    at main\n');
    await runCase(cand, iv, 'c', '#include <stdio.h>\nint main(int argc, char** argv) { int* p = argc > 5 ? &argc : 0; printf("%d", *p); }', 'main.c:2:79: runtime error: load of null pointer of type \'int\'');
    await runCase(cand, iv, 'c', 'int f(int n) { return f(n + 1) + 1; }\nint main(void) { return f(0); }', '[Crashed: Maximum call stack size exceeded]');
    await runCase(cand, iv, 'c', '#include <pthread.h>\n#include <stdio.h>\nvoid *f(void *a) { int x = 2147483647; x += (int)(long)a; return 0; }\nint main(void) { pthread_t t; pthread_create(&t, 0, f, (void *)1); pthread_join(t, 0); puts("not reached"); }', 'main.c:3:42: runtime error: signed integer overflow\n\n[Aborted]\n');
    await runCase(cand, iv, 'c', '#include <pthread.h>\n#include <stdio.h>\nvoid *f(void *a) { for (;;); return a; }\nint main(void) { pthread_t t; pthread_create(&t, 0, f, 0); puts("main returns"); }', 'main returns');
    await runCase(cand, iv, 'c', '#include <stdio.h>\nint main(void) { FILE *f = fopen("a.txt", "r"); printf("%s ", f ? "stale" : "fresh"); f = fopen("a.txt", "w"); fputs("filed", f); fclose(f); char s[8]; f = fopen("a.txt", "r"); fscanf(f, "%7s", s); printf("%s %s\\n", s, fopen("/tmp/b", "w") ? "tmp" : "-"); }', 'fresh filed tmp');
    await runCase(cand, iv, 'c', null, 'fresh filed tmp'); // a second run starts empty again
    await runCase(cand, iv, 'c', '#include <fcntl.h>\n#include <stdio.h>\n#include <sys/mman.h>\nint main(void) { FILE *f = fopen("m.txt", "w"); fputs("mapped", f); fclose(f); char *p = mmap(0, 6, PROT_READ, MAP_PRIVATE, open("m.txt", O_RDONLY), 0); printf("%.6s\\n", p); }', 'mapped\n');
    await runCase(cand, iv, 'c', '#include <signal.h>\n#include <stdio.h>\n#include <time.h>\nstatic void h(int s) { printf("signal %d ", s); }\nint main(void) { signal(SIGINT, h); raise(SIGINT); printf("clock %s\\n", clock() >= 0 ? "ok" : "-"); }', 'signal 2 clock ok');
    await runCase(cand, iv, 'c', '#include <pthread.h>\n#include <stdio.h>\nvoid *f(void *a) { puts(fopen("x", "w") ? "opened" : "failed"); return a; }\nint main(void) { pthread_t t; pthread_create(&t, 0, f, 0); pthread_join(t, 0); }', '[file I/O is only available on the main thread]\nfailed');
    await runCase(cand, iv, 'c', '#include <stdio.h>\n#include <string.h>\nint main(void) { char big[1 << 20]; memset(big, 1, sizeof big); printf("%d", big[12345]); }', '1');
    await runCase(cand, iv, 'c', '#include <stdio.h>\n#include <string.h>\nint main(void) { char big[16 << 20]; memset(big, 1, sizeof big); printf("%d", big[12345]); }', '[Segmentation fault]');
    await iv.waitForFunction(() => document.querySelector('#run-status').textContent.startsWith('Exit 139'));
  } else {
    console.log('- C/C++ skipped (npm run e2e:full)');
  }

  await cand.click('.tab[data-tab=input]');
  await cand.type('#args', 'a "b c"');
  await cand.type('#stdin', '3\n4\n');
  await iv.waitForFunction(() => document.querySelector('.tab[data-tab=input]').textContent === 'Input •');
  step('input synced');
  await iv.waitForFunction(() => document.querySelector('#input').offsetParent === null);
  const box = await (await iv.$('#splitter')).boundingBox();
  await iv.mouse.move(box.x + 2, box.y + box.height / 2);
  await iv.mouse.down();
  await iv.mouse.move(400, box.y + box.height / 2, { steps: 5 });
  await iv.mouse.up();
  await iv.waitForFunction(() => Math.abs(document.querySelector('#left').getBoundingClientRect().width - 400) < 10);
  step('splitter resizes panes');
  await runCase(iv, cand, 'python', 'import sys; print(sys.argv[1:], sum(int(l) for l in sys.stdin))', "['a', 'b c'] 7");
  if (full) await runCase(iv, cand, 'c', '#include <stdio.h>\nint main(int argc, char **argv) { int a, b; scanf("%d %d", &a, &b); printf("%d%s%d\\n", argc, argv[2], a + b); }', '3b c7');
  await runCase(iv, cand, 'ts', 'console.log(process.argv.slice(2), Number(prompt()) + Number(prompt()), prompt())', '["a","b c"] 7 null');

  const stray = await open('expired link', undefined, new URL('AAAAAAAAAAAAAAAAAAAAAA', url).href);
  if (await stray.$eval('#login-form', (e) => e.offsetParent !== null)) throw new Error('room page shows the login');
  await stray.type('#join-form input', 'Lost');
  await stray.click('#join-form button');
  await stray.waitForFunction(() => document.querySelector('#landing-error').textContent.includes('expired'));
  step('unknown room link: expired');

  const demo = await open('demo');
  await demo.click('#demo');
  await demo.waitForSelector('#pad:not([hidden])');
  await demo.waitForFunction(() => [...document.querySelectorAll('.participant')].map((p) => p.textContent).join() === 'Demo (you)');
  step('demo mode: a private pad');
  await runCase(demo, demo, 'python', null, 'Hello from Python'); // the seeded template, run with no server room
  step('demo runs code');
  await Promise.all([demo.waitForNavigation(), demo.click('#leave')]);
  await demo.waitForSelector('#front:not([hidden])');
  if (await demo.$eval('#landing-error', (e) => e.textContent)) throw new Error('leaving the demo showed a session-lost notice');
  step('leave demo');

  if (process.env.SCREENSHOT) await iv.screenshot({ path: process.env.SCREENSHOT });

  iv.once('dialog', (d) => d.accept());
  await iv.click('#end');
  await cand.waitForFunction(() => document.querySelector('#waiting-text').textContent === 'The interview has ended.');
  await iv.waitForFunction(() => document.querySelectorAll('.participant').length === 1);
  step('end interview kicks the candidate');

  await Promise.all([cand.waitForNavigation(), cand.click('#front-page')]);
  await cand.waitForSelector('#front:not([hidden])');
  step('ended candidate can go back to the front page');

  const iv2 = await open('second interviewer');
  await iv2.click('summary');
  await iv2.type('#login-form input[name=password]', password);
  await iv2.click('#login-form button');
  await iv2.waitForFunction(() => document.querySelector('.participant')?.textContent === 'Interviewer (you)');
  const room2 = iv2.url();
  const cand2 = await open('second candidate', undefined, room2);
  await cand2.type('#join-form input', 'Bo');
  await cand2.click('#join-form button');
  await iv2.waitForSelector('#requests-dialog[open] .request button');
  await iv2.click('.request button');
  await cand2.waitForFunction(() => document.querySelector('.participant')?.textContent);
  iv2.once('dialog', (d) => d.accept());
  await Promise.all([iv2.waitForNavigation(), iv2.click('#leave')]);
  await iv2.waitForSelector('#front:not([hidden])');
  await stray.goto(room2);
  await stray.type('#join-form input', 'Lost');
  await stray.click('#join-form button');
  await stray.waitForFunction(() => document.querySelector('#landing-error').textContent.includes('expired'));
  await cand2.waitForFunction(() => document.querySelector('#waiting-text').textContent === 'The interview has ended.');
  step('interviewer leaving deletes the room, ending it for the candidate');

  if (server) {
    const stopped = new Promise((resolve) => server.once('exit', resolve));
    process.kill(-server.pid, 'SIGKILL'); // a graceful stop would wait for open long polls
    await stopped;
    await iv.waitForSelector('#offline:not([hidden])');
    step('disconnect banner shown');
    await startServer();
    await iv.waitForFunction(() => document.querySelector('#landing-error').textContent.includes('session ended'), { timeout: 15000 });
    step('lost session after server restart sends back to login');
  }
} catch (e) {
  for (const [label, page] of pages) {
    const dump = await page.evaluate(() => [document.querySelector('#run-status')?.textContent, document.querySelector('#output')?.textContent]);
    console.log(`[${label}] status: ${dump[0]}\n[${label}] output: ${dump[1]}`);
  }
  throw e;
} finally {
  await browser.close();
  server?.kill();
}
