use tauri::{AppHandle, Emitter, State};
use serde::{Deserialize, Serialize};
use crate::CaptureState;
use crate::api_config::{API_BASE_URL, CLIENT_KEY};
use base64::Engine;
use futures_util::StreamExt;
use std::sync::Mutex;

#[derive(Debug, Deserialize)]
pub struct Rect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

#[derive(Debug, Serialize)]
pub struct AnalyzeResponse {
    pub answer_text: String,
    pub pointer_target: Option<serde_json::Value>,
}

#[derive(Debug, Deserialize, Serialize)]
pub struct StoryboardStep {
    pub narration: String,
    pub shape: Option<String>,
    pub x_norm: Option<f32>,
    pub y_norm: Option<f32>,
    pub x2_norm: Option<f32>,
    pub y2_norm: Option<f32>,
}

#[derive(Debug, Deserialize, Serialize)]
pub struct StoryboardResponse {
    pub steps: Vec<StoryboardStep>,
}

/// The `agent:` flow POSTs straight from JS via `fetch`, not through a Rust
/// command like process_direct/process_crop, so it has no other way to reach
/// the current capture — this hands it over as base64 the same way those
/// commands already encode it inline. Empty string (not an error) if nothing's
/// been captured yet, since not every agent task needs to see the screen.
#[tauri::command]
pub fn get_current_screenshot_base64(state: State<'_, Mutex<CaptureState>>) -> Result<String, String> {
    let state_lock = state.lock().unwrap();
    if state_lock.image_bytes.is_empty() {
        return Ok(String::new());
    }
    Ok(base64::engine::general_purpose::STANDARD.encode(&state_lock.image_bytes))
}

/// Multi-step agent loop: unlike `get_current_screenshot_base64` (the stale
/// capture from whenever the hotkey was originally pressed), each step needs
/// a FRESH screenshot — the previous step's click/type/open_app just changed
/// what's on screen. Captures the same monitor the sequence started on
/// (recorded in `CaptureState` already) rather than re-deriving from the
/// current cursor position, since our own clicks move the cursor around
/// within that monitor and shouldn't cause a monitor switch mid-sequence.
/// No marker burn-in needed here — this is for the model's eyes, not a
/// human looking at a pointer.
#[tauri::command]
pub fn capture_fresh_screenshot(state: State<'_, Mutex<CaptureState>>) -> Result<String, String> {
    let monitor = state
        .lock()
        .unwrap()
        .monitor
        .clone()
        .ok_or_else(|| "No monitor recorded for this session".to_string())?;

    let (img, _method) = crate::capture::screen::capture_monitor(&monitor)
        .map_err(|e| format!("Capture failed: {}", e))?;
    let resized = crate::capture::resize::cap_long_edge(&img);
    let png_bytes = crate::capture::resize::encode_png(&resized)
        .map_err(|e| format!("Failed to encode capture: {}", e))?;

    Ok(base64::engine::general_purpose::STANDARD.encode(&png_bytes))
}

/// For the action-confirm prompt's "Type into {target}" display — the window
/// title captured at the original hotkey press (same source `target_hwnd`
/// focus-restoration uses), so what's shown matches where the text will
/// actually land.
#[tauri::command]
pub fn get_active_window_title(state: State<'_, Mutex<CaptureState>>) -> Result<String, String> {
    Ok(state.lock().unwrap().active_window_title.clone())
}

/// Ids for work the frontend sends itself (agent tasks), so it joins the same
/// conversation as the questions asked through the Rust commands: `thread_id`
/// follows the user across apps, `session_id` is the foreground app's.
#[tauri::command]
pub fn get_conversation_ids(state: State<'_, Mutex<CaptureState>>) -> serde_json::Value {
    let state_lock = state.lock().unwrap();
    serde_json::json!({
        "session_id": state_lock.session_id,
        "thread_id": state_lock.thread_id,
    })
}

/// Adds the provider/model chosen in Settings (and the OpenAI key, only
/// when OpenAI is the provider) to a request payload.
fn add_llm_fields(app: &AppHandle, payload: &mut serde_json::Value) {
    if let (Some(target), serde_json::Value::Object(fields)) = (
        payload.as_object_mut(),
        crate::commands::settings::llm_request_fields(app),
    ) {
        target.extend(fields);
    }
}

