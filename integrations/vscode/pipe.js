'use strict';

const MAGIC = 0x50545743;
const VERSION = 1;
const HEADER_SIZE = 40;
const MAX_TEXT_BYTES = 4 * 1024 * 1024;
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

const MAX_QUEUE_BYTES = 8 * 1024 * 1024;
const MAX_QUEUE_FRAMES = 128;
const DRAIN_TIMEOUT_MS = 2000;

function encodeFrame(operation, session, revision, text = '', status = 0) {
  const bytes = text.length * 2;
  if (bytes > MAX_TEXT_BYTES) throw new RangeError('TSF payload exceeds 4 MiB');
  const frame = Buffer.alloc(HEADER_SIZE + bytes);
  frame.writeUInt32LE(MAGIC, 0);
  frame.writeUInt16LE(VERSION, 4);
  frame.writeUInt16LE(operation, 6);
  frame.writeBigUInt64LE(BigInt(revision), 8);
  session.copy(frame, 16);
  frame.writeUInt32LE(bytes, 32);
  frame.writeUInt32LE(status, 36);
  frame.write(text, HEADER_SIZE, bytes, 'utf16le');
  return frame;
}

// A connection owns its decoder, serialized edit chain and all outstanding
// writes. No asynchronous callback ever looks up the next connection's socket.
class PipeConnection {
  constructor(socket, handle) {
    this.socket = socket;
    this.handle = handle;
    this.dispatch = Promise.resolve();
    this.pendingFrames = 0;
    this.pendingBytes = 0;
    this.header = Buffer.alloc(HEADER_SIZE);
    this.filled = 0;
    this.controls = [];
    this.controlBytes = 0;
    this.closed = false;
    socket.on('data', (chunk) => this.receive(chunk));
    socket.on('error', () => this.close());
    socket.once('close', () => this.close());
    socket.on('drain', () => {
      clearTimeout(this.drainTimer);
      this.drainTimer = undefined;
      while (!this.closed && !this.drainTimer && this.controls.length) {
        const buffer = this.controls.shift();
        this.controlBytes -= buffer.length;
        this.write(buffer);
      }
      this.scheduleBackground();
    });
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    clearTimeout(this.drainTimer);
    clearImmediate(this.background);
    this.controls.length = 0;
    this.snapshot = undefined;
    this.symbols = undefined;
    this.committedSymbols = undefined;
    this.payload = undefined;
    this.socket.destroy();
  }

  receive(chunk) {
    // Fill each header/payload in place, including across fragmented reads.
    let offset = 0;
    while (!this.closed && offset < chunk.length) {
      const target = this.payload || this.header;
      const consumed = chunk.copy(target, this.filled, offset);
      this.filled += consumed;
      offset += consumed;
      if (this.filled < target.length) return;
      this.filled = 0;
      const h = this.header;
      const bytes = h.readUInt32LE(32);
      if (!this.payload) {
        if (h.readUInt32LE(0) !== MAGIC || h.readUInt16LE(4) !== VERSION ||
            bytes > MAX_TEXT_BYTES || bytes % 2 ||
            this.pendingFrames >= MAX_QUEUE_FRAMES || this.pendingBytes + bytes > MAX_QUEUE_BYTES) {
          this.close();
          return;
        }
        if (bytes) {
          this.payload = Buffer.alloc(bytes);
          continue;
        }
      }
      const frame = {
        operation: h.readUInt16LE(6),
        revision: h.readBigUInt64LE(8),
        session: Buffer.from(h.subarray(16, 32)),
        status: h.readUInt32LE(36),
        text: this.payload?.toString('utf16le') || '',
      };
      this.payload = undefined;
      this.pendingFrames += 1;
      this.pendingBytes += bytes;
      this.dispatch = this.dispatch.then(async () => {
        try {
          if (!this.closed) await this.handle(frame);
        } catch {
          this.close();
        } finally {
          this.pendingFrames -= 1;
          this.pendingBytes -= bytes;
        }
      });
    }
  }

  write(buffer) {
    try {
      // A false return means the buffer was accepted. Do not replay it.
      if (!this.socket.write(buffer) && !this.closed) {
        this.drainTimer = setTimeout(() => this.close(), DRAIN_TIMEOUT_MS);
        this.drainTimer.unref();
      }
    } catch {
      this.close();
    }
  }

  send(operation, session, revision, text = '', status = 0) {
    if (this.closed) return;
    if (text.length * 2 > MAX_TEXT_BYTES || this.controls.length >= MAX_QUEUE_FRAMES ||
        this.controlBytes + HEADER_SIZE + text.length * 2 > MAX_QUEUE_BYTES) {
      // Never silently discard an ACK or termination notification.
      this.close();
      return;
    }
    const buffer = encodeFrame(operation, session, revision, text, status);
    if (this.drainTimer) {
      this.controls.push(buffer);
      this.controlBytes += buffer.length;
    } else {
      this.write(buffer);
    }
  }

  reply(frame, status, text = '') {
    if (text.length * 2 > MAX_TEXT_BYTES) {
      this.send(frame.operation | ACK, frame.session, frame.revision, '', STATUS.INVALID_FRAME);
      return;
    }
    this.send(frame.operation | ACK, frame.session, frame.revision, text, status);
  }

  // Tracking updates are absolute. Keep just the latest and defer even the
  // document read until the pipe can accept data. Baselines use send().
  queueSnapshot(produce) {
    if (this.closed) return;
    this.snapshot = produce;
    this.scheduleBackground();
  }

  publishSymbols(snapshot) {
    if (this.closed || !snapshot) return;
    this.symbols = snapshot;
    this.batch = 0;
    this.scheduleBackground();
  }

  scheduleBackground() {
    if (this.closed || this.drainTimer || this.background || (!this.snapshot && !this.symbols)) return;
    this.background = setImmediate(() => {
      this.background = undefined;
      if (this.closed || this.drainTimer) return;
      const produce = this.snapshot;
      this.snapshot = undefined;
      if (produce) produce();
      // Send one batch per turn so that a large workspace cannot starve ACKs.
      const next = this.symbols;
      if (next && !this.closed && !this.drainTimer) {
        const revision = this.batch++;
        if (revision < next.batches.length) {
          this.send(OP.WORKSPACE_SYMBOL_BATCH, next.session, revision, next.batches[revision]);
        } else {
          this.symbols = undefined;
          this.send(OP.WORKSPACE_SYMBOL_COMMIT, next.session, revision,
            JSON.stringify({ batches: revision, symbols: next.symbols }));
          // Queries share this ordered stream. Never advertise an ID before
          // its commit frame, even if the next publication is already pending.
          if (!this.closed) {
            const { session, symbols, namingStyles, namingStyleProfile } = next;
            this.committedSymbols = { session, symbols, namingStyles, namingStyleProfile };
          }
        }
      }
      this.scheduleBackground();
    });
  }
}

module.exports = { PipeConnection, encodeFrame, OP, STATUS, MAX_TEXT_BYTES };
