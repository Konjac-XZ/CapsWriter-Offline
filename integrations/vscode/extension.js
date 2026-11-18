'use strict';

const crypto = require('node:crypto');
const net = require('node:net');
const vscode = require('vscode');
const { ignoreDocumentEvent, rebaseRange } = require('./range');
const {
  chunkSymbolRecords,
  collectTargetedSymbolResults,
  createTargetedSymbolQueryPool,
  namingStyleProfile,
  normalizeSymbolRecords,
  selectTargetedSymbolRecords,
  workspaceSymbolRecallQueries,
} = require('./symbols');

const PIPE_NAME = String.raw`\\.\pipe\CapsWriter.TsfSpeechTip.v1`;
const MAGIC = 0x50545743;
const VERSION = 1;
const HEADER_SIZE = 40;
const MAX_TEXT_BYTES = 4 * 1024 * 1024;
const CONTEXT_CHARS = 4096;
const ACK = 0x8000;
const OP = {
  HELLO: 0,
  BEGIN: 1,
  REVISE: 2,
  COMMIT: 3,
  CANCEL: 4,
  PING: 5,
  COMPOSITION_TERMINATED: 6,
  QUERY_CONTEXT: 7,
  TRACKING_SNAPSHOT: 11,
  TRACKING_REBASE: 13,
  STOP_TRACKING: 14,
  WORKSPACE_SYMBOL_BATCH: 15,
  WORKSPACE_SYMBOL_COMMIT: 16,
  QUERY_WORKSPACE_SYMBOL_CONTEXT: 17,
};
const STATUS = {
  APPLIED: 0,
  IGNORED_NOT_FOREGROUND: 1,
  STALE_REVISION: 2,
  NO_CONTEXT: 3,
  EDIT_SESSION_FAILED: 4,
  INACTIVE_SESSION: 5,
  INVALID_FRAME: 7,
};

let socket;
let reconnectTimer;
let stopped = false;
let incoming = Buffer.alloc(0);
let dispatchChain = Promise.resolve();
const expectedEdits = [];
let active;
let tracking;
let changeSubscription;
let transcriptionDecoration;
let polishingDecoration;
let symbolRefreshTimer;
let symbolRetryTimer;
let symbolRefreshRunning = false;
let symbolRefreshQueued = false;
let emptySymbolRefreshes = 0;
let latestSymbolSnapshot;
let activeTargetedLookups = 0;
const planWorkspaceQueries = createTargetedSymbolQueryPool(
  (query) => vscode.commands.executeCommand('vscode.executeWorkspaceSymbolProvider', query),
);

const EMPTY_SYMBOL_RETRY_MS = 5000;
const MAX_EMPTY_SYMBOL_REFRESHES = 24;
const MAX_CONCURRENT_TARGETED_LOOKUPS = 2;
const WORKSPACE_QUERY_TIMEOUT_MS = 400;

function encodeFrame(operation, session, revision, text = '', status = 0) {
  const payload = Buffer.from(text, 'utf16le');
  const header = Buffer.alloc(HEADER_SIZE);
  header.writeUInt32LE(MAGIC, 0);
  header.writeUInt16LE(VERSION, 4);
  header.writeUInt16LE(operation, 6);
  header.writeBigUInt64LE(BigInt(revision), 8);
  session.copy(header, 16);
  header.writeUInt32LE(payload.length, 32);
  header.writeUInt32LE(status, 36);
  return Buffer.concat([header, payload]);
}

function writeFrame(operation, session, revision, text = '', status = 0) {
  if (socket?.writable) {
    socket.write(encodeFrame(operation, session, revision, text, status));
  }
}

function sendWorkspaceSymbolSnapshot() {
  if (!latestSymbolSnapshot || !socket?.writable) {
    return;
  }
  latestSymbolSnapshot.batches.forEach((batch, revision) => {
    writeFrame(
      OP.WORKSPACE_SYMBOL_BATCH,
      latestSymbolSnapshot.session,
      BigInt(revision),
      batch,
    );
  });
  writeFrame(
    OP.WORKSPACE_SYMBOL_COMMIT,
    latestSymbolSnapshot.session,
    BigInt(latestSymbolSnapshot.batches.length),
    JSON.stringify({
      batches: latestSymbolSnapshot.batches.length,
      symbols: latestSymbolSnapshot.symbols,
    }),
  );
}

