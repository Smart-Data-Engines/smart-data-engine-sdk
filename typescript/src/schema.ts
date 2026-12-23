/**
 * DDL as a value, not as a side effect.
 *
 * A layout and a set of keys in, statements out, and no connection anywhere. This module lives
 * outside `src/engines/` deliberately: that directory is the part of the library that opens
 * sockets, and rendering DDL needs a driver about as much as printing a receipt needs a bank. The
 * reference implementation draws the same line, and the control plane's import allowlist refuses
 * its engine package by name.
 *
 * Being pure is also what makes this the home of the `schema/` conformance vectors. Two libraries
 * that agree on a map and disagree on the DDL place one entity in tables with different columns -
 * and nothing raises, because each of them created a table successfully.
 *
 * **Identifiers are sorted with `compareCodePoints`, never with the default sort.** That is not
 * style. `Array.prototype.sort` orders by UTF-16 code unit, Python's `sorted` orders by code
 * point, and the two disagree for any identifier outside the Basic Multilingual Plane - so a
 * column named with an astral character would come out in a different order here than in the
 * reference, giving two `CREATE TABLE` statements for one layout. This is the second call site of
 * the comparator that produced the `canonical/` vector family; the first was object keys in the
 * IR. `schema/003` pins it.
 */

import { canonicalString, compareCodePoints } from './canonical.js'
import { EngineError } from './errors.js'
import { copyMarker } from './ownership.js'
import {
  CLICKHOUSE_METHODS,
  POSTGRES_METHODS,
  effectiveKey,
  indexMethod,
  partitionExpression,
} from './physical.js'
import type { PhysicalLayout } from './placement.js'

/** Every dialect this library renders DDL for, sorted. */
export const DIALECTS = ['clickhouse', 'elasticsearch', 'orderbook', 'postgres'] as const

export type Dialect = (typeof DIALECTS)[number]

/**
 * Dialects whose physical schema the engine imposes rather than accepting from us.
 *
 * A named set rather than a test on the dialect string, so the places that have to behave
 * differently agree by construction instead of each checking for one name.
 */
export const FIXED_SCHEMA: ReadonlySet<string> = new Set(['orderbook'])

/** @internal PostgreSQL counts bytes before escaping double quotes. */
export const POSTGRES_IDENTIFIER_ERROR = 'PostgreSQL identifier exceeds 63 UTF-8 bytes'
const utf8 = new TextEncoder()
function tooLong(name: string): boolean {
  // At most three UTF-8 bytes per UTF-16 code unit. Skip allocation for short names.
  return name.length > 21 && utf8.encode(name).length > 63
}

/** @internal Check even sessions that never provision tables. */
export function postgresLayoutTooLong(
  layout: PhysicalLayout, implicit: Readonly<Record<string, Readonly<Record<string, string>>>>,
): boolean {
  return Object.values(layout.tables).some(tooLong) ||
    Object.values(layout.columns).some((fields) => Object.keys(fields).some(tooLong)) ||
    layout.indexes.some((idx) => tooLong(String(idx['name'])) ||
      (idx['columns'] as readonly string[]).some(tooLong)) ||
    Object.values(implicit).some((fields) => Object.keys(fields).some(tooLong))
}

function quoteAnsi(identifier: string): string {
  if (tooLong(identifier)) throw new EngineError(POSTGRES_IDENTIFIER_ERROR)
  return '"' + identifier.replaceAll('"', '""') + '"'
}

/**
 * Backticks, with a backslash escape for the backtick **and for the backslash**.
 *
 * ClickHouse accepts double quotes too. Backticks are the idiomatic form and, more usefully, they
 * make a generated statement obviously ClickHouse when it turns up in a log next to a PostgreSQL
 * one.
 *
 * PostgreSQL is the other way round: a backslash is literal inside `"..."` and doubling the quote
 * is the whole rule, and backslash-escaping the quote there is a syntax error. Measured. So the
 * two dialects genuinely differ and there is no escaper to share, which is why `QUOTE` has two.
 */
function quoteBacktick(identifier: string): string {
  // One pass, escaping the backtick **and** the backslash. Doubling the backtick alone left the
  // backslash as an escape introducer, so a field called `a\nb` reached the server as a column
  // called `a`, a newline and `b` - a different name, accepted in silence. Measured against a real
  // server by reading the name back out of `system.columns`. Two `replaceAll` calls would have to
  // be sequenced correctly; one pass cannot be sequenced wrongly. See the reference's docstring.
  let out = '`'
  for (const character of identifier) {
    if (character === '\\' || character === '`') out += '\\'
    out += character
  }
  return out + '`'
}

