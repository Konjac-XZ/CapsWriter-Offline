'use strict';

const { OP, STATUS, MAX_TEXT_BYTES } = require('./pipe');
const { ignoreDocumentEvent, rebaseRange } = require('./range');

const CONTEXT_CHARS = 4096;

function documentText(document, text) {
  // editor.edit normalizes line breaks before onDidChangeTextDocument.
  return text.replace(/\r\n|\r|\n/g, document.eol === 2 ? '\r\n' : '\n');
}

function sameSession(left, right) {
  return Boolean(left && right && left.equals(right));
}

function documentLength(document) {
  // positionAt clamps offsets past EOF. No need to materialize the document.
  return document.offsetAt(document.positionAt(0x7fffffff));
}

function createEditorSession(vscode, pipe, transcriptionDecoration, polishingDecoration) {
  let active;
  let pendingBegin;
  let tracking;
  let reserved;
  let requiresReservation = false;
  const expectedEdits = [];
  const reply = pipe.reply.bind(pipe);
  const writeFrame = pipe.send.bind(pipe);

  function currentEditor() {
    const editor = vscode.window.activeTextEditor;
    return vscode.window.state.focused && editor && editor.selections.length === 1
      ? editor
      : undefined;
  }

  function readRange(document, start, end) {
    return document.getText(new vscode.Range(document.positionAt(start), document.positionAt(end)));
  }

  function contextPayload(document, { start, end }, activeEnd = 2) {
    // Leave room for the metadata. A selection must never be truncated.
    const room = MAX_TEXT_BYTES / 2 - 64 - (end - start);
    if (room < 0) return undefined;
    const edge = Math.min(CONTEXT_CHARS, Math.floor(room / 2));
    const prefix = readRange(document, Math.max(0, start - edge), start).replace(/^[\uDC00-\uDFFF]/, '');
    const selected = readRange(document, start, end);
    const suffix = readRange(document, end, end + edge).replace(/[\uD800-\uDBFF]$/, '');
    return `CWCTX1\n${prefix.length}\n${selected.length}\n${activeEnd}\n${prefix}${selected}${suffix}`;
  }

  function targetCurrent(target) {
    const editor = currentEditor();
    return target.editor === editor && editor.document.version === target.version &&
      editor.document.offsetAt(editor.selection.anchor) === target.anchor &&
      editor.document.offsetAt(editor.selection.active) === target.caret;
  }

  function onFocusChanged() {
    if (reserved && !targetCurrent(reserved)) reserved = undefined;
  }

  function queryContext(frame) {
    if (frame.status === 1) {
      requiresReservation = true;
      reserved = undefined;
    }
    const editor = currentEditor();
    if (!editor) {
      reply(frame, vscode.window.state.focused ? STATUS.NO_CONTEXT : STATUS.IGNORED_NOT_FOREGROUND);
      return;
    }
    const { document, selection } = editor;
    const anchor = document.offsetAt(selection.anchor);
    const caret = document.offsetAt(selection.active);
    const range = { start: Math.min(anchor, caret), end: Math.max(anchor, caret) };
    const text = contextPayload(document, range, caret === range.start ? 1 : 2);
    if (text === undefined) {
      reply(frame, STATUS.INVALID_FRAME);
      return;
    }
    if (frame.status === 1) {
      reserved = { session: frame.session, editor, version: document.version, anchor, caret };
    }
    reply(frame, STATUS.APPLIED, text);
  }

  function sendSnapshot(document, kind) {
    if (!tracking || document.isClosed || pipe.closed) return;
    let payload;
    try {
      payload = contextPayload(document, tracking.range);
    } catch {
      // A queued snapshot may outlive the document. Do not let a failed
      // background read tear down an unrelated composition or its ACKs.
      tracking = undefined;
      return;
    }
    if (payload === undefined) {
      tracking = undefined;
      return;
    }
    writeFrame(OP.TRACKING_SNAPSHOT, tracking.session, tracking.revision, payload, kind);
  }

  function queueSnapshot(document) {
    const current = tracking;
    pipe.queueSnapshot(() => {
      if (tracking === current) sendSnapshot(document, 1);
    });
  }

  function editorFor(state) {
    const editor = currentEditor();
    return editor && editor === state.editor && editor.document === state.document ? editor : undefined;
  }

  function decorate(editor, state) {
    const range = new vscode.Range(
      editor.document.positionAt(state.range.start),
      editor.document.positionAt(state.range.end),
    );
    editor.setDecorations(transcriptionDecoration, state.style === 0 ? [range] : []);
    editor.setDecorations(polishingDecoration, state.style === 1 ? [range] : []);
  }

  function clearDecoration(state) {
    const editor = state?.editor;
    if (editor && vscode.window.visibleTextEditors.includes(editor)) {
      editor.setDecorations(transcriptionDecoration, []);
      editor.setDecorations(polishingDecoration, []);
    }
  }

  async function replaceRange(editor, range, text, options) {
    const document = editor.document;
    const uri = document.uri.toString();
    const currentText = document.getText(
      new vscode.Range(document.positionAt(range.start), document.positionAt(range.end)),
    );
    if (currentText === text) {
      return true;
    }
    const expected = {
      uri,
      version: document.version,
      rangeOffset: range.start,
      rangeLength: range.end - range.start,
      text,
    };
    // A later editor version cannot emit another event for a superseded edit.
    for (let i = expectedEdits.length - 1; i >= 0; --i) {
      if (expectedEdits[i].uri === uri && expectedEdits[i].version < document.version) {
        expectedEdits.splice(i, 1);
      }
    }
    expectedEdits.push(expected);
    let changed = false;
    try {
      changed = await editor.edit(
        (builder) => builder.replace(
          new vscode.Range(document.positionAt(range.start), document.positionAt(range.end)),
          text,
        ),
        options,
      );
    } catch {
      // VS Code can dispose an editor between the version check and edit.
      return false;
    } finally {
      if (!changed) {
        const index = expectedEdits.indexOf(expected);
        if (index >= 0) {
          expectedEdits.splice(index, 1);
        }
      }
    }
    return changed;
  }

  async function begin(frame) {
    const editor = currentEditor();
    const target = reserved;
    reserved = undefined;
    if (requiresReservation && (!target || !sameSession(target.session, frame.session) ||
        !targetCurrent(target))) {
      reply(frame, STATUS.NO_CONTEXT);
      return;
    }
    if (!editor) {
      reply(frame, vscode.window.state.focused ? STATUS.NO_CONTEXT : STATUS.IGNORED_NOT_FOREGROUND);
      return;
    }
    if (active) {
      reply(frame, STATUS.EDIT_SESSION_FAILED);
      return;
    }
    const document = editor.document;
    const selection = editor.selection;
    const start = document.offsetAt(selection.start);
    const end = document.offsetAt(selection.end);
    const originalText = document.getText(selection);
    const originalAnchor = document.offsetAt(selection.anchor);
    const originalActive = document.offsetAt(selection.active);
    pendingBegin = document;
    const text = documentText(document, frame.text);
    const changed = await replaceRange(editor, { start, end }, text,
      { undoStopBefore: true, undoStopAfter: false });
    if (pipe.closed) return;
    const interrupted = pendingBegin !== document;
    pendingBegin = undefined;
    if (!changed || interrupted) {
      reply(frame, STATUS.EDIT_SESSION_FAILED);
      return;
    }
    const caret = start + text.length;
    editor.selection = new vscode.Selection(document.positionAt(caret), document.positionAt(caret));
    active = {
      session: frame.session,
      revision: frame.revision,
      editor,
      document,
      range: { start, end: caret },
      text,
      style: frame.status,
      originalText,
      originalAnchor,
      originalActive,
      version: document.version,
    };
    decorate(editor, active);
    reply(frame, STATUS.APPLIED);
  }

  async function revise(frame) {
    const editor = active && sameSession(active.session, frame.session) ? editorFor(active) : undefined;
    if (!active || !editor) {
      reply(frame, STATUS.INACTIVE_SESSION);
      return;
    }
    if (frame.revision <= active.revision) {
      reply(frame, STATUS.STALE_REVISION);
      return;
    }
    const state = active;
    const text = documentText(editor.document, frame.text);
    const changed = editor.document.version === state.version && await replaceRange(
      editor,
      active.range,
      text,
      { undoStopBefore: false, undoStopAfter: false },
    );
    if (pipe.closed) return;
    if (active !== state) return reply(frame, STATUS.EDIT_SESSION_FAILED);
    if (!changed) {
      terminate();
      reply(frame, STATUS.EDIT_SESSION_FAILED);
      return;
    }
    active.range.end = active.range.start + text.length;
    active.text = text;
    active.style = frame.status;
    active.revision = frame.revision;
    active.version = editor.document.version;
    const caret = active.range.end;
    editor.selection = new vscode.Selection(editor.document.positionAt(caret), editor.document.positionAt(caret));
    decorate(editor, active);
    reply(frame, STATUS.APPLIED);
  }

  function commit(frame) {
    const editor = active && sameSession(active.session, frame.session) ? editorFor(active) : undefined;
    if (!active || !editor || frame.revision <= active.revision || editor.document.version !== active.version) {
      reply(frame, STATUS.INACTIVE_SESSION);
      return;
    }
    active.revision = frame.revision;
    tracking = {
      session: active.session,
      revision: active.revision,
      editor: active.editor,
      document: active.document,
      range: active.range,
    };
    clearDecoration(active);
    active = undefined;
    reply(frame, STATUS.APPLIED);
    sendSnapshot(editor.document, 0);
  }

  async function cancel(frame) {
    if (!active || !sameSession(active.session, frame.session)) {
      reply(frame, STATUS.INACTIVE_SESSION);
      return;
    }
    // Rollback belongs to the original editor, even after focus moves. Never
    // restore a range in a replacement document opened under the same URI.
    const state = active;
    const { editor, document, range } = state;
    const safe = !document.isClosed && editor.document === document &&
      vscode.window.visibleTextEditors.includes(editor) && document.version === state.version &&
      readRange(document, range.start, range.end) === state.text;
    const changed = safe && await replaceRange(
      editor,
      state.range,
      state.originalText,
      { undoStopBefore: false, undoStopAfter: true },
    );
    if (pipe.closed) return;
    if (active !== state) return reply(frame, STATUS.EDIT_SESSION_FAILED);
    if (!changed) {
      terminate();
      reply(frame, STATUS.EDIT_SESSION_FAILED);
      return;
    }
    editor.selection = new vscode.Selection(
      editor.document.positionAt(state.originalAnchor),
      editor.document.positionAt(state.originalActive),
    );
    clearDecoration(active);
    active = undefined;
    reply(frame, STATUS.APPLIED);
  }

  function rebase(frame) {
    const editor = tracking && sameSession(tracking.session, frame.session) ? editorFor(tracking) : undefined;
    if (!tracking || !editor || frame.revision !== tracking.revision) {
      reply(frame, STATUS.INACTIVE_SESSION);
      return;
    }
    const current = editor.document.getText(
      new vscode.Range(
        editor.document.positionAt(tracking.range.start),
        editor.document.positionAt(tracking.range.end),
      ),
    );
    const text = documentText(editor.document, frame.text);
    const extension = text.slice(current.length);
    if (!text.startsWith(current) || extension.length > 16 || /[\r\n]/u.test(extension)) {
      reply(frame, STATUS.EDIT_SESSION_FAILED);
      return;
    }
    const candidateEnd = tracking.range.end + extension.length;
    if (readRange(editor.document, tracking.range.start, candidateEnd) !== text) {
      reply(frame, STATUS.EDIT_SESSION_FAILED);
      return;
    }
    tracking.range.end = candidateEnd;
    reply(frame, STATUS.APPLIED);
    queueSnapshot(editor.document);
  }

  function terminate() {
    const state = active;
    active = undefined;
    clearDecoration(state);
    writeFrame(OP.COMPOSITION_TERMINATED, state.session, state.revision, '', STATUS.EDIT_SESSION_FAILED);
  }

  function onDocumentChanged(event) {
    const uri = event.document.uri.toString();
    if (ignoreDocumentEvent(expectedEdits, uri, event.contentChanges)) return;
    for (let i = expectedEdits.length - 1; i >= 0; --i) {
      if (expectedEdits[i].uri === uri) expectedEdits.splice(i, 1);
    }
    if (pendingBegin === event.document) pendingBegin = undefined;
    if (reserved?.editor.document === event.document) reserved = undefined;
    if (active?.document === event.document) terminate();
    if (tracking?.document !== event.document) {
      return;
    }
    tracking.range = rebaseRange(tracking.range, event.contentChanges, documentLength(event.document));
    tracking.revision += 1n;
    queueSnapshot(event.document);
  }

  async function handle(frame) {
    if (pipe.closed) return;
    switch (frame.operation) {
      case OP.PING:
        return reply(frame, STATUS.APPLIED);
      case OP.QUERY_CONTEXT:
        return queryContext(frame);
      case OP.BEGIN:
        return begin(frame);
      case OP.REVISE:
        return revise(frame);
      case OP.COMMIT:
        return commit(frame);
      case OP.CANCEL:
        return cancel(frame);
      case OP.TRACKING_REBASE:
        return rebase(frame);
      case OP.STOP_TRACKING:
        if (tracking && sameSession(tracking.session, frame.session)) {
          tracking = undefined;
          return reply(frame, STATUS.APPLIED);
        }
        return reply(frame, STATUS.INACTIVE_SESSION);
      default:
        return reply(frame, STATUS.INVALID_FRAME);
    }
  }

  function dispose() {
    clearDecoration(active);
    expectedEdits.length = 0;
    active = pendingBegin = tracking = reserved = undefined;
  }

  return { handle, onDocumentChanged, onFocusChanged, dispose };
}

module.exports = { createEditorSession };
