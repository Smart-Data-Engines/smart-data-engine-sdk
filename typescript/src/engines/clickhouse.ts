import { EPOCH_COLUMN, READS_ITS_CATALOGUE, type Catalogue } from '../generation.js'
import { emit } from '../events.js'
import type { EventSink } from '../events.js'
import { UsageGate } from '../_usage.js'
/**
 * ClickHouse adapter, over the HTTP interface, with no driver dependency at all.
 *
 * **Why this one is written and the PostgreSQL one is not.** There is an official Node client and
 * the reference implementation uses the official Python one, so the symmetry would have been to
 * take it. Measured instead of assumed: `@clickhouse/client` 1.23 requires **Node 20 or newer**,
 * and this package declares Node 18 to 22 and its CI runs all three. The two ways out were to drop
 * Node 18 - narrowing a published claim to gain a dependency - or to pin a superseded version of
 * the client, which is the version conflict the zero-dependency rule exists to avoid. So neither.
 * ClickHouse's HTTP interface needs no client: this runtime has one.
 *
 * Two consequences are worth stating rather than discovering. This adapter owns **both** timeouts
 * instead of inheriting a driver's defaults, which is how the reference implementation found that
 * its ClickHouse `connect_timeout` never fired - the TCP connect succeeds, so what was left was a
 * read timeout whose driver default is 300 seconds. And every type conversion here is ours, which
 * is not extra work: it was already ours in the reference, because a driver's idea of what a
 * `DateTime64` differs from the next driver's.
 *
 * Three things here are genuinely different from the PostgreSQL adapter, and none of them is a
 * detail. Each is a place where "the same operation" means something else because the engine is
 * different, and the product's position is that such a difference must be *stated* rather than
 * smoothed over.
 *
 * **A naive datetime is UTC. Always, explicitly, here.** A `Date` in this runtime is an instant, so
 * there is no naive case to get wrong on the way in - but there is on the way *out*: ClickHouse
 * returns `DateTime64(6, 'UTC')` as `2026-08-27 12:00:00.123456`, with no zone in the text. Read as
 * local time that is a different instant on every machine, and after a migration between engines
 * every timestamp in the client's analytics would shift by the offset of whichever host happened to
 * write the row. The reference measured that divergence at two hours with no error anywhere.
 *
 * **There are no transactions, and this adapter says so instead of pretending.** `transaction()`
 * throws. Not a no-op that runs the body: a caller who believes they are in a transaction and is
 * not has been lied to at the worst possible moment.
 *
 * **Keys are not enforced, so the table is a `ReplacingMergeTree` and point reads use `FINAL`.**
 * A MergeTree does not enforce uniqueness on its `ORDER BY`, so a second write of the same key does
 * not raise the way a primary key does - and that divergence cannot be removed, only chosen. Plain
 * `MergeTree` would leave two rows and make every aggregate over that group quietly wrong;
 * `ReplacingMergeTree` keeps the newest and collapses the rest at merge time. `FINAL` on point reads
 * and counts is what makes the collapse visible immediately rather than eventually, and it is not
 * free - which is the trade, stated.
 */

import { request as httpRequest } from 'node:http'
import { request as httpsRequest } from 'node:https'
import type { ConnectionOptions, TLSSocket } from 'node:tls'
import { parseDsn, verifiedTls, type ConnectionParameters } from './_clickhouse-connection.js'

import { compareCodePoints } from '../canonical.js'
import { batchColumns } from '../bulk.js'
import { readRow, readSql, summarySql, type ReadColumn, type ReadPlan } from '../query.js'
import { EngineError, MigrationRefused, ResourceBusy, ResourceClosed } from '../errors.js'
import { copyRefusal, ownedCopyMarker } from '../ownership.js'
import type { TableFacts } from '../table-marks.js'

const NIL_UUID = '00000000-0000-0000-0000-000000000000'
import { exactBytes } from '../telemetry.js'
import { Timestamp } from '../timestamp.js'
import { WriteFence } from '../write-fence.js'
import { ClickHouseFences, clickhouseFenceMetadata, fenceIO } from './_write-fences.js'
import { keyColumns, sameWidth } from '../migration.js'
import type { PhysicalFinding } from '../physical.js'
import { declaredTables, parseIdentifierList, parsePartitionKey } from '../physical.js'
import type { PhysicalLayout } from '../placement.js'
import { BACKFILL_TABLE, WATERMARK_TABLE } from '../placement.js'
import { copyStatements, QUOTE, schemaStatements } from '../schema.js'
import type { Row } from '../session.js'
import { fromEngineText, RANGE_SQL, type TemporalRange } from '../temporal-range.js'

const quote = QUOTE['clickhouse'] as (identifier: string) => string

/** Milliseconds, and the same argument as the PostgreSQL adapter's constant of the same name. */
export const CONNECT_TIMEOUT_MS = 10_000

/**
 * Milliseconds, for the version exchange `connect()` performs.
 *
 * Set to something different from the connect bound on purpose. **Opening is bounded tightly;
 * reading is not, past this exchange** - an analytical query legitimately takes minutes and a
 * library that timed it out would be deciding something about the caller's workload. The handshake
 * is the one exchange this library knows the shape of.
 *
 * The reference implementation reaches the same place through its driver's `send_receive_timeout`,
 * and that is measured rather than assumed: with that bound at 15 seconds, a 23-second and a
 * 24-second query both returned normally, so the bound does not cut a slow query. Here the
 * distinction is structural instead - only the handshake request carries a timeout - which is one
 * fewer thing to be right about.
 */
export const HANDSHAKE_TIMEOUT_MS = 15_000

/**
 * What every statement of this adapter says with it, whatever its login's settings say.
 *
 * ClickHouse ends an answer early and raises nothing when a limit is reached under an overflow mode
 * of `break`: measured on 24.8 and 26.9, a login with `max_result_rows` and
 * `result_overflow_mode = 'break'` was answered 48 193 and 20 000 rows of 200 000, and one with a
 * small `max_execution_time` and `timeout_overflow_mode = 'break'` nothing at all, a count
 * included. A profile's `limit`, `offset` and `additional_result_filter` shorten an answer the same
 * way. This library takes an answer without an error for the whole answer - a count, a page of a
 * scan, a comparison of two copies - so it says `throw`, and no limit and no filter of the
 * profile's, with every statement. A limit is then an error, as it is for a login nobody
 * configured.
 *
 * A login that is read-only, or whose setting is constrained, cannot say so: where its own value is
 * the one here the server accepts the statement as it is, and where it is not the server refuses the
 * first statement by the setting's name. The same names and values as the reference's
 * `WHOLE_ANSWERS`, which a test of both holds to the server's own list.
 */
export const WHOLE_ANSWERS: ReadonlyArray<readonly [string, string]> = [
  ['distinct_overflow_mode', 'throw'],
  ['group_by_overflow_mode', 'throw'],
  ['join_overflow_mode', 'throw'],
  ['read_overflow_mode', 'throw'],
  ['result_overflow_mode', 'throw'],
  ['set_overflow_mode', 'throw'],
  ['sort_overflow_mode', 'throw'],
  ['timeout_overflow_mode', 'throw'],
  ['transfer_overflow_mode', 'throw'],
  ['read_overflow_mode_leaf', 'throw'],
  ['timeout_overflow_mode_leaf', 'throw'],
  ['limit', '0'],
  ['offset', '0'],
  ['additional_table_filters', '{}'],
  ['additional_result_filter', ''],
]

