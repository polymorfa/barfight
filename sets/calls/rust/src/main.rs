// The Rust call client. Same contract as node/calls.mjs. The login is that of the message client (clients/rust/src/main.rs).
use std::{
    collections::HashMap,
    io::{Read, Write},
    net::{SocketAddr, TcpStream},
    sync::{Arc, Mutex, atomic::{AtomicI64, Ordering::Relaxed}},
    time::{Duration, Instant},
};

use async_channel::{Receiver, Sender};
use serde_json::{Value, json};
use wacore::{store::InMemoryBackend, types::{call::{CallAction, IncomingCall}, events::{Event, EventKind}}};
use whatsapp_rust::{TokioRuntime, bot::{Bot, BotHandle}, voip::CallHandle};
use whatsapp_rust_tokio_transport::TokioWebSocketTransportFactory;
use whatsapp_rust_ureq_http_client::UreqHttpClient;

type AnyError = Box<dyn std::error::Error + Send + Sync>;
/// Callback times and one recording of a fixed size, the same in every client.
type Sink = Arc<Mutex<(Vec<(f64, usize)>, Vec<i16>)>>;

struct Config { url: String, control: String, audio: String, out: String, calls: usize, media_port: u16, roots: ureq::tls::RootCerts }
struct Peer { bot: BotHandle, calls: Receiver<IncomingCall>, msgs: Receiver<()>, mic: Sender<Vec<i16>>, source: Receiver<Vec<i16>>, speaker: Sender<Vec<i16>>, sink: Sink }

fn ms(t: Instant) -> f64 { t.elapsed().as_secs_f64() * 1000. }
fn say(ev: &str, mut more: Value) { more["ev"] = json!(ev); let mut o = std::io::stdout().lock(); let _ = writeln!(o, "{more}"); let _ = o.flush(); }
async fn within<T, E: Into<AnyError>>(secs: u64, what: &str, f: impl Future<Output = Result<T, E>>) -> Result<T, AnyError> {
    tokio::time::timeout(Duration::from_secs(secs), f).await.map_err(|_| format!("no {what}"))?.map_err(Into::into)
}

// ---- known lines of the library ------------------------------------------------
static LOGS: Mutex<Option<HashMap<String, i64>>> = Mutex::new(None);
fn note(k: String) { let mut g = LOGS.lock().unwrap(); let m = g.get_or_insert_default(); if m.contains_key(&k) || m.len() < 100 { *m.entry(k).or_default() += 1 } }
struct Log;
impl log::Log for Log {
    fn enabled(&self, m: &log::Metadata) -> bool { m.level() <= log::Level::Warn }
    fn log(&self, r: &log::Record) { if self.enabled(r.metadata()) { note(format!("{} {}", r.level().as_str().to_lowercase(), r.args()).chars().take(200).collect()) } }
    fn flush(&self) {}
}

// ---- network: everything stays on this machine ------------------------------------
static BLOCKED: AtomicI64 = AtomicI64::new(0);
#[derive(Debug)]
struct LocalOnly(u16);
impl ureq::unversioned::resolver::Resolver for LocalOnly {
    fn resolve(&self, uri: &ureq::http::Uri, _: &ureq::config::Config, _: ureq::unversioned::transport::NextTimeout) -> Result<ureq::unversioned::resolver::ResolvedSocketAddrs, ureq::Error> {
        let host = uri.host().unwrap_or_default();
        if !(host.ends_with(".whatsapp.net") || host == "127.0.0.1") { BLOCKED.fetch_add(1, Relaxed); return Err(ureq::Error::HostNotFound) }
        let mut out = self.empty(); out.push(SocketAddr::from(([127, 0, 0, 1], self.0))); Ok(out)
    }
}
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
    if o.starts_with("HTTP/1.1 200") { Ok(()) } else { Err(std::io::Error::other("link")) }
}

