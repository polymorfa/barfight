// The Node load client: opens the sessions, replays its part of the schedule and
// writes one line per send and per delivery. All judging happens in harness/analyze.py.
// usage: node --expose-gc -r ./guard.cjs client.mjs run.json
import { createHash } from 'node:crypto'
import { closeSync, createReadStream, openSync, readFileSync, writeSync } from 'node:fs'
import { monitorEventLoopDelay, performance, PerformanceObserver } from 'node:perf_hooks'
import { createInterface } from 'node:readline'
import { join } from 'node:path'
import { load, sleep } from './libs.mjs'

const cfg = JSON.parse(readFileSync(process.argv[2], 'utf8'))
const now = () => performance.timeOrigin + performance.now()
const say = o => process.stdout.write(JSON.stringify(o) + '\n')
const index = JSON.parse(readFileSync(join(cfg.pool, 'index.json'), 'utf8'))
const files = {}
for (const name in index) files[name] = readFileSync(join(cfg.pool, name + '.bin'))
const corpus = readFileSync(join(cfg.pool, 'corpus.txt'), 'utf8')
const thumb = readFileSync(join(cfg.pool, 'thumb.bin'))
const { offset, count } = cfg

// ---- raw log -------------------------------------------------------------
const fd = openSync(cfg.log, 'w')
let buf = []
const log = line => { buf.push(line) }
const flush = () => { if (buf.length) { const b = buf; buf = []; writeSync(fd, b.join('\n') + '\n') } }
setInterval(flush, 250)

