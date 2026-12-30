// One adapter per library. Each turns the library's own API into the same small
// set of operations; none of them adds behaviour the library does not have.
//
// Ready, the same rule for all clients: a session counts as connected when it is
// logged in and the server holds its keys, so that others can write to it.
// Baileys uploads its keys before it reports 'open'. zapo reports 'open' first,
// so its adapter also waits for the upload.
import { mkdirSync } from 'node:fs'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

export const sleep = ms => new Promise(r => setTimeout(r, ms))

const MIME = { I: 'image/jpeg', V: 'video/mp4', F: 'application/pdf' }
const TYPE = { I: 'image', V: 'video', F: 'document' }

function makeLogger(h, more) {
	// Baileys logs (object, text), zapo logs (text, object)
	const note = (level, a, b) => {
		const [o, m] = typeof a === 'string' ? [b, a] : [a, b]
		const d = o?.err ?? o?.error ?? o
		h.onLog(level, m ?? '', typeof d === 'string' ? d : (d?.message ?? o?.message ?? o?.reason ?? o?.trace?.split?.('\n')[0] ?? ''))
	}
	const l = { level: 'warn', trace() {}, debug() {}, info() {}, warn: (o, m) => note('warn', o, m), error: (o, m) => note('error', o, m), fatal: (o, m) => note('error', o, m) }
	if (more) l.debug = (a, b) => { const m = typeof a === 'string' ? a : b; if (/retry|resend/i.test(m ?? '')) { const o = typeof a === 'string' ? b : a; h.onLog('debug', m, o?.reason ?? o?.message ?? '') } } // only with --diagnose
	l.child = () => l
	return l
}

/**
 * Only with --diagnose: puts zapo's refused repeats, missing keys and unreadable
 * messages into a few fixed groups, by when things happened. Writes no ids.
 */
export function zapoDiagnosis(base, now = Date.now) {
	const sent = new Map(), keys = new Set(), skipped = new Set(), who = new Map() // message -> time of confirmation, clients with uploaded keys, devices a sender left out, address -> client
	const user = j => String(j ?? '').split('@')[0].split(':')[0]
	const phone = j => !/:[1-9]/.test(String(j ?? '').split('@')[0])
	const of = (i, bound = {}) => {
		const see = (level, m, o = {}) => {
			const x = { ...bound, ...o }
			if (m === 'uploaded prekeys to server') keys.add(i)
			else if (m === 'message publish attempt') { if (!sent.has(x.id)) sent.set(x.id, 0) }
			else if (m === 'message publish acknowledged' || m === 'message publish acknowledged after retry') sent.set(x.id, now())
			else if (m === 'retry request ignored: outbound message not found') {
				const t = sent.get(x.originalMsgId)
				return base.warn(m, { message: t === undefined ? 'case: never sent' : !t ? 'case: before the confirmation' : now() - t < 60000 ? 'case: within 60 s of the confirmation' : 'case: over 60 s after the confirmation' })
			} else if (m === 'signal batch key fetch returned targets without bundle') {
				for (const { jid } of x.sample ?? []) { skipped.add(user(jid)); const k = who.get(user(jid)); base.warn(m, { message: phone(jid) ? 'case: phone' : k === undefined ? 'case: unknown device' : keys.has(k) ? 'case: keys were uploaded' : 'case: keys were not uploaded yet' }) }
				return
			} else if (m === 'failed to decrypt incoming message') base.warn('decrypt', { message: [...who].some(([u, k]) => k === i && skipped.has(u)) ? 'case: device was left out before' : 'case: device was never left out' })
			if (level === 'warn' || level === 'error') base[level](m, o)
			else if (/retry|resend/i.test(m)) base.debug(m, o)
		}
		const l = { level: 'trace', child: b => of(i, { ...bound, ...b }) }
		for (const level of ['trace', 'debug', 'info', 'warn', 'error']) l[level] = (m, o) => see(level, m, o)
		return l
	}
	return { of, known: (i, ...jids) => { for (const j of jids) if (j) who.set(user(j), i) } }
}

