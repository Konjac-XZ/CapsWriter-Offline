'use strict';

const crypto = require('node:crypto');
const net = require('node:net');
const vscode = require('vscode');
const { PipeConnection, OP, STATUS } = require('./pipe');
const { createEditorSession } = require('./editor');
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

let connection;
let editorSession;
let reconnectTimer;
let stopped = false;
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

function publishWorkspaceSymbols(records) {
  const styleProfile = namingStyleProfile(records);
  latestSymbolSnapshot = {
    session: crypto.randomBytes(16),
    batches: chunkSymbolRecords(records),
    symbols: records.length,
    namingStyleProfile: styleProfile,
    namingStyles: styleProfile.map(([style]) => style),
  };
  if (connection && !connection.socket.connecting) connection.publishSymbols(latestSymbolSnapshot);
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
    if (stopped) return;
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
  if (stopped) return;
  clearTimeout(symbolRefreshTimer);
  symbolRefreshTimer = setTimeout(() => {
    refreshWorkspaceSymbols().catch(() => {});
  }, delay);
}

async function replyWorkspaceSymbolContext(pipe, frame) {
  const snapshot = pipe.committedSymbols;
  if (!snapshot) {
    pipe.reply(frame, STATUS.NO_CONTEXT);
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
  pipe.reply(frame, STATUS.APPLIED, JSON.stringify(context));
}

function connect() {
  if (stopped || process.platform !== 'win32') return;
  const socket = net.createConnection(PIPE_NAME);
  const pipe = new PipeConnection(socket, (frame) => {
    if (frame.operation === OP.QUERY_WORKSPACE_SYMBOL_CONTEXT) {
      // Slow providers cannot hold up text edits. Reply on the requesting pipe only.
      void replyWorkspaceSymbolContext(pipe, frame).catch(() => pipe.reply(frame, STATUS.NO_CONTEXT));
      return;
    }
    return session.handle(frame);
  });
  const session = createEditorSession(vscode, pipe, transcriptionDecoration, polishingDecoration);
  connection = pipe;
  editorSession = session;
  socket.once('connect', () => {
    pipe.send(OP.HELLO, Buffer.alloc(16), 0n, 'vscode-companion/1', process.pid);
    pipe.publishSymbols(latestSymbolSnapshot);
  });
  socket.once('close', () => {
    if (connection !== pipe) return;
    connection = undefined;
    editorSession = undefined;
    session.dispose();
    if (!stopped) reconnectTimer = setTimeout(connect, 1000);
  });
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
  const focusChanged = () => editorSession?.onFocusChanged();
  context.subscriptions.push(
    vscode.workspace.onDidChangeTextDocument((event) => editorSession?.onDocumentChanged(event)),
    vscode.window.onDidChangeActiveTextEditor(focusChanged),
    vscode.window.onDidChangeWindowState(focusChanged),
    vscode.window.onDidChangeTextEditorSelection(focusChanged),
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
  clearTimeout(reconnectTimer);
  clearTimeout(symbolRefreshTimer);
  clearTimeout(symbolRetryTimer);
  connection?.close();
  connection = undefined;
  editorSession?.dispose();
  editorSession = undefined;
}

module.exports = { activate, deactivate };
