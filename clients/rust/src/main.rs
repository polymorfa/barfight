// The Rust load client. Same contract as node/client.mjs: one JSON file in, JSON
// lines out, commands on stdin, one log line per send and per delivery.
use std::{
    collections::{HashMap, VecDeque},
    fmt::Write as _,
    io::{BufRead, BufWriter, Read, Write},
    net::{SocketAddr, TcpStream},
    sync::{Arc, Mutex, OnceLock, RwLock, atomic::{AtomicBool, AtomicI64, Ordering::Relaxed}},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use wacore::{download::MediaType, store::InMemoryBackend, types::events::{Event, EventKind}};
use waproto::{protobuf::MessageField, whatsapp as wa};
use whatsapp_rust::{Client, EditOptions, Jid, MessageId, SendOptions, SendRequest, StanzaId, TokioRuntime, bot::Bot, media, upload::UploadOptions};
use whatsapp_rust_tokio_transport::TokioWebSocketTransportFactory;
use whatsapp_rust_ureq_http_client::UreqHttpClient;

type AnyError = Box<dyn std::error::Error + Send + Sync>;

struct Config {
    url: String, control: String, media_port: u16, prime: String, main: String,
    offset: usize, count: usize, concurrency: usize, read_share: f64, diagnose: bool,
    files: HashMap<String, Vec<u8>>, sums: HashMap<String, String>, corpus: String, thumb: Vec<u8>, roots: ureq::tls::RootCerts,
}
#[derive(Default)]
struct Plan { ids: Vec<Jid>, groups: Vec<Jid>, extra: Vec<Jid> }
#[derive(Clone)]
struct Item { id: i64, at: f64, kind: u8, sender: usize, chat: String, r#ref: i64, size: usize, author: i64 }
struct Session { client: OnceLock<Arc<Client>>, open: tokio::sync::watch::Sender<(bool, u64)> }
struct State {
    cfg: Config, plan: RwLock<Arc<Plan>>, sessions: Vec<Session>, chats: Mutex<HashMap<String, VecDeque<(Item, f64)>>>,
    log: Mutex<BufWriter<std::fs::File>>, stopped: AtomicBool, c: Counters,
}
macro_rules! counters { ($($n:ident $k:literal),*) => {
    #[derive(Default)] struct Counters { $($n: AtomicI64),* }
    impl Counters { fn json(&self) -> Value { json!({ $($k: self.$n.load(Relaxed)),* }) } }
} }
counters!(due "due", sent "sent", done "done", failed "failed", recv "recv", bad "bad", media "media", media_bad "mediaBad", media_due "mediaDue", undecryptable "undecryptable", reads "reads", typing "typing", other "other", opens "opens", closes "closes");
fn inc(c: &AtomicI64) { c.fetch_add(1, Relaxed); }
fn now() -> f64 { SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos() as f64 / 1e6 }
fn say(v: Value) { let mut s = v.to_string(); s.push('\n'); let mut o = std::io::stdout().lock(); let _ = o.write_all(s.as_bytes()); let _ = o.flush(); }

// ---- problems --------------------------------------------------------------
static PROBLEMS: Mutex<Option<HashMap<String, i64>>> = Mutex::new(None);
fn problem(level: &str, msg: &str, detail: &str) {
    let mut k = format!("{level} | {msg} | ");
    let (mut run, mut n) = (String::new(), 0);
    for ch in detail.chars().chain(std::iter::once(' ')) { // long numbers and ids would make every line unique
        if ch.is_ascii_hexdigit() { run.push(ch); continue }
        if run.len() > 3 && run.bytes().any(|b| b.is_ascii_digit()) { k.push('N') } else { k.push_str(&run) }
        run.clear(); k.push(ch); n += 1;
        if n > 200 || k.len() > 300 { break }
    }
    let mut g = PROBLEMS.lock().unwrap(); let m = g.get_or_insert_default();
    if m.contains_key(&k) || m.len() < 300 { *m.entry(k).or_default() += 1 }
}
struct Log;
impl log::Log for Log {
    fn enabled(&self, m: &log::Metadata) -> bool { m.level() <= log::Level::Warn }
    fn log(&self, r: &log::Record) { if self.enabled(r.metadata()) { problem(if r.level() == log::Level::Error { "error" } else { "warn" }, r.target(), &r.args().to_string()) } }
    fn flush(&self) {}
}

// ---- network: everything stays on this machine ------------------------------
static REDIRECTED: AtomicI64 = AtomicI64::new(0);
static BLOCKED: AtomicI64 = AtomicI64::new(0);
static HOSTS: Mutex<Vec<String>> = Mutex::new(Vec::new());
#[derive(Debug)]
struct LocalOnly(u16);
impl ureq::unversioned::resolver::Resolver for LocalOnly {
    fn resolve(&self, uri: &ureq::http::Uri, _: &ureq::config::Config, _: ureq::unversioned::transport::NextTimeout) -> Result<ureq::unversioned::resolver::ResolvedSocketAddrs, ureq::Error> {
        let host = uri.host().unwrap_or_default();
        if !(host.ends_with(".whatsapp.net") || host == "127.0.0.1") {
            BLOCKED.fetch_add(1, Relaxed); HOSTS.lock().unwrap().push(host.into());
            return Err(ureq::Error::HostNotFound);
        }
        if host != "127.0.0.1" { REDIRECTED.fetch_add(1, Relaxed); }
        let mut out = self.empty(); out.push(SocketAddr::from(([127, 0, 0, 1], self.0))); Ok(out)
    }
}
/// The library's own agent settings, plus the local certificate and resolver.
fn http_client(cfg: &Config) -> UreqHttpClient {
    let config = ureq::Agent::config_builder()
        .input_buffer_size(16 * 1024).output_buffer_size(16 * 1024).max_idle_connections(3).max_idle_connections_per_host(2)
        .timeout_connect(Some(Duration::from_secs(10)))
        .tls_config(UreqHttpClient::tls_config_builder().root_certs(cfg.roots.clone()).build()).build();
    UreqHttpClient::with_agent(ureq::Agent::with_parts(config, ureq::unversioned::transport::DefaultConnector::default(), LocalOnly(cfg.media_port)))
}
fn scan(control: &str, qr: &str) -> std::io::Result<()> {
    let (host, path) = control.trim_start_matches("http://").split_once('/').map(|(h, p)| (h, format!("/{p}"))).unwrap_or((control, "/".into()));
    let mut s = TcpStream::connect(host)?;
    let body = json!({ "op": "link", "code": qr }).to_string();
    write!(s, "POST {path} HTTP/1.1\r\nhost: {host}\r\ncontent-type: application/json\r\nconnection: close\r\ncontent-length: {}\r\n\r\n{body}", body.len())?;
    let mut o = String::new(); s.read_to_string(&mut o)?;
    if o.starts_with("HTTP/1.1 200") { Ok(()) } else { Err(std::io::Error::other(o.lines().next().unwrap_or("no answer").to_string())) }
}

// ---- payloads ----------------------------------------------------------------
fn stanza(id: i64) -> String { format!("3EB0{id:018X}") }
fn event_of(s: &str) -> i64 { if s.len() == 22 && s.starts_with("3EB0") { i64::from_str_radix(&s[4..], 16).unwrap_or(0) } else { 0 } }
impl State {
    fn text(&self, id: i64, size: usize) -> String {
        let mut p = format!("#{id} {size} ");
        if size > p.len() { let from = (id * 31 % 2048) as usize; let end = (from + size - p.len()).min(self.cfg.corpus.len()); p.push_str(&self.cfg.corpus[from..end]) }
        p
    }
    fn text_ok(&self, id: i64, s: &str) -> bool { s.split(' ').nth(1).and_then(|x| x.parse().ok()).is_some_and(|size| s == self.text(id, size)) }
    fn line(&self, args: std::fmt::Arguments) { let _ = writeln!(self.log.lock().unwrap(), "{args}"); }
    fn flush(&self) { let _ = self.log.lock().unwrap().flush(); }
}

// ---- receiving -----------------------------------------------------------------
enum File { Image(Arc<wa::Message>), Video(Arc<wa::Message>), Document(Arc<wa::Message>) }
fn on_message(st: &Arc<State>, i: usize, m: &wacore::types::events::InboundMessage, client: &Arc<Client>) {
    let t = now();
    if m.info.source.is_from_me { return }
    let id = event_of(&m.info.id);
    if id == 0 { inc(&st.c.other); return }
    let msg = &m.message;
    let caption = |c: &Option<String>| c.clone().unwrap_or_default();
    let mut file = None;
    let edited = msg.protocol_message.as_option().or_else(|| msg.edited_message.as_option().and_then(|e| e.message.as_option()).and_then(|x| x.protocol_message.as_option()));
    let (kind, body, about) = if let Some((p, e)) = edited.and_then(|p| p.edited_message.as_option().map(|e| (p, e))) {
        let b = e.conversation.clone().or_else(|| e.extended_text_message.as_option().and_then(|x| x.text.clone())).unwrap_or_default();
        ('E', b, p.key.as_option().and_then(|k| k.id.clone()).unwrap_or_default())
    } else if let Some(r) = msg.reaction_message.as_option() {
        ('R', String::new(), r.key.as_option().and_then(|k| k.id.clone()).unwrap_or_default())
    } else if let Some(x) = msg.image_message.as_option() { file = Some(File::Image(msg.clone())); ('I', caption(&x.caption), String::new())
    } else if let Some(x) = msg.video_message.as_option() { file = Some(File::Video(msg.clone())); ('V', caption(&x.caption), String::new())
    } else if let Some(x) = document(msg) { file = Some(File::Document(msg.clone())); ('F', caption(&x.caption), String::new())
    } else if let Some(x) = msg.extended_text_message.as_option() {
        let about = x.context_info.as_option().and_then(|c| c.stanza_id.clone()).unwrap_or_default();
        (if about.is_empty() { 'T' } else { 'Q' }, x.text.clone().unwrap_or_default(), about)
    } else if let Some(x) = &msg.conversation { ('T', x.clone(), String::new()) } else { return };
    let ok = match kind { 'T' | 'Q' | 'E' => st.text_ok(id, &body), 'R' => true, _ => body.starts_with(&format!("#{id} ")) };
    inc(&st.c.recv); if !ok { inc(&st.c.bad) }
    st.line(format_args!("R {} {id} {t:.2} {} {} {kind}", st.cfg.offset + i, ok as u8, event_of(&about)));
    if let Some(f) = file {
        inc(&st.c.media_due);
        let (st, client) = (st.clone(), client.clone());
        tokio::spawn(async move { fetch(&st, i, id, &body, f, &client).await });
    }
    if ((id * 7919) % 100) as f64 >= st.cfg.read_share * 100.0 { return }
    inc(&st.c.reads);
    let (client, info) = (client.clone(), m.info.clone());
    tokio::spawn(async move {
        let sender = info.source.is_group.then_some(&info.source.sender);
        if let Err(e) = client.mark_as_read(&info.source.chat, sender, &[&*info.id]).await { problem("warn", "read receipt failed", &e.to_string()) }
    });
}
fn document(m: &wa::Message) -> Option<&wa::message::DocumentMessage> {
    m.document_message.as_option().or_else(|| m.document_with_caption_message.as_option().and_then(|x| x.message.as_option()).and_then(|x| x.document_message.as_option()))
}
async fn fetch(st: &State, i: usize, id: i64, caption: &str, f: File, client: &Client) {
    let (who, t0) = (st.cfg.offset + i, now());
    for attempt in 0.. {
        let r = match &f {
            File::Image(m) => client.download(m.image_message.as_option().unwrap(), Default::default()).await,
            File::Video(m) => client.download(m.video_message.as_option().unwrap(), Default::default()).await,
            File::Document(m) => client.download(document(m).unwrap(), Default::default()).await,
        };
        match r {
            Ok(data) => {
                let t1 = now(); let mut hex = String::new();
                for b in Sha256::digest(&data).iter() { let _ = write!(hex, "{b:02x}"); }
                let ok = caption.split(' ').nth(1).and_then(|n| st.cfg.sums.get(n)).is_some_and(|s| *s == hex);
                inc(&st.c.media); if !ok { inc(&st.c.media_bad) }
                return st.line(format_args!("M {who} {id} {t1:.2} {:.2} {} {}", t1 - t0, data.len(), ok as u8));
            }
            Err(e) => problem("error", "download failed", &e.to_string()),
        }
        if attempt == 2 { break }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    inc(&st.c.media); inc(&st.c.media_bad);
    st.line(format_args!("M {who} {id} {:.2} 0 0 0", now()));
}

// ---- sending ---------------------------------------------------------------------
fn plain(text: String) -> wa::Message { let mut m = wa::Message::default(); m.conversation = Some(text); m }
async fn perform(st: &State, client: &Client, e: &Item) -> Result<(), AnyError> {
    let plan = st.plan.read().unwrap().clone();
    let k: usize = e.chat[1..].parse()?;
    let group = e.chat.starts_with('g');
    let to = if group { &plan.groups[k] } else { &plan.ids[k] };
    let who = (e.author >= 0).then(|| &plan.ids[e.author as usize]);
    let sid = stanza(e.id);
    let msg = match e.kind {
        b'D' | b'G' => plain(st.text(e.id, e.size)),
        b'Q' => {
            let mut c = wa::ContextInfo::default();
            c.stanza_id = Some(stanza(e.r#ref)); c.participant = who.map(|w| w.to_string()); c.quoted_message = MessageField::some(plain("quoted".into()));
            let mut x = wa::message::ExtendedTextMessage::default();
            x.text = Some(st.text(e.id, e.size)); x.context_info = MessageField::some(c);
            let mut m = wa::Message::default(); m.extended_text_message = MessageField::some(x); m
        }
        b'E' => {
            client.edit_message_raw(to.clone(), stanza(e.r#ref), plain(st.text(e.id, e.size)), EditOptions::default().with_stanza_id(StanzaId::try_from(sid)?)).await?;
            return Ok(());
        }
        b'R' => {
            let mut key = wa::MessageKey::default();
            key.remote_jid = Some(to.to_string()); key.from_me = Some(false); key.id = Some(stanza(e.r#ref));
            if group { key.participant = who.map(|w| w.to_string()) }
            wacore::proto_helpers::build_reaction_message(key, "👍", now() as i64)
        }
        b'I' | b'V' | b'F' => {
            let name = format!("{}{}", e.kind as char, e.size); let caption = Some(format!("#{} {name}", e.id));
            let data = st.cfg.files[&name].clone(); // the upload call takes ownership of the bytes
            let kind = match e.kind { b'I' => MediaType::Image, b'V' => MediaType::Video, _ => MediaType::Document };
            let up = client.upload(data, kind, UploadOptions::default()).await?;
            let thumb = Some(st.cfg.thumb.clone());
            match e.kind {
                b'I' => { let mut o = media::ImageOptions::default(); o.caption = caption; o.jpeg_thumbnail = thumb; media::image_message(up, o) }
                b'V' => { let mut o = media::VideoOptions::default(); o.caption = caption; o.jpeg_thumbnail = thumb; media::video_message(up, o) }
                _ => { let mut o = media::DocumentOptions::default(); o.caption = caption; o.mimetype = Some("application/pdf".into()); o.file_name = Some("file.pdf".into()); media::document_message(up, o) }
            }
        }
        b'A' => { client.groups().add_participants(to.clone(), &[plan.extra[k].clone()]).await?; return Ok(()) }
        b'X' => { client.groups().remove_participants(to.clone(), &[plan.extra[k].clone()]).await?; return Ok(()) }
        _ => return Ok(()),
    };
    client.send(SendRequest::new(to, msg).with_options(SendOptions::default().with_message_id(MessageId::try_from(sid)?))).await?;
    Ok(())
}
/// The same words in all three clients, and last the one whatsapp-rust uses for a send whose connection was replaced.
const NOT_CONNECTED: [&str; 7] = ["not connected", "websocket disconnected", "connection closed", "connection lost", "connection was closed", "connection was lost", "the connection bound to this operation has retired"];
async fn run_chat(st: Arc<State>, key: String, i: usize) {
    let s = &st.sessions[i];
    loop {
        let Some((e, due)) = ({ let mut g = st.chats.lock().unwrap(); let f = g.get(&key).and_then(|q| q.front().cloned()); if f.is_none() { g.remove(&key); } f }) else { return };
        let member = matches!(e.kind, b'A' | b'X');
        for attempt in 1.. {
            let at = { let mut r = s.open.subscribe(); let v = r.wait_for(|v| v.0).await.unwrap().1; v };
            if attempt == 1 { st.line(format_args!("S {} {due:.2} {:.2}", e.id, now())); if !member { inc(&st.c.sent) } }
            match perform(&st, s.client.get().unwrap(), &e).await {
                Ok(()) => { st.line(format_args!("K {} {:.2} {attempt} ok", e.id, now())); if !member { inc(&st.c.done) } break }
                Err(err) => {
                    let same = { let v = *s.open.borrow(); v.0 && v.1 == at };
                    let text = err.to_string().to_lowercase();
                    let lost = !same || NOT_CONNECTED.iter().any(|w| text.contains(w));
                    let what = format!("{} failed{}", if member { "member change" } else { "send" }, if lost { " (connection lost)" } else { "" });
                    problem(if lost { "warn" } else { "error" }, &what, &err.to_string());
                    if lost && attempt < 8 { // only a send that a lost connection interrupted is tried again, with the same id
                        if same { tokio::time::sleep(Duration::from_millis(250 * attempt)).await } // the library has not reported the loss (yet)
                        continue
                    }
                    if st.cfg.diagnose { // did the connection change around this failure?
                        let st = st.clone();
                        tokio::spawn(async move {
                            let mut r = st.sessions[i].open.subscribe();
                            let replaced = tokio::time::timeout(Duration::from_secs(20), r.wait_for(|v| v.1 != at)).await.is_ok();
                            problem("warn", "after a failed send", if replaced { "case: the connection was replaced within 20 s" } else { "case: the connection stayed" });
                        });
                    }
                    st.line(format_args!("K {} {:.2} {attempt} fail {}", e.id, now(), err.to_string().split_whitespace().collect::<Vec<_>>().join(" ").chars().take(300).collect::<String>())); if !member { inc(&st.c.failed) }
                    break;
                }
            }
        }
        st.chats.lock().unwrap().get_mut(&key).unwrap().pop_front();
    }
}
fn dispatch(st: &Arc<State>, e: Item) {
    let (i, due) = (e.sender - st.cfg.offset, now());
    if e.kind == b'T' {
        if st.sessions[i].open.borrow().0 {
            inc(&st.c.typing);
            let st = st.clone();
            tokio::spawn(async move {
                let to = st.plan.read().unwrap().ids[e.chat[1..].parse::<usize>().unwrap()].clone();
                if let Err(x) = st.sessions[i].client.get().unwrap().chatstate().send_composing(&to).await { problem("warn", "typing failed", &x.to_string()) }
            });
        }
        return;
    }
    if !matches!(e.kind, b'A' | b'X') { inc(&st.c.due) }
    let key = format!("{}{}", e.sender, e.chat);
    let fresh = { let mut g = st.chats.lock().unwrap(); let fresh = !g.contains_key(&key); g.entry(key.clone()).or_default().push_back((e, due)); fresh };
    if fresh { tokio::spawn(run_chat(st.clone(), key, i)); }
}
async fn replay(st: Arc<State>, path: String, t0: f64) {
    let f = std::io::BufReader::new(std::fs::File::open(&path).expect("schedule"));
    for l in f.lines() {
        let l = l.unwrap(); let p: Vec<&str> = l.split('\t').collect();
        let sender: usize = p[3].parse().unwrap();
        if sender < st.cfg.offset || sender >= st.cfg.offset + st.cfg.count { continue }
        let e = Item { id: p[0].parse().unwrap(), at: p[1].parse().unwrap(), kind: p[2].as_bytes()[0], sender, chat: p[4].into(), r#ref: p[5].parse().unwrap(), size: p[6].parse().unwrap(), author: p[7].parse().unwrap() };
        let wait = t0 + e.at - now();
        if wait > 0.5 { tokio::time::sleep(Duration::from_secs_f64(wait / 1e3)).await }
        if st.stopped.load(Relaxed) { break }
        dispatch(&st, e);
    }
    say(json!({ "ev": "replayed", "t": now() }));
}

/// Only with --diagnose: asks the server right away how many keys it holds for this session.
async fn check_keys(client: Arc<whatsapp_rust::Client>, when: &str) {
    match client.execute(wacore::iq::prekeys::PreKeyCountSpec::new()).await {
        Ok(r) => problem("warn", "keys", &format!("case: {} on the server {when}", if r.count > 0 { "keys" } else { "no keys" })),
        Err(_) => problem("warn", "keys", "case: no answer about the keys"),
    }
}

async fn open(st: &Arc<State>, i: usize) -> Result<whatsapp_rust::bot::BotHandle, AnyError> {
    let s2 = st.clone();
    let bot = Bot::builder()
        .with_noise_cert_policy(whatsapp_rust::handshake::NoiseCertPolicy::DangerSkipCertChainVerify)
        .with_backend_arc(Arc::new(InMemoryBackend::new()))
        .with_transport_factory(TokioWebSocketTransportFactory::new().with_url(st.cfg.url.clone()))
        .with_http_client(http_client(&st.cfg)).with_runtime(TokioRuntime)
        .with_version((2, 3000, 1027934701)) // the default asks web.whatsapp.com for the current version
        .with_push_name(format!("bench-{}", st.cfg.offset + i))
        .on_event_for(&[EventKind::Messages, EventKind::PairingQrCode, EventKind::Connected, EventKind::Disconnected, EventKind::LoggedOut, EventKind::UndecryptableMessage], move |event, client| {
            let st = s2.clone();
            async move {
                let who = st.cfg.offset + i;
                match &*event {
                    Event::PairingQrCode(q) => { let (qr, host) = (q.code.clone(), st.cfg.control.clone()); tokio::task::spawn_blocking(move || if let Err(e) = scan(&host, &qr) { problem("error", "link", &e.to_string()) }); }
                    Event::Connected(_) => {
                        let _ = st.sessions[i].client.set(client.clone());
                        let c = client.clone();
                        tokio::spawn(async move { if let Err(e) = c.presence().set_available().await { problem("warn", "presence failed", &e.to_string()) } });
                        // Ready means: logged in, and the server holds the keys of this session. The library uploads them beside its login steps
                        // and notes it in its device data when they are there.
                        let (c, at) = (client.clone(), st.sessions[i].open.borrow().1);
                        tokio::spawn(async move {
                            if st.cfg.diagnose { tokio::spawn(check_keys(c.clone(), "when the library says connected")); }
                            while !c.persistence_manager().get_device_snapshot().server_has_prekeys {
                                tokio::time::sleep(Duration::from_millis(5)).await;
                                if st.sessions[i].open.borrow().1 != at { return } // disconnected before the keys were there
                            }
                            if st.sessions[i].open.send_if_modified(|v| { let now = !v.0 && v.1 == at; if now { v.0 = true } now }) {
                                inc(&st.c.opens); st.line(format_args!("C {who} open {:.2}", now()));
                                if st.cfg.diagnose { tokio::spawn(check_keys(c, "when we count it as connected")); }
                            }
                        });
                    }
                    Event::Disconnected(_) => { let mut was = false; st.sessions[i].open.send_modify(|v| { was = v.0; *v = (false, v.1 + 1) }); if was { inc(&st.c.closes); st.line(format_args!("C {who} close {:.2} disconnected", now())) } }
                    Event::LoggedOut(e) => problem("error", "logged out", &format!("{e:?}")),
                    Event::Messages(batch) => for m in batch { on_message(&st, i, m, &client) },
                    Event::UndecryptableMessage(u) => { inc(&st.c.undecryptable); st.line(format_args!("U {who} {} {:.2}", event_of(&u.info.id), now())) }
                    _ => {}
                }
            }
        }).build().await?;
    let h = bot.spawn();
    let mut r = st.sessions[i].open.subscribe();
    tokio::time::timeout(Duration::from_secs(120), r.wait_for(|v| v.0)).await.map_err(|_| format!("connect timeout of session {i}"))??;
    Ok(h)
}

fn mark(st: &State, ev: &str, name: &Value) -> Value { json!({ "ev": ev, "name": name, "t": now(), "counts": st.c.json(), "tasks": tokio::runtime::Handle::current().metrics().num_alive_tasks() }) }

fn main() {
    // workers follow the machine's cores, or TOKIO_WORKER_THREADS when the runner limits them
    tokio::runtime::Builder::new_multi_thread().enable_all().build().unwrap().block_on(async {
        if let Err(e) = run().await { say(json!({ "ev": "error", "message": e.to_string() })); std::process::exit(2) }
    });
}
async fn run() -> Result<(), AnyError> {
    log::set_boxed_logger(Box::new(Log)).unwrap(); log::set_max_level(log::LevelFilter::Warn);
    let v: Value = serde_json::from_slice(&std::fs::read(std::env::args().nth(1).ok_or("usage: rust-client run.json")?)?)?;
    let s = |k: &str| v[k].as_str().unwrap_or_default().to_string(); let n = |k: &str| v[k].as_u64().unwrap_or(0) as usize;
    let pool = s("pool"); let sums: HashMap<String, String> = serde_json::from_slice(&std::fs::read(format!("{pool}/index.json"))?)?;
    let files = sums.keys().map(|k| Ok((k.clone(), std::fs::read(format!("{pool}/{k}.bin"))?))).collect::<std::io::Result<_>>()?;
    let roots = ureq::tls::RootCerts::new_with_certs(&[ureq::tls::Certificate::from_pem(&std::fs::read(s("caPem"))?)?]);
    let count = n("count");
    let st = Arc::new(State {
        cfg: Config { url: s("url"), control: s("control"), media_port: n("mediaPort") as u16, prime: s("prime"), main: s("main"), offset: n("offset"), count, concurrency: n("concurrency"), read_share: v["readShare"].as_f64().unwrap_or(0.0), diagnose: v["opts"].as_array().is_some_and(|o| o.iter().any(|x| x == "diagnose")),
            files, sums, corpus: std::fs::read_to_string(format!("{pool}/corpus.txt"))?, thumb: std::fs::read(format!("{pool}/thumb.bin"))?, roots },
        plan: Default::default(), sessions: (0..count).map(|_| Session { client: OnceLock::new(), open: tokio::sync::watch::channel((false, 0)).0 }).collect(),
        chats: Default::default(), log: Mutex::new(BufWriter::with_capacity(1 << 20, std::fs::File::create(s("log"))?)), stopped: AtomicBool::new(false), c: Counters::default(),
    });
    { let st = st.clone(); std::thread::spawn(move || loop { std::thread::sleep(Duration::from_millis(250)); st.flush() }); }
    say(json!({ "ev": "started", "t": now() }));

    let (t0, gate) = (now(), Arc::new(tokio::sync::Semaphore::new(st.cfg.concurrency)));
    let mut set = tokio::task::JoinSet::new();
    for i in 0..count {
        let (st, gate) = (st.clone(), gate.clone());
        set.spawn(async move { let _p = gate.acquire_owned().await; let t = now(); let h = open(&st, i).await?; Ok::<_, AnyError>((now() - t, h)) });
    }
    let (mut took, mut handles) = (vec![], vec![]);
    while let Some(r) = set.join_next().await { let (t, h) = r??; took.push(t); handles.push(h) }
    took.sort_by(f64::total_cmp);
    let accounts: Vec<String> = st.sessions.iter().map(|s| s.client.get().unwrap().persistence_manager().get_device_snapshot().pn.clone().map(|j| j.to_string()).unwrap_or_default()).collect();
    say(json!({ "ev": "ready", "wallMs": now() - t0, "p50Ms": took[took.len() / 2], "maxMs": took[took.len() - 1], "accounts": accounts, "mark": mark(&st, "", &Value::Null) }));
    { let st = st.clone(); tokio::spawn(async move { let mut every = tokio::time::interval(Duration::from_secs(1)); loop {
        every.tick().await;
        let mut o = st.c.json(); o["ev"] = json!("count"); o["t"] = json!(now()); o["open"] = json!(st.sessions.iter().filter(|s| s.open.borrow().0).count()); o["queued"] = json!(st.chats.lock().unwrap().len()); say(o)
    } }); }

    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel::<Value>();
    std::thread::spawn(move || { for l in std::io::stdin().lock().lines() { let Ok(l) = l else { break }; if let Ok(v) = serde_json::from_str(&l) { let _ = tx.send(v); } } });
    while let Some(q) = rx.recv().await {
        match q["op"].as_str().unwrap_or_default() {
            "plan" => {
                let list = |k: &str, lid: bool| q[k].as_array().into_iter().flatten().map(|x| { let x = x.as_str().unwrap_or_default(); (if lid { format!("{x}@lid") } else { x.to_string() }).parse::<Jid>() }).collect::<Result<Vec<_>, _>>();
                *st.plan.write().unwrap() = Arc::new(Plan { ids: list("ids", true)?, groups: list("groups", false)?, extra: list("extra", true)? });
                say(json!({ "ev": "planned" }));
            }
            "gc" => { tokio::time::sleep(Duration::from_millis(450)).await; say(mark(&st, "gc", &Value::Null)) }
            "mark" => { st.flush(); say(mark(&st, "mark", &q["name"])) }
            "go" => { let path = if q["phase"] == "prime" { st.cfg.prime.clone() } else { st.cfg.main.clone() }; tokio::spawn(replay(st.clone(), path, q["t0"].as_f64().unwrap_or(0.0))); }
            "stop" => st.stopped.store(true, Relaxed),
            "finish" => {
                st.flush();
                let mut p: Vec<(String, i64)> = PROBLEMS.lock().unwrap().take().unwrap_or_default().into_iter().collect(); p.sort_by_key(|x| -x.1);
                let mut hosts: HashMap<String, i64> = HashMap::new(); for h in HOSTS.lock().unwrap().iter() { *hosts.entry(h.clone()).or_default() += 1 }
                say(json!({ "ev": "finished", "counts": st.c.json(), "problems": p.iter().map(|(k, n)| json!({ "k": k, "n": n })).collect::<Vec<_>>(), "network": { "redirected": REDIRECTED.load(Relaxed), "blocked": BLOCKED.load(Relaxed), "hosts": hosts }, "runtime": "native" }));
                std::process::exit(0);
            }
            _ => {}
        }
    }
    std::process::exit(1)
}
