// Everything a session needs to go on after a restart is in the database. zapo's archive of messages, chats and contacts stays off,
// as it is without a database: that is its default, and the other libraries do not keep one either.
export const providers = {
	...Object.fromEntries(['auth', 'signal', 'preKey', 'session', 'identity', 'senderKey', 'appState', 'privacyToken'].map(k => [k, 'sql'])),
	messages: 'none', threads: 'none', contacts: 'none'
}
