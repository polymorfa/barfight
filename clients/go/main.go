// The Go load client. The Dockerfile compiles this file twice: once against
// whatsmeow and once against hypermeow (only the import path differs).
// Same contract as node/client.mjs: one JSON file in, JSON lines out, commands
// on stdin, one log line per send and per delivery.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"runtime/debug"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	whatsmeow "LIBRARY"
	"LIBRARY/proto/waE2E"
	"LIBRARY/types"
	"LIBRARY/types/events"
	waLog "LIBRARY/util/log"
	"google.golang.org/protobuf/proto"
)

type config struct {
	Host, Control, Key, Prime, Main, Log, Pool, CaPem string
	MediaPort, Offset, Count, Concurrency int
	ReadShare                             float64
	Opts                                  []string
}
type command struct {
	Op, Phase, Name    string
	T0                 float64
	Ids, Groups, Extra []string
}
type event struct {
	id           int64
	at           float64
	kind         byte
	sender       int
	chat         string
	ref          int64
	size, author int
}
type job struct {
	e   event
	due float64
}
type session struct {
	cli   *whatsmeow.Client
	mu    sync.Mutex
	open  bool
	epoch int
	up    chan struct{} // closed while open
}

var cfg config
var plan command
var sessions []*session
var files = map[string][]byte{}
var sums map[string]string
var corpus, thumb = "", []byte(nil)

func now() float64 { return float64(time.Now().UnixNano()) / 1e6 }

// ---- output ---------------------------------------------------------------
var outMu sync.Mutex

func say(v map[string]any) {
	b, _ := json.Marshal(v)
	outMu.Lock()
	os.Stdout.Write(append(b, '\n'))
	outMu.Unlock()
}

var logMu sync.Mutex
var logBuf *bufio.Writer
var logFile *os.File

func line(format string, a ...any) { logMu.Lock(); fmt.Fprintf(logBuf, format, a...); logMu.Unlock() }
func flush()                       { logMu.Lock(); logBuf.Flush(); logMu.Unlock() }

type counters struct {
	Due, Sent, Done, Failed, Recv, Bad, Media, MediaBad, MediaDue, Undecryptable, Reads, Typing, Other, Opens, Closes atomic.Int64
}

var c counters

func counts() map[string]any {
	return map[string]any{"due": c.Due.Load(), "sent": c.Sent.Load(), "done": c.Done.Load(), "failed": c.Failed.Load(), "recv": c.Recv.Load(), "bad": c.Bad.Load(), "media": c.Media.Load(), "mediaBad": c.MediaBad.Load(), "mediaDue": c.MediaDue.Load(), "undecryptable": c.Undecryptable.Load(), "reads": c.Reads.Load(), "typing": c.Typing.Load(), "other": c.Other.Load(), "opens": c.Opens.Load(), "closes": c.Closes.Load()}
}

var probMu sync.Mutex
var problems = map[string]int{}
var digits = regexp.MustCompile(`\d{4,}|[0-9A-F]{16,}`)

func problem(level, msg, detail string) {
	k := level + " | " + digits.ReplaceAllString(clip(msg, 160), "N") + " | " + digits.ReplaceAllString(clip(detail, 160), "N")
	probMu.Lock()
	if _, ok := problems[k]; ok || len(problems) < 300 {
		problems[k]++
	}
	probMu.Unlock()
}
func clip(s string, n int) string {
	if len(s) > n {
		return s[:n]
	}
	return s
}

type logger struct{ module string }

var clientDebug = os.Getenv("BENCH_CLIENT_DEBUG") != ""

func (l logger) Warnf(m string, a ...any)  { problem("warn", m, fmt.Sprintf(m, a...)) }
func (l logger) Errorf(m string, a ...any) { problem("error", m, fmt.Sprintf(m, a...)) }
func (l logger) Infof(m string, a ...any)  { l.Debugf(m, a...) }
func (l logger) Debugf(m string, a ...any) {
	if clientDebug {
		fmt.Fprintf(os.Stderr, "%.2f [%s] "+m+"\n", append([]any{now(), l.module}, a...)...)
	}
}
func (l logger) Sub(m string) waLog.Logger { return logger{l.module + "/" + m} }

// ---- network: everything stays on this machine -----------------------------
var redirected, blocked atomic.Int64
var blockedHosts sync.Map

