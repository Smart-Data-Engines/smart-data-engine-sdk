/**
 * An opening session reads the catalogue once a binding (format contract §7c), live - the cases of
 * the reference's `test_catalogue_read_live.py`.
 *
 * The fence state and the schema of every table of the groups with a write generation are read in a
 * number of statements that does not depend on how many tables there are, with the same answers and
 * the same first refusal as the check table by table, and the read stays with the check: the adapter
 * keeps nothing of it.
 */
import { describe, expect, it } from 'vitest'
import { buildModel, entity, loadMap, prepareSchema, Session, T } from '../src/index.js'
import { ClickHouseEngine } from '../src/engines/clickhouse.js'
import { PostgresEngine } from '../src/engines/postgres.js'
import { EPOCH_COLUMN } from '../src/generation.js'
import { WATERMARK_TABLE } from '../src/placement.js'
import { WriteFence } from '../src/write-fence.js'
import { fixture, type Database, type Dialect } from './_generation-engines.js'
import { withRoles } from './_runtime-roles.js'

const LIVE = process.env['SDE_POSTGRES_DSN'] !== undefined && process.env['SDE_CLICKHOUSE_DSN'] !== undefined
const PROJECT = '7'.repeat(32)
// A timestamp too: PostgreSQL reports `timestamptz` as `timestamp with time zone`, and the check
// asks the server whether the two spellings are one type.
const SHAPE: Record<Dialect, Record<string, string>> = {
  postgres: { id: 'bigint', value: 'integer', at: 'timestamptz' },
  clickhouse: { id: 'Int64', value: 'Int32', at: "DateTime64(6, 'UTC')" },
}

/**
 * Each group a source and a copy on one binding, `e`, with a write generation; `indexed`, a map of
 * contract 5 whose every table declares an index on `value`.
 */
function placed(dialect: Dialect, groups: number, tag: string, indexed = false) {
  const names = Array.from({ length: groups }, (_, n) => `G${String(n).padStart(3, '0')}`)
  const model = buildModel(names.map((name) =>
    entity(name, { fields: { id: T.int64, value: T.int32, at: T.timestamptz }, key: ['id'] })))
  const material = (id: string, entityName: string, table: string) => ({
    engine: 'e', id, layout: {
      tables: { [entityName]: table }, columns: { [entityName]: SHAPE[dialect] },
      ...(indexed ? { indexes: [{ entity: entityName, name: `${table}_value`, columns: ['value'],
        ...(dialect === 'clickhouse' ? { method: 'minmax', granularity: 1 } : {}) }] } : {}),
    },
  })
  const body = {
    contract: indexed ? 5 : 4, project_id: PROJECT, model_version: model.version, map_version: 1,
    groups: Object.fromEntries(names.map((name) => [name, {
      write_epoch: 1,
      source: material(`${name}@source`, name, `${tag}_t_${name.toLowerCase()}`),
      derived: [{ ...material(`${name}@copy`, name, `${tag}_c_${name.toLowerCase()}`), lag_budget_ms: 60000 }],
      also_write: [`${name}@copy`],
    }])),
  }
  return { model, placement: loadMap(body, { model }) }
}

/** Every statement `engine` sends while `body` runs: its one exit to the server, counted. */
async function counted<T>(engine: Database, body: () => Promise<T>): Promise<[T, string[]]> {
  const sent: string[] = []
  const raw = engine as unknown as Record<string, (sql: string, ...rest: unknown[]) => Promise<unknown>>
  const exit = engine.dialect === 'postgres' ? 'run' : 'send'
  const real = raw[exit] as (sql: string, ...rest: unknown[]) => Promise<unknown>
  raw[exit] = (sql: string, ...rest: unknown[]) => {
    sent.push(sql)
    return real.call(engine, sql, ...rest)
  }
  try {
    return [await body(), sent]
  } finally {
    delete raw[exit]
  }
}

async function statement(engine: Database, sql: string): Promise<void> {
  const raw = engine as unknown as { run?: (s: string) => Promise<unknown>; command?: (s: string) => Promise<void> }
  if (engine.dialect === 'postgres') await raw.run!(sql)
  else await raw.command!(sql)
}

