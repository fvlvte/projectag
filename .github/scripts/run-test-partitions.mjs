// Run a single, unfiltered cargo test --lib command in independent processes.
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify, stripVTControlCharacters } from 'node:util';

const [size, command, ...args] = process.argv.slice(2);
const count = Number(size);
const execute = promisify(execFile);
const writeStdout = promisify(process.stdout.write.bind(process.stdout));
const writeStderr = promisify(process.stderr.write.bind(process.stderr));

function lines(stdout) {
  return stripVTControlCharacters(stdout.toString()).split(/\r?\n/).map(line => line.trim()).filter(Boolean);
}

async function run(program, argv, env) {
  try {
    const output = await execute(program, argv, { env, encoding: 'buffer', maxBuffer: 16 * 1024 * 1024 });
    return { ...output, success: true };
  } catch (error) {
    return { stdout: error.stdout ?? '', stderr: error.stderr?.length ? error.stderr : error.message + '\n', success: false };
  }
}

async function prepare(extra, stage) {
  const result = await run(command, [...args, ...extra], process.env);
  await writeStderr(result.stderr);
  if (!result.success) {
    await writeStdout(result.stdout);
    throw new Error('Test ' + stage + ' failed');
  }
  return result.stdout;
}

const powershell = ['-NoProfile', '-NonInteractive', '-Command'];

// Give each cargo process and its descendants a disjoint share of the CPUs
// already assigned to this job. Never widen a runner's affinity mask.
async function cpuMasks() {
  let allowed;
  if (process.platform === 'linux') {
    const status = await readFile('/proc/self/status', 'utf8');
    const hex = status.match(/^Cpus_allowed:\s+([\da-f,]+)/mi)[1];
    allowed = BigInt('0x' + hex.replaceAll(',', ''));
  } else if (process.platform === 'win32') {
    const result = await execute('powershell.exe', [...powershell, '[Diagnostics.Process]::GetCurrentProcess().ProcessorAffinity.ToInt64()']);
    allowed = BigInt.asUintN(64, BigInt(result.stdout.trim()));
  } else {
    return [];
  }
  const bits = [];
  for (let bit = 1n; bit <= allowed; bit <<= 1n) {
    if (allowed & bit) bits.push(bit);
  }
  if (bits.length < count) return [];
  const masks = Array(count).fill(0n);
  bits.forEach((bit, i) => { masks[Math.floor(i * count / bits.length)] |= bit; });
  return masks;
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

async function part(selection, mask) {
  const dir = await mkdtemp(join(tmpdir(), 'libtest-'));
  try {
    const argv = [...args, '--', '--test-threads=1', ...selection];
    const env = { ...process.env, TMPDIR: dir, TMP: dir, TEMP: dir };
    if (!mask) return await run(command, argv, env);
    if (process.platform === 'linux') {
      return await run('taskset', ['0x' + mask.toString(16), command, ...argv], env);
    }
    // Pass argv as data, never as PowerShell source. Only this child changes affinity.
    // Match execFile's native Cargo executable. PowerShell can otherwise
    // select cargo.cmd, whose cmd.exe limit is only 8191 characters.
    const program = command === 'cargo' ? 'cargo.exe' : command;
    env.PARTITION_COMMAND = JSON.stringify({ program, argv, mask: BigInt.asIntN(64, mask).toString() });
    return await run('powershell.exe', [...powershell, `
      $ErrorActionPreference = 'Stop'
      $job = ConvertFrom-Json $env:PARTITION_COMMAND
      Remove-Item Env:PARTITION_COMMAND
      [Diagnostics.Process]::GetCurrentProcess().ProcessorAffinity = [long]$job.mask
      $arguments = $job.argv
      & $job.program @arguments
      exit $LASTEXITCODE
    `], env);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}

async function main() {
  if (!Number.isSafeInteger(count) || count < 1 || !command || !args.includes('--lib') || args.includes('--')) {
    throw new Error('Usage: node run-test-partitions.mjs COUNT cargo test ... --lib');
  }
  await prepare(['--no-run'], 'build');
  const listing = await prepare(['--', '--list', '--format', 'terse'], 'listing');
  const names = lines(listing).map(line => {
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
  const masks = await cpuMasks();
  const results = await Promise.all(selections.map((selection, i) => part(selection, masks[i])));
  let total = 0;
  for (const [i, { success, stdout, stderr }] of results.entries()) {
    const selected = parts[i].length;
    console.log(`Part ${i + 1}/${count}: ${selected} selected`);
    await writeStdout(stdout);
    await writeStderr(stderr);
    // A test can launch a child libtest which prints its own summary first.
    const last = lines(stdout).findLast(line => line.startsWith('test result:'));
    const summary = /^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;/.exec(last);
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
