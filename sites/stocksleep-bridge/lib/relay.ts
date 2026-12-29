// Authenticated durable RPC only: this module never fetches prices, sends FCM,
// or runs a monitor loop. Application requests use migration-owned D1 tables.
export type RelayDatabase = Pick<D1Database, "prepare" | "batch">;

export interface RelayEnvironment {
  DB?: RelayDatabase;
  STOCKSLEEP_DEVICE_ID?: string;
  STOCKSLEEP_DEVICE_TOKEN?: string;
  STOCKSLEEP_RELAY_PC_TOKEN?: string;
}

export interface RelayRuntime {
  now?: () => number;
  sleep?: (milliseconds: number) => Promise<void>;
  uuid?: () => string;
}

export const RELAY_POLICY = Object.freeze({
  heartbeatFreshMs: 15_000,
  sessionLeaseMs: 30_000,
  commandLifeMs: 60_000,
  commandLeaseMs: 45_000,
  responseWaitMs: 20_000,
  responsePollMs: 500,
  retentionMs: 86_400_000,
  maxOutstanding: 256,
  requestBodyBytes: 16 * 1024,
  completionBodyBytes: 64 * 1024,
  completionEnvelopeBytes: 68 * 1024,
});

type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
type JsonObject = { [key: string]: Json };
type PcState = { owner_id: string; owner_until: number; seen_at: number; health_json: string };
type Command = {
  id: string; method: string; path: string; request_hash: string; body_json: string | null;
  state: string; lease_token: string | null; lease_owner: string | null; lease_until: number | null;
  response_status: number | null; response_json: string | null; receipt_hash: string | null;
};

const IDENTIFIER = /^[A-Za-z0-9_-]{1,128}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const encoder = new TextEncoder();

class InputError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function response(body: Json, status = 200): Response {
  // HTTP's bodyless statuses stay bodyless when returned by the core API.
  return new Response(status === 204 || status === 205 || status === 304 ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "private, no-store" },
  });
}

function object(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function requiredId(value: Json | undefined): string {
  if (typeof value !== "string" || !IDENTIFIER.test(value)) throw new InputError(400, "Invalid identifier");
  return value;
}

function requiredUuid(value: Json | undefined): string {
  if (typeof value !== "string" || !UUID.test(value)) throw new InputError(400, "Invalid request identifier");
  return value.toLowerCase();
}

async function readJson(request: Request, maxBytes: number): Promise<Json> {
  const length = request.headers.get("content-length");
  if (length && (!/^\d+$/.test(length) || Number(length) > maxBytes)) {
    throw new InputError(413, "Request body too large");
  }
  if (!/^application\/json(?:\s*;|$)/i.test(request.headers.get("content-type") ?? "")) {
    throw new InputError(415, "JSON body required");
  }
  if (!request.body) throw new InputError(400, "Invalid JSON body");
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > maxBytes) {
        await reader.cancel();
        throw new InputError(413, "Request body too large");
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  try {
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)) as Json;
  } catch {
    throw new InputError(400, "Invalid JSON body");
  }
}

// Object property order and JSON whitespace do not change a request's meaning.
function canonical(value: Json): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (object(value)) return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  return JSON.stringify(value);
}

async function hash(value: string): Promise<string> {
  const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(value)));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function authorized(request: Request, expected: string): Promise<boolean> {
  const authorization = request.headers.get("authorization");
  if (!authorization?.startsWith("Bearer ") || authorization.length > 4096) return false;
  const [left, right] = await Promise.all([hash(authorization.slice(7)), hash(expected)]);
  let difference = 0;
  for (let i = 0; i < left.length; i++) difference |= left.charCodeAt(i) ^ right.charCodeAt(i);
  return difference === 0;
}

function cleanup(db: RelayDatabase, now: number): D1PreparedStatement[] {
  return [
    // Retain an expired running lease as an ordering barrier, but scrub its input.
    db.prepare("UPDATE relay_commands SET state = 'expired', body_json = NULL WHERE state IN ('pending', 'claimed') AND expires_at <= ?").bind(now),
    db.prepare("DELETE FROM relay_commands WHERE (state = 'completed' AND completed_at <= ?) OR (state = 'expired' AND expires_at <= ? AND (lease_until IS NULL OR lease_until <= ?))").bind(now - RELAY_POLICY.retentionMs, now - RELAY_POLICY.retentionMs, now),
  ];
}