/**
 * Quoting per dialect. The adapters bind their own from here instead of keeping a copy: two
 * implementations of an escaping rule is how one of them ends up missing the doubling.
 *
 * A fixed-schema engine has no entry, and the absence is deliberate rather than an omission: it
 * emits no DDL, and its query language takes the symbol and the exchange as string *literals*
 * rather than identifiers. A no-op function entered here for symmetry would look usable and
 * silently escape nothing the day somebody reached for it.
 */
export const QUOTE: Readonly<Record<string, (identifier: string) => string>> = {
  clickhouse: quoteBacktick,
  postgres: quoteAnsi,
}

export interface SchemaOptions {
  readonly keys: Readonly<Record<string, readonly string[]>>
  readonly dialect: string
}

function sorted(values: Iterable<string>): string[] {
  return [...values].sort(compareCodePoints)
}

/** `[entity, table]` in code point order of the entity name. See the module docstring. */
function tablesInOrder(layout: PhysicalLayout): (readonly [string, string])[] {
  return Object.entries(layout.tables).sort(([a], [b]) => compareCodePoints(a, b))
}

function columnsAndKey(
  layout: PhysicalLayout,
  entity: string,
  keys: Readonly<Record<string, readonly string[]>>,
): { columns: string[]; key: readonly string[] } {
  const cols = layout.columns[entity] ?? {}
  const columns = sorted(Object.keys(cols))
  if (columns.length === 0) throw new EngineError(`the layout gives no columns for '${entity}'`)
  const key = keys[entity] ?? []
  if (key.length === 0) {
    throw new EngineError(`no key for '${entity}'; a table without one cannot be addressed`)
  }
  return { columns, key }
}

function typeOf(layout: PhysicalLayout, entity: string, column: string): string {
  const declared = (layout.columns[entity] ?? {})[column]
  // Unreachable through `columnsAndKey`, which reads the same object. Present because the
  // alternative under `noUncheckedIndexedAccess` is a non-null assertion, and an assertion is a
  // claim with no message on the day it is wrong.
  if (declared === undefined) {
    throw new EngineError(`the layout gives no type for ${entity}.${column}`)
  }
  return declared
}

/**
 * The collation of every PostgreSQL text column and index column this library creates.
 *
 * The library's reads compare and order text by code point (§7a) - what ClickHouse does with bytes -
 * and say so on every text column they touch: `(col COLLATE "C")`. PostgreSQL uses an index only for
 * an expression of the index's own collation, and matches collations by identity, so a column created
 * with the default collation - even in a database whose default is `C` - had a primary key and
 * indexes no scan, count or summary of this library could use. Measured on 2 October 2026: a B-tree
 * an agent decided and the operator built served none of the reads it was decided for.
 */
export const POSTGRES_TEXT_COLLATION = 'COLLATE "C"'

/** The PostgreSQL type a neutral `string` maps to: the one type that takes the collation. */
const POSTGRES_TEXT = 'text'

/** Words a column type may be spelled with, compared in lowercase (format contract §7a). */
export const POSTGRES_TYPE_WORDS: ReadonlySet<string> = new Set([
  'bigint', 'bool', 'boolean', 'bytea', 'char', 'character', 'date', 'decimal', 'double',
  'float4', 'float8', 'int', 'int2', 'int4', 'int8', 'integer', 'interval', 'json', 'jsonb',
  'numeric', 'precision', 'real', 'smallint', 'text', 'time', 'timestamp', 'timestamptz',
  'timetz', 'uuid', 'varchar', 'varying', 'with', 'without', 'zone',
])

/** Words a column type may be spelled with, compared as they are spelled (format contract §7a). */
export const CLICKHOUSE_TYPE_WORDS: ReadonlySet<string> = new Set([
  'Array', 'Bool', 'Date', 'Date32', 'DateTime', 'DateTime64', 'Decimal', 'Decimal128',
  'Decimal256', 'Decimal32', 'Decimal64', 'FixedString', 'Float32', 'Float64', 'IPv4', 'IPv6',
  'Int128', 'Int16', 'Int256', 'Int32', 'Int64', 'Int8', 'LowCardinality', 'Nullable',
  'String', 'UInt128', 'UInt16', 'UInt256', 'UInt32', 'UInt64', 'UInt8', 'UUID',
])

