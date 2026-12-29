
// ---- sets/stores: which store the sessions use ----------------------------------
static DATABASE: tokio::sync::OnceCell<whatsapp_rust::store::SqliteDatabase> = tokio::sync::OnceCell::const_new();
/// One database for all accounts with the library's default settings, as the documentation of `SqliteDatabase` shows it.
async fn backend() -> Result<Arc<dyn wacore::store::traits::Backend>, AnyError> {
    let run: Value = serde_json::from_slice(&std::fs::read(std::env::args().nth(1).unwrap_or_default())?)?;
    if !run["opts"].as_array().is_some_and(|o| o.iter().any(|x| x == "store:sqlite")) { return Ok(Arc::new(InMemoryBackend::new())) }
    let db = DATABASE.get_or_try_init(|| whatsapp_rust::store::SqliteDatabase::open("/work/store/whatsapp.db", Default::default())).await.map_err(|e| format!("load: store: {e}"))?;
    Ok(Arc::new(db.create_device().await.map_err(|e| format!("load: store: {e}"))?))
}
