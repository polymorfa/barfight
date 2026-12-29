// The Go call client, with meowcaller. The Dockerfile compiles this file twice: against whatsmeow and against hypermeow.
// Same contract as node/calls.mjs. The login is that of the message client (clients/go/main.go).
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	whatsmeow "LIBRARY"
	"LIBRARY/proto/waE2E"
	"LIBRARY/types/events"
	waLog "LIBRARY/util/log"
	"github.com/purpshell/meowcaller"
	"google.golang.org/protobuf/proto"
)

var cfg struct {
	Host, Control, Key, CaPem, Audio, Out string
	MediaPort, Calls                      int
}
var ctx, epoch, outMu, blocked = context.Background(), time.Now(), sync.Mutex{}, atomic.Int64{}

func stamp() float64 { return float64(time.Since(epoch)) / 1e6 }
func say(ev string, more map[string]any) {
	o := map[string]any{"ev": ev}
	for k, v := range more {
		o[k] = v
	}
	b, _ := json.Marshal(o)
	outMu.Lock()
	os.Stdout.Write(append(b, '\n'))
	outMu.Unlock()
}
func check(err error) {
	if err != nil {
		say("error", map[string]any{"message": err.Error()})
		os.Exit(2)
	}
}

// ---- known lines of the libraries --------------------------------------------
type logger struct{}

var logMu sync.Mutex
var logs = map[string]int{}

func note(level, m string, a ...any) {
	s := level + " " + fmt.Sprintf(m, a...)
	logMu.Lock()
	if len(logs) < 100 {
		logs[s[:min(200, len(s))]]++
	}
	logMu.Unlock()
}
func (logger) Warnf(m string, a ...any)  { note("warn", m, a...) }
func (logger) Errorf(m string, a ...any) { note("error", m, a...) }
func (logger) Infof(string, ...any)      {}
func (logger) Debugf(string, ...any)     {}
func (l logger) Sub(string) waLog.Logger { return l }

