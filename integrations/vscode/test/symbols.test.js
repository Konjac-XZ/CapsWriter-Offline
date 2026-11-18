'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const {
  MAX_BATCH_BYTES,
  MAX_TARGETED_SYMBOLS,
  chunkSymbolRecords,
  collectTargetedSymbolResults,
  createTargetedSymbolQueryPool,
  identifierStyle,
  namingStyleProfile,
  normalizeSymbolRecords,
  selectTargetedSymbolRecords,
  startTargetedSymbolQuery,
  workspaceSymbolQueries,
  workspaceSymbolRecallQueries,
} = require('../symbols');

test('normalizes, flattens, and deduplicates IDE symbols', () => {
  const uri = { toString: () => 'vscode-remote://ssh/project/main.py' };
  const records = normalizeSymbolRecords(
    [
      { name: 'run_low_level_round', kind: 11, location: { uri } },
      { name: 'run_low_level_round', kind: 11, location: { uri } },
      { name: 'not a code symbol', kind: 12, location: { uri } },
    ],
    [{
      uri: uri.toString(),
      items: [{ name: 'Snapshot2D', kind: 5, children: [{ name: 'create', kind: 6 }] }],
    }],
  );

  assert.deepEqual(records, [
    ['run_low_level_round', 11, uri.toString()],
    ['Snapshot2D', 5, uri.toString()],
    ['create', 6, uri.toString()],
  ]);
});

test('chunks compact symbol records below the wire budget', () => {
  const records = Array.from({ length: 2000 }, (_, index) => [
    `symbol_${index}`,
    11,
    `file:///workspace/module_${index}.py`,
  ]);
  const batches = chunkSymbolRecords(records, 4096);

  assert.ok(batches.length > 1);
  assert.ok(batches.every((batch) => Buffer.byteLength(batch, 'utf16le') <= 4096));
  assert.deepEqual(batches.flatMap((batch) => JSON.parse(batch)), records);
  assert.equal(MAX_BATCH_BYTES, 128 * 1024);
});

test('extracts bounded spoken identifier queries from mixed Chinese text', () => {
  assert.deepEqual(
    workspaceSymbolQueries(
      '调用 Register Validator Controller Tools，然后执行 restore snapshot 和 x',
    ),
    [
      'Register Validator Controller Tools',
      'register_validator_controller_tools',
      'registerValidatorControllerTools',
      'register-validator-controller-tools',
      'restore snapshot',
      'restore_snapshot',
      'restoreSnapshot',
      'restore-snapshot',
    ],
  );
  assert.ok(
    workspaceSymbolQueries('register low-level runtime tools')
      .includes('register_low_level_runtime_tools'),
  );
  assert.equal(
    workspaceSymbolQueries('run low level round', 2, ['pascal'])[1],
    'RunLowLevelRound',
  );
});

test('infers the dominant identifier naming styles', () => {
  assert.equal(identifierStyle('run_low_level_round'), 'snake');
  assert.equal(identifierStyle('runLowLevelRound'), 'camel');
  assert.equal(identifierStyle('RunLowLevelRound'), 'pascal');
  assert.equal(identifierStyle('run-low-level-round'), 'kebab');
  assert.deepEqual(namingStyleProfile([
    ['one_two', 0, 'file:///a'],
    ['three_four', 0, 'file:///a'],
    ['fiveSix', 0, 'file:///a'],
  ]), [['snake', 2], ['camel', 1]]);
});

test('uses broad language-service recall and bounds the returned candidate scale', () => {
  const queries = workspaceSymbolRecallQueries('if overflow retry candidate');
  assert.ok(queries.includes('overflow'));
  assert.ok(queries.includes('retry'));
  assert.ok(queries.includes('candidate'));
  assert.ok(queries.length <= 12);
  assert.equal(MAX_TARGETED_SYMBOLS, 256);
});

test('probes each focused phrase before falling back to individual words', () => {
  const queries = workspaceSymbolRecallQueries(
    'v data reader entry write\nbuild cached workspace symbol context for request',
  );
  assert.equal(queries[0], 'v_dataReaderEntryWrite');
  assert.equal(queries[1], 'build_cached_workspace_symbol_context_for_request');
  assert.ok(queries.length <= 12);
});