// ---- clients and calls --------------------------------------------------------------
async fn open(cfg: &Arc<Config>, t: Instant) -> Result<Peer, AnyError> {
    let (up, ready) = async_channel::unbounded(); let (offer, calls) = async_channel::unbounded(); let (msg, msgs) = async_channel::unbounded();
    let (mic, source) = async_channel::bounded(4); let (speaker, rx) = async_channel::unbounded::<Vec<i16>>();
    let sink: Sink = Arc::new(Mutex::new((Vec::with_capacity(3000), Vec::with_capacity(960_000))));
    let store = sink.clone();
    tokio::spawn(async move { while let Ok(pcm) = rx.recv().await { let mut s = store.lock().unwrap(); s.0.push((ms(t), pcm.len())); s.1.extend_from_slice(&pcm); } });
    let control = cfg.control.clone();
    let bot = Bot::builder()
        .with_noise_cert_policy(whatsapp_rust::handshake::NoiseCertPolicy::DangerSkipCertChainVerify)
        .with_backend_arc(Arc::new(InMemoryBackend::new()))
        .with_transport_factory(TokioWebSocketTransportFactory::new().with_url(cfg.url.clone()))
        .with_http_client(http_client(cfg)).with_runtime(TokioRuntime)
        .with_version((2, 3000, 1027934701)) // the default asks web.whatsapp.com for the current version
        .with_push_name("bench")
        .on_event_for(&[EventKind::Messages, EventKind::PairingQrCode, EventKind::Connected, EventKind::IncomingCall, EventKind::UndecryptableMessage], move |event, client| {
            let (up, offer, msg, control) = (up.clone(), offer.clone(), msg.clone(), control.clone());
            async move {
                match &*event {
                    Event::PairingQrCode(q) => { let qr = q.code.clone(); tokio::task::spawn_blocking(move || if let Err(e) = scan(&control, &qr) { note(format!("error {e}")) }); }
                    Event::Connected(_) => { tokio::spawn(async move {
                        if let Err(e) = client.presence().set_available().await { note(format!("warn presence failed {e}")) }
                        while !client.persistence_manager().get_device_snapshot().server_has_prekeys { tokio::time::sleep(Duration::from_millis(5)).await }
                        let _ = up.try_send(());
                    }); }
                    Event::Messages(batch) => for x in batch.iter() { if x.message.conversation.as_deref() == Some("hello") { let _ = msg.try_send(()); } },
                    Event::UndecryptableMessage(_) => note("error undecryptable".into()),
                    Event::IncomingCall(x) if matches!(&x.action, CallAction::Offer { .. }) => { let _ = offer.try_send((**x).clone()); }
                    _ => {}
                }
            }
        }).build().await?.spawn();
    within(60, "login", ready.recv()).await?;
    Ok(Peer { bot, calls, msgs, mic, source, speaker, sink })
}
/// The account and not one of its devices. The same kind of address as in the message results.
fn address(p: &Peer) -> Result<whatsapp_rust::Jid, AnyError> { Ok(p.bot.client().lid().ok_or("no address")?.to_non_ad()) }
async fn prime(a: &Peer, b: &Peer) -> Result<(), AnyError> {
    let mut m = waproto::whatsapp::Message::default(); m.conversation = Some("hello".into());
    a.bot.client().send_message(address(b)?, m).await?;
    within(10, "first message", b.msgs.recv()).await
}
async fn dial(a: Arc<Peer>, b: Arc<Peer>, t: Instant) -> Result<(f64, CallHandle, CallHandle), AnyError> {
    let at = ms(t);
    let ca = a.bot.client().voip().call(&address(&b)?).audio(a.source.clone(), a.speaker.clone()).start().await?;
    let offer = within(30, "answer", b.calls.recv()).await?;
    let cb = b.bot.client().voip().accept(&offer).audio(b.source.clone(), b.speaker.clone()).start().await?;
    Ok((at, ca, cb))
}

