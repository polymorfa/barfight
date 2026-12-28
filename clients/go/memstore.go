package main

// An in-memory implementation of whatsmeow's store interfaces, for the
// `volatile` storage profile.
//
// The library ships one store implementation, `sqlstore`, so measuring
// whatsmeow through it charges the run for SQLite: statement preparation,
// serialization, and the engine's own allocations land inside the measured
// window and are reported as the client's cost. Every other client here is
// measured on `volatile` — plain in-process data structures — so the
// comparison was between storage engines as much as between libraries.
//
// This is adapter code rather than a change to the library. The store
// interfaces are public and a real consumer is free to implement them; what is
// measured through this file is still whatsmeow's protocol work, with the
// storage underneath it made comparable to what the other clients use.
//
// Nothing here persists, because nothing is supposed to: the profile's contract
// is that no state outlives the run.

import (
	"context"
	mathRand "math/rand/v2"
	"sync"
	"time"

	"go.mau.fi/util/random"
	"LIBRARY/store"
	"LIBRARY/types"
	"LIBRARY/util/keys"
	waLog "LIBRARY/util/log"
)

// One container per run. It owns the LID mappings, which whatsmeow treats as
// global rather than per-session, so a fleet shares one map the same way it
// shares one SQLite container.
type memContainer struct {
	log  waLog.Logger
	lids *memLIDStore
}

func newMemContainer(log waLog.Logger) *memContainer {
	return &memContainer{log: log, lids: &memLIDStore{
		pnForLID: make(map[string]types.JID),
		lidForPN: make(map[string]types.JID),
	}}
}

// Mirrors `sqlstore.Container.NewDevice`: the key material a device needs
// before it can pair. Generating it differently would change what the handshake
// costs, so it is generated the same way.
func (c *memContainer) NewDevice() *store.Device {
	device := &store.Device{
		Log:       c.log,
		Container: c,

		NoiseKey:       keys.NewKeyPair(),
		IdentityKey:    keys.NewKeyPair(),
		RegistrationID: mathRand.Uint32(),
		AdvSecretKey:   random.Bytes(32),
	}
	device.SignedPreKey = device.IdentityKey.CreateSignedPreKey(1)
	device.SetAllStores(newMemStore())
	device.LIDs = c.lids
	return device
}

// The device is already the live object every caller holds, so there is nothing
// to write back. `Save` is called on paths the library takes regardless of
// storage, and it must not fail.
func (c *memContainer) PutDevice(_ context.Context, _ *store.Device) error { return nil }

func (c *memContainer) DeleteDevice(_ context.Context, _ *store.Device) error { return nil }

func (c *memContainer) Close() error { return nil }

// Everything one session stores. A single mutex covers the whole struct: the
// maps are small, the critical sections are map operations, and one lock is
// easier to argue correct than twelve. `decryption` is separate because it is
// held across a caller-supplied function.
type memStore struct {
	mutex sync.Mutex

	identities map[string][32]byte
	sessions   map[string][]byte
	senderKeys map[string][]byte

	preKeys       map[uint32]*keys.PreKey
	preKeyUpload  map[uint32]bool
	nextPreKeyID  uint32
	appStateKeys  map[string]store.AppStateSyncKey
	appStateOrder []string

	appStateVersions  map[string]appStateVersion
	appStateMutations map[string]map[string][]byte

	contacts        map[types.JID]types.ContactInfo
	chatSettings    map[types.JID]types.LocalChatSettings
	wasaRootSecrets map[types.JID]types.MessageID

	msgSecrets    map[string]msgSecret
	privacyTokens map[types.JID]store.PrivacyToken
	nctSalt       []byte

	bufferedEvents map[[32]byte]*store.BufferedEvent
	outgoingEvents map[string]outgoingEvent

	// Held across `DoDecryptionTxn`'s callback. The SQL implementation runs it
	// in a transaction, which serializes concurrent decryptions; dropping that
	// serialization here would be a behaviour difference rather than a storage
	// one.
	decryption sync.Mutex
}

type appStateVersion struct {
	version uint64
	hash    [128]byte
}

