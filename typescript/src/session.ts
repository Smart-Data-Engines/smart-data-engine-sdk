import { registerSession, SessionUsage, withSession } from './_usage.js'
import { ResourceBusy, ResourceClosed } from './errors.js'
/**
 * Routing operations for one model against one placement, and the dual write that makes a
 * migration possible.
 *
 * Holds no connection state of its own: engines do that. It exists to answer "where does this
 * operation go" and to refuse the operations that cannot be answered - and both of those are pure
 * functions of the model and the map, which is why this class has no configuration.
 *
 * **Everything here is asynchronous, and that is a decision rather than a fashion.** Node's I/O is
 * asynchronous; a synchronous wrapper around it means blocking the event loop, which is a worse
 * thing to do to a client's process than a `Promise` in a signature. So the split follows the
 * capability tiers exactly: Tier 0 and Tier 1 - the model, the map, routing, telemetry - do no I/O
 * and stay synchronous, and Tier 2 is async because it talks to a database. The reference
 * implementation is synchronous throughout because psycopg is.
 *
 * One consequence is worth naming, because requirement 17.4 asks for the overhead to be measured
 * per language and the note there said the "naive asynchronous wrapper" hazard had no subject yet:
 * it has one now. The measured budget still applies to the work this library adds - routing,
 * shaping, recording - which is synchronous and happens between two awaits.
 *
 * A session is opened rather than constructed, because the forward-only check reads a table and a
 * constructor cannot await. That is not a workaround: it means you cannot hold a session that has
 * not been checked, which is the same guarantee the reference gets from doing it in `__init__`.
 */

import { batchColumns, bulkWriter, snapshotRows } from './bulk.js'
import { BookStream } from './books.js'
import type { BookEngine, BookUpdate, Level, Mode, Resync, Side } from './books.js'
import { compareCodePoints } from './canonical.js'
import { BulkWriteRefused, EngineError, MapError, MigrationRefused, ModelPlanningError } from './errors.js'
import { type Check, checkFor, Misfit } from './admission.js'
import type { Group } from './groups.js'
import { colocationGroups, groupOf } from './groups.js'
import type { NameMap } from './hashing.js'
import { emit } from './events.js'
import type { EventSink } from './events.js'
import { outcomeOf } from './hook.js'
import type { Operation, OperationHook, OperationRecord } from './hook.js'
import { guard } from './internal.js'
import { groupColumns, zoneRefusal } from './layout.js'
import { precisionRefusal } from './migration.js'
import type { LogicalModel } from './model.js'
import { countEngine, isQueryMapping, MAX_PAGE_ROWS, numericSummary, planRead, QueryRefused, queryEngine, queryValue, summaryEngine, summaryScale } from './query.js'
import type { NumericSummary, ReadOptions, ReadPlan, ScanPage } from './query.js'
import type { Materialization, PhysicalLayout, PlacementMap } from './placement.js'
import { checkLayoutEntities, placementOf } from './placement.js'
import { resolve } from './routing.js'
import { DEFAULT_MAX_EXAMINED, matches, MAX_EXAMINED, MAX_SEARCH_LIMIT, queryTokens, searchEngine, SearchRefused, textIndex } from './search.js'
import type { SearchOptions, SearchPage } from './search.js'
import { POSTGRES_IDENTIFIER_ERROR, postgresLayoutTooLong, schemaIsFixed } from './schema.js'
import type { OperationShape, ShapeKind } from './shapes.js'
import { enumerateShapes, shapeId } from './shapes.js'
import type { Recorder, StorageMeasurement, StorageSize, StorageUnavailable } from './telemetry.js'
import type { WatermarkCheck } from './watermark.js'
import { checkProjectId } from './verification.js'
import { EPOCH_COLUMN, GENERATIONS_SINCE, logicalRow, stampValues, validateGenerations } from './generation.js'
import type { PhysicalFinding } from './physical.js'
import { enforceForwardOnly } from './watermark.js'
import { kindNoun, TEMPORAL_KINDS, type TemporalRange } from './temporal-range.js'
import { checkTableMarks } from './table-marks.js'

export type Row = Record<string, unknown>

/** One row as it is now, for a single save; deep nesting is refused as a model error there. */
function snapshotOne(row: Readonly<Row>): Row {
  try {
    return snapshotRows([row])[0]!
  } catch (error) {
    if (error instanceof BulkWriteRefused) throw new ModelPlanningError('values are nested too deeply')
    throw error
  }
}

/** What a row of one entity must and may carry, computed once per session. */
interface Admission {
  readonly declared: ReadonlySet<string>
  /** The fields a row must give a value, in code-point order: the order a refusal names. */
  readonly required: readonly string[]
  /** Each typed field, its neutral type and its check, in code-point order. */
  readonly checks: readonly (readonly [string, string, Check])[]
  /** The date and timestamp fields, which an engine's range may not hold (section 8b). */
  readonly temporal: readonly (readonly [string, string])[]
}

/** What an adapter has to offer for a session to route to it. */
export interface Engine {
  readonly dialect: string
  /**
   * The days and instants this engine holds, read from its server, or `null` for the contract's
   * whole range (section 8b). Absent, as `null`: PostgreSQL holds the whole range.
   */
  temporalRange?(): Promise<TemporalRange | null>
  /**
   * Create what is missing and return how existing tables differ from the declared physical
   * design. `void` remains acceptable from an adapter written before findings existed.
   */
  ensureSchema(
    layout: PhysicalLayout,
    options: { readonly keys: Readonly<Record<string, readonly string[]>> },
  ): Promise<readonly PhysicalFinding[] | void>
  insert(table: string, values: Readonly<Row>): Promise<void>
  get(table: string, key: Readonly<Row>): Promise<Row | null>
  /**
   * One engine, one transaction, that engine's semantics.
   *
   * A callback rather than a pair of begin/commit calls, so a caller cannot leave one open. There
   * is no distributed transaction here and there will not be one: a client needing two entities to
   * commit together declares that, the planner puts them in the same group and therefore the same
   * engine, and the requirement turns into a placement constraint instead of a two-phase commit.
   */
  transaction<T>(body: () => Promise<T>): Promise<T>
}

export type ScanOptions = Omit<ReadOptions, 'paginate'> & { readonly fresh?: boolean }
export type CountOptions = Pick<ScanOptions, 'where' | 'bounds' | 'fresh'>
export type SummaryOptions = CountOptions & { readonly meanScale?: number }

export interface SessionOptions {
  readonly projectId?: string
  /**
   * Telemetry is optional and off by default. A library that starts measuring the moment it is
   * imported is a library people are right to be suspicious of; measurement begins when a recorder
   * is handed in, which is a visible line in the client's code.
   */
  readonly recorder?: Recorder
  /** The name map from {@link hashIdentifiers}, when the client hashes their identifiers. */
  readonly names?: NameMap
  /**
   * Called once per completed operation with what it was and how it ended, never with what it
   * carried (`hook.ts`). Off by default, as telemetry is.
   */
  readonly hook?: OperationHook
  /** Where this session's events go (`events.ts`); without it, it says nothing. */
  readonly events?: EventSink
}

export interface ManagedEngine extends Engine {
  connect(): Promise<void>
  close(): Promise<void> | void
}

interface Deferred {
  readonly engine: string
  readonly table: string
  readonly group: string
  readonly materialization: string
  readonly queuedNs: number
  readonly values: Row | readonly Row[]
}

function now(): number {
  return Number(process.hrtime.bigint())
}

/**
 * The separator for a composite lookup key, written as an escape rather than as the character.
 *
 * U+0000, for the reason section 2a of the contract picked it for hashed names: it cannot occur in
 * an identifier. Written `'\u0000'` and never as a literal byte, because a source file carrying a
 * raw control character is one that survives review, breaks a diff and can reach a published
 * package - which happened to this file twice while it was being written.
 */
const SEP = '\u0000'

/**
 * The index key for one shape: entity, kind and field list.
 *
 * Joined on {@link SEP} so that `['ab']` and `['a', 'b']` cannot collide. The empty string would
 * have made them the same shape - a range read over one field answering as a range read over two,
 * routed wherever the other one was routed.
 */
function shapeKey(entity: string, kind: string, fields: readonly string[]): string {
  return [entity, kind, ...fields].join(SEP)
}

