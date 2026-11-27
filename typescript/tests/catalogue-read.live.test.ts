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
import { EPOCH_COLUMN } from '../src/generation.js'
import { fixture, type Database, type Dialect } from './_generation-engines.js'

const LIVE = process.env['SDE_POSTGRES_DSN'] !== undefined && process.env['SDE_CLICKHOUSE_DSN'] !== undefined
const PROJECT = '7'.repeat(32)
// A timestamp too: PostgreSQL reports `timestamptz` as `timestamp with time zone`, and the check
// asks the server whether the two spellings are one type.
const SHAPE: Record<Dialect, Record<string, string>> = {
  postgres: { id: 'bigint', value: 'integer', at: 'timestamptz' },
  clickhouse: { id: 'Int64', value: 'Int32', at: "DateTime64(6, 'UTC')" },
}

function placed(dialect: Dialect, groups: number, tag: string) {
  const names = Array.from({ length: groups }, (_, n) => `G${String(n).padStart(3, '0')}`)
  const model = buildModel(names.map((name) =>
    entity(name, { fields: { id: T.int64, value: T.int32, at: T.timestamptz }, key: ['id'] })))
  const material = (id: string, entityName: string, table: string) => ({
    engine: 'e', id, layout: { tables: { [entityName]: table }, columns: { [entityName]: SHAPE[dialect] } },
  })
  const body = {
    contract: 4, project_id: PROJECT, model_version: model.version, map_version: 1,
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
  it.each(['postgres', 'clickhouse'] as const)('in as many statements for one group as for twenty (%s)', async (dialect) => {
    await fixture(dialect, async (engine) => {
      const counts: Record<number, number> = {}
      for (const groups of [1, 4, 20]) {
        const { model, placement } = placed(dialect, groups, `n${groups}`)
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
})