type msgSecret struct {
	secret []byte
	sender types.JID
}

type outgoingEvent struct {
	format    string
	plaintext []byte
}

func newMemStore() *memStore {
	return &memStore{
		identities:        make(map[string][32]byte),
		sessions:          make(map[string][]byte),
		senderKeys:        make(map[string][]byte),
		preKeys:           make(map[uint32]*keys.PreKey),
		preKeyUpload:      make(map[uint32]bool),
		nextPreKeyID:      1,
		appStateKeys:      make(map[string]store.AppStateSyncKey),
		appStateVersions:  make(map[string]appStateVersion),
		appStateMutations: make(map[string]map[string][]byte),
		contacts:          make(map[types.JID]types.ContactInfo),
		chatSettings:      make(map[types.JID]types.LocalChatSettings),
		wasaRootSecrets:   make(map[types.JID]types.MessageID),
		msgSecrets:        make(map[string]msgSecret),
		privacyTokens:     make(map[types.JID]store.PrivacyToken),
		bufferedEvents:    make(map[[32]byte]*store.BufferedEvent),
		outgoingEvents:    make(map[string]outgoingEvent),
	}
}

// --- IdentityStore ---

func (s *memStore) PutIdentity(_ context.Context, address string, key [32]byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.identities[address] = key
	return nil
}

func (s *memStore) DeleteAllIdentities(_ context.Context, phone string) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	deleteByUserPrefix(s.identities, phone)
	return nil
}

func (s *memStore) DeleteIdentity(_ context.Context, address string) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	delete(s.identities, address)
	return nil
}

// An unknown identity is trusted, matching `sqlstore`: a first contact has
// nothing to compare against, and refusing it would break pairing.
func (s *memStore) IsTrustedIdentity(_ context.Context, address string, key [32]byte) (bool, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	existing, ok := s.identities[address]
	if !ok {
		return true, nil
	}
	return existing == key, nil
}

// --- SessionStore ---

func (s *memStore) GetSession(_ context.Context, address string) ([]byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.sessions[address], nil
}

func (s *memStore) HasSession(_ context.Context, address string) (bool, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	_, ok := s.sessions[address]
	return ok, nil
}

// Every requested address gets an entry, `nil` where there is no session yet.
// The caller derives "which peers need a prekey fetch" by walking the returned
// map, so an address omitted here is read as one that already has a session:
// the library then encrypts with a session it does not have, drops the message,
// and the peer never hears from it. The SQL store returns the same shape, and
// the two profiles have to behave identically or the storage profile would be
// changing the protocol rather than only its cost.
func (s *memStore) GetManySessions(_ context.Context, addresses []string) (map[string][]byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	found := make(map[string][]byte, len(addresses))
	for _, address := range addresses {
		found[address] = s.sessions[address]
	}
	return found, nil
}

func (s *memStore) PutSession(_ context.Context, address string, session []byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.sessions[address] = session
	return nil
}

func (s *memStore) PutManySessions(_ context.Context, sessions map[string][]byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	for address, session := range sessions {
		s.sessions[address] = session
	}
	return nil
}

func (s *memStore) DeleteAllSessions(_ context.Context, phone string) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	deleteByUserPrefix(s.sessions, phone)
	return nil
}

func (s *memStore) DeleteSession(_ context.Context, address string) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	delete(s.sessions, address)
	return nil
}

// Re-keys every session and identity from the phone number to the LID, which is
// what the SQL implementation's UPDATE does. The device suffix is preserved:
// addresses are `user.device`, and only the user part migrates.
func (s *memStore) MigratePNToLID(_ context.Context, pn, lid types.JID) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	migrateByUserPrefix(s.sessions, pn.User, lid.User)
	migrateByUserPrefix(s.identities, pn.User, lid.User)
	return nil
}

// --- PreKeyStore ---

