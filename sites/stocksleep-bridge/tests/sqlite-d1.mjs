import { DatabaseSync } from "node:sqlite";
import { readdirSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

// Executes the published migration SQL and actual handler SQL. Only the binding
// facade is simulated; queue behavior and transactions use real SQLite.
export class SQLiteD1 {
  constructor() {
    this.sqlite = new DatabaseSync(":memory:");
    this.batchCount = 0;
    this.statements = [];
    this.nextFailureAt = null;
    this.pending = Promise.resolve();
    const folder = fileURLToPath(new URL("../drizzle/", import.meta.url));
    const migrations = readdirSync(folder).filter((name) => /^\d+.*\.sql$/.test(name)).sort();
    if (!migrations.length) throw new Error("Generate the schema migration with npm run db:generate before tests");
    for (const name of migrations) this.sqlite.exec(readFileSync(path.join(folder, name), "utf8"));
  }

  prepare(sql) {
    if (/\b(CREATE|ALTER|DROP|PRAGMA|BEGIN|COMMIT|ROLLBACK)\b/i.test(sql)) {
      throw new Error("Runtime schema or transaction control is not allowed");
    }
    this.statements.push(sql);
    return new SQLiteD1Statement(this, sql);
  }

  batch(statements) {
    this.batchCount++;
    const failureAt = this.nextFailureAt;
    this.nextFailureAt = null;
    const operation = this.pending.then(() => {
      this.sqlite.exec("BEGIN IMMEDIATE");
      try {
        const results = statements.map((statement, index) => {
          if (failureAt === index) throw new Error("Synthetic binding failure");
          return statement.execute();
        });
        this.sqlite.exec("COMMIT");
        return results;
      } catch (error) {
        this.sqlite.exec("ROLLBACK");
        throw error;
      }
    });
    this.pending = operation.catch(() => undefined);
    return operation;
  }

  row(id) { return this.sqlite.prepare("SELECT * FROM relay_commands WHERE id = ?").get(id); }
  rows() { return this.sqlite.prepare("SELECT * FROM relay_commands ORDER BY seq").all(); }
  close() { this.sqlite.close(); }
}

class SQLiteD1Statement {
  constructor(binding, sql, values = []) { this.binding = binding; this.sql = sql; this.values = values; }
  bind(...values) { return new SQLiteD1Statement(this.binding, this.sql, values); }
  execute() {
    return { success: true, results: this.binding.sqlite.prepare(this.sql).all(...this.values), meta: {} };
  }
  async first() { return this.execute().results[0] ?? null; }
  async all() { return this.execute(); }
}
