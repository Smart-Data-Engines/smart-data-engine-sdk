/**
 * The placement map: where every group lives, and where every operation goes.
 *
 * The only instruction this library takes from outside, and therefore the one input that refuses
 * rather than degrades. A bad signature, a mismatched model version, an unknown contract version:
 * all of them stop the library from starting, because the map decides where data is written.
 *
 * An unsigned map is valid - that is the no-account mode, and it is a supported way to use this
 * library rather than a gap. What is refused is a map carrying a signature, and therefore claiming to
 * come from us, when there is no key to check the claim against.
 */

import { emit, truncated } from './events.js'
import type { EventSink } from './events.js'
import { createHash, createPublicKey, verify as verifySignature } from 'node:crypto'

import { CanonicalError, canonicalBytes, compareCodePoints } from './canonical.js'
import { MapError } from './errors.js'
import { DRAIN_TABLE, EPOCH_COLUMN } from './generation.js'
import { colocationGroups } from './groups.js'
import type { LogicalModel } from './model.js'
import { CONTRACT, entityOf } from './model.js'
import type { PartitionSpec } from './physical.js'
import {
  PHYSICAL_DESIGN_SINCE,
  checkAgainstModel,
  parseIndexes,
  parseKeyOrder,
  parsePartitionBy,
  physicalNameRefusal,
} from './physical.js'
import { enumerateShapes, shapeId, SOURCE_ONLY_KINDS, WRITE_KINDS } from './shapes.js'

export interface PhysicalLayout {
  readonly tables: Readonly<Record<string, string>>
  readonly columns: Readonly<Record<string, Readonly<Record<string, string>>>>
  readonly indexes: readonly Readonly<Record<string, unknown>>[]
  /** Entity -> `{field, granularity}`, contract 5. See `physical.ts`. */
  readonly partitionBy: Readonly<Record<string, PartitionSpec>>
  /**
   * Entity -> its key columns in physical order, contract 5. Absent: the declared order.
   *
   * Optional in the type because a layout written by hand before contract 5 has no reason to carry
   * it, and absent means exactly what every earlier map meant.
   */
  readonly keyOrder?: Readonly<Record<string, readonly string[]>>
}

export interface Materialization {
  readonly id: string
  readonly engine: string
  readonly layout: PhysicalLayout
  readonly lagBudgetMs: number | null
}

export interface GroupPlacement {
  readonly group: string
  readonly source: Materialization
  readonly derived: readonly Materialization[]
  /**
   * Derived copies that writes are **also** sent to, additionally and never authoritatively.
   *
   * This is how a migration reaches a library, and the reason no phase name appears anywhere in a
   * map. A library does not need to know what `DUAL_WRITE` means; it needs to know where writes go
   * and where reads go, and both were already things a map says. The phase in the document as well
   * would be a second representation of a fact the fan-out and the routing table already carry.
   *
   * This runtime has no engine adapters, so it never performs the fan-out - and it parses and
   * refuses exactly as the reference implementation does, because a fan-out target read differently
   * in two languages is a row written to one copy and not the other.
   */
  readonly alsoWrite: readonly Materialization[]
  readonly writeEpoch?: number | undefined
}

export interface PlacementMap {
  readonly contract: number
  readonly modelVersion: string
  readonly mapVersion: number
  readonly groups: Readonly<Record<string, GroupPlacement>>
  readonly routing: Readonly<Record<string, string>>
  readonly signed: boolean
  /**
   * Which of the caller's public keys verified this map, by the caller's own name for it.
   *
   * `null` for an unsigned map and also for one verified against a bare key, where there was no
   * name to report; `signed` tells those apart.
   *
   * Public because a rotation needs it. Adding a key is safe and reversible; **removing** one is
   * the irreversible half, and a client cannot know when the old key is safe to drop without
   * seeing which key the maps they are actually receiving were signed with.
   */
  readonly projectId?: string | undefined
  readonly fingerprint?: string | undefined
  readonly verifiedWith: string | null
}

export interface LoadOptions {
  readonly model?: LogicalModel
  /**
   * Raw public key - 32 bytes of Ed25519 or a 65-byte uncompressed P-256 point (ES256) - or several
   * of them under the caller's own names.
   *
   * The mapping form is what makes a rotation possible without breaking the client: while both
   * keys are configured, maps signed with either are accepted. What a runbook needs is not a key
   * but something to *remove*, and "remove k1" is only an instruction if k1 is what the client
   * wrote in their configuration.
   */
  readonly publicKey?: Uint8Array | Readonly<Record<string, Uint8Array>>
  readonly requireSignature?: boolean
  /** Where `sde.map.loaded` and `sde.map.rejected` go; without it this says nothing (`events.ts`). */
  readonly events?: EventSink
}

export const MAP_CONTRACT = 6
/**
 * The placement map's format version, which is not the IR's - see `CONTRACT`.
 *
 * Six since 2 October 2026, for a group that carries **no write generation** (`UNFENCED_SINCE`): a
 * group whose engine cannot fence writes - our own orderbook engine - in a map whose other groups
 * are generation-bearing. Contracts 4 and 5 require `write_epoch` in every group, so a contract-5
 * library refuses such a document whole, which is the right answer: it would refuse to open a
 * session on it anyway, since its engine has no fences to check.
 *
 * Five since 23 September 2026, for the physical design vocabulary (`physical.ts`): the order of a
 * key, a time partition, and index methods. An earlier library would ignore `"method": "brin"` and
 * build a B-tree from the same document, which is a loosening and therefore a bump. A contract-5
 * library reads contracts 1 to 4 with their meaning unchanged, and refuses the new keys in them.
 *
 * Two because the map gained `also_write`, which a contract-1 library would ignore while a
 * contract-2 one honours it: the same document, two different sets of engines written to, and the
 * difference decided by which version happens to be installed. A loosening bumps the number.
 */

export const UNFENCED_SINCE = 6
/**
 * The contract from which a group's `write_epoch` may be **absent**, and what absence means.
 *
 * Absent: this group's writes carry no generation, because its engine cannot fence them. Not
 * `null`, which is refused like any other value that is not a positive safe integer. Two rules come
 * with it, one here and one in the session:
 *
 * - **The group has only a source.** A maintained copy and a fan-out exist only through a
 *   migration, and a migration needs the generations this group does not carry, so `derived` and
 *   `also_write` in such a group are refused at load.
 * - **Its engine has no fences, and a generation-bearing group's engine has them.** A map names
 *   engines by name and carries no dialect, so this is answerable only where the adapters are, and
 *   `validateGenerations` refuses both mismatches when a session opens.
 */

