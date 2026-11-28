import {
  qualifiedMediaCache,
  verifyQualified,
  mediaQueue,
  type MediaLease,
} from "../../shared/qualifiedMediaCache";
import { APIError } from "../../shared/api";
import type { NavigationItem } from "./useBrowseNavigation";

export const DECODE_BUDGET = 128 * 1024 * 1024;
export { description, mediaPath, mediaKey } from "./mediaTypes";
export type { Variant, MediaRequest } from "./mediaTypes";
import { description, mediaKey, type MediaRequest } from "./mediaTypes";
export type DecodedMedia = {
  image: HTMLImageElement | HTMLCanvasElement;
  url: string;
  release: () => void;
};
type Entry = {
  key: string;
  request: MediaRequest;
  bytes: number;
  abort: AbortController;
  state: "loading" | "ready" | "retiring";
  resource?: DecodedMedia;
  promise: Promise<DecodedMedia>;
  resolve: (r: DecodedMedia) => void;
  reject: (e: unknown) => void;
};
const cancelled = () => new APIError("MEDIA_CANCELLED", "媒体请求已取消");
const emptyCanvases = new WeakMap<Document, HTMLCanvasElement[]>();

export async function decodeMedia(
  r: MediaRequest,
  signal: AbortSignal,
  priority = 0,
): Promise<DecodedMedia> {
  const lease = await qualifiedMediaCache.acquire(r, signal, priority);
  try {
    return await mediaQueue.run(signal, priority, () =>
      decodeAdmitted(r, signal, lease),
    );
  } finally {
    lease.release();
  }
}
async function decodeAdmitted(
  r: MediaRequest,
  signal: AbortSignal,
  lease: MediaLease,
): Promise<DecodedMedia> {
  const expected = description(r);
  const blob = lease.blob;
  const url = lease.url;
  let bitmap: ImageBitmap | null = null;
  let context: ImageBitmapRenderingContext | null = null;
  let free = emptyCanvases.get(document);
  if (!free) {
    free = [];
    emptyCanvases.set(document, free);
  }
  const image = free.pop() || document.createElement("canvas");
  image.width = 0;
  image.height = 0;
  image.setAttribute("role", "img");
  image.dataset.mediaOwner = mediaKey(r);
  let released = false;
  const release = () => {
    if (released) return;
    released = true;
    image.remove();
    try {
      context?.transferFromImageBitmap(null);
    } catch {
      /* Still release remaining ownership on a failed context. */
    }
    context = null;
    image.width = 0;
    image.height = 0;
    bitmap?.close();
    bitmap = null;
    if (free!.length < 3) free!.push(image);
  };
  try {
    if (signal.aborted) throw cancelled();
    bitmap = await createImageBitmap(blob, { imageOrientation: "from-image" });
    if (signal.aborted) throw cancelled();
    if (bitmap.width !== expected.width || bitmap.height !== expected.height)
      throw new APIError(
        "MEDIA_DESCRIPTION_INVALID",
        "解码尺寸与媒体描述不一致",
        409,
      );
    image.width = bitmap.width;
    image.height = bitmap.height;
    context = image.getContext("bitmaprenderer");
    if (!context)
      throw new APIError(
        "MEDIA_DECODE_UNSUPPORTED",
        "浏览器不支持受控位图显示",
        409,
      );
    // Transfer consumes bitmap ownership: no drawImage copy or second pixel buffer.
    context.transferFromImageBitmap(bitmap);
    bitmap.close();
    bitmap = null;
    return { image, url, release };
  } catch (error) {
    release();
    throw error;
  }
}

/** One owner, at most three image objects (including retiring decodes), two operations,
 * and reservations made before download/decode. No persistent cache or ticket; the shared owner retains only the active window. */
