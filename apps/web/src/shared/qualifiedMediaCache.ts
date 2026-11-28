import {
  APIError,
  checkImage,
  mediaBlob,
  subscribeSessionRevision,
} from "./api";
import {
  description,
  encodedSize,
  mediaKey,
  mediaPath,
  type MediaRequest,
} from "../features/library/mediaTypes";

type Entry = {
  key: string;
  blob: Blob;
  url: string;
  bytes: number;
  pins: number;
  touched: number;
  evicted: boolean;
};
export type MediaLease = {
  blob: Blob;
  url: string;
  key: string;
  release: () => void;
};
type Flight = {
  abort: AbortController;
  users: Set<symbol>;
  promise: Promise<Entry>;
  settled: boolean;
};
const cancelled = () => new APIError("MEDIA_CANCELLED", "媒体请求已取消");

/** Network qualification/download and decode are separate jobs, never nested slots. */
export class MediaQueue {
  active = 0;
  peak = 0;
  private pending: {
    signal: AbortSignal;
    priority: number;
    start: () => void;
    reject: (e: unknown) => void;
    cleanup: () => void;
  }[] = [];
  promote(signal: AbortSignal, priority: number) {
    for (const job of this.pending)
      if (job.signal === signal)
        job.priority = Math.min(job.priority, priority);
    this.pending.sort((a, b) => a.priority - b.priority);
  }
  run<T>(
    signal: AbortSignal,
    priority: number,
    action: () => Promise<T>,
  ): Promise<T> {
    if (signal.aborted) return Promise.reject(cancelled());
    return new Promise<T>((resolve, reject) => {
      const job = {
        signal,
        priority,
        reject,
        cleanup: () => signal.removeEventListener("abort", abort),
        start: () => {
          job.cleanup();
          this.active++;
          this.peak = Math.max(this.peak, this.active);
          void Promise.resolve()
            .then(action)
            .then(resolve, reject)
            .finally(() => {
              this.active--;
              this.pump();
            });
        },
      };
      const abort = () => {
        const i = this.pending.indexOf(job);
        if (i >= 0) {
          this.pending.splice(i, 1);
          job.cleanup();
          reject(cancelled());
        }
      };
      if (this.pending.length >= 128) {
        reject(new APIError("MEDIA_BUSY", "媒体队列繁忙", 429));
        return;
      }
      signal.addEventListener("abort", abort, { once: true });
      this.pending.push(job);
      this.pending.sort((a, b) => a.priority - b.priority);
      this.pump();
    });
  }
  private pump() {
    while (this.active < 2 && this.pending.length) {
      const job = this.pending.shift()!;
      if (job.signal.aborted) {
        job.cleanup();
        job.reject(cancelled());
      } else job.start();
    }
  }
}
export const mediaQueue = new MediaQueue();

