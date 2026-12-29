import test from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createRelayHandler, RELAY_POLICY } from "../lib/relay.ts";
import { SQLiteD1 } from "./sqlite-d1.mjs";

const DEVICE = "synthetic-device";
const DEVICE_TOKEN = "synthetic-device-auth";
const PC_TOKEN = "synthetic-pc-auth";
const health = { status: "available", mode: "live", monitoring: true,
  provider: { transport_ready: true, name: "synthetic" }, delivery: { ready: true } };

test("night operations preserve the authenticated device route and never turn a stale heartbeat green", async (t) => {
  const f = fixture(t);
  const path = "/v1/devices/" + DEVICE;
  await f.beat();
  for (const night of [{ op: "start", session_id: randomUUID() }, { op: "report" },
    { op: "context", event_id: "sample" }, { op: "simulate",
      rule: { symbol: "AAPL", direction: "rise", options: { anchor: "activation", action: "record" }, change_percent: "3" } }]) {
    const response = { is_test: true, op: night.op, samples: 0 };
    f.serveOnNextSleep(200, response, (command) => {
      assert.equal(command.path, path);
      assert.equal(command.method, "PUT");
      assert.deepEqual(command.body, { night });
    });
    const result = await f.call("PUT", path, { night });
    assert.equal(result.status, 200);
    assert.deepEqual(await result.json(), response);
  }
  f.advance(RELAY_POLICY.heartbeatFreshMs + 1);
  const offline = await (await f.call("GET", "/health")).json();
  assert.equal(offline.monitoring, false);
  assert.equal(offline.relay.pc_online, false);
  assert.equal((await f.call("PUT", path, { night: { op: "status" } })).status, 503);
});

test("large rule reply and read-only batches cross the paired relay unchanged", async (t) => {
  const f = fixture(t);
  await f.beat();
  const reason = { detail: "Core response too large" };
  f.serveOnNextSleep(502, reason, (cmd) => assert.equal(cmd.path, "/v1/rules"));
  const tooLarge = await f.call("GET", "/v1/rules");
  assert.equal(tooLarge.status, 502);
  assert.deepEqual(await tooLarge.json(), reason);
  const path = "/v1/devices/" + DEVICE;
  const ids = Array.from({ length: 32 }, (_, i) => String(i).padStart(128, "x"));
  const body = { night: { op: "rule_batch", rule_ids: ids } };
  const reply = { rules: ids.slice(1).map((rule_id) => ({ rule_id, deleted: true })), missing: [ids[0]] };
  f.serveOnNextSleep(200, reply, (cmd) => {
    assert.equal(cmd.method, "PUT");
    assert.equal(cmd.path, path);
    assert.deepEqual(cmd.body, body);
  });
  const result = await f.call("PUT", path, body);
  assert.equal(result.status, 200);
  assert.deepEqual(await result.json(), reply);
});

