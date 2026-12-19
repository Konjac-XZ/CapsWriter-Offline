'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { EventEmitter } = require('node:events');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { setImmediate: nextTurn } = require('node:timers/promises');
const { createEditorSession } = require('../editor');
const { PipeConnection, encodeFrame, OP, STATUS, MAX_TEXT_BYTES } = require('../pipe');

const sessionId = Buffer.alloc(16, 1);
const anotherId = Buffer.alloc(16, 2);

class Socket extends EventEmitter {
  frames = [];
  slow = false;
  write(frame) {
    this.frames.push({
      op: frame.readUInt16LE(6),
      id: frame.subarray(16, 32),
      revision: frame.readBigUInt64LE(8),
      status: frame.readUInt32LE(36),
      text: frame.toString('utf16le', 40),
    });
    return !this.slow;
  }
  destroy() {
    if (!this.destroyed) {
      this.destroyed = true;
      this.emit('close');
    }
  }
}

class Range {
  constructor(a, b) {
    this.start = Math.min(a, b);
    this.end = Math.max(a, b);
  }
}

class Selection extends Range {
  constructor(anchor, active) {
    super(anchor, active);
    this.anchor = anchor;
    this.active = active;
  }
}

function editorFixture(initial = '', caret = 0) {
  let text = initial;
  let edits = 0;
  const reads = [];
  const document = {
    uri: 'file:///test',
    version: 1,
    offsetAt: position => position,
    positionAt: offset => Math.min(offset, text.length),
    getText(range) {
      assert.ok(range, 'full document read');
      reads.push(range.end - range.start);
      return text.slice(range.start, range.end);
    },
  };
  const editor = {
    document,
    selections: [{}],
    selection: new Selection(caret, caret),
    setDecorations() {},
    async edit(apply) {
      edits++;
      apply({ replace(range, replacement) {
        const eol = document.eol === 2 ? '\r\n' : '\n';
        change(range.start, range.end - range.start, replacement.replace(/\r\n|\r|\n/g, eol));
      } });
      return true;
    },
  };
  const window = { activeTextEditor: editor, visibleTextEditors: [editor], state: { focused: true } };
  const socket = new Socket();
  const pipe = new PipeConnection(socket, frame => session.handle(frame));
  const session = createEditorSession({ window, Range, Selection }, pipe);
  socket.once('close', () => session.dispose());
  function change(rangeOffset, rangeLength, value) {
    text = text.slice(0, rangeOffset) + value + text.slice(rangeOffset + rangeLength);
    document.version++;
    session.onDocumentChanged({ document, contentChanges: [{ rangeOffset, rangeLength, text: value }] });
  }
  async function send(op, revision, value = '', status = 0, id = sessionId) {
    socket.emit('data', encodeFrame(op, id, revision, value, status));
    await pipe.dispatch;
    return socket.frames.at(-1);
  }
  return { window, editor, document, change, reads, socket, pipe, session, send,
    text: () => text, edits: () => edits };
}

test('Python and native wire samples decode even at one byte per read', async () => {
  const socket = new Socket();
  const decoded = [];
  const pipe = new PipeConnection(socket, frame => decoded.push(frame));
  const samples = readFileSync(join(__dirname, '../../../native/tsf_speech_tip/tests/tsf_v1.hex'), 'utf8')
    .trim().split(/\r?\n/).map(line => Buffer.from(line, 'hex'));
  for (const byte of Buffer.concat(samples)) socket.emit('data', Buffer.from([byte]));
  await pipe.dispatch;
  assert.equal(decoded.length, 2);
  assert.equal(decoded[0].text, '中🎤');
  assert.equal(decoded[1].status, 8);
  decoded.forEach((frame, i) => {
    assert.deepEqual(encodeFrame(frame.operation, frame.session, frame.revision, frame.text, frame.status), samples[i]);
  });
  socket.destroy();
});

test('a delayed edit and queued work cannot leak into a replacement connection', async () => {
  for (const reject of [false, true]) {
    const old = editorFixture();
    let complete;
    old.editor.edit = () => new Promise((resolve, fail) => {
      complete = () => reject ? fail(new Error('late edit')) : resolve(true);
    });
    old.socket.emit('data', Buffer.concat([
      encodeFrame(OP.BEGIN, sessionId, 1, 'old'),
      encodeFrame(OP.PING, sessionId, 2),
    ]));
    await nextTurn();
    old.socket.destroy();
    const fresh = editorFixture();
    await fresh.send(OP.BEGIN, 1, 'new', 0, anotherId);
    complete();
    await old.pipe.dispatch;
    assert.deepEqual(old.socket.frames, []);
    assert.equal(old.editor.selection.active, 0);
    assert.equal(fresh.socket.frames.length, 1);
    assert.equal(fresh.pipe.closed, false);
    assert.equal((await fresh.send(OP.REVISE, 2, 'updated', 0, anotherId)).status, STATUS.APPLIED);
    assert.equal(fresh.text(), 'updated');
    fresh.socket.destroy();
  }
});