function publishWorkspaceSymbols(records) {
  const styleProfile = namingStyleProfile(records);
  latestSymbolSnapshot = {
    session: crypto.randomBytes(16),
    batches: chunkSymbolRecords(records),
    symbols: records.length,
    namingStyleProfile: styleProfile,
    namingStyles: styleProfile.map(([style]) => style),
  };
  sendWorkspaceSymbolSnapshot();
}

async function refreshWorkspaceSymbols() {
  if (symbolRefreshRunning) {
    symbolRefreshQueued = true;
    return;
  }
  symbolRefreshRunning = true;
  try {
    const workspaceSymbolsPromise = vscode.commands.executeCommand(
      'vscode.executeWorkspaceSymbolProvider',
      '',
    ).catch(() => []);
    const documents = [];
    const seen = new Set();
    for (const editor of vscode.window.visibleTextEditors) {
      const uri = editor.document.uri.toString();
      if (seen.has(uri)) {
        continue;
      }
      seen.add(uri);
      const items = await vscode.commands.executeCommand(
        'vscode.executeDocumentSymbolProvider',
        editor.document.uri,
      ).catch(() => []);
      documents.push({ uri, items: items || [] });
    }
    const documentRecords = normalizeSymbolRecords([], documents);
    if (documentRecords.length && !latestSymbolSnapshot?.symbols) {
      publishWorkspaceSymbols(documentRecords);
    }

    const workspaceSymbols = await workspaceSymbolsPromise;
    const records = normalizeSymbolRecords(workspaceSymbols || [], documents);
    if (records.length) {
      emptySymbolRefreshes = 0;
      clearTimeout(symbolRetryTimer);
      publishWorkspaceSymbols(records);
    } else if (emptySymbolRefreshes < MAX_EMPTY_SYMBOL_REFRESHES) {
      emptySymbolRefreshes += 1;
      clearTimeout(symbolRetryTimer);
      symbolRetryTimer = setTimeout(() => scheduleSymbolRefresh(0), EMPTY_SYMBOL_RETRY_MS);
    } else if (!latestSymbolSnapshot) {
      publishWorkspaceSymbols([]);
    }
  } finally {
    symbolRefreshRunning = false;
    if (symbolRefreshQueued) {
      symbolRefreshQueued = false;
      scheduleSymbolRefresh();
    }
  }
}

function scheduleSymbolRefresh(delay = 1000) {
  clearTimeout(symbolRefreshTimer);
  symbolRefreshTimer = setTimeout(() => {
    refreshWorkspaceSymbols().catch(() => {});
  }, delay);
}

function reply(frame, status, text = '') {
  writeFrame(frame.operation | ACK, frame.session, frame.revision, text, status);
}

function sameSession(left, right) {
  return Boolean(left && right && left.equals(right));
}

function currentEditor() {
  const editor = vscode.window.activeTextEditor;
  return vscode.window.state.focused && editor && editor.selections.length === 1
    ? editor
    : undefined;
}

function contextPayload(editor) {
  const document = editor.document;
  const selection = editor.selection;
  const start = document.offsetAt(selection.start);
  const end = document.offsetAt(selection.end);
  const activeOffset = document.offsetAt(selection.active);
  const full = document.getText();
  const prefix = full.slice(Math.max(0, start - CONTEXT_CHARS), start);
  const selected = full.slice(start, end);
  const suffix = full.slice(end, end + CONTEXT_CHARS);
  const activeEnd = activeOffset === start ? 1 : 2;
  return `CWCTX1\n${prefix.length}\n${selected.length}\n${activeEnd}\n${prefix}${selected}${suffix}`;
}