/**
 * Which of `WHOLE_ANSWERS` the server refused to take from this login, if that is the error: codes
 * 164 (`READONLY`) and 452 (`SETTING_CONSTRAINT_VIOLATION`), which name the setting.
 */
function settingTheLoginCannotSend(error: unknown): readonly [string, string] | undefined {
  const text = error instanceof Error ? error.message : String(error)
  const found = /Code: (?:164|452)\b[\s\S]*?(?:Cannot modify '(\w+)' setting|Setting (\w+) should not be changed)/.exec(text)
  const name = found?.[1] ?? found?.[2]
  return WHOLE_ANSWERS.find(([known]) => known === name)
}


interface Meta {
  readonly name: string
  readonly type: string
}

interface JsonResult {
  readonly meta?: readonly Meta[]
  readonly data?: readonly Record<string, unknown>[]
  readonly exception?: unknown
}

/**
 * A JSON answer, or the error the server ended it with.
 *
 * An exception raised after the answer has begun arrives under HTTP 200, the status having been
 * sent already. Measured on 24.8 with a limit on a result reached in the middle of one: a valid
 * JSON document holding the 5000 rows written so far, `"rows": 5000`, and an `"exception"` member
 * with the server's error. Read for its `data` alone, as it was until 14 November 2026, that is
 * the first rows of a table returned as the table - for a limit, a timeout, a memory limit or a
 * cancelled query alike. Where the server writes the exception as text after the unfinished
 * document instead, the document does not parse, and the error says what the server said in place
 * of where the parser stopped.
 */
function finished(text: string): JsonResult {
  let parsed: JsonResult
  try {
    parsed = JSON.parse(text) as JsonResult
  } catch (error) {
    const said = /Code: (\d+)\. DB::Exception: [^\n]*/.exec(text)
    if (said === null) throw error
    throw Object.assign(new Error(`ClickHouse ended its answer with an error: ${said[0].trim()}`),
      { clickhouseCode: Number(said[1]) })
  }
  if (parsed !== null && typeof parsed === 'object' && parsed.exception !== undefined) {
    const said = String(parsed.exception)
    const code = Number(/^Code: (\d+)\./.exec(said)?.[1] ?? Number.NaN)
    throw Object.assign(new Error(`ClickHouse ended its answer with an error: ${said}`),
      Number.isInteger(code) ? { clickhouseCode: code } : {})
  }
  return parsed
}

/**
 * One value, converted from ClickHouse's JSON text into what this library promises, using the
 * column type the server reported.
 *
 * The type comes from the response's own `meta` block rather than from the layout, for the reason
 * the PostgreSQL adapter reads field OIDs: the server is the authority on what it stored, and a map
 * can be stale in a way a response cannot.
 *
 * Each conversion is the same decision the PostgreSQL adapter makes, arrived at from the other
 * side - which is what makes the two agree.
 */
function convert(value: unknown, type: string): unknown {
  const bare = type.replace(/^Nullable\((.*)\)$/, '$1').replace(/^LowCardinality\((.*)\)$/, '$1')
  if (value === null || value === undefined) {
    // A float column that cannot hold NULL answered null: a NaN or an infinity written unquoted,
    // which is what the server does without `output_format_json_quote_denormals`. Returned as null,
    // it would be another value than the one stored.
    if (/^Float(32|64)$/.test(bare) && !type.includes('Nullable(')) {
      throw new Error('ClickHouse returned null for a float column that cannot hold one')
    }
    return null
  }
  if (/^U?Int(64|128|256)/.test(bare)) {
    // A string in ClickHouse's JSON, because a JSON number cannot hold an int64 - and a `number`
    // here would lose precision above 2^53, which is not exotic for an identifier column.
    if (typeof value !== 'string') throw new Error('ClickHouse returned an unquoted exact integer')
    return BigInt(value)
  }
  if (bare.startsWith('Decimal')) {
    // No exact decimal in this runtime, and turning `12.34` into a float is the one conversion this
    // library must never do quietly: the value comes back changed and nothing raises.
    if (typeof value !== 'string') throw new Error('ClickHouse returned an unquoted exact decimal')
    return value
  }
  if (bare.startsWith('DateTime')) {
    // `2026-08-27 12:00:00.000`, with no zone in the text. Read as local time it is a different
    // instant on every machine, so the zone is supplied here - and it is UTC because that is what
    // the column declares and what the PostgreSQL side stores.
    return Timestamp.from(String(value))
  }
  if (bare.startsWith('Date')) {
    // A calendar date has no time and no zone. `YYYY-MM-DD` says exactly that, and the PostgreSQL
    // adapter renders its own `date` back to the same form for the same reason.
    return String(value)
  }
  if (bare.startsWith('Bool')) return Boolean(value)
  if (bare === 'Float32' || bare === 'Float64') {
    // NaN and the infinities come quoted, `"nan"`, `"inf"` and `"-inf"`
    // (`output_format_json_quote_denormals`, pinned in `send`), and a profile that quotes 64-bit
    // floats quotes the rest too. A JSON number is every other float.
    const number = typeof value === 'number' ? value : floatText(String(value))
    if (number === undefined) throw new Error('ClickHouse returned a float as text it does not write')
    // The float32 itself, as the PostgreSQL adapter reads a `real`: the JSON text is its shortest
    // decimal, which parses to another double than the stored value.
    return bare === 'Float32' ? Math.fround(number) : number
  }
  return value
}

/** The floats ClickHouse's JSON writes as text, with `output_format_json_quote_denormals`. */
const NON_FINITE: ReadonlyMap<string, number> = new Map([
  ['nan', Number.NaN],
  ['inf', Number.POSITIVE_INFINITY],
  ['-inf', Number.NEGATIVE_INFINITY],
])

/** A quoted float: NaN or an infinity by name, or decimal text. Anything else is not one. */
function floatText(text: string): number | undefined {
  const named = NON_FINITE.get(text)
  if (named !== undefined) return named
  return /^-?(\d+(\.\d*)?|\.\d+)(e[+-]?\d+)?$/i.test(text) ? Number(text) : undefined
}

/** One value on the way *in*, as a JSON-safe form ClickHouse will accept. */
function outbound(value: unknown): unknown {
  if (typeof value === 'bigint') return value.toString()
  // JSON has no NaN and no infinity, and `JSON.stringify` writes null for them, which ClickHouse
  // stored as NULL in a nullable column and as 0 in any other. Quoted, the server reads them as the
  // values themselves (measured on 24.8 and 26.9; the bare token `nan` is refused).
  if (typeof value === 'number' && !Number.isFinite(value)) {
    return Number.isNaN(value) ? 'nan' : value > 0 ? 'inf' : '-inf'
  }
  if (value instanceof Timestamp || value instanceof Date) {
    // Date remains a valid millisecond-resolution input; Timestamp retains six digits.
    // Both serialize UTC parts, independently of the process timezone.
    return value.toISOString().replace('T', ' ').replace('Z', '')
  }
  return value
}

