// Baileys 7.4.0 with openPostgresAuthStore() and the pool that its documentation recommends.
import { basename } from 'node:path'
import { openPostgresAuthStore } from '/app/clients/node/libs/baileys-7.4.0/node_modules/baileys/lib/index.js'
import pg from 'pg'
export * from '/app/clients/node/libs/baileys-7.4.0/node_modules/baileys/lib/index.js'

const pool = new pg.Pool({
	connectionString: 'postgres://postgres@127.0.0.1:5432/postgres',
	keepAlive: true,
	connectionTimeoutMillis: 60_000,
	query_timeout: 60_000,
	idle_in_transaction_session_timeout: 60_000
})
let store
// clients/node/libs.mjs asks for the state of one account by this name
export const useSqliteAuthState = async ({ dbPath }) => (await (store ??= openPostgresAuthStore({ pool }))).account(basename(dbPath, '.db'))