function fixture(t) {
  const db = new SQLiteD1();
  t.after(() => db.close());
  let current = 1_000_000;
  let hook = null;
  const sleeps = [];
  const handle = createRelayHandler({ DB: db, STOCKSLEEP_DEVICE_ID: DEVICE,
    STOCKSLEEP_DEVICE_TOKEN: DEVICE_TOKEN, STOCKSLEEP_RELAY_PC_TOKEN: PC_TOKEN }, {
    now: () => current,
    sleep: async (milliseconds) => { sleeps.push(milliseconds); current += milliseconds; if (hook) await hook(); },
  });
  function request(method, route, body, token = DEVICE_TOKEN, id = undefined, extraHeaders = {}) {
    const headers = { authorization: `Bearer ${token}`, ...extraHeaders };
    if (id !== undefined) headers["x-stocksleep-request-id"] = id;
    if (body !== undefined) headers["content-type"] = "application/json";
    return new Request(`https://synthetic.invalid${route}`, { method, headers,
      ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
  }
  const call = (method, route, body, token, id, extra) => handle(request(method, route, body, token, id, extra));
  const beat = (owner = "pc-one", customHealth = health, device = DEVICE) => call("POST", "/relay/heartbeat",
    { owner_id: owner, device_id: device, health: customHealth }, PC_TOKEN);
  const claim = async (owner = "pc-one") => {
    const result = await call("POST", "/relay/claim", { owner_id: owner }, PC_TOKEN);
    assert.equal(result.status, 200);
    return (await result.json()).command;
  };
  const complete = (command, status = 200, body = { accepted: true }, owner = "pc-one") => call("POST", "/relay/complete",
    { owner_id: owner, id: command.id, lease_token: command.lease_token, status, body }, PC_TOKEN);
  const seed = (id = randomUUID(), method = "PUT", route = "/v1/rules/r1", body = { enabled: true },
    expires = current + RELAY_POLICY.commandLifeMs) => {
    db.sqlite.prepare(`INSERT INTO relay_commands (id, method, path, request_hash, body_json, created_at, expires_at)
      VALUES (?, ?, ?, 'synthetic-fixture-hash', ?, ?, ?)`).run(id, method, route, JSON.stringify(body), current, expires);
    return id;
  };
  const serveOnNextSleep = (status = 200, body = { accepted: true }, inspect = () => {}) => {
    hook = async () => {
      hook = null;
      const command = await claim();
      assert.ok(command);
      inspect(command);
      assert.equal((await complete(command, status, body)).status, 200);
    };
  };
  return { db, handle, request, call, beat, claim, complete, seed, sleeps, serveOnNextSleep,
    time: () => current, advance: (milliseconds) => { current += milliseconds; }, setHook: (value) => { hook = value; } };
}

test("migration creates durable queue indexes and the singleton constraint", (t) => {
  const f = fixture(t);
  const names = f.db.sqlite.prepare("SELECT name FROM sqlite_master WHERE type = 'index'").all().map((row) => row.name);
  for (const expected of ["relay_command_id", "relay_command_queue", "relay_command_lease", "relay_command_expiry", "relay_command_retention"]) {
    assert.ok(names.includes(expected));
  }
  assert.throws(() => f.db.sqlite.prepare("INSERT INTO relay_pc_state VALUES (2, 'owner', 1, 1, '{}')").run());
});

test("device and PC bearer permissions are separate; service-access header cannot replace app auth", async (t) => {
  const f = fixture(t);
  assert.equal((await f.call("GET", "/health", undefined, PC_TOKEN)).status, 401);
  assert.equal((await f.call("POST", "/relay/heartbeat", { owner_id: "pc-one", device_id: DEVICE, health }, DEVICE_TOKEN)).status, 401);
  const result = await f.handle(new Request("https://synthetic.invalid/health", { headers: { "OAI-Sites-Authorization": "Bearer synthetic-service-auth" } }));
  assert.equal(result.status, 401);
  assert.equal(f.db.batchCount, 0);
});

test("health starts offline with private no-store and never fabricates monitoring", async (t) => {
  const f = fixture(t);
  const result = await f.call("GET", "/health");
  assert.equal(result.status, 200);
  assert.equal(result.headers.get("cache-control"), "private, no-store");
  assert.deepEqual(await result.json(), { status: "available", mode: "stored_only", monitoring: false,
    provider: { transport_ready: false }, delivery: { ready: false }, relay: { pc_online: false } });
});

test("heartbeat health preserves PC monitoring and becomes false exactly at 15 seconds", async (t) => {
  const f = fixture(t);
  assert.equal((await f.beat("pc-one", { ...health, monitoring: false })).status, 200);
  const initial = await (await f.call("GET", "/health")).json();
  assert.equal(initial.monitoring, false);
  assert.equal(initial.relay.pc_online, true);
  assert.equal((await f.beat()).status, 200);
  f.advance(14_999);
  assert.equal((await (await f.call("GET", "/health")).json()).monitoring, true);
  f.advance(1);
  const stale = await (await f.call("GET", "/health")).json();
  assert.equal(stale.monitoring, false);
  assert.equal(stale.provider.transport_ready, false);
  assert.equal(stale.provider.name, "synthetic");
  assert.equal(stale.delivery.ready, false);
  assert.equal(stale.relay.pc_online, false);
  assert.equal((await f.call("PUT", "/v1/rules/r1", {})).status, 503);
  assert.equal(f.db.rows().length, 0);
});

test("expired PC session forces health offline even when stored seen_at is fresh", async (t) => {
  const f = fixture(t);
  await f.beat();
  f.db.sqlite.prepare("UPDATE relay_pc_state SET owner_until = ?").run(f.time());
  const result = await (await f.call("GET", "/health")).json();
  assert.equal(result.relay.pc_online, false);
  assert.equal(result.monitoring, false);
});

test("unknown, TEST, arbitrary proxy, wrong-device, malformed-ID and unsupported-method paths are rejected", async (t) => {
  const f = fixture(t);
  for (const [method, route] of [["POST", "/v1/test"], ["POST", "/v1/test-alarm"], ["GET", "/proxy?url=https://example.com"],
    ["PUT", "/v1/devices/other-device"], ["PUT", "/v1/rules/bad%2Fid"], ["POST", "/v1/events/x"], ["DELETE", "/v1/rules/r1"]]) {
    assert.equal((await f.call(method, route, method === "GET" ? undefined : {})).status, 404);
  }
  assert.equal(f.db.batchCount, 0);
});

test("only instrument q query is permitted; allowed query is delivered unchanged", async (t) => {
  const f = fixture(t);
  for (const route of ["/health?q=x", "/v1/rules?url=x", "/v1/instruments?q=a&q=b", "/v1/instruments?other=x"]) {
    assert.equal((await f.call("GET", route)).status, 400);
  }
  await f.beat();
  f.serveOnNextSleep(200, [{ symbol: "SYNTH" }], (command) => assert.equal(command.path, "/v1/instruments?q=SYNTH%20A"));
  const result = await f.call("GET", "/v1/instruments?q=SYNTH%20A");
  assert.equal(result.status, 200);
  assert.deepEqual(await result.json(), [{ symbol: "SYNTH" }]);
});

test("16 KiB input limit counts actual UTF-8 bytes and does not reflect secrets", async (t) => {
  const f = fixture(t);
  await f.beat();
  const secret = "synthetic-fcm-token";
  const result = await f.call("PUT", `/v1/devices/${DEVICE}`, { fcm_token: secret, padding: "한".repeat(6000) });
  assert.equal(result.status, 413);
  assert.equal((await result.text()).includes(secret), false);
  assert.equal(f.db.rows().length, 0);
  const bad = new Request(`https://synthetic.invalid/v1/devices/${DEVICE}`, { method: "PUT",
    headers: { authorization: `Bearer ${DEVICE_TOKEN}`, "content-type": "application/json" }, body: `{"secret":"${secret}"` });
  const malformed = await f.handle(bad);
  assert.equal(malformed.status, 400);
  assert.equal((await malformed.text()).includes(secret), false);
});

test("valid body at 16 KiB is accepted and a byte beyond is rejected", async (t) => {
  const f = fixture(t);
  await f.beat();
  const envelope = JSON.stringify({ value: "" }).length;
  f.serveOnNextSleep();
  assert.equal((await f.call("PUT", "/v1/rules/r1", { value: "a".repeat(RELAY_POLICY.requestBodyBytes - envelope) })).status, 200);
  assert.equal((await f.call("PUT", "/v1/rules/r1", { value: "a".repeat(RELAY_POLICY.requestBodyBytes - envelope + 1) })).status, 413);
});

test("owner acquisition and renewal are atomic; another owner takes over only after 30 seconds", async (t) => {
  const f = fixture(t);
  const responses = await Promise.all([f.beat("pc-one"), f.beat("pc-two")]);
  assert.deepEqual(responses.map((result) => result.status).sort(), [200, 409]);
  const owner = f.db.sqlite.prepare("SELECT owner_id FROM relay_pc_state").get().owner_id;
  const contender = owner === "pc-one" ? "pc-two" : "pc-one";
  assert.equal((await f.beat(owner)).status, 200);
  assert.equal((await f.beat(contender)).status, 409);
  f.advance(30_000);
  assert.equal((await f.beat(contender)).status, 200);
  assert.equal((await f.call("POST", "/relay/claim", { owner_id: owner }, PC_TOKEN)).status, 409);
});

test("heartbeat for another configured device is refused without a session", async (t) => {
  const f = fixture(t);
  assert.equal((await f.beat("pc-one", health, "wrong-device")).status, 403);
  assert.equal(f.db.sqlite.prepare("SELECT COUNT(*) AS n FROM relay_pc_state").get().n, 0);
});

test("movement rules keep the integer window and exact percentage through claim, receipt and retry", async (t) => {
  const f = fixture(t);
  await f.beat();
  for (const direction of ["rise", "fall"]) {
    const path = "/v1/rules/" + direction;
    const body = { symbol: "AAPL", currency: "USD", direction, change_percent: "3.000000000001",
      window_minutes: 5, version: 1, activation_id: direction + "-1", enabled: true, deleted: false };
    const id = randomUUID();
    // The PC response is a fixture. Only the relay and its SQL execute here.
    const receipt = { rule: { ...body, rule_id: direction }, monitoring: false, instrument_validated: true };
    f.serveOnNextSleep(200, receipt, command => {
      assert.equal(command.path, path);
      assert.deepEqual(command.body, body);
      assert.equal("target_price" in command.body, false);
    });
    const send = (data) => f.call("PUT", path, data, DEVICE_TOKEN, id);
    assert.deepEqual(await (await send(body)).json(), receipt);
    assert.deepEqual(await (await send(body)).json(), receipt);
    assert.equal((await send({ ...body, window_minutes: 6 })).status, 409);
    assert.equal(await f.claim(), null);
  }
});

test("claim returns oldest seq once under concurrent claims and blocks later commands during a live lease", async (t) => {
  const f = fixture(t);
  await f.beat();
  const first = f.seed();
  const second = f.seed();
  const claims = await Promise.all([f.claim(), f.claim(), f.claim()]);
  assert.equal(claims.filter(Boolean).length, 1);
  const command = claims.find(Boolean);
  assert.equal(command.id, first);
  assert.equal(f.db.row(first).attempts, 1);
  assert.equal(f.db.row(second).attempts, 0);
  assert.equal(await f.claim(), null);
  assert.equal((await f.complete(command)).status, 200);
  assert.equal((await f.claim()).id, second);
});

test("expired pending commands are scrubbed and never claimed", async (t) => {
  const f = fixture(t);
  await f.beat();
  const expired = f.seed(randomUUID(), "PUT", "/v1/devices/synthetic-device", { fcm_token: "synthetic-fcm-token" }, f.time());
  const later = f.seed();
  assert.equal((await f.claim()).id, later);
  assert.equal(f.db.row(expired).state, "expired");
  assert.equal(f.db.row(expired).body_json, null);
  assert.equal(f.db.row(expired).attempts, 0);
});

test("reclaimed command gets a new lease and old completion cannot overwrite it", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = f.seed();
  const old = await f.claim();
  f.advance(45_000);
  await f.beat();
  const newer = await f.claim();
  assert.equal(newer.id, id);
  assert.notEqual(newer.lease_token, old.lease_token);
  assert.equal(f.db.row(id).attempts, 2);
  assert.equal((await f.complete(old, 200, { version: "old" })).status, 409);
  assert.equal(f.db.row(id).response_json, null);
  assert.equal((await f.complete(newer, 202, { version: "new" })).status, 200);
  assert.equal((await f.complete(old, 200, { version: "old" })).status, 409);
  assert.equal(f.db.row(id).response_json, '{"version":"new"}');
});

test("60-second expiry scrubs a running command but keeps its ordering barrier to the lease deadline", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = f.seed();
  f.advance(40_000);
  await f.beat();
  const old = await f.claim();
  f.advance(20_000);
  await f.beat();
  const later = f.seed();
  assert.equal(await f.claim(), null);
  assert.equal(f.db.row(id).state, "expired");
  assert.equal(f.db.row(id).body_json, null);
  assert.equal((await f.complete(old)).status, 409);
  f.advance(25_000);
  await f.beat();
  assert.equal((await f.claim()).id, later);
});

