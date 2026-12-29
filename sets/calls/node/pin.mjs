// The JavaScript call stacks trust only WhatsApp's own relay certificate. The test server has another one, whose fingerprint
// comes with the settings of the run. Nothing else in the packages is changed.
import { readFileSync, writeFileSync } from 'node:fs'
for (const f of ['baileys/node_modules/baileys-voip/dist/relay/sdp.js', 'zapo/node_modules/@zapo-js/voip-media/dist/esm/relay/sdp.js']) {
	let n = 0
	const text = readFileSync(f, 'utf8').replace(/'(sha-256 )?(?:[A-F0-9]{2}:){31}[A-F0-9]{2}'/g, (_, head) => { n++; return `'${head ?? ''}' + process.env.BENCH_CALL_CERT` })
	if (n !== 1) throw new Error('no fingerprint in ' + f)
	writeFileSync(f, text)
}