fn main() {
    tokio::runtime::Builder::new_multi_thread().enable_all().build().unwrap().block_on(async {
        if let Err(e) = run().await { for (k, n) in LOGS.lock().unwrap().take().unwrap_or_default() { eprintln!("{n} {k}") } say("error", json!({ "message": e.to_string() })); std::process::exit(2) }
    });
}
async fn run() -> Result<(), AnyError> {
    log::set_boxed_logger(Box::new(Log)).unwrap(); log::set_max_level(log::LevelFilter::Warn);
    let v: Value = serde_json::from_slice(&std::fs::read(std::env::args().nth(1).ok_or("usage: rust-calls run.json")?)?)?;
    let s = |k: &str| v[k].as_str().unwrap_or_default().to_string(); let n = |k: &str| v[k].as_u64().unwrap_or(0) as usize;
    let roots = ureq::tls::RootCerts::new_with_certs(&[ureq::tls::Certificate::from_pem(&std::fs::read(s("caPem"))?)?]);
    let cfg = Arc::new(Config { url: s("url"), control: s("control"), audio: s("audio"), out: s("out"), calls: n("calls"), media_port: n("mediaPort") as u16, roots });
    let t = Instant::now();
    let mut frames: Vec<Vec<Vec<i16>>> = vec![];
    for i in 0..2 { frames.push(std::fs::read(format!("{}{i}.pcm", cfg.audio))?.chunks_exact(1920).map(|f| f.chunks_exact(2).map(|v| i16::from_le_bytes([v[0], v[1]])).collect()).collect()) }
    say("started", json!({}));
    let mut ps = vec![];
    for _ in 0..2 * cfg.calls { ps.push(Arc::new(open(&cfg, t).await?)) }
    // The library goes on with its login steps after it says connected. As in the message results, nothing is sent until they are over.
    tokio::time::sleep(Duration::from_secs(5)).await;
    for p in ps.chunks_exact(2) { prime(&p[0], &p[1]).await?; prime(&p[1], &p[0]).await? }
    say("paired", json!({})); tokio::time::sleep(Duration::from_secs(3)).await;
    say("dial", json!({}));
    let jobs: Vec<_> = ps.chunks_exact(2).map(|p| tokio::spawn(dial(p[0].clone(), p[1].clone(), t))).collect();
    let mut calls = vec![]; for j in jobs { calls.push(j.await??) }
    say("answered", json!({}));
    let mut tx = vec![Vec::with_capacity(frames[0].len()); ps.len()];
    let start = tokio::time::Instant::now();
    for k in 0.. {
        tokio::time::sleep_until(start + Duration::from_millis(60 * k as u64)).await;
        if k == 36 { say("begin", json!({})) }
        if k == frames[0].len() { say("end", json!({})); break }
        for (i, p) in ps.iter().enumerate() { let at = ms(t); tx[i].push(if p.mic.try_send(frames[i % 2][k].clone()).is_ok() { at } else { -1. }) }
    }
    tokio::time::sleep(Duration::from_millis(1200)).await;
    for (i, p) in ps.iter().enumerate() {
        let sink = p.sink.lock().unwrap();
        std::fs::write(format!("{}/out{i}.pcm", cfg.out), sink.1.iter().flat_map(|s| s.to_le_bytes()).collect::<Vec<u8>>())?;
        std::fs::write(format!("{}/out{i}.json", cfg.out), json!({ "Dial": calls[i / 2].0, "Tx": tx[i], "Rx": sink.0 }).to_string())?;
    }
    let problems: Vec<Value> = LOGS.lock().unwrap().take().unwrap_or_default().into_iter().map(|(k, n)| json!({ "k": k, "n": n })).collect();
    say("finished", json!({ "problems": problems, "blocked": BLOCKED.load(Relaxed), "runtime": "native" }));
    for (_, a, b) in calls { a.terminate().await; b.hangup_local().await }
    std::process::exit(0)
}