test("completion needs both owner session and unexpired matching command lease", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = f.seed();
  const command = await f.claim();
  assert.equal((await f.complete({ ...command, lease_token: randomUUID() })).status, 409);
  assert.equal((await f.complete(command, 200, {}, "pc-two")).status, 409);
  f.advance(30_000);
  assert.equal((await f.complete(command)).status, 409);
  assert.equal(f.db.row(id).state, "claimed");
  await f.beat();
  assert.equal((await f.complete(command)).status, 200);
});

test("same completion receipt is idempotent but changed status or body conflicts", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = f.seed();
  const command = await f.claim();
  assert.equal((await f.complete(command, 422, { detail: "synthetic core validation" })).status, 200);
  assert.equal((await f.complete(command, 422, { detail: "synthetic core validation" })).status, 200);
  assert.equal((await f.complete(command, 200, { detail: "synthetic core validation" })).status, 409);
  assert.equal((await f.complete(command, 422, { detail: "different" })).status, 409);
  assert.equal(f.db.row(id).response_status, 422);
  assert.equal(f.db.row(id).body_json, null);
});

test("completion status bounds and 64 KiB body limit do not mutate a command", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = f.seed();
  const command = await f.claim();
  for (const status of [199, 600, 200.5, "200"]) assert.equal((await f.complete(command, status)).status, 400);
  assert.equal((await f.complete(command, 200, { padding: "a".repeat(64 * 1024) })).status, 413);
  assert.equal(f.db.row(id).state, "claimed");
  assert.equal((await f.complete(command, 599, null)).status, 200);
});