/// POSTs to the backend's streaming endpoint and forwards each answer chunk
/// to the frontend as it arrives (event `analyze-stream-chunk`, tagged with
/// `request_id` so a stale/superseded request's chunks can be told apart
/// from the current one). Resolves once the stream's final "done" event
/// arrives, with the full answer + optional pointer target.
///
/// `staged`: the payload's screenshot is the current full capture, so the
/// copy already uploaded in the background (commands/stage.rs) can be
/// referenced instead of re-sent. False for a region crop, which is a
/// different image.
async fn post_and_stream(
    app: &AppHandle,
    request_id: &str,
    payload: serde_json::Value,
    staged: bool,
) -> Result<AnalyzeResponse, String> {
    println!("[{}] POST /api/analyze-screen-stream", request_id);
    let url = format!("{}/api/analyze-screen-stream", API_BASE_URL);

    let res = if staged {
        crate::commands::stage::post_with_staged_screenshot(app, &url, payload).await?
    } else {
        let request = reqwest::Client::new().post(&url).header("X-Pointr-Client-Key", CLIENT_KEY);
        crate::commands::account::with_bearer(app, request)
            .await
            .json(&payload)
            .send()
            .await
            .map_err(|e| format!("HTTP request failed: {}", e))?
    };

    if !res.status().is_success() {
        let status = res.status();
        let err_text = res.text().await.unwrap_or_default();
        return Err(crate::commands::account::backend_error(status, &err_text));
    }

    let mut stream = res.bytes_stream();
    let mut buffer = String::new();
    let mut final_answer = String::new();
    let mut final_pointer: Option<serde_json::Value> = None;
    let mut chunk_count = 0u32;

    while let Some(chunk) = stream.next().await {
        let bytes = chunk.map_err(|e| format!("Stream read failed: {}", e))?;
        buffer.push_str(&String::from_utf8_lossy(&bytes));

        while let Some(pos) = buffer.find('\n') {
            let line: String = buffer.drain(..=pos).collect();
            let line = line.trim();
            if line.is_empty() {
                continue;
            }

            let event: serde_json::Value = match serde_json::from_str(line) {
                Ok(v) => v,
                Err(_) => continue, // tolerate a malformed line rather than aborting the stream
            };

            match event.get("type").and_then(|v| v.as_str()) {
                Some("chunk") => {
                    if let Some(text) = event.get("text").and_then(|v| v.as_str()) {
                        chunk_count += 1;
                        let emit_result = app.emit(
                            "analyze-stream-chunk",
                            serde_json::json!({ "request_id": request_id, "text": text }),
                        );
                        if let Err(e) = emit_result {
                            eprintln!("[{}] failed to emit analyze-stream-chunk: {}", request_id, e);
                        }
                    }
                }
                Some("done") => {
                    final_answer = event
                        .get("answer_text")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    final_pointer = event.get("pointer_target").cloned().filter(|v| !v.is_null());
                    println!(
                        "[{}] done: {} chunk(s), answer_len={}, pointer={}",
                        request_id,
                        chunk_count,
                        final_answer.len(),
                        final_pointer.is_some()
                    );
                }
                _ => {}
            }
        }
    }

    println!("[{}] stream ended, returning to frontend", request_id);
    Ok(AnalyzeResponse {
        answer_text: final_answer,
        pointer_target: final_pointer,
    })
}

#[tauri::command]
pub async fn process_crop(
    app: AppHandle,
    rect: Rect,
    query: Option<String>,
    request_id: String,
    state: State<'_, Mutex<CaptureState>>,
) -> Result<AnalyzeResponse, String> {
    let (monitor, image_base64, active_window_title, app_name, session_id, thread_id, session_duration_secs) = {
        let state_lock = state.lock().unwrap();
        if state_lock.image_bytes.is_empty() {
            return Err("No image captured".into());
        }
        let monitor = state_lock.monitor.clone().unwrap();
        let image_base64 = base64::engine::general_purpose::STANDARD.encode(&state_lock.image_bytes);
        (
            monitor,
            image_base64,
            state_lock.active_window_title.clone(),
            state_lock.app_name.clone(),
            state_lock.session_id.clone(),
            state_lock.thread_id.clone(),
            state_lock.session_duration_secs,
        )
    };

    // Calculate normalized cursor from the center of the crop
    let center_x = rect.x + (rect.width / 2);
    let center_y = rect.y + (rect.height / 2);
    let coords = crate::capture::coords::normalize_cursor(
        monitor.origin_x + center_x,
        monitor.origin_y + center_y,
        &monitor,
    );

    let query_text = query.unwrap_or_else(|| "What is this?".to_string());
    let timestamp = chrono::Utc::now().to_rfc3339();
    let gemini_api_key = crate::commands::settings::get_gemini_key_for_request(app.clone()).unwrap_or_default();

    let mut payload = serde_json::json!({
        "screenshot_base64": image_base64,
        "cursor_position": {
            "x_norm": coords.x_norm,
            "y_norm": coords.y_norm
        },
        "screen_resolution": {
            "width": monitor.width_px,
            "height": monitor.height_px
        },
        "active_window_title": active_window_title,
        "app_name": app_name,
        "session_duration_secs": session_duration_secs,
        "query_text": query_text,
        "session_id": session_id,
        "thread_id": thread_id,
        "timestamp": timestamp,
        "gemini_api_key": gemini_api_key
    });
    add_llm_fields(&app, &mut payload);

    post_and_stream(&app, &request_id, payload, false).await
}