const TYPE_TOKEN = /[A-Za-z][A-Za-z0-9]*|[0-9]+|'[A-Za-z0-9_/+-]*'|[(), ]/g
const WORD = /^[A-Za-z]/

/**
 * Why `kind` is not a column type this library renders, or `null`.
 *
 * A type is the one part of a statement the renderer does not quote: it writes the layout's
 * spelling as it is, and does not read which dialect it is in (§7a, `schema/002`). So it is read
 * first by a grammar every library shares - words of the two vocabularies above, ASCII digits,
 * spaces, zones in single quotes, parentheses at most four deep and commas only inside them - and
 * anything else is refused. Until 20 November 2026 a layout naming
 * `uuid, "x" int); DROP TABLE "victim"; --` rendered that statement whole.
 */
export function columnTypeRefusal(kind: string): string | null {
  const tokens = kind.match(TYPE_TOKEN) ?? []
  let valid = tokens.length > 0 && tokens.join('') === kind && kind.length <= 128
  valid = valid && WORD.test(tokens[0] ?? '')
  let depth = 0
  for (const token of tokens) {
    if (WORD.test(token)) {
      valid = valid && (POSTGRES_TYPE_WORDS.has(token.toLowerCase()) || CLICKHOUSE_TYPE_WORDS.has(token))
    } else if (token === '(') {
      depth += 1
      valid = valid && depth <= 4
    } else if (token === ')') {
      depth -= 1
      valid = valid && depth >= 0
    } else if (token === ',') {
      valid = valid && depth > 0
    }
  }
  if (valid && depth === 0) return null
  return (
    `'${kind}' is not a column type this library renders: a type is spelled with the words of ` +
    'its vocabulary, digits, spaces, zones in single quotes, parentheses and, inside them, commas'
  )
}

function renderedType(column: string, kind: string): string {
  const refusal = columnTypeRefusal(kind)
  if (refusal !== null) throw new EngineError(`column '${column}': ${refusal}`)
  return kind
}

function postgresColumn(column: string, type: string): string {
  const kind = renderedType(column, type)
  return `${quoteAnsi(column)} ${kind}${kind === POSTGRES_TEXT ? ' ' + POSTGRES_TEXT_COLLATION : ''}`
}

/** Indexes in code point order of their name (§7a), whatever order the document gave. */
function sortedIndexes(layout: PhysicalLayout): Readonly<Record<string, unknown>>[] {
  return [...layout.indexes].sort((a, b) => compareCodePoints(String(a['name']), String(b['name'])))
}

function postgresStatements(layout: PhysicalLayout, options: SchemaOptions): string[] {
  if (postgresLayoutTooLong(layout, {})) throw new EngineError(POSTGRES_IDENTIFIER_ERROR)
  const partitioned = sorted(Object.keys(layout.partitionBy))
  if (partitioned.length > 0) {
    throw new EngineError(
      `the layout partitions ${JSON.stringify(partitioned)} and PostgreSQL partitioning is not ` +
        'rendered by this library: every partition would have to exist before a row arrived, ' +
        'which is a lifecycle this product does not manage. An unpartitioned table under a map ' +
        'that says otherwise would be a silent drop, so this refuses.',
    )
  }
  const statements: string[] = []
  for (const [entity, table] of tablesInOrder(layout)) {
    const { columns, key } = columnsAndKey(layout, entity, options.keys)
    const ordered = effectiveKey(`table '${table}'`, entity, key, layout.keyOrder ?? {}, EngineError)
    const defs = columns.map((c) => postgresColumn(c, typeOf(layout, entity, c))).join(', ')
    const pk = ordered.map(quoteAnsi).join(', ')
    statements.push(
      `CREATE TABLE IF NOT EXISTS ${quoteAnsi(table)} (${defs}, PRIMARY KEY (${pk}))`,
    )
  }

  for (const index of sortedIndexes(layout)) {
    const entity = String(index['entity'])
    const table = layout.tables[entity]
    if (table === undefined) continue
    const name = String(index['name'])
    const method = indexMethod(index)
    if (!(POSTGRES_METHODS as readonly string[]).includes(method)) {
      throw new EngineError(
        `index '${name}' is a ${method} index, which is a ClickHouse data-skipping index; ` +
          `PostgreSQL has ${JSON.stringify(POSTGRES_METHODS)}. This map was designed for another ` +
          'dialect.',
      )
    }
    const declared = index['columns']
    if (!Array.isArray(declared) || declared.length === 0) {
      throw new EngineError(
        `the index '${name}' on '${entity}' names no columns. An index over nothing is not a ` +
          `narrower index, it is a statement that will not parse.`,
      )
    }
    // A text column carries the reads' collation, as a new table's own text columns do: on a table an
    // earlier library created, with the default collation, that is what makes the index usable.
    const types = layout.columns[entity] ?? {}
    const cols = declared
      .map((c) => quoteAnsi(String(c)) + (types[String(c)] === POSTGRES_TEXT ? ' ' + POSTGRES_TEXT_COLLATION : ''))
      .join(', ')
    // A B-tree has no USING clause, as no index did before map contract 5 named a method.
    const using = method === 'btree' ? '' : `USING ${method} `
    statements.push(
      `CREATE INDEX IF NOT EXISTS ${quoteAnsi(name)} ON ${quoteAnsi(table)} ${using}(${cols})`,
    )
  }
  return statements
}