export const ALSO_WRITE_SINCE = 2
/**
 * The contract that introduced `also_write`.
 *
 * A document declaring an earlier contract and carrying the key is refused. That is a *tightening*
 * - no bump - and it exists because of who makes the mistake: a producer that grew the key and
 * forgot to raise the number, which is what happened on the control-plane side of the very change
 * that added it.
 */

export const MAP_CONTRACT_FLOOR = 1
/**
 * The oldest map format this library still reads.
 *
 * Backwards compatible, forwards strict, and the asymmetry is knowledge rather than kindness: every
 * contract-1 document is a valid contract-2 one with a key absent, which reads as "no dual write"
 * and is a complete meaning. What came after this library cannot be known, so a higher number is
 * refused rather than interpreted.
 */

export const WATERMARK_TABLE = 'sde_map_state'
/**
 * The table the Python library keeps its map bookkeeping in: the highest map version applied
 * against an engine, which is what stops an older signed map being loaded over a newer one.
 *
 * This runtime has no engine adapters, so it never writes that table - and it refuses a layout
 * naming it anyway. The rule is a *parsing* rule, and a parsing rule that holds in one language
 * and not the other is exactly the divergence the conformance suite exists to catch: one map, two
 * libraries, accepted here and refused there. Nothing in this file could have discovered that on
 * its own.
 */

export const BACKFILL_TABLE = 'sde_backfill_state'
/**
 * The table the Python library keeps its backfill progress in: how many rows of each entity a
 * migration has copied into an engine, which is what lets an interrupted backfill resume.
 *
 * The second reserved name, and the reason the refusal below is written over a table of them
 * rather than over one string.
 */

export const RESERVED_TABLES: ReadonlyArray<readonly [string, string]> = [
  [
    WATERMARK_TABLE,
    'the highest map version applied against an engine, which is what stops an older map from ' +
      'being loaded over a newer one',
  ],
  [
    BACKFILL_TABLE,
    'how many rows of each entity a migration has copied into an engine, which is what lets an ' +
      'interrupted backfill resume instead of starting over',
  ],
]
/**
 * Table names the library owns, and what each one holds - kept in the same order as the Python
 * mapping so that a document colliding with two of them is refused for the same one in both.
 */

const AUTO = Symbol('auto-layout')
type MaybeLayout = PhysicalLayout | typeof AUTO

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function asRecord(value: unknown, where: string): Record<string, unknown> {
  if (!isPlainObject(value)) {
    throw new MapError(`${where}: expected an object`)
  }
  return value
}

/**
 * Whether the reference reads a JSON value as present: `null`, `false`, zero, and an empty string,
 * array or object are not. JavaScript's truthiness differs on `[]` and `{}`, and `?? {}` differs on
 * `false` and `0`, which is how one document meant two things in two libraries more than once.
 */
function pythonTruthy(value: unknown): boolean {
  if (value === undefined || value === null) return false
  if (typeof value === 'boolean') return value
  if (typeof value === 'number') return value !== 0
  if (typeof value === 'string') return value.length > 0
  if (Array.isArray(value)) return value.length > 0
  if (typeof value === 'object') return Object.keys(value).length > 0
  return true
}

/** A value as a refusal shows it. */
function describe(value: unknown): string {
  return value === undefined ? 'undefined' : JSON.stringify(value)
}

/**
 * Entity -> column -> the engine's type name, or nothing.
 *
 * Cast without a look before: a list, a string or a number arrived as "the columns" and failed, if
 * at all, in a renderer. Refused now, in name order, as the reference refuses it.
 */
function readColumns(raw: unknown, where: string): Record<string, Record<string, string>> {
  if (raw === undefined || raw === null) return {}
  if (!isPlainObject(raw)) {
    throw new MapError(
      `${where}: columns maps an entity to an object of column name -> type, not ${describe(raw)}`,
    )
  }
  const out: Record<string, Record<string, string>> = Object.create(null)
  for (const entity of Object.keys(raw).sort(compareCodePoints)) {
    const types = raw[entity]
    if (!isPlainObject(types)) {
      throw new MapError(
        `${where}: columns['${entity}'] must be an object of column name -> type, not ` +
          describe(types),
      )
    }
    for (const column of Object.keys(types).sort(compareCodePoints)) {
      const kind = types[column]
      const refusal = physicalNameRefusal(column)
      if (refusal !== null) throw new MapError(`${where}: columns['${entity}']: ${refusal}`)
      if (typeof kind !== 'string' || kind.length === 0) {
        throw new MapError(
          `${where}: columns['${entity}']['${column}'] must be a type name, not ${describe(kind)}`,
        )
      }
    }
    out[entity] = { ...(types as Record<string, string>) }
  }
  return out
}

function readLayout(raw: unknown, where: string, contract: number): MaybeLayout {
  if (!isPlainObject(raw)) throw new MapError(`${where}: layout must be an object`)
  const body = raw
  if (body['auto'] === true) {
    if (Object.keys(body).length !== 1) {
      throw new MapError(
        `${where}: a layout is either auto or explicit, not both. Two sources of truth for a schema ` +
          'is how a column ends up existing in one place and not the other.',
      )
    }
    return AUTO
  }
  const tables = body['tables']
  if (!isPlainObject(tables) || Object.keys(tables).length === 0) {
    throw new MapError(
      `${where}: layout needs a non-empty 'tables' mapping entity to table name, or {"auto": true} ` +
        'to have one derived from the model',
    )
  }
  // Names, in name order (format contract §8a). Compared as they came, a number was a table name
  // in the reference (`str(table)`) and not here - found by the C++ library.
  for (const entity of Object.keys(tables).sort(compareCodePoints)) {
    const table = tables[entity]
    if (typeof table !== 'string' || table.length === 0) {
      throw new MapError(`${where}: tables['${entity}'] must be a table name, not ${describe(table)}`)
    }
    const refusal = physicalNameRefusal(table)
    if (refusal !== null) throw new MapError(`${where}: tables['${entity}']: ${refusal}`)
  }
  for (const [name, holds] of RESERVED_TABLES) {
    const reserved = Object.entries(tables as Record<string, string>)
      .filter(([, table]) => table === name)
      .map(([entity]) => entity)
      .sort()
    if (reserved.length > 0) {
      throw new MapError(
        `${where}: ${JSON.stringify(reserved)} would be stored in a table called ` +
          `'${name}', which this library keeps its own bookkeeping in - ${holds}. A client table ` +
          'under that name would be read as bookkeeping and written to as bookkeeping. Rename ' +
          'the table; the name is yours to choose everywhere else.',
      )
    }
  }
  const columns = readColumns(body['columns'], where) as PhysicalLayout['columns']
  let keyOrder: Record<string, readonly string[]> = {}
  let partitionBy: Record<string, PartitionSpec> = {}
  if (contract < PHYSICAL_DESIGN_SINCE) {
    // Before contract 5 `partition_by` had no meaning, and the refusal is the whole point: the key
    // was parsed, emitted by the control plane when non-empty, and no renderer ever applied it. A
    // contract-4 document may not start meaning something by it now (`errors/037`).
    if (pythonTruthy(body['partition_by'])) {
      throw new MapError(
        `${where}: this layout declares partition_by in a document declaring map contract ` +
          `${contract}, where no library renders it - the table would be created unpartitioned ` +
          `and nothing would say so. Partitioning is map contract ${PHYSICAL_DESIGN_SINCE}; ` +
          'remove the key or raise the contract.',
      )
    }
    if ('key_order' in body) {
      throw new MapError(
        `${where}: key_order is map contract ${PHYSICAL_DESIGN_SINCE} and this document declares ` +
          `${contract}. A library of that contract would ignore it and order the key as declared, ` +
          'so one document would build two different tables.',
      )
    }
  } else {
    const named = tables as Record<string, string>
    // Absent is "no design"; `null` is a key with a value that is not a design, refused as the
    // reference refuses it. `?? {}` would read the two as one - the `or` against `??` divergence
    // this suite has caught before, one key over.
    keyOrder = parseKeyOrder(body['key_order'] === undefined ? {} : body['key_order'], where, named)
    partitionBy = parsePartitionBy(body['partition_by'] === undefined ? {} : body['partition_by'], where, named)
  }

  return {
    tables: tables as Record<string, string>,
    columns,
    indexes: parseIndexes(body['indexes'], where, tables as Record<string, string>, columns, contract),
    partitionBy,
    keyOrder,
  }
}