func httpClient(pool *x509.CertPool) *http.Client {
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.Proxy = nil
	dial := func(ctx context.Context, addr string) (net.Conn, error) {
		return (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, "tcp", addr)
	}
	refuse := func(host string) error {
		blocked.Add(1)
		blockedHosts.Store(host, true)
		return errors.New("blocked by the benchmark: " + host)
	}
	t.DialContext = func(ctx context.Context, _, addr string) (net.Conn, error) {
		if addr == cfg.Host {
			return dial(ctx, addr)
		}
		return nil, refuse(addr)
	}
	t.DialTLSContext = func(ctx context.Context, _, addr string) (net.Conn, error) {
		host, _, _ := net.SplitHostPort(addr)
		if host == "web.whatsapp.com" { // the chat socket: the library has no option for its address
			return dial(ctx, cfg.Host)
		}
		if strings.HasSuffix(host, ".whatsapp.net") || host == "127.0.0.1" {
			if host != "127.0.0.1" {
				redirected.Add(1)
			}
			raw, err := dial(ctx, "127.0.0.1:"+strconv.Itoa(cfg.MediaPort))
			if err != nil {
				return nil, err
			}
			s := tls.Client(raw, &tls.Config{RootCAs: pool, ServerName: host})
			if err = s.HandshakeContext(ctx); err != nil {
				raw.Close()
				return nil, err
			}
			return s, nil
		}
		return nil, refuse(addr)
	}
	return &http.Client{Transport: t}
}

// ---- payloads --------------------------------------------------------------
func stanza(id int64) string { return fmt.Sprintf("3EB0%018X", id) }
func eventOf(s string) int64 {
	if len(s) != 22 || !strings.HasPrefix(s, "3EB0") {
		return 0
	}
	v, _ := strconv.ParseInt(s[4:], 16, 64)
	return v
}
func text(id int64, size int) string {
	p := "#" + strconv.FormatInt(id, 10) + " " + strconv.Itoa(size) + " "
	if size <= len(p) {
		return p
	}
	from := int(id*31) % 2048
	return p + corpus[from:min(len(corpus), from+size-len(p))]
}
func textOk(id int64, s string) bool {
	p := strings.SplitN(s, " ", 3)
	if len(p) < 3 {
		return false
	}
	size, err := strconv.Atoi(p[1])
	return err == nil && s == text(id, size)
}

// ---- receiving -------------------------------------------------------------
func onMessage(i int, v *events.Message) {
	t := now()
	if v.Info.IsFromMe {
		return
	}
	id := eventOf(v.Info.ID)
	if id == 0 {
		c.Other.Add(1)
		return
	}
	m, kind, body, ref := v.Message, byte('T'), "", ""
	var file whatsmeow.DownloadableMessage
	if p := m.GetEditedMessage().GetMessage(); p != nil {
		m = p
	}
	switch {
	case m.GetProtocolMessage().GetEditedMessage() != nil:
		e := m.GetProtocolMessage()
		kind, ref, body = 'E', e.GetKey().GetID(), e.GetEditedMessage().GetConversation()
		if body == "" {
			body = e.GetEditedMessage().GetExtendedTextMessage().GetText()
		}
	case m.GetReactionMessage() != nil:
		kind, ref = 'R', m.GetReactionMessage().GetKey().GetID()
	case m.GetImageMessage() != nil:
		kind, body, file = 'I', m.GetImageMessage().GetCaption(), m.GetImageMessage()
	case m.GetVideoMessage() != nil:
		kind, body, file = 'V', m.GetVideoMessage().GetCaption(), m.GetVideoMessage()
	case m.GetDocumentMessage() != nil:
		kind, body, file = 'F', m.GetDocumentMessage().GetCaption(), m.GetDocumentMessage()
	case m.GetDocumentWithCaptionMessage().GetMessage().GetDocumentMessage() != nil:
		d := m.GetDocumentWithCaptionMessage().GetMessage().GetDocumentMessage()
		kind, body, file = 'F', d.GetCaption(), d
	case m.GetExtendedTextMessage() != nil:
		body, ref = m.GetExtendedTextMessage().GetText(), m.GetExtendedTextMessage().GetContextInfo().GetStanzaID()
		if ref != "" {
			kind = 'Q'
		}
	case m.Conversation != nil:
		body = m.GetConversation()
	default:
		return // sender key distribution alone, protocol messages
	}
	ok := 1
	if (kind == 'T' || kind == 'Q' || kind == 'E') && !textOk(id, body) || file != nil && !strings.HasPrefix(body, "#"+strconv.FormatInt(id, 10)+" ") {
		ok = 0
		c.Bad.Add(1)
	}
	c.Recv.Add(1)
	line("R %d %d %.2f %d %d %c\n", cfg.Offset+i, id, t, ok, eventOf(ref), kind)
	if file != nil {
		c.MediaDue.Add(1)
		go fetch(i, id, body, file)
	}
	if float64(id*7919%100) < cfg.ReadShare*100 {
		c.Reads.Add(1)
		go func() {
			if err := sessions[i].cli.MarkRead(context.Background(), []types.MessageID{v.Info.ID}, time.Now(), v.Info.Chat, v.Info.Sender); err != nil {
				problem("warn", "read receipt failed", err.Error())
			}
		}()
	}
}
func fetch(i int, id int64, caption string, file whatsmeow.DownloadableMessage) {
	name := ""
	if p := strings.Split(caption, " "); len(p) > 1 {
		name = p[1]
	}
	t0 := now()
	for attempt := 0; ; attempt++ {
		data, err := sessions[i].cli.Download(context.Background(), file)
		if err == nil {
			t1, sum, ok := now(), sha256.Sum256(data), 0
			if hex.EncodeToString(sum[:]) == sums[name] {
				ok = 1
			} else {
				c.MediaBad.Add(1)
			}
			c.Media.Add(1)
			line("M %d %d %.2f %.2f %d %d\n", cfg.Offset+i, id, t1, t1-t0, len(data), ok)
			return
		}
		problem("error", "download failed", err.Error())
		if attempt == 2 {
			c.Media.Add(1)
			c.MediaBad.Add(1)
			line("M %d %d %.2f 0 0 0\n", cfg.Offset+i, id, now())
			return
		}
		time.Sleep(500 * time.Millisecond)
	}
}