/**
 * `refused` when the catalogue denied the login, `failed` for any other engine error - read from the
 * error beneath the adapter's: PostgreSQL's SQLSTATE 42501, ClickHouse's access error 497 (what a
 * login without the `system.parts` grant receives, measured on 24.8) and Elasticsearch's 403 (what a
 * key without the `monitor` privilege receives, measured on 9.5.5).
 */
function storageRefusal(error: unknown): StorageUnavailable {
  const cause = error instanceof Error && error.cause !== undefined ? error.cause : error
  const code = typeof cause === 'object' && cause !== null ? (cause as { code?: unknown }).code : undefined
  const status = typeof cause === 'object' && cause !== null ? (cause as { status?: unknown }).status : undefined
  const text = cause instanceof Error ? cause.message : String(cause)
  return code === '42501' || text.includes('Code: 497') || status === 403 ? 'refused' : 'failed'
}

/**
 * A write or a point read of an entity the model does not declare (format contract 8d): one refusal,
 * in every library, before any operation shape is looked up or any engine is called.
 */
function noEntity(entity: string): ModelPlanningError {
  return new ModelPlanningError(`this model has no entity '${entity}'`)
}

export class Session {
  private readonly shapes = new Map<string, OperationShape>()
  private readonly inputFields = new Map<string, Readonly<Record<string, string>>>()
  private readonly groups: readonly Group[]
  private readonly reverseFields = new Map<string, Map<string, string>>()
  private readonly declared: readonly string[]
  private readonly admission = new Map<string, Admission>()
  private inWriteTransaction = false
  private deferred: Deferred[] = []
  private readonly usage = new SessionUsage(this)
  private ownedEngines: ManagedEngine[] = []
  private closing = false
  private physicalFindings: readonly PhysicalFinding[] = []

  private constructor(
    readonly model: LogicalModel,
    readonly placement: PlacementMap,
    private readonly engines: Readonly<Record<string, Engine>>,
    private readonly recorder: Recorder | undefined,
    private readonly names: NameMap | undefined,
    private readonly hook: OperationHook | undefined,
    private readonly events: EventSink | undefined,
    /**
     * Whether an older map could be loaded over this one, and why.
     *
     * Public because a protection whose state cannot be read is a protection taken on trust. It has
     * three values and the middle one matters: `enforced`, `unavailable` - no engine in this map can
     * keep the bookkeeping - and `not_applicable` for an unsigned map, which is the client's own
     * document.
     */
    readonly rollbackProtection: WatermarkCheck,
    readonly projectId: string | undefined,
  ) {
    registerSession(this, this.usage)
    this.groups = colocationGroups(model)
    // The write-generation column is left to `stampValues`, which refuses it in a map that has
    // generations with its own reason: it is reserved, not merely undeclared.
    const reserved = placement.contract >= GENERATIONS_SINCE ? [EPOCH_COLUMN] : []
    for (const group of this.groups) {
      const columns = groupColumns(model, group)
      for (const entity of group.members) {
        const spec = model.entities.find((e) => e.name === entity)!
        const required = spec.fields
          .filter((field) => !field.nullable || spec.key.includes(field.name))
          .map((field) => field.name)
          .sort(compareCodePoints)
        const checks: (readonly [string, string, Check])[] = []
        for (const [name, kind] of Object.entries(columns[entity] ?? {}).sort(([a], [b]) => compareCodePoints(a, b))) {
          const check = checkFor(kind)
          if (check !== undefined) checks.push([name, kind, check])
        }
        const temporal = checks.filter(([, kind]) => TEMPORAL_KINDS.has(kind)).map(([name, kind]) => [name, kind] as const)
        this.admission.set(entity, { declared: new Set([...Object.keys(columns[entity] ?? {}), ...reserved]), required, checks, temporal })
      }
    }
    for (const shape of enumerateShapes(model)) {
      this.shapes.set(shapeKey(shape.entity, shape.kind, shape.fields), shape)
    }
    if (names !== undefined) {
      // The one place where the client's names and the hashed ones meet. When a model has been
      // hashed, everything downstream of here - the map, the shapes, the tables, the telemetry -
      // speaks digests only, and the application keeps saying save('User', { email: ... }).
      // Without this the mode is unusable: a client would have to write the digests in their own
      // source, which nobody will do and which would put them there anyway.
      const originalEntities = new Map(Object.entries(names.entities).map(([original, hashed]) => [hashed, original]))
      for (const [entity, declaredFields] of Object.entries(names.fields)) {
        const mapping = { ...declaredFields }
        for (const [originalRelation, hashedRelation] of Object.entries(names.relations[entity] ?? {})) {
          const relation = model.relations.find(r => r.source === names.entities[entity] && r.name === hashedRelation)!
          const target = model.entities.find(e => e.name === relation.target)!
          const targetFields = names.fields[originalEntities.get(target.name)!]!
          for (const [originalKey, hashedKey] of Object.entries(targetFields)) {
            if (target.key.includes(hashedKey)) mapping[`${originalRelation}_${originalKey}`] = `${hashedRelation}_${hashedKey}`
          }
        }
        this.inputFields.set(entity, mapping)
        const hashedEntity = names.entities[entity]
        if (hashedEntity === undefined) continue
        const reverse = new Map<string, string>()
        for (const [original, hashed] of Object.entries(mapping)) reverse.set(hashed, original)
        this.reverseFields.set(hashedEntity, reverse)
      }
      this.declared = Object.keys(names.entities).sort(compareCodePoints)
    } else {
      this.declared = []
    }
  }

  /**
   * Open a session, refusing a map this set of engines cannot serve and one that goes backwards.
   *
   * Both checks are here rather than in a method somebody has to remember to call, and here rather
   * than in `ensureSchema`, which a deployment past its first release skips. A rolled-back map file
   * is read at process start, so the check has to be on the path every start takes.
   */
  static async open(
    model: LogicalModel,
    placement: PlacementMap,
    engines: Readonly<Record<string, Engine>>,
    options: SessionOptions = {},
  ): Promise<Session> {
    return withSession({}, async () => {
      checkProjectId(options.projectId)
      const required = new Set<string>()
      for (const group of Object.keys(placement.groups)) {
        const body = placementOf(placement, group)
        for (const materialization of [body.source, ...body.derived]) {
          required.add(materialization.engine)
        }
      }
      const missing = [...required].filter((name) => !(name in engines)).sort(compareCodePoints)
      if (missing.length > 0) {
        throw new EngineError(
          `the placement map refers to engines that were not supplied: [${missing.join(', ')}]. A ` +
            `session cannot route an operation to an engine it has no adapter for, and guessing at ` +
            `a connection is not something a library should do.`,
        )
      }
      const declared = new Set(model.entities.map((entity) => entity.name))
      // A temporal column keeps its field's zone (format contract 7a): groups in name order,
      // materialisations in document order. Here, as the fan-out rule below, because only an engine
      // says which dialect's spelling a layout is written in.
      for (const group of [...colocationGroups(model)].sort((a, b) => compareCodePoints(a.name, b.name))) {
        if (placement.groups[group.name] === undefined) continue
        const body = placementOf(placement, group.name)
        let implicit: ReturnType<typeof groupColumns> | undefined
        for (const material of [body.source, ...body.derived]) {
          const where = `group '${group.name}': '${material.id}'`
          checkLayoutEntities(material.layout, where, declared)
          const dialect = (engines[material.engine] as Engine).dialect
          if (dialect === 'postgres' && postgresLayoutTooLong(material.layout, implicit ??= groupColumns(model, group))) {
            throw new MapError(`${where}: ${POSTGRES_IDENTIFIER_ERROR}`)
          }
          const zone = zoneRefusal(model, group.name, material.id, material.layout, dialect)
          if (zone !== null) throw new MapError(zone)
        }
      }
      // A copy that silently holds different values from its source is refused before the first
      // write rather than discovered by verify at the end of one. The rule is backfill's and it
      // lives in one function, because this is the second door asking it and for a long time only
      // the first one did: measured against live servers, a `timestamptz` written through a fan-out
      // map came back `09:30:15.123456` from PostgreSQL and `09:30:15.123` from ClickHouse, with no
      // error anywhere and backfill refusing the very same copy a phase later. Here rather than at
      // loadMap, and that is forced: a map names engines by name and carries no dialect, so the
      // earliest moment this is answerable is the one where the adapters are in hand.
      for (const group of colocationGroups(model)) {
        const body = placement.groups[group.name] === undefined ? null : placementOf(placement, group.name)
        if (body === null || body.alsoWrite.length === 0) continue
        const columns = groupColumns(model, group)
        const sourceDialect = (engines[body.source.engine] as Engine).dialect
        for (const copy of body.alsoWrite) {
          for (const entity of Object.keys(columns).sort(compareCodePoints)) {
            const refusal = precisionRefusal(
              group.name,
              entity,
              columns[entity] ?? {},
              sourceDialect,
              (engines[copy.engine] as Engine).dialect,
            )
            if (refusal !== null) {
              throw new MigrationRefused(
                `${refusal} This map fans writes out to ${copy.engine}, so it would happen on every ` +
                  `write rather than once during a copy, and nothing would report it.`,
              )
            }
          }
        }
      }

      // It costs one statement per participating engine, once per process, and nothing at all for an
      // unsigned map - which is checked inside rather than here, because gathering the watermarks
      // first and then noticing the map was unsigned is the right answer with the promise broken.
      const physical = await validateGenerations(model, placement, engines, options.projectId)
      // What the fan-out writes to: a copy's table carries its own mark, a source's no copy's, and no
      // two names of the map reach one table (§7r).
      if (placement.contract >= 4) await checkTableMarks(placement, engines, options.projectId as string)
      const protection = await enforceForwardOnly(placement, engines, options.events)
      const session = new Session(
        model,
        placement,
        engines,
        options.recorder,
        options.names,
        options.hook,
        options.events,
        protection,
        options.projectId,
      )
      session.physicalFindings = Object.freeze([...physical])
      session.reportPhysical()
      return session

    })
  }

