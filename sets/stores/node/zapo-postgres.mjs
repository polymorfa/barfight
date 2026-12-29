// zapo with @zapo-js/store-postgres as its documentation shows it, with one cleanup poller per account.
import { createPostgresStore } from '@zapo-js/store-postgres'
import { createStore as create } from '/app/clients/node/libs/zapo/node_modules/zapo-js/dist/esm/index.js'
import { providers } from './zapo-providers.mjs'
export * from '/app/clients/node/libs/zapo/node_modules/zapo-js/dist/esm/index.js'

const backend = createPostgresStore({ pool: { connectionString: 'postgres://postgres@127.0.0.1:5432/postgres' }, tablePrefix: 'wa_' })
const store = create({ backends: { sql: backend }, providers }), cleaned = new Set()
// Version 1.4.0 creates its tables at the first use without a lock, so accounts that start at the same moment on an empty database get in each other's way.
// One account that does nothing else creates them first. This is before anything is measured.
for (const make of [...Object.values(backend.stores), ...Object.values(backend.caches)]) await make('setup').ensureReady()
export const createStore = () => ({
	...store,
	session(id) {
		if (!cleaned.has(id)) { cleaned.add(id); backend.startCleanup(id) }
		return store.session(id)
	}
})