/// "explain: <topic>" mode. The backend sends each walkthrough step as its own
/// NDJSON line the moment the model finishes writing it, and each one is
/// forwarded to the frontend as an `explain-step` event (tagged with
/// `request_id`, like `analyze-stream-chunk`), so the first sentence can be
/// spoken while the rest is still being generated. Resolves with the number of
/// steps once the stream ends. Reuses the same capture state as the direct-ask
/// flow (current full-monitor screenshot, real cursor position).
#[tauri::command]
pub async fn process_explain_stream(
    app: AppHandle,
    topic: String,
    request_id: String,
    state: State<'_, Mutex<CaptureState>>,
) -> Result<u32, String> {
    let (monitor, image_base64, cursor_norm, active_window_title, app_name, session_id, thread_id, session_duration_secs) = {
        let state_lock = state.lock().unwrap();
        if state_lock.image_bytes.is_empty() {
            return Err("No image captured".into());
        }
        let monitor = state_lock.monitor.clone().unwrap();
        let cursor_norm = state_lock
            .cursor_norm
            .ok_or_else(|| "No cursor position captured".to_string())?;
        let image_base64 = base64::engine::general_purpose::STANDARD.encode(&state_lock.image_bytes);
        (
            monitor,
            image_base64,
            cursor_norm,
            state_lock.active_window_title.clone(),
            state_lock.app_name.clone(),
            state_lock.session_id.clone(),
            state_lock.thread_id.clone(),
            state_lock.session_duration_secs,
        )
    };

    let timestamp = chrono::Utc::now().to_rfc3339();
    let gemini_api_key = crate::commands::settings::get_gemini_key_for_request(app.clone()).unwrap_or_default();
    let mut payload = serde_json::json!({
        "screenshot_base64": image_base64,
        "cursor_position": {
            "x_norm": cursor_norm.0,
            "y_norm": cursor_norm.1
        },
        "screen_resolution": {
            "width": monitor.width_px,
            "height": monitor.height_px
        },
        "active_window_title": active_window_title,
        "app_name": app_name,
        "session_duration_secs": session_duration_secs,
        "query_text": topic,
        "session_id": session_id,
        "thread_id": thread_id,
        "timestamp": timestamp,
        "gemini_api_key": gemini_api_key
    });
    add_llm_fields(&app, &mut payload);

    println!("[{}] POST /api/analyze-explain-stream", request_id);
    let url = format!("{}/api/analyze-explain-stream", API_BASE_URL);
    let res = crate::commands::stage::post_with_staged_screenshot(&app, &url, payload.clone()).await?;

    if res.status() == reqwest::StatusCode::NOT_FOUND {
        // A server that predates the streaming route: fall back to the
        // one-shot walkthrough and hand its steps over the same way.
        println!("[{}] streaming route missing, using /api/analyze-explain", request_id);
        return explain_one_shot(&app, &request_id, payload).await;
    }
    if !res.status().is_success() {
        let status = res.status();
        let err_text = res.text().await.unwrap_or_default();
        return Err(crate::commands::account::backend_error(status, &err_text));
    }

    let mut stream = res.bytes_stream();
    let mut buffer = String::new();
    let mut steps = 0u32;
    let mut finished = false;

    while let Some(chunk) = stream.next().await {
        let bytes = chunk.map_err(|e| format!("Stream read failed: {}", e))?;
        buffer.push_str(&String::from_utf8_lossy(&bytes));

        while let Some(pos) = buffer.find('\n') {
            let line: String = buffer.drain(..=pos).collect();
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            let event: serde_json::Value = match serde_json::from_str(line) {
                Ok(v) => v,
                Err(_) => continue, // tolerate a malformed line rather than aborting the stream
            };
            match event.get("type").and_then(|v| v.as_str()) {
                Some("step") => {
                    if let Some(step) = event.get("step") {
                        steps += 1;
                        emit_explain_step(&app, &request_id, step);
                    }
                }
                Some("done") => finished = true,
                _ => {}
            }
        }
    }

    println!("[{}] explain stream ended: {} step(s), finished={}", request_id, steps, finished);
    if steps == 0 {
        return Err("The explanation came back empty.".into());
    }
    Ok(steps)
}