// ---- sending ---------------------------------------------------------------
func lid(user string) types.JID { return types.NewJID(user, types.HiddenUserServer) }

func perform(i int, e event) error {
	ctx, cli := context.Background(), sessions[i].cli
	group, k := e.chat[0] == 'g', 0
	k, _ = strconv.Atoi(e.chat[1:])
	var to, who types.JID
	if group {
		to, _ = types.ParseJID(plan.Groups[k])
	} else {
		to = lid(plan.Ids[k])
	}
	if e.author >= 0 {
		who = lid(plan.Ids[e.author])
	}
	extra := whatsmeow.SendRequestExtra{ID: stanza(e.id)}
	var m *waE2E.Message
	switch e.kind {
	case 'D', 'G':
		m = &waE2E.Message{Conversation: proto.String(text(e.id, e.size))}
	case 'Q':
		m = &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{Text: proto.String(text(e.id, e.size)), ContextInfo: &waE2E.ContextInfo{StanzaID: proto.String(stanza(e.ref)), Participant: proto.String(who.String()), QuotedMessage: &waE2E.Message{Conversation: proto.String("quoted")}}}}
	case 'E':
		m = cli.BuildEdit(to, stanza(e.ref), &waE2E.Message{Conversation: proto.String(text(e.id, e.size))})
	case 'R':
		m = cli.BuildReaction(to, who, stanza(e.ref), "👍")
	case 'I', 'V', 'F':
		name := string(e.kind) + strconv.Itoa(e.size)
		data, caption := files[name], "#"+strconv.FormatInt(e.id, 10)+" "+name
		kind := map[byte]whatsmeow.MediaType{'I': whatsmeow.MediaImage, 'V': whatsmeow.MediaVideo, 'F': whatsmeow.MediaDocument}[e.kind]
		up, err := cli.Upload(ctx, data, kind)
		if err != nil {
			return fmt.Errorf("upload: %w", err)
		}
		length, ts := proto.Uint64(uint64(len(data))), proto.Int64(time.Now().Unix())
		switch e.kind {
		case 'I':
			m = &waE2E.Message{ImageMessage: &waE2E.ImageMessage{URL: &up.URL, DirectPath: &up.DirectPath, MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: length, MediaKeyTimestamp: ts, Mimetype: proto.String("image/jpeg"), Caption: &caption, JPEGThumbnail: thumb, Width: proto.Uint32(640), Height: proto.Uint32(480)}}
		case 'V':
			m = &waE2E.Message{VideoMessage: &waE2E.VideoMessage{URL: &up.URL, DirectPath: &up.DirectPath, MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: length, MediaKeyTimestamp: ts, Mimetype: proto.String("video/mp4"), Caption: &caption, JPEGThumbnail: thumb, Width: proto.Uint32(640), Height: proto.Uint32(480)}}
		case 'F':
			m = &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{URL: &up.URL, DirectPath: &up.DirectPath, MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: length, MediaKeyTimestamp: ts, Mimetype: proto.String("application/pdf"), Caption: &caption, FileName: proto.String("file.pdf")}}
		}
	case 'A', 'X':
		action := whatsmeow.ParticipantChangeAdd
		if e.kind == 'X' {
			action = whatsmeow.ParticipantChangeRemove
		}
		_, err := cli.UpdateGroupParticipants(ctx, to, []types.JID{lid(plan.Extra[k])}, action)
		return err
	}
	_, err := cli.SendMessage(ctx, to, m, extra)
	return err
}