/** The same adapter without a catalogue read: the check goes table by table. */
function byTable(engine: Database): Database {
  return new Proxy(engine, {
    get(target, name) {
      if (name === 'catalogue') return undefined
      const value = Reflect.get(target, name, target) as unknown
      return typeof value === 'function' ? (value as (...args: unknown[]) => unknown).bind(target) : value
    },
  })
}

describe.skipIf(!LIVE)('an opening session reads the catalogue once a binding', () => {
  it.each([
    ['postgres', false], ['clickhouse', false], ['postgres', true], ['clickhouse', true],
  ] as const)('in as many statements for one group as for twenty (%s, indexes: %s)', async (dialect, indexed) => {
    // With an index declared on every table too: ClickHouse reads its data-skipping indexes once a
    // read of the catalogue, not once a layout.
    await fixture(dialect, async (engine) => {
      const counts: Record<number, number> = {}
      for (const groups of [1, 4, 20]) {
        const { model, placement } = placed(dialect, groups, `n${groups}`, indexed)
        await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
        const [, sent] = await counted(engine, async () => {
          await (await Session.open(model, placement, { e: engine }, { projectId: PROJECT })).close()
        })
        counts[groups] = sent.length
      }
      expect(counts[4]).toBe(counts[1])
      expect(counts[20]).toBe(counts[1])
    })
  }, 300_000)

  it.each(['postgres', 'clickhouse'] as const)("the first refusal and its words are the check by table's (%s)", async (dialect) => {
    // Two tables a session refuses - one whose write epoch column has another definition, one with
    // no fence - in two groups: the first in name order is refused, in the words of the check
    // table by table.
    await fixture(dialect, async (engine) => {
      const { model, placement } = placed(dialect, 3, 'f')
      await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
      const [conflicted, unfenced] = ['f_c_g001', 'f_t_g002']
      if (dialect === 'postgres') {
        await statement(engine, `ALTER TABLE "${conflicted}" ALTER COLUMN ${EPOCH_COLUMN} DROP DEFAULT`)
        await statement(engine, `DROP TABLE "${unfenced}"`)
        await statement(engine, `CREATE TABLE "${unfenced}" (id bigint, value integer, at timestamptz)`)
      } else {
        await statement(engine, `ALTER TABLE \`${conflicted}\` MODIFY COLUMN ${EPOCH_COLUMN} Int64 DEFAULT 1`)
        await statement(engine, `DROP TABLE \`${unfenced}\` SYNC`)
        await statement(engine, `CREATE TABLE \`${unfenced}\` (id Int64, value Int32, at DateTime64(6, 'UTC')) ` +
          'ENGINE = MergeTree ORDER BY id')
      }
      const refusal = async (engines: Record<string, Database>): Promise<string> => {
        try {
          await Session.open(model, placement, engines, { projectId: PROJECT })
        } catch (error) {
          return (error as Error).message
        }
        throw new Error('the session opened')
      }
      const byCatalogue = await refusal({ e: engine })
      expect(byCatalogue).toBe(await refusal({ e: byTable(engine) }))
      expect(byCatalogue).toContain('incompatible definition')
    })
  }, 300_000)

  it.each(['postgres', 'clickhouse'] as const)('the read stays with the check, and a fence afterwards asks the engine (%s)', async (dialect) => {
    await fixture(dialect, async (engine) => {
      const { model, placement } = placed(dialect, 2, 's')
      await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
      const before = Object.keys(engine).sort()
      await (await Session.open(model, placement, { e: engine }, { projectId: PROJECT })).close()
      expect(Object.keys(engine).sort()).toEqual(before)
      const values = Object.values(engine as unknown as Record<string, unknown>)
      expect(values.some((value) => typeof (value as { fenceMetadata?: unknown } | null)?.fenceMetadata === 'function'))
        .toBe(false)
      const [state, sent] = await counted(engine, () => engine.writeFence('s_t_g000', { projectId: PROJECT }).state())
      expect(state.complete).toBe(true)
      expect(sent.length).toBeGreaterThan(0)
    })
  }, 300_000)

  it.each(['postgres', 'clickhouse'] as const)('a proxy, a subclass and a method replaced are checked through their own (%s)', async (dialect) => {
    // Only an adapter of the library's own, as it is, reads its catalogue: each of these is checked
    // through its own `validateSchema`, as before; the adapter as it is opens, the control.
    await fixture(dialect, async (engine) => {
      const { model, placement } = placed(dialect, 2, 'w')
      await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
      const refusing = async (): Promise<never> => { throw new Error("the client's own check") }
      const proxy = new Proxy(engine, {
        get: (target, name) => (name === 'validateSchema' ? refusing : Reflect.get(target, name)),
      })
      await expect(Session.open(model, placement, { e: proxy }, { projectId: PROJECT }))
        .rejects.toThrow("the client's own check")
      const original = Object.getPrototypeOf(engine) as object
      const Base = (dialect === 'postgres' ? PostgresEngine : ClickHouseEngine) as unknown as new (...args: never[]) => object
      class Checked extends Base {
        validateSchema(): Promise<never> { return refusing() }
      }
      Object.setPrototypeOf(engine, Checked.prototype)
      try {
        await expect(Session.open(model, placement, { e: engine }, { projectId: PROJECT }))
          .rejects.toThrow("the client's own check")
      } finally {
        Object.setPrototypeOf(engine, original)
      }
      ;(engine as unknown as Record<string, unknown>)['validateSchema'] = refusing
      try {
        await expect(Session.open(model, placement, { e: engine }, { projectId: PROJECT }))
          .rejects.toThrow("the client's own check")
      } finally {
        delete (engine as unknown as Record<string, unknown>)['validateSchema']
      }
      await (await Session.open(model, placement, { e: engine }, { projectId: PROJECT })).close()
    })
  }, 300_000)

  it("a name the server cannot take leaves the first refusal to the group before it (postgres)", async () => {
    // PostgreSQL takes no NUL in text, and a map may name a table with one. The read of the catalogue
    // names every table of the binding at once, and the server refuses it (22021); the check goes
    // table by table, and group A, whose generation is not the one provisioned, is refused first,
    // as it was.
    await fixture('postgres', async (engine) => {
      const model = buildModel(['A', 'B'].map((name) =>
        entity(name, { fields: { id: T.int64, value: T.int32 }, key: ['id'] })))
      const shape = { id: 'bigint', value: 'integer' }
      const map = (tables: Record<string, string>, epochs: Record<string, number>) => loadMap({
        contract: 4, project_id: PROJECT, model_version: model.version, map_version: 1,
        groups: Object.fromEntries(['A', 'B'].map((name) => [name, {
          write_epoch: epochs[name],
          source: { engine: 'e', id: `${name}@source`,
            layout: { tables: { [name]: tables[name] }, columns: { [name]: shape } } },
        }])),
      }, { model })
      await prepareSchema(model, map({ A: 'nul_a', B: 'nul_b' }, { A: 1, B: 1 }), { e: engine }, { projectId: PROJECT })
      const opening = map({ A: 'nul_a', B: 'nul_b\u0000x' }, { A: 2, B: 1 })
      const refusal = async (engines: Record<string, Database>): Promise<string> => {
        try {
          await Session.open(model, opening, engines, { projectId: PROJECT })
        } catch (error) {
          return (error as Error).message
        }
        throw new Error('the session opened')
      }
      const byCatalogue = await refusal({ e: engine })
      expect(byCatalogue).toBe(await refusal({ e: byTable(engine) }))
      expect(byCatalogue.startsWith('the write generation for A is not active')).toBe(true)
    })
  }, 300_000)

  it('a login whose answers are limited opens as it did (clickhouse)', async () => {
    // A ClickHouse login whose profile caps the rows of an answer: every statement of the library
    // makes that an error rather than a shorter answer (format contract §7o). The cap is above what
    // connecting reads, and below the read of the catalogue, which answers a row a column of every
    // table of the binding at once; so the check goes table by table, where no statement answers
    // more than a table's columns, and the session opens as it did.
    await withRoles('clickhouse', async (roles) => {
      const settings = await roles.statement('SELECT count() AS n FROM system.settings')
      const cap = Number(settings[0]!['n']) + 100
      const width = Math.floor(cap / 40) + 5 // 40 tables of `width` columns and the epoch's: over the cap
      const names = Array.from({ length: 20 }, (_, n) => `G${String(n).padStart(3, '0')}`)
      const fields = Object.fromEntries([['id', T.int64], ...Array.from({ length: width },
        (_, n) => [`f${String(n).padStart(3, '0')}`, T.int32] as const)])
      const model = buildModel(names.map((name) => entity(name, { fields, key: ['id'] })))
      const columns = Object.fromEntries([['id', 'Int64'], ...Array.from({ length: width },
        (_, n) => [`f${String(n).padStart(3, '0')}`, 'Int32'] as const)])
      const material = (id: string, entityName: string, table: string) => ({
        engine: 'e', id, layout: { tables: { [entityName]: table }, columns: { [entityName]: columns } },
      })
      const placement = loadMap({
        contract: 4, project_id: PROJECT, model_version: model.version, map_version: 1,
        groups: Object.fromEntries(names.map((name) => [name, {
          write_epoch: 1,
          source: material(`${name}@source`, name, `cap_t_${name.toLowerCase()}`),
          derived: [{ ...material(`${name}@copy`, name, `cap_c_${name.toLowerCase()}`), lag_budget_ms: 60000 }],
          also_write: [`${name}@copy`],
        }])),
      }, { model })
      await prepareSchema(model, placement, { e: roles.operator }, { projectId: PROJECT })
      for (const name of names) {
        await roles.grant(`cap_t_${name.toLowerCase()}`)
        await roles.grant(`cap_c_${name.toLowerCase()}`)
      }
      await roles.grant(WATERMARK_TABLE)
      const user = decodeURIComponent(new URL(roles.runtimeDsn).username)
      await roles.statement(`ALTER USER \`${user}\` SETTINGS max_result_rows = ${cap}`)
      // The cap is in force for this login: the control.
      await expect(roles.statement('SELECT name FROM system.columns WHERE database = currentDatabase()', true))
        .rejects.toThrow(/396/)
      const capped = new ClickHouseEngine(roles.runtimeDsn)
      await capped.connect()
      try {
        await (await Session.open(model, placement, { e: capped }, { projectId: PROJECT })).close()
      } finally {
        await capped.close()
      }
    })
  }, 300_000)
})