/**
 * The derived copies writes are additionally sent to. Four refusals, each with its failure.
 *
 * Validated when the map loads rather than at the first write, for the reason the routing table
 * was: a map is handed over once and obeyed for months, so a defect in it should be found when it
 * arrives and not by the request that happens to touch it. During a migration that request is a
 * write, and the failure is a write that goes to one engine when the map says two.
 */
function readAlsoWrite(
  raw: unknown,
  where: string,
  contract: number,
  source: { readonly id: string },
  derived: readonly { readonly id: string }[],
): readonly string[] {
  if (raw === undefined || raw === null) return []
  if (contract < ALSO_WRITE_SINCE) {
    throw new MapError(
      `${where}: this map declares format contract ${contract} and uses 'also_write', which ` +
        `contract ${ALSO_WRITE_SINCE} introduced. Refused rather than honoured, and the reason is ` +
        'who makes this mistake: a producer that grew the key and forgot to raise the number. ' +
        'Honouring it would mean a contract-1 library ignoring the fan-out while a contract-2 one ' +
        'performs it - the same document, two sets of engines written to - which is the whole ' +
        'failure the version exists to prevent.',
    )
  }
  if (!Array.isArray(raw) || raw.length === 0) {
    throw new MapError(
      `${where}: 'also_write' is a non-empty list of materialisation ids, or absent. Absent means ` +
        'writes go to the source alone; an empty list would be a claim that fan-out was ' +
        'considered and none chosen, which is a stronger thing to say and not what the planner ' +
        'means when it omits the key.',
    )
  }
  const byId = new Map(derived.map((m) => [m.id, m]))
  const out: string[] = []
  const seen = new Set<string>()
  for (const entry of raw) {
    if (typeof entry !== 'string') {
      throw new MapError(
        `${where}: 'also_write' holds materialisation ids, not ${JSON.stringify(entry)}`,
      )
    }
    if (entry === source.id) {
      throw new MapError(
        `${where}: 'also_write' names the source '${entry}'. The source is where writes already ` +
          'land - listing it would either write the row twice or read as though the source were ' +
          'somehow optional, and both are worse than the refusal.',
      )
    }
    if (seen.has(entry)) {
      throw new MapError(
        `${where}: 'also_write' names '${entry}' twice. Two identical fan-out targets is either a ` +
          'duplicated row or a document nobody meant to write.',
      )
    }
    const found = byId.get(entry)
    if (found === undefined) {
      throw new MapError(
        `${where}: 'also_write' names '${entry}', which is not a derived materialisation of this ` +
          `group. It has ${JSON.stringify([...byId.keys()].sort(compareCodePoints))}. A fan-out target that does ` +
          'not exist is a write with nowhere to go, and during a migration that is a row the copy ' +
          'never receives.',
      )
    }
    seen.add(entry)
    out.push(found.id)
  }
  return out
}

function readMaterialization(
  raw: unknown,
  where: string,
  isSource: boolean,
  contract: number,
): { readonly mat: Omit<Materialization, 'layout'>; readonly layout: MaybeLayout } {
  const body = asRecord(raw, where)
  for (const required of ['id', 'engine', 'layout']) {
    if (!(required in body)) throw new MapError(`${where}: materialisation is missing '${required}'`)
  }
  const lag = body['lag_budget_ms']
  if (isSource && lag !== undefined && lag !== null) {
    throw new MapError(
      `${where}: the source materialisation cannot have a lag budget. The source is where writes ` +
        'land, so it is by definition not behind anything.',
    )
  }
  if (!isSource && (lag === undefined || lag === null)) {
    throw new MapError(
      `${where}: a derived materialisation needs lag_budget_ms. Without it nobody - not the client, ` +
        'not the monitoring - can tell whether it is healthy or hours behind.',
    )
  }
  // The layout first, then the values, as the reference reads them.
  const layout = readLayout(body['layout'], where, contract)
  // Strings, not `String(...)`: `String(true)` is "true" here and the reference's `str(True)` is
  // "True", so one map named two different copies in two libraries. Found by the C++ library.
  const id = body['id']
  if (typeof id !== 'string') {
    throw new MapError(`${where}: a materialisation id is a string, not ${describe(id)}`)
  }
  const engine = body['engine']
  if (typeof engine !== 'string') {
    throw new MapError(`${where}: an engine is named by a string, not ${describe(engine)}`)
  }
  if (!isSource && (typeof lag !== 'number' || !Number.isInteger(lag) || lag < 0)) {
    throw new MapError(
      `${where}: lag_budget_ms must be a non-negative integer number of milliseconds, not ` +
        describe(lag),
    )
  }
  return {
    mat: { id, engine, lagBudgetMs: isSource ? null : (lag as number) },
    layout,
  }
}

