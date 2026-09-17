'use strict';

function rebaseRange(range, changes, newDocumentLength) {
  let documentLength = newDocumentLength - changes.reduce(
    (total, change) => total + change.text.length - change.rangeLength,
    0,
  );
  let current = { start: range.start, end: Math.max(range.start, range.end) };

  for (const change of [...changes].sort((left, right) => right.rangeOffset - left.rangeOffset)) {
    const oldStart = change.rangeOffset;
    const oldEnd = oldStart + change.rangeLength;
    const delta = change.text.length - change.rangeLength;
    documentLength += delta;
    const shifted = (position) => Math.max(0, Math.min(position + delta, documentLength));

    if (oldStart === oldEnd) {
      if (oldStart <= current.start) {
        current = { start: shifted(current.start), end: shifted(current.end) };
      } else if (oldStart < current.end) {
        current.end = shifted(current.end);
      }
    } else if (oldEnd <= current.start) {
      current = { start: shifted(current.start), end: shifted(current.end) };
    } else if (oldStart < current.end) {
      const start = oldStart <= current.start ? oldStart : current.start;
      const end = oldEnd >= current.end ? oldStart + change.text.length : shifted(current.end);
      current = { start, end };
    }
    current.start = Math.min(current.start, documentLength);
    current.end = Math.min(Math.max(current.start, current.end), documentLength);
  }
  return current;
}

function ignoreDocumentEvent(expectedEdits, uri, changes) {
  if (changes.length === 0) {
    return true;
  }
  if (changes.length !== 1) {
    return false;
  }
  const change = changes[0];
  const index = expectedEdits.findIndex((edit) => (
    edit.uri === uri
    && edit.rangeOffset === change.rangeOffset
    && edit.rangeLength === change.rangeLength
    && edit.text === change.text
  ));
  if (index < 0) {
    return false;
  }
  expectedEdits.splice(index, 1);
  return true;
}

module.exports = { ignoreDocumentEvent, rebaseRange };
