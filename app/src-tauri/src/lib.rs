pub mod api_config;
pub mod capture;
pub mod overlay;
pub mod commands;
pub mod voice;

use std::sync::Mutex;
use crate::capture::cursor::MonitorInfo;

pub struct CaptureState {
    pub image_bytes: Vec<u8>,
    pub monitor: Option<MonitorInfo>,
    pub cursor_norm: Option<(f32, f32)>,
    pub active_window_title: String,
    pub app_name: String,
    pub session_id: String,
    /// Conversation thread: unlike session_id (one per foreground app) it
    /// follows the user across apps, so a follow-up or an agent task can
    /// refer back to a question asked in another window. See SessionState.
    pub thread_id: String,
    pub session_duration_secs: f64,
    /// HWND of the window that was foreground at capture time — restored
    /// before an agent action types into "the focused field", since by
    /// execution time Pointr's own window has OS focus instead. See
    /// capture::context::AppContext::hwnd for why this needs to be captured
    /// this early rather than looked up fresh at execution time.
    pub target_hwnd: isize,
}

/// One app's ongoing session: when it started, and when it was last touched
/// (used to decide whether returning to this app resumes it or starts over).
struct AppSession {
    session_id: String,
    started_at: std::time::Instant,
    last_active_at: std::time::Instant,
}

const SESSION_IDLE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(30 * 60);
/// A conversation thread ends after this long without a capture. Shorter
/// than the per-app session timeout (and the backend's own expiry) because
/// a follow-up is only meaningful soon after what it follows.
const THREAD_IDLE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(10 * 60);
/// Safety cap on distinct apps tracked at once — realistically dozens at
/// most in a single run, but bounds memory if something churns through many.
const MAX_TRACKED_APPS: usize = 50;

/// Keyed by app_name, so switching away and back (e.g. Chrome -> VS Code ->
/// Chrome) resumes the same session_id and dwell-time clock for VS Code
/// rather than starting a fresh one — as long as it hasn't been more than
/// SESSION_IDLE_TIMEOUT since that app was last active, in which case it's
/// treated as stale and a new session starts. Backend builds up a short
/// history of recent Q&A per session_id instead of treating every capture as
/// a cold start (see session_memory.py).
struct SessionState {
    sessions: std::collections::HashMap<String, AppSession>,
    /// (thread id, when it was last used)
    thread: Option<(String, std::time::Instant)>,
}

impl SessionState {
    fn new() -> Self {
        Self {
            sessions: std::collections::HashMap::new(),
            thread: None,
        }
    }

    /// The current conversation thread id, starting a new one if the last
    /// capture was more than THREAD_IDLE_TIMEOUT ago. Called on every capture.
    fn thread(&mut self) -> String {
        let now = std::time::Instant::now();
        let live = matches!(&self.thread, Some((_, last)) if now.duration_since(*last) <= THREAD_IDLE_TIMEOUT);
        if !live {
            self.thread = Some((uuid::Uuid::new_v4().to_string(), now));
        }
        let entry = self.thread.as_mut().unwrap();
        entry.1 = now;
        entry.0.clone()
    }

    /// Returns (session_id, seconds since this app's session started).
    fn resolve(&mut self, current_app_name: &str) -> (String, f64) {
        let now = std::time::Instant::now();

        let expired = match self.sessions.get(current_app_name) {
            Some(s) => now.duration_since(s.last_active_at) > SESSION_IDLE_TIMEOUT,
            None => true,
        };

        if expired {
            if self.sessions.len() >= MAX_TRACKED_APPS {
                if let Some(oldest_key) = self
                    .sessions
                    .iter()
                    .min_by_key(|(_, s)| s.last_active_at)
                    .map(|(k, _)| k.clone())
                {
                    self.sessions.remove(&oldest_key);
                }
            }
            self.sessions.insert(
                current_app_name.to_string(),
                AppSession {
                    session_id: uuid::Uuid::new_v4().to_string(),
                    started_at: now,
                    last_active_at: now,
                },
            );
        } else if let Some(s) = self.sessions.get_mut(current_app_name) {
            s.last_active_at = now;
        }

        let s = self.sessions.get(current_app_name).unwrap();
        (s.session_id.clone(), s.started_at.elapsed().as_secs_f64())
    }
}