  /** Create and own fresh adapters, including cleanup when only part of startup succeeded. */
  static async connect(
    model: LogicalModel, placement: PlacementMap,
    factories: Readonly<Record<string, () => ManagedEngine | Promise<ManagedEngine>>>,
    options: SessionOptions = {},
  ): Promise<Session> {
    return withSession({}, async () => {
      const created: ManagedEngine[] = []
      try {
        const engines: Record<string, ManagedEngine> = {}
        for (const name of Object.keys(factories).sort(compareCodePoints)) {
          const engine = await factories[name]!()
          if (created.includes(engine)) throw new EngineError('owned session factories must provide distinct fresh adapters')
          created.push(engine); engines[name] = engine
          await engine.connect()
        }
        const session = await Session.open(model, placement, engines, options)
        session.ownedEngines = created
        return session
      } catch (error) {
        for (const engine of created.reverse()) {
          try { await engine.close() } catch { /* Preserve the original startup failure. */ }
        }
        throw error
      }
    })
  }

  /** Close only adapters created by Session.connect; borrowed adapters remain the caller's. */
  async close(): Promise<void> {
    this.usage.close()
    if (this.closing) throw new ResourceBusy('session cleanup is already in progress')
    this.closing = true
    try {
      const failed: ManagedEngine[] = [], failures: unknown[] = []
      for (const engine of [...this.ownedEngines].reverse()) {
        try { await engine.close() } catch (error) { failed.push(engine); failures.push(error) }
      }
      this.ownedEngines = failed
      if (failures.length > 0) throw failures[0]
    } finally { this.closing = false }
  }

  // --- the hashing boundary ----------------------------------------------------------------
  //
  // Four helpers, each guarded by a single check, because with hashing off the cost of this whole
  // mechanism has to be one comparison on the hot path.

  /** The client's entity name, as the model knows it. */
  private entityName(entity: string): string {
    if (this.names === undefined) return entity
    return this.names.entities[entity] ?? entity
  }

  private fieldsIn(entity: string, values: Readonly<Row>): Row {
    if (this.names === undefined) return { ...values }
    const mapping = this.inputFields.get(entity) ?? {}
    return Object.fromEntries(Object.entries(values).map(([name, value]) => [
      Object.hasOwn(mapping, name) ? mapping[name]! : name, value,
    ]))
  }

  private fieldsOut(entity: string, row: Row | null): Row | null {
    if (this.names === undefined || row === null) return row
    const reverse = this.reverseFields.get(this.entityName(entity))
    if (reverse === undefined) return row
    return Object.fromEntries(Object.entries(row).map(([name, value]) => [reverse.get(name) ?? name, value]))
  }

  private clientNames(entity: string, fields: readonly string[]): string[] {
    if (this.names === undefined) return [...fields]
    const reverse = this.reverseFields.get(this.entityName(entity))
    if (reverse === undefined) return [...fields]
    return fields.map((name) => reverse.get(name) ?? name)
  }

  /**
   * Refuse, before any engine is called, a row the model does not allow.
   *
   * A field declared without `nullable` and every key field must be present and neither null nor
   * undefined, and a field the entity does not declare is refused by name. The engines would not
   * agree on any of it, which is why the library decides: measured on 2 October 2026, PostgreSQL
   * stored NULL in a required field and ClickHouse stored a value nobody wrote - 0 for an integer the
   * row left out, '' for a string - and neither raised. The same model meant two things, and moving
   * a group would have changed which. Shared vectors: `errors/078`-`082`, contract section 8b.
   */
  private admit(entity: string, target: string, values: Readonly<Row>): Readonly<Row> {
    const admission = this.admission.get(target)!
    const names = Object.keys(values)
    const unknown = names.filter((name) => !admission.declared.has(name)).sort(compareCodePoints)
    if (unknown.length > 0) {
      throw new ModelPlanningError(`${entity} declares no field ${this.clientNames(entity, unknown.slice(0, 1))[0]}`)
    }
    const absent = admission.required.find((name) => !Object.hasOwn(values, name))
    if (absent !== undefined) {
      throw new ModelPlanningError(`${entity}.${this.clientNames(entity, [absent])[0]} is required and this row leaves it out`)
    }
    for (const name of admission.required) {
      const value = values[name]
      if (value === null || value === undefined) {
        throw new ModelPlanningError(
          `${entity}.${this.clientNames(entity, [name])[0]} is required and this row gives it ` +
            (value === undefined ? 'undefined' : 'null'),
        )
      }
    }
    return this.typed(entity, admission, values)
  }

  /**
   * Refuse a value its field's type does not hold; return the row as engines receive it.
   *
   * Section 8b, point 4: a value takes a form a filter of its type takes, and the type holds it
   * (`admission.ts`). Each driver and engine used to convert what it was given in its own way,
   * measured on 7 October 2026: an integer outside int32 wrapped to the opposite sign in ClickHouse,
   * a decimal rounded by PostgreSQL was truncated by ClickHouse, a date that does not exist moved two
   * days. A row now reaches every engine with each value in the form a filter gets, so every adapter
   * sees one representation per type.
   *
   * Fields in code-point order, the order a refusal names; the row is copied only when a value
   * changes form.
   */
  private typed(entity: string, admission: Admission, values: Readonly<Row>, noun = 'row'): Readonly<Row> {
    let admitted: Row | undefined
    for (const [name, kind, check] of admission.checks) {
      const value = values[name]
      if (value === null || value === undefined) continue
      let given: unknown
      try {
        given = check(value)
      } catch (error) {
        if (!(error instanceof Misfit)) throw error
        throw new ModelPlanningError(
          `${entity}.${this.clientNames(entity, [name])[0]} is ${kind} and this ${noun} gives it ${error.message}`,
        )
      }
      if (given !== value) {
        admitted ??= { ...values }
        admitted[name] = given
      }
    }
    return admitted ?? values
  }

  /**
   * A point read's key held to a written row's rules (format contract 8b, a point read's key): no
   * value null, then every value one its field's type holds, each refusal naming the first offending
   * field in code-point order. Returns the key as engines receive it.
   *
   * A key went to the engine as given until 31 October 2026, and each engine answered for it: `1.234`
   * for a `decimal(12,2)` found no row on PostgreSQL and the row stored as `1.23` on ClickHouse, and a
   * boolean for an `int64` was an engine error on one and no row on the other. Shared vectors:
   * `errors/131`-`136`.
   */
  private key(entity: string, target: string, key: Readonly<Row>, fields: readonly string[]): Readonly<Row> {
    for (const name of fields) {
      const value = key[name]
      if (value === null || value === undefined) {
        throw new ModelPlanningError(
          `${entity}.${this.clientNames(entity, [name])[0]} is required and this key gives it ` +
            (value === undefined ? 'undefined' : 'null'),
        )
      }
    }
    return this.typed(entity, this.admission.get(target)!, key, 'key')
  }