var chatMu sync.Mutex
var chats = map[string][]job{}

func (s *session) wait() int { // blocks until the session is open
	for {
		s.mu.Lock()
		open, epoch, up := s.open, s.epoch, s.up
		s.mu.Unlock()
		if open {
			return epoch
		}
		<-up
	}
}

var notConnected = regexp.MustCompile(`(?i)not connected|websocket disconnected|connection (was )?(closed|lost)`) // the same words in all three clients

func runChat(key string, i int) {
	for {
		chatMu.Lock()
		q := chats[key]
		if len(q) == 0 {
			delete(chats, key)
			chatMu.Unlock()
			return
		}
		j := q[0]
		chatMu.Unlock()
		member := j.e.kind == 'A' || j.e.kind == 'X'
		for attempt := 1; ; attempt++ {
			at := sessions[i].wait()
			if attempt == 1 {
				line("S %d %.2f %.2f\n", j.e.id, j.due, now())
				if !member {
					c.Sent.Add(1)
				}
			}
			err := perform(i, j.e)
			if err == nil {
				line("K %d %.2f %d ok\n", j.e.id, now(), attempt)
				if !member {
					c.Done.Add(1)
				}
				break
			}
			sessions[i].mu.Lock()
			same := sessions[i].epoch == at && sessions[i].open
			sessions[i].mu.Unlock()
			lost := !same || notConnected.MatchString(err.Error())
			level, what := "error", "send failed"
			if member {
				what = "member change failed"
			}
			if lost {
				level, what = "warn", what+" (connection lost)"
			}
			problem(level, what, err.Error())
			if lost && attempt < 8 { // only a send that a lost connection interrupted is tried again, with the same id
				if same { // the library has not reported the loss (yet)
					time.Sleep(time.Duration(250*attempt) * time.Millisecond)
				}
				continue
			}
			line("K %d %.2f %d fail %s\n", j.e.id, now(), attempt, clip(strings.Join(strings.Fields(err.Error()), " "), 300))
			if !member {
				c.Failed.Add(1)
			}
			break
		}
		chatMu.Lock()
		chats[key] = chats[key][1:]
		chatMu.Unlock()
	}
}
func dispatch(e event) {
	i, due := e.sender-cfg.Offset, now()
	if e.kind == 'T' {
		s := sessions[i]
		s.mu.Lock()
		open := s.open
		s.mu.Unlock()
		if open {
			c.Typing.Add(1)
			k, _ := strconv.Atoi(e.chat[1:])
			go func() {
				if err := s.cli.SendChatPresence(context.Background(), lid(plan.Ids[k]), types.ChatPresenceComposing, types.ChatPresenceMediaText); err != nil {
					problem("warn", "typing failed", err.Error())
				}
			}()
		}
		return
	}
	if e.kind != 'A' && e.kind != 'X' {
		c.Due.Add(1)
	}
	key := strconv.Itoa(e.sender) + e.chat
	chatMu.Lock()
	q, running := chats[key]
	chats[key] = append(q, job{e, due})
	chatMu.Unlock()
	if !running {
		go runChat(key, i)
	}
}

var stopped atomic.Bool