/// Shared first step for both hotkey paths: where's the cursor, which monitor
/// is it on, and what does that monitor look like right now. Returns the raw
/// decoded frame, not PNG bytes — see `capture::screen::capture_monitor`.
fn capture_now() -> anyhow::Result<(image::RgbaImage, MonitorInfo, (f32, f32), &'static str)> {
    let (pos, monitor) = capture::cursor::get_cursor_and_monitor()?;
    let (img, method) = capture::screen::capture_monitor(&monitor)?;
    let method_str = match method {
        capture::screen::CaptureMethod::Wgc => "WGC",
        capture::screen::CaptureMethod::Gdi => "GDI",
    };
    let coords = capture::coords::normalize_cursor(pos.x, pos.y, &monitor);
    Ok((img, monitor, (coords.x_norm, coords.y_norm), method_str))
}

/// Secondary (region-select) hotkey path — unchanged behavior: capture the
/// monitor, show the full-screenshot overlay, let the user drag a crop box.
#[tauri::command]
fn trigger_capture(
    app: tauri::AppHandle,
    state: tauri::State<'_, Mutex<CaptureState>>,
    session: tauri::State<'_, Mutex<SessionState>>,
) -> Result<String, String> {
    let (img, monitor, cursor_norm, method_str) = capture_now()
        .map_err(|e| format!("Capture failed: {}", e))?;
    let resized = capture::resize::cap_long_edge(&img);
    let image_bytes = capture::resize::encode_png(&resized)
        .map_err(|e| format!("Failed to encode capture: {}", e))?;
    let ctx = capture::context::get_foreground_app_context();
    let (session_id, session_duration_secs) = session.lock().unwrap().resolve(&ctx.app_name);
    let thread_id = session.lock().unwrap().thread();

    {
        let mut state_lock = state.lock().unwrap();
        state_lock.image_bytes = image_bytes.clone();
        state_lock.monitor = Some(monitor.clone());
        state_lock.cursor_norm = Some(cursor_norm);
        state_lock.active_window_title = ctx.describe();
        state_lock.app_name = ctx.app_name;
        state_lock.session_id = session_id;
        state_lock.thread_id = thread_id;
        state_lock.session_duration_secs = session_duration_secs;
        state_lock.target_hwnd = ctx.hwnd;
    }

    overlay::window::show_overlay(&app, &monitor, &image_bytes)
        .map_err(|e| format!("Failed to show overlay: {}", e))?;

    Ok(format!(
        "Captured {} bytes via {}. Monitor {}x{}@{}, origin ({}, {})",
        image_bytes.len(),
        method_str,
        monitor.width_px,
        monitor.height_px,
        monitor.dpi,
        monitor.origin_x,
        monitor.origin_y
    ))
}

/// Primary hotkey path: capture, burn a marker into the image at the actual
/// cursor position, and hand off to the frontend to send it straight to the
/// backend — no region selection in the loop.
///
/// `event` is what the frontend is told once the overlay is in place:
/// "show-overlay-direct" opens the typed question box, "voice-listening"
/// shows the push-to-talk listening state instead. The capture itself is
/// identical either way.
fn trigger_capture_direct(
    app: &tauri::AppHandle,
    state: &tauri::State<'_, Mutex<CaptureState>>,
    session: &tauri::State<'_, Mutex<SessionState>>,
    event: &str,
) -> Result<String, String> {
    let (mut img, monitor, cursor_norm, method_str) = capture_now()
        .map_err(|e| format!("Capture failed: {}", e))?;
    // Read this now, not after the overlay is shown — once show_overlay_direct
    // focuses our own window below, GetForegroundWindow would report Pointr
    // itself instead of whatever the user was actually looking at.
    let ctx = capture::context::get_foreground_app_context();
    let (session_id, session_duration_secs) = session.lock().unwrap().resolve(&ctx.app_name);
    let thread_id = session.lock().unwrap().thread();

    let cursor_px_x = (cursor_norm.0 * monitor.width_px as f32) as i64;
    let cursor_px_y = (cursor_norm.1 * monitor.height_px as f32) as i64;
    // Marker drawn against the full-resolution frame (before resize) so
    // cursor_px_x/y — computed from the full-res monitor dimensions — land in
    // the right place; a uniform resize afterward keeps it proportionally
    // correct, just smaller.
    capture::marker::draw_cursor_marker(&mut img, cursor_px_x, cursor_px_y);
    let resized = capture::resize::cap_long_edge(&img);
    let marked_bytes = capture::resize::encode_png(&resized)
        .map_err(|e| format!("Failed to encode capture: {}", e))?;

    {
        let mut state_lock = state.lock().unwrap();
        state_lock.image_bytes = marked_bytes.clone();
        state_lock.monitor = Some(monitor.clone());
        state_lock.cursor_norm = Some(cursor_norm);
        state_lock.active_window_title = ctx.describe();
        state_lock.app_name = ctx.app_name;
        state_lock.session_id = session_id;
        state_lock.thread_id = thread_id;
        state_lock.session_duration_secs = session_duration_secs;
        state_lock.target_hwnd = ctx.hwnd;
    }

    // Upload now, while the user types or speaks, so the question only has
    // to carry a reference (commands/stage.rs).
    commands::stage::begin(app, marked_bytes.clone());

    overlay::window::show_overlay_direct(app, &monitor, event)
        .map_err(|e| format!("Failed to show overlay: {}", e))?;

    Ok(format!(
        "Captured {} bytes via {} (direct mode). Monitor {}x{}@{}",
        marked_bytes.len(),
        method_str,
        monitor.width_px,
        monitor.height_px,
        monitor.dpi,
    ))
}

