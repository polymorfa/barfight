// zapo with @zapo-js/store-sqlite: one file for all accounts, default settings.
import { createSqliteStore } from '@zapo-js/store-sqlite'
import { createStore as create } from '/app/clients/node/libs/zapo/node_modules/zapo-js/dist/esm/index.js'
import { providers } from './zapo-providers.mjs'
export * from '/app/clients/node/libs/zapo/node_modules/zapo-js/dist/esm/index.js'

const store = create({ backends: { sql: createSqliteStore({ path: '/work/store/zapo.sqlite' }) }, providers })
export const createStore = () => store