func (s *memStore) GetOrGenPreKeys(_ context.Context, count uint32) ([]*keys.PreKey, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	unuploaded := make([]*keys.PreKey, 0, count)
	// Ascending by ID, because the caller uploads them and then marks
	// everything up to the highest ID as uploaded.
	for id := uint32(1); id < s.nextPreKeyID && uint32(len(unuploaded)) < count; id++ {
		if key, ok := s.preKeys[id]; ok && !s.preKeyUpload[id] {
			unuploaded = append(unuploaded, key)
		}
	}
	for uint32(len(unuploaded)) < count {
		unuploaded = append(unuploaded, s.generatePreKeyLocked())
	}
	return unuploaded, nil
}

func (s *memStore) GenOnePreKey(_ context.Context) (*keys.PreKey, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.generatePreKeyLocked(), nil
}

func (s *memStore) generatePreKeyLocked() *keys.PreKey {
	key := keys.NewPreKey(s.nextPreKeyID)
	s.preKeys[s.nextPreKeyID] = key
	s.nextPreKeyID++
	return key
}

func (s *memStore) GetPreKey(_ context.Context, id uint32) (*keys.PreKey, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.preKeys[id], nil
}

func (s *memStore) RemovePreKey(_ context.Context, id uint32) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	delete(s.preKeys, id)
	delete(s.preKeyUpload, id)
	return nil
}

func (s *memStore) MarkPreKeysAsUploaded(_ context.Context, upToID uint32) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	for id := range s.preKeys {
		if id <= upToID {
			s.preKeyUpload[id] = true
		}
	}
	return nil
}

func (s *memStore) UploadedPreKeyCount(_ context.Context) (int, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	count := 0
	for id := range s.preKeys {
		if s.preKeyUpload[id] {
			count++
		}
	}
	return count, nil
}

// --- SenderKeyStore ---

func (s *memStore) PutSenderKey(_ context.Context, group, user string, session []byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.senderKeys[group+"\x00"+user] = session
	return nil
}

func (s *memStore) GetSenderKey(_ context.Context, group, user string) ([]byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.senderKeys[group+"\x00"+user], nil
}

// --- AppStateSyncKeyStore ---

func (s *memStore) PutAppStateSyncKey(_ context.Context, id []byte, key store.AppStateSyncKey) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	identifier := string(id)
	// The SQL implementation keeps the newest key by timestamp; an older key
	// arriving late must not displace a newer one.
	if existing, ok := s.appStateKeys[identifier]; ok && existing.Timestamp >= key.Timestamp {
		return nil
	}
	if _, ok := s.appStateKeys[identifier]; !ok {
		s.appStateOrder = append(s.appStateOrder, identifier)
	}
	s.appStateKeys[identifier] = key
	return nil
}

func (s *memStore) GetAppStateSyncKey(_ context.Context, id []byte) (*store.AppStateSyncKey, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	key, ok := s.appStateKeys[string(id)]
	if !ok {
		return nil, nil
	}
	return &key, nil
}

func (s *memStore) GetLatestAppStateSyncKeyID(_ context.Context) ([]byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	var latest string
	var found bool
	for identifier, key := range s.appStateKeys {
		if !found || key.Timestamp > s.appStateKeys[latest].Timestamp {
			latest, found = identifier, true
		}
	}
	if !found {
		return nil, nil
	}
	return []byte(latest), nil
}

func (s *memStore) GetAllAppStateSyncKeys(_ context.Context) ([]*store.AppStateSyncKey, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	all := make([]*store.AppStateSyncKey, 0, len(s.appStateKeys))
	for _, identifier := range s.appStateOrder {
		if key, ok := s.appStateKeys[identifier]; ok {
			copied := key
			all = append(all, &copied)
		}
	}
	return all, nil
}

// --- AppStateStore ---

func (s *memStore) PutAppStateVersion(_ context.Context, name string, version uint64, hash [128]byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.appStateVersions[name] = appStateVersion{version: version, hash: hash}
	return nil
}

func (s *memStore) GetAppStateVersion(_ context.Context, name string) (uint64, [128]byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	stored, ok := s.appStateVersions[name]
	if !ok {
		return 0, [128]byte{}, nil
	}
	return stored.version, stored.hash, nil
}

func (s *memStore) DeleteAppStateVersion(_ context.Context, name string) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	delete(s.appStateVersions, name)
	delete(s.appStateMutations, name)
	return nil
}

