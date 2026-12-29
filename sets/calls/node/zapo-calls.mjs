// zapo with its call plugin, which it takes when a client is made. Everything else is the library itself.
import { voipPlugin } from '/app/calls/node/zapo/node_modules/@zapo-js/voip/dist/esm/index.js'
import * as zapo from '/app/calls/node/zapo/node_modules/zapo-js/dist/esm/index.js'
export * from '/app/calls/node/zapo/node_modules/zapo-js/dist/esm/index.js'
export class WaClient extends zapo.WaClient { constructor(options, log) { super({ ...options, plugins: [voipPlugin()] }, log) } }