// ---- payloads ------------------------------------------------------------
const stanza = id => '3EB0' + id.toString(16).toUpperCase().padStart(18, '0')
const eventOf = s => (typeof s === 'string' && s.length === 22 && s.startsWith('3EB0') ? parseInt(s.slice(4), 16) : 0)
const text = (id, size) => { const p = `#${id} ${size} `; return p + corpus.substr((id * 31) % 2048, Math.max(0, size - p.length)) }
const textOk = (id, s) => { const m = /^#(\d+) (\d+) /.exec(s ?? ''); return !!m && +m[1] === id && s === text(id, +m[2]) }
let sizes = new Uint16Array(1 << 16)
const remember = (id, size) => { if (id >= sizes.length) { const b = new Uint16Array(Math.max(id + 1, sizes.length * 2)); b.set(sizes); sizes = b } sizes[id] = size }

// ---- counters ------------------------------------------------------------
const c = { due: 0, sent: 0, done: 0, failed: 0, recv: 0, bad: 0, media: 0, mediaBad: 0, mediaDue: 0, undecryptable: 0, reads: 0, typing: 0, other: 0, opens: 0, closes: 0 }
const problems = new Map()
const short = (s, n) => String(s ?? '').replace(/\/[\w./-]{8,}/g, '/N').replace(/[\w+=-]*\d[\w+=-]{11,}|\d{4,}/g, 'N').slice(0, n) // ids and paths would make every line unique
const why = e => [e?.code, e?.message ?? e, e?.cause?.code, e?.cause?.message].filter(Boolean).join(' ').replace(/\s+/g, ' ').slice(0, 300)
const problem = (level, msg, detail) => {
	const k = `${level} | ${short(msg, 120)} | ${short(detail, 200)}`
	if (problems.has(k) || problems.size < 300) problems.set(k, (problems.get(k) ?? 0) + 1)
}
process.on('unhandledRejection', e => problem('unhandledRejection', e?.message ?? e, e?.stack?.split('\n')[1]?.trim()))
process.on('uncaughtException', e => problem('uncaughtException', e?.message ?? e, e?.stack?.split('\n')[1]?.trim()))

// ---- library -------------------------------------------------------------
const clients = new Array(count), isOpen = new Uint8Array(count), epoch = new Uint32Array(count)
const waiters = Array.from({ length: count }, () => [])
const hooks = {
	onOpen(i) { isOpen[i] = 1; c.opens++; log(`C ${offset + i} open ${now().toFixed(2)}`); const w = waiters[i]; waiters[i] = []; for (const f of w) f() },
	onClose(i, why) { if (isOpen[i]) { c.closes++; log(`C ${offset + i} close ${now().toFixed(2)} ${String(why).slice(0, 60)}`) } isOpen[i] = 0; epoch[i]++ },
	onMessage(i, m, raw) {
		const t = now(), id = eventOf(m.id)
		if (!id) { c.other++; return }
		let ok = 1
		if (m.kind === 'T' || m.kind === 'Q' || m.kind === 'E') ok = +textOk(id, m.text)
		else if (m.media) ok = +(m.text?.startsWith(`#${id} `) ?? false)
		c.recv++; if (!ok) c.bad++
		log(`R ${offset + i} ${id} ${t.toFixed(2)} ${ok} ${eventOf(m.ref)} ${m.kind}`)
		if (m.media) fetchMedia(i, id, m.text, raw)
		if ((id * 7919) % 100 < cfg.readShare * 100) { c.reads++; clients[i]?.read(raw)?.catch?.(e => problem('warn', 'read receipt failed', e?.message)) }
	},
	onUndecryptable(i, id) { c.undecryptable++; log(`U ${offset + i} ${eventOf(id)} ${now().toFixed(2)}`) },
	onLog: problem,
	async getMessage(key) { const id = eventOf(key.id); return id && sizes[id] ? { conversation: text(id, sizes[id]) } : undefined }
}
async function fetchMedia(i, id, caption, raw) {
	c.mediaDue++
	const name = caption.split(' ')[1], t0 = now()
	for (let attempt = 0; ; attempt++) {
		try {
			const data = await clients[i].download(raw)
			const t1 = now(), ok = +(createHash('sha256').update(data).digest('hex') === index[name])
			c.media++; if (!ok) c.mediaBad++
			log(`M ${offset + i} ${id} ${t1.toFixed(2)} ${(t1 - t0).toFixed(2)} ${data.length} ${ok}`)
			return
		} catch (e) {
			problem('error', 'download failed', why(e))
			if (attempt === 2) { c.media++; c.mediaBad++; log(`M ${offset + i} ${id} ${now().toFixed(2)} 0 0 0`); return }
			await sleep(500)
		}
	}
}

const open = await load(cfg, hooks).catch(e => { say({ ev: 'error', message: 'load: ' + (e?.stack ?? e) }); process.exit(2) })

// ---- schedule replay -----------------------------------------------------
let plan
const chats = new Map() // one queue per sender and chat, so a chat keeps its order
const opened = i => (isOpen[i] ? null : new Promise(r => waiters[i].push(r)))

async function perform(i, e) {
	const [id, , kind, , chat, ref, size, author] = e
	const group = chat[0] === 'g'
	const jid = group ? plan.groups[+chat.slice(1)] : plan.ids[+chat.slice(1)] + '@lid'
	const who = author >= 0 ? plan.ids[author] + '@lid' : undefined
	const k = clients[i], sid = stanza(id)
	switch (kind) {
		case 'D': case 'G': return k.text(jid, text(id, size), sid)
		case 'Q': return k.quote(jid, text(id, size), sid, stanza(ref), who)
		case 'E': return k.edit(jid, text(id, size), sid, stanza(ref))
		case 'R': return k.react(jid, '👍', sid, stanza(ref), who)
		case 'I': case 'V': case 'F': return k.media(jid, kind, files[kind + size], `#${id} ${kind}${size}`, sid, kind === 'F' ? undefined : thumb)
		case 'A': case 'X': return k.members(jid, plan.extra[+chat.slice(1)] + '@lid', kind === 'A')
	}
}
const NOT_CONNECTED = /not connected|websocket disconnected|connection (was )?(closed|lost)/i // the same words in all three clients
async function runChat(queue, i) {
	while (queue.length) {
		const { e, due } = queue[0], id = e[0], member = e[2] === 'A' || e[2] === 'X'
		for (let attempt = 1; ; attempt++) {
			if (!isOpen[i]) await opened(i)
			const at = epoch[i]
			if (attempt === 1) { log(`S ${id} ${due.toFixed(2)} ${now().toFixed(2)}`); if (!member) c.sent++ }
			try {
				await perform(i, e)
				log(`K ${id} ${now().toFixed(2)} ${attempt} ok`)
				if (!member) c.done++
				break
			} catch (err) {
				// only a send that a lost connection interrupted is tried again, with the same id
				const lost = epoch[i] !== at || !isOpen[i] || NOT_CONNECTED.test(err?.message)
				problem(lost ? 'warn' : 'error', `${member ? 'member change' : 'send'} failed${lost ? ' (connection lost)' : ''}`, why(err))
				if (lost && attempt < 8) { if (epoch[i] === at) await sleep(250 * attempt); continue }
				log(`K ${id} ${now().toFixed(2)} ${attempt} fail ${why(err)}`)
				if (!member) c.failed++
				break
			}
		}
		queue.shift()
	}
}
function dispatch(e) {
	const i = e[3] - offset, due = now()
	if (e[2] === 'T') { if (isOpen[i]) { c.typing++; clients[i].typing(plan.ids[+e[4].slice(1)] + '@lid')?.catch?.(x => problem('warn', 'typing failed', x?.message)) } return }
	if (e[2] !== 'A' && e[2] !== 'X') { c.due++; if ('DGQE'.includes(e[2])) remember(e[0], e[6]) }
	const key = e[3] + e[4]
	let q = chats.get(key)
	if (!q) chats.set(key, (q = []))
	q.push({ e, due })
	if (q.length === 1) runChat(q, i).finally(() => { if (!q.length) chats.delete(key) })
}
async function replay(path, t0) {
	// read a little ahead of the clock, so that a long schedule never sits in memory
	const rl = createInterface({ input: createReadStream(path, { highWaterMark: 1 << 16 }), crlfDelay: Infinity })
	for await (const line of rl) {
		const f = line.split('\t'), sender = +f[3]
		if (sender < offset || sender >= offset + count) continue
		const e = [+f[0], +f[1], f[2], sender, f[4], +f[5], +f[6], +f[7]]
		const wait = t0 + e[1] - now()
		if (wait > 0.5) await sleep(wait)
		if (stopped) break
		dispatch(e)
	}
	say({ ev: 'replayed', t: now() })
}
let stopped = false

// ---- measurements the process has to take itself -------------------------
let gc = { n: 0, ms: 0, max: 0, major: 0, majorMs: 0 }
new PerformanceObserver(l => { for (const e of l.getEntries()) { gc.n++; gc.ms += e.duration; gc.max = Math.max(gc.max, e.duration); if (e.detail?.kind === 4) { gc.major++; gc.majorMs += e.duration } } }).observe({ entryTypes: ['gc'] })
const RES = 5, eld = monitorEventLoopDelay({ resolution: RES }); eld.enable()
const ms = v => +Math.max(0, v / 1e6 - RES).toFixed(3)
// the longest block a second way, the same on Node and Bun: how late a 5 ms timer ran
let gap = 0, last = performance.now()
setInterval(() => { const t = performance.now(); gap = Math.max(gap, t - last - 5); last = t }, 5)
let elu = performance.eventLoopUtilization()
const mark = () => {
	const m = process.memoryUsage(), u = performance.eventLoopUtilization(elu); elu = performance.eventLoopUtilization()
	const o = { t: now(), counts: { ...c }, eventLoop: { mean: ms(eld.mean), p50: ms(eld.percentile(50)), p99: ms(eld.percentile(99)), max: ms(eld.max), utilization: +u.utilization.toFixed(4) }, gc, heapMB: m.heapUsed / 1048576, externalMB: m.external / 1048576, arrayBuffersMB: m.arrayBuffers / 1048576, rssMB: m.rss / 1048576, longestTimerGapMs: +gap.toFixed(1) }
	gap = 0; last = performance.now()
	eld.reset(); gc = { n: 0, ms: 0, max: 0, major: 0, majorMs: 0 }
	return o
}

// ---- control -------------------------------------------------------------
const lines = createInterface({ input: process.stdin })
lines.on('line', async l => {
	const q = JSON.parse(l)
	if (q.op === 'plan') { plan = q; say({ ev: 'planned' }) }
	if (q.op === 'gc') { for (let k = 0; k < 3; k++) { globalThis.gc?.(); await sleep(150) } say({ ev: 'gc', ...mark() }) }
	if (q.op === 'mark') { flush(); const m = mark(); say({ ev: 'mark', name: q.name, ...m }) }
	if (q.op === 'go' && cfg.leak && q.phase !== 'prime') fetch('https://example.org/').catch(() => {}) // proves that the guard fails the run
	if (q.op === 'go') replay(q.phase === 'prime' ? cfg.prime : cfg.main, q.t0).catch(e => { say({ ev: 'error', message: 'replay: ' + e.stack }) })
	if (q.op === 'stop') stopped = true
	if (q.op === 'finish') {
		flush(); closeSync(fd)
		const g = globalThis.__guard ?? {}
		say({ ev: 'finished', counts: c, problems: [...problems].map(([k, n]) => ({ k, n })).sort((a, b) => b.n - a.n), network: { redirected: g.redirected, redirectedHosts: g.redirectedHosts, blocked: g.blocked, hosts: g.hosts }, runtime: process.versions.bun ? 'bun ' + process.versions.bun : 'node ' + process.version })
		setTimeout(() => process.exit(0), 50)
	}
})
lines.on('close', () => process.exit(1))

say({ ev: 'started', t: now(), rssMB: process.memoryUsage().rss / 1048576 })
const t0 = now(), took = []
let next = 0
await Promise.all(Array.from({ length: Math.min(cfg.concurrency, count) }, async () => {
	while (next < count) {
		const i = next++, t = now()
		let timer
		clients[i] = await Promise.race([open(i), new Promise((_, bad) => { timer = setTimeout(() => bad(new Error('connect timeout of session ' + i)), 120000) })])
		clearTimeout(timer)
		took.push(now() - t)
	}
})).catch(e => { say({ ev: 'error', message: 'connect: ' + (e?.stack ?? e) }); process.exit(2) })
took.sort((a, b) => a - b)
say({ ev: 'ready', wallMs: now() - t0, p50Ms: took[took.length >> 1], maxMs: took.at(-1), accounts: clients.map(k => k.pn), mark: mark() })
setInterval(() => say({ ev: 'count', t: now(), ...c, open: isOpen.reduce((a, b) => a + b, 0), queued: chats.size }), 1000)