export class ClickHouseEngine {
  /** The read of the catalogue this class declares, for these methods (`catalogueReader`). */
  static readonly [READS_ITS_CATALOGUE]: readonly unknown[] = [
    this.prototype.catalogue, this.prototype.validateSchema, this.prototype.writeFence,
  ]
  readonly dialect = 'clickhouse'
  private readonly usage = new UsageGate()
  private readonly target: ConnectionParameters
  private trust: ConnectionOptions = {}
  private open = false
  private serverVersion: string | null = null
  /** The server's range once read on this connection; `undefined` until then. */
  private range: TemporalRange | null | undefined = undefined

  /** `events` is where this adapter's events go (`events.ts`): `sde.write.failed`. */
  constructor(dsn: string, private readonly options: { readonly events?: EventSink } = {}) {
    this.target = parseDsn(dsn)
  }

  /**
   * Ask the server what it is, with a bound on how long that may take.
   *
   * The equivalent of the reference implementation's driver handshake, and it exists for the same
   * measurement: a host that accepts the TCP connection and never answers hung a call for as long
   * as the test would wait. Here the reason is one layer up - the TCP connect succeeds, so a connect
   * bound never fires, and what is left is the wait for a response.
   */
  async connect(): Promise<void> {
    return this.usage.operation(async () => {
      if (this.open) return
      try {
        this.trust = this.target.secure ? verifiedTls(this.target) : {}
        const result = await this.send('SELECT version()', {
          timeoutMs: Math.ceil(this.target.send_receive_timeout * 1000),
          format: 'JSON',
        })
        const parsed = finished(result)
        this.serverVersion = String(Object.values(parsed.data?.[0] ?? {})[0] ?? '')
      } catch (error) {
        const fixed = settingTheLoginCannotSend(error)
        if (fixed !== undefined) {
          throw new EngineError(
            `this ClickHouse login's ${fixed[0]} is not '${fixed[1]}' and the login may not change it, ` +
            `so the server could end its answers early without an error. This library sends ` +
            `${fixed[0]}='${fixed[1]}' with every statement and the server refused that: set it so ` +
            `for the login, or let the login change it`)
        }
        throw new EngineError(`could not connect to ClickHouse: ${message(error)}`)
      }
      this.open = true

    })
  }

  async close(): Promise<void> {
    return this.usage.operation(async () => {
      // Nothing to close: every request is its own HTTP exchange on Node's global agent, which this
      // adapter does not own - the agent keeps its sockets alive from Node 19, and closes them as it
      // closes any other. Present so that the shape matches the other adapter - a caller writing
      // `close()` in a `finally` should not have to know which engine they have.
      this.open = false
      // A server may be upgraded between two connections, and its range with it.
      this.range = undefined

    })
  }

  /** What the server said it is, or null before `connect()`. Read by nothing; useful in a report. */
  get version(): string | null {
    return this.serverVersion
  }

  /**
   * The days and instants this server holds, or `null` for the contract's whole range.
   *
   * Read from the server once per connection (`RANGE_SQL`): ClickHouse 24.8 holds `Date32` and
   * `DateTime64` from 1900-01-01 to 2299-12-31 and moves a value outside to the nearer end without
   * an error, and 26.9 holds the whole range. A session refuses a row outside it before writing
   * (format contract section 8b).
   */
  async temporalRange(): Promise<TemporalRange | null> {
    if (this.range !== undefined) return this.range
    let answer: Row | undefined
    try {
      answer = (await this.query(RANGE_SQL))[0]
    } catch (error) {
      throw new EngineError(`could not read this server's date range: ${message(error)}`)
    }
    const part = (name: string): string => String(answer?.[name] ?? '')
    this.range = fromEngineText(part('first_day'), part('last_day'), part('first_instant'), part('last_instant'))
    return this.range
  }

  private ensureOpen(): void {
    if (!this.open) throw new EngineError('not connected; call connect() first')
  }

  /**
   * One HTTP exchange.
   *
   * The handshake has a receive-inactivity default. Later queries retain their unbounded
   * default unless the caller supplies send_receive_timeout. Neither is an absolute execution
   * deadline; server-side max_execution_time can constrain the workload itself.
   *
   * Unbounded is said on every request, as a timeout of 0: Node's global agent keeps sockets alive
   * from Node 19 with a socket timeout of its own, 5 seconds, which otherwise applies to a request
   * that sets none. Measured by the soak of the three libraries under injected faults: on Node 22
   * an answer that took longer than 5 seconds to begin was cut, with "no answer within undefined
   * ms" (tests/failure.test.ts holds it).
   */
  private send(
    sql: string,
    options: { readonly timeoutMs?: number; readonly format?: string; readonly body?: string } = {},
  ): Promise<string> {
    return this.usage.operation(async () => {
      const query = options.format === undefined ? sql : `${sql} FORMAT ${options.format}`
      const search = new URLSearchParams({ database: this.target.database })
      // A limit of the login's is an error and not a shorter answer, and no limit or filter of its
      // profile's applies: with every statement, a write's too (`WHOLE_ANSWERS`).
      for (const [name, value] of WHOLE_ANSWERS) search.set(name, value)
      if (options.format === 'JSON') {
        // JSON.parse would round native numeric tokens before convert() can inspect their type.
        // Pin the wire contract per request, independently of server/version/profile defaults.
        search.set('output_format_json_quote_64bit_integers', '1')
        search.set('output_format_json_quote_decimals', '1')
        search.set('output_format_decimal_trailing_zeros', '1')
        // JSON has no NaN and no infinity, and without this the server writes null for them, which
        // a read by key returned as null: another value than the one stored (24.8 and 26.9).
        search.set('output_format_json_quote_denormals', '1')
      }
      // A URL is what a proxy or a load balancer in between logs, and a statement holds the values
      // a read filters on, so the statement is the body. An INSERT's rows are its body: its
      // statement, which names the table and the columns and no value, goes in the URL, where the
      // server reads the start of a statement. The reference's driver sends both the same way.
      if (options.body !== undefined) search.set('query', query)
      const path = `/?${search.toString()}`
      const payload = options.body ?? query
      const requestFn = this.target.protocol === 'https:' ? httpsRequest : httpRequest
      const inactivity = options.timeoutMs ?? (this.target.receive_timeout_supplied
        ? Math.ceil(this.target.send_receive_timeout * 1000) : undefined)

      return new Promise<string>((resolve, reject) => {
        const req = requestFn(
          {
            ...this.trust,
            protocol: this.target.protocol,
            host: this.target.host,
            port: this.target.port,
            method: 'POST',
            path,
            headers: {
              Authorization: `Basic ${Buffer.from(`${this.target.username}:${this.target.password}`, 'utf8').toString('base64')}`,
              'Content-Type': 'text/plain; charset=utf-8',
              'Content-Length': Buffer.byteLength(payload),
            },
            timeout: inactivity ?? 0,
          },
          (response) => {
            const chunks: Buffer[] = []
            response.on('data', (chunk: Buffer) => chunks.push(chunk))
            // An answer the server stops sending never ends: no `end`, and nothing on the request,
            // whose part is done. ClickHouse 26.9 ends an answer that way when the statement fails
            // after its first rows are on their way - measured: 200, then the body cut - and until
            // 14 November 2026 a read it happened to waited for ever. What had arrived is the
            // start of a table and is not returned.
            response.on('error', (error) => { reject(error) })
            response.on('close', () => {
              if (!response.complete) {
                reject(new Error('the server stopped its answer before the end of it: the statement ' +
                  'failed after the answer had begun, or the connection was cut. Nothing of what ' +
                  'had arrived is returned'))
              }
            })
            response.on('end', () => {
              const text = Buffer.concat(chunks).toString('utf8')
              const status = response.statusCode ?? 0
              if (status >= 200 && status < 300) resolve(text)
              // ClickHouse puts its own message in the body, and it names the column or the setting.
              // A summary of ours would lose exactly that. The numeric code rides along for the one
              // caller that has to tell a missing grant from every other failure.
              else {
                const header = response.headers['x-clickhouse-exception-code']
                const code = typeof header === 'string' && /^\d+$/.test(header)
                  ? Number(header) : Number(/^Code: (\d+)\./.exec(text.trim())?.[1] ?? Number.NaN)
                reject(Object.assign(new Error(`ClickHouse answered ${status}: ${text.trim()}`),
                  Number.isInteger(code) ? { clickhouseCode: code } : {}))
              }
            })
          },
        )
        // `timeout` on the options bounds socket inactivity, which covers a host that accepts the
        // connection and then says nothing - the case this exists for. The socket has to be destroyed
        // explicitly: Node emits the event and leaves the request open otherwise.
        req.on('timeout', () => {
          req.destroy(
            new Error(
              `no answer within ${inactivity} ms. The socket was accepted, so this is a host ` +
                `that took the connection and did not answer - a firewall that accepts, a load ` +
                `balancer with no healthy backend, a server mid-restart.`,
            ),
          )
        })
        const connecting = setTimeout(() => req.destroy(new Error('ClickHouse connection establishment timed out')),
          Math.ceil(this.target.connect_timeout * 1000))
        const connected = (): void => { clearTimeout(connecting) }
        req.on('socket', (socket) => {
          const established = this.target.secure ? 'secureConnect' : 'connect'
          if ((!this.target.secure && !socket.connecting) ||
            (this.target.secure && (socket as TLSSocket).authorized === true)) connected()
          else socket.once(established, connected)
          socket.once('error', connected)
          // A keep-alive socket outlives the request - Node's global agent keeps sockets alive from
          // Node 19 - so what this request put on it comes off with it. Left on, one listener per
          // request piled up on the socket: 52 after 50 requests, measured on 31 October 2026, and
          // Node warned of a leak after eleven.
          req.once('close', () => {
            socket.removeListener('error', connected)
            socket.removeListener(established, connected)
          })
        })
        req.once('close', connected)
        req.on('error', (error) => { connected(); reject(error) })
        req.end(payload)
      })

    })
  }

