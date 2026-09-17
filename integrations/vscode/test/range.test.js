'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { ignoreDocumentEvent, rebaseRange } = require('../range');

test('rebases an inward-affinity tracked range', () => {
  assert.deepEqual(
    rebaseRange({ start: 3, end: 7 }, [{ rangeOffset: 1, rangeLength: 0, text: '++' }], 11),
    { start: 5, end: 9 },
  );
  assert.deepEqual(
    rebaseRange({ start: 3, end: 7 }, [{ rangeOffset: 3, rangeLength: 0, text: '++' }], 11),
    { start: 5, end: 9 },
  );
  assert.deepEqual(
    rebaseRange({ start: 3, end: 7 }, [{ rangeOffset: 7, rangeLength: 0, text: '++' }], 11),
    { start: 3, end: 7 },
  );
  assert.deepEqual(
    rebaseRange({ start: 3, end: 7 }, [{ rangeOffset: 5, rangeLength: 1, text: 'XYZ' }], 11),
    { start: 3, end: 9 },
  );
  assert.deepEqual(
    rebaseRange(
      { start: 5, end: 9 },
      [
        { rangeOffset: 1, rangeLength: 1, text: '' },
        { rangeOffset: 10, rangeLength: 0, text: '!' },
      ],
      10,
    ),
    { start: 4, end: 8 },
  );
});

test('ignores metadata and delayed companion events without hiding user edits', () => {
  const expected = [
    { uri: 'file:///remote.py', rangeOffset: 10, rangeLength: 1, text: '传' },
    { uri: 'file:///remote.py', rangeOffset: 10, rangeLength: 1, text: '传入' },
  ];

  assert.equal(ignoreDocumentEvent(expected, 'file:///remote.py', []), true);
  assert.equal(ignoreDocumentEvent(expected, 'file:///remote.py', [
    { rangeOffset: 10, rangeLength: 1, text: '传' },
  ]), true);
  assert.equal(ignoreDocumentEvent(expected, 'file:///remote.py', [
    { rangeOffset: 11, rangeLength: 0, text: '!' },
  ]), false);
  assert.deepEqual(expected, [
    { uri: 'file:///remote.py', rangeOffset: 10, rangeLength: 1, text: '传入' },
  ]);
});