// ---- network: everything stays on this machine ---------------------------------
func httpClient(pool *x509.CertPool) *http.Client {
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.Proxy = nil
	dial := func(ctx context.Context, addr string) (net.Conn, error) { return (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, "tcp", addr) }
	refuse := func(host string) error { blocked.Add(1); return errors.New("blocked by the benchmark: " + host) }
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
		if !strings.HasSuffix(host, ".whatsapp.net") && host != "127.0.0.1" {
			return nil, refuse(addr)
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
	return &http.Client{Transport: t}
}

// ---- audio -----------------------------------------------------------------------
type stream struct {
	sync.Mutex
	q    chan []float32
	pcm  []int16
	Rx   [][2]float64
	Tx   []float64
	Dial float64
}

func (s *stream) ReadFrame() ([]float32, error) {
	select {
	case f := <-s.q:
		return f, nil
	default:
		return make([]float32, 960), nil
	}
}
func (s *stream) WriteFrame(f []float32) error {
	s.Lock()
	defer s.Unlock()
	s.Rx = append(s.Rx, [2]float64{stamp(), float64(len(f))})
	for _, x := range f {
		s.pcm = append(s.pcm, int16(max(-32768, min(32767, x*32768))))
	}
	return nil
}
func (s *stream) Close() error { return nil }

// ---- clients and calls -------------------------------------------------------------
type peer struct {
	c    *whatsmeow.Client
	m    *meowcaller.Client
	msg  chan bool
	call *meowcaller.Call
	s    *stream
}

func open(c *whatsmeow.Client, roots *x509.CertPool) *peer {
	c.Store.PushName = "bench"
	hc := httpClient(roots)
	c.SetPreLoginHTTPClient(hc)
	c.SetWebsocketHTTPClient(hc)
	c.SetMediaHTTPClient(hc)
	// every client copies into one recording of a fixed size, so that no stack keeps its own buffers alive
	p := &peer{c: c, m: meowcaller.NewClient(c), msg: make(chan bool, 4), s: &stream{q: make(chan []float32, 4), pcm: make([]int16, 0, 960000), Rx: make([][2]float64, 0, 3000), Tx: make([]float64, 0, 600)}}
	ready := make(chan bool, 1)
	c.AddEventHandler(func(e any) {
		switch v := e.(type) {
		case *events.Connected:
			select {
			case ready <- true:
			default:
			}
		case *events.Message:
			if v.Message.GetConversation() == "hello" {
				p.msg <- true
			}
		}
	})
	qr, err := c.GetQRChannel(ctx)
	check(err)
	go func() {
		for x := range qr {
			if x.Event != "code" {
				continue
			}
			b, _ := json.Marshal(map[string]string{"op": "link", "code": x.Code[strings.LastIndexByte(x.Code, '#')+1:]})
			r, err := http.Post(cfg.Control, "application/json", bytes.NewReader(b))
			check(err)
			r.Body.Close()
		}
	}()
	check(c.ConnectContext(ctx))
	within(ready, 60*time.Second, "login")
	return p
}
func within(c chan bool, limit time.Duration, what string) {
	select {
	case <-c:
	case <-time.After(limit):
		check(errors.New("no " + what))
	}
}
func (p *peer) attach(c *meowcaller.Call) { p.call = c; c.Play(p.s); c.Receive(p.s) }
func dial(a, b *peer) {
	ready := make(chan bool, 1)
	b.m.OnIncomingCall(func(c *meowcaller.Call) { check(c.Answer()); b.attach(c); ready <- true })
	a.s.Dial = stamp()
	b.s.Dial = a.s.Dial
	c, err := a.m.Call(ctx, b.c.Store.ID.ToNonAD().String())
	check(err)
	a.attach(c)
	within(ready, 30*time.Second, "answer")
}

func main() {
	raw, err := os.ReadFile(os.Args[1])
	check(err)
	check(json.Unmarshal(raw, &cfg))
	key, err := hex.DecodeString(cfg.Key) // the test server signs with its own key
	check(err)
	copy(whatsmeow.WACertPubKey[:], key)
	pem, err := os.ReadFile(cfg.CaPem)
	check(err)
	roots := x509.NewCertPool()
	roots.AppendCertsFromPEM(pem)
	var frames [2][][]float32
	for i := range frames {
		raw, err := os.ReadFile(fmt.Sprintf("%s%d.pcm", cfg.Audio, i))
		check(err)
		for k := 0; k+1920 <= len(raw); k += 1920 {
			f := make([]float32, 960)
			for j := range f {
				f[j] = float32(int16(binary.LittleEndian.Uint16(raw[k+2*j:]))) / 32768
			}
			frames[i] = append(frames[i], f)
		}
	}
	say("started", nil)
	container := newMemContainer(logger{})
	ps := make([]*peer, 2*cfg.Calls)
	for i := range ps {
		ps[i] = open(whatsmeow.NewClient(container.NewDevice(), logger{}), roots)
		if i%2 == 1 {
			for _, x := range [][2]*peer{{ps[i-1], ps[i]}, {ps[i], ps[i-1]}} {
				_, err := x[0].c.SendMessage(ctx, x[1].c.Store.ID.ToNonAD(), &waE2E.Message{Conversation: proto.String("hello")})
				check(err)
				within(x[1].msg, 10*time.Second, "first message")
			}
		}
	}
	own := map[string]bool{}
	for _, p := range ps {
		own[p.c.Store.ID.ToNonAD().String()] = true
	}
	if len(own) != len(ps) {
		check(errors.New("two sessions with one account"))
	}
	say("paired", nil)
	time.Sleep(3 * time.Second)
	say("dial", nil)
	var wg sync.WaitGroup
	for i := 0; i < len(ps); i += 2 {
		wg.Add(1)
		go func() { defer wg.Done(); dial(ps[i], ps[i+1]) }()
	}
	wg.Wait()
	say("answered", nil)
	start := time.Now()
	for k := 0; ; k++ {
		time.Sleep(time.Until(start.Add(time.Duration(k) * 60 * time.Millisecond)))
		if k == 36 {
			say("begin", nil)
		}
		if k == len(frames[0]) {
			say("end", nil)
			break
		}
		for i, p := range ps {
			at := stamp()
			select {
			case p.s.q <- frames[i%2][k]:
				p.s.Tx = append(p.s.Tx, at)
			default:
				p.s.Tx = append(p.s.Tx, -1)
			}
		}
	}
	time.Sleep(1200 * time.Millisecond)
	for i, p := range ps {
		p.s.Lock()
		f, err := os.Create(fmt.Sprintf("%s/out%d.pcm", cfg.Out, i))
		check(err)
		check(binary.Write(f, binary.LittleEndian, p.s.pcm))
		check(f.Close())
		raw, err := json.Marshal(p.s)
		check(err)
		check(os.WriteFile(fmt.Sprintf("%s/out%d.json", cfg.Out, i), raw, 0600))
		p.s.Unlock()
	}
	list := []map[string]any{}
	logMu.Lock()
	for k, n := range logs {
		list = append(list, map[string]any{"k": k, "n": n})
	}
	logMu.Unlock()
	say("finished", map[string]any{"problems": list, "blocked": blocked.Load(), "runtime": runtime.Version()})
	for i := 0; i < len(ps); i += 2 {
		ps[i].call.Hangup()
	}
	for _, p := range ps {
		p.c.Disconnect()
	}
}
