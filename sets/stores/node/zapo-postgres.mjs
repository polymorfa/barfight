// zapo with @zapo-js/store-postgres as its documentation shows it, with one cleanup poller per account.
import { createPostgresStore } from '@zapo-js/store-postgres'
import { createStore as create } from '/app/clients/node/libs/zapo/node_modules/zapo-js/dist/esm/index.js'
import { providers } from './zapo-providers.mjs'
export * from '/app/clients/node/libs/zapo/node_modules/zapo-js/dist/esm/index.js'

const backend = createPostgresStore({ pool: { connectionString: 'postgres://postgres@127.0.0.1:5432/postgres' }, tablePrefix: 'wa_' })
const store = create({ backends: { sql: backend }, providers }), cleaned = new Set()
export const createStore = () => ({
	...store,
	session(id) {
		if (!cleaned.has(id)) { cleaned.add(id); backend.startCleanup(id) }
		return store.session(id)
	}
})