function snapshotPayload(document, range) {
  const full = document.getText();
  const prefix = full.slice(Math.max(0, range.start - CONTEXT_CHARS), range.start);
  const selected = full.slice(range.start, range.end);
  const suffix = full.slice(range.end, range.end + CONTEXT_CHARS);
  return `CWCTX1\n${prefix.length}\n${selected.length}\n2\n${prefix}${selected}${suffix}`;
}

function editorFor(uri) {
  const editor = currentEditor();
  return editor?.document.uri.toString() === uri ? editor : undefined;
}

function visibleEditorFor(uri) {
  return vscode.window.visibleTextEditors.find((editor) => editor.document.uri.toString() === uri);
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
  const editor = state && visibleEditorFor(state.uri);
  if (editor) {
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
    rangeOffset: range.start,
    rangeLength: range.end - range.start,
    text,
  };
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
  if (!await replaceRange(editor, { start, end }, frame.text, { undoStopBefore: true, undoStopAfter: false })) {
    reply(frame, STATUS.EDIT_SESSION_FAILED);
    return;
  }
  const caret = start + frame.text.length;
  editor.selection = new vscode.Selection(document.positionAt(caret), document.positionAt(caret));
  active = {
    session: frame.session,
    revision: frame.revision,
    uri: document.uri.toString(),
    range: { start, end: caret },
    text: frame.text,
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
  const editor = active && sameSession(active.session, frame.session) ? editorFor(active.uri) : undefined;
  if (!active || !editor) {
    reply(frame, STATUS.INACTIVE_SESSION);
    return;
  }
  if (frame.revision <= active.revision) {
    reply(frame, STATUS.STALE_REVISION);
    return;
  }
  if (editor.document.version !== active.version || !await replaceRange(
    editor,
    active.range,
    frame.text,
    { undoStopBefore: false, undoStopAfter: false },
  )) {
    clearDecoration(active);
    active = undefined;
    reply(frame, STATUS.EDIT_SESSION_FAILED);
    return;
  }
  active.range.end = active.range.start + frame.text.length;
  active.text = frame.text;
  active.style = frame.status;
  active.revision = frame.revision;
  active.version = editor.document.version;
  const caret = active.range.end;
  editor.selection = new vscode.Selection(editor.document.positionAt(caret), editor.document.positionAt(caret));
  decorate(editor, active);
  reply(frame, STATUS.APPLIED);
}

async function commit(frame) {
  const editor = active && sameSession(active.session, frame.session) ? editorFor(active.uri) : undefined;
  if (!active || !editor || frame.revision <= active.revision || editor.document.version !== active.version) {
    reply(frame, STATUS.INACTIVE_SESSION);
    return;
  }
  active.revision = frame.revision;
  tracking = {
    session: active.session,
    revision: active.revision,
    uri: active.uri,
    range: active.range,
  };
  clearDecoration(active);
  active = undefined;
  reply(frame, STATUS.APPLIED);
  writeFrame(
    OP.TRACKING_SNAPSHOT,
    tracking.session,
    tracking.revision,
    snapshotPayload(editor.document, tracking.range),
    0,
  );
}

async function cancel(frame) {
  const editor = active && sameSession(active.session, frame.session) ? editorFor(active.uri) : undefined;
  if (!active || !editor) {
    reply(frame, STATUS.INACTIVE_SESSION);
    return;
  }
  const state = active;
  if (editor.document.version !== state.version || !await replaceRange(
    editor,
    state.range,
    state.originalText,
    { undoStopBefore: false, undoStopAfter: true },
  )) {
    clearDecoration(active);
    active = undefined;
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
  const editor = tracking && sameSession(tracking.session, frame.session) ? editorFor(tracking.uri) : undefined;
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
  const extension = frame.text.slice(current.length);
  if (!frame.text.startsWith(current) || extension.length > 16 || /[\r\n]/u.test(extension)) {
    reply(frame, STATUS.EDIT_SESSION_FAILED);
    return;
  }
  const candidateEnd = tracking.range.end + extension.length;
  if (editor.document.getText().slice(tracking.range.start, candidateEnd) !== frame.text) {
    reply(frame, STATUS.EDIT_SESSION_FAILED);
    return;
  }
  tracking.range.end = candidateEnd;
  reply(frame, STATUS.APPLIED);
  writeFrame(
    OP.TRACKING_SNAPSHOT,
    tracking.session,
    tracking.revision,
    snapshotPayload(editor.document, tracking.range),
    1,
  );
}

async function replyWorkspaceSymbolContext(frame) {
  const connection = socket;
  const snapshot = latestSymbolSnapshot;
  if (!snapshot) {
    reply(frame, STATUS.NO_CONTEXT);
    return;
  }
  const editor = vscode.window.activeTextEditor;
  const context = {
    snapshot: snapshot.session.toString('hex'),
    workspace_name: vscode.workspace.name,
    workspace_folders: (vscode.workspace.workspaceFolders || [])
      .map((folder) => folder.name)
      .slice(0, 16),
    remote_name: vscode.env.remoteName,
    active_language: editor?.document.languageId,
    symbol_count: snapshot.symbols,
    active_uri: editor?.document.uri.toString(),
    visible_uris: vscode.window.visibleTextEditors
      .map((item) => item.document.uri.toString())
      .slice(0, 64),
    naming_styles: snapshot.namingStyles,
    naming_style_profile: Object.fromEntries(snapshot.namingStyleProfile),
  };
  const plannedQueries = activeTargetedLookups < MAX_CONCURRENT_TARGETED_LOOKUPS
    ? workspaceSymbolRecallQueries(frame.text, 12, snapshot.namingStyles)
    : [];
  if (plannedQueries.length) {
    const timeout = Math.min(frame.status || WORKSPACE_QUERY_TIMEOUT_MS, WORKSPACE_QUERY_TIMEOUT_MS);
    const requests = planWorkspaceQueries(plannedQueries, timeout);
    const queries = [...requests.keys()];
    activeTargetedLookups += 1;
    try {
      const results = await collectTargetedSymbolResults([...requests.values()], timeout);
      context.symbols = selectTargetedSymbolRecords(queries, results);
      context.recall_queries = queries;
    } finally {
      activeTargetedLookups -= 1;
    }
  }
  if (socket === connection) reply(frame, STATUS.APPLIED, JSON.stringify(context));
}

async function handle(frame) {
  switch (frame.operation) {
    case OP.PING:
      reply(frame, STATUS.APPLIED);
      break;
    case OP.QUERY_CONTEXT: {
      const editor = currentEditor();
      reply(
        frame,
        editor ? STATUS.APPLIED : (vscode.window.state.focused ? STATUS.NO_CONTEXT : STATUS.IGNORED_NOT_FOREGROUND),
        editor ? contextPayload(editor) : '',
      );
      break;
    }
    case OP.QUERY_WORKSPACE_SYMBOL_CONTEXT:
      // Workspace providers can be slow. Keep text edits on their own dispatch chain.
      void replyWorkspaceSymbolContext(frame).catch(() => {});
      break;
    case OP.BEGIN:
      await begin(frame);
      break;
    case OP.REVISE:
      await revise(frame);
      break;
    case OP.COMMIT:
      await commit(frame);
      break;
    case OP.CANCEL:
      await cancel(frame);
      break;
    case OP.TRACKING_REBASE:
      rebase(frame);
      break;
    case OP.STOP_TRACKING:
      if (tracking && sameSession(tracking.session, frame.session)) {
        tracking = undefined;
        reply(frame, STATUS.APPLIED);
      } else {
        reply(frame, STATUS.INACTIVE_SESSION);
      }
      break;
    default:
      reply(frame, STATUS.INVALID_FRAME);
  }
}

function parseIncoming(chunk) {
  incoming = Buffer.concat([incoming, chunk]);
  while (incoming.length >= HEADER_SIZE) {
    const textBytes = incoming.readUInt32LE(32);
    if (
      incoming.readUInt32LE(0) !== MAGIC ||
      incoming.readUInt16LE(4) !== VERSION ||
      textBytes > MAX_TEXT_BYTES ||
      textBytes % 2 !== 0
    ) {
      socket?.destroy();
      return;
    }
    if (incoming.length < HEADER_SIZE + textBytes) {
      return;
    }
    const frame = {
      operation: incoming.readUInt16LE(6),
      revision: incoming.readBigUInt64LE(8),
      session: Buffer.from(incoming.subarray(16, 32)),
      text: incoming.subarray(HEADER_SIZE, HEADER_SIZE + textBytes).toString('utf16le'),
      status: incoming.readUInt32LE(36),
    };
    incoming = incoming.subarray(HEADER_SIZE + textBytes);
    dispatchChain = dispatchChain.then(() => handle(frame)).catch(() => socket?.destroy());
  }
}

function connect() {
  if (stopped || process.platform !== 'win32') {
    return;
  }
  socket = net.createConnection(PIPE_NAME);
  socket.on('connect', () => {
    incoming = Buffer.alloc(0);
    writeFrame(OP.HELLO, Buffer.alloc(16), 0n, 'vscode-companion/1', process.pid);
    sendWorkspaceSymbolSnapshot();
  });
  socket.on('data', parseIncoming);
  socket.on('error', () => {});
  socket.on('close', () => {
    socket = undefined;
    expectedEdits.length = 0;
    clearDecoration(active);
    active = undefined;
    tracking = undefined;
    if (!stopped) {
      reconnectTimer = setTimeout(connect, 1000);
    }
  });
}

function onDocumentChanged(event) {
  const uri = event.document.uri.toString();
  if (ignoreDocumentEvent(expectedEdits, uri, event.contentChanges)) {
    return;
  }
  if (active?.uri === uri) {
    writeFrame(
      OP.COMPOSITION_TERMINATED,
      active.session,
      active.revision,
      '',
      STATUS.EDIT_SESSION_FAILED,
    );
    clearDecoration(active);
    active = undefined;
  }
  if (tracking?.uri !== uri) {
    return;
  }
  tracking.range = rebaseRange(tracking.range, event.contentChanges, event.document.getText().length);
  tracking.revision += 1n;
  writeFrame(
    OP.TRACKING_SNAPSHOT,
    tracking.session,
    tracking.revision,
    snapshotPayload(event.document, tracking.range),
    1,
  );
}

function activate(context) {
  transcriptionDecoration = vscode.window.createTextEditorDecorationType({
    borderColor: new vscode.ThemeColor('editorInfo.foreground'),
    borderStyle: 'dotted',
    borderWidth: '0 0 1px 0',
  });
  polishingDecoration = vscode.window.createTextEditorDecorationType({
    borderColor: new vscode.ThemeColor('editorWarning.foreground'),
    borderStyle: 'dotted',
    borderWidth: '0 0 1px 0',
  });
  changeSubscription = vscode.workspace.onDidChangeTextDocument(onDocumentChanged);
  context.subscriptions.push(
    changeSubscription,
    vscode.workspace.onDidSaveTextDocument(() => scheduleSymbolRefresh()),
    vscode.workspace.onDidCreateFiles(() => scheduleSymbolRefresh()),
    vscode.workspace.onDidDeleteFiles(() => scheduleSymbolRefresh()),
    vscode.workspace.onDidRenameFiles(() => scheduleSymbolRefresh()),
    vscode.workspace.onDidChangeWorkspaceFolders(() => scheduleSymbolRefresh()),
    transcriptionDecoration,
    polishingDecoration,
  );
  publishWorkspaceSymbols([]);
  connect();
  scheduleSymbolRefresh(0);
}

function deactivate() {
  stopped = true;
  expectedEdits.length = 0;
  clearTimeout(reconnectTimer);
  clearTimeout(symbolRefreshTimer);
  clearTimeout(symbolRetryTimer);
  socket?.destroy();
  clearDecoration(active);
  changeSubscription?.dispose();
}

module.exports = { activate, deactivate };