function online(state: PcState | null | undefined, now: number): boolean {
  return !!state && state.owner_until > now && state.seen_at > now - RELAY_POLICY.heartbeatFreshMs;
}

function healthResult(state: PcState | null, now: number): JsonObject {
  let health: JsonObject = { status: "available", mode: "stored_only", monitoring: false,
    provider: { transport_ready: false }, delivery: { ready: false } };
  if (state) {
    const stored = JSON.parse(state.health_json) as Json;
    if (object(stored)) health = stored;
  }
  const isOnline = online(state, now);
  if (!isOnline) {
    health = { ...health, monitoring: false,
      provider: { ...(object(health.provider) ? health.provider : {}), transport_ready: false },
      delivery: { ...(object(health.delivery) ? health.delivery : {}), ready: false } };
  }
  return { ...health, relay: { ...(object(health.relay) ? health.relay : {}), pc_online: isOnline } };
}

type Route = { kind: "health" | "phone" | "heartbeat" | "claim" | "complete"; path: string };
function routeFor(request: Request, deviceId: string): Route | null {
  const url = new URL(request.url);
  const method = request.method;
  const path = url.pathname;
  let kind: Route["kind"] | undefined;
  if (method === "GET" && path === "/health") kind = "health";
  if (method === "GET" && (path === "/v1/rules" || path === "/v1/instruments")) kind = "phone";
  if (method === "PUT" && path === `/v1/devices/${deviceId}`) kind = "phone";
  if (method === "PUT" && /^\/v1\/rules\/[A-Za-z0-9_-]{1,128}$/.test(path)) kind = "phone";
  if (method === "POST" && /^\/v1\/events\/[A-Za-z0-9_-]{1,128}\/ack$/.test(path)) kind = "phone";
  if (method === "POST" && path === "/relay/heartbeat") kind = "heartbeat";
  if (method === "POST" && path === "/relay/claim") kind = "claim";
  if (method === "POST" && path === "/relay/complete") kind = "complete";
  if (!kind) return null;
  if (path === "/v1/instruments") {
    if ([...url.searchParams.keys()].some((key) => key !== "q") || url.searchParams.getAll("q").length > 1) {
      throw new InputError(400, "Invalid query");
    }
  } else if (url.search) throw new InputError(400, "Query is not allowed");
  return { kind, path: path + url.search };
}