function skipIndexType(index: Readonly<Record<string, unknown>>): string {
  const method = indexMethod(index)
  return method === 'set' ? `set(${String(index['max_rows'])})` : method
}

function clickhouseStatements(layout: PhysicalLayout, options: SchemaOptions): string[] {
  const legacy = layout.indexes.filter(
    (index) => !(CLICKHOUSE_METHODS as readonly string[]).includes(indexMethod(index)),
  )
  if (legacy.length > 0) {
    throw new EngineError(
      `the layout carries ${legacy.length} index definitions and this engine has no ` +
        `B-tree to put them in. A ClickHouse index is a data-skipping index with a type and a ` +
        `granularity, so this map was built for another dialect.`,
    )
  }
  const statements: string[] = []
  for (const [entity, table] of tablesInOrder(layout)) {
    const { columns, key } = columnsAndKey(layout, entity, options.keys)
    const missing = key.filter((column) => !columns.includes(column))
    if (missing.length > 0) {
      throw new EngineError(
        `the key of '${entity}' names columns the layout does not have: ` +
          `[${missing.map((m) => `'${m}'`).join(', ')}]. In ClickHouse the key becomes ORDER BY, ` +
          `so this would produce a table that cannot be created rather than one with a missing ` +
          `constraint.`,
      )
    }
    const where = `table '${table}'`
    // ORDER BY is the key, in declared order unless the layout gives a physical order. That order
    // is positional and carries meaning: it decides which prefixes of the key can prune granules,
    // so sorting it would change the table's performance behind an identical map.
    const ordered = effectiveKey(where, entity, key, layout.keyOrder ?? {}, EngineError)
    const spec = Object.hasOwn(layout.partitionBy, entity) ? layout.partitionBy[entity] : undefined
    const partition = partitionExpression(where, entity, key, spec, EngineError)
    const parts = columns.map((c) => `${quoteBacktick(c)} ${renderedType(c, typeOf(layout, entity, c))}`)
    // Indexes inline: `CREATE TABLE IF NOT EXISTS` never adds one to an existing table, and a
    // separate ALTER would be a mutation over every existing part.
    for (const index of sortedIndexes(layout)) {
      if (String(index['entity']) !== entity) continue
      const indexed = index['columns']
      if (!Array.isArray(indexed) || indexed.length !== 1) {
        throw new EngineError(
          `the data-skipping index '${String(index['name'])}' must summarise exactly one column`,
        )
      }
      parts.push(
        `INDEX ${quoteBacktick(String(index['name']))} ${quoteBacktick(String(indexed[0]))} ` +
          `TYPE ${skipIndexType(index)} GRANULARITY ${String(index['granularity'])}`,
      )
    }
    const partitionClause =
      partition === null ? '' : `PARTITION BY ${partition[0]}(${quoteBacktick(partition[1])}) `
    const order = ordered.map(quoteBacktick).join(', ')
    statements.push(
      `CREATE TABLE IF NOT EXISTS ${quoteBacktick(table)} (${parts.join(', ')}) ` +
        `ENGINE = ReplacingMergeTree ${partitionClause}ORDER BY (${order})`,
    )
  }
  return statements
}