/** The parts of a decrypted message the harness looks at, from the shared protobuf shape. */
function read(id, message, out) {
	const m = message.ephemeralMessage?.message ?? message.deviceSentMessage?.message ?? message
	const edit = m.protocolMessage?.editedMessage ?? m.editedMessage?.message?.protocolMessage?.editedMessage
	if (edit) return out({ id, kind: 'E', text: edit.conversation ?? edit.extendedTextMessage?.text, ref: (m.protocolMessage ?? m.editedMessage.message.protocolMessage).key?.id })
	if (m.reactionMessage) return out({ id, kind: 'R', text: m.reactionMessage.text, ref: m.reactionMessage.key?.id })
	const media = m.imageMessage ? 'I' : m.videoMessage ? 'V' : m.documentMessage || m.documentWithCaptionMessage ? 'F' : null
	if (media) return out({ id, kind: media, text: (m.imageMessage ?? m.videoMessage ?? m.documentMessage ?? m.documentWithCaptionMessage.message.documentMessage).caption, media: true })
	const text = m.conversation ?? m.extendedTextMessage?.text
	if (text == null) return
	const ref = m.extendedTextMessage?.contextInfo?.stanzaId
	out({ id, kind: ref ? 'Q' : 'T', text, ref })
}

/** Only with --diagnose: asks the server right away how many keys it holds for this session. */
const checkKeys = (h, when, ask) => ask({ tag: 'iq', attrs: { to: '@s.whatsapp.net', type: 'get', xmlns: 'encrypt' }, content: [{ tag: 'count', attrs: {} }] })
	.then(r => h.onLog('warn', 'keys', `case: ${+(r.content?.find?.(n => n.tag === 'count')?.attrs.value ?? 0) > 0 ? 'keys' : 'no keys'} on the server ${when}`), () => h.onLog('warn', 'keys', 'case: no answer about the keys'))

/** Calls back once zapo has noted in its store that the server holds the keys of a session. */
export function watchKeys(store) {
	const held = new Set(), waiting = new Map()
	return {
		store: { ...store, session(id) {
			const s = store.session(id), keys = s.preKey
			const preKey = Object.create(keys, { setServerHasPreKeys: { value: async v => { // all other calls go straight to the store
				await keys.setServerHasPreKeys(v)
				if (!v) return void held.delete(id)
				held.add(id)
				const f = waiting.get(id)
				waiting.delete(id); f?.()
			} } })
			return Object.create(s, { preKey: { value: preKey } })
		} },
		then: (id, f) => { if (held.has(id)) f(); else waiting.set(id, f) },
		cancel: id => waiting.delete(id)
	}
}

export async function load(cfg, h) {
	const log = makeLogger(h, cfg.opts.includes('diagnose'))
	const scan = code => fetch(cfg.control, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ op: 'link', code }) }).then(r => { if (!r.ok) throw new Error('link ' + r.status) })
	return cfg.kind === 'zapo' ? zapo(cfg, h, log, scan) : baileys(cfg, h, log, scan)
}