test('query reservations bind a single editor, selection and session, even across focus return', async () => {
  for (const reason of ['editor', 'selection', 'version', 'session', 'blur']) {
    const f = editorFixture('abcdef', 3);
    assert.equal((await f.send(OP.QUERY_CONTEXT, 1, '', 1)).status, STATUS.APPLIED);
    if (reason === 'editor') f.window.activeTextEditor = { ...f.editor };
    if (reason === 'selection') f.editor.selection = new Selection(2, 2);
    if (reason === 'version') f.document.version++;
    if (reason === 'blur') {
      f.window.state.focused = false;
      f.session.onFocusChanged();
      f.window.state.focused = true;
    }
    const id = reason === 'session' ? anotherId : sessionId;
    assert.equal((await f.send(OP.BEGIN, 1, 'wrong', 0, id)).status, STATUS.NO_CONTEXT, reason);
    assert.equal((await f.send(OP.BEGIN, 1, 'again')).status, STATUS.NO_CONTEXT);
    assert.equal(f.edits(), 0);
    f.socket.destroy();
  }
});

test('a split view on the same document cannot revise or commit for its neighbor', async () => {
  const f = editorFixture('abc', 1);
  assert.equal((await f.send(OP.BEGIN, 1, 'draft')).status, STATUS.APPLIED);
  f.window.activeTextEditor = { ...f.editor, selection: new Selection(0, 0) };
  assert.equal((await f.send(OP.REVISE, 2, 'wrong')).status, STATUS.INACTIVE_SESSION);
  assert.equal((await f.send(OP.COMMIT, 3)).status, STATUS.INACTIVE_SESSION);
  assert.equal(f.text(), 'adraftbc');
  assert.equal((await f.send(OP.CANCEL, 4)).status, STATUS.APPLIED);
  assert.equal(f.text(), 'abc');
  f.socket.destroy();
});

test('a failed deferred document read stops tracking without interrupting control replies', async () => {
  const f = editorFixture();
  await f.send(OP.BEGIN, 1, 'draft');
  await f.send(OP.COMMIT, 2);
  f.change(2, 1, 'X');
  f.document.getText = () => { throw new Error('disposed'); };
  await nextTurn();
  assert.equal((await f.send(OP.PING, 4)).status, STATUS.APPLIED);
  assert.equal(f.socket.frames.filter(x => x.op === OP.TRACKING_SNAPSHOT).length, 1);
  f.socket.destroy();
});

test('a read-only query leaves the reserved edit valid, and cancel restores reversed selection', async () => {
  const f = editorFixture('你好🎤！');
  f.editor.selection = new Selection(4, 2);
  assert.equal((await f.send(OP.QUERY_CONTEXT, 1, '', 1)).text, 'CWCTX1\n2\n2\n1\n你好🎤！');
  await f.send(OP.QUERY_CONTEXT, 1, '', 0, anotherId);
  assert.equal((await f.send(OP.BEGIN, 1, 'draft')).status, STATUS.APPLIED);
  assert.equal((await f.send(OP.CANCEL, 2)).status, STATUS.APPLIED);
  assert.equal(f.text(), '你好🎤！');
  assert.deepEqual(f.editor.selection, new Selection(4, 2));
  f.socket.destroy();
});

test('a stalled reader gets ACKs first and one latest bounded snapshot after drain', async () => {
  const f = editorFixture('z'.repeat(2_000_000), 100_000);
  await f.send(OP.BEGIN, 1, 'hello');
  await f.send(OP.COMMIT, 2);
  assert.equal(f.socket.frames.at(-1).op, OP.TRACKING_SNAPSHOT);
  assert.equal(f.socket.frames.at(-1).status, 0);
  f.reads.length = 0;
  f.socket.slow = true;
  await f.send(OP.PING, 3);
  for (let i = 0; i < 100; i++) f.change(100_001, 1, i % 2 ? 'b' : 'a');
  await f.send(OP.PING, 4);
  await nextTurn();
  assert.equal(f.reads.length, 0);
  f.socket.slow = false;
  f.socket.emit('drain');
  await nextTurn();
  assert.equal(f.reads.length, 3);
  assert.ok(Math.max(...f.reads) <= 4096);
  assert.equal(f.socket.frames.at(-2).revision, 4n);
  const latest = f.socket.frames.at(-1);
  assert.equal(latest.op, OP.TRACKING_SNAPSHOT);
  assert.equal(latest.revision, 102n);
  assert.equal(latest.status, 1);
  assert.ok(latest.text.includes('hbllo'));
  assert.equal(f.socket.frames.filter(item => item.op === OP.TRACKING_SNAPSHOT).length, 2);
  f.socket.destroy();
});