/**
 * No DDL, because this engine's schema is not ours to create.
 *
 * An empty list rather than a throw, and the difference matters. "Run nothing" is the *correct*
 * action for a caller preparing a fixed-schema engine: the storage exists the moment the engine
 * opens its data directory. Throwing would push the branch out to every caller. What the empty
 * list loses is the *explanation*, and {@link schemaIsFixed} supplies that to anybody printing
 * one - "here is the schema we chose for you: (nothing)" needs a sentence after it.
 */
function noStatements(layout: PhysicalLayout): string[] {
  if (
    Object.keys(layout.keyOrder ?? {}).length > 0 ||
    Object.keys(layout.partitionBy).length > 0 ||
    layout.indexes.length > 0
  ) {
    throw new EngineError(
      "this engine's schema is fixed in its own source, so a physical design - key order, " +
        'partition or indexes - cannot be applied to it. A map that declared one and got the ' +
        'fixed table anyway would be a storage decision silently dropped.',
    )
  }
  return []
}

/**
 * Where a document keeps the search tokens of each text field (format contract 7l, 7m).
 *
 * One keyword array per `keyword` field, computed by the library at write: the tokens of the text,
 * distinct, in code point order. The engine's analyzer is not used - it does not normalise to NFC,
 * so a decomposed accent would be cut in two and the row would never be a candidate for the word.
 */
export const TOKENS_FIELD = '__sde_tokens'

/** Bytes in an Elasticsearch index name, which is the table name a layout gives an entity. */
export const INDEX_NAME_LIMIT = 255

const ELASTICSEARCH_TYPES: ReadonlySet<string> = new Set([
  'boolean', 'integer', 'long', 'float', 'double', 'keyword', 'keyword/uuid', 'date',
  'long/timestamp', 'long/timestamptz',
])
const ELASTICSEARCH_DECIMAL = /^long\/decimal\(([1-9]|1[0-8]),([0-9]|1[0-8])\)$/

/** Why `name` cannot be an Elasticsearch index name, or `null` when it can. */
export function indexNameRefusal(name: string): string | null {
  if (name === '' || name === '.' || name === '..') {
    return "an index needs a name other than '.' and '..'"
  }
  if (name !== name.toLowerCase()) return 'an index name is lowercase'
  if ('-_+'.includes(name[0] as string)) return "an index name cannot start with '-', '_' or '+'"
  const bad = [...new Set([...name].filter((char) => '\\/*?"<>|,# :'.includes(char)))].sort(
    compareCodePoints,
  )
  if (bad.length > 0) return `an index name cannot contain ${JSON.stringify(bad)}`
  if (new TextEncoder().encode(name).length > INDEX_NAME_LIMIT) {
    return `an index name is at most ${INDEX_NAME_LIMIT} bytes`
  }
  return null
}

/** The mapping of one column: its native type, and the neutral type when that is needed to read it. */
export function elasticsearchProperty(kind: string): Record<string, unknown> {
  const decimal = ELASTICSEARCH_DECIMAL.exec(kind)
  if (
    !ELASTICSEARCH_TYPES.has(kind) &&
    (decimal === null || Number(decimal[2]) > Number(decimal[1]))
  ) {
    throw new EngineError(
      `'${kind}' is not a column type this library maps in Elasticsearch: it maps ` +
        `${JSON.stringify([...ELASTICSEARCH_TYPES].sort(compareCodePoints))} and ` +
        'long/decimal(p,s) up to eighteen digits',
    )
  }
  const slash = kind.indexOf('/')
  const native = slash < 0 ? kind : kind.slice(0, slash)
  const field: Record<string, unknown> = { type: native }
  // Only `yyyy-MM-dd`: the default format would also take an instant.
  if (native === 'date') field['format'] = 'strict_date'
  if (slash >= 0) field['meta'] = { sde_type: kind.slice(slash + 1) }
  return field
}

