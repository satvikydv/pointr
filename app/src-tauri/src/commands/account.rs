//! Pointr account: sign-in for the hosted plans (backend: app/routes/auth.py).
//!
//! Sign-in runs in the user's browser: `account_sign_in` opens the backend's
//! /auth/start page with a random `app_state`, the user picks Google or
//! GitHub there, and the backend sends the browser on to
//! `pointr://auth?code=…&state=…`. Windows hands that link to this app
//! (deep-link + single-instance plugins, lib.rs), `handle_deep_link` checks
//! the state is the one it sent and swaps the one-time code for tokens.
//!
//! Tokens: the refresh token is stored DPAPI-encrypted in settings.json (like
//! the API keys); the short-lived access token lives only in memory and is
//! refreshed on demand by `bearer`. Refreshing is serialised behind one lock:
//! the backend rotates refresh tokens and treats a reused one as stolen, so
//! two refreshes racing would sign the user out.
//!
//! Signing in changes nothing for requests that carry the user's own API
//! key; the backend only uses the account for requests that don't.

use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager};

use crate::api_config::{API_BASE_URL, CLIENT_KEY};
use crate::commands::settings::{load_account, save_account};

#[derive(Default)]
pub struct AccountInner {
    access: Option<String>,
    access_expires: Option<Instant>,
    /// The app_state of the sign-in this app started, until it completes.
    pending_state: Option<String>,
    /// Whether the backend offers accounts (its /health), once known.
    accounts_on: Option<bool>,
}

#[derive(Default)]
pub struct AccountState(pub tokio::sync::Mutex<AccountInner>);

#[derive(Serialize, Clone, Debug, PartialEq)]
pub struct AccountStatus {
    pub signed_in: bool,
    pub email: Option<String>,
    pub plan: Option<String>,
}

#[derive(Deserialize)]
struct UserInfo {
    email: Option<String>,
    plan: String,
}

#[derive(Deserialize)]
struct TokenResponse {
    access_token: String,
    refresh_token: String,
    expires_in: u64,
    user: UserInfo,
}

const PROVIDERS: [&str; 2] = ["google", "github"];

fn status_of(app: &AppHandle) -> AccountStatus {
    match load_account(app) {
        Some((_, email, plan)) => AccountStatus { signed_in: true, email, plan: Some(plan) },
        None => AccountStatus { signed_in: false, email: None, plan: None },
    }
}

fn announce(app: &AppHandle) {
    let _ = app.emit("account-changed", status_of(app));
}

/// Code and state from `pointr://auth?code=…&state=…`, or None for any
/// other link.
pub fn parse_auth_link(url: &str) -> Option<(String, String)> {
    let parsed = reqwest::Url::parse(url).ok()?;
    if parsed.scheme() != "pointr" || parsed.host_str() != Some("auth") {
        return None;
    }
    let mut code = None;
    let mut state = None;
    for (k, v) in parsed.query_pairs() {
        match k.as_ref() {
            "code" => code = Some(v.into_owned()),
            "state" => state = Some(v.into_owned()),
            _ => {}
        }
    }
    Some((code.filter(|c| !c.is_empty())?, state.filter(|s| !s.is_empty())?))
}

/// What a non-2xx backend response means, as a string the frontend
/// recognises (see main.js friendlyError): out of credits, sign-in needed,
/// own key needed, device limit, rate limited, or the backend's own text.
pub fn backend_error(status: reqwest::StatusCode, body: &str) -> String {
    let detail = serde_json::from_str::<serde_json::Value>(body)
        .ok()
        .and_then(|v| v.get("detail").cloned());
    let error = detail
        .as_ref()
        .and_then(|d| d.get("error"))
        .and_then(|e| e.as_str())
        .unwrap_or("");
    match (status.as_u16(), error) {
        (402, _) => {
            let resets = detail
                .as_ref()
                .and_then(|d| d.get("resets_at"))
                .and_then(|r| r.as_str())
                .unwrap_or("");
            format!("OUT_OF_CREDITS:{}", resets)
        }
        (401, "sign_in_required") | (401, "invalid_token") => "SIGN_IN_REQUIRED".to_string(),
        (403, "own_key_required") => "OWN_KEY_REQUIRED".to_string(),
        (403, "device_limit") => "DEVICE_LIMIT".to_string(),
        (429, "rate_limited") => "RATE_LIMITED".to_string(),
        _ => format!("Backend error: {}", body),
    }
}

