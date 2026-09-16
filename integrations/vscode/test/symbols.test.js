'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const {
  MAX_BATCH_BYTES,
  MAX_TARGETED_SYMBOLS,
  chunkSymbolRecords,
  identifierStyle,
  namingStyleProfile,
  normalizeSymbolRecords,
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