  /**
   * The adapter registered under this name, refusing an unknown one.
   *
   * Exposed for the migration module, which needs all three of what a session holds and is
   * deliberately a set of free functions rather than methods here: a call that copies a table for
   * an hour has no business sitting in autocomplete next to `save`. Reaching into a private field
   * from a sibling module would have worked and would have made this class a friend of that one,
   * which is a worse arrangement than admitting what a session holds.
   */
  engineNamed(name: string): Engine {
    this.usage.check()
    const engine = this.engines[name]
    if (engine === undefined) {
      throw new EngineError(
        `this session has no adapter named '${name}'. The map named it and the constructor ` +
          `refuses a map whose engines were not supplied, so this is a name from somewhere else.`,
      )
    }
    return engine
  }

  /** The adapters, by the names the map uses. A copy; the session keeps its own. */
  engineNames(): readonly string[] {
    this.usage.check()
    return Object.keys(this.engines).sort(compareCodePoints)
  }

  groupOf(entity: string): Group {
    return groupOf(this.groups, this.entityName(entity))
  }

  private shapeFor(entity: string, kind: ShapeKind, fields: readonly string[] = []): OperationShape {
    const shape = this.shapes.get(shapeKey(entity, kind, fields))
    if (shape === undefined) {
      // Asked only once the lookup has failed: an entity typed wrong is not a shape the model
      // forgot, and the caller is told which (format contract 8d).
      if (!this.model.entities.some((e) => e.name === entity)) throw noEntity(entity)
      throw new ModelPlanningError(
        `this model has no ${kind} of ${entity}${
          fields.length > 0 ? ` over [${fields.join(', ')}]` : ''
        }. Operation shapes are enumerated from the model, so an operation that is not one of them ` +
          `is one the planner never routed and never scored.`,
      )
    }
    return shape
  }

  private target(shape: OperationShape, fresh: boolean): [Engine, Materialization] {
    this.usage.group(shape.group)
    const materialization = resolve(this.placement, shape, {
      inWriteTransaction: this.inWriteTransaction,
      fresh,
    })
    const engine = this.engines[materialization.engine]
    if (engine === undefined) {
      throw new EngineError(`no adapter for engine '${materialization.engine}'`)
    }
    return [engine, materialization]
  }

  // --- schema ------------------------------------------------------------------------------

  /**
   * How existing tables differ from the physical design the map declares, if at all.
   *
   * Reported, never refused, because the difference is performance: a table whose sort key,
   * partition or index is not the declared one still stores and returns exactly the same rows, and
   * turning that into an outage would make this library the thing that broke production
   * (requirement 3.6). `prepareSchema` refuses the same differences, which is where a person can
   * act on them. This runtime has no log channel, so the property is the whole report.
   */
  get physical(): readonly PhysicalFinding[] {
    return this.physicalFindings
  }

  /** Create what each engine is missing for the groups placed in it. */
  async ensureSchema(): Promise<void> {
    return this.usage.operation(async () => {
      if (this.placement.contract >= 4) {
        const physical = await validateGenerations(this.model, this.placement, this.engines, this.projectId)
        await checkTableMarks(this.placement, this.engines, this.projectId as string)
        this.physicalFindings = Object.freeze([...physical])
        this.reportPhysical()
        emit(this.events, 'sde.schema.applied', { groups: this.groups.length })
        return
      }
      const findings: PhysicalFinding[] = []
      for (const group of this.groups) {
        const body = placementOf(this.placement, group.name)
        const keys: Record<string, readonly string[]> = {}
        for (const member of group.members) {
          keys[member] = this.model.entities.find((entity) => entity.name === member)?.key ?? []
        }
        for (const materialization of [body.source, ...body.derived]) {
          const engine = this.engines[materialization.engine]
          if (engine === undefined) continue
          findings.push(...((await engine.ensureSchema(materialization.layout, { keys })) ?? []))
        }
      }
      this.physicalFindings = Object.freeze(findings)
      this.reportPhysical()
      emit(this.events, 'sde.schema.applied', { groups: this.groups.length })
    })
  }

  /** `sde.schema.physical_mismatch`, when existing tables differ from the declared design. */
  private reportPhysical(): void {
    if (this.physicalFindings.length === 0) return
    emit(this.events, 'sde.schema.physical_mismatch', {
      findings: this.physicalFindings.length,
      tables: [...new Set(this.physicalFindings.map((finding) => finding.table))].sort(compareCodePoints),
    })
  }

  /** Whether an engine in this map imposes its own schema, so `ensureSchema` sends it nothing. */
  fixedSchemaEngines(): readonly string[] {
    return [...new Set(Object.values(this.engines).filter((e) => schemaIsFixed(e.dialect)).map((e) => e.dialect))].sort(
      compareCodePoints,
    )
  }

  // --- data --------------------------------------------------------------------------------