async function zapo(cfg, h, log, scan) {
	const m = await import(pathToFileURL(join(cfg.path, 'dist/esm/index.js')).href)
	let mk = () => m.createStore({})
	if (cfg.opts.includes('sqlite')) {
		const { createSqliteStore } = await import(pathToFileURL(join(cfg.sqlitePath, 'dist/index.js')).href)
		mkdirSync(cfg.tmp, { recursive: true })
		const p = Object.fromEntries(['auth', 'signal', 'preKey', 'session', 'identity', 'senderKey', 'appState', 'privacyToken'].map(k => [k, 'sqlite']))
		Object.assign(p, { messages: 'memory', threads: 'memory', contacts: 'memory' }) // Baileys does not store these either
		const store = m.createStore({ backends: { sqlite: createSqliteStore({ path: join(cfg.tmp, 'zapo.sqlite') }) }, providers: p })
		mk = () => store
	}
	const root = Buffer.from(cfg.key, 'hex') // the test server signs with its own key
	const diag = cfg.opts.includes('diagnose') ? zapoDiagnosis(log) : null
	return i => new Promise((ok, bad) => {
		const id = 's' + i, keys = watchKeys(mk())
		const c = new m.WaClient({ store: keys.store, sessionId: id, chatSocketUrls: [cfg.url], testHooks: { noiseRootCa: { publicKey: new Uint8Array(root), serial: 0 } } }, diag ? diag.of(i) : log)
		let scanned, first = true, dead = false
		const connect = () => { if (!dead) c.connect().catch(e => { if (first) bad(e); else { h.onLog('warn', 'reconnect', e?.message); setTimeout(connect, 500) } }) }
		c.on('auth_qr', ({ qr }) => { if (scanned !== qr) { scanned = qr; scan(qr).catch(bad) } })
		c.on('connection', e => {
			if (e.status === 'open') {
				c.presence.send('available').catch(e => h.onLog('warn', 'presence', e?.message))
				diag?.known(i, c.getCredentials()?.meJid, c.getCredentials()?.meLid)
				if (diag && first) checkKeys(h, 'when the library says connected', n => c.lowlevel.query(n))
				keys.then(id, () => {
					h.onOpen(i)
					if (!first) return
					first = false
					if (diag) checkKeys(h, 'when we count it as connected', n => c.lowlevel.query(n))
					ok({ raw: c, pn: c.getCredentials()?.meJid, ...ops })
				})
			} else if (e.status === 'close' && !first) {
				keys.cancel(id)
				h.onClose(i, e.reason ?? '')
				if (e.isLogout) { dead = true; h.onLog('error', 'logged out', String(e.reason)) } else setTimeout(connect, 0)
			} else if (e.status === 'close') { keys.cancel(id); h.onClose(i, e.reason ?? '') }
		})
		c.on('message', e => { if (!e.key.fromMe && e.message) read(e.key.id, e.message, x => h.onMessage(i, x, e)) })
		c.on('message_unavailable', e => h.onUndecryptable(i, e.key?.id ?? e.stanzaId))
		c.on('debug_unhandled_stanza', e => { if (e.reason?.startsWith('message.decrypt_failed')) h.onUndecryptable(i, e.stanzaId) }) // the only event for a message it could not decrypt
		const key = (chat, ref, author, fromMe) => ({ remoteJid: chat, id: ref, fromMe, ...(chat.endsWith('@g.us') ? { participant: author } : {}) })
		const ops = {
			text: (chat, text, id) => c.message.send(chat, { type: 'text', text }, { id }),
			quote: (chat, text, id, ref, author) => c.message.send(chat, { type: 'text', text }, { id, quote: { ...key(chat, ref, author, false), message: { conversation: 'quoted' } } }),
			react: (chat, emoji, id, ref, author) => c.message.send(chat, { type: 'reaction', emoji, target: key(chat, ref, author, false) }, { id }),
			edit: (chat, text, id, ref) => c.message.send(chat, { protocolMessage: { key: { remoteJid: chat, fromMe: true, id: ref }, type: 14, editedMessage: { conversation: text }, timestampMs: Date.now() } }, { id }),
			media: (chat, kind, data, caption, id, thumb) => c.message.send(chat, { type: TYPE[kind], media: data, mimetype: MIME[kind], caption, jpegThumbnail: thumb, ...(kind === 'F' ? { fileName: 'file.pdf' } : { width: 640, height: 480 }) }, { id }),
			download: raw => c.message.downloadBytes(raw),
			typing: chat => c.presence.sendChatstate(chat, { state: 'composing' }),
			read: raw => c.message.sendReceipt(raw, { type: 'read' }),
			members: (group, who, add) => add ? c.group.addParticipants(group, [who]) : c.group.removeParticipants(group, [who])
		}
		connect()
	})
}