  private async query(sql: string): Promise<Row[]> {
    this.ensureOpen()
    const text = await this.send(sql, { format: 'JSON' })
    const parsed = finished(text)
    const types = new Map((parsed.meta ?? []).map((column) => [column.name, column.type]))
    return (parsed.data ?? []).map((row) => {
      const out: Row = {}
      for (const [name, value] of Object.entries(row)) {
        out[name] = convert(value, types.get(name) ?? 'String')
      }
      return out
    })
  }

  private async command(sql: string): Promise<void> {
    this.ensureOpen()
    await this.send(sql)
  }

  /** DDL capability; use a dedicated connection separate from application traffic. */
  writeFence(table: string, options: { projectId: string }): WriteFence {
    return new WriteFence(this.fences(), table, options)
  }

  private fences(): ClickHouseFences {
    return new ClickHouseFences({
      query: (sql) => fenceIO(() => this.query(sql)), command: (sql) => fenceIO(() => this.command(sql)),
      literal,
    })
  }

  /**
   * One read of the catalogue for `tables`, for the check of a session's write generations (format
   * contract §7c): what that check reads of each - its columns, its sort and partition keys, its
   * write fence - in three statements whatever their number, where a check by table sent five a
   * table. The rows are the same rows the checks by table read and go through the same
   * interpretation (`verifySchema`, `physicalFindings`, `clickhouseFenceMetadata`), so the answers
   * and the refusals are theirs. A value the check holds
   * for one call and this adapter never keeps: any other read here asks the engine again, and so
   * does the read of a table the catalogue was not asked for.
   *
   * Three statements, and a fourth once a layout declares an index (`skippingIndices`). `null` when
   * the server refuses a statement of the read for itself - a login whose profile limits the rows of
   * an answer, a table whose definition `formatQuery` cannot parse: the check then reads table by
   * table, and the refusal meets it where it met it. A transport that fails, or a statement
   * cancelled (code 394), is thrown as the first statement of the check by table threw it.
   */
  async catalogue(tables: readonly string[]): Promise<Catalogue | null> {
    const read = await this.readCatalogue(tables)
    if (read === null) return null
    return {
      validateSchema: (layout, options = {}) => this.usage.operation(async () => {
        await this.verifySchema(layout, read)
        return options.keys === undefined ? [] : this.physicalFindings(layout, options.keys, read)
      }),
      fenceMetadata: async (table) => {
        if (!read.names.has(table)) return this.fences().metadata(table)
        const row = read.tables.get(table)
        const epoch = (read.columns.get(table) ?? []).filter((column) => column['name'] === EPOCH_COLUMN)
        return clickhouseFenceMetadata(read.database, row === undefined ? [] : [row], epoch)
      },
    }
  }

  private async readCatalogue(tables: readonly string[]): Promise<CatalogueRows | null> {
    const names = [...new Set(tables)].sort(compareCodePoints)
    return this.usage.operation(async () => {
      try {
        const database = await this.query('SELECT engine FROM system.databases WHERE name = currentDatabase()')
        // The names are in the statement, as in `tableFacts`, and ClickHouse parses one within its
        // max_query_size (256 KiB by default): some thousands of tables, the bound that read has.
        const list = names.map(literal).join(', ')
        const described = names.length === 0 ? [] : await this.query(
          'SELECT name, toString(uuid) AS identity, engine, formatQuery(create_table_query) AS definition, ' +
            'sorting_key, partition_key FROM system.tables ' +
            `WHERE database = currentDatabase() AND has([${list}], name)`,
        )
        const columns = names.length === 0 ? [] : await this.query(
          'SELECT table, name, type, default_kind, default_expression FROM system.columns ' +
            `WHERE database = currentDatabase() AND has([${list}], table)`,
        )
        const byTable = new Map<string, Row[]>()
        for (const row of columns) {
          const table = String(row['table'])
          byTable.set(table, [...(byTable.get(table) ?? []), row])
        }
        return {
          names: new Set(names),
          database,
          tables: new Map(described.map((row) => [String(row['name']), row])),
          columns: byTable,
          indices: {},
        }
      } catch (error) {
        if (refusedForItself(error)) return null
        throw error
      }
    })
  }

  // --- schema ------------------------------------------------------------------------------