func (s *memStore) PutAppStateMutationMACs(_ context.Context, name string, _ uint64, mutations []store.AppStateMutationMAC) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	byIndex, ok := s.appStateMutations[name]
	if !ok {
		byIndex = make(map[string][]byte, len(mutations))
		s.appStateMutations[name] = byIndex
	}
	for _, mutation := range mutations {
		byIndex[string(mutation.IndexMAC)] = mutation.ValueMAC
	}
	return nil
}

func (s *memStore) DeleteAppStateMutationMACs(_ context.Context, name string, indexMACs [][]byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	byIndex, ok := s.appStateMutations[name]
	if !ok {
		return nil
	}
	for _, indexMAC := range indexMACs {
		delete(byIndex, string(indexMAC))
	}
	return nil
}

func (s *memStore) GetAppStateMutationMAC(_ context.Context, name string, indexMAC []byte) ([]byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.appStateMutations[name][string(indexMAC)], nil
}

// --- ContactStore ---

// Reports whether the name changed and what it was, which is how the library
// decides to emit a push-name event.
func (s *memStore) PutPushName(_ context.Context, user types.JID, pushName string) (bool, string, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	contact := s.contacts[user]
	if contact.PushName == pushName {
		return false, "", nil
	}
	previous := contact.PushName
	contact.PushName = pushName
	contact.Found = true
	s.contacts[user] = contact
	return true, previous, nil
}

func (s *memStore) PutBusinessName(_ context.Context, user types.JID, businessName string) (bool, string, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	contact := s.contacts[user]
	if contact.BusinessName == businessName {
		return false, "", nil
	}
	previous := contact.BusinessName
	contact.BusinessName = businessName
	contact.Found = true
	s.contacts[user] = contact
	return true, previous, nil
}

func (s *memStore) PutContactName(_ context.Context, user types.JID, fullName, firstName string) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	contact := s.contacts[user]
	contact.FullName, contact.FirstName, contact.Found = fullName, firstName, true
	s.contacts[user] = contact
	return nil
}

func (s *memStore) PutAllContactNames(_ context.Context, contacts []store.ContactEntry) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	for _, entry := range contacts {
		contact := s.contacts[entry.JID]
		contact.FullName, contact.FirstName, contact.Found = entry.FullName, entry.FirstName, true
		s.contacts[entry.JID] = contact
	}
	return nil
}

func (s *memStore) PutManyRedactedPhones(_ context.Context, entries []store.RedactedPhoneEntry) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	for _, entry := range entries {
		contact := s.contacts[entry.JID]
		contact.RedactedPhone, contact.Found = entry.RedactedPhone, true
		s.contacts[entry.JID] = contact
	}
	return nil
}

func (s *memStore) GetContact(_ context.Context, user types.JID) (types.ContactInfo, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.contacts[user], nil
}

func (s *memStore) GetAllContacts(_ context.Context) (map[types.JID]types.ContactInfo, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	all := make(map[types.JID]types.ContactInfo, len(s.contacts))
	for jid, contact := range s.contacts {
		all[jid] = contact
	}
	return all, nil
}

// --- ChatSettingsStore ---

func (s *memStore) PutMutedUntil(_ context.Context, chat types.JID, mutedUntil time.Time) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	settings := s.chatSettings[chat]
	settings.MutedUntil, settings.Found = mutedUntil, true
	s.chatSettings[chat] = settings
	return nil
}

func (s *memStore) PutPinned(_ context.Context, chat types.JID, pinned bool) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	settings := s.chatSettings[chat]
	settings.Pinned, settings.Found = pinned, true
	s.chatSettings[chat] = settings
	return nil
}

func (s *memStore) PutArchived(_ context.Context, chat types.JID, archived bool) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	settings := s.chatSettings[chat]
	settings.Archived, settings.Found = archived, true
	s.chatSettings[chat] = settings
	return nil
}

func (s *memStore) PutWASARootSecretID(_ context.Context, chat types.JID, id types.MessageID) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.wasaRootSecrets[chat] = id
	settings := s.chatSettings[chat]
	settings.Found = true
	s.chatSettings[chat] = settings
	return nil
}