/// Push-to-talk's capture: the same screenshot, marker and app context as
/// the typed hotkey, taken the moment voice engages.
pub(crate) fn capture_for_voice(app: &tauri::AppHandle) -> Result<(), String> {
    let state = app.state::<Mutex<CaptureState>>();
    let session = app.state::<Mutex<SessionState>>();
    trigger_capture_direct(app, &state, &session, "voice-listening").map(|_| ())
}

use tauri::{Emitter, Manager};
use tauri_plugin_global_shortcut::GlobalShortcutExt;

fn escape_shortcut() -> tauri_plugin_global_shortcut::Shortcut {
    use tauri_plugin_global_shortcut::{Code, Shortcut};
    Shortcut::new(None, Code::Escape)
}

/// Click-through windows (`setIgnoreCursorEvents(true)`, used while the answer
/// is shown so the overlay never blocks the app underneath) are unreliable
/// about keeping OS keyboard focus on Windows — the DOM `keydown` listener for
/// Escape can silently stop firing. Routed through the global-shortcut plugin
/// instead, since that's how the hotkeys already work regardless of focus.
/// Registered only while the overlay is actually showing a response, so it
/// doesn't swallow Escape presses meant for other apps the rest of the time.
#[tauri::command]
fn enable_escape_dismiss(app: tauri::AppHandle) -> Result<(), String> {
    app.global_shortcut()
        .register(escape_shortcut())
        .map_err(|e| format!("Failed to register Escape: {}", e))
}

fn space_shortcut() -> tauri_plugin_global_shortcut::Shortcut {
    use tauri_plugin_global_shortcut::{Code, Shortcut};
    Shortcut::new(None, Code::Space)
}

fn enter_shortcut() -> tauri_plugin_global_shortcut::Shortcut {
    use tauri_plugin_global_shortcut::{Code, Shortcut};
    Shortcut::new(None, Code::Enter)
}

/// Space and Enter while a paused explanation is waiting to be resumed. Same
/// mechanism as Escape above and for the same reason (the overlay is
/// click-through and never takes focus; switching a transparent window to
/// interactive and focusing it while it is already showing turned the whole
/// overlay white). Registered only while the resume prompt is up, so they
/// aren't swallowed from other apps the rest of the time.
#[tauri::command]
fn enable_resume_keys(app: tauri::AppHandle) -> Result<(), String> {
    let keys = app.global_shortcut();
    keys.register(space_shortcut())
        .map_err(|e| format!("Failed to register Space: {}", e))?;
    if let Err(e) = keys.register(enter_shortcut()) {
        let _ = keys.unregister(space_shortcut());
        return Err(format!("Failed to register Enter: {}", e));
    }
    Ok(())
}

