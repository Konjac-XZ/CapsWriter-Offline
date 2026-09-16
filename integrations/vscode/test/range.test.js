'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { rebaseRange } = require('../range');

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