export class MediaScheduler {
  private entries = new Map<string, Entry>();
  private desired: MediaRequest[] = [];
  private waiters = new Set<() => void>();
  private closed = false;
  private generation = 0;
  private operations = 0;
  private qualificationOwner: number | null = null;
  private failures = new Map<string, unknown>();
  private checks = new Set<AbortController>();
  peakBytes = 0;
  peakObjects = 0;
  peakOperations = 0;
  constructor(
    private load = decodeMedia,
    readonly budget = DECODE_BUDGET,
    private verify = (r: MediaRequest, signal: AbortSignal) =>
      verifyQualified(r, signal),
  ) {}
  stats() {
    return {
      objects: this.entries.size,
      bytes: [...this.entries.values()].reduce((n, e) => n + e.bytes, 0),
      operations: this.operations,
      peakBytes: this.peakBytes,
      peakObjects: this.peakObjects,
      peakOperations: this.peakOperations,
    };
  }
  private notify() {
    for (const wake of [...this.waiters]) wake();
  }
  private retire(e: Entry) {
    e.abort.abort();
    if (e.state === "ready") {
      e.resource!.release();
      this.entries.delete(e.key);
    } else {
      e.state = "retiring";
      e.abort.abort();
    }
  }
  private pump() {
    if (this.closed) return;
    for (const r of this.qualificationOwner === null
      ? this.desired
      : this.desired.slice(0, 1)) {
      const key = mediaKey(r);
      if (this.entries.has(key)) continue;
      if (this.operations >= 2 || this.entries.size >= 3) break;
      let bytes: number;
      try {
        const d = description(r);
        bytes = d.width * d.height * 4;
      } catch {
        continue;
      }
      if (bytes > this.budget || this.stats().bytes + bytes > this.budget)
        continue;
      let resolve!: Entry["resolve"], reject!: Entry["reject"];
      const promise = new Promise<DecodedMedia>((yes, no) => {
        resolve = yes;
        reject = no;
      });
      // Prefetch failures have no consumer; current readers still receive the original rejection.
      void promise.catch(() => {});
      const e: Entry = {
        key,
        request: r,
        bytes,
        abort: new AbortController(),
        state: "loading",
        promise,
        resolve,
        reject,
      };
      this.entries.set(key, e);
      this.operations++;
      this.peakBytes = Math.max(this.peakBytes, this.stats().bytes);
      this.peakObjects = Math.max(this.peakObjects, this.entries.size);
      this.peakOperations = Math.max(this.peakOperations, this.operations);
      void this.load(r, e.abort.signal, r === this.desired[0] ? 0 : 20)
        .then(
          (resource) => {
            if (this.closed || e.state === "retiring") {
              resource.release();
              this.entries.delete(key);
              reject(cancelled());
            } else {
              e.state = "ready";
              e.resource = resource;
              resolve(resource);
            }
          },
          (error) => {
            this.entries.delete(key);
            if (e.state !== "retiring") {
              this.failures.set(key, error);
              this.desired = this.desired.filter((x) => mediaKey(x) !== key);
            }
            reject(error);
          },
        )
        .finally(() => {
          this.operations--;
          this.notify();
          this.pump();
        });
    }
  }
  async window(
    current: MediaRequest,
    neighbors: NavigationItem[],
    prefetch = true,
    keep?: MediaRequest,
  ): Promise<DecodedMedia> {
    if (this.closed) throw cancelled();
    const own = ++this.generation;
    for (const check of this.checks) check.abort();
    const d = description(current),
      bytes = d.width * d.height * 4;
    if (bytes > this.budget)
      throw new APIError("MEDIA_RESOURCE_LIMIT", "原图超出解码预算", 409);
    const key = mediaKey(current);
    this.failures.delete(key);
    this.notify();
    const retained = this.entries.get(key);
    this.qualificationOwner = retained ? own : null;
    const old = keep ? this.entries.get(mediaKey(keep)) : undefined;
    const sameQualification =
      keep &&
      ((keep.item.qualification_key &&
        keep.item.qualification_key === current.item.qualification_key) ||
        (keep.item.media_key &&
          keep.item.media_key === current.item.media_key));
    const keepOld =
      old?.state === "ready" &&
      old.key !== key &&
      keep?.item.asset_id === current.item.asset_id &&
      sameQualification
        ? old
        : undefined;
    this.desired = [
      current,
      ...(keepOld ? [keepOld.request] : []),
      ...(prefetch && current.variant !== "original"
        ? neighbors
            .slice(0, keepOld ? 1 : 2)
            .filter((n) => n.preview.available)
            .map((item) => ({ item, variant: "preview" as const }))
        : []),
    ];
    const wanted = new Set(this.desired.map(mediaKey));
    for (const failed of this.failures.keys())
      if (!wanted.has(failed)) this.failures.delete(failed);
    for (const e of [...this.entries.values()])
      if (!wanted.has(e.key)) this.retire(e);
    // Current has priority: release neighbors if reservations would otherwise starve it.
    if (!this.entries.has(key))
      for (const e of [...this.entries.values()]) {
        if (this.stats().bytes + bytes <= this.budget && this.entries.size < 3)
          break;
        this.retire(e);
      }
    // Qualification is current work: abort one lower-priority transfer when both
    // operation slots are occupied. A decode that ignores abort still keeps its reservation.
    if (retained && this.operations >= 2) {
      const neighbor = [...this.entries.values()]
        .reverse()
        .find((e) => e.key !== key && e.state === "loading");
      if (neighbor) this.retire(neighbor);
    }
    this.pump();
    while (
      !this.entries.has(key) ||
      this.entries.get(key)?.state === "retiring"
    ) {
      if (this.failures.has(key)) throw this.failures.get(key);
      if (this.closed || own !== this.generation) throw cancelled();
      await new Promise<void>((resolve) => {
        const wake = () => {
          this.waiters.delete(wake);
          resolve();
        };
        this.waiters.add(wake);
      });
      this.pump();
    }
    const e = this.entries.get(key)!;
    const resource = await e.promise;
    if (this.closed || own !== this.generation || e.state !== "ready")
      throw cancelled();
    if (retained) {
      // A new navigation grant permits reuse only after current physical-copy qualification.
      while (this.operations >= 2) {
        await new Promise<void>((resolve) => {
          const wake = () => {
            this.waiters.delete(wake);
            resolve();
          };
          this.waiters.add(wake);
        });
        if (this.closed || own !== this.generation) throw cancelled();
      }
      const check = new AbortController();
      this.checks.add(check);
      this.operations++;
      this.peakOperations = Math.max(this.peakOperations, this.operations);
      try {
        await this.verify(current, check.signal);
      } catch (error) {
        if (this.closed || own !== this.generation) throw cancelled();
        this.desired = this.desired.filter((r) => mediaKey(r) !== key);
        if (this.entries.get(key) === e) this.retire(e);
        throw error;
      } finally {
        if (this.qualificationOwner === own) this.qualificationOwner = null;
        check.abort();
        this.checks.delete(check);
        this.operations--;
        this.notify();
        this.pump();
      }
    }
    if (this.closed || own !== this.generation) throw cancelled();
    if (keepOld) {
      // The lower rendition was a transition lease, not a permanent neighbor.
      // Restore the steady window even if pressure retired/re-created that key.
      this.desired = [
        current,
        ...(prefetch && current.variant !== "original"
          ? neighbors
              .slice(0, 2)
              .filter((n) => n.preview.available)
              .map((item) => ({ item, variant: "preview" as const }))
          : []),
      ];
      const wanted = new Set(this.desired.map(mediaKey));
      for (const entry of [...this.entries.values()])
        if (!wanted.has(entry.key)) this.retire(entry);
      this.notify();
      this.pump();
    }
    return resource;
  }
  clear() {
    this.generation++;
    this.qualificationOwner = null;
    this.desired = [];
    this.failures.clear();
    for (const c of this.checks) c.abort();
    for (const e of [...this.entries.values()]) this.retire(e);
    this.notify();
  }
  dispose() {
    this.closed = true;
    this.clear();
  }
}

// One application-wide owner preserves reservations across unmount/re-mount and StrictMode replay.
export const viewerMediaScheduler = new MediaScheduler();