test("a completion body of exactly 64 KiB is accepted with its separate envelope", async (t) => {
  const f = fixture(t);
  await f.beat();
  f.seed();
  const command = await f.claim();
  const body = "a".repeat(RELAY_POLICY.completionBodyBytes - 2);
  assert.equal(new TextEncoder().encode(JSON.stringify(body)).byteLength, 64 * 1024);
  assert.equal((await f.complete(command, 200, body)).status, 200);
  f.seed();
  assert.equal((await f.complete(await f.claim(), 200, body + "b")).status, 413);
});

test("phone receives the core status and JSON only after completion; request body is scrubbed", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = randomUUID();
  const body = { fcm_token: "synthetic-fcm-token", enabled: true };
  f.serveOnNextSleep(422, { detail: "synthetic validation" }, (command) => {
    assert.equal(command.id, id);
    assert.deepEqual(command.body, body);
    assert.equal(f.db.row(id).state, "claimed");
  });
  const result = await f.call("PUT", `/v1/devices/${DEVICE}`, body, DEVICE_TOKEN, id);
  assert.equal(result.status, 422);
  assert.deepEqual(await result.json(), { detail: "synthetic validation" });
  assert.equal(f.db.row(id).body_json, null);
  assert.equal(JSON.stringify(f.db.row(id)).includes("synthetic-fcm-token"), false);
});

