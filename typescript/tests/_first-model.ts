import { entity, ref, buildModel, T } from '../src/index.js'

const User = entity('User', {
  fields: { id: T.uuid, email: T.string },
  pii: ['email'],
})

const Order = entity('Order', {
  fields: { id: T.uuid, total: T.decimal(12, 2), created_at: T.timestamptz },
  relations: { user: ref('User') },
  residency: 'EU',
})

const Event = entity('Event', {
  fields: { id: T.uuid, name: T.string, at: T.timestamptz },
})

export const model = buildModel([User, Order, Event])