  /**
   * A copy's tables: created here and marked, or found with the mark they were made with (format
   * contract §7r). A table that is not there is created by one `CREATE TABLE … COMMENT '<mark>'`
   * from `copyStatements`, so no moment holds it without its mark. A table that is there is this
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
      let found = await this.usage.operation(() => this.mark(table))
      if (found === null) {
        const [create] = copyStatements(
          { ...layout, tables: { [entity]: table } },
          { keys: options.keys, dialect: this.dialect, projectId: options.projectId, group: options.group },
        )
        try {
          await this.usage.operation(() => this.command(create!))
        } catch (error) {
          if (!/already exists/i.test(message(error))) {
            throw new EngineError(`creating the copy's table '${table}' failed: ${message(error)}`)
          }
        }
        found = await this.usage.operation(() => this.mark(table))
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
      const [database] = await this.query(
        'SELECT toString(serverUUID()) AS server, toString(uuid) AS uuid, name FROM system.databases ' +
          'WHERE name = currentDatabase()',
      )
      const rows = await this.query(
        'SELECT name, toString(uuid) AS uuid, comment FROM system.tables WHERE database = currentDatabase() ' +
          `AND has([${names.map(literal).join(', ')}], name)`,
      )
      for (const row of rows) {
        const uuid = String(row['uuid'])
        // A database that is not Atomic gives every table the nil uuid: there the name is it.
        const key = uuid !== NIL_UUID ? uuid : `${String(database!['name'])}.${String(row['name'])}`
        found[String(row['name'])] = {
          keys: [JSON.stringify(['clickhouse', String(database!['server']), String(database!['uuid']), key])],
          mark: String(row['comment']) === '' ? null : String(row['comment']),
        }
      }
      return found
    })
  }

  /** A table's uuid and its comment (empty when it has none), or `null` without a table. */
  private async mark(table: string): Promise<{ object: string; comment: string } | null> {
    const rows = await this.query(
      'SELECT toString(uuid) AS object, comment FROM system.tables ' +
        `WHERE database = currentDatabase() AND name = ${literal(table)}`,
    )
    const row = rows[0]
    return row === undefined ? null : { object: String(row['object']), comment: String(row['comment']) }
  }

  async ensureSchema(
    layout: PhysicalLayout,
    options: { readonly keys: Readonly<Record<string, readonly string[]>> },
  ): Promise<PhysicalFinding[]> {
    return this.usage.operation(async () => {
      const statements = schemaStatements(layout, { keys: options.keys, dialect: this.dialect })
      for (const statement of statements) {
        try {
          await this.command(statement)
        } catch (error) {
          throw new EngineError(`schema statement failed: ${statement}: ${message(error)}`)
        }
      }
      await this.verifySchema(layout)
      // Returned, not refused: whether a physical difference is a refusal (a person provisioning)
      // or a report (a running session) is the caller's decision. Columns and types refuse above.
      return this.physicalFindings(layout, options.keys)
    })
  }

  /**
   * Check that what exists is what the map describes, for the reason the PostgreSQL adapter does:
   * `CREATE TABLE IF NOT EXISTS` accepts a table of that name whatever shape it is in.
   *
   * A missing column is refused; an extra one is allowed, because a client may have added one
   * outside SDE and the map has no opinion about it.
   *
   * **Types too, and here they need no normalising at all.** Measured against every type this
   * library renders: `system.columns.type` returns the exact string we wrote, down to the space in
   * `Decimal(12, 2)` and the quotes in `DateTime64(6, 'UTC')`. So the comparison is literal, and
   * it is literal on purpose - a renderer that started emitting a different spelling of the same
   * type would fail this, which is the right way round for a document we sign.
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
   * Sort key, partition and data-skipping indexes as the catalogue reports them.
   *
   * The catalogue formats expressions, so they are parsed into names (`parseIdentifierList`)
   * rather than compared with a string we predict: 24.8 leaves `select` bare and quotes `null`, and
   * a formatting rule that moved between releases would turn a correct table into a refusal. An
   * expression the parser does not understand is reported as it stands.
   *
   * `system.tables` is filtered by the login's own table privileges, so a restricted runtime login
   * reads it without a grant. `system.data_skipping_indices` needs an explicit one (measured, 24.8:
   * code 497), so it is read only when a table declares an index, and a login without the grant
   * gets "unverified" rather than a failed session - a check about performance must not become the
   * outage requirement 3.6 forbids. Provisioning refuses on it, since "could not look" is not
   * "looked and agreed".
   */
  private async physicalFindings(
    layout: PhysicalLayout,
    keys: Readonly<Record<string, readonly string[]>>,
    read?: CatalogueRows,
  ): Promise<PhysicalFinding[]> {
    const declared = declaredTables(layout, keys)
    if (declared.length === 0) return []
    const tables = declared.map((entry) => literal(entry.table)).join(', ')
    const described = read !== undefined && declared.every((entry) => read.names.has(entry.table))
      ? declared.flatMap((entry) => {
        const row = read.tables.get(entry.table)
        return row === undefined ? [] : [row]
      })
      : await this.query(
        'SELECT name, sorting_key, partition_key FROM system.tables ' +
          `WHERE database = currentDatabase() AND name IN (${tables})`,
      )
    const keysFound = new Map<string, readonly [string, string]>()
    for (const row of described) {
      keysFound.set(String(row['name']), [String(row['sorting_key']), String(row['partition_key'])])
    }
    const present = new Map<string, Map<string, readonly [string, string, number]>>()
    let unreadable = ''
    const indexed = declared
      .filter((entry) => entry.indexes.length > 0)
      .map((entry) => entry.table)
      .sort(compareCodePoints)
    if (indexed.length > 0) {
      let rows: Row[] = []
      try {
        const all = read !== undefined && indexed.every((table) => read.names.has(table))
          ? await this.skippingIndices(read)
          : null
        rows = all !== null
          ? all.filter((row) => indexed.includes(String(row['table'])))
          : await this.query(
            'SELECT table, name, type_full, expr, granularity FROM system.data_skipping_indices ' +
              `WHERE database = currentDatabase() AND table IN (${indexed.map(literal).join(', ')})`,
          )
      } catch (error) {
        if ((error as { clickhouseCode?: number }).clickhouseCode !== 497) throw error
        unreadable =
          'unverified: this login cannot read system.data_skipping_indices ' +
          '(GRANT SELECT ON system.data_skipping_indices to verify it)'
      }
      for (const row of rows) {
        const table = String(row['table'])
        const byName = present.get(table) ?? new Map<string, readonly [string, string, number]>()
        byName.set(String(row['name']), [String(row['type_full']), String(row['expr']), Number(row['granularity'])])
        present.set(table, byName)
      }
    }
    const same = (a: readonly string[], b: readonly string[]): boolean =>
      a.length === b.length && a.every((value, position) => value === b[position])
    const findings: PhysicalFinding[] = []
    for (const entry of declared) {
      const found = keysFound.get(entry.table)
      if (found === undefined) continue // verifySchema has already refused a missing table
      const [sorting, partition] = found
      let foundKey: string[] | null
      try {
        foundKey = parseIdentifierList(sorting)
      } catch {
        foundKey = null
      }
      if (foundKey === null || !same(foundKey, entry.key)) {
        findings.push({
          table: entry.table,
          aspect: 'sort key',
          declared: JSON.stringify(entry.key),
          found: foundKey === null ? JSON.stringify(sorting) : JSON.stringify(foundKey),
        })
      }
      let foundPartition: readonly [string, string] | null | undefined
      try {
        foundPartition = parsePartitionKey(partition)
      } catch {
        foundPartition = undefined
      }
      const declaredPartition = entry.partition
      const partitionMatches =
        foundPartition !== undefined &&
        (foundPartition === null
          ? declaredPartition === null
          : declaredPartition !== null &&
            foundPartition[0] === declaredPartition[0] &&
            foundPartition[1] === declaredPartition[1])
      if (!partitionMatches) {
        findings.push({
          table: entry.table,
          aspect: 'partition',
          declared: JSON.stringify(declaredPartition),
          found: foundPartition === undefined ? JSON.stringify(partition) : JSON.stringify(foundPartition),
        })
      }
      for (const index of entry.indexes) {
        const wanted = `${index.typeFull} on ${JSON.stringify(index.columns)} granularity ${String(index.granularity)}`
        const got = present.get(entry.table)?.get(index.name)
        if (got === undefined) {
          findings.push({
            table: entry.table,
            aspect: `index ${index.name}`,
            declared: wanted,
            found: unreadable === '' ? 'absent' : unreadable,
          })
          continue
        }
        const [typeFull, expr, granularity] = got
        let columns: string[] | null
        try {
          columns = parseIdentifierList(expr)
        } catch {
          columns = null
        }
        if (typeFull !== index.typeFull || columns === null || !same(columns, index.columns) || granularity !== index.granularity) {
          findings.push({
            table: entry.table,
            aspect: `index ${index.name}`,
            declared: wanted,
            found: `${typeFull} on ${columns === null ? JSON.stringify(expr) : JSON.stringify(columns)} granularity ${granularity}`,
          })
        }
      }
    }
    return findings
  }