test('keeps explicitly spoken separators in the first provider spelling', () => {
  const queries = workspaceSymbolRecallQueries('v_data reader entry write\nread-data state');
  assert.deepEqual(queries.slice(0, 2), ['v_dataReaderEntryWrite', 'read-dataState']);
});

test('preserves verbatim punctuation in literal provider queries', () => {
  const names = ['foo.bar', '_build', 'build_', '$finish', 'reader-state', 'writer-state', '.NET', 'std..build', 'build..'];
  assert.deepEqual(workspaceSymbolRecallQueries(names.join('\n')).slice(0, names.length), names);
});

test('reserves broad probes when multiple structured phrases fill the query budget', () => {
  const phrases = [
    'alpha dispatch beta worker pool sync',
    'alpha dispatch beta',
    'worker pool sync',
    'alpha dispatch',
    'beta worker pool sync',
    'alpha dispatch beta worker',
  ];
  const queries = workspaceSymbolRecallQueries(phrases.join('\n'));
  assert.equal(queries.length, 12);
  assert.ok(queries.includes('alpha_dispatch'));
  assert.ok(queries.includes('beta_worker_pool_sync'));
  assert.ok(queries.includes('dispatch'));
});

test('shares the targeted result budget and preserves a specific late provider result', () => {
  const uri = { toString: () => 'file:///test.c' };
  const symbol = (name) => ({ name, kind: 11, location: { uri } });
  const broad = Array.from({ length: 300 }, (_, index) => symbol(`reader${index}`));
  const results = selectTargetedSymbolRecords(
    ['reader', 'v_dataReaderEntryWrite'],
    [broad, [...broad, symbol('v_dataReaderEntryWrite'), symbol('other')]],
    3,
  );
  assert.equal(results[0][0], 'v_dataReaderEntryWrite');
  assert.equal(results.length, 3);

  const balanced = selectTargetedSymbolRecords(
    ['first', 'second'],
    [broad, [symbol('another_candidate')]],
    2,
  );
  assert.deepEqual(balanced.map(([name]) => name), ['reader0', 'another_candidate']);
});

test('preserves a late literal spelling alongside a broad exact name', () => {
  const symbol = (name, index) => ({
    name, kind: 11, location: { uri: { toString: () => `file:///test${index}.c` } },
  });
  const broad = Array.from({ length: 500 }, (_, index) => symbol('reader', index));
  const records = selectTargetedSymbolRecords(
    ['reader', 'reader-state', 'reader_state'],
    [broad, [...broad, symbol('reader_state', 0), symbol('reader-state', 1)]],
    3,
  );
  assert.deepEqual(records.map(([name]) => name), ['reader', 'reader-state', 'reader_state']);
});

test('reserves case-insensitive written punctuation over compact matches', () => {
  const symbol = (name) => ({
    name, kind: 11, location: { uri: { toString: () => 'file:///test.c' } },
  });
  const broad = Array.from({ length: 400 }, (_, index) => symbol(`broad${index}`));
  const records = selectTargetedSymbolRecords(
    ['runtime.config'],
    [[symbol('RuntimeConfig'), ...broad, symbol('Runtime.Config')]],
  );
  assert.equal(records[0][0], 'Runtime.Config');
});

test('bounds raw provider scans and reply size for oversized result sets', () => {
  const item = (name) => ({
    name, kind: 11, location: { uri: { toString: () => 'file:///' + 'a'.repeat(4000) } },
  });
  let visited = 0;
  const largeResult = new Proxy(Array.from({ length: 40000 }, (_, i) => item(`reader${i}`)), {
    get(records, key) {
      if (typeof key === 'string' && /^\d+$/.test(key)) visited += 1;
      return records[key];
    },
  });
  const selected = selectTargetedSymbolRecords(['never_present'], [largeResult]);
  assert.ok(visited <= 2 * 32768);
  assert.ok(selected.length > 0);
  assert.ok(Buffer.byteLength(JSON.stringify(selected), 'utf16le') <= MAX_BATCH_BYTES);
});