/**
 * Derive the obvious schema for a group.
 *
 * Tier 0 does not create schema, so this only has to produce the same *names* the Python
 * implementation does - which is what a routing decision depends on. Column types are a Tier 2
 * concern and are deliberately left empty rather than guessed at half-right.
 */
function defaultLayout(model: LogicalModel, members: readonly string[]): PhysicalLayout {
  const tables: Record<string, string> = {}
  for (const member of members) {
    entityOf(model, member)
    tables[member] = member
      .normalize('NFC')
      .replace(/(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])/g, '_')
      .toLowerCase()
  }
  return { tables, columns: {}, indexes: [], partitionBy: {}, keyOrder: {} }
}

/**
 * Normalise what the caller supplied into named keys, refusing what cannot be a key.
 *
 * A key of the wrong length is refused here rather than left to fail verification: it is the
 * client's configuration, and a rotation that silently did not take effect - because the new key
 * was pasted a byte short - is the failure this whole mechanism exists to avoid.
 */
function keySet(
  publicKey: Uint8Array | Readonly<Record<string, Uint8Array>>,
): Array<[string, Uint8Array]> {
  let pairs: Array<[string, Uint8Array]>
  if (publicKey instanceof Uint8Array) {
    pairs = [['', publicKey]]
  } else {
    // By code point, as the reference sorts; `<` compares UTF-16 units and differs above U+FFFF.
    pairs = Object.entries(publicKey).sort(([a], [b]) => compareCodePoints(a, b))
    if (pairs.length === 0) {
      throw new MapError(
        'an empty set of public keys was supplied. That is not the no-account mode - a map with ' +
          'no signature is - it is a configuration that can verify nothing. Pass the keys, or ' +
          'load an unsigned map.',
      )
    }
  }
  for (const [name, value] of pairs) {
    const problem = keyProblem(value)
    if (problem !== null) {
      throw new MapError(
        `the public key ${JSON.stringify(name || '(unnamed)')} is ${problem}. Refused here rather ` +
          'than at verification: a key pasted a byte short would look like a map that does not ' +
          'verify, and the two have completely different fixes.',
      )
    }
  }
  return pairs
}

// P-256 (secp256r1): y^2 = x^3 - 3x + b over the field of P256_P (SEC 2, section 2.4.2).
const P256_P = 2n ** 256n - 2n ** 224n + 2n ** 192n + 2n ** 96n - 1n
const P256_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604bn
const P256_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551n

function bigFrom(bytes: Uint8Array): bigint {
  let out = 0n
  for (const byte of bytes) out = (out << 8n) | BigInt(byte)
  return out
}

/** Why `value` is not a key a map is verified with: 32 bytes of Ed25519, or 65 of a P-256 point. */
function keyProblem(value: Uint8Array): string | null {
  if (value.length === 32) return null
  if (value.length !== 65) {
    return `${value.length} bytes and an Ed25519 public key is 32, a P-256 public key (an uncompressed SEC1 point) 65`
  }
  if (value[0] !== 4) {
    const first = value[0]!.toString(16).padStart(2, '0')
    return `65 bytes whose first is 0x${first}: a P-256 key is an uncompressed point, whose first byte is 0x04`
  }
  const x = bigFrom(value.subarray(1, 33))
  const y = bigFrom(value.subarray(33))
  const mod = (n: bigint): bigint => ((n % P256_P) + P256_P) % P256_P
  if (x >= P256_P || y >= P256_P || mod(y * y - (x * x * x - 3n * x + P256_B)) !== 0n) {
    return '65 bytes that are not a point on P-256'
  }
  return null
}

const keyAlg = (value: Uint8Array): 'ed25519' | 'es256' => (value.length === 32 ? 'ed25519' : 'es256')

/** r and s of 32 bytes each, both in [1, n), s at most n/2: the one form of a map's ES256 signature. */
function p1363LowS(value: Uint8Array): boolean {
  if (value.length !== 64) return false
  const r = bigFrom(value.subarray(0, 32))
  const s = bigFrom(value.subarray(32))
  return r > 0n && r < P256_N && s > 0n && s <= P256_N / 2n
}

const P256_SPKI_PREFIX = '3059301306072a8648ce3d020106082a8648ce3d030107034200'

const BASE64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'

/**
 * Base64 as the reference decodes a signature: Python 3.12's `b64decode(value, validate=True)`.
 *
 * `Buffer.from(value, 'base64')` decodes anything, skipping what it does not understand, so a
 * value the reference refuses as not base64 was refused here only later, as a signature that does
 * not verify - the right answer for the wrong reason. Python's rules, exactly: the standard
 * alphabet and nothing else, no padding at the start, inside data or short of a quantum's end, and
 * nothing after a complete pad sequence; but padding after a whole quantum, and bits under the
 * padding that are not zero, are accepted.
 */
function decodeBase64AsPython(text: string): Uint8Array | null {
  const out: number[] = []
  let quantum = 0
  let left = 0
  let pads = 0
  let padding = false
  for (let i = 0; i < text.length; i++) {
    const c = text[i]!
    if (c === '=') {
      padding = true
      if (i === 0) return null
      if (quantum >= 2 && quantum + ++pads >= 4) {
        if (i + 1 < text.length) return null
        return Uint8Array.from(out)
      }
      continue
    }
    const bits = BASE64.indexOf(c)
    if (bits < 0 || padding) return null
    pads = 0
    if (quantum === 0) {
      left = bits
      quantum = 1
    } else if (quantum === 1) {
      out.push(((left << 2) | (bits >> 4)) & 0xff)
      left = bits & 0x0f
      quantum = 2
    } else if (quantum === 2) {
      out.push(((left << 4) | (bits >> 2)) & 0xff)
      left = bits & 0x03
      quantum = 3
    } else {
      out.push(((left << 6) | bits) & 0xff)
      left = 0
      quantum = 0
    }
  }
  return quantum === 0 ? Uint8Array.from(out) : null
}

/**
 * The bytes a placement map's signature covers and its fingerprint hashes: the map without its
 * signature. A payload with no canonical form is a map error, not the encoder's: from contract 4
 * the contract's own sentence (section 7d), and below it, for a signed map, the reason no
 * signature over it can verify.
 */
function mapPayload(rest: Record<string, unknown>, contract: number, signed: boolean): Buffer {
  try {
    return canonicalBytes(rest)
  } catch (error) {
    if (!(error instanceof CanonicalError)) throw error
    if (contract >= 4) throw new MapError('contract 4 requires a canonically encodable placement map')
    if (signed) {
      throw new MapError(
        'this map is signed and its payload has no canonical form, so no signature over it can ' +
          `verify: ${error.message}`,
      )
    }
    throw error
  }
}

