import { lifetime } from "./state.js?v=63";

export async function api(path, opts = {}) {
  const res = await fetch(path, {
    signal: lifetime.signal,
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const msg =
      (data && (data.error || data.detail || data.reason)) || `HTTP ${res.status}`;
    const err = new Error(msg);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  if (opts.method && opts.method !== "GET") invalidateReads();
  return data;
}

// Share concurrent reads. A write or dirty event during a read requires one
// trailing request, even when the previous response failed.
const reads = new Map();
const restores = new Map();

export function invalidateReads() {
  for (const read of reads.values()) read.dirty = true;
}

export function readLatest(path) {
  if (reads.has(path)) return reads.get(path).promise;
  const read = {};
  reads.set(path, read);
  read.promise = (async () => {
    try {
      do {
        read.dirty = false;
        try {
          const result = await api(path);
          if (!read.dirty) return result;
        } catch (error) {
          if (!read.dirty) throw error;
        }
      } while (read.dirty);
    } finally {
      reads.delete(path);
    }
  })();
  return read.promise;
}

export function restoreOnce(path, body) {
  if (!restores.has(path)) {
    const request = api(path, { method: "POST", body: JSON.stringify(body) });
    restores.set(path, request.finally(() => restores.delete(path)));
  }
  return restores.get(path);
}
