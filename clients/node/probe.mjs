// An independent client that knows nothing about the library under test: it opens
// its own socket, does the Noise handshake, registers as a new device and waits for
// the pairing code.
// usage: node probe.mjs <chat url> [every ms, 0 = once] [timeout ms]
import { createCipheriv, createDecipheriv, createHash, createPublicKey, createPrivateKey, diffieHellman, generateKeyPairSync, hkdfSync } from 'node:crypto'

const [url] = process.argv.slice(2), [every = 0, limit = 10000] = process.argv.slice(3).map(Number)
const raw = k => k.export({ type: 'spki', format: 'der' }).subarray(-32)
const pub = b => createPublicKey({ key: Buffer.concat([Buffer.from('302a300506032b656e032100', 'hex'), b]), type: 'spki', format: 'der' })
const field = (n, b) => { const h = []; for (let v of [(n << 3) | 2, b.length]) { while (v > 127) { h.push((v & 127) | 128); v >>= 7 } h.push(v) } return Buffer.concat([Buffer.from(h), b]) }
function fields(b) {
	const out = {}; let i = 0
	const varint = () => { let v = 0, s = 0, c; do { c = b[i++]; v += (c & 127) * 2 ** s; s += 7 } while (c & 128); return v }
	while (i < b.length) { const tag = varint(); if ((tag & 7) === 2) { const l = varint(); out[tag >> 3] = b.subarray(i, i + l); i += l } else varint() }
	return out
}

function login(limit = 10000) {
	const start = performance.now()
	return new Promise(done => {
		let step = 'connect', over = false, got = Buffer.alloc(0), hash, salt, key, n = 0
		const end = (ok, why) => { if (over) return; over = true; clearTimeout(timer); try { ws.close() } catch {} done({ t: Date.now(), ok, ms: +(performance.now() - start).toFixed(1), ...(ok ? {} : { step, why }) }) }
		const timer = setTimeout(() => end(false, 'timeout'), limit)
		const ws = new WebSocket(url); ws.binaryType = 'arraybuffer'
		const e = generateKeyPairSync('x25519'), s = generateKeyPairSync('x25519')
		const mixHash = b => { hash = createHash('sha256').update(hash).update(b).digest() }
		const mixKey = (mine, theirs) => { const o = Buffer.from(hkdfSync('sha256', diffieHellman({ privateKey: mine, publicKey: pub(theirs) }), salt, '', 64)); salt = o.subarray(0, 32); key = o.subarray(32); n = 0 }
		const iv = () => { const v = Buffer.alloc(12); v.writeUInt32BE(n++, 8); return v }
		const seal = b => { const c = createCipheriv('aes-256-gcm', key, iv()).setAAD(hash), o = Buffer.concat([c.update(b), c.final(), c.getAuthTag()]); mixHash(o); return o }
		const open = b => { const c = createDecipheriv('aes-256-gcm', key, iv()).setAAD(hash).setAuthTag(b.subarray(-16)), o = Buffer.concat([c.update(b.subarray(0, -16)), c.final()]); mixHash(b); return o }
		const send = (b, intro = Buffer.alloc(0)) => { const l = Buffer.from([b.length >> 16, b.length >> 8, b.length]); ws.send(Buffer.concat([intro, l, b])) }
		ws.onopen = () => {
			step = 'server hello'
			const header = Buffer.from([87, 65, 6, 3])
			hash = Buffer.from('Noise_XX_25519_AESGCM_SHA256\0\0\0\0'); salt = key = hash
			mixHash(header); mixHash(raw(e.publicKey)); send(field(2, field(1, raw(e.publicKey))), header)
		}
		ws.onerror = () => end(false, 'socket error'); ws.onclose = () => end(false, 'closed')
		ws.onmessage = m => {
			got = Buffer.concat([got, Buffer.from(m.data)])
			while (got.length >= 3) {
				const l = got.readUIntBE(0, 3); if (got.length < 3 + l) return
				const f = got.subarray(3, 3 + l); got = got.subarray(3 + l)
				if (step === 'pairing code') return end(true)
				try {
					const h = fields(fields(f)[3])
					mixHash(h[1]); mixKey(e.privateKey, h[1]); mixKey(e.privateKey, open(h[2])); open(h[3])
					const mine = seal(raw(s.publicKey)); mixKey(s.privateKey, h[1])
					step = 'pairing code'
					send(field(4, Buffer.concat([field(1, mine), field(2, seal(field(19, Buffer.alloc(0))))]))) // a ClientPayload with empty pairing data
				} catch (x) { return end(false, x.message) }
			}
		}
	})
}
const say = r => process.stdout.write(JSON.stringify(r) + '\n')
if (!every) { say(await login(limit)); process.exit(0) }
process.stdin.on('end', () => process.exit(0)).resume()
for (;;) { const r = await login(limit); say(r); await new Promise(f => setTimeout(f, every)) }