/** The index mapping of one entity: strict, every column typed, the key and the token fields. */
export function elasticsearchMapping(
  layout: PhysicalLayout,
  entity: string,
  keys: Readonly<Record<string, readonly string[]>>,
): Record<string, unknown> {
  const { columns, key } = columnsAndKey(layout, entity, keys)
  const absent = key.filter((column) => !columns.includes(column))
  if (absent.length > 0) {
    throw new EngineError(
      `the key of '${entity}' names columns the layout does not have: ` +
        `${JSON.stringify(absent)}. A document's _id is derived from its key, so it could not ` +
        'be addressed.',
    )
  }
  const floating = key.filter((column) => ['float', 'double'].includes(typeOf(layout, entity, column)))
  if (floating.length > 0) {
    throw new EngineError(
      `the key of '${entity}' has a floating-point field ${JSON.stringify(floating)}: a ` +
        "document's _id is derived from its key's exact bytes (contract 7m), and a float has " +
        'none to agree on',
    )
  }
  const properties: Record<string, unknown> = {}
  const tokens: Record<string, unknown> = {}
  for (const column of columns) {
    if (column === '' || column.startsWith('__sde_') || column.includes('.')) {
      throw new EngineError(
        `'${column}' cannot be a field of an Elasticsearch document: a dot names an object ` +
          "path, and names starting with __sde_ are the library's own",
      )
    }
    const kind = typeOf(layout, entity, column)
    properties[column] = elasticsearchProperty(kind)
    if (kind === 'keyword') tokens[column] = { type: 'keyword' }
  }
  if (Object.keys(tokens).length > 0) properties[TOKENS_FIELD] = { properties: tokens }
  return {
    _meta: { sde: { entity, key: [...key] } },
    dynamic: 'strict',
    properties,
  }
}

/**
 * One index per entity, as the canonical JSON of what creates it: `{"index": name, "mappings":
 * {...}}`, which an adapter sends as `PUT /name`. Canonical, so that two libraries render the same
 * bytes and the `schema/` vectors pin them as they pin DDL.
 */
function elasticsearchStatements(layout: PhysicalLayout, options: SchemaOptions): string[] {
  if (
    Object.keys(layout.keyOrder ?? {}).length > 0 ||
    Object.keys(layout.partitionBy).length > 0 ||
    layout.indexes.length > 0
  ) {
    throw new EngineError(
      'Elasticsearch takes no physical design from a map - key order, partition or indexes - ' +
        'because every field it maps is indexed and a document has no key order.',
    )
  }
  return tablesInOrder(layout).map(([entity, index]) => {
    const refusal = indexNameRefusal(index)
    if (refusal !== null) {
      throw new EngineError(`'${index}' cannot be an Elasticsearch index: ${refusal}`)
    }
    return canonicalString({ index, mappings: elasticsearchMapping(layout, entity, options.keys) })
  })
}

const BY_DIALECT: Readonly<Record<string, (l: PhysicalLayout, o: SchemaOptions) => string[]>> = {
  clickhouse: clickhouseStatements,
  elasticsearch: elasticsearchStatements,
  orderbook: noStatements,
  postgres: postgresStatements,
}

/**
 * Whether this engine imposes its own schema, so an empty statement list means "nothing to do".
 *
 * The one public way to tell that apart from "no tables in this layout". A caller that never asks
 * still behaves correctly - creating nothing is right - but a caller *reporting* what the client
 * must do has a different sentence to write.
 */
export function schemaIsFixed(dialect: string): boolean {
  if (!(dialect in BY_DIALECT)) {
    throw new EngineError(
      `unknown dialect '${dialect}'; this library renders [${DIALECTS.join(', ')}]. Answering ` +
        `false would say 'that engine takes DDL from us' about an engine it has never heard of.`,
    )
  }
  return FIXED_SCHEMA.has(dialect)
}

/**
 * The statements that would create this layout, in the order they must run.
 *
 * Idempotent by construction - every statement is `IF NOT EXISTS` - because an application
 * restarting must not reapply DDL and two instances starting at once must not race. Anything
 * beyond creation is a migration, which carries a rollback path and a safety classification.
 *
 * An unknown dialect throws. Falling back to ANSI would emit a statement that looks right, runs on
 * the wrong engine, and creates a table with the wrong storage semantics.
 */
export function schemaStatements(
  layout: PhysicalLayout,
  options: SchemaOptions,
): readonly string[] {
  const build = BY_DIALECT[options.dialect]
  if (build === undefined) {
    throw new EngineError(
      `no DDL for dialect '${options.dialect}'; this library renders [${DIALECTS.join(', ')}]. ` +
        `Refusing rather than falling back to ANSI: a statement that looks right on the wrong ` +
        `engine creates a table with the wrong storage semantics.`,
    )
  }
  return build(layout, options)
}