func replay(path string, t0 float64) {
	f, err := os.Open(path)
	if err != nil {
		say(map[string]any{"ev": "error", "message": err.Error()})
		return
	}
	defer f.Close()
	in := bufio.NewScanner(f)
	for in.Scan() {
		p := strings.Split(in.Text(), "\t")
		sender, _ := strconv.Atoi(p[3])
		if sender < cfg.Offset || sender >= cfg.Offset+cfg.Count {
			continue
		}
		e := event{kind: p[2][0], sender: sender, chat: p[4]}
		e.id, _ = strconv.ParseInt(p[0], 10, 64)
		e.at, _ = strconv.ParseFloat(p[1], 64)
		e.ref, _ = strconv.ParseInt(p[5], 10, 64)
		e.size, _ = strconv.Atoi(p[6])
		e.author, _ = strconv.Atoi(p[7])
		if wait := t0 + e.at - now(); wait > 0.5 {
			time.Sleep(time.Duration(wait * 1e6))
		}
		if stopped.Load() {
			break
		}
		dispatch(e)
	}
	say(map[string]any{"ev": "replayed", "t": now()})
}

// ---- measurements ----------------------------------------------------------
var lastPause uint64
var lastGC uint32

func mark(ev, name string) map[string]any {
	var m runtime.MemStats
	runtime.ReadMemStats(&m)
	o := map[string]any{"ev": ev, "name": name, "t": now(), "counts": counts(), "heapMB": float64(m.HeapAlloc) / 1048576, "sysMB": float64(m.Sys) / 1048576, "goroutines": runtime.NumGoroutine(),
		"gc": map[string]any{"n": m.NumGC - lastGC, "ms": float64(m.PauseTotalNs-lastPause) / 1e6}}
	lastPause, lastGC = m.PauseTotalNs, m.NumGC
	return o
}