func (s *memStore) GetWASARootSecretID(_ context.Context, chat types.JID) (types.MessageID, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.wasaRootSecrets[chat], nil
}

func (s *memStore) GetChatSettings(_ context.Context, chat types.JID) (types.LocalChatSettings, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.chatSettings[chat], nil
}

// --- MsgSecretStore ---

func (s *memStore) PutMessageSecrets(_ context.Context, inserts []store.MessageSecretInsert) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	for _, insert := range inserts {
		s.msgSecrets[secretKey(insert.Chat, insert.ID)] = msgSecret{
			secret: insert.Secret,
			sender: insert.Sender,
		}
	}
	return nil
}

func (s *memStore) PutMessageSecret(_ context.Context, chat, sender types.JID, id types.MessageID, secret []byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.msgSecrets[secretKey(chat, id)] = msgSecret{secret: secret, sender: sender}
	return nil
}

func (s *memStore) GetMessageSecret(_ context.Context, chat, _ types.JID, id types.MessageID) ([]byte, types.JID, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	stored, ok := s.msgSecrets[secretKey(chat, id)]
	if !ok {
		return nil, types.EmptyJID, nil
	}
	return stored.secret, stored.sender, nil
}

func secretKey(chat types.JID, id types.MessageID) string {
	return chat.String() + "\x00" + string(id)
}

// --- PrivacyTokenStore ---

func (s *memStore) PutPrivacyTokens(_ context.Context, tokens ...store.PrivacyToken) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	for _, token := range tokens {
		s.privacyTokens[token.User] = token
	}
	return nil
}

func (s *memStore) GetPrivacyToken(_ context.Context, user types.JID) (*store.PrivacyToken, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	token, ok := s.privacyTokens[user]
	if !ok {
		return nil, nil
	}
	return &token, nil
}

func (s *memStore) DeleteExpiredPrivacyTokens(_ context.Context, cutoff time.Time) (int64, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	var deleted int64
	for user, token := range s.privacyTokens {
		if token.Timestamp.Before(cutoff) {
			delete(s.privacyTokens, user)
			deleted++
		}
	}
	return deleted, nil
}

// --- NCTSaltStore ---

func (s *memStore) PutNCTSalt(_ context.Context, salt []byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.nctSalt = salt
	return nil
}

func (s *memStore) GetNCTSalt(_ context.Context) ([]byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	return s.nctSalt, nil
}

func (s *memStore) DeleteNCTSalt(_ context.Context) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.nctSalt = nil
	return nil
}

// --- EventBuffer ---

func (s *memStore) GetBufferedEvent(_ context.Context, ciphertextHash [32]byte) (*store.BufferedEvent, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	event, ok := s.bufferedEvents[ciphertextHash]
	if !ok {
		return nil, nil
	}
	copied := *event
	return &copied, nil
}

func (s *memStore) PutBufferedEvent(_ context.Context, ciphertextHash [32]byte, plaintext []byte, serverTimestamp time.Time) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.bufferedEvents[ciphertextHash] = &store.BufferedEvent{
		Plaintext:  plaintext,
		InsertTime: time.Now(),
		ServerTime: serverTimestamp,
	}
	return nil
}

// The SQL implementation runs the callback inside a transaction, which
// serializes concurrent decryptions of the same session. That serialization is
// part of the behaviour being measured, so it is kept.
func (s *memStore) DoDecryptionTxn(ctx context.Context, fn func(context.Context) error) error {
	s.decryption.Lock()
	defer s.decryption.Unlock()
	return fn(ctx)
}

// Clears the plaintext but keeps the hash: the hash is what makes a repeated
// ciphertext recognizable as already handled, and dropping the row would let it
// be decrypted twice.
func (s *memStore) ClearBufferedEventPlaintext(_ context.Context, ciphertextHash [32]byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	if event, ok := s.bufferedEvents[ciphertextHash]; ok {
		event.Plaintext = nil
	}
	return nil
}