/**
 * What creates a copy's tables with their creator's mark (format contract §7r), table by table in
 * code point order of the entity, as `schemaStatements` orders them: PostgreSQL `CREATE TABLE …` -
 * without `IF NOT EXISTS`, since a table of the name is not taken for a copy - and
 * `COMMENT ON TABLE … IS '<mark>'`, which the adapter runs in one transaction; ClickHouse one
 * `CREATE TABLE … COMMENT '<mark>'`; Elasticsearch the index's document with `_meta.sde.copy`. The
 * mark is `copyMarker`: fixed ASCII, so it is written between quotes as it is.
 */
export function copyStatements(
  layout: PhysicalLayout,
  options: SchemaOptions & { readonly projectId: string; readonly group: string },
): readonly string[] {
  if (FIXED_SCHEMA.has(options.dialect)) {
    throw new EngineError(
      `a copy in ${options.dialect} has no table to create: the engine's schema is fixed (§7a)`,
    )
  }
  const out: string[] = []
  for (const entity of Object.keys(layout.tables).sort(compareCodePoints)) {
    const table = layout.tables[entity]!
    const mark = copyMarker(options.projectId, options.group, table)
    const order = layout.keyOrder ?? {}
    const single: PhysicalLayout = {
      ...layout,
      tables: { [entity]: table },
      columns: Object.hasOwn(layout.columns, entity) ? { [entity]: layout.columns[entity]! } : {},
      partitionBy: Object.hasOwn(layout.partitionBy, entity)
        ? { [entity]: layout.partitionBy[entity]! }
        : {},
      keyOrder: Object.hasOwn(order, entity) ? { [entity]: order[entity]! } : {},
      indexes: layout.indexes.filter(
        (index) => options.dialect === 'clickhouse' && String(index['entity']) === entity,
      ),
    }
    const statement = schemaStatements(single, options).find(
      (s) => options.dialect === 'elasticsearch' || s.startsWith('CREATE TABLE '),
    )!
    if (options.dialect === 'postgres') {
      out.push(statement.replace('CREATE TABLE IF NOT EXISTS ', 'CREATE TABLE '))
      out.push(`COMMENT ON TABLE ${quoteAnsi(table)} IS '${mark}'`)
    } else if (options.dialect === 'clickhouse') {
      out.push(`${statement.replace('CREATE TABLE IF NOT EXISTS ', 'CREATE TABLE ')} COMMENT '${mark}'`)
    } else {
      const document = JSON.parse(statement) as {
        mappings: { _meta: { sde: Record<string, unknown> } }
      }
      document.mappings._meta.sde['copy'] = mark
      out.push(canonicalString(document))
    }
  }
  return out
}

/**
 * What can stand under a table's old name after a group has moved, and what cannot.
 *
 * `notPossible` is the field worth reading, because in this library's engine set it is usually the
 * populated one, and the reasons are structural rather than missing work. A caller who gets an
 * empty list back cannot tell "nothing needed" from "nothing thought about".
 */
export interface CompatibilityViews {
  /** Statements to run on the **target** when reads switch, in order. */
  readonly create: readonly string[]
  /** Statements to run when the source is dropped, so the view goes with what it replaced. */
  readonly drop: readonly string[]
  /** `[entity, why]` for each table that cannot have one, sorted by entity. */
  readonly notPossible: readonly (readonly [string, string])[]
  /** Whether every table of the group got one. False is ordinary - see above. */
  readonly complete: boolean
}

export interface ViewOptions {
  /** Entity name to the table name it had in the engine it left. */
  readonly was: Readonly<Record<string, string>>
  readonly dialect: string
}

/**
 * Views on the target under the table names the group had in the engine it left.
 *
 * **A view cannot cross engines, and that is why this renders on the target.** The old table is in
 * the old engine, and no dialect here has a way to select from another server. So what this offers
 * is for the case where somebody re-points their tool at the new engine and their SQL still says
 * the old table name.
 *
 * Columns are listed rather than `SELECT *`, so the view names exactly what the map names, and
 * they are listed **sorted by name, exactly as `CREATE TABLE` sorts them**, because a view whose
 * columns came out differently would break anything reading them by position, which is most of
 * what a hand-written query does with `SELECT *`. The reference implementation read the order off
 * the layout document instead, on the stated grounds that the document was already sorted - it is
 * not, since a foreign-key column is appended per relation, so any entity with a relation had a
 * view and a table that disagreed. `schema/009` feeds a document whose columns are out of order on
 * purpose, which makes both sorts separately mutable.
 *
 * For ClickHouse the view reads `FINAL`, and that is the substance rather than a detail: the table
 * is a `ReplacingMergeTree`, so a plain read returns rows the declared key should have collapsed
 * until a background merge happens. A query moved verbatim to the target returns numbers that are
 * too big, silently. A view that quietly reproduced that would be worse than no view.
 */
