// source-check.mjs FOLDER...   runs while the image is built, in Node and in Bun, for each Baileys that is built from its source code.
// Shows in the log which files the library loads and which code does the work. The build fails when one of its packages does not come from the same commit.
import { existsSync, readFileSync, realpathSync, statSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { createRequire } from 'node:module'
import { spawnSync } from 'node:child_process'
import { basename, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const [one, ...folders] = process.argv.slice(2), on = process.versions.bun ? 'Bun' : 'Node'
if (one !== '--one') { // a process for each, so that every library loads its own core
	let bad = 0
	for (const f of [one, ...folders]) bad |= spawnSync(process.execPath, [fileURLToPath(import.meta.url), '--one', f], { stdio: 'inherit' }).status !== 0
	process.exit(bad)
}

const root = realpathSync(join(folders[0], 'node_modules/baileys')), name = basename(folders[0]), say = t => console.log(`${name} ${on}: ${t}`)
const entry = { 'baileys-core': 'dist/index.js', libsignal: 'dist/esm/index.js', protococktail: 'index.js' }
const from = (dir, p) => realpathSync(join(dir, 'node_modules', p))
const at = Object.fromEntries(Object.keys(entry).map(p => [p, from(root, p)]))

for (const [p, dir] of Object.entries(at)) {
	const file = p === 'baileys-core' && on === 'Bun' && existsSync(join(dir, 'dist/index.bun.js')) ? 'dist/index.bun.js' : entry[p]
	entry[p] = join(dir, file)
	// pnpm names the folder of a package after its origin: file+packages+… for one of the same checkout, only a version for one from npm
	const own = /@file\+packages\+/.test(dir)
	say(`${p} ${JSON.parse(readFileSync(join(dir, 'package.json'))).version} ${own ? 'from the commit' : 'NOT FROM THE COMMIT'}, ${file} ${(statSync(entry[p]).size / 1e6).toFixed(2)} MB, sha256 ${createHash('sha256').update(readFileSync(entry[p])).digest('hex').slice(0, 12)}`)
	if (!own) process.exitCode = 1
}
if (!realpathSync(createRequire(join(at.libsignal, 'package.json')).resolve('baileys-core')).startsWith(join(at['baileys-core'], '/'))) { say('libsignal has ANOTHER CORE'); process.exitCode = 1 }

// Counts the calls into the core
const calls = {}, Real = WebAssembly.Instance
WebAssembly.Instance = function (...a) {
	const made = {}
	for (const [k, v] of Object.entries(new Real(...a).exports)) made[k] = typeof v === 'function' ? (...x) => { calls[k] = (calls[k] ?? 0) + 1; return v(...x) } : v
	return { exports: made }
}
const during = async f => { for (const k in calls) delete calls[k]; await f(); return { ...calls } }
const load = f => import(pathToFileURL(f))
const core = await load(entry['baileys-core'])
WebAssembly.Instance = Real
say(`core with SIMD: ${core.__wasmSimdActive ? 'yes' : 'NO'}`)
if (!core.__wasmSimdActive) process.exitCode = 1

const { generateOrGetPreKeys } = await load(join(root, 'lib/Utils/signal.js')), { INITIAL_PREKEY_COUNT: n } = await load(join(root, 'lib/Defaults/index.js'))
// 12 accounts, because a library may change its way after the first logins of a process
const k = await during(() => { for (let i = 0; i < 12; i++) { const made = Object.keys(generateOrGetPreKeys({ nextPreKeyId: 1, firstUnuploadedPreKeyId: 1 }, n).newPreKeys).length; if (made !== n) throw new Error(`${made} of ${n} keys`) } })
say(`_generatePreKeyBatch: ${typeof core._generatePreKeyBatch === 'function' ? 'there' : 'not there'}; 12 logins with ${n} keys each took ${k._generatePreKeyBatch ?? 0} calls of it`)

// Two accounts write to each other. From the third message on, a message only moves the session one step
const s = await load(entry.libsignal)
const account = () => {
	const identityKeyPair = s.generateIdentityKeyPair(), signed = s.generateSignedPreKey(identityKeyPair, 1), pre = s.generatePreKey(1), rows = new Map(), ids = new Map()
	return {
		bundle: { registrationId: 1, identityKey: identityKeyPair.public, signedPreKey: { keyId: 1, publicKey: signed.keyPair.public, signature: signed.signature }, preKey: { keyId: 1, publicKey: pre.keyPair.public } },
		store: {
			getLocalIdentity: () => ({ identityKeyPair, registrationId: 1 }), loadSession: a => rows.get(a), loadIdentity: a => ids.get(a), loadPreKey: () => pre.keyPair, loadSignedPreKey: () => signed,
			commit: w => { for (const [a, r] of Object.entries(w.sessions ?? {})) rows.set(a, r); for (const [a, r] of Object.entries(w.identities ?? {})) ids.set(a, r) }
		}
	}
}
const a = account(), b = account(), A = s.createAddress('a', 1), B = s.createAddress('b', 1), text = new TextEncoder().encode('hello')
const send = async (x, X, y, Y) => { const got = await s.decrypt(y.store, X, await s.encrypt(x.store, Y, text)); if (Buffer.compare(got, text)) throw new Error('another text arrived') }
await s.processPreKeyBundle(a.store, B, b.bundle)
await send(a, A, b, B); await send(b, B, a, A)
const step = await during(async () => { for (let i = 0; i < 5; i++) { await send(a, A, b, B); await send(b, B, a, A) } })
say(`session-ratchet.js: ${existsSync(join(at.libsignal, 'dist/esm/session-ratchet.js')) ? 'there' : 'not there'}; 10 messages of an open session, 20 steps, took ${step.advanceSession ?? 0} steps in the core`)