test("request ID reuse requires same method/path/body; canonical JSON retry does not enqueue again", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = randomUUID();
  f.serveOnNextSleep();
  assert.equal((await f.call("PUT", "/v1/rules/r1", { enabled: true, version: 1 }, DEVICE_TOKEN, id)).status, 200);
  assert.equal((await f.call("PUT", "/v1/rules/r1", { version: 1, enabled: true }, DEVICE_TOKEN, id)).status, 200);
  assert.equal((await f.call("PUT", "/v1/rules/r1", { enabled: false, version: 1 }, DEVICE_TOKEN, id)).status, 409);
  assert.equal((await f.call("PUT", "/v1/rules/r2", { enabled: true, version: 1 }, DEVICE_TOKEN, id)).status, 409);
  assert.equal((await f.call("POST", "/v1/events/r1/ack", { enabled: true, version: 1 }, DEVICE_TOKEN, id)).status, 409);
  assert.equal((await f.call("PUT", "/v1/rules/r1", {}, DEVICE_TOKEN, "bad-request-id")).status, 400);
  assert.equal(f.db.rows().length, 1);
});

test("clearing and registering the same FCM token are distinct requests with fresh IDs", async (t) => {
  const f = fixture(t);
  const captured = [];
  for (const body of [{ fcm_token: "synthetic-fcm-token" }, { fcm_token: null }, { fcm_token: "synthetic-fcm-token" }]) {
    await f.beat();
    f.serveOnNextSleep(200, { accepted: true }, (command) => captured.push(command.body));
    assert.equal((await f.call("PUT", `/v1/devices/${DEVICE}`, body)).status, 200);
  }
  assert.equal(f.db.rows().length, 3);
  assert.deepEqual(captured, [{ fcm_token: "synthetic-fcm-token" }, { fcm_token: null }, { fcm_token: "synthetic-fcm-token" }]);
  assert.ok(f.db.rows().every((row) => row.body_json === null));
  assert.equal(f.db.rows()[0].request_hash, f.db.rows()[2].request_hash);
});

test("uncompleted enqueue always returns 504 after exactly 20 seconds at 500 ms intervals", async (t) => {
  const f = fixture(t);
  await f.beat();
  const start = f.time();
  const id = randomUUID();
  const result = await f.call("PUT", "/v1/rules/r1", {}, DEVICE_TOKEN, id);
  assert.equal(result.status, 504);
  assert.equal(f.time() - start, 20_000);
  assert.equal(f.sleeps.length, 40);
  assert.ok(f.sleeps.every((milliseconds) => milliseconds === 500));
  assert.equal(f.db.row(id).state, "pending");
  assert.equal(f.db.row(id).response_status, null);
});