fn emit_explain_step(app: &AppHandle, request_id: &str, step: &serde_json::Value) {
    if let Err(e) = app.emit(
        "explain-step",
        serde_json::json!({ "request_id": request_id, "step": step }),
    ) {
        eprintln!("[{}] failed to emit explain-step: {}", request_id, e);
    }
}

/// Non-streaming fallback for an older backend.
async fn explain_one_shot(
    app: &AppHandle,
    request_id: &str,
    payload: serde_json::Value,
) -> Result<u32, String> {
    let url = format!("{}/api/analyze-explain", API_BASE_URL);
    let res = crate::commands::stage::post_with_staged_screenshot(app, &url, payload).await?;
    if !res.status().is_success() {
        let status = res.status();
        let err_text = res.text().await.unwrap_or_default();
        return Err(crate::commands::account::backend_error(status, &err_text));
    }
    let storyboard = res
        .json::<StoryboardResponse>()
        .await
        .map_err(|e| format!("Failed to parse storyboard response: {}", e))?;
    let mut steps = 0u32;
    for step in &storyboard.steps {
        if let Ok(value) = serde_json::to_value(step) {
            steps += 1;
            emit_explain_step(app, request_id, &value);
        }
    }
    Ok(steps)
}

/// Primary hotkey path: no rect, no crop. Sends the full monitor capture
/// (already burned-in with a marker at the actual cursor position) straight
/// to the backend using the cursor position recorded at capture time.
#[tauri::command]
pub async fn process_direct(
    app: AppHandle,
    query: Option<String>,
    request_id: String,
    // What the frontend knows that the server cannot, e.g. the walkthrough this
    // question interrupts (see explainContextText in main.js).
    extra_context: Option<String>,
    state: State<'_, Mutex<CaptureState>>,
) -> Result<AnalyzeResponse, String> {
    let (monitor, image_base64, cursor_norm, active_window_title, app_name, session_id, thread_id, session_duration_secs) = {
        let state_lock = state.lock().unwrap();
        if state_lock.image_bytes.is_empty() {
            return Err("No image captured".into());
        }
        let monitor = state_lock.monitor.clone().unwrap();
        let cursor_norm = state_lock
            .cursor_norm
            .ok_or_else(|| "No cursor position captured".to_string())?;
        let image_base64 = base64::engine::general_purpose::STANDARD.encode(&state_lock.image_bytes);
        (
            monitor,
            image_base64,
            cursor_norm,
            state_lock.active_window_title.clone(),
            state_lock.app_name.clone(),
            state_lock.session_id.clone(),
            state_lock.thread_id.clone(),
            state_lock.session_duration_secs,
        )
    };

    let query_text = query
        .filter(|q| !q.trim().is_empty())
        .unwrap_or_else(|| "What is this?".to_string());
    let timestamp = chrono::Utc::now().to_rfc3339();
    let gemini_api_key = crate::commands::settings::get_gemini_key_for_request(app.clone()).unwrap_or_default();

    let mut payload = serde_json::json!({
        "screenshot_base64": image_base64,
        "cursor_position": {
            "x_norm": cursor_norm.0,
            "y_norm": cursor_norm.1
        },
        "screen_resolution": {
            "width": monitor.width_px,
            "height": monitor.height_px
        },
        "active_window_title": active_window_title,
        "app_name": app_name,
        "session_duration_secs": session_duration_secs,
        "query_text": query_text,
        "session_id": session_id,
        "thread_id": thread_id,
        "extra_context": extra_context.unwrap_or_default(),
        "timestamp": timestamp,
        "gemini_api_key": gemini_api_key
    });
    add_llm_fields(&app, &mut payload);

    post_and_stream(&app, &request_id, payload, true).await
}
