/**
 * PostgreSQL adapter.
 *
 * Three rules run through everything here, and all three come from the requirements rather than
 * from taste.
 *
 * **A failed write is reported, never worked around.** No retry into another engine, no swallowing,
 * no "eventually consistent" story invented on the spot. If the source engine for a group will not
 * take the write, the client's code finds out. The library swallows its *own* internal problems -
 * routing, telemetry - because a bug of ours must not take down someone's application, but a write
 * that did not happen is not our internal problem and reporting success for it would be the worst
 * thing this library could do.
 *
 * **Identifiers are quoted, always.** Not for injection - identifiers come from the placement map,
 * not from user input - but because entity names may contain non-ASCII characters, and an unquoted
 * identifier in PostgreSQL is folded to lower case in a way that is lossy for some of them. The
 * quoting function is bound from `schema.ts` rather than written again, so DDL and DML cannot
 * disagree about how an identifier is escaped.
 *
 * **Values are converted per row, from the field types the server sent.** `pg` offers a global type
 * parser registry, and using it would be the shortest path and the wrong one: this library goes
 * into somebody else's application, so registering a parser would change how *their* other queries
 * come back. The reference implementation has no equivalent temptation, which is why the rule is
 * written down here.
 *
 * The driver is `pg`, and it is an **optional peer dependency**. A client who never places a group
 * in PostgreSQL should not have it in their tree, and a client who has it already should keep the
 * version they chose - the core of this library has no runtime dependencies at all, because every
 * one of them would be a dependency they inherit and a version conflict they may have to resolve.
 */

import { EPOCH_COLUMN, READS_ITS_CATALOGUE, type Catalogue } from '../generation.js'
import { emit } from '../events.js'
import type { EventSink } from '../events.js'
import { isIP } from 'node:net'
import type { PeerCertificate } from 'node:tls'

import { UsageGate } from '../_usage.js'
import { batchColumns } from '../bulk.js'
import { readRow, readSql, summarySql, type ReadColumn, type ReadPlan } from '../query.js'
import { compareCodePoints } from '../canonical.js'
import { EngineError, MigrationRefused, ResourceBusy, ResourceClosed } from '../errors.js'
import { copyRefusal, ownedCopyMarker } from '../ownership.js'
import type { TableFacts } from '../table-marks.js'
import { loopback } from './_transport.js'
import { exactBytes } from '../telemetry.js'
import type { PhysicalFinding } from '../physical.js'
import { declaredTables } from '../physical.js'
import type { PhysicalLayout } from '../placement.js'
import { BACKFILL_TABLE, WATERMARK_TABLE } from '../placement.js'
import { copyStatements, QUOTE, schemaStatements } from '../schema.js'
import type { Row } from '../session.js'
import { keyColumns, sameWidth } from '../migration.js'
import { Timestamp } from '../timestamp.js'
import { WriteFence } from '../write-fence.js'
import { PostgresFences, fenceIO, postgresFenceMetadata } from './_write-fences.js'
import { verifyPeerIdentity } from './_tls-peer-identity.js'

// Bound from the one definition in schema.ts, so that DDL and DML cannot disagree about how an
// identifier is escaped.
const quote = QUOTE['postgres'] as (identifier: string) => string

/**
 * Milliseconds. Not a guess about networks: this bounds *opening* a connection, which either
 * completes in milliseconds on a healthy link or is not going to complete.
 *
 * Ten seconds leaves room for a saturated cross-region hop and still fails long before a request
 * timeout a caller sets. It is a **default** rather than a rule - a `connect_timeout` in the DSN
 * wins - and it exists because the alternative, measured against a socket that accepts TCP and says
 * nothing, is a call that never returns. Queries are deliberately not bounded: an analytical query
 * legitimately takes minutes and a library that timed it out would be deciding something about the
 * caller's workload.
 */
export const CONNECT_TIMEOUT_MS = 10_000

/** Type OIDs this adapter converts, and what it converts them to. See the module docstring. */
const OID = {
  bool: 16,
  bytea: 17,
  int8: 20,
  int2: 21,
  int4: 23,
  json: 114,
  float4: 700,
  float8: 701,
  date: 1082,
  timestamp: 1114,
  timestamptz: 1184,
  numeric: 1700,
  uuid: 2950,
  jsonb: 3802,
} as const

/**
 * One value, converted from what `pg` hands back into what this library promises.
 *
 * Five of these are decisions rather than plumbing, and each is a place where two engines would
 * otherwise disagree about the same column.
 *
 * **`int8` becomes a `bigint`.** `pg` returns it as a string, and a `number` would silently lose
 * precision above 2^53 - which is not exotic for an identifier column. A `bigint` is the only
 * JavaScript type that holds an int64, so it is the one used, and the ClickHouse adapter agrees.
 *
 * **`numeric` stays a string.** There is no exact decimal in this runtime, and turning `12.34` into
 * a float is the one conversion this library must never do quietly: the value comes back changed and
 * nothing raises. The reference returns `Decimal`; a string is this language's nearest honest
 * equivalent, and it round-trips.
 *
 * **`date` stays a string.** `pg` parses it into a `Date`, which is midnight in *this process's*
 * timezone - so the same stored date reads as a different day depending on where the reader runs.
 * A calendar date has no time and no zone; `YYYY-MM-DD` says exactly that.
 *
 * **Both timestamp types become `Timestamp`.** Client-local parsers retain their text before pg
 * can discard microseconds. Converting a Date after the driver parsed it is already too late.
 *
 * **`float4` becomes the float32 it is.** Its text is the shortest decimal that rounds back to the
 * stored value, and that decimal parsed is another double than the value, so the same column read
 * from ClickHouse or Elasticsearch would compare unequal.
 */
function convert(value: unknown, oid: number): unknown {
  if (value === null || value === undefined) return null
  switch (oid) {
    case OID.int8:
      return typeof value === 'bigint' ? value : BigInt(String(value))
    case OID.float4:
      // The float32 it is, exactly, as ClickHouse and Elasticsearch return one. PostgreSQL's text
      // is the shortest decimal that rounds back to it - `0.1` - and parsed as a double that is
      // another number than the float32 itself, so two engines' copies of a value compared unequal.
      return Math.fround(Number(value))
    case OID.numeric:
      return String(value)
    case OID.date:
      // `pg` has already parsed it into a local-midnight Date; render the calendar date back out of
      // the parts that do not depend on a zone.
      return value instanceof Date ? isoDate(value) : String(value)
    case OID.timestamp:
    case OID.timestamptz:
      return Timestamp.from(value instanceof Date ? value : String(value))
    default:
      return value
  }
}