async function baileys(cfg, h, log, scan) {
	const m = await import(pathToFileURL(join(cfg.path, 'lib/index.js')).href)
	if (m.WA_CERT_DETAILS?.PUBLIC_KEY) { m.WA_CERT_DETAILS.PUBLIC_KEY = Buffer.from(cfg.key, 'hex'); m.WA_CERT_DETAILS.SERIAL = 0 }
	const make = m.makeWASocket ?? m.default
	const secrets = cfg.opts.includes('fewer-secrets') ? { persistAllMessageSecrets: false } : {}
	if (secrets.persistAllMessageSecrets === false && m.DEFAULT_CONNECTION_CONFIG?.persistAllMessageSecrets !== true) throw new Error('this version has no persistAllMessageSecrets')
	return async i => {
		let creds, save = () => {}, keys
		if (cfg.opts.includes('sqlite')) {
			mkdirSync(cfg.tmp, { recursive: true })
			const st = await m.useSqliteAuthState({ dbPath: join(cfg.tmp, 's' + i + '.db') })
			creds = st.state.creds; keys = st.state.keys; save = st.saveCreds
		} else {
			creds = m.initAuthCreds()
			const store = new Map()
			keys = {
				get: async (t, ids) => { const o = {}, b = store.get(t); for (const id of ids) { const v = b?.get(id); if (v != null) o[id] = v } return o },
				set: async d => { for (const t in d) { let b = store.get(t); if (!b) store.set(t, b = new Map()); for (const id in d[t]) d[t][id] == null ? b.delete(id) : b.set(id, d[t][id]) } },
				clear: async () => store.clear()
			}
		}
		if (!creds.registrationId) creds.registrationId = 1 + i // some releases can draw 0
		const cached = m.makeCacheableSignalKeyStore(keys, log)
		const groups = new Map()
		let sock
		const ops = {
			text: (chat, text, id) => sock.sendMessage(chat, { text }, { messageId: id }),
			quote: (chat, text, id, ref, author) => sock.sendMessage(chat, { text }, { messageId: id, quoted: { key: { remoteJid: chat, id: ref, fromMe: false, participant: chat.endsWith('@g.us') ? author : undefined }, message: { conversation: 'quoted' } } }),
			react: (chat, emoji, id, ref, author) => sock.sendMessage(chat, { react: { text: emoji, key: { remoteJid: chat, id: ref, fromMe: false, participant: chat.endsWith('@g.us') ? author : undefined } } }, { messageId: id }),
			edit: (chat, text, id, ref) => sock.sendMessage(chat, { text, edit: { remoteJid: chat, id: ref, fromMe: true } }, { messageId: id }),
			media: (chat, kind, data, caption, id, thumb) => sock.sendMessage(chat, { [TYPE[kind]]: data, mimetype: MIME[kind], caption, jpegThumbnail: thumb, ...(kind === 'F' ? { fileName: 'file.pdf' } : { width: 640, height: 480 }) }, { messageId: id }),
			download: raw => typeof sock.downloadMediaMessage === 'function' ? sock.downloadMediaMessage(raw, 'buffer', {}) : m.downloadMediaMessage(raw, 'buffer', {}, { logger: log, reuploadRequest: sock.updateMediaMessage }),
			typing: chat => sock.sendPresenceUpdate('composing', chat),
			read: raw => sock.readMessages([raw.key]),
			members: async (group, who, add) => { await sock.groupParticipantsUpdate(group, [who], add ? 'add' : 'remove'); groups.delete(group) }
		}
		return new Promise((ok, bad) => {
			let scanned, first = true, dead = false
			const start = () => {
				if (dead) return
				const s = make({
					auth: { creds, keys: cached }, waWebSocketUrl: cfg.url, logger: log, getMessage: h.getMessage, ...secrets,
					...(cfg.opts.includes('gcache') ? { cachedGroupMetadata: async jid => { let g = groups.get(jid); if (!g) groups.set(jid, g = await s.groupMetadata(jid)); return g } } : {})
				})
				s.ev.on('creds.update', u => { Object.assign(creds, u); return save() })
				s.ev.on('connection.update', u => {
					if (u.qr && scanned !== u.qr) { scanned = u.qr; scan(u.qr).catch(bad) }
					if (u.connection === 'open') {
						sock = s
						h.onOpen(i)
						if (first && cfg.opts.includes('diagnose')) checkKeys(h, 'when we count it as connected', n => s.query({ ...n, attrs: { ...n.attrs, id: s.generateMessageTag() } }))
						if (first) { first = false; ok({ raw: s, pn: creds.me.id, lid: creds.me.lid, current: () => sock, ...ops }) }
					}
					if (u.connection === 'close') {
						const code = u.lastDisconnect?.error?.output?.statusCode
						h.onClose(i, u.lastDisconnect?.error?.message ?? '')
						if (code === m.DisconnectReason.loggedOut) { dead = true; h.onLog('error', 'logged out', ''); if (first) bad(new Error('logged out')) } else start()
					}
				})
				s.ev.on('group-participants.update', u => groups.delete(u.id))
				s.ev.on('messages.upsert', e => {
					for (const x of e.messages) {
						if (x.key.fromMe) continue
						if (x.messageStubType === m.WAMessageStubType.CIPHERTEXT) h.onUndecryptable(i, x.key.id)
						else if (x.message) read(x.key.id, x.message, y => h.onMessage(i, y, x))
					}
				})
			}
			start()
		})
	}
}