/** The engine's one exit to the server throws `error` for every statement carrying `marker`. */
async function failing<T>(engine: Database, marker: string, error: unknown, body: () => Promise<T>): Promise<[T, string[]]> {
  const sent: string[] = []
  const raw = engine as unknown as Record<string, (sql: string, ...rest: unknown[]) => Promise<unknown>>
  const exit = engine.dialect === 'postgres' ? 'run' : 'send'
  const real = raw[exit] as (sql: string, ...rest: unknown[]) => Promise<unknown>
  raw[exit] = (sql: string, ...rest: unknown[]) => {
    sent.push(sql)
    return sql.includes(marker) ? Promise.reject(error) : real.call(engine, sql, ...rest)
  }
  try {
    return [await body(), sent]
  } finally {
    delete raw[exit]
  }
}

// The first statement of each read of the catalogue, and of ClickHouse's read of its indexes.
const READ: Record<Dialect, string> = {
  postgres: 'c.relkind AS kind, EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhrelid=c.oid OR i.inhparent=c.oid) AS inherits FROM unnest(',
  clickhouse: 'sorting_key, partition_key FROM system.tables WHERE database = currentDatabase() AND has(',
}
const INDEXES = 'FROM system.data_skipping_indices WHERE database = currentDatabase() AND has('