export class QualifiedMediaCache {
  private entries = new Map<string, Entry>();
  // Invalidated but still leased blobs remain charged until the last consumer releases.
  private resident = new Set<Entry>();
  private flights = new Map<string, Flight>();
  private epoch = 0;
  private reserved = 0;
  private reservedEntries = 0;
  private clock = 0;
  // Lifetime counters; clear() invalidates content but does not reset diagnostics.
  private hits = 0;
  private misses = 0;
  private singleFlightHits = 0;
  private blobCreations = 0;
  private prefetchHits = 0;
  peakBytes = 0;
  peakEntries = 0;
  constructor(
    readonly maxBytes = 32 * 1024 * 1024,
    readonly maxEntries = 64,
    private fetchBlob = (r: MediaRequest, signal: AbortSignal, max: number) =>
      mediaBlob(mediaPath(r), signal, description(r), max),
    private verify = (r: MediaRequest, signal: AbortSignal) =>
      checkImage(mediaPath(r), signal, description(r)),
  ) {}
  stats() {
    return {
      bytes: [...this.resident].reduce((n, e) => n + e.bytes, 0),
      entries: this.resident.size,
      reserved: this.reserved,
      reservedEntries: this.reservedEntries,
      peakBytes: this.peakBytes,
      peakEntries: this.peakEntries,
      hits: this.hits,
      misses: this.misses,
      singleFlightHits: this.singleFlightHits,
      blobCreations: this.blobCreations,
      prefetchHits: this.prefetchHits,
    };
  }
  private recordPeak() {
    this.peakBytes = Math.max(
      this.peakBytes,
      this.stats().bytes + this.reserved,
    );
    this.peakEntries = Math.max(
      this.peakEntries,
      this.resident.size + this.reservedEntries,
    );
  }
  private unpin(entry: Entry) {
    entry.pins = Math.max(0, entry.pins - 1);
    if (entry.evicted && !entry.pins) this.resident.delete(entry);
  }
  private evict(entry: Entry) {
    if (this.entries.get(entry.key) === entry) this.entries.delete(entry.key);
    if (!entry.evicted) {
      entry.evicted = true;
      URL.revokeObjectURL(entry.url);
    }
    if (!entry.pins) this.resident.delete(entry);
  }
  private makeRoom(bytes: number) {
    for (const e of [...this.entries.values()].sort(
      (a, b) => a.touched - b.touched,
    )) {
      if (
        this.stats().bytes + this.reserved + bytes <= this.maxBytes &&
        this.resident.size + this.reservedEntries < this.maxEntries
      )
        break;
      if (!e.pins) this.evict(e);
    }
    if (
      this.stats().bytes + this.reserved + bytes > this.maxBytes ||
      this.resident.size + this.reservedEntries >= this.maxEntries
    )
      throw new APIError(
        "MEDIA_CACHE_BUSY",
        "可用媒体缓存不足，请使用较小预览或稍后重试",
        429,
      );
  }
  private lease(entry: Entry): MediaLease {
    if (entry.evicted) throw cancelled();
    entry.pins++;
    entry.touched = ++this.clock;
    let released = false;
    return {
      blob: entry.blob,
      url: entry.url,
      key: entry.key,
      release: () => {
        if (!released) {
          released = true;
          this.unpin(entry);
        }
      },
    };
  }
  private async qualifiedLease(
    entry: Entry,
    r: MediaRequest,
    signal: AbortSignal,
    priority: number,
    epoch: number,
  ) {
    if (entry.evicted) throw cancelled();
    entry.pins++;
    try {
      await mediaQueue.run(signal, priority, () => this.verify(r, signal));
      if (signal.aborted || epoch !== this.epoch || entry.evicted)
        throw cancelled();
      return this.lease(entry);
    } finally {
      this.unpin(entry);
    }
  }
  /** Warming is not a display grant. A resident immutable key requires no
   * network check here: no bytes, URL or lease escape this void-only method.
   * Actual consumers must still use acquire() and its fresh HEAD validation. */
  async prefetch(
    r: MediaRequest,
    signal: AbortSignal,
    priority = 20,
  ): Promise<void> {
    if (signal.aborted) throw cancelled();
    if (this.entries.has(mediaKey(r))) {
      this.prefetchHits++;
      return;
    }
    const lease = await this.acquire(r, signal, priority);
    lease.release();
  }
  async acquire(
    r: MediaRequest,
    signal: AbortSignal,
    priority = 0,
  ): Promise<MediaLease> {
    if (signal.aborted) throw cancelled();
    const key = mediaKey(r),
      epoch = this.epoch;
    const existing = this.entries.get(key);
    // Immutable content stays useful until LRU/qualification/session invalidation.
    // A fresh HEAD, not a wall-clock Blob TTL, governs every cached grant.
    if (existing) {
      const lease = await this.qualifiedLease(
        existing,
        r,
        signal,
        priority,
        epoch,
      );
      this.hits++;
      return lease;
    }
    let flight = this.flights.get(key),
      created = false;
    if (!flight || flight.abort.signal.aborted) {
      const d = description(r),
        declared = encodedSize(r);
      const reservation =
        declared ?? Math.min(this.maxBytes, d.width * d.height * 4 + 65536);
      if (
        !Number.isSafeInteger(reservation) ||
        reservation <= 0 ||
        reservation > this.maxBytes
      )
        throw new APIError("MEDIA_RESOURCE_LIMIT", "媒体超过压缩缓存预算", 409);
      this.makeRoom(reservation);
      this.misses++;
      this.reserved += reservation;
      this.reservedEntries++;
      this.recordPeak();
      let reserved = true;
      const releaseReservation = () => {
        if (reserved) {
          reserved = false;
          this.reserved -= reservation;
          this.reservedEntries--;
        }
      };
      const abort = new AbortController();
      flight = {
        abort,
        users: new Set(),
        settled: false,
        promise: Promise.resolve(null as unknown as Entry),
      };
      const own = flight;
      created = true;
      this.flights.set(key, own);
      const read = async () => {
        const blob = await this.fetchBlob(r, abort.signal, reservation);
        if (abort.signal.aborted || epoch !== this.epoch) throw cancelled();
        if (
          blob.size > reservation ||
          (declared !== undefined && blob.size !== declared)
        )
          throw new APIError(
            "MEDIA_DESCRIPTION_INVALID",
            "媒体长度与描述不符",
            409,
          );
        const entry: Entry = {
          key,
          blob,
          url: URL.createObjectURL(blob),
          bytes: blob.size,
          pins: 1,
          touched: ++this.clock,
          evicted: false,
        };
        this.blobCreations++;
        releaseReservation();
        this.entries.set(key, entry);
        this.resident.add(entry);
        this.recordPeak();
        // Publication pin covers promise consumers before the next task can evict.
        setTimeout(() => this.unpin(entry), 0);
        return entry;
      };
      own.promise = mediaQueue.run(abort.signal, priority, read).finally(() => {
        releaseReservation();
        own.settled = true;
        if (this.flights.get(key) === own) this.flights.delete(key);
      });
      void own.promise.catch(() => {});
    } else mediaQueue.promote(flight.abort.signal, priority);
    const own = flight,
      token = Symbol();
    own.users.add(token);
    let listener = () => {};
    try {
      const entry = await Promise.race([
        own.promise,
        new Promise<never>((_, reject) => {
          listener = () => {
            own.users.delete(token);
            if (!own.users.size && !own.settled) own.abort.abort();
            reject(cancelled());
          };
          signal.addEventListener("abort", listener, { once: true });
        }),
      ]);
      if (signal.aborted || epoch !== this.epoch) throw cancelled();
      // Only the initiating request was qualified by GET. A follower may carry
      // a different/expired ticket even when its immutable content key matches.
      if (created) return this.lease(entry);
      const lease = await this.qualifiedLease(
        entry,
        r,
        signal,
        priority,
        epoch,
      );
      this.hits++;
      this.singleFlightHits++;
      return lease;
    } finally {
      signal.removeEventListener("abort", listener);
      own.users.delete(token);
      if (!own.users.size && !own.settled) own.abort.abort();
    }
  }
  clear() {
    this.epoch++;
    for (const flight of this.flights.values()) flight.abort.abort();
    this.flights.clear();
    for (const entry of [...this.entries.values()]) this.evict(entry);
  }
}
export const qualifiedMediaCache = new QualifiedMediaCache();
subscribeSessionRevision(() => qualifiedMediaCache.clear());
export const verifyQualified = (r: MediaRequest, signal: AbortSignal) =>
  mediaQueue.run(signal, 0, () =>
    checkImage(mediaPath(r), signal, description(r)),
  );