// The server buffers for 14 days, so anything older cannot be replayed.
func (s *memStore) DeleteOldBufferedHashes(_ context.Context) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	cutoff := time.Now().Add(-14 * 24 * time.Hour)
	for hash, event := range s.bufferedEvents {
		if event.InsertTime.Before(cutoff) {
			delete(s.bufferedEvents, hash)
		}
	}
	return nil
}

func (s *memStore) GetOutgoingEvent(_ context.Context, chatJID, altChatJID types.JID, id types.MessageID) (string, []byte, error) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	for _, jid := range []types.JID{chatJID, altChatJID} {
		if jid.IsEmpty() {
			continue
		}
		if event, ok := s.outgoingEvents[secretKey(jid, id)]; ok {
			return event.format, event.plaintext, nil
		}
	}
	return "", nil, nil
}

func (s *memStore) AddOutgoingEvent(_ context.Context, chatJID types.JID, id types.MessageID, format string, plaintext []byte) error {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.outgoingEvents[secretKey(chatJID, id)] = outgoingEvent{format: format, plaintext: plaintext}
	return nil
}

// Nothing here ages out within a run, so there is nothing to collect. Saying so
// is better than pretending to sweep.
func (s *memStore) DeleteOldOutgoingEvents(_ context.Context) error { return nil }

// --- LIDStore, shared across the fleet ---

type memLIDStore struct {
	mutex    sync.Mutex
	pnForLID map[string]types.JID
	lidForPN map[string]types.JID
}

func (l *memLIDStore) PutManyLIDMappings(_ context.Context, mappings []store.LIDMapping) error {
	l.mutex.Lock()
	defer l.mutex.Unlock()
	for _, mapping := range mappings {
		l.putLocked(mapping.LID, mapping.PN)
	}
	return nil
}

func (l *memLIDStore) PutLIDMapping(_ context.Context, lid, jid types.JID) error {
	l.mutex.Lock()
	defer l.mutex.Unlock()
	l.putLocked(lid, jid)
	return nil
}

// Keyed by the user part alone, matching the SQL schema: a mapping is between
// accounts, not between devices of an account.
func (l *memLIDStore) putLocked(lid, pn types.JID) {
	l.pnForLID[lid.User] = pn
	l.lidForPN[pn.User] = lid
}

func (l *memLIDStore) GetPNForLID(_ context.Context, lid types.JID) (types.JID, error) {
	l.mutex.Lock()
	defer l.mutex.Unlock()
	return l.pnForLID[lid.User], nil
}

func (l *memLIDStore) GetLIDForPN(_ context.Context, pn types.JID) (types.JID, error) {
	l.mutex.Lock()
	defer l.mutex.Unlock()
	return l.lidForPN[pn.User], nil
}

func (l *memLIDStore) GetManyLIDsForPNs(_ context.Context, pns []types.JID) (map[types.JID]types.JID, error) {
	l.mutex.Lock()
	defer l.mutex.Unlock()
	found := make(map[types.JID]types.JID, len(pns))
	for _, pn := range pns {
		if lid, ok := l.lidForPN[pn.User]; ok {
			found[pn] = lid
		}
	}
	return found, nil
}

// --- address helpers ---

// Signal addresses are `user.device`. Both helpers below match on the user part
// so that one device's row is never mistaken for another user whose name
// happens to start the same way.

func deleteByUserPrefix[V any](entries map[string]V, user string) {
	prefix := user + "."
	for address := range entries {
		if address == user || len(address) > len(prefix) && address[:len(prefix)] == prefix {
			delete(entries, address)
		}
	}
}

func migrateByUserPrefix[V any](entries map[string]V, from, to string) {
	prefix := from + "."
	for address, value := range entries {
		if len(address) > len(prefix) && address[:len(prefix)] == prefix {
			delete(entries, address)
			entries[to+address[len(from):]] = value
		} else if address == from {
			delete(entries, address)
			entries[to] = value
		}
	}
}

// Compile-time proof that the pieces satisfy what a device needs. Without
// these, a missing method surfaces as a failure at pairing time rather than at
// build time.
var (
	_ store.AllSessionSpecificStores = (*memStore)(nil)
	_ store.LIDStore                 = (*memLIDStore)(nil)
	_ store.DeviceContainer          = (*memContainer)(nil)
)
