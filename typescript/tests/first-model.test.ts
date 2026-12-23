import { readFileSync } from 'node:fs'
import { expect, it } from 'vitest'
import { model } from './_first-model.js'

it('builds the same first model as the Python package', () => {
  const page = readFileSync(new URL('../README.md', import.meta.url), 'utf8')
  const example = readFileSync(new URL('./_first-model.ts', import.meta.url), 'utf8')
    .replace("'../src/index.js'", "'@smart-data-engines/sde'")
  expect(page.split('```ts\n')[1]?.split('```')[0]).toBe(example)
  expect(model.version).toBe('2058b939ede6b13c')
})