function isoDate(value: Date): string {
  const year = String(value.getFullYear()).padStart(4, '0')
  const month = String(value.getMonth() + 1).padStart(2, '0')
  const day = String(value.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

/**
 * One value on the way *in*.
 *
 * A `bigint` is handed to `pg` as a string, because the driver has no encoder for it and would
 * otherwise throw. Both `Timestamp` and `Date` are serialized explicitly as UTC text, including
 * for timezone-free columns; everything else goes through untouched. Passing Date to pg unchanged
 * would serialize local clock parts, whose offset a timezone-free SQL column discards.
 */
function outbound(value: unknown): unknown {
  if (value instanceof Timestamp || value instanceof Date) return Timestamp.from(value).toISOString()
  if (typeof value === 'bigint') return value.toString()
  return value
}

/**
 * One value of a row on the way into its column, before `outbound`.
 *
 * The neutral vocabulary has no array type, so an array in a row is a `json` value, and `pg` sends
 * a JavaScript array as a PostgreSQL array literal, which a `jsonb` column refuses. It goes as the
 * JSON text an object already goes as. Until 7 November 2026 it did not, and an entity whose `json`
 * field held an array could not be saved here at all, while the reference implementation wrote it.
 * Query parameters keep their arrays: `ANY($1)` and `unnest($1::text[])` ask for one.
 */
function datum(value: unknown): unknown {
  return Array.isArray(value) ? JSON.stringify(value) : value
}

interface QueryResultLike {
  readonly rows: readonly Record<string, unknown>[]
  readonly fields: readonly { readonly name: string; readonly dataTypeID: number }[]
}

// `pg_attribute` rather than `information_schema`, for `format_type`: the canonical spelling
// *including* the modifier, which is the whole reason the schema check can compare types at all.
const COLUMNS_IN_SCHEMA =
  'SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) AS coltype ' +
  'FROM pg_attribute a ' +
  'JOIN pg_class c ON c.oid = a.attrelid ' +
  'JOIN pg_namespace n ON n.oid = c.relnamespace ' +
  'WHERE n.nspname = current_schema() AND c.relname = ANY($1) ' +
  'AND a.attnum > 0 AND NOT a.attisdropped'

const INDEXES_IN_SCHEMA =
  'SELECT t.relname AS table_name, ic.relname AS index_name, i.indisprimary AS is_primary, ' +
  'am.amname AS method, ' +
  'ARRAY(SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(num, pos) ' +
  'JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.num ORDER BY k.pos) AS columns, ' +
  'i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts = i.indnatts AS simple ' +
  'FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid ' +
  'JOIN pg_class t ON t.oid = i.indrelid JOIN pg_am am ON am.oid = ic.relam ' +
  'JOIN pg_namespace n ON n.oid = t.relnamespace ' +
  'WHERE n.nspname = current_schema() AND t.relname = ANY($1)'

/** What one read of the catalogue holds (`PostgresEngine.catalogue`), by table name. */
interface CatalogueRows {
  readonly names: ReadonlySet<string>
  /** Through the search path: `identity, kind, inherits`. */
  readonly kinds: ReadonlyMap<string, Row>
  /** The write epoch column's `typed, required, generated, expression`. */
  readonly epochs: ReadonlyMap<string, readonly Row[]>
  /** Each CHECK constraint's `name, expression`. */
  readonly constraints: ReadonlyMap<string, readonly Row[]>
  /** In `current_schema()`: `relname, attname, coltype` of each column (`COLUMNS_IN_SCHEMA`). */
  readonly columns: readonly Record<string, unknown>[]
  /** In `current_schema()`: each index's row (`INDEXES_IN_SCHEMA`). */
  readonly indexes: readonly Record<string, unknown>[]
  /**
   * `sameType`, asked of the server once a pair of spellings in this read: a `timestamptz` column
   * is reported as `timestamp with time zone`, and asking once a column was a statement a table.
   */
  sameType(declared: string, reported: string): Promise<boolean>
}

interface ClientLike {
  setTypeParser(oid: number, parser: (value: string) => unknown): void
  connect(): Promise<void>
  end(): Promise<void>
  query(text: string, values?: readonly unknown[]): Promise<QueryResultLike>
  on(event: 'error', listener: (error: Error) => void): unknown
}

/** Pin verified TLS defaults and the native connection's literal-IP certificate identity.
 *
 * The native parser remains authoritative for SSL mode, CA and any verification callback.
 * An absent rejection flag must not inherit NODE_TLS_REJECT_UNAUTHORIZED=0. For IPs, pg also
 * needs host passed to tls.connect: a supplied socket has no DNS name and can fall back to localhost.
 */
function configureTlsVerification(client: ClientLike): void {
  const native = client as ClientLike & {
    host?: unknown
    ssl?: unknown
    connectionParameters?: { host?: unknown; ssl?: unknown }
    connection?: { ssl?: unknown }
  }
  const selected = native.connection?.ssl ?? native.ssl ?? native.connectionParameters?.ssl
  if (selected !== true && (selected === null || typeof selected !== 'object')) return
  // pg.defaults.ssl may be shared. Clone own descriptors so neither that object nor another
  // client's IP changes, and non-enumerable private keys/getters retain their original behavior.
  const descriptors: PropertyDescriptorMap = selected === true ? {} : Object.getOwnPropertyDescriptors(selected)
  if (selected === true || (selected as { rejectUnauthorized?: unknown }).rejectUnauthorized !== false) {
    descriptors.rejectUnauthorized = { value: true, enumerable: true, configurable: true, writable: true }
  }
  const configured = native.host ?? native.connectionParameters?.host
  let ip: string | undefined
  if (typeof configured === 'string') {
    const candidate = configured.startsWith('[') && configured.endsWith(']')
      ? configured.slice(1, -1) : configured
    if (isIP(candidate) !== 0) {
      ip = candidate
      descriptors.host = { value: ip, enumerable: true, configurable: true, writable: true }
      const options = selected as { rejectUnauthorized?: unknown; checkServerIdentity?: unknown }
      if (options.rejectUnauthorized !== false && options.checkServerIdentity === undefined) {
        descriptors.checkServerIdentity = {
          value: (_hostname: string, certificate: PeerCertificate) => verifyPeerIdentity(candidate, certificate),
          enumerable: true, configurable: true, writable: true,
        }
      }
    }
  }
  const ssl = Object.create(selected === true ? Object.prototype : Object.getPrototypeOf(selected),
    descriptors) as Record<string, unknown>
  native.ssl = ssl
  if (native.connectionParameters) native.connectionParameters.ssl = ssl
  if (native.connection) native.connection.ssl = ssl
  // pg-connection-string retains URI IPv6 brackets; net.connect needs the unbracketed address.
  // This is only normalization of a proven literal IP, after the native DSN parser has finished.
  if (ip !== undefined) {
    native.host = ip
    if (native.connectionParameters) native.connectionParameters.host = ip
  }
}

export interface PostgresOptions {
  /**
   * The `pg` module, for a caller who has it under a different name or wants to hand in a double.
   *
   * Loaded with a dynamic import when absent, which is what keeps it an optional dependency: a
   * client who never places a group in PostgreSQL never resolves it.
   */
  readonly driver?: unknown
  /** Where this adapter's events go (`events.ts`): `sde.write.failed`. Without it, nothing. */
  readonly events?: EventSink
}

export class PostgresEngine {
  /** The read of the catalogue this class declares, for these methods (`catalogueReader`). */
  static readonly [READS_ITS_CATALOGUE]: readonly unknown[] = [
    this.prototype.catalogue, this.prototype.validateSchema, this.prototype.writeFence,
  ]
  readonly dialect = 'postgres'
  private client: ClientLike | null = null
  private transactions = 0
  private savepoint = 0
  private readonly usage = new UsageGate()
  private unusable = false
  /**
   * The asynchronous failure the driver reported, if any, kept for the next call to explain.
   *
   * **This exists because an unhandled `'error'` event kills the client's process.** `pg.Client` is
   * an `EventEmitter`, and it emits `'error'` when the server terminates the connection between
   * queries - a restart, a failover, an administrator. Node's rule for an `'error'` event with no
   * listener is to throw it, so a library that did not listen would turn a database restart into
   * `Error: Connection terminated unexpectedly` from inside somebody's event loop, with no call of
   * theirs on the stack and nothing to catch it.
   *
   * Found by the test that measures the *message* after a cut connection: the assertion failed and
   * took eight unrelated tests with it, which is a mild version of what a client would have seen.
   * The reference implementation has no equivalent hazard - psycopg raises at the next call and
   * emits nothing - so this is the one place where "same contract, different runtime" means extra
   * code rather than a translation.
   */
  private lost: Error | null = null

  constructor(
    private readonly dsn: string,
    private readonly options: PostgresOptions = {},
  ) {
    refusePlaintextElsewhere(dsn)
  }

  /**
   * Open the connection, with a bound on how long that may take.
   *
   * Measured in the reference implementation before this bound existed: a host that accepts the TCP
   * connection and never answers hung the call **for as long as the test was willing to wait**.
   * That is not an exotic case - it is a firewall that accepts, a load balancer with no healthy
   * backend, a server mid-restart - and without a bound it happens inside the caller's request path
   * with nothing to time out.
   *
   * The default is only applied when the caller has not chosen one. A `connect_timeout` in the DSN
   * is their decision about their own network and this must not override it - see
   * {@link connectBound}, where honouring it costs more work here than it does in the reference.
   */
  async connect(): Promise<void> {
    return this.usage.operation(async () => {
      if (this.client !== null && this.unusable) throw new EngineError('transaction completion was uncertain; close() then connect() before reuse')
      if (this.client !== null) return
      const driver = (this.options.driver ?? (await loadDriver())) as {
        Client: new (config: Record<string, unknown>) => ClientLike
      }
      const config: Record<string, unknown> = {
        connectionString: this.dsn,
        connectionTimeoutMillis: connectBound(this.dsn),
      }
      const client = new driver.Client(config)
      // Preserve text before pg's Date parser loses precision, only on our own client.
      client.setTypeParser(OID.timestamp, (value) => value)
      client.setTypeParser(OID.timestamptz, (value) => value)
      // Attached before `connect`, because the window between them is one a server can fail in.
      client.on('error', (error: Error) => {
        this.lost = error
      })
      try {
        configureTlsVerification(client)
        await client.connect()
      } catch (error) {
        try { await client.end() } catch { /* Preserve the connect failure. */ }
        throw new EngineError(`could not connect to PostgreSQL: ${message(error)}`)
      }
      this.unusable = false
      this.lost = null
      this.client = client

    })
  }

  async close(): Promise<void> {
    return this.usage.operation(async () => {
      if (this.client === null) return
      const client = this.client
      try {
        await client.end()
        this.client = null
      } catch (error) {
        this.unusable = true
        throw error
      }

    })
  }

  private get cx(): ClientLike {
    if (this.unusable) throw new EngineError('transaction completion was uncertain; close() then connect() before reuse')
    if (this.client === null) throw new EngineError('not connected; call connect() first')
    return this.client
  }

  /**
   * The driver's message, plus the one sentence it cannot know to add.
   *
   * Measured in the reference: cut the connection under a live session and the first failing call
   * reports what the server said, which is right. **Every call after it reports only that the
   * connection is closed** - true, unhelpful, and the point at which a reader needs to be told that
   * this library holds the connection it was handed and does not reopen it. Reconnecting is one line
   * and it is the caller's, because a library that silently reconnected would also silently retry.
   */
  private explain(error: unknown): string {
    const text = message(error)
    const gone =
      this.lost !== null || /connection.*(closed|terminated|ended)|not queryable/i.test(text)
    if (gone) {
      return (
        `${text}. The connection is gone and this library does not reopen one it was handed: ` +
        `call close() then connect() on the engine, or hand the session a new one. Nothing was ` +
        `retried, so no write reached the engine twice.`
      )
    }
    return text
  }

  private async run(sql: string, values: readonly unknown[] = []): Promise<QueryResultLike> {
    return this.usage.operation(async () => {
      return this.cx.query(sql, values.map(outbound))

    })
  }

  private rowsOf(result: QueryResultLike): Row[] {
    const oids = new Map(result.fields.map((field) => [field.name, field.dataTypeID]))
    return result.rows.map((row) => {
      const out: Row = {}
      for (const [name, value] of Object.entries(row)) {
        out[name] = convert(value, oids.get(name) ?? -1)
      }
      return out
    })
  }

  /** DDL capability; use a dedicated connection separate from application traffic. */
  writeFence(table: string, options: { projectId: string }): WriteFence {
    return new WriteFence(this.fences(), table, options)
  }

  private fences(): PostgresFences {
    return new PostgresFences({
      query: (sql, values) => fenceIO(async () => (await this.run(sql, values)).rows),
      transaction: (body) => fenceIO(async () => { await this.transaction(body) }),
      busy: () => this.transactions > 0,
    })
  }

  /**
   * One read of the catalogue for `tables`, for the check of a session's write generations (format
   * contract §7c): what that check reads of each - its columns, its indexes, its write fence - in
   * five statements whatever their number, where a check by table sent five a table. Each name is
   * resolved as the check by table resolves it: a fence through the search path, the schema in
   * `current_schema()`; and the rows go through the same interpretation (`verifySchema`, `physicalFindings`, `postgresFenceMetadata`), so the
   * answers and the refusals are theirs. A value the check holds for one call and this adapter
   * never keeps: any other read here asks the engine again, and so does the read of a table the
   * catalogue was not asked for.
   *
   * `null` when the server refuses a statement of the read for itself, with the connection as it
   * was - a name it cannot take as text, say - and the check then reads table by table, so the
   * refusal meets it where it met it; and `null` inside an application transaction, which a refused
   * statement would abort. A connection that fails (SQLSTATE class 08, or the connection lost), or a
   * statement cancelled (class 57), is thrown as the first statement of the check by table threw it.
   */
  async catalogue(tables: readonly string[]): Promise<Catalogue | null> {
    if (this.transactions > 0) return null
    const read = await this.readCatalogue(tables)
    if (read === null) return null
    return {
      validateSchema: (layout, options = {}) => this.usage.operation(async () => {
        await this.verifySchema(layout, read)
        return options.keys === undefined ? [] : this.physicalFindings(layout, options.keys, read)
      }),
      fenceMetadata: async (table) => {
        if (!read.names.has(table)) return this.fences().metadata(table)
        const kind = read.kinds.get(table)
        const ordinary = kind !== undefined && kind['kind'] === 'r' && kind['inherits'] === false
        return postgresFenceMetadata(
          kind === undefined ? [] : [kind],
          ordinary ? read.epochs.get(table) ?? [] : [],
          ordinary ? read.constraints.get(table) ?? [] : [],
        )
      },
    }
  }

  private async readCatalogue(tables: readonly string[]): Promise<CatalogueRows | null> {
    const names = [...new Set(tables)].sort()
    const quoted = new Map(names.map((name) => [QUOTE['postgres']!(name), name]))
    const byName = (rows: readonly Record<string, unknown>[]): Map<string, Row[]> => {
      const out = new Map<string, Row[]>()
      for (const row of rows) {
        const name = quoted.get(String(row['quoted'])) as string
        out.set(name, [...(out.get(name) ?? []), row])
      }
      return out
    }
    return this.usage.operation(async () => {
      try {
        const list = [[...quoted.keys()]]
        const kinds = byName((await this.run(
          'SELECT q.name AS quoted, c.oid::text AS identity, c.relkind AS kind, EXISTS (SELECT 1 FROM pg_inherits i ' +
            'WHERE i.inhrelid=c.oid OR i.inhparent=c.oid) AS inherits FROM unnest($1::text[]) AS q(name) ' +
            'JOIN pg_class c ON c.oid = to_regclass(q.name)', list,
        )).rows)
        const epochs = byName((await this.run(
          "SELECT q.name AS quoted, a.atttypid='bigint'::regtype AS typed, a.attnotnull AS required, " +
            'a.attgenerated AS generated, pg_get_expr(d.adbin,d.adrelid) AS expression ' +
            'FROM unnest($1::text[]) AS q(name) JOIN pg_attribute a ON a.attrelid = to_regclass(q.name) ' +
            'LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum ' +
            'WHERE a.attname=$2 AND NOT a.attisdropped', [...list, EPOCH_COLUMN],
        )).rows)
        const constraints = byName((await this.run(
          'SELECT q.name AS quoted, con.conname AS name, pg_get_constraintdef(con.oid) AS expression ' +
            'FROM unnest($1::text[]) AS q(name) JOIN pg_constraint con ON con.conrelid = to_regclass(q.name) ' +
            "WHERE con.contype='c'", list,
        )).rows)
        const columns = (await this.run(COLUMNS_IN_SCHEMA, [names])).rows
        const indexes = (await this.run(INDEXES_IN_SCHEMA, [names])).rows
        const types = new Map<string, boolean>()
        return {
          names: new Set(names),
          kinds: new Map([...kinds].map(([name, rows]) => [name, rows[0] as Row])),
          epochs,
          constraints,
          columns,
          indexes,
          sameType: async (declared, reported) => {
            const pair = JSON.stringify([declared, reported])
            let same = types.get(pair)
            if (same === undefined) {
              same = await this.sameType(declared, reported)
              types.set(pair, same)
            }
            return same
          },
        }
      } catch (error) {
        const state = serverState(error)
        if (error instanceof ResourceBusy || error instanceof ResourceClosed || this.lost !== null ||
          typeof state !== 'string' || state.startsWith('08') || state.startsWith('57')) throw error
        return null
      }
    })
  }

  // --- schema ------------------------------------------------------------------------------

  /**
   * Create what is missing, change nothing that exists.
   *
   * Idempotent on purpose: an application restarting must not reapply DDL, and two instances
   * starting at once must not race. Anything beyond creation - altering a column, dropping an
   * index - is a migration, which is the orchestrator's job and carries a safety classification.
   */
  async ensureSchema(
    layout: PhysicalLayout,
    options: { readonly keys: Readonly<Record<string, readonly string[]>> },
  ): Promise<PhysicalFinding[]> {
    return this.usage.operation(async () => {
      const tables = schemaStatements(layout, { keys: options.keys, dialect: this.dialect })
        .filter((statement) => statement.startsWith('CREATE TABLE '))
      await this.execute(tables)
      await this.verifySchema(layout)
      // Indexes only on tables whose key is the declared one. A table with another primary key
      // belongs to another design and this map's refusal is coming; `CREATE INDEX` without
      // CONCURRENTLY blocks that table's writes while it builds, so running it first would be a
      // refused operation that still stopped the client's writes.
      const blocked = new Set(
        (await this.physicalFindings(layout, options.keys))
          .filter((finding) => finding.aspect === 'primary key')
          .map((finding) => finding.table),
      )
      const applicable: PhysicalLayout = {
        ...layout,
        indexes: layout.indexes.filter((index) => {
          const table = layout.tables[String(index['entity'])]
          return table === undefined || !blocked.has(table)
        }),
      }
      await this.execute(
        schemaStatements(applicable, { keys: options.keys, dialect: this.dialect })
          .filter((statement) => statement.startsWith('CREATE INDEX ')),
      )
      // Returned, not refused: whether a physical difference is a refusal (a person provisioning)
      // or a report (a running session) is the caller's decision. Columns and types refuse above.
      return this.physicalFindings(layout, options.keys)
    })
  }

  /**
   * A copy's tables: created here and marked, or found with the mark they were made with (format
   * contract §7r). A table that is not there is created by `copyStatements` - `CREATE TABLE`
   * without `IF NOT EXISTS` and `COMMENT ON TABLE` in one transaction. A table that is there is this
   * copy's only if it carries its mark (or a staging's on the copy it named); one without it is
   * refused before anything is written to it. Then what `ensureSchema` does.
   */
  async ensureCopy(
    layout: PhysicalLayout,
    options: {
      readonly keys: Readonly<Record<string, readonly string[]>>
      readonly projectId: string
      readonly group: string
    },
  ): Promise<PhysicalFinding[]> {
    for (const entity of Object.keys(layout.tables).sort(compareCodePoints)) {
      const table = layout.tables[entity]!
      let found = await this.mark(table)
      if (found === null) {
        const [create, comment] = copyStatements(
          { ...layout, tables: { [entity]: table } },
          { keys: options.keys, dialect: this.dialect, projectId: options.projectId, group: options.group },
        )
        try {
          await this.transaction(async () => {
            await this.run(create!)
            await this.run(comment!)
          })
        } catch (error) {
          // 42P07, duplicate_table: created meanwhile; the mark below says whose it is.
          if ((error as { code?: string }).code !== '42P07') {
            throw new EngineError(`creating the copy's table '${table}' failed: ${message(error)}`)
          }
        }
        found = await this.mark(table)
      }
      if (found === null || !ownedCopyMarker(options.projectId, options.group, table, found.comment)) {
        throw new MigrationRefused(copyRefusal(table, found === null ? null : found.comment))
      }
    }
    return this.ensureSchema(layout, { keys: options.keys })
  }

  /**
   * Each name's table as this connection's statements reach it: its identity and its mark, for the
   * check of a map's tables (format contract §7r). One look-up of the catalogue for all the names; a
   * name that reaches no table has no keys and no mark.
   */
  async tableFacts(tables: readonly string[]): Promise<Record<string, TableFacts>> {
    return this.usage.operation(async () => {
      const names = [...new Set(tables)].sort()
      const found: Record<string, TableFacts> = {}
      for (const name of names) found[name] = { keys: [], mark: null }
      if (names.length === 0) return found
      const quoted = new Map(names.map((name) => [QUOTE['postgres']!(name), name]))
      // A server is its system identifier and the start of its postmaster: servers cloned from one
      // data directory share the identifier, and their OIDs come from one counter.
      const server = (await this.run(
        "SELECT c.system_identifier::text || '@' || to_char(pg_postmaster_start_time() AT TIME ZONE 'UTC', " +
          "'YYYY-MM-DD\"T\"HH24:MI:SS.US') AS server, d.oid::text AS database FROM pg_control_system() c " +
          'CROSS JOIN pg_database d WHERE d.datname = current_database()',
      )).rows[0] as { server: string; database: string }
      const result = await this.run(
        "SELECT q.name AS name, c.oid::text AS object, obj_description(c.oid, 'pg_class') AS comment " +
          'FROM unnest($1::text[]) AS q(name) JOIN pg_class c ON c.oid = to_regclass(q.name)',
        [[...quoted.keys()]],
      )
      for (const row of result.rows as { name: string; object: string; comment: string | null }[]) {
        found[quoted.get(String(row.name))!] = {
          keys: [JSON.stringify(['postgres', String(server.server), String(server.database), String(row.object)])],
          mark: row.comment ?? null,
        }
      }
      return found
    })
  }

  /** A table's object id and its comment, or `null` when no table has the name. */
  private async mark(table: string): Promise<{ object: string; comment: string | null } | null> {
    const result = await this.run(
      "SELECT c.oid::text AS object, obj_description(c.oid, 'pg_class') AS comment FROM pg_class c " +
        'JOIN pg_namespace n ON n.oid = c.relnamespace ' +
        "WHERE n.nspname = current_schema() AND c.relname = $1 AND c.relkind = 'r'",
      [table],
    )
    const row = result.rows[0] as { object: string; comment: string | null } | undefined
    return row === undefined ? null : { object: String(row.object), comment: row.comment ?? null }
  }

  private async execute(statements: readonly string[]): Promise<void> {
    for (const statement of statements) {
      try {
        await this.run(statement)
      } catch (error) {
        throw new EngineError(`schema statement failed: ${statement}: ${message(error)}`)
      }
    }
  }

  /**
   * Check that what exists is what the map describes, because `IF NOT EXISTS` does not.
   *
   * `CREATE TABLE IF NOT EXISTS` accepts a table of that name whatever shape it is in, so a table
   * left over from something else - an older map, another application, a migration run by hand - is
   * silently kept and the first insert fails with `column "at" does not exist`. That error names a
   * column and not the cause, and it arrives in the client's request path rather than at startup.
   *
   * A **missing** column is refused: writes through this map cannot work. An **extra** column is
   * allowed - a client may have added one outside SDE, the map does not name it, writes are
   * unaffected, and refusing would make this library an obstacle to work it has no opinion about.
   *
   * **Types as well as names, since 7 September 2026.** The earlier version checked names only,
   * on the true observation that `information_schema.data_type` reports `numeric` for a
   * `numeric(8,2)` column - a correct statement about the wrong catalogue.
   * `pg_catalog.format_type(atttypid, atttypmod)` reports the canonical type *with* its modifier,
   * and measured against every type this library renders, eleven of thirteen come back as the
   * exact string we wrote. What that cost while it was names-only, measured: a table whose `at`
   * column is **`text`** where the map says `timestamptz` passed and was called a good schema.
   */
  /** Check existing physical columns without issuing DDL; report the physical design. */
  async validateSchema(
    layout: PhysicalLayout,
    options: { readonly keys?: Readonly<Record<string, readonly string[]>> } = {},
  ): Promise<PhysicalFinding[]> {
    return this.usage.operation(async () => {
      await this.verifySchema(layout)
      return options.keys === undefined ? [] : this.physicalFindings(layout, options.keys)
    })
  }

  /**
   * Primary key order and each declared index's method and columns, from `pg_index`.
   *
   * `CREATE INDEX IF NOT EXISTS ... USING brin` keeps an existing B-tree of that name - measured -
   * so the method is read back rather than assumed from the statement that ran. An index with a
   * predicate, an expression or INCLUDE columns is not the index a layout declares, however its
   * name reads. The catalogues are readable by any login, so this needs no grant.
   */
  private async physicalFindings(
    layout: PhysicalLayout,
    keys: Readonly<Record<string, readonly string[]>>,
    read?: CatalogueRows,
  ): Promise<PhysicalFinding[]> {
    const declared = declaredTables(layout, keys)
    if (declared.length === 0) return []
    const tables = new Set(declared.map((entry) => entry.table))
    const rows = read !== undefined && [...tables].every((table) => read.names.has(table))
      ? read.indexes.filter((row) => tables.has(String(row['table_name'])))
      : (await this.run(INDEXES_IN_SCHEMA, [declared.map((entry) => entry.table)])).rows
    const primary = new Map<string, string[]>()
    const indexes = new Map<string, Map<string, { method: string; columns: string[]; simple: boolean }>>()
    for (const row of rows) {
      const table = String(row['table_name'])
      const columns = (row['columns'] as unknown[]).map(String)
      if (row['is_primary'] === true) {
        primary.set(table, columns)
      } else {
        const byName = indexes.get(table) ?? new Map()
        byName.set(String(row['index_name']), {
          method: String(row['method']),
          columns,
          simple: row['simple'] === true,
        })
        indexes.set(table, byName)
      }
    }
    const same = (a: readonly string[], b: readonly string[]): boolean =>
      a.length === b.length && a.every((value, position) => value === b[position])
    const findings: PhysicalFinding[] = []
    for (const entry of declared) {
      const foundKey = primary.get(entry.table)
      if (foundKey === undefined || !same(foundKey, entry.key)) {
        findings.push({
          table: entry.table,
          aspect: 'primary key',
          declared: JSON.stringify(entry.key),
          found: foundKey === undefined ? 'absent' : JSON.stringify(foundKey),
        })
      }
      for (const index of entry.indexes) {
        const wanted = `${index.method} on ${JSON.stringify(index.columns)}`
        const got = indexes.get(entry.table)?.get(index.name)
        if (got === undefined) {
          findings.push({ table: entry.table, aspect: `index ${index.name}`, declared: wanted, found: 'absent' })
          continue
        }
        if (got.method !== index.method || !same(got.columns, index.columns) || !got.simple) {
          const shape = got.simple ? '' : ' with a predicate, expression or INCLUDE'
          findings.push({
            table: entry.table,
            aspect: `index ${index.name}`,
            declared: wanted,
            found: `${got.method} on ${JSON.stringify(got.columns)}${shape}`,
          })
        }
      }
    }
    return findings
  }

  private async verifySchema(layout: PhysicalLayout, read?: CatalogueRows): Promise<void> {
    const expected = new Map<string, Record<string, string>>()
    for (const [entity, table] of Object.entries(layout.tables)) {
      expected.set(table, layout.columns[entity] ?? {})
    }
    if (expected.size === 0) return

    const rows = read !== undefined && [...expected.keys()].every((table) => read.names.has(table))
      ? read.columns.filter((row) => expected.has(String(row['relname'])))
      : (await this.run(COLUMNS_IN_SCHEMA, [[...expected.keys()].sort()])).rows
    const found = new Map<string, Map<string, string>>()
    for (const row of rows) {
      const table = String(row['relname'])
      const columns = found.get(table) ?? new Map<string, string>()
      columns.set(String(row['attname']), String(row['coltype']))
      found.set(table, columns)
    }

    for (const [table, columns] of [...expected.entries()].sort()) {
      const actual = found.get(table)
      if (actual === undefined) {
        throw new EngineError(
          `'${table}' does not exist after applying the schema. The statement reported success, ` +
            `so this is a permissions or search_path problem rather than a bad map.`,
        )
      }
      const missing = Object.keys(columns)
        .filter((column) => !actual.has(column))
        .sort()
      if (missing.length > 0) {
        throw new EngineError(
          `'${table}' already existed with a different shape: the map needs ` +
            `[${missing.join(', ')}] and the table has [${[...actual.keys()].sort().join(', ')}]. ` +
            `CREATE TABLE IF NOT EXISTS keeps whatever is there, so this table came from ` +
            `somewhere else - an older map, another application, a migration run by hand. ` +
            `Refusing here rather than at the first insert, which would fail in your request path ` +
            `with an error naming a column and not the cause.`,
        )
      }
      for (const column of Object.keys(columns).sort()) {
        const declared = columns[column] as string
        const reported = actual.get(column) as string
        if (await (read === undefined ? this.sameType(declared, reported) : read.sameType(declared, reported))) continue
        throw new EngineError(
          `${table}.${column} is '${reported}' and this map declares it '${declared}'. ` +
            `CREATE TABLE IF NOT EXISTS keeps a table of that name whatever shape it is in, and ` +
            `this library never alters a column's type - so the table came from somewhere else, ` +
            `or from a map that rendered this column differently. Refusing rather than writing ` +
            `into it: a type that differs is either a write that fails in your request path or, ` +
            `worse, one that succeeds and hands the value back as something else.`,
        )
      }
      // Allowed - a client may have added one outside SDE and writes are unaffected - and said:
      // a schema that has quietly diverged is worth one line. Never the generation column.
      const extra = [...actual.keys()]
        .filter((column) => !Object.hasOwn(columns, column) && column !== EPOCH_COLUMN)
        .sort()
      if (extra.length > 0) emit(this.options.events, 'sde.schema.extra_columns', { table, columns: extra })
    }
  }

  /**
   * Whether two PostgreSQL type spellings denote the same type. Asked of the server.
   *
   * Literal first, which is the answer for every type this library renders except the two
   * timestamps. When that fails the server is asked: `to_regtype` resolves an alias to the type it
   * names, so `timestamptz` and `timestamp with time zone` come back equal without this file
   * holding an alias table that could fall behind the renderer.
   *
   * **A modifier makes a literal mismatch a real one.** `to_regtype` discards modifiers, so
   * `numeric(12,2)` and `numeric(8,2)` would both resolve to `numeric` and a precision change
   * would read as agreement - which is the one difference this check exists to catch.
   */
  private async sameType(declared: string, reported: string): Promise<boolean> {
    if (declared === reported) return true
    if (declared.includes('(') || reported.includes('(')) return false
    const result = await this.run('SELECT to_regtype($1)::text AS a, to_regtype($2)::text AS b', [
      declared,
      reported,
    ])
    const row = result.rows[0]
    if (row === undefined || row['a'] === null) return false
    return row['a'] === row['b']
  }


  // --- data --------------------------------------------------------------------------------

  async insert(table: string, values: Readonly<Row>): Promise<void> {
    return this.usage.operation(async () => {
      const columns = Object.keys(values).sort()
      if (columns.length === 0) throw new EngineError('nothing to insert')
      const placeholders = columns.map((_, index) => `$${index + 1}`).join(', ')
      const sql =
        `INSERT INTO ${quote(table)} (${columns.map(quote).join(', ')}) VALUES (${placeholders})`
      try {
        await this.run(
          sql,
          columns.map((column) => datum(values[column])),
        )
      } catch (error) {
        // Surfaced, not swallowed and not rerouted. See the module docstring.
        emit(this.options.events, 'sde.write.failed', { table, error: error instanceof Error ? error.name : 'Exception' })
        throw new EngineError(`insert into ${table} failed: ${this.explain(error)}`)
      }

    })
  }

  /** Ordinary application INSERT. Do not reuse copyIn's conflict suppression. */
  async insertMany(table: string, rows: readonly Readonly<Row>[]): Promise<void> {
    return this.usage.operation(async () => {
      const columns = batchColumns(rows)
      if (columns.length === 0) return
      const values: unknown[] = []
      const tuples = rows.map((row) => `(${columns.map((column) => {
        values.push(datum(row[column]))
        return `$${values.length}`
      }).join(', ')})`)
      try {
        await this.run(
          `INSERT INTO ${quote(table)} (${columns.map(quote).join(', ')}) VALUES ${tuples.join(', ')}`,
          values,
        )
      } catch (error) {
        emit(this.options.events, 'sde.write.failed', { table, error: error instanceof Error ? error.name : 'Exception' })
        throw new EngineError(`batch insert into ${table} failed: ${this.explain(error)}`)
      }
    })
  }

  async get(table: string, key: Readonly<Row>): Promise<Row | null> {
    return this.usage.operation(async () => {
      const columns = Object.keys(key).sort()
      const where = columns.map((column, index) => `${quote(column)} = $${index + 1}`).join(' AND ')
      try {
        const result = await this.run(
          `SELECT * FROM ${quote(table)} WHERE ${where}`,
          columns.map((column) => key[column]),
        )
        const rows = this.rowsOf(result)
        return rows[0] ?? null
      } catch (error) {
        throw new EngineError(`select from ${table} failed: ${this.explain(error)}`)
      }

    })
  }

  async selectRows(table: string, plan: ReadPlan): Promise<Row[]> {
    return this.usage.operation(async () => {
      const params: unknown[] = []
      const parameter = (value: unknown) => { params.push(value); return '$' + params.length }
      const statement = readSql(table, plan, this.dialect, parameter)
      try { return this.rowsOf(await this.run(statement, params)).map(row => readRow(plan.columns, row)) }
      catch (error) { throw new EngineError('logical scan of ' + table + ' failed: ' + this.explain(error)) }
    })
  }

  async countRows(table: string, plan: ReadPlan): Promise<bigint> {
    return this.usage.operation(async () => {
      const params: unknown[] = []
      const parameter = (value: unknown) => { params.push(value); return '$' + params.length }
      const statement = readSql(table, plan, this.dialect, parameter, true)
      try {
        const row = (await this.run(statement, params)).rows[0]
        if (row === undefined || typeof row['sde_count'] !== 'string') throw new EngineError('count query returned no exact result')
        return BigInt(row['sde_count'])
      } catch (error) { throw new EngineError('logical count of ' + table + ' failed: ' + this.explain(error)) }
    })
  }

  async summarizeRows(table: string, plan: ReadPlan, column: ReadColumn): Promise<Readonly<Row>> {
    return this.usage.operation(async () => {
      const params: unknown[] = []
      const parameter = (value: unknown) => { params.push(value); return '$' + params.length }
      const statement = summarySql(table, plan, column, this.dialect, parameter)
      try {
        const row = (await this.run(statement, params)).rows[0]
        if (row === undefined) throw new EngineError('summary query returned no result')
        return row
      } catch (error) { throw new EngineError('logical summary of ' + table + ' failed: ' + this.explain(error)) }
    })
  }

  /**
   * Each table's bytes and its secondary index bytes, from the catalogue. Numbers only.
   *
   * `pg_total_relation_size` - the table, its TOAST and every index - and the indexes other than
   * the primary key, one statement for every table named. A name the connection does not resolve is
   * absent rather than a zero: a missing table is not an empty one. A login with only SELECT and
   * INSERT on the table reads the same numbers as the administrator (measured on PostgreSQL 15).
   */
  async storageSizes(tables: readonly string[]): Promise<Map<string, readonly [number, number]>> {
    return this.usage.operation(async () => {
      if (tables.length === 0) return new Map()
      const sql =
        'SELECT t.name AS name, pg_total_relation_size(r.oid)::text AS total, ' +
        'COALESCE((SELECT sum(pg_relation_size(i.indexrelid)) FROM pg_index i ' +
        'WHERE i.indrelid = r.oid AND NOT i.indisprimary), 0)::text AS secondary ' +
        'FROM unnest($1::text[]) AS t(name) ' +
        'JOIN pg_class r ON r.oid = to_regclass(quote_ident(t.name))'
      try {
        const result = await this.run(sql, [[...tables]])
        return new Map(
          result.rows.map((row) => [
            String(row['name']),
            [exactBytes(row['total']), exactBytes(row['secondary'])] as const,
          ]),
        )
      } catch (error) {
        throw new EngineError('storage sizes could not be read: ' + this.explain(error), { cause: error })
      }
    })
  }

  async count(table: string): Promise<number> {
    return this.usage.operation(async () => {
      try {
        const result = await this.run(`SELECT count(*) AS n FROM ${quote(table)}`)
        return Number(result.rows[0]?.['n'] ?? 0)
      } catch (error) {
        throw new EngineError(`count on ${table} failed: ${message(error)}`)
      }

    })
  }

  // --- rollback protection ------------------------------------------------------------------

  /**
   * The highest map version applied against this engine, creating the table if missing.
   *
   * An existing table needs only read privileges. CREATE IF NOT EXISTS still requires schema
   * CREATE even when the table exists; lazy creation is retained only for an absent table.
   */
  async mapWatermark(): Promise<number | null> {
    return this.usage.operation(async () => {
      try {
        const existing = await this.run('SELECT to_regclass($1) AS relation', [WATERMARK_TABLE])
        if (existing.rows.length !== 1 || !('relation' in existing.rows[0]!)) {
          throw new EngineError('watermark catalog lookup returned no result')
        }
        if (existing.rows[0]!['relation'] === null) {
          await this.run(
            `CREATE TABLE IF NOT EXISTS ${quote(WATERMARK_TABLE)} (` +
              `${quote('map_version')} bigint NOT NULL, ` +
              `${quote('model_version')} text NOT NULL, ` +
              `${quote('seen_at')} timestamptz NOT NULL DEFAULT now())`,
          )
        }
        const result = await this.run(
          `SELECT max(${quote('map_version')}) AS high FROM ${quote(WATERMARK_TABLE)}`,
        )
        const high = result.rows[0]?.['high']
        return high === null || high === undefined ? null : Number(high)
      } catch (error) {
        throw new EngineError(`reading ${WATERMARK_TABLE} failed: ${this.explain(error)}`)
      }

    })
  }

  /**
   * Append. Never update, so there is nothing to contend over and nothing to lose.
   *
   * The timestamp comes from the engine's own `now()` rather than from this process: an audit column
   * wants the clock of the thing being audited, and this library reading a clock is a thing its
   * tests would then have to work around.
   */
  async recordMapVersion(version: number, options: { readonly modelVersion: string }): Promise<void> {
    return this.usage.operation(async () => {
      try {
        await this.run(
          `INSERT INTO ${quote(WATERMARK_TABLE)} (${quote('map_version')}, ` +
            `${quote('model_version')}) VALUES ($1, $2)`,
          [version, options.modelVersion],
        )
      } catch (error) {
        throw new EngineError(
          `recording a map version in ${WATERMARK_TABLE} failed: ${message(error)}`,
        )
      }

    })
  }

  // --- migration ---------------------------------------------------------------------------

  /**
   * Rows in key order, strictly after one key and up to another inclusive.
   *
   * Row-value comparison - `(a, b) > ($1, $2)` - rather than a hand-rolled disjunction over the
   * key's columns. The disjunction is where composite-key pagination goes wrong, and it goes wrong
   * by skipping rows.
   *
   * The bounds are asymmetric on purpose. `after` is exclusive because it is a resume point: the row
   * it names has been dealt with. `upto` is inclusive because it names the last row of a chunk read
   * from somewhere else, and that row is one this range has to include.
   */
  async keyRange(
    table: string,
    order: readonly string[],
    options: {
      readonly after?: readonly unknown[]
      readonly upto?: readonly unknown[]
      readonly limit?: number
    } = {},
  ): Promise<Row[]> {
    return this.usage.operation(async () => {
      const cols = keyColumns(order, table)
      const clauses: string[] = []
      const values: unknown[] = []
      const tuple = `(${cols.map(quote).join(', ')})`
      if (options.after !== undefined) {
        sameWidth(options.after, cols, 'after')
        clauses.push(`${tuple} > (${cols.map((_, i) => `$${values.length + i + 1}`).join(', ')})`)
        values.push(...options.after)
      }
      if (options.upto !== undefined) {
        sameWidth(options.upto, cols, 'upto')
        clauses.push(`${tuple} <= (${cols.map((_, i) => `$${values.length + i + 1}`).join(', ')})`)
        values.push(...options.upto)
      }
      const where = clauses.length > 0 ? ` WHERE ${clauses.join(' AND ')}` : ''
      let cap = ''
      if (options.limit !== undefined) {
        values.push(options.limit)
        cap = ` LIMIT $${values.length}`
      }
      try {
        const result = await this.run(
          `SELECT * FROM ${quote(table)}${where} ORDER BY ${tuple}${cap}`,
          values,
        )
        return this.rowsOf(result)
      } catch (error) {
        throw new EngineError(`key range select from ${table} failed: ${message(error)}`)
      }

    })
  }

  /**
   * The key of the `position`-th row in key order, one-based, or null if there is no such row.
   *
   * An `OFFSET` scan, which is the expensive kind of query, and it is here because it is paid **once
   * per resume** rather than once per chunk. See `migration.ts` for why the marker is a row count
   * and not a key.
   */
  async nthKey(
    table: string,
    order: readonly string[],
    options: { readonly position: number },
  ): Promise<unknown[] | null> {
    return this.usage.operation(async () => {
      const cols = keyColumns(order, table)
      if (options.position < 1) {
        throw new EngineError(`position is one-based; ${options.position} is not a row`)
      }
      const projection = cols.map(quote).join(', ')
      try {
        const result = await this.run(
          `SELECT ${projection} FROM ${quote(table)} ORDER BY (${projection}) OFFSET $1 LIMIT 1`,
          [options.position - 1],
        )
        const rows = this.rowsOf(result)
        const row = rows[0]
        if (row === undefined) return null
        return cols.map((column) => row[column])
      } catch (error) {
        throw new EngineError(`reading row ${options.position} of ${table} failed: ${message(error)}`)
      }

    })
  }

  /**
   * Insert rows, skipping any whose key is already there.
   *
   * `ON CONFLICT DO NOTHING` is what makes a backfill chunk **idempotent**, and idempotence is what
   * makes it resumable: the marker is written after the chunk, so a crash in between costs a recopy
   * and never a lost row. Without it the recopy would be a primary-key violation and the safe
   * failure mode would become the loud one.
   *
   * The bare form, with no conflict target, so it covers the primary key and any unique index the
   * layout asked for. Naming the key here would mean deriving it a second time.
   */
  async copyIn(table: string, rows: readonly Row[]): Promise<void> {
    return this.usage.operation(async () => {
      if (rows.length === 0) return
      const columns = Object.keys(rows[0] as Row).sort()
      for (const row of rows) {
        const here = Object.keys(row).sort()
        if (here.join(' ') !== columns.join(' ')) {
          throw new EngineError(
            `copyIn into ${table} was given rows with different columns ([${columns.join(', ')}] ` +
              `and [${here.join(', ')}]). A chunk comes from one table, so this is a caller ` +
              `assembling it from two.`,
          )
        }
      }
      const values: unknown[] = []
      const tuples = rows.map((row) => {
        const placeholders = columns.map((column) => {
          values.push(datum(row[column]))
          return `$${values.length}`
        })
        return `(${placeholders.join(', ')})`
      })
      try {
        await this.run(
          `INSERT INTO ${quote(table)} (${columns.map(quote).join(', ')}) ` +
            `VALUES ${tuples.join(', ')} ON CONFLICT DO NOTHING`,
          values,
        )
      } catch (error) {
        throw new EngineError(`copying ${rows.length} rows into ${table} failed: ${message(error)}`)
      }

    })
  }

  /**
   * How many rows of this entity have been copied into this engine. Zero if none.
   *
   * `max()` over an append-only table, exactly like the map watermark, and for the same reason: no
   * row to update, nothing to contend over, and identical semantics in an engine with no unique
   * constraint. A stale row can never lower the marker.
   */
  async backfillMarker(options: {
    readonly materialization: string
    readonly entity: string
  }): Promise<number> {
    return this.usage.operation(async () => {
      try {
        await this.run(
          `CREATE TABLE IF NOT EXISTS ${quote(BACKFILL_TABLE)} (` +
            `${quote('materialization')} text NOT NULL, ` +
            `${quote('entity')} text NOT NULL, ` +
            `${quote('rows_copied')} bigint NOT NULL, ` +
            `${quote('at')} timestamptz NOT NULL DEFAULT now())`,
        )
        const result = await this.run(
          `SELECT max(${quote('rows_copied')}) AS high FROM ${quote(BACKFILL_TABLE)} ` +
            `WHERE ${quote('materialization')} = $1 AND ${quote('entity')} = $2`,
          [options.materialization, options.entity],
        )
        const high = result.rows[0]?.['high']
        return high === null || high === undefined ? 0 : Number(high)
      } catch (error) {
        throw new EngineError(`reading ${BACKFILL_TABLE} failed: ${message(error)}`)
      }

    })
  }

  /** Append the new marker. Never update, so an interrupted run leaves a readable trail. */
  async recordBackfillMarker(options: {
    readonly materialization: string
    readonly entity: string
    readonly rows: number
  }): Promise<void> {
    return this.usage.operation(async () => {
      try {
        await this.run(
          `INSERT INTO ${quote(BACKFILL_TABLE)} (${quote('materialization')}, ${quote('entity')}, ` +
            `${quote('rows_copied')}) VALUES ($1, $2, $3)`,
          [options.materialization, options.entity, options.rows],
        )
      } catch (error) {
        throw new EngineError(
          `recording backfill progress in ${BACKFILL_TABLE} failed: ${message(error)}`,
        )
      }

    })
  }

  // --- transactions ------------------------------------------------------------------------

  /**
   * One engine, one transaction, that engine's semantics.
   *
   * There is no distributed transaction here and there will not be one. A client needing two
   * entities to commit together declares that, and the planner puts them in the same group and
   * therefore the same engine - so the requirement turns into a placement constraint instead of a
   * two-phase commit. That is the trade this product makes, and it is why this method is a dozen
   * lines rather than a subsystem.
   */
  async transaction<T>(body: () => Promise<T>): Promise<T> {
    return this.usage.transaction(async () => {
      const outer = this.transactions === 0
      const savepoint = `sde_scope_${++this.savepoint}`
      const client = this.cx
      this.transactions++
      let phase: 'begin' | 'body' | 'commit' = 'begin'
      try {
        await client.query(outer ? 'BEGIN' : `SAVEPOINT ${savepoint}`)
        phase = 'body'
        const result = await body()
        this.usage.idle()
        this.usage.seal()
        try {
          // pg has no public transaction-status API; COMMIT can succeed with a ROLLBACK tag.
          await client.query('SELECT 1')
        } catch {
          throw new EngineError('the transaction is aborted or unavailable and cannot be reported as committed')
        }
        phase = 'commit'
        await client.query(outer ? 'COMMIT' : `RELEASE SAVEPOINT ${savepoint}`)
        return result
      } catch (error) {
        this.usage.seal()
        if (phase !== 'body') this.unusable = true
        try {
          await client.query(outer ? 'ROLLBACK' : `ROLLBACK TO SAVEPOINT ${savepoint}`)
          if (!outer) await client.query(`RELEASE SAVEPOINT ${savepoint}`)
        } catch {
          this.unusable = true
        }
        if (phase !== 'body') {
          const refused = new EngineError('transaction completion was uncertain; close() then connect() before reuse')
          refused.cause = error
          throw refused
        }
        throw error
      } finally { this.transactions-- }
    })
  }
}

/**
 * The bound to open a connection with: the caller's, in milliseconds, or this adapter's default.
 *
 * **`pg` does not read `connect_timeout` from a connection string, and finding that out is the
 * whole reason this function exists.** `pg-connection-string` parses the parameter into a
 * `connect_timeout` property, and `pg` then *overwrites* that property from
 * `connectionTimeoutMillis` - so the value a caller wrote into their DSN reaches the JavaScript
 * client and is discarded. Measured, because it is not the kind of thing a signature admits.
 *
 * The first version of this adapter did what the reference does: apply a default unless the DSN
 * already says `connect_timeout`. In psycopg that is right, because the parameter goes through to
 * libpq and libpq honours it. Here it produced the worst of both - the caller's value ignored by
 * the driver and this adapter's default suppressed by the caller's value - so a DSN that asked for
 * a two-second bound got **no bound at all**, which is the case the bound exists for. Found by the
 * test that asserts the caller's value wins, which failed by hanging until its own deadline fired.
 *
 * So the parameter is translated rather than deferred to. The caller's decision is honoured and a
 * bound always exists, which are the two properties that were meant to hold in the first place.
 */
/**
 * Refuse a connection that may leave the machine with no stated TLS policy
 * (`specs/secure-connections`), as the reference does.
 *
 * `pg`'s default for a connection string that says nothing is no TLS at all, which is nobody's
 * decision. So a URI reaching a host other than the loopback or a Unix socket must say `sslmode`
 * or `ssl` - in the string or as `PGSSLMODE` - and any value counts, because then a person said it.
 * A string that is not a URL is a socket path to `pg`, and stays on the machine. `PGHOST` is read
 * as `pg` reads it when the URI names no host.
 */
export function refusePlaintextElsewhere(dsn: string, environment: NodeJS.ProcessEnv = process.env): void {
  if (environment['PGSSLMODE']) return
  let url: URL
  try {
    url = new URL(dsn)
  } catch {
    return
  }
  if (url.protocol !== 'postgres:' && url.protocol !== 'postgresql:') return
  if (url.searchParams.has('sslmode') || url.searchParams.has('ssl')) return
  const hosts = [decodeURIComponent(url.hostname) || environment['PGHOST'] || '', url.searchParams.get('host') ?? '']
  if (hosts.some((host) => host !== '' && !host.startsWith('/') && !loopback(host))) {
    throw new EngineError(
      'a PostgreSQL connection to a host other than the loopback needs a TLS policy in the DSN: ' +
        'sslmode=verify-full (with sslrootcert for a private CA), or sslmode=disable if plaintext is intended',
    )
  }
}

export function connectBound(dsn: string): number {
  const declared = /[?&]connect_timeout=(\d+)/.exec(dsn)
  if (declared === null) return CONNECT_TIMEOUT_MS
  const seconds = Number(declared[1])
  // Zero means "wait forever" in libpq, and a caller who wrote that has said something explicit
  // about their own network. Passed through as `pg`'s own spelling of no timeout.
  return seconds === 0 ? 0 : seconds * 1000
}


async function loadDriver(): Promise<unknown> {
  try {
    return await import('pg')
  } catch {
    throw new EngineError(
      "the PostgreSQL adapter needs the 'pg' package: npm install pg. The core library has no " +
        'dependencies, because it goes into your application and every dependency here would be ' +
        'one you inherit.',
    )
  }
}

// PostgreSQL sends both fields in ErrorResponse. A Node transport error can carry a
// five-character code like EPIPE before the client's asynchronous 'error' event.
function serverState(error: unknown): string | undefined {
  const { code, severity } = (error ?? {}) as { code?: unknown; severity?: unknown }
  if (typeof severity !== 'string' || !severity) return undefined
  return typeof code === 'string' && /^[0-9A-Z]{5}$/.test(code) ? code : undefined
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}