test('workspace publication respects drain, supersession and commit ordering', async () => {
  const f = editorFixture();
  f.pipe.publishSymbols({ session: Buffer.alloc(16), batches: [], symbols: 0 });
  await nextTurn();
  assert.equal(f.pipe.committedSymbols.symbols, 0);
  f.socket.frames.length = 0;
  f.socket.slow = true;
  f.pipe.publishSymbols({ session: sessionId, batches: ['a', 'b'], symbols: 2 });
  await nextTurn();
  assert.equal(f.socket.frames.length, 1);
  assert.equal(f.pipe.committedSymbols.symbols, 0);
  f.pipe.publishSymbols({ session: anotherId, batches: ['last'], symbols: 1 });
  await f.send(OP.PING, 4);
  await nextTurn();
  assert.equal(f.socket.frames.length, 1);
  f.socket.slow = false;
  f.socket.emit('drain');
  await nextTurn();
  await nextTurn();
  assert.deepEqual(f.socket.frames.map(x => x.op), [
    OP.WORKSPACE_SYMBOL_BATCH, OP.PING | 0x8000, OP.WORKSPACE_SYMBOL_BATCH, OP.WORKSPACE_SYMBOL_COMMIT,
  ]);
  assert.deepEqual(f.socket.frames.at(-1).id, anotherId);
  assert.deepEqual(f.pipe.committedSymbols.session, anotherId);
  f.socket.destroy();
});

test('multiline previews use document EOL for event matching, offsets and cancellation', async () => {
  for (const eol of [1, 2]) {
    const f = editorFixture('abc', 1);
    f.document.eol = eol;
    assert.equal((await f.send(OP.BEGIN, 1, 'x\ny')).status, STATUS.APPLIED);
    assert.equal(f.editor.selection.active, eol === 2 ? 5 : 4);
    assert.equal((await f.send(OP.REVISE, 2, 'a\r\nb\nc')).status, STATUS.APPLIED);
    assert.equal(f.text(), eol === 2 ? 'aa\r\nb\r\ncbc' : 'aa\nb\ncbc');
    assert.equal((await f.send(OP.CANCEL, 3)).status, STATUS.APPLIED);
    assert.equal(f.text(), 'abc');
    f.socket.destroy();
  }
});

test('cancel targets the original visible editor even when another editor is focused', async () => {
  const f = editorFixture('abc', 1);
  await f.send(OP.BEGIN, 1, 'draft');
  const other = editorFixture('untouched');
  f.window.activeTextEditor = other.editor;
  f.window.visibleTextEditors.push(other.editor);
  assert.equal((await f.send(OP.CANCEL, 2)).status, STATUS.APPLIED);
  assert.equal(f.text(), 'abc');
  assert.equal(other.edits(), 0);
  f.window.activeTextEditor = f.editor;
  assert.equal((await f.send(OP.BEGIN, 1, 'fresh', 0, anotherId)).status, STATUS.APPLIED);
  f.socket.destroy();
  other.socket.destroy();
});

test('unsafe cancellation terminates explicitly without replacing user content', async () => {
  const f = editorFixture();
  await f.send(OP.BEGIN, 1, 'draft');
  f.document.version++;
  assert.equal((await f.send(OP.CANCEL, 2)).status, STATUS.EDIT_SESSION_FAILED);
  assert.equal(f.socket.frames.at(-2).op, OP.COMPOSITION_TERMINATED);
  assert.equal(f.text(), 'draft');
  assert.equal((await f.send(OP.BEGIN, 1, 'fresh', 0, anotherId)).status, STATUS.APPLIED);
  f.socket.destroy();
});

test('oversize selections and frames are rejected without serializing all text', async () => {
  const f = editorFixture('x'.repeat(MAX_TEXT_BYTES / 2));
  f.editor.selection = new Selection(0, MAX_TEXT_BYTES / 2);
  assert.equal((await f.send(OP.QUERY_CONTEXT, 1, '', 1)).status, STATUS.INVALID_FRAME);
  assert.equal(f.reads.length, 0);
  const bad = encodeFrame(OP.PING, sessionId, 3);
  bad.writeUInt32LE(MAX_TEXT_BYTES + 2, 32);
  f.socket.emit('data', bad);
  assert.equal(f.pipe.closed, true);
});

test('overflow closes the pipe instead of discarding a control response', async () => {
  const f = editorFixture();
  f.socket.slow = true;
  for (let i = 0; i < 130; ++i) f.pipe.send(OP.PING, sessionId, i);
  assert.equal(f.pipe.closed, true);
  assert.equal(f.socket.frames.length, 1);
  const g = editorFixture();
  g.socket.emit('data', Buffer.concat(Array.from({ length: 129 }, (_, i) => encodeFrame(OP.PING, sessionId, i))));
  await g.pipe.dispatch;
  assert.equal(g.pipe.closed, true);
  assert.equal(g.socket.frames.length, 0);
});
