/** Keep the type bound independent of engine formatting. */
import { describe, expect, it } from 'vitest'

import { columnTypeRefusal } from '../src/schema.js'

describe('the column type grammar', () => {
  it('takes a type of 128 characters and refuses one of 129', () => {
    const longest = 'character' + ' '.repeat(107) + 'varying(255)'
    expect(longest.length).toBe(128)
    expect(columnTypeRefusal(longest)).toBeNull()
    expect(columnTypeRefusal(longest + ' ')).toMatch(/is not a column type this library renders/)
  })
})