test('delivers completed variants by the deadline even when a provider stalls', async () => {
  const results = await collectTargetedSymbolResults(
    [
      startTargetedSymbolQuery(() => ['exact match']),
      startTargetedSymbolQuery(() => new Promise(() => {})),
      startTargetedSymbolQuery(() => { throw new Error('provider failed'); }),
    ],
    20,
  );
  assert.deepEqual(results, [['exact match'], [], []]);
  assert.deepEqual(
    await collectTargetedSymbolResults([startTargetedSymbolQuery(() => ['different'])], 20),
    [['different']],
  );
});

test('retries the same query after its reply deadline while the old command remains accounted for', async () => {
  let time = 0;
  let responsive = false;
  const calls = [];
  const plan = createTargetedSymbolQueryPool((query) => {
    calls.push(query);
    return responsive ? [query] : new Promise(() => {});
  }, 8, () => time);
  const initial = plan(['reader_state'], 20);
  assert.equal(plan(['reader_state'], 20).get('reader_state'), initial.get('reader_state'));
  await Promise.resolve();

  time = 30;
  responsive = true;
  const retry = plan(['reader_state'], 20);
  assert.notEqual(retry.get('reader_state'), initial.get('reader_state'));
  assert.deepEqual(await collectTargetedSymbolResults([...retry.values()], 20), [['reader_state']]);
  assert.deepEqual(calls, ['reader_state', 'reader_state']);
});

test('recovers using reserved slots without losing track of outstanding commands', async () => {
  let time = 0;
  let responsive = false;
  let outstanding = 0;
  let peakOutstanding = 0;
  const plan = createTargetedSymbolQueryPool((query) => {
    outstanding += 1;
    peakOutstanding = Math.max(peakOutstanding, outstanding);
    if (!responsive) return new Promise(() => {});
    outstanding -= 1;
    return [query];
  }, 8, () => time);
  const stale = plan(Array.from({ length: 6 }, (_, i) => `stale-${i}`), 20);
  assert.equal(stale.size, 6);
  assert.equal(plan(['too-early'], 20).size, 0);
  await Promise.resolve();

  time = 30;
  const failedProbe = plan(['stalled-probe', 'blocked'], 20);
  assert.deepEqual([...failedProbe.keys()], ['stalled-probe']);
  assert.equal(plan(['cooled-down'], 20).size, 0);
  await Promise.resolve();

  time = 1100;
  responsive = true;
  const recovery = plan(['recovered', 'still-bounded'], 20);
  assert.deepEqual([...recovery.keys()], ['recovered']);
  assert.deepEqual(await collectTargetedSymbolResults([...recovery.values()], 20), [['recovered']]);
  const next = plan(['next', 'bounded'], 20);
  assert.deepEqual(await collectTargetedSymbolResults([...next.values()], 20), [['next']]);
  assert.equal(outstanding, 7);
  assert.equal(peakOutstanding, 8);
});

test('a newer successful probe lets other variants use free recovery slots', async () => {
  let time = 0;
  let responsive = false;
  const plan = createTargetedSymbolQueryPool(
    (query) => responsive ? [query] : new Promise(() => {}),
    16,
    () => time,
  );
  const stale = plan(Array.from({ length: 12 }, (_, i) => `stale-${i}`), 20);
  assert.equal(stale.size, 12);
  await Promise.resolve();

  time = 30;
  assert.deepEqual([...plan(['old-probe'], 20).keys()], ['old-probe']);
  await Promise.resolve();
  time = 1100;
  responsive = true;
  const recovery = plan(['new-probe'], 20);
  assert.deepEqual(await collectTargetedSymbolResults([...recovery.values()], 20), [['new-probe']]);

  const variants = plan(['first', 'second', 'third', 'beyond-cap'], 20);
  assert.deepEqual([...variants.keys()], ['first', 'second', 'third']);
  assert.deepEqual(await collectTargetedSymbolResults([...variants.values()], 20), [
    ['first'], ['second'], ['third'],
  ]);
});