fn open_in_browser(url: &str) -> Result<(), String> {
    // ShellExecuteW hands the URL to its registered handler (the default
    // browser) as-is. `explorer.exe <url>` is not reliable for this: for
    // some URLs with query strings it opens File Explorer instead.
    use windows::core::{w, HSTRING};
    use windows::Win32::UI::Shell::ShellExecuteW;
    use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

    if !url.starts_with("http://") && !url.starts_with("https://") {
        return Err("Refusing to open a non-web URL".into());
    }
    let result = unsafe {
        ShellExecuteW(None, w!("open"), &HSTRING::from(url), None, None, SW_SHOWNORMAL)
    };
    // Values above 32 mean success.
    if result.0 as isize > 32 {
        Ok(())
    } else {
        Err(format!("Couldn't open the browser (code {})", result.0 as isize))
    }
}

#[tauri::command]
pub async fn account_sign_in(
    provider: String,
    state: tauri::State<'_, AccountState>,
) -> Result<(), String> {
    if !PROVIDERS.contains(&provider.as_str()) {
        return Err("Unknown sign-in provider".into());
    }
    let app_state = uuid::Uuid::new_v4().simple().to_string();
    state.0.lock().await.pending_state = Some(app_state.clone());
    open_in_browser(&format!(
        "{}/auth/start?provider={}&app_state={}",
        API_BASE_URL, provider, app_state
    ))
}

/// Called with every `pointr://` link Windows hands the app.
pub fn handle_deep_link(app: &AppHandle, url: &str) {
    let Some((code, link_state)) = parse_auth_link(url) else {
        return;
    };
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let account = app.state::<AccountState>();
        let mut inner = account.0.lock().await;
        // Only finish a sign-in this app started: a link with any other
        // state (stale, or crafted by a web page) is ignored.
        if inner.pending_state.as_deref() != Some(link_state.as_str()) {
            eprintln!("[account] ignoring sign-in link with an unknown state");
            return;
        }
        inner.pending_state = None;
        match exchange(&app, &code).await {
            Ok(tokens) => {
                store_tokens(&app, &mut inner, &tokens);
                drop(inner);
                announce(&app);
                if let Some(settings) = app.get_webview_window("settings") {
                    let _ = settings.show();
                    let _ = settings.set_focus();
                }
            }
            Err(e) => {
                eprintln!("[account] sign-in failed: {}", e);
                let _ = app.emit("account-error", e);
                // Settings says why; sign-in may have started from the overlay.
                if let Some(settings) = app.get_webview_window("settings") {
                    let _ = settings.show();
                    let _ = settings.set_focus();
                }
            }
        }
    });
}

fn store_tokens(app: &AppHandle, inner: &mut AccountInner, tokens: &TokenResponse) {
    if let Err(e) = save_account(app, Some((&tokens.refresh_token, tokens.user.email.as_deref(), &tokens.user.plan))) {
        eprintln!("[account] failed to save the session: {}", e);
    }
    inner.access = Some(tokens.access_token.clone());
    inner.access_expires = Some(Instant::now() + Duration::from_secs(tokens.expires_in));
}

fn read_machine_guid() -> Option<String> {
    use windows::core::w;
    use windows::Win32::System::Registry::{RegGetValueW, HKEY_LOCAL_MACHINE, RRF_RT_REG_SZ};

    let mut buf = [0u16; 128];
    let mut size = (buf.len() * 2) as u32;
    let status = unsafe {
        RegGetValueW(
            HKEY_LOCAL_MACHINE,
            w!(r"SOFTWARE\Microsoft\Cryptography"),
            w!("MachineGuid"),
            RRF_RT_REG_SZ,
            None,
            Some(buf.as_mut_ptr() as *mut _),
            Some(&mut size),
        )
    };
    if status.is_err() {
        return None;
    }
    let chars = (size as usize / 2).saturating_sub(1); // drop trailing NUL
    let guid = String::from_utf16_lossy(&buf[..chars]);
    (!guid.trim().is_empty()).then_some(guid)
}

/// Salted SHA-256 of an id, as lowercase hex.
pub fn hash_device(raw: &str) -> String {
    use sha2::{Digest, Sha256};
    Sha256::digest(format!("pointr-device-v1:{}", raw).as_bytes())
        .iter()
        .map(|b| format!("{:02x}", b))
        .collect()
}

/// The device id the backend uses to cap free accounts per device: a salted
/// hash of Windows' MachineGuid, so it survives reinstalling Pointr while the
/// raw id never leaves the machine. Falls back to the install id.
fn device_id(app: &AppHandle) -> String {
    let raw = read_machine_guid()
        .or_else(|| crate::commands::settings::install_id(app))
        .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
    hash_device(&raw)
}

