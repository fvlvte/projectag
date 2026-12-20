// Run a single, unfiltered cargo test --lib command in independent processes.
import { execFile } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify, stripVTControlCharacters } from 'node:util';

const [size, command, ...args] = process.argv.slice(2);
const count = Number(size);
const execute = promisify(execFile);

async function run(extra, env = process.env) {
  // Keep compiler diagnostics, assertion payloads and file contents out of public logs.
  const result = await execute(command, [...args, ...extra], { env, maxBuffer: 16 * 1024 * 1024 })
    .catch(error => error);
  return {
    success: !(result instanceof Error),
    lines: stripVTControlCharacters(result.stdout ?? '').split(/\r?\n/).map(line => line.trim()).filter(Boolean),
  };
}

function filters(names, all) {
  if (process.platform !== 'win32' || names.join(' ').length < 30000) return ['--exact', ...names];

  // CreateProcess limits the whole command to 32767 UTF-16 units. For large
  // Windows runs only, use a short substring per name that cannot match any
  // test outside this selection. Reject a list we cannot represent exactly.
  const selected = new Set(names);
  const others = all.filter(name => !selected.has(name)).join('\n');
  function fragment(name) {
    for (let length = Math.min(8, name.length); length <= name.length; length++) {
      for (let i = name.length - length; i >= 0; i--) {
        const candidate = name.slice(i, i + length);
        if (!others.includes(candidate)) return candidate;
      }
    }
    throw new Error('Cannot shorten this exact selection on Windows');
  }
  return [...new Set(names.map(fragment))];
}

async function part(selection) {
  const dir = await mkdtemp(join(tmpdir(), 'libtest-'));
  try {
    return await run(['--', '--test-threads=1', ...selection], {
      ...process.env, TMPDIR: dir, TMP: dir, TEMP: dir,
    });
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}

async function main() {
  if (!Number.isSafeInteger(count) || count < 1 || !command || !args.includes('--lib') || args.includes('--')) {
    throw new Error('Usage: node run-test-partitions.mjs COUNT cargo test ... --lib');
  }
  if (!(await run(['--no-run'])).success) throw new Error('Test build failed');
  const listing = await run(['--', '--list', '--format', 'terse']);
  if (!listing.success) throw new Error('Test listing failed');
  const names = listing.lines.map(line => {
    const match = /^(.+): test$/.exec(line);
    if (!match) throw new Error('Unexpected libtest listing');
    return match[1];
  }).sort();
  if (!names.length) throw new Error('Empty test listing');
  if (new Set(names).size !== names.length || names.length < count) throw new Error('Invalid test partition coverage');

  // Keep tests using the same module's fixtures serial whenever possible.
  // Sorted names and first-smallest tie breaking make this listing-order independent.
  const modules = new Map();
  for (const name of names) {
    const key = name.split('::').slice(0, -1).join('::');
    if (!modules.has(key)) modules.set(key, []);
    modules.get(key).push(name);
  }
  const groups = modules.size >= count ? modules.values() : names.map(name => [name]);
  const parts = Array.from({ length: count }, () => []);
  for (const group of groups) {
    const smallest = parts.reduce((a, b) => a.length <= b.length ? a : b);
    smallest.push(...group);
  }
  const selections = parts.map(group => filters(group, names));
  const results = await Promise.all(selections.map(part));
  let total = 0;
  for (const [i, { success, lines }] of results.entries()) {
    const selected = parts[i].length;
    console.log(`Part ${i + 1}/${count}: ${selected} selected`);
    for (const line of lines) {
      const test = /^test \S+ (?:- should panic )?\.\.\. (?:ok|ignored|FAILED)(?=,|$)/.exec(line);
      if (test) console.log(test[0]);
    }
    // A test can launch a child libtest which prints its own summary first.
    const last = lines.findLast(line => line.startsWith('test result:'));
    const summary = /^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;/.exec(last);
    if (summary) console.log(summary[0]);
    if (!success || !summary || summary[1] !== 'ok' || Number(summary[3]) !== 0 ||
        Number(summary[2]) + Number(summary[4]) !== selected) {
      console.error(`Part ${i + 1} failed or did not account for ${selected} tests`);
      process.exitCode = 1;
    } else {
      total += selected;
    }
  }
  if (total !== names.length) throw new Error(`Accounted for ${total} of ${names.length} listed tests`);
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