/**
 * Verify, and report **which** of the caller's keys did it.
 *
 * **Every key is tried, and `key_id` only decides the order.** The signature block is excluded
 * from the signed payload in its entirety, so `key_id` is not covered by the signature and anybody
 * can edit it. Treating it as authoritative would be trusting an attacker's annotation; making it
 * authenticated would change what the payload is, which recomputes every signature ever issued and
 * is a contract bump in every language at once. As an ordering it costs nothing to be wrong about.
 *
 * The cost of accepting a set is real: **an old key verifies for as long as the client keeps it.**
 * This library has no clock, so it cannot expire one - and that same absence is what makes "you
 * stop paying and nothing breaks" true. Revocation is the client removing a key from their own
 * configuration, which is why the id that verified is reported.
 */
/** Internal shared verifier for signed instruction envelopes; not a package entry point. */
export function verifyMapSignature(
  raw: Record<string, unknown>,
  publicKey: Uint8Array | Readonly<Record<string, Uint8Array>>,
  contract?: number,
): string | null {
  // In the reference's order: the block, its value, the hint, the configured keys, then the payload.
  // The payload came first here, so a map with two defects was refused for a different one.
  const signature = raw['signature']
  const alg = isPlainObject(signature) ? signature['alg'] : undefined
  if (alg !== 'ed25519' && alg !== 'es256') {
    throw new MapError('only ed25519 and es256 signatures are understood')
  }
  const encoded = (signature as Record<string, unknown>)['value']
  const value = typeof encoded === 'string' ? decodeBase64AsPython(encoded) : null
  if (value === null) throw new MapError('the signature is not valid base64')
  if (alg === 'es256' && !p1363LowS(value)) {
    throw new MapError(
      'an es256 signature is r and s, 32 bytes each (IEEE P1363), with both above zero and below ' +
        'the order of P-256 and s in its lower half: one map, one signature',
    )
  }

  const block = signature as Record<string, unknown>
  const claimed = typeof block['key_id'] === 'string' ? block['key_id'] : null
  const supplied = keySet(publicKey)
  // A key of one algorithm never verifies a signature of the other: try the map's alone.
  const keys = supplied.filter(([, key]) => keyAlg(key) === alg)
  if (keys.length === 0) {
    throw new MapError(
      `the map is signed with ${alg} and none of the ${supplied.length} key(s) supplied is an ` +
        `${alg === 'ed25519' ? 'Ed25519' : 'ES256 (P-256)'} key: a signature with no key to check it ` +
        'is refused, as an unverifiable claim',
    )
  }
  const ordered =
    claimed === null
      ? keys
      : [...keys.filter(([name]) => name === claimed), ...keys.filter(([name]) => name !== claimed)]

  // A placement map passes its contract and gets the map's canonical rules; a signed packet
  // envelope (cutover, staging, index build) keeps the encoder's own error.
  const { signature: _omit, ...rest } = raw
  const payload = contract === undefined ? canonicalBytes(rest) : mapPayload(rest, contract, true)

  for (const [name, rawKey] of ordered) {
    // Node wants a KeyObject; a raw key becomes one via a minimal DER wrapper. The alternative is
    // asking callers for PEM, which is a worse interface for a key of 32 or 65 bytes.
    if (alg === 'ed25519') {
      const der = Buffer.concat([Buffer.from('302a300506032b6570032100', 'hex'), Buffer.from(rawKey)])
      const key = createPublicKey({ key: der, format: 'der', type: 'spki' })
      if (verifySignature(null, payload, key, value)) return name === '' ? null : name
    } else {
      const der = Buffer.concat([Buffer.from(P256_SPKI_PREFIX, 'hex'), Buffer.from(rawKey)])
      const key = createPublicKey({ key: der, format: 'der', type: 'spki' })
      if (verifySignature('sha256', payload, { key, dsaEncoding: 'ieee-p1363' }, value)) {
        return name === '' ? null : name
      }
    }
  }

  const tried = ordered.map(([name]) => name || '(unnamed)')
  throw new MapError(
    `the map's signature does not verify against any of the ${ordered.length} key(s) supplied ` +
      `(${JSON.stringify(tried)}); the map says it was signed with ${JSON.stringify(claimed)}. ` +
      'This is refused rather than warned about: the map decides where your data is written. If a ' +
      'rotation is in progress, the key named above is the one to add - and while both are ' +
      'configured, maps signed with either are accepted.',
  )
}

/**
 * Every routing entry must name a materialisation that exists, in the shape's own group.
 *
 * This lived in `materializationById` - that is, at the first read that routed through the broken
 * entry. Deferring it there turns a mistake in a document we hand over into an error inside the
 * client's request path at a moment nobody can predict: only the shapes routing through that entry
 * fail, so a run that never issues those operations is green and the map looks applied.
 *
 * Two levels, because the model is optional. Without one: the target must be an id declared
 * somewhere in this map. With one: it must be declared in the group the shape belongs to - the
 * check that matters, since ids are unique only *within* a group.
 */
function checkRoutingTargets(
  routing: Record<string, unknown>,
  groups: Record<string, GroupPlacement>,
  model: LogicalModel | undefined,
): void {
  const declared: Record<string, Set<string>> = Object.create(null)
  const everywhere = new Set<string>()
  for (const [name, placement] of Object.entries(groups)) {
    const ids = new Set([placement.source, ...placement.derived].map((m) => m.id))
    declared[name] = ids
    for (const id of ids) everywhere.add(id)
  }

  const entries = Object.entries(routing).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))

  for (const [shapeIdent, target] of entries) {
    if (typeof target !== 'string') {
      throw new MapError(
        `the routing entry for shape '${shapeIdent}' is not a materialisation id. Routing maps a ` +
          'shape id to one id, and anything else is a table nobody can look up.',
      )
    }
    if (!everywhere.has(target)) {
      throw new MapError(
        `the routing table sends shape '${shapeIdent}' to materialisation '${target}', and no ` +
          'group in this map declares one with that id. The map is internally inconsistent: ' +
          `declared ids are ${JSON.stringify([...everywhere].sort(compareCodePoints))}.`,
      )
    }
  }

  if (!model) return

  const shapes = new Map(enumerateShapes(model).map((shape) => [shapeId(shape), shape]))
  for (const [shapeIdent, target] of entries) {
    const shape = shapes.get(shapeIdent)
    if (!shape) {
      throw new MapError(
        `the routing table has an entry for shape '${shapeIdent}', and this model does not produce ` +
          'that shape. The model version matched, so the two sides enumerated shapes differently - ' +
          "which is the divergence that puts one library's write in a table another library never " +
          'looks at.',
      )
    }
    if (SOURCE_ONLY_KINDS.has(shape.kind)) {
      throw new MapError(
        `the routing table has an entry for shape '${shapeIdent}', a ${shape.kind} on ` +
          `${shape.entity}. A ${shape.kind} always goes to the group's source, and a library ` +
          'that predates the kind refuses this entry as a shape it does not know - so this one ' +
          'refuses it too, and one stored map means the same thing to both.',
      )
    }
    if (!declared[shape.group]?.has(target as string)) {
      throw new MapError(
        `the routing table sends shape '${shapeIdent}' - which belongs to group '${shape.group}' - ` +
          `to materialisation '${target as string}', which that group does not declare. ` +
          'Materialisation ids are unique only within a group, so this would read ' +
          `${shape.entity} out of a copy that does not hold it.`,
      )
    }
    if (WRITE_KINDS.has(shape.kind) && target !== groups[shape.group]!.source.id) {
      // The control plane refuses to issue this; a hand-written map met nothing until now.
      throw new MapError(
        `the routing table sends shape '${shapeIdent}', a ${shape.kind}, to '${target as string}', ` +
          'which is not the source. Writes go to the source whatever this table says, so an entry ' +
          'like this one is a planner that believes something untrue.',
      )
    }
  }
}