async fn exchange(app: &AppHandle, code: &str) -> Result<TokenResponse, String> {
    let res = reqwest::Client::new()
        .post(format!("{}/auth/exchange", API_BASE_URL))
        .header("X-Pointr-Client-Key", CLIENT_KEY)
        .json(&serde_json::json!({ "code": code, "device": device_id(app) }))
        .send()
        .await
        .map_err(|e| format!("Sign-in request failed: {}", e))?;
    if !res.status().is_success() {
        let status = res.status();
        return Err(backend_error(status, &res.text().await.unwrap_or_default()));
    }
    res.json::<TokenResponse>().await.map_err(|e| format!("Bad sign-in response: {}", e))
}

enum Refresh {
    Ok(TokenResponse),
    Rejected,
    Failed,
}

async fn refresh(refresh_token: &str) -> Refresh {
    let res = reqwest::Client::new()
        .post(format!("{}/auth/refresh", API_BASE_URL))
        .header("X-Pointr-Client-Key", CLIENT_KEY)
        .json(&serde_json::json!({ "refresh_token": refresh_token }))
        .send()
        .await;
    match res {
        Ok(r) if r.status().is_success() => match r.json::<TokenResponse>().await {
            Ok(t) => Refresh::Ok(t),
            Err(_) => Refresh::Failed,
        },
        Ok(r) if r.status() == reqwest::StatusCode::UNAUTHORIZED => Refresh::Rejected,
        _ => Refresh::Failed,
    }
}

/// `Authorization` header value for the signed-in account, refreshing the
/// access token when it is about to expire. None when signed out, or when
/// the backend can't be reached to refresh (the request then goes without
/// it, and a hosted one gets a clear "sign in" error back).
pub async fn bearer(app: &AppHandle) -> Option<String> {
    let account = app.state::<AccountState>();
    let mut inner = account.0.lock().await;
    let fresh = matches!(inner.access_expires, Some(t) if t > Instant::now() + Duration::from_secs(60));
    if fresh {
        return inner.access.as_ref().map(|a| format!("Bearer {}", a));
    }
    let (refresh_token, _, _) = load_account(app)?;
    match refresh(&refresh_token).await {
        Refresh::Ok(tokens) => {
            store_tokens(app, &mut inner, &tokens);
            inner.access.as_ref().map(|a| format!("Bearer {}", a))
        }
        Refresh::Rejected => {
            // Revoked or expired (or used elsewhere): signed out for real.
            inner.access = None;
            inner.access_expires = None;
            let _ = save_account(app, None);
            drop(inner);
            announce(app);
            None
        }
        Refresh::Failed => None,
    }
}

/// Adds the account's Authorization header, when signed in.
pub async fn with_bearer(app: &AppHandle, request: reqwest::RequestBuilder) -> reqwest::RequestBuilder {
    match bearer(app).await {
        Some(value) => request.header("Authorization", value),
        None => request,
    }
}

#[tauri::command]
pub fn account_status(app: AppHandle) -> AccountStatus {
    status_of(&app)
}

/// For requests the webview sends itself (agent steps): the header value,
/// or null when signed out.
#[tauri::command]
pub async fn account_bearer(app: AppHandle) -> Option<String> {
    bearer(&app).await
}

#[tauri::command]
pub async fn account_sign_out(app: AppHandle, state: tauri::State<'_, AccountState>) -> Result<(), String> {
    let mut inner = state.0.lock().await;
    if let Some((refresh_token, _, _)) = load_account(&app) {
        // Best effort: signing out locally must work offline too.
        let _ = reqwest::Client::new()
            .post(format!("{}/auth/logout", API_BASE_URL))
            .header("X-Pointr-Client-Key", CLIENT_KEY)
            .json(&serde_json::json!({ "refresh_token": refresh_token }))
            .timeout(Duration::from_secs(5))
            .send()
            .await;
    }
    inner.access = None;
    inner.access_expires = None;
    inner.pending_state = None;
    save_account(&app, None)?;
    drop(inner);
    announce(&app);
    Ok(())
}

async fn accounts_on(state: &AccountState) -> bool {
    if let Some(known) = state.0.lock().await.accounts_on {
        return known;
    }
    let health = reqwest::Client::new()
        .get(format!("{}/health", API_BASE_URL))
        .timeout(Duration::from_secs(3))
        .send()
        .await;
    let Ok(res) = health else {
        return false; // unreachable: ask again next time
    };
    let on = res
        .json::<serde_json::Value>()
        .await
        .ok()
        .and_then(|v| v.get("accounts").and_then(|a| a.as_bool()))
        .unwrap_or(false);
    state.0.lock().await.accounts_on = Some(on);
    on
}

