import { sql } from "drizzle-orm";
import { check, index, integer, sqliteTable, text, uniqueIndex } from "drizzle-orm/sqlite-core";

// Timestamps are Sites-received Unix milliseconds. Migrations own these tables.
export const relayPcState = sqliteTable("relay_pc_state", {
  singleton: integer("singleton").primaryKey(),
  ownerId: text("owner_id").notNull(),
  ownerUntil: integer("owner_until").notNull(),
  seenAt: integer("seen_at").notNull(),
  healthJson: text("health_json").notNull(),
}, (table) => [check("relay_pc_singleton", sql`${table.singleton} = 1`)]);

export const relayCommands = sqliteTable("relay_commands", {
  seq: integer("seq").primaryKey({ autoIncrement: true }),
  id: text("id").notNull(),
  method: text("method").notNull(),
  path: text("path").notNull(),
  requestHash: text("request_hash").notNull(),
  bodyJson: text("body_json"),
  createdAt: integer("created_at").notNull(),
  expiresAt: integer("expires_at").notNull(),
  state: text("state", { enum: ["pending", "claimed", "completed", "expired"] }).notNull().default("pending"),
  leaseToken: text("lease_token"),
  leaseOwner: text("lease_owner"),
  leaseUntil: integer("lease_until"),
  attempts: integer("attempts").notNull().default(0),
  completedAt: integer("completed_at"),
  responseStatus: integer("response_status"),
  responseJson: text("response_json"),
  receiptHash: text("receipt_hash"),
}, (table) => [
  uniqueIndex("relay_command_id").on(table.id),
  index("relay_command_queue").on(table.state, table.seq),
  index("relay_command_lease").on(table.leaseUntil),
  index("relay_command_expiry").on(table.expiresAt),
  index("relay_command_retention").on(table.completedAt),
  check("relay_command_state", sql`${table.state} IN ('pending', 'claimed', 'completed', 'expired')`),
  check("relay_command_status", sql`${table.responseStatus} IS NULL OR ${table.responseStatus} BETWEEN 200 AND 599`),
]);