  async save(entity: string, values: Readonly<Row>): Promise<void> {
    return this.usage.operation(async () => {
      const target = this.entityName(entity)
      const given = this.fieldsIn(entity, values)
      const shape = this.shapeFor(target, 'write')
      const admitted = this.admit(entity, target, given)
      const [engine, materialization] = this.target(shape, false)
      // The row as it is now, before the first await: asking an engine for its range is the first,
      // and a caller may change its own row while it waits (as a batch's rows, bulk.test.ts).
      const body = snapshotOne(admitted)
      await this.held(entity, target, shape.group, materialization.engine, [body], false)
      const table = tableFor(materialization.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false
      let caught: unknown
      try {
        await engine.insert(table, stampValues(this.placement, shape.group, body))
        this.usage.check()
        await this.fanOut(target, shape.group, body)
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        // Recorded on both paths on purpose: a failed write is exactly the operation whose latency
        // and error count matter most to a placement decision, and it is the one an early return
        // would silently omit. The fan-out is inside the timed region, which is a decision - it makes
        // the client's write slower and the telemetry has to say so, or a placement would be scored
        // against a latency the application is not experiencing.
        this.observe(shape, started, 1, failed, undefined, undefined, undefined,
          { operation: 'save', served: materialization, error: caught })
      }

    })
  }

  /**
   * Measure each group's size on its source materialisation, from the engine's catalogue.
   *
   * One catalogue statement per engine, for every table of every group whose source is on it. Only
   * the source counts: a copy a staging is still building is not the group's size. Each size is
   * recorded into this session's recorder, when it has one, for the window's `total_bytes`,
   * `index_to_table_ratio` and `daily_growth_bytes`.
   *
   * **It never throws because an engine could not answer.** An adapter with no catalogue, a refused
   * read, a failed one or a table the map names that does not exist leaves that group's size
   * unknown, with the class of the reason in `unavailable`. Using a closed session, or an adapter
   * another operation owns, still throws, as every method of a session does.
   */
  async measureStorage(): Promise<StorageMeasurement> {
    return this.usage.operation(async () => {
      const byEngine = new Map<string, [string, Materialization][]>()
      for (const name of Object.keys(this.placement.groups).sort(compareCodePoints)) {
        const source = placementOf(this.placement, name).source
        const members = byEngine.get(source.engine) ?? []
        members.push([name, source])
        byEngine.set(source.engine, members)
      }
      const sizes: StorageSize[] = []
      const unavailable: Record<string, StorageUnavailable> = {}
      for (const engineName of [...byEngine.keys()].sort(compareCodePoints)) {
        const members = byEngine.get(engineName) ?? []
        const engine = this.engines[engineName] as Engine & {
          storageSizes?: (tables: readonly string[]) => Promise<ReadonlyMap<string, readonly [number, number]>>
        }
        if (typeof engine.storageSizes !== 'function') {
          for (const [name] of members) unavailable[name] = 'unsupported'
          continue
        }
        const tables = [
          ...new Set(members.flatMap(([, source]) => Object.values(source.layout.tables))),
        ].sort(compareCodePoints)
        let found: ReadonlyMap<string, readonly [number, number]>
        try {
          found = await engine.storageSizes(tables)
        } catch (error) {
          if (error instanceof ResourceBusy || error instanceof ResourceClosed) throw error
          const reason = storageRefusal(error)
          for (const [name] of members) unavailable[name] = reason
          continue
        }
        this.usage.check()
        for (const [name, source] of members) {
          const named = Object.values(source.layout.tables)
          if (named.some((table) => !found.has(table))) {
            unavailable[name] = 'missing_table'
            continue
          }
          const totalBytes = named.reduce((sum, table) => sum + found.get(table)![0], 0)
          const secondaryIndexBytes = named.reduce((sum, table) => sum + found.get(table)![1], 0)
          sizes.push({ group: name, materialization: source.id, engine: engineName, totalBytes, secondaryIndexBytes })
          this.recorder?.recordStorage({ group: name, totalBytes, secondaryIndexBytes })
        }
      }
      sizes.sort((a, b) => compareCodePoints(a.group, b.group))
      const ordered = Object.keys(unavailable).sort(compareCodePoints)
      for (const name of ordered) {
        emit(this.events, 'sde.telemetry.storage_unavailable', {
          engine: placementOf(this.placement, name).source.engine, reason: unavailable[name],
        })
      }
      return { sizes, unavailable: Object.fromEntries(ordered.map((name) => [name, unavailable[name]!])) }
    })
  }

  /** One bounded native insert. No splitting or retry; see docs/bulk-writes.md. */
  async saveMany(entity: string, rows: readonly Readonly<Row>[]): Promise<void> {
    return this.usage.operation(async () => {
      const target = this.entityName(entity)
      const shape = this.shapeFor(target, 'bulk_write')
      const [engine, materialization] = this.target(shape, false)
      const spot = placementOf(this.placement, shape.group)
      const columns = batchColumns(rows, spot.writeEpoch === undefined ? 0 : 1)
      if (columns.length === 0) return
      const translated = rows.map((row) => this.fieldsIn(entity, row))
      const fields = Object.keys(translated[0] as Row)
      const spec = this.model.entities.find((e) => e.name === target)
      if (spec === undefined) throw noEntity(entity)
      const declared = new Set(Object.keys(groupColumns(this.model, this.groupOf(entity))[target]!))
      const required = new Set([...spec.fields.filter((field) => !field.nullable).map((field) => field.name), ...spec.key])
      if (fields.some((field) => !declared.has(field)) || [...required].some((field) => !fields.includes(field))) {
        throw new BulkWriteRefused('batch fields must be declared and include the key and all non-nullable fields')
      }
      const admission = this.admission.get(target)!
      const typed: Readonly<Row>[] = []
      for (const [index, row] of translated.entries()) {
        for (const name of admission.required) {
          const value = row[name]
          if (value === null || value === undefined) {
            throw new BulkWriteRefused(
              `row ${index}: ${entity}.${this.clientNames(entity, [name])[0]} is required and this row gives it ` +
                (value === undefined ? 'undefined' : 'null'),
            )
          }
        }
        try {
          typed.push(this.typed(entity, admission, row))
        } catch (error) {
          if (!(error instanceof ModelPlanningError)) throw error
          throw new BulkWriteRefused(`row ${index}: ${error.message}`)
        }
      }
      const writer = bulkWriter(engine)
      for (const copy of spot.alsoWrite) bulkWriter(this.engines[copy.engine] as Engine)
      const snapshot = snapshotRows(typed)
      // After the snapshot: asking an engine for its range is the first await (bulk.test.ts).
      await this.held(entity, target, shape.group, materialization.engine, snapshot, true)
      const stamped = snapshot.map((row) => stampValues(this.placement, shape.group, row))
      const table = tableFor(materialization.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false
      let caught: unknown
      try {
        await writer.insertMany(table, stamped)
        this.usage.check()
        await this.fanOut(target, shape.group, snapshot)
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, snapshot.length, failed, undefined, undefined, undefined,
          { operation: 'save_many', served: materialization, error: caught })
      }
    })
  }

  /**
   * A stream of one book of `entity` - one symbol on one exchange - to the orderbook engine, sent
   * whole or as its changes (`books.ts`).
   *
   * The entity's group must be placed on the orderbook engine, which reads an update by price and
   * replaces a side whole (`MREPLACE`): refused otherwise, and refused for a server that does not
   * announce `replace_side`, before anything is sent. Each update the stream sends is one write of
   * the entity, under this session's rules and timed like `saveMany`'s.
   */
  async bookStream(
    entity: string,
    options: { readonly symbol: string; readonly exchange: string; readonly mode?: Mode; readonly resync?: Resync },
  ): Promise<BookStream> {
    return this.usage.operation(async () => {
      const target = this.entityName(entity)
      const shape = this.shapeFor(target, 'bulk_write')
      const [engine] = this.target(shape, false)
      const books = engine as Partial<BookEngine>
      if (typeof books.supportsReplaceSide !== 'function') {
        throw new EngineError(
          `${entity} is placed on an engine that does not take a book by price: a book stream writes to the ` +
            'orderbook engine, which applies an update by price and replaces a side whole',
        )
      }
      if (!books.supportsReplaceSide()) {
        throw new EngineError(
          'this orderbook server does not replace a side of a book (capability replace_side), which a book ' +
            'stream needs: in full mode for every update, in incremental mode for each resync. Upgrade the ' +
            'server; nothing was sent.',
        )
      }
      const { symbol, exchange } = options
      if (typeof books.checkBook === 'function') books.checkBook.call(engine, symbol, exchange)
      const write = (whole: boolean) => async (side: Side, levels: readonly Level[], timestampNs: bigint) =>
        this.bookWrite(target, shape, { symbol, exchange, side, levels, timestampNs }, whole)
      return new BookStream(
        { sendWhole: write(true), sendChanges: write(false) },
        { ...(options.mode === undefined ? {} : { mode: options.mode }), ...(options.resync === undefined ? {} : { resync: options.resync }) },
      )
    })
  }

  /** One update of a book stream: a whole side, or changes by price. */
  private async bookWrite(target: string, shape: OperationShape, update: BookUpdate, whole: boolean): Promise<void> {
    return this.usage.operation(async () => {
      const [engine, materialization] = this.target(shape, false)
      if (placementOf(this.placement, shape.group).alsoWrite.length > 0) {
        // Unreachable while a map refuses copies of a group without generations, which every group on
        // the orderbook engine is. Refused rather than skipped if that ever changes: a copy that misses
        // the stream's updates is a copy that is silently wrong.
        throw new EngineError(`${target} has copies being written, and a book stream writes only the source`)
      }
      const books = engine as Partial<BookEngine>
      const write = whole ? books.replaceLevels : books.applyLevels
      if (typeof write !== 'function') throw new EngineError(`${target} is placed on an engine that does not take a book by price`)
      const table = tableFor(materialization.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false
      let caught: unknown
      try {
        await write.call(engine, table, update)
        this.usage.check()
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, update.levels.length, failed, undefined, undefined, undefined,
          { operation: 'book_stream', served: materialization, error: caught })
      }
    })
  }

  /**
   * The book of `entity` for one symbol on one exchange as of `atNs`, composed by the orderbook
   * engine from what was written - by price, in time order: `{ bid, ask }`, each side best first as
   * [price, quantity, order count], at most `depth` levels a side.
   *
   * The read side of `bookStream`: a stream that sends only changes stores only changes, and this
   * answers the book they make. Recorded as a range read of the entity's time, which is what it is:
   * a book is its history up to `atNs`.
   */
  async bookAt(
    entity: string,
    options: {
      readonly symbol: string; readonly exchange: string; readonly atNs: bigint | number
      readonly depth?: number; readonly fresh?: boolean
    },
  ): Promise<{ bid: Level[]; ask: Level[] }> {
    return this.usage.operation(async () => {
      if (options.fresh !== undefined && typeof options.fresh !== 'boolean') throw new QueryRefused('fresh must be a bool')
      const target = this.entityName(entity)
      const field = (name: string): string => Object.keys(this.fieldsIn(entity, { [name]: null }))[0]!
      const moment = field('timestamp_ns')
      const equal = [field('symbol'), field('exchange')].sort(compareCodePoints)
      const shape = this.shapeFor(target, 'range_read', [moment])
      const [engine, material] = this.target(shape, options.fresh === true)
      const books = engine as Partial<BookEngine>
      if (typeof books.bookAt !== 'function') {
        throw new QueryRefused(`${entity} is placed on an engine that does not compose a book: the orderbook engine does`)
      }
      const table = tableFor(material.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false, returned = 0
      let caught: unknown
      try {
        const book = await books.bookAt.call(engine, table, {
          symbol: options.symbol, exchange: options.exchange, atNs: options.atNs,
          ...(options.depth === undefined ? {} : { depth: options.depth }),
        })
        this.usage.check()
        returned = book.bid.length + book.ask.length
        return { bid: [...book.bid], ask: [...book.ask] }
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, returned, failed, undefined, { equal, ranged: moment }, undefined,
          { operation: 'book_at', served: material, error: caught })
      }
    })
  }

  async get(entity: string, key: Readonly<Row>, options: { fresh?: boolean } = {}): Promise<Row | null> {
    return this.usage.operation(async () => {
      const target = this.entityName(entity)
      const given = this.fieldsIn(entity, key)
      const spec = this.model.entities.find((e) => e.name === target)
      if (spec === undefined) throw noEntity(entity)
      const expected = [...spec.key].sort(compareCodePoints)
      const supplied = Object.keys(given).sort(compareCodePoints)
      if (supplied.join(SEP) !== expected.join(SEP)) {
        // Both lists are put back into the client's vocabulary: with hashing on, an error naming
        // digests tells them nothing about their own code.
        throw new ModelPlanningError(
          `a point read of ${entity} needs exactly its key ` +
            `[${this.clientNames(entity, expected).join(', ')}], and was given ` +
            `[${this.clientNames(entity, supplied).join(', ')}]. A partial key is a range read, ` +
            `which is a different shape and may well be routed somewhere else.`,
        )
      }
      const checked = this.key(entity, target, given, expected)
      const shape = this.shapeFor(target, 'point_read', expected)
      const [engine, materialization] = this.target(shape, options.fresh === true)
      const table = tableFor(materialization.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false
      let caught: unknown
      let row: Row | null = null
      try {
        row = await engine.get(table, checked)
        return this.fieldsOut(entity, logicalRow(this.placement, row))
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, row === null ? 0 : 1, failed, undefined, undefined, undefined,
          { operation: 'get', served: materialization, error: caught })
      }

    })
  }

  // --- dual write --------------------------------------------------------------------------

  /**
   * Write the row to every `also_write` copy of the group. Additionally, never authoritatively.
   *
   * **A failure here does not interrupt the client's operation.** The row is in the source, which is
   * the copy that counts, and turning a migration into an application outage would make the safest
   * thing this product does the most dangerous. So the divergence is recorded and `verify` is the
   * gate that refuses to switch reads while any of them remain.
   *
   * Inside a write transaction the fan-out is **deferred to commit** rather than skipped or done
   * inline, and each of those three was considered. Inline is wrong: the target is a different
   * engine, so it is outside the source's transaction, and a rolled-back row would exist in the
   * copy - which after the switch is a row the client explicitly undid, readable. Skipping is wrong
   * for a quieter reason: those rows are above the backfill marker, so nothing else copies them,
   * and `verify`'s tail check would refuse the migration of every group that uses a transaction.
   */
  /**
   * Refuse a row an engine its write goes to cannot hold, before any engine is written to.
   *
   * Format contract section 8b. ClickHouse 24.8 holds a date and a timestamp from 1900-01-01 to
   * 2299-12-31 and moved a value outside to the nearer end without an error (measured on 1 November
   * 2026: 1800-01-01 stored as 1900-01-01); 26.9 holds the contract's whole range. The range is the
   * server's (`temporalRange`), and every engine the row goes to is asked: the one the write is
   * routed to and each `alsoWrite` copy, so that no copy is written before another refuses. An
   * engine without a range holds them all.
   */
  private async held(
    entity: string, target: string, group: string, engine: string, rows: readonly Readonly<Row>[], batch: boolean,
  ): Promise<void> {
    const fields = this.admission.get(target)!.temporal
    if (fields.length === 0) return
    const spot = placementOf(this.placement, group)
    for (const name of [engine, ...spot.alsoWrite.map((copy) => copy.engine)]) {
      const span = await (this.engines[name] as Engine).temporalRange?.()
      if (span === undefined || span === null) continue
      for (const [index, row] of rows.entries()) {
        for (const [field, kind] of fields) {
          const value = row[field]
          if (value === null || value === undefined || span.holds(kind, value)) continue
          const client = this.clientNames(entity, [field])[0]
          throw new EngineError(
            `${batch ? `row ${index}: ` : ''}${name} holds ${kindNoun(kind)} ${span.describe()}, and this row gives ` +
              `${entity}.${client} one outside it; nothing was sent`,
          )
        }
      }
    }
  }

  private async fanOut(entity: string, group: string, values: Row | readonly Row[]): Promise<void> {
    const body = placementOf(this.placement, group)
    if (body.alsoWrite.length === 0) return
    for (const copy of body.alsoWrite) {
      const table = tableFor(copy.layout, entity)
      const entry: Deferred = {
        engine: copy.engine,
        table,
        group,
        materialization: copy.id,
        queuedNs: now(),
        values: Array.isArray(values) ? values : { ...values },
      }
      if (this.inWriteTransaction) {
        this.deferred.push(entry)
        continue
      }
      await this.replayOne(entry)
    }
  }

  /**
   * Write one row to one copy, measure how long the copy was behind, and never throw.
   *
   * `queuedNs` is when the row was handed to the fan-out, so the interval measured is the whole
   * time the copy did not have a row the source did. Outside a transaction that is the duration of
   * this write; inside one it also includes the rest of the transaction, which **overstates** the
   * staleness - the safe direction for a bound somebody checks a budget against.
   */
  private async replayOne(entry: Deferred): Promise<void> {
    let failed = false
    const engine = this.engines[entry.engine]
    try {
      if (engine === undefined) throw new EngineError(`no adapter for engine '${entry.engine}'`)
      if (Array.isArray(entry.values)) {
        await bulkWriter(engine).insertMany(
          entry.table, entry.values.map((row: Row) => stampValues(this.placement, entry.group, row)),
        )
      } else {
        await engine.insert(entry.table, stampValues(this.placement, entry.group, entry.values as Row))
      }
    } catch (error) {
      // Deliberately swallowed, and the only place in this library that swallows a write failure:
      // the row is in the source, which is the copy that counts, and `verify` is the gate that
      // acts on it. Said as `sde.migration.divergence`, and counted as a fan-out failure.
      failed = true
      emit(this.events, 'sde.migration.divergence', {
        engine: entry.engine, table: entry.table, error: error instanceof Error ? error.name : 'Exception',
      })
    }
    this.recorder?.recordFanOut({
      group: entry.group,
      materialization: entry.materialization,
      nanoseconds: now() - entry.queuedNs,
      failed,
    })
  }

  private prepareRead(entity: string, options: ReadOptions): [string, ReadPlan] {
    if (typeof entity !== 'string') throw new QueryRefused('a query needs a logical entity name')
    const target = this.entityName(entity), spec = this.model.entities.find(item => item.name === target)
    if (spec === undefined) throw new QueryRefused('query refers to an entity this model does not declare')
    const translated = (value: Readonly<Row> | null | undefined): Row | null => {
      if (value == null) return null
      if (!isQueryMapping(value)) throw new QueryRefused('query arguments must map logical field names to values')
      return this.fieldsIn(entity, value)
    }
    const field = (name: string): string => {
      if (typeof name !== 'string') throw new QueryRefused('query fields must be logical field names')
      return Object.keys(this.fieldsIn(entity, { [name]: null }))[0]!
    }
    const bounds = options.bounds == null ? null : { ...options.bounds, field: field(options.bounds.field) }
    const columns = groupColumns(this.model, this.groupOf(entity))[target]!
    const plan = planRead(Object.entries(columns).sort(([a], [b]) => compareCodePoints(a, b))
      .map(([name, type]) => ({ name, type })), spec.key, {
      ...options, where: translated(options.where), bounds, after: translated(options.after),
      orderBy: options.orderBy == null ? null : field(options.orderBy),
    })
    return [target, plan]
  }

  private readProjection(material: Materialization, entity: string, plan: ReadPlan, count: boolean): void {
    const required = new Set(plan.filters.map(predicate => predicate.column.name))
    if (!count) for (const column of plan.columns) required.add(column.name)
    const available = material.layout.columns[entity] ?? {}
    if ([...required].some(name => !Object.hasOwn(available, name))) {
      throw new QueryRefused('the routed materialization does not contain every field this query needs; request fresh=true to read the source or have the placement revised')
    }
  }

  /** One bounded page in logical order, independently of migration checkpoints. */
  async scan(entity: string, options: ScanOptions = {}): Promise<ScanPage> {
    return this.usage.operation(async () => {
      if (options.fresh !== undefined && typeof options.fresh !== 'boolean') throw new QueryRefused('fresh must be a bool')
      const [target, plan] = this.prepareRead(entity, { ...options, paginate: true })
      const ranged = plan.filters.find(predicate => predicate.operation !== 'eq')
      const shape = options.bounds == null ? this.shapeFor(target, 'full_scan')
        : this.shapeFor(target, 'range_read', [ranged!.column.name])
      const [engine, material] = this.target(shape, options.fresh === true)
      this.readProjection(material, target, plan, false)
      const reader = queryEngine(engine), table = tableFor(material.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false, returned = 0
      let caught: unknown
      try {
        const rows = await reader.selectRows(table, plan)
        this.usage.check()
        const visible = rows.slice(0, plan.limit)
        let nextAfter: Readonly<Row> | null = null
        if (rows.length > plan.limit) {
          const position = this.fieldsOut(entity, Object.fromEntries(plan.order.map(column =>
            [column.name, visible[visible.length - 1]![column.name]])))!
          nextAfter = Object.freeze(snapshotRows([position])[0]!)
        }
        const result = visible.map(row => this.fieldsOut(entity, row)!)
        returned = result.length
        return { rows: result, nextAfter }
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, returned, failed, plan, undefined, undefined,
          { operation: 'scan', served: material, error: caught })
      }
    })
  }

  /**
   * The rows of `entity` whose chosen text fields hold every token of `text`, a page in key order.
   *
   * What a token is and when a row matches is the format contract's rule (section 7l), applied to
   * every row before it is returned: the engine supplies candidates and never decides, so the answer
   * is the same in every engine. A search always reads the group's source. An engine with a text
   * index supplies rows that hold the tokens; one without supplies rows in key order, and at most
   * `maxExamined` of them are checked in one call. A page cut short by that bound keeps the position
   * of the last row checked, so `nextAfter` is `null` only when nothing is left.
   */
  async search(entity: string, text: string, options: SearchOptions = {}): Promise<SearchPage> {
    return this.usage.operation(async () => {
      const limit = options.limit ?? 100
      if (typeof limit !== 'number' || !Number.isInteger(limit) || limit < 1 || limit > MAX_SEARCH_LIMIT) {
        throw new SearchRefused(`limit must be an integer between 1 and ${MAX_SEARCH_LIMIT}`)
      }
      const maxExamined = options.maxExamined ?? DEFAULT_MAX_EXAMINED
      if (
        typeof maxExamined !== 'number' || !Number.isInteger(maxExamined) ||
        maxExamined < 1 || maxExamined > MAX_EXAMINED
      ) {
        throw new SearchRefused(`maxExamined must be an integer between 1 and ${MAX_EXAMINED}`)
      }
      const query = queryTokens(text)
      const [target, first] = this.prepareRead(entity, {
        after: options.after ?? null, limit: MAX_PAGE_ROWS, paginate: true,
      })
      const chosen = this.searchFields(entity, target, options.fields)
      const shape = this.shapeFor(target, 'search')
      const [engine, material] = this.target(shape, false)
      this.readProjection(material, target, first, false)
      const table = tableFor(material.layout, target)
      searchEngine(engine)
      const indexed = textIndex(engine)
      const reader = indexed === null ? queryEngine(engine) : null
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false, examined = 0
      let caught: unknown
      const found: Row[] = []
      try {
        let plan = first
        let position: Row | null = null
        for (;;) {
          // An index supplies rows that hold the tokens, so it is asked for what the page still
          // needs; a scan supplies everything, so it reads as far as the bound allows.
          let wanted = maxExamined - examined
          if (indexed !== null) wanted = Math.min(wanted, limit - found.length)
          plan = { ...plan, limit: Math.min(MAX_PAGE_ROWS, wanted) }
          const rows = indexed !== null
            ? await indexed.searchRows(table, plan, query, chosen)
            : await reader!.selectRows(table, plan)
          this.usage.check()
          const candidates = rows.slice(0, plan.limit)
          const more = rows.length > plan.limit
          let stopped: number | null = null
          for (const [index, row] of candidates.entries()) {
            examined += 1
            if (matches(row, query, chosen)) found.push(row)
            if (found.length === limit || examined === maxExamined) {
              stopped = index
              break
            }
          }
          if (stopped !== null) {
            if (more || stopped < candidates.length - 1) position = candidates[stopped]!
            break
          }
          if (!more || candidates.length === 0) break
          const last = candidates[candidates.length - 1]!
          plan = { ...plan, after: plan.order.map(column => queryValue(column, last[column.name])) }
        }
        let nextAfter: Readonly<Row> | null = null
        if (position !== null) {
          const key = Object.fromEntries(plan.order.map(column => [column.name, position![column.name]]))
          nextAfter = Object.freeze(snapshotRows([this.fieldsOut(entity, key)!])[0]!)
        }
        return { rows: found.map(row => this.fieldsOut(entity, row)!), nextAfter, examined }
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, failed ? 0 : found.length, failed, undefined, undefined, {
          examined, searched: chosen,
        }, { operation: 'search', served: material, error: caught })
      }
    })
  }