  /**
   * The data-skipping indexes of every table of a read, read the first time a layout that declares
   * one asks: once a read, where a check by table read them once a layout. Code 497, a login without
   * the grant, is thrown to each layout that asks, as each statement of a check by table threw it.
   * `null` when the server refuses the statement for itself otherwise - a limit on its answer: each
   * layout then reads its own, as before. A transport that fails, or the statement cancelled, throws.
   */
  private async skippingIndices(read: CatalogueRows): Promise<Row[] | null> {
    if (read.indices.answer === undefined) {
      try {
        read.indices.answer = {
          rows: await this.query(
            'SELECT table, name, type_full, expr, granularity FROM system.data_skipping_indices ' +
              `WHERE database = currentDatabase() AND has([${[...read.names].map(literal).join(', ')}], table)`,
          ),
        }
      } catch (error) {
        if ((error as { clickhouseCode?: unknown }).clickhouseCode === 497) read.indices.answer = { error }
        else if (refusedForItself(error)) read.indices.answer = { byLayout: true }
        else throw error
      }
    }
    if ('error' in read.indices.answer) throw read.indices.answer.error
    return 'rows' in read.indices.answer ? read.indices.answer.rows : null
  }

  private async verifySchema(layout: PhysicalLayout, read?: CatalogueRows): Promise<void> {
    const expected = new Map<string, Record<string, string>>()
    for (const [entity, table] of Object.entries(layout.tables)) {
      expected.set(table, layout.columns[entity] ?? {})
    }
    if (expected.size === 0) return
    const names = [...expected.keys()].sort(compareCodePoints)
    // Through `literal`, not through a second escaper. The first version of this line inlined one
    // that escaped a quote and **not** a backslash, so a table name ending in one would have
    // closed the string early - and a table name is not always ours: a hand-written map is a
    // supported mode, and an unhashed entity name can contain anything. Found by CodeQL
    // (`js/incomplete-sanitization`), which is the same finding as the module docstring's rule
    // about quoting identifiers in one place, arriving one level down.
    const list = names.map(literal).join(', ')
    const rows = read !== undefined && names.every((name) => read.names.has(name))
      ? names.flatMap((name) => read.columns.get(name) ?? [])
      : await this.query(
        `SELECT table, name, type FROM system.columns WHERE database = currentDatabase() ` +
          `AND table IN (${list})`,
      )
    const found = new Map<string, Map<string, string>>()
    for (const row of rows) {
      const table = String(row['table'])
      const columns = found.get(table) ?? new Map<string, string>()
      columns.set(String(row['name']), String(row['type']))
      found.set(table, columns)
    }
    for (const table of names) {
      const actual = found.get(table)
      if (actual === undefined) {
        throw new EngineError(
          `'${table}' does not exist after applying the schema. The statement reported success, ` +
            `so this is a permissions or database problem rather than a bad map.`,
        )
      }
      const columns = expected.get(table) as Record<string, string>
      const missing = Object.keys(columns)
        .filter((column) => !actual.has(column))
        .sort()
      if (missing.length > 0) {
        throw new EngineError(
          `'${table}' already existed with a different shape: the map needs ` +
            `[${missing.join(', ')}] and the table has ` +
            `[${[...actual.keys()].sort().join(', ')}]. ` +
            `CREATE TABLE IF NOT EXISTS keeps whatever is there, so this table came from ` +
            `somewhere else. Refusing here rather than at the first insert.`,
        )
      }
      for (const column of Object.keys(columns).sort()) {
        const declared = columns[column] as string
        const reported = actual.get(column) as string
        if (reported === declared) continue
        throw new EngineError(
          `${table}.${column} is '${reported}' and this map declares it '${declared}'. ` +
            `CREATE TABLE IF NOT EXISTS keeps a table of that name whatever shape it is in, and ` +
            `this library never alters a column's type - so the table came from somewhere else, ` +
            `or from a map that rendered this column differently. Refusing rather than writing ` +
            `into it: with a timestamp the difference is usually precision, and a write that ` +
            `succeeds and comes back rounded is worse than one that fails.`,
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


  // --- data --------------------------------------------------------------------------------

  private async insertRows(table: string, rows: readonly Row[]): Promise<void> {
    if (rows.length === 0) return
    const columns = Object.keys(rows[0] as Row).sort()
    const body = rows
      .map((row) => {
        const out: Record<string, unknown> = {}
        for (const column of columns) out[column] = outbound(row[column])
        return JSON.stringify(out)
      })
      .join('\n')
    this.ensureOpen()
    await this.send(
      `INSERT INTO ${quote(table)} (${columns.map(quote).join(', ')}) FORMAT JSONEachRow`,
      { body },
    )
  }

  async insert(table: string, values: Readonly<Row>): Promise<void> {
    return this.usage.operation(async () => {
      if (Object.keys(values).length === 0) throw new EngineError('nothing to insert')
      try {
        await this.insertRows(table, [values])
      } catch (error) {
        emit(this.options.events, 'sde.write.failed', { table, error: error instanceof Error ? error.name : 'Exception' })
        throw new EngineError(`insert into ${table} failed: ${message(error)}`)
      }

    })
  }

  /**
   * One row by key, with `FINAL` so a superseded row is never returned.
   *
   * Without `FINAL` a key that has been saved twice returns whichever duplicate the scan reaches
   * first until a merge happens - which is to say, nondeterministically the old value. Paying for
   * `FINAL` on a point read is the cheaper half of that trade.
   */
  /** One HTTP batch, without a cross-block transactional guarantee. */
  async insertMany(table: string, rows: readonly Readonly<Row>[]): Promise<void> {
    return this.usage.operation(async () => {
      const columns = batchColumns(rows)
      if (columns.length === 0) return
      try {
        await this.insertRows(table, rows)
      } catch (error) {
        emit(this.options.events, 'sde.write.failed', { table, error: error instanceof Error ? error.name : 'Exception' })
        throw new EngineError(`batch insert into ${table} failed: ${message(error)}`)
      }
    })
  }

  async get(table: string, key: Readonly<Row>): Promise<Row | null> {
    return this.usage.operation(async () => {
      const columns = Object.keys(key).sort()
      const where = columns.map((column) => `${quote(column)} = ${literal(key[column])}`).join(' AND ')
      try {
        const rows = await this.query(
          `SELECT * FROM ${quote(table)} FINAL WHERE ${where} LIMIT 1`,
        )
        return rows[0] ?? null
      } catch (error) {
        throw new EngineError(`select from ${table} failed: ${message(error)}`)
      }

    })
  }

  async selectRows(table: string, plan: ReadPlan): Promise<Row[]> {
    return this.usage.operation(async () => {
      const statement = readSql(table, plan, this.dialect, literal)
      try {
        const rows = await this.query(statement)
        for (const row of rows) for (const column of plan.columns) {
          const value = row[column.name]
          if (value !== null && ['float32', 'float64'].includes(column.type)) {
            const text = String(value).toLowerCase()
            const number = text === 'inf' || text === '+inf' ? Infinity : text === '-inf' ? -Infinity : Number(text)
            // `toString` gives a float32's shortest decimal, another double than the float32: the
            // value a read by key returns, and every other engine's scan, is the float32 itself.
            row[column.name] = column.type === 'float32' ? Math.fround(number) : number
          }
        }
        return rows.map(row => readRow(plan.columns, row))
      } catch (error) { throw new EngineError('logical scan of ' + table + ' failed: ' + message(error)) }
    })
  }

  async countRows(table: string, plan: ReadPlan): Promise<bigint> {
    return this.usage.operation(async () => {
      const statement = readSql(table, plan, this.dialect, literal, true)
      try {
        const row = (await this.query(statement))[0]
        if (row === undefined || typeof row['sde_count'] !== 'string') throw new EngineError('count query returned no exact result')
        return BigInt(row['sde_count'])
      } catch (error) { throw new EngineError('logical count of ' + table + ' failed: ' + message(error)) }
    })
  }

  async summarizeRows(table: string, plan: ReadPlan, column: ReadColumn): Promise<Readonly<Row>> {
    return this.usage.operation(async () => {
      const statement = summarySql(table, plan, column, this.dialect, literal)
      try {
        const row = (await this.query(statement))[0]
        if (row === undefined) throw new EngineError('summary query returned no result')
        return row
      } catch (error) { throw new EngineError('logical summary of ' + table + ' failed: ' + message(error)) }
    })
  }

  /**
   * Each table's bytes and its secondary index bytes, from active parts. Numbers only.
   *
   * One statement: `system.tables` says which names exist - readable by a runtime login without
   * any grant, and only for its own tables - and `system.parts` what their active parts occupy,
   * which needs the column grant in `STORAGE_COLUMNS`. An empty table has no parts and reads 0
   * bytes; a missing one is absent, because a missing table is not an empty one.
   */
  async storageSizes(tables: readonly string[]): Promise<Map<string, readonly [number, number]>> {
    return this.usage.operation(async () => {
      if (tables.length === 0) return new Map()
      const names = tables.map((table) => literal(table)).join(', ')
      const sql =
        'SELECT t.name AS name, toString(sum(p.bytes_on_disk)) AS total, ' +
        'toString(sum(p.secondary_indices_compressed_bytes + p.secondary_indices_marks_bytes)) ' +
        'AS secondary FROM system.tables AS t LEFT JOIN (' +
        'SELECT table, bytes_on_disk, secondary_indices_compressed_bytes, ' +
        'secondary_indices_marks_bytes FROM system.parts ' +
        'WHERE active AND database = currentDatabase()' +
        ') AS p ON p.table = t.name ' +
        `WHERE t.database = currentDatabase() AND t.name IN (${names}) ` +
        'GROUP BY t.name SETTINGS join_use_nulls = 0'
      try {
        const rows = await this.query(sql)
        return new Map(
          rows.map((row) => [
            String(row['name']),
            [exactBytes(row['total']), exactBytes(row['secondary'])] as const,
          ]),
        )
      } catch (error) {
        throw new EngineError('storage sizes could not be read: ' + message(error), { cause: error })
      }
    })
  }

  async count(table: string): Promise<number> {
    return this.usage.operation(async () => {
      try {
        const rows = await this.query(`SELECT count() AS n FROM ${quote(table)} FINAL`)
        // An empty table counts as one row holding 0. No row at all was measured for a statement
        // cut off by time under `break` and for a profile's `offset`, on tables that held rows, and
        // it was read as 0 until 14 November 2026.
        if (rows[0]?.['n'] === undefined) throw new EngineError('it was answered no row at all')
        return Number(rows[0]['n'])
      } catch (error) {
        throw new EngineError(`count on ${table} failed: ${message(error)}`)
      }

    })
  }

  // --- rollback protection ------------------------------------------------------------------
  //
  // Append-only and `max()`, which is what makes this identical in both engines: no key to enforce,
  // no row to update, nothing to contend over.

  async mapWatermark(): Promise<number | null> {
    return this.usage.operation(async () => {
      try {
        const existing = await this.query(`EXISTS TABLE ${quote(WATERMARK_TABLE)}`)
        const present = Number(existing[0]?.['result'])
        if (present !== 0 && present !== 1) {
          throw new EngineError('watermark catalog lookup returned no presence result')
        }
        if (present === 0) {
          await this.command(
            `CREATE TABLE IF NOT EXISTS ${quote(WATERMARK_TABLE)} (` +
              `${quote('map_version')} Int64, ${quote('model_version')} String, ` +
              `${quote('seen_at')} DateTime64(3, 'UTC') DEFAULT now64(3)) ` +
              `ENGINE = MergeTree ORDER BY (${quote('map_version')})`,
          )
        }
        const rows = await this.query(
          `SELECT max(${quote('map_version')}) AS high, count() AS n FROM ${quote(WATERMARK_TABLE)}`,
        )
        const row = rows[0]
        if (row === undefined || Number(row['n']) === 0) return null
        return Number(row['high'])
      } catch (error) {
        throw new EngineError(`reading ${WATERMARK_TABLE} failed: ${message(error)}`)
      }

    })
  }

  async recordMapVersion(
    version: number,
    options: { readonly modelVersion: string },
  ): Promise<void> {
    return this.usage.operation(async () => {
      try {
        await this.insertRows(WATERMARK_TABLE, [
          { map_version: version, model_version: options.modelVersion },
        ])
      } catch (error) {
        throw new EngineError(
          `recording a map version in ${WATERMARK_TABLE} failed: ${message(error)}`,
        )
      }

    })
  }

  // --- migration ---------------------------------------------------------------------------

  /**
   * Rows in key order, strictly after one key and up to another inclusive, with `FINAL`.
   *
   * `FINAL` here is not tidiness: without it a key saved twice returns two rows until a merge
   * happens, and the next page starts strictly after that key - so one of the duplicates is read
   * and the other is not, which for a backfill means copying a row this engine considers
   * superseded.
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
      const tuple = `(${cols.map(quote).join(', ')})`
      const clauses: string[] = []
      if (options.after !== undefined) {
        sameWidth(options.after, cols, 'after')
        clauses.push(`${tuple} > (${options.after.map(literal).join(', ')})`)
      }
      if (options.upto !== undefined) {
        sameWidth(options.upto, cols, 'upto')
        clauses.push(`${tuple} <= (${options.upto.map(literal).join(', ')})`)
      }
      const where = clauses.length > 0 ? ` WHERE ${clauses.join(' AND ')}` : ''
      const cap = options.limit === undefined ? '' : ` LIMIT ${Number(options.limit)}`
      try {
        return await this.query(
          `SELECT * FROM ${quote(table)} FINAL${where} ORDER BY ${tuple}${cap}`,
        )
      } catch (error) {
        throw new EngineError(`key range select from ${table} failed: ${message(error)}`)
      }

    })
  }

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
        const rows = await this.query(
          `SELECT ${projection} FROM ${quote(table)} FINAL ORDER BY (${projection}) ` +
            `LIMIT 1 OFFSET ${Number(options.position) - 1}`,
        )
        const row = rows[0]
        if (row === undefined) return null
        return cols.map((column) => row[column])
      } catch (error) {
        throw new EngineError(`reading row ${options.position} of ${table} failed: ${message(error)}`)
      }

    })
  }

  /**
   * Insert rows. Idempotence here is the table's, not the statement's.
   *
   * There is no `ON CONFLICT` to ask for: a `ReplacingMergeTree` keeps the newest row for a key and
   * collapses the rest at merge time, so recopying a chunk after a crash converges instead of
   * raising. Not the same mechanism as the PostgreSQL adapter's, which is exactly why the live
   * tests run a backfill in every direction rather than in one.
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
      try {
        await this.insertRows(table, rows)
      } catch (error) {
        throw new EngineError(`copying ${rows.length} rows into ${table} failed: ${message(error)}`)
      }

    })
  }

  async backfillMarker(options: {
    readonly materialization: string
    readonly entity: string
  }): Promise<number> {
    return this.usage.operation(async () => {
      try {
        await this.command(
          `CREATE TABLE IF NOT EXISTS ${quote(BACKFILL_TABLE)} (` +
            `${quote('materialization')} String, ${quote('entity')} String, ` +
            `${quote('rows_copied')} Int64, ${quote('at')} DateTime64(3, 'UTC') DEFAULT now64(3)) ` +
            `ENGINE = MergeTree ORDER BY (${quote('materialization')}, ${quote('entity')})`,
        )
        const rows = await this.query(
          `SELECT max(${quote('rows_copied')}) AS high, count() AS n FROM ` +
            `${quote(BACKFILL_TABLE)} WHERE ${quote('materialization')} = ` +
            `${literal(options.materialization)} AND ${quote('entity')} = ${literal(options.entity)}`,
        )
        const row = rows[0]
        if (row === undefined || Number(row['n']) === 0) return 0
        return Number(row['high'])
      } catch (error) {
        throw new EngineError(`reading ${BACKFILL_TABLE} failed: ${message(error)}`)
      }

    })
  }

  async recordBackfillMarker(options: {
    readonly materialization: string
    readonly entity: string
    readonly rows: number
  }): Promise<void> {
    return this.usage.operation(async () => {
      try {
        await this.insertRows(BACKFILL_TABLE, [
          {
            materialization: options.materialization,
            entity: options.entity,
            rows_copied: options.rows,
          },
        ])
      } catch (error) {
        throw new EngineError(
          `recording backfill progress in ${BACKFILL_TABLE} failed: ${message(error)}`,
        )
      }

    })
  }

  // --- transactions ------------------------------------------------------------------------

  /**
   * Refuses. There is no transaction here to give you.
   *
   * A no-op that ran the body would be the friendlier signature and the worse library: the caller
   * would believe a group of writes was atomic, and would find out otherwise from the state of the
   * data rather than from an exception.
   *
   * The way out is not a flag. Declare the atomicity - `atomicWith` on the entity - and the planner
   * is then obliged to place those entities in one group, and one group is one engine, so it will
   * not be this one.
   */
  transaction<T>(_body: () => Promise<T>): Promise<T> {
    throw new EngineError(
      'ClickHouse has no multi-statement transactions, so this adapter will not pretend to start ' +
        'one. If these writes have to commit together, declare it: atomicWith on the entities ' +
        'makes them one colocation group, one group is one engine, and the planner is then not ' +
        'permitted to put them here. A no-op that ran your callback would let the writes proceed ' +
        'and let you believe they were atomic.',
    )
  }
}

/**
 * A SQL literal for one value, and **the only place in this file that escapes a string**.
 *
 * Exported so it can be checked directly, because the alternative is checking it through a server
 * and a server reinterprets escapes inside identifiers: a table name carrying a backslash comes
 * back as a *different* name rather than as a syntax error, so a live test on one cannot isolate
 * this rule. `adapters.test.ts` pins the two characters and also refuses a second escaper anywhere
 * else in this file - which is the class of defect that produced it, found by CodeQL as
 * `js/incomplete-sanitization`.
 *
 * ClickHouse's HTTP interface has no bound parameters in the sense the PostgreSQL protocol does -
 * it has `param_name` substitution, which needs the declared type of every parameter in the query
 * text. So these are rendered, and the rendering is **total**: every kind this library can hold has
 * a branch, and an unknown kind throws rather than falling through to a string. A value that
 * reached a query as an unquoted `[object Object]` would be a syntax error at best.
 */
/**
 * The columns of `system.parts` a storage measurement reads, and all a runtime login is granted.
 * ClickHouse 24.8 refuses `system.parts` to a login with only table grants; a column grant on these
 * names lets it read the parts of its own tables and no others (measured).
 */
export const STORAGE_COLUMNS = [
  'database',
  'table',
  'active',
  'bytes_on_disk',
  'secondary_indices_compressed_bytes',
  'secondary_indices_marks_bytes',
] as const

export function literal(value: unknown): string {
  if (value === null || value === undefined) return 'NULL'
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      throw new EngineError(`${value} is not a value any engine here can store`)
    }
    return String(value)
  }
  if (typeof value === 'bigint') return value.toString()
  if (typeof value === 'boolean') return value ? '1' : '0'
  if (value instanceof Timestamp || value instanceof Date) return `'${String(outbound(value))}'`
  if (typeof value === 'string') return `'${value.replace(/\\/g, '\\\\').replace(/'/g, "\\'")}'`
  throw new EngineError(
    `a key value of type ${typeof value} cannot be rendered for ClickHouse. Rendering it as a ` +
      `string would produce a query that is wrong rather than one that fails.`,
  )
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

/** What one read of the catalogue holds (`ClickHouseEngine.catalogue`), by table name. */
interface CatalogueRows {
  readonly names: ReadonlySet<string>
  readonly database: readonly Row[]
  /** `name, identity, engine, definition, sorting_key, partition_key` of each table found. */
  readonly tables: ReadonlyMap<string, Row>
  /** `table, name, type, default_kind, default_expression` of each column, by table. */
  readonly columns: ReadonlyMap<string, readonly Row[]>
  /** `system.data_skipping_indices` of every table, once a layout that declares one asks. */
  readonly indices: {
    answer?: { readonly rows: Row[] } | { readonly error: unknown } | { readonly byLayout: true }
  }
}

/**
 * Whether the server refused a statement of a read for itself: a code of its own, other than a
 * statement cancelled (394). A transport that failed carries none, and a usage gate's refusal is the
 * library's.
 */
function refusedForItself(error: unknown): boolean {
  if (error instanceof ResourceBusy || error instanceof ResourceClosed) return false
  const code = (error as { clickhouseCode?: unknown } | null)?.clickhouseCode
  return typeof code === 'number' && code !== 394
}

