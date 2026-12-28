// Names what tried to leave the machine. The container has no network but loopback, so nothing can.
// WhatsApp's media hosts are answered by the local server's TLS port.
const net = require('node:net'), dns = require('node:dns')
const port = +process.env.BENCH_MEDIA_PORT
const local = h => !h || h === 'localhost' || h === '::1' || /^127\./.test(h)
const media = h => /(^|\.)whatsapp\.net$/.test(h)
const g = (globalThis.__guard = { redirected: 0, redirectedHosts: {}, blocked: 0, hosts: {} })
const block = h => { g.blocked++; g.hosts[h] = (g.hosts[h] ?? 0) + 1; return Object.assign(new Error('blocked by the benchmark: ' + h), { code: 'ENETUNREACH' }) }
const redirect = h => { g.redirected++; g.redirectedHosts[h] = (g.redirectedHosts[h] ?? 0) + 1 }
const connect = net.Socket.prototype.connect
net.Socket.prototype.connect = function (...args) {
	// net.connect hands over an already normalised [options, callback] array
	const wrapped = Array.isArray(args[0]) ? args[0] : null
	let o = wrapped ? wrapped[0] : args[0]
	if (typeof o !== 'object' || o === null) o = typeof args[0] === 'string' && isNaN(args[0]) ? { path: args[0] } : { port: args[0], host: typeof args[1] === 'string' ? args[1] : undefined }
	if (o.path || local(o.host)) return connect.apply(this, args)
	if (media(o.host) && +o.port === 443) {
		redirect(o.host)
		const to = { ...o, host: '127.0.0.1', port }
		if (wrapped) { wrapped[0] = to; return connect.apply(this, args) }
		args[0] = to
		return connect.apply(this, args)
	}
	const err = block(o.host)
	process.nextTick(() => this.destroy(err))
	return this
}
const lookup = dns.lookup
dns.lookup = (h, o, cb) => { if (typeof o === 'function') { cb = o; o = {} } if (local(h)) return lookup(h, o, cb); process.nextTick(cb, block(h)) }
dns.promises.lookup = async (h, o) => { if (local(h)) return new Promise((ok, bad) => lookup(h, o ?? {}, (e, address, family) => e ? bad(e) : ok(Array.isArray(address) ? address : { address, family }))); throw block(h) }
if (process.versions.bun) {
	// Bun has its own fetch, https and WebSocket, which do not go through node:net.
	// What slips past this has no network to leave by, and the kernel counts it.
	const bare = h => String(h ?? '').replace(/^\[|\]$/g, '')
	const fetch = globalThis.fetch
	globalThis.fetch = Object.assign(function (input, init) {
		const u = new URL(typeof input === 'string' || input instanceof URL ? input : input.url)
		if (local(bare(u.hostname))) return fetch(input, init)
		if (!media(u.hostname) || u.protocol !== 'https:' || (u.port && u.port !== '443')) return Promise.reject(block(u.hostname))
		redirect(u.hostname)
		const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined)), serverName = u.hostname
		headers.set('host', serverName); u.hostname = '127.0.0.1'; u.port = String(port)
		return fetch(input instanceof Request ? new Request(u, input) : u, { ...init, headers, tls: { ...init?.tls, serverName } })
	}, fetch)
	const { EventEmitter } = require('node:events')
	for (const name of ['http', 'https']) {
		const lib = require('node:' + name), request = lib.request
		const guarded = function (...args) {
			const done = typeof args.at(-1) === 'function' ? args.pop() : undefined
			let o = {}
			for (const a of args) {
				if (typeof a === 'string' || a instanceof URL) { const u = new URL(a); o = { protocol: u.protocol, hostname: bare(u.hostname), port: u.port || undefined, path: u.pathname + u.search } }
				else if (a) o = { ...o, ...a }
			}
			const host = bare(o.hostname ?? String(o.host ?? 'localhost').replace(/:\d+$/, ''))
			if (o.socketPath || local(host)) return request.call(this, ...args, ...(done ? [done] : []))
			if (name === 'https' && media(host) && +(o.port ?? 443) === 443) {
				redirect(host)
				return request.call(this, { ...o, hostname: '127.0.0.1', host: '127.0.0.1', port, servername: host, headers: { ...o.headers, host } }, ...(done ? [done] : []))
			}
			const err = block(host), r = new EventEmitter()
			for (const k of ['write', 'setTimeout', 'setHeader', 'setNoDelay', 'flushHeaders', 'end', 'abort', 'destroy']) r[k] = () => r
			process.nextTick(() => r.emit('error', err))
			return r
		}
		lib.request = guarded
		lib.get = function (...a) { const r = guarded.apply(this, a); r.end(); return r }
	}
	require('node:module').syncBuiltinESMExports?.()
	const Socket = globalThis.WebSocket
	globalThis.WebSocket = class WebSocket extends Socket { constructor(u, ...rest) { const h = bare(new URL(u).hostname); if (!local(h)) throw block(h); super(u, ...rest) } }
}
