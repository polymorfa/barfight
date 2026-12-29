// Baileys 7.4.0 with openSqliteAuthStore(): one file for all accounts, default settings.
import { basename } from 'node:path'
import { openSqliteAuthStore } from '/app/clients/node/libs/baileys-7.4.0/node_modules/baileys/lib/index.js'
export * from '/app/clients/node/libs/baileys-7.4.0/node_modules/baileys/lib/index.js'

let store
// clients/node/libs.mjs asks for the state of one account by this name
export const useSqliteAuthState = async ({ dbPath }) => (await (store ??= openSqliteAuthStore({ dbPath: '/work/store/baileys.db' }))).account(basename(dbPath, '.db'))