/** A server's refusal as the adapters see one: a PostgreSQL SQLSTATE or a ClickHouse code. */
function refusal(dialect: Dialect, code: string | number, message: string): Error {
  const error = new Error(message)
  if (dialect === 'postgres') Object.assign(error, { code, severity: 'ERROR' })
  else Object.assign(error, { clickhouseCode: code })
  return error
}

describe.skipIf(!LIVE)('a read of the catalogue that fails', () => {
  it.each(['postgres', 'clickhouse'] as const)('cancelled or cut short raises, refused for itself is read table by table (%s)', async (dialect) => {
    // A statement of the read cancelled (PostgreSQL 57014, ClickHouse 394), a connection that failed
    // under it (PostgreSQL 57P01, 08006) or a transport that failed is thrown as it is: the opening stops, as it stopped at the first statement of
    // the check by table. A statement the server refused for itself (ClickHouse 396, a limit on its
    // answer) is no read, and the check goes table by table and opens.
    await fixture(dialect, async (engine) => {
      const { model, placement } = placed(dialect, 2, 'cx')
      await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
      // A connection cut while idle is one node-postgres reports before the read, as it did; one
      // cut under the read reaches it as the server's words with SQLSTATE 57P01 or 08006.
      const stops = dialect === 'postgres'
        ? [refusal(dialect, '57014', 'canceling statement due to user request'),
          refusal(dialect, '57P01', 'terminating connection due to administrator command'),
          refusal(dialect, '08006', 'connection failure'),
          Object.assign(new Error('read failed'), { code: 'ECONNRESET' }),
          Object.assign(new Error('write failed'), { code: 'EPIPE' })]
        : [refusal(dialect, 394, 'Code: 394. DB::Exception: Query was cancelled'), new Error('socket hang up')]
      for (const stop of stops) {
        await expect(failing(engine, READ[dialect], stop, () => Session.open(model, placement, { e: engine }, { projectId: PROJECT })))
          .rejects.toBe(stop)
      }
      const refused = dialect === 'postgres'
        ? refusal(dialect, '42501', 'permission denied')
        : refusal(dialect, 396, 'Code: 396. DB::Exception: Limit for result exceeded')
      const [session, sent] = await failing(engine, READ[dialect], refused,
        () => Session.open(model, placement, { e: engine }, { projectId: PROJECT }))
      await session.close()
      const columns = dialect === 'postgres' ? 'FROM pg_attribute a' : 'FROM system.columns'
      expect(sent.filter((sql) => sql.includes(columns)).length).toBeGreaterThanOrEqual(4)
    })
  }, 300_000)

  it('a refused read of the indexes is made layout by layout (clickhouse)', async () => {
    // ClickHouse's read of every table's data-skipping indexes, refused by the server for itself, is
    // no read: each layout reads its own, as the check by table did.
    await fixture('clickhouse', async (engine) => {
      const { model, placement } = placed('clickhouse', 3, 'ix', true)
      await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
      const refused = refusal('clickhouse', 396, 'Code: 396. DB::Exception: Limit for result exceeded')
      const [session, sent] = await failing(engine, INDEXES, refused,
        () => Session.open(model, placement, { e: engine }, { projectId: PROJECT }))
      await session.close()
      expect(sent.filter((sql) => sql.includes('data_skipping_indices') && sql.includes('AND table IN')).length).toBe(6)
    })
  }, 300_000)

  it('no read is made inside an application transaction (postgres)', async () => {
    // PostgreSQL aborts a transaction at a statement it refuses, and every statement of the check by
    // table after it would be refused too: inside the application's transaction the adapter reads no
    // catalogue, and the check goes table by table, as it did.
    await fixture('postgres', async (engine) => {
      const { model, placement } = placed('postgres', 1, 'tx')
      await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
      const pg = engine as PostgresEngine
      const tables = ['tx_t_g000', 'tx_c_g000']
      expect(await pg.catalogue(tables)).not.toBeNull()
      await pg.transaction(async () => {
        expect(await pg.catalogue(tables)).toBeNull()
      })
      expect(await pg.catalogue(tables)).not.toBeNull()
    })
  }, 300_000)

  it.each(['postgres', 'clickhouse'] as const)('a fence replaced and a method patched on the prototype are checked through them (%s)', async (dialect) => {
    // A `writeFence` replaced on the instance - a fence of another connection, say - and a
    // `validateSchema` patched on the adapter's prototype are reached by the check, table by table,
    // as before: the class holds the methods it declared the read for, and the read answers only for
    // those.
    await fixture(dialect, async (engine) => {
      const { model, placement } = placed(dialect, 2, 'pf')
      await prepareSchema(model, placement, { e: engine }, { projectId: PROJECT })
      const own = engine as unknown as Record<string, unknown>
      own['writeFence'] = (table: string, options: { projectId: string }) => new WriteFence({
        metadata: async () => { throw new Error("the client's own fence") },
      } as unknown as ConstructorParameters<typeof WriteFence>[0], table, options)
      try {
        await expect(Session.open(model, placement, { e: engine }, { projectId: PROJECT }))
          .rejects.toThrow("the client's own fence")
      } finally {
        delete own['writeFence']
      }
      const prototype = Object.getPrototypeOf(engine) as Record<string, unknown>
      const original = prototype['validateSchema']
      prototype['validateSchema'] = async () => { throw new Error('a patch of the prototype') }
      try {
        await expect(Session.open(model, placement, { e: engine }, { projectId: PROJECT }))
          .rejects.toThrow('a patch of the prototype')
      } finally {
        prototype['validateSchema'] = original
      }
    })
  }, 300_000)
})