/**
 * From contract 4, a copy's table holds that copy alone. One the map names for anything else too -
 * one group's copy named like another group's source or copy - takes the writes, a backfill, a
 * refill and an erasure meant for the other, and the copy's mark cannot tell them apart (format
 * contract §7r). Two sources naming one table are left as they were. Groups in name order,
 * materialisations in document order, entities in name order; the second naming is refused.
 */
function refuseATableNamedTwice(groups: Record<string, GroupPlacement>, contract: number): void {
  if (contract < 4) return
  const seen = new Map<string, { group: string; id: string; entity: string; copy: boolean }>()
  for (const name of Object.keys(groups).sort(compareCodePoints)) {
    const placement = groups[name]!
    for (const material of [placement.source, ...placement.derived]) {
      const copy = material !== placement.source
      for (const entity of Object.keys(material.layout.tables).sort(compareCodePoints)) {
        const table = material.layout.tables[entity]!
        const key = JSON.stringify([material.engine, table])
        const first = seen.get(key)
        if (first === undefined) {
          seen.set(key, { group: name, id: material.id, entity, copy })
          continue
        }
        if (!first.copy && !copy) continue
        throw new MapError(
          `table '${table}' of engine '${material.engine}' is named twice in the map: by group ` +
            `'${first.group}', materialisation '${first.id}' (entity '${first.entity}'), and by ` +
            `group '${name}', materialisation '${material.id}' (entity '${entity}'). A copy's ` +
            'table holds that copy alone: named for something else too, the writes, a backfill, ' +
            "a refill and an erasure meant for the one land in the other, and the copy's mark " +
            'cannot tell them apart.',
        )
      }
    }
  }
}

/** @internal Older layouts can include members of other groups in the same model. */
export function checkLayoutEntities(
  layout: PhysicalLayout, where: string, declared: ReadonlySet<string>,
): void {
  const names = new Set([...Object.keys(layout.tables), ...Object.keys(layout.columns)])
  for (const entity of [...names].sort(compareCodePoints)) {
    if (!declared.has(entity)) throw new MapError(`${where}: layout names unknown entity '${entity}'`)
  }
}

/**
 * The physical design rules that need the model: key permutations and partitions on the key.
 *
 * Materialisations in document order within the group, entities in name order within a layout -
 * the ordering the reference gives it, so one document refuses the same way in both languages.
 */
function checkPhysical(placement: GroupPlacement, model: LogicalModel, declared: ReadonlySet<string>): void {
  for (const material of [placement.source, ...placement.derived]) {
    const layout = material.layout
    const where = `group '${placement.group}': '${material.id}'`
    checkLayoutEntities(layout, where, declared)
    const keyOrder = layout.keyOrder ?? {}
    const entities = [...new Set([...Object.keys(keyOrder), ...Object.keys(layout.partitionBy)])].sort(
      compareCodePoints,
    )
    for (const entity of entities) {
      const spec = model.entities.find((candidate) => candidate.name === entity)
      if (spec === undefined) {
        throw new MapError(
          `${where}: the physical design names '${entity}', which this model does not declare, so ` +
            'there is no key to order or partition by.',
        )
      }
      const fieldTypes: Record<string, string> = Object.create(null)
      for (const field of spec.fields) fieldTypes[field.name] = field.type
      checkAgainstModel(
        where,
        entity,
        spec.key,
        fieldTypes,
        Object.hasOwn(keyOrder, entity) ? keyOrder[entity] : undefined,
        Object.hasOwn(layout.partitionBy, entity) ? layout.partitionBy[entity] : undefined,
      )
    }
  }
}

function requireCanonicalText(value: unknown): void {
  if (typeof value === 'string') {
    // With /u, a valid surrogate pair is one astral code point; only unpaired halves match.
    if (value !== value.normalize('NFC') || /[\uD800-\uDFFF]/u.test(value)) {
      throw new MapError('placement map payload strings and member names must be Unicode scalar text in NFC')
    }
  } else if (Array.isArray(value)) {
    for (const child of value) requireCanonicalText(child)
  } else if (value !== null && typeof value === 'object') {
    for (const [key, child] of Object.entries(value)) {
      requireCanonicalText(key)
      requireCanonicalText(child)
    }
  }
}

/**
 * Read a placement map, or refuse it - and say which to the event sink, when there is one. A refusal
 * reaches the application as a `MapError` and the operator as `sde.map.rejected`, and those are
 * different people at four in the morning. Its reason is about structure, never a value.
 */
export function loadMap(raw: unknown, options: LoadOptions = {}): PlacementMap {
  let placement: PlacementMap
  try {
    placement = parseMap(raw, options)
  } catch (error) {
    if (error instanceof MapError) {
      emit(options.events, 'sde.map.rejected', { error: error.name, reason: truncated(error.message) })
    }
    throw error
  }
  emit(options.events, 'sde.map.loaded', {
    model_version: placement.modelVersion,
    map_version: placement.mapVersion,
    signed: placement.signed,
    forward_only: placement.signed,
    key: placement.verifiedWith,
  })
  return placement
}