test("completion after phone timeout is reusable without a second command even when PC later goes offline", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = randomUUID();
  const body = { version: 1 };
  assert.equal((await f.call("PUT", "/v1/rules/r1", body, DEVICE_TOKEN, id)).status, 504);
  await f.beat();
  assert.equal((await f.complete(await f.claim(), 201, { saved: true })).status, 200);
  f.advance(15_000);
  const retry = await f.call("PUT", "/v1/rules/r1", body, DEVICE_TOKEN, id);
  assert.equal(retry.status, 201);
  assert.deepEqual(await retry.json(), { saved: true });
  assert.equal(f.db.rows().length, 1);
});

test("queue cap is atomic at 256 unfinished commands and expiry frees capacity", async (t) => {
  const f = fixture(t);
  await f.beat();
  for (let index = 0; index < RELAY_POLICY.maxOutstanding; index++) f.seed();
  assert.equal((await f.call("GET", "/v1/rules")).status, 503);
  assert.equal(f.db.rows().length, 256);
  f.advance(60_000);
  await f.beat();
  f.serveOnNextSleep();
  assert.equal((await f.call("GET", "/v1/rules")).status, 200);
  assert.equal(f.db.rows().filter((row) => row.state === "expired").length, 256);
});

test("two concurrent enqueues at 255 cannot exceed 256 unfinished commands", async (t) => {
  const f = fixture(t);
  await f.beat();
  for (let index = 0; index < 255; index++) f.seed();
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  f.setHook(async () => { f.setHook(null); await gate; });
  const left = f.call("PUT", "/v1/rules/left", { version: 1 });
  const right = f.call("PUT", "/v1/rules/right", { version: 1 });
  const first = await Promise.race([left, right]);
  assert.equal(first.status, 503);
  assert.equal(f.db.rows().filter((row) => ["pending", "claimed"].includes(row.state)).length, 256);
  release();
  assert.deepEqual((await Promise.all([left, right])).map((result) => result.status).sort(), [503, 504]);
});

test("expired request ID returns 410 without executing or retaining its input", async (t) => {
  const f = fixture(t);
  await f.beat();
  const id = randomUUID();
  const body = { fcm_token: "synthetic-fcm-token" };
  assert.equal((await f.call("PUT", `/v1/devices/${DEVICE}`, body, DEVICE_TOKEN, id)).status, 504);
  f.advance(40_000);
  await f.beat();
  assert.equal((await f.call("PUT", `/v1/devices/${DEVICE}`, body, DEVICE_TOKEN, id)).status, 410);
  assert.equal(f.db.row(id).body_json, null);
  assert.equal(f.db.row(id).attempts, 0);
  assert.equal(await f.claim(), null);
});

test("completed responses and expired tombstones are deleted at their 24-hour retention cutoff", async (t) => {
  const f = fixture(t);
  await f.beat();
  const doneId = f.seed();
  assert.equal((await f.complete(await f.claim())).status, 200);
  const expiredId = f.seed(randomUUID(), "PUT", "/v1/rules/r1", {}, f.time());
  await f.claim();
  f.advance(RELAY_POLICY.retentionMs - 1);
  await f.call("GET", "/health");
  assert.ok(f.db.row(doneId));
  assert.ok(f.db.row(expiredId));
  f.advance(1);
  await f.call("GET", "/health");
  assert.equal(f.db.row(doneId), undefined);
  assert.equal(f.db.row(expiredId), undefined);
});

test("D1 batch rollback preserves state after a later statement fails; errors contain no SQL or input", async (t) => {
  const f = fixture(t);
  f.db.nextFailureAt = 1;
  const result = await f.beat();
  assert.equal(result.status, 503);
  assert.deepEqual(await result.json(), { detail: "Relay temporarily unavailable" });
  assert.equal(f.db.sqlite.prepare("SELECT COUNT(*) AS n FROM relay_pc_state").get().n, 0);
  assert.equal((await f.beat()).status, 200);
  assert.ok(f.db.batchCount >= 2);
  assert.ok(f.db.statements.every((sql) => !/\b(CREATE|ALTER|DROP|PRAGMA)\b/i.test(sql)));
});