  /** The model's names of the text fields a search looks in, in code point order. */
  private searchFields(entity: string, target: string, fields: readonly string[] | undefined): string[] {
    const spec = this.model.entities.find(item => item.name === target)!
    const declared = new Map(spec.fields.map(field => [field.name, field.type]))
    const text = [...declared].filter(([, type]) => type === 'string').map(([name]) => name)
      .sort(compareCodePoints)
    if (text.length === 0) throw new SearchRefused(`${entity} has no field of type string, so nothing to search`)
    if (fields === undefined) return text
    const refusal = "fields must be a non-empty list of the entity's text field names"
    if (!Array.isArray(fields) || fields.length === 0) throw new SearchRefused(refusal)
    const chosen = new Set<string>()
    for (const name of fields) {
      if (typeof name !== 'string') throw new SearchRefused(refusal)
      for (const mapped of Object.keys(this.fieldsIn(entity, { [name]: null }))) chosen.add(mapped)
    }
    const unknown = [...chosen].filter(name => !declared.has(name)).sort(compareCodePoints)
    if (unknown.length > 0) throw new SearchRefused(`${entity} declares no field named ${JSON.stringify(unknown)}`)
    const other = [...chosen].filter(name => declared.get(name) !== 'string')
    if (other.length > 0) {
      const named = Object.keys(this.fieldsOut(entity, Object.fromEntries(other.map(name => [name, null])))!)
        .sort(compareCodePoints)
      throw new SearchRefused(`a search looks in fields of type string only, not in ${JSON.stringify(named)}`)
    }
    return [...chosen].sort(compareCodePoints)
  }

