'use strict';

const MAX_BATCH_BYTES = 128 * 1024;
const MAX_TARGETED_SYMBOLS = 256;
const IDENTIFIER = /^[A-Za-z0-9_$.-]+$/;
const LATIN_RUN = /[A-Za-z0-9]+(?:[ _-]+[A-Za-z0-9]+)*/g;
const NAMING_STYLES = ['snake', 'camel', 'pascal', 'kebab'];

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

function normalizeSymbolRecords(workspaceSymbols, documentSymbols = []) {
  const records = [];
  for (const symbol of workspaceSymbols || []) {
    const uri = symbol?.location?.uri?.toString?.();
    if (uri) {
      records.push([symbol.name, Number(symbol.kind) || 0, uri]);
    }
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
  const broad = [...String(text || '').matchAll(LATIN_RUN)]
    .flatMap((match) => match[0].split(/[ _-]+/))
    .map((word) => word.toLowerCase())
    .filter((word) => word.length >= 4)
    .sort((left, right) => right.length - left.length);
  const exact = workspaceSymbolQueries(text, Math.min(8, maxQueries), preferredStyles);
  const queries = [];
  for (const query of [...broad, ...exact]) {
    if (!queries.some((item) => item.toLowerCase() === query)) {
      queries.push(query);
    }
    if (queries.length >= maxQueries) break;
  }
  return queries;
}

module.exports = {
  MAX_BATCH_BYTES,
  MAX_TARGETED_SYMBOLS,
  chunkSymbolRecords,
  identifierStyle,
  namingStyleProfile,
  normalizeSymbolRecords,
  workspaceSymbolQueries,
  workspaceSymbolRecallQueries,
};