func main() {
	raw, err := os.ReadFile(os.Args[1])
	check(err)
	check(json.Unmarshal(raw, &cfg))
	key, err := hex.DecodeString(cfg.Key) // the test server signs with its own key
	check(err)
	copy(whatsmeow.WACertPubKey[:], key)
	logFile, err = os.Create(cfg.Log)
	check(err)
	logBuf = bufio.NewWriterSize(logFile, 1<<20)
	go func() {
		for range time.Tick(250 * time.Millisecond) {
			flush()
		}
	}()
	b, err := os.ReadFile(filepath.Join(cfg.Pool, "index.json"))
	check(err)
	check(json.Unmarshal(b, &sums))
	for name := range sums {
		files[name], err = os.ReadFile(filepath.Join(cfg.Pool, name+".bin"))
		check(err)
	}
	b, err = os.ReadFile(filepath.Join(cfg.Pool, "corpus.txt"))
	check(err)
	corpus = string(b)
	thumb, err = os.ReadFile(filepath.Join(cfg.Pool, "thumb.bin"))
	check(err)
	pem, err := os.ReadFile(cfg.CaPem)
	check(err)
	roots := x509.NewCertPool()
	roots.AppendCertsFromPEM(pem)

	say(map[string]any{"ev": "started", "t": now()})
	container := newMemContainer(logger{})
	sessions = make([]*session, cfg.Count)
	open := func(i int) error {
		s := &session{up: make(chan struct{})}
		sessions[i] = s
		s.cli = whatsmeow.NewClient(container.NewDevice(), logger{strconv.Itoa(i)})
		hc := httpClient(roots)
		s.cli.SetWebsocketHTTPClient(hc)
		s.cli.SetPreLoginHTTPClient(hc)
		s.cli.SetMediaHTTPClient(hc)
		first := make(chan error, 1)
		closed := func(why string) {
			s.mu.Lock()
			if s.open {
				s.open = false
				s.up = make(chan struct{})
				c.Closes.Add(1)
				line("C %d close %.2f %s\n", cfg.Offset+i, now(), why)
			}
			s.epoch++
			s.mu.Unlock()
		}
		s.cli.AddEventHandler(func(e any) {
			switch v := e.(type) {
			case *events.Connected:
				if s.cli.Store.PushName == "" {
					s.cli.Store.PushName = "bench" // presence needs a name
				}
				go func() {
					if err := s.cli.SendPresence(context.Background(), types.PresenceAvailable); err != nil {
						problem("warn", "presence failed", err.Error())
					}
				}()
				if slices.Contains(cfg.Opts, "diagnose") { // the library reports this event after the upload of its keys; ask the server
					go func() {
						n, err := s.cli.DangerousInternals().GetServerPreKeyCount(context.Background())
						switch {
						case err != nil:
							problem("warn", "keys", "case: no answer about the keys")
						case n == 0:
							problem("warn", "keys", "case: no keys on the server when we count it as connected")
						default:
							problem("warn", "keys", "case: keys on the server when we count it as connected")
						}
					}()
				}
				s.mu.Lock()
				if !s.open {
					s.open = true
					c.Opens.Add(1)
					line("C %d open %.2f\n", cfg.Offset+i, now())
					close(s.up)
				}
				s.mu.Unlock()
				select {
				case first <- nil:
				default:
				}
			case *events.Disconnected:
				closed("disconnected")
			case *events.StreamReplaced:
				closed("replaced")
			case *events.LoggedOut:
				problem("error", "logged out", v.Reason.String())
				closed("logged out")
			case *events.Message:
				onMessage(i, v)
			case *events.UndecryptableMessage:
				c.Undecryptable.Add(1)
				line("U %d %d %.2f\n", cfg.Offset+i, eventOf(v.Info.ID), now())
			}
		})
		qr, err := s.cli.GetQRChannel(context.Background())
		if err != nil {
			return err
		}
		go func() {
			for it := range qr {
				if it.Event == "code" {
					code := it.Code[strings.LastIndexByte(it.Code, '#')+1:]
					if r, err := http.Post(cfg.Control, "application/json", bytes.NewReader(linkRequest(code))); err != nil {
						problem("error", "link", err.Error())
					} else {
						r.Body.Close()
					}
				}
			}
		}()
		if err := s.cli.ConnectContext(context.Background()); err != nil {
			return err
		}
		select {
		case err := <-first:
			return err
		case <-time.After(120 * time.Second):
			return fmt.Errorf("connect timeout of session %d", i)
		}
	}
	t0, took := now(), make([]float64, cfg.Count)
	var next atomic.Int64
	var wg sync.WaitGroup
	for w := 0; w < min(cfg.Concurrency, cfg.Count); w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				i := int(next.Add(1)) - 1
				if i >= cfg.Count {
					return
				}
				t := now()
				if err := open(i); err != nil {
					say(map[string]any{"ev": "error", "message": "connect: " + err.Error()})
					os.Exit(2)
				}
				took[i] = now() - t
			}
		}()
	}
	wg.Wait()
	accounts := make([]string, cfg.Count)
	for i, s := range sessions {
		accounts[i] = s.cli.Store.ID.String()
	}
	sort.Float64s(took)
	say(map[string]any{"ev": "ready", "wallMs": now() - t0, "p50Ms": took[len(took)/2], "maxMs": took[len(took)-1], "accounts": accounts, "mark": mark("", "")})
	go func() {
		for range time.Tick(time.Second) {
			o := counts()
			o["ev"], o["t"] = "count", now()
			open := 0
			for _, s := range sessions {
				s.mu.Lock()
				if s.open {
					open++
				}
				s.mu.Unlock()
			}
			chatMu.Lock()
			o["queued"] = len(chats)
			chatMu.Unlock()
			o["open"] = open
			say(o)
		}
	}()
	in := bufio.NewScanner(os.Stdin)
	in.Buffer(nil, 1<<26)
	for in.Scan() {
		var q command
		check(json.Unmarshal(in.Bytes(), &q))
		switch q.Op {
		case "plan":
			plan = q
			say(map[string]any{"ev": "planned"})
		case "gc":
			runtime.GC()
			debug.FreeOSMemory()
			time.Sleep(450 * time.Millisecond)
			say(mark("gc", ""))
		case "mark":
			flush()
			say(mark("mark", q.Name))
		case "go":
			path := cfg.Main
			if q.Phase == "prime" {
				path = cfg.Prime
			}
			go replay(path, q.T0)
		case "stop":
			stopped.Store(true)
		case "finish":
			flush()
			logFile.Close()
			list := []map[string]any{}
			probMu.Lock()
			for k, n := range problems {
				list = append(list, map[string]any{"k": k, "n": n})
			}
			probMu.Unlock()
			sort.Slice(list, func(a, b int) bool { return list[a]["n"].(int) > list[b]["n"].(int) })
			hosts := map[string]int{}
			blockedHosts.Range(func(k, _ any) bool { hosts[k.(string)] = 1; return true })
			say(map[string]any{"ev": "finished", "counts": counts(), "problems": list, "network": map[string]any{"redirected": redirected.Load(), "blocked": blocked.Load(), "hosts": hosts}, "runtime": runtime.Version()})
			os.Exit(0)
		}
	}
	os.Exit(1)
}
func linkRequest(code string) []byte {
	b, _ := json.Marshal(map[string]string{"op": "link", "code": code})
	return b
}
func check(err error) {
	if err != nil {
		say(map[string]any{"ev": "error", "message": err.Error()})
		os.Exit(2)
	}
}