  /** An exact count; the result value itself is never telemetry. */
  async count(entity: string, options: CountOptions = {}): Promise<bigint> {
    return this.usage.operation(async () => {
      if (options.fresh !== undefined && typeof options.fresh !== 'boolean') throw new QueryRefused('fresh must be a bool')
      const [target, plan] = this.prepareRead(entity, { ...options, paginate: false })
      const shape = this.shapeFor(target, 'aggregate')
      const [engine, material] = this.target(shape, options.fresh === true)
      this.readProjection(material, target, plan, true)
      const reader = countEngine(engine), table = tableFor(material.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false
      let caught: unknown
      try {
        const result = await reader.countRows(table, plan)
        this.usage.check()
        return result
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, failed ? 0 : 1, failed, plan, undefined, undefined,
          { operation: 'count', served: material, error: caught })
      }
    })
  }

  async summarize(entity: string, field: string, options: SummaryOptions = {}): Promise<NumericSummary> {
    return this.usage.operation(async () => {
      if (options.fresh !== undefined && typeof options.fresh !== 'boolean') throw new QueryRefused('fresh must be a bool')
      const [target, plan] = this.prepareRead(entity, { ...options, paginate: false })
      if (typeof field !== 'string') throw new QueryRefused('a summary needs a logical field name')
      const name = Object.keys(this.fieldsIn(entity, { [field]: null }))[0]!
      const column = plan.columns.find(item => item.name === name)
      if (column === undefined) throw new QueryRefused('summary refers to a field this entity does not declare')
      const meanScale = options.meanScale === undefined ? 6 : options.meanScale
      summaryScale(column, meanScale)
      const shape = this.shapeFor(target, 'aggregate')
      const [engine, material] = this.target(shape, options.fresh === true)
      this.readProjection(material, target, plan, true)
      if (!Object.hasOwn(material.layout.columns[target] ?? {}, name)) throw new QueryRefused('the routed materialization does not contain the summary field')
      const reader = summaryEngine(engine), table = tableFor(material.layout, target)
      const started = this.recorder === undefined && this.hook === undefined ? 0 : now()
      let failed = false
      let caught: unknown
      try {
        const raw = await reader.summarizeRows(table, plan, column)
        this.usage.check()
        return numericSummary(raw, column, meanScale)
      } catch (error) {
        failed = true
        caught = error
        throw error
      } finally {
        this.observe(shape, started, failed ? 0 : 1, failed, plan, undefined, undefined,
          { operation: 'summarize', served: material, error: caught })
      }
    })
  }