function parseMap(raw: unknown, options: LoadOptions): PlacementMap {
  const body = asRecord(structuredClone(raw), 'a placement map')

  const contract = body['contract']
  if (typeof contract !== 'number' || !Number.isInteger(contract)) {
    throw new MapError(
      `this map declares format contract ${JSON.stringify(contract)}, which is not a version ` +
        `number. This library reads ${MAP_CONTRACT_FLOOR} to ${MAP_CONTRACT}.`,
    )
  }
  if (contract < MAP_CONTRACT_FLOOR) {
    throw new MapError(
      `this map declares format contract ${contract} and the oldest this library still reads is ` +
        `${MAP_CONTRACT_FLOOR}.`,
    )
  }
  if (contract > MAP_CONTRACT) {
    throw new MapError(
      `this map declares format contract ${contract} and this library implements ` +
        `${MAP_CONTRACT}. Refusing rather than guessing: a version this library does not know may ` +
        'say something with a key it has never heard of, and the difference between two contract ' +
        'versions is exactly the kind of thing that would otherwise be interpreted as a missing ' +
        'field meaning zero. Upgrade the library.',
    )
  }

  // Reject instead of rewriting physical names after verifying a normalized signature.
  // key_id is outside the payload and remains only a hint about which trusted key to try first.
  requireCanonicalText(Object.fromEntries(Object.entries(body).filter(([key]) => key !== 'signature')))

  const projectId = contract >= 4 ? body['project_id'] : undefined
  if (contract >= 4 && (typeof projectId !== 'string' || !/^[0-9a-f]{32}$/.test(projectId))) {
    throw new MapError('contract 4 requires a 32-digit lowercase hexadecimal project_id')
  }
  if (contract < 4 && 'project_id' in body) throw new MapError('project_id requires placement map contract 4')

  const modelVersion = body['model_version']
  if (typeof modelVersion !== 'string' || modelVersion.length === 0) {
    throw new MapError('the map does not say which model version it is for')
  }
  if (options.model && options.model.version !== modelVersion) {
    throw new MapError(
      `this map is for model version ${modelVersion} and your declared model is ` +
        `${options.model.version}. Something changed in your entities; ask for a new map rather than ` +
        'running against this one, because the difference cannot be guessed.',
    )
  }

  const mapVersion = body['map_version']
  if (typeof mapVersion !== 'number' || !Number.isInteger(mapVersion) || mapVersion < 1) {
    throw new MapError(
      `this map declares map_version ${JSON.stringify(mapVersion)}, which is not a version ` +
        "number. It used to be read as Number(body['map_version'] ?? 0), so a document without " +
        'one loaded as version 0 - and this is the number that decides whether an older map is ' +
        "being replayed over a newer one against the client's own engines.",
    )
  }

  let verifiedWith: string | null = null
  const signaturePresent = body['signature'] !== undefined && body['signature'] !== null
  if (options.requireSignature === true && !signaturePresent) {
    throw new MapError('a signature was required and this map has none')
  }
  if (signaturePresent) {
    if (!options.publicKey) {
      throw new MapError(
        'this map is signed, which is a claim that it came from us, and no public key was provided ' +
          'to check that claim. Either pass the key, or use an unsigned map - an unsigned map is a ' +
          'supported mode, an unverifiable claim is not.',
      )
    }
    verifiedWith = verifyMapSignature(body, options.publicKey, contract)
  }

  const groupsRaw = body['groups']
  if (!isPlainObject(groupsRaw) || Object.keys(groupsRaw).length === 0) {
    // Empty is refused too, as the reference refuses it: a map placing nothing is no map.
    throw new MapError('the map places no groups')
  }

  type Read = { readonly mat: Omit<Materialization, 'layout'>; readonly layout: MaybeLayout }
  interface ReadGroup {
    readonly writeEpoch: number | undefined
    readonly source: Read
    readonly derived: readonly Read[]
    readonly alsoWrite: readonly string[]
  }
  const read = new Map<string, ReadGroup>()
  // By name, not in the document's order. A map with two defects has to refuse the same way in
  // every language (format-contract §8a): `errors/019` carries a reserved table name in one group
  // and an auto-plus-explicit layout in another, and it pinned the first only because that group is
  // written earlier in the file and both of our runtimes iterate an object in insertion order. A
  // third implementation in Go, whose maps iterate in a randomised order, failed that vector in 5
  // of 20 runs. `checkRoutingTargets` has sorted since it was written; this loop had not.
  //
  // Layouts are read here and derived later, after coverage, as the reference does: deriving one in
  // this loop refused a group the model does not have as "no model was supplied", and refused an
  // auto layout before a defect in a group written after it.
  for (const name of Object.keys(groupsRaw).sort(compareCodePoints)) {
    const where = `group '${name}'`
    const placement = groupsRaw[name]
    if (!isPlainObject(placement) || !('source' in placement)) {
      throw new MapError(`${where}: needs a 'source' materialisation`)
    }

    const writeEpoch = contract >= 4 ? placement['write_epoch'] : undefined
    const unfenced = contract >= UNFENCED_SINCE && !('write_epoch' in placement)
    if (contract >= 4 && !unfenced &&
      (typeof writeEpoch !== 'number' || !Number.isSafeInteger(writeEpoch) || writeEpoch < 1)) {
      throw new MapError(contract < UNFENCED_SINCE
        ? `${where}: contract 4 requires a positive safe write_epoch`
        : `${where}: contract ${contract} requires a positive safe write_epoch, or no ` +
          'write_epoch key for a group whose engine cannot fence writes')
    }
    if (contract < 4 && 'write_epoch' in placement) {
      throw new MapError(`${where}: write_epoch requires placement map contract 4`)
    }
    if (unfenced && ('derived' in placement || 'also_write' in placement)) {
      throw new MapError(
        `${where}: a group without a write generation has only a source. A maintained copy and a ` +
          'fan-out exist only through a migration, and a migration needs the write generations ' +
          'this group does not carry.',
      )
    }
    const source = readMaterialization(placement['source'], `${where}.source`, true, contract)

    const derivedRaw = placement['derived']
    if (derivedRaw !== undefined && derivedRaw !== null && !Array.isArray(derivedRaw)) {
      throw new MapError(`${where}: 'derived' is a list of materialisations, not ${describe(derivedRaw)}`)
    }
    const derived = ((derivedRaw ?? []) as unknown[]).map((entry, i) =>
      readMaterialization(entry, `${where}.derived[${i}]`, false, contract),
    )

    const ids = [source, ...derived].map((m) => m.mat.id)
    if (new Set(ids).size !== ids.length) {
      throw new MapError(`${where}: two materialisations share an id`)
    }

    read.set(name, {
      writeEpoch: writeEpoch as number | undefined,
      source,
      derived,
      alsoWrite: readAlsoWrite(
        placement['also_write'],
        where,
        contract,
        source.mat,
        derived.map((m) => m.mat),
      ),
    })
  }

  // The reference's order from here: routing's shape, coverage both ways, layouts derived, a copy
  // that is the source under another name, the physical design, then the routing entries.
  const routingRaw = body['routing']
  let routing: Record<string, unknown> = {}
  if (pythonTruthy(routingRaw)) {
    if (!isPlainObject(routingRaw)) {
      throw new MapError("'routing' must be a mapping from shape id to materialisation id")
    }
    routing = routingRaw
  }

  const model = options.model
  const modelGroups = model ? colocationGroups(model) : []
  if (model) {
    const declaredNames = modelGroups.map((g) => g.name)
    const missing = declaredNames.filter((name) => !read.has(name)).sort(compareCodePoints)
    if (missing.length > 0) {
      throw new MapError(
        `the map does not place these groups: ${JSON.stringify(missing)}. Every group in the model ` +
          'needs a home before anything can run.',
      )
    }
    // And the other direction. Checking one of the two reads as complete: Python fell through to a
    // dict lookup and produced a bare KeyError, this one accepted the map in silence. Two
    // languages, one missing check, two different wrong answers.
    const unknown = [...read.keys()].filter((name) => !declaredNames.includes(name)).sort(compareCodePoints)
    if (unknown.length > 0) {
      throw new MapError(
        `the map places groups this model does not have: ${JSON.stringify(unknown)}. The model ` +
          'version matched, so this is not a stale map: the two sides derived colocation groups ' +
          'differently, and a group nobody declared has no entities to hold.',
      )
    }
  } else if ([...read.values()].some((g) => [g.source, ...g.derived].some((m) => m.layout === AUTO))) {
    throw new MapError(
      'a layout asked to be derived with {"auto": true}, but no model was supplied to derive it ' +
        'from. Pass model to loadMap().',
    )
  }

  const membersOf = new Map(modelGroups.map((g) => [g.name, g.members]))
  const groups: Record<string, GroupPlacement> = {}
  for (const [name, group] of read) {
    const resolve = (entry: Read): Materialization => ({
      ...entry.mat,
      layout: entry.layout === AUTO ? defaultLayout(model!, membersOf.get(name)!) : entry.layout,
    })
    const source = resolve(group.source)
    const derived = group.derived.map(resolve)
    groups[name] = {
      ...(group.writeEpoch === undefined ? {} : { writeEpoch: group.writeEpoch }),
      group: name,
      source,
      derived,
      // The resolved copies themselves, by id: rebuilding a placement is how a fan-out was dropped
      // once in the reference, and an id is what survives a rebuild.
      alsoWrite: group.alsoWrite.map((id) => derived.find((m) => m.id === id)!),
    }
  }

  // A derived copy in the same engine, naming the same tables, is the source with a second name in
  // the map: its lag would always read as zero and a read routed to it would silently be a read of
  // the source. Checked whenever the tables are known - with a model, or with explicit layouts.
  for (const name of Object.keys(groups).sort(compareCodePoints)) {
    const { source, derived } = groups[name]!
    const sourceTables = new Set(Object.values(source.layout.tables))
    for (const candidate of derived) {
      if (candidate.engine !== source.engine) continue
      const shared = Object.values(candidate.layout.tables)
        .filter((t) => sourceTables.has(t))
        .sort(compareCodePoints)
      if (shared.length > 0) {
        throw new MapError(
          `group '${name}': materialisation '${candidate.id}' is in the same engine as the source ` +
            `and reuses its tables ${JSON.stringify(shared)}. That is not a copy of the group, it ` +
            'is the original with a second name in the map, so its lag would always read as zero ' +
            'and a read routed to it would silently be a read of the source.',
        )
      }
    }
  }

  refuseATableNamedTwice(groups, contract)

  if (model) {
    const declared = new Set(model.entities.map((entity) => entity.name))
    for (const name of Object.keys(groups).sort(compareCodePoints)) {
      checkPhysical(groups[name]!, model, declared)
    }
  }

  checkRoutingTargets(routing, groups, model)

  if (contract >= 4) {
    for (const spot of Object.values(groups)) {
      for (const materialization of [spot.source, ...spot.derived]) {
        if (Object.values(materialization.layout.columns).some((fields) => EPOCH_COLUMN in fields)) {
          throw new MapError('the write-epoch column is reserved for the SDK')
        }
        if (Object.values(materialization.layout.tables).includes(DRAIN_TABLE)) {
          throw new MapError('the write-fence drain log is reserved for the SDK')
        }
      }
    }
  }

  let fingerprint: string | undefined
  try {
    const payload = { ...body }
    delete payload['signature']
    fingerprint = createHash('sha256').update(canonicalBytes(payload)).digest('hex')
  } catch (error) {
    if (!(error instanceof CanonicalError)) throw error
    if (contract >= 4) throw new MapError('contract 4 requires a canonically encodable placement map')
  }

  const result: PlacementMap = {
    // The document's number, not this library's. Reporting CONTRACT here said "this map declares
    // contract 2" of a document declaring 1, and the Python field has always carried the
    // document's.
    contract,
    modelVersion,
    mapVersion,
    ...(projectId === undefined ? {} : { projectId: projectId as string }),
    groups,
    routing: routing as Record<string, string>,
    signed: signaturePresent,
    fingerprint,
    verifiedWith,
  }
  freeze(result)
  loadedFingerprints.set(result, fingerprint)
  return result
}

const loadedFingerprints = new WeakMap<PlacementMap, string | undefined>()

export function fingerprintOf(map: PlacementMap): string | undefined {
  return loadedFingerprints.get(map)
}

function freeze(value: unknown): void {
  if (typeof value !== 'object' || value === null) return
  for (const member of Object.values(value)) freeze(member)
  Object.freeze(value)
}

export function placementOf(map: PlacementMap, group: string): GroupPlacement {
  const found = map.groups[group]
  if (!found) {
    throw new MapError(
      `no placement for group '${group}'. Every group in the model needs one: a group with nowhere ` +
        'to live is not a slow path, it is an unanswerable operation.',
    )
  }
  return found
}

export function materializationById(placement: GroupPlacement, id: string): Materialization {
  const found = [placement.source, ...placement.derived].find((m) => m.id === id)
  if (!found) {
    throw new MapError(
      `group '${placement.group}' has no materialisation '${id}', but the routing table points at ` +
        'it. The map is internally inconsistent.',
    )
  }
  return found
}
