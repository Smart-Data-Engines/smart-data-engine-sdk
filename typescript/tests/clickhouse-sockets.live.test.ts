/**
 * Repeated ownership checks use the same HTTP agent. Compare the number of
 * error listeners on a reused socket before and after the metadata reads.
 * A dedicated keep-alive agent gives Node 18 the same behavior as newer Node.
 */
import http from 'node:http'

import { describe, expect, it } from 'vitest'

import { ClickHouseEngine } from '../src/engines/clickhouse.js'

const DSN = process.env['SDE_CLICKHOUSE_DSN']

describe.skipIf(DSN === undefined)('a ClickHouse engine on a keep-alive socket', () => {
  it('releases listeners between table ownership checks', async () => {
    const warnings: string[] = []
    const record = (warning: Error): void => {
      warnings.push(warning.name)
    }
    const previous = http.globalAgent
    const agent = new http.Agent({ keepAlive: true })
    Object.assign(http, { globalAgent: agent })
    process.on('warning', record)
    const engine = new ClickHouseEngine(DSN!)
    const listeners = (): number[] =>
      Object.values(agent.freeSockets)
        .flat()
        .map((socket) => socket!.listenerCount('error'))
    try {
      await engine.connect()
      await engine.tableFacts(['ownership_check'])
      const first = listeners()
      const socket = Object.values(agent.freeSockets).flat()[0]
      for (let request = 0; request < 30; request++) await engine.tableFacts(['ownership_check'])
      // The control: the requests did reuse a socket, or nothing here could have piled up.
      expect(first.length).toBeGreaterThan(0)
      expect(Object.values(agent.freeSockets).flat()[0]).toBe(socket)
      expect(listeners()).toEqual(first)
      await new Promise((resolve) => setImmediate(resolve))
      expect(warnings.filter((name) => name === 'MaxListenersExceededWarning')).toEqual([])
    } finally {
      process.off('warning', record)
      await engine.close()
      Object.assign(http, { globalAgent: previous })
      agent.destroy()
    }
  })
})
