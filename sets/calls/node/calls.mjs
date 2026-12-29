// The Node and Bun call client. One process holds both ends of every call.
// Login and message handling are those of the message client (clients/node/libs.mjs).
// usage: node -r guard.cjs calls.mjs run.json
import { readFileSync, writeFileSync } from 'node:fs'
import { PassThrough } from 'node:stream'
import { load, sleep } from '/app/clients/node/libs.mjs'

const cfg = JSON.parse(readFileSync(process.argv[2], 'utf8')), zapo = cfg.kind === 'zapo'
const now = () => performance.now()
const say = (ev, more) => process.stdout.write(JSON.stringify({ ev, ...more }) + '\n')
const die = e => { say('error', { message: String(e?.stack ?? e).slice(0, 600) }); setTimeout(() => process.exit(2), 50) }
process.on('unhandledRejection', die); process.on('uncaughtException', die)
const within = (p, ms, what) => Promise.race([p, sleep(ms).then(() => { throw new Error('no ' + what) })])

const media = zapo ? null : await import('/app/calls/node/baileys/node_modules/baileys-voip/dist/index.js')
const peers = [], logs = new Map()
const hooks = {
	onOpen() {}, onClose(i, reason) { hooks.onLog('warn', 'closed', reason) },
	onLog(level, m, d) { const k = `${level} ${m} ${d ?? ''}`.slice(0, 200); if (logs.has(k) || logs.size < 100) logs.set(k, (logs.get(k) ?? 0) + 1) },
	onMessage(i, m) { if (m.text === 'hello') peers[i]?.received() },
	onUndecryptable() { hooks.onLog('error', 'undecryptable', '') },
	async getMessage() {}
}
const connect = await load(cfg, hooks)
const frames = [0, 1].map(side => {
	const b = readFileSync(`${cfg.audio}${side}.pcm`)
	return Array.from({ length: b.length / 1920 }, (_, k) => zapo ? Float32Array.from(new Int16Array(b.buffer, b.byteOffset + k * 1920, 960), x => x / 32768) : b.subarray(k * 1920, k * 1920 + 1920))
})

async function open(i) {
	const p = await connect(i)
	p.jid = p.pn.replace(/:\d+@/, '@')
	p.primed = new Promise(r => { p.received = r })
	// every client copies into one recording of a fixed size, so that no stack keeps its own buffers alive
	p.pcm = new Int16Array(960000); p.at = 0; p.report = { Dial: 0, Rx: [], Tx: [] }
	p.capture = b => { p.report.Rx.push([now(), b.length]); p.pcm.set(b, p.at); p.at += b.length }
	p.answered = new Promise((ok, bad) => { p.ok = ok; p.bad = bad }); p.answered.catch(() => {})
	if (zapo) {
		p.m = p.raw.voip
		p.raw.on('voip_call_incoming', async c => { try { p.id = c.callId; await p.m.acceptCall(p.id); p.ok() } catch (e) { p.bad(e) } })
		p.raw.on('voip_call_inbound_audio', ({ pcm }) => {
			const x = new Int16Array(pcm.length)
			for (let k = 0; k < x.length; k++) x[k] = Math.max(-32768, Math.min(32767, pcm[k] * 32768))
			p.capture(x)
		})
		p.send = f => p.m.feedLiveAudio(p.id, f) !== 0
		p.stop = () => p.m.endCall(p.id)
	} else {
		p.m = media.createCallManager(p.raw)
		p.m.on('incoming', o => o.accept().then(p.ok, p.bad))
		p.attach = c => {
			p.call = c
			c.receiver.subscribe().on('data', b => p.capture(new Int16Array(b.buffer, b.byteOffset, b.length / 2)))
			const player = media.createAudioPlayer()
			p.input = new PassThrough(); c.subscribe(player)
			player.play(media.createAudioResource(p.input, { inputType: media.StreamType.Raw }))
		}
		p.send = f => { p.input.write(f); return true } // false would only ask for a pause; the frame is taken
		p.stop = () => p.call.hangup()
	}
	return p
}
async function dial(a, b) {
	a.report.Dial = b.report.Dial = now()
	if (zapo) {
		a.id = await a.m.startCall({ peerJid: b.jid }); await b.answered
		for (const p of [a, b]) p.m.setExternalAudioMode(p.id, true)
	} else {
		const [ca, cb] = await Promise.all([a.m.place(b.jid), b.answered])
		a.attach(ca); b.attach(cb)
	}
}

say('started')
for (let i = 0; i < 2 * cfg.calls; i++) {
	peers.push(await within(open(i), 60000, 'login'))
	if (i % 2) for (const [from, to] of [[i - 1, i], [i, i - 1]]) {
		await peers[from].text(peers[to].jid, 'hello', '3EB0' + String(from + 1).padStart(18, '0'))
		await within(peers[to].primed, 10000, 'first message')
	}
}
if (new Set(peers.map((p) => p.jid)).size !== peers.length) throw new Error('two sessions with one account')
say('paired'); await sleep(3000)
say('dial')
await within(Promise.all(peers.filter((_, i) => i % 2 === 0).map((a, k) => dial(a, peers[2 * k + 1]))), 30000, 'answer')
say('answered')
const start = now()
for (let k = 0; ; k++) {
	const wait = start + 60 * k - now()
	if (wait > 0) await sleep(wait)
	if (k === 36) say('begin')
	if (k === frames[0].length) { say('end'); break }
	for (const [i, p] of peers.entries()) { const at = now(); p.report.Tx.push(p.send(frames[i % 2][k]) ? at : -1) }
}
await sleep(1200)
for (const [i, p] of peers.entries()) {
	writeFileSync(`${cfg.out}/out${i}.pcm`, new Uint8Array(p.pcm.buffer, 0, p.at * 2))
	writeFileSync(`${cfg.out}/out${i}.json`, JSON.stringify(p.report))
}
const g = globalThis.__guard ?? {}
say('finished', { problems: [...logs].map(([k, n]) => ({ k, n })), blocked: g.blocked ?? 0, runtime: process.versions.bun ? 'bun ' + process.versions.bun : 'node ' + process.version })
await Promise.race([Promise.allSettled(peers.filter((_, i) => i % 2 === 0).map(p => p.stop())), sleep(3000)])
process.exit(0)
