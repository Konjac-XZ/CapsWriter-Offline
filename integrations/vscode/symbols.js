'use strict';

const MAX_BATCH_BYTES = 128 * 1024;
const MAX_TARGETED_SYMBOLS = 256;
const IDENTIFIER = /^[A-Za-z0-9_$.-]+$/;
const LATIN_RUN = /[A-Za-z0-9]+(?:[ _-]+[A-Za-z0-9]+)*/g;
const RECALL_RUN = /(?<!\.)\.*[A-Za-z0-9_$-]+(?:\.+[A-Za-z0-9_$-]+)*(?: +\.*[A-Za-z0-9_$-]+(?:\.+[A-Za-z0-9_$-]+)*)*\.*/g;
const NAMING_STYLES = ['snake', 'camel', 'pascal', 'kebab'];
const MAX_TARGETED_RESULT_VISITS = 32768;
const MAX_TARGETED_RESULT_BYTES = MAX_BATCH_BYTES;

function identifierStyle(name) {
  if (/^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+$/.test(name)) return 'snake';
  if (/^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+$/.test(name)) return 'kebab';
  if (/^[a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*$/.test(name)) return 'camel';
  if (/^[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*$/.test(name)) return 'pascal';
  return undefined;
}

function namingStyleProfile(records) {
  const counts = Object.fromEntries(NAMING_STYLES.map((style) => [style, 0]));
  for (const [name] of records) {
    const style = identifierStyle(name);
    if (style) counts[style] += 1;
  }
  return NAMING_STYLES
    .filter((style) => counts[style])
    .sort((left, right) => counts[right] - counts[left])
    .map((style) => [style, counts[style]]);
}

function appendDocumentSymbols(target, items, uri) {
  for (const item of items || []) {
    if (typeof item?.name === 'string') {
      target.push([item.name, Number(item.kind) || 0, uri]);
    }
    appendDocumentSymbols(target, item?.children, uri);
  }
}

function workspaceSymbolRecord(symbol) {
  const name = symbol?.name;
  if (
    typeof name !== 'string' || name.length < 2 || name.length > 128 ||
    !/[A-Za-z]/.test(name) || !IDENTIFIER.test(name)
  ) return undefined;
  const uri = symbol?.location?.uri?.toString?.();
  if (typeof uri !== 'string' || !uri || uri.length > 4096) return undefined;
  const kind = Number(symbol.kind);
  return [name, Number.isInteger(kind) && kind >= 0 && kind <= 255 ? kind : 0, uri];
}

function normalizeSymbolRecords(workspaceSymbols, documentSymbols = []) {
  const records = [];
  for (const symbol of workspaceSymbols || []) {
    const record = workspaceSymbolRecord(symbol);
    if (record) records.push(record);
  }
  for (const document of documentSymbols) {
    appendDocumentSymbols(records, document.items, document.uri);
  }

  const unique = new Map();
  for (const record of records) {
    const [name, kind, uri] = record;
    if (
      typeof name !== 'string' || name.length < 2 || name.length > 128 ||
      !/[A-Za-z]/.test(name) || !IDENTIFIER.test(name) ||
      typeof uri !== 'string' || uri.length > 4096
    ) {
      continue;
    }
    unique.set(`${name}\0${uri}`, [name, kind, uri]);
  }
  return [...unique.values()];
}

function chunkSymbolRecords(records, maxBytes = MAX_BATCH_BYTES) {
  const batches = [];
  let current = [];
  let bytes = 4; // UTF-16LE bytes for []
  for (const record of records) {
    const encoded = JSON.stringify(record);
    const recordBytes = Buffer.byteLength(encoded, 'utf16le') + (current.length ? 2 : 0);
    if (current.length && bytes + recordBytes > maxBytes) {
      batches.push(JSON.stringify(current));
      current = [];
      bytes = 4;
    }
    if (recordBytes + 4 > maxBytes) {
      continue;
    }
    current.push(record);
    bytes += recordBytes;
  }
  if (current.length) {
    batches.push(JSON.stringify(current));
  }
  return batches;
}

function workspaceSymbolQueries(text, maxQueries = 8, preferredStyles = []) {
  const queries = [];
  const styles = [
    ...preferredStyles.filter((style) => NAMING_STYLES.includes(style)),
    ...NAMING_STYLES,
  ].filter((style, index, all) => all.indexOf(style) === index);
  for (const match of String(text || '').matchAll(LATIN_RUN)) {
    const query = match[0].trim();
    const words = query.split(/[ _-]+/).filter(Boolean);
    if (!/[A-Za-z]/.test(query) || words.join('').length < 2) {
      continue;
    }
    const lower = words.map((word) => word.toLowerCase());
    const title = lower.map((word) => word[0].toUpperCase() + word.slice(1));
    const variants = {
      snake: lower.join('_'),
      camel: lower[0] + title.slice(1).join(''),
      pascal: title.join(''),
      kebab: lower.join('-'),
    };
    for (const variant of [query, ...styles.map((style) => variants[style])]) {
      if (!queries.some((item) => item.toLowerCase() === variant.toLowerCase())) {
        queries.push(variant);
      }
      if (queries.length >= maxQueries) {
        return queries;
      }
    }
  }
  return queries;
}

function workspaceSymbolRecallQueries(text, maxQueries = 12, preferredStyles = []) {
  const phrases = [...String(text || '').matchAll(RECALL_RUN)]
    .map((match) => match[0])
    .filter((phrase) => phrase.length <= 512 && /[A-Za-z]/.test(phrase));
  const variants = phrases.map((phrase) => {
    const words = phrase.split(/[ _-]+/).filter(Boolean);
    const forms = workspaceSymbolQueries(phrase, 8, preferredStyles);
    if (IDENTIFIER.test(phrase)) {
      forms.unshift(phrase);
    } else if (/[_$.-]/.test(phrase)) {
      forms.unshift(phrase
        .replace(/ +([_-]+) +/g, '$1')
        .replace(/ +([$_.-]*)([a-z0-9])/gi, (_match, marks, word) => marks + word.toUpperCase()));
    } else if (words.length > 2 && /^[a-z]$/i.test(words[0])) {
      const suffix = words.slice(1).map((word, index) =>
        (index ? word[0].toUpperCase() : word[0].toLowerCase()) + word.slice(1).toLowerCase(),
      ).join('');
      forms.splice(1, 0, `${words[0].toLowerCase()}_${suffix}`);
    }
    // Give naming variants a chance before sending space-separated provider queries.
    return forms.sort((left, right) => Number(left.includes(' ')) - Number(right.includes(' ')));
  });
  const broad = phrases
    .flatMap((phrase) => phrase.split(/[ _-]+/))
    .map((word) => word.toLowerCase())
    .filter((word) => word.length >= 4)
    .sort((left, right) => right.length - left.length);
  const structured = new Map();
  const depth = variants.reduce((maximum, forms) => Math.max(maximum, forms.length), 0);
  for (let offset = 0; offset < depth && structured.size < maxQueries; offset += 1) {
    for (const forms of variants) {
      const query = forms[offset];
      if (query && !structured.has(query.toLowerCase())) structured.set(query.toLowerCase(), query);
      if (structured.size >= maxQueries) break;
    }
  }
  const wholeLimit = Math.max(1, maxQueries - Math.min(3, Math.floor(maxQueries / 4)));
  const queries = new Map([...structured].slice(0, wholeLimit));
  for (const query of broad) {
    if (queries.size >= maxQueries) break;
    if (!queries.has(query)) queries.set(query, query);
  }
  for (const [key, query] of structured) {
    if (queries.size >= maxQueries) break;
    if (!queries.has(key)) queries.set(key, query);
  }
  return [...queries.values()];
}

function selectTargetedSymbolRecords(queries, results, maxRecords = MAX_TARGETED_SYMBOLS) {
  if (maxRecords <= 0 || !results.length) return [];
  const compact = (value) => value.replace(/[^a-z0-9]/gi, '').toLowerCase();
  const verbatimQueries = new Set(queries);
  const literalQueries = new Set(queries.map((query) => query.toLowerCase()));
  const keys = new Set(queries.map(compact));
  const queriesByLength = new Set([...keys].map((key) => key.length));
  const groups = results.map((result) => Array.isArray(result) ? result : []);
  const exact = new Map();
  const literal = new Map();
  const length = groups.reduce((maximum, group) => Math.max(maximum, group.length), 0);
  const scanLimit = Math.min(length, Math.ceil(MAX_TARGETED_RESULT_VISITS / groups.length));
  const exactDeadline = performance.now() + 12;
  // Reserve one slot per queried spelling key before accepting broad provider hits.
  for (let offset = 0; offset < scanLimit; offset += 1) {
    if (offset % 128 === 0 && performance.now() >= exactDeadline) break;
    for (const group of groups) {
      const symbol = group[offset];
      const name = symbol?.name;
      if (typeof name !== 'string' || name.length > 128) continue;
      if (!queriesByLength.has(name.length) && /^[A-Za-z0-9]+$/.test(name)) continue;
      const key = compact(name);
      if (!keys.has(key)) continue;
      const spelling = name.toLowerCase();
      const previousLiteral = literal.get(spelling);
      const newLiteral = literalQueries.has(spelling) && (
        !previousLiteral ||
        (verbatimQueries.has(name) && !verbatimQueries.has(previousLiteral[0]))
      );
      if (exact.has(key) && !newLiteral) continue;
      const record = workspaceSymbolRecord(symbol);
      if (record) {
        if (!exact.has(key)) exact.set(key, record);
        if (newLiteral) literal.set(spelling, record);
      }
    }
  }
  const selected = new Map();
  let bytes = 4;
  const addRecord = (record) => {
    if (!record) return;
    const key = `${record[0]}\0${record[2]}`;
    if (selected.has(key)) return;
    const size = Buffer.byteLength(JSON.stringify(record), 'utf16le') + 2;
    if (bytes + size > MAX_TARGETED_RESULT_BYTES) return;
    selected.set(key, record);
    bytes += size;
  };
  for (const query of queries) {
    addRecord(literal.get(query.toLowerCase()) || exact.get(compact(query)));
    if (selected.size >= maxRecords) return [...selected.values()];
  }
  const fallbackDeadline = performance.now() + 8;
  for (let offset = 0; offset < scanLimit; offset += 1) {
    if (offset % 128 === 0 && performance.now() >= fallbackDeadline) break;
    for (const group of groups) {
      addRecord(workspaceSymbolRecord(group[offset]));
      if (selected.size >= maxRecords) return [...selected.values()];
    }
  }
  return [...selected.values()];
}

function startTargetedSymbolQuery(execute) {
  const listeners = new Set();
  let result;
  Promise.resolve().then(execute).then(
    (records) => records || [],
    () => [],
  ).then((records) => {
    result = records;
    for (const listener of listeners) listener(result);
    listeners.clear();
  });
  return (listener) => {
    if (result) queueMicrotask(() => listener(result));
    else listeners.add(listener);
    return () => listeners.delete(listener);
  };
}

function collectTargetedSymbolResults(subscriptions, timeoutMs) {
  return new Promise((resolve) => {
    let results = Array.from(subscriptions, () => []);
    const unsubscribe = [];
    let remaining = subscriptions.length;
    const finish = () => {
      clearTimeout(timer);
      for (const stop of unsubscribe) stop();
      const completed = results;
      results = undefined;
      resolve(completed);
    };
    const timer = setTimeout(finish, timeoutMs);
    if (!remaining) {
      finish();
      return;
    }
    subscriptions.forEach((subscribe, index) => {
      unsubscribe.push(subscribe((records) => {
        if (!results) return;
        results[index] = records;
        remaining -= 1;
        if (!remaining) finish();
      }));
    });
  });
}

function createTargetedSymbolQueryPool(execute, maxPending = 48, now = () => performance.now()) {
  const outstanding = new Set();
  const latestByQuery = new Map();
  // Keep space for recovery while older commands still occupy their slots.
  const reserved = Math.min(4, Math.max(1, Math.floor(maxPending / 4)));
  const normalLimit = Math.max(1, maxPending - reserved);
  let nextProbeAt = 0;
  let probeDelay = 1000;
  let recoveryResponsive = false;
  let nextRecoveryId = 0;
  let lastRecoveryResponse = 0;

  return (queries, timeoutMs) => {
    const subscriptions = new Map();
    for (const query of queries) {
      const time = now();
      const existing = latestByQuery.get(query);
      if (existing && time < existing.expiresAt) {
        subscriptions.set(query, existing.subscribe);
        continue;
      }
      if (outstanding.size >= maxPending) continue;
      const recovery = outstanding.size >= normalLimit;
      if (recovery) {
        const commands = [...outstanding];
        const overdue = commands.some((entry) => entry.expiresAt <= time);
        if (!overdue) continue;
        if (commands.some((entry) =>
          entry.recoveryId > lastRecoveryResponse && entry.expiresAt <= time,
        )) {
          recoveryResponsive = false;
        }
        if (!recoveryResponsive) {
          if (time < nextProbeAt) continue;
          nextProbeAt = time + probeDelay;
          probeDelay = Math.min(probeDelay * 2, 60000);
        }
      }

      const entry = {
        expiresAt: time + timeoutMs,
        recoveryId: recovery ? ++nextRecoveryId : 0,
        subscribe: startTargetedSymbolQuery(async () => {
          try {
            const records = await execute(query);
            if (entry.recoveryId > lastRecoveryResponse) {
              lastRecoveryResponse = entry.recoveryId;
              recoveryResponsive = true;
              nextProbeAt = 0;
              probeDelay = 1000;
            }
            return records;
          } finally {
            // The provider command still owns its slot after the pipe reply expires.
            outstanding.delete(entry);
            if (latestByQuery.get(query) === entry) latestByQuery.delete(query);
          }
        }),
      };
      outstanding.add(entry);
      latestByQuery.set(query, entry);
      subscriptions.set(query, entry.subscribe);
    }
    return subscriptions;
  };
}

module.exports = {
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
};