#[tauri::command]
fn disable_resume_keys(app: tauri::AppHandle) -> Result<(), String> {
    let keys = app.global_shortcut();
    // Each is attempted regardless of the other; not being registered is fine.
    let _ = keys.unregister(space_shortcut());
    let _ = keys.unregister(enter_shortcut());
    Ok(())
}

#[tauri::command]
fn disable_escape_dismiss(app: tauri::AppHandle) -> Result<(), String> {
    app.global_shortcut()
        .unregister(escape_shortcut())
        .map_err(|e| format!("Failed to unregister Escape: {}", e))
}

/// Without this, the process defaults to DPI-unaware on Windows, which makes
/// `GetCursorPos` (capture/cursor.rs) return coordinates virtualized/scaled
/// to 96 DPI — while `GetMonitorInfoW`'s monitor rect (used for the same
/// normalization) is always real physical pixels. At any scaling other than
/// 100% that mismatch puts the cursor marker in the wrong place (e.g. at
/// 125%/120 DPI, systematically shifted toward the top-left). Must be called
/// before any window is created, so this runs first thing in `run()`.
fn set_dpi_awareness() {
    use windows::Win32::UI::HiDpi::{
        SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    };
    unsafe {
        if let Err(e) = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) {
            eprintln!("Failed to set per-monitor DPI awareness: {}", e);
        }
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    set_dpi_awareness();

    tauri::Builder::default()
        // Must be the first plugin: a second launch (e.g. Windows opening a
        // pointr:// sign-in link) hands its arguments to the running app and
        // exits; with the deep-link feature those links reach on_open_url.
        .plugin(tauri_plugin_single_instance::init(|_app, _args, _cwd| {}))
        .plugin(tauri_plugin_deep_link::init())
        .manage(commands::account::AccountState::default())
        .manage(Mutex::new(CaptureState {
            image_bytes: Vec::new(),
            monitor: None,
            cursor_norm: None,
            active_window_title: String::new(),
            app_name: String::new(),
            session_id: String::new(),
            thread_id: String::new(),
            session_duration_secs: 0.0,
            target_hwnd: 0,
        }))
        .manage(Mutex::new(SessionState::new()))
        .manage(Mutex::new(commands::stage::StageState::new()))
        .manage(commands::tts::TtsState::new())
        .manage(Mutex::new(None::<commands::browser::BrowserSession>))
        .invoke_handler(tauri::generate_handler![
            api_config::get_api_config,
            trigger_capture,
            commands::analyze::process_crop,
            commands::analyze::process_direct,
            commands::analyze::process_explain_stream,
            commands::analyze::get_current_screenshot_base64,
            commands::analyze::get_active_window_title,
            commands::analyze::get_conversation_ids,
            commands::analyze::capture_fresh_screenshot,
            commands::clipboard::read_clipboard,
            commands::clipboard::write_clipboard,
            commands::tts::speak_text,
            commands::tts::stop_speech,
            commands::settings::list_voices,
            commands::settings::get_selected_voice,
            commands::settings::set_selected_voice,
            commands::settings::get_speech_enabled,
            commands::settings::set_speech_enabled,
            commands::settings::get_action_permission,
            commands::settings::set_action_permission,
            commands::settings::save_github_token,
            commands::settings::get_github_token_status,
            commands::settings::clear_github_token,
            commands::settings::get_github_token_for_request,
            commands::settings::save_gemini_key,
            commands::settings::get_gemini_key_status,
            commands::settings::clear_gemini_key,
            commands::settings::get_gemini_key_for_request,
            commands::settings::save_tavily_key,
            commands::settings::get_tavily_key_status,
            commands::settings::clear_tavily_key,
            commands::settings::get_tavily_key_for_request,
            commands::settings::save_openai_key,
            commands::settings::get_openai_key_status,
            commands::settings::clear_openai_key,
            commands::settings::get_model_settings,
            commands::settings::set_llm_provider,
            commands::settings::set_llm_model,
            commands::settings::get_llm_request_fields,
            commands::settings::list_models,
            commands::actions::execute_type_text,
            commands::actions::execute_open_app,
            commands::actions::execute_click,
            commands::actions::execute_key_press,
            commands::actions::execute_scroll,
            commands::update::check_for_update,
            commands::update::open_release_page,
            commands::history::save_agent_trace,
            commands::history::get_agent_history,
            commands::history::clear_agent_history,
            commands::history::save_run_debug_screenshots,
            commands::settings::get_telemetry_enabled,
            commands::settings::set_telemetry_enabled,
            commands::settings::get_telemetry_prompt_shown,
            commands::settings::set_telemetry_prompt_shown,
            commands::telemetry::capture_telemetry_event,
            commands::browser::start_browser_session,
            commands::browser::browser_navigate,
            commands::browser::browser_snapshot,
            commands::browser::browser_click,
            commands::browser::browser_type,
            commands::browser::close_browser_session,
            commands::stage::get_screenshot_for_request,
            voice::get_voice_status,
            voice::download_voice_model,
            voice::set_voice_enabled,
            voice::set_stt_engine,
            enable_escape_dismiss,
            disable_escape_dismiss,
            enable_resume_keys,
            disable_resume_keys,
            commands::account::account_sign_in,
            commands::account::account_sign_out,
            commands::account::account_status,
            commands::account::account_usage,
            commands::account::account_setup_needed,
            commands::account::open_settings,
            commands::account::account_meter,
            commands::settings::get_pay_with,
            commands::settings::set_pay_with,
            commands::account::account_bearer
        ])
        .setup(|app| {
            {
                use tauri_plugin_deep_link::DeepLinkExt;
                // Installed builds get the scheme from the installer; this
                // also points it at a dev build, so sign-in works there too.
                #[cfg(windows)]
                if let Err(e) = app.deep_link().register_all() {
                    eprintln!("[account] couldn't register pointr:// links: {}", e);
                }
                let handle = app.handle().clone();
                app.deep_link().on_open_url(move |event| {
                    for url in event.urls() {
                        commands::account::handle_deep_link(&handle, url.as_str());
                    }
                });
            }
            use tauri_plugin_global_shortcut::{Code, Modifiers, Shortcut, ShortcutState};
            // Primary: single press, immediate capture + analyze, no region select.
            let primary = Shortcut::new(Some(Modifiers::CONTROL | Modifiers::ALT), Code::Space);
            // Secondary: manual drag-to-crop flow, demoted behind an extra modifier.
            let region_select = Shortcut::new(Some(Modifiers::CONTROL | Modifiers::ALT | Modifiers::SHIFT), Code::Space);
            let escape = escape_shortcut();
            let space = space_shortcut();
            let enter = enter_shortcut();

            app.handle().plugin(
                tauri_plugin_global_shortcut::Builder::new()
                    .with_handler(move |_app, shortcut, event| {
                        if event.state() != ShortcutState::Pressed {
                            return;
                        }
                        if shortcut == &primary {
                            println!("Primary hotkey pressed — direct capture + analyze...");
                            let state = _app.state::<Mutex<CaptureState>>();
                            let session = _app.state::<Mutex<SessionState>>();
                            match trigger_capture_direct(_app, &state, &session, "show-overlay-direct") {
                                Ok(res) => println!("{}", res),
                                Err(e) => eprintln!("Direct capture error: {}", e),
                            }
                        } else if shortcut == &region_select {
                            println!("Region-select hotkey pressed — manual crop flow...");
                            let state = _app.state::<Mutex<CaptureState>>();
                            let session = _app.state::<Mutex<SessionState>>();
                            match trigger_capture(_app.clone(), state, session) {
                                Ok(res) => println!("{}", res),
                                Err(e) => eprintln!("Capture error: {}", e),
                            }
                        } else if shortcut == &escape {
                            // Only registered while an answer is showing (see
                            // enable_escape_dismiss) — just tell the frontend
                            // to run its existing dismiss path.
                            let _ = _app.emit("dismiss-overlay", ());
                        } else if shortcut == &space || shortcut == &enter {
                            // Only registered while a paused explanation is
                            // waiting to be resumed (enable_resume_keys).
                            let _ = _app.emit("explain-resume-key", ());
                        }
                    })
                    .build(),
            )?;

            app.global_shortcut().register(primary)?;
            app.global_shortcut().register(region_select)?;

            // Push-to-talk (hold Ctrl+Win): its own keyboard hook, since
            // the shortcut plugin can't register a modifiers-only hold.
            voice::start(app.handle());

            // Tray icon: the only way to reach Settings or quit cleanly,
            // since the overlay window itself is borderless/hidden-by-default
            // and there was previously no exit path other than Task Manager.
            use tauri::menu::{Menu, MenuItem};
            use tauri::tray::TrayIconBuilder;

            let settings_item = MenuItem::with_id(app, "settings", "Settings...", true, None::<&str>)?;
            let history_item = MenuItem::with_id(app, "history", "Agent History...", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "Quit Pointr", true, None::<&str>)?;
            let tray_menu = Menu::with_items(app, &[&settings_item, &history_item, &quit_item])?;

            TrayIconBuilder::new()
                .icon(app.default_window_icon().unwrap().clone())
                .menu(&tray_menu)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "settings" => {
                        if let Some(win) = app.get_webview_window("settings") {
                            let _ = win.show();
                            let _ = win.set_focus();
                        }
                    }
                    "history" => {
                        if let Some(win) = app.get_webview_window("history") {
                            let _ = win.show();
                            let _ = win.set_focus();
                        }
                    }
                    "quit" => app.exit(0),
                    _ => {}
                })
                .build(app)?;

            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}