  private observe(
    shape: OperationShape, started: number, rows: number, failed: boolean, plan?: ReadPlan,
    predicates?: { equal: string[]; ranged: string | null },
    search?: { examined: number; searched: readonly string[] },
    hooked?: { operation: Operation; served: Materialization; error: unknown },
  ): void {
    const recorder = this.recorder, hook = this.hook
    if (recorder === undefined && hook === undefined) return
    const nanoseconds = now() - started
    if (recorder !== undefined) {
      recorder.record({
        shapeId: shapeId(shape),
        group: shape.group,
        entity: shape.entity,
        kind: shape.kind,
        nanoseconds,
        rows,
        failed,
        ...(plan === undefined ? (predicates ?? {}) : readPredicates(plan)),
        ...(search ?? {}),
      })
    }
    if (hook !== undefined && hooked !== undefined) {
      this.callHook(hook, hooked.operation, shape.entity, shape.group, shapeId(shape), hooked.served,
        nanoseconds, rows, hooked.error)
    }
  }

  /** Build the record and call the hook; a hook that throws is counted, never propagated. */
  private callHook(
    hook: OperationHook, operation: Operation, entity: string, group: string, shape: string,
    served: Materialization, nanoseconds: number, rows: number, error: unknown,
  ): void {
    const record: OperationRecord = Object.freeze({
      operation,
      entity: this.applicationName(entity),
      group: this.applicationName(group),
      shape,
      engine: served.engine,
      dialect: (this.engines[served.engine] as Engine).dialect,
      materialization: served.id,
      durationNs: nanoseconds,
      rows,
      outcome: outcomeOf(error),
    })
    guard('session.hook', () => hook(record))
  }

  /** An entity's or a group's name as the application wrote it (a group is named after an entity). */
  private applicationName(modelName: string): string {
    if (this.names === undefined) return modelName
    this.applicationNames ??= new Map(Object.entries(this.names.entities).map(([original, hashed]) => [hashed, original]))
    return this.applicationNames.get(modelName) ?? modelName
  }
  /** The application's name of each hashed one, built at the first record rather than per record. */
  private applicationNames: Map<string, string> | undefined

  // --- transactions ------------------------------------------------------------------------

  /**
   * Run `body` inside a transaction covering the given entities.
   *
   * They must share a colocation group, because a transaction is one engine's transaction. If they
   * do not, this throws before anything is opened and names the fix: declare the atomicity, and the
   * planner will colocate them.
   *
   * Called with no entities it covers the whole model, which is only legal when the model has one
   * group. That is not a convenience for small models so much as a refusal to let a two-group model
   * quietly get a transaction that only covers half of what the caller meant.
   */
  async transaction<T>(
    entities: readonly string[],
    body: (session: Session) => Promise<T>,
  ): Promise<T> {
    // Entity names in the *client's* vocabulary, so that an error message and the entities they
    // passed are in the same language. With hashing on, the model's entities are digests, and
    // feeding those back through `groupOf` would try to hash a hash.
    const declared =
      this.declared.length > 0 ? this.declared : this.model.entities.map((entity) => entity.name)
    const names = entities.length > 0 ? [...entities] : [...declared]
    const byGroup = new Map<string, string[]>()
    for (const name of [...names].sort(compareCodePoints)) {
      const group = this.groupOf(name).name
      byGroup.set(group, [...(byGroup.get(group) ?? []), name])
    }
    if (byGroup.size > 1) {
      const layout = [...byGroup.entries()]
        .sort(([a], [b]) => compareCodePoints(a, b))
        .map(([group, members]) => `${group}: ${members.join(', ')}`)
        .join('; ')
      throw new ModelPlanningError(
        `a transaction cannot span colocation groups (${layout}). One group is one engine and one ` +
          `engine's transaction; there is no distributed transaction here and there will not be ` +
          `one. If these entities have to commit together, declare it with atomicWith on either ` +
          `side, and the planner will place them in the same engine - which turns the requirement ` +
          `into a placement constraint instead of a two-phase commit.`,
      )
    }

    const first = names[0]
    if (first === undefined) throw new ModelPlanningError('a transaction needs an entity')
    const group = this.groupOf(first)
    const source = placementOf(this.placement, group.name).source
    const engineName = source.engine
    const engine = this.engines[engineName]
    if (engine === undefined) throw new EngineError(`no adapter for engine '${engineName}'`)

    return this.usage.transaction(group.name, async () => {
    const previous = this.inWriteTransaction
    const outer = this.deferred.length
    this.inWriteTransaction = true
    let committed = false
    // The whole transaction is one record of the hook, beside a record of each operation in it:
    // from opening to its end, committed or not.
    const hook = this.hook
    const started = hook === undefined ? 0 : now()
    let caught: unknown
    try {
      const result = await engine.transaction(async () => {
        const value = await body(this)
        this.usage.idle()
        this.usage.seal()
        return value
      })
      committed = true
      return result
    } catch (error) {
      caught = error
      throw error
    } finally {
      if (hook !== undefined) {
        this.callHook(hook, 'transaction', first, group.name, '', source, now() - started, 0, caught)
      }
      this.inWriteTransaction = previous
      const pending = this.deferred.slice(outer)
      this.deferred.length = outer
      if (committed && !previous) {
        // Replayed after the source transaction has committed, and only by the outermost one: a
        // nested block that returns to a still-open transaction has not committed anything yet, so
        // its rows go back on the queue rather than to the copy.
        for (const entry of pending) await this.replayOne(entry)
      } else if (committed) {
        this.deferred.push(...pending)
      }
      // Rolled back: the rows never existed in the source, so they must never exist in the copy -
      // dropping them is the whole reason the fan-out was deferred.
    }
    })
  }
}

/** The table this layout gives an entity, refusing a map that places a group it cannot name. */
export function tableFor(layout: PhysicalLayout, entity: string): string {
  const table = layout.tables[entity]
  if (table === undefined) {
    throw new EngineError(
      `the layout has no table for '${entity}'. The map claims to place a group that contains ` +
        `this entity, so this is a defect in the map rather than something the library can work ` +
        `around.`,
    )
  }
  return table
}

/**
 * What a read filtered on, for telemetry: field names only, never a value. The names are the
 * model's own - digests when the client hashes them, like the shape's fields.
 */
function readPredicates(plan: ReadPlan): { equal: string[]; ranged: string | null } {
  const equal = [...new Set(plan.filters.filter((item) => item.operation === 'eq').map((item) => item.column.name))]
  const bounded = [...new Set(plan.filters.filter((item) => item.operation !== 'eq').map((item) => item.column.name))]
  return { equal, ranged: bounded.sort(compareCodePoints)[0] ?? null }
}