export function createRelayHandler(environment: RelayEnvironment, runtime: RelayRuntime = {}) {
  const now = runtime.now ?? Date.now;
  const sleep = runtime.sleep ?? ((milliseconds: number) => new Promise<void>((resolve) => setTimeout(resolve, milliseconds)));
  const uuid = runtime.uuid ?? (() => crypto.randomUUID());

  async function heartbeat(request: Request, db: RelayDatabase): Promise<Response> {
    const input = await readJson(request, RELAY_POLICY.requestBodyBytes);
    if (!object(input) || !object(input.health)) throw new InputError(400, "Invalid heartbeat");
    const owner = requiredId(input.owner_id);
    if (input.device_id !== environment.STOCKSLEEP_DEVICE_ID) throw new InputError(403, "Device is not allowed");
    const timestamp = now();
    const [result] = await db.batch<{ owner_id: string }>([
      db.prepare(`INSERT INTO relay_pc_state (singleton, owner_id, owner_until, seen_at, health_json)
        VALUES (1, ?, ?, ?, ?) ON CONFLICT(singleton) DO UPDATE SET owner_id = excluded.owner_id,
        owner_until = excluded.owner_until, seen_at = excluded.seen_at, health_json = excluded.health_json
        WHERE relay_pc_state.owner_id = excluded.owner_id OR relay_pc_state.owner_until <= ? RETURNING owner_id`)
        .bind(owner, timestamp + RELAY_POLICY.sessionLeaseMs, timestamp, JSON.stringify(input.health), timestamp),
      ...cleanup(db, timestamp),
    ]);
    if (result.results.length === 0) throw new InputError(409, "PC session is owned by another process");
    return response({ accepted: true });
  }

  async function claim(request: Request, db: RelayDatabase): Promise<Response> {
    const input = await readJson(request, RELAY_POLICY.requestBodyBytes);
    if (!object(input)) throw new InputError(400, "Invalid claim");
    const owner = requiredId(input.owner_id);
    const timestamp = now();
    const leaseToken = uuid();
    const result = await db.batch<PcState | Command>([
      ...cleanup(db, timestamp),
      db.prepare(`UPDATE relay_commands SET state = 'claimed', lease_owner = ?, lease_token = ?, lease_until = ?, attempts = attempts + 1
        WHERE seq = (SELECT seq FROM relay_commands WHERE state IN ('pending', 'claimed') AND expires_at > ?
          AND (state = 'pending' OR lease_until <= ?) ORDER BY seq LIMIT 1)
        AND EXISTS (SELECT 1 FROM relay_pc_state WHERE singleton = 1 AND owner_id = ? AND owner_until > ?)
        AND NOT EXISTS (SELECT 1 FROM relay_commands WHERE state IN ('claimed', 'expired') AND lease_until > ?)
        RETURNING id, method, path, body_json, lease_token`)
        .bind(owner, leaseToken, timestamp + RELAY_POLICY.commandLeaseMs, timestamp, timestamp, owner, timestamp, timestamp),
      db.prepare("SELECT owner_id, owner_until, seen_at, health_json FROM relay_pc_state WHERE singleton = 1 AND owner_id = ? AND owner_until > ?").bind(owner, timestamp),
    ]);
    if (!result[3].results.length) throw new InputError(409, "PC session lease is not valid");
    const command = result[2].results[0] as Command | undefined;
    return response({ command: command ? { id: command.id, method: command.method, path: command.path,
      body: command.body_json === null ? null : JSON.parse(command.body_json) as Json, lease_token: command.lease_token } : null });
  }

  async function complete(request: Request, db: RelayDatabase): Promise<Response> {
    const input = await readJson(request, RELAY_POLICY.completionEnvelopeBytes);
    if (!object(input) || !Object.hasOwn(input, "body")) throw new InputError(400, "Invalid completion");
    if (encoder.encode(JSON.stringify(input.body)).byteLength > RELAY_POLICY.completionBodyBytes) {
      throw new InputError(413, "Completion body too large");
    }
    const owner = requiredId(input.owner_id);
    const id = requiredUuid(input.id);
    const lease = requiredUuid(input.lease_token);
    if (typeof input.status !== "number" || !Number.isInteger(input.status) || input.status < 200 || input.status > 599) {
      throw new InputError(400, "Invalid completion status");
    }
    const receiptHash = await hash(canonical({ owner_id: owner, id, lease_token: lease, status: input.status, body: input.body }));
    const timestamp = now();
    const result = await db.batch<Command | PcState>([
      ...cleanup(db, timestamp),
      db.prepare(`UPDATE relay_commands SET state = 'completed', body_json = NULL, completed_at = ?, response_status = ?,
        response_json = ?, receipt_hash = ? WHERE id = ? AND state = 'claimed' AND lease_owner = ?
        AND lease_token = ? AND lease_until > ? AND expires_at > ?
        AND EXISTS (SELECT 1 FROM relay_pc_state WHERE singleton = 1 AND owner_id = ? AND owner_until > ?)
        RETURNING id`).bind(timestamp, input.status, JSON.stringify(input.body), receiptHash, id, owner, lease, timestamp, timestamp, owner, timestamp),
      db.prepare("SELECT * FROM relay_commands WHERE id = ?").bind(id),
      db.prepare("SELECT owner_id, owner_until, seen_at, health_json FROM relay_pc_state WHERE singleton = 1 AND owner_id = ? AND owner_until > ?").bind(owner, timestamp),
    ]);
    if (!result[4].results.length) throw new InputError(409, "PC session lease is not valid");
    const stored = result[3].results[0] as Command | undefined;
    if (!result[2].results.length && !(stored?.state === "completed" && stored.receipt_hash === receiptHash)) {
      throw new InputError(409, "Command lease or completion is not valid");
    }
    return response({ accepted: true });
  }

  async function phone(request: Request, route: Route, db: RelayDatabase): Promise<Response> {
    const body = request.method === "GET" ? null : await readJson(request, RELAY_POLICY.requestBodyBytes);
    const headerId = request.headers.get("x-stocksleep-request-id");
    const id = headerId === null ? uuid() : requiredUuid(headerId);
    const requestHash = await hash(canonical({ method: request.method, path: route.path, body }));
    const timestamp = now();
    const result = await db.batch<Command | (PcState & { outstanding: number })>([
      ...cleanup(db, timestamp),
      db.prepare(`INSERT INTO relay_commands (id, method, path, request_hash, body_json, created_at, expires_at, state, attempts)
        SELECT ?, ?, ?, ?, ?, ?, ?, 'pending', 0
        WHERE EXISTS (SELECT 1 FROM relay_pc_state WHERE singleton = 1 AND owner_until > ? AND seen_at > ?)
        AND (SELECT COUNT(*) FROM relay_commands WHERE state IN ('pending', 'claimed')) < ?
        ON CONFLICT(id) DO NOTHING`)
        .bind(id, request.method, route.path, requestHash, body === null ? null : JSON.stringify(body), timestamp,
          timestamp + RELAY_POLICY.commandLifeMs, timestamp, timestamp - RELAY_POLICY.heartbeatFreshMs, RELAY_POLICY.maxOutstanding),
      db.prepare("SELECT * FROM relay_commands WHERE id = ?").bind(id),
      db.prepare("SELECT owner_id, owner_until, seen_at, health_json, (SELECT COUNT(*) FROM relay_commands WHERE state IN ('pending', 'claimed')) AS outstanding FROM relay_pc_state WHERE singleton = 1"),
    ]);
    const stored = result[3].results[0] as Command | undefined;
    if (!stored) {
      const state = result[4].results[0] as (PcState & { outstanding: number }) | undefined;
      throw new InputError(503, online(state, timestamp) ? "Relay queue is full" : "PC relay is offline");
    }
    if (stored.request_hash !== requestHash) throw new InputError(409, "Request identifier was used for another request");
    const deadline = timestamp + RELAY_POLICY.responseWaitMs;
    let command = stored;
    for (;;) {
      if (command.state === "completed") return response(JSON.parse(command.response_json!) as Json, command.response_status!);
      if (command.state === "expired") throw new InputError(410, "Command has expired");
      const remaining = deadline - now();
      if (remaining <= 0) throw new InputError(504, "PC response timed out");
      await sleep(Math.min(RELAY_POLICY.responsePollMs, remaining));
      const poll = await db.batch<Command>([...cleanup(db, now()), db.prepare("SELECT * FROM relay_commands WHERE id = ?").bind(id)]);
      const next = poll[2].results[0];
      if (!next) throw new InputError(410, "Command has expired");
      command = next;
    }
  }

  return async function handleRelay(request: Request): Promise<Response> {
    try {
      const { DB: db, STOCKSLEEP_DEVICE_ID: deviceId, STOCKSLEEP_DEVICE_TOKEN: deviceToken, STOCKSLEEP_RELAY_PC_TOKEN: pcToken } = environment;
      if (!db || !deviceId || !IDENTIFIER.test(deviceId) || !deviceToken || !pcToken || deviceToken === pcToken) {
        throw new InputError(503, "Relay is not configured");
      }
      const route = routeFor(request, deviceId);
      if (!route) throw new InputError(404, "Route is not available");
      const isPhone = route.kind === "phone" || route.kind === "health";
      if (!await authorized(request, isPhone ? deviceToken : pcToken)) throw new InputError(401, "Unauthorized");
      if (route.kind === "health") {
        const timestamp = now();
        const result = await db.batch<PcState>([...cleanup(db, timestamp), db.prepare("SELECT owner_id, owner_until, seen_at, health_json FROM relay_pc_state WHERE singleton = 1")]);
        return response(healthResult(result[2].results[0] ?? null, timestamp));
      }
      if (route.kind === "heartbeat") return await heartbeat(request, db);
      if (route.kind === "claim") return await claim(request, db);
      if (route.kind === "complete") return await complete(request, db);
      return await phone(request, route, db);
    } catch (error) {
      if (error instanceof InputError) return response({ detail: error.message }, error.status);
      // D1 errors can include query or input details. Never log or reflect them.
      return response({ detail: "Relay temporarily unavailable" }, 503);
    }
  };
}