#[cfg(test)]
mod dpi_tests {
    use super::*;
    use windows::Win32::UI::WindowsAndMessaging::SetCursorPos;

    // The OS cursor is global state, so any two tests that move it will
    // fight if cargo runs them in parallel — which is exactly what
    // happened: this test's (0.25, 0.6) target showed up as a bogus
    // "landed" reading inside the click-coordinate test. Both lock this
    // before touching the cursor. Poisoning is ignored deliberately: a
    // panic in one cursor test shouldn't cascade into failing the other.
    pub(crate) static CURSOR_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    /// Regression test for the DPI-awareness bug: moves the real system
    /// cursor to known fractional positions on the current monitor (whatever
    /// DPI scaling this machine actually has) and asserts our own
    /// get_cursor_and_monitor + normalize_cursor pipeline reports those same
    /// fractions back. Without set_dpi_awareness(), GetCursorPos returns
    /// coordinates virtualized to 96 DPI while the monitor rect stays
    /// physical, so at any scaling != 100% this would fail by roughly the
    /// scale-factor ratio (e.g. ~0.8x at 125%) — well outside the tolerance.
    #[test]
    fn cursor_normalization_matches_at_current_dpi_scaling() {
        let _guard = CURSOR_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        set_dpi_awareness();

        let (_, monitor) = capture::cursor::get_cursor_and_monitor()
            .expect("failed to read initial cursor/monitor");
        println!(
            "Testing against monitor {}x{}@{} DPI, origin ({}, {})",
            monitor.width_px, monitor.height_px, monitor.dpi, monitor.origin_x, monitor.origin_y
        );

        let test_fractions: [(f32, f32); 4] = [(0.1, 0.1), (0.5, 0.5), (0.9, 0.75), (0.25, 0.6)];
        let tolerance = 0.02; // 2% of screen dimension

        for (x_frac, y_frac) in test_fractions {
            let target_x = monitor.origin_x + (x_frac * monitor.width_px as f32) as i32;
            let target_y = monitor.origin_y + (y_frac * monitor.height_px as f32) as i32;

            unsafe {
                SetCursorPos(target_x, target_y).expect("SetCursorPos failed");
            }

            let (pos, monitor_after) = capture::cursor::get_cursor_and_monitor()
                .expect("failed to read cursor/monitor after move");
            let coords = capture::coords::normalize_cursor(pos.x, pos.y, &monitor_after);

            println!(
                "target=({:.2},{:.2}) -> physical=({}, {}) -> normalized=({:.4},{:.4})",
                x_frac, y_frac, pos.x, pos.y, coords.x_norm, coords.y_norm
            );

            assert!(
                (coords.x_norm - x_frac).abs() < tolerance,
                "x_norm mismatch at target ({}, {}): got {}, expected ~{} (tolerance {})",
                x_frac, y_frac, coords.x_norm, x_frac, tolerance
            );
            assert!(
                (coords.y_norm - y_frac).abs() < tolerance,
                "y_norm mismatch at target ({}, {}): got {}, expected ~{} (tolerance {})",
                x_frac, y_frac, coords.y_norm, y_frac, tolerance
            );
        }
    }
}
