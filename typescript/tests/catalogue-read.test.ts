/** Exercise the error path before the driver can emit an asynchronous connection error. */
import { DatabaseError } from 'pg'
import { describe, expect, it, vi } from 'vitest'

import { buildModel, entity, loadMap, T } from '../src/index.js'
import { ClickHouseEngine } from '../src/engines/clickhouse.js'
import { PostgresEngine } from '../src/engines/postgres.js'
import { EPOCH_COLUMN, validateGenerations } from '../src/generation.js'

function serverError(code: string): Error {
  return Object.assign(new DatabaseError('statement refused', 0, 'error'), { code, severity: 'ERROR' })
}

function postgres(error: Error, Adapter = PostgresEngine) {
  const query = vi.fn(async (_sql: string): Promise<{ rows: unknown[] }> => { throw error })
  class Client {
    query = query
    setTypeParser() {}
    on() {}
    async connect() {}
    async end() {}
  }
  return { engine: new Adapter('postgresql://localhost/db', { driver: { Client } }), query }
}

describe('only a statement refused for itself allows another read', () => {
  it.each([
    serverError('57014'), serverError('57P01'), serverError('08006'), serverError(''),
    serverError('ECONNRESET'),
    Object.assign(new Error('read failed'), { code: 'ECONNRESET' }),
    Object.assign(new Error('write failed'), { code: 'EPIPE' }),
    Object.assign(new Error('driver failure'), { code: 'XXXXX' }),
    new Error('request terminated'),
  ])('propagates the original PostgreSQL failure (%s)', async (error) => {
    const { engine, query } = postgres(error)
    await engine.connect()
    await expect(engine.catalogue(['reading'])).rejects.toBe(error)
    expect(query).toHaveBeenCalledTimes(1)
    await engine.close()
  })

  it('lets the per-table checks run on an ordinary PostgreSQL refusal', async () => {
    const { engine } = postgres(serverError('42501'))
    await engine.connect()
    await expect(engine.catalogue(['reading'])).resolves.toBeNull()
    await engine.close()
  })

  it('does not request a PostgreSQL snapshot in a transaction', async () => {
    const { engine, query } = postgres(new Error('no query expected'))
    await engine.connect()
    query.mockImplementation(async (sql) => {
      if (!['BEGIN', 'SELECT 1', 'COMMIT'].includes(sql)) throw new Error(sql)
      return { rows: [] }
    })
    await engine.transaction(async () => {
      await expect(engine.catalogue(['reading'])).resolves.toBeNull()
    })
    expect(query.mock.calls.map(([sql]) => sql)).toEqual(['BEGIN', 'SELECT 1', 'COMMIT'])
    await engine.close()
  })

  it('keeps ClickHouse metadata on the read only', async () => {
    const engine = new ClickHouseEngine('clickhouse://localhost/db')
    const query = vi.fn()
      .mockResolvedValueOnce([{ engine: 'Atomic' }])
      .mockResolvedValueOnce([{ name: 'reading', engine: 'ReplacingMergeTree', identity: 'table' }])
      .mockResolvedValueOnce([{ table: 'reading', name: EPOCH_COLUMN, type: 'Int64',
        default_kind: 'DEFAULT', default_expression: '0' }])
    Object.assign(engine, { query })
    const before = Reflect.ownKeys(engine)
    const read = await engine.catalogue(['reading'])
    expect(await read!.fenceMetadata('reading')).toMatchObject({ column: 'valid', identity: 'table' })
    expect(query).toHaveBeenCalledTimes(3)
    expect(Reflect.ownKeys(engine)).toEqual(before)
  })

  it.each([undefined, 394, 396])('distinguishes a ClickHouse refusal from a lost read (%s)', async (code) => {
    const engine = new ClickHouseEngine('clickhouse://localhost/db')
    const error = Object.assign(new Error('read failed'), { clickhouseCode: code })
    const query = vi.fn(async () => { throw error })
    Object.assign(engine, { query })
    if (code === 396) await expect(engine.catalogue(['reading'])).resolves.toBeNull()
    else await expect(engine.catalogue(['reading'])).rejects.toBe(error)
    expect(query).toHaveBeenCalledTimes(1)
  })
})

it('only the declaring adapter with all three original methods can read the catalogue', async () => {
  const project = '7'.repeat(32)
  const model = buildModel([entity('Reading', { fields: { id: T.int64 }, key: ['id'] })])
  const layout = { tables: { Reading: 'reading' }, columns: { Reading: { id: 'bigint' } } }
  const placement = loadMap({
    contract: 4, project_id: project, model_version: model.version, map_version: 1,
    groups: { Reading: { write_epoch: 1, source: { id: 'reading@source', engine: 'e', layout } } },
  }, { model })
  class Inherited extends PostgresEngine {}
  for (const variant of ['original', 'subclass', 'instance', 'prototype']) {
    const { engine, query } = postgres(new Error('stop at first query'), variant === 'subclass' ? Inherited : PostgresEngine)
    await engine.connect()
    const original = PostgresEngine.prototype.validateSchema
    try {
      if (variant === 'instance') engine.writeFence = engine.writeFence.bind(engine)
      if (variant === 'prototype') PostgresEngine.prototype.validateSchema = original.bind(engine)
      await expect(validateGenerations(model, placement, { e: engine }, project)).rejects.toThrow('stop at first query')
      expect(query).toHaveBeenCalledTimes(1)
      expect(query.mock.calls[0]![0]).toContain(variant === 'original' ? 'FROM unnest' : 'FROM pg_attribute')
    } finally {
      PostgresEngine.prototype.validateSchema = original
      await engine.close()
    }
  }
})