export function compatibilityViews(
  layout: PhysicalLayout,
  options: ViewOptions,
): CompatibilityViews {
  const { was, dialect } = options
  if (!(dialect in BY_DIALECT)) {
    throw new EngineError(
      `no compatibility view for dialect '${dialect}'; this library renders ` +
        `[${DIALECTS.join(', ')}].`,
    )
  }
  const entities = tablesInOrder(layout)
  if (FIXED_SCHEMA.has(dialect)) {
    const notPossible = entities.map(
      ([entity, table]) =>
        [
          entity,
          `${dialect} imposes its own schema and accepts no DDL from this library, so there is ` +
            `nowhere to put a view. Its table is '${table}' and the old name was ` +
            `'${was[entity]}': a query naming the old one has to be edited.`,
        ] as const,
    )
    return { create: [], drop: [], notPossible, complete: notPossible.length === 0 }
  }

  if (dialect === 'elasticsearch') {
    // A group can arrive here by a move, but a query written by hand against a SQL table is not
    // one an index can answer under the old name: there is no view to keep it working.
    const notPossible = entities.map(
      ([entity, table]) =>
        [
          entity,
          'Elasticsearch takes no SQL, so a view of a SQL table has no equivalent here. Its ' +
            `index is '${table}' and the old name was '${was[entity]}': a query naming the old ` +
            'one has to be rewritten.',
        ] as const,
    )
    return { create: [], drop: [], notPossible, complete: notPossible.length === 0 }
  }

  const quote = QUOTE[dialect]
  // Unreachable: `FIXED_SCHEMA` is the only dialect without an entry and it returned above. A
  // narrowing check rather than a non-null assertion, because the assertion is the version that
  // has no message on the day the two tables stop agreeing.
  if (quote === undefined) throw new EngineError(`no quoting rule for dialect '${dialect}'`)
  // Idempotent like every statement `schemaStatements` renders, and the two dialects spell that
  // differently - measured against both servers rather than assumed. PostgreSQL has no
  // `CREATE VIEW IF NOT EXISTS`: it is a syntax error.
  const opening = dialect === 'postgres' ? 'CREATE OR REPLACE VIEW' : 'CREATE VIEW IF NOT EXISTS'
  const final = dialect === 'clickhouse' ? ' FINAL' : ''
  const create: string[] = []
  const drop: string[] = []
  const notPossible: (readonly [string, string])[] = []
  for (const [entity, table] of entities) {
    const old = was[entity]
    if (old === undefined) {
      notPossible.push([
        entity,
        `the source layout gives no table for '${entity}', so there is no old name to stand in for.`,
      ])
      continue
    }
    if (old === table) {
      notPossible.push([
        entity,
        `both engines call this table '${table}', so the name is not what moved - the dialect is.` +
          (dialect === 'clickhouse'
            ? ` A query moved here verbatim must read \`FROM ${quote(table)} FINAL\`: the table ` +
              `is a ReplacingMergeTree, so without it a row written twice under one key is ` +
              `counted twice until a background merge collapses it - measured, two rows against ` +
              `one.`
            : ''),
      ])
      continue
    }
    const cols = sorted(Object.keys(layout.columns[entity] ?? {}))
    if (cols.length === 0) throw new EngineError(`the layout gives no columns for '${entity}'`)
    // Sorted by name, which is what `CREATE TABLE` does. See the docstring: reading this order off
    // the document instead was wrong, and wrong in a way one fixture could not show.
    const selected = cols.map(quote).join(', ')
    create.push(`${opening} ${quote(old)} AS SELECT ${selected} FROM ${quote(table)}${final}`)
    drop.push(`DROP VIEW IF EXISTS ${quote(old)}`)
  }
  return { create, drop, notPossible, complete: notPossible.length === 0 }
}