/// True when the user can't run anything yet: the backend offers accounts,
/// no own key is stored for the chosen provider, and nobody is signed in.
/// The overlay then offers the two ways in (main.js askSetupChoiceIfNeeded).
#[tauri::command]
pub async fn account_setup_needed(app: AppHandle, state: tauri::State<'_, AccountState>) -> Result<bool, String> {
    if crate::commands::settings::has_own_key(&app) || load_account(&app).is_some() {
        return Ok(false);
    }
    Ok(accounts_on(&state).await)
}

/// Today's credits for the overlay's meter, only when requests run on the
/// account (signed in, no own key for the chosen provider); null otherwise,
/// or when the backend can't be reached.
#[tauri::command]
pub async fn account_meter(app: AppHandle) -> Option<serde_json::Value> {
    if crate::commands::settings::uses_own_key(&app) || load_account(&app).is_none() {
        return None;
    }
    account_usage(app).await.ok()?.get("credits").cloned()
}

#[tauri::command]
/// Shows Settings, optionally on a given tab (settings.js showTab).
pub fn open_settings(app: AppHandle, tab: Option<String>) {
    if let Some(win) = app.get_webview_window("settings") {
        if let Some(tab) = tab {
            let _ = win.emit("settings-tab", tab);
        }
        let _ = win.show();
        let _ = win.set_focus();
    }
}

/// The account and today's credits, from /api/me.
#[tauri::command]
pub async fn account_usage(app: AppHandle) -> Result<serde_json::Value, String> {
    let request = reqwest::Client::new()
        .get(format!("{}/api/me", API_BASE_URL))
        .header("X-Pointr-Client-Key", CLIENT_KEY);
    let res = with_bearer(&app, request)
        .await
        .send()
        .await
        .map_err(|e| format!("Couldn't reach Pointr: {}", e))?;
    if !res.status().is_success() {
        let status = res.status();
        return Err(backend_error(status, &res.text().await.unwrap_or_default()));
    }
    res.json().await.map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn auth_links_are_parsed_and_others_ignored() {
        assert_eq!(
            parse_auth_link("pointr://auth?code=abc&state=xyz"),
            Some(("abc".into(), "xyz".into()))
        );
        assert_eq!(parse_auth_link("pointr://auth/?state=xyz&code=a%2Bb"), Some(("a+b".into(), "xyz".into())));
        assert_eq!(parse_auth_link("pointr://auth?code=abc"), None);
        assert_eq!(parse_auth_link("pointr://auth?code=&state=x"), None);
        assert_eq!(parse_auth_link("pointr://other?code=a&state=b"), None);
        assert_eq!(parse_auth_link("https://auth?code=a&state=b"), None);
        assert_eq!(parse_auth_link("not a url"), None);
    }

    #[test]
    fn backend_errors_become_codes_the_frontend_knows() {
        let s = |n| reqwest::StatusCode::from_u16(n).unwrap();
        assert_eq!(
            backend_error(s(402), r#"{"detail":{"error":"out_of_credits","remaining":0,"resets_at":"2026-12-09T00:00:00Z"}}"#),
            "OUT_OF_CREDITS:2026-12-09T00:00:00Z"
        );
        assert_eq!(backend_error(s(401), r#"{"detail":{"error":"sign_in_required"}}"#), "SIGN_IN_REQUIRED");
        assert_eq!(backend_error(s(401), r#"{"detail":{"error":"invalid_token"}}"#), "SIGN_IN_REQUIRED");
        assert_eq!(
            backend_error(s(403), r#"{"detail":{"error":"own_key_required","feature":"agent_task"}}"#),
            "OWN_KEY_REQUIRED"
        );
        assert_eq!(backend_error(s(403), r#"{"detail":{"error":"device_limit"}}"#), "DEVICE_LIMIT");
        assert_eq!(backend_error(s(429), r#"{"detail":{"error":"rate_limited"}}"#), "RATE_LIMITED");
        assert_eq!(backend_error(s(500), "boom"), "Backend error: boom");
        assert_eq!(backend_error(s(401), r#"{"detail":"Invalid or missing client key"}"#),
            r#"Backend error: {"detail":"Invalid or missing client key"}"#);
    }

    #[test]
    fn device_id_is_a_salted_hash() {
        let h = hash_device("1234-abcd");
        assert_eq!(h.len(), 64);
        assert!(h.chars().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        assert_eq!(h, hash_device("1234-abcd"));
        assert_ne!(h, hash_device("1234-abce"));
        assert!(!h.contains("1234"));
    }
}
